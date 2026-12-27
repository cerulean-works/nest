"""A blocking `.remote()` call learns its execution ID.

A fake Controller, served over real local gRPC, plays a Controller with the
Execution Registry (the ID in the initial metadata once admitted, repeated in the
trailing metadata), one from before that header (the ID only in the trailing
metadata) and one from before execution IDs (no ID at all). The client logs the ID
once, attaches it to the exceptions it raises, and exposes it through
`nest.client.last_execution_id()`; the call's return value is unchanged.
"""

import logging
import socket
import threading
import uuid
from concurrent import futures

import cloudpickle
import grpc
import pytest

from nest.client import execute_remote, last_execution_id, source_setting
from nest.errors import (
    ERROR_KIND_METADATA,
    EXECUTION_ID_METADATA,
    ExecutionTimeoutError,
    RemoteExecutionError,
    RpcTimeoutError,
)
from nest.package_status import REBUILD_NOTICE_METADATA, EnvironmentRebuildWarning
from nest.proto import execution_pb2, execution_pb2_grpc
from nest.remote import Resources

EXECUTION_ID = "4795d3a88c544e069e0be05db9626b03"


def _remote_error() -> bytes:
    return cloudpickle.dumps(
        {
            "__nest_remote_error_v1__": True,
            "type": "builtins.ValueError",
            "message": "worker failure marker",
            "traceback": "Traceback (most recent call last):\nValueError: worker failure marker\n",
        }
    )


class FakeController(execution_pb2_grpc.ExecutionServiceServicer):
    """Answers `Execute` as the test's `mode` says."""

    def __init__(self):
        self.mode = "registry"
        self.release = threading.Event()
        self.calls = 0
        self.trailing: tuple = ()

    def Execute(self, request, context):
        self.calls += 1
        mode = self.mode
        if mode in ("registry", "raises", "slow", "infrastructure"):
            context.send_initial_metadata(((EXECUTION_ID_METADATA, EXECUTION_ID),))
        if mode == "invalid":
            context.send_initial_metadata(((EXECUTION_ID_METADATA, "../not-an-id"),))
        if mode == "slow":
            # Longer than the client's deadline: the call is still running when
            # the client stops waiting, and nothing cancels it.
            self.release.wait(10)
        if mode == "infrastructure":
            context.set_trailing_metadata(
                (
                    (ERROR_KIND_METADATA, "execution_timeout"),
                    ("nest-job-id", "4242"),
                    (EXECUTION_ID_METADATA, EXECUTION_ID),
                )
            )
            context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, "Slurm job 4242 did not finish")
        if mode in ("registry", "raises", "trailing_only"):
            context.set_trailing_metadata(((EXECUTION_ID_METADATA, EXECUTION_ID), *self.trailing))
        if mode == "raises":
            return execution_pb2.ExecuteResponse(result=_remote_error())
        return execution_pb2.ExecuteResponse(result=cloudpickle.dumps(42))


@pytest.fixture
def fake(monkeypatch):
    for name in ("NEST_PROFILE", "NEST_AUTH_URL", "NEST_PROJECT_ID", "NEST_CONTROLLER_TLS"):
        monkeypatch.delenv(name, raising=False)
    controller = FakeController()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    execution_pb2_grpc.add_ExecutionServiceServicer_to_server(controller, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", f"127.0.0.1:{port}")
    yield controller
    controller.release.set()
    server.stop(0).wait()


def call():
    with source_setting(False):
        return execute_remote(lambda: 0, Resources(), None)


def accepted_lines(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("Execution accepted")]


def test_accepted_call_logs_its_execution_id_once(fake, caplog):
    caplog.set_level(logging.INFO, logger="nest")
    assert call() == 42
    [line] = accepted_lines(caplog)
    assert line.levelno == logging.INFO
    assert line.name == "nest.client"
    assert line.getMessage() == f"Execution accepted execution_id={EXECUTION_ID}"
    assert last_execution_id() == EXECUTION_ID


def test_execution_id_is_logged_while_the_call_still_waits(fake, caplog):
    fake.mode = "slow"
    caplog.set_level(logging.INFO, logger="nest")
    with futures.ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(call)
        for _ in range(100):
            if accepted_lines(caplog):
                break
            threading.Event().wait(0.05)
        # Logged before the Controller replied: the reply is still held.
        assert len(accepted_lines(caplog)) == 1
        assert not result.done()
        fake.release.set()
        assert result.result(timeout=10) == 42


def test_remote_exception_carries_the_execution_id(fake, caplog):
    fake.mode = "raises"
    caplog.set_level(logging.INFO, logger="nest")
    with pytest.raises(RemoteExecutionError, match="worker failure marker") as caught:
        call()
    error = caught.value
    assert getattr(error, "execution_id", None) == EXECUTION_ID
    assert error.remote_type == "builtins.ValueError"
    assert any(f"nest execution logs {EXECUTION_ID}" in note for note in error.__notes__)
    assert len(accepted_lines(caplog)) == 1


def test_timeout_carries_the_execution_id_and_cancels_nothing(fake, monkeypatch):
    fake.mode = "slow"
    monkeypatch.setenv("NEST_RPC_TIMEOUT", "1")
    with pytest.raises(RpcTimeoutError) as caught:
        call()
    error = caught.value
    assert getattr(error, "execution_id", None) == EXECUTION_ID
    assert "was not cancelled" in str(error)
    assert any(f"nest execution status {EXECUTION_ID}" in note for note in error.__notes__)
    # Sent once and never again: a timeout is not retried.
    assert fake.calls == 1
    assert last_execution_id() == EXECUTION_ID


def test_infrastructure_error_carries_the_execution_id(fake):
    fake.mode = "infrastructure"
    with pytest.raises(ExecutionTimeoutError) as caught:
        call()
    assert caught.value.job_id == 4242
    assert getattr(caught.value, "execution_id", None) == EXECUTION_ID


def test_connection_error_before_acceptance_has_no_execution_id(fake, monkeypatch):
    # Nothing listens on this port: the call never reaches a Controller.
    with socket_port() as port:
        monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", f"127.0.0.1:{port}")
    with pytest.raises(ConnectionError) as caught:
        call()
    assert not hasattr(caught.value, "execution_id")
    assert last_execution_id() is None


def test_controller_without_the_header_reports_the_id_at_the_end(fake, caplog):
    fake.mode = "trailing_only"
    caplog.set_level(logging.INFO, logger="nest")
    assert call() == 42
    assert len(accepted_lines(caplog)) == 1
    assert last_execution_id() == EXECUTION_ID


def test_controller_without_execution_ids_still_works(fake, caplog):
    fake.mode = "legacy"
    caplog.set_level(logging.INFO, logger="nest")
    assert call() == 42
    assert accepted_lines(caplog) == []
    assert last_execution_id() is None


def test_each_call_clears_the_previous_execution_id(fake):
    assert call() == 42
    assert last_execution_id() == EXECUTION_ID
    fake.mode = "legacy"
    assert call() == 42
    assert last_execution_id() is None


def test_a_call_that_fails_before_sending_clears_the_previous_id(fake, monkeypatch):
    assert call() == 42
    assert last_execution_id() == EXECUTION_ID
    monkeypatch.setenv("NEST_RPC_TIMEOUT", "-5")
    with pytest.raises(ValueError):
        call()
    assert fake.calls == 1
    assert last_execution_id() is None


def test_an_invalid_execution_id_is_ignored(fake, caplog):
    fake.mode = "invalid"
    caplog.set_level(logging.DEBUG, logger="nest")
    assert call() == 42
    assert accepted_lines(caplog) == []
    assert "not-an-id" not in caplog.text
    assert last_execution_id() is None


class socket_port:
    """A loopback port that was free a moment ago and has no listener."""

    def __enter__(self) -> int:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        return self.sock.getsockname()[1]

    def __exit__(self, *exc) -> None:
        self.sock.close()


@pytest.mark.parametrize("mode", ["registry", "raises"])
def test_a_calls_rebuild_notice_is_a_warning_once_it_ended(fake, recwarn, mode):
    fake.mode = mode
    notice = execution_pb2.RebuildNotice(
        environment_id=uuid.uuid4().hex, packages=30, names=[f"p{i:02d}" for i in range(20)]
    )
    for value in (b"\xff", notice.SerializeToString(), notice.SerializeToString()):
        fake.trailing = ((REBUILD_NOTICE_METADATA, value),)
        if mode == "raises":
            with pytest.raises(RemoteExecutionError):
                call()
        else:
            assert call() == 42
    [warning] = [w for w in recwarn if w.category is EnvironmentRebuildWarning]
    text = str(warning.message)
    assert "p18, p19 and 10 more have no usable wheel" in text
    assert text.endswith(f"`nest execution status {EXECUTION_ID}` shows all names.")
    assert warning.filename == __file__
