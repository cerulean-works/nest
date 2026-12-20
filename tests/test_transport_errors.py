"""What a failed call's message says (#321): the deadline of the RPC that failed,
and whether an execution ID arrived before a transport error."""

import json
import threading
import uuid
from concurrent import futures

import cloudpickle
import grpc
import pytest

from nest import cli, partition_selection
from nest import client as nest_client
from nest import execution as nest_execution
from nest.client import execute_remote, source_setting
from nest.config import load_client_config
from nest.errors import (
    EXECUTION_ID_METADATA,
    RpcTimeoutError,
    SubmissionNotAcknowledgedError,
)
from nest.proto import execution_pb2, execution_pb2_grpc
from nest.remote import Resources

EXECUTION_ID = "4795d3a88c544e069e0be05db9626b03"
PROJECT_ID = str(uuid.UUID(int=1))
UNKNOWN = "No execution ID was received"
CHECK = f"Check `nest execution list` (Project {PROJECT_ID}) before calling again."


class Controller(execution_pb2_grpc.ExecutionServiceServicer):
    """Fails `Execute` and `SubmitExecution` as the test says."""

    def __init__(self):
        self.release = threading.Event()
        self.send_id = False
        self.status: grpc.StatusCode | None = grpc.StatusCode.UNAVAILABLE
        self.hang_capabilities = False
        self.trailing_id = False
        self.id_once = False
        self.submits = 0

    def GetCapabilities(self, request, context):
        if self.hang_capabilities:
            self.release.wait(10)
        return execution_pb2.Capabilities(features=["memory"])

    def _fail(self, context):
        if self.send_id:
            context.send_initial_metadata(((EXECUTION_ID_METADATA, EXECUTION_ID),))
        if self.status is None:  # no reply at all
            self.release.wait(10)
        else:
            context.abort(self.status, "Stream removed")

    def Execute(self, request, context):
        self._fail(context)
        return execution_pb2.ExecuteResponse(result=cloudpickle.dumps(None))

    def SubmitExecution(self, request, context):
        self.submits += 1
        if self.id_once and self.submits > 1:
            self.send_id = self.trailing_id = False
        if self.trailing_id:
            context.set_trailing_metadata(((EXECUTION_ID_METADATA, EXECUTION_ID),))
        self._fail(context)
        return execution_pb2.ExecutionStatus(execution_id=EXECUTION_ID, state="PREPARING")

    def ListExecutions(self, request, context):
        assert dict(context.invocation_metadata())["x-nest-project-id"] == PROJECT_ID
        status = execution_pb2.ExecutionStatus(
            execution_id=EXECUTION_ID, state="PREPARING", acknowledgement="CONFIRMED"
        )
        return execution_pb2.ListExecutionsResponse(
            executions=[
                execution_pb2.ExecutionSummary(status=status, stage="staging", kind="execution")
            ],
            next_page_token="more" if request.limit == 1 else "",
        )


@pytest.fixture
def controller(monkeypatch):
    for name in ("NEST_PROFILE", "NEST_AUTH_URL", "NEST_CONTROLLER_TLS", "NEST_PROGRESS"):
        monkeypatch.delenv(name, raising=False)
    servicer = Controller()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    execution_pb2_grpc.add_ExecutionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", f"127.0.0.1:{port}")
    monkeypatch.setenv("NEST_PROJECT_ID", PROJECT_ID)
    monkeypatch.setenv("NEST_RPC_TIMEOUT", "900")
    yield servicer
    servicer.release.set()
    server.stop(0).wait()


def call(**resources):
    with source_setting(False):
        return execute_remote(lambda: None, Resources(**resources), None)


def test_a_capability_probe_timeout_reports_the_probe_deadline(controller, monkeypatch, capfd):
    controller.hang_capabilities = True
    monkeypatch.setattr(nest_client, "CAPABILITIES_TIMEOUT", 0.3)
    with pytest.raises(RpcTimeoutError) as caught:
        call(memory="1G")
    message = str(caught.value)
    assert "capability check (GetCapabilities) within 0.3 seconds" in message
    assert "submits nothing" in message
    # The call's own deadline (NEST_RPC_TIMEOUT, 900 s) is not the one that expired.
    # Checked as a phrase: the message names the Controller's random port.
    assert "900 seconds" not in message and "NEST_RPC_TIMEOUT" not in message
    assert capfd.readouterr() == ("", "")


def test_a_read_only_timeout_names_no_submission(controller, monkeypatch):
    controller.hang_capabilities = True
    monkeypatch.setattr(partition_selection, "LIST_TIMEOUT", 0.3)
    with (
        nest_client._channel(load_client_config()) as channel,
        pytest.raises(grpc.RpcError) as caught,
    ):
        partition_selection.controller_capabilities(channel, ())
    error = nest_client._controller_error(caught.value, "c:1", 0.3, submits=False)
    assert "did not reply to a read-only request within 0.3 seconds" in str(error)
    assert UNKNOWN not in str(error)


def test_a_call_timeout_without_an_id_reports_its_deadline(controller, monkeypatch, capfd):
    controller.status = None
    monkeypatch.setenv("NEST_RPC_TIMEOUT", "0.5")
    with pytest.raises(RpcTimeoutError) as caught:
        call()
    message = str(caught.value)
    assert "did not reply within 0.5 seconds" in message
    assert UNKNOWN in message and CHECK in message
    out, err = capfd.readouterr()
    assert out == ""
    assert UNKNOWN in err


def test_a_call_timeout_with_an_id_names_it(controller, monkeypatch):
    controller.status, controller.send_id = None, True
    monkeypatch.setenv("NEST_RPC_TIMEOUT", "0.5")
    with pytest.raises(RpcTimeoutError) as caught:
        call()
    assert f"accepted this call as execution {EXECUTION_ID}" in str(caught.value)
    assert UNKNOWN not in str(caught.value)


def test_a_transport_error_without_an_id_says_how_to_check(controller, capfd):
    with pytest.raises(ConnectionError) as caught:
        call()
    message = str(caught.value)
    assert "Stream removed" in message
    assert "may or may not have received this call" in message
    assert CHECK in message
    out, err = capfd.readouterr()
    assert out == ""
    [line] = err.splitlines()
    assert line.startswith("nest: Failed after ")
    assert UNKNOWN in line and "`nest execution list`" in line


def test_a_transport_error_with_an_id_names_it(controller, capfd):
    controller.send_id = True
    with pytest.raises(ConnectionError) as caught:
        call()
    message = str(caught.value)
    assert f"accepted this call as execution {EXECUTION_ID}" in message
    assert f"nest execution status {EXECUTION_ID}" in message
    assert UNKNOWN not in message
    assert getattr(caught.value, "execution_id", None) == EXECUTION_ID
    out, err = capfd.readouterr()
    assert out == ""
    assert f"nest execution status {EXECUTION_ID}" in err
    assert UNKNOWN not in err


def test_an_unclassified_transport_status_carries_the_note(controller):
    controller.status = grpc.StatusCode.INTERNAL
    with pytest.raises(grpc.RpcError) as caught:
        call()
    [note] = caught.value.__notes__
    assert "may or may not have received this call" in note and CHECK in note


def test_a_refusal_is_not_reported_as_unconfirmed(controller, capfd):
    controller.status = grpc.StatusCode.INVALID_ARGUMENT
    with pytest.raises(grpc.RpcError) as caught:
        call()
    assert not getattr(caught.value, "__notes__", [])
    assert UNKNOWN not in capfd.readouterr().err


@pytest.mark.parametrize("status", [grpc.StatusCode.UNAVAILABLE, None])
def test_an_unacknowledged_submission_says_how_to_check(controller, monkeypatch, status):
    controller.status = status
    monkeypatch.setattr(nest_execution, "SUBMIT_RETRIES", 0)
    monkeypatch.setattr(nest_execution, "SUBMIT_TIMEOUT", 0.5)
    with source_setting(False), pytest.raises(SubmissionNotAcknowledgedError) as caught:
        nest_execution.submit_remote(lambda: None, Resources(), None)
    message = str(caught.value)
    assert UNKNOWN in message and CHECK in message
    # The call's own deadline (NEST_RPC_TIMEOUT, 900 s) is not the one reported.
    # Checked as a phrase: the message names a random port and a random execution key.
    assert "900 seconds" not in message and "NEST_RPC_TIMEOUT" not in message
    assert "within 60 seconds" not in message
    if status is None:
        assert "did not reply within 0.5 seconds" in message


def test_an_unclassified_submission_error_carries_the_note(controller):
    controller.status = grpc.StatusCode.INTERNAL
    with source_setting(False), pytest.raises(grpc.RpcError) as caught:
        nest_execution.submit_remote(lambda: None, Resources(), None)
    [note] = caught.value.__notes__
    assert "may or may not have received this submission" in note and CHECK in note


@pytest.mark.parametrize(
    ("status", "where"),
    [
        (grpc.StatusCode.UNAVAILABLE, "send_id"),
        (grpc.StatusCode.UNAVAILABLE, "trailing_id"),
        (grpc.StatusCode.DEADLINE_EXCEEDED, "trailing_id"),
        (grpc.StatusCode.INTERNAL, "send_id"),
        (None, "send_id"),
    ],
)
def test_a_submission_keeps_the_id_a_failed_send_carried(controller, monkeypatch, status, where):
    controller.status, controller.id_once = status, True
    setattr(controller, where, True)
    monkeypatch.setattr(nest_execution, "SUBMIT_RETRIES", 1)
    monkeypatch.setattr(nest_execution, "SUBMIT_TIMEOUT", 0.5)
    monkeypatch.setattr(nest_execution.time, "sleep", lambda _: None)
    with source_setting(False), pytest.raises(SubmissionNotAcknowledgedError) as caught:
        nest_execution.submit_remote(lambda: None, Resources(), None)
    error = caught.value
    assert getattr(error, "execution_id", None) == EXECUTION_ID
    assert f"nest execution status {EXECUTION_ID}" in str(error)
    assert UNKNOWN not in str(error)
    assert "recover()" in str(error)
    # recover() resends under the same key and still knows the ID.
    with pytest.raises(SubmissionNotAcknowledgedError) as again:
        caught.value.recover()
    assert getattr(again.value, "execution_id", None) == EXECUTION_ID
    assert UNKNOWN not in str(again.value)


def test_execution_list_prints_ids(controller, capsys):
    assert cli.main(["execution", "list"]) == 0
    out, err = capsys.readouterr()
    assert out == f"{EXECUTION_ID}  PREPARING (staging)\n"
    assert err == ""
    assert cli.main(["execution", "list", "--limit", "1", "--json"]) == 0
    out, err = capsys.readouterr()
    [row] = json.loads(out)
    assert (row["execution_id"], row["stage"], row["kind"]) == (
        EXECUTION_ID,
        "staging",
        "execution",
    )
    assert "next page: --page more" in err
    assert cli.main(["execution", "list", "--limit", "0"]) == 2
