"""Slurm accounting per attempt via a batched, durable queue (#263).

The parsers and the batch query run without a database, against a scripted
transport. The queue and collector run against a real PostgreSQL (see
`postgres_fixture`) with a recording stand-in for the Slurm backend, so the number
of `sacct` calls can be asserted exactly. The Console and `GetExecution` views
run end to end against `FakeHpc` in `test_console_executions.py`.
"""

import math
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast

from test_executions import USER_OWNED, _Base
from test_transport import FakeTransport, _config

from nest.accounting import REQUEUE_GAP, SUBMIT_SKEW, AccountingCollector, matching_record
from nest.backends.slurm import (
    SlurmBackend,
    SlurmJobAccounting,
    parse_cpu_time,
    parse_size,
    parse_slurm_time,
    parse_tres,
)
from nest.backends.transport import CommandResult
from nest.db import AuthorityPin, HPCPrincipal
from nest.db.accounting import AccountingQueue, QueuedJob
from nest.errors import SSHTimeoutError
from nest.gpu_types import parse_inventory

FINISHED = datetime(2026, 1, 1, 0, 0, 6, tzinfo=UTC)
# What the Controller may query with its own credentials: Mode A, its own UNIX
# identity (no binding), controller_owned (see RegistryAdmission.operable).
CONTROLLER_OWNED = AuthorityPin("controller_owned", 1, 1)
NESTOP = HPCPrincipal("nestop")
SUBMISSION_LIMIT = timedelta(seconds=1800 + 4 * 60 + 300)


class ParseTests(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(parse_size("2048K"), 2048 * 1024)
        self.assertEqual(parse_size("1.5G"), int(1.5 * 1024**3))
        self.assertEqual(parse_size("123"), 123)
        self.assertEqual(parse_size("16", "M"), 16 * 1024**2)
        for unset in ("", None, "n/a", "12Q", "-1K"):
            with self.subTest(value=unset):
                self.assertIsNone(parse_size(unset))

    def test_cpu_times(self):
        self.assertEqual(parse_cpu_time("00:01.500"), 1.5)
        self.assertEqual(parse_cpu_time("02:03"), 123)
        self.assertEqual(parse_cpu_time("01:02:03"), 3723)
        self.assertEqual(parse_cpu_time("1-00:00:01"), 86401)
        for unset in ("", None, "Unknown", "1:2:3:4"):
            with self.subTest(value=unset):
                self.assertIsNone(parse_cpu_time(unset))

    def test_times_are_utc_and_unknown_is_none(self):
        self.assertEqual(parse_slurm_time("2026-01-01T00:00:06"), FINISHED)
        for unset in ("Unknown", "None", "", None):
            with self.subTest(value=unset):
                self.assertIsNone(parse_slurm_time(unset))

    def test_tres_counts_and_gpu_type(self):
        tres = parse_tres("billing=4,cpu=4,gres/gpu:a100=2,gres/gpu=2,mem=16G,node=1")
        self.assertEqual(
            (tres.cpus, tres.memory_mb, tres.gpus, tres.gpu_type), (4, 16384, 2, "a100")
        )
        # Only typed entries: their sum is the count.
        typed = parse_tres("cpu=1,gres/gpu:h100=1,gres/gpu:a100=1,mem=512M")
        self.assertEqual((typed.gpus, typed.gpu_type, typed.memory_mb), (2, "h100", 512))
        # Nothing reported is nothing assumed.
        self.assertEqual(parse_tres(None), parse_tres(""))
        self.assertIsNone(parse_tres("cpu=1").gpus)


SACCT = (
    "41|COMPLETED|0:0|2026-01-01T00:00:00|2026-01-01T00:00:05|2026-01-01T00:00:06|1|acct|alice|"
    "gpu01|cpu=4,gres/gpu:a100=1,gres/gpu=1,mem=8G,node=1|00:03.000|\n"
    "41.batch|COMPLETED|0:0|2026-01-01T00:00:00|2026-01-01T00:00:05|2026-01-01T00:00:06|1|acct|"
    "alice|gpu01|cpu=4,mem=8G,node=1|00:02.000|1024K\n"
    "41.0|COMPLETED|0:0|2026-01-01T00:00:00|2026-01-01T00:00:05|2026-01-01T00:00:06|1|acct|"
    "alice|gpu01|cpu=4,mem=8G,node=1|00:01.000|4096K\n"
    "42|RUNNING|0:0|2026-01-01T00:00:00|2026-01-01T00:00:05|Unknown|1|acct|alice|gpu02|"
    "cpu=1,node=1||\n"
    "99|COMPLETED|0:0|||||||||\n"
)


class BatchQueryTests(unittest.TestCase):
    def backend(self, handler):
        return SlurmBackend(_config(), FakeTransport(handler))

    def test_one_call_names_every_job_and_reads_steps(self):
        backend = self.backend(lambda command: CommandResult(0, SACCT.encode()))
        records = backend.accounting_batch([43, 41, 42, 41])
        [command] = backend.transport.commands
        # One sacct call, steps included (no -X), times in UTC.
        self.assertIn("TZ=UTC sacct -n -P -D --jobs=41,42,43 ", command)
        self.assertNotIn(" -X", command)
        # 43 was not reported: absent, never zero. 99 was not asked for: ignored.
        self.assertEqual(sorted(records), [41, 42])
        [done] = records[41]
        self.assertTrue(done.final)
        self.assertEqual(
            (done.state, done.exit_code, done.elapsed_seconds), ("COMPLETED", "0:0", 1)
        )
        self.assertEqual(done.start_time, FINISHED - timedelta(seconds=1))
        self.assertEqual((done.alloc_cpus, done.alloc_memory_mb), (4, 8192))
        self.assertEqual((done.alloc_gpus, done.gpu_type), (1, "a100"))
        self.assertEqual(done.total_cpu_seconds, 3.0)
        # The largest MaxRSS of its steps.
        self.assertEqual(done.max_rss_bytes, 4096 * 1024)
        self.assertEqual(done.raw.count("\n"), 2)
        self.assertTrue(done.raw.startswith("41|"))
        # Still running: reported, but not final.
        self.assertFalse(records[42][0].final)
        self.assertIsNone(records[42][0].max_rss_bytes)

    def test_a_reused_or_requeued_id_keeps_each_record_with_its_own_steps(self):
        output = (
            "7|COMPLETED|0:0|2020-05-01T00:00:00|2020-05-01T00:00:01|2020-05-01T00:00:09|8|old|"
            "bob|n1|cpu=1,node=1|00:01.000|\n"
            "7.batch|COMPLETED|0:0||||||||||9999K\n"
            "7|COMPLETED|0:0|2026-01-01T00:00:00|2026-01-01T00:00:05|2026-01-01T00:00:06|1|acct|"
            "alice|n2|cpu=2,node=1|00:00.500|\n"
            "7.batch|COMPLETED|0:0||||||||||1K\n"
        )
        backend = self.backend(lambda command: CommandResult(0, output.encode()))
        old, new = backend.accounting_batch([7])[7]
        self.assertEqual((old.node_list, old.max_rss_bytes), ("n1", 9999 * 1024))
        self.assertEqual((new.node_list, new.max_rss_bytes), ("n2", 1024))
        self.assertNotIn("n1", new.raw)

    def test_a_requeued_job_from_sacct_is_followed_to_its_final_run(self):
        def step(name, state, exit_code, rss):
            return "|".join([name, state, exit_code, *[""] * 9, rss])

        output = "\n".join(
            [
                (
                    "8|REQUEUED|0:0|2026-01-01T00:00:00|2026-01-01T00:00:05|2026-01-01T01:00:00|3595|"
                    "acct|alice|n1|cpu=1,node=1|00:10.000|"
                ),
                step("8.batch", "CANCELLED", "0:15", "2048K"),
                (
                    "8|COMPLETED|0:0|2026-01-01T01:00:01|2026-01-01T01:00:10|2026-01-01T01:30:10|1800|"
                    "acct|alice|n2|cpu=1,node=1|00:20.000|"
                ),
                step("8.batch", "COMPLETED", "0:0", "1024K"),
            ]
        )
        backend = self.backend(lambda command: CommandResult(0, output.encode()))
        records = backend.accounting_batch([8])[8]
        job = QueuedJob(
            1,
            8,
            datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC),
            0,
            submitted_after=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
            submitted_before=datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC),
            slurm_account="acct",
            unix_user="alice",
        )
        final, reason = matching_record(job, records)
        assert final is not None, reason
        self.assertEqual(
            (final.state, final.node_list, final.max_rss_bytes), ("COMPLETED", "n2", 1024**2)
        )
        self.assertTrue(final.final)

    def test_bounds(self):
        backend = self.backend(lambda command: CommandResult(0))
        for bad in ([], [0], list(range(1, SlurmBackend.ACCOUNTING_BATCH_LIMIT + 2))):
            with self.subTest(count=len(bad)), self.assertRaises(ValueError):
                backend.accounting_batch(bad)
        self.assertEqual(backend.transport.commands, [])
        self.assertEqual(backend.accounting_batch([5]), {})


class MatchingTests(unittest.TestCase):
    """Which of the records Slurm keeps under a job ID is the attempt's own."""

    AFTER = FINISHED - timedelta(seconds=2)  # sbatch started
    BEFORE = FINISHED  # Nest received the job ID

    def job(self, account="proj", user="nestop", final_state="COMPLETED"):
        return QueuedJob(
            1,
            7,
            self.BEFORE,
            0,
            submitted_after=self.AFTER,
            submitted_before=self.BEFORE,
            slurm_account=account,
            unix_user=user,
            final_state=final_state,
        )

    def record(
        self, submitted, *, state="COMPLETED", ended=None, account="proj", user="nestop", node="n"
    ):
        return SlurmJobAccounting(
            job_id=7,
            state=state,
            submit_time=submitted,
            end_time=ended,
            account=account,
            user=user,
            node_list=node,
        )

    def test_only_a_record_submitted_during_the_attempts_sbatch_counts(self):
        own = self.record(self.AFTER + timedelta(seconds=1), node="own")
        reused_long_ago = self.record(self.AFTER - timedelta(days=400), node="old")
        # Reused after the original ended (controller state lost): submitted well
        # after Nest received the job ID, so outside the sbatch window.
        reused_minutes_later = self.record(self.BEFORE + SUBMIT_SKEW + timedelta(seconds=1))
        job = self.job()
        self.assertEqual(
            matching_record(job, [reused_long_ago, own, reused_minutes_later]), (own, None)
        )
        record, reason = matching_record(job, [reused_long_ago, reused_minutes_later])
        self.assertIsNone(record)
        self.assertIn("job ID reused", reason or "")
        # Clock skew within SUBMIT_SKEW is tolerated.
        skewed = self.record(self.AFTER - SUBMIT_SKEW + timedelta(seconds=1))
        self.assertIs(matching_record(job, [skewed])[0], skewed)

    def test_two_records_in_the_window_are_ambiguous_and_none_is_attached(self):
        # The original and an allocation that reused its ID, both final and both
        # in the window: neither is chosen by time.
        original = self.record(self.AFTER + timedelta(seconds=1), node="own")
        reused = self.record(self.BEFORE + timedelta(seconds=30), node="other")
        record, reason = matching_record(self.job(), [original, reused])
        self.assertIsNone(record)
        self.assertIn("2 accounting records match", reason or "")

    def test_a_record_of_another_account_or_user_is_never_attached(self):
        submitted = self.AFTER + timedelta(seconds=1)
        for other in (
            self.record(submitted, account="someone-else"),
            self.record(submitted, user="alice"),
        ):
            with self.subTest(account=other.account, user=other.user):
                self.assertIsNone(matching_record(self.job(), [other])[0])
        # A record that leaves a pinned account or user empty is not verified.
        for empty in (self.record(submitted, account=None), self.record(submitted, user=None)):
            with self.subTest(account=empty.account, user=empty.user):
                self.assertIsNone(matching_record(self.job(), [empty])[0])
        # An attempt with no account pinned (Slurm's own default) checks the user only.
        native = self.record(submitted, account="whatever")
        self.assertIs(matching_record(self.job(account=None), [native])[0], native)

    def test_a_requeued_job_is_followed_to_its_final_run(self):
        # As slurmdbd stores it: each run its own record, the next run's Submit set
        # when the previous run ends (never the same Submit twice).
        first_end = FINISHED + timedelta(hours=2)
        second_end = first_end + timedelta(hours=1)
        first = self.record(self.AFTER + timedelta(seconds=1), state="REQUEUED", ended=first_end)
        second = self.record(first_end + timedelta(seconds=1), state="REQUEUED", ended=second_end)
        final = self.record(second_end, node="final")
        self.assertEqual(matching_record(self.job(), [final, first, second]), (final, None))
        # The next run not recorded yet: nothing attached, retried.
        record, reason = matching_record(self.job(), [first])
        self.assertIsNone(record)
        self.assertIn("next run is not in accounting yet", reason or "")

    def test_a_reused_id_after_a_requeue_without_chain_evidence_is_not_attached(self):
        first_end = FINISHED + timedelta(hours=2)
        first = self.record(self.AFTER + timedelta(seconds=1), state="REQUEUED", ended=first_end)
        # Submitted long after the requeued run ended: not its next run.
        reused = self.record(first_end + REQUEUE_GAP + timedelta(seconds=1))
        self.assertIsNone(matching_record(self.job(), [first, reused])[0])
        # Another account's job at the requeue moment is not its next run either.
        foreign = self.record(first_end + timedelta(seconds=1), account="someone-else")
        self.assertIsNone(matching_record(self.job(), [first, foreign])[0])

    def test_preemption_and_node_failure_requeues_are_followed(self):
        # Slurm logs these requeued runs PREEMPTED or NODE_FAIL, not REQUEUED.
        first_end = FINISHED + timedelta(hours=2)
        for earlier_state, final_state in (("PREEMPTED", "COMPLETED"), ("NODE_FAIL", "FAILED")):
            with self.subTest(earlier_state):
                first = self.record(
                    self.AFTER + timedelta(seconds=1), state=earlier_state, ended=first_end
                )
                final = self.record(first_end + timedelta(seconds=40), state=final_state)
                job = self.job(final_state=final_state)
                self.assertEqual(matching_record(job, [first, final]), (final, None))

    def test_a_preempted_end_is_attached_only_when_the_attempt_ended_preempted(self):
        preempted = self.record(
            self.AFTER + timedelta(seconds=1),
            state="PREEMPTED",
            ended=FINISHED + timedelta(hours=1),
        )
        # Not requeued: Nest saw the attempt end preempted too.
        self.assertIs(matching_record(self.job(final_state="PREEMPTED"), [preempted])[0], preempted)
        # Nest saw it complete: a next run exists that accounting has not shown yet.
        record, reason = matching_record(self.job(final_state="COMPLETED"), [preempted])
        self.assertIsNone(record)
        self.assertIn("may have been requeued", reason or "")

    def test_a_requeue_right_after_sbatch_is_one_chain_not_two_anchors(self):
        # The next run's Submit also falls in the sbatch window.
        first = self.record(
            self.AFTER + timedelta(seconds=1),
            state="REQUEUED",
            ended=self.BEFORE + timedelta(seconds=60),
        )
        final = self.record(self.BEFORE + timedelta(seconds=61))
        self.assertEqual(matching_record(self.job(), [first, final]), (final, None))

    def test_two_possible_next_runs_are_ambiguous(self):
        first_end = FINISHED + timedelta(hours=2)
        first = self.record(self.AFTER + timedelta(seconds=1), state="REQUEUED", ended=first_end)
        a = self.record(first_end + timedelta(seconds=1), node="a")
        b = self.record(first_end + timedelta(seconds=2), node="b")
        record, reason = matching_record(self.job(), [first, a, b])
        self.assertIsNone(record)
        self.assertIn("2 records could be its next run", reason or "")

    def test_unknown_submit_never_matches(self):
        self.assertIsNone(matching_record(self.job(), [self.record(None)])[0])
        self.assertEqual(matching_record(self.job(), []), (None, "no accounting record yet"))


class RecordingBackend:
    """Stands in for `SlurmBackend.accounting_batch`, counting its calls."""

    ACCOUNTING_BATCH_LIMIT = SlurmBackend.ACCOUNTING_BATCH_LIMIT

    def __init__(self):
        self.config = _config(ssh_timeout=5)
        self.calls: list[list[int]] = []
        self.hidden: set[int] = set()
        self.running: set[int] = set()
        # When Slurm says each job ended; by default now, in the attempt's window.
        self.ended_at: dict[int, datetime] = {}
        # AllocTRES per job; by default no GPU.
        self.tres: dict[int, str] = {}
        self.fail = False

    def suggest_worker_exclude(self, record):
        return SlurmBackend.suggest_worker_exclude(cast(SlurmBackend, self), record)

    def accounting_batch(self, job_ids):
        self.calls.append(list(job_ids))
        if self.fail:
            raise SSHTimeoutError("timed out")
        records = {}
        for job_id in job_ids:
            if job_id in self.hidden:
                continue
            running = job_id in self.running
            ended = self.ended_at.get(job_id, datetime.now(UTC))
            records[job_id] = [
                SlurmJobAccounting(
                    job_id=job_id,
                    state="RUNNING" if running else "COMPLETED",
                    exit_code="0:0",
                    submit_time=ended - timedelta(seconds=10),
                    start_time=ended - timedelta(seconds=4),
                    end_time=None if running else ended,
                    elapsed_seconds=4,
                    # What the attempts pin: account "proj", HPC user "nestop".
                    account="proj",
                    user="nestop",
                    node_list="gpu01",
                    alloc_tres=self.tres.get(job_id, "cpu=2,mem=4G,node=1"),
                    alloc_cpus=2,
                    alloc_memory_mb=4096,
                    total_cpu_seconds=6.5,
                    max_rss_bytes=1 << 20,
                    raw=f"{job_id}|COMPLETED|0:0|proj|nestop",
                )
            ]
        return records


class QueueTests(_Base):
    def setUp(self):
        super().setUp()
        self.queue = AccountingQueue(self.db)
        self.slurm = RecordingBackend()
        self.next_job = 1000

    def collector(self, *, batch=100, interval=60.0, deadline=86400.0, queue=None, inventory=None):
        return AccountingCollector(
            queue or self.queue,
            self.slurm,  # ty: ignore[invalid-argument-type]
            self.alpha.id,
            interval=interval,
            batch=batch,
            deadline=deadline,
            # The Controller's default restart-recovery budget:
            # NEST_ENVIRONMENT_TIMEOUT + 4 x NEST_SSH_TIMEOUT + 300.
            submission_limit=SUBMISSION_LIMIT.total_seconds(),
            inventory=inventory,
        )

    def started_sbatch_before(self, attempt, gap: str):
        """As if the attempt's first sbatch (its fence pass) ran `gap` before its job ID."""
        self.conn.execute("ALTER TABLE execution_attempts DISABLE TRIGGER USER")
        try:
            self.conn.execute(
                "UPDATE execution_attempts SET sbatch_fence = 'passed', "
                "sbatch_started_at = submitted_at - %s::interval WHERE id = %s",
                (gap, attempt.id),
            )
        finally:
            self.conn.execute("ALTER TABLE execution_attempts ENABLE TRIGGER USER")

    def status(self, attempt_id, queue=None) -> str:
        stored = (queue or self.queue).get(attempt_id)
        assert stored is not None
        return stored.status

    def finished(self, status="succeeded", *, job=True, controller=True, **kw):
        execution, _ = self.register()
        if controller:
            kw = {"authority": CONTROLLER_OWNED, "principal": NESTOP, **kw}
        attempt = self.begin(execution.execution_id, **kw)
        if job:
            self.next_job += 1
            self.registry.record_submission(attempt.id, self.next_job)
        return self.registry.finish_attempt(attempt.id, status), (self.next_job if job else None)

    def open_window(self):
        """As if the Platform's interval had passed since its last sacct call."""
        self.conn.execute(
            "UPDATE accounting_collectors SET last_query_at = now() - interval '1 day'"
        )

    def due_now(self):
        """As if every pending row's backoff had passed."""
        self.conn.execute(
            "UPDATE execution_attempt_accounting SET next_attempt_at = now() "
            "WHERE status = 'pending'"
        )

    def test_a_final_attempt_with_a_job_is_queued_in_its_own_transaction(self):
        attempt, job = self.finished()
        stored = self.queue.get(attempt.id)
        assert stored is not None
        self.assertEqual((stored.status, stored.tries), ("pending", 0))
        [row] = self.conn.execute(
            "SELECT platform_id, slurm_job_id FROM execution_attempt_accounting "
            "WHERE attempt_id = %s",
            (attempt.id,),
        ).fetchall()
        self.assertEqual(row, (self.alpha.id, job))
        # A failed or cancelled job is queued too; one that never reached Slurm is not.
        failed, _ = self.finished("failed")
        self.assertIsNotNone(self.queue.get(failed.id))
        never, _ = self.finished("failed", job=False)
        self.assertIsNone(self.queue.get(never.id))

    def test_attempts_the_controller_may_not_operate_are_never_queried(self):
        # user_owned under the owner's verified binding, and Mode B with the
        # Controller's own identity: neither may be read with the Controller's
        # credentials, so neither is queued nor named in a sacct call.
        user_owned, _ = self.finished(controller=False, authority=USER_OWNED)
        mode_b, _ = self.finished(endpoint=self.A2, account_fields=self.account(self.A2))
        operable, job = self.finished()
        for attempt in (user_owned, mode_b):
            self.assertIsNone(self.queue.get(attempt.id))
        # A row that reached the queue anyway (as by hand) is never claimed.
        self.conn.execute(
            "INSERT INTO execution_attempt_accounting (attempt_id, platform_id, slurm_job_id) "
            "VALUES (%s, %s, %s)",
            (user_owned.id, self.alpha.id, user_owned.slurm_job_id),
        )
        self.collector().collect()
        self.assertEqual(self.slurm.calls, [[job]])
        self.assertEqual(self.status(operable.id), "recorded")
        self.assertEqual(self.status(user_owned.id), "pending")

    def test_only_the_base_state_is_stored_never_the_cancelling_uid(self):
        attempt, job = self.finished("cancelled")
        original = self.slurm.accounting_batch

        def cancelled_by_uid(job_ids):
            return {
                j: [replace(r, state="CANCELLED by 51234", raw=r.raw + "|CANCELLED by 51234")]
                for j, [r] in original(job_ids).items()
            }

        self.slurm.accounting_batch = cancelled_by_uid
        self.collector().collect()
        stored = self.queue.get(attempt.id)
        assert stored is not None
        self.assertEqual(stored.slurm_state, "CANCELLED")
        # The operator's raw record keeps the full text.
        self.assertIn("51234", stored.raw_record or "")
        self.assertEqual(self.slurm.calls[-1], [job])

    def test_a_record_from_a_reused_job_id_is_never_attached(self):
        attempt, job = self.finished()
        # Slurm's only record under this ID was submitted long before the attempt.
        self.slurm.ended_at[job] = datetime.now(UTC) - timedelta(days=30)
        self.collector().collect()
        stored = self.queue.get(attempt.id)
        assert stored is not None
        self.assertEqual((stored.status, stored.slurm_state), ("pending", None))
        self.assertIn("job ID reused", stored.last_error or "")
        # It counts toward the deadline: Slurm answered, just not for this attempt.
        self.conn.execute(
            "UPDATE execution_attempt_accounting SET enqueued_at = now() - interval '25 hours'"
        )
        self.open_window()
        self.due_now()
        self.collector().collect()
        self.assertEqual(self.status(attempt.id), "unavailable")

    def test_an_environment_build_before_the_workers_sbatch_keeps_its_record(self):
        attempt, _ = self.finished()
        # The fence passed for the environment build's sbatch; the build and its
        # queue took 20 minutes before the worker's sbatch returned the job ID.
        self.started_sbatch_before(attempt, "20 minutes")
        self.collector().collect()
        self.assertEqual(self.status(attempt.id), "recorded")

    def test_a_reconciled_attempts_window_ends_with_its_submission(self):
        attempt, _ = self.finished()
        # As when sbatch's reply was lost and the attempt was reconciled two hours
        # later: submitted_at is the reconcile time, not when sbatch ran.
        self.started_sbatch_before(attempt, "2 hours")
        [claimed] = self.queue.claim(
            self.alpha.id,
            interval=timedelta(0),
            limit=1,
            lease=timedelta(0),
            sbatch_limit=SUBMISSION_LIMIT,
        )
        assert claimed.submitted_after is not None and claimed.submitted_before is not None
        self.assertEqual(claimed.submitted_before - claimed.submitted_after, SUBMISSION_LIMIT)
        # A record submitted near the reconcile time, two hours after the first
        # sbatch and past the whole submission budget, is not the attempt's.
        self.open_window()
        self.due_now()
        self.collector().collect()
        stored = self.queue.get(attempt.id)
        assert stored is not None
        self.assertEqual(stored.status, "pending")
        self.assertIn("job ID reused", stored.last_error or "")

    def test_calls_are_bounded_by_interval_and_batch_under_load(self):
        jobs = 120
        for _ in range(jobs):
            self.finished()
        collector = self.collector(batch=50)
        # Many jobs ended at once: one call of at most 50 per interval, however
        # often the loop wakes.
        for _ in range(5):
            collector.collect()
        self.assertEqual([len(call) for call in self.slurm.calls], [50])
        windows = 1
        while self.queue.backlog(self.alpha.id)[0]:
            self.open_window()
            windows += 1
            for _ in range(3):
                collector.collect()
        self.assertEqual(len(self.slurm.calls), windows)
        self.assertEqual(len(self.slurm.calls), math.ceil(jobs / 50))
        self.assertTrue(all(len(call) <= 50 for call in self.slurm.calls))
        self.assertEqual(sum(len(call) for call in self.slurm.calls), jobs)

    def test_replicas_of_a_platform_share_the_interval(self):
        for _ in range(3):
            self.finished()
        replicas = [
            self.collector(batch=1),
            self.collector(batch=1, queue=AccountingQueue(self.db)),
        ]
        for replica in replicas * 3:
            replica.collect()
        self.assertEqual(len(self.slurm.calls), 1)

    def test_a_record_stores_what_slurm_reported(self):
        attempt, _ = self.finished()
        self.collector().collect()
        stored = self.queue.get(attempt.id)
        assert stored is not None
        self.assertEqual(stored.status, "recorded")
        self.assertEqual((stored.slurm_state, stored.exit_code), ("COMPLETED", "0:0"))
        self.assertEqual((stored.queue_wait_seconds, stored.elapsed_seconds), (6, 4))
        self.assertEqual((stored.alloc_cpus, stored.alloc_memory_mb), (2, 4096))
        self.assertIsNone(stored.alloc_gpus)  # not reported, not zero
        self.assertEqual((stored.total_cpu_seconds, stored.max_rss_bytes), (6.5, 1 << 20))
        self.assertIn("|proj|nestop", stored.raw_record or "")
        self.assertIsNotNone(stored.settled_at)

    def test_the_observed_gpu_type_is_mapped_through_the_inventory(self):
        # The attempts' partition is `gpu` (see `_Base.begin`).
        inventory = parse_inventory(
            {
                "version": 2,
                "verified_at": datetime.now(UTC).isoformat(),
                "partitions": {
                    "gpu": {
                        "architecture": "x86_64",
                        "gpu_types": {
                            "h200": {"gres_type": "nvidia_h200", "max_gpus_per_node": 8},
                            "b200": {"gres_type": "nvidia_b200", "max_gpus_per_node": 8},
                        },
                    }
                },
            },
            "alpha",
        )
        typed, job = self.finished()
        self.slurm.tres[job] = "cpu=8,gres/gpu=2,gres/gpu:nvidia_h200=2"
        unmapped, job = self.finished()
        self.slurm.tres[job] = "cpu=8,gres/gpu=1,gres/gpu:nvidia_a100=1"
        mixed, job = self.finished()
        self.slurm.tres[job] = "gres/gpu=2,gres/gpu:nvidia_h200=1,gres/gpu:nvidia_b200=1"
        untyped, job = self.finished()
        self.slurm.tres[job] = "cpu=8,gres/gpu=1"
        self.collector(inventory=inventory).collect()
        observed = {}
        versions = set()
        for name, attempt in (
            ("typed", typed),
            ("unmapped", unmapped),
            ("mixed", mixed),
            ("untyped", untyped),
        ):
            stored = self.queue.get(attempt.id)
            assert stored is not None and stored.status == "recorded"
            observed[name] = stored.observed_gpu_type
            versions.add(stored.observed_inventory_version)
        # Unknown stays unknown: never guessed from what was requested.
        self.assertEqual(
            observed, {"typed": "h200", "unmapped": None, "mixed": None, "untyped": None}
        )
        # The version that mapped it, even where the type stayed unknown.
        self.assertEqual(versions, {2})

    def test_without_an_inventory_nothing_is_observed(self):
        attempt, job = self.finished()
        self.slurm.tres[job] = "gres/gpu=2,gres/gpu:nvidia_h200=2"
        self.collector().collect()
        stored = self.queue.get(attempt.id)
        assert stored is not None
        self.assertEqual(stored.status, "recorded")
        self.assertIsNone(stored.observed_gpu_type)
        self.assertIsNone(stored.observed_inventory_version)

    def test_partial_and_late_records_are_retried_with_backoff(self):
        done, _ = self.finished()
        lagging, lag_job = self.finished()
        running, run_job = self.finished()
        self.slurm.hidden.add(lag_job)
        self.slurm.running.add(run_job)
        self.collector().collect()
        self.assertEqual(self.status(done.id), "recorded")
        for attempt, reason in ((lagging, "no accounting record yet"), (running, "not final")):
            stored = self.queue.get(attempt.id)
            assert stored is not None
            self.assertEqual((stored.status, stored.tries), ("pending", 1))
            self.assertIn(reason, stored.last_error or "")
            self.assertIsNone(stored.slurm_state)
        # Not due again until their backoff passes, even with the window open.
        self.open_window()
        self.collector().collect()
        self.assertEqual(len(self.slurm.calls), 1)
        delays = self.conn.execute(
            "SELECT next_attempt_at - now() FROM execution_attempt_accounting "
            "WHERE status = 'pending'"
        ).fetchall()
        self.assertTrue(all(timedelta(seconds=50) < d < timedelta(seconds=61) for (d,) in delays))
        # slurmdbd catches up: the next try records both.
        self.slurm.hidden.clear()
        self.slurm.running.clear()
        self.open_window()
        self.due_now()
        self.collector().collect()
        self.assertEqual(self.slurm.calls[-1], sorted([lag_job, run_job]))
        for attempt in (lagging, running):
            self.assertEqual(self.status(attempt.id), "recorded")

    def test_backoff_doubles_and_stops_at_the_deadline(self):
        attempt, job = self.finished()
        self.slurm.hidden.add(job)
        queue = self.queue
        backoff, cap, deadline = timedelta(minutes=1), timedelta(hours=1), timedelta(hours=24)
        waits = []
        for _ in range(4):
            queue.retry(attempt.id, "x", backoff=backoff, max_backoff=cap, deadline=deadline)
            [(wait,)] = self.conn.execute(
                "SELECT next_attempt_at - now() FROM execution_attempt_accounting "
                "WHERE attempt_id = %s",
                (attempt.id,),
            ).fetchall()
            waits.append(round(wait.total_seconds() / 60))
        self.assertEqual(waits, [1, 2, 4, 8])
        # Near the deadline, the next try is at the deadline, not after it.
        self.conn.execute(
            "UPDATE execution_attempt_accounting SET enqueued_at = now() - interval '23h59m50s' "
            "WHERE attempt_id = %s",
            (attempt.id,),
        )
        queue.retry(attempt.id, "x", backoff=backoff, max_backoff=cap, deadline=deadline)
        [(wait,)] = self.conn.execute(
            "SELECT next_attempt_at - now() FROM execution_attempt_accounting "
            "WHERE attempt_id = %s",
            (attempt.id,),
        ).fetchall()
        self.assertLessEqual(wait, timedelta(seconds=10))

    def test_a_missing_record_is_unavailable_after_the_deadline(self):
        attempt, job = self.finished()
        self.slurm.hidden.add(job)
        self.collector().collect()
        self.conn.execute(
            "UPDATE execution_attempt_accounting SET enqueued_at = now() - interval '25 hours'"
        )
        self.open_window()
        self.due_now()
        self.collector().collect()
        # It was asked once more before being given up.
        self.assertEqual(self.slurm.calls, [[job], [job]])
        stored = self.queue.get(attempt.id)
        assert stored is not None
        self.assertEqual((stored.status, stored.tries), ("unavailable", 2))
        # Nothing is filled in.
        self.assertIsNone(stored.exit_code)
        self.assertIsNone(stored.elapsed_seconds)
        self.assertIsNone(stored.raw_record)
        # Never asked again, and a late record does not change it.
        self.slurm.hidden.clear()
        self.open_window()
        self.due_now()
        self.collector().collect()
        self.assertEqual(len(self.slurm.calls), 2)
        self.assertFalse(self.queue.record(attempt.id, self.slurm.accounting_batch([job])[job][0]))

    def test_a_failed_query_is_retried_and_never_gives_a_row_up(self):
        attempt, job = self.finished()
        self.slurm.fail = True
        self.collector().collect()
        stored = self.queue.get(attempt.id)
        assert stored is not None
        self.assertEqual((stored.status, stored.tries), ("pending", 1))
        self.assertEqual(stored.last_error, "sacct query failed (ssh_timeout)")
        # Past the deadline, a failed query still leaves it pending and due again
        # later; only a query Slurm answers without the record gives it up.
        self.conn.execute(
            "UPDATE execution_attempt_accounting SET enqueued_at = now() - interval '25 hours'"
        )
        self.open_window()
        self.due_now()
        self.collector().collect()
        self.assertEqual(self.status(attempt.id), "pending")
        [(wait,)] = self.conn.execute(
            "SELECT next_attempt_at - now() FROM execution_attempt_accounting"
        ).fetchall()
        self.assertGreater(wait, timedelta(seconds=50))
        self.slurm.fail = False
        self.slurm.hidden.add(job)
        self.open_window()
        self.due_now()
        self.collector().collect()
        self.assertEqual(self.status(attempt.id), "unavailable")

    def test_one_unstorable_record_never_blocks_the_batch_and_reaches_the_deadline(self):
        good, _ = self.finished()
        poison, poison_job = self.finished()
        original = self.slurm.accounting_batch

        def with_poison(job_ids):
            records = original(job_ids)
            if poison_job in records:
                # Outside the column's CHECK (alloc_cpus >= 0).
                records[poison_job] = [replace(records[poison_job][0], alloc_cpus=-1)]
            return records

        self.slurm.accounting_batch = with_poison
        self.collector().collect()
        self.assertEqual(self.status(good.id), "recorded")
        stored = self.queue.get(poison.id)
        assert stored is not None
        self.assertEqual((stored.status, stored.tries), ("pending", 1))
        self.assertEqual(stored.last_error, "accounting record not storable")
        # It counts toward the deadline, so it is given up, not retried forever.
        self.conn.execute(
            "UPDATE execution_attempt_accounting SET enqueued_at = now() - interval '25 hours' "
            "WHERE attempt_id = %s",
            (poison.id,),
        )
        self.open_window()
        self.due_now()
        self.collector().collect()
        self.assertEqual(self.status(poison.id), "unavailable")

    def test_unreadable_sacct_output_is_retried_and_reaches_the_deadline(self):
        attempt, _ = self.finished()

        def unreadable(job_ids):
            self.slurm.calls.append(list(job_ids))
            raise ValueError("malformed line")

        self.slurm.accounting_batch = unreadable
        self.collector().collect()
        stored = self.queue.get(attempt.id)
        assert stored is not None
        self.assertEqual((stored.status, stored.tries), ("pending", 1))
        self.assertEqual(stored.last_error, "sacct output not readable (ValueError)")
        self.conn.execute(
            "UPDATE execution_attempt_accounting SET enqueued_at = now() - interval '25 hours'"
        )
        self.open_window()
        self.due_now()
        self.collector().collect()
        self.assertEqual(self.status(attempt.id), "unavailable")

    def test_queued_and_claimed_rows_survive_a_restart(self):
        leased, _ = self.finished()
        waiting, _ = self.finished()
        lease = timedelta(minutes=5)
        # A Controller claims one row, then stops before storing anything.
        [job] = self.queue.claim(self.alpha.id, interval=timedelta(0), limit=1, lease=lease)
        self.assertEqual(job.attempt_id, leased.id)
        queue = AccountingQueue(self.open_database())
        # After the restart the unclaimed row is due; the claimed one waits for
        # its lease to end, so a batch in progress elsewhere is never asked twice.
        self.open_window()
        again = queue.claim(self.alpha.id, interval=timedelta(0), limit=10, lease=lease)
        self.assertEqual([j.attempt_id for j in again], [waiting.id])
        # Once the leases end, both are collected; neither was lost.
        self.open_window()
        self.due_now()
        self.assertEqual(self.collector(queue=queue).collect(), 2)
        for attempt in (leased, waiting):
            self.assertEqual(self.status(attempt.id, queue), "recorded")

    def test_other_platforms_rows_are_not_claimed(self):
        self.finished()
        self.assertEqual(
            self.queue.claim(
                self.beta.id, interval=timedelta(0), limit=10, lease=timedelta(minutes=1)
            ),
            [],
        )

    def test_the_per_job_exit_code_reads_the_stored_record_without_a_query(self):
        from nest.detached import final_exit_code

        attempt, _ = self.finished()
        self.collector().collect()
        stored = self.queue.get(attempt.id)
        assert stored is not None

        class NoSlurm:
            refusal: str | None = None

            class backend:
                @staticmethod
                def accounting(job_id):
                    raise AssertionError("asked Slurm for a stored record")

            @classmethod
            def operable(cls, attempt):
                return cls.refusal

        self.assertEqual(final_exit_code(NoSlurm, attempt, stored), (0, 0))  # ty: ignore[invalid-argument-type]
        # Queued but not recorded (pending, or unavailable after the deadline):
        # unknown, never a query of its own outside the collector's batches.
        for status in ("pending", "unavailable"):
            unrecorded = replace(stored, status=status, exit_code=None)
            self.assertIsNone(final_exit_code(NoSlurm, attempt, unrecorded))  # ty: ignore[invalid-argument-type]
        # An attempt the Controller may not operate gets nothing, stored or not.
        NoSlurm.refusal = "user_session_required"
        self.assertIsNone(final_exit_code(NoSlurm, attempt, stored))  # ty: ignore[invalid-argument-type]
