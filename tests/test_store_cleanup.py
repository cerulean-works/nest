"""The cleanup of a wheel store (`store_cleanup.py`, #435): the real script on a local disk,
and a real PostgreSQL named by `NEST_TEST_DATABASE_URL`.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from postgres_fixture import connect
from test_package_registry import ENV, _PackagesBase
from test_wheel_store import SYSTEM, LocalShell, _wheel

from nest import store_cleanup, wheel_store
from nest.audit import AuditLog
from nest.db import DatabaseError
from nest.errors import SSHTimeoutError
from nest.package_audit import CleanupAudit
from nest.package_download import DownloadFailed, PackageDownloader, Space, Turns
from nest.store_cleanup import (
    Collected,
    StoreCleaner,
    UnsettledError,
    _Request,
    collect,
    settle_leftovers,
)
from nest.wheel_store import StoreFile, WheelStore, WheelStoreError, aside_path

DATA = b"data"
WHEEL, OTHER = _wheel(DATA), _wheel(b"other", "other-1.0-py3-none-any.whl")
LIST = "1" * 64


def _same(file: StoreFile) -> StoreFile:
    """What tells whether it is the same file: all but its age, which moves on."""
    return dataclasses.replace(file, age=timedelta())


class _Store(WheelStore):
    """Does what a test says after a step was done, and before its answer arrives."""

    def __init__(self, *args: Any, **values: Any):
        super().__init__(*args, **values)
        self.steps: list[str] = []
        self.after: dict[str, Callable[[], object]] = {}

    def _step(self, op, values, **options):
        self.steps.append(op)
        fields = super()._step(op, values, **options)
        self.after.pop(op, lambda: None)()
        return fields


class _CleanupBase(_PackagesBase):
    def setUp(self):
        super().setUp()
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "fs").mkdir()
        (root / "tools").mkdir()
        self.root, self.path = root, root / "fs/store"
        self.store = _Store(
            LocalShell(),
            str(self.path),
            str(root / "work"),
            self.alpha.id,
            tools=f"{root}/tools:{SYSTEM}",
        )
        self.store.prepare([])
        # The store has been this Platform's for long enough.
        age = mock.patch.object(wheel_store, "MARKER_AGE", timedelta(0))
        age.start()
        self.addCleanup(age.stop)
        self.told: list[list[str]] = []

    def put(self, kind: str = "wheels", sha256: str = WHEEL.sha256, data: bytes = DATA) -> Path:
        name = f"{sha256}.{'1' * 32}.login-1" if kind == "partial" else sha256
        path = self.path / kind / name
        path.write_bytes(data)
        return path

    def known(self, name: str = LIST, wheels: tuple[str, ...] = (WHEEL.sha256,), hours=100):
        """A list of a run that ended so many hours ago."""
        self.conn.execute(
            "INSERT INTO wheel_lists (platform_id, list_sha256, wheels, created_at) "
            "VALUES (%s, %s, %s, now() - %s)",
            (self.alpha.id, name, sorted(wheels), timedelta(hours=hours)),
        )

    def joined(self) -> int:
        attempt = self.attempt()
        self.assertTrue(self.packages.join_download(attempt, ENV))
        return attempt

    def lists(self, attempt: int, name: str = LIST):
        """The attempt records its list, as before it looks into the store."""
        return self.list_for(attempt, list_sha256=name, wheels=[WHEEL.sha256])

    def files(self, kind: str = "wheels") -> list[StoreFile]:
        return list(self.store.survey(kind).files)

    def tell(self, files) -> None:
        self.told.append([file.path for file in files])

    def collect(self, kind: str = "wheels", files=None, before=None) -> Collected:
        return collect(
            self.store,
            self.packages,
            self.alpha.id,
            self.files(kind) if files is None else files,
            before_delete=before or self.tell,
        )

    def leftovers(self, before=None) -> Collected:
        return settle_leftovers(
            self.store, self.packages, self.alpha.id, before_delete=before or self.tell
        )

    def assert_untouched(self, result: Collected, *paths: Path) -> None:
        """Nothing was even set aside."""
        self.assertEqual((result, self.told), (Collected(), []))
        self.assertNotIn("take", self.store.steps)
        self.assertTrue(all(path.exists() for path in paths))

    def assert_back(self, path: Path) -> None:
        self.assertEqual(path.read_bytes(), DATA)
        self.assertEqual(self.files("aside"), [])


class CollectTests(_CleanupBase):
    def test_unused_files_are_deleted_and_said_before(self):
        self.known(wheels=(WHEEL.sha256, OTHER.sha256))
        self.known("2" * 64)
        for kind, names in (("wheels", (WHEEL.sha256, OTHER.sha256)), ("lists", (LIST, "2" * 64))):
            paths = [self.put(kind, name) for name in names]
            seen: list[bool] = []

            def before(files, seen=seen, paths=paths):
                self.tell(files)
                # Nobody finds them any more, and they are still there.
                seen.append(any(path.exists() for path in paths))
                self.assertEqual(len(self.files("aside")), 2)

            with self.subTest(kind):
                done = self.collect(kind, before=before)
                expected = sorted(f"{kind}/{name}" for name in names)
                self.assertEqual([file.path for file in done.deleted], expected)
                self.assertEqual((done.back, self.told.pop(), seen), (0, expected, [False]))
                self.assertEqual((self.files(kind), self.files("aside")), ([], []))

    def test_what_is_in_use_is_not_even_set_aside(self):
        wheel, listed = self.put(), self.put("lists", LIST)
        self.lists(self.joined())
        self.conn.execute("UPDATE attempt_package_downloads SET updated_at = '2020-01-01'")
        self.conn.execute("UPDATE execution_attempts SET updated_at = '2020-01-01'")
        self.assert_untouched(self.collect(), wheel)
        self.assert_untouched(self.collect("lists"), listed)

    def test_what_was_used_a_moment_ago_stays(self):
        self.known(hours=23.9)
        wheel, listed = self.put(), self.put("lists", LIST)
        self.assert_untouched(self.collect(), wheel)
        self.assert_untouched(self.collect("lists"), listed)

    def test_of_what_the_database_does_not_know_only_partial_files_go(self):
        """Nobody can say that a wheel or a list is unused. A partial file costs at most a
        download that starts again."""
        wheel, listed, partial = (self.put(kind) for kind in ("wheels", "lists", "partial"))
        self.assert_untouched(self.collect(), wheel)
        self.assert_untouched(self.collect("lists"), listed)
        self.assertEqual(len(self.collect("partial").deleted), 1)
        self.assertFalse(partial.exists())
        # The same when an earlier cleanup has set them aside.
        self.put("partial")
        for number, kind in enumerate(("wheels", "lists", "partial")):
            self.assertEqual(self.store.set_aside(self.files(kind), str(number) * 32), (True,))
        done = self.leftovers()
        self.assertEqual(([file.kind for file in done.deleted], done.back), (["partial"], 2))
        self.assertTrue(wheel.exists() and listed.exists() and not partial.exists())

    def test_a_wheel_that_a_build_has_linked_stays(self):
        self.known()
        path = self.put()
        os.link(path, self.path / "builds" / "link")
        self.assert_untouched(self.collect(), path)

    def test_other_calls_are_refused(self):
        self.known()
        path = self.put()
        [file] = self.files()
        [listed] = [StoreFile(f"lists/{LIST}", "1", "1.0", 1, 1, 1, timedelta())]
        build = StoreFile("builds/12", "1", "1.0", 1, 1, 1, timedelta(days=9))
        for files in ([file, listed], [file] * 21, [build]):
            with self.assertRaises(ValueError):
                self.collect(files=files)
        self.assert_untouched(self.collect(files=[]), path)

    def test_a_partial_file_goes_unless_a_run_needs_its_wheel(self):
        """Also one whose run was cancelled a moment ago."""
        self.known("2" * 64, (OTHER.sha256,), hours=0)
        self.lists(self.joined())
        kept, unused = self.put("partial"), self.put("partial", OTHER.sha256)
        done = self.collect("partial")
        self.assertEqual([file.sha256 for file in done.deleted], [OTHER.sha256])
        self.assertTrue(kept.exists() and not unused.exists())

    def test_a_second_attempt_of_the_same_run_protects_its_wheels(self):
        """It has its list before it looks into the store. The first one is final."""
        path = self.put()
        self.known()
        first = self.joined()
        self.lists(first)
        self.registry.finish_attempt(first, "failed")
        for table in ("attempt_package_downloads", "execution_attempts"):
            self.conn.execute(f"UPDATE {table} SET updated_at = '2020-01-01'")
        second = self.begin(self.execution_of(first)).id
        self.assertTrue(self.packages.join_download(second, ENV))
        self.assertEqual(self.lists(second), {second})
        self.conn.execute("UPDATE attempt_package_downloads SET updated_at = '2020-01-01'")
        self.conn.execute("UPDATE execution_attempts SET updated_at = '2020-01-01'")
        self.assert_untouched(self.collect(), path)
        self.assertEqual(self.store.prepare([WHEEL]).present, (True,))


class CleanerTests(_CleanupBase):
    """Whole passes on the real store and database."""

    def setUp(self):
        super().setUp()
        self.turns, self.space = Turns(), Space(self.store.max_store_bytes)
        self.cleaner = StoreCleaner(
            self.store,
            self.packages,
            self.alpha.id,
            self.turns,
            self.space,
            CleanupAudit(AuditLog(self.packages.database), self.alpha.id),
        )
        self.addCleanup(self.cleaner.close)
        (self.root / "wheel").write_bytes(b"other")
        curl = self.root / "tools/curl"
        curl.write_text(
            '#!/bin/bash\nwhile [[ "$1" != --output ]]; do shift; done\n'
            f'cat {self.root}/wheel > "$2"; printf "200 5"\n'
        )
        curl.chmod(0o755)

    def limit(self, spare: int) -> None:
        """The store has room for so much more than is in it now."""
        used = self.store.prepare([OTHER]).used
        assert used is not None
        self.space.limit = used + spare

    def fetch(self) -> str | None:
        """What a run gets that needs `OTHER`, 5 bytes."""
        attempt = self.joined()
        downloader = PackageDownloader(
            self.store,
            self.packages,
            self.alpha.id,
            self.turns,
            space=self.space,
            make_room=self.cleaner.make_room,
            sleep=lambda seconds: None,
        )
        try:
            downloader.run(
                [OTHER],
                begin=lambda name, wheels, size: bool(
                    self.list_for(attempt, list_sha256=name, wheels=wheels)
                ),
                wanted=lambda age: True,
                progress=lambda progress: None,
            )
        except DownloadFailed as error:
            return error.reason
        return None

    def records(self) -> list[tuple[str, str, dict[str, int]]]:
        rows = self.conn.execute(
            "SELECT event, reason, details FROM security_audit_events "
            "WHERE event LIKE 'wheel_store.%' ORDER BY id"
        ).fetchall()
        return [(row[0].partition(".")[2], row[1], row[2]) for row in rows]

    def test_what_went_back_for_want_of_a_run_can_go_for_the_next_one(self):
        self.known()
        path = self.put()
        requests = self.cleaner._requests

        def waits() -> None:
            requests[:] = [_Request(object(), 1, 1, 0)]
            self.store.after["take"] = waits

        waits()
        self.cleaner.clean(room=True)
        # It was set aside and put back each time.
        self.assertEqual(self.store.steps.count("take"), 3)
        self.assertTrue(path.exists() and requests)
        self.assertEqual((self.records(), self.files("aside")), ([], []))
        self.store.after.clear()
        self.cleaner.clean(room=True)
        self.assertEqual((path.exists(), requests), (False, []))

    def test_a_run_gets_the_room_of_a_wheel_that_nobody_uses(self):
        self.known(wheels=("a" * 64,))
        data = bytes(100_000)
        old, needed = self.put(sha256="a" * 64, data=data), self.put(data=data)
        self.lists(self.joined(), "2" * 64)
        self.limit(0)
        disk = old.stat().st_blocks * 512
        self.assertGreater(disk, 100_000)
        self.cleaner.start()
        self.assertIsNone(self.fetch())
        self.assertFalse(old.exists())
        self.assertTrue(needed.exists())
        self.assertEqual((self.path / "wheels" / OTHER.sha256).read_bytes(), b"other")
        # As the limit counts them: whole blocks.
        numbers = {"wheels_files": 1, "wheels_bytes": disk}
        self.assertEqual(
            self.records(), [("collecting", "space", numbers), ("collected", "space", numbers)]
        )

    def test_a_file_counts_with_what_it_takes_on_disk(self):
        """One with a hole frees nothing, however large it is. Small ones free a block each."""
        self.known(wheels=("a" * 64,))
        hole = self.put(sha256="a" * 64, data=b"")
        os.truncate(hole, 10_000_000)
        self.limit(0)
        self.cleaner.start()
        self.assertEqual(self.fetch(), "store_full")
        self.assertTrue(hole.exists())
        self.known("2" * 64, ("b" * 64,), hours=50)
        small = self.put(sha256="b" * 64, data=b"x")
        # The first answer counts for two minutes.
        self.cleaner.clock = lambda: time.monotonic() + 121
        self.limit(0)
        self.assertIsNone(self.fetch())
        self.assertFalse(small.exists())

    def test_a_run_ends_when_everything_is_in_use(self):
        needed = self.put(data=bytes(100_000))
        self.lists(self.joined(), "2" * 64)
        self.limit(0)
        self.cleaner.start()
        self.assertEqual(self.fetch(), "store_full")
        self.assertTrue(needed.exists())
        self.assertEqual(self.records(), [])

    def test_a_run_that_fails_leaves_its_file_for_the_next_one(self):
        """The file is unused once its attempt is final, which is after the run gave its
        room back. In between, the last answer still counts."""
        first = self.joined()
        self.list_for(first, list_sha256="2" * 64, wheels=[WHEEL.sha256])
        path = self.put("partial", data=bytes(100_000))
        self.limit(0)
        self.cleaner.start()
        self.assertEqual(self.fetch(), "store_full")
        self.space.end(first)
        self.packages.finish_downloads([first], reason="no_progress")
        passes = self.store.steps.count("survey")
        self.assertEqual(self.fetch(), "store_full")
        self.assertEqual(self.store.steps.count("survey"), passes)
        self.cancel(first)
        self.assertIsNone(self.fetch())
        self.assertFalse(path.exists())

    def test_a_daily_pass_ends_what_a_controller_left(self):
        """It ended between setting aside and settling."""
        self.known()
        self.put("lists", LIST)
        wheel, old, new = self.put(), self.put("partial", "a" * 64), self.put("partial", "b" * 64)
        week = time.time() - 7 * 86400
        os.utime(old, (week - 1, week - 1))
        os.utime(new, (week + 60, week + 60))
        self.assertEqual(self.store.set_aside(self.files(), "7" * 32), (True,))
        self.cleaner.clean(room=False)
        self.assertEqual((self.files("aside"), self.files("lists")), ([], []))
        self.assertEqual((wheel.exists(), old.exists(), new.exists()), (False, False, True))
        self.assertEqual(
            [record[:2] for record in self.records()],
            [
                (event, reason)
                for reason in ("leftovers", "leftovers", "age", "age")
                for event in ("collecting", "collected")
            ],
        )


class RaceTests(_CleanupBase):
    """Something happens while a file is set aside."""

    def setUp(self):
        super().setUp()
        self.known()
        self.wheel = self.put()

    def held(self, attempt: int):
        """A real `list_wheels` that can't commit before the returned function is called."""
        holder = connect(self.url)
        self.addCleanup(holder.close)
        holder.execute("BEGIN")
        holder.execute("SELECT 1 FROM execution_attempts WHERE id = %s FOR UPDATE", (attempt,))
        finish = self.when_blocked(holder, lambda: self.lists(attempt))

        def commit() -> None:
            holder.execute("COMMIT")
            self.assertEqual(finish(), {attempt})

        return commit

    def test_a_run_that_commits_its_list_before_the_second_reading_keeps_the_wheel(self):
        self.store.after["take"] = self.held(self.joined())
        self.assertEqual(self.collect(), Collected((), 1))
        self.assertEqual(self.told, [])
        self.assert_back(self.wheel)
        self.assertEqual(self.store.prepare([WHEEL]).present, (True,))

    def test_a_run_that_commits_its_list_after_it_does_not_find_the_wheel(self):
        """So it downloads it, and never uses the file that is deleted."""
        commit, present = self.held(self.joined()), []

        def before(files):
            commit()
            present.append(self.store.prepare([WHEEL]).present)

        done = self.collect(before=before)
        self.assertEqual([file.sha256 for file in done.deleted], [WHEEL.sha256])
        self.assertEqual(present, [(False,)])
        self.assertFalse(self.wheel.exists())

    def test_what_a_run_downloads_meanwhile_is_not_deleted(self):
        def before(files):
            self.lists(self.joined())
            self.put(data=DATA)

        self.assertEqual(len(self.collect(before=before).deleted), 1)
        self.assert_back(self.wheel)

    def test_a_run_that_joined_late_keeps_its_wheels(self):
        """One run leads the download. Another joins, and gets its list a moment later. The
        first one is cancelled in that moment: no open attempt has the list."""

        def one_leads_and_is_cancelled():
            first = self.joined()
            self.joined()
            self.lists(first)
            self.cancel(first)
            use = self.packages.wheel_use(self.alpha.id, [WHEEL.sha256])[WHEEL.sha256]
            self.assertFalse(use.protected)

        self.store.after["take"] = one_leads_and_is_cancelled
        self.assertEqual(self.collect(), Collected((), 1))
        self.assert_back(self.wheel)
        # The same before the first reading.
        self.store.steps.clear()
        self.assert_untouched(self.collect(), self.wheel)

    def test_the_same_for_a_list(self):
        path = self.put("lists", LIST)
        self.store.after["take"] = lambda: self.assertTrue(self.lists(self.joined()))
        self.assertEqual(self.collect("lists"), Collected((), 1))
        self.assert_back(path)

    def test_a_link_that_is_made_after_the_second_reading_keeps_the_wheel(self):
        link = self.root / "build"

        def before(files):
            self.tell(files)
            [aside] = self.files("aside")
            os.link(self.path / aside.path, link)

        self.assertEqual(self.collect(before=before), Collected((), 1))
        self.assertEqual(len(self.told), 1)
        self.assert_back(self.wheel)
        self.assertTrue(self.wheel.samefile(link))

    def test_a_file_that_another_controller_took_first_is_not_counted(self):
        files = self.files()
        self.assertEqual(len(self.collect(files=files).deleted), 1)
        self.told.clear()
        self.assertEqual(self.collect(files=files), Collected())
        self.assertEqual(self.told, [])

    def test_two_controllers_end_the_same_file(self):
        """The other one finds it as a leftover, and ends it first."""
        done: list[Collected] = []
        self.store.after["take"] = lambda: done.append(self.leftovers())
        self.assertEqual(self.collect(), Collected())
        self.assertEqual([file.sha256 for file in done[0].deleted], [WHEEL.sha256])


class FailureTests(_CleanupBase):
    """Without a proof nothing is deleted."""

    def setUp(self):
        super().setUp()
        self.known(wheels=(WHEEL.sha256, OTHER.sha256))
        self.wheel = self.put()
        self.put(sha256=OTHER.sha256)

    def assert_all_back(self) -> None:
        self.assert_back(self.wheel)
        self.assertEqual(len(self.files()), 2)

    def test_an_error_before_the_deletion_puts_everything_back(self):
        class Stopped(BaseException):
            pass

        for error in (RuntimeError("no audit"), DatabaseError("away"), Stopped()):

            def before(files, error=error):
                raise error

            with self.subTest(error), self.assertRaises(type(error)) as caught:
                self.collect(before=before)
            self.assertIs(caught.exception, error)
            self.assert_all_back()

    def test_a_database_that_is_away_at_the_second_reading(self):
        real, calls = self.packages.wheel_use, []

        def wheel_use(registry, *args):
            calls.append(args)
            if len(calls) == 2:
                raise DatabaseError("away")
            return real(*args)

        with (
            mock.patch.dict(
                store_cleanup._QUESTIONS, wheels=(wheel_use, store_cleanup._QUESTIONS["wheels"][1])
            ),
            self.assertRaises(DatabaseError),
        ):
            self.collect()
        self.assertEqual((len(calls), self.told), (2, []))
        self.assert_all_back()

    def test_a_lost_answer_puts_everything_back(self):
        """The files were set aside, and nobody says so."""

        def cut_off():
            self.assertEqual(len(self.files("aside")), 2)
            raise SSHTimeoutError("cut off")

        self.store.after["take"] = cut_off
        with self.assertRaises(SSHTimeoutError):
            self.collect()
        self.assertEqual(self.told, [])
        self.assert_all_back()

    def test_a_busy_store_is_left_alone(self):
        with (
            mock.patch.object(self.store, "set_aside", side_effect=WheelStoreError("busy")),
            self.assertRaises(WheelStoreError) as caught,
        ):
            self.collect()
        self.assertEqual(caught.exception.reason, "busy")
        self.assertNotIn("settle", self.store.steps)

    def test_a_step_that_fails_after_it_set_a_file_aside(self):
        """With an answer. It says nothing about the first file, so that one goes back too."""
        count, real = self.root / "count", shutil.which("mv", path=SYSTEM)
        count.touch()
        # Another file has the second one's name when it is renamed, and that one can't be
        # put back: `ln` and the third `mv` fail.
        for name, script in {
            "ln": f"(( $(wc -l < {count}) != 2 )) || exit 1",
            "mv": f"""echo >> {count}
case $(wc -l < {count}) in
    2) cp -- "$3" "$3.new"; {real} -T -- "$3.new" "$3" ;;
    3) exit 1 ;;
esac""",
        }.items():
            tool = self.root / "tools" / name
            tool.write_text(f'#!/bin/bash\n{script}\nexec {shutil.which(name, path=SYSTEM)} "$@"\n')
            tool.chmod(0o755)
        with self.assertRaises(WheelStoreError) as caught:
            self.collect()
        self.assertEqual(
            (caught.exception.reason, caught.exception.fields), ("tool_failed", {"tool": "mv"})
        )
        self.assertEqual(self.told, [])
        self.assert_all_back()

    def test_a_deployment_that_comes_between_two_files(self):
        """One is aside by then. Nobody may touch it any more, and that is said."""
        theirs = self.path / ".nest-store" / str(self.beta.id)
        tool = self.root / "tools/mv"
        tool.write_text(
            f'#!/bin/bash\n{shutil.which("mv", path=SYSTEM)} "$@" && mkdir -m 700 {theirs}\n'
        )
        tool.chmod(0o755)
        with self.assertRaises(UnsettledError) as caught:
            self.collect()
        cause = caught.exception.__cause__
        assert isinstance(cause, WheelStoreError)
        self.assertEqual((cause.reason, cause.fields["rule"]), ("unsafe", "platform"))
        self.assertEqual(len(list((self.path / "wheels").glob(".gc.*"))), 1)
        theirs.rmdir()
        tool.unlink()
        self.assertEqual(len(self.leftovers().deleted), 1)

    def test_a_leftover_that_a_build_has_linked_is_not_announced(self):
        [first, second] = self.files()
        token = "7" * 32
        self.assertEqual(self.store.set_aside([first, second], token), (True, True))
        os.link(self.path / aside_path(first.path, token), self.root / "build")
        done = self.leftovers()
        self.assertEqual([file.sha256 for file in done.deleted], [second.sha256])
        self.assertEqual((done.back, self.told), (1, [[aside_path(second.path, token)]]))
        self.assertTrue((self.path / first.path).samefile(self.root / "build"))

    def test_files_that_could_not_go_back_are_ended_later(self):
        first = RuntimeError("no audit")

        def before(files):
            raise first

        with (
            mock.patch.object(self.store, "settle", side_effect=SSHTimeoutError("cut off")),
            self.assertRaises(UnsettledError) as caught,
        ):
            self.collect(before=before)
        self.assertIs(caught.exception.__cause__, first)
        self.assertEqual(len(self.files("aside")), 2)
        # Meanwhile a run needs one of them.
        self.lists(self.joined(), "3" * 64)
        done = self.leftovers()
        self.assertEqual([file.sha256 for file in done.deleted], [OTHER.sha256])
        self.assertEqual((done.back, self.told), (1, [[done.deleted[0].path]]))
        self.assert_back(self.wheel)

    def test_a_store_that_became_another_deployments_is_left_as_it_is(self):
        """Its name appears in the marker after the files were set aside."""
        theirs = self.path / ".nest-store" / str(self.beta.id)
        self.store.after["take"] = lambda: theirs.mkdir(mode=0o700)
        with self.assertRaises(UnsettledError) as caught:
            self.collect()
        self.assertIsInstance(caught.exception.__cause__, WheelStoreError)
        self.assertEqual(len(list((self.path / "wheels").glob(".gc.*"))), 2)
        theirs.rmdir()
        self.assertEqual(len(self.leftovers().deleted), 2)

    def test_a_store_that_is_too_young_is_left_as_it_is(self):
        """That is neither unsettled nor a reason to put anything back."""
        self.store.steps.clear()
        files = self.files()
        with (
            mock.patch.object(wheel_store, "MARKER_AGE", timedelta(hours=24)),
            self.assertRaises(WheelStoreError) as caught,
        ):
            self.collect(files=files)
        self.assertEqual(caught.exception.reason, "too_young")
        self.assertEqual((self.store.steps, self.told), (["survey", "take"], []))
        # The age of a file moves on, here by at least a minute.
        touch = self.root / "tools/touch"
        touch.write_text(
            f'#!/bin/bash\nexec {shutil.which("touch", path=SYSTEM)} -d "+90 sec" "$@"\n'
        )
        touch.chmod(0o755)
        after = self.files()
        self.assertTrue(all(file.age >= timedelta(minutes=1) for file in after))
        self.assertEqual(
            ([_same(f) for f in after], self.files("aside")), ([_same(f) for f in files], [])
        )

    def test_what_was_aside_goes_back_when_the_store_looks_new(self):
        """A restored copy of a store, for example."""
        self.assertEqual(self.store.set_aside(self.files(), "7" * 32), (True, True))
        with mock.patch.object(wheel_store, "MARKER_AGE", timedelta(hours=24)):
            self.assertEqual(self.leftovers(), Collected((), 2))
        self.assertEqual((len(self.files()), self.files("aside")), (2, []))

    def stuck(self, sha256: str) -> None:
        """Neither `ln`, `mv` nor `rm` works for this file once it is aside."""
        for name in ("ln", "mv", "rm"):
            real = shutil.which(name, path=SYSTEM)
            tool = self.root / "tools" / name
            tool.write_text(
                f'#!/bin/bash\n[[ "$*" != *.gc.*{sha256}* ]] || exit 1\nexec {real} "$@"\n'
            )
            tool.chmod(0o755)

    def test_one_file_that_stays_aside_is_said_after_the_others_are_settled(self):
        self.store.after["take"] = lambda: self.stuck(WHEEL.sha256)
        with self.assertRaises(UnsettledError) as caught:
            self.collect()
        done = caught.exception.collected
        assert done is not None
        self.assertEqual([file.sha256 for file in done.deleted], [OTHER.sha256])
        self.assertIsNone(caught.exception.__cause__)
        [left] = self.files("aside")
        self.assertEqual(left.sha256, WHEEL.sha256)
        # The next cleanup meets it again, and settles the others all the same.
        self.put(sha256=OTHER.sha256)
        self.assertEqual(self.store.set_aside(self.files(), "7" * 32), (True,))
        with self.assertRaises(UnsettledError) as caught:
            self.leftovers()
        done = caught.exception.collected
        assert done is not None
        self.assertEqual([file.sha256 for file in done.deleted], [OTHER.sha256])
        shutil.rmtree(self.root / "tools")
        self.assertEqual(len(self.leftovers().deleted), 1)

    def test_a_file_that_stays_aside_after_an_error_does_not_hide_the_error(self):
        first = RuntimeError("no audit")

        def before(files):
            self.stuck(WHEEL.sha256)
            raise first

        with self.assertRaises(UnsettledError) as caught:
            self.collect(before=before)
        self.assertIs(caught.exception.__cause__, first)
        self.assertEqual(caught.exception.collected, Collected((), 1))

    def test_a_step_that_goes_on_after_its_answer_was_lost(self):
        """It sets files aside after they were put back. The next cleanup ends that."""
        files, token = self.files(), "7" * 32
        real = self.store.set_aside

        def late(*args):
            raise SSHTimeoutError("cut off")

        with (
            mock.patch.object(self.store, "set_aside", side_effect=late),
            mock.patch.object(store_cleanup, "new_token", return_value=token),
            self.assertRaises(SSHTimeoutError),
        ):
            self.collect(files=files)
        self.assertEqual(real(files, token), (True, True))
        self.lists(self.joined(), "3" * 64)
        done = self.leftovers()
        self.assertEqual(([file.sha256 for file in done.deleted], done.back), ([OTHER.sha256], 1))
        self.assert_back(self.wheel)

    def test_a_lost_end_is_said_and_can_be_repeated(self):
        def cut_off():
            raise SSHTimeoutError("cut off")

        self.store.after["settle"] = cut_off
        with self.assertRaises(UnsettledError) as caught:
            self.collect()
        self.assertIsInstance(caught.exception.__cause__, SSHTimeoutError)
        self.assertEqual((self.files(), self.files("aside")), ([], []))
        self.assertEqual(self.leftovers(), Collected())

    def test_an_error_leaves_leftovers_where_they_are(self):
        self.assertEqual(self.store.set_aside(self.files(), "7" * 32), (True, True))

        def before(files):
            raise RuntimeError("no audit")

        with self.assertRaises(RuntimeError):
            self.leftovers(before)
        self.assertEqual(len(self.files("aside")), 2)

    def test_leftovers_of_every_kind(self):
        self.known("2" * 64, ())
        for kind in ("lists", "partial"):
            for sha256 in (LIST, "2" * 64):
                self.put(kind, sha256)
        for number, kind in enumerate(("wheels", "lists", "partial")):
            files = self.files(kind)
            self.assertEqual(self.store.set_aside(files, str(number) * 32), (True, True))
        done = self.leftovers()
        self.assertEqual((len(done.deleted), done.back), (6, 0))
        self.assertEqual(self.files("aside"), [])
        self.assertEqual(self.leftovers(), Collected())
        self.assertIn(aside_path(f"wheels/{WHEEL.sha256}", "0" * 32), self.told[0])
