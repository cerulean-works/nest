import re
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import grpc

ERROR_KIND_METADATA = "nest-error-kind"
"""Trailing-metadata key carrying an [`errors.InfrastructureError`] kind."""

JOB_ID_METADATA = "nest-job-id"
"""Trailing-metadata key carrying the Slurm job ID related to an error, if any."""

PENDING_REASON_METADATA = "nest-pending-reason"
"""Trailing-metadata key carrying the last Slurm pending reason of a job that never started."""

AUTHORIZATION_METADATA = "authorization"
"""Request-metadata key carrying `Bearer <Nest CLI access token>`."""

PROJECT_METADATA = "x-nest-project-id"
"""Request-metadata key naming the Project a submission runs in (`NEST_PROJECT_ID`)."""

PLATFORM_METADATA = "x-nest-platform"
"""Request-metadata key naming the HPC Platform (slug or ID) a submission asks for. The
server still decides: an ineligible Platform is refused, never replaced."""

IDEMPOTENCY_METADATA = "x-nest-idempotency-key"
"""Request-metadata key making a registry-backed submission idempotent for its owner
and Project: a repeated request with the same key never submits twice."""

EXECUTION_AUTHORITY_METADATA = "x-nest-execution-authority"
"""Request-metadata key naming the execution authority a registry-backed submission
asks for: `controller_owned` (Mode A, Controller SSH) or `user_owned` (Mode B, the
User's own HPC account). Only a request: the server decides from its own policies,
refuses an authority they do not permit, and never substitutes another."""

EXECUTION_ID_METADATA = "nest-execution-id"
"""Trailing-metadata key carrying the Nest execution ID of a registry-backed submission."""


class RemoteExecutionError(RuntimeError):
    """An exception raised by a remotely executed function."""

    def __init__(
        self,
        remote_type: str,
        remote_message: str,
        remote_traceback: str,
    ):
        """
        Stores remote exception details and formats the local exception message.

        The traceback keeps only the function's own frames: the leading frames of
        Nest's worker are left out, and a file outside the caller's project shows
        only its name, never a path of the HPC host (#327). A current worker already
        sends it so; this also applies to one that does not. The message shows the
        traceback, or its last [`errors.REMOTE_TRACEBACK_LINES`] lines after a line
        saying how many were left out; `remote_traceback` keeps it all.

        Args:
            remote_type (`str`): Fully qualified remote exception type.
            remote_message (`str`): Remote exception message.
            remote_traceback (`str`): Formatted traceback from the remote process.
        """
        self.remote_type = remote_type
        self.remote_message = remote_message
        self.remote_traceback = user_traceback(remote_traceback)

        super().__init__(
            f"{remote_type}: {remote_message}\n\nRemote traceback:\n"
            f"{_traceback_tail(self.remote_traceback)}"
        )


REMOTE_TRACEBACK_LINES = 60
"""Most lines of a remote traceback that a `RemoteExecutionError` message shows."""

# A frame's first line; inside an exception group it follows a `|` margin.
_FRAME = re.compile(r'[ \t|]*File "(?P<file>[^"\n]*)", line (?:\d+|None)(?:, in (?P<name>\S+))?')
_HOST_PATH = re.compile(r"(?:[A-Za-z]:)?[\\/]")
# Where an older worker called the function: the first frame of the exception it
# recorded (the last traceback printed). The group is the worker's bundle root.
_WORKER_ENTRY = re.compile(
    r"^(?P<root>(?:[A-Za-z]:)?[\\/].*?)(?:nest[\\/]worker\.py:main|nest[\\/]user_runner\.py:_execute)$"
)
# The worker's own copies in the job's bootstrap directory, and its cloudpickle.
_BOOTSTRAP = re.compile(
    r"[\\/]\.nest-bootstrap[\\/](?:nest_user_output\.py|cloudpickle[\\/][^\\/]+\.py)$"
    r"|[\\/](?:site|dist)-packages[\\/]cloudpickle[\\/][^\\/]+\.py$"
)
_PACKAGE_ROOT = re.compile(r"(?<=[\\/])(?:(?:site|dist)-packages|lib[\\/]python[0-9.]+)[\\/]")


def user_traceback(text: str) -> str:
    """
    A remote traceback as an older worker recorded it, without that worker's
    leading frames, and with each absolute path shortened: below an environment's
    packages or the standard library, to the path there; any other, to the file's
    name.

    Frames are left out only from the exception the worker recorded (the last
    traceback in the text), and only when its first frame is where such a worker
    called the function: an absolute path to `<bundle>/nest/worker.py` `main` or
    `<bundle>/nest/user_runner.py` `_execute`. Then that frame goes, and so do the
    frames right after it that are positively the worker's own: below the same
    `<bundle>/nest/`, its job's `.nest-bootstrap` copies, or cloudpickle in an
    environment's packages. The first other frame, and every frame after it, is
    kept. A current worker's traceback has only relative paths, so it is returned
    unchanged.
    """
    lines = text.splitlines(keepends=True)
    headers = [i for i, line in enumerate(lines) if line.startswith("Traceback (most recent call")]
    recorded = headers[-1] if headers else None
    out: list[str] = []
    first = False  # Right after the recorded exception's header.
    worker_dir: str | None = None  # `<bundle>/nest/` while leaving out its frames.
    skipping = False  # Inside a frame that is left out: its source lines go too.
    for index, line in enumerate(lines):
        frame = _FRAME.match(line)
        if frame is None:
            if skipping and line.startswith(" " * 4):
                continue
            skipping = False
            first = index == recorded or (first and not line.strip())
            if index in headers:
                worker_dir = None
            out.append(line)
            continue
        path = frame["file"]
        absolute = _HOST_PATH.match(path) is not None
        entry = _WORKER_ENTRY.match(f"{path}:{frame['name']}") if first and absolute else None
        first = False
        if entry is not None:
            worker_dir = entry["root"] + "nest" + path[len(entry["root"]) + 4]
            skipping = True
            continue
        if (
            worker_dir is not None
            and absolute
            and (
                (
                    path.startswith(worker_dir)
                    and "/" not in path[len(worker_dir) :].replace("\\", "/")
                )
                or _BOOTSTRAP.search(path)
            )
        ):
            skipping = True
            continue
        worker_dir = None
        skipping = False
        if absolute:
            roots = list(_PACKAGE_ROOT.finditer(path))
            shown = path[roots[-1].end() :] if roots else re.split(r"[\\/]", path)[-1]
            line = (
                line[: frame.start("file")] + shown.replace("\\", "/") + line[frame.end("file") :]
            )
        out.append(line)
    return "".join(out)


def _traceback_tail(text: str) -> str:
    lines = text.splitlines(keepends=True)
    if len(lines) <= REMOTE_TRACEBACK_LINES:
        return text
    omitted = len(lines) - REMOTE_TRACEBACK_LINES
    return (
        f"[... {omitted} earlier lines of the remote traceback omitted; "
        "the exception's remote_traceback has them all ...]\n"
        + "".join(lines[-REMOTE_TRACEBACK_LINES:])
    )


class ResultLoadError(RuntimeError):
    """
    The remote function returned, but its result could not be loaded (unpickled)
    in this Python (#320). Nothing failed remotely: the call succeeded, and only
    deserializing its return value here failed, most often because the value
    refers to a module that is not installed locally (such as a `torch` type).
    The original error is chained as `__cause__`.

    Attributes:
        module (`str | None`): The missing module, when the cause is a
            `ModuleNotFoundError` that names it.
    """

    def __init__(self, cause: BaseException):
        """
        Formats the message from the error unpickling raised.

        Args:
            cause (`BaseException`): The error raised while unpickling the result.
        """
        self.module = cause.name if isinstance(cause, ModuleNotFoundError) else None
        detail = f"{type(cause).__name__}: {cause}"
        if self.module:
            package = self.module.split(".", 1)[0]
            advice = (
                f"The result refers to the module {self.module!r}, which this Python "
                "cannot import: return plain Python types (str, int, float, list, "
                "dict) from the remote function, or install the trusted distribution "
                f"that provides {package!r} here (its name may differ from the module's), "
                "at the version the remote environment uses."
            )
        else:
            advice = (
                "Return plain Python types (str, int, float, list, dict) from the remote "
                "function, or install the trusted distributions its result refers to "
                "here, at the versions the remote environment uses."
            )
        super().__init__(
            "The remote call succeeded, but its result could not be loaded in this "
            f"Python ({detail}). {advice}"
        )


class PythonVersionMismatchError(ValueError):
    """
    The call's function would be unpickled by a Python of another major.minor
    version than the client that pickled it, so it was not run.

    Nest ships the function with cloudpickle, whose bytecode and pickled code
    objects only load in the same Python minor version. The client raises it
    before anything is sent when the project's `requires-python` (in
    `pyproject.toml` or `uv.lock`) excludes the client's Python. The worker
    records it, as a `RemoteExecutionError` with `remote_type`
    `nest.errors.PythonVersionMismatchError`, when the interpreter that would
    run the call has another minor version than the client recorded at
    submission. When it cannot verify the version, it records the subclass
    [`errors.PythonVersionUnverifiedError`] instead.
    """


class PythonVersionUnverifiedError(PythonVersionMismatchError):
    """
    The worker could not verify the Python version of the interpreter that would
    unpickle the call, so it was not run (fails closed). No mismatch was
    observed: calling again is safe.

    The worker records it, as a `RemoteExecutionError` with `remote_type`
    `nest.errors.PythonVersionUnverifiedError`, when the interpreter cannot be
    started, times out, fails or reports no major.minor, or when the client's
    staged version cannot be read or is malformed.
    """


class SuppliedNestRequirementsError(RuntimeError):
    """
    The call's project environment does not meet the requirements of the `nest`
    the Platform's worker supplies to it, so the call was not run.

    The environment build never installs the `nest` a project's `uv.lock` pins; the
    worker supplies its own, which imports against the packages the lock installed
    for the pinned one (#375). When the lock pins `nest` and the environment lacks
    one of the worker `nest`'s dependencies, or has a version it excludes, the
    worker records it, as a `RemoteExecutionError` with `remote_type`
    `nest.errors.SuppliedNestRequirementsError`, before unpickling. The message
    names each unmet requirement. Update the lock to the Nest the Platform runs.
    """


class InfrastructureError(RuntimeError, grpc.RpcError):
    """
    A failure of SSH, Slurm, or the RPC itself rather than of the user's function.

    The Slurm backend raises subclasses directly. The Controller reports them with
    the class's gRPC status and its `kind` in the `nest-error-kind` trailing
    metadata, and the client raises the same class again. Subclasses remain
    `grpc.RpcError` instances, so `code()` and `details()` keep working for
    callers that handle RPC errors generically.

    Attributes:
        kind (`str`): Stable machine-readable error kind.
        status (`grpc.StatusCode`): gRPC status the Controller reports.
        job_id (`int`, *optional*): Related Slurm job ID, when one is known.
        partial_output (`bytes`, *optional*): What a command whose output was
            bounded printed before it failed, was cut off or timed out. Only a
            line that ends with a newline in it arrived whole.
    """

    kind: str = "infrastructure_error"
    status: grpc.StatusCode = grpc.StatusCode.INTERNAL
    partial_output: bytes | None = None

    def __init__(self, message: str, *, job_id: int | None = None):
        """
        Stores the message and an optional related job ID.

        Args:
            message (`str`): Human-readable description.
            job_id (`int`, *optional*): Related Slurm job ID.
        """
        super().__init__(message)
        self.job_id = job_id

    def code(self) -> grpc.StatusCode:
        """Returns the gRPC status associated with this error kind."""
        return self.status

    def details(self) -> str:
        """Returns the error message, as `grpc.Call.details()` would."""
        return str(self)


class SSHError(InfrastructureError):
    """
    SSH could not reach or authenticate to the login node (`ssh` exited with 255).

    No remote command is known to have started.
    """

    kind = "ssh_error"
    status = grpc.StatusCode.UNAVAILABLE


class RemoteCommandError(InfrastructureError):
    """
    A remote command ran but exited unsuccessfully, for example a rejected `sbatch`.

    Attributes:
        returncode (`int`, *optional*): Exit status reported by SSH.
    """

    kind = "remote_command_error"

    def __init__(self, message: str, *, returncode: int | None = None, job_id: int | None = None):
        """
        Stores the message, remote exit status, and optional job ID.

        Args:
            message (`str`): Human-readable description, usually the remote stderr.
            returncode (`int`, *optional*): Exit status reported by SSH.
            job_id (`int`, *optional*): Related Slurm job ID.
        """
        super().__init__(message, job_id=job_id)
        self.returncode = returncode


class SlurmSubmissionRefusedError(RemoteCommandError):
    """
    Slurm refused the job at submission on a CPU-only Platform, for example because
    the partition's QoS denies a job above a limit (`DenyOnLimit`). Nothing was
    submitted. The message carries Slurm's own reason with every host, address,
    path, account and partition name removed (see
    [`backends.slurm.submission_refusal`]). Also a [`errors.RemoteCommandError`].
    """

    kind = "slurm_submission_refused"
    status = grpc.StatusCode.FAILED_PRECONDITION


class SlurmJobError(InfrastructureError):
    """
    A submitted Slurm job ended in a failure state such as `FAILED`, `NODE_FAIL` or
    `CANCELLED`.

    Attributes:
        slurm_state (`str | None`): The final state Slurm reported, when known.
        log_tail (`str | None`): For an environment build, the sanitized last
            lines of its log (see [`backends.slurm.build_log_excerpt`]). The
            Controller adds them to the status it returns to the caller; they are
            not part of the message, so the attempt's recorded error never holds
            them.
        exit_code (`tuple[int, int] | None`): For an environment build from a wheel
            store, the exit status and signal Slurm's accounting reports for the
            failed job, when known (see [`wheel_store.build_end`]).
    """

    kind = "slurm_job_failed"
    slurm_state: str | None = None
    log_tail: str | None = None
    exit_code: tuple[int, int] | None = None


class SubmissionUnknownError(InfrastructureError):
    """
    `sbatch` may or may not have submitted a job; Nest did not receive a job ID.

    Raised when SSH times out during submission, SSH disconnects after the remote
    command started, or `sbatch` succeeds without printing a job ID. Nest never
    resubmits automatically. Check the queue and the execution directory named
    in the message before submitting again.
    """

    kind = "submission_unknown"
    status = grpc.StatusCode.UNKNOWN


class NestTimeoutError(InfrastructureError, TimeoutError):
    """
    Base class for Nest timeouts. Also a `TimeoutError`.

    A timeout never cancels a submitted Slurm job.
    """

    kind = "timeout"
    status = grpc.StatusCode.DEADLINE_EXCEEDED


class SSHTimeoutError(NestTimeoutError):
    """An SSH command or file transfer exceeded the SSH timeout and was killed."""

    kind = "ssh_timeout"


class QueueTimeoutError(NestTimeoutError):
    """
    The job was submitted but never started running before the polling deadline.

    Attributes:
        pending_reason (`str`, *optional*): Last Slurm pending reason observed, such
            as `Priority` or `MaxGRESPerAccount`, when Slurm reported one.
    """

    kind = "queue_timeout"

    def __init__(
        self, message: str, *, job_id: int | None = None, pending_reason: str | None = None
    ):
        """
        Stores the message, optional job ID, and last pending reason.

        Args:
            message (`str`): Human-readable description.
            job_id (`int`, *optional*): Related Slurm job ID.
            pending_reason (`str`, *optional*): Last Slurm pending reason observed.
        """
        super().__init__(message, job_id=job_id)
        self.pending_reason = pending_reason


class JobBlockedError(QueueTimeoutError):
    """
    The job stayed pending for a reason that it cannot outwait, so Nest stopped waiting.

    Raised before the polling deadline when Slurm keeps reporting a pending reason
    that needs a change to the request or to the cluster's configuration, such as
    `PartitionConfig`, `InvalidQOS`, or a held job. The message names the reason,
    the job's partition, QoS, and account, and a suggested fix. The job is left
    queued unless the Controller is configured to cancel it. Also a
    [`errors.QueueTimeoutError`].
    """

    kind = "job_blocked"
    status = grpc.StatusCode.FAILED_PRECONDITION


class ExecutionTimeoutError(NestTimeoutError):
    """
    The job started but did not finish before the polling deadline, or Slurm ended
    it with the `TIMEOUT` state after it exceeded its time limit.
    """

    kind = "execution_timeout"


class RpcTimeoutError(NestTimeoutError):
    """The client's `Execute` RPC deadline expired before the Controller replied."""

    kind = "rpc_timeout"


class ResultTooLargeError(InfrastructureError):
    """
    The job completed, but its result is larger than the Controller may return
    (`NEST_GRPC_MAX_MESSAGE_BYTES`), so it was not downloaded. The result stays in
    the job's execution directory on the cluster.
    """

    kind = "result_too_large"
    status = grpc.StatusCode.RESOURCE_EXHAUSTED


class DatabaseUnavailableError(InfrastructureError):
    """
    The Controller's PostgreSQL database could not record the request.

    Raised before any SSH or Slurm side effect, so nothing was submitted and the
    request can be retried once the database is reachable again.
    """

    kind = "database_unavailable"
    status = grpc.StatusCode.UNAVAILABLE


class WorkerProtocolError(InfrastructureError):
    """
    The deployed worker script cannot run this call: it predates the outcome record
    (worker protocol 1) and this Controller refuses legacy workers
    (`NEST_LEGACY_WORKERS=refuse`, the default), or the call is distributed
    (`nodes=`) and the script predates distributed ranks (protocol 3). Raised before
    anything is staged or submitted: update the Platform's Nest checkout, or have
    the operator allow legacy workers during a rollout.
    """

    kind = "worker_protocol_unsupported"
    status = grpc.StatusCode.FAILED_PRECONDITION


class GpuRuntimeMismatchError(InfrastructureError):
    """
    A call admitted with an explicit GPU type would run on a worker runtime image
    (SIF) other than the one the operator's GPU type inventory verified for its
    partition and CPU architecture, or the image could not be read to tell. Raised
    before the environment build or anything is staged; Nest never runs an image
    verified for another architecture. Deploy the verified image or have the operator
    re-verify the inventory.
    """

    kind = "gpu_type_incompatible_runtime"
    status = grpc.StatusCode.FAILED_PRECONDITION


class WorkerBundleError(InfrastructureError):
    """
    The Controller cannot deliver its worker bundle to the Platform: a staged copy
    with the bundle's ID does not match its checksums, or the uploaded copy did not
    verify on the cluster. Raised before anything is submitted; the message says how
    to fix it.
    """

    kind = "worker_bundle_unavailable"
    status = grpc.StatusCode.FAILED_PRECONDITION


class SharedArtifactsRetryError(InfrastructureError):
    """
    A retry under the same idempotency key would run on a legacy worker (protocol
    1) in the execution directory an earlier attempt already used, where it could
    overwrite that attempt's result while it is still being read. Raised before
    anything is staged or submitted: retry with a new idempotency key, or once the
    Platform's worker declares protocol 2 (its attempts each get their own
    directory).
    """

    kind = "retry_needs_isolated_worker"
    status = grpc.StatusCode.FAILED_PRECONDITION


class SessionUnavailableError(InfrastructureError):
    """
    The Slurm operation needs a user-owned SSH session that is not available now.

    Raised before any remote command runs, for example when the user's session has
    ended or a headless run cannot answer the HPC password/MFA prompts. Nest never
    falls back to Controller-owned SSH: reconnect from an interactive terminal.

    Attributes:
        interactive_required (`bool`): Reconnecting needs a person at a terminal.
        operation (`str`, *optional*): The operation refused, such as `status`.
    """

    kind = "session_unavailable"
    status = grpc.StatusCode.FAILED_PRECONDITION

    def __init__(
        self,
        message: str,
        *,
        job_id: int | None = None,
        interactive_required: bool = False,
        operation: str | None = None,
    ):
        super().__init__(message, job_id=job_id)
        self.interactive_required = interactive_required
        self.operation = operation


class AuthenticationRequiredError(PermissionError):
    """
    The Controller requires a Nest session and the call presented none it accepts.

    Sign in with `nest login`. The SDK sends the session to the hosted Controller,
    or to another Controller when `NEST_AUTH_URL` names its sign-in origin.
    """


class RemoteAccessDeniedError(PermissionError):
    """
    The Controller's Project policy or its Provider refused the call. Nothing was run.

    A Project or job the caller is not a member of is reported as not found, so this
    does not reveal whether it exists.
    """


class ControllerRefusalError(grpc.RpcError, RuntimeError):
    """
    The Controller refused or failed a call with a gRPC status that has no more
    specific Nest error, such as `FAILED_PRECONDITION` for a limit.

    Args:
        status (`str`): The gRPC status name, such as `FAILED_PRECONDITION`.
        details (`str`): The Controller's message, without the trailing `[reason]`.
        reason (`str | None`): The stable reason the message ends with, such as
            `limit_walltime`.
    """

    def __init__(
        self,
        status: str,
        details: str,
        reason: str | None = None,
        original: grpc.RpcError | None = None,
    ) -> None:
        self.status = status
        self.message = details
        self.reason = reason
        self.original = original
        suffix = f" [{reason}]" if reason else ""
        super().__init__(f"{details or status}{suffix}")

    # Still a `grpc.RpcError`, so callers that read the status keep working.
    def code(self) -> grpc.StatusCode:
        """The gRPC status."""
        return grpc.StatusCode[self.status]

    def details(self) -> str:
        """The Controller's message as sent, with its trailing `[reason]`."""
        suffix = f" [{self.reason}]" if self.reason else ""
        return f"{self.message}{suffix}"

    def trailing_metadata(self) -> Any:
        """The original call's trailing metadata."""
        return getattr(self.original, "trailing_metadata", lambda: ())()


REQUEST_FEATURES = {
    "distributed": (
        "nodes=",
        "a Nest Controller from v0.1.0a5 or later, whose Platform runs worker protocol 3",
    ),
    "walltime": ("time=", "a Nest Controller from v0.1.0a5 or later"),
    "memory": ("memory=", "a Nest Controller from v0.1.0a5 or later"),
    "job_name": ("job_name=", "a Nest Controller from v0.1.0a5 or later"),
    "partition": (
        "partition=",
        "a Nest Controller with per-call partition support and the Execution Registry",
    ),
    "source": (
        "source=",
        "a Nest Controller from v0.1.0a5 or later, whose Platform runs worker protocol 4",
    ),
    "slurm": (
        "slurm=",
        "a Nest Controller with structured Slurm options and the Execution Registry",
    ),
    "slurm_profile": (
        "slurm={'profile': ...}",
        "a Nest Controller with Platform Slurm profiles and the Execution Registry",
    ),
    "execution_search": (
        "run search filters",
        "a Nest Controller with run search",
    ),
}
"""
Each request feature an older Controller would silently drop, as `GetCapabilities`
names it: the SDK argument that uses it, and what it needs. The SDK sends such an
argument only to a Controller that lists the feature; the Controller lists every
name here. A new optional request field adds its own name.
"""

RESERVED_FEATURES = {
    "partition_auto": (
        "partition='auto'",
        (
            "a Nest Controller that places calls on a partition itself (E09), with the "
            "Execution Registry and a GPU type inventory"
        ),
    ),
    "gpu_type/v1": (
        "gpu_type=",
        "a Nest Controller with the Execution Registry and a GPU type inventory",
    ),
}
"""
Request features the SDK knows that a Controller lists only when it can honor them,
unlike [`errors.REQUEST_FEATURES`]: `partition_auto` is `partition="auto"` (from
`@nest.remote`, `NEST_PARTITION` or `nest partitions use auto`), which a Controller
lists only when it can place calls against a verified inventory, and `gpu_type/v1` (`gpu_types.PROTOCOL_CAPABILITY`) is an explicit GPU type
(from `@nest.remote`, `NEST_GPU_TYPE` or `nest gpu-types use`), which a Controller lists
only when its Platform has a GPU type inventory. The SDK refuses such a call before
anything is sent to a Controller that does not list it; an older Controller would
treat `auto` as a partition name and refuse it, and would ignore a GPU type and run
the call on any GPU, so neither is ever sent to it.
"""


class UnsupportedFeatureError(RuntimeError):
    """
    The Controller does not honor a request feature the call uses, such as `time=`
    or `nodes=`: it does not list it in `GetCapabilities`, or predates that RPC.
    Nothing was submitted (nothing was listed, for [`execution.list_executions`]
    with a run search filter). The SDK never sends the call without the argument,
    which an older Controller would drop silently (a five-minute job, or one
    process).

    Attributes:
        features (`tuple[str, ...]`): The missing features, such as `walltime`.
    """

    def __init__(self, message: str, features: tuple[str, ...]):
        super().__init__(message)
        self.features = features


class DistributedUnsupportedError(UnsupportedFeatureError):
    """
    An [`errors.UnsupportedFeatureError`] for a distributed call (`nodes=`), which
    needs a Controller from Nest v0.1.0a5 or later and a worker at protocol 3.
    """


def unsupported_features(
    address: str, features: tuple[str, ...], reason: str, *, listed: bool = False
) -> UnsupportedFeatureError:
    """
    The error for a Controller at `address` that does not honor `features`
    (names in [`errors.REQUEST_FEATURES`]), for `reason`. A listing (such as
    [`execution.list_executions`]) passes `listed=True`: its error then says nothing
    was listed, as nothing is ever submitted by one.
    """
    known = {**REQUEST_FEATURES, **RESERVED_FEATURES}
    arguments = " and ".join(known[f][0] for f in features)
    needs = "; ".join(f"{known[f][0]} needs {known[f][1]}" for f in features)
    error = DistributedUnsupportedError if "distributed" in features else UnsupportedFeatureError
    # Source is sent by default, so "without" it means saying so explicitly.
    without = " and ".join(
        "source (@nest.remote(source=False))" if f == "source" else known[f][0] for f in features
    )
    message = (
        f"Nest Controller at {address} does not support {arguments}: {reason}. {needs}. "
        f"{'Nothing was listed' if listed else 'Nothing was submitted'}; ask the "
        f"Controller's operator to upgrade it, or {'list' if listed else 'run'} "
        f"without {without}."
    )
    if "source" in features:
        message += (
            " Source is sent by default from a project with a pyproject.toml; with a "
            "Controller from before v0.1.0a5 (a mixed deployment), pass "
            "@nest.remote(source=False) until it is upgraded."
        )
    return error(message, features)


class ProjectSelectionError(RuntimeError):
    """
    `NEST_PROJECT_ID` is unset and the SDK could not choose a Project. Nothing was run.

    Attributes:
        reason (`str`): `none_eligible` (no Project of yours may run on this
            Controller), `ambiguous` (several may, and there is no terminal to ask
            which), or `unsupported` (the Controller cannot list Projects; only
            `nest projects` reports it, while the SDK then sends no Project as
            before).
        project_ids (`tuple[str, ...]`): The eligible Projects, for `ambiguous`.
    """

    def __init__(self, message: str, reason: str, project_ids: tuple[str, ...] = ()):
        super().__init__(message)
        self.reason = reason
        self.project_ids = project_ids


class ExecutionStateError(RuntimeError):
    """
    A detached execution has no result to return in its current state (C03/C04).

    Raised by [`execution.Execution.result`] and its subclasses below. Never a
    claim about the job beyond what the Controller recorded.

    Attributes:
        execution_id (`str`): The Nest execution ID.
        state (`str`): Its state when asked, such as `FAILED`.
        error_kind (`str | None`): The recorded error kind, if any.
        slurm_job_id (`int | None`): Its Slurm job ID on its Platform, if any.
    """

    def __init__(
        self,
        message: str,
        *,
        execution_id: str,
        state: str,
        error_kind: str | None = None,
        slurm_job_id: int | None = None,
    ):
        super().__init__(message)
        self.execution_id = execution_id
        self.state = state
        self.error_kind = error_kind
        self.slurm_job_id = slurm_job_id


class ExecutionFailedError(ExecutionStateError):
    """The execution failed outside the function (Slurm, SSH, staging, an interruption)."""


class ExecutionCancelledError(ExecutionStateError):
    """The execution was cancelled; it returned no result."""


class ExecutionOutcomeUnknownError(ExecutionStateError):
    """
    Whether the execution was submitted is unknown (`UNKNOWN`). It is never
    resubmitted automatically; an operator reconciles it from Slurm evidence.
    """


class SubmissionNotAcknowledgedError(ConnectionError):
    """
    A detached submission got no reply after every automatic resend: the
    Controller may or may not have accepted it.

    Recover it with [`errors.SubmissionNotAcknowledgedError.recover`], which
    resends the identical request under the same key: the Controller answers the
    execution it accepted, continues one it registered but never admitted, or
    accepts it now if it never arrived. Never submit again under a new key: that
    could run the call twice.

    Attributes:
        idempotency_key (`str`): The key the submission was sent with.
        project_id (`str | None`): The Project it was sent to.

    When a failed send carried the execution ID, the error also has it as
    `execution_id`.
    """

    def __init__(
        self,
        message: str,
        *,
        idempotency_key: str,
        project_id: str | None,
        recover: Callable[[], Any],
    ):
        super().__init__(message)
        self.idempotency_key = idempotency_key
        self.project_id = project_id
        self._recover = recover

    def recover(self) -> Any:
        """
        Resends the identical request under the same key and returns the
        `nest.Execution` the Controller answers with: the one it already accepted,
        or this request, admitted now. Never starts a second execution.

        Raises:
            [`errors.SubmissionNotAcknowledgedError`]: If the Controller still does
                not reply; call `recover()` on that new error later.
        """
        return self._recover()


class FileSetError(RuntimeError):
    """
    A Controller refused or failed a call on a file set. The class under this
    one that the error comes as says what the Controller answered.

    The text is the message of the Controller as it was sent. The SDK adds no
    address, no status and no kind to it. One sentence is added by
    `nest.send_files`: an error it raises after the Controller made its file
    set, or after the ID of one was given, names that set in its last sentence.

    Attributes:
        file_set_id (`str`): On an error of `nest.send_files` after the
            Controller made its file set, or after the ID of one was given:
            the ID of that set.
        reason (`str | None`): The kind the Controller answered, such as
            `not_found`, or `None` when it answered none.
        status (`str | None`): The name of the status the Controller answered,
            or `None` for an error the SDK makes on the machine of the user.
    """

    def __init__(self, message: str, reason: str | None = None, status: str | None = None):
        super().__init__(message)
        self.reason = reason
        self.status = status


class FileSetNotFoundError(FileSetError):
    """
    There is no file set with that ID for the caller. One who is not a member
    of the Project of the file set gets the same answer.
    """


class FileSetStateError(FileSetError):
    """
    The state of the file set refuses what was asked: a page, an upload link,
    a question about its files or a seal in a state that takes none, a page
    that was not accepted, or a deletion asked again on a set that is deleted.
    The message names the state and what it refuses.

    The kind is `state`.
    """


class FileSetLimitError(FileSetError):
    """
    A limit of the Project refuses the call. Nothing was changed.

    Attributes:
        reason (`str`): `limit` when a page or a new file set takes the Project
            over its bytes; `sets` when a new file set takes it over its count
            of file sets in `uploading`.
    """


class FileSetHashError(FileSetError):
    """
    The hash the sender expects is not the hash of the pages the Controller
    accepted. The file set is not sealed and stays open.

    The kind is `manifest_hash`. The sender asks for the deletion of the set
    and makes a new one.
    """


class FileSetFilesError(FileSetError):
    """
    The files in the file store are not those of the pages of the file set, or
    the pages break a rule that holds over all of them. The kind names the
    fault: `missing`, `size`, `page`, `place`, `unknown` or `manifest`.

    `manifest` comes at a seal: the message says which kind of rule the pages
    break, and names no page and no path. No file is counted and no place is
    given for it, and it always says to start again.

    Attributes:
        count (`int`): How many files or objects it concerns.
        places (`tuple[int, ...]`): The first of them by their place, at most
            five. An empty tuple when the Controller named none.
        start_again (`bool`): Whether sending again cannot help: the file set
            is to be deleted and a new one started.
    """

    def __init__(
        self,
        message: str,
        reason: str | None = None,
        status: str | None = None,
        *,
        count: int = 0,
        places: Iterable[int] = (),
        start_again: bool = False,
    ):
        super().__init__(message, reason, status)
        self.count = count
        self.places = tuple(places)
        self.start_again = start_again


class FileSetBusyError(FileSetError):
    """
    Another seal is being checked in the Controller. Nothing was changed;
    ask again later.

    The kind is `busy`. The error also ends a send of a folder
    (`nest.send_files`) or a download of a file set
    (`nest.download_files`) when the file store refused the link of a file
    three times: its message then names the file and its place in the file
    set, and no kind is given. It ends the send as well when three rounds in
    a row over a page stored no file, or gave no byte of one, and counted no
    refusal: the message then names the page, and no kind is given either.

    Attributes:
        file_set_id (`str | None`): The ID of the file set on an error of a
            send or of a download; `None` on an error the Controller answered.
    """

    file_set_id: str | None = None


class FileSetUnavailableError(FileSetError):
    """
    The file store of the Controller cannot be used now. Nothing was changed.

    The kind says why. `file_store`: the store cannot be reached or refuses;
    ask again later. `file_store_off`: the store is off for this Controller;
    the message says to ask the operator to turn it on.
    """


class FileSetUnknownError(FileSetError):
    """
    A call that changes a file set ended, and the SDK cannot say whether the
    Controller made the change: the answer was lost, the call came to no end,
    or a refusal came that does not say whether anything ran.

    The other classes under [`errors.FileSetError`] carry the message of the
    Controller. This one carries a text written by the SDK, as the answer that
    would say what happened did not arrive. The text names the change and a read
    to look with first, and says that the answer of that read is no proof of what
    the call did. Nothing of the call that ended is kept with the error, so
    nothing from the wire reaches the one who catches it: `reason` is `None`, and
    that call is not the cause of this error.

    No text asks for the same call again. A file set made twice is two file sets.
    """


class InvalidManifestError(ValueError):
    """
    A folder on the machine of the user cannot be made into a manifest: a file or
    a folder that cannot be read, a symbolic link inside the folder, a file that
    is not a regular file, a file over the limit of a file set, a path the
    manifest does not take, or a file that changed while it was hashed.

    The message names the file or the folder by its path in the folder that was
    given. No call was made to the Controller when this error is raised.
    """


class FileChangedError(ValueError):
    """
    A file of the folder changed while the folder was hashed or sent, the
    folder is no longer the one the file set was made from, when a send takes
    the set up again, or the file set holds a page that is not one of the
    folder, as one that another sender put into it after the answer to a page
    was lost.

    The message names the file or the page that changed. Nothing was sealed:
    send the folder as a new file set. A send that takes a file set up again
    is for a folder that did not change.
    """


class FileTransferError(OSError):
    """
    A file could not be sent to the file store through its link or read from
    it: the store answered another status than the one that takes the file or
    gives it, it could not be reached, its answer could not be read, the file
    could not be read on this machine, no request can be made for the link, or
    the link is not the link of a file of the folder as it was walked or of
    the page as the store has it. A file that is
    read may also come shorter than its size, longer, or with another SHA-256.
    Nothing was changed in the file set by the error.

    The message names the file and its place in the file set, and says what
    the store answered: its HTTP status, that it could not be reached, or that
    its answer could not be read; or that the link is not one of the folder.
    It never holds a link, a header sent with it, or what the store wrote in
    its answer.

    Where a try of a file may be mended by the next, as when the store could
    not be reached or answered 429, 500, 502, 503 or 504, the file is tried
    three times in all before this error ends a send or a download; its
    message then says in a sentence how many tries were made.

    Attributes:
        path (`str | None`): The path of the file as the caller gave it, or
            `None` when the error is about the list of the files of a
            download, which names no one file.
        place (`int | None`): The place of the file in the file set, or
            `None` when the error names no one file.
        status (`int | None`): The HTTP status the store answered, or `None`
            when the store answered none.
        again (`bool`): Whether another call may mend this error: a transient
            store/transfer failure or a full local disk, not a permanent refusal.
        file_set_id (`str`): On an error of `nest.send_files` after the
            Controller made its file set, or after the ID of one was given:
            the ID of that set.
    """

    file_set_id: str | None

    def __init__(
        self,
        message: str,
        path: str | None,
        place: int | None,
        status: int | None = None,
        *,
        again: bool = False,
    ):
        super().__init__(message)
        self.path = path
        self.place = place
        self.status = status
        self.again = again

    def __reduce__(self):
        """A copy of the error through `pickle` keeps its text and its
        attributes, as one that comes back from a worker process does. The
        arguments of the error name the file, the place and the status: an
        `OSError` is made again from its arguments alone."""
        return (type(self), (self.args[0], self.path, self.place, self.status), vars(self))


CONNECTION_DOCS = "https://docs.cerulean.works/nest/main/guide/remote-errors#connection-failures"
"""Where a connection failure's message points for the full checklist."""


_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:bearer|basic)\s+[^\s,;\"'}]+"),
    re.compile(r"(?i)\b(?:authorization|cookie|x-nest-[a-z-]+)\s*[:=]\s*[^\s,;\"'}]+"),
    re.compile(r"\beyJ[\w-]*\.[\w-]*\.[\w-]*"),
    re.compile(r"\bnest_[a-z]+_[A-Za-z0-9_-]{8,}"),
)

_CAUSE_LIMIT = 240


def _one_line_cause(details: str | None) -> str:
    """
    gRPC's `details()` as one short line for a message: whitespace collapsed,
    anything shaped like a credential or header value redacted, and cut to
    `_CAUSE_LIMIT` characters. The full error stays available as `__cause__`.
    """
    text = " ".join((details or "").split())
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    if len(text) > _CAUSE_LIMIT:
        text = text[: _CAUSE_LIMIT - 3].rstrip() + "..."
    return text or "no details"


def _connection_phase(details: str | None) -> tuple[str | None, bool]:
    """
    What gRPC's transport details tell about where a connection failed: a short
    description (or `None` when they say nothing reliable), and whether gRPC
    reports that no connection was established, so the call was never sent.

    Only gRPC's own pre-connection marker (`failed to connect to all addresses`)
    counts as evidence that nothing was sent. The same TLS, reset or timeout
    words also end calls on an open connection (such as a `keepalive watchdog
    timeout` during a long call), so without the marker the call may have been
    sent and the description stays neutral.
    """
    text = (details or "").lower()
    never_connected = "failed to connect to all addresses" in text
    tls = any(word in text for word in ("ssl", "tls", "handshake", "certificate", "x509", "alpn"))
    closed = any(
        word in text
        for word in ("socket closed", "connection reset", "end of tcp stream", "broken pipe")
    )
    timed_out = any(word in text for word in ("timed out", "timeout"))
    not_opened = any(
        word in text for word in ("connection refused", "dns", "resolve", "no route", "unreachable")
    )
    if never_connected:
        if tls:
            return "the TLS handshake failed", True
        if closed:
            return (
                "the server accepted the connection, then closed it before the call was sent",
                True,
            )
        if not_opened or timed_out:
            return "no connection could be opened", True
        return "no connection could be established", True
    if tls:
        return "a TLS error ended the connection", False
    if closed:
        return "the connection was closed", False
    if timed_out:
        return "the connection timed out", False
    if not_opened:
        return "the connection was lost", False
    return None, False


@dataclass(frozen=True)
class FailedRpc:
    """
    The RPC a `grpc.RpcError` came from, when it is not a blocking call's own
    `Execute`: its deadline and what a user can conclude from its failure.

    Attributes:
        name (`str`): What the call was, used in messages.
        timeout (`float`): The deadline sent with it, in seconds.
        submits (`bool`): Whether it can submit a Slurm job.
    """

    name: str
    timeout: float
    submits: bool = False


_FAILED_RPC_ATTRIBUTE = "nest_failed_rpc"


@contextmanager
def rpc_context(name: str, timeout: float, *, submits: bool = False) -> Generator[None]:
    """
    Records on a `grpc.RpcError` raised inside the block which RPC failed and the
    deadline that applied to it, so its message does not report another call's.
    The innermost block wins.
    """
    try:
        yield
    except grpc.RpcError as exc:
        if failed_rpc(exc) is None:
            setattr(exc, _FAILED_RPC_ATTRIBUTE, FailedRpc(name, timeout, submits))
        raise


def failed_rpc(exc: BaseException) -> FailedRpc | None:
    """The [`errors.FailedRpc`] that [`errors.rpc_context`] recorded on `exc`, if any."""
    found = getattr(exc, _FAILED_RPC_ATTRIBUTE, None)
    return found if isinstance(found, FailedRpc) else None


_UNCONFIRMED_ATTRIBUTE = "nest_submission_unconfirmed"


def mark_unconfirmed(error: BaseException) -> None:
    """Records that a sent call ended without saying whether the Controller got it."""
    setattr(error, _UNCONFIRMED_ATTRIBUTE, True)


def is_unconfirmed(error: BaseException | None) -> bool:
    """Whether [`errors.mark_unconfirmed`] marked `error`."""
    return getattr(error, _UNCONFIRMED_ATTRIBUTE, False)


def check_executions_hint(project_id: str | None = None) -> str:
    """How to find a submission whose execution ID never arrived."""
    where = f" (Project {project_id})" if project_id else ""
    return (
        f"Check `nest execution list`{where} before calling again. It shows the newest "
        "executions only, so a call missing there may still have arrived."
    )


def never_sent(details: str | None) -> bool:
    """Whether gRPC's details show no connection was established, so nothing was sent."""
    return _connection_phase(details)[1]


def connection_error(
    address: str,
    details: str | None,
    *,
    hosted_profile: bool,
    tls: bool,
    submits: bool = True,
    execution_id: str | None = None,
    execution_url: str | None = None,
    project_id: str | None = None,
) -> ConnectionError:
    """
    The `ConnectionError` for a Controller call that ended `UNAVAILABLE` without a
    Nest error kind, worded for the kind of connection.

    - The hosted path (the hosted profile, or a hosted deployment's public
      gateway reached over TLS) names the endpoint and the gateway checks, never
      VPN or Tailnet advice. A gateway named without TLS says to turn TLS on,
      since it serves only verified TLS.
    - A Tailnet, private or self-hosted address keeps the network hint, and names
      `NEST_CONTROLLER_ADDRESS`, where any address other than the default comes from.
    - The default local Controller says to start it.

    The first line is the whole story in one line, ending with gRPC's details
    (redacted, see [`errors._one_line_cause`]); raise it `from` the gRPC error so
    the original stays available as `__cause__`. No token, header or payload is
    ever included. The type stays a plain `ConnectionError`.

    Args:
        address (`str`): The Controller address the call used.
        details (`str`, *optional*): The gRPC error's `details()`.
        hosted_profile (`bool`): Whether the call used `NEST_PROFILE=hosted`.
        tls (`bool`): Whether the channel used TLS.
        submits (`bool`): Whether the RPC can submit a Slurm job. A read-only call
            (listing Projects, a status query) says it is safe to try again
            instead of warning about a job that may still be running.
        execution_id (`str`, *optional*): The execution ID the Controller sent
            for this call before the connection failed.
        execution_url (`str`, *optional*): That execution's Console page.
        project_id (`str`, *optional*): The Project the call was sent in.
    """
    from .config import DEFAULT_CONTROLLER_ADDRESS, _same_address, hosted_deployment

    cause = _one_line_cause(details)
    phase, never_sent_ = _connection_phase(details)
    deployment = hosted_deployment(address=address)
    gateway = deployment is not None and any(
        _same_address(address, known) for known in deployment.tls_addresses
    )
    custom = not hosted_profile and not _same_address(address, DEFAULT_CONTROLLER_ADDRESS)
    how = f": {phase}" if phase else ""

    if execution_id is not None:
        page = f" ({execution_url})" if execution_url else ""
        job = (
            f"The Controller had accepted this call as execution {execution_id}{page}. Its "
            "Slurm job may still be running: a lost connection does not cancel it, and Nest "
            f"never resends a call. Check `nest execution status {execution_id}` before "
            "calling again."
        )
    elif never_sent_:
        job = (
            "gRPC reports no connection was established, so this call did not reach the Controller."
        )
    elif not submits:
        job = "This call submits nothing, so it is safe to try again."
    else:
        job = (
            "No execution ID was received, so the Controller may or may not have received "
            "this call. If it did, it may have submitted a Slurm job that is still running: a "
            "lost connection does not cancel it, and Nest never resends a call. "
            f"{check_executions_hint(project_id)}"
        )

    if gateway and not tls and not hosted_profile:
        # A hosted gateway named without TLS: never claim verified TLS for it.
        assert deployment is not None
        network = (
            f"  - NEST_CONTROLLER_TLS=true: {address} is the {deployment.name} deployment's "
            "public gateway, which serves only verified TLS."
        )
    elif deployment is not None:
        network = (
            f"  - Your machine is on the {deployment.name} deployment's Tailnet: "
            f"{address} is its private name."
        )
    else:
        network = "  - Your network can reach it, for example through a VPN or Tailnet."

    if hosted_profile or (gateway and tls):
        name = f"Cerulean-hosted Nest ({deployment.name})" if deployment else "Cerulean-hosted Nest"
        lines = [
            f"Cannot connect to {name} at {address} over verified TLS{how} (UNAVAILABLE: {cause}).",
            job,
            "Check:",
            "  - `nest auth status --check`: whether Nest itself is up and accepts your session.",
            (
                f"  - `uv run python scripts/verify-public-grpc.py {address}` (from a Nest "
                "checkout): TLS and the gateway, without sending a session."
            ),
            (
                "  - That your network allows outgoing HTTPS (port 443). If it does and the "
                "checks above pass, the gateway may be refusing connections for a while: try "
                "again later, or tell your operator."
            ),
            "Nest never falls back to an unencrypted connection.",
        ]
        if custom:
            lines.append("This address comes from NEST_CONTROLLER_ADDRESS.")
        else:
            lines.append(
                "To use another Controller, set NEST_CONTROLLER_ADDRESS (and NEST_CONTROLLER_TLS)."
            )
    elif custom:
        lines = [
            (
                f"Cannot connect to the Nest Controller at {address} (NEST_CONTROLLER_ADDRESS)"
                f"{how} (UNAVAILABLE: {cause})."
            ),
            job,
            "Check:",
            "  - NEST_CONTROLLER_ADDRESS names the Controller you mean.",
            network,
        ]
        if not gateway:  # the gateway's own line already names the TLS setting
            lines.append("  - NEST_CONTROLLER_TLS matches the Controller's TLS setting.")
        lines.append("  - The Controller is running.")
    else:
        lines = [
            f"Cannot connect to the local Nest Controller at {address}{how} (UNAVAILABLE: {cause}).",
            job,
            "Check:",
            (
                "  - The Controller is running here, or unset NEST_PROFILE (or set it to "
                "hosted) for Cerulean-hosted Nest, or set NEST_CONTROLLER_ADDRESS to name "
                "another Controller."
            ),
            "  - NEST_CONTROLLER_TLS matches the Controller's TLS setting.",
        ]
    lines.append(f"See {CONNECTION_DOCS}")
    return ConnectionError("\n".join(lines))


INFRASTRUCTURE_ERRORS: dict[str, type[InfrastructureError]] = {
    cls.kind: cls
    for cls in (
        InfrastructureError,
        SSHError,
        RemoteCommandError,
        SlurmSubmissionRefusedError,
        SlurmJobError,
        NestTimeoutError,
        SSHTimeoutError,
        SubmissionUnknownError,
        WorkerProtocolError,
        GpuRuntimeMismatchError,
        WorkerBundleError,
        SharedArtifactsRetryError,
        QueueTimeoutError,
        JobBlockedError,
        ExecutionTimeoutError,
        RpcTimeoutError,
        DatabaseUnavailableError,
        ResultTooLargeError,
        SessionUnavailableError,
    )
}
"""Maps each `kind` to its exception class."""
