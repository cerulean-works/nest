"""An environment build that fails for an operator-side reason (#427).

The Controller attributes a failure to the operator only from evidence the build's own
code cannot make: Slurm's exit status 4, which `environment-smoke.sbatch` gives a node
without `apptainer` before anything else runs. A Project member is then told only that
the build failed for an operator-side reason, with the execution ID. Whatever the
attribution, a member never gets the log lines meant for operators (the node, the
Platform settings), and a failing `uv sync` still shows them their own output.
"""

import logging
import socket
from unittest import mock

import grpc
import pytest
from test_env_build_resources import _run_build_script

from nest.backends.slurm import (
    BUILD_NODE_FAILED_REASON,
    OPERATOR_SIDE_BUILD_REASON,
    LogWindow,
    SlurmAccounting,
    SlurmBackend,
    SlurmConfig,
    member_build_log,
    operator_side_build_failure,
    operator_side_build_message,
)
from nest.client import _controller_error
from nest.config import JobShapePolicy
from nest.controller import _abort_infrastructure
from nest.detached import withhold_operator_detail
from nest.errors import InfrastructureError, SlurmJobError
from nest.proto import execution_pb2

EXECUTION_ID = "0" * 31 + "1"
FAILED = "Environment build 7 failed: FAILED"
UV_FAILURE = (
    "Environment cache miss\n"
    "error: no solution for demo==9\n"
    "error: uv sync failed with exit status 2.\n"
    "hint: if uv reports no interpreter satisfying requires-python: the\n"
    "Environment build failed; the runtime was not marked ready."
)
LONG_SPOOF = (
    "Environment cache miss\n"
    + "".join(f"Downloading package-{i}\n" for i in range(200))
    + "error: apptainer not found on gpu07 (looked for 'apptainer').\n"
    + "Downloading torch\n"
)


def operator_detail_in(status: execution_pb2.ExecutionStatus) -> bool:
    """Whether a member sees less of `status` than it has."""
    copy = execution_pb2.ExecutionStatus()
    copy.CopyFrom(status)
    return withhold_operator_detail(copy) != status


def _no_operator_detail(text: str) -> None:
    assert socket.gethostname() not in text
    assert "gpu07" not in text
    assert "NEST_" not in text
    assert "ENV_BUILD" not in text


@pytest.fixture
def apptainer_missing(tmp_path) -> str:
    """The real build script's output on a node without `apptainer` (exit status 4)."""
    result = _run_build_script(tmp_path, None)
    assert result.returncode == 4
    assert socket.gethostname() in result.stderr and "NEST_" in result.stderr
    return result.stderr


def _backend(exclude: str | None = None) -> SlurmBackend:
    shape = JobShapePolicy(env_build_exclude=exclude)
    return SlurmBackend(SlurmConfig(ssh_host="hpc", account="a", partition="p", shape=shape))


def _fail(log: str, exit_code: str | None, *, offset: int = 0) -> SlurmJobError:
    """A build failure as the backend reports it: its read log, excerpt and attribution."""
    backend = _backend()
    window = LogWindow(data=log.encode(), offset=offset, size=offset + len(log))
    accounting = None if exit_code is None else SlurmAccounting(7, "FAILED", exit_code=exit_code)
    error = SlurmJobError(FAILED, job_id=7)
    with (
        mock.patch.object(SlurmBackend, "read_log_window", return_value=window),
        mock.patch.object(SlurmBackend, "accounting", return_value=accounting),
    ):
        error.log_tail = backend.build_log_tail(7)
        backend._attribute_build_failure(error, 7)
    return error


def _status(error: SlurmJobError) -> execution_pb2.ExecutionStatus:
    """The status `GetExecution` builds for it, before what the caller may see is decided."""
    status = execution_pb2.ExecutionStatus(
        execution_id=EXECUTION_ID, state="FAILED", error_kind="slurm_job_failed"
    )
    status.error_message = str(error)
    status.environment_build.CopyFrom(
        execution_pb2.EnvironmentBuild(
            source="build",
            state="failed",
            slurm_job_id=7,
            failure_reason=str(error),
            log_tail=error.log_tail or "",
        )
    )
    return status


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


def _abort(error: SlurmJobError, **ids) -> _Context:
    context = _Context()
    with pytest.raises(_Aborted):
        _abort_infrastructure(context, error, **(ids or {"execution_id": EXECUTION_ID}))
    return context


# Attribution: exit status 4 with the script's own line, and no failing uv sync.


def test_a_node_without_apptainer_is_attributed_to_the_operator(apptainer_missing, caplog):
    with caplog.at_level(logging.WARNING, logger="nest"):
        error = _fail(apptainer_missing, "4:0")
    host = socket.gethostname()
    assert str(error) == FAILED + OPERATOR_SIDE_BUILD_REASON
    assert operator_side_build_failure(str(error))
    # Platform administrators get the node, the settings and the exclude suggestion.
    assert error.log_tail is not None
    assert f"apptainer not found on {host}" in error.log_tail
    assert f"set {host} in the Platform's ENV_BUILD_EXCLUDE" in error.log_tail
    assert f"node={host}" in caplog.text


def test_a_long_job_log_before_the_script_is_still_attributed(apptainer_missing):
    # Site preamble before the script, read from past the log's start: the exit status
    # decides, and the member sees the message alone.
    preamble = "".join(f"site: module {i} loaded\n" for i in range(45))
    error = _fail(preamble + apptainer_missing, "4:0", offset=4096)
    assert operator_side_build_failure(str(error))
    status = withhold_operator_detail(_status(error))
    assert status.environment_build.failure_reason == operator_side_build_message(EXECUTION_ID)
    assert status.error_message == operator_side_build_message(EXECUTION_ID)
    assert status.environment_build.log_tail == ""
    _no_operator_detail(str(status))


@pytest.mark.parametrize("exit_code", [None, "1:0", "0:15", "2:0"])
def test_without_exit_status_4_nothing_is_attributed(apptainer_missing, exit_code):
    error = _fail(apptainer_missing, exit_code)
    assert str(error) == FAILED
    assert "keep builds off this node" not in (error.log_tail or "")


def test_unreadable_accounting_attributes_nothing(apptainer_missing):
    error = SlurmJobError(FAILED, job_id=7)
    error.log_tail = apptainer_missing
    with mock.patch.object(SlurmBackend, "accounting", side_effect=InfrastructureError("x")):
        _backend()._attribute_build_failure(error, 7)
    assert str(error) == FAILED


@pytest.mark.parametrize("exit_code", ["0:15", "1:0", "2:0"])
def test_a_long_cancelled_build_mimicking_the_line_is_not_attributed(exit_code, caplog):
    # A dependency prints the script's line, and the build is cancelled during uv sync.
    with caplog.at_level(logging.WARNING, logger="nest"):
        error = _fail(LONG_SPOOF, exit_code)
    assert str(error) == FAILED
    assert "ENV_BUILD_EXCLUDE" not in (error.log_tail or "")
    assert "gpu07" not in caplog.text


@pytest.mark.parametrize("exit_code", ["1:0", "2:0", "4:0"])
def test_a_failing_uv_sync_is_never_attributed(exit_code, caplog):
    # Even with the line in its output and uv's status 4: the script's own
    # `uv sync failed` line follows, and nothing of the build makes it.
    log = "error: apptainer not found on gpu07 (looked for 'x').\n" + UV_FAILURE
    with caplog.at_level(logging.WARNING, logger="nest"):
        error = _fail(log, exit_code)
    assert str(error) == FAILED
    assert "ENV_BUILD_EXCLUDE" not in (error.log_tail or "")
    assert "gpu07" not in caplog.text


# The same for exit status 9: the node can't run builds (#435).

NODE_FAILED = (
    "error: this node can't run builds: the container doesn't start on gpu07.\n"
    "Environment build failed; the runtime was not marked ready."
)


def test_a_node_that_cannot_run_builds_is_attributed_to_the_operator(caplog):
    with caplog.at_level(logging.WARNING, logger="nest"):
        error = _fail(NODE_FAILED, "9:0")
    assert str(error) == FAILED + BUILD_NODE_FAILED_REASON
    assert operator_side_build_failure(str(error))
    assert error.log_tail is not None and "doesn't start on gpu07" in error.log_tail
    assert "set gpu07 in the Platform's ENV_BUILD_EXCLUDE" in error.log_tail
    assert "node=gpu07" in caplog.text and "no apptainer" not in caplog.text
    status = withhold_operator_detail(_status(error))
    assert status.error_message == operator_side_build_message(EXECUTION_ID)
    assert status.environment_build.log_tail == ""
    _no_operator_detail(str(status))
    assert _abort(error).details == operator_side_build_message(EXECUTION_ID)


@pytest.mark.parametrize(
    ("log", "exit_code"),
    [
        # The line without the status: a dependency can print it.
        *((NODE_FAILED, code) for code in (None, "1:0", "4:0", "0:9", "9:9")),
        # The status without the line, or with the other status's line.
        ("some output", "9:0"),
        ("error: apptainer not found on gpu07 (looked for 'x').", "9:0"),
        # Not the script's own line.
        ("uv: " + NODE_FAILED, "9:0"),
        (NODE_FAILED + "\n" + UV_FAILURE, "9:0"),
    ],
)
def test_one_sign_alone_attributes_nothing(log, exit_code, caplog):
    with caplog.at_level(logging.WARNING, logger="nest"):
        error = _fail(log, exit_code)
    assert str(error) == FAILED
    assert "ENV_BUILD_EXCLUDE" not in (error.log_tail or "")
    assert "gpu07" not in caplog.text


def test_with_both_lines_the_status_decides():
    apptainer = "error: apptainer not found on gpu08 (looked for 'x').\n"
    error = _fail(apptainer + NODE_FAILED, "9:0")
    assert str(error) == FAILED + BUILD_NODE_FAILED_REASON
    assert "set gpu07 in" in (error.log_tail or "")
    error = _fail(apptainer + NODE_FAILED, "4:0")
    assert str(error) == FAILED + OPERATOR_SIDE_BUILD_REASON
    assert "set gpu08 in" in (error.log_tail or "")


@pytest.mark.parametrize(
    ("line", "exit_code"),
    [
        ("error: this node can't run builds: the container doesn't start on {}.\n", "9:0"),
        ("error: apptainer not found on {} (looked for 'x').\n", "4:0"),
    ],
)
def test_the_last_line_names_the_node(line, exit_code, caplog):
    """An earlier one may come from the build's own code."""
    with caplog.at_level(logging.WARNING, logger="nest"):
        error = _fail(line.format("gpu08") + "output\n" + line.format("gpu07"), exit_code)
    assert operator_side_build_failure(str(error))
    assert "set gpu07 in the Platform's" in (error.log_tail or "")
    assert "set gpu08" not in (error.log_tail or "")
    assert "node=gpu07" in caplog.text and "gpu08" not in caplog.text


def test_a_member_never_gets_the_line_of_a_failure_that_is_not_attributed():
    error = _fail("own output\n" + NODE_FAILED, None)
    shown = "own output\nEnvironment build failed; the runtime was not marked ready."
    assert member_build_log(error.log_tail) == shown
    status = _status(error)
    assert operator_detail_in(status)
    assert withhold_operator_detail(status).environment_build.log_tail == shown
    _no_operator_detail(_abort(error).details)


# What a member sees, whatever the attribution.


def test_a_member_never_gets_the_operators_lines(apptainer_missing):
    # Not attributed (no accounting): the excerpt still loses the node and the settings.
    error = _fail(apptainer_missing, None)
    shown = member_build_log(error.log_tail)
    assert shown is not None and "the runtime was not marked ready" in shown
    _no_operator_detail(shown)
    status = _status(error)
    assert operator_detail_in(status)
    status = withhold_operator_detail(status)
    assert status.environment_build.log_tail == shown
    assert status.error_message == FAILED
    _no_operator_detail(str(status))
    # Cut so the script's apptainer line is gone: its hints are still kept back.
    partial = apptainer_missing.split("\n", 1)[1]
    _no_operator_detail(member_build_log(partial) or "")


def test_a_member_keeps_their_own_build_output():
    status = _status(_fail(UV_FAILURE, "2:0"))
    assert not operator_detail_in(status)
    assert withhold_operator_detail(status).environment_build.log_tail == UV_FAILURE
    # A long build with a mimicking line keeps everything but that line.
    shown = member_build_log(_fail(LONG_SPOOF, "0:15").log_tail)
    assert shown is not None and "Downloading torch" in shown
    assert "apptainer not found" not in shown
    succeeded = execution_pb2.ExecutionStatus(execution_id=EXECUTION_ID, state="SUCCEEDED")
    assert not operator_detail_in(succeeded)


def test_the_member_message_names_the_execution_and_the_operator():
    message = operator_side_build_message(EXECUTION_ID)
    assert "operator-side" in message and EXECUTION_ID in message
    _no_operator_detail(message)
    assert "operator-side" in operator_side_build_message(None)
    assert not operator_side_build_failure(None)
    assert not operator_side_build_failure(message)


# The synchronous call and the SDK exception.


def test_a_synchronous_call_tells_the_member_and_logs_the_detail(apptainer_missing, caplog):
    error = _fail(apptainer_missing, "4:0")
    with caplog.at_level(logging.WARNING, logger="nest"):
        context = _abort(error)
    assert context.details == operator_side_build_message(EXECUTION_ID)
    _no_operator_detail(context.details)
    # The Controller log keeps the node, the settings and the Slurm job.
    assert socket.gethostname() in caplog.text
    assert "NEST_SLURM_ENV_BUILD_APPTAINER" in caplog.text
    assert "job_id=7" in caplog.text and EXECUTION_ID in caplog.text
    exc = _controller_error(_RpcError(context), "nest.example:443", 60.0)
    assert isinstance(exc, SlurmJobError)
    assert EXECUTION_ID in str(exc) and "operator-side" in str(exc)
    _no_operator_detail(str(exc))


def test_an_unattributed_synchronous_failure_still_hides_the_operators_lines(
    apptainer_missing, caplog
):
    with caplog.at_level(logging.WARNING, logger="nest"):
        context = _abort(_fail(apptainer_missing, None))
    assert context.details.startswith(FAILED)
    assert "the runtime was not marked ready" in context.details
    _no_operator_detail(context.details)
    assert socket.gethostname() in caplog.text


def test_a_call_without_the_registry_still_names_its_execution(apptainer_missing):
    # The legacy Execute path sends no `nest-execution-id`, but its message names the ID.
    context = _abort(_fail(apptainer_missing, "4:0"), named_id=EXECUTION_ID)
    assert context.details == operator_side_build_message(EXECUTION_ID)
    assert "nest-execution-id" not in dict(context.metadata)


def test_a_synchronous_call_still_shows_the_callers_own_build_output():
    context = _abort(_fail(UV_FAILURE, "2:0"))
    assert "error: no solution for demo==9" in context.details
    assert "uv sync failed with exit status 2" in context.details
    assert "operator-side" not in context.details
