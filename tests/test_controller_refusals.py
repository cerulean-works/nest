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
    ],
)
def test_refusal_status_keeps_kind_and_reason(code):
    details = "The time limit may be at most 86400 seconds per submission [limit_walltime]"
    error = _controller_error(FakeCall(code, details), "addr", 900)
    assert isinstance(error, ControllerRefusalError)
    assert error.status == code.name
    assert error.reason == "limit_walltime"
    assert error.details == "The time limit may be at most 86400 seconds per submission"
    assert str(error) == details
    assert "Rendezvous" not in str(error)


def test_refusal_without_reason():
    error = _controller_error(FakeCall(grpc.StatusCode.INVALID_ARGUMENT, "bad"), "addr", 900)
    assert isinstance(error, ControllerRefusalError)
    assert error.reason is None and str(error) == "bad"


def test_unknown_status_falls_back_to_code_and_details():
    error = _controller_error(FakeCall(grpc.StatusCode.INTERNAL, "boom"), "addr", 900)
    assert isinstance(error, ControllerRefusalError)
    assert error.status == "INTERNAL" and error.details == "boom"
