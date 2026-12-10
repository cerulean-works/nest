"""Slurm accounting per attempt, collected in batches (#263).

The parser and settings are tested on their own. The queue and collector run
like `test_detached.py`: the real gRPC `ExecutionService` with `RegistryAdmission`,
against a real PostgreSQL and the `FakeHpc` login node, whose `sacct` answers
batched queries with allocation and step lines and can hide a job (slurmdbd lag).
"""

import contextlib
import io
import json
import unittest
import uuid
from unittest import mock

import psycopg
from test_console_executions import _ConsoleExecutionsBase
from test_detached import _DetachedBase

from nest.accounting import MAX_BACKOFF, AccountingCollector
from nest.backends.slurm import (
    ACCOUNTING_BATCH_FIELDS,
    JobAccounting,
    parse_accounting,
    parse_cpu_time,
    parse_size,
)
from nest.config import AccountingPolicy, ConfigError, load_controller_config
from nest.db import cli as db_cli
from nest.db.accounting import AccountingStore, AttemptAccounting
from nest.proto import execution_pb2

FIELDS = ",".join(ACCOUNTING_BATCH_FIELDS)


def line(job: str, **fields: str) -> str:
    values = {name: "" for name in ACCOUNTING_BATCH_FIELDS}
    values["JobID"] = job
    values.update(fields)
    return "|".join(values[name] for name in ACCOUNTING_BATCH_FIELDS)


class ParserTests(unittest.TestCase):
    def test_allocation_and_steps_make_one_record(self):
        output = "\n".join(
            [
                line(
                    "41",
                    State="COMPLETED",
                    ExitCode="0:0",
                    Submit="1800000000",
                    Start="1800000090",
                    End="1800000190",
                    ElapsedRaw="100",
                    Account="proj",
                    User="nest",
                    NodeList="gn[01-02]",
                    AllocTRES="billing=8,cpu=8,gres/gpu=2,gres/gpu:h100=2,mem=64G,node=2",
                    TotalCPU="1-02:03:04.500",
                ),
                line("41.batch", State="COMPLETED", MaxRSS="1024K", TotalCPU="00:01.000"),
                line("41.0", State="COMPLETED", MaxRSS="1.5G"),
                line("41.extern", State="COMPLETED", MaxRSS="0"),
                # Not asked for: ignored.
                line("99", State="COMPLETED", Account="other"),
            ]
        )
        record = parse_accounting(output, [41])[41]
        self.assertEqual(set(parse_accounting(output, [41])), {41})
        self.assertTrue(record.final)
        self.assertEqual(record.exit_code, (0, 0))
        self.assertEqual(record.queue_wait_seconds, 90)
        self.assertEqual(record.elapsed_seconds, 100)
        self.assertEqual((record.account, record.user), ("proj", "nest"))
        self.assertEqual(record.node_list, "gn[01-02]")
        self.assertEqual((record.alloc_cpus, record.alloc_gpus, record.gpu_type), (8, 2, "h100"))
        self.assertEqual((record.alloc_memory_bytes, record.alloc_nodes), (64 << 30, 2))
        self.assertEqual(record.total_cpu_seconds, 86400 + 2 * 3600 + 3 * 60 + 4.5)
        self.assertEqual(record.max_rss_bytes, int(1.5 * (1 << 30)))
        self.assertEqual(len(record.raw.splitlines()), 4)
        self.assertNotIn("other", record.raw)

    def test_unset_values_stay_unknown_never_zero(self):
        output = line(
            "7",
            State="CANCELLED by 1000",
            ExitCode="0:15",
            Submit="1800000000",
            Start="Unknown",
            End="Unknown",
            ElapsedRaw="",
            NodeList="None assigned",
            AllocTRES="",
            TotalCPU="",
        )
        record = parse_accounting(output, [7])[7]
        self.assertTrue(record.final)
        self.assertEqual(record.exit_code, (0, 15))
        self.assertIsNone(record.start_time)
        self.assertIsNone(record.queue_wait_seconds)
        self.assertIsNone(record.elapsed_seconds)
        self.assertIsNone(record.alloc_cpus)
        self.assertIsNone(record.alloc_gpus)
        self.assertIsNone(record.gpu_type)
        self.assertIsNone(record.total_cpu_seconds)
        self.assertIsNone(record.max_rss_bytes)
        self.assertIsNone(record.node_list)

    def test_a_record_not_final_yet_is_not_final(self):
        for state in ("RUNNING", "PENDING", "REQUEUED", "COMPLETING", ""):
            with self.subTest(state=state):
                record = parse_accounting(line("8", State=state), [8])[8]
                self.assertFalse(record.final)

    def test_a_job_without_its_allocation_line_is_missing(self):
        self.assertEqual(parse_accounting(line("9.batch", State="COMPLETED"), [9]), {})
        self.assertEqual(parse_accounting("", [9]), {})

    def test_several_gpu_types_report_no_type(self):
        record = JobAccounting(
            job_id=1, state="COMPLETED", alloc_tres="gres/gpu=2,gres/gpu:a=1,gres/gpu:b=1"
        )
        self.assertEqual(record.alloc_gpus, 2)
        self.assertIsNone(record.gpu_type)

    def test_sizes_and_cpu_times(self):
        self.assertEqual(parse_size("2048K"), 2 << 20)
        self.assertEqual(parse_size("16G"), 16 << 30)
        self.assertEqual(parse_size("0"), 0)
        for unknown in ("", "1234", "12X", "-1K", None):
            with self.subTest(size=unknown):
                self.assertIsNone(parse_size(unknown))
        self.assertEqual(parse_cpu_time("00:01.250"), 1.25)
        self.assertEqual(parse_cpu_time("01:02:03"), 3723)
        self.assertEqual(parse_cpu_time("2-00:00:00"), 172800)
        for unknown in ("", "abc", "1:2:3:4"):
            with self.subTest(cpu=unknown):
                self.assertIsNone(parse_cpu_time(unknown))


class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(
            load_controller_config({}).accounting, AccountingPolicy(60.0, 100, 86400.0)
        )

    def test_settings_are_read_and_bounded(self):
        config = load_controller_config(
            {
                "NEST_ACCOUNTING_INTERVAL": "30",
                "NEST_ACCOUNTING_BATCH": "250",
                "NEST_ACCOUNTING_DEADLINE": "3600",
            }
        )
        self.assertEqual(config.accounting, AccountingPolicy(30.0, 250, 3600.0))
        for env, message in (
            ({"NEST_ACCOUNTING_BATCH": "0"}, "NEST_ACCOUNTING_BATCH"),
            ({"NEST_ACCOUNTING_BATCH": "1001"}, "at most 1000"),
            ({"NEST_ACCOUNTING_INTERVAL": "0.5"}, "at least 1 second"),
            ({"NEST_ACCOUNTING_INTERVAL": "120", "NEST_ACCOUNTING_DEADLINE": "60"}, "DEADLINE"),
        ):
            with self.subTest(env=env), self.assertRaises(ConfigError) as caught:
                load_controller_config(env)
            self.assertIn(message, str(caught.exception))


class _AccountingBase(_DetachedBase):
    policy = AccountingPolicy(interval=60, batch=100, deadline=86400)

    def setUp(self):
        super().setUp()
        self.store = AccountingStore(self.db)
        self.collector = AccountingCollector(self.admission, self.policy)

    def finished(self, state="FAILED") -> tuple[str, int, int]:
        """A detached run whose job ended in `state`: (execution ID, attempt ID, job ID)."""
        self.hpc.hold_jobs(state)
        status = self.submit_detached()
        self.idle()
        final = self.get(status.execution_id)
        self.assertTrue(final.terminal, final)
        [row] = self.sql(
            "SELECT id, slurm_job_id FROM execution_attempts WHERE execution_id = %s",
            status.execution_id,
        )
        return status.execution_id, row["id"], row["slurm_job_id"]

    def stored(self, attempt_id: int) -> AttemptAccounting:
        record = self.store.get(attempt_id)
        assert record is not None, f"no accounting stored for attempt {attempt_id}"
        return record

    def queue(self):
        return self.sql("SELECT * FROM attempt_accounting_queue ORDER BY attempt_id")

    def due_now(self):
        self.sql("UPDATE attempt_accounting_queue SET next_try_at = now()")

    def sacct_batches(self) -> list[list[str]]:
        return [c["jobs"] for c in self.hpc.calls("sacct") if not c["allocations_only"]]


class QueueTests(_AccountingBase):
    def test_a_final_attempt_is_queued_with_its_job(self):
        _, attempt_id, job_id = self.finished()
        [queued] = self.queue()
        self.assertEqual(
            (queued["attempt_id"], queued["slurm_job_id"], queued["platform_id"], queued["tries"]),
            (attempt_id, job_id, self.platform_id, 0),
        )

    def test_a_live_attempt_is_not_queued(self):
        self.hpc.hold_jobs("RUNNING")
        status = self.submit_detached()
        self.idle()
        self.assertEqual(self.get(status.execution_id).state, "RUNNING")
        self.assertEqual(self.queue(), [])

    def test_stored_records_never_change(self):
        _, attempt_id, _ = self.finished()
        self.collector.collect()
        for statement in (
            "UPDATE attempt_accounting SET state = 'COMPLETED'",
            "DELETE FROM attempt_accounting",
        ):
            with self.subTest(statement=statement), self.assertRaises(psycopg.Error):
                self.sql(statement)
        self.assertEqual(self.stored(attempt_id).state, "FAILED")


class CollectorTests(_AccountingBase):
    def test_a_final_record_is_stored_and_shown_without_operator_fields(self):
        self.hpc.hold_jobs("FAILED")
        status = self.submit_detached()
        self.idle()
        job_id = self.get(status.execution_id).slurm_job_id
        self.hpc.set_accounting(
            job_id,
            {
                "ExitCode": "3:0",
                "AllocTRES": "cpu=4,gres/gpu=1,gres/gpu:h100=1,mem=16G,node=1",
                "TotalCPU": "00:02.000",
                "Account": "proj",
                "User": "hpc-user-canary",
            },
            {"batch": {"MaxRSS": "512M"}, "0": {"MaxRSS": "1G"}},
        )
        self.assertEqual(self.collector.collect(), 1)
        self.assertEqual(self.queue(), [])
        answer = self.get(status.execution_id)
        accounting = answer.accounting
        self.assertEqual((accounting.status, accounting.state), ("available", "FAILED"))
        self.assertEqual(
            (accounting.exit_code_known, accounting.exit_code, accounting.exit_signal),
            (True, 3, 0),
        )
        self.assertEqual((accounting.queue_wait_seconds, accounting.elapsed_seconds), (30, 1))
        self.assertEqual((accounting.alloc_cpus, accounting.alloc_gpus), (4, 1))
        self.assertEqual(accounting.gpu_type, "h100")
        self.assertEqual(accounting.alloc_memory_bytes, 16 << 30)
        self.assertEqual(accounting.total_cpu_seconds, 2.0)
        self.assertEqual(accounting.max_rss_bytes, 1 << 30)
        self.assertEqual(accounting.node_list, "fake-node1")
        self.assertTrue(accounting.end_time.startswith("2027-01-15T"))
        # The exit code comes from the stored record.
        self.assertEqual((answer.exit_code_known, answer.exit_code), (True, 3))
        # Operator-only values are stored, never sent.
        descriptor = execution_pb2.SlurmAccounting.DESCRIPTOR
        assert descriptor is not None
        names = {field.name for field in descriptor.fields}
        self.assertFalse(names & {"account", "slurm_account", "user", "slurm_user", "raw"})
        self.assertNotIn(b"hpc-user-canary", answer.SerializeToString())
        stored = self.stored(self.attempt_id(status.execution_id))
        self.assertEqual((stored.slurm_account, stored.slurm_user), ("proj", "hpc-user-canary"))
        self.assertIn("hpc-user-canary", stored.raw or "")

    def attempt_id(self, execution_id: str) -> int:
        [row] = self.sql("SELECT id FROM execution_attempts WHERE execution_id = %s", execution_id)
        return row["id"]

    def test_a_stored_exit_code_needs_no_sacct_call(self):
        execution_id, _, _ = self.finished()
        self.collector.collect()
        before = len(self.hpc.calls("sacct"))
        answer = self.get(execution_id)
        self.assertTrue(answer.exit_code_known)
        self.assertEqual(len(self.hpc.calls("sacct")), before)

    def test_many_jobs_ending_at_once_cost_one_sacct_call_per_run(self):
        collector = AccountingCollector(
            self.admission, AccountingPolicy(interval=60, batch=4, deadline=86400)
        )
        jobs = [self.finished()[2] for _ in range(10)]
        self.assertEqual(len(self.queue()), 10)
        calls = [collector.collect() for _ in range(5)]
        self.assertEqual(calls, [1, 1, 1, 0, 0])
        batches = self.sacct_batches()
        self.assertEqual([len(batch) for batch in batches], [4, 4, 2])
        self.assertEqual(sorted(int(j) for batch in batches for j in batch), sorted(jobs))
        self.assertEqual(self.queue(), [])
        self.assertEqual(collector.calls, 3)

    def test_partial_results_store_what_came_and_retry_the_rest(self):
        _, first, first_job = self.finished()
        _, second, second_job = self.finished()
        self.hpc.hide_accounting(second_job)
        self.assertEqual(self.collector.collect(), 1)
        self.assertEqual(self.sacct_batches(), [[str(first_job), str(second_job)]])
        self.assertEqual(self.stored(first).status, "available")
        self.assertIsNone(self.store.get(second))
        [waiting] = self.queue()
        self.assertEqual((waiting["attempt_id"], waiting["tries"]), (second, 1))
        self.assertEqual(waiting["last_error"], "no_record")
        # The first retry waits one interval.
        [delay] = self.sql(
            "SELECT extract(epoch FROM next_try_at - now())::float8 AS s "
            "FROM attempt_accounting_queue WHERE attempt_id = %s",
            second,
        )
        self.assertAlmostEqual(delay["s"], self.policy.interval, delta=10)
        # Backed off: not read again until it is due.
        self.assertEqual(self.collector.collect(), 0)
        self.hpc.hide_accounting(second_job, False)
        self.due_now()
        self.assertEqual(self.collector.collect(), 1)
        self.assertEqual(self.stored(second).status, "available")

    def test_the_cancellers_uid_is_never_stored_as_state_or_sent(self):
        execution_id, attempt_id, job_id = self.finished("CANCELLED")
        self.hpc.set_accounting(job_id, {"State": "CANCELLED by 51234"})
        self.collector.collect()
        stored = self.stored(attempt_id)
        self.assertEqual(stored.state, "CANCELLED")
        self.assertIn("CANCELLED by 51234", stored.raw or "")
        answer = self.get(execution_id)
        self.assertEqual(answer.accounting.state, "CANCELLED")
        self.assertNotIn(b"51234", answer.SerializeToString())

    def test_a_record_not_final_yet_waits(self):
        execution_id, attempt_id, job_id = self.finished("CANCELLED")
        # Slurm has not applied the cancellation yet: accounting still says RUNNING.
        self.hpc.set_job_state(job_id, "RUNNING")
        self.collector.collect()
        [waiting] = self.queue()
        self.assertEqual(waiting["last_error"], "not_final:RUNNING")
        self.assertIsNone(self.store.get(attempt_id))
        self.assertFalse(self.get(execution_id).HasField("accounting"))

    def test_backoff_doubles_and_is_capped(self):
        delays = [self.collector.backoff(tries).total_seconds() for tries in (1, 2, 3, 10)]
        self.assertEqual(delays, [60, 120, 240, MAX_BACKOFF])

    def test_past_the_deadline_a_missing_record_is_unavailable(self):
        execution_id, attempt_id, job_id = self.finished()
        self.hpc.hide_accounting(job_id)
        self.sql("UPDATE attempt_accounting_queue SET enqueued_at = now() - interval '25 hours'")
        self.assertEqual(self.collector.collect(), 1)
        stored = self.stored(attempt_id)
        self.assertEqual((stored.status, stored.reason), ("unavailable", "deadline"))
        self.assertIsNone(stored.state)
        self.assertIsNone(stored.exit_code)
        self.assertEqual(self.queue(), [])
        accounting = self.get(execution_id).accounting
        self.assertEqual((accounting.status, accounting.reason), ("unavailable", "deadline"))
        self.assertFalse(accounting.HasField("elapsed_seconds"))

    def test_a_failed_query_counts_no_try_and_applies_no_deadline(self):
        _, attempt_id, _ = self.finished()
        self.sql("UPDATE attempt_accounting_queue SET enqueued_at = now() - interval '25 hours'")
        self.hpc.drop_ssh("sacct -n -P --jobs=")
        self.assertEqual(self.collector.collect(), 1)
        [waiting] = self.queue()
        self.assertEqual(waiting["tries"], 0)
        self.assertTrue(waiting["last_error"].startswith("query_failed:"))
        self.assertIsNone(self.store.get(attempt_id))
        # Due again at the next run.
        (self.hpc.state / "ssh-fault.json").unlink()
        self.assertEqual(self.collector.collect(), 1)
        self.assertEqual(self.stored(attempt_id).status, "available")

    def test_the_queue_survives_a_restart_and_a_stopped_collector(self):
        _, attempt_id, _ = self.finished()
        # A collector claims the job and stops before storing anything.
        [claimed] = self.store.claim(self.platform_id, limit=10, lease=self.collector.lease)
        self.assertEqual(claimed.attempt_id, attempt_id)
        restarted = AccountingCollector(self.admission, self.policy)
        # Leased: nothing is due until the lease runs out.
        self.assertEqual(restarted.collect(), 0)
        self.due_now()
        self.assertEqual(restarted.collect(), 1)
        self.assertEqual(self.stored(attempt_id).status, "available")

    def test_an_attempt_this_controller_may_not_query_is_never_queried(self):
        _, attempt_id, _ = self.finished()
        with mock.patch.object(self.admission, "operable", return_value="user_session_required"):
            self.assertEqual(self.collector.collect(), 0)
        self.assertEqual(self.sacct_batches(), [])
        stored = self.stored(attempt_id)
        self.assertEqual((stored.status, stored.reason), ("unavailable", "user_session_required"))

    def test_another_platforms_jobs_are_left_alone(self):
        self.finished()
        other = mock.Mock(wraps=self.admission)
        other.platform_id = uuid.uuid4()
        other.registry = self.admission.registry
        other.backend = self.admission.backend
        self.assertEqual(AccountingCollector(other, self.policy).collect(), 0)
        self.assertEqual(len(self.queue()), 1)

    def test_operators_read_the_raw_record(self):
        _, attempt_id, _ = self.finished()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(db_cli._print_accounting(self.db, attempt_id), 0)
        self.assertIn("queued", out.getvalue())
        self.collector.collect()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(db_cli._print_accounting(self.db, attempt_id), 0)
        text = out.getvalue()
        self.assertIn("slurm_account: proj", text)
        self.assertIn("raw:", text)
        self.assertIn(".batch|", text)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(db_cli._print_accounting(self.db, attempt_id + 1000), 1)


class ConsoleAccountingTests(_ConsoleExecutionsBase):
    def test_members_see_accounting_but_never_the_account_or_unix_user(self):
        execution_id = self.submit_as(self.member)
        detail = self.ok("GET", self.path(execution_id), self.member)
        self.assertEqual(detail["attempts"][-1]["accounting"], {"status": "pending"})
        job_id = detail["execution"]["slurm_job_id"]
        self.hpc.set_accounting(job_id, {"Account": "proj", "User": "hpc-user-canary"})
        AccountingCollector(self.admission, AccountingPolicy()).collect()
        for user in (self.member, self.owner, self.admin):
            with self.subTest(user=user):
                status, _, body = self.raw("GET", self.path(execution_id), user)
                self.assertEqual(status, 200)
                self.assertNotIn(b"hpc-user-canary", body)
                self.assertNotIn(b'"proj"', body)
                self.assertNotIn(b"slurm_account", body)
                self.assertNotIn(b"slurm_user", body)
                self.assertNotIn(b'"raw"', body)
                detail = self.ok("GET", self.path(execution_id), user)
                accounting = detail["attempts"][-1]["accounting"]
                self.assertEqual(accounting["status"], "available")
                self.assertEqual(accounting["state"], "COMPLETED")
                self.assertEqual(accounting["queue_wait_seconds"], 30)
                self.assertEqual(accounting["max_rss_bytes"], 2 << 20)
                self.assertEqual(accounting["node_list"], "fake-node1")
        # A viewer still sees no run at all.
        code, _ = self.api("GET", self.path(execution_id), self.viewer)
        self.assertEqual(code, 403)

    def test_the_console_never_shows_the_cancellers_uid(self):
        execution_id = self.submit_as(self.member)
        job_id = self.ok("GET", self.path(execution_id), self.member)["execution"]["slurm_job_id"]
        self.hpc.set_accounting(job_id, {"State": "CANCELLED by 51234"})
        AccountingCollector(self.admission, AccountingPolicy()).collect()
        for user in (self.member, self.owner):
            with self.subTest(user=user):
                status, _, body = self.raw("GET", self.path(execution_id), user)
                self.assertEqual(status, 200)
                self.assertNotIn(b"51234", body)
                accounting = json.loads(body)["attempts"][-1]["accounting"]
                self.assertEqual(accounting["state"], "CANCELLED")

    def test_a_run_from_before_collection_shows_no_accounting(self):
        execution_id = self.submit_as(self.member)
        self.sql("DELETE FROM attempt_accounting_queue")
        detail = self.ok("GET", self.path(execution_id), self.member)
        self.assertIsNone(detail["attempts"][-1]["accounting"])
