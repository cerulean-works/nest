"""Detached executions, lifecycle and cancellation (C03/C04, #125).

Every test serves the real gRPC `ExecutionService` with session authentication,
`RegistryAdmission` and a `DetachedRunner`, in process against a real PostgreSQL
(`NEST_TEST_DATABASE_URL`) and the `FakeHpc` login node, whose shims record every
`sbatch` and `scancel`. Faults are injected deterministically: gates (events)
hold a step until the test releases it, `FakeHpc` hangs or drops SSH, and a
"restart" is a new pool and admission that see only what was committed.

The central guarantees:

- an accepted execution is submitted at most once: never after a cancellation or
  restart recovery closed its durable fence, never again under its idempotency key;
- a reservation is released only by a final state that is proven: before any
  `sbatch` (the fence), or reported by Slurm; never by a timeout, a request or
  missing evidence.
"""

import dataclasses
import threading
import time
import uuid
from concurrent import futures
from datetime import timedelta
from typing import cast
from unittest import mock

import cloudpickle
import grpc
import psycopg
from test_registry_admission import _Base

from nest.admission import RecoverySweeper, RegistryAdmission
from nest.backends.slurm import SlurmBackend
from nest.config import AdmissionLimits, JobShapePolicy
from nest.controller import ExecutionService
from nest.db import ExecutionRegistry
from nest.detached import DetachedRunner, execution_status, interconnect_message
from nest.proto import execution_pb2, execution_pb2_grpc


def payload(func=lambda: 42) -> bytes:
    return cloudpickle.dumps((func, (), {}))


class Gate:
    """Holds a patched step until released, and tells when it was reached."""

    def __init__(self):
        self.reached = threading.Event()
        self.release = threading.Event()

    def wait(self) -> None:
        self.reached.set()
        assert self.release.wait(30), "gate never released"


class _DetachedBase(_Base):
    capacity = 4

    def serve(self, admission, backend=None):
        self.runner = DetachedRunner(self.capacity)
        self.addCleanup(self.runner.shutdown, False)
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
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        self.addCleanup(channel.close)
        return execution_pb2_grpc.ExecutionServiceStub(channel)

    # Calls --------------------------------------------------------------------

    def submit_detached(self, key=None, func=lambda: 42, token=None, stub=None, **extra):
        return (stub or self.stub).SubmitExecution(
            execution_pb2.ExecuteRequest(payload=payload(func)),
            timeout=30,
            metadata=self.metadata(token, x_nest_idempotency_key=key or uuid.uuid4().hex, **extra),
        )

    def get(self, execution_id, token=None):
        return self.stub.GetExecution(
            execution_pb2.ExecutionRef(execution_id=execution_id),
            timeout=30,
            metadata=self.metadata(token),
        )

    def result(self, execution_id, token=None):
        return self.stub.GetExecutionResult(
            execution_pb2.ExecutionRef(execution_id=execution_id),
            timeout=30,
            metadata=self.metadata(token),
        )

    def cancel(self, execution_id, token=None):
        return self.stub.CancelExecution(
            execution_pb2.ExecutionRef(execution_id=execution_id),
            timeout=30,
            metadata=self.metadata(token),
        )

    def idle(self):
        self.assertTrue(self.runner.wait_idle(30), "detached preparation did not finish")

    def held(self):
        return self.sql(
            "SELECT r.attempt_id, a.status FROM execution_reservations r "
            "JOIN execution_attempts a ON a.id = r.attempt_id "
            "WHERE a.status IN ('submitting', 'submitted', 'running', 'unknown')"
        )

    def gate(self, target, name) -> Gate:
        """Holds `target.name` at its start until released."""
        gate = Gate()
        original = getattr(target, name)

        def held(*args, **kwargs):
            gate.wait()
            return original(*args, **kwargs)

        patcher = mock.patch.object(target, name, autospec=True, side_effect=held)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(gate.release.set)
        return gate


class _Limited(_DetachedBase):
    """With admission limits, so reservations are recorded and counted."""

    limits = AdmissionLimits(active_per_user=3, environment_builds=2)

    def serve(self, admission, backend=None):
        limited = RegistryAdmission(
            self.db,
            self.backend,
            self.profile,
            self.platform_id,
            audit=self.audit,
            limits=self.limits,
        )
        self.admission = limited
        return super().serve(limited, backend)


class SubmissionTests(_Limited):
    def test_submit_is_acknowledged_before_sbatch_and_completes_without_the_client(self):
        gate = self.gate(SlurmBackend, "submit")
        status = self.submit_detached()
        # Durably accepted and reserved; Slurm has not been asked yet.
        self.assertEqual((status.state, status.acknowledgement), ("PREPARING", "ACCEPTED"))
        self.assertEqual(status.slurm_job_id, 0)
        self.assertRegex(status.execution_id, r"^[0-9a-f]{32}$")
        self.assertTrue(gate.reached.wait(30))
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual([h["status"] for h in self.held()], ["submitting"])
        [attempt] = self.attempts()
        self.assertEqual(attempt["sbatch_fence"], "passed")  # about to sbatch
        gate.release.set()
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertEqual(worker["args"][0], status.execution_id)
        done = self.get(status.execution_id)
        self.assertEqual(
            (done.state, done.acknowledgement, done.slurm_job_id, done.evidence),
            ("SUCCEEDED", "CONFIRMED", worker["job_id"], "current"),
        )
        self.assertTrue(done.terminal)
        self.assertEqual(cloudpickle.loads(self.result(status.execution_id).result), 42)
        self.assertEqual(self.held(), [])

    def test_a_remote_application_error_is_returned_as_its_record(self):
        def boom():
            raise ValueError("bad input")

        status = self.submit_detached(func=boom)
        self.idle()
        done = self.get(status.execution_id)
        self.assertEqual((done.state, done.error_kind), ("FAILED", "remote_application_error"))
        record = cloudpickle.loads(self.result(status.execution_id).result)
        self.assertEqual((record["type"], record["message"]), ("builtins.ValueError", "bad input"))

    def test_a_distributed_call_runs_detached_with_its_whole_shape(self):
        def world():
            import os

            return os.environ["RANK"], os.environ["WORLD_SIZE"]

        # Distributed calls need the Platform's memory per GPU.
        self.backend = SlurmBackend(
            dataclasses.replace(self.backend.config, shape=JobShapePolicy(memory_per_gpu_mb=1024))
        )
        self.stub = self.serve(None)
        request = execution_pb2.ExecuteRequest(
            payload=payload(world), gpu=1, nodes=2, time="00:30:00"
        )
        # `SubmitExecution` never carries a distributed call; nothing is registered.
        with self.assertRaises(grpc.RpcError) as caught:
            self.stub.SubmitExecution(
                request,
                timeout=30,
                metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
            )
        refused = cast(grpc.Call, caught.exception)
        self.assertEqual(refused.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("SubmitDistributed", refused.details() or "")
        self.assertEqual(
            dict(refused.trailing_metadata() or ())["nest-error-kind"], "distributed_rpc_required"
        )
        self.assertEqual(self.sql("SELECT execution_id FROM executions"), [])
        status = self.stub.SubmitDistributed(
            request,
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
        )
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertIn("--nodes=2", worker["flags"])
        self.assertIn("--time=00:30:00", worker["flags"])  # the call's walltime
        self.assertIn("--mem=1024M", worker["flags"])
        self.assertEqual(worker["args"][7:], ["distributed", "warn", "60", ""])
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")
        self.assertEqual(cloudpickle.loads(self.result(status.execution_id).result), ("0", "2"))

    def test_the_same_key_answers_the_same_execution_and_never_submits_twice(self):
        first = self.submit_detached(key="once")
        self.idle()
        again = self.submit_detached(key="once")
        self.assertEqual(again.execution_id, first.execution_id)
        self.assertEqual(again.acknowledgement, "CONFIRMED")
        self.assertEqual(len(self.sbatch_calls()), 1)
        # Another request under the same key is refused, not merged.
        conflict = self.refused(lambda: self.submit_detached(key="once", func=lambda: 7))
        self.assertEqual(conflict.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("idempotency_conflict", conflict.details())
        # Without a key nothing is admitted: a retry could not be recognized.
        missing = self.refused(
            lambda: self.stub.SubmitExecution(
                execution_pb2.ExecuteRequest(payload=payload()),
                timeout=30,
                metadata=self.metadata(),
            )
        )
        self.assertEqual(missing.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertEqual(len(self.attempts()), 1)

    def test_a_retry_during_preparation_answers_the_accepted_execution(self):
        gate = self.gate(SlurmBackend, "submit")
        first = self.submit_detached(key="lost-reply")
        self.assertTrue(gate.reached.wait(30))
        # The reply was lost; the SDK resends with the same key.
        again = self.submit_detached(key="lost-reply")
        self.assertEqual((again.execution_id, again.state), (first.execution_id, "PREPARING"))
        gate.release.set()
        self.idle()
        self.assertEqual(len(self.sbatch_calls()), 1)
        self.assertEqual(len(self.attempts()), 1)

    def test_independent_executions_overlap_within_admission_limits(self):
        self.hpc.hold_jobs("PENDING", "Priority")
        accepted = [self.submit_detached() for _ in range(3)]
        self.idle()
        states = [self.get(s.execution_id) for s in accepted]
        self.assertEqual([s.state for s in states], ["QUEUED"] * 3)
        self.assertEqual(len({s.slurm_job_id for s in states}), 3)
        self.assertEqual(len(self.held()), 3)
        # The fourth exceeds active_per_user=3: refused before anything is recorded.
        refused = self.refused(self.submit_detached)
        self.assertEqual(refused.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)
        self.assertEqual(len(self.attempts()), 3)
        # Running at once is Slurm's decision: one starts, two stay queued.
        self.hpc.set_job_state(states[0].slurm_job_id, "RUNNING")
        self.assertEqual(self.get(accepted[0].execution_id).state, "RUNNING")
        self.assertEqual(self.get(accepted[1].execution_id).state, "QUEUED")

    def test_concurrent_cache_misses_of_one_environment_both_run(self):
        gate = self.gate(SlurmBackend, "build_environment")
        pyproject = b'[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.10"\n'
        lock = b"version = 1\n"

        def submit():
            request = execution_pb2.ExecuteRequest(payload=payload())
            request.environment.CopyFrom(
                execution_pb2.EnvironmentFiles(pyproject_toml=pyproject, uv_lock=lock)
            )
            return self.stub.SubmitExecution(
                request,
                timeout=30,
                metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
            )

        first, second = submit(), submit()
        self.assertTrue(gate.reached.wait(30))
        self.assertNotEqual(first.execution_id, second.execution_id)
        # Both are admitted with their own attempt and reservation while building.
        self.assertEqual(len(self.held()), 2)
        gate.release.set()
        self.idle()
        done = [self.get(s.execution_id) for s in (first, second)]
        self.assertEqual([d.state for d in done], ["SUCCEEDED", "SUCCEEDED"], done)
        self.assertEqual(self.held(), [])

    def test_detached_submission_needs_the_registry(self):
        service = ExecutionService(self.backend, executor="slurm", jobs=self.jobs)
        context = mock.Mock()
        context.abort.side_effect = grpc.RpcError()
        context.invocation_metadata.return_value = ()
        with self.assertRaises(grpc.RpcError):
            service.SubmitExecution(execution_pb2.ExecuteRequest(payload=payload()), context)
        code, message = context.abort.call_args.args
        self.assertEqual(code, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("detached_unavailable", message)


class RunnerCapacityTests(_DetachedBase):
    capacity = 2

    def test_a_full_runner_refuses_before_anything_is_registered(self):
        gate = self.gate(SlurmBackend, "submit")
        busy = [self.submit_detached() for _ in range(self.capacity)]
        self.assertTrue(gate.reached.wait(30))
        refused = self.refused(self.submit_detached)
        self.assertEqual(refused.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)
        self.assertEqual(
            dict(refused.trailing_metadata() or ()).get("nest-error-kind"),
            "limit_detached_preparations",
        )
        self.assertEqual(len(self.sql("SELECT * FROM executions")), self.capacity)
        gate.release.set()
        self.idle()
        self.assertEqual(len(self.sbatch_calls()), len(busy))
        # Slots are returned: the next submission is accepted.
        self.assertEqual(self.submit_detached().state, "PREPARING")
        self.idle()


class BusyRetryTests(_Limited):
    """A lost-reply resend is recognized before any capacity check (review of #130)."""

    capacity = 2
    limits = AdmissionLimits(active_per_user=8, environment_builds=1)

    def environment_request(self):
        request = execution_pb2.ExecuteRequest(payload=payload())
        request.environment.CopyFrom(
            execution_pb2.EnvironmentFiles(
                pyproject_toml=b'[project]\nname = "demo"\nversion = "0"\n',
                uv_lock=b"version = 1\n",
            )
        )
        return request

    def test_a_resend_while_the_runner_is_full_answers_the_accepted_execution(self):
        gate = self.gate(SlurmBackend, "submit")
        first = self.submit_detached(key="lost-reply")
        self.submit_detached()  # fills the runner (capacity 2)
        self.assertTrue(gate.reached.wait(30))
        self.assertEqual(
            self.refused(self.submit_detached).code(), grpc.StatusCode.RESOURCE_EXHAUSTED
        )
        again = self.submit_detached(key="lost-reply")
        self.assertEqual((again.execution_id, again.state), (first.execution_id, "PREPARING"))
        # A different request under the key is still a conflict, not a capacity error.
        conflict = self.refused(lambda: self.submit_detached(key="lost-reply", func=lambda: 7))
        self.assertEqual(conflict.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("idempotency_conflict", conflict.details())
        gate.release.set()
        self.idle()
        self.assertEqual(len(self.attempts()), 2)
        self.assertEqual(len(self.sbatch_calls()), 2)

    def test_a_resend_while_the_build_slots_are_full_answers_the_accepted_execution(self):
        gate = self.gate(SlurmBackend, "build_environment")
        metadata = self.metadata(x_nest_idempotency_key="lost-build-reply")
        first = self.stub.SubmitExecution(self.environment_request(), timeout=30, metadata=metadata)
        self.assertTrue(gate.reached.wait(30))  # holds the only build slot
        again = self.stub.SubmitExecution(self.environment_request(), timeout=30, metadata=metadata)
        self.assertEqual((again.execution_id, again.state), (first.execution_id, "PREPARING"))
        self.assertEqual(len(self.attempts()), 1)
        gate.release.set()
        self.idle()
        self.assertEqual(self.get(first.execution_id).state, "SUCCEEDED")
        self.assertEqual(len(self.attempts()), 1)


class SameKeyTests(_DetachedBase):
    def test_simultaneous_first_requests_with_one_key_submit_once(self):
        barrier = threading.Barrier(2, timeout=10)
        original = ExecutionRegistry.begin_attempt

        def together(registry, *args, **kwargs):
            # Both requests registered the execution; now both try to begin it.
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return original(registry, *args, **kwargs)

        patcher = mock.patch.object(
            ExecutionRegistry, "begin_attempt", autospec=True, side_effect=together
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        with futures.ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda _: self.submit_detached(key="race"), range(2)))
        self.idle()
        self.assertEqual(len({r.execution_id for r in replies}), 1)
        self.assertEqual(len(self.attempts()), 1)
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_a_key_registered_but_never_admitted_is_not_reported_as_accepted(self):
        original = ExecutionRegistry.begin_attempt
        calls = {"n": 0}

        def crash_once(registry, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("Controller lost after register()")
            return original(registry, *args, **kwargs)

        patcher = mock.patch.object(
            ExecutionRegistry, "begin_attempt", autospec=True, side_effect=crash_once
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.refused(lambda: self.submit_detached(key="half-done"))
        [registered] = self.sql("SELECT execution_id FROM executions")
        self.assertEqual(self.attempts(), [])
        # Nothing was admitted, reserved or prepared: a key lookup does not say ACCEPTED.
        missing = self.refused(
            lambda: self.stub.GetExecution(
                execution_pb2.ExecutionRef(idempotency_key="half-done"),
                timeout=30,
                metadata=self.metadata(),
            )
        )
        self.assertEqual(missing.code(), grpc.StatusCode.NOT_FOUND)
        # Submitting again under the key continues that execution, exactly once.
        again = self.submit_detached(key="half-done")
        self.assertEqual(again.execution_id, registered["execution_id"])
        self.idle()
        self.assertEqual(len(self.attempts()), 1)
        self.assertEqual(len(self.sbatch_calls()), 1)
        self.assertEqual(self.get(again.execution_id).state, "SUCCEEDED")

    def test_an_execution_is_found_by_its_key_only_by_its_submitter(self):
        accepted = self.submit_detached(key="find-me")
        self.idle()

        def by_key(key, token=None):
            return self.stub.GetExecution(
                execution_pb2.ExecutionRef(idempotency_key=key),
                timeout=30,
                metadata=self.metadata(token),
            )

        found = by_key("find-me")
        self.assertEqual((found.execution_id, found.state), (accepted.execution_id, "SUCCEEDED"))
        for token, key in ((self.token(self.owner), "find-me"), (None, "never-used")):
            with self.subTest(key=key):
                refused = self.refused(lambda token=token, key=key: by_key(key, token))
                self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        bad = self.refused(lambda: by_key("has space"))
        self.assertEqual(bad.code(), grpc.StatusCode.INVALID_ARGUMENT)


class CancellationTests(_Limited):
    def test_cancel_before_sbatch_creates_no_job_and_releases_at_once(self):
        gate = self.gate(SlurmBackend, "stage_payload")
        status = self.submit_detached()
        self.assertTrue(gate.reached.wait(30))
        cancelled = self.cancel(status.execution_id)
        self.assertEqual((cancelled.outcome, cancelled.signalled), ("CANCELLED", False))
        self.assertEqual(cancelled.execution.state, "CANCELLED")
        self.assertEqual(cancelled.execution.error_kind, "cancelled_before_sbatch")
        self.assertEqual(self.held(), [])
        gate.release.set()
        self.idle()
        # The runner's fence refused: no sbatch, no scancel.
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.hpc.calls("scancel"), [])
        # Repeating it changes nothing.
        again = self.cancel(status.execution_id)
        self.assertEqual(again.outcome, "ALREADY_FINAL")
        no_result = self.refused(lambda: self.result(status.execution_id))
        self.assertEqual(no_result.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(
            dict(no_result.trailing_metadata() or ()).get("nest-error-kind"),
            "execution_cancelled",
        )
        audit = self.sql(
            "SELECT outcome, details FROM security_audit_events WHERE event = 'execution.cancel'"
        )
        self.assertEqual([a["details"]["outcome"] for a in audit], ["cancelled", "final"])

    def test_cancel_before_the_worker_protocol_is_pinned_is_a_quiet_exit(self):
        # R8 on Main: the cancel won before the runner recorded the worker protocol,
        # which then reported a false database outage and tried cancelled -> failed.
        gate = self.gate(SlurmBackend, "worker_protocol")
        status = self.submit_detached()
        self.assertTrue(gate.reached.wait(30))
        cancelled = self.cancel(status.execution_id)
        self.assertEqual(cancelled.execution.error_kind, "cancelled_before_sbatch")
        with self.assertNoLogs("nest", level="ERROR"):
            gate.release.set()
            self.idle()
        self.assertEqual(self.sbatch_calls(), [])
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["error_kind"], attempt["worker_protocol"]),
            ("cancelled", "cancelled_before_sbatch", None),
        )
        self.assertEqual(self.held(), [])

    def test_cancel_after_sbatch_signals_the_exact_job_and_keeps_the_reservation(self):
        self.hpc.hold_jobs("RUNNING")
        status = self.submit_detached()
        self.idle()
        running = self.get(status.execution_id)
        self.assertEqual(running.state, "RUNNING")
        requested = self.cancel(status.execution_id)
        self.assertEqual((requested.outcome, requested.signalled), ("CANCEL_REQUESTED", True))
        self.assertTrue(requested.execution.cancel_requested)
        self.assertEqual(
            [c["job_id"] for c in self.hpc.calls("scancel")], [str(running.slurm_job_id)]
        )
        # Still live until Slurm reports it: the reservation is kept.
        self.assertEqual(requested.execution.state, "RUNNING")
        self.assertEqual(len(self.held()), 1)
        with self.assertLogs("nest.admission", "INFO") as logs:
            done = self.get(status.execution_id)
        self.assertEqual((done.state, done.slurm_state), ("CANCELLED", "CANCELLED"))
        self.assertEqual(done.error_kind, "")
        self.assertIn(
            f"Execution cancelled execution_id={status.execution_id} attempt=1 "
            f"job_id={running.slurm_job_id} slurm_state=CANCELLED",
            "\n".join(logs.output),
        )
        self.assertEqual(self.held(), [])
        again = self.cancel(status.execution_id)
        self.assertEqual(again.outcome, "ALREADY_FINAL")
        self.assertEqual(len(self.hpc.calls("scancel")), 1)

    def test_a_job_that_finished_first_keeps_its_own_final_state(self):
        self.hpc.scancel_keeps_final_states()
        self.hpc.hold_jobs("RUNNING")
        status = self.submit_detached()
        self.idle()
        [job] = self.sbatch_calls()
        # It completes between the user's decision and the scancel.
        self.hpc.set_job_state(job["job_id"], "COMPLETED")
        requested = self.cancel(status.execution_id)
        self.assertEqual(requested.outcome, "CANCEL_REQUESTED")
        done = self.get(status.execution_id)
        # Never reported cancelled from the request alone: Slurm said COMPLETED.
        self.assertNotEqual(done.state, "CANCELLED")
        self.assertEqual(done.slurm_state, "COMPLETED")

    def test_cancel_while_sbatch_is_in_flight_is_signalled_once_the_job_id_arrives(self):
        self.hpc.hold_jobs("RUNNING")
        gate = self.gate(SlurmBackend, "submit")
        status = self.submit_detached()
        self.assertTrue(gate.reached.wait(30))  # fence passed, sbatch about to run
        requested = self.cancel(status.execution_id)
        self.assertEqual((requested.outcome, requested.signalled), ("CANCEL_REQUESTED", False))
        self.assertEqual(requested.execution.state, "PREPARING")
        self.assertEqual(len(self.held()), 1)
        gate.release.set()
        self.idle()
        [job] = self.sbatch_calls()
        self.assertEqual([c["job_id"] for c in self.hpc.calls("scancel")], [str(job["job_id"])])
        self.assertEqual(self.get(status.execution_id).state, "CANCELLED")
        self.assertEqual(self.held(), [])

    def test_a_lost_scancel_is_resent_by_the_sweep(self):
        self.hpc.hold_jobs("RUNNING")
        status = self.submit_detached()
        self.idle()
        self.hpc.drop_ssh("scancel")
        requested = self.cancel(status.execution_id)
        self.assertEqual((requested.outcome, requested.signalled), ("CANCEL_REQUESTED", False))
        self.assertEqual(len(self.held()), 1)
        (self.hpc.state / "ssh-fault.json").unlink()
        # After a restart, the durable request is signalled again.
        restarted = RegistryAdmission(
            self.open_database(), self.backend, self.profile, self.platform_id
        )
        self.assertEqual(restarted.signal_cancels(), 1)
        self.assertEqual(self.get(status.execution_id).state, "CANCELLED")
        self.assertEqual(self.held(), [])

    def test_cancelling_a_blocking_execute_records_the_cancellation(self):
        self.hpc.hold_jobs("RUNNING")
        outcome: dict = {}

        def run():
            try:
                self.execute()
            except grpc.RpcError as exc:
                outcome["error"] = cast(grpc.Call, exc)

        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 30
        while not self.sbatch_calls() and time.monotonic() < deadline:
            time.sleep(0.05)
        [execution] = self.sql("SELECT execution_id FROM executions")
        requested = self.cancel(execution["execution_id"])
        self.assertEqual(requested.outcome, "CANCEL_REQUESTED")
        thread.join(30)
        self.assertIn("error", outcome)
        [attempt] = self.attempts()
        self.assertEqual((attempt["status"], attempt["slurm_state"]), ("cancelled", "CANCELLED"))
        self.assertEqual(self.held(), [])


class UnknownCancellationTests(_Limited):
    """Cancelling an unknown submission: the SSH limit is short on purpose."""

    ssh_timeout = 10.0

    def setUp(self):
        super().setUp()
        self.enterContext(self.hpc.timeout_from_hung_command())

    def test_cancel_an_unknown_submission_keeps_it_and_its_reservation(self):
        self.hpc.hang_ssh("sbatch --parsable", after=True)
        status = self.submit_detached()
        self.idle()
        unknown = self.get(status.execution_id)
        self.assertEqual(
            (unknown.state, unknown.acknowledgement, unknown.error_kind),
            ("UNKNOWN", "UNKNOWN", "submission_unknown"),
        )
        self.assertEqual(self.hpc.wait_for_hung_command(), 0)
        self.assertEqual(len(self.hpc.sbatch_ssh_attempts()), 1)
        requested = self.cancel(status.execution_id)
        self.assertEqual((requested.outcome, requested.signalled), ("CANCEL_REQUESTED", False))
        self.assertEqual(requested.execution.state, "UNKNOWN")
        self.assertEqual([h["status"] for h in self.held()], ["unknown"])
        self.assertEqual(self.hpc.calls("scancel"), [])
        # Never resubmitted, not even under its key.
        again = self.submit_detached(key=None)
        self.assertNotEqual(again.execution_id, status.execution_id)
        repeat_key = self.sql(
            "SELECT idempotency_key FROM executions WHERE execution_id = %s", status.execution_id
        )[0]["idempotency_key"]
        repeated = self.submit_detached(key=repeat_key)
        self.assertEqual((repeated.execution_id, repeated.state), (status.execution_id, "UNKNOWN"))
        no_result = self.refused(lambda: self.result(status.execution_id))
        self.assertEqual(
            dict(no_result.trailing_metadata() or ()).get("nest-error-kind"), "execution_unknown"
        )


class RecoveryTests(_Limited):
    def restart(self) -> RegistryAdmission:
        return RegistryAdmission(
            self.open_database(),
            self.backend,
            self.profile,
            self.platform_id,
            limits=self.limits,
        )

    def age(self):
        self.sql("UPDATE execution_attempts SET updated_at = now() - interval '2 hours'")

    def test_an_abandoned_admission_reads_failed_and_final(self):
        # Registered, then admission stopped before recording an attempt (#349).
        execution, _ = self.registry.register(self.project, self.member, "execution", {})
        eid = execution.execution_id
        self.assertEqual(self.get(eid).state, "PREPARING")
        self.sql(
            "UPDATE executions SET updated_at = now() - interval '2 days' WHERE execution_id = %s",
            eid,
        )
        RecoverySweeper(
            self.restart(), timedelta(hours=1), interval=3600, abandon_after=timedelta(hours=24)
        ).start().stop()
        status = self.get(eid)
        self.assertEqual(
            (status.state, status.acknowledgement, status.error_kind, status.terminal),
            ("FAILED", "ACCEPTED", "admission_abandoned", True),
        )
        self.assertIn("nothing was submitted", status.error_message)
        self.assertEqual((status.attempt, status.slurm_job_id), (0, 0))
        self.assertEqual(self.sbatch_calls(), [])
        # No attempt means no Platform: ListExecutions, which lists a Platform's
        # executions, never showed it and still does not (#349 keeps that).
        listed = self.stub.ListExecutions(
            execution_pb2.ListExecutionsRequest(limit=50), timeout=30, metadata=self.metadata()
        )
        self.assertNotIn(eid, [row.status.execution_id for row in listed.executions])
        # Settling grants nothing: outside its Project the ID names nothing, for
        # reading, results and cancellation alike, and the registry agrees.
        for call in (self.get, self.result, self.cancel):
            with self.subTest(rpc=call.__name__):
                refused = self.refused(lambda call=call: call(eid, token=self.token_outsider))
                self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        self.assertIsNone(self.registry.get(eid, project_id=self.other))
        self.assertEqual(self.registry.attempts(eid, project_id=self.other), [])
        self.assertEqual(self.get(eid).state, "FAILED")

    def test_a_controller_lost_before_any_sbatch_fails_known_and_releases(self):
        # The Controller stops while staging: its thread never reaches the fence.
        gate = self.gate(SlurmBackend, "stage_payload")
        status = self.submit_detached(key="crash-early")
        self.assertTrue(gate.reached.wait(30))
        self.age()
        RecoverySweeper(self.restart(), timedelta(hours=1), interval=3600).start().stop()
        failed = self.get(status.execution_id)
        self.assertEqual(
            (failed.state, failed.acknowledgement, failed.error_kind),
            ("FAILED", "ACCEPTED", "interrupted_before_sbatch"),
        )
        self.assertEqual(self.held(), [])
        # Had the old thread survived, its fence is closed now: nothing is submitted.
        gate.release.set()
        self.idle()
        self.assertEqual(self.sbatch_calls(), [])
        # The key still names that execution; no second attempt starts.
        repeated = self.submit_detached(key="crash-early")
        self.assertEqual((repeated.execution_id, repeated.state), (status.execution_id, "FAILED"))
        self.assertEqual(len(self.attempts()), 1)

    def test_a_controller_lost_during_sbatch_is_unknown_and_never_resubmitted(self):
        gate = self.gate(SlurmBackend, "submit")
        status = self.submit_detached(key="crash-late")
        self.assertTrue(gate.reached.wait(30))  # past the fence
        self.age()
        RecoverySweeper(self.restart(), timedelta(hours=1), interval=3600).start().stop()
        unknown = self.get(status.execution_id)
        self.assertEqual((unknown.state, unknown.error_kind), ("UNKNOWN", "controller_interrupted"))
        self.assertEqual([h["status"] for h in self.held()], ["unknown"])
        # The old thread's sbatch did run: its job ID is still recorded, not lost.
        gate.release.set()
        self.idle()
        [job] = self.sbatch_calls()
        recorded = self.get(status.execution_id)
        self.assertEqual(recorded.slurm_job_id, job["job_id"])
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_settle_finishes_an_execution_nobody_asks_about(self):
        status = self.submit_detached()
        self.idle()
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "submitted")
        self.admission.settle(timedelta(0))
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "succeeded")
        self.assertEqual(self.held(), [])
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")

    def test_missing_scheduler_evidence_never_settles(self):
        self.hpc.hold_jobs("RUNNING")
        status = self.submit_detached()
        self.idle()
        [job] = self.sbatch_calls()
        # Slurm forgets the job and has no accounting for it.
        (self.hpc.state / f"job-{job['job_id']}.state").unlink()
        seen = self.get(status.execution_id)
        self.assertEqual((seen.state, seen.evidence), ("QUEUED", "unavailable"))
        self.admission.settle(timedelta(0))
        self.assertEqual(len(self.held()), 1)
        # An unreachable login node is reported, not guessed.
        self.hpc.drop_ssh("squeue")
        seen = self.get(status.execution_id)
        self.assertEqual(seen.evidence, "unavailable")
        self.assertEqual(len(self.held()), 1)


class AuthorizationTests(_DetachedBase):
    def test_reading_and_cancelling_are_scoped_to_project_and_submitter(self):
        self.hpc.hold_jobs("RUNNING")
        status = self.submit_detached()
        self.idle()
        for call in (self.get, self.result, self.cancel):
            with self.subTest(rpc=call.__name__):
                refused = self.refused(
                    lambda call=call: call(status.execution_id, token=self.token_outsider)
                )
                self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        # The Project owner may read but not cancel another member's execution.
        owner = self.token(self.owner)
        self.assertEqual(self.get(status.execution_id, token=owner).state, "RUNNING")
        refused = self.refused(lambda: self.cancel(status.execution_id, token=owner))
        self.assertIn(
            refused.code(), (grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.NOT_FOUND)
        )
        self.assertEqual(self.hpc.calls("scancel"), [])
        bad = self.refused(lambda: self.get("not-an-id"))
        self.assertEqual(bad.code(), grpc.StatusCode.INVALID_ARGUMENT)
        unknown = self.refused(lambda: self.get(uuid.uuid4().hex))
        self.assertEqual(unknown.code(), grpc.StatusCode.NOT_FOUND)

    def test_attempts_outside_the_controllers_authority_are_never_operated(self):
        status = self.submit_detached()
        self.idle()
        [attempt] = self.registry.attempts(status.execution_id, project_id=self.project)
        self.assertIsNone(self.admission.operable(attempt))
        from dataclasses import replace

        mode_b = replace(attempt, endpoint=replace(attempt.endpoint, mode="B"))
        self.assertEqual(self.admission.operable(mode_b), "user_session_required")
        bound = replace(attempt, principal=replace(attempt.principal, binding_id="b-1"))
        self.assertEqual(self.admission.operable(bound), "user_session_required")
        other = replace(attempt, platform_id=uuid.uuid4())
        self.assertEqual(self.admission.operable(other), "other_platform")


class StatusViewTests(_DetachedBase):
    def test_states_and_acknowledgements_follow_the_attempt(self):
        status = self.submit_detached()
        self.idle()
        execution = self.registry.get(status.execution_id, project_id=self.project)
        [attempt] = self.registry.attempts(status.execution_id, project_id=self.project)
        assert execution is not None
        from dataclasses import replace

        cases = {
            ("submitting", None): ("PREPARING", "ACCEPTED"),
            ("submitted", 7): ("QUEUED", "CONFIRMED"),
            ("running", 7): ("RUNNING", "CONFIRMED"),
            ("succeeded", 7): ("SUCCEEDED", "CONFIRMED"),
            ("failed", None): ("FAILED", "ACCEPTED"),
            ("cancelled", None): ("CANCELLED", "ACCEPTED"),
            ("unknown", None): ("UNKNOWN", "UNKNOWN"),
            ("unknown", 7): ("UNKNOWN", "CONFIRMED"),
        }
        for (state, job), expected in cases.items():
            with self.subTest(state=state, job=job):
                view = execution_status(
                    execution, replace(attempt, status=state, slurm_job_id=job), "recorded"
                )
                self.assertEqual((view.state, view.acknowledgement), expected)

    def test_get_execution_carries_the_attempts_interconnect_report(self):
        cpu = self.submit_detached()
        self.idle()
        seen = self.get(cpu.execution_id)
        self.assertTrue(seen.HasField("interconnect"))
        self.assertEqual(
            (
                seen.interconnect.status,
                seen.interconnect.reason,
                seen.interconnect.reason_code,
                seen.interconnect.node_count,
            ),
            ("SKIPPED", "CPU-only call", "skipped_cpu_only", 0),
        )
        self.assertEqual(list(seen.interconnect.nodes), [])
        gpu = self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(payload=payload(), gpu=1),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
        )
        self.idle()
        seen = self.get(gpu.execution_id)
        report = seen.interconnect
        self.assertEqual(
            (report.status, report.reason, report.reason_code, report.node_count),
            ("PASS", "all applicable checks passed", "all_passed", 1),
        )
        [node] = report.nodes
        self.assertEqual(
            (node.reason, node.reason_code), ("all applicable checks passed", "all_passed")
        )
        self.assertEqual(node.gpu.visible, ["0"])
        self.assertEqual(node.gpu.models, ["NVIDIA H100 80GB HBM3"])
        self.assertEqual(node.checks["gpu_visibility"], "PASS")
        self.assertEqual((node.ecc.readable, node.ecc.uncorrected), (True, 0))
        self.assertTrue(node.peermem.readable)
        self.assertTrue(node.peermem.loaded)

    def test_interconnect_message_drops_legacy_sensitive_fields_and_fills_reason_codes(self):
        from dataclasses import replace

        status = self.submit_detached()
        self.idle()
        execution = self.registry.get(status.execution_id, project_id=self.project)
        [attempt] = self.registry.attempts(status.execution_id, project_id=self.project)
        assert execution is not None
        legacy = {
            "status": "WARN",
            "reason": "uncorrected ECC errors are reported",
            "mode": "warn",
            "node_count": 1,
            "recorded_at": "2026-01-02T03:04:06+00:00",
            "image": "/CANARY/IMAGE.sif",
            "image_sha256": "ab" * 32,
            "nodes": [
                {
                    "node": 0,
                    "hostname": "CANARY_HOST",
                    "status": "WARN",
                    "reason": "uncorrected ECC errors are reported",
                    "devices": [],
                    "hcas": [],
                    "verbs": {"loaded": False, "devices": []},
                    "interfaces": [{"name": "CANARY_IFACE", "kind": "ethernet", "state": "up"}],
                    "node_gpus": None,
                    "pressure": {"topology": ["CANARY_TOPO"]},
                    "nvlink": {
                        "readable": False,
                        "links": None,
                        "active": None,
                        "topology": ["CANARY_TOPO"],
                    },
                    "nccl_env": {"NCCL_DEBUG": "CANARY_VALUE", "LD_PRELOAD": "CANARY_PRELOAD"},
                }
            ],
        }
        message = interconnect_message(replace(attempt, interconnect=legacy))
        assert message is not None
        self.assertEqual(
            (message.reason_code, message.nodes[0].reason_code),
            ("ecc_uncorrected", "ecc_uncorrected"),
        )
        self.assertEqual(list(message.nodes[0].nccl_env), ["NCCL_DEBUG"])
        raw = message.SerializeToString()
        for canary in (
            b"CANARY_HOST",
            b"CANARY/IMAGE",
            b"CANARY_IFACE",
            b"CANARY_TOPO",
            b"CANARY_VALUE",
            b"CANARY_PRELOAD",
        ):
            self.assertNotIn(canary, raw)

    def test_a_malformed_stored_interconnect_report_is_not_exposed(self):
        from dataclasses import replace

        status = self.submit_detached()
        self.idle()
        execution = self.registry.get(status.execution_id, project_id=self.project)
        [attempt] = self.registry.attempts(status.execution_id, project_id=self.project)
        assert execution is not None
        broken = replace(attempt, interconnect={"nodes": [{"node": "not-a-number"}]})
        with self.assertLogs("nest.detached", level="WARNING") as logs:
            self.assertIsNone(interconnect_message(broken))
            view = execution_status(execution, broken, "recorded")
        self.assertFalse(view.HasField("interconnect"))
        self.assertTrue(any("Malformed interconnect report" in line for line in logs.output))


class FenceSchemaTests(_DetachedBase):
    def test_the_database_enforces_the_fence(self):
        status = self.submit_detached()
        self.idle()
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")
        [attempt] = self.attempts()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.sql(
                "UPDATE execution_attempts SET sbatch_fence = 'armed', sbatch_started_at = NULL "
                "WHERE id = %s",
                attempt["id"],
            )
        registry = ExecutionRegistry(self.db)
        # A final attempt cannot be asked to cancel.
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.sql(
                "UPDATE execution_attempts SET cancel_requested_at = now() WHERE id = %s",
                attempt["id"],
            )
        self.assertFalse(registry.pass_sbatch_fence(attempt["id"]))
        self.assertEqual(status.state, "PREPARING")
