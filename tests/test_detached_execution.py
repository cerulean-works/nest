"""Durable detached execution, lifecycle and cancellation (C03/C04, #125).

Every test serves the real gRPC `ExecutionService` with session authentication,
`RegistryAdmission` with admission limits, and a `DetachedRunner`, in process against
a real PostgreSQL (`NEST_TEST_DATABASE_URL`) and the `FakeHpc` login node, whose
shims record every `sbatch` and `scancel`. Faults are injected deterministically:
gates on staging and `sbatch`, held Slurm states, a lagging `scancel`, hung SSH, and
restart recovery run on a fresh database pool.

The central assertions: an accepted execution is committed and reserved before
anything reaches Slurm; a job is never submitted twice; a cancellation before the
first `sbatch` settles with no Slurm job, while one after it signals only the exact
recorded job and keeps the reservation until Slurm reports the job finished; and
nothing is ever reported as a success, or released, from absence of evidence.
"""

import dataclasses
import os
import sys
import threading
import time
import unittest
import uuid
from concurrent import futures
from datetime import timedelta
from typing import ClassVar, cast
from unittest import mock

import cloudpickle
import grpc
import psycopg
from test_admission_limits import _LimitsBase
from test_registry_admission import browser

import nest
from nest.admission import ChannelUnavailableError, RecoverySweeper, RegistryAdmission
from nest.backends.slurm import SlurmBackend
from nest.config import AdmissionLimits, ConfigError, load_controller_config
from nest.controller import ExecutionService
from nest.db import ExecutionRegistry
from nest.detached import DetachedRunner, describe
from nest.errors import ExecutionCancelledError, ExecutionUnknownError, RemoteExecutionError
from nest.proto import execution_pb2, execution_pb2_grpc

DETACHED_LIMITS = AdmissionLimits(
    active_per_user=4,
    active_per_project=5,
    active_per_platform=6,
    cpu_per_request=16,
    gpu_per_request=2,
    cpu_per_project=40,
    gpu_per_project=10,
    walltime_seconds=3600,
    submissions_per_minute=100,
    environment_builds=2,
)


def double(value):
    return value * 2


def explode():
    raise ValueError("boom")


# The worker cannot import this test module: send these functions by value.
cloudpickle.register_pickle_by_value(sys.modules[__name__])


class _DetachedBase(_LimitsBase):
    limits = DETACHED_LIMITS
    workers = 2
    queue_size = 4

    def serve(self, admission, backend=None):
        self.runner = DetachedRunner(admission, workers=self.workers, queue_size=self.queue_size)
        self.addCleanup(self.runner.stop)
        service = ExecutionService(
            backend or self.backend,
            executor="slurm",
            jobs=self.jobs,
            access=self.access,
            admission=admission,
            detached=self.runner,
        )
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=8))
        execution_pb2_grpc.add_ExecutionServiceServicer_to_server(service, server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        self.addCleanup(server.stop, None)
        self.address = f"127.0.0.1:{port}"
        channel = grpc.insecure_channel(self.address)
        self.addCleanup(channel.close)
        return execution_pb2_grpc.ExecutionServiceStub(channel)

    # RPC helpers --------------------------------------------------------------

    def submit_detached(self, func=double, args=(21,), wait=20.0, token=None, **extra):
        return self.stub.SubmitExecution(
            execution_pb2.SubmitExecutionRequest(
                payload=cloudpickle.dumps((func, args, {})), wait_seconds=wait
            ),
            timeout=60,
            metadata=self.metadata(token, **extra),
        )

    def status(self, execution_id, token=None):
        return self.stub.GetExecution(
            execution_pb2.GetExecutionRequest(execution_id=execution_id),
            timeout=30,
            metadata=self.metadata(token),
        )

    def cancel(self, execution_id, token=None):
        return self.stub.CancelExecution(
            execution_pb2.CancelExecutionRequest(execution_id=execution_id),
            timeout=30,
            metadata=self.metadata(token),
        )

    def result(self, execution_id, token=None):
        response = self.stub.GetExecutionResult(
            execution_pb2.GetExecutionRequest(execution_id=execution_id),
            timeout=30,
            metadata=self.metadata(token),
        )
        return cloudpickle.loads(response.result)

    def wait_state(self, execution_id, states, timeout=30.0):
        deadline = time.monotonic() + timeout
        while True:
            current = self.status(execution_id)
            if current.state in states:
                return current
            if time.monotonic() > deadline:
                self.fail(
                    f"execution stayed {current.state} ({current.error_kind}: "
                    f"{current.error_message} {current.detail}), wanted {states}"
                )
            time.sleep(0.05)

    def wait_runner_idle(self, timeout=30.0):
        """Waits until no detached job holds a runner place."""
        deadline = time.monotonic() + timeout
        total = self.runner.workers + self.runner.queue_size
        while True:
            taken = [self.runner._slots.acquire(blocking=False) for _ in range(total)]
            for got in taken:
                if got:
                    self.runner._slots.release()
            if all(taken):
                return
            if time.monotonic() > deadline:
                self.fail("the detached runner did not finish")
            time.sleep(0.05)

    def gate(self, method: str):
        """Blocks `SlurmBackend.<method>` until the returned event is set."""
        entered, release = threading.Event(), threading.Event()
        original = getattr(SlurmBackend, method)

        def gated(backend, *args, **kwargs):
            entered.set()
            assert release.wait(30), "gate never released"
            return original(backend, *args, **kwargs)

        patcher = mock.patch.object(SlurmBackend, method, autospec=True, side_effect=gated)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(release.set)
        return entered, release

    def scancels(self):
        return [int(call["job_id"]) for call in self.hpc.calls("scancel")]


class SubmissionTests(_DetachedBase):
    def test_submit_returns_a_durable_handle_and_result_without_blocking(self):
        accepted = self.submit_detached()
        self.assertRegex(accepted.execution_id, r"^[0-9a-f]{32}$")
        self.assertEqual(accepted.acknowledgement, "confirmed")
        [worker] = self.sbatch_calls()
        self.assertEqual(accepted.slurm_job_id, worker["job_id"])
        done = self.wait_state(accepted.execution_id, {"SUCCEEDED"})
        self.assertEqual((done.evidence, done.result_available), ("scheduler", True))
        self.assertEqual(self.result(accepted.execution_id), 42)
        # One execution, one attempt, one job, and its reservation released.
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["slurm_job_id"]), ("succeeded", worker["job_id"])
        )
        self.assertIsNotNone(attempt["sbatch_started_at"])
        self.assertEqual(self.held(), [])
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertIs(execution["requested_options"]["detached"], True)
        [audit] = self.audit.events(event="execution.submit_detached", limit=10)
        self.assertEqual(audit.details["acknowledgement"], "confirmed")

    def test_accepted_is_answered_before_sbatch_and_work_survives_the_client(self):
        entered, release = self.gate("stage_payload")
        # The client gives up almost at once; the Controller keeps going.
        with self.assertRaises(grpc.RpcError) as caught:
            self.stub.SubmitExecution(
                execution_pb2.SubmitExecutionRequest(
                    payload=cloudpickle.dumps((double, (4,), {})), wait_seconds=30
                ),
                timeout=1.0,
                metadata=self.metadata(),
            )
        self.assertEqual(
            cast(grpc.Call, caught.exception).code(), grpc.StatusCode.DEADLINE_EXCEEDED
        )
        self.assertTrue(entered.wait(10))
        [execution] = self.sql("SELECT execution_id FROM executions")
        execution_id = execution["execution_id"]
        preparing = self.status(execution_id)
        self.assertEqual((preparing.state, preparing.acknowledgement), ("PREPARING", "accepted"))
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(len(self.held()), 1)  # reserved before anything reached Slurm
        release.set()
        self.wait_state(execution_id, {"SUCCEEDED"})
        self.assertEqual(self.result(execution_id), 8)
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_zero_wait_answers_accepted_then_confirms(self):
        _entered, release = self.gate("stage_payload")
        accepted = self.submit_detached(wait=0)
        self.assertEqual((accepted.state, accepted.acknowledgement), ("PREPARING", "accepted"))
        self.assertEqual(accepted.slurm_job_id, 0)
        release.set()
        done = self.wait_state(accepted.execution_id, {"SUCCEEDED"})
        self.assertEqual(done.acknowledgement, "confirmed")

    def test_application_error_keeps_c02_semantics(self):
        accepted = self.submit_detached(func=explode, args=())
        failed = self.wait_state(accepted.execution_id, {"FAILED"})
        self.assertEqual(failed.error_kind, "remote_application_error")
        self.assertTrue(failed.result_available)
        record = self.result(accepted.execution_id)
        self.assertIs(record["__nest_remote_error_v1__"], True)
        self.assertEqual(record["type"], "builtins.ValueError")

    def test_retry_with_the_same_key_never_submits_twice(self):
        first = self.submit_detached(x_nest_idempotency_key="lost-response")
        again = self.submit_detached(x_nest_idempotency_key="lost-response")
        self.assertEqual(again.execution_id, first.execution_id)
        self.assertEqual(len(self.sbatch_calls()), 1)
        self.assertEqual(len(self.attempts()), 1)
        # A different call under the same key is refused, not merged.
        conflict = self.refused(
            lambda: self.submit_detached(args=(1,), x_nest_idempotency_key="lost-response")
        )
        self.assertEqual(conflict.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("idempotency_conflict", conflict.details())

    def test_retry_racing_the_first_attempt_returns_it(self):
        entered, release = self.gate("stage_payload")
        first = self.submit_detached(wait=0, x_nest_idempotency_key="racing")
        self.assertTrue(entered.wait(10))
        again = self.submit_detached(wait=0, x_nest_idempotency_key="racing")
        self.assertEqual(again.execution_id, first.execution_id)
        self.assertEqual(again.state, "PREPARING")
        release.set()
        self.wait_state(first.execution_id, {"SUCCEEDED"})
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_remote_stays_blocking_and_compatible(self):
        self.assertEqual(self.execute(lambda: 7), 7)
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertNotIn("detached", execution["requested_options"])

    def test_disabled_controller_refuses_before_registration(self):
        service = ExecutionService(
            self.backend,
            executor="slurm",
            jobs=self.jobs,
            access=self.access,
            admission=self.admission,
        )
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
        execution_pb2_grpc.add_ExecutionServiceServicer_to_server(service, server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        self.addCleanup(server.stop, None)
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        self.addCleanup(channel.close)
        stub = execution_pb2_grpc.ExecutionServiceStub(channel)
        error = self.refused(
            lambda: stub.SubmitExecution(
                execution_pb2.SubmitExecutionRequest(payload=cloudpickle.dumps((double, (1,), {}))),
                timeout=10,
                metadata=self.metadata(),
            )
        )
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(dict(error.trailing_metadata())["nest-error-kind"], "detached_disabled")
        self.assertEqual(self.sql("SELECT * FROM executions"), [])
        self.assert_nothing_sent()


class ConcurrencyTests(_DetachedBase):
    workers = 4

    def test_independent_jobs_overlap_within_atomic_limits(self):
        self.hpc.hold_jobs("PENDING", "Priority")
        with futures.ThreadPoolExecutor(max_workers=4) as pool:
            accepted = list(pool.map(lambda _: self.submit_detached(), range(4)))
        jobs = {a.slurm_job_id for a in accepted}
        self.assertEqual(len(jobs), 4)  # four outstanding, none waited for another
        self.assertTrue(all(a.state == "QUEUED" for a in accepted))
        self.assertEqual(len(self.held()), 4)
        # The fifth exceeds the per-User bound: refused before anything is registered.
        refused = self.refused(self.submit_detached)
        self.assertEqual(refused.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)
        self.assertIn("limit_active_per_user", refused.details())
        self.assertEqual(len(self.attempts()), 4)
        self.assertEqual(len(self.sbatch_calls()), 4)
        # Each finishes independently; reservations are released one by one.
        first, *rest = accepted
        self.hpc.set_job_state(first.slurm_job_id, "COMPLETED")
        # (no outcome record: a held job never ran, so it is not a success)
        self.assertNotEqual(self.status(first.execution_id).state, "SUCCEEDED")
        for other in rest:
            self.hpc.set_job_state(other.slurm_job_id, "FAILED")
            self.assertEqual(self.status(other.execution_id).state, "FAILED")
        self.assertEqual(len(self.held()), 1)


class RunnerCapacityTests(_DetachedBase):
    workers = 1
    queue_size = 2

    def test_runner_capacity_refuses_before_registration(self):
        _entered, release = self.gate("stage_payload")
        for _ in range(self.workers + self.queue_size):
            self.submit_detached(wait=0)
        refused = self.refused(lambda: self.submit_detached(wait=0))
        self.assertEqual(refused.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)
        self.assertEqual(
            dict(refused.trailing_metadata())["nest-error-kind"], "limit_detached_queue"
        )
        release.set()
        self.wait_runner_idle()

    def test_same_environment_cache_misses_are_coordinated(self):
        builds = []
        lock = threading.Lock()
        ready: set[str] = set()

        def prepare(backend, *, pyproject_toml, uv_lock, progress=None, **kwargs):
            # One build per environment: the cluster-side flock serializes builds,
            # and a later one finds the cache ready, as the build script does.
            key = (pyproject_toml + uv_lock).hex()
            with lock:
                if key not in ready:
                    if progress is not None:
                        progress.submitting()
                        progress.submitted(9000 + len(builds))
                    builds.append(key)
                    time.sleep(0.2)
                    if progress is not None:
                        progress.finished()
                    ready.add(key)
            return f"{self.hpc.base}/environments/{'a' * 64}"

        patcher = mock.patch.object(
            SlurmBackend, "prepare_environment_bytes", autospec=True, side_effect=prepare
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.hpc.hold_jobs("PENDING")
        request = execution_pb2.SubmitExecutionRequest(
            payload=cloudpickle.dumps((double, (1,), {})),
            environment=execution_pb2.EnvironmentFiles(
                pyproject_toml=b"[project]\nname='x'\n", uv_lock=b"version = 1\n"
            ),
            wait_seconds=20,
        )
        with futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    lambda _: self.stub.SubmitExecution(
                        request, timeout=60, metadata=self.metadata()
                    ),
                    range(2),
                )
            )
        self.assertEqual(len(builds), 1)
        self.assertEqual({r.state for r in results}, {"QUEUED"})
        self.assertEqual(len({r.execution_id for r in results}), 2)
        attempts = self.attempts()
        self.assertTrue(all(a["environment_digest"] for a in attempts))
        self.assertEqual(len({a["environment_digest"] for a in attempts}), 1)


class CancellationTests(_DetachedBase):
    def test_cancel_before_sbatch_settles_with_no_slurm_job(self):
        entered, release = self.gate("stage_payload")
        accepted = self.submit_detached(wait=0)
        self.assertTrue(entered.wait(10))
        cancelled = self.cancel(accepted.execution_id)
        self.assertEqual((cancelled.state, cancelled.slurm_job_id), ("CANCELLED", 0))
        self.assertIn("nothing ran", cancelled.detail)
        self.assertEqual(self.held(), [])  # released at once: no job can exist
        release.set()
        self.wait_runner_idle()
        # The submission in progress was refused at its sbatch fence.
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.scancels(), [])
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["error_kind"], attempt["sbatch_started_at"]),
            ("cancelled", "cancelled_before_submission", None),
        )
        [event] = self.audit.events(event="execution.cancel", limit=10)
        self.assertEqual(event.details["action"], "settled_no_job")

    def test_cancel_after_sbatch_keeps_the_reservation_until_slurm_reports_it(self):
        self.hpc.hold_jobs("RUNNING")
        self.hpc.lag_scancel()
        accepted = self.submit_detached()
        job = accepted.slurm_job_id
        response = self.cancel(accepted.execution_id)
        # scancel went to the exact recorded job, but Slurm has not ended it yet.
        self.assertEqual(self.scancels(), [job])
        self.assertEqual((response.state, response.cancel_requested), ("RUNNING", True))
        self.assertEqual(len(self.held()), 1)
        # Duplicate requests do not signal again before the resend interval.
        self.assertEqual(self.cancel(accepted.execution_id).state, "RUNNING")
        self.assertEqual(self.scancels(), [job])
        # The scheduler acts; only its report settles the attempt and releases it.
        self.hpc.set_job_state(job, "CANCELLED by 0")
        done = self.status(accepted.execution_id)
        self.assertEqual(
            (done.state, done.slurm_state, done.evidence), ("CANCELLED", "CANCELLED", "scheduler")
        )
        self.assertEqual(self.held(), [])
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_cancel_during_sbatch_signals_the_job_once_recorded(self):
        self.hpc.hold_jobs("PENDING")
        original = SlurmBackend.submit
        outcome = {}

        def sbatch_then_cancel(backend, *args, **kwargs):
            job_id = original(backend, *args, **kwargs)
            # Slurm has accepted the job, but its ID is not recorded yet.
            [execution] = self.sql("SELECT execution_id FROM executions")
            outcome["response"] = self.cancel(execution["execution_id"])
            return job_id

        patcher = mock.patch.object(
            SlurmBackend, "submit", autospec=True, side_effect=sbatch_then_cancel
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        accepted = self.submit_detached()
        self.assertEqual(outcome["response"].state, "PREPARING")
        self.assertTrue(outcome["response"].cancel_requested)
        [event] = self.audit.events(event="execution.cancel", limit=10)
        self.assertEqual(event.details["action"], "deferred_until_job_id")
        self.wait_runner_idle()
        [worker] = self.sbatch_calls()
        self.assertEqual(self.scancels(), [worker["job_id"]])
        self.assertEqual(self.status(accepted.execution_id).state, "CANCELLED")
        self.assertEqual(self.held(), [])

    def test_cancelling_a_finished_execution_changes_nothing(self):
        accepted = self.submit_detached()
        self.wait_state(accepted.execution_id, {"SUCCEEDED"})
        response = self.cancel(accepted.execution_id)
        self.assertEqual((response.state, response.cancel_requested), ("SUCCEEDED", False))
        self.assertEqual(self.scancels(), [])
        self.assertEqual(self.result(accepted.execution_id), 42)

    def test_lost_scancel_is_resent_by_the_reconciler(self):
        self.hpc.hold_jobs("RUNNING")
        accepted = self.submit_detached()
        self.hpc.drop_ssh("scancel")  # scancel never confirmed: SSH drops
        response = self.cancel(accepted.execution_id)
        self.assertIn(response.state, ("QUEUED", "RUNNING"))  # as last recorded
        self.assertIn("resent automatically", response.detail)
        self.assertEqual(len(self.held()), 1)
        (self.hpc.state / "ssh-fault.json").unlink()
        # The claim interval has not passed: the reconciler does not resend yet.
        self.admission.reconcile_detached(pending_grace=timedelta(minutes=5))
        self.assertEqual(len(self.hpc.calls("scancel")), 1)
        # A restarted Controller, once the interval has passed, resends and settles it.
        self.sql("UPDATE execution_attempts SET cancel_sent_at = now() - interval '1 hour'")
        restarted = self.limited_admission(db=self.open_database())
        restarted.reconcile_detached(pending_grace=timedelta(minutes=5))
        self.assertEqual(self.status(accepted.execution_id).state, "CANCELLED")
        self.assertEqual(self.held(), [])

    def test_cancel_of_an_unknown_outcome_records_but_guesses_nothing(self):
        self.hpc.hang_ssh("sbatch --parsable", after=True)
        accepted = self.submit_detached(x_nest_idempotency_key="uncertain")
        self.assertEqual((accepted.state, accepted.acknowledgement), ("UNKNOWN", "unknown"))
        response = self.cancel(accepted.execution_id)
        self.assertEqual((response.state, response.cancel_requested), ("UNKNOWN", True))
        self.assertEqual(self.scancels(), [])
        self.assertEqual(len(self.held()), 1)  # may still run: never released
        [event] = self.audit.events(event="execution.cancel", limit=10)
        self.assertEqual(event.details["action"], "outcome_unknown")
        # A retry under the same key returns the execution as it stands, unsubmitted.
        (self.hpc.state / "ssh-fault.json").unlink()
        again = self.submit_detached(x_nest_idempotency_key="uncertain")
        self.assertEqual((again.execution_id, again.state), (accepted.execution_id, "UNKNOWN"))
        self.assertEqual(len(self.sbatch_calls()), 1)
        self.assertEqual(len(self.attempts()), 1)

    def test_blocking_execute_cancelled_before_sbatch(self):
        entered, release = self.gate("stage_payload")
        outcome = {}

        def call():
            try:
                self.execute()
            except grpc.RpcError as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=call)
        thread.start()
        self.assertTrue(entered.wait(10))
        [execution] = self.sql("SELECT execution_id FROM executions")
        self.assertEqual(self.cancel(execution["execution_id"]).state, "CANCELLED")
        release.set()
        thread.join(30)
        error = cast(grpc.Call, outcome["error"])
        self.assertEqual(error.code(), grpc.StatusCode.CANCELLED)
        self.assertEqual(dict(error.trailing_metadata())["nest-error-kind"], "execution_cancelled")
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.held(), [])


class RecoveryTests(_DetachedBase):
    def test_restart_before_the_fence_settles_with_no_job(self):
        entered, release = self.gate("stage_payload")
        accepted = self.submit_detached(wait=0)
        self.assertTrue(entered.wait(10))
        # The Controller "dies" here: its runner never reaches the fence.
        self.sql("UPDATE execution_attempts SET updated_at = now() - interval '2 hours'")
        restarted = self.limited_admission(db=self.open_database())
        RecoverySweeper(restarted, timedelta(hours=1), interval=3600).start().stop()
        failed = self.status(accepted.execution_id)
        self.assertEqual(
            (failed.state, failed.error_kind), ("FAILED", "interrupted_before_submission")
        )
        self.assertEqual(self.held(), [])
        # The old runner wakes up later: its sbatch is refused at the fence.
        release.set()
        self.wait_runner_idle()
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(
            self.status(accepted.execution_id).error_kind, "interrupted_before_submission"
        )

    def test_restart_after_the_fence_is_unknown_and_never_resubmitted(self):
        self.hpc.hang_ssh("sbatch --parsable", after=True)
        accepted = self.submit_detached()
        self.assertEqual(accepted.state, "UNKNOWN")
        [worker] = self.sbatch_calls()
        restarted = self.limited_admission(db=self.open_database())
        self.sql("UPDATE execution_attempts SET updated_at = now() - interval '2 hours'")
        RecoverySweeper(restarted, timedelta(hours=1), interval=3600).start().stop()
        self.assertEqual(self.status(accepted.execution_id).state, "UNKNOWN")
        self.assertEqual(len(self.held()), 1)
        self.assertEqual(len(self.sbatch_calls()), 1)
        # Missing accounting is not success: an operator supplies the evidence.
        code, _, err = self.nest_db(
            "execution",
            "reconcile",
            str(self.attempts()[0]["id"]),
            "--slurm-job-id",
            str(worker["job_id"]),
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(self.status(accepted.execution_id).state, "SUCCEEDED")

    def test_vanished_job_is_never_reported_finished(self):
        self.hpc.hold_jobs("RUNNING")
        accepted = self.submit_detached()
        self.assertEqual(self.status(accepted.execution_id).state, "RUNNING")
        # squeue and sacct both forget the job (accounting lag or purge).
        (self.hpc.state / f"job-{accepted.slurm_job_id}.state").unlink()
        current = self.status(accepted.execution_id)
        self.assertEqual(current.state, "RUNNING")
        self.admission.reconcile_detached(pending_grace=timedelta(minutes=5))
        self.assertEqual(self.status(accepted.execution_id).state, "RUNNING")
        self.assertEqual(len(self.held()), 1)

    def test_reconciler_settles_detached_jobs_nobody_asks_about(self):
        self.hpc.hold_jobs("PENDING")
        accepted = self.submit_detached()
        self.hpc.set_job_state(accepted.slurm_job_id, "RUNNING")
        sweeper = RecoverySweeper(
            self.admission, timedelta(hours=1), interval=3600, detached_interval=0.05
        )
        sweeper.reconcile()
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "running")
        self.hpc.set_job_state(accepted.slurm_job_id, "TIMEOUT")
        sweeper.reconcile()
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "failed")
        self.assertEqual(self.held(), [])

    def test_concurrent_reconcilers_signal_once(self):
        self.hpc.hold_jobs("RUNNING")
        self.hpc.lag_scancel()
        accepted = self.submit_detached()
        self.registry.request_cancel(
            accepted.execution_id, project_id=self.project, user_id=self.member
        )
        replicas = [self.limited_admission(db=self.open_database()) for _ in range(3)]
        barrier = threading.Barrier(3)

        def run(replica):
            barrier.wait()
            replica.reconcile_detached(pending_grace=timedelta(minutes=5))

        threads = [threading.Thread(target=run, args=(r,)) for r in replicas]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(self.scancels(), [accepted.slurm_job_id])
        self.assertEqual(len(self.held()), 1)


class AuthorizationTests(_DetachedBase):
    def test_outsiders_and_malformed_ids_see_nothing(self):
        accepted = self.submit_detached()
        for execution_id, token in (
            (accepted.execution_id, self.token_outsider),
            (uuid.uuid4().hex, None),
            ("../../etc/passwd", None),
        ):
            for call in (self.status, self.cancel, self.result):
                error = self.refused(lambda c=call, e=execution_id, t=token: c(e, token=t))
                self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)
        self.assertEqual(self.scancels(), [])
        denied = [
            e for e in self.audit.events(event="run.cancel", limit=50) if e.outcome == "denied"
        ]
        self.assertTrue(denied)

    def test_only_the_submitter_cancels(self):
        self.hpc.hold_jobs("RUNNING")
        accepted = self.submit_detached(token=self.token_owner)
        error = self.refused(lambda: self.cancel(accepted.execution_id))  # the member
        self.assertIn(error.code(), (grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.NOT_FOUND))
        self.assertEqual(self.scancels(), [])
        self.assertEqual(
            self.cancel(accepted.execution_id, token=self.token_owner).cancel_requested, True
        )

    def test_mode_b_attempts_are_never_reached_with_controller_credentials(self):
        accepted = self.submit_detached()
        [row] = self.attempts()
        attempt = self.registry.get_attempt(row["id"])
        assert attempt is not None
        mode_b = dataclasses.replace(
            attempt, endpoint=dataclasses.replace(attempt.endpoint, mode="B")
        )
        with self.assertRaises(ChannelUnavailableError) as caught:
            self.admission.attempt_backend(mode_b)
        self.assertEqual(caught.exception.reason, "mode_b_session_required")
        self.assertEqual(self.admission.signal_cancel(mode_b, force=True), "unavailable")
        execution = self.registry.get(accepted.execution_id, project_id=self.project)
        assert execution is not None
        view = describe(execution, mode_b, evidence="stale")
        self.assertEqual((view.evidence, view.transport_mode), ("stale", "B"))
        self.assertEqual(self.scancels(), [])


class RegistryFenceTests(_DetachedBase):
    def test_fence_and_cancel_serialize_on_the_attempt(self):
        principal = browser(self.member)
        del principal
        accepted = self.submit_detached()
        self.wait_state(accepted.execution_id, {"SUCCEEDED"})
        registry = ExecutionRegistry(self.db)
        execution = registry.get(accepted.execution_id, project_id=self.project)
        assert execution is not None
        # A succeeded execution cannot be re-requested or reopened by a cancel.
        outcome = registry.request_cancel(
            accepted.execution_id, project_id=self.project, user_id=self.member
        )
        self.assertFalse(outcome.requested_now or outcome.settled)

    def test_recorded_request_is_immutable(self):
        self.hpc.hold_jobs("RUNNING")
        accepted = self.submit_detached()
        self.cancel(accepted.execution_id)
        error = self.refused_sql(
            "UPDATE executions SET cancel_requested_at = now() + interval '1 day'"
        )
        self.assertIn("executions_cancel_request_immutable", error)

    def refused_sql(self, statement):
        try:
            self.sql(statement)
        except psycopg.Error as exc:
            return str(exc) + str(exc.diag.constraint_name or "")
        self.fail("the statement was not refused")


class RunnerUnitTests(_DetachedBase):
    def test_stopped_runner_leaves_jobs_for_recovery(self):
        self.runner.stop()
        accepted = self.submit_detached(wait=1)
        self.assertEqual(accepted.state, "PREPARING")
        self.assertEqual(self.sbatch_calls(), [])
        self.sql("UPDATE execution_attempts SET updated_at = now() - interval '2 hours'")
        RegistryAdmission(
            self.db, self.backend, self.profile, self.platform_id, limits=self.limits
        ).recover(timedelta(hours=1))
        self.assertEqual(self.status(accepted.execution_id).state, "FAILED")
        self.assertEqual(self.held(), [])


class SdkTests(_DetachedBase):
    """The public SDK: `.submit()`, `ExecutionHandle` and `get_execution`."""

    def setUp(self):
        super().setUp()
        session = mock.Mock(access_token=self.token_member, user_id=str(self.member))
        for patcher in (
            mock.patch.dict(
                os.environ,
                {
                    "NEST_CONTROLLER_ADDRESS": self.address,
                    "NEST_PROJECT_ID": str(self.project),
                    "NEST_RPC_TIMEOUT": "60",
                },
            ),
            mock.patch("nest.client._session", return_value=session),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_submit_status_result_and_reattach(self):
        handle = nest.remote(cpu=1)(double).submit(5)
        self.assertEqual(handle.last_status.acknowledgement, "confirmed")
        self.assertEqual(handle.result(timeout=30, poll_interval=0.05), 10)
        # Another process recreates the handle from the stable ID alone.
        again = nest.get_execution(handle.execution_id)
        self.assertEqual(again.status().state, "SUCCEEDED")
        self.assertEqual(again.result(timeout=5, poll_interval=0.05), 10)
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_remote_error_is_raised_like_remote(self):
        handle = nest.remote()(explode).submit()
        with self.assertRaises(RemoteExecutionError) as caught:
            handle.result(timeout=30, poll_interval=0.05)
        self.assertEqual(caught.exception.remote_type, "builtins.ValueError")

    def test_cancel_and_typed_outcomes(self):
        self.hpc.hold_jobs("PENDING")
        handle = nest.remote()(double).submit(1)
        self.assertEqual(handle.last_status.state, "QUEUED")
        status = handle.cancel()
        self.assertTrue(status.cancel_requested)
        with self.assertRaises(ExecutionCancelledError):
            handle.result(timeout=30, poll_interval=0.05)

    def test_unknown_outcome_raises_rather_than_waiting_forever(self):
        self.hpc.hang_ssh("sbatch --parsable", after=True)
        handle = nest.remote()(double).submit(1)
        # Accepted, or already unknown once sbatch's SSH timeout passed.
        self.assertIn(handle.last_status.acknowledgement, ("accepted", "unknown"))
        with self.assertRaises(ExecutionUnknownError):
            handle.result(timeout=30, poll_interval=0.05)
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_lost_reply_is_retried_under_the_same_key(self):
        original = execution_pb2_grpc.ExecutionServiceStub.__init__
        calls = []

        def flaky_init(stub, channel):
            original(stub, channel)
            submit = stub.SubmitExecution

            def first_reply_lost(request, **kwargs):
                response = submit(request, **kwargs)
                calls.append(dict(kwargs["metadata"]).get("x-nest-idempotency-key"))
                if len(calls) == 1:
                    raise _LostReply()
                return response

            stub.SubmitExecution = first_reply_lost

        with (
            mock.patch.object(execution_pb2_grpc.ExecutionServiceStub, "__init__", flaky_init),
            mock.patch("nest.client.time.sleep"),
        ):
            handle = nest.remote()(double).submit(3)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(len(self.sbatch_calls()), 1)
        self.assertEqual(handle.result(timeout=30, poll_interval=0.05), 6)

    def test_get_execution_validates_the_id(self):
        with self.assertRaises(ValueError):
            nest.get_execution("not-an-id")


class _LostReply(grpc.RpcError, grpc.Call):
    """An `UNAVAILABLE` reply lost after the Controller acted."""

    def code(self):
        return grpc.StatusCode.UNAVAILABLE

    def details(self):
        return "connection reset"

    def trailing_metadata(self):
        return ()

    def initial_metadata(self):
        return ()

    def is_active(self):
        return False

    def time_remaining(self):
        return None

    def cancel(self):
        return False

    def add_callback(self, callback):
        return False


class DetachedConfigurationTests(unittest.TestCase):
    BASE: ClassVar[dict[str, str]] = {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "login",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_WORKDIR": "/w",
        "NEST_SLURM_SSH_USER": "op",
        "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
        "NEST_CONTROLLER_BIND": "127.0.0.1:50051",
    }

    def load(self, **settings):
        return load_controller_config({**self.BASE, **settings})

    def test_disabled_by_default(self):
        config = self.load()
        self.assertEqual(
            (config.detached_submissions, config.detached_workers, config.detached_queue),
            ("disabled", 4, 16),
        )
        self.assertEqual(config.summary()["detached_submissions"], "disabled")

    def test_enabled_needs_the_registry_and_valid_bounds(self):
        config = self.load(
            NEST_DETACHED_SUBMISSIONS="enabled", NEST_DETACHED_WORKERS="2", NEST_DETACHED_QUEUE="0"
        )
        self.assertEqual((config.detached_workers, config.detached_queue), (2, 0))
        for settings, message in (
            ({"NEST_DETACHED_SUBMISSIONS": "yes"}, "must be one of"),
            ({"NEST_DETACHED_WORKERS": "0"}, "at least 1"),
            ({"NEST_DETACHED_QUEUE": "-1"}, "at least 0"),
            (
                {"NEST_DETACHED_SUBMISSIONS": "enabled", "NEST_EXECUTION_REGISTRY": "legacy"},
                "needs NEST_EXECUTION_REGISTRY=required",
            ),
        ):
            with self.subTest(settings=settings), self.assertRaises(ConfigError) as caught:
                self.load(**settings)
            self.assertIn(message, str(caught.exception))
