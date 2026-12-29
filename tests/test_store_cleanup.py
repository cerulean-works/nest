"""The cleanup of a wheel store (`store_cleanup.py`, #435): the real script on a local disk,
and a real PostgreSQL named by `NEST_TEST_DATABASE_URL`.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest import mock

from fine_timestamps import fine_directory
from postgres_fixture import connect
from test_package_registry import ENV, _PackagesBase
from test_reliability import backend
from test_wheel_store import SYSTEM, LocalShell, _wheel

from nest import store_cleanup, wheel_store
from nest.audit import AuditLog
from nest.db import DatabaseError
from nest.errors import SSHTimeoutError
from nest.package_audit import CleanupAudit
from nest.package_download import DownloadFailed, PackageDownloader, Space, Turns
from nest.store_cleanup import (
    BuildJobs,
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


class _Away:
    """A database that doesn't answer."""

    def connection(self):
        raise DatabaseError("away")

    def scrub(self, text: str) -> str:
        return text


class _CleanupBase(_PackagesBase):
    def setUp(self):
        super().setUp()
        # The store sees from the times of its directories that names changed.
        root = self.enterContext(fine_directory(executable=True))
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


class _Slurm:
    """`queued` jobs, and what accounting says about the others."""

    def __init__(self):
        self.queued: set[int] = set()
        self.final: dict[int, str] = {}
        self.since: dict[int, datetime] = {}
        self.asked: list[str] = []
        self.named: list[int] = []
        """The jobs that `squeue` was asked about."""
        self.on: Callable[[str], object] = lambda question: None
        self.now = self.seconds = 0.0
        """The time, and how long each question takes."""

    def queue_batch(self, job_ids):
        self.named += job_ids
        self._ask("queue", job_ids)
        return {job: "RUNNING" for job in job_ids if job in self.queued}

    def final_states(self, job_ids, since=None):
        self._ask("final", job_ids)
        self.since |= since or {}
        return {job: self.final[job] for job in job_ids if job in self.final}

    def _ask(self, question, job_ids):
        assert job_ids, "a question without a job"
        self.asked.append(question)
        self.now += self.seconds
        self.on(question)


class BuildTests(_CleanupBase):
    """The directories of build jobs."""

    def setUp(self):
        super().setUp()
        self.slurm = _Slurm()
        self.jobs = BuildJobs(
            self.packages, self.slurm, self.alpha.id, clock=lambda: self.slurm.now
        )
        self.known()
        self.wheel = self.put(data=bytes(50_000))

    def build(self, job: int = 7, state: str | None = "COMPLETED", *, row: bool = True) -> Path:
        """What a job that was killed leaves: a link to a wheel, and a copy of another."""
        path = self.path / "builds" / str(job)
        path.mkdir(mode=0o700)
        os.link(self.wheel, path / WHEEL.filename)
        (path / "copy.whl").write_bytes(bytes(30_000))
        (path / "copy.whl").chmod(0o400)
        if row:
            self.record(job)
        if state is not None:
            self.slurm.final[job] = state
        return path

    def record(self, job: int) -> int:
        attempt = self.attempt()
        self.conn.execute(
            "INSERT INTO attempt_environment_builds "
            "(attempt_id, environment_id, source, state, slurm_job_id) "
            "VALUES (%s, %s, 'build', 'pending', %s)",
            (attempt, ENV, job),
        )
        return attempt

    def end(self, files=None, jobs: BuildJobs | None = None) -> Collected:
        return collect(
            self.store,
            self.packages,
            self.alpha.id,
            self.files("builds") if files is None else files,
            before_delete=self.tell,
            jobs=jobs or self.jobs,
        )

    def assert_stays(self, path: Path) -> None:
        self.assertEqual(sorted(p.name for p in path.iterdir()), ["copy.whl", WHEEL.filename])
        self.assertEqual(self.files("aside"), [])

    def test_the_directory_of_a_job_that_ended_is_deleted(self):
        path = self.build()
        [file] = self.files("builds")
        self.assertEqual((file.path, file.job, file.kind, file.links), ("builds/7", 7, "builds", 1))
        # The linked wheel frees nothing: the store still has it.
        blocks = path.stat().st_blocks + (path / "copy.whl").stat().st_blocks
        self.assertEqual(file.disk, blocks * 512)
        done = self.end()
        self.assertEqual(([_same(f) for f in done.deleted], done.back), ([_same(file)], 0))
        self.assertEqual(self.told, [["builds/7"]])
        self.assertEqual(list((self.path / "builds").iterdir()), [])
        self.assertEqual(self.wheel.stat().st_nlink, 1)
        # Slurm was asked twice, and never about a job of before.
        self.assertEqual(self.slurm.asked, ["queue", "final"] * 2)
        queued_at = self.one("SELECT queued_at FROM attempt_environment_builds")[0]
        self.assertEqual(self.slurm.since, {7: queued_at})

    def test_only_a_final_state_is_a_proof(self):
        for state, goes in {
            "COMPLETED": True,
            "FAILED": True,
            "CANCELLED by 1000": True,
            "TIMEOUT": True,
            "OUT_OF_MEMORY": True,
            "DEADLINE": True,
            "NODE_FAIL": False,
            "PREEMPTED": False,
            "BOOT_FAIL": False,
            "RUNNING": False,
            "REQUEUED": False,
            None: False,
        }.items():
            with self.subTest(state=state):
                path = self.build(state=state)
                self.assertEqual(len(self.end().deleted), int(goes))
                self.assertEqual(path.exists(), not goes)
                if not goes:
                    self.assert_stays(path)
                    shutil.rmtree(path)
                self.slurm.final.clear()
                self.conn.execute("DELETE FROM attempt_environment_builds")
                self.told.clear()

    def test_a_job_that_slurm_still_has_keeps_its_directory(self):
        """Whatever accounting says."""
        path = self.build()
        self.slurm.queued = {7}
        self.assert_untouched(self.end(), path)
        self.assertEqual(self.slurm.asked, ["queue"])

    def test_a_job_without_a_clear_record_keeps_its_directory(self):
        unknown, twice = self.build(row=False), self.build(8)
        self.record(8)
        other = self.build(9)
        jobs = BuildJobs(self.packages, self.slurm, self.beta.id)
        self.assert_untouched(self.end(jobs=jobs), unknown, twice, other)
        self.assertEqual(self.slurm.asked, [])
        self.assertEqual(self.jobs.states([7, 8, 9]), {7: "unclear", 8: "unclear", 9: "ended"})
        self.assertEqual([file.job for file in self.end().deleted], [9])
        self.assertTrue(unknown.exists() and twice.exists())

    def test_nothing_goes_when_slurm_gives_no_answer(self):
        path = self.build()

        def fail(question: str) -> None:
            if question == failing:
                raise SSHTimeoutError("cut off")

        for failing in ("queue", "final"):
            with self.subTest(failing=failing), self.assertLogs("nest", "WARNING"):
                self.slurm.on = fail
                self.jobs.begin()
                self.assert_untouched(self.end(), path)
                self.jobs.begin()
                self.assertEqual(self.jobs.states([7]), {})

    def test_a_job_that_starts_again_while_its_directory_is_aside_gets_it_back(self):
        path = self.build()
        self.store.after["take"] = lambda: self.slurm.queued.add(7)
        self.assertEqual(self.end(), Collected((), 1))
        self.assertEqual(self.told, [])
        self.assert_stays(path)

    def test_no_second_answer_puts_the_directory_back(self):
        path = self.build()

        def fail(question: str) -> None:
            if self.slurm.asked.count("queue") == 2:
                raise SSHTimeoutError("cut off")

        self.slurm.on = fail
        with self.assertLogs("nest", "WARNING"):
            self.assertEqual(self.end(), Collected((), 1))
        self.assert_stays(path)

    def again(self) -> None:
        """Job 7 starts again and makes its directory."""
        self.slurm.queued.add(7)
        path = self.path / "builds/7"
        path.mkdir(mode=0o700)
        (path / "new.whl").write_bytes(b"new")

    def assert_replaced(self) -> None:
        """The job's own directory is untouched, and the old one is gone."""
        [path] = (self.path / "builds").iterdir()
        self.assertEqual([path.name, *(p.name for p in path.iterdir())], ["7", "new.whl"])
        self.assertEqual((path / "new.whl").read_bytes(), b"new")

    def records(self) -> list[tuple]:
        rows = self.conn.execute(
            "SELECT event, outcome, reason, details FROM security_audit_events "
            "WHERE event LIKE 'wheel_store.%' ORDER BY id"
        ).fetchall()
        return [tuple(row) for row in rows]

    def record_of(self, disk: int) -> tuple:
        numbers = {"builds_files": 1, "builds_bytes": disk}
        return ("wheel_store.collected", "succeeded", "ended", numbers)

    def test_a_directory_that_the_job_made_anew_is_never_touched(self):
        """It was started again. The old one goes, and the job's own stays."""
        self.build()
        [old] = self.files("builds")
        self.store.after["take"] = self.again
        done = self.end()
        self.assertEqual((done.deleted, done.back), ((), 0))
        self.assertEqual([_same(file) for file in done.replaced], [_same(old)])
        self.assertEqual(self.told, [])
        self.assert_replaced()

    def test_a_replaced_directory_is_recorded_and_its_bytes_are_free(self):
        self.build()
        [old] = self.files("builds")
        cleaner = self.cleaner()
        cleaner.space.removed(-1_000_000)
        self.store.after["take"] = self.again
        with self.assertLogs("nest.store_cleanup", "INFO") as logs:
            cleaner.clean(room=True)
        self.assert_replaced()
        self.assertEqual(self.records(), [self.record_of(old.disk)])
        self.assertEqual(cleaner.space._used, 1_000_000 - old.disk)
        [line] = logs.output
        self.assertTrue(line.endswith(f"directories=1 bytes={old.disk}"), line)

    def test_a_replaced_leftover_is_recorded(self):
        self.build()
        [old] = self.files("builds")
        self.assertEqual(self.store.set_aside([old], "7" * 32), (True,))
        self.again()
        self.cleaner().clean(room=True)
        self.assert_replaced()
        self.assertEqual(self.records(), [self.record_of(old.disk)])

    def test_a_replaced_directory_is_recorded_after_an_error(self):
        """The database is away after it was set aside."""
        self.build()
        [old] = self.files("builds")
        cleaner = self.cleaner()
        away = mock.patch.object(self.packages, "build_jobs", side_effect=DatabaseError("away"))

        def again() -> None:
            self.again()
            away.start()
            self.addCleanup(away.stop)

        self.store.after["take"] = again
        with self.assertLogs("nest", "ERROR"):
            cleaner.clean(room=True)
        self.assert_replaced()
        self.assertEqual(self.records(), [self.record_of(old.disk)])

    def lose(self) -> None:
        raise SSHTimeoutError("cut off")

    def test_a_lost_answer_is_recorded_when_a_directory_may_have_been_replaced(self):
        """Without saying that something was deleted: nobody knows."""
        failed = ("wheel_store.collected", "failed", "ended", {})
        self.build()
        self.store.after = {"take": self.again, "settle": self.lose}
        with self.assertLogs("nest", "ERROR"):
            self.cleaner().clean(room=True)
        self.assert_replaced()
        self.assertEqual(self.records(), [failed])

    def test_a_lost_answer_about_a_leftover_is_recorded(self):
        self.build()
        self.assertEqual(self.store.set_aside(self.files("builds"), "7" * 32), (True,))
        self.again()
        self.store.after["settle"] = self.lose
        with self.assertLogs("nest", "ERROR"):
            self.cleaner().clean(room=True)
        self.assert_replaced()
        self.assertEqual(self.records(), [("wheel_store.collected", "failed", "ended", {})])

    def test_a_lost_answer_about_an_announced_deletion_is_recorded_once(self):
        self.build()
        self.store.after["settle"] = self.lose
        with self.assertLogs("nest", "ERROR"):
            self.cleaner().clean(room=True)
        said, done = self.records()
        self.assertEqual((said[0], done[:2]), ("wheel_store.collecting", (done[0], "failed")))

    def test_a_lost_answer_about_other_files_that_go_back_is_not_recorded(self):
        """Then nothing can have been deleted."""
        self.lists(self.joined())
        self.assertEqual(self.store.set_aside(self.files(), "7" * 32), (True,))
        self.store.after["settle"] = self.lose
        with self.assertLogs("nest", "ERROR"):
            self.cleaner().clean(room=True)
        self.assertEqual(self.records(), [])

    def test_a_replaced_directory_is_recorded_when_another_one_stays_aside(self):
        self.build()
        self.build(8)
        replaced = next(file for file in self.files("builds") if file.job == 7)
        self.no_rm("8")

        def again() -> None:
            self.again()
            self.slurm.queued.add(8)
            (self.path / "builds/8").mkdir(mode=0o700)

        self.store.after["take"] = again
        cleaner = self.cleaner()
        with self.assertLogs("nest", "ERROR"):
            cleaner.clean(room=True)
        self.assertEqual([file.job for file in self.files("aside")], [8])
        self.assertEqual(self.records(), [self.record_of(replaced.disk)])
        self.assertEqual(cleaner._freed, replaced.disk)

    def test_a_failed_record_of_a_replaced_directory_is_only_logged(self):
        self.build()
        self.store.after["take"] = self.again
        cleaner = self.cleaner()
        cleaner.audit = CleanupAudit(AuditLog(cast(Any, _Away())), self.alpha.id)
        with self.assertLogs("nest", "INFO") as logs:
            cleaner.clean(room=True)
        self.assert_replaced()
        text = "\n".join(logs.output)
        self.assertIn("Audit record could not be stored", text)
        self.assertIn("signal wheel_store_gc outcome=removed", text)
        self.assertNotIn("outcome=failed", text)
        self.assertGreater(cleaner._freed, 0)

    def test_a_replaced_directory_that_cannot_be_deleted_stays_aside(self):
        self.build()
        self.no_rm("7")
        self.store.after["take"] = self.again
        cleaner = self.cleaner()
        with self.assertLogs("nest", "ERROR"):
            cleaner.clean(room=True)
        self.assertEqual([file.job for file in self.files("aside")], [7])
        self.assertTrue((self.path / "builds/7/new.whl").exists())
        self.assertEqual((self.records(), cleaner._freed), ([], 0))
        self.assertEqual(cleaner._outcomes, {"kept"})

    def test_a_directory_that_cannot_go_back_is_not_deleted(self):
        """There is no new one."""
        path = self.build()
        self.assertEqual(self.store.set_aside(self.files("builds"), "7" * 32), (True,))
        [aside] = self.files("aside")
        tool = self.root / "tools/mv"
        tool.write_text("#!/bin/bash\nexit 1\n")
        tool.chmod(0o755)
        self.assertEqual(self.store.settle([(aside.path, False)]), ("aside",))
        tool.unlink()
        self.assertEqual(self.store.settle([(aside.path, False)]), ("back",))
        self.assert_stays(path)

    def tool(self, name: str, text: str) -> Path:
        """Runs before the real one, as `$real`."""
        tool = self.root / "tools" / name
        tool.write_text(f"#!/bin/bash\nreal={shutil.which(name, path=SYSTEM)}\n{text}\n")
        tool.chmod(0o755)
        return tool

    def mistake(self) -> Path:
        """The job makes its directory right before the move, and once more right after."""
        path = self.build()
        [seen] = self.files("builds")
        make = f"mkdir -m 700 {path}; touch {path}"
        tool = self.tool("mv", f'rm -rf {path}; {make}/moved.whl; $real "$@"; {make}/new.whl')
        self.assertEqual(self.store.set_aside([seen], "7" * 32), (False,))
        tool.unlink()
        self.assertEqual([p.name for p in path.iterdir()], ["new.whl"])
        return path

    def moved(self) -> list[str]:
        """What is in the directories that are aside."""
        aside = [self.path / file.path for file in self.files("aside")]
        return [file.name for path in aside for file in path.iterdir()]

    def test_a_directory_moved_by_mistake_stays_until_its_job_has_ended(self):
        path = self.mistake()

        def deleted() -> list[tuple]:
            return [row[:3] for row in self.records() if "builds_files" in row[3]]

        with self.subTest("running"):
            self.slurm.queued = {7}
            with self.assertLogs("nest.store_cleanup", "WARNING") as logs:
                self.cleaner().clean(room=False)
            [line] = [line for line in logs.output if "moved by mistake" in line]
            self.assertTrue(line.endswith(" directories=1"), line)
            self.assertNotIn("builds", line)
            with self.assertNoLogs("nest.store_cleanup", "WARNING"):  # Only once a day.
                self.cleaner().clean(room=True)
            self.assertEqual(self.moved(), ["moved.whl"])
        with self.subTest("no answer"):
            self.slurm.queued = set()
            self.slurm.on = lambda question: self.lose()
            with self.assertLogs("nest", "WARNING"):
                self.cleaner().clean(room=True)
            self.assertEqual(self.moved(), ["moved.whl"])
            self.slurm.on = lambda question: None
        self.assertEqual([p.name for p in path.iterdir()], ["new.whl"])
        self.assertEqual(deleted(), [])
        with self.subTest("ended"):
            self.cleaner().clean(room=True)
            self.assertEqual(self.files("aside"), [])
            [said, done, *_] = deleted()
            self.assertEqual(said, ("wheel_store.collecting", "succeeded", "leftovers"))
            self.assertEqual(done, ("wheel_store.collected", "succeeded", "leftovers"))

    def test_a_directory_moved_by_mistake_goes_back_when_its_name_is_free(self):
        path = self.mistake()
        self.slurm.queued = {7}
        shutil.rmtree(path)
        self.cleaner().clean(room=True)
        self.assertEqual([p.name for p in path.iterdir()], ["moved.whl"])
        self.assertEqual((self.files("aside"), self.records()), ([], []))

    def test_a_failed_way_back_of_a_directory_moved_by_mistake_is_said(self):
        shutil.rmtree(self.mistake())
        [aside] = self.files("aside")
        tool = self.tool("mv", "exit 1")
        self.assertEqual(self.store.settle([(aside.path, False)]), ("aside",))
        tool.unlink()
        self.assertEqual(self.store.settle([(aside.path, False)]), ("back",))

    def test_a_directory_whose_second_move_fails_goes_back(self):
        path = self.build()
        self.tool("mv", '[[ "$3" == *.m.7 && "$4" == *.gc.* ]] || exec $real "$@"\nexit 1')
        self.assertEqual(self.store.set_aside(self.files("builds"), "7" * 32), (False,))
        self.assert_stays(path)

    def test_a_directory_that_changed_since_it_was_seen_stays(self):
        path = self.build()
        files = self.files("builds")
        (path / "more.whl").write_bytes(b"more")
        self.assertEqual(self.end(files), Collected())
        self.assertTrue((path / "more.whl").exists())
        self.assertEqual(self.files("aside"), [])

    def test_only_directories_with_a_job_id_are_seen(self):
        self.build()
        builds = self.path / "builds"
        (builds / "8").write_bytes(b"a file")
        (builds / "9").symlink_to(builds / "7")
        for name in ("07", "x", "7.old", ".hidden"):
            (builds / name).mkdir()
        look = self.store.survey("builds")
        self.assertEqual(([file.job for file in look.files], look.other), ([7], 6))
        # And a file's name says nothing in another directory.
        (self.path / "wheels" / ("b" * 64)).mkdir()
        self.assertEqual(self.store.survey("wheels").other, 1)

    def test_what_a_controller_left_aside_is_ended(self):
        ended, running = self.build(), self.build(8)
        self.slurm.queued = {8}
        self.assertEqual(self.store.set_aside(self.files("builds"), "7" * 32), (True, True))
        self.assertFalse(ended.exists() or running.exists())
        self.assertEqual({file.job for file in self.files("aside")}, {7, 8})
        done = settle_leftovers(
            self.store, self.packages, self.alpha.id, before_delete=self.tell, jobs=self.jobs
        )
        self.assertEqual(([file.job for file in done.deleted], done.back), ([7], 1))
        self.assertFalse(ended.exists())
        self.assert_stays(running)

    def test_without_slurm_everything_goes_back(self):
        path = self.build()
        self.assertEqual(self.store.set_aside(self.files("builds"), "7" * 32), (True,))
        self.assertEqual(self.leftovers(), Collected((), 1))
        self.assert_stays(path)
        with self.assertRaises(ValueError):
            self.collect("builds")

    def test_a_directory_that_cannot_be_deleted_stays_aside(self):
        """A process that outlived its job writes to it. The other one goes all the same."""
        stuck, other = self.build(), self.build(8)
        self.no_rm("7")
        with self.assertRaises(UnsettledError) as caught, self.assertLogs("nest", "ERROR"):
            self.end()
        assert caught.exception.collected is not None
        self.assertEqual([file.job for file in caught.exception.collected.deleted], [8])
        self.assertEqual([file.job for file in self.files("aside")], [7])
        self.assertFalse(stuck.exists() or other.exists())

    def no_rm(self, job: str) -> None:
        """The directory of this job can't be deleted once it is aside."""
        real = shutil.which("rm", path=SYSTEM)
        tool = self.root / "tools/rm"
        tool.write_text(f'#!/bin/bash\n[[ "$*" != *.gc.*.{job} ]] || exit 1\nexec {real} "$@"\n')
        tool.chmod(0o755)

    def cleaner(self) -> StoreCleaner:
        cleaner = StoreCleaner(
            self.store,
            self.packages,
            self.alpha.id,
            Turns(),
            Space(self.store.max_store_bytes),
            CleanupAudit(AuditLog(self.packages.database), self.alpha.id),
            self.jobs,
        )
        self.addCleanup(cleaner.close)
        return cleaner

    def test_both_kinds_of_pass_delete_them(self):
        for room, reason in ((False, "ended"), (True, "space")):
            with self.subTest(room=room):
                path = self.build(8 if room else 7)
                [file] = self.files("builds")
                cleaner = self.cleaner()
                cleaner.space.removed(-1_000_000)
                cleaner.clean(room=room)
                self.assertFalse(path.exists())
                self.assertEqual(cleaner.space._used, 1_000_000 - file.disk)
                rows = self.conn.execute(
                    "SELECT event, details FROM security_audit_events WHERE reason = %s "
                    "AND event LIKE 'wheel_store.%%' ORDER BY id",
                    (reason,),
                ).fetchall()
                numbers = {"builds_files": 1, "builds_bytes": file.disk}
                self.assertEqual(
                    [tuple(row) for row in rows],
                    [("wheel_store.collecting", numbers), ("wheel_store.collected", numbers)],
                )

    def test_the_wheel_of_a_build_that_ended_is_room_in_the_same_pass(self):
        path = self.build()
        cleaner = self.cleaner()
        cleaner.start()
        answer = cleaner.make_room(object(), 60_000, 60_000, lambda age: True)
        self.assertEqual((answer, path.exists(), self.wheel.exists()), ("freed", False, False))

    def test_directories_that_stay_are_said_once_a_day(self):
        """Not those of the last day, nor of jobs that Slurm still has."""
        for job, state in ((7, "NODE_FAIL"), (8, None), (9, None), (10, None)):
            path = self.build(job, state, row=job != 8)
            if job != 9:
                os.utime(path, (time.time() - 90_000, time.time() - 90_000))
        self.slurm.queued = {10}
        with self.assertLogs("nest", "WARNING") as logs:
            self.cleaner().clean(room=False)
        [line] = logs.output
        self.assertIn("directories=2 bytes=", line)
        self.assertEqual(len(self.files("builds")), 4)
        with self.assertNoLogs("nest", "WARNING"):
            self.cleaner().clean(room=True)

    def test_a_pass_goes_on_when_slurm_gives_no_answer(self):
        path = self.build()
        os.utime(path, (time.time() - 90_000, time.time() - 90_000))
        old = self.put(sha256="b" * 64)
        self.known("2" * 64, ("b" * 64,))

        def fail(question: str) -> None:
            raise SSHTimeoutError("cut off")

        self.slurm.on = fail
        cleaner = self.cleaner()
        cleaner.start()
        with self.assertLogs("nest", "WARNING") as logs:
            self.assertEqual(cleaner.make_room(object(), 1, 1, lambda age: True), "freed")
        self.assertIn("error=SSHTimeoutError", logs.output[0])
        self.assertEqual((path.exists(), old.exists()), (True, False))

    def test_a_full_store_is_not_said_when_slurm_gives_no_answer(self):
        """Nobody knows what the build could have freed."""
        path = self.build()

        def first(question: str) -> None:
            raise SSHTimeoutError("cut off")

        def later(question: str) -> None:
            """Only when the directory is aside already."""
            if self.slurm.asked.count("queue") == 3:
                raise SSHTimeoutError("cut off")

        for on in (first, later):
            with self.subTest(on=on.__name__), self.assertLogs("nest", "WARNING"):
                self.slurm.asked.clear()
                self.slurm.on = on
                cleaner = self.cleaner()
                cleaner.start()
                answer = cleaner.make_room(object(), 10**7, 10**7, lambda age: True)
                self.assertEqual((answer, cleaner._nothing), ("unsure", None))
                self.assertEqual("take" in self.store.steps, on is later)
                self.assert_stays(path)
                # The next pass gets an answer. The build isn't enough, so now it is clear.
                self.slurm.on = lambda question: None
                self.slurm.queued = {7}
                answer = cleaner.make_room(object(), 10**7, 10**7, lambda age: True)
                self.assertEqual(answer, "nothing")
                self.slurm.queued = set()
                self.slurm.now += 60  # That the job was queued is forgotten.
                cleaner.close()

    def test_what_is_freed_is_what_a_new_measurement_says(self):
        """The wheel that the store still has is only counted when it goes itself."""

        def used() -> int:
            measured = self.store.prepare([WHEEL]).used
            assert measured is not None
            return measured

        self.build()
        disk = self.wheel.stat().st_blocks * 512
        cleaner, before = self.cleaner(), used()
        cleaner.space.removed(-before)
        cleaner.clean(room=False)
        self.assertLess(cleaner.space._used, before - 30_000)
        self.assertEqual((self.wheel.exists(), cleaner.space._used), (True, used()))
        cleaner.start()
        self.assertEqual(cleaner.make_room(object(), 1, 1, lambda age: True), "freed")
        self.assertEqual((self.wheel.exists(), cleaner.space._used), (False, used()))
        self.assertGreaterEqual(before - used(), disk + 30_000)

    def test_slurm_has_a_minute_in_each_pass(self):
        """Then what is aside goes back, and the pass goes on."""
        path = self.build()
        self.known("2" * 64, ("b" * 64,))
        for seconds, asked, aside in (
            (60, 1, False),
            (59, 2, False),
            (20, 3, False),
            (15, 4, True),
        ):
            old = self.put(sha256="b" * 64)
            for enough in (False, True):
                with (
                    self.subTest(seconds=seconds, enough=enough),
                    self.assertLogs("nest", "WARNING") as logs,
                ):
                    self.slurm.seconds = seconds
                    self.slurm.asked.clear()
                    self.store.steps.clear()
                    cleaner = self.cleaner()
                    cleaner.start()
                    short = 1 if enough else 10**7
                    answer = cleaner.make_room(object(), short, short, lambda age: True)
                    cleaner.close()
                    self.assertEqual(answer, "freed" if enough else "unsure")
                    self.assertEqual(self.slurm.asked, ["queue", "final", "queue", "final"][:asked])
                    self.assertIn("error=_SlurmTooSlow", logs.output[0])
                    self.assertEqual("take" in self.store.steps, aside or enough)
                    self.assertEqual(old.exists(), not enough)
                    self.assert_stays(path)
        # With an answer in time, it goes: the limit is for each pass.
        self.slurm.seconds = 11
        cleaner = self.cleaner()
        for _ in range(2):
            cleaner.clean(room=False)
            self.assertFalse(path.exists())
            self.build(row=False)

    def test_the_time_for_slurm_does_not_undo_what_was_done(self):
        """More directories than one question names, or one group holds."""
        for job in range(1, 6):
            self.build(job)
        self.slurm.seconds = 10
        with (
            mock.patch.object(store_cleanup, "JOBS_ASKED", 2),
            self.assertLogs("nest", "WARNING"),
        ):
            self.cleaner().clean(room=False)
        # Six questions for the first two of them. The next pass goes on.
        self.assertEqual((len(self.files("builds")), len(self.slurm.asked)), (3, 6))
        with mock.patch.object(store_cleanup, "JOBS_ASKED", 2):
            self.slurm.seconds = 0
            self.cleaner().clean(room=False)
        self.assertEqual(self.files("builds"), [])

    def test_a_job_that_is_queued_is_asked_about_every_thirty_seconds(self):
        """However often passes come. In between it still counts as one that may end."""
        path = self.build()
        self.slurm.queued = {7}
        cleaner = self.cleaner()
        for now, asked in ((0, 1), (20, 0), (29.9, 0), (30, 1), (59.9, 0)):
            with self.subTest(now=now):
                self.slurm.now = now
                self.slurm.asked.clear()
                request = _Request(object(), 10**7, cleaner._freed + 10**7, cleaner._freed)
                cleaner._requests.append(request)
                cleaner.clean(room=True)
                self.assertEqual(self.slurm.asked, ["queue"] * asked)
                self.assertEqual((request.answer, cleaner._nothing), ("nothing", None))
                self.assert_stays(path)
        # It has ended. The next pass that asks finds out.
        self.slurm.queued = set()
        cleaner.clean(room=False)
        self.assert_stays(path)
        self.slurm.now = 60
        cleaner.clean(room=False)
        self.assertFalse(path.exists())

    def test_other_jobs_are_asked_about_as_usual(self):
        queued = self.build()
        self.slurm.queued = {7}
        cleaner = self.cleaner()
        cleaner.clean(room=False)
        ended, unclear = self.build(8), self.build(9, "NODE_FAIL")
        self.slurm.now = 10
        self.slurm.named.clear()
        cleaner.clean(room=False)
        # The first look, and both proofs for the one that has ended.
        self.assertEqual(self.slurm.named, [8, 9, 8, 8])
        self.assertEqual((queued.exists(), ended.exists()), (True, False))
        self.assertEqual(self.jobs.look([7, 9]), {7: "queued", 9: "unclear"})
        # What isn't clear can be clear a moment later.
        self.slurm.final[9] = "COMPLETED"
        cleaner.clean(room=False)
        self.assertEqual((queued.exists(), unclear.exists()), (True, False))

    def test_what_is_aside_is_always_asked_about(self):
        """Also when the job was queued a moment ago."""
        path = self.build()
        self.slurm.queued = {7}
        cleaner = self.cleaner()
        cleaner.clean(room=False)
        self.assertEqual(self.store.set_aside(self.files("builds"), "7" * 32), (True,))
        self.slurm.queued = set()
        cleaner.clean(room=False)
        self.assertEqual((path.exists(), self.files("aside")), (False, []))

    def test_no_answer_makes_an_older_one_last_no_longer(self):
        path = self.build()
        self.slurm.queued = {7}
        cleaner = self.cleaner()
        cleaner.clean(room=False)
        self.slurm.now = 30

        def fail(question: str) -> None:
            raise SSHTimeoutError("cut off")

        self.slurm.on = fail
        with self.assertLogs("nest", "WARNING"):
            cleaner.clean(room=False)
        self.assert_stays(path)
        self.slurm.queued = set()
        self.slurm.on = lambda question: None
        self.slurm.now = 31
        cleaner.clean(room=False)
        self.assertFalse(path.exists())

    def test_slurm_is_not_asked_on_once_it_gives_no_answer(self):
        for job in range(1, 42):
            self.build(job)

        def fail(question: str) -> None:
            if self.slurm.asked.count("queue") == 2:
                raise SSHTimeoutError("cut off")

        self.slurm.on = fail
        with self.assertLogs("nest", "WARNING"):
            self.cleaner().clean(room=False)
        self.assertEqual(self.slurm.asked, ["queue", "final", "queue"])
        self.assertEqual((len(self.files("builds")), self.files("aside")), (41, []))

    def test_slurm_is_never_asked_during_a_turn(self):
        self.build()
        cleaner, turns = self.cleaner(), []
        self.slurm.on = lambda question: turns.append(len(cleaner.turns._queue))
        self.assertEqual(self.store.set_aside(self.files("builds"), "7" * 32), (True,))
        self.build(8)
        cleaner.clean(room=False)
        self.assertEqual((turns, self.files("builds")), ([0] * 8, []))

    def test_a_clock_of_slurm_that_is_behind_keeps_the_directory(self):
        """The record was written before `sbatch` ran. With both clocks right, Slurm's
        submit time is never before it. One that is, may be another job's."""
        slurm = backend()
        jobs = BuildJobs(self.packages, slurm, self.alpha.id)
        path = self.build()
        [queued_at] = self.one("SELECT queued_at FROM attempt_environment_builds")
        for seconds, goes in ((-1, False), (0, True), (3600, True)):
            with self.subTest(seconds=seconds):
                path = path if path.exists() else self.build(row=False)
                stamp = (queued_at.astimezone(UTC) + timedelta(seconds=seconds)).strftime(
                    "%Y-%m-%dT%H:%M:%S"
                )

                def answer(command: str, limit: int, stamp: str = stamp) -> bytes:
                    if "squeue" in command:
                        return b"nest-rc=0\n"
                    return f"7|{stamp}|COMPLETED\n".encode()

                with mock.patch.object(slurm, "_ssh_bounded", side_effect=answer):
                    self.assertEqual(jobs.states([7]), {7: "ended" if goes else "unclear"})
                    self.assertEqual(len(self.end(jobs=jobs).deleted), int(goes))
                self.assertEqual(path.exists(), not goes)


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
