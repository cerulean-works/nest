"""The batched observation of live attempts' Slurm states (#462).

Every test but the last two groups serves a real `RegistryAdmission` against a
real PostgreSQL (`NEST_TEST_DATABASE_URL`, see `postgres_fixture`) and the
`FakeHpc` login node, whose shims log every `squeue` and `sacct`. The observer
runs one pass by hand, so each test states exactly which commands the pass sent.

The central assertions: one pass asks Slurm for every live attempt of the
Platform in one `squeue`, and one `sacct` for the jobs that left the queue,
whatever their number; it settles an attempt through the same transitions as a
status query and the settle sweep, without the sweep's age threshold; and
nothing else moves an attempt: not a failed command, a job Slurm reports nothing
for, another replica's pass, a Mode B or user-owned attempt, or an attempt an
RPC of this Controller is still waiting on.
"""

import logging
import time
import unittest
from datetime import timedelta
from itertools import count
from pathlib import Path
from typing import ClassVar
from unittest import mock

from postgres_fixture import connect
from test_registry_admission import _Base

from nest import observation
from nest.admission import RegistryAdmission
from nest.backends.slurm import SlurmBackend, latest_job_state
from nest.config import MAX_OBSERVE_INTERVAL, ConfigError, load_controller_config
from nest.controller import build_observer
from nest.observation import OUTCOME_READS_PER_PASS, AttemptObserver
from nest.proto import execution_pb2

INTERVAL = 60
PIN = "SHA256:abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"


def queried(call: dict) -> list[int]:
    """The job IDs one logged `squeue` or `sacct` call named."""
    [flag] = [arg for arg in call["argv"] if arg.startswith("--jobs=")]
    return [int(job_id) for job_id in flag.split("=", 1)[1].split(",")]


class _Observing(_Base):
    def status(self, job_id: int) -> str:
        """The state a status query of the job's execution answers."""
        return self.stub.GetJobStatus(
            execution_pb2.JobStatusRequest(job_id=job_id), timeout=30, metadata=self.metadata()
        ).state

    def observer(
        self, interval: float = INTERVAL, pending_grace: timedelta | None = None
    ) -> AttemptObserver:
        return AttemptObserver(
            self.admission,
            interval=interval,
            pending_grace=timedelta(0) if pending_grace is None else pending_grace,
        )

    def held_jobs(self, count: int = 1) -> list[int]:
        """Submits `count` batch jobs held `RUNNING`; their Slurm job IDs, oldest first."""
        self.hpc.hold_jobs("RUNNING")
        return [self.submit().job_id for _ in range(count)]

    def rewrite(self, query: str, *params) -> None:
        """Runs an `UPDATE` of columns a live attempt may not change (`B`'s port, the
        execution authority), as a submission in that mode would have written them."""
        with connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute("ALTER TABLE execution_attempts DISABLE TRIGGER USER")
            try:
                cursor.execute(query, params)
            finally:
                cursor.execute("ALTER TABLE execution_attempts ENABLE TRIGGER USER")

    def open_lease(self) -> None:
        """Ends the Platform's observation lease, as the passing of the interval does."""
        self.sql("UPDATE slurm_observers SET last_query_at = now() - interval '2 minutes'")

    def commands(self, tool: str) -> list[list[int]]:
        """The job IDs each logged call of `tool` named, oldest first."""
        return [queried(call) for call in self.hpc.calls(tool)]

    def signals(self, logs: list[str]) -> list[str]:
        """The observation signal lines among logged messages."""
        return [
            message
            for message in (line.split("INFO:nest.signal:", 1)[-1].strip() for line in logs)
            if message.startswith(("signal slurm_command", "signal observe"))
        ]

    def states(self) -> list[tuple]:
        """Each attempt's status and Slurm state, oldest first."""
        return [
            (a["status"], a["slurm_state"])
            for a in self.sql("SELECT status, slurm_state FROM execution_attempts ORDER BY id")
        ]

    def assert_live(self, job_id: int) -> None:
        """The attempt of `job_id` is neither final: still `submitted` or `running`."""
        [attempt] = self.sql(
            "SELECT status FROM execution_attempts WHERE slurm_job_id = %s", job_id
        )
        self.assertIn(attempt["status"], ("submitted", "running"))

    def observing(self):
        """`assertLogs` for the signal logger; its records' messages."""
        return self.assertLogs("nest.signal", logging.INFO)


class PassTests(_Observing):
    def test_one_pass_settles_a_finished_job_no_client_asks_for(self):
        first, second = self.held_jobs(2)
        self.hpc.set_job_state(first, "COMPLETED")
        before = self.states()
        # The sweep's age threshold has not passed, and nothing else has asked.
        self.assertEqual(self.admission.settle(timedelta(hours=1)), 0)
        self.assertEqual(self.states(), before)

        with self.observing() as logs:
            self.assertTrue(self.observer().observe())

        # One squeue for both attempts; one sacct, for the job that left the queue.
        # squeue exited unsuccessfully because of that finished job, after listing
        # the other: its answer is read all the same.
        self.assertEqual(self.commands("squeue"), [[first, second]])
        self.assertEqual(self.commands("sacct"), [[first]])
        settled, live = self.states()
        self.assertEqual((settled[0], settled[1]), ("succeeded", "COMPLETED"))
        # The job still in the queue is `running`, as `squeue` reports it.
        self.assertEqual(live, ("running", "RUNNING"))
        self.assertEqual(
            self.signals(logs.output),
            [
                "signal slurm_command command=squeue",
                "signal slurm_command command=sacct",
                "signal observe outcome=ok observed=few changed=some",
            ],
        )

    def test_a_job_still_in_the_queue_needs_no_accounting_query(self):
        (job_id,) = self.held_jobs()
        with self.observing() as logs:
            self.assertTrue(self.observer().observe())
        self.assertEqual(self.commands("squeue"), [[job_id]])
        self.assertEqual(self.commands("sacct"), [])
        # Only what the queue says is recorded.
        self.assertEqual(self.states(), [("running", "RUNNING")])
        self.assertEqual(
            self.signals(logs.output)[1:], ["signal observe outcome=ok observed=few changed=some"]
        )

    def test_many_jobs_cost_two_commands_per_chunk(self):
        jobs = self.held_jobs(5)
        self.hpc.set_job_state(jobs[0], "COMPLETED")
        self.hpc.set_job_state(jobs[4], "COMPLETED")
        with mock.patch.object(SlurmBackend, "STATUS_CHUNK", 2), self.observing() as logs:
            self.assertTrue(self.observer().observe())
        self.assertEqual(self.commands("squeue"), [jobs[0:2], jobs[2:4], jobs[4:5]])
        # Only a chunk with a job that left the queue asks the accounting base.
        self.assertEqual(self.commands("sacct"), [[jobs[0]], [jobs[4]]])
        self.assertEqual(
            [status for status, _ in self.states()], ["succeeded", *(["running"] * 3), "succeeded"]
        )
        self.assertEqual(
            self.signals(logs.output),
            [
                "signal slurm_command command=squeue",
                "signal slurm_command command=sacct",
                "signal slurm_command command=squeue",
                "signal slurm_command command=squeue",
                "signal slurm_command command=sacct",
                "signal observe outcome=ok observed=few changed=some",
            ],
        )

    def test_nothing_to_observe_asks_nothing_and_takes_no_lease(self):
        with self.assertNoLogs("nest.signal", logging.INFO):
            self.assertFalse(self.observer().observe())
        self.assertEqual(self.sql("SELECT * FROM slurm_observers"), [])
        self.assertEqual((self.commands("squeue"), self.commands("sacct")), ([], []))

    def test_the_pass_reads_no_accounting_and_leaves_it_to_the_collector(self):
        (job_id,) = self.held_jobs()
        self.hpc.set_job_state(job_id, "COMPLETED")
        with self.observing():
            self.assertTrue(self.observer().observe())
        # Every sacct the pass ran named job IDs for their state; none asked for
        # what a job consumed.
        [call] = self.hpc.calls("sacct")
        self.assertIn("-X", call["argv"])
        self.assertIn("-D", call["argv"])  # Every run of a requeued job.
        self.assertNotIn("--name", call["argv"])
        # The final attempt is queued for the accounting collector, as any other.
        [queued] = self.sql("SELECT status, slurm_job_id FROM execution_attempt_accounting")
        self.assertEqual(tuple(queued.values()), ("pending", job_id))

    def test_a_requeued_job_is_settled_by_its_last_run(self):
        (job_id,) = self.held_jobs()
        self.hpc.accounting_from_request()
        self.hpc.requeue(job_id, state="PREEMPTED")
        self.hpc.set_job_state(job_id, "COMPLETED")
        with self.observing():
            self.assertTrue(self.observer().observe())
        self.assertEqual(self.commands("sacct"), [[job_id]])
        self.assertEqual(self.states(), [("succeeded", "COMPLETED")])

    def test_a_requeued_job_that_ended_badly_fails_its_attempt(self):
        (job_id,) = self.held_jobs()
        self.hpc.accounting_from_request()
        self.hpc.requeue(job_id, state="PREEMPTED")
        self.hpc.set_job_state(job_id, "FAILED")
        with self.observing() as logs:
            self.assertTrue(self.observer().observe())
        self.assertEqual(self.states(), [("failed", "FAILED")])
        [attempt] = self.attempts()
        self.assertEqual(attempt["error_kind"], "slurm_job_failed")
        # Queued for the accounting collector, as every final attempt with a job.
        [queued] = self.sql("SELECT status FROM execution_attempt_accounting")
        self.assertEqual(queued["status"], "pending")
        self.assertEqual(
            self.signals(logs.output)[-1], "signal observe outcome=ok observed=few changed=some"
        )

    def test_a_job_that_may_have_been_requeued_is_left_to_the_sweep(self):
        # Only PREEMPTED or NODE_FAIL: Slurm may have requeued the job while its
        # next run has no record yet, so the pass cannot call it final.
        for state in ("PREEMPTED", "NODE_FAIL"):
            with self.subTest(state=state):
                (job_id,) = self.held_jobs()
                self.hpc.set_job_state(job_id, state)
                self.open_lease()
                with self.observing() as logs:
                    self.assertTrue(self.observer().observe())
                self.assertEqual(self.commands("sacct")[-1], [job_id])
                self.assert_live(job_id)
                self.assertEqual(self.states()[-1], ("submitted", None))
                self.assertEqual(
                    self.signals(logs.output)[-1],
                    "signal observe outcome=ok observed=none changed=none",
                )
                # The sweep settles it from the same state, as before.
                self.assertEqual(self.admission.settle(timedelta(0)), 1)
                self.assertEqual(self.states()[-1], ("failed", state))

    def test_a_preempted_job_that_runs_again_is_running(self):
        (job_id,) = self.held_jobs()
        self.hpc.accounting_from_request()
        self.hpc.requeue(job_id, state="PREEMPTED")
        self.hpc.set_job_state(job_id, "PREEMPTED")
        self.open_lease()
        with self.observing():
            self.assertTrue(self.observer().observe())
        self.assert_live(job_id)
        # Its next run starts: the queue lists it, and the pass records that.
        self.hpc.set_job_state(job_id, "RUNNING")
        self.open_lease()
        with self.observing():
            self.assertTrue(self.observer().observe())
        self.assertEqual(self.states(), [("running", "RUNNING")])

    def test_a_pending_job_leaves_its_attempt_submitted(self):
        self.hpc.hold_jobs("PENDING", reason="Priority")
        self.submit()
        with self.observing() as logs:
            self.assertTrue(self.observer().observe())
        self.assertEqual(self.commands("sacct"), [])
        # Reported, but not a state that moves an attempt.
        self.assertEqual(self.states(), [("submitted", None)])
        self.assertEqual(
            self.signals(logs.output)[-1], "signal observe outcome=ok observed=few changed=none"
        )

    def test_the_per_job_query_and_the_pass_agree_on_a_requeued_job(self):
        (job_id,) = self.held_jobs()
        self.hpc.accounting_from_request()
        self.hpc.requeue(job_id)
        self.hpc.set_job_state(job_id, "COMPLETED")
        backend = self.admission.backend
        # Outside a pass, a backend query emits no signal of its own.
        with self.assertNoLogs("nest.signal", logging.INFO):
            self.assertEqual(backend.final_states([job_id]), {job_id: "COMPLETED"})
            self.assertEqual(backend.job_info(job_id).state, "COMPLETED")
        # Each `sacct` of the job saw every run.
        self.assertEqual(len(self.hpc.calls("sacct")), 2)
        for call in self.hpc.calls("sacct"):
            self.assertTrue({"-D", "--duplicates"} & set(call["argv"]), call["argv"])


class NothingMovesTests(_Observing):
    """What leaves a live attempt as it is, its reservation kept."""

    def test_a_job_that_left_the_queue_with_no_record_yet_is_left_alone(self):
        (job_id,) = self.held_jobs()
        self.hpc.set_job_state(job_id, "COMPLETED")
        self.hpc.hide_accounting(job_id)  # slurmdbd has not recorded the job yet.
        before = self.states()
        with self.observing() as logs:
            self.assertTrue(self.observer().observe())
        self.assertEqual(self.commands("sacct"), [[job_id]])
        self.assertEqual(self.states(), before)
        self.assertEqual(
            self.signals(logs.output)[-1:], ["signal observe outcome=ok observed=none changed=none"]
        )
        # The record arriving is all the next pass needs.
        self.hpc.hide_accounting(job_id, False)
        self.open_lease()
        self.assertTrue(self.observer().observe())
        self.assertEqual(self.states(), [("succeeded", "COMPLETED")])

    def test_a_failed_squeue_leaves_every_attempt_as_it_was(self):
        jobs = self.held_jobs(2)
        self.hpc.set_job_state(jobs[0], "COMPLETED")
        before = self.states()
        (self.hpc.state / "squeue-jobs-fails").write_text("")
        with self.observing() as logs:
            self.assertTrue(self.observer().observe())
        (self.hpc.state / "squeue-jobs-fails").unlink()
        self.assertEqual(self.states(), before)
        self.assertEqual(self.commands("sacct"), [])
        self.assertEqual(
            self.signals(logs.output),
            [
                "signal slurm_command command=squeue_failed",
                "signal observe outcome=failed observed=none changed=none",
            ],
        )
        # The failure is not final: the next pass, once the lease has ended, settles it.
        self.open_lease()
        self.assertTrue(self.observer().observe())
        self.assertEqual([s for s, _ in self.states()], ["succeeded", "running"])

    def test_an_answer_that_leaves_a_job_out_beside_an_error_fails_its_chunk(self):
        # `squeue` lists one job, prints another error and lists the second job
        # not at all: the second is not known to have left the queue, so nothing of
        # the chunk is answered or asked of the accounting base.
        first, second = self.held_jobs(2)
        before = self.states()
        self.hpc.drop_queue_rows([second], "slurm_load_jobs error: Socket timed out")
        with self.observing() as logs:
            self.assertTrue(self.observer().observe())
        self.hpc.clear_queue_rows()
        self.assertEqual(self.commands("squeue"), [[first, second]])
        self.assertEqual(self.commands("sacct"), [])
        self.assertEqual(self.states(), before)
        self.assertEqual(
            self.signals(logs.output),
            [
                "signal slurm_command command=squeue_failed",
                "signal observe outcome=failed observed=none changed=none",
            ],
        )
        # A complete answer is all the next pass needs: both jobs are then `running`.
        self.open_lease()
        self.assertTrue(self.observer().observe())
        self.assertEqual(self.commands("squeue")[-1:], [[first, second]])
        self.assertEqual(self.states(), [("running", "RUNNING")] * 2)

    def test_a_chunk_that_fails_beside_an_error_costs_the_other_chunks_nothing(self):
        jobs = self.held_jobs(4)
        self.hpc.set_job_state(jobs[1], "COMPLETED")
        self.hpc.set_job_state(jobs[3], "COMPLETED")
        self.hpc.drop_queue_rows([jobs[2]], "slurm_load_jobs error: Socket timed out")
        backend = self.admission.backend
        with (
            mock.patch.object(SlurmBackend, "STATUS_CHUNK", 2),
            mock.patch.object(backend, "final_states", wraps=backend.final_states) as accounting,
            self.observing(),
        ):
            self.assertTrue(self.observer().observe())
        self.assertEqual(self.commands("squeue"), [jobs[0:2], jobs[2:4]])
        # The first chunk is answered as usual; the failed one is not applied at
        # all, so it sends nothing to accounting and its jobs stay as they were.
        accounting.assert_called_once_with([jobs[1]])
        self.assertEqual(
            [s for s, _ in self.states()], ["running", "succeeded", "submitted", "submitted"]
        )
        self.hpc.clear_queue_rows()
        self.open_lease()
        self.assertTrue(self.observer().observe())
        self.assertEqual([s for s, _ in self.states()], ["running", "succeeded"] * 2)

    def test_a_failed_sacct_leaves_the_departed_job_as_it_was(self):
        (job_id,) = self.held_jobs()
        self.hpc.set_job_state(job_id, "COMPLETED")
        before = self.states()
        (self.hpc.state / "sacct-jobs-fails").write_text("")
        with self.observing() as logs:
            self.assertTrue(self.observer().observe())
        (self.hpc.state / "sacct-jobs-fails").unlink()
        self.assertEqual(self.states(), before)
        self.assertEqual(
            self.signals(logs.output),
            [
                "signal slurm_command command=squeue",
                "signal slurm_command command=sacct_failed",
                "signal observe outcome=failed observed=none changed=none",
            ],
        )
        self.open_lease()
        self.assertTrue(self.observer().observe())
        self.assertEqual(self.states(), [("succeeded", "COMPLETED")])

    def test_a_failed_sacct_of_one_chunk_keeps_the_others(self):
        jobs = self.held_jobs(3)
        self.hpc.set_job_state(jobs[1], "COMPLETED")
        self.hpc.set_job_state(jobs[2], "COMPLETED")
        backend = self.admission.backend
        answer = backend.final_states
        # The accounting base answers every chunk but the first one asked.
        answers = iter([OSError("answer lost"), None])

        def answer_or_lost(job_ids: list[int]) -> dict[int, str]:
            failure = next(answers)
            if failure is not None:
                raise failure
            return answer(job_ids)

        with (
            mock.patch.object(SlurmBackend, "STATUS_CHUNK", 2),
            mock.patch.object(backend, "final_states", side_effect=answer_or_lost),
            self.observing() as logs,
        ):
            self.assertTrue(self.observer().observe())
        self.assertEqual(self.commands("sacct"), [[jobs[2]]])  # The failed one never ran.
        self.assert_live(jobs[1])
        self.assertEqual([s for s, _ in self.states()], ["running", "submitted", "succeeded"])
        self.assertEqual(
            self.signals(logs.output)[-1], "signal observe outcome=failed observed=few changed=some"
        )

    def test_an_unknown_state_settles_nothing(self):
        (job_id,) = self.held_jobs()
        self.hpc.set_job_state(job_id, "COMPLETED")
        self.hpc.set_accounting(job_id, State="UNKNOWN")
        before = self.states()
        with self.observing() as logs:
            self.assertTrue(self.observer().observe())
        self.assert_live(job_id)
        self.assertEqual(self.states(), before)
        self.assertEqual(
            self.signals(logs.output)[-1:], ["signal observe outcome=ok observed=few changed=none"]
        )

    def test_a_mode_b_attempt_is_never_asked_for(self):
        (job_id,) = self.held_jobs()
        self.hpc.set_job_state(job_id, "COMPLETED")
        self.rewrite(
            "UPDATE execution_attempts SET transport_mode = 'B', login_node_port = 22, "
            "host_key_pin_ref = %s WHERE slurm_job_id = %s",
            PIN,
            job_id,
        )
        with self.assertNoLogs("nest.signal", logging.INFO):
            self.assertFalse(self.observer().observe())
        self.assertEqual((self.commands("squeue"), self.commands("sacct")), ([], []))
        self.assert_live(job_id)
        [attempt] = self.registry.live_attempts(self.platform_id)
        self.assertEqual(self.admission.operable(attempt), "user_session_required")

    def test_a_user_owned_attempt_is_never_asked_for(self):
        (job_id,) = self.held_jobs()
        self.hpc.set_job_state(job_id, "COMPLETED")
        self.rewrite(
            "UPDATE execution_attempts SET execution_authority = 'user_owned', "
            "platform_authority_policy_version = 1, project_authority_policy_version = 1, "
            "hpc_binding_id = 'binding-1', hpc_binding_version = 1 "
            "WHERE slurm_job_id = %s",
            job_id,
        )
        with self.assertNoLogs("nest.signal", logging.INFO):
            self.assertFalse(self.observer().observe())
        self.assertEqual((self.commands("squeue"), self.commands("sacct")), ([], []))
        self.assert_live(job_id)
        [attempt] = self.registry.live_attempts(self.platform_id)
        self.assertEqual(self.admission.operable(attempt), "user_session_required")

    def test_an_attempt_an_rpc_waits_on_is_left_to_it(self):
        (job_id,) = self.held_jobs()
        [attempt] = self.attempts()
        self.hpc.set_job_state(job_id, "COMPLETED")
        with (
            mock.patch.object(self.admission, "_waiting", {attempt["id"]}),
            self.assertNoLogs("nest.signal", logging.INFO),
        ):
            self.assertFalse(self.observer().observe())
        self.assertEqual((self.commands("squeue"), self.commands("sacct")), ([], []))
        self.assert_live(job_id)
        # The RPC's own query, or the next pass, settles it.
        self.assertEqual(self.status(job_id), "COMPLETED")
        self.assertEqual(self.states(), [("succeeded", "COMPLETED")])


class LeaseTests(_Observing):
    def another(self) -> AttemptObserver:
        """A pass of the same Platform, as a second replica would run it: its own
        registry connection, and an admission that shares the backend."""
        replica = self.admission.__class__(
            self.open_database(), self.backend, self.profile, self.platform_id
        )
        return AttemptObserver(replica, interval=INTERVAL, pending_grace=timedelta(0))

    def test_one_pass_of_the_platform_per_interval_whatever_the_replicas(self):
        finished, live = self.held_jobs(2)
        self.hpc.set_job_state(finished, "COMPLETED")
        other = self.another()
        self.assertTrue(other.observe())
        self.assertEqual(self.states(), [("succeeded", "COMPLETED"), ("running", "RUNNING")])
        # Within the interval, neither replica asks Slurm again.
        self.assertFalse(other.observe())
        self.assertFalse(self.observer().observe())
        self.assertEqual(self.commands("squeue"), [[finished, live]])
        self.assertEqual(self.commands("sacct"), [[finished]])
        [lease] = self.sql("SELECT platform_id FROM slurm_observers")
        self.assertEqual(lease["platform_id"], self.platform_id)
        self.open_lease()
        self.assertTrue(self.observer().observe())
        # Only the attempt still live is asked for.
        self.assertEqual(self.commands("squeue"), [[finished, live], [live]])
        self.assertEqual(self.commands("sacct"), [[finished]])

    def test_the_lease_ends_with_the_observers_interval(self):
        self.held_jobs()
        self.assertTrue(self.observer(interval=1).observe())
        self.assertFalse(self.observer(interval=1).observe())
        deadline = time.monotonic() + 10
        while not self.observer(interval=1).observe():
            self.assertLess(time.monotonic(), deadline, "the lease never ended")
        self.assertEqual(len(self.commands("squeue")), 2)


class ExecutionAttemptTests(_Observing):
    """An `execution` attempt settles from its outcome record, as with `settle`."""

    def setUp(self):
        super().setUp()
        self.hpc.hold_jobs(None)  # Jobs run to their end.

    @property
    def train(self):
        """A function cloudpickle sends by value, since it is defined here."""

        def train():
            raise RuntimeError("CUDA error: device-side assert triggered")

        return train

    def record_nothing_on_completion(self):
        """The Execute RPC records nothing itself, as when a status query wins the race."""
        patcher = mock.patch.object(RegistryAdmission, "completed", autospec=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def remove_outcome_after_the_job(self):
        """The job completes, but its outcome record is not visible to the login node."""
        original = SlurmBackend.wait_result
        hidden: list[Path] = []

        def hide(backend, job_id, job_dir, *args, **kwargs):
            result = original(backend, job_id, job_dir, *args, **kwargs)
            record = Path(job_dir) / "outcome.json"
            hidden.append(record.with_name("outcome.hidden"))
            record.rename(hidden[-1])
            return result

        patcher = mock.patch.object(SlurmBackend, "wait_result", autospec=True, side_effect=hide)
        patcher.start()
        self.addCleanup(patcher.stop)

    def pending_execution(self):
        """An `execution` attempt whose job completed without its record being
        read, so the RPC returned with the attempt still `submitted`."""
        self.record_nothing_on_completion()
        self.execute()
        [attempt] = self.attempts()
        return attempt

    def test_a_completed_attempt_is_settled_from_its_outcome_record(self):
        self.pending_execution()
        with self.observing() as logs:
            self.assertTrue(self.observer().observe())
        [settled] = self.attempts()
        self.assertEqual((settled["status"], settled["slurm_state"]), ("succeeded", "COMPLETED"))
        self.assertEqual(
            self.signals(logs.output)[-1:], ["signal observe outcome=ok observed=few changed=some"]
        )

    def test_a_missing_outcome_record_waits_for_the_grace_then_fails(self):
        self.remove_outcome_after_the_job()
        self.execute(self.train)
        [attempt] = self.attempts()
        self.assertEqual(attempt["error_kind"], "remote_outcome_pending")
        with self.observing():
            # With a grace to keep, the pass marks nothing and waits.
            self.assertTrue(self.observer(pending_grace=timedelta(hours=1)).observe())
        self.assertEqual(self.attempts()[0]["status"], "submitted")
        self.open_lease()
        with self.observing():
            self.assertTrue(self.observer(pending_grace=timedelta(0)).observe())
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["error_kind"]), ("failed", "remote_outcome_missing")
        )

    def test_one_pass_reads_at_most_so_many_outcome_records_and_resumes(self):
        self.record_nothing_on_completion()
        for _ in range(3):
            self.execute()
        jobs = [a["slurm_job_id"] for a in self.attempts()]
        live = jobs
        for _ in range(3):
            self.open_lease()
            with self.observing(), mock.patch.object(observation, "OUTCOME_READS_PER_PASS", 1):
                self.assertTrue(self.observer().observe())
            # Every live attempt is asked for; one outcome record is read per pass.
            self.assertEqual(self.commands("squeue")[-1], live)
            live = [
                j
                for j in jobs
                if self.sql(
                    "SELECT 1 FROM execution_attempts WHERE slurm_job_id = %s AND status = 'submitted'",
                    j,
                )
            ]
        self.assertEqual(live, [])
        self.assertEqual([a["status"] for a in self.attempts()], ["succeeded"] * 3)
        self.assertEqual(OUTCOME_READS_PER_PASS, 20)


class ThreadTests(_Observing):
    def test_the_loop_settles_a_job_once_it_leaves_the_queue(self):
        (job_id,) = self.held_jobs()
        self.hpc.set_job_state(job_id, "COMPLETED")
        observer = self.observer(interval=0.05).start()
        deadline = time.monotonic() + 10
        while self.states() != [("succeeded", "COMPLETED")]:
            self.assertLess(time.monotonic(), deadline, "the pass never settled the job")
            time.sleep(0.05)
        observer.stop()
        self.assertFalse(observer._thread.is_alive())

    def test_one_bad_pass_does_not_stop_the_next(self):
        (job_id,) = self.held_jobs()
        self.hpc.set_job_state(job_id, "COMPLETED")
        observer = self.observer(interval=0.05)
        passes = count()

        def first_pass_fails() -> object:
            if next(passes) == 0:
                raise OSError("boom")
            return mock.DEFAULT  # Every later pass runs as it is.

        with (
            mock.patch.object(
                observer, "observe", wraps=observer.observe, side_effect=first_pass_fails
            ) as broken,
            self.observing() as logs,
        ):
            observer.start()
            deadline = time.monotonic() + 10
            while self.states() != [("succeeded", "COMPLETED")]:
                self.assertLess(time.monotonic(), deadline, "the second pass never ran")
                time.sleep(0.05)
            observer.stop()
        self.assertGreaterEqual(broken.call_count, 2)
        self.assertEqual(
            [m.split("INFO:nest.signal:")[-1] for m in logs.output][:2],
            [
                "signal observe outcome=failed observed=none changed=none",
                "signal slurm_command command=squeue",
            ],
        )


class LatestRunTests(unittest.TestCase):
    """The state taken from several accounting records of one job."""

    def test_the_latest_run_that_is_not_a_requeue_wins(self):
        self.assertEqual(latest_job_state([]), "")
        self.assertEqual(latest_job_state(["COMPLETED"]), "COMPLETED")
        self.assertEqual(latest_job_state(["REQUEUED", "RUNNING"]), "RUNNING")
        self.assertEqual(latest_job_state(["PREEMPTED", "REQUEUED", "COMPLETED"]), "COMPLETED")
        # A job whose every record is a requeue marker keeps the last one.
        self.assertEqual(latest_job_state(["REQUEUED", "REQUEUE_HOLD"]), "REQUEUE_HOLD")


class SettingsTests(unittest.TestCase):
    BASE: ClassVar[dict[str, str]] = {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "login.example.org",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_PARTITION": "dev",
        "NEST_SLURM_WORKDIR": "/work/nest",
        "NEST_SLURM_SSH_USER": "nestop",
        "NEST_SLURM_ALLOWED_HOSTS": "login.example.org",
        "NEST_ALLOW_PLAINTEXT": "true",
        "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
    }

    def test_the_pass_is_off_by_default(self):
        config = load_controller_config(self.BASE)
        self.assertIsNone(config.observe_interval)
        self.assertEqual(config.summary()["observe_interval"], None)
        self.assertIsNone(build_observer(config, None))

    def test_an_empty_value_leaves_the_pass_off(self):
        self.assertIsNone(
            load_controller_config({**self.BASE, "NEST_OBSERVE_INTERVAL": ""}).observe_interval
        )

    def test_the_interval_is_a_whole_number_of_seconds_of_at_least_ten(self):
        registry = {**self.BASE, "NEST_EXECUTION_REGISTRY": "required"}
        for value in ("10", "300"):
            with self.subTest(value=value):
                config = load_controller_config({**registry, "NEST_OBSERVE_INTERVAL": value})
                self.assertEqual(config.observe_interval, int(value))
                self.assertEqual(config.summary()["observe_interval"], int(value))
        for value in ("0", "9", "10.5", "-30", "abc"):
            with self.subTest(value=value), self.assertRaises(ConfigError) as caught:
                load_controller_config({**registry, "NEST_OBSERVE_INTERVAL": value})
            self.assertIn("NEST_OBSERVE_INTERVAL", str(caught.exception))
            self.assertIn("at least 10", str(caught.exception))

    def test_the_interval_is_at_most_a_day(self):
        registry = {**self.BASE, "NEST_EXECUTION_REGISTRY": "required"}
        top = str(MAX_OBSERVE_INTERVAL)
        self.assertEqual(
            load_controller_config({**registry, "NEST_OBSERVE_INTERVAL": top}).observe_interval,
            MAX_OBSERVE_INTERVAL,
        )
        above = str(MAX_OBSERVE_INTERVAL + 1)
        for value in (above, "9" * 400):
            with self.subTest(value=value[:12]), self.assertRaises(ConfigError) as caught:
                load_controller_config({**registry, "NEST_OBSERVE_INTERVAL": value})
            self.assertIn("at most 86400", str(caught.exception))
        self.assertEqual(MAX_OBSERVE_INTERVAL, 86400)

    def test_the_pass_needs_the_execution_registry_and_its_database(self):
        enabled = {**self.BASE, "NEST_OBSERVE_INTERVAL": "60"}
        # The registry is the default with a database; the legacy admission has no
        # attempts to observe.
        with self.assertRaises(ConfigError) as caught:
            load_controller_config({**enabled, "NEST_EXECUTION_REGISTRY": "legacy"})
        self.assertIn(
            "NEST_OBSERVE_INTERVAL needs NEST_EXECUTION_REGISTRY=required", str(caught.exception)
        )
        without_database = {k: v for k, v in enabled.items() if k != "NEST_DATABASE_URL"}
        with self.assertRaises(ConfigError) as caught:
            load_controller_config(without_database)
        self.assertIn(
            "NEST_OBSERVE_INTERVAL needs NEST_EXECUTION_REGISTRY=required", str(caught.exception)
        )
