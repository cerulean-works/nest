from collections.abc import Callable
from typing import Any, ClassVar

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

        Args:
            remote_type (`str`): Fully qualified remote exception type.
            remote_message (`str`): Remote exception message.
            remote_traceback (`str`): Formatted traceback from the remote process.
        """
        self.remote_type = remote_type
        self.remote_message = remote_message
        self.remote_traceback = remote_traceback

        super().__init__(
            f"{remote_type}: {remote_message}\n\nRemote traceback:\n{remote_traceback}"
        )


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
    """

    kind: ClassVar[str] = "infrastructure_error"
    status: ClassVar[grpc.StatusCode] = grpc.StatusCode.INTERNAL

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


class SlurmJobError(InfrastructureError):
    """
    A submitted Slurm job ended in a failure state such as `FAILED`, `NODE_FAIL` or
    `CANCELLED`.

    Attributes:
        slurm_state (`str | None`): The final state Slurm reported, when known.
    """

    kind = "slurm_job_failed"
    slurm_state: str | None = None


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


REQUEST_FEATURES = {
    "distributed": (
        "nodes=",
        "a Nest Controller from v0.1.0a5 or later, whose Platform runs worker protocol 3",
    ),
    "walltime": ("time=", "a Nest Controller from v0.1.0a5 or later"),
    "source": (
        "source=",
        "a Nest Controller from v0.1.0a5 or later, whose Platform runs worker protocol 4",
    ),
}
"""
Each request feature an older Controller would silently drop, as `GetCapabilities`
names it: the SDK argument that uses it, and what it needs. The SDK sends such an
argument only to a Controller that lists the feature; the Controller lists every
name here. A new optional request field adds its own name.
"""


class UnsupportedFeatureError(RuntimeError):
    """
    The Controller does not honor a request feature the call uses, such as `time=`
    or `nodes=`: it does not list it in `GetCapabilities`, or predates that RPC.
    Nothing was submitted. The SDK never sends the call without the argument, which
    an older Controller would drop silently (a five-minute job, or one process).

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
    address: str, features: tuple[str, ...], reason: str
) -> UnsupportedFeatureError:
    """
    The error for a Controller at `address` that does not honor `features`
    (names in [`errors.REQUEST_FEATURES`]), for `reason`.
    """
    arguments = " and ".join(REQUEST_FEATURES[f][0] for f in features)
    needs = "; ".join(f"{REQUEST_FEATURES[f][0]} needs {REQUEST_FEATURES[f][1]}" for f in features)
    error = DistributedUnsupportedError if "distributed" in features else UnsupportedFeatureError
    # Source is sent by default, so "without" it means saying so explicitly.
    without = " and ".join(
        "source (@nest.remote(source=False))" if f == "source" else REQUEST_FEATURES[f][0]
        for f in features
    )
    message = (
        f"Nest Controller at {address} does not support {arguments}: {reason}. {needs}. "
        f"Nothing was submitted; ask the Controller's operator to upgrade it, or run "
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


INFRASTRUCTURE_ERRORS: dict[str, type[InfrastructureError]] = {
    cls.kind: cls
    for cls in (
        InfrastructureError,
        SSHError,
        RemoteCommandError,
        SlurmJobError,
        NestTimeoutError,
        SSHTimeoutError,
        SubmissionUnknownError,
        WorkerProtocolError,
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
