"""What the database keeps about package downloads (migration 0053, #435).

Against a real PostgreSQL named by `NEST_TEST_DATABASE_URL`, as `test_executions.py`.
"""

import shutil
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import psycopg
from postgres_fixture import connect
from test_executions import _Base
from test_wheel_store import DATA, SYSTEM, LocalShell, _wheel

from nest.db import DatabaseError, ExecutionNotFoundError
from nest.db.executions import ResolvedOption
from nest.db.packages import DownloadProgress, PackageRegistry
from nest.package_download import PackageDownloader, Turns
from nest.shared_preparation import DownloadSlots, Key, Outcome, Preparations
from nest.wheel_selection import Refusal
from nest.wheel_store import WheelStore

ENV = "e" * 64
LIST = "1" * 64
WHEELS = ["a" * 64, "b" * 64, "c" * 64]
POLICY = "d" * 64
TABLES = (
    "wheel_lists",
    "attempt_package_downloads",
    "wheel_checks",
    "environment_selections",
    "attempt_environment_selections",
)


class _PackagesBase(_Base):
    def setUp(self):
        super().setUp()
        self.packages = PackageRegistry(self.db)

    def attempt(self) -> int:
        execution, _ = self.register()
        return self.begin(execution.execution_id).id

    def execution_of(self, attempt: int) -> str:
        return self.one("SELECT execution_id FROM execution_attempts WHERE id = %s", attempt)[0]

    def one(self, statement, *args):
        row = self.conn.execute(statement, args).fetchone()
        assert row is not None
        return row

    def age(self, *attempts: int) -> None:
        self.conn.execute(
            "UPDATE execution_attempts SET updated_at = now() - interval '1 hour' "
            "WHERE id = ANY(%s)",
            (list(attempts),),
        )

    def fresh(self, attempt: int) -> bool:
        return self.one(
            "SELECT updated_at > now() - interval '1 minute' FROM execution_attempts WHERE id = %s",
            attempt,
        )[0]

    def cancel(self, attempt: int) -> None:
        self.registry.request_cancel(
            self.execution_of(attempt), project_id=self.project, user_id=self.owner
        )

    def list_for(self, *attempts: int, total_bytes: int | None = 300, **changes):
        values = {"platform_id": self.alpha.id, "list_sha256": LIST, "wheels": WHEELS, **changes}
        return self.packages.list_wheels(attempts, total_bytes=total_bytes, **values)

    def listed(self) -> int:
        """An attempt that is ready to download."""
        attempt = self.attempt()
        self.assertTrue(self.packages.join_download(attempt, ENV))
        self.assertEqual(self.list_for(attempt), {attempt})
        return attempt

    def download(self, attempt: int):
        return self.packages.downloads(self.execution_of(attempt), project_id=self.project)[attempt]

    def refused(self, constraint: str, statement: str, *args) -> None:
        with self.subTest(statement=statement), self.assertRaises(psycopg.Error) as raised:
            self.conn.execute(statement, args)
        self.assertEqual(raised.exception.diag.constraint_name, constraint)

    def when_blocked(self, holder: psycopg.Connection, call):
        """Runs `call` in a thread until it waits for a lock of `holder`'s transaction;
        returns a function that joins it and gives its result."""
        results: list = []

        def run():
            try:
                results.append(call())
            except BaseException as exc:  # noqa: BLE001 - reported by the caller
                results.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        pid = holder.info.backend_pid
        deadline = time.monotonic() + 20
        while not self.one(
            "SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))", pid
        )[0]:
            if time.monotonic() > deadline or not thread.is_alive():
                self.fail(f"the call never waited for the lock: {results}")
            time.sleep(0.02)

        def finish():
            thread.join(20)
            [result] = results
            if isinstance(result, BaseException):
                raise result
            return result

        return finish


class WaitingTests(_PackagesBase):
    """`keep_waiting`: the update of all waiting runs, and the check before each step."""

    def test_only_attempts_that_still_wait_are_kept(self):
        waiting, cancelled, fenced, failed = (self.attempt() for _ in range(4))
        self.cancel(cancelled)
        self.assertTrue(self.registry.pass_sbatch_fence(fenced))
        self.age(failed)
        [settled] = self.registry.mark_interrupted(timedelta(minutes=30))
        self.assertEqual((settled.id, settled.error_kind), (failed, "interrupted_before_sbatch"))
        self.age(waiting, fenced)
        every = dict.fromkeys((waiting, cancelled, fenced, failed, 10**9))
        self.assertEqual(self.packages.keep_waiting(every), {waiting})
        self.assertTrue(self.fresh(waiting))
        self.assertFalse(self.fresh(fenced))
        self.assertEqual(self.packages.keep_waiting({}), frozenset())

    def test_an_updated_attempt_is_not_interrupted(self):
        kept, left = self.attempt(), self.attempt()
        self.age(kept, left)
        self.packages.keep_waiting({kept: None})
        self.assertEqual(
            [a.id for a in self.registry.mark_interrupted(timedelta(minutes=30))], [left]
        )

    def test_recovery_needs_nothing_from_a_controller_that_ended(self):
        """Its download was running: nobody ended the row. The run is settled, the row stays
        open, and the same environment can be downloaded for the next run."""
        attempt = self.listed()
        self.packages.keep_waiting({attempt: DownloadProgress("downloading", 0, 1)})
        self.age(attempt)
        [settled] = self.registry.mark_interrupted(timedelta(minutes=30))
        self.assertEqual((settled.id, settled.error_kind), (attempt, "interrupted_before_sbatch"))
        self.assertIsNone(self.download(attempt).finished_at)
        self.assertEqual(self.packages.finish_downloads([attempt]), frozenset())
        following = self.listed()
        self.assertEqual(self.packages.keep_waiting({following: None}), {following})

    def test_a_cancellation_that_commits_first_wins(self):
        attempt, other = self.attempt(), self.attempt()
        with connect(self.url) as holder, holder.transaction():
            holder.execute(
                "UPDATE execution_attempts SET cancel_requested_at = now() WHERE id = %s",
                (attempt,),
            )
            finish = self.when_blocked(
                holder, lambda: self.packages.keep_waiting({attempt: None, other: None})
            )
        self.assertEqual(finish(), {other})

    def test_another_update_of_the_row_does_not_drop_the_attempt(self):
        attempt = self.listed()
        self.age(attempt)
        with connect(self.url) as holder, holder.transaction():
            holder.execute(
                "UPDATE execution_attempts SET updated_at = now() - interval '59 minutes' "
                "WHERE id = %s",
                (attempt,),
            )
            finish = self.when_blocked(
                holder,
                lambda: self.packages.keep_waiting({attempt: DownloadProgress("checking", 1, 9)}),
            )
        self.assertEqual(finish(), {attempt})
        self.assertTrue(self.fresh(attempt))
        self.assertEqual(self.download(attempt).phase, "checking")

    def test_rows_are_locked_in_the_order_of_their_ids(self):
        """Otherwise two updates of the same runs could deadlock."""
        low, high = self.attempt(), self.attempt()
        self.age(low)  # Its row now comes after the other one's in the table.
        name = self.one("SELECT current_database()")[0]
        for scan in ("indexscan", "bitmapscan"):  # They would give the rows by ID.
            for target in (f'DATABASE "{name}" SET', None):
                self.conn.execute(
                    f"ALTER {target} enable_{scan} = off" if target else f"SET enable_{scan} = off"
                )
        rows = self.conn.execute(
            "SELECT id FROM execution_attempts WHERE id = ANY(%s)", ([low, high],)
        ).fetchall()
        self.assertEqual([row[0] for row in rows], [high, low])
        packages = PackageRegistry(self.open_database())
        with connect(self.url) as holder, holder.transaction():
            holder.execute("SELECT 1 FROM execution_attempts WHERE id = %s FOR UPDATE", (low,))
            finish = self.when_blocked(
                holder, lambda: packages.keep_waiting({high: None, low: None})
            )
            # It waits for the first row and holds no other one.
            self.one("SELECT 1 FROM execution_attempts WHERE id = %s FOR UPDATE NOWAIT", high)
        self.assertEqual(finish(), {low, high})

    def test_updates_cancellations_and_recovery_at_once(self):
        attempts = [self.attempt() for _ in range(8)]
        errors: list[BaseException] = []
        stop = threading.Event()

        def update(order):
            try:
                while not stop.is_set():
                    self.packages.keep_waiting(dict.fromkeys(order))
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        threads = [
            threading.Thread(target=update, args=(order,)) for order in (attempts, attempts[::-1])
        ]
        for thread in threads:
            thread.start()
        try:
            for attempt in attempts[::2]:
                self.cancel(attempt)
                self.registry.mark_interrupted(timedelta(hours=1))
        finally:
            stop.set()
            for thread in threads:
                thread.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(self.packages.keep_waiting(dict.fromkeys(attempts)), set(attempts[1::2]))


class DownloadTests(_PackagesBase):
    def test_a_download_from_start_to_ready(self):
        attempt = self.attempt()
        self.assertTrue(self.packages.join_download(attempt, ENV))
        self.assertFalse(self.packages.join_download(attempt, ENV))  # once
        first = self.download(attempt)
        self.assertEqual((first.phase, first.files, first.bytes), ("waiting", None, None))
        self.assertEqual(self.list_for(attempt), {attempt})
        self.assertEqual(self.list_for(attempt), {attempt})  # again, as for a run that joins
        for phase, files, size in (
            ("downloading", 0, 50),
            ("checking", 2, 200),
            ("downloading", 1, 100),  # a damaged file is downloaded again
            ("waiting", 1, 100),
        ):
            self.packages.keep_waiting({attempt: DownloadProgress(phase, files, size)})
            now = self.download(attempt)
            self.assertEqual((now.phase, now.files_done, now.bytes_done), (phase, files, size))
        self.assertEqual(self.packages.finish_downloads([attempt]), {attempt})
        done = self.download(attempt)
        self.assertEqual(
            (done.phase, done.files, done.files_done, done.bytes, done.bytes_done, done.reason),
            ("ready", 3, 3, 300, 300, None),
        )
        # It waits for the build now: still kept, and its download stays as it is.
        progress = DownloadProgress("downloading")
        self.assertEqual(self.packages.keep_waiting({attempt: progress}), {attempt})
        self.assertEqual(self.packages.finish_downloads([attempt], reason="late"), frozenset())
        self.assertEqual(self.list_for(attempt), frozenset())
        self.assertEqual(self.download(attempt), done)

    def test_a_failure_reaches_every_waiting_run_and_no_other(self):
        first, second, cancelled, ready = (self.listed() for _ in range(4))
        unlisted = self.attempt()
        self.packages.join_download(unlisted, ENV)
        self.cancel(cancelled)
        self.packages.finish_downloads([ready])
        everyone = [first, second, cancelled, ready, unlisted]
        self.assertEqual(
            self.packages.finish_downloads(everyone, reason="package_store_full"),
            {first, second, unlisted},
        )
        self.assertEqual(self.download(first).reason, "package_store_full")
        self.assertEqual(self.download(cancelled).phase, "waiting")
        self.assertEqual(self.download(ready).phase, "ready")

    def test_nothing_starts_for_a_run_that_no_longer_waits(self):
        attempt, joined = self.attempt(), self.attempt()
        self.packages.join_download(joined, ENV)
        self.cancel(attempt)
        self.cancel(joined)
        self.assertFalse(self.packages.join_download(attempt, ENV))
        self.assertEqual(self.list_for(joined), frozenset())
        self.assertEqual(self.packages.finish_downloads([joined]), frozenset())

    def test_without_a_list_a_download_neither_starts_nor_ends_well(self):
        attempt = self.attempt()
        self.packages.join_download(attempt, ENV)
        progress = DownloadProgress("downloading", 2, 50)
        self.assertEqual(self.packages.keep_waiting({attempt: progress}), {attempt})
        now = self.download(attempt)
        self.assertEqual((now.phase, now.files_done, now.bytes_done), ("waiting", 0, 0))
        self.assertEqual(self.packages.finish_downloads([attempt]), frozenset())

    def test_a_wrong_number_never_stops_the_other_runs(self):
        wrong, right, unsized = self.listed(), self.listed(), self.attempt()
        self.packages.join_download(unsized, ENV)
        self.list_for(unsized, total_bytes=None)
        big = DownloadProgress("downloading", 99, 10**12)
        updates = {wrong: big, right: DownloadProgress("checking", 1, 10), unsized: big}
        self.assertEqual(self.packages.keep_waiting(updates), set(updates))
        self.assertEqual(
            (self.download(wrong).files_done, self.download(wrong).bytes_done), (3, 300)
        )
        self.assertEqual(self.download(right).phase, "checking")
        self.assertEqual(
            (self.download(unsized).bytes, self.download(unsized).bytes_done), (None, 10**12)
        )
        for values in (("ready",), ("waiting", -1), ("waiting", 2**31), ("waiting", 0, 2**63)):
            with self.subTest(values=values), self.assertRaises(ValueError):
                DownloadProgress(*values)

    def test_a_list_names_the_same_wheels_for_ever(self):
        attempt, other = self.listed(), self.attempt()
        self.packages.join_download(other, ENV)
        # The order and a wheel named twice make no difference.
        self.assertEqual(self.list_for(other, wheels=[*WHEELS[::-1], WHEELS[0]]), {other})
        with self.assertRaisesRegex(ValueError, "other wheels"):
            self.list_for(other, wheels=WHEELS[:2])
        # Another list neither replaces an attempt's own, nor one of another Platform.
        self.assertEqual(self.list_for(attempt, list_sha256="2" * 64), frozenset())
        third = self.attempt()
        self.packages.join_download(third, ENV)
        self.assertEqual(self.list_for(third, platform_id=self.beta.id), frozenset())
        self.assertIsNone(self.download(third).list_sha256)
        # A lock without packages has an empty list.
        self.assertEqual(self.list_for(third, list_sha256="3" * 64, wheels=[]), {third})
        self.assertEqual(self.download(third).files, 0)

    def test_the_database_refuses_what_the_methods_never_write(self):
        attempt, open_one = self.listed(), self.listed()
        table = "attempt_package_downloads"
        self.packages.finish_downloads([attempt], reason="tls")
        for change in ("phase = 'waiting', reason = NULL, finished_at = NULL", "files_done = 1"):
            self.refused(
                f"{table}_final", f"UPDATE {table} SET {change} WHERE attempt_id = %s", attempt
            )
        for constraint, change in (
            ("list_immutable", "list_sha256 = NULL, files = NULL, bytes = NULL"),
            ("environment_id_immutable", f"environment_id = '{'f' * 64}'"),
            ("files", "files_done = 4"),
            ("bytes", "bytes_done = 301"),
            ("reason", "phase = 'failed', finished_at = now()"),
            ("finished", "phase = 'ready'"),
        ):
            self.refused(
                f"{table}_{constraint}",
                f"UPDATE {table} SET {change} WHERE attempt_id = %s",
                open_one,
            )
        unlisted = self.attempt()
        self.packages.join_download(unlisted, ENV)
        self.refused(
            f"{table}_listed",
            f"UPDATE {table} SET phase = 'downloading' WHERE attempt_id = %s",
            unlisted,
        )
        self.refused(
            f"{table}_list",
            f"UPDATE {table} SET list_sha256 = %s, files = 1 WHERE attempt_id = %s",
            "9" * 64,
            unlisted,
        )
        # Cleanup can't lose the list of a run that names it.
        self.refused(f"{table}_list", "DELETE FROM wheel_lists WHERE list_sha256 = %s", LIST)
        with self.assertRaises(psycopg.Error):
            self.conn.execute("UPDATE wheel_lists SET wheels = '{}'")
        for wheels in (["x"], [None], [WHEELS[0] + "\n"], ["a" * 64 + "," + "b" * 64 + "x"]):
            self.refused(
                "wheel_lists_wheels",
                "INSERT INTO wheel_lists (platform_id, list_sha256, wheels) VALUES (%s, %s, %s)",
                self.alpha.id,
                "4" * 64,
                wheels,
            )

    def test_reads_stay_in_the_project(self):
        attempt = self.listed()
        execution = self.execution_of(attempt)
        self.assertEqual(
            list(self.packages.downloads(execution, project_id=self.project)), [attempt]
        )
        self.assertEqual(self.packages.downloads(execution, project_id=self.other_project), {})

    def test_only_a_download_that_a_run_waits_for_now_is_active(self):
        waiting, cancelled, passed, ready, failed, none = (self.attempt() for _ in range(6))
        attempts = [waiting, cancelled, passed, ready, failed, none]

        def active(*wanted: int, project=self.project):
            return self.packages.active_downloads(wanted or attempts, project_id=project)

        self.assertEqual(active(), {})
        for attempt in attempts[:-1]:
            self.packages.join_download(attempt, ENV)
        self.assertEqual({d.phase for d in active().values()}, {"waiting"})
        self.assertEqual(sorted(active()), attempts[:-1])
        self.list_for(*attempts[:-1])
        for phase in ("downloading", "checking"):
            progress = DownloadProgress(phase, 1, 100)
            self.packages.keep_waiting(dict.fromkeys(attempts[:-1], progress))
            found = active(waiting)[waiting]
            self.assertEqual(
                (found.phase, found.files, found.files_done, found.bytes, found.bytes_done),
                (phase, 3, 1, 300, 100),
            )
        # Their rows stay open: only the attempts say that nobody waits.
        self.cancel(cancelled)
        self.registry.pass_sbatch_fence(passed)
        self.packages.finish_downloads([ready])
        self.packages.finish_downloads([failed], reason="internal")
        self.assertEqual(
            self.one(
                "SELECT count(*) FROM attempt_package_downloads "
                "WHERE finished_at IS NULL AND attempt_id = ANY(%s)",
                [cancelled, passed],
            )[0],
            2,
        )
        self.assertEqual(list(active()), [waiting])
        self.assertEqual(active(project=self.other_project), {})
        self.assertEqual(self.packages.active_downloads([], project_id=self.project), {})


class MarkTests(_PackagesBase):
    def test_a_mark_made_during_the_check_stays(self):
        self.listed()
        self.assertEqual(self.packages.mark_list(self.alpha.id, LIST), 3)
        noted = self.packages.marks(self.alpha.id, [WHEELS[0], "f" * 64])
        self.assertEqual(list(noted), [WHEELS[0]])
        self.assertEqual(self.packages.mark_list(self.alpha.id, LIST), 3)  # while it is checked
        self.assertFalse(self.packages.clear_mark(self.alpha.id, WHEELS[0], noted[WHEELS[0]]))
        again = self.packages.marks(self.alpha.id, WHEELS)
        self.assertGreater(again[WHEELS[0]], noted[WHEELS[0]])
        self.assertTrue(self.packages.clear_mark(self.alpha.id, WHEELS[0], again[WHEELS[0]]))
        self.assertEqual(set(self.packages.marks(self.alpha.id, WHEELS)), set(WHEELS[1:]))

    def test_a_number_is_never_used_again(self):
        self.listed()
        seen: set[int] = set()
        for _ in range(4):
            self.packages.mark_list(self.alpha.id, LIST)
            marks = self.packages.marks(self.alpha.id, WHEELS)
            self.assertFalse(seen & set(marks.values()))
            seen |= set(marks.values())
            for wheel, mark in marks.items():
                self.assertTrue(self.packages.clear_mark(self.alpha.id, wheel, mark))
        self.assertEqual(self.packages.marks(self.alpha.id, WHEELS), {})

    def test_marks_belong_to_one_platform(self):
        self.listed()
        self.packages.mark_list(self.alpha.id, LIST)
        self.assertEqual(self.packages.marks(self.beta.id, WHEELS), {})
        with self.assertRaises(LookupError):
            self.packages.mark_list(self.beta.id, LIST)

    def test_overlapping_lists_marked_at_once(self):
        self.listed()
        other = self.attempt()
        self.packages.join_download(other, ENV)
        self.list_for(other, list_sha256="2" * 64, wheels=[*WHEELS[1:], "0" * 64])
        errors: list[BaseException] = []

        def mark(name):
            try:
                for _ in range(20):
                    self.packages.mark_list(self.alpha.id, name)
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        threads = [threading.Thread(target=mark, args=(name,)) for name in (LIST, "2" * 64)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])


class StoreUseTests(_PackagesBase):
    """`wheel_use` and `list_use`: what the store's cleanup may take."""

    A, B, C = WHEELS

    def reach(self, attempt: int, status: str) -> None:
        """Takes an attempt that waits to this status, as the Controller would."""
        if status == "submitting":
            return
        if status == "unknown":
            self.registry.pass_sbatch_fence(attempt)
        elif status in ("submitted", "running", "succeeded"):
            self.registry.record_submission(attempt, 4000 + attempt)
        if status == "running":
            self.registry.record_running(attempt, ["gpu01"])
        elif status == "cancelled":
            self.cancel(attempt)  # Before `sbatch`, so this ends it.
        elif status != "submitted":
            self.registry.finish_attempt(attempt, status)
        found = self.registry.get_attempt(attempt)
        assert found is not None and found.status == status

    def used(self, hours: float, *attempts: int, download: float | None = None) -> None:
        """So long ago was the last sign of these attempts."""
        for table, column, ago in (
            ("execution_attempts", "id", hours),
            ("attempt_package_downloads", "attempt_id", hours if download is None else download),
        ):
            self.conn.execute(
                f"UPDATE {table} SET updated_at = now() - %s WHERE {column} = ANY(%s)",
                (timedelta(hours=ago), list(attempts)),
            )

    def old_list(self, name: str, wheels: list[str], hours: float = 100) -> None:
        """A list that no attempt has any more."""
        self.conn.execute(
            "INSERT INTO wheel_lists (platform_id, list_sha256, wheels, created_at) "
            "VALUES (%s, %s, %s, now() - %s)",
            (self.alpha.id, name, wheels, timedelta(hours=hours)),
        )

    def wheel(self, sha256: str | None = None):
        return self.packages.wheel_use(self.alpha.id, [sha256 or self.A])[sha256 or self.A]

    def hours(self, sha256: str | None = None) -> float:
        return round(self.wheel(sha256).idle / timedelta(hours=1), 1)

    def test_every_attempt_that_is_not_final_protects_its_wheels(self):
        for status in ("submitting", "submitted", "running", "unknown"):
            attempt = self.listed()
            self.reach(attempt, status)
            self.used(1000, attempt)
            with self.subTest(status):
                self.assertTrue(self.wheel().protected)
                self.assertTrue(self.packages.list_use(self.alpha.id, [LIST])[LIST].protected)
            self.registry.finish_attempt(attempt, "failed")
            self.assertFalse(self.wheel().protected)

    def test_a_final_attempt_protects_nothing(self):
        for status in ("succeeded", "failed", "cancelled"):
            attempt = self.listed()
            self.assertTrue(self.wheel().protected)
            self.reach(attempt, status)
            with self.subTest(status):
                self.assertFalse(self.wheel().protected)
                self.assertFalse(self.packages.list_use(self.alpha.id, [LIST])[LIST].protected)

    def test_the_end_of_the_download_says_nothing_about_the_run(self):
        """Its build still needs the wheels. And a row can stay open for ever."""
        building = self.listed()
        self.assertEqual(self.packages.finish_downloads([building]), {building})
        self.assertIsNotNone(self.download(building).finished_at)
        self.assertTrue(self.wheel().protected)
        self.reach(building, "failed")
        cancelled = self.listed()
        self.reach(cancelled, "cancelled")
        self.assertIsNone(self.download(cancelled).finished_at)
        self.assertFalse(self.wheel().protected)

    def test_a_second_attempt_of_a_run_protects_by_itself(self):
        """The first one is final. The second has its list before it looks into the store."""
        first = self.listed()
        self.reach(first, "failed")
        self.used(1000, first)
        self.assertFalse(self.wheel().protected)
        second = self.begin(self.execution_of(first)).id
        self.assertEqual(self.execution_of(second), self.execution_of(first))
        self.assertTrue(self.packages.join_download(second, ENV))
        # It has no list yet, so nobody can know what it needs.
        self.assertFalse(self.wheel().protected)
        self.assertEqual(self.list_for(second), {second})
        self.assertTrue(self.wheel().protected)
        self.reach(second, "failed")
        self.assertFalse(self.wheel().protected)

    def test_one_open_attempt_among_many_is_enough(self):
        attempts = [self.listed() for _ in range(3)]
        for attempt in attempts[:2]:
            self.reach(attempt, "failed")
        other = self.attempt()
        self.packages.join_download(other, ENV)
        self.list_for(other, list_sha256="2" * 64, wheels=[self.A])
        self.reach(attempts[2], "failed")
        # `B` is only in the first list, `A` also in the open run's.
        use = self.packages.wheel_use(self.alpha.id, WHEELS)
        self.assertEqual(
            {k: v.protected for k, v in use.items()}, {self.A: True, self.B: False, self.C: False}
        )

    def test_the_last_use_is_the_latest_sign_of_any_run(self):
        first, second = self.listed(), self.listed()
        self.conn.execute("ALTER TABLE wheel_lists DISABLE TRIGGER USER")
        self.addCleanup(self.conn.execute, "ALTER TABLE wheel_lists ENABLE TRIGGER USER")
        self.conn.execute("UPDATE wheel_lists SET created_at = now() - interval '500 hours'")
        for attempt in (first, second):
            self.reach(attempt, "failed")
        self.used(50, first)
        self.used(30, second)
        self.assertEqual(self.hours(), 30)
        self.used(20, second, download=90)
        self.assertEqual(self.hours(), 20)
        self.used(90, second, download=10)
        self.assertEqual(self.hours(), 10)
        self.used(900, first, second)
        self.assertEqual(self.hours(), 500)

    def test_the_latest_of_several_lists_counts(self):
        self.old_list("3" * 64, [self.A, self.B], hours=100)
        self.old_list("4" * 64, [self.A], hours=40)
        self.assertEqual((self.hours(self.A), self.hours(self.B)), (40, 100))

    def test_a_list_without_a_run_still_knows_its_wheels(self):
        self.old_list("3" * 64, [self.A])
        self.assertEqual((self.wheel().protected, self.hours()), (False, 100))
        self.assertEqual(self.packages.list_use(self.alpha.id, ["3" * 64, LIST]).keys(), {"3" * 64})

    def test_what_was_never_listed_on_this_platform_is_unknown(self):
        self.listed()
        self.assertEqual(self.packages.wheel_use(self.beta.id, WHEELS), {})
        self.assertEqual(self.packages.list_use(self.beta.id, [LIST]), {})
        unknown = "f" * 64
        self.assertEqual(self.packages.wheel_use(self.alpha.id, [unknown, self.B]).keys(), {self.B})
        # A list's hash is no wheel, and a wheel's no list.
        self.assertEqual(self.packages.wheel_use(self.alpha.id, [LIST]), {})
        self.assertEqual(self.packages.list_use(self.alpha.id, [self.A]), {})
        self.assertEqual(self.packages.wheel_use(self.alpha.id, []), {})

    def test_an_error_is_never_an_empty_answer(self):
        with self.assertRaises(ValueError):
            self.packages.wheel_use(self.alpha.id, [self.A, "../x"])
        self.conn.execute("ALTER TABLE attempt_package_downloads RENAME TO away")
        self.addCleanup(self.conn.execute, "ALTER TABLE away RENAME TO attempt_package_downloads")
        for ask, name in ((self.packages.wheel_use, self.A), (self.packages.list_use, LIST)):
            with self.assertRaises(DatabaseError):
                ask(self.alpha.id, [name])

    def test_whether_a_run_has_ended_since(self):
        def ended(seconds: float = 60, platform=None) -> bool:
            return self.packages.ended_since(platform or self.alpha.id, seconds)

        self.cancel(self.attempt())  # Without packages, it leaves no file.
        attempt = self.listed()
        self.assertFalse(ended())
        self.assertTrue(self.packages.finish_downloads([attempt], reason="no_progress"))
        self.assertFalse(ended())  # Its files are protected as long as it is open.
        self.cancel(attempt)
        self.assertFalse(self.packages.wheel_use(self.alpha.id, [self.A])[self.A].protected)
        self.assertEqual((ended(), ended(platform=self.beta.id)), (True, False))
        self.age(attempt)
        # An hour ago, and a minute more counts.
        self.assertEqual((ended(), ended(3500), ended(3550)), (False, False, True))

    def test_a_run_that_was_ending_already_counts(self):
        """Its last transaction began before the time that is asked about, and was committed
        after it. Until then its files were in use."""
        attempt = self.listed()
        with connect(self.url) as holder:
            holder.execute("BEGIN")
            holder.execute("SELECT 1 FROM execution_attempts WHERE id = %s FOR UPDATE", (attempt,))
            finish = self.when_blocked(holder, lambda: self.cancel(attempt))
            began = time.monotonic()
            self.assertTrue(self.packages.wheel_use(self.alpha.id, [self.A])[self.A].protected)
            holder.execute("COMMIT")
            finish()
        self.assertFalse(self.packages.wheel_use(self.alpha.id, [self.A])[self.A].protected)
        self.assertTrue(self.packages.ended_since(self.alpha.id, time.monotonic() - began))

    def test_each_reading_sees_what_was_committed_before_it(self):
        attempt = self.attempt()
        self.packages.join_download(attempt, ENV)
        self.old_list(LIST, WHEELS)
        with connect(self.url) as holder, holder.transaction():
            holder.execute(
                "UPDATE attempt_package_downloads SET list_sha256 = %s, files = 3 "
                "WHERE attempt_id = %s",
                (LIST, attempt),
            )
            self.assertFalse(self.wheel().protected)
        self.assertTrue(self.wheel().protected)


class SelectionTests(_PackagesBase):
    REFUSALS = (Refusal("demo", "1.0", "no_wheel"), Refusal("inner", None, "host", "x.example"))

    def link(self, attempt: int, **changes) -> int | None:
        values = {"architecture": "x86_64", "policy": POLICY, **changes}
        return self.packages.link_selection(attempt, ENV, **values)

    def result(self, attempt: int):
        return self.packages.selections(self.execution_of(attempt), project_id=self.project)[
            attempt
        ]

    def test_a_result_is_filled_in_once_for_every_linked_run(self):
        first, second = self.attempt(), self.attempt()
        check = self.link(first)
        assert check is not None
        self.assertEqual(self.link(second), check)
        self.assertEqual((self.result(first).result, self.result(first).refusals), ("unknown", ()))
        self.assertTrue(self.packages.claim_selection(check))
        self.assertFalse(self.packages.claim_selection(check))  # another Controller
        self.assertTrue(self.packages.decide_selection(check, self.REFUSALS))
        self.assertFalse(self.packages.decide_selection(check, ()))
        for attempt in (first, second):
            self.assertEqual(self.result(attempt).result, "refused")
            self.assertEqual(self.result(attempt).refusals, self.REFUSALS)
        self.assertIsNone(self.link(self.attempt()))  # decided: nothing is due
        self.refused(
            "environment_selections_final",
            "UPDATE environment_selections SET tried_at = now() WHERE id = %s",
            check,
        )

    def test_a_check_without_an_answer_is_due_again_after_a_day(self):
        attempt = self.attempt()
        check = self.link(attempt)
        assert check is not None
        self.packages.claim_selection(check)
        self.assertIsNone(self.link(self.attempt()))
        self.conn.execute("UPDATE environment_selections SET tried_at = now() - interval '25 h'")
        self.assertEqual(self.link(self.attempt()), check)
        self.assertTrue(self.packages.claim_selection(check))
        self.assertTrue(self.packages.decide_selection(check, ()))
        self.assertEqual(self.result(attempt).result, "supported")

    def test_another_policy_has_its_own_result_and_a_run_keeps_its_first(self):
        attempt = self.attempt()
        check = self.link(attempt)
        assert check is not None
        self.packages.decide_selection(check, ())
        other = self.link(self.attempt(), policy="0" * 64)
        self.assertNotIn(other, (None, check))
        self.assertNotEqual(self.link(self.attempt(), architecture="aarch64"), check)
        self.link(attempt, policy="0" * 64)
        self.assertEqual(self.result(attempt).result, "supported")

    def test_names_are_read_only_through_the_project(self):
        attempt = self.attempt()
        check = self.link(attempt)
        assert check is not None
        self.packages.decide_selection(check, self.REFUSALS)
        execution = self.execution_of(attempt)
        self.assertEqual(self.packages.selections(execution, project_id=self.other_project), {})
        columns = {
            row[0]
            for row in self.conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'environment_selections'"
            )
        }
        self.assertFalse({c for c in columns if "project" in c or "user" in c or "execution" in c})

    def test_unknown_attempts_and_bad_values_record_nothing(self):
        self.assertIsNone(self.link(10**9))
        attempt = self.attempt()
        for changes in ({"architecture": "x86 64"}, {"policy": "short"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.link(attempt, **changes)
        self.assertEqual(self.one("SELECT count(*) FROM environment_selections")[0], 0)


class EnvironmentUseTests(_PackagesBase):
    """What environment GC asks on a Platform with a package store."""

    def used(self, partition: Any = None, env: str = ENV) -> int:
        """An attempt of a run with this environment."""
        execution, _ = self.register(options={"environment_digest": f"sha256:{env}"})
        options = {}
        if partition is not None:
            options["partition"] = ResolvedOption.defaulted(partition, "platform")
        return self.begin(execution.execution_id, options=options).id

    def uses(self, *envs: str, policy: str = POLICY):
        return self.packages.environment_uses(self.alpha.id, envs or (ENV,), policy=policy)

    def propose(self, env: str = ENV, architecture: str = "x86_64", policy: str = POLICY):
        return self.packages.propose_selection(
            self.alpha.id, env, architecture=architecture, policy=policy
        )

    def test_every_partition_an_environment_was_used_on_is_named(self):
        self.used("gpu")
        self.used("gpu")
        self.used("cpu,big")
        self.assertEqual(self.uses()[ENV].partitions, {"gpu", "cpu,big"})
        self.used()  # Without a record of its partition.
        self.assertEqual(self.uses()[ENV].partitions, {"gpu", "cpu,big", None})
        self.used(7, env="d" * 64)
        self.assertEqual(self.uses("d" * 64)["d" * 64].partitions, {None})
        self.assertEqual(self.uses("f" * 64), {})
        self.assertEqual(self.packages.environment_uses(self.beta.id, [ENV], policy=POLICY), {})

    def test_only_results_of_todays_policy_count(self):
        self.used("gpu")
        old = self.propose(policy="0" * 64)
        assert old is not None
        self.packages.decide_selection(old, ())
        self.assertEqual((self.uses()[ENV].results, self.uses()[ENV].tried), ({}, {}))
        for architecture, refusals in (("x86_64", ()), ("aarch64", (Refusal("a", "1", "b"),))):
            check = self.propose(architecture=architecture)
            assert check is not None
            self.packages.decide_selection(check, refusals)
            self.assertIsNone(self.propose(architecture=architecture))
        self.assertEqual(self.uses()[ENV].results, {"x86_64": "supported", "aarch64": "refused"})
        self.assertEqual(self.uses(policy="0" * 64)[ENV].results, {"x86_64": "supported"})

    def test_only_results_of_this_platform_count(self):
        self.used("gpu")
        check = self.packages.propose_selection(
            self.beta.id, ENV, architecture="x86_64", policy=POLICY
        )
        assert check is not None
        self.packages.decide_selection(check, ())
        self.assertEqual(self.uses()[ENV].results, {})

    def test_a_check_for_no_run_is_the_same_as_for_one(self):
        attempt = self.used("gpu")
        check = self.propose()
        assert check is not None
        self.assertEqual(self.propose(), check)
        values = {"architecture": "x86_64", "policy": POLICY}
        self.assertEqual(self.packages.link_selection(attempt, ENV, **values), check)
        use = self.uses()[ENV]
        self.assertEqual((use.results, use.tried, use.waits), ({"x86_64": "unknown"}, {}, set()))
        self.assertTrue(self.packages.claim_selection(check))
        self.assertIsNone(self.propose())
        use = self.uses()[ENV]
        self.assertEqual((set(use.tried), use.waits), ({"x86_64"}, {"x86_64"}))
        self.conn.execute("UPDATE environment_selections SET tried_at = now() - interval '25 h'")
        self.assertEqual(self.propose(), check)
        use = self.uses()[ENV]
        self.assertEqual((set(use.tried), use.waits), ({"x86_64"}, set()))

    def test_bad_values_record_nothing(self):
        for changes in ({"architecture": "x86 64"}, {"policy": "short"}, {"env": "short"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.propose(**changes)
        self.assertEqual(self.one("SELECT count(*) FROM environment_selections")[0], 0)


class ScopeTests(_PackagesBase):
    def test_existing_operations_leave_the_tables_empty(self):
        attempt = self.attempt()
        self.assertTrue(self.registry.pass_sbatch_fence(attempt))
        with self.assertRaises(ExecutionNotFoundError):
            self.registry.request_cancel(
                self.execution_of(attempt), project_id=self.other_project, user_id=self.owner
            )
        for table in TABLES:
            self.assertEqual(self.one(f"SELECT count(*) FROM {table}")[0], 0, table)

    def test_the_migration_changes_no_existing_object(self):
        """Compared with 0052: only new tables, their sequences and functions."""
        from test_migration_chain import fingerprint

        from nest.db import load_migrations, upgrade

        before = self.database()
        with connect(before) as conn:
            upgrade(conn, load_migrations()[:52])
            old = fingerprint(conn)
            upgrade(conn, load_migrations()[:53])
            new = fingerprint(conn)
        for kind, objects in old.items():
            with self.subTest(kind=kind):
                self.assertEqual(set(objects) - set(new[kind]), set())
        added = {row[0] for row in set(new["columns"]) - set(old["columns"])}
        self.assertEqual(added, set(TABLES))
        self.assertTrue(
            {row[0] for row in set(new["triggers"]) - set(old["triggers"])} <= set(TABLES)
        )


class SharedPreparationTests(_PackagesBase):
    """The shared preparation, the download loop, the login-node script and this
    registry together. Only `curl` is a stand-in: it copies the wheel."""

    def test_two_runs_share_a_download_and_a_third_is_cancelled(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "tools").mkdir()
        (root / "fs").mkdir()
        (root / "wheel").write_bytes(DATA)
        curl = root / "tools" / "curl"
        curl.write_text(
            '#!/bin/bash\nwhile [[ "$1" != --output ]]; do shift; done\n'
            f'cat {root}/wheel > "$2"; printf 200\n'
        )
        curl.chmod(0o755)
        store = WheelStore(
            LocalShell(),
            str(root / "fs/store"),
            str(root / "work"),
            self.alpha.id,
            tools=f"{curl.parent}:{SYSTEM}",
        )
        wheel, slots = _wheel(), DownloadSlots(4)
        downloader = PackageDownloader(store, self.packages, self.alpha.id, Turns())
        shared = Preparations(
            lambda key, timeout: False,
            lambda files, architecture, principal: (wheel,),
            downloader,
            self.packages,
            self.alpha.id,
            slots,
        )
        self.addCleanup(shared.close)
        key = Key(ENV, "x86_64")
        attempts = [self.attempt() for _ in range(3)]
        self.cancel(attempts[2])
        members = [shared.join(key, (b"", b""), n, size=1) for n in ("alice", "bob", "carol")]
        for member, attempt in zip(members, attempts, strict=True):
            member.admitted(attempt)
        timer = threading.Thread(target=shared.serve)
        timer.start()
        first, second, cancelled = members
        build = first.wait(30)
        assert build is not None and build.list_sha256 is not None
        self.assertEqual(build.state, "build")
        self.assertTrue((root / "fs/store/lists" / build.list_sha256).exists())
        shared.tick()
        self.assertEqual(cancelled.wait(30), Outcome("lost"))
        for attempt in attempts[:2]:
            row = self.download(attempt)
            self.assertEqual(
                (row.phase, row.files_done, row.bytes_done, row.list_sha256),
                ("ready", 1, len(DATA), build.list_sha256),
            )
        self.assertEqual(
            self.packages.downloads(self.execution_of(attempts[2]), project_id=self.project), {}
        )
        self.assertEqual(slots.held(), 0)  # The download is over.
        first.built("ready")
        self.assertEqual(second.wait(30), Outcome("ready"))
        for member in members:
            member.leave()
        shared.close()
        timer.join(20)
        self.assertEqual(slots.held(), 0)

    def test_a_real_deadlock_is_tried_again_at_once(self):
        """Recovery updates the same rows in another order, and PostgreSQL ends the
        update of the waiting runs. The retry waits for recovery to end so it cannot
        meet another deadlock with the same transaction."""
        low, high = self.attempt(), self.attempt()
        name = self.one("SELECT current_database()")[0]
        # Whoever has waited this long looks for a deadlock and is ended by it.
        self.conn.execute(f"ALTER DATABASE \"{name}\" SET deadlock_timeout = '3s'")
        states: list[str | None] = []
        recovery_done = threading.Event()

        class Watched(PackageRegistry):
            def keep_waiting(self, waiting):
                try:
                    kept = super().keep_waiting(waiting)
                except DatabaseError as error:
                    states.append(error.sqlstate)
                    if error.sqlstate == "40P01" and not recovery_done.wait(10):
                        raise TimeoutError("recovery did not end before the retry") from None
                    raise
                states.append(None)
                return kept

        registry = Watched(self.open_database())
        shared = Preparations(
            lambda key, timeout: False,
            lambda files, architecture, principal: (),
            cast(PackageDownloader, None),  # Nothing is downloaded: no timer runs.
            registry,
            self.alpha.id,
            DownloadSlots(4),
        )
        self.addCleanup(shared.close)
        members = [shared.join(Key(ENV, "x86_64"), (b"", b""), n, size=1) for n in ("a", "b")]
        for member, attempt in zip(members, (low, high), strict=True):
            member.admitted(attempt)
        self.age(low, high)
        states.clear()
        update = "UPDATE execution_attempts SET error_message = error_message WHERE id = %s"
        with connect(self.url) as recovery:
            recovery.execute("SET deadlock_timeout = '60s'")
            try:
                with recovery.transaction():
                    recovery.execute(update, (high,))
                    finish = self.when_blocked(recovery, shared.tick)
                    recovery.execute(update, (low,))
            finally:
                recovery_done.set()
            finish()
        self.assertEqual(states, ["40P01", None])
        self.assertTrue(self.fresh(low) and self.fresh(high))
        self.assertEqual([member.wait(0) for member in members], [None, None])
        for member in members:
            member.leave()
