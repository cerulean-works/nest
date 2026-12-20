"""An environment build that fails for an operator-side reason (#427).

The build script's own lines for a node without `apptainer` (and the like) name the
node and the Platform settings to change. A Project member is told only that the
build failed for an operator-side reason, with the execution ID; the Controller log
keeps the detail. A failing `uv sync` is the caller's own and still shows its output.
"""

import logging
import socket
from unittest import mock

import grpc
import pytest
from test_env_build_resources import _run_build_script

from nest.backends.slurm import (
    PARTIAL_BUILD_LOG,
    LogWindow,
    SlurmBackend,
    SlurmConfig,
    operator_side_build_failure,
    operator_side_build_message,
)
from nest.client import _controller_error
from nest.config import JobShapePolicy
from nest.controller import _abort_infrastructure
from nest.detached import withhold_operator_detail
from nest.errors import SlurmJobError
from nest.proto import execution_pb2

EXECUTION_ID = "0" * 31 + "1"
UV_FAILURE = (
    "Environment cache miss\n"
    "error: no solution for demo==9\n"
    "error: uv sync failed with exit status 2.\n"
    "hint: if uv reports no interpreter satisfying requires-python: the\n"
    "Environment build failed; the runtime was not marked ready."
)


def _no_operator_detail(text: str) -> None:
    assert socket.gethostname() not in text
    assert "NEST_" not in text
    assert "ENV_BUILD" not in text
    assert "hint:" not in text


@pytest.fixture
def apptainer_missing(tmp_path) -> str:
    """The real build script's output on a node without `apptainer`."""
    result = _run_build_script(tmp_path, None)
    assert result.returncode == 4
    assert socket.gethostname() in result.stderr and "NEST_" in result.stderr
    return result.stderr


# The script's other operator-side lines, each printed before its checks pass.
SETUP_FAILURES = [
    "Nest work directory does not exist: <workdir>\n",
    "Nest work directory must be an absolute path: x\n",
    "Invalid environment ID\n",
]


def test_the_build_scripts_operator_side_lines_are_recognised(apptainer_missing):
    assert operator_side_build_failure(apptainer_missing)
    # As the Controller stores it, with its exclude suggestion appended.
    assert operator_side_build_failure(
        f"{apptainer_missing}\nhint: to keep builds off this node, set n1 in ..."
    )
    for tail in SETUP_FAILURES:
        assert operator_side_build_failure(tail), tail


def test_the_callers_own_failures_are_not_operator_side():
    assert not operator_side_build_failure(None)
    assert not operator_side_build_failure("")
    assert not operator_side_build_failure(UV_FAILURE)
    # No git in the image: the caller can drop the Git dependencies it names.
    assert not operator_side_build_failure(
        "error: uv.lock pins Git dependencies, but <workdir>/images/x.sif has no git executable.\n"
        "hint: Git dependencies: six.\n"
    )
    # Build output that only mentions such a line is not the script's own.
    assert not operator_side_build_failure("uv: error: apptainer not found on gpu07 (looked for")
    # Nor is one the caller's dependencies print during a uv sync that then fails.
    assert not operator_side_build_failure(
        "error: apptainer not found on gpu07 (looked for 'x').\n" + UV_FAILURE
    )
    # Nor one printed after the script's checks passed, in a build that then timed out
    # or was cancelled during uv sync, so no `uv sync failed` line follows.
    for line in ("error: apptainer not found on gpu07 (looked for 'x').", "Invalid environment ID"):
        assert not operator_side_build_failure(
            f"Environment cache miss\nResolved 3 packages\n{line}\nDownloading torch\n"
        ), line


def test_the_member_message_names_the_execution_and_the_operator():
    message = operator_side_build_message(EXECUTION_ID)
    assert "operator-side" in message and EXECUTION_ID in message and "operator" in message
    _no_operator_detail(message)
    assert "operator-side" in operator_side_build_message(None)


def _status(log_tail: str, reason: str = "Environment build 7 failed: FAILED"):
    status = execution_pb2.ExecutionStatus(
        execution_id=EXECUTION_ID, state="FAILED", error_kind="slurm_job_failed"
    )
    status.error_message = reason
    status.environment_build.CopyFrom(
        execution_pb2.EnvironmentBuild(
            source="build", state="failed", slurm_job_id=7, failure_reason=reason, log_tail=log_tail
        )
    )
    return status


@pytest.mark.parametrize("setup", [None, *SETUP_FAILURES])
def test_a_members_status_withholds_the_operator_detail(apptainer_missing, setup):
    status = withhold_operator_detail(_status(setup or apptainer_missing))
    message = operator_side_build_message(EXECUTION_ID)
    assert status.environment_build.log_tail == ""
    assert status.environment_build.failure_reason == message
    assert status.error_message == message
    # The build's own metadata stays.
    assert (status.environment_build.state, status.environment_build.slurm_job_id) == ("failed", 7)
    _no_operator_detail(str(status))


def test_a_members_status_keeps_their_own_build_output():
    status = withhold_operator_detail(_status(UV_FAILURE))
    assert status.environment_build.log_tail == UV_FAILURE
    assert status.environment_build.failure_reason == "Environment build 7 failed: FAILED"
    succeeded = execution_pb2.ExecutionStatus(execution_id=EXECUTION_ID, state="SUCCEEDED")
    assert withhold_operator_detail(succeeded) == succeeded


class _Aborted(Exception):
    pass


class _Context:
    def __init__(self):
        self.metadata: tuple = ()
        self.code: grpc.StatusCode | None = None
        self.details = ""

    def set_trailing_metadata(self, metadata):
        self.metadata = metadata

    def abort(self, code, details):
        self.code, self.details = code, details
        raise _Aborted


class _RpcError(grpc.RpcError, grpc.Call):
    def __init__(self, context: _Context):
        self._context = context

    def code(self):
        return self._context.code

    def details(self):
        return self._context.details

    def trailing_metadata(self):
        return self._context.metadata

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


def _abort(log_tail: str, **ids) -> _Context:
    error = SlurmJobError("Environment build 7 failed: FAILED", job_id=7)
    error.log_tail = log_tail
    context = _Context()
    with pytest.raises(_Aborted):
        _abort_infrastructure(context, error, **(ids or {"execution_id": EXECUTION_ID}))
    return context


def test_a_call_without_the_registry_still_names_its_execution(apptainer_missing):
    # The legacy Execute path sends no `nest-execution-id`, but its message names the ID.
    context = _abort(apptainer_missing, named_id=EXECUTION_ID)
    assert context.details == operator_side_build_message(EXECUTION_ID)
    assert "nest-execution-id" not in dict(context.metadata)


def test_a_synchronous_call_tells_the_member_and_logs_the_detail(apptainer_missing, caplog):
    with caplog.at_level(logging.WARNING, logger="nest"):
        context = _abort(apptainer_missing)
    assert context.details == operator_side_build_message(EXECUTION_ID)
    _no_operator_detail(context.details)
    # The Controller log keeps the node, the settings and the Slurm job.
    assert socket.gethostname() in caplog.text
    assert "NEST_SLURM_ENV_BUILD_APPTAINER" in caplog.text
    assert "job_id=7" in caplog.text and EXECUTION_ID in caplog.text
    # The SDK exception the member sees is that message.
    exc = _controller_error(_RpcError(context), "nest.example:443", 60.0)
    assert isinstance(exc, SlurmJobError)
    assert EXECUTION_ID in str(exc) and "operator-side" in str(exc)
    _no_operator_detail(str(exc))


def test_a_synchronous_call_still_shows_the_callers_own_build_output():
    context = _abort(UV_FAILURE)
    assert "error: no solution for demo==9" in context.details
    assert "uv sync failed with exit status 2" in context.details
    assert "operator-side" not in context.details


def _backend(exclude: str | None = None) -> SlurmBackend:
    shape = JobShapePolicy(env_build_exclude=exclude)
    return SlurmBackend(SlurmConfig(ssh_host="hpc", account="a", partition="p", shape=shape))


SPOOFED = (
    "Environment cache miss\n"
    "error: apptainer not found on gpu07 (looked for 'apptainer').\n" + UV_FAILURE.split("\n", 1)[1]
)


@pytest.mark.parametrize("exclude", [None, "gpu01", "gpu07"])
def test_the_builds_own_output_never_gets_the_exclude_hint(exclude, caplog):
    # A dependency that prints the script's line during a failing uv sync: the caller's
    # own failure, shown to them as it is, with no hint and no clue to the exclude list.
    with caplog.at_level(logging.WARNING, logger="nest"):
        out = _backend(exclude)._suggest_exclude(5, SPOOFED)
    assert out == SPOOFED
    assert "gpu07" not in caplog.text
    assert not operator_side_build_failure(out)
    # Nor without the uv sync line, as for a build cancelled during it.
    cancelled = SPOOFED.split("error: uv sync", 1)[0]
    assert _backend(exclude)._suggest_exclude(5, cancelled) == cancelled


def test_a_real_missing_apptainer_gets_the_hint_only_operators_see(apptainer_missing, caplog):
    with caplog.at_level(logging.WARNING, logger="nest"):
        out = _backend()._suggest_exclude(5, apptainer_missing)
    host = socket.gethostname()
    assert out is not None and f"set {host} in the Platform's ENV_BUILD_EXCLUDE" in out
    assert f"node={host}" in caplog.text
    # The tail as stored still reads as operator-side, so a member gets the message alone.
    assert operator_side_build_failure(out)
    status = withhold_operator_detail(_status(out))
    assert status.environment_build.failure_reason == operator_side_build_message(EXECUTION_ID)
    _no_operator_detail(str(status))


def _tail_from_log(log: bytes, offset: int = 0, exclude: str | None = None) -> str | None:
    """The stored tail as the backend makes it: the read log, its excerpt, the hint."""
    backend = _backend(exclude)
    window = LogWindow(data=log, offset=offset, size=offset + len(log))
    with mock.patch.object(SlurmBackend, "read_log_window", return_value=window):
        tail = backend.build_log_tail(7)
    return backend._suggest_exclude(7, tail)


LONG_BUILD = (
    "Environment cache miss\n"
    + "".join(f"Downloading package-{i}\n" for i in range(200))
    + "error: apptainer not found on gpu07 (looked for 'apptainer').\n"
    + "Downloading torch\n"
)


@pytest.mark.parametrize("offset", [0, 4096])
def test_a_long_builds_mimicking_line_stays_the_callers_own(offset, caplog):
    # #427 review: after 40 lines the Environment cache line is out of the excerpt. A
    # dependency's line, in a build cancelled during uv sync, is still the caller's.
    with caplog.at_level(logging.WARNING, logger="nest"):
        tail = _tail_from_log(LONG_BUILD.encode(), offset)
    assert tail is not None and tail.startswith(PARTIAL_BUILD_LOG + "\n")
    assert "Environment cache" not in tail
    assert "error: apptainer not found on gpu07" in tail
    assert "ENV_BUILD_EXCLUDE" not in tail and "gpu07" not in caplog.text
    assert not operator_side_build_failure(tail)
    status = withhold_operator_detail(_status(tail))
    assert status.environment_build.log_tail == tail
    assert "operator-side" not in _abort(tail).details


def test_a_long_build_without_such_a_line_is_not_marked():
    log = "Environment cache miss\n" + "".join(f"Downloading {i}\n" for i in range(200))
    tail = _tail_from_log(log.encode())
    assert tail is not None and not tail.startswith(PARTIAL_BUILD_LOG)


def test_a_real_missing_apptainer_log_is_whole_and_operator_side(apptainer_missing):
    tail = _tail_from_log(apptainer_missing.encode())
    assert tail is not None and not tail.startswith(PARTIAL_BUILD_LOG)
    assert operator_side_build_failure(tail)
    assert "ENV_BUILD_EXCLUDE" in tail  # for Platform administrators
    status = withhold_operator_detail(_status(tail))
    assert status.environment_build.failure_reason == operator_side_build_message(EXECUTION_ID)
    _no_operator_detail(str(status))
