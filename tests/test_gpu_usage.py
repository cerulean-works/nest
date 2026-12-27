"""GPU-hours and CPU-hours from recorded Slurm accounting (#456, #460): `db.gpu_usage`.

Attempts are registered and finished through the real Execution Registry and their
accounting rows stored through `AccountingQueue.record`, as the collector stores
them, against a real PostgreSQL (see `postgres_fixture`). The end-to-end path,
from `sacct` on `FakeHpc` to the Console's answers, is in `test_console_usage.py`.
"""

import csv
import io
import unittest
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from typing import LiteralString, cast
from unittest import mock
from uuid import uuid4

from test_accounting import CONTROLLER_OWNED, NESTOP
from test_executions import OPS, _Base

from nest.auth.usage_api import _cell, admin_usage_csv, admin_usage_json
from nest.authz.policy import Principal
from nest.authz.usage import AdminUsage, Figures, UsageService, parse_range
from nest.backends.slurm import SlurmJobAccounting, parse_tres
from nest.db import gpu_usage as gpu_usage_module
from nest.db._transaction import audit_context, transaction
from nest.db.accounting import AccountingQueue
from nest.db.connection import DatabaseError
from nest.db.gpu_usage import (
    CpuUsage,
    Uncounted,
    UsageFilter,
    cpu_uncounted,
    cpu_usage,
    gpu_usage,
    snapshot,
    uncounted,
)

T0 = datetime(2026, 3, 1, tzinfo=UTC)


def hours(n: float) -> timedelta:
    return timedelta(hours=n)


class RangeParsingTests(unittest.TestCase):
    NOW = datetime(2026, 3, 31, 12, tzinfo=UTC)

    def test_defaults_to_the_last_30_days(self):
        self.assertEqual(
            parse_range(None, None, now=self.NOW), (self.NOW - timedelta(days=30), self.NOW)
        )

    def test_dates_are_midnight_utc_and_times_keep_their_offset(self):
        self.assertEqual(
            parse_range("2026-03-01", "2026-03-02T08:00:00+08:00"),
            (T0, datetime(2026, 3, 2, tzinfo=UTC)),
        )

    def test_malformed_empty_and_long_ranges_are_refused(self):
        for start, end in (
            ("2026-03-01T00:00:00", None),  # no offset
            ("March", None),
            ("2026-03-02", "2026-03-01"),
            ("2026-03-01", "2026-03-01"),
            ("2020-01-01", "2026-01-01"),
        ):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                parse_range(start, end, now=self.NOW)

    def test_the_filter_needs_aware_times(self):
        with self.assertRaises(ValueError):
            UsageFilter(datetime(2026, 1, 1), datetime(2026, 1, 2))


class CsvCellTests(unittest.TestCase):
    def test_a_cell_that_could_start_a_formula_is_quoted_and_controls_removed(self):
        for value, expected in (
            ("=1+1", "'=1+1"),
            ("  +1", "'  +1"),
            ("-2", "'-2"),
            ("@SUM(A1)", "'@SUM(A1)"),
            ("\t=1", "'=1"),
            ("\r@x", "'@x"),
            ("\n-x", "'-x"),
            ("\u3000\uff1dcmd", "'\u3000\uff1dcmd"),
            ("\uff0b1", "'\uff0b1"),
            ("\uff0d1", "'\uff0d1"),
            ("\uff20x", "'\uff20x"),
            ("\u200b\ufeff=x", "'\u200b\ufeff=x"),
            ("a\x00b\r\nc\x7f", "abc"),
            ("Ada Lovelace", "Ada Lovelace"),
            ("a=b", "a=b"),
            (1.5, 1.5),
        ):
            with self.subTest(value=value):
                self.assertEqual(_cell(value), expected)


class GpuUsageTests(_Base):
    def setUp(self):
        super().setUp()
        self.queue = AccountingQueue(self.db)
        self.job = 5000

    def attempt(self, *, user=None, project=None, beta=False, status="succeeded"):
        execution, _ = self.registry.register(
            project or self.project, user or self.owner, "execution", {"gpu": 1}
        )
        endpoint = self.B1 if beta else self.A1
        # Beta takes the owner's own HPC identity (Mode B); alpha the Controller's.
        own = {} if beta else {"authority": CONTROLLER_OWNED, "principal": NESTOP}
        attempt = self.begin(
            execution.execution_id, endpoint=endpoint, account="shared" if beta else "proj", **own
        )
        self.job += 1
        self.registry.record_submission(attempt.id, self.job)
        if status == "running":
            return attempt
        self.registry.finish_attempt(attempt.id, status)
        # Queued as the finishing transaction does for an attempt the Controller may
        # query (here whatever its authority, so either Platform can be counted).
        self.conn.execute(
            "INSERT INTO execution_attempt_accounting (attempt_id, platform_id, slurm_job_id) "
            "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (attempt.id, endpoint.platform_id, self.job),
        )
        return attempt

    def ran(self, tres: str | None, start: datetime | None, end: datetime | None, **kw):
        """An attempt Slurm recorded with `tres` allocated from `start` to `end`."""
        attempt = self.attempt(**kw)
        self.settle(attempt, self.job, tres, start, end)
        return attempt

    def settle(self, attempt, job: int, tres, start, end):
        """Records `attempt`'s accounting, as the collector does when Slurm reports it."""
        parsed = parse_tres(tres)
        self.assertTrue(
            self.queue.record(
                attempt.id,
                SlurmJobAccounting(
                    job_id=job,
                    state="COMPLETED",
                    submit_time=start,
                    start_time=start,
                    end_time=end,
                    alloc_tres=tres,
                    alloc_cpus=parsed.cpus,
                    alloc_memory_mb=parsed.memory_mb,
                    alloc_gpus=parsed.gpus,
                    gpu_type=parsed.gpu_type,
                    raw="",
                ),
            )
        )

    def usage(self, group_by=(), start=T0, end=T0 + timedelta(days=30), **filters):
        with transaction(self.db, None, "read GPU usage") as cursor:
            return gpu_usage(cursor, UsageFilter(start, end, **filters), group_by)

    def left_out(self, group_by=(), start=T0, end=T0 + timedelta(days=30), **filters):
        with transaction(self.db, None, "read GPU usage") as cursor:
            return uncounted(cursor, UsageFilter(start, end, **filters), group_by)

    def sql(self, statement: str, *params) -> None:
        """A change to an operator-managed row, named as the tests' operator."""
        with (
            self.conn.transaction(),
            self.conn.cursor() as cursor,
            audit_context(cursor, operator=OPS["operator"], reason=OPS["reason"]),
        ):
            cursor.execute(statement, params)

    def cpu(self, group_by=(), start=T0, end=T0 + timedelta(days=30), **filters):
        with transaction(self.db, None, "read CPU usage") as cursor:
            return cpu_usage(cursor, UsageFilter(start, end, **filters), group_by)

    def cpu_left(self, group_by=(), start=T0, end=T0 + timedelta(days=30), **filters):
        with transaction(self.db, None, "read CPU usage") as cursor:
            return cpu_uncounted(cursor, UsageFilter(start, end, **filters), group_by)

    def test_gpus_times_allocation_time_attributed_to_owner_and_project(self):
        # Two typed GPUs for 3 h; 8 GPUs over two nodes (AllocTRES counts the whole
        # allocation) for 30 min; a CPU-only job counts nothing.
        self.ran("cpu=8,gres/gpu:a100=2,gres/gpu=2,mem=16G,node=1", T0, T0 + hours(3))
        self.ran(
            "cpu=64,gres/gpu=8,mem=128G,node=2",
            T0 + hours(1),
            T0 + hours(1.5),
            user=self.other_user,
        )
        self.ran("cpu=4,mem=8G,node=1", T0, T0 + hours(10))
        [total] = self.usage()
        self.assertEqual(
            (total.gpu_seconds, total.attempts, total.gpu_hours), (6 * 3600 + 4 * 3600, 2, 10.0)
        )
        by_user = {u.user_id: (u.gpu_hours, u.attempts) for u in self.usage(("user",))}
        self.assertEqual(by_user, {self.owner: (6.0, 1), self.other_user: (4.0, 1)})
        [project] = self.usage(("project",))
        self.assertEqual((project.project_id, project.gpu_hours), (self.project, 10.0))

    def test_typed_gres_and_platform_group_and_filter(self):
        self.ran("cpu=1,gres/gpu:h100=1,gres/gpu:a100=1,mem=1G", T0, T0 + hours(1))
        self.ran("cpu=1,gres/gpu=4,mem=1G", T0, T0 + hours(1), beta=True)
        self.ran("cpu=1,gres/gpu:a100=1,gres/gpu=1", T0, T0 + hours(2))
        rows = {
            (u.platform_id, u.gpu_type): (u.gpu_hours, u.attempts)
            for u in self.usage(("platform", "gpu_type"))
        }
        # Two types in one job: each type its own GPUs. Untyped GPUs are `unknown`.
        self.assertEqual(
            rows,
            {
                (self.alpha.id, "a100"): (3.0, 2),
                (self.alpha.id, "h100"): (1.0, 1),
                (self.beta.id, "unknown"): (4.0, 1),
            },
        )
        [total] = self.usage()
        self.assertEqual((total.gpu_hours, total.attempts), (8.0, 3))
        # The types' rows add up to the total; the mixed job is one attempt in it.
        by_type = self.usage(("gpu_type",))
        self.assertEqual(sum(u.gpu_seconds for u in by_type), total.gpu_seconds)
        self.assertEqual(sum(u.primary_attempts for u in by_type), 3)
        [beta] = self.usage(platform_ids=[self.beta.id])
        self.assertEqual(beta.gpu_hours, 4.0)
        filtered = {
            kind: self.usage(gpu_types=[kind])[0].gpu_hours for kind in ("a100", "h100", "unknown")
        }
        self.assertEqual(filtered, {"a100": 3.0, "h100": 1.0, "unknown": 4.0})
        self.assertEqual(sum(filtered.values()), total.gpu_hours)
        [nothing] = self.usage(project_ids=[])
        self.assertEqual((nothing.gpu_seconds, nothing.attempts), (0, 0))

    def test_gpus_whose_type_the_record_does_not_tell_are_unknown(self):
        for tres in (
            "gres/gpu=4,gres/gpu:h100=1,gres/gpu:a100=1",  # two GPUs untyped
            "gres/gpu=1,gres/gpu:h100=1,gres/gpu:a100=1",  # typed counts exceed the total
            "gres/gpu=4,gres/gpu:h100=2",  # one type, two GPUs untyped
            "gres/gpu=4,gres/gpu:h100=0",  # a type named with no GPUs gets none
        ):
            self.ran(tres, T0, T0 + hours(1))
        rows = {u.gpu_type: u.gpu_hours for u in self.usage(("gpu_type",))}
        self.assertEqual(rows, {"h100": 3.0, "a100": 1.0, "unknown": 9.0})
        [total] = self.usage()
        self.assertEqual((total.gpu_hours, total.attempts), (13.0, 4))

    def test_a_mixed_type_job_is_one_attempt_in_total_and_one_in_each_type(self):
        self.ran("cpu=2,gres/gpu:a100=1,gres/gpu:h100=1", T0, T0 + hours(1))
        usage = UsageService(self.db).project_usage(
            Principal(self.owner, "browser"), self.project, T0, T0 + hours(2)
        )
        for figures in (usage.total, usage.own):
            self.assertEqual((figures.gpu_seconds, figures.attempts), (2 * 3600, 1))
            self.assertEqual(
                sorted((r.gpu_type, r.gpu_hours, r.attempts) for r in figures.breakdown),
                [("a100", 1.0, 1), ("h100", 1.0, 1)],
            )

    def test_the_inventorys_logical_type_wins_over_slurms_name(self):
        attempt = self.ran("cpu=1,gres/gpu:nvidia_a100=1", T0, T0 + hours(1))
        self.conn.execute(
            "UPDATE execution_attempt_accounting SET observed_gpu_type = 'a100', "
            "observed_inventory_version = 1 WHERE attempt_id = %s",
            (attempt.id,),
        )
        [row] = self.usage(("gpu_type",))
        self.assertEqual(row.gpu_type, "a100")

    def settle_mapped(self, tres: str, mapped: dict[str, str]):
        """An attempt recorded as the collector stores it with an inventory that maps
        each of `mapped`'s GRES names (#457)."""
        attempt = self.attempt()
        parsed = parse_tres(tres)
        self.assertTrue(
            self.queue.record(
                attempt.id,
                SlurmJobAccounting(
                    job_id=self.job,
                    state="COMPLETED",
                    submit_time=T0,
                    start_time=T0,
                    end_time=T0 + hours(1),
                    alloc_tres=tres,
                    alloc_gpus=parsed.gpus,
                    gpu_type=parsed.gpu_type,
                    raw="",
                ),
                observed_inventory_version=1,
                observed_gpu_types=mapped,
            )
        )
        return attempt

    def test_each_type_of_a_mixed_allocation_counts_under_its_inventory_type(self):
        self.settle_mapped(
            "cpu=2,gres/gpu:nvidia_a100=1,gres/gpu:nvidia_h100=2", {"nvidia_a100": "a100"}
        )
        rows = {(r.gpu_type, r.gpu_hours, r.attempts) for r in self.usage(("gpu_type",))}
        # The name the inventory does not map keeps Slurm's own.
        self.assertEqual(rows, {("a100", 1.0, 1), ("nvidia_h100", 2.0, 1)})
        [a100] = self.usage(gpu_types=["a100"])
        self.assertEqual(a100.gpu_hours, 1.0)
        self.assertEqual(self.usage(gpu_types=["nvidia_a100"])[0].gpu_seconds, 0)
        [total] = self.usage()
        self.assertEqual((total.gpu_hours, total.attempts), (3.0, 1))

    def test_two_gres_names_of_one_inventory_type_count_together(self):
        self.settle_mapped(
            "gres/gpu:h100_a=1,gres/gpu:h100_b=2", {"h100_a": "h100", "h100_b": "h100"}
        )
        [row] = self.usage(("gpu_type",))
        self.assertEqual((row.gpu_type, row.gpu_hours, row.attempts), ("h100", 3.0, 1))

    def test_a_mapping_is_stored_only_with_its_inventory_version(self):
        attempt = self.attempt()
        with self.assertRaises(ValueError):
            self.queue.record(
                attempt.id,
                SlurmJobAccounting(job_id=self.job, state="COMPLETED", raw=""),
                observed_gpu_types={"nvidia_a100": "a100"},
            )

    def test_each_allocation_is_clipped_to_the_range(self):
        # 2 GPUs from 23:00 to 01:00 across the end of March 1st.
        self.ran("gres/gpu=2", T0 + hours(23), T0 + hours(25))
        day = timedelta(days=1)
        [first] = self.usage(start=T0, end=T0 + day)
        [second] = self.usage(start=T0 + day, end=T0 + 2 * day)
        self.assertEqual((first.gpu_hours, second.gpu_hours), (2.0, 2.0))
        # Both ranges count the attempt: it ran in each.
        self.assertEqual((first.attempts, second.attempts), (1, 1))
        [before] = self.usage(start=T0 - day, end=T0)
        self.assertEqual(before.gpu_seconds, 0)
        [whole] = self.usage(start=T0, end=T0 + 2 * day)
        self.assertEqual(whole.gpu_hours, 4.0)

    def test_days_and_months_are_utc_periods_that_add_up(self):
        self.ran("gres/gpu=1", T0 - hours(2), T0 + hours(30))
        days = {u.period: u.gpu_hours for u in self.usage(("day",), start=T0 - hours(1))}
        self.assertEqual(
            days, {date(2026, 2, 28): 1.0, date(2026, 3, 1): 24.0, date(2026, 3, 2): 6.0}
        )
        months = {u.period: u.gpu_hours for u in self.usage(("month",), start=T0 - hours(1))}
        self.assertEqual(months, {date(2026, 2, 1): 1.0, date(2026, 3, 1): 30.0})
        with self.assertRaises(ValueError):
            self.usage(("day", "month"))
        with self.assertRaises(ValueError):
            self.usage(("account",))

    def test_running_pending_unavailable_and_incomplete_are_left_out_and_counted(self):
        self.ran("gres/gpu=1", T0, T0 + hours(1))
        self.attempt(status="running")
        self.attempt()  # pending
        gone = self.attempt()
        self.conn.execute(
            "UPDATE execution_attempt_accounting SET status = 'unavailable', settled_at = now() "
            "WHERE attempt_id = %s",
            (gone.id,),
        )
        self.ran("gres/gpu=4", T0, None)  # recorded, but no end
        self.ran(None, T0, T0 + hours(1))  # recorded, but no AllocTRES
        [total] = self.usage(start=T0, end=datetime.now(UTC) + hours(1))
        self.assertEqual(total.gpu_hours, 1.0)
        [left] = self.left_out(start=T0, end=datetime.now(UTC) + hours(1))
        self.assertEqual(left, Uncounted(running=1, pending=1, unavailable=1, incomplete=2))
        self.assertEqual(left.total, 5)
        # The settled ones count by when they became final: none before the range.
        [before] = self.left_out(start=T0 - timedelta(days=30), end=T0)
        self.assertEqual((before.pending, before.unavailable, before.incomplete), (0, 0, 0))
        [mine] = self.left_out(("user",), start=T0, end=datetime.now(UTC) + hours(1))
        self.assertEqual(mine.user_id, self.owner)
        self.assertEqual(self.left_out(("user",), user_ids=[self.other_user]), [])
        with self.assertRaises(ValueError):
            self.left_out(("gpu_type",))

    def backdate(self, attempt, submitted: datetime, finished: datetime | None = None, **set_):
        """Moves an attempt's submission (and end) into the past, which Nest never does."""
        self.conn.execute("ALTER TABLE execution_attempts DISABLE TRIGGER USER")
        try:
            self.conn.execute(
                "UPDATE execution_attempts SET submitted_at = %s, "
                "finished_at = COALESCE(%s, finished_at) WHERE id = %s",
                (submitted, finished, attempt.id),
            )
            for column, value in set_.items():
                self.conn.execute(
                    f"UPDATE execution_attempts SET {column} = %s WHERE id = %s",
                    (value, attempt.id),
                )
        finally:
            self.conn.execute("ALTER TABLE execution_attempts ENABLE TRIGGER USER")

    def test_an_attempt_left_out_is_flagged_in_every_range_it_may_have_run_in(self):
        november, december = T0 + timedelta(days=245), T0 + timedelta(days=275)
        # Ran from mid-November into December; its accounting is still pending, then gone.
        pending = self.attempt()
        self.backdate(pending, november + timedelta(days=14), december + timedelta(days=1))
        gone = self.attempt()
        self.backdate(gone, november + timedelta(days=14), december + timedelta(days=1))
        self.conn.execute(
            "UPDATE execution_attempt_accounting SET status = 'unavailable', settled_at = now() "
            "WHERE attempt_id = %s",
            (gone.id,),
        )
        for start, end in ((november, december), (december, december + timedelta(days=31))):
            with self.subTest(start=start):
                [left] = self.left_out(start=start, end=end)
                self.assertEqual((left.pending, left.unavailable), (1, 1))
        [before] = self.left_out(start=november - timedelta(days=30), end=november)
        self.assertEqual(before.total, 0)

    def test_an_attempt_left_out_counts_in_each_day_and_month_it_may_have_run_in(self):
        pending = self.attempt()
        # Submitted on March 1st at 20:00 and seen ending on March 3rd at 02:00.
        self.backdate(pending, T0 + hours(20), T0 + hours(50))
        days = {
            u.period: u.pending
            for u in self.left_out(("day",), start=T0, end=T0 + timedelta(days=5))
        }
        self.assertEqual(days, {date(2026, 3, 1): 1, date(2026, 3, 2): 1, date(2026, 3, 3): 1})
        months = self.left_out(("month", "user"), start=T0 - hours(1), end=T0 + timedelta(days=5))
        self.assertEqual(
            [(u.period, u.user_id, u.pending) for u in months],
            [(date(2026, 3, 1), self.owner, 1)],
        )
        # Clipped to the range: nothing in a day the range leaves out.
        clipped = self.left_out(("day",), start=T0 + hours(30), end=T0 + hours(40))
        self.assertEqual([(u.period, u.pending) for u in clipped], [(date(2026, 3, 2), 1)])
        with self.assertRaises(ValueError):
            self.left_out(("day", "month"))

    def test_the_time_range_reads_can_use_their_indexes(self):
        def plan(where: LiteralString, *params) -> str:
            with self.db.connection() as conn:
                conn.execute("SET enable_seqscan = off")
                rows = conn.execute(
                    "EXPLAIN SELECT attempt_id FROM execution_attempt_accounting acc WHERE "
                    + where,
                    params,
                ).fetchall()
            return "\n".join(row[0] for row in rows)

        span = "acc.status = 'recorded' AND acc.start_time < %s AND acc.end_time > %s"
        self.assertIn("accounting_recorded_span", plan(span, T0 + hours(1), T0))
        unsettled = "acc.status IN ('pending', 'unavailable')"
        self.assertIn("accounting_unsettled", plan(unsettled))
        incomplete = "acc.status = 'recorded' AND " + gpu_usage_module._INCOMPLETE
        self.assertIn("accounting_incomplete", plan(incomplete))

    def test_an_unknown_attempt_with_a_job_is_left_out_and_counted(self):
        live = self.attempt(status="running")
        self.backdate(live, T0, status="unknown")
        [left] = self.left_out(start=T0, end=T0 + timedelta(days=1))
        self.assertEqual(left.running, 1)
        # Still live: flagged in every later range too.
        [later] = self.left_out(start=datetime.now(UTC), end=datetime.now(UTC) + hours(1))
        self.assertEqual(later.running, 1)

    def test_a_skewed_or_unreadable_record_is_incomplete_not_lost(self):
        self.ran("gres/gpu=2", T0 + hours(2), T0 + hours(1))  # ends before it starts
        self.ran("cpu=1,gres/gpu:a100=x", T0, T0 + hours(1))  # GPUs Nest can't read
        self.ran("cpu=1,mem=1G", T0, T0 + hours(1))  # no GPU at all: nothing to flag
        [total] = self.usage(end=datetime.now(UTC) + hours(1))
        self.assertEqual(total.gpu_seconds, 0)
        [left] = self.left_out(end=datetime.now(UTC) + hours(1))
        self.assertEqual(left.incomplete, 2)

    def test_a_failed_or_cancelled_attempt_still_used_its_gpus(self):
        self.ran("gres/gpu=1", T0, T0 + hours(1), status="failed")
        self.ran("gres/gpu=1", T0, T0 + hours(2), status="cancelled")
        [total] = self.usage()
        self.assertEqual(total.gpu_hours, 3.0)

    def test_one_snapshot_counts_an_attempt_settled_between_reads_once(self):
        pending = self.attempt()
        job = self.job
        end = datetime.now(UTC) + hours(1)
        with transaction(self.db, None, "read GPU usage") as cursor:
            snapshot(cursor)
            [counted] = gpu_usage(cursor, UsageFilter(T0, end))
            # The collector settles it between the two reads.
            self.settle(pending, job, "gres/gpu=1", T0, T0 + hours(1))
            [left] = uncounted(cursor, UsageFilter(T0, end))
        self.assertEqual((counted.gpu_seconds, left.pending), (0, 1))
        [counted] = self.usage(end=end)
        [left] = self.left_out(end=end)
        self.assertEqual((counted.gpu_hours, left.pending), (1.0, 0))

    def settled_between_reads(self, pending, job):
        """Patches the left-out read to settle `pending` first, as the collector may."""
        real = gpu_usage_module.uncounted

        def settling(*args, **kwargs):
            if self.conn.execute(
                "SELECT status FROM execution_attempt_accounting WHERE attempt_id = %s",
                (pending.id,),
            ).fetchone() == ("pending",):
                self.settle(pending, job, "gres/gpu=1", T0, T0 + hours(1))
            return real(*args, **kwargs)

        return mock.patch.object(gpu_usage_module, "uncounted", settling)

    def test_every_view_counts_an_attempt_settled_mid_request_once(self):
        service = UsageService(self.db)
        owner = Principal(self.owner, "browser")
        end = datetime.now(UTC) + hours(1)
        # Each read settles a new pending attempt between its two reads; the one
        # before it was settled by the previous read.
        for view, expected in (("own", (0.0, 1)), ("project", (1.0, 1))):
            with self.subTest(view=view):
                pending = self.attempt()
                with self.settled_between_reads(pending, self.job):
                    if view == "own":
                        figures = service.own_usage(owner, T0, end).own
                    else:
                        figures = service.project_usage(owner, self.project, T0, end).total
                # Left out (not lost) in the snapshot the read began with.
                self.assertEqual((figures.gpu_seconds / 3600, figures.uncounted.pending), expected)

    def test_own_usage_flags_unsettled_work_in_a_project_one_left(self):
        self.projects.add_member(self.project, self.other_user, "member")
        self.attempt(user=self.other_user)  # pending
        self.projects.remove_member(self.project, self.other_user)
        usage = UsageService(self.db).own_usage(
            Principal(self.other_user, "browser"), T0, datetime.now(UTC) + hours(1)
        )
        self.assertEqual(usage.projects, [])
        self.assertEqual((usage.own.gpu_seconds, usage.own.uncounted.pending), (0, 1))
        self.assertEqual((usage.elsewhere.gpu_seconds, usage.elsewhere.uncounted.pending), (0, 1))

    # CPU-hours next to the GPU-hours: `db.gpu_usage.cpu_usage` and `cpu_uncounted`.

    def test_cpus_times_allocation_time_for_every_recorded_attempt_with_or_without_gpus(self):
        # 8 CPUs and 2 GPUs for an hour; 4 CPUs and no GPU for ten hours; 0 CPUs for an hour.
        self.ran("cpu=8,gres/gpu=2,mem=16G,node=1", T0, T0 + hours(1))
        self.ran("cpu=4,mem=8G,node=1", T0, T0 + hours(10), user=self.other_user)
        self.ran("cpu=0,mem=1G,node=1", T0, T0 + hours(1))
        [total] = self.cpu()
        self.assertEqual((total.cpu_seconds, total.cpu_hours, total.attempts), (48 * 3600, 48.0, 3))
        [gpus] = self.usage()
        self.assertEqual((gpus.gpu_hours, gpus.attempts), (2.0, 1))
        self.assertEqual(
            {u.user_id: (u.cpu_hours, u.attempts) for u in self.cpu(("user",))},
            {self.owner: (8.0, 2), self.other_user: (40.0, 1)},
        )
        [project] = self.cpu(("project",))
        self.assertEqual((project.project_id, project.cpu_hours), (self.project, 48.0))
        with self.assertRaises(ValueError):
            self.cpu(("gpu_type",))

    def test_cpu_hours_are_clipped_to_the_range_and_add_up_over_periods(self):
        # 2 CPUs from 23:00 to 01:00 across the end of March 1st.
        self.ran("cpu=2,mem=1G,node=1", T0 + hours(23), T0 + hours(25))
        day = timedelta(days=1)
        [first] = self.cpu(start=T0, end=T0 + day)
        [second] = self.cpu(start=T0 + day, end=T0 + 2 * day)
        self.assertEqual((first.cpu_hours, second.cpu_hours), (2.0, 2.0))
        self.assertEqual((first.attempts, second.attempts), (1, 1))
        [whole] = self.cpu(start=T0, end=T0 + 2 * day)
        self.assertEqual(whole.cpu_hours, 4.0)
        [before] = self.cpu(start=T0 - day, end=T0)
        self.assertEqual(before.cpu_seconds, 0)
        days = {u.period: u.cpu_hours for u in self.cpu(("day",), start=T0)}
        self.assertEqual(days, {date(2026, 3, 1): 2.0, date(2026, 3, 2): 2.0})
        months = {u.period: u.cpu_hours for u in self.cpu(("month",), start=T0)}
        self.assertEqual(months, {date(2026, 3, 1): 4.0})

    def test_cpu_hours_are_grouped_and_filtered_by_platform(self):
        self.ran("cpu=4,mem=1G,node=1", T0, T0 + hours(1))
        self.ran("cpu=6,mem=1G,node=1", T0, T0 + hours(1), beta=True)
        [alpha] = self.cpu(("platform",), platform_ids=[self.A1.platform_id])
        self.assertEqual((alpha.platform_id, alpha.cpu_hours), (self.A1.platform_id, 4.0))
        [beta] = self.cpu(("platform",), platform_ids=[self.B1.platform_id])
        self.assertEqual((beta.platform_id, beta.cpu_hours), (self.B1.platform_id, 6.0))

    def test_an_attempt_without_a_record_is_left_out_with_its_reason(self):
        self.ran("cpu=4,mem=1G,node=1", T0, T0 + hours(1))
        self.attempt(status="running")
        self.attempt()  # pending
        gone = self.attempt()
        self.conn.execute(
            "UPDATE execution_attempt_accounting SET status = 'unavailable', settled_at = now() "
            "WHERE attempt_id = %s",
            (gone.id,),
        )
        end = datetime.now(UTC) + hours(1)
        [total] = self.cpu(start=T0, end=end)
        self.assertEqual((total.cpu_hours, total.attempts), (4.0, 1))
        [left] = self.cpu_left(start=T0, end=end)
        self.assertEqual(
            (left.running, left.pending, left.unavailable, left.incomplete), (1, 1, 1, 0)
        )
        self.assertEqual(left.total, 3)
        # The settled ones count by when they became final: none before the range.
        [before] = self.cpu_left(start=T0 - timedelta(days=30), end=T0)
        self.assertEqual(before.total, 0)
        [mine] = self.cpu_left(("user",), start=T0, end=end, user_ids=[self.owner])
        self.assertEqual((mine.user_id, mine.total), (self.owner, 3))
        with self.assertRaises(ValueError):
            self.cpu_left(("gpu_type",))

    def test_a_row_without_cpus_or_without_times_is_incomplete_not_zero(self):
        self.ran("gres/gpu=2", T0, T0 + hours(1))  # no `cpu=`: GPU-hours counted
        self.ran("gres/gpu=3", T0 + hours(1), T0 + hours(2))  # the same, once more
        self.ran("cpu=8,mem=1G,node=1", T0, None)  # no end: neither figure
        self.ran("cpu=1,gres/gpu:a100=x", T0, T0 + hours(1))  # GPUs Nest can't read
        self.ran("cpu=4,gres/gpu=1", T0 + hours(2), T0 + hours(1))  # ends before it starts
        end = datetime.now(UTC) + hours(1)
        [cpu] = self.cpu(end=end)
        self.assertEqual((cpu.cpu_hours, cpu.attempts), (1.0, 1))
        # Two rows without `cpu=` are left out of the CPU-hours only; the one with
        # GPUs Nest can't read, of the GPU-hours only; so the two counts differ.
        [left] = self.cpu_left(end=end)
        self.assertEqual(
            (left.running, left.pending, left.unavailable, left.incomplete), (0, 0, 0, 4)
        )
        [gpu] = self.usage(end=end)
        self.assertEqual((gpu.gpu_hours, gpu.attempts), (5.0, 2))
        [gpu_left] = self.left_out(end=end)
        self.assertEqual(gpu_left.incomplete, 3)

    def test_a_platform_with_no_gpu_has_cpu_hours_and_no_gpu_hours(self):
        self.ran("cpu=16,mem=8G,node=1", T0, T0 + hours(2), beta=True)
        self.sql("UPDATE hpc_platforms SET gpu = 'none' WHERE id = %s", self.B1.platform_id)
        [gpus] = self.usage()
        self.assertEqual((gpus.gpu_seconds, gpus.attempts), (0, 0))
        [by_platform] = self.cpu(("platform",))
        self.assertEqual(
            (by_platform.platform_id, by_platform.cpu_hours, by_platform.attempts),
            (self.B1.platform_id, 32.0, 1),
        )
        self.assertIsInstance(by_platform, CpuUsage)


class ReadSnapshotRetryTests(unittest.TestCase):
    """`read_snapshot` runs a read again, a bounded number of times, only when a
    concurrent change made it fail to serialize (#458 follow-up)."""

    def attempt(self, failures: int, sqlstate: str = "40001"):
        cursors: list[mock.Mock] = []

        def read(cursor):
            cursors.append(cursor)
            if len(cursors) <= failures:
                error = DatabaseError("Cannot read: could not serialize access")
                error.sqlstate = sqlstate
                raise error
            return "answer"

        @contextmanager
        def fake_transaction(database, conn, what):
            yield mock.Mock()

        database = mock.Mock()
        database.connection.side_effect = lambda: nullcontext(mock.Mock())
        with mock.patch.object(gpu_usage_module, "transaction", fake_transaction):
            try:
                return gpu_usage_module.read_snapshot(database, "read", read), cursors
            except DatabaseError:
                return None, cursors

    def test_a_serialization_failure_is_retried_in_a_fresh_snapshot(self):
        answer, cursors = self.attempt(2)
        self.assertEqual((answer, len(cursors)), ("answer", 3))
        for cursor in cursors:
            cursor.execute.assert_any_call("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")

    def test_retries_are_bounded(self):
        answer, cursors = self.attempt(gpu_usage_module.SNAPSHOT_ATTEMPTS)
        self.assertIsNone(answer)
        self.assertEqual(len(cursors), gpu_usage_module.SNAPSHOT_ATTEMPTS)

    def test_any_other_error_is_not_retried(self):
        answer, cursors = self.attempt(1, sqlstate="42P01")
        self.assertIsNone(answer)
        self.assertEqual(len(cursors), 1)


class AdminExportTests(unittest.TestCase):
    """The administrator's JSON and CSV for a pair the GPU-hours know nothing of."""

    def usage(self, *, cpu_pairs=(), cpu_left_out=()):
        project, principal, platform = uuid4(), uuid4(), uuid4()
        return AdminUsage(
            T0,
            T0 + timedelta(days=1),
            Figures(),
            [],
            [],
            [],
            [],
            {project: ("alpha", False)},
            {},
            {platform: ("nano", "Nano")},
            cpu_pairs=[
                CpuUsage(
                    cpu_seconds=pair[0],
                    attempts=pair[1],
                    service_principal_id=principal,
                    project_id=project,
                    platform_id=platform,
                )
                for pair in cpu_pairs
            ],
            cpu_left_out=[
                Uncounted(incomplete=left, service_principal_id=principal, project_id=project)
                for left in cpu_left_out
            ],
        )

    def test_a_pair_with_cpu_hours_and_no_gpu_hours_is_in_the_json_and_the_csv(self):
        # Only the CPU rows know this pair: the GPU rows have none for it.
        usage = self.usage(cpu_pairs=[(3600, 1)])
        pairs = cast(list[dict[str, object]], admin_usage_json(usage)["pairs"])
        [pair] = pairs
        self.assertEqual(
            (pair["gpu_hours"], pair["cpu_hours"], pair["cpu_seconds"], pair["cpu_attempts"]),
            (0.0, 1.0, 3600, 1),
        )
        [row] = list(csv.DictReader(io.StringIO(admin_usage_csv(usage))))
        self.assertEqual(
            (row["owner_kind"], row["platform"], row["gpu_hours"], row["cpu_hours"]),
            # On the row without a Platform and GPU type, where the CPU-hours are.
            ("service", "", "", "1.0"),
        )

    def test_a_pair_left_out_of_the_cpu_hours_only_is_in_the_csv(self):
        [row] = list(csv.DictReader(io.StringIO(admin_usage_csv(self.usage(cpu_left_out=[1])))))
        self.assertEqual((row["cpu_hours"], row["cpu_uncounted_incomplete"]), ("0.0", "1"))

    def test_an_owner_known_to_the_cpu_hours_only_is_in_the_json_and_the_csv(self):
        # Four owners of one Project, none with GPU-hours: a User and a service
        # principal by their CPU-hours, and a User and a service principal by
        # the attempts left out of the CPU-hours. This fails if the pairs are
        # chosen from the GPU figures alone, and if a pair left out of the
        # CPU-hours gets no row in the CSV.
        project, platform = uuid4(), uuid4()
        user_hours, user_left, principal_hours, principal_left = (uuid4() for _ in range(4))
        counted = [
            CpuUsage(
                cpu_seconds=seconds,
                attempts=attempts,
                user_id=user,
                service_principal_id=principal,
                project_id=project,
                platform_id=platform,
            )
            for user, principal, seconds, attempts in (
                (user_hours, None, 3600, 1),
                (None, principal_hours, 7200, 2),
            )
        ]
        left_out = [
            Uncounted(
                incomplete=left, user_id=user, service_principal_id=principal, project_id=project
            )
            for user, principal, left in ((user_left, None, 1), (None, principal_left, 2))
        ]
        usage = AdminUsage(
            T0,
            T0 + timedelta(days=1),
            Figures(),
            [],
            [],
            [],
            [],
            {project: ("alpha", False)},
            {},
            {platform: ("nano", "Nano")},
            cpu_pairs=counted,
            cpu_left_out=left_out,
        )
        owners = {str(o) for o in (user_hours, principal_hours, user_left, principal_left)}

        def owner(figure: dict[str, object]) -> str:
            return str(figure["user_id"] or figure["service_principal_id"])

        pairs = cast(list[dict[str, object]], admin_usage_json(usage)["pairs"])
        self.assertEqual({owner(p) for p in pairs}, owners)
        self.assertEqual(
            {
                owner(p): (
                    p["gpu_hours"],
                    p["cpu_hours"],
                    p["cpu_seconds"],
                    p["cpu_attempts"],
                    cast(dict[str, int], p["cpu_uncounted"])["incomplete"],
                )
                for p in pairs
            },
            {
                str(user_hours): (0.0, 1.0, 3600, 1, 0),
                str(principal_hours): (0.0, 2.0, 7200, 2, 0),
                str(user_left): (0.0, 0.0, 0, 0, 1),
                str(principal_left): (0.0, 0.0, 0, 0, 2),
            },
        )
        rows = {
            row["user_id"]: row
            for row in csv.DictReader(io.StringIO(admin_usage_csv(usage)))
            if row["gpu_type"] == ""
        }
        self.assertEqual(set(rows), owners)
        self.assertEqual(
            {
                name: (
                    row["owner_kind"],
                    row["gpu_hours"],
                    row["cpu_hours"],
                    row["cpu_seconds"],
                    row["cpu_attempts"],
                    row["cpu_uncounted_incomplete"],
                )
                for name, row in rows.items()
            },
            {
                str(user_hours): ("user", "", "1.0", "3600", "1", "0"),
                str(principal_hours): ("service", "", "2.0", "7200", "2", "0"),
                str(user_left): ("user", "", "0.0", "0", "0", "1"),
                str(principal_left): ("service", "", "0.0", "0", "0", "2"),
            },
        )

    def test_each_service_principal_is_left_out_by_its_own_attempts(self):
        # Two service principals of one Project have no User, so the owner's half of
        # the key is empty for both; the principal tells them apart.
        principal, other, project, platform = uuid4(), uuid4(), uuid4(), uuid4()
        usage = AdminUsage(
            T0,
            T0 + timedelta(days=1),
            Figures(),
            [],
            [],
            [],
            [],
            {project: ("alpha", False)},
            {},
            {platform: ("nano", "Nano")},
            cpu_pairs=[
                CpuUsage(
                    cpu_seconds=60,
                    attempts=1,
                    service_principal_id=p,
                    project_id=project,
                    platform_id=platform,
                )
                for p in (principal, other)
            ],
            cpu_left_out=[
                Uncounted(incomplete=left, service_principal_id=p, project_id=project)
                for p, left in ((principal, 1), (other, 2))
            ],
        )
        rows = {
            row["user_id"]: (row["cpu_hours"], row["cpu_uncounted_incomplete"])
            for row in csv.DictReader(io.StringIO(admin_usage_csv(usage)))
        }
        # 60 CPU-seconds is 0.017 hours.
        self.assertEqual(rows, {str(principal): ("0.017", "1"), str(other): ("0.017", "2")})
