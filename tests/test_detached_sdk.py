"""The SDK's detached execution handle (C03) against a scripted in-process Controller."""

import os
import tempfile
import uuid
from concurrent import futures
from unittest import mock

import cloudpickle
import grpc
import pytest

import nest
from nest.errors import (
    ExecutionCancelledError,
    ExecutionFailedError,
    ExecutionOutcomeUnknownError,
    RemoteExecutionError,
)
from nest.execution import Execution
from nest.proto import execution_pb2, execution_pb2_grpc

EXECUTION_ID = uuid.uuid4().hex


def status(state, **fields):
    terminal = state in ("SUCCEEDED", "FAILED", "CANCELLED")
    ack = fields.pop("acknowledgement", "CONFIRMED" if state != "PREPARING" else "ACCEPTED")
    return execution_pb2.ExecutionStatus(
        execution_id=EXECUTION_ID, state=state, acknowledgement=ack, terminal=terminal, **fields
    )


class ScriptedController(execution_pb2_grpc.ExecutionServiceServicer):
    def __init__(self):
        self.submissions = []
        self.unavailable_first = 0
        self.states = [status("SUCCEEDED", slurm_job_id=7)]
        self.result = cloudpickle.dumps(42)
        self.cancels = 0

    def SubmitExecution(self, request, context):
        metadata = dict(context.invocation_metadata())
        self.submissions.append((metadata.get("x-nest-idempotency-key"), request.payload))
        if self.unavailable_first:
            self.unavailable_first -= 1
            context.abort(grpc.StatusCode.UNAVAILABLE, "reply lost")
        return status("PREPARING")

    def GetExecution(self, request, context):
        assert request.execution_id == EXECUTION_ID
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def GetExecutionResult(self, request, context):
        return execution_pb2.ExecuteResponse(result=self.result)

    def CancelExecution(self, request, context):
        self.cancels += 1
        return execution_pb2.CancelExecutionResponse(
            outcome="CANCEL_REQUESTED", signalled=True, execution=status("RUNNING")
        )


@pytest.fixture
def controller():
    servicer = ScriptedController()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    execution_pb2_grpc.add_ExecutionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    environ = {k: v for k, v in os.environ.items() if not k.startswith("NEST_")}
    with tempfile.TemporaryDirectory() as home:
        environ.update(
            HOME=home,
            XDG_CONFIG_HOME=home,
            NEST_CONTROLLER_ADDRESS=f"127.0.0.1:{port}",
            NEST_PROJECT_ID=str(uuid.uuid4()),
        )
        with (
            mock.patch.dict(os.environ, environ, clear=True),
            mock.patch("nest.execution.time.sleep"),
        ):
            yield servicer
    server.stop(None)


@nest.remote(cpu=1)
def double(x):
    return x * 2


def test_submit_returns_a_handle_and_result_waits(controller):
    controller.states = [status("PREPARING"), status("RUNNING"), status("SUCCEEDED")]
    job = double.submit(21)
    assert isinstance(job, nest.Execution)
    assert job.id == EXECUTION_ID
    assert job.result() == 42
    [(key, payload)] = controller.submissions
    assert key and key.startswith("nest-submit-")
    func, args, kwargs = cloudpickle.loads(payload)
    assert (func(*args, **kwargs), args) == (42, (21,))


def test_a_lost_reply_is_resent_with_the_same_key(controller):
    controller.unavailable_first = 2
    job = double.submit(1)
    assert job.id == EXECUTION_ID
    keys = {key for key, _ in controller.submissions}
    assert len(controller.submissions) == 3 and len(keys) == 1


def test_each_submission_has_its_own_key(controller):
    double.submit(1)
    double.submit(2)
    assert len({key for key, _ in controller.submissions}) == 2


@pytest.mark.parametrize(
    ("state", "fields", "error"),
    [
        ("FAILED", {"error_kind": "slurm_job_failed"}, ExecutionFailedError),
        ("CANCELLED", {}, ExecutionCancelledError),
        (
            "UNKNOWN",
            {"error_kind": "submission_unknown", "acknowledgement": "UNKNOWN"},
            ExecutionOutcomeUnknownError,
        ),
    ],
)
def test_executions_without_a_result_raise_typed_errors(controller, state, fields, error):
    controller.states = [status(state, **fields)]
    with pytest.raises(error) as caught:
        Execution.attach(EXECUTION_ID).result()
    assert caught.value.execution_id == EXECUTION_ID
    assert caught.value.state == state


def test_a_function_that_raised_raises_its_remote_error(controller):
    controller.states = [status("FAILED", error_kind="remote_application_error")]
    controller.result = cloudpickle.dumps(
        {"__nest_remote_error_v1__": True, "type": "ValueError", "message": "no", "traceback": "tb"}
    )
    with pytest.raises(RemoteExecutionError):
        Execution.attach(EXECUTION_ID).result()


def test_wait_times_out_without_cancelling(controller):
    controller.states = [status("RUNNING")]
    with pytest.raises(TimeoutError):
        Execution.attach(EXECUTION_ID).wait(timeout=0)
    assert controller.cancels == 0


def test_cancel_reports_what_the_controller_did(controller):
    outcome = Execution.attach(EXECUTION_ID).cancel()
    assert (outcome.outcome, outcome.signalled, outcome.status.state) == (
        "CANCEL_REQUESTED",
        True,
        "RUNNING",
    )


def test_attach_validates_the_id():
    with pytest.raises(ValueError):
        Execution.attach("../etc")
