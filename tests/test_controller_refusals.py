import grpc
import pytest

from nest.client import _controller_error
from nest.errors import ControllerRefusalError


class FakeCall(grpc.RpcError):
    def __init__(self, code, details=""):
        self._code, self._details = code, details

    def code(self):
        return self._code

    def details(self):
        return self._details

    def trailing_metadata(self):
        return ()


@pytest.mark.parametrize(
    "code",
    [
        grpc.StatusCode.FAILED_PRECONDITION,
        grpc.StatusCode.RESOURCE_EXHAUSTED,
        grpc.StatusCode.INVALID_ARGUMENT,
        grpc.StatusCode.OUT_OF_RANGE,
        grpc.StatusCode.ABORTED,
        grpc.StatusCode.ALREADY_EXISTS,
    ],
)
def test_refusal_status_keeps_kind_and_reason(code):
    details = "The time limit may be at most 86400 seconds per submission [limit_walltime]"
    error = _controller_error(FakeCall(code, details), "addr", 900)
    assert isinstance(error, ControllerRefusalError)
    assert error.status == code.name
    assert error.reason == "limit_walltime"
    assert error.message == "The time limit may be at most 86400 seconds per submission"
    assert isinstance(error, grpc.RpcError) and error.code() == code and error.details() == details
    assert str(error) == details
    assert "Rendezvous" not in str(error)


def test_refusal_without_reason():
    error = _controller_error(FakeCall(grpc.StatusCode.INVALID_ARGUMENT, "bad"), "addr", 900)
    assert isinstance(error, ControllerRefusalError)
    assert error.reason is None and str(error) == "bad"


def test_unclassified_status_is_left_to_propagate():
    assert _controller_error(FakeCall(grpc.StatusCode.INTERNAL, "boom"), "addr", 900) is None
    assert _controller_error(FakeCall(grpc.StatusCode.UNKNOWN, "boom"), "addr", 900) is None


def test_raw_rpc_error_prints_code_and_details_not_its_repr():
    from nest.progress import _reason

    reason = _reason(FakeCall(grpc.StatusCode.INTERNAL, "boom"))
    assert reason == "INTERNAL: boom"


def test_cli_text_for_an_unclassified_rpc_error():
    from nest.cli import _rpc_text

    assert _rpc_text(FakeCall(grpc.StatusCode.UNKNOWN, "boom")) == "UNKNOWN: boom"


@pytest.mark.parametrize(
    "code",
    [
        grpc.StatusCode.INTERNAL,
        grpc.StatusCode.UNKNOWN,
        grpc.StatusCode.CANCELLED,
    ],
)
def test_other_statuses_stay_unmapped(code):
    assert _controller_error(FakeCall(code, "x"), "addr", 900) is None


def test_a_fenced_abort_keeps_its_infrastructure_error():
    class Fenced(FakeCall):
        def trailing_metadata(self):
            return (("nest-error-kind", "fenced"),)

    error = _controller_error(Fenced(grpc.StatusCode.ABORTED, "fenced"), "addr", 900)
    assert error is None


@pytest.mark.parametrize("name", ["pyproject.toml", "uv.lock"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_a_bom_file_still_gets_the_python_version_guard(name, newline):
    from nest.errors import PythonVersionMismatchError
    from nest.python_version import check_project

    body = newline.join(["[project]", 'name = "x"', 'requires-python = "<3.0"', ""]).encode()
    bom = b"\xef\xbb\xbf" + body
    empty = b""
    with pytest.raises(PythonVersionMismatchError):
        check_project(*((bom, empty) if name == "pyproject.toml" else (empty, bom)))


@pytest.fixture
def aborting_controller(monkeypatch, tmp_path):
    import uuid
    from concurrent import futures

    from nest.proto import execution_pb2_grpc

    class Servicer(execution_pb2_grpc.ExecutionServiceServicer):
        def __getattribute__(self, name):
            if name[:1].isupper():

                def fail(request, context):
                    context.abort(grpc.StatusCode.INTERNAL, "boom")

                return fail
            return super().__getattribute__(name)

    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    execution_pb2_grpc.add_ExecutionServiceServicer_to_server(Servicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    for key in [k for k in __import__("os").environ if k.startswith("NEST_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", f"127.0.0.1:{port}")
    monkeypatch.setenv("NEST_PROJECT_ID", str(uuid.uuid4()))
    yield
    server.stop(None)


@pytest.mark.parametrize(
    "argv",
    [("limits",), ("execution", "list"), ("execution", "status", "0" * 32)],
    ids=lambda argv: " ".join(argv),
)
def test_cli_never_prints_a_grpc_repr(aborting_controller, capsys, argv):
    from nest import cli

    assert cli.main(list(argv)) != 0
    err = capsys.readouterr().err
    assert "INTERNAL: boom" in err
    assert "_InactiveRpcError" not in err and "debug_error_string" not in err


def test_unavailable_is_a_connection_error_not_a_refusal():
    error = _controller_error(FakeCall(grpc.StatusCode.UNAVAILABLE, "x"), "addr", 900)
    assert isinstance(error, ConnectionError)


@pytest.mark.parametrize(
    ("code", "kind", "details"),
    [
        (grpc.StatusCode.INVALID_ARGUMENT, "invalid_time", "Bad time [invalid_time]"),
        (
            grpc.StatusCode.FAILED_PRECONDITION,
            "idempotency_conflict",
            "Key reused [idempotency_conflict]",
        ),
        (
            grpc.StatusCode.RESOURCE_EXHAUSTED,
            "limit_detached_preparations",
            "Too many [limit_detached_preparations]",
        ),
    ],
)
def test_a_tagged_refusal_is_still_a_refusal(code, kind, details):
    class Tagged(FakeCall):
        def trailing_metadata(self):
            return (("nest-error-kind", kind),)

    error = _controller_error(Tagged(code, details), "addr", 900)
    assert isinstance(error, ControllerRefusalError)
    assert error.reason == kind and error.status == code.name
