import contextlib
import json
import os
import re
import signal
import threading
import time
from collections.abc import Callable
from concurrent import futures
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import Any, NoReturn
from uuid import UUID

import cloudpickle
import grpc
import psycopg

from . import __version__ as nest_version
from . import config_file
from . import function_name as nest_function
from . import python_version as nest_python
from ._logging import (
    configure_logging,
    current_request_id,
    get_logger,
    register_secret,
    request_context,
    strip_sgr,
)
from .accounting import AccountingCollector
from .admission import (
    REMOTE_APPLICATION_ERROR,
    AdmissionRefusedError,
    BuildSlot,
    DuplicateSubmissionError,
    RecoverySweeper,
    RegistryAdmission,
    SubmissionFencedError,
    SubmissionRequest,
    checked_batch_script,
    completion,
    digest,
    missing_outcome,
    no_gpu_refusal,
)
from .archive import (
    ArchiveError,
    ArchiveReader,
    ArchiveStore,
    LocalArchiveStore,
    RunArchiver,
    RunSweeper,
    S3ArchiveStore,
)
from .audit import AuditLog, audit_interface
from .auth.web import start_auth_service
from .auth.workload import WorkloadExchange
from .authz import Action, AuthorityRefusedError, FileSetService, Principal, session_allows
from .authz.admin import ProviderPolicy
from .authz.execution import (
    AllowedProjects,
    DatabaseProviderApprovals,
    ExecutionAccess,
    ProjectRequiredError,
    ServicePrincipalCall,
    UnauthenticatedError,
)
from .authz.service import AccessDeniedError, ProviderAuthority
from .authz.workload import (
    HPC_AUTHORITY_REASON,
    SERVICE_EXECUTION_RPCS,
    ServiceCaller,
    ServiceDeniedError,
)
from .backends.slurm import (
    BATCH_COMMAND_LIMIT,
    BuildProgress,
    InvalidShapeError,
    ShapeMemoryUnsetError,
    SlurmBackend,
    SlurmConfig,
    StagedSource,
    batch_command_bytes,
    check_worker_shape,
    environment_id,
    member_build_log,
    new_execution_id,
    operator_side_build_failure,
    operator_side_build_message,
    shown_state,
    submission_tag,
    worker_shape,
)
from .compute_network import COMPUTE_NETWORK_METADATA, NO_NETWORK
from .config import (
    AUTO_PARTITION,
    DEFAULT_CONTAINER_EXECUTABLE,
    MIN_SUBMISSION_WITH_STORE,
    ConfigError,
    ControllerConfig,
    JobShapePolicy,
    PlatformProfile,
    _is_loopback_address,
    call_memory_mb,
    check_call_job_name,
    check_call_partition,
    check_call_time,
    load_controller_config,
    load_executor,
    materialize_ssh_credentials,
)
from .db import (
    Database,
    DatabaseError,
    FileLimits,
    JobStore,
    PlatformStore,
    ProjectStore,
    ProviderApprovalStore,
    bootstrap_state,
    sync_platforms,
    verify,
)
from .db.accounting import AccountingQueue
from .db.archive import ArchiveIndex
from .db.executions import ListingTimeoutError, request_digest
from .db.limits import UsageTotals
from .db.scratch import ScratchIndex
from .detached import (
    STATES,
    DetachedRunner,
    attempt_statuses,
    execution_status,
    execution_summary,
    observed_status,
    withhold_output,
)
from .error_texts import OWN_TEXT, Submitted, build_unknown_text, call_text, internal_text
from .errors import (
    ERROR_KIND_METADATA,
    EXECUTION_AUTHORITY_METADATA,
    EXECUTION_ID_METADATA,
    IDEMPOTENCY_METADATA,
    JOB_ID_METADATA,
    PENDING_REASON_METADATA,
    PLATFORM_METADATA,
    REQUEST_FEATURES,
    DatabaseUnavailableError,
    InfrastructureError,
    QueueTimeoutError,
    RemoteCommandError,
    SlurmJobError,
    SubmissionUnknownError,
)
from .execution_search import (
    PageTokenFiltersError,
    Position,
    Search,
    filters_digest,
    page_position,
    page_token,
)
from .executor import execute
from .file_set_rpc import (
    AUTHENTICATION_OFF,
    FILE_SETS_UNAVAILABLE,
    NO_DATABASE,
    FileSetRpc,
)
from .gpu_types import PROTOCOL_CAPABILITY as GPU_TYPE_CAPABILITY
from .gpu_types import GpuTypeError, PlatformCapabilities, parse_gpu_type
from .mail import start_email_service
from .observation import AttemptObserver
from .outcome import (
    MAX_RANK,
    WORKER_PROTOCOL,
    InvalidOutcomeError,
    safe_worker_log,
    separates_output,
)
from .package_errors import PackageError
from .package_runs import ControllerStoppingError, PackageRun, PackageRuns
from .package_status import (
    REBUILD_NOTICE_METADATA,
    active_downloads,
    in_time,
    read_rebuild_notice,
    shortened,
)
from .proto import execution_pb2, execution_pb2_grpc
from .rpc_guard import RpcGuard, current_client, server_options
from .scratch import DiskThresholds, ScratchMaintainer
from .session_cleanup import SessionCleaner
from .settings_monitor import SettingsMonitor
from .shared_preparation import Times
from .slurm_options import SlurmOptionError, SlurmOptions
from .source import InvalidSourceError
from .source import verify as verify_source
from .submission_reconcile import SubmissionReconciler
from .wheel_selection import WheelSelector
from .wheel_store import WheelStore
from .worker_bundle import BundleError, WorkerBundle

logger = get_logger("nest.controller")


def _logged_rpc(method):
    @wraps(method)
    def wrapper(self, request, context):
        incoming_id = next(
            (value for key, value in context.invocation_metadata() if key == "x-nest-request-id"),
            None,
        )
        level = "debug" if method.__name__ == "GetJobStatus" else "info"
        with request_context(incoming_id), audit_interface("grpc"):
            started = time.monotonic()
            getattr(logger, level)(
                "RPC started method=%s client=%s", method.__name__, current_client()
            )
            try:
                response = method(self, request, context)
            except Exception:
                status = context.code()
                if status is not None and status != grpc.StatusCode.OK:
                    logger.warning(
                        "RPC aborted method=%s status=%s details=%s elapsed_ms=%.1f",
                        method.__name__,
                        status.name,
                        context.details(),
                        (time.monotonic() - started) * 1000,
                    )
                else:
                    logger.exception(
                        "RPC failed method=%s elapsed_ms=%.1f",
                        method.__name__,
                        (time.monotonic() - started) * 1000,
                    )
                    # The answer never has the exception's own text.
                    _abort_internal(context, grpc.StatusCode.UNKNOWN)
                raise
            getattr(logger, level)(
                "RPC completed method=%s elapsed_ms=%.1f",
                method.__name__,
                (time.monotonic() - started) * 1000,
            )
            return response

    return wrapper


MAX_STATUS_DETAILS_BYTES = 4096
"""
Largest status message the Controller sends, measured as gRPC encodes it.

gRPC sends the message in the `grpc-message` trailer and percent-encodes every
byte outside printable ASCII, so one such byte costs three. A client rejects
trailers above a hard limit of 16 KiB, and some trailers above a soft limit of
8 KiB, with `RESOURCE_EXHAUSTED`, which hides the intended status code.
"""

_HEAD_BYTES = 1024


def _encoded_size(text: str) -> int:
    """Returns the size of `text` once gRPC percent-encodes it as `grpc-message`."""
    return sum(1 if 0x20 <= byte <= 0x7E and byte != 0x25 else 3 for byte in text.encode())


def _prefix_within(text: str, budget: int) -> str:
    """Returns the longest prefix of `text` whose encoded size fits `budget`."""
    used = 0
    for index, char in enumerate(text):
        used += _encoded_size(char)
        if used > budget:
            return text[:index]
    return text


def _status_details(message: str) -> str:
    """
    Bounds a status message so the client receives the intended status code.

    Messages often carry remote stderr, which has no size limit. A longer
    message keeps its first kilobyte, which names the failure, and its end,
    where commands usually print the cause. The Controller log keeps the full
    message.

    Args:
        message (`str`): Status message to send.

    Returns:
        `str`: `message`, or a shortened copy whose encoded size is at most
            `MAX_STATUS_DETAILS_BYTES`.
    """
    if _encoded_size(message) <= MAX_STATUS_DETAILS_BYTES:
        return message
    marker = "\n[... {} characters omitted; see the Controller log ...]\n"
    # The omitted count is below len(message), so this reserves enough room for it.
    tail_budget = (
        MAX_STATUS_DETAILS_BYTES - _HEAD_BYTES - _encoded_size(marker.format(len(message)))
    )
    head = _prefix_within(message, _HEAD_BYTES)
    tail = _prefix_within(message[len(head) :][::-1], tail_budget)[::-1]
    omitted = len(message) - len(head) - len(tail)
    return head + marker.format(omitted) + tail


_METADATA_VALUE = re.compile(r"[\x21-\x7e]{1,200}")
"""Pending reasons sent as metadata: short and printable ASCII, as gRPC requires."""


def _network_metadata(backend) -> tuple[tuple[str, str], ...]:
    """
    The metadata that tells the SDK a call's Platform has no compute network (#435),
    so it warns once: `nest-compute-network: none`, or nothing for `full`.
    """
    config = getattr(backend, "config", None)
    if getattr(config, "compute_network", None) == NO_NETWORK:
        return ((COMPUTE_NETWORK_METADATA, NO_NETWORK),)
    return ()


def _custom_container(backend) -> bool:
    """
    Whether a call's Platform runs another container program than `apptainer`
    (`CONTAINER_EXECUTABLE`, #485): its worker script must declare it, which is
    checked before an environment build is spent.
    """
    config = getattr(backend, "config", None)
    container = getattr(config, "container_executable", DEFAULT_CONTAINER_EXECUTABLE)
    return container != DEFAULT_CONTAINER_EXECUTABLE


def _abort_infrastructure(
    context,
    exc: InfrastructureError,
    status=None,
    execution_id=None,
    *,
    named_id=None,
    state: Submitted | None = None,
    run_job: int | None = None,
    text: str | None = None,
    batch: bool = False,
):
    """
    Aborts an RPC with an infrastructure error's status, kind, job ID, and pending reason,
    the text of its kind ([`error_texts.call_text`]), and for a failed environment build the
    sanitized end of its log (#234). Where the text isn't the error's own message, that is
    logged here, so it has the request ID the text names.

    Args:
        context (`grpc.ServicerContext`): RPC context to abort.
        exc ([`errors.InfrastructureError`]): Error to report.
        status (`grpc.StatusCode`, *optional*): Overrides the error's own status.
        execution_id (`str`, *optional*): The registry execution, sent as
            `nest-execution-id`.
        named_id (`str`, *optional*): The execution ID an operator-side build failure's
            message names when `execution_id` is unset (a call without the registry,
            which sends no `nest-execution-id`).
        state ([`error_texts.Submitted`], *optional*): What is certain about the run, for a
            call that submits one.
        run_job (`int`, *optional*): The run's own Slurm job, when it has one.
        text (`str`, *optional*): The text to send, for an error Nest describes itself.
        batch (`bool`, *optional*, defaults to `False`): Whether the call submits the
            caller's own batch script.
    """
    metadata = [(ERROR_KIND_METADATA, exc.kind)]
    if exc.job_id is not None:
        metadata.append((JOB_ID_METADATA, str(exc.job_id)))
    if execution_id is not None:
        metadata.append((EXECUTION_ID_METADATA, execution_id))
    reason = exc.pending_reason if isinstance(exc, QueueTimeoutError) else None
    if reason and _METADATA_VALUE.fullmatch(reason):
        metadata.append((PENDING_REASON_METADATA, reason))
    context.set_trailing_metadata(tuple(metadata))
    message = str(exc)
    details = text or call_text(exc, current_request_id(), state=state, job_id=run_job, batch=batch)
    tail = exc.log_tail if isinstance(exc, SlurmJobError) else None
    if details != message:
        logger.warning(
            "Error answered with the text of its kind execution_id=%s kind=%s job_id=%s error=%s",
            execution_id or named_id,
            exc.kind,
            exc.job_id,
            message,
        )
    if operator_side_build_failure(message):
        # The node and the Platform settings to change are the operator's (#427): they stay
        # in this log and the Platform administrators' views of the execution.
        logger.warning(
            "Environment build failed for an operator-side reason execution_id=%s job_id=%s "
            "error=%s log_tail=%r",
            execution_id or named_id,
            exc.job_id,
            message,
            tail,
        )
        details = operator_side_build_message(execution_id or named_id)
    elif tail:
        # Only to this caller, whose call it was: the attempt records the message alone.
        # Lines meant for operators stay in this log (#427).
        shown = member_build_log(tail)
        if shown != tail:
            logger.warning(
                "Environment build log lines kept from the caller execution_id=%s job_id=%s "
                "log_tail=%r",
                execution_id or named_id,
                exc.job_id,
                tail,
            )
        if shown:
            details += f"\nLast lines of the environment build log:\n{strip_sgr(shown)}"
    context.abort(status or exc.status, _status_details(details))


def _abort_internal(
    context, status=grpc.StatusCode.INTERNAL, *, state: Submitted | None = None, run_job=None
):
    """Aborts an RPC for a failure without a kind. The caller logged it in the RPC's
    context, so the log has the request ID the text names."""
    context.abort(status, internal_text(current_request_id(), state=state, job_id=run_job))
    raise AssertionError("context.abort raises")


def _holds_output(attempt) -> bool:
    """Whether an attempt's worker log may hold the function's output or error
    text: it has a Slurm job and its worker predates
    [`outcome.SAFE_WORKER_LOG_PROTOCOL`] (or is unknown), #430."""
    return (
        attempt is not None
        and attempt.slurm_job_id is not None
        and not safe_worker_log(attempt.worker_protocol)
    )


def _abort_denied(context, exc: AccessDeniedError | ServiceDeniedError, what: str):
    """
    Aborts a refused RPC without revealing what the caller may not see: a Project
    or job they are not a member of is answered as not found.
    """
    if not exc.visible:
        context.abort(grpc.StatusCode.NOT_FOUND, f"{what} not found")
    context.abort(grpc.StatusCode.PERMISSION_DENIED, f"Not allowed to {exc.action}: {exc.reason}")
    raise AssertionError("context.abort raises")


class ClientGoneError(InfrastructureError):
    """The client cancelled the call or its deadline passed before a side effect."""

    kind = "client_gone"
    status = grpc.StatusCode.CANCELLED


LIST_EXECUTIONS_LIMIT = 50
"""Executions `ListExecutions` returns when the request sets no `limit`."""

MAX_LIST_EXECUTIONS_LIMIT = 200
"""Most executions one `ListExecutions` call returns."""

DETACHED_PREPARATIONS = 8
"""Detached executions one Controller stages and submits at once (C03); a further
`SubmitExecution` is refused with `RESOURCE_EXHAUSTED` before anything is registered."""

DISTRIBUTED_RPCS = {
    "ExecuteDistributed": "Execute",
    "SubmitDistributed": "SubmitExecution",
}
"""Each RPC that carries a distributed call (`nodes` >= 1), and the single-process
RPC it mirrors. Only these accept `nodes`, so a Controller that predates them
answers `UNIMPLEMENTED` instead of running a distributed call as one process.
Names stay under 24 characters, which audit details would redact as token-like."""


class _ConcurrentRepeatError(Exception):
    """A detached submission lost a same-key race; the winner's execution answers it."""


class _StoppedBeforeSubmissionError(InfrastructureError):
    """The Controller stops, so an admitted run doesn't start. Recovery records the same
    kind for a run it finds in this state."""

    kind = "interrupted_before_sbatch"
    status = grpc.StatusCode.UNAVAILABLE


class _BuildOutcomeUnknown(Exception):
    """An environment build may still be running; its attempt is recorded `unknown`. The
    build's Slurm job is `job_id`, when it is known."""

    def __init__(self, job_id: int | None):
        super().__init__(job_id)
        self.job_id = job_id


def _still_wanted(context) -> bool:
    """Whether the client still waits for this call: not cancelled, deadline not passed."""
    if not context.is_active():
        return False
    remaining = context.time_remaining()
    return remaining is None or remaining > 0


def _request_memory_mb(request) -> int | None:
    """An `ExecuteRequest`'s own memory per node in MiB (validated already), or `None`."""
    return call_memory_mb(request.memory) if request.memory else None


def _staged_source(request) -> StagedSource | None:
    """The source archive of a request `_validate_execute` already verified, or `None`."""
    if not request.HasField("source"):
        return None
    return StagedSource(
        archive=request.source.archive,
        digest=request.source.digest,
        python_paths=tuple(request.source.python_paths),
    )


def _python_version(request) -> str | None:
    """
    The client's Python major.minor (`ExecuteRequest.python_version`), which
    `_validate_execute` already checked, or `None` from a client older than the field.
    """
    return request.python_version or None


def _request_slurm(request) -> SlurmOptions:
    """
    The call's structured Slurm options (`ExecuteRequest.slurm`), parsed again with
    the closed vocabulary of [`slurm_options`]; empty when unset or empty.

    Raises:
        [`slurm_options.SlurmOptionError`]: If an option is refused.
    """
    if not request.HasField("slurm"):
        return SlurmOptions()
    value: dict[str, Any] = {
        section: dict(getattr(request.slurm, section))
        for section in ("sbatch", "srun")
        if getattr(request.slurm, section)
    }
    if request.slurm.profile:
        value["profile"] = request.slurm.profile
    return SlurmOptions.parse(value)


def _resource_usage(totals: UsageTotals) -> execution_pb2.ResourceUsage:
    return execution_pb2.ResourceUsage(active_runs=totals.active, cpus=totals.cpu, gpus=totals.gpu)


def _single_metadata(context, key: str) -> str | None:
    """The one value of request metadata `key`, or `None`; aborts on several."""
    values = [
        value.decode(errors="replace") if isinstance(value, bytes) else value
        for name, value in context.invocation_metadata()
        if name.lower() == key
    ]
    if len(values) > 1:
        context.abort(grpc.StatusCode.INVALID_ARGUMENT, f"Send {key} at most once")
    value = values[0].strip() if values else ""
    return value or None


class ExecutionService(execution_pb2_grpc.ExecutionServiceServicer):
    """Handles execution requests and Slurm job operations for the controller."""

    def __init__(
        self,
        slurm_backend=None,
        executor: str | None = None,
        jobs: JobStore | None = None,
        access: ExecutionAccess | None = None,
        admission: RegistryAdmission | None = None,
        guard: RpcGuard | None = None,
        local_execution: bool = True,
        detached: DetachedRunner | None = None,
        packages: PackageRuns | None = None,
        file_sets: FileSetRpc | None = None,
    ):
        """
        Stores the optional Slurm backend and job store used by the RPC handlers.

        Args:
            slurm_backend ([`backends.slurm.SlurmBackend`], *optional*): Backend for
                Slurm execution and job operations. Local execution needs no backend.
            executor (`str`, *optional*): `"local"` or `"slurm"`. When omitted, each
                request reads and validates `NEST_EXECUTOR`.
            jobs ([`db.JobStore`], *optional*): Records Slurm submissions in
                PostgreSQL. Without it the Controller is stateless.
            access ([`authz.ExecutionAccess`], *optional*): Authenticates and
                authorizes every RPC (`NEST_CONTROLLER_AUTH=session`). Without it
                any caller that reaches the listener is served.
            admission ([`admission.RegistryAdmission`], *optional*): Admits every
                Slurm submission through the Execution Registry
                (`NEST_EXECUTION_REGISTRY=required`); needs `access`. Without it the
                legacy path records submissions in `jobs` only.
            guard ([`rpc_guard.RpcGuard`], *optional*): Applies its per-User rate
                limit to every authenticated call.
            local_execution (`bool`): Whether an authenticated `Execute` with the
                local executor may deserialize and run the call in this process
                (`NEST_CONTROLLER_LOCAL_EXECUTION`). Without authentication it
                always may, as before.
            detached ([`detached.DetachedRunner`], *optional*): Prepares and
                submits `SubmitExecution` calls (C03). Needs `admission`; without
                it `SubmitExecution` is refused (`detached_unavailable`).
            packages ([`package_runs.PackageRuns`], *optional*): Provides the packages
                of calls with an environment on a Platform with a wheel store.
            file_sets ([`file_set_rpc.FileSetRpc`], *optional*): Serves the calls of
                the file sets (#527). Without it they are not served.
        """
        if admission is not None and access is None:
            raise ValueError("Registry-backed admission needs session authentication")
        self.slurm_backend = slurm_backend
        self.executor = executor
        self.jobs = jobs
        self.access = access
        self.admission = admission
        self.guard = guard
        self.local_execution = local_execution
        self.detached = detached if admission is not None else None
        self.packages = packages if admission is not None else None
        self.file_sets = file_sets

    def _guarded(self, context, call, *, submits: bool = False):
        """Runs an access check, turning a database failure into `UNAVAILABLE`. `submits`
        is set for the checks before a submission, whose refusal says that there was none."""
        try:
            return call()
        except (DatabaseError, DatabaseUnavailableError, psycopg.Error) as exc:
            logger.error("Access check failed: the database is unavailable")
            error = (
                exc
                if isinstance(exc, DatabaseUnavailableError)
                else DatabaseUnavailableError(
                    "The Controller database is unavailable, so the request was not run. "
                    + ("Nothing was submitted; retry later." if submits else "Retry later.")
                )
            )
            _abort_infrastructure(context, error)
            raise AssertionError("context.abort raises") from None

    def _authenticate(self, context, rpc: str) -> Principal | ServiceCaller | None:
        """
        Returns the caller, or `None` when authentication is off. Aborts with
        `UNAUTHENTICATED` when no accepted Nest session was presented. A service
        principal is returned only for [`authz.SERVICE_EXECUTION_RPCS`] (D10),
        and only when the operator enabled service execution
        (`NEST_SERVICE_EXECUTION=enabled`), rate-limited like a User; every other
        RPC refuses it.
        """
        if self.access is None:
            return None
        access = self.access
        try:
            principal = self._guarded(
                context, lambda: access.authenticate(context.invocation_metadata(), rpc)
            )
        except UnauthenticatedError:
            context.abort(
                grpc.StatusCode.UNAUTHENTICATED,
                "This Controller needs a Nest session: run `nest login`, or set "
                "NEST_AUTH_URL so the SDK can sign in",
            )
            raise AssertionError("context.abort raises") from None
        except ServicePrincipalCall as call:
            if rpc not in SERVICE_EXECUTION_RPCS or not access.service_execution:
                self._refuse_service(context, access, call.caller, rpc)
            if self.guard is not None:
                self.guard.allow_user(context, f"service:{call.caller.service_principal_id}")
            return call.caller
        if self.guard is not None:
            self.guard.allow_user(context, principal.user_id)
        return principal

    def _authenticate_user(self, context, rpc: str) -> Principal | None:
        """[`controller.ExecutionService._authenticate`] for an RPC no service principal may call."""
        principal = self._authenticate(context, rpc)
        if isinstance(principal, ServiceCaller):
            # Unreachable while `rpc` is outside SERVICE_EXECUTION_RPCS; never served.
            self._refuse_service(context, self._service_access(), principal, rpc, limited=True)
        return principal

    def _refuse_service(
        self, context, access: ExecutionAccess, caller, rpc: str, *, limited: bool = False
    ) -> NoReturn:
        """
        Refuses a service principal's RPC that no grant allows: batch scripts, raw
        Slurm job operations, and calls served off the Execution Registry.
        Rate-limited like a User (unless `limited` says it already was), then
        recorded and answered `PERMISSION_DENIED` with `nest-error-kind:
        noninteractive_auth_unavailable`.
        """
        if self.guard is not None and not limited:
            self.guard.allow_user(context, f"service:{caller.service_principal_id}")
        try:
            self._guarded(
                context, lambda: access.refuse_service(caller, rpc, context.invocation_metadata())
            )
        except ServiceDeniedError as exc:
            context.set_trailing_metadata(((ERROR_KIND_METADATA, exc.reason),))
            context.abort(
                grpc.StatusCode.PERMISSION_DENIED,
                f"Service principals cannot call {rpc} on this Controller: only "
                "registry-backed Execute, SubmitExecution, GetExecution, GetExecutionResult, "
                "GetExecutionLog, "
                "CancelExecution, ListEligibleProjects, ListExecutions, GetProjectLimits and "
                "GetCapabilities are available "
                "to CI workloads, "
                "and only where the operator enabled service execution "
                f"[{HPC_AUTHORITY_REASON}]",
            )
        raise AssertionError("context.abort raises")

    def _service_access(self) -> ExecutionAccess:
        access = self.access
        assert access is not None, "a service caller exists only with authentication"
        return access

    def _authorize_submit(
        self,
        context,
        principal: Principal | ServiceCaller | None,
        execution_id: str,
        details: dict,
        *,
        platform_bound: bool = False,
    ) -> dict:
        """
        Checks `run.submit` for the Project in the call's metadata, and with
        `platform_bound` that the served Platform is eligible for it. Returns the
        job record's attribution fields, empty when authentication is off. A
        service principal is checked against its grants (D10): the Project and the
        served Platform, read now.
        """
        if self.access is None or principal is None:
            return {}
        access = self.access
        try:
            project_id = access.project_of(context.invocation_metadata())
        except ProjectRequiredError as exc:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
            raise AssertionError("context.abort raises") from None
        if isinstance(principal, ServiceCaller):
            caller = principal
            try:
                self._guarded(
                    context,
                    lambda: access.authorize_service_submit(
                        caller, project_id, execution_id=execution_id, details=details
                    ),
                    submits=True,
                )
            except ServiceDeniedError as exc:
                if exc.reason == "provider_denied":
                    context.set_trailing_metadata(((ERROR_KIND_METADATA, exc.reason),))
                _abort_denied(context, exc, "Project")
            return {"project_id": project_id, "submitted_by_user_id": None}
        try:
            self._guarded(
                context,
                lambda: access.authorize_submit(
                    principal,
                    project_id,
                    execution_id=execution_id,
                    details=details,
                    platform_bound=platform_bound,
                ),
                submits=True,
            )
        except AccessDeniedError as exc:
            _abort_denied(
                context, exc, "Platform" if exc.reason == "platform_not_authorized" else "Project"
            )
        return {"project_id": project_id, "submitted_by_user_id": principal.user_id}

    def _refuse_unsupported_authority(self, context, principal: Principal | None, rpc: str):
        """
        Off the Execution Registry (the legacy Slurm path and the local executor),
        every call runs as the Controller. A request for any other execution
        authority is refused before anything runs or is staged, never served as
        the Controller: `user_owned` with `PERMISSION_DENIED`, an unknown value with
        `INVALID_ARGUMENT`. A call that asks for none, or for `controller_owned`,
        is served as before.
        """
        requested = _single_metadata(context, EXECUTION_AUTHORITY_METADATA)
        if requested is None or requested == "controller_owned":
            return
        reason = "authority_not_permitted" if requested == "user_owned" else "invalid_authority"
        logger.warning(
            "Execution authority refused off the registry rpc=%s requested=%s",
            rpc,
            requested[:40],
        )
        if self.access is not None:
            self.access.audit.record(
                "execution.authority",
                "denied",
                actor_user_id=principal.user_id if principal else None,
                session_id=principal.session_id if principal else None,
                resource_type="execution",
                reason=reason,
                details={"path": "legacy", "rpc": rpc, "requested": requested[:40]},
            )
        context.set_trailing_metadata(((ERROR_KIND_METADATA, reason),))
        if reason == "invalid_authority":
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"{EXECUTION_AUTHORITY_METADATA} must be controller_owned or user_owned [{reason}]",
            )
        context.abort(
            grpc.StatusCode.PERMISSION_DENIED,
            "This Controller runs jobs only as its own HPC identity "
            "(NEST_EXECUTION_REGISTRY=legacy or the local executor), so user_owned cannot be "
            f"served; nothing was run, and the Controller's identity is never used instead [{reason}]",
        )

    def _require_legacy_authority(self, context, principal, attribution, execution_id) -> None:
        """
        On the legacy Slurm path, refuses a job whose stored Platform or Project
        authority policy does not permit `controller_owned`, before any record,
        staging or SSH command.
        """
        access = self.access
        if access is None or principal is None or "project_id" not in attribution:
            return
        try:
            self._guarded(
                context,
                lambda: access.require_legacy_authority(
                    principal, attribution["project_id"], execution_id=execution_id
                ),
                submits=True,
            )
        except AuthorityRefusedError as exc:
            context.set_trailing_metadata(((ERROR_KIND_METADATA, exc.reason),))
            context.abort(grpc.StatusCode.PERMISSION_DENIED, f"{exc} [{exc.reason}]")

    def _job_record(self, job_id: int) -> dict | None:
        """
        The latest record of Slurm job `job_id` on the served Platform: a registry
        attempt (with `attempt_id`) or a legacy `jobs` row, whichever is newer, so
        an old job ID reused by Slurm never authorizes against the older record.
        """
        candidates = []
        if self.jobs is not None:
            candidates.append(self.jobs.find(job_id))
        if self.admission is not None:
            candidates.append(self.admission.job_record(job_id))
        records = [record for record in candidates if record is not None]
        return max(records, key=lambda r: r["created_at"]) if records else None

    def _authorize_job(
        self, context, principal: Principal | None, action: Action, job_id: int
    ) -> dict | None:
        """Checks `run.read` or `run.cancel` on the recorded job `job_id`; returns its record."""
        if self.access is None or principal is None:
            return None
        access = self.access
        record: dict | None = None

        def check():
            nonlocal record
            record = self._job_record(job_id)
            access.authorize_job(principal, action, record, job_id)

        try:
            self._guarded(context, check)
        except AccessDeniedError as exc:
            _abort_denied(context, exc, "Job")
        return record

    def _admit(
        self,
        context,
        principal: Principal | ServiceCaller | None,
        attribution: dict,
        request: SubmissionRequest,
        execution_id: str,
    ):
        """
        Admits a submission through the Execution Registry: when this returns, its
        execution and `submitting` attempt are committed. Every refusal aborts the
        RPC before anything is submitted; a database failure is `UNAVAILABLE`.
        """
        assert self.admission is not None
        return self._decided(
            context, principal, attribution, request, execution_id, self.admission.admit
        )

    def _authorize_login_node(
        self,
        context,
        principal: Principal | ServiceCaller | None,
        attribution: dict,
        request: SubmissionRequest,
        execution_id: str,
    ) -> None:
        """
        Aborts the RPC, as admission would, if the call may not use the Platform's login
        node. For the commands that run there before the admission, which decides again.
        """
        assert self.admission is not None
        self._decided(
            context, principal, attribution, request, execution_id, self.admission.authorize
        )

    def _decided[T](
        self,
        context,
        principal: Principal | ServiceCaller | None,
        attribution: dict,
        request: SubmissionRequest,
        execution_id: str,
        decide: Callable[..., T],
    ) -> T:
        """Asks admission, and aborts the RPC if it refuses."""
        if principal is None or "project_id" not in attribution:
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "Registry-backed submissions need an authenticated Nest User",
            )
            raise AssertionError("context.abort raises")
        project_id = attribution["project_id"]
        try:
            return self._guarded(
                context,
                lambda: decide(principal, project_id, request, execution_id=execution_id),
                submits=True,
            )
        except AdmissionRefusedError as exc:
            if request.detached and exc.reason == "attempt_in_flight":
                # A concurrent first request with the same key won the attempt.
                raise _ConcurrentRepeatError from None
            context.abort(exc.code, _status_details(f"{exc} [{exc.reason}]"))
        except AccessDeniedError as exc:
            _abort_denied(context, exc, "Platform")
        raise AssertionError("context.abort raises")

    def _submission_metadata(self, context) -> dict:
        """
        The Platform, idempotency key and execution authority a registry-backed
        submission asks for. None of them is trusted: admission decides.
        """
        key = _single_metadata(context, IDEMPOTENCY_METADATA)
        if key is not None and not re.fullmatch(r"[\x21-\x7e]{1,200}", key):
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"{IDEMPOTENCY_METADATA} must be 1 to 200 printable ASCII characters",
            )
        authority = _single_metadata(context, EXECUTION_AUTHORITY_METADATA)
        if authority is not None and not re.fullmatch(r"[a-z_]{1,40}", authority):
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"{EXECUTION_AUTHORITY_METADATA} must be controller_owned or user_owned",
            )
        return {
            "platform": _single_metadata(context, PLATFORM_METADATA),
            "idempotency_key": key,
            "authority": authority,
        }

    def _execute_registry(self, request, context, principal, execution_id, attribution):
        """`Execute` on Slurm through the Execution Registry."""
        admission_service = self.admission
        assert admission_service is not None
        submission = self._execution_submission(request, context)
        packages = self._package_run(request, principal)
        if packages is not None:
            assert self.packages is not None
            until = self.packages.blocking_deadline()
            with packages:
                self._authorize_login_node(
                    context, principal, attribution, submission, execution_id
                )
                if not self._has_attempt(context, principal, attribution, submission):
                    self._check_packages(context, packages, submission)
                admission = self._admit_blocking(
                    context, principal, attribution, submission, execution_id
                )
                self._acknowledge_admission(context, admission_service, admission)
                with admission_service.waiting(admission):
                    return self._run_registry_execution(
                        request,
                        context,
                        admission_service,
                        admission,
                        BuildSlot(None),
                        principal,
                        packages,
                        lambda check: self._wait_for_packages(
                            packages, admission, principal, check, until
                        ),
                    )
        slot = self._environment_slot(context, request)
        try:
            admission = self._admit_blocking(
                context, principal, attribution, submission, execution_id
            )
            self._acknowledge_admission(context, admission_service, admission)
            with admission_service.waiting(admission):
                return self._run_registry_execution(
                    request, context, admission_service, admission, slot, principal
                )
        finally:
            slot.release()

    def _admit_blocking(self, context, principal, attribution, submission, execution_id):
        """[`controller.ExecutionService._admit`] for a call that waits for its result."""
        try:
            return self._admit(context, principal, attribution, submission, execution_id)
        except DuplicateSubmissionError as exc:
            context.set_trailing_metadata(((EXECUTION_ID_METADATA, exc.execution.execution_id),))
            context.abort(grpc.StatusCode.ALREADY_EXISTS, str(exc))
            raise AssertionError("context.abort raises") from None

    # A Platform with a wheel store --------------------------------------------

    def _package_run(self, request, principal) -> PackageRun | None:
        """
        The call's place among the runs that need packages, or `None` when it has no
        environment or the Platform has no wheel store. Only for an authorized call.
        """
        if self.packages is None or not request.HasField("environment"):
            return None
        env = request.environment
        return self.packages.run((env.pyproject_toml, env.uv_lock), principal, request.ByteSize())

    def _has_attempt(self, context, principal, attribution, submission) -> bool:
        """
        Whether the call repeats one that was admitted. Admission answers it, so it isn't
        refused for its packages first.
        """
        if submission.idempotency_key is None:
            return False
        admission = self.admission
        assert admission is not None and principal is not None

        def look() -> bool:
            found = admission.registry.find_by_key(
                attribution["project_id"],
                idempotency_key=submission.idempotency_key,
                **self._owner(principal),
            )
            if found is None:
                return False
            record = admission.registry.execution_owner(found.execution_id)
            return record is not None and record.get("attempt_id") is not None

        return self._guarded(context, look)

    def _check_packages(self, context, packages: PackageRun, submission) -> None:
        """Before admission: aborts the call if its packages can't be provided now."""
        try:
            packages.check(submission)
        except AdmissionRefusedError as exc:
            context.set_trailing_metadata(((ERROR_KIND_METADATA, exc.reason),))
            context.abort(exc.code, _status_details(f"{exc} [{exc.reason}]"))
        except ControllerStoppingError as exc:
            context.abort(grpc.StatusCode.UNAVAILABLE, str(exc))
        except PackageError as exc:
            _abort_infrastructure(context, exc)
        except ValueError:
            logger.exception("A call's packages could not be checked")
            _abort_internal(context, state=Submitted.NOTHING)

    @staticmethod
    def _wait_for_packages(packages: PackageRun, admission, principal, check, until) -> BuildSlot:
        packages.admitted(admission, principal)
        return packages.wait(check, until)

    def _execution_submission(self, request, context, *, detached: bool = False):
        """The [`admission.SubmissionRequest`] of an `Execute` or `SubmitExecution`."""
        environment_digest = None
        if request.HasField("environment"):
            env = request.environment
            environment_digest = "sha256:" + environment_id(env.pyproject_toml, env.uv_lock)
        return SubmissionRequest(
            "execution",
            gpu=request.gpu,
            cpu=request.cpu,
            nodes=request.nodes,
            # Only when set, so the request digest of a call without it is unchanged.
            time=request.time or None,
            memory=request.memory or None,
            partition=request.partition or None,
            job_name=request.job_name or None,
            gpu_type=request.gpu_type or None,
            slurm=_request_slurm(request),
            source_digest=digest(request.payload),
            environment_digest=environment_digest,
            # The source changes what runs, so a retry under the same key with
            # other source is an idempotency conflict. The archive was verified
            # (its digest recomputed) before this point.
            project_source=(
                (request.source.digest, tuple(request.source.python_paths))
                if request.HasField("source")
                else None
            ),
            detached=detached,
            # Recorded with the attempt, never part of the request digest.
            python_version=_python_version(request),
            function=(
                (request.function.module, request.function.qualname)
                if request.HasField("function")
                else None
            ),
            **self._submission_metadata(context),
        )

    def _environment_slot(self, context, request) -> BuildSlot:
        """An environment-build slot for a call with an environment, else a no-op."""
        admission_service = self.admission
        assert admission_service is not None
        try:
            return (
                admission_service.environment_slot()
                if request.HasField("environment")
                else BuildSlot(None)
            )
        except AdmissionRefusedError as exc:
            # Refused before admission: nothing is registered or reserved.
            context.set_trailing_metadata(((ERROR_KIND_METADATA, exc.reason),))
            context.abort(exc.code, _status_details(f"{exc} [{exc.reason}]"))
            raise AssertionError("context.abort raises") from None

    def _prepare_and_submit(
        self, request, admission_service, admission, slot, check, packages: PackageRun | None = None
    ) -> tuple[int, str, int]:
        """
        Prepares the environment, stages the payload and submits the worker for an
        admitted attempt: the part `Execute` and `SubmitExecution` share.

        `check(step)` runs before each side effect and may raise to stop (a blocking
        call whose client has gone). Immediately before every `sbatch` the
        attempt's durable fence is passed ([`admission.RegistryAdmission.fence`]),
        so a cancellation or a restart recovery that got there first stops it.

        `packages` is set on a Platform with a wheel store, once the run's wait for its
        packages is over: the environment is ready, or this run builds it for all.

        Returns:
            `tuple[int, str, int]`: The worker's Slurm job ID, its artifact
                directory and the pinned worker protocol.

        Raises:
            [`admission.SubmissionFencedError`]: If a fence refused; nothing more
                was submitted.
            `_BuildOutcomeUnknown`: If the environment build may still be running;
                the attempt is already recorded `unknown`.
            [`errors.InfrastructureError`], `RuntimeError`, `ValueError`: Failures
                before the worker's job ID arrived (submitted is still `False`).
        """
        backend = admission.backend

        def before(step: str, worker: bool = False):
            def hook() -> None:
                check(step)
                # Both sbatch calls below write their log into the attempt's own
                # directory, which the fence records (#431).
                admission_service.fence(admission, step, worker=worker, log_in_attempt=True)

            return hook

        fence_build = before("the environment build's sbatch")

        def before_build() -> None:
            if packages is not None:
                packages.before_build()
            fence_build()

        build = BuildProgress(
            before_submit=before_build,
            observer=lambda event: admission_service.record_build(admission, event),
        )
        # A typed call never builds or runs on a runtime its partition did not verify.
        admission_service.check_gpu_runtime(admission, backend)
        step_options = admission.slurm.srun_args() if admission.slurm is not None else ()
        environment = None
        if request.HasField("environment"):
            env = request.environment
            check("the environment build")
            # A worker that cannot run this call refuses it before the build, not after.
            if (
                request.nodes > 0
                or request.HasField("source")
                or step_options
                or _custom_container(backend)
            ):
                backend.require_worker_features(
                    distributed=request.nodes > 0,
                    source=request.HasField("source"),
                    step_options=bool(step_options),
                )
            logger.info("Preparing Python environment")
            try:
                architecture = admission_service.cache_architecture(admission.partition)
                if architecture is None and admission_service.profile.gpu_types is not None:
                    logger.warning(
                        "Partition %r or its build partition is not described in the GPU "
                        "type inventory: its runtime is named after the login node's CPU "
                        "architecture",
                        admission.partition,
                    )
                env_dir = backend.prepare_environment_bytes(
                    pyproject_toml=env.pyproject_toml,
                    uv_lock=env.uv_lock,
                    progress=build,
                    # The account and partition authorized and recorded for
                    # this attempt, never the Profile's defaults.
                    account=admission.account,
                    partition=admission.partition,
                    # Name the runtime after the compute nodes' architecture, as the
                    # build and the worker do there, not the login node's, where the
                    # inventory verifies it for this partition and its build's.
                    architecture=architecture,
                    # Its log goes into the attempt's own directory, never one named
                    # by a Slurm job ID alone that Slurm may hand out again.
                    log_in_attempt=(admission.execution_id, admission.attempt.attempt_number),
                    **({} if packages is None else {"wheel_store": packages.wheel_store}),
                )
            except (InfrastructureError, RuntimeError, ValueError) as exc:
                if packages is not None:
                    # Also when the outcome is unknown: the next run may then submit a
                    # second job while this one still runs. That is safe, because the
                    # build script locks the runtime and looks at `.ready` again before
                    # it builds. Holding the group instead would let one lost answer
                    # stop every Project with the same files.
                    shown = packages.build_failed(exc)
                    if shown is not exc:
                        raise shown from exc
                if build.may_be_running and not isinstance(exc, SlurmJobError):
                    # The build job may still hold its allocation: keep the
                    # reservation (unknown) rather than release it as failed.
                    logger.exception("Environment build outcome unknown")
                    admission_service.build_unknown(admission, exc, build.job_id)
                    raise _BuildOutcomeUnknown(build.job_id) from exc
                raise
            environment = env_dir.rsplit("/", 1)[-1]
            logger.info("Environment ready environment_id=%s", environment)
            if packages is not None:
                packages.built()
        # The build slot is only needed for the build itself.
        slot.release()
        check("staging the payload")
        # Pinned before staging: decides the attempt's artifact directory and how
        # its completion settles, whatever is deployed later.
        protocol = admission_service.pin_worker_protocol(admission, backend)
        admission_service.record_runtime_digest(admission, backend)
        job_id, job_dir = backend.submit_payload(
            request.payload,
            gpu=request.gpu,
            cpu=request.cpu,
            environment_id=environment,
            execution_id=admission.execution_id,
            account=admission.account,
            partition=admission.partition,
            time=admission.time,
            memory_mb=admission.memory_mb,
            # Validated already; the backend adds the nest- prefix.
            job_name=request.job_name or None,
            bounded=admission.bounded,
            # The selected partition's shape; None keeps the Platform's.
            partition_shape=admission.shape,
            # Staging takes time: check again right before the worker's sbatch.
            before_submit=before("the worker's sbatch", worker=True),
            # Its own directory: a retry under the same key never touches it.
            attempt=(admission.attempt.attempt_number if protocol >= WORKER_PROTOCOL else None),
            # The worker's log goes there too (see `before`).
            log_in_attempt=True,
            nodes=request.nodes,
            worker_protocol=protocol,
            source=_staged_source(request),
            python_version=_python_version(request),
            # The admitted GPU type's typed GRES or enforced constraint; None is untyped.
            gpu_enforcement=admission.gpu.capability if admission.gpu is not None else None,
            # Resolved and recorded with the attempt; empty passes nothing.
            step_options=step_options,
            allocation_options=(
                admission.slurm.sbatch_args() if admission.slurm is not None else ()
            ),
            # Identifies the job in Slurm accounting if the sbatch outcome is lost.
            submission_tag=submission_tag(admission.execution_id, admission.attempt.attempt_number),
        )
        logger.info("Worker submitted job_id=%s job_dir=%s", job_id, job_dir)
        return job_id, job_dir, protocol

    def _run_registry_execution(
        self,
        request,
        context,
        admission_service,
        admission,
        slot,
        principal: Principal | ServiceCaller | None,
        packages: PackageRun | None = None,
        wait: Callable[[Callable[[str], None]], BuildSlot] | None = None,
    ):
        """
        Submits an admitted blocking call and waits for its result. `wait` first waits for
        the call's `packages`, with the check for a client that is gone, and returns the
        build slot the call then needs.
        """
        submitted = False
        job_id = None

        def check(step: str) -> None:
            if not _still_wanted(context):
                logger.warning(
                    "Execution abandoned before %s execution_id=%s", step, admission.execution_id
                )
                raise ClientGoneError(
                    f"The call was cancelled or its deadline passed before {step}; "
                    "the run was not submitted"
                )

        try:
            try:
                if wait is not None:
                    slot = wait(check)
                try:
                    job_id, job_dir, protocol = self._prepare_and_submit(
                        request, admission_service, admission, slot, check, packages
                    )
                finally:
                    if wait is not None:
                        slot.release()
            except ControllerStoppingError as exc:
                # Not recorded: recovery settles the attempt, as after any restart.
                context.set_trailing_metadata(((EXECUTION_ID_METADATA, admission.execution_id),))
                context.abort(grpc.StatusCode.UNAVAILABLE, str(exc))
                raise AssertionError("context.abort raises") from None
            except _BuildOutcomeUnknown as unknown:
                exc = unknown.__cause__
                text = f"{build_unknown_text(unknown.job_id)} Request ID: {current_request_id()}."
                if isinstance(exc, InfrastructureError):
                    _abort_infrastructure(
                        context, exc, execution_id=admission.execution_id, text=text
                    )
                context.abort(grpc.StatusCode.INTERNAL, text)
                raise AssertionError("context.abort raises") from None
            except SubmissionFencedError as exc:
                admission_service.settle_fenced(admission, exc)
                context.set_trailing_metadata(
                    (
                        (ERROR_KIND_METADATA, "execution_cancelled" if exc.cancelled else "fenced"),
                        (EXECUTION_ID_METADATA, admission.execution_id),
                    )
                )
                context.abort(
                    grpc.StatusCode.CANCELLED if exc.cancelled else grpc.StatusCode.ABORTED,
                    _status_details(str(exc)),
                )
                raise AssertionError("context.abort raises") from None
            submitted = True
            if not admission_service.submitted(admission, job_id):
                self._abort_unrecorded(context, admission, job_id)
            if packages is not None:
                packages.submitted()
            admission_service.after_submission(admission)
            result_bytes = admission.backend.wait_result(
                job_id,
                job_dir,
                on_observed=lambda info: admission_service.observe_allocation(
                    admission.attempt.id, info
                ),
            )
            try:
                remote = admission_service.read_outcome(admission.backend, job_dir)
            except InfrastructureError as exc:
                # The result is in hand and is returned, but whether the function
                # raised is unknown: the attempt stays live for the settle sweep or a
                # status query, never recorded as succeeded.
                logger.warning(
                    "Outcome record unreadable; attempt left for settling execution_id=%s kind=%s",
                    admission.execution_id,
                    exc.kind,
                )
            else:
                admission_service.completed(
                    admission,
                    remote,
                    worker_protocol=protocol,
                    output_ref=f"{job_dir}/output.pkl",
                )
            notice = None if packages is None else self._call_notice(principal, admission)
            context.set_trailing_metadata(
                (
                    (EXECUTION_ID_METADATA, admission.execution_id),
                    *(((REBUILD_NOTICE_METADATA, notice),) if notice is not None else ()),
                )
            )
            return execution_pb2.ExecuteResponse(result=result_bytes)
        except InfrastructureError as exc:
            logger.exception("Slurm execution failed kind=%s", exc.kind)
            admission_service.failed(admission, exc, submitted=submitted)
            _abort_infrastructure(
                context,
                exc,
                execution_id=admission.execution_id,
                state=admission_service.submitted_state(admission),
                run_job=job_id,
            )
        except (RuntimeError, ValueError) as exc:
            logger.exception("Slurm execution failed")
            admission_service.failed(admission, exc, submitted=submitted)
            _abort_internal(
                context, state=admission_service.submitted_state(admission), run_job=job_id
            )
        raise AssertionError("context.abort raises")

    def _call_notice(self, principal: Principal | ServiceCaller | None, admission) -> bytes | None:
        """
        For the trailing metadata of a blocking call whose result is there: the notice that
        its environment can't be built again, as `principal` may see it now, not as when the
        call started. The result never waits long for it or fails because of it
        ([`package_status.in_time`]).
        """
        service = self.admission
        assert service is not None

        def read() -> bytes | None:
            record = service.registry.execution_owner(admission.execution_id)
            if record is None:
                return None
            record = {**record, "attempt_id": admission.attempt.id}
            notice = read_rebuild_notice(service, record)
            if notice is not None and self._may_read_output(principal, record):
                notice = read_rebuild_notice(service, record, names=True)
            return None if notice is None else shortened(notice).SerializeToString()

        return in_time(read)

    def _acknowledge_admission(self, context, admission_service, admission) -> None:
        """
        Sends an admitted blocking call's execution ID in the initial metadata,
        before the wait, so the client can follow it with `nest execution
        status|logs` even if its own deadline passes first. The trailing metadata
        repeats it; a client that predates this ignores the header.

        A client that went away during admission cannot receive it: the attempt
        is then settled as a known failure before any side effect (its
        reservation released), never left `submitting` for recovery.
        """
        step = "the execution ID was sent"
        self._abandon_if_gone(context, admission_service, admission, step)
        try:
            context.send_initial_metadata(
                (
                    (EXECUTION_ID_METADATA, admission.execution_id),
                    *_network_metadata(admission.backend),
                )
            )
        except grpc.RpcError:
            # The client went away between the check and the send.
            error = ClientGoneError(
                f"The call was cancelled or its deadline passed before {step}; "
                "nothing was submitted"
            )
            logger.warning(
                "Execution abandoned before %s execution_id=%s", step, admission.execution_id
            )
            admission_service.failed(admission, error, submitted=False)
            _abort_infrastructure(context, error, execution_id=admission.execution_id)

    def _abandon_if_gone(self, context, admission_service, admission, step: str) -> None:
        """
        Before a side effect: when the client has gone, settles the attempt as a
        known failure (releasing its reservation) and aborts; nothing more runs.
        """
        if _still_wanted(context):
            return
        error = ClientGoneError(
            f"The call was cancelled or its deadline passed before {step}; nothing was submitted"
        )
        logger.warning(
            "Execution abandoned before %s execution_id=%s", step, admission.execution_id
        )
        admission_service.failed(admission, error, submitted=False)
        _abort_infrastructure(context, error, execution_id=admission.execution_id)

    def _run_detached(
        self,
        request,
        admission_service,
        admission,
        slot,
        packages: PackageRun | None = None,
        failure: Exception | None = None,
    ) -> None:
        """
        A detached execution's staging and `sbatch`, on a [`detached.DetachedRunner`]
        thread. Every outcome is recorded on the attempt; nothing is raised. `failure` is
        why its wait for packages ended: only that is recorded then.
        """
        try:
            try:
                if failure is not None:
                    raise failure
                job_id, _, _ = self._prepare_and_submit(
                    request, admission_service, admission, slot, lambda step: None, packages
                )
            except _BuildOutcomeUnknown:
                return  # Recorded unknown; the build may still hold its allocation.
            except SubmissionFencedError as exc:
                admission_service.settle_fenced(admission, exc)
                return
            except InfrastructureError as exc:
                logger.error(
                    "Detached submission failed execution_id=%s kind=%s: %s",
                    admission.execution_id,
                    exc.kind,
                    exc,
                )
                admission_service.failed(admission, exc, submitted=False)
                return
            except Exception as exc:
                logger.exception(
                    "Detached submission failed execution_id=%s", admission.execution_id
                )
                admission_service.failed(admission, exc, submitted=False)
                return
        finally:
            slot.release()
        if admission_service.submitted(admission, job_id):
            if packages is not None:
                packages.submitted()
            admission_service.after_submission(admission)
        # Otherwise the job ID is kept and recorded by the next recovery sweep; the
        # attempt is never acknowledged, or resubmitted, without it.

    @staticmethod
    def _abort_unrecorded(context, admission, job_id: int) -> None:
        """
        Answers a submission Slurm accepted but the registry could not record as
        `UNKNOWN` (`submission_unknown`), never as a success, with the Slurm job ID
        and execution ID in the trailing metadata so the job can be found.
        """
        error = SubmissionUnknownError(
            f"Slurm accepted job {job_id} for execution {admission.execution_id}, but the "
            "Controller database could not record it, so the submission is not acknowledged. "
            "The job is not resubmitted; the Controller records it once the database is "
            "available again, or an operator can run `nest-db execution reconcile "
            f"{admission.attempt.id} --slurm-job-id {job_id}`.",
            job_id=job_id,
        )
        _abort_infrastructure(context, error, execution_id=admission.execution_id, text=str(error))

    def _submit_job_registry(self, request, context, backend, principal, execution_id, attribution):
        """`SubmitJob` through the Execution Registry."""
        admission_service = self.admission
        assert admission_service is not None
        submission = SubmissionRequest(
            "batch",
            gpu=request.gpu,
            cpu=request.cpu,
            account=request.account or None,
            partition=request.partition or None,
            time=request.time or None,
            workdir=request.workdir,
            script=request.script,
            script_args=tuple(request.script_args),
            **self._submission_metadata(context),
        )
        try:
            admission = self._admit(context, principal, attribution, submission, execution_id)
        except DuplicateSubmissionError as exc:
            logger.info(
                "Batch job already submitted execution_id=%s job_id=%s",
                exc.execution.execution_id,
                exc.attempt.slurm_job_id,
            )
            context.set_trailing_metadata(((EXECUTION_ID_METADATA, exc.execution.execution_id),))
            return execution_pb2.SubmitJobResponse(job_id=exc.attempt.slurm_job_id)
        self._abandon_if_gone(context, admission_service, admission, "sbatch")
        try:
            admission_service.fence(admission, "sbatch")
            job_id = admission.backend.submit(
                workdir=request.workdir,
                script=request.script,
                gpu=request.gpu,
                cpu=request.cpu,
                account=admission.account,
                partition=admission.partition,
                time=admission.time,
                script_args=tuple(request.script_args),
                comment=submission_tag(admission.execution_id, admission.attempt.attempt_number),
                script_bytes=admission.script,
            )
        except SubmissionFencedError as exc:
            context.set_trailing_metadata(
                (
                    (ERROR_KIND_METADATA, "execution_cancelled" if exc.cancelled else "fenced"),
                    (EXECUTION_ID_METADATA, admission.execution_id),
                )
            )
            context.abort(
                grpc.StatusCode.CANCELLED if exc.cancelled else grpc.StatusCode.ABORTED,
                _status_details(str(exc)),
            )
            raise AssertionError("context.abort raises") from None
        except RemoteCommandError as exc:
            logger.exception("Batch job submission failed script=%s", request.script)
            admission_service.failed(admission, exc, submitted=False)
            _abort_infrastructure(
                context,
                exc,
                grpc.StatusCode.FAILED_PRECONDITION,
                admission.execution_id,
                state=admission_service.submitted_state(admission),
                batch=True,
            )
            raise AssertionError("context.abort raises") from None
        except InfrastructureError as exc:
            logger.exception(
                "Batch job submission failed script=%s kind=%s", request.script, exc.kind
            )
            admission_service.failed(admission, exc, submitted=False)
            _abort_infrastructure(
                context,
                exc,
                execution_id=admission.execution_id,
                state=admission_service.submitted_state(admission),
            )
            raise AssertionError("context.abort raises") from None
        logger.info("Batch job submitted job_id=%s", job_id)
        if not admission_service.submitted(admission, job_id):
            self._abort_unrecorded(context, admission, job_id)
        admission_service.after_submission(admission)
        context.set_trailing_metadata(((EXECUTION_ID_METADATA, admission.execution_id),))
        return execution_pb2.SubmitJobResponse(job_id=job_id)

    def _begin_record(self, context, kind: str, execution_id: str, **fields) -> int | None:
        """
        Creates the job record before any side effect, aborting with `UNAVAILABLE`
        and kind `database_unavailable` when the database cannot store it.
        """
        if self.jobs is None:
            return None
        try:
            return self.jobs.begin(kind, execution_id, request_id=current_request_id(), **fields)
        except DatabaseUnavailableError as exc:
            # Log the full message, since the status message the client gets may be shortened.
            logger.exception("Job record could not be stored kind=%s", kind)
            _abort_infrastructure(context, exc)
            raise AssertionError("context.abort raises") from None

    def _fail_record(self, record: int | None, exc: Exception) -> None:
        if self.jobs is None or record is None:
            return
        infrastructure = isinstance(exc, InfrastructureError)
        self.jobs.finish(
            record,
            "unknown" if isinstance(exc, SubmissionUnknownError) else "failed",
            slurm_job_id=exc.job_id if infrastructure else None,
            error_kind=exc.kind if infrastructure else "internal",
            error_message=str(exc),
        )

    def _finish_completed(
        self, backend: SlurmBackend, record: int, job_dir: str, protocol: int | None
    ) -> None:
        """
        Legacy `jobs` record of a completed worker, settled like the registry's
        (see [`admission.completion`]). The legacy path runs every execution once,
        in its own execution directory, and has no settle sweep: when the outcome
        record cannot be read, or a protocol 2 worker left none, the record becomes
        `unknown` rather than claim a success or look in flight.
        """
        assert self.jobs is not None
        try:
            remote = backend.read_outcome(job_dir)
        except InvalidOutcomeError as exc:
            remote = exc
        except InfrastructureError as exc:
            logger.warning("Outcome record unreadable record=%s kind=%s", record, exc.kind)
            self.jobs.finish(
                record,
                "unknown",
                error_kind="remote_outcome_unreadable",
                error_message=(
                    f"The job completed, but its outcome record could not be read ({exc.kind}); "
                    "the result was returned to the caller"
                ),
            )
            return
        decided = completion(remote, worker_protocol=protocol)
        if decided is None:
            status, error_kind, message = "unknown", *missing_outcome()[1:]
        else:
            status, error_kind, message = decided
        self.jobs.finish(record, status, error_kind=error_kind, error_message=message)

    def _require_slurm_backend(self, context) -> SlurmBackend:
        """
        Returns the Slurm backend, aborting the RPC when none is configured.

        Args:
            context (`grpc.ServicerContext`): RPC context, aborted with
                `FAILED_PRECONDITION` when no backend is configured.

        Returns:
            [`backends.slurm.SlurmBackend`]: The configured backend.
        """
        if self.slurm_backend is None:
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "Slurm backend is not configured",
            )
            raise AssertionError("context.abort raises")
        return self.slurm_backend

    @staticmethod
    def _validate_slurm(request, context) -> None:
        """
        Refuses structured Slurm options outside the closed vocabulary
        (`invalid_slurm_option`, `INVALID_ARGUMENT`) and step options of a
        single-process call (the same): never dropped, never passed through.
        Whether the Platform's profile permits an option and the Project is granted
        it is decided at admission (see [`admission.RegistryAdmission`]).
        """
        try:
            options = _request_slurm(request)
            if options.srun and request.nodes <= 0:
                first = f"srun.{options.srun[0][0]}"
                raise SlurmOptionError(
                    "no_step",
                    f"{first} needs an srun step, which only a distributed call (nodes) has",
                    first,
                )
        except SlurmOptionError as exc:
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "invalid_slurm_option"),))
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                _status_details(f"{exc}; nothing was submitted [invalid_slurm_option]"),
            )
            raise AssertionError("context.abort raises") from None

    def _validate_execute(self, request, context) -> None:
        """
        Refuses empty environment files, negative resource counts, a time limit
        that is not a bounded, positive Slurm time (`invalid_time`: unparsable, `0`
        or `UNLIMITED`), a memory size that is not a bounded, positive Slurm size
        (`invalid_memory`), the partition `auto` where this Controller does not
        place calls (`partition_auto_unavailable`, `FAILED_PRECONDITION`), a partition that is
        not one Slurm partition name (`invalid_partition`) and a job name that is not 1-64 letters, digits, `.`,
        `_` or `-` after the `nest-` prefix (`invalid_job_name`), a Python version
        that is not a major.minor such as `3.14` (`invalid_python_version`), a
        malformed function name (`invalid_function_name`, see [`function_name`]), and an
        explicit GPU type this Controller cannot enforce (see `_check_gpu_type`), before
        anything is authorized or recorded.
        """
        if request.memory:
            try:
                call_memory_mb(request.memory)
            except ValueError as exc:
                context.set_trailing_metadata(((ERROR_KIND_METADATA, "invalid_memory"),))
                context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    _status_details(f"{exc}; nothing was submitted [invalid_memory]"),
                )
        if request.time:
            try:
                check_call_time(request.time)
            except ValueError as exc:
                context.set_trailing_metadata(((ERROR_KIND_METADATA, "invalid_time"),))
                context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    _status_details(f"{exc}; nothing was submitted [invalid_time]"),
                )
        if request.partition == AUTO_PARTITION and not self._partition_auto():
            # `auto` is the automatic-placement request (partition_auto), which this
            # Controller does not advertise. Never read it as a literal name, which
            # would run the call on a partition that happens to be called `auto` (a
            # default may be). An unset partition still runs on the default,
            # whatever its name.
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "partition_auto_unavailable"),))
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                _status_details(
                    "partition='auto' asks the Controller to place the call itself, which "
                    "this Controller does not do; name a partition or leave it unset; "
                    "nothing was submitted [partition_auto_unavailable]"
                ),
            )
        if request.partition:
            try:
                check_call_partition(request.partition)
            except ValueError as exc:
                context.set_trailing_metadata(((ERROR_KIND_METADATA, "invalid_partition"),))
                context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    _status_details(f"{exc}; nothing was submitted [invalid_partition]"),
                )
        if request.job_name:
            try:
                check_call_job_name(request.job_name)
            except ValueError as exc:
                context.set_trailing_metadata(((ERROR_KIND_METADATA, "invalid_job_name"),))
                context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    _status_details(f"{exc}; nothing was submitted [invalid_job_name]"),
                )
        if request.python_version and not nest_python.is_version(request.python_version):
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "invalid_python_version"),))
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                _status_details(
                    f"Invalid Python version {request.python_version!r}, expected a "
                    "major.minor such as 3.14; nothing was submitted [invalid_python_version]"
                ),
            )
        if request.HasField("function") and not (
            nest_function.is_module(request.function.module)
            and nest_function.is_qualname(request.function.qualname)
        ):
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "invalid_function_name"),))
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                _status_details(
                    "Invalid function name: the module and qualname must each be at most "
                    f"{nest_function.MAX_LENGTH} characters of dotted Python identifiers; "
                    "nothing was submitted [invalid_function_name]"
                ),
            )
        if request.gpu_type:
            self._check_gpu_type(request, context)
        ExecutionService._validate_slurm(request, context)
        if request.HasField("environment"):
            env = request.environment

            if not env.pyproject_toml or not env.uv_lock:
                context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    "Environment requires pyproject.toml and uv.lock",
                )

            logger.debug(
                "Environment received pyproject_bytes=%s lock_bytes=%s",
                len(env.pyproject_toml),
                len(env.uv_lock),
            )

        if request.gpu < 0 or request.cpu < 0 or request.nodes < 0:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "Resource counts cannot be negative",
            )

        if request.HasField("source"):
            # Checked in full before anything is authorized, recorded, staged or
            # deserialized; the worker checks it again before extracting it.
            try:
                verified = verify_source(
                    request.source.archive, request.source.digest, request.source.python_paths
                )
            except InvalidSourceError as exc:
                context.set_trailing_metadata(((ERROR_KIND_METADATA, "invalid_source"),))
                context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    _status_details(f"{exc}; nothing was run [invalid_source]"),
                )
                raise AssertionError("context.abort raises") from None
            logger.info(
                "Source received digest=%s files=%s bytes=%s archive_bytes=%s",
                verified.digest,
                verified.files,
                verified.size,
                len(request.source.archive),
            )

    def _gpu_type_inventory(self) -> PlatformCapabilities | None:
        """
        The served Platform's GPU type inventory when explicit GPU types can be
        enforced: calls are admitted through the Execution Registry on Slurm and the
        operator configured `<prefix>GPU_TYPES` (or `_FILE`). `None` otherwise.
        """
        if not self._registry_platform():
            return None
        assert self.admission is not None
        return self.admission.profile.gpu_types

    def _partition_auto(self) -> bool:
        """
        Whether this Controller places `partition="auto"` calls itself (E09): it
        admits through the Execution Registry on Slurm, against a verified capability
        inventory of one CPU architecture. Each Project still needs the operator's
        `partition_auto` grant for its Slurm account (see
        [`admission.RegistryAdmission`]).
        """
        inventory = self._gpu_type_inventory()
        return inventory is not None and inventory.architecture is not None

    def _check_gpu_type(self, request, context) -> None:
        """
        Checks an explicit GPU type (`ExecuteRequest.gpu_type`) before anything is
        authorized or recorded: `invalid_gpu_type` (`INVALID_ARGUMENT`) for a value
        that is not a GPU type name, and `gpu_type_unsupported`
        (`FAILED_PRECONDITION`) when this Controller has no inventory to enforce it
        against (see `_gpu_type_inventory`), so it fails closed rather than run the
        call on untyped GPUs. Both are Platform-wide, so they reveal nothing about
        grants. Admission checks the rest against the inventory and the Project's
        grants (see [`admission.RegistryAdmission`]).
        """
        try:
            gpu_type = parse_gpu_type(request.gpu_type)
        except GpuTypeError as exc:
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "invalid_gpu_type"),))
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                _status_details(f"{exc}; nothing was submitted [invalid_gpu_type]"),
            )
            raise AssertionError("context.abort raises") from None
        if self._gpu_type_inventory() is None:
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "gpu_type_unsupported"),))
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                _status_details(
                    f"gpu_type={gpu_type!r} cannot be honored: this Controller has no verified "
                    "GPU capability inventory for its Platform. Omit gpu_type or ask the "
                    "operator to publish one; nothing was submitted [gpu_type_unsupported]"
                ),
            )
            raise AssertionError("context.abort raises")

    def _check_shape(self, request, context, mode: str) -> None:
        """
        Refuses a call this Platform could never start (more GPUs than one job can
        hold, more CPUs than a node has, more nodes than the partition), from the
        Platform's site values, before anything is authorized or recorded; and a
        distributed call without Slurm, or with no `memory` on a Platform without
        `MEMORY_PER_GPU` (`FAILED_PRECONDITION`, `shape_memory_unset`), and a call
        with GPUs on a CPU-only Platform (`FAILED_PRECONDITION`,
        `platform_has_no_gpu`).
        """
        if mode != "slurm":
            if request.nodes > 0:
                context.set_trailing_metadata(((ERROR_KIND_METADATA, "distributed_unavailable"),))
                context.abort(
                    grpc.StatusCode.FAILED_PRECONDITION,
                    "Distributed calls (nodes=) run only on a Slurm Platform; nothing was run "
                    "[distributed_unavailable]",
                )
            return
        policy = getattr(getattr(self.slurm_backend, "config", None), "shape", None)
        self._refuse_gpus_without_gpus(context, self.slurm_backend, request.gpu)
        if request.partition:
            # Admission checks a selected partition's shape after authorization, so
            # an unauthorized caller can't tell listed partitions from others here.
            return
        if not isinstance(policy, JobShapePolicy):
            return  # No backend (_require_slurm_backend refuses it) or no site values
        if (
            self.admission is not None
            and request.gpu == 0
            and policy.cpu_partition is not None
            and not policy.gpu_free
        ):
            # Registry admission routes it to the CPU partition and checks that
            # one's shape. The legacy path never routes: it runs on the default
            # partition, so its shape is checked here as for any other call.
            return
        try:
            check_worker_shape(
                worker_shape(
                    request.gpu, request.cpu, request.nodes, policy, _request_memory_mb(request)
                ),
                policy,
            )
        except InvalidShapeError as exc:
            # A Platform not configured for distributed calls is the operator's to fix.
            code = (
                grpc.StatusCode.FAILED_PRECONDITION
                if isinstance(exc, ShapeMemoryUnsetError)
                else grpc.StatusCode.INVALID_ARGUMENT
            )
            context.set_trailing_metadata(((ERROR_KIND_METADATA, exc.reason),))
            context.abort(
                code,
                _status_details(f"{exc}; nothing was submitted [{exc.reason}]"),
            )

    @staticmethod
    def _refuse_gpus_without_gpus(context, backend, gpu: int) -> None:
        """
        Refuses `gpu` above 0 on a CPU-only Platform (`platform_has_no_gpu`,
        `FAILED_PRECONDITION`), whatever partition the call names: every one is
        GPU-less. Before any GPU limit or cap is read, and before anything is
        recorded.
        """
        config = getattr(backend, "config", None)
        policy = getattr(config, "shape", None)
        if gpu <= 0 or not isinstance(policy, JobShapePolicy) or not policy.no_gpus:
            return
        refusal = no_gpu_refusal(getattr(config, "platform_id", "") or "this Platform", gpu)
        context.set_trailing_metadata(((ERROR_KIND_METADATA, refusal.reason),))
        context.abort(refusal.code, _status_details(f"{refusal} [{refusal.reason}]"))

    def _check_cpu_only_legacy(self, request, context, backend) -> None:
        """
        On the legacy Slurm path, which has no partition selection, refuses a
        CPU-only call whose job would hold the worker's default GPU unless the
        Platform allows it (`CPU_ONLY_ON_GPU_PARTITION=hold_gpu`), as admission does:
        only a default partition that is the Platform's `CPU_PARTITION` holds none.
        """
        policy = getattr(getattr(backend, "config", None), "shape", None)
        if (
            request.gpu > 0
            or not isinstance(policy, JobShapePolicy)
            or policy.gpu_free
            or policy.cpu_only_on_gpu_partition == "hold_gpu"
        ):
            return
        hint = (
            f"its CPU partition {policy.cpu_partition!r} needs the Execution Registry "
            "(NEST_EXECUTOR=slurm with a database)"
            if policy.cpu_partition is not None
            else "set gpu=1 to use the GPU, or ask the operator to set CPU_PARTITION or "
            "CPU_ONLY_ON_GPU_PARTITION=hold_gpu"
        )
        context.set_trailing_metadata(((ERROR_KIND_METADATA, "cpu_only_on_gpu_partition"),))
        context.abort(
            grpc.StatusCode.FAILED_PRECONDITION,
            _status_details(
                f"This call asks for no GPU (gpu=0), but on the Platform's partition its job "
                f"would still hold one (the worker's default GPU); {hint}. Nothing was "
                "submitted [cpu_only_on_gpu_partition]"
            ),
        )

    @_logged_rpc
    def Execute(self, request, context):
        """
        Executes a serialized call locally or through the configured Slurm backend.

        Selects Slurm only when `NEST_EXECUTOR` is `slurm`; all other values use a
        local subprocess. Slurm execution prepares any supplied environment before
        submitting the worker once and waits for its result (600 seconds by default).
        The request's `gpu` and `cpu` counts are forwarded to both the environment
        build and the worker job; a count of `0` omits the corresponding `sbatch` flag.
        A request `time` is the worker job's `sbatch --time` (bounded by
        `NEST_LIMIT_WALLTIME` under admission limits); unset uses the Platform's
        `NEST_SLURM_TIME`. The environment build keeps its own limit, and the wait
        for the result stays bounded by `NEST_RESULT_TIMEOUT` whatever the job's
        time: a longer job keeps running after this call times out. A request
        `memory` is the worker job's `sbatch --mem` per node (bounded by
        `NEST_LIMIT_MEMORY_PER_NODE` under admission limits), in place of the
        Platform's `MEMORY_PER_GPU`; the environment build keeps its own. A request
        `job_name` is the worker job's `sbatch --job-name`, always with the `nest-`
        prefix (see [`config.slurm_job_name`]); unset keeps `nest-worker`. The local
        executor ignores all three.

        Args:
            request (`execution_pb2.ExecuteRequest`): Serialized call, resource counts,
                and optional environment files.
            context (`grpc.ServicerContext`): RPC context used to abort with
                `INVALID_ARGUMENT` for empty environment files or negative resource
                counts, `FAILED_PRECONDITION` for an absent Slurm backend, and the
                status of each [`errors.InfrastructureError`] with its kind in the
                `nest-error-kind` trailing metadata.

        Returns:
            `execution_pb2.ExecuteResponse`: Serialized return value or worker error record.

        With session authentication, the call needs a Nest CLI session
        (`UNAUTHENTICATED` otherwise) and the `run.submit` permission in the Project
        named by `x-nest-project-id` (`INVALID_ARGUMENT` when absent, `NOT_FOUND`
        when the caller is not a member, `PERMISSION_DENIED` when the role or the
        Provider refuses it). A Slurm execution also needs the served Platform to
        be eligible for the Project (`NOT_FOUND` otherwise). See
        [`authz.ExecutionAccess`].

        A distributed call (`nodes` above 0) is refused with `FAILED_PRECONDITION`
        (`distributed_rpc_required`): it arrives only through `ExecuteDistributed`.
        """
        return self._execute(request, context, "Execute")

    @_logged_rpc
    def ExecuteDistributed(self, request, context):
        """
        `Execute` for a distributed call: authorized, admitted, shape-checked and
        audited exactly as `Execute`, and needs `nodes` of at least 1
        (`INVALID_ARGUMENT` otherwise).

        A separate RPC, so a Controller that predates distributed calls answers
        `UNIMPLEMENTED` instead of silently dropping `nodes` and running one process.
        """
        return self._execute(request, context, "ExecuteDistributed")

    def _check_distributed_rpc(self, request, context, rpc: str) -> None:
        """
        Refuses `nodes` that does not match the RPC: a distributed RPC needs `nodes`
        of at least 1, and `Execute`/`SubmitExecution` refuse any `nodes` above 0.
        Checked before anything is authorized or recorded.
        """
        if rpc in DISTRIBUTED_RPCS:
            if request.nodes < 1:
                context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    f"{rpc} needs nodes of at least 1; send a single-process call with "
                    f"{DISTRIBUTED_RPCS[rpc]}",
                )
            return
        if request.nodes > 0:
            distributed = next(name for name, base in DISTRIBUTED_RPCS.items() if base == rpc)
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "distributed_rpc_required"),))
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"{rpc} does not run distributed calls (nodes={request.nodes}); they go "
                f"through {distributed}. Upgrade the Nest SDK; nothing was run "
                "[distributed_rpc_required]",
            )

    def _execute(self, request, context, rpc: str):
        """`Execute` and `ExecuteDistributed`; `rpc` names the one called."""
        principal = self._authenticate(context, rpc)
        self._validate_execute(request, context)
        self._check_distributed_rpc(request, context, rpc)

        mode = self.executor or load_executor()
        logger.info(
            "Execution received rpc=%s executor=%s gpu=%s cpu=%s nodes=%s time=%s memory=%s "
            "partition=%s job_name=%s payload_bytes=%s",
            rpc,
            mode,
            request.gpu,
            request.cpu,
            request.nodes,
            request.time or None,
            request.memory or None,
            request.partition or None,
            request.job_name or None,
            len(request.payload),
        )
        registry = mode == "slurm" and self.admission is not None
        if request.partition and not registry:
            # Only registry admission can check a partition against the Platform's
            # policy and the Project's entitlement; it is never silently dropped.
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "partition_unavailable"),))
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "This Controller selects partitions only with the Execution Registry "
                "(NEST_EXECUTOR=slurm with a database); nothing was run [partition_unavailable]",
            )
        if _request_slurm(request) and not registry:
            # Only registry admission resolves, records and enforces them; never
            # silently dropped on the legacy path or the local executor.
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "slurm_options_unavailable"),))
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "This Controller applies structured Slurm options only with the Execution "
                "Registry (NEST_EXECUTOR=slurm with a database); nothing was run "
                "[slurm_options_unavailable]",
            )
        if isinstance(principal, ServiceCaller) and not registry:
            # D10: a service principal runs only through registry admission, which
            # rechecks its grant with the attempt; never the legacy path or the
            # local executor in this process.
            self._refuse_service(
                context, self._service_access(), principal, "Execute", limited=True
            )
        self._check_shape(request, context, mode)
        if mode != "slurm" and self.access is not None and not self.local_execution:
            # Deserializing runs the caller's code inside the Controller, next to
            # its database and SSH credentials: never for a non-loopback listener
            # unless the operator opted in. Refused before authorization, so no
            # submission is recorded as allowed.
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "This Controller does not run calls in its own process (NEST_EXECUTOR=local "
                "on a non-loopback listener); nothing was run",
            )
        if not registry:
            assert not isinstance(principal, ServiceCaller)
            self._refuse_unsupported_authority(context, principal, rpc)
        # The Execution ID is fixed, authorized and recorded before any side
        # effect; the backend then uses it for the remote directory and worker.
        execution_id = new_execution_id()
        attribution = self._authorize_submit(
            context,
            principal,
            execution_id,
            {
                "rpc": rpc,
                "executor": mode,
                "gpu": request.gpu,
                "cpu": request.cpu,
                "nodes": request.nodes,
                "environment": request.HasField("environment"),
                "source": request.source.digest if request.HasField("source") else None,
                **({"time": request.time} if request.time else {}),
                **({"memory": request.memory} if request.memory else {}),
                **({"partition": request.partition} if request.partition else {}),
                **({"job_name": request.job_name} if request.job_name else {}),
                **({"slurm": _request_slurm(request).to_dict()} if _request_slurm(request) else {}),
            },
            # The registry's admission selects and authorizes the Platform itself.
            platform_bound=mode == "slurm" and self.admission is None,
        )

        if mode == "slurm" and self.admission is not None:
            self._require_slurm_backend(context)
            return self._execute_registry(request, context, principal, execution_id, attribution)

        if mode == "slurm":
            backend = self._require_slurm_backend(context)
            self._check_cpu_only_legacy(request, context, backend)
            self._require_legacy_authority(context, principal, attribution, execution_id)
            network = _network_metadata(backend)
            if network:
                # Before the work, so the SDK warns while it waits (#435).
                with contextlib.suppress(grpc.RpcError):
                    context.send_initial_metadata(network)
            job_dir = None
            if self.jobs is not None:
                try:
                    job_dir = backend.execution_dir(execution_id)
                except ValueError:
                    pass  # submit_payload reports it below, before any SSH command
            record = self._begin_record(
                context,
                "execution",
                execution_id,
                job_dir=job_dir,
                gpu=request.gpu,
                cpu=request.cpu,
                **attribution,
            )

            # What the answer to a failure may say about the submission.
            state, run_job = Submitted.NOTHING, None
            build = BuildProgress()

            def build_text(exc: Exception) -> str | None:
                """The text for a failure while the build's job may still run, unless Nest
                describes it itself."""
                if build.job_id is None or not build.may_be_running:
                    return None
                if isinstance(exc, InfrastructureError) and exc.kind in OWN_TEXT:
                    return None
                return f"{build_unknown_text(build.job_id)} Request ID: {current_request_id()}."

            def before_submit() -> None:
                nonlocal state
                state = Submitted.UNCERTAIN

            try:
                environment_id = None

                # Prepare Python environment
                if request.HasField("environment"):
                    env = request.environment
                    # Refused before the build when the worker cannot run the call.
                    if (
                        request.nodes > 0
                        or request.HasField("source")
                        or _custom_container(backend)
                    ):
                        backend.require_worker_features(
                            distributed=request.nodes > 0, source=request.HasField("source")
                        )
                    logger.info("Preparing Python environment")
                    state = Submitted.BUILD_ONLY

                    env_dir = backend.prepare_environment_bytes(
                        pyproject_toml=env.pyproject_toml,
                        uv_lock=env.uv_lock,
                        progress=build,
                    )

                    environment_id = env_dir.rsplit("/", 1)[-1]

                    logger.info("Environment ready environment_id=%s", environment_id)

                # Read before sbatch, so the record settles by the worker that ran.
                protocol = (
                    backend.worker_protocol()
                    if self.jobs is not None and record is not None
                    else None
                )

                # Submit worker with environment ID
                job_id, job_dir = backend.submit_payload(
                    request.payload,
                    gpu=request.gpu,
                    cpu=request.cpu,
                    environment_id=environment_id,
                    execution_id=execution_id,
                    time=request.time or None,
                    memory_mb=_request_memory_mb(request),
                    job_name=request.job_name or None,
                    nodes=request.nodes,
                    worker_protocol=protocol,
                    source=_staged_source(request),
                    python_version=_python_version(request),
                    before_submit=before_submit,
                )
                run_job = job_id

                logger.info("Worker submitted job_id=%s job_dir=%s", job_id, job_dir)
                if self.jobs is not None and record is not None:
                    self.jobs.submitted(record, job_id, job_dir)

                # Wait for the result
                result_bytes = backend.wait_result(job_id, job_dir)
                if self.jobs is not None and record is not None:
                    self._finish_completed(backend, record, job_dir, protocol)

                return execution_pb2.ExecuteResponse(result=result_bytes)

            except InfrastructureError as exc:
                logger.exception("Slurm execution failed kind=%s", exc.kind)
                self._fail_record(record, exc)
                _abort_infrastructure(
                    context,
                    exc,
                    named_id=execution_id,
                    state=state,
                    run_job=run_job,
                    text=build_text(exc),
                )
            except (RuntimeError, ValueError) as exc:
                logger.exception("Slurm execution failed")
                self._fail_record(record, exc)
                text = build_text(exc)
                if text is not None:
                    context.abort(grpc.StatusCode.INTERNAL, text)
                    raise AssertionError("context.abort raises") from None
                _abort_internal(context, state=state, run_job=run_job)

        # Original local executor. Like dependency files, a source archive is not
        # installed into the Controller's own process (that would run the caller's
        # code next to the Controller's state): the call imports what the
        # Controller's environment already has. Documented in source-packaging.md.
        if request.HasField("source"):
            logger.warning(
                "Local executor: the call's source archive (%s) is not used; the call "
                "imports the Controller's own environment",
                request.source.digest,
            )
        try:
            func, args, kwargs = cloudpickle.loads(request.payload)
        except (AttributeError, ImportError) as exc:
            logger.exception("Local executor: the call needs something that is not there")
            if isinstance(exc, ModuleNotFoundError):
                name, what, known = exc.name, "the module ", nest_function.is_module
            else:
                # What `from module import name` asked for; `name` is the module then.
                name = getattr(exc, "name_from", None) or getattr(exc, "name", None)
                what, known = "", nest_function.is_qualname
            needs = f"{what}{name!r}" if isinstance(name, str) and known(name) else "something"
            context.abort(
                grpc.StatusCode.UNKNOWN,
                f"The call needs {needs}, which this Controller's Python does not have; "
                "nothing was run",
            )
            raise AssertionError("context.abort raises") from None
        result = execute(func, *args, **kwargs)
        return execution_pb2.ExecuteResponse(result=cloudpickle.dumps(result))

    @_logged_rpc
    def GetJobStatus(self, request, context):
        """
        Returns the current or recorded Slurm state of a job.

        Args:
            request (`execution_pb2.JobStatusRequest`): Job operation parameters.
            context (`grpc.ServicerContext`): RPC context for reporting failures.
                Uses `FAILED_PRECONDITION` when the backend is absent, the status and
                kind of an [`errors.InfrastructureError`], and `INTERNAL` otherwise.

        Returns:
            `execution_pb2.JobStatusResponse`: The job operation response.

        With session authentication, the job must be recorded in a Project where
        the caller may `run.read`, on the served Platform, which must still be
        eligible for that Project; any other job is `NOT_FOUND`.
        """
        principal = self._authenticate_user(context, "GetJobStatus")
        backend = self._require_slurm_backend(context)
        record = self._authorize_job(context, principal, Action.RUN_READ, request.job_id)

        try:
            state = backend.status(request.job_id)
        except InfrastructureError as exc:
            logger.exception("Job status query failed job_id=%s", request.job_id)
            _abort_infrastructure(context, exc)
        except Exception:
            logger.exception("Job status query failed job_id=%s", request.job_id)
            _abort_internal(context)

        logger.debug("Job status job_id=%s state=%s", request.job_id, state)
        if record is not None and "attempt_id" in record and self.admission is not None:
            self.admission.observe(record, state)
        elif self.jobs is not None:
            self.jobs.observe(request.job_id, state)
        shown = shown_state(state)
        if shown != state:
            logger.warning("Job state not shown job_id=%s state=%r", request.job_id, state)
        return execution_pb2.JobStatusResponse(state=shown)

    @_logged_rpc
    def SubmitJob(self, request, context):
        """
        Submits a batch script through the Slurm backend.

        Each element of the request's `script_args` reaches the script verbatim as one
        argument after the script path. A `cpu` count of `0` omits `--cpus-per-task`, as
        `gpu` does for `--gpus-per-node`.

        Args:
            request (`execution_pb2.SubmitJobRequest`): Job operation parameters.
            context (`grpc.ServicerContext`): RPC context for reporting failures.
                Uses `INVALID_ARGUMENT` for a negative GPU or CPU count or a script
                argument containing a NUL byte, `FAILED_PRECONDITION` for an absent
                backend, a rejected submission, or, on a CPU-only Platform, a script
                whose directives ask for GPUs (`platform_has_no_gpu`) or use another
                option off the allowlist (`unsupported_batch_option`), and the status
                and kind of other
                [`errors.InfrastructureError`] failures, such as `UNKNOWN` with kind
                `submission_unknown` when SSH timed out during `sbatch`. Never resubmits.

        Returns:
            `execution_pb2.SubmitJobResponse`: The job operation response.

        With session authentication, the call is authorized as `Execute` is.
        """
        principal = self._authenticate_user(context, "SubmitJob")
        backend = self._require_slurm_backend(context)

        if request.gpu < 0 or request.cpu < 0:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "Resource counts cannot be negative",
            )
        if any("\0" in arg for arg in request.script_args):
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "Script arguments cannot contain NUL bytes",
            )
        options = (request.account, request.partition, request.time)
        if any("\0" in value for value in (request.workdir, request.script, *options)):
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "The batch job's directory, script and options cannot contain NUL bytes; "
                "nothing was submitted",
            )
        size = batch_command_bytes(request.workdir, request.script, request.script_args, options)
        if size > BATCH_COMMAND_LIMIT:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "The batch job's directory, script, options and arguments are too long "
                f"together ({size} bytes, at most {BATCH_COMMAND_LIMIT}); nothing was submitted",
            )
        self._refuse_gpus_without_gpus(context, backend, request.gpu)

        if self.admission is None:
            self._refuse_unsupported_authority(context, principal, "SubmitJob")
        execution_id = new_execution_id()
        attribution = self._authorize_submit(
            context,
            principal,
            execution_id,
            {
                "rpc": "SubmitJob",
                "gpu": request.gpu,
                "cpu": request.cpu,
                "partition": request.partition or None,
            },
            platform_bound=self.admission is None,
        )
        if self.admission is not None:
            return self._submit_job_registry(
                request, context, backend, principal, execution_id, attribution
            )
        self._require_legacy_authority(context, principal, attribution, execution_id)
        script = None
        policy = getattr(getattr(backend, "config", None), "shape", None)
        if isinstance(policy, JobShapePolicy) and policy.no_gpus:
            # Authorized, and before anything is recorded or submitted.
            try:
                script = checked_batch_script(
                    backend,
                    backend.config.platform_id or "this Platform",
                    request.workdir,
                    request.script,
                )
            except AdmissionRefusedError as exc:
                context.set_trailing_metadata(((ERROR_KIND_METADATA, exc.reason),))
                context.abort(exc.code, _status_details(f"{exc} [{exc.reason}]"))
        record = self._begin_record(
            context,
            "batch",
            execution_id,
            script=request.script,
            workdir=request.workdir,
            account=request.account or None,
            partition=request.partition or None,
            time_limit=request.time or None,
            gpu=request.gpu,
            cpu=request.cpu,
            **attribution,
        )
        try:
            job_id = backend.submit(
                workdir=request.workdir,
                script=request.script,
                gpu=request.gpu,
                cpu=request.cpu,
                account=request.account or None,
                partition=request.partition or None,
                time=request.time or None,
                script_args=tuple(request.script_args),
                script_bytes=script,
            )
        except RemoteCommandError as exc:
            logger.exception("Batch job submission failed script=%s", request.script)
            self._fail_record(record, exc)
            _abort_infrastructure(
                context,
                exc,
                grpc.StatusCode.FAILED_PRECONDITION,
                state=Submitted.UNCERTAIN,
                batch=True,
            )
        except InfrastructureError as exc:
            logger.exception(
                "Batch job submission failed script=%s kind=%s", request.script, exc.kind
            )
            self._fail_record(record, exc)
            _abort_infrastructure(context, exc, state=Submitted.UNCERTAIN)

        logger.info("Batch job submitted job_id=%s", job_id)
        if self.jobs is not None and record is not None:
            self.jobs.submitted(record, job_id)
        return execution_pb2.SubmitJobResponse(job_id=job_id)

    @_logged_rpc
    def CancelJob(self, request, context):
        """
        Requests cancellation of a Slurm job.

        Args:
            request (`execution_pb2.CancelJobRequest`): Job operation parameters.
            context (`grpc.ServicerContext`): RPC context for reporting failures.
                Uses `INVALID_ARGUMENT` for a nonpositive job ID,
                `FAILED_PRECONDITION` for an absent backend or a rejected cancellation,
                and the status and kind of other [`errors.InfrastructureError`] failures.

        Returns:
            `execution_pb2.CancelJobResponse`: The job operation response.

        With session authentication, only the job's submitter may cancel it, with
        `run.cancel` in its recorded Project, while the served Platform is still
        eligible for that Project; a job the caller cannot see is `NOT_FOUND`.
        """
        principal = self._authenticate_user(context, "CancelJob")
        backend = self._require_slurm_backend(context)

        if request.job_id <= 0:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "Invalid job ID",
            )
        self._authorize_job(context, principal, Action.RUN_CANCEL, request.job_id)

        try:
            backend.cancel(request.job_id)
        except RemoteCommandError as exc:
            logger.exception("Job cancellation failed job_id=%s", request.job_id)
            _abort_infrastructure(context, exc, grpc.StatusCode.FAILED_PRECONDITION)
        except InfrastructureError as exc:
            logger.exception("Job cancellation failed job_id=%s kind=%s", request.job_id, exc.kind)
            _abort_infrastructure(context, exc)

        logger.info("Job cancellation requested job_id=%s", request.job_id)
        return execution_pb2.CancelJobResponse()

    @_logged_rpc
    def ListEligibleProjects(self, request, context):
        """
        Lists the caller's Projects this Controller would accept a submission from
        now, so the SDK can choose one when `NEST_PROJECT_ID` is unset (E07).

        Read-only and advisory: see [`authz.ExecutionAccess.eligible_projects`].
        Every `Execute` and `SubmitJob` is authorized again from scratch. Without
        session authentication the answer is empty with `projects_required` false,
        since no Project applies.

        Args:
            request (`execution_pb2.ListEligibleProjectsRequest`): Empty.
            context (`grpc.ServicerContext`): `UNAUTHENTICATED` without an accepted
                Nest session, `PERMISSION_DENIED` when its scopes may not read
                Projects, and `UNAVAILABLE` when the database cannot answer.

        Returns:
            `execution_pb2.ListEligibleProjectsResponse`: The eligible Projects.
        """
        principal = self._authenticate(context, "ListEligibleProjects")
        if self.access is None or principal is None:
            return execution_pb2.ListEligibleProjectsResponse(projects_required=False)
        access = self.access
        try:
            if isinstance(principal, ServiceCaller):
                caller = principal
                projects = self._guarded(context, lambda: access.service_eligible_projects(caller))
            else:
                user = principal
                projects = self._guarded(context, lambda: access.eligible_projects(user))
        except AccessDeniedError as exc:
            _abort_denied(context, exc, "Project")
            raise AssertionError("context.abort raises") from None
        logger.info("Eligible Projects listed count=%s", len(projects))
        return execution_pb2.ListEligibleProjectsResponse(
            projects=[
                execution_pb2.EligibleProject(id=str(p.id), name=p.name, role=p.role)
                for p in projects
            ],
            projects_required=True,
        )

    # Detached executions (C03/C04) ---------------------------------------------

    def _require_registry(self, context, rpc: str) -> RegistryAdmission:
        """The registry admission, or `FAILED_PRECONDITION` (`detached_unavailable`)."""
        if self.admission is None or (self.executor or load_executor()) != "slurm":
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "detached_unavailable"),))
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"{rpc} needs the Execution Registry (NEST_EXECUTOR=slurm and "
                "NEST_EXECUTION_REGISTRY=required) [detached_unavailable]",
            )
            raise AssertionError("context.abort raises")
        return self.admission

    @staticmethod
    def _execution_ref(request, context) -> str:
        execution_id = request.execution_id
        if not re.fullmatch(r"[0-9a-f]{32}", execution_id):
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "execution_id must be a Nest execution ID (32 lowercase hexadecimal characters)",
            )
        return execution_id

    def _authorize_execution(
        self,
        context,
        principal: Principal | ServiceCaller | None,
        action: Action,
        execution_id: str,
        *,
        audited: dict[str, object] | None = None,
        output: bool = False,
    ) -> dict:
        """
        Checks `run.read` or `run.cancel` on an execution; returns its record. The
        one check of every execution-scoped RPC (see
        [`authz.ExecutionAccess.authorize_execution`], which also records an
        allowed read when `audited` is given and checks `artifact.read_sensitive`
        when `output` is). A service principal is checked by
        [`authz.ExecutionAccess.authorize_service_run`] (D10), with the same
        `audited`; it reads only the executions it submitted, so its `run.read`
        grant also covers their output.
        """
        access, admission = self.access, self.admission
        assert access is not None and admission is not None and principal is not None
        record: dict | None = None

        def check():
            nonlocal record
            record = admission.registry.execution_owner(execution_id)
            if isinstance(principal, ServiceCaller):
                access.authorize_service_run(
                    principal, action, record, execution_id, audited=audited
                )
            else:
                access.authorize_execution(
                    principal, action, record, execution_id, audited=audited, output=output
                )

        try:
            self._guarded(context, check)
        except (AccessDeniedError, ServiceDeniedError) as exc:
            if isinstance(exc, ServiceDeniedError) and exc.reason == "provider_denied":
                context.set_trailing_metadata(((ERROR_KIND_METADATA, exc.reason),))
            _abort_denied(context, exc, "Execution")
        assert record is not None
        return record

    def _authorize_worker_log(
        self,
        context,
        principal: Principal | ServiceCaller | None,
        execution_id: str,
        *,
        audited: dict[str, object] | None = None,
        holds_output: bool = False,
    ) -> dict:
        """
        Checks a read of an execution's worker job log (#287); returns its record.
        With `holds_output` (an attempt from before the safe worker log), the caller
        also needs the output's permission (`PERMISSION_DENIED` `role`).
        An active `platform_admin` with any role in the execution's Project reads
        it (#430, [`authz.ExecutionAccess.authorize_platform_log`]); anyone else
        who may open the execution is `PERMISSION_DENIED`
        `platform_admin_required`, and a non-member `NOT_FOUND`. A service
        principal is never a platform administrator.
        """
        access, admission = self.access, self.admission
        assert access is not None and admission is not None and principal is not None
        message = "Only a Platform administrator reads an execution's worker job log"

        def refuse() -> None:
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "platform_admin_required"),))
            context.abort(grpc.StatusCode.PERMISSION_DENIED, f"{message} [platform_admin_required]")

        if isinstance(principal, ServiceCaller):
            self._authorize_execution(context, principal, Action.RUN_READ, execution_id)
            refuse()
            raise AssertionError("context.abort raises")  # noqa: TRY004
        user = principal
        record: dict | None = None

        def check() -> None:
            nonlocal record
            record = admission.registry.execution_owner(execution_id)
            access.authorize_platform_log(
                user,
                record,
                execution_id,
                read="worker_log",
                audited=audited,
                holds_output=holds_output,
            )

        try:
            self._guarded(context, check)
        except AccessDeniedError as exc:
            if exc.reason == "platform_admin_required":
                refuse()
            _abort_denied(context, exc, "Execution")
        assert record is not None
        return record

    @staticmethod
    def _owner(principal: Principal | ServiceCaller) -> dict:
        """The registry owner arguments of a caller: a User or a service principal."""
        if isinstance(principal, ServiceCaller):
            return {
                "owner_user_id": None,
                "owner_service_principal_id": principal.service_principal_id,
            }
        return {"owner_user_id": principal.user_id}

    def _latest(self, context, record: dict):
        """The execution and its latest attempt, within the record's Project."""
        admission = self.admission
        assert admission is not None
        project_id = record["project_id"]
        execution_id = record["execution_id"]

        def load():
            execution = admission.registry.get(execution_id, project_id=project_id)
            attempts = admission.registry.attempts(execution_id, project_id=project_id)
            return execution, (attempts[-1] if attempts else None)

        return self._guarded(context, load)

    def _observed_status(
        self,
        context,
        record: dict,
        *,
        exit_code: bool = True,
        operator: Callable[[], bool] = lambda: False,
    ) -> execution_pb2.ExecutionStatus:
        """
        The execution's state, refreshed from Slurm through this Controller's own
        channel (see [`detached.observed_status`]); a database failure is
        `UNAVAILABLE`.
        """
        admission = self.admission
        assert admission is not None
        return self._guarded(
            context,
            lambda: observed_status(admission, record, exit_code=exit_code, operator=operator),
        )

    def _repeated_submission(self, context, principal, attribution, submission):
        """
        The current state of the execution this caller already registered under the
        submission's idempotency key, or `None` when the key is new (or registered
        no attempt yet). A different request under the key is `idempotency_conflict`.
        """
        admission = self.admission
        assert admission is not None and principal is not None
        key = submission.idempotency_key
        assert key is not None
        owner = self._owner(principal)
        existing = self._guarded(
            context,
            lambda: admission.registry.find_by_key(
                attribution["project_id"], idempotency_key=key, **owner
            ),
        )
        if existing is None:
            return None
        if existing.request_digest != request_digest(
            submission.kind, submission.requested_options()
        ):
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "idempotency_conflict"),))
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"{IDEMPOTENCY_METADATA} was already used for a different request in this "
                "Project; nothing was submitted [idempotency_conflict]",
            )
        record = self._guarded(
            context, lambda: admission.registry.execution_owner(existing.execution_id)
        )
        if record is None or record.get("attempt_id") is None:
            return None  # Registered without an attempt: admission continues it.
        logger.info("Detached submission repeated execution_id=%s", existing.execution_id)
        context.set_trailing_metadata(((EXECUTION_ID_METADATA, existing.execution_id),))
        return self._status_for(context, principal, record)

    @_logged_rpc
    def SubmitExecution(self, request, context):
        """
        Durably accepts a serialized call and returns its stable Nest execution ID
        without waiting for it to run (C03).

        Authorized and admitted exactly as a registry-backed `Execute` (the same
        `run.submit`, Platform, account and authority resolution, admission limits
        and atomic reservation, committed before anything irreversible). The reply
        (`ACCEPTED`, state `PREPARING`) is sent once that is durable; the
        environment build, staging and `sbatch` then run on this Controller's
        [`detached.DetachedRunner`], whatever the client does next. Query the
        execution with `GetExecution`, fetch its result with `GetExecutionResult`
        and cancel it with `CancelExecution`.

        The call needs `x-nest-idempotency-key` (`INVALID_ARGUMENT` otherwise). A
        repeat with the same key and request answers the same execution in its
        current state and never starts another attempt, so a retry after a lost
        reply is safe; the same key with another request is refused
        (`idempotency_conflict`). `FAILED_PRECONDITION` (`detached_unavailable`)
        without the Execution Registry; `RESOURCE_EXHAUSTED`
        (`limit_detached_preparations`) when every preparation slot is busy, with
        nothing registered. A distributed call (`nodes` above 0) is refused with
        `FAILED_PRECONDITION` (`distributed_rpc_required`): it arrives only through
        `SubmitDistributed`.
        """
        return self._submit_execution(request, context, "SubmitExecution")

    @_logged_rpc
    def SubmitDistributed(self, request, context):
        """
        `SubmitExecution` for a distributed call: authorized, admitted,
        shape-checked and audited exactly as `SubmitExecution`, with the same
        idempotency, and needs `nodes` of at least 1 (`INVALID_ARGUMENT` otherwise).

        A separate RPC, so a Controller that predates distributed calls answers
        `UNIMPLEMENTED` instead of silently dropping `nodes` and running one process.
        """
        return self._submit_execution(request, context, "SubmitDistributed")

    def _submit_execution(self, request, context, rpc: str):
        """`SubmitExecution` and `SubmitDistributed`; `rpc` names the one called."""
        principal = self._authenticate(context, rpc)
        self._validate_execute(request, context)
        self._check_distributed_rpc(request, context, rpc)
        admission_service = self._require_registry(context, rpc)
        self._require_slurm_backend(context)
        self._check_shape(request, context, "slurm")
        runner = self.detached
        if runner is None:
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "detached_unavailable"),))
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "This Controller does not run detached executions [detached_unavailable]",
            )
            raise AssertionError("context.abort raises")
        submission = self._execution_submission(request, context, detached=True)
        if submission.idempotency_key is None:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"{rpc} needs {IDEMPOTENCY_METADATA}, so a retried call never submits twice",
            )
        execution_id = new_execution_id()
        attribution = self._authorize_submit(
            context,
            principal,
            execution_id,
            {
                "rpc": rpc,
                "executor": "slurm",
                "gpu": request.gpu,
                "cpu": request.cpu,
                "nodes": request.nodes,
                "environment": request.HasField("environment"),
                "source": request.source.digest if request.HasField("source") else None,
                **({"time": request.time} if request.time else {}),
                **({"memory": request.memory} if request.memory else {}),
                **({"partition": request.partition} if request.partition else {}),
                **({"job_name": request.job_name} if request.job_name else {}),
                **({"slurm": _request_slurm(request).to_dict()} if _request_slurm(request) else {}),
            },
        )
        # A repeat of an accepted submission is answered before any capacity check:
        # a busy Controller must never refuse a lost-reply retry as "not submitted".
        repeated = self._repeated_submission(context, principal, attribution, submission)
        if repeated is not None:
            return repeated
        packages = self._package_run(request, principal)
        if packages is not None:
            return self._submit_with_packages(
                request, context, principal, attribution, submission, execution_id, packages
            )
        self._reserve_detached(context)
        handed_off = False
        slot: BuildSlot | None = None
        try:
            slot = self._environment_slot(context, request)
            admission, repeated = self._admit_detached(
                context, principal, attribution, submission, execution_id
            )
            if admission is None:
                return repeated
            build_slot = slot
            self._start_detached(
                context,
                admission,
                lambda: self._run_detached(request, admission_service, admission, build_slot),
            )
            handed_off = True
            return self._accepted(context, admission)
        finally:
            if not handed_off:
                if slot is not None:
                    slot.release()
                runner.release()

    def _admit_detached(self, context, principal, attribution, submission, execution_id):
        """[`controller.ExecutionService._admit`] for a detached call: the admission and
        `None`, or `None` and the status of the submission that this one repeats."""
        admission_service = self.admission
        assert admission_service is not None
        try:
            return self._admit(context, principal, attribution, submission, execution_id), None
        except DuplicateSubmissionError as exc:
            repeated = exc.execution.execution_id
            logger.info("Detached submission repeated execution_id=%s", repeated)
            context.set_trailing_metadata(((EXECUTION_ID_METADATA, repeated),))
            record = self._guarded(
                context, lambda: admission_service.registry.execution_owner(repeated)
            )
            return None, self._status_for(context, principal, record)
        except _ConcurrentRepeatError:
            repeated_status = self._repeated_submission(context, principal, attribution, submission)
            if repeated_status is None:  # pragma: no cover - the winner has an attempt
                context.abort(
                    grpc.StatusCode.ABORTED,
                    "The same submission is being admitted concurrently; retry with the "
                    "same key [attempt_in_flight]",
                )
            return None, repeated_status

    def _start_detached(self, context, admission, task: Callable[[], None]) -> None:
        """Runs an admitted detached call's preparation on its reserved thread."""
        assert self.detached is not None and self.admission is not None
        try:
            self.detached.run(task)
        except RuntimeError:
            # Shutting down: nothing was staged, so this is a known failure.
            self.admission.failed(
                admission,
                _StoppedBeforeSubmissionError("The Controller is stopping; nothing was submitted"),
                submitted=False,
            )
            context.abort(
                grpc.StatusCode.UNAVAILABLE,
                "The Controller is stopping; nothing was submitted",
            )

    @staticmethod
    def _accepted(context, admission):
        logger.info("Detached execution accepted execution_id=%s", admission.execution_id)
        context.set_trailing_metadata(
            (
                (EXECUTION_ID_METADATA, admission.execution_id),
                *_network_metadata(admission.backend),
            )
        )
        return execution_status(admission.execution, admission.attempt, "recorded")

    def _reserve_detached(self, context) -> None:
        """Reserves a preparation thread, or aborts the call when all are busy."""
        runner = self.detached
        assert runner is not None
        if runner.reserve():
            return
        context.set_trailing_metadata(((ERROR_KIND_METADATA, "limit_detached_preparations"),))
        context.abort(
            grpc.StatusCode.RESOURCE_EXHAUSTED,
            f"This Controller is already preparing {runner.capacity} detached executions; "
            "nothing was submitted, retry shortly [limit_detached_preparations]",
        )
        raise AssertionError("context.abort raises")

    def _submit_with_packages(
        self,
        request,
        context,
        principal,
        attribution,
        submission,
        execution_id,
        packages: PackageRun,
    ):
        """
        A detached call on a Platform with a wheel store. With a ready environment it takes
        a preparation thread as on any Platform. Otherwise it waits without one, however
        many are busy.
        """
        admission_service, runner, runs = self.admission, self.detached, self.packages
        assert admission_service is not None and runner is not None and runs is not None
        reserved = handed_off = False
        try:
            self._authorize_login_node(context, principal, attribution, submission, execution_id)
            self._check_packages(context, packages, submission)
            if packages.ready:
                self._reserve_detached(context)
                reserved = True
            admission, repeated = self._admit_detached(
                context, principal, attribution, submission, execution_id
            )
            if admission is None:
                return repeated
            try:
                packages.admitted(admission, principal)
            except (PackageError, ValueError) as exc:
                logger.exception("A detached call could not wait for its packages")
                admission_service.failed(admission, exc, submitted=False)
                if isinstance(exc, PackageError):
                    _abort_infrastructure(context, exc, execution_id=admission.execution_id)
                _abort_internal(context, state=admission_service.submitted_state(admission))

            def prepare(slot: BuildSlot, failure: Exception | None = None) -> None:
                self._run_detached(request, admission_service, admission, slot, packages, failure)

            if packages.ready:
                self._start_detached(context, admission, lambda: prepare(BuildSlot(None)))
            else:
                runs.enqueue(packages, prepare, lambda exc: prepare(BuildSlot(None), exc))
                if reserved:
                    runner.release()
            handed_off = True
            return self._accepted(context, admission)
        finally:
            if not handed_off:
                packages.leave()
                if reserved:
                    runner.release()

    @_logged_rpc
    def GetCapabilities(self, request, context):
        """
        Lists the request features this Controller honors
        ([`errors.REQUEST_FEATURES`]), so the SDK never sends a field such as
        `time` or `nodes` to a Controller that would silently drop it. A Controller
        older than this RPC answers `UNIMPLEMENTED`. `gpu_type/v1` is listed only
        when explicit GPU types can be enforced (see `_gpu_type_inventory`), and
        `partition_auto` only when calls can be placed automatically (see
        `_partition_auto`).

        `platform` names the Platform calls run on when they are admitted through
        the Execution Registry (the SDK keys a saved partition choice by it), and
        is empty otherwise. Nothing about the caller or a Project is revealed, but
        with session authentication it still needs a Nest CLI session
        (`UNAUTHENTICATED` otherwise) and counts against the caller's rate limit.
        A service principal may call it, without a grant, where the operator
        enabled service execution (D10), so its SDK can send `time`; elsewhere it
        is refused as on every other RPC.
        """
        self._authenticate(context, "GetCapabilities")
        features = set(REQUEST_FEATURES)
        if self._gpu_type_inventory() is not None:
            features.add(GPU_TYPE_CAPABILITY)
        if self._partition_auto():
            features.add("partition_auto")
        return execution_pb2.Capabilities(
            features=sorted(features), platform=self._registry_platform()
        )

    def _registry_platform(self) -> str:
        """The served Platform's slug when calls are admitted through the registry, else ``""``."""
        if self.admission is None or (self.executor or load_executor()) != "slurm":
            return ""
        return self.admission.profile.id

    @_logged_rpc
    def ListPartitions(self, request, context):
        """
        Lists the Slurm partitions a call may select on this Controller's Platform:
        its default partition, then those the operator lists in `<prefix>PARTITIONS`,
        each with its job-shape ceilings and whether the `x-nest-project-id`
        Project may select it (the default always; a listed one when one of the
        Project's active Slurm accounts on the Platform, usable in its SSH mode, is
        entitled to it, see `nest-db account allow-partition`). For `nest
        partitions list`.

        Read-only and advisory: a call is admitted again from scratch, against the
        account it resolves to. A User needs `run.read` in the Project and the
        Platform's grant, exactly as `ListExecutions`; a service principal, which
        never selects a partition, is refused. It needs the Execution Registry
        (`FAILED_PRECONDITION`, `detached_unavailable`, otherwise), the only path
        that selects a partition.
        """
        principal = self._authenticate_user(context, "ListPartitions")
        admission = self._require_registry(context, "ListPartitions")
        access = self.access
        assert access is not None and principal is not None
        try:
            project_id = access.project_of(context.invocation_metadata())
        except ProjectRequiredError as exc:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
            raise AssertionError("context.abort raises") from None
        try:
            self._guarded(
                context, lambda: access.authorize_list(principal, project_id, read="partitions")
            )
        except AccessDeniedError as exc:
            _abort_denied(context, exc, "Project")
        assert access.platform_id is not None
        platform_id = access.platform_id
        profile = admission.profile
        mapping = self._guarded(
            context, lambda: admission.accounts.store.mapping(project_id, platform_id)
        )
        entitled = {
            name
            for link in mapping.links
            if link.account.active and profile.ssh_mode in link.modes
            for name in link.partitions
        }
        policies = [profile.partition_policy(profile.partition), *profile.partitions]
        partitions = []
        for policy in policies:
            assert policy is not None
            shape = policy.shape
            default = policy.name == profile.partition
            partitions.append(
                execution_pb2.PartitionInfo(
                    name=policy.name,
                    is_default=default,
                    entitled=default or policy.name in entitled,
                    cpus_per_node=shape.cpus_per_node or 0,
                    max_gpus=shape.max_gpus or 0,
                    max_nodes=shape.max_nodes or 0,
                    max_time=policy.max_time or "",
                )
            )
        logger.info(
            "Partitions listed project_id=%s count=%s entitled=%s",
            project_id,
            len(partitions),
            sum(p.entitled for p in partitions),
        )
        return execution_pb2.ListPartitionsResponse(platform=profile.id, partitions=partitions)

    @_logged_rpc
    def ListGpuTypes(self, request, context):
        """
        Lists the GPU types the `x-nest-project-id` Project may require on this
        Controller's Platform: each `(partition, type)` pair the operator's
        inventory offers and one of the Project's active Slurm accounts on the
        Platform, usable in its SSH mode, is granted (`nest-db account
        allow-gpu-type`), with the partition's architecture, the type's GPUs per
        node, the operator's per-type caps and the Project's live use. For `nest
        gpu-types list`.

        Deny by default, like admission: types or partitions the Project is not
        granted are never listed, so it learns nothing else about the inventory.
        Read-only and advisory: a call is admitted again from scratch. Authorized
        like `ListPartitions` (`run.read` in the Project and the Platform's grant;
        a service principal is refused). Without an inventory it is
        `FAILED_PRECONDITION` (`gpu_type_unsupported`).
        """
        principal = self._authenticate_user(context, "ListGpuTypes")
        admission = self._require_registry(context, "ListGpuTypes")
        access = self.access
        assert access is not None and principal is not None
        try:
            project_id = access.project_of(context.invocation_metadata())
        except ProjectRequiredError as exc:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
            raise AssertionError("context.abort raises") from None
        try:
            self._guarded(
                context, lambda: access.authorize_list(principal, project_id, read="gpu_types")
            )
        except AccessDeniedError as exc:
            _abort_denied(context, exc, "Project")
        inventory = self._gpu_type_inventory()
        if inventory is None:
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "gpu_type_unsupported"),))
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                _status_details(
                    "This Controller enforces no GPU types: its Platform has no verified GPU "
                    "capability inventory [gpu_type_unsupported]"
                ),
            )
            raise AssertionError("context.abort raises")
        assert access.platform_id is not None
        platform_id = access.platform_id
        profile = admission.profile
        mapping = self._guarded(
            context, lambda: admission.accounts.store.mapping(project_id, platform_id)
        )
        granted = {
            pair
            for link in mapping.links
            if link.account.active and profile.ssh_mode in link.modes
            for pair in link.gpu_types
        }
        usage = self._guarded(
            context, lambda: admission.registry.gpu_type_usage(project_id, platform_id)
        )
        listed_types = {name for p in inventory.partitions for name, _ in p.gpu_types}
        caps = {
            name: cap
            for name in sorted(listed_types)
            if (cap := admission.gpu_type_cap(name)) is not None
        }
        # What admission counts against each cap, unattributed GPUs included.
        counted = self._guarded(
            context, lambda: admission.registry.gpu_type_occupancy(project_id, platform_id, caps)
        )
        listed = []
        for partition in inventory.partitions:
            for name, rule in sorted(partition.gpu_types):
                if (partition.name, name) not in granted:
                    continue
                limit = inventory.limit(name)
                listed.append(
                    execution_pb2.GpuTypeInfo(
                        gpu_type=name,
                        partition=partition.name,
                        default_partition=partition.name == profile.partition,
                        architecture=partition.architecture,
                        max_gpus_per_node=rule.max_gpus_per_node,
                        max_gpus_per_project=(limit.max_gpus_per_project or 0) if limit else 0,
                        max_gpus=(limit.max_gpus or 0) if limit else 0,
                        project_gpus_in_use=usage.get(name, 0),
                        project_gpus_counted=counted.get(name, 0),
                    )
                )
        logger.info(
            "GPU types listed project_id=%s inventory_version=%s granted=%s",
            project_id,
            inventory.version,
            len(listed),
        )
        return execution_pb2.ListGpuTypesResponse(
            platform=profile.id,
            inventory_version=inventory.version,
            inventory_stale=inventory.stale(datetime.now(UTC)),
            gpu_types=listed,
        )

    def _file_set_caller(self, context, rpc: str) -> Principal:
        """The User who makes a call on file sets.

        A Controller with no database, or with authentication off, takes none of
        them: the call ends with `FAILED_PRECONDITION` and the kind
        `file_sets_unavailable`, and its message says which of the two the
        Controller lacks. The check comes before any part of a request is read.
        """
        principal = self._authenticate_user(context, rpc)
        if self.file_sets is None:
            missing = NO_DATABASE
        elif principal is None:
            missing = AUTHENTICATION_OFF
        else:
            return principal
        context.set_trailing_metadata(((ERROR_KIND_METADATA, FILE_SETS_UNAVAILABLE),))
        context.abort(grpc.StatusCode.FAILED_PRECONDITION, missing)
        raise AssertionError("context.abort raises")

    @_logged_rpc
    def CreateFileSet(self, request, context):
        """Makes a file set of inputs for the caller in the Project of the metadata
        (x-nest-project-id), through [`file_set_rpc.FileSetRpc.create`] (#527).
        A service principal is refused."""
        principal = self._file_set_caller(context, "CreateFileSet")
        assert self.file_sets is not None
        return self.file_sets.create(principal, request, context)

    @_logged_rpc
    def GetFileSet(self, request, context):
        """Returns a file set as its caller may see it, through
        [`file_set_rpc.FileSetRpc.get`] (#527). A service principal is refused."""
        principal = self._file_set_caller(context, "GetFileSet")
        assert self.file_sets is not None
        return self.file_sets.get(principal, request, context)

    @_logged_rpc
    def PutFileSetPage(self, request, context):
        """Sends the next page of the manifest of a file set of inputs, through
        [`file_set_rpc.FileSetRpc.put_page`] (#527). A service principal is refused."""
        principal = self._file_set_caller(context, "PutFileSetPage")
        assert self.file_sets is not None
        return self.file_sets.put_page(principal, request, context)

    @_logged_rpc
    def GetFileSetUploadLinks(self, request, context):
        """Gives a link for each file of a page of a file set of inputs, to send it
        through, through [`file_set_rpc.FileSetRpc.upload_links`] (#527). A service
        principal is refused."""
        principal = self._file_set_caller(context, "GetFileSetUploadLinks")
        assert self.file_sets is not None
        return self.file_sets.upload_links(principal, request, context)

    @_logged_rpc
    def GetFileSetMissingFiles(self, request, context):
        """Names the files of a page of a file set of inputs that are not in the
        file store, through [`file_set_rpc.FileSetRpc.missing`] (#527). A service
        principal is refused."""
        principal = self._file_set_caller(context, "GetFileSetMissingFiles")
        assert self.file_sets is not None
        return self.file_sets.missing(principal, request, context)

    @_logged_rpc
    def SealFileSet(self, request, context):
        """Seals a file set of inputs with the hash of its manifest, through
        [`file_set_rpc.FileSetRpc.seal`] (#527). A service principal is refused."""
        principal = self._file_set_caller(context, "SealFileSet")
        assert self.file_sets is not None
        return self.file_sets.seal(principal, request, context)

    @_logged_rpc
    def ListFileSets(self, request, context):
        """Lists the file sets of the Project of the metadata (x-nest-project-id),
        newest first, through [`file_set_rpc.FileSetRpc.list`] (#527). A service
        principal is refused."""
        principal = self._file_set_caller(context, "ListFileSets")
        assert self.file_sets is not None
        return self.file_sets.list(principal, request, context)

    @_logged_rpc
    def GetFileSetPages(self, request, context):
        """Answers the hash of each page of the manifest of a file set, through
        [`file_set_rpc.FileSetRpc.pages`] (#527). A service principal is refused."""
        principal = self._file_set_caller(context, "GetFileSetPages")
        assert self.file_sets is not None
        return self.file_sets.pages(principal, request, context)

    @_logged_rpc
    def GetFileSetFiles(self, request, context):
        """Answers the records of one page of the file list of a file set that is ready,
        through [`file_set_rpc.FileSetRpc.files`] (#527). A service principal is
        refused."""
        principal = self._file_set_caller(context, "GetFileSetFiles")
        assert self.file_sets is not None
        return self.file_sets.files(principal, request, context)

    @_logged_rpc
    def GetFileSetDownloadLinks(self, request, context):
        """Answers the links to download the files of one page of the file list of
        a file set that is ready, through [`file_set_rpc.FileSetRpc.download_links`]
        (#527). A service principal is refused."""
        principal = self._file_set_caller(context, "GetFileSetDownloadLinks")
        assert self.file_sets is not None
        return self.file_sets.download_links(principal, request, context)

    @_logged_rpc
    def SetFileSetKept(self, request, context):
        """Marks a file set kept or not kept and answers it, through
        [`file_set_rpc.FileSetRpc.set_kept`] (#527). A service principal is
        refused."""
        principal = self._file_set_caller(context, "SetFileSetKept")
        assert self.file_sets is not None
        return self.file_sets.set_kept(principal, request, context)

    @_logged_rpc
    def GetProjectFileDays(self, request, context):
        """Answers the days that apply to the file sets of the x-nest-project-id
        Project, through [`file_set_rpc.FileSetRpc.days`] (#527). A service
        principal is refused."""
        principal = self._file_set_caller(context, "GetProjectFileDays")
        assert self.file_sets is not None
        return self.file_sets.days(principal, request, context)

    @_logged_rpc
    def DeleteFileSet(self, request, context):
        """Asks for the deletion of a file set, with its names when the request says so,
        and answers the file set, through [`file_set_rpc.FileSetRpc.delete`] (#527). A
        service principal is refused."""
        principal = self._file_set_caller(context, "DeleteFileSet")
        assert self.file_sets is not None
        return self.file_sets.delete(principal, request, context)

    @_logged_rpc
    def GetProjectLimits(self, request, context):
        """
        Reports the limits admission enforces for the `x-nest-project-id` Project
        on this Controller's Platform and what its live attempts hold now (see
        [`db.ExecutionRegistry.limit_usage`]). For `nest limits` and
        [`nest.project_limits`].

        Counts and bounds only: no execution, owner, other Project or Slurm
        account is named. A User needs `run.read` in the Project and the
        Platform's grant, which every member has, as for the Console's *Usage
        limits* page; a service principal needs its `run.read` grant. Read-only
        and advisory: a call is admitted again from scratch.
        """
        principal = self._authenticate(context, "GetProjectLimits")
        admission = self._require_registry(context, "GetProjectLimits")
        access = self.access
        assert access is not None and principal is not None
        try:
            project_id = access.project_of(context.invocation_metadata())
        except ProjectRequiredError as exc:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
            raise AssertionError("context.abort raises") from None
        service = principal if isinstance(principal, ServiceCaller) else None
        user = principal if isinstance(principal, Principal) else None
        try:
            if service is not None:
                self._guarded(
                    context,
                    lambda: access.authorize_service_list(service, project_id, read="limits"),
                )
            else:
                assert user is not None
                self._guarded(
                    context, lambda: access.authorize_list(user, project_id, read="limits")
                )
        except ServiceDeniedError as exc:
            _abort_denied(context, exc, "Project")
        except AccessDeniedError as exc:
            _abort_denied(context, exc, "Project")
        assert access.platform_id is not None
        platform_id = access.platform_id
        found = self._guarded(
            context,
            lambda: admission.registry.limit_usage(
                project_id,
                platform_id,
                admission.limits,
                owner_user_id=user.user_id if user is not None else None,
                owner_service_principal_id=(
                    service.service_principal_id if service is not None else None
                ),
            ),
        )
        logger.info("Project limits read project_id=%s limits=%s", project_id, len(found.limits))
        return execution_pb2.GetProjectLimitsResponse(
            platform=admission.profile.id,
            admission_policy=admission.limits.policy if admission.limits is not None else "",
            limits=[
                execution_pb2.ProjectLimit(
                    name=limit.name,
                    limit=limit.value,
                    scope=limit.scope,
                    source=limit.source,
                    in_use=in_use,
                )
                for limit, in_use in found.limits
            ],
            usage=_resource_usage(found.usage),
            platform_usage=_resource_usage(found.platform_usage),
        )

    @_logged_rpc
    def GetExecution(self, request, context):
        """
        Returns an execution's lifecycle state from its per-attempt evidence (C04),
        refreshed from Slurm through this Controller's own authorized channel when
        its latest attempt has a live job. Needs `run.read` in the execution's
        Project and the served Platform to be eligible for it; an execution the
        caller may not see is `NOT_FOUND`.

        Instead of `execution_id`, `idempotency_key` finds the execution the caller
        submitted under that key in the `x-nest-project-id` Project, so a client
        whose every `SubmitExecution` reply was lost recovers it (and never needs
        to submit again under a new key).

        Its `error_message` and a failed environment build's `failure_reason` and
        `log_tail` are returned only to a caller who may also read the execution's
        output (`artifact.read_sensitive`); everyone else sees the state,
        `error_kind`, times and resources (#338). So are the package names of its
        `rebuild_notice`; everyone else sees how many packages there are (#435).
        """
        principal = self._authenticate(context, "GetExecution")
        admission = self._require_registry(context, "GetExecution")
        if not request.execution_id and request.idempotency_key:
            execution_id = self._execution_by_key(context, principal, admission, request)
        else:
            execution_id = self._execution_ref(request, context)
        record = self._authorize_execution(context, principal, Action.RUN_READ, execution_id)
        return self._status_for(context, principal, record)

    def _status_for(
        self, context, principal: Principal | ServiceCaller | None, record: dict
    ) -> execution_pb2.ExecutionStatus:
        """
        [`controller.ExecutionService._observed_status`] as `principal` may see it:
        its error message and a build's failure reason and `log_tail` are part of
        the run's output (#234, #338), withheld without `artifact.read_sensitive`, as
        are the package names of the notice that its environment can't be rebuilt (#435).
        Anyone but a Platform administrator sees the text of the failure's kind, and a
        build log without the lines meant for operators ([`detached.caller_texts`], #427).
        """
        reads_output = self._reads_output(context, principal, record)
        status = self._observed_status(
            context,
            record,
            operator=lambda: reads_output and self._platform_admin(context, principal),
        )
        admission = self.admission
        assert admission is not None
        notice = self._guarded(
            context, lambda: read_rebuild_notice(admission, record, names=reads_output)
        )
        if notice is not None:
            status.rebuild_notice.CopyFrom(notice)
        if not reads_output:
            withhold_output(status)
        return status

    def _platform_admin(self, context, principal: Principal | ServiceCaller | None) -> bool:
        """Whether `principal` is an active `platform_admin` now; a service principal is not."""
        if not isinstance(principal, Principal):
            return False
        access = self.access
        assert access is not None
        return self._guarded(context, lambda: access.is_platform_admin(principal))

    def _reads_output(
        self, context, principal: Principal | ServiceCaller | None, record: dict
    ) -> bool:
        """
        Whether a caller allowed `run.read` on an execution may also read its
        output; a service principal reads only its own executions, so it may.
        """
        return self._guarded(context, lambda: self._may_read_output(principal, record))

    def _may_read_output(self, principal: Principal | ServiceCaller | None, record: dict) -> bool:
        """[`controller.ExecutionService._reads_output`], which raises a database failure."""
        if not isinstance(principal, Principal):
            return True
        access = self.access
        assert access is not None
        return access.reads_output(principal, record)

    def _execution_by_key(self, context, principal, admission, request) -> str:
        """
        The execution the caller submitted under `request.idempotency_key` in the
        `x-nest-project-id` Project, for recovering a submission whose every reply
        was lost. Another User's key, an unknown one, or one registered but never
        admitted (no attempt) is `NOT_FOUND`.
        """
        key = request.idempotency_key
        if not re.fullmatch(r"[\x21-\x7e]{1,200}", key):
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "idempotency_key must be 1 to 200 printable ASCII characters",
            )
        access = self.access
        assert access is not None and principal is not None
        try:
            project_id = access.project_of(context.invocation_metadata())
        except ProjectRequiredError as exc:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
            raise AssertionError("context.abort raises") from None
        owner = self._owner(principal)
        found = self._guarded(
            context,
            lambda: admission.registry.find_by_key(project_id, idempotency_key=key, **owner),
        )
        record = (
            self._guarded(context, lambda: admission.registry.execution_owner(found.execution_id))
            if found is not None
            else None
        )
        if found is None or record is None or record.get("attempt_id") is None:
            # A key registered without an attempt was never admitted: nothing is
            # reserved or prepared, so it is not reported as accepted. Submitting
            # again under the key continues its admission.
            context.abort(grpc.StatusCode.NOT_FOUND, "Execution not found")
            raise AssertionError("context.abort raises")
        return found.execution_id

    def _fallback_source(
        self, context, admission: RegistryAdmission, attempt, stream: str, rank: int | None
    ) -> str | None:
        """Where an attempt's missing cluster log can be read: `archive`, `excerpt` or `None`."""
        archive = admission.archive
        assert archive is not None
        return self._guarded(context, lambda: archive.source(attempt.id, stream, rank))

    def _archived_window(
        self,
        context,
        admission: RegistryAdmission,
        attempt,
        stream: str,
        rank: int | None,
        source: str,
        *,
        offset: int | None,
        limit: int,
    ):
        """A window of an archived log or its excerpt; `UNAVAILABLE` when the store fails."""
        archive = admission.archive
        assert archive is not None
        read = archive.log_window if source == "archive" else archive.excerpt_window
        try:
            return self._guarded(
                context, lambda: read(attempt.id, stream, rank, offset=offset, limit=limit)
            )
        except ArchiveError as exc:
            logger.error("Run archive not read execution_id=%s: %s", attempt.execution_id, exc)
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "archive_unavailable"),))
            context.abort(
                grpc.StatusCode.UNAVAILABLE,
                "The run archive could not be read now; retry later [archive_unavailable]",
            )
            raise AssertionError("context.abort raises") from None

    def _archived_result(
        self, context, principal, admission: RegistryAdmission, attempt
    ) -> bytes | None:
        """
        A finished attempt's archived result, when the run archive is kept, its
        cluster copy is missing (not merely unreadable now) and an archived copy is
        indexed; `None` otherwise. The read is authorized again and recorded
        (`run.read`, `read: result`, `source: archive`) before the archive is
        read; an archived copy that cannot be read or does not match its record is
        `UNAVAILABLE` (`archive_unavailable`), never the cluster's error.
        """
        archive = admission.archive
        if archive is None or attempt.worker_protocol is None:
            return None
        if attempt.worker_protocol < WORKER_PROTOCOL:
            return None  # Its result is in the shared execution directory.
        try:
            present = admission.backend.read_artifact_window(
                attempt.execution_id,
                attempt.attempt_number,
                "output.pkl",
                job_id=attempt.slurm_job_id,
                offset=0,
                limit=1,
            )
        except InfrastructureError:
            return None
        if present is not None:
            return None
        if not self._guarded(context, lambda: archive.has_result(attempt.id)):
            return None
        self._authorize_execution(
            context,
            principal,
            Action.RUN_READ,
            attempt.execution_id,
            audited={"read": "result", "source": "archive"},
            output=True,
        )
        try:
            data = self._guarded(context, lambda: archive.result(attempt.id))
        except ArchiveError as exc:
            data = None
            logger.error("Run archive not read execution_id=%s: %s", attempt.execution_id, exc)
        if data is None:
            context.set_trailing_metadata(
                (
                    (ERROR_KIND_METADATA, "archive_unavailable"),
                    (EXECUTION_ID_METADATA, attempt.execution_id),
                )
            )
            context.abort(
                grpc.StatusCode.UNAVAILABLE,
                "The run archive could not be read now; retry later [archive_unavailable]",
            )
        return data

    @_logged_rpc
    def GetExecutionResult(self, request, context):
        """
        Returns a finished execution's serialized result: the function's return
        value, or the worker's remote error record when it raised (C03, matching
        `Execute`). Never unpickled by the Controller.

        Answered `FAILED_PRECONDITION` with `nest-error-kind`
        `execution_not_finished` while the execution is live, and
        `execution_failed`, `execution_cancelled` or `execution_unknown` when it
        ended without a result. Authorized like `GetExecution`, and the result is a
        sensitive artifact (`artifact.read_sensitive`): an Owner or Admin reads any
        execution's, a member only their own, and a viewer none
        (`PERMISSION_DENIED`).
        """
        principal = self._authenticate(context, "GetExecutionResult")
        admission = self._require_registry(context, "GetExecutionResult")
        execution_id = self._execution_ref(request, context)
        record = self._authorize_execution(
            context, principal, Action.RUN_READ, execution_id, output=True
        )
        execution, attempt = self._latest(context, record)
        assert execution is not None
        state = execution_status(execution, attempt, "recorded")
        has_result = attempt is not None and (
            attempt.status == "succeeded"
            or (attempt.status == "failed" and attempt.error_kind == REMOTE_APPLICATION_ERROR)
        )
        if not has_result or execution.kind != "execution":
            kind = {
                "FAILED": "execution_failed",
                "CANCELLED": "execution_cancelled",
                "UNKNOWN": "execution_unknown",
                "SUCCEEDED": "execution_no_result",
            }.get(state.state, "execution_not_finished")
            context.set_trailing_metadata(
                ((ERROR_KIND_METADATA, kind), (EXECUTION_ID_METADATA, execution_id))
            )
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                _status_details(
                    f"Execution {execution_id} is {state.state} and has no result to return"
                    + (f" ({state.error_kind})" if state.error_kind else "")
                    + f" [{kind}]"
                ),
            )
        assert attempt is not None and attempt.slurm_job_id is not None
        refusal = admission.operable(attempt)
        if refusal is not None:
            context.set_trailing_metadata(((ERROR_KIND_METADATA, refusal),))
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"This Controller cannot read execution {execution_id}'s result through its "
                f"own channel [{refusal}]",
            )
        job_dir = admission.artifact_dir(
            admission.backend, execution_id, attempt.attempt_number, attempt.worker_protocol
        )
        try:
            result = admission.backend.download_result(attempt.slurm_job_id, job_dir)
        except InfrastructureError as exc:
            archived = self._archived_result(context, principal, admission, attempt)
            if archived is None:
                logger.warning(
                    "Execution result not read execution_id=%s kind=%s", execution_id, exc.kind
                )
                _abort_infrastructure(context, exc, execution_id=execution_id)
            result = archived
        context.set_trailing_metadata(((EXECUTION_ID_METADATA, execution_id),))
        return execution_pb2.ExecuteResponse(result=result)

    @_logged_rpc
    def GetExecutionLog(self, request, context):
        """
        Returns a bounded part of one of an execution's logs (C05/C06 subset), of
        its latest attempt, read through this Controller's own channel, as written
        (#287):

        - `stream` `""` or `output`: what the function wrote to stdout and stderr
          (`user.out` of the attempt; rank 0's, or `rank`'s, for a distributed
          call). An attempt whose worker predates protocol 5 has none:
          `FAILED_PRECONDITION` with `nest-error-kind` `output_not_separated`.
        - `worker`: the job's whole Slurm output file, with the platform's own
          lines. Needs an active `platform_admin` with any role in the
          execution's Project, instead of `artifact.read_sensitive` (#430;
          `PERMISSION_DENIED` `platform_admin_required` otherwise); a service
          principal is never one.

        Without `offset` it answers the log's last `limit` bytes; with one, at most
        `limit` bytes from there, so a client follows a live log by passing back
        each answer's `next_offset`. `limit` 0 means 64 KiB; more than 1 MiB is
        `INVALID_ARGUMENT`. The file's path is fixed by the Controller from the
        recorded Slurm job ID; nothing in the request names it.

        Authorized like `GetExecution` (`run.read` in the execution's Project, the
        served Platform eligible; an execution the caller may not see is
        `NOT_FOUND`) and, for the output as for the result, `artifact.read_sensitive` (an Owner or
        Admin reads any execution's log, a member only their own, and a viewer none:
        `PERMISSION_DENIED`), and every allowed read that is not refused below is
        recorded in the audit log (`run.read` with `read: output` or `read:
        worker_log`, and `source: cluster`) before anything is read. With a run
        archive (`NEST_ARCHIVE_BACKEND`, #392), a final execution whose cluster
        file is missing is answered from its verified archived copy, else its
        excerpt, after the same checks and recorded again with that `source`
        first; `source` in the answer says which, and an archive that cannot be
        read now is `UNAVAILABLE` (`archive_unavailable`). `state` and
        `terminal` are refreshed from Slurm first, as `GetExecution` does, so a
        client that only follows the log still sees it end. An execution with
        no Slurm job yet, or whose output file does not exist, answers
        `exists: false`. `FAILED_PRECONDITION` with `nest-error-kind`
        `execution_no_log` for a batch job (its output is wherever its own script
        writes), or `user_session_required` / `other_platform` for an attempt this
        Controller may not read.
        """
        principal = self._authenticate(context, "GetExecutionLog")
        admission = self._require_registry(context, "GetExecutionLog")
        execution_id = self._execution_ref(request, context)
        max_bytes = SlurmBackend.MAX_LOG_BYTES
        limit = request.limit or SlurmBackend.DEFAULT_LOG_BYTES
        if not 1 <= limit <= max_bytes:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"limit must be between 1 and {max_bytes} bytes (0 for the default)",
            )
        offset = request.offset if request.HasField("offset") else None
        if offset is not None and offset < 0:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "offset must not be negative")
        stream = request.stream or "output"
        if stream not in ("output", "worker"):
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "stream must be output or worker")
        rank = request.rank if request.HasField("rank") else None
        if rank is not None and (not 0 <= rank <= MAX_RANK or stream != "output"):
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"rank must be from 0 to {MAX_RANK}, for the output stream",
            )
        if stream == "worker":
            record = self._authorize_worker_log(context, principal, execution_id)
        else:
            record = self._authorize_execution(
                context, principal, Action.RUN_READ, execution_id, output=True
            )
        execution, attempt = self._latest(context, record)
        assert execution is not None
        distributed = bool(execution.requested_options.get("nodes"))
        if rank is not None and not distributed:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT, "rank applies to a distributed call only"
            )
        if stream == "output" and distributed:
            rank = rank or 0
        if execution.kind != "execution":
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "execution_no_log"),))
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"Execution {execution_id} is a batch job; its output is where its own "
                "script writes it [execution_no_log]",
            )

        def refuse_inoperable(attempt) -> None:
            if attempt is None or attempt.slurm_job_id is None:
                return
            refusal = admission.operable(attempt)
            if refusal is not None:
                context.set_trailing_metadata(((ERROR_KIND_METADATA, refusal),))
                context.abort(
                    grpc.StatusCode.FAILED_PRECONDITION,
                    f"This Controller cannot read execution {execution_id}'s log through its "
                    f"own channel [{refusal}]",
                )

        refuse_inoperable(attempt)
        # Only a read that can go ahead is recorded, before anything is read (no
        # SSH call yet), and it is refused if it cannot be recorded. Authorizing
        # again here also covers access revoked since the check above.
        audited: dict[str, object] = {
            "read": "worker_log" if stream == "worker" else "output",
            "offset": offset,
            "limit": limit,
            "source": "cluster",
        }
        if rank is not None:
            audited["rank"] = rank
        # The worker log of an attempt from before the safe worker log may hold
        # the function's output or error text, so it also needs the output's
        # permission (#430).
        holds_output = stream == "worker" and _holds_output(attempt)
        if stream == "worker":
            record = self._authorize_worker_log(
                context, principal, execution_id, audited=audited, holds_output=holds_output
            )
        else:
            record = self._authorize_execution(
                context, principal, Action.RUN_READ, execution_id, audited=audited, output=True
            )
        # The state is refreshed from Slurm before the log is read, so once it is
        # final, the bytes read include everything the job wrote.
        state = self._observed_status(context, record, exit_code=False)
        _, attempt = self._latest(context, record)
        refuse_inoperable(attempt)  # It may have got its Slurm job meanwhile.
        if stream == "worker" and not holds_output and _holds_output(attempt):
            self._authorize_worker_log(context, principal, execution_id, holds_output=True)
        job_id = attempt.slurm_job_id if attempt is not None else None
        answer = execution_pb2.ExecutionLog(
            execution_id=execution_id,
            slurm_job_id=job_id or 0,
            state=state.state,
            terminal=state.terminal,
            stream=stream,
        )
        if job_id is None or attempt is None:
            return answer
        if stream == "output" and not separates_output(attempt.worker_protocol):
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "output_not_separated"),))
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"Execution {execution_id} ran on a worker that predates separate output "
                "(worker protocol 5): its output is only in the worker job log, which only a "
                "Platform administrator reads [output_not_separated]",
            )
        try:
            if stream == "worker":
                window = admission.backend.read_log_window(
                    job_id, offset=offset, limit=limit, in_attempt=attempt.worker_log_owner
                )
            else:
                window = admission.backend.read_output_window(
                    execution_id,
                    attempt.attempt_number,
                    rank=rank,
                    job_id=job_id,
                    offset=offset,
                    limit=limit,
                )
        except InfrastructureError as exc:
            logger.warning("Execution log not read execution_id=%s kind=%s", execution_id, exc.kind)
            _abort_infrastructure(context, exc, execution_id=execution_id)
            raise AssertionError("context.abort raises") from None
        source = "cluster"
        if window is None and state.terminal and admission.archive is not None:
            # The cluster file is missing: its archived copy, else its excerpt,
            # read after the same checks and recorded before it is read.
            found = self._fallback_source(context, admission, attempt, stream, rank)
            if found is not None:
                source = found
                fallback = {**audited, "source": source}
                if stream == "worker":
                    self._authorize_worker_log(
                        context,
                        principal,
                        execution_id,
                        audited=fallback,
                        holds_output=_holds_output(attempt),
                    )
                else:
                    self._authorize_execution(
                        context,
                        principal,
                        Action.RUN_READ,
                        execution_id,
                        audited=fallback,
                        output=True,
                    )
                window = self._archived_window(
                    context, admission, attempt, stream, rank, source, offset=offset, limit=limit
                )
        if window is None:
            return answer
        answer.source = source
        answer.exists = True
        answer.data = window.data
        answer.offset = window.offset
        answer.next_offset = window.next_offset
        answer.size = window.size
        return answer

    @_logged_rpc
    def CancelExecution(self, request, context):
        """
        Cancels an execution (C04). Only its submitter may, with `run.cancel` in its
        Project, while the served Platform is eligible; recorded in the audit log.

        - Before any `sbatch`: `CANCELLED` at once; no Slurm job exists and the
          reservation is released.
        - Afterwards: `CANCEL_REQUESTED`. `scancel` is sent for the exact recorded
          job (`signalled`), or, when it could not be sent now or no job ID has
          arrived yet, by the recovery sweep. The execution stays live, keeping its
          reservation, until Slurm reports a final state, recorded as reported. An
          `UNKNOWN` submission keeps the request until it is reconciled.
        - Nothing live: `ALREADY_FINAL`. A repeated cancellation changes nothing.
        """
        principal = self._authenticate(context, "CancelExecution")
        admission = self._require_registry(context, "CancelExecution")
        execution_id = self._execution_ref(request, context)
        record = self._authorize_execution(context, principal, Action.RUN_CANCEL, execution_id)
        assert principal is not None
        result, signalled = self._guarded(
            context, lambda: admission.cancel(principal, record["project_id"], execution_id)
        )
        if (
            self.packages is not None
            and result.outcome == "cancelled"
            and result.attempt is not None
        ):
            self.packages.cancelled(result.attempt.id)
        outcome = {
            "cancelled": "CANCELLED",
            "requested": "CANCEL_REQUESTED",
            "already_requested": "CANCEL_REQUESTED",
        }.get(result.outcome, "ALREADY_FINAL")
        evidence = "recorded"
        if result.attempt is not None and result.outcome in ("requested", "already_requested"):
            evidence = admission.operable(result.attempt) or "recorded"
        return execution_pb2.CancelExecutionResponse(
            outcome=outcome,
            signalled=signalled,
            execution=execution_status(result.execution, result.attempt, evidence),
        )

    @_logged_rpc
    def ListExecutions(self, request, context):
        """
        Lists the `x-nest-project-id` Project's executions whose latest attempt is
        on this Controller's Platform, newest first, for dashboards.

        Each row is read from the registry only (`evidence` `recorded`, no exit
        code): nothing is asked of Slurm, so a live job shows the state last
        recorded, by a status read or by the settle sweep, which reaches an attempt
        only after it has been unchanged for [`controller.settle_threshold`]. A
        `PREPARING` row also names its stage (see [`detached.preparation_stage`]).
        A User needs `run.read` in the Project, exactly as to read each row with
        `GetExecution`, and sees the owner's ID and name only when the session may
        also list the members; a service principal needs its `run.read` grant and
        sees only the executions it submitted. An execution registered without an
        attempt (admission refused it) is never listed.

        `states` filters by state, `created_after` and `created_before` (RFC 3339
        with an offset) bound the creation time, and `limit` (0 for 50, at most 200)
        bounds the answer. When more matched, `next_page_token` is set: passed back
        as `page_token` with the same filters, it lists the rows after the last one
        returned, ordered by creation time and then execution ID so rows created at
        the same instant are neither skipped nor repeated. Any other value is
        `INVALID_ARGUMENT`. A listing whose query runs past 10 seconds (a rare
        filter over a long history) is `DEADLINE_EXCEEDED`: narrow it with
        `created_after`.

        The run search (#491; see [`execution_search`]) narrows the listing, by
        `query`, `slurm_job_id`, `name`, `partition` and `submitter`, each combined
        with the others and with every filter above. A `query` that can match by
        job ID or Execution ID and by name lists the exact matches first. A row
        whose job ID was searched reports the attempt that matched in
        `matched_attempt`. A User whose session may not list the members may name
        only themself in `submitter` (`PERMISSION_DENIED` otherwise). A token from
        a listing without the search filters is honored by one without them, even
        when its states or time bounds changed; with a search filter, a token is
        honored only with the very same filters.
        """
        principal = self._authenticate(context, "ListExecutions")
        admission = self._require_registry(context, "ListExecutions")
        access = self.access
        assert access is not None and principal is not None
        limit = request.limit or LIST_EXECUTIONS_LIMIT
        if not 1 <= limit <= MAX_LIST_EXECUTIONS_LIMIT:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"limit must be between 1 and {MAX_LIST_EXECUTIONS_LIMIT}, or 0 for "
                f"{LIST_EXECUTIONS_LIMIT}",
            )
        # Fixed messages: a caller's value is never echoed back or logged.
        try:
            statuses = attempt_statuses(request.states)
        except ValueError:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT, f"states must be among {', '.join(STATES)}"
            )
            raise AssertionError("context.abort raises") from None
        bounds: dict[str, datetime | None] = {}
        for name in ("created_after", "created_before"):
            text = getattr(request, name)
            try:
                bounds[name] = datetime.fromisoformat(text) if text else None
            except ValueError:
                bounds[name] = None
                context.abort(grpc.StatusCode.INVALID_ARGUMENT, f"{name} must be RFC 3339")
            bound = bounds[name]
            if bound is not None and bound.tzinfo is None:
                context.abort(grpc.StatusCode.INVALID_ARGUMENT, f"{name} must carry a UTC offset")
        # Fixed messages: a caller's value is never echoed back or logged.
        try:
            search = Search.build(
                query=request.query,
                slurm_job_id=request.slurm_job_id or None,
                name=request.name,
                partition=request.partition,
                owner_user_id=request.submitter or None,
            )
        except ValueError as exc:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
            raise AssertionError("context.abort raises") from None
        # A listing that uses no search filter keeps its token contract of before
        # #491: its token carries no digest of the states or the time bounds.
        searched = bool(search)
        digest = (
            filters_digest(
                states=statuses,
                created_after=bounds["created_after"],
                created_before=bounds["created_before"],
                search=search,
            )
            if searched
            else filters_digest()
        )
        try:
            position = (
                page_position(request.page_token, digest, legacy=not searched)
                if request.page_token
                else None
            )
        except PageTokenFiltersError:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "page_token must be a next_page_token that ListExecutions returned "
                "for the same filters",
            )
            raise AssertionError("context.abort raises") from None
        except ValueError:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "page_token must be a next_page_token that ListExecutions returned",
            )
            raise AssertionError("context.abort raises") from None
        try:
            project_id = access.project_of(context.invocation_metadata())
        except ProjectRequiredError as exc:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
            raise AssertionError("context.abort raises") from None
        service = principal if isinstance(principal, ServiceCaller) else None
        user = principal if isinstance(principal, Principal) else None
        try:
            if service is not None:
                self._guarded(context, lambda: access.authorize_service_list(service, project_id))
            else:
                assert user is not None
                self._guarded(context, lambda: access.authorize_list(user, project_id))
        except (AccessDeniedError, ServiceDeniedError) as exc:
            _abort_denied(context, exc, "Project")
        # As the owner fields are: who a submitter is, is shown only by a session
        # that may list the members. Others may search their own runs alone.
        if (
            search.owner_user_id is not None
            and user is not None
            and not session_allows(user, Action.MEMBER_LIST)
            and search.owner_user_id != user.user_id
        ):
            context.abort(
                grpc.StatusCode.PERMISSION_DENIED,
                "submitter may name only your own User ID: list runs by another "
                "submitter needs a session that may list the Project's members",
            )
            raise AssertionError("context.abort raises") from None
        assert access.platform_id is not None
        platform_id = access.platform_id
        try:
            listed = self._guarded(
                context,
                lambda: admission.registry.list_latest(
                    project_id,
                    platform_id=platform_id,
                    # One more than asked tells whether the answer was cut.
                    limit=limit + 1,
                    statuses=statuses,
                    created_after=bounds["created_after"],
                    created_before=bounds["created_before"],
                    older_than=(
                        (position.created_at, position.execution_id)
                        if position is not None
                        else None
                    ),
                    older_rank=position.rank if position is not None else 0,
                    owner_service_principal_id=(
                        service.service_principal_id if service is not None else None
                    ),
                    search=search,
                ),
            )
        except ListingTimeoutError:
            context.abort(
                grpc.StatusCode.DEADLINE_EXCEEDED,
                "The listing read too much history; narrow it with created_after",
            )
            raise AssertionError("context.abort raises") from None
        truncated = len(listed) > limit
        logger.info(
            "Executions listed project_id=%s count=%s truncated=%s",
            project_id,
            min(len(listed), limit),
            truncated,
        )
        # As a member listing would: only a session that may list members sees them.
        owners_visible = service is not None or bool(
            user is not None and session_allows(user, Action.MEMBER_LIST)
        )
        # Free-form error text is output (#338): only for who may read each run's.
        if user is not None:
            reads = self._guarded(context, lambda: access.output_reader(user, project_id))
        else:
            reads = lambda _: True  # A service principal lists only its own runs.
        rows = listed[:limit]
        downloads = self._guarded(
            context,
            lambda: active_downloads(
                admission, [row.attempt for row in rows], project_id=project_id
            ),
        )
        last = rows[-1] if truncated else None
        next_page_token = (
            page_token(
                Position(last.rank, last.execution.created_at, last.execution.execution_id),
                digest,
            )
            if last is not None
            else ""
        )
        return execution_pb2.ListExecutionsResponse(
            executions=[
                execution_summary(
                    row,
                    owners_visible=owners_visible,
                    output=reads(row.execution.owner_user_id),
                    download=downloads.get(row.attempt.id),
                )
                for row in rows
            ],
            next_page_token=next_page_token,
        )


def build_backend(config: ControllerConfig) -> SlurmBackend | None:
    """
    Creates the Slurm backend for the default Provider Profile.

    Inline Mode B credentials are written to a private temporary directory, and
    the private key is registered so Nest's log handler masks it.

    Args:
        config ([`config.ControllerConfig`]): Validated Controller configuration.

    Returns:
        [`backends.slurm.SlurmBackend`] or `None`: `None` when no Platform is set.
    """
    profile = config.platform
    if profile is None:
        return None
    identity = known_hosts = None
    if profile.ssh_mode == "B":
        if config.ssh.private_key is not None:
            register_secret(config.ssh.private_key.reveal())
        identity, known_hosts = materialize_ssh_credentials(config.ssh)
    node = profile.login_nodes[0]
    workdir = profile.workdir
    bundle = WorkerBundle.load(config.worker_bundle) if config.worker_bundle else None
    if bundle is not None:
        logger.info("Worker bundle loaded %s path=%s", bundle.describe(), bundle.path)
    else:
        logger.warning(
            "No worker bundle is set (NEST_WORKER_BUNDLE); jobs run the Platform's legacy "
            "project/ checkout at %s/project",
            (workdir or "").rstrip("/"),
        )
    _warn_cpu_only_defaults(profile)
    return SlurmBackend(
        SlurmConfig(
            ssh_host=node.host,
            ssh_port=node.port,
            ssh_user=profile.ssh_user,
            ssh_mode=profile.ssh_mode,
            identity_file=identity,
            known_hosts_file=known_hosts,
            allowed_hosts=tuple(n.host for n in profile.login_nodes),
            account=profile.account,
            partition=profile.partition,
            time=profile.time,
            shape=profile.shape,
            platform_id=profile.id,
            compute_network=profile.compute_network,
            container_executable=profile.container_executable,
            work_root=f"{workdir.rstrip('/')}/jobs" if workdir else None,
            worker_workdir=workdir,
            ssh_timeout=config.ssh_timeout,
            result_timeout=config.result_timeout,
            environment_timeout=config.environment_timeout,
            poll_interval=config.poll_interval,
            blocked_timeout=config.pending_blocked_timeout,
            limit_timeout=config.pending_limit_timeout,
            cancel_blocked=config.cancel_blocked_jobs,
            # Room for the ExecuteResponse envelope (a tag and a length varint).
            max_result_bytes=config.rpc.max_message_bytes - 16,
            worker_bundle=bundle,
            environment_marks=config.env_gc_days is not None,
        )
    )


def _warn_cpu_only_defaults(profile: PlatformProfile) -> None:
    """
    Warns at startup about the compatible CPU-only defaults (#315) that hold more
    than a CPU-only call asks for: the worker's default GPU off a CPU partition, and
    memory from `MEMORY_PER_GPU` without `MEMORY_PER_CPU`.
    """
    shape = profile.shape
    if profile.cpu_only:
        return  # Every call holds no GPU and is sized by MEMORY_PER_CPU (required).
    if shape.cpu_partition is None and shape.cpu_only_on_gpu_partition == "hold_gpu":
        logger.warning(
            "Platform %s has no CPU_PARTITION: CPU-only calls (gpu=0) hold the worker's "
            "default GPU on partition %s, reserved and charged; set CPU_PARTITION, or "
            "CPU_ONLY_ON_GPU_PARTITION=refuse",
            profile.id,
            profile.partition,
        )
    target = profile.partition_policy(shape.cpu_partition or profile.partition)
    cpu_shape = target.shape if target is not None else shape
    if cpu_shape.memory_per_cpu_mb is None and cpu_shape.memory_per_gpu_mb is not None:
        logger.warning(
            "Platform %s sets no MEMORY_PER_CPU: CPU-only calls without memory= ask for "
            "MEMORY_PER_GPU (%dM) per node whatever their CPU count; set MEMORY_PER_CPU",
            profile.id,
            cpu_shape.memory_per_gpu_mb,
        )


def stage_worker_bundle(backend: SlurmBackend | None) -> threading.Thread | None:
    """
    Stages the Controller's worker bundle on its Platform in the background.

    Best effort: a failure is logged, and the first submission tries again (see
    [`backends.slurm.SlurmBackend.ensure_worker_bundle`]), so a cluster that is
    unreachable at startup never stops the Controller from serving.

    Returns:
        `threading.Thread` or `None`: The staging thread, or `None` without a bundle.
    """
    if backend is None or backend.config.worker_bundle is None:
        return None

    def stage() -> None:
        try:
            backend.ensure_worker_bundle()
        except (InfrastructureError, ValueError) as exc:
            logger.warning(
                "Worker bundle not staged at startup; the first submission tries again: %s",
                exc,
            )

    thread = threading.Thread(target=stage, name="nest-worker-bundle", daemon=True)
    thread.start()
    return thread


def _log_bootstrap(database: Database, config: ControllerConfig) -> None:
    """Says whether NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL can still take effect."""
    if config.bootstrap_admin_email is None:
        return
    state = bootstrap_state(database)
    if state is None:
        logger.info(
            "Platform bootstrap pending: the configured Google account becomes "
            "platform_admin at its first verified sign-in"
        )
    else:
        logger.info(
            "Platform bootstrap already completed method=%s; "
            "NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL has no effect and can be unset",
            state.method,
        )


def open_database(config: ControllerConfig) -> Database | None:
    """
    Connects to the configured database and checks it before the Controller serves.

    Verifies connectivity, the schema version, every applied migration's checksum,
    and the forward guard (no `controller_requirements` row this build does not
    support, see [`db.SUPPORTED_REQUIREMENTS`]), then records the environment's HPC Platform Profiles and mirrors them
    in the HPC Platform Catalog (see [`db.PlatformStore.sync_environment`]). Never applies
    migrations; run `nest-db upgrade` first.

    Args:
        config ([`config.ControllerConfig`]): Validated Controller configuration.

    Returns:
        [`db.Database`] or `None`: The open database, or `None` when
            `NEST_DATABASE_URL` is unset (stateless Controller).

    Raises:
        [`db.DatabaseError`]: If the database is unreachable or not current.
    """
    if config.database is None:
        return None
    database = Database(config.database)
    try:
        database.open()
        with database.connection() as conn:
            verify(conn)
        sync_platforms(database, config.platforms, config.default_platform)
        PlatformStore(database).sync_environment(config.platforms)
        _log_bootstrap(database, config)
    except psycopg.Error as exc:
        database.close()
        raise DatabaseError(
            f"Cannot check PostgreSQL at {database.describe()}: {database.scrub(str(exc))}"
        ) from None
    except BaseException:
        database.close()
        raise
    return database


def environment_platform_id(database: Database, provider_id: str) -> UUID:
    """
    The immutable ID of the HPC Platform a Platform Profile is mirrored as.

    Raises:
        [`db.DatabaseError`]: If the profile has no environment Platform, so jobs
            are never recorded without one.
    """
    platform = PlatformStore(database).get_platform(provider_id)
    if platform is None or platform.source != "env" or not platform.active:
        raise DatabaseError(
            f"Platform Profile {provider_id!r} has no environment Platform in the catalog; "
            "restart the Controller to record it"
        )
    return platform.id


def build_access(config: ControllerConfig, database: Database | None) -> ExecutionAccess | None:
    """
    Creates the execution service's access check for `NEST_CONTROLLER_AUTH=session`.

    Returns:
        [`authz.ExecutionAccess`] or `None`: `None` when authentication is off.
    """
    if config.auth != "session":
        if config.tls is None and not _is_loopback_address(config.bind):
            logger.warning(
                "gRPC authentication is off (NEST_CONTROLLER_AUTH=none): every caller that "
                "can reach %s may run jobs; restrict network access to trusted users",
                config.bind,
            )
        return None
    assert database is not None, "load_controller_config requires a database for session auth"
    if config.google is None:
        logger.warning(
            "NEST_CONTROLLER_AUTH=session without Google sign-in: no one can obtain a Nest "
            "session, so every RPC is refused"
        )
    provider_id = config.default_platform or config.executor
    providers: ProviderAuthority
    if config.provider_approvals == "database":
        providers = DatabaseProviderApprovals(database)
        logger.info(
            "Provider approvals are read from the database at every submission "
            "(NEST_PROVIDER_APPROVALS=database) provider=%s",
            provider_id,
        )
    else:
        # Recorded revocations still refuse: a restored list never regrants them.
        providers = AllowedProjects(config.allowed_projects, ProviderApprovalStore(database))
        if not config.allowed_projects:
            logger.warning(
                "NEST_PROVIDER_ALLOWED_PROJECTS is empty: the Provider accepts Runs from no "
                "Project, so every submission is refused"
            )
    platform_id = None
    if config.platform is not None:
        try:
            platform_id = environment_platform_id(database, config.platform.id)
        except DatabaseError as exc:
            # Fail closed: without a catalog Platform, nothing reaches the HPC side.
            logger.error("%s; every Platform-bound RPC is refused", exc)
    return ExecutionAccess(
        database,
        providers,
        provider_id=provider_id,
        platform_id=platform_id,
        workload=config.workload is not None,
        service_execution=config.workload is not None and config.workload.service_execution,
    )


def recovery_threshold(config: ControllerConfig) -> timedelta:
    """
    How long a `submitting` attempt may stay without a Slurm job ID before restart
    recovery marks it `unknown`: longer than any submission a running Controller may
    still be making (the environment build, plus the SSH calls that stage the payload
    and run `sbatch`), with five minutes to spare. With a wheel store it allows at least
    [`config.MIN_SUBMISSION_WITH_STORE`] for the build.
    """
    build = config.environment_timeout
    if any(platform.wheel_store is not None for platform in config.platforms.values()):
        build = max(build, MIN_SUBMISSION_WITH_STORE)
    return timedelta(seconds=build + 4 * config.ssh_timeout + 300)


def package_times(config: ControllerConfig) -> Times:
    """
    The time limits of runs that wait for packages. Only the total and the wait for another
    run's build follow the settings: the wait for a download slot is a constant.
    """
    return Times(
        download=config.package_download_timeout,
        build=2 * config.environment_timeout,
    )


def build_packages(
    config: ControllerConfig,
    admission: RegistryAdmission | None,
    detached: DetachedRunner | None,
) -> PackageRuns | None:
    """
    What provides the packages of runs on a Platform with a wheel store, or `None` for any
    other Platform: then nothing of it exists.
    """
    if admission is None or admission.profile.wheel_store is None:
        return None
    backend = admission.backend
    workdir = backend.config.worker_workdir
    assert workdir is not None, "load_controller_config requires a work directory"
    return PackageRuns(
        admission,
        WheelStore(
            backend.transport, admission.profile.wheel_store, workdir, admission.platform_id
        ),
        WheelSelector(),
        background=WheelSelector(),
        downloads=config.package_downloads,
        times=package_times(config),
        runner=detached,
    )


def build_admission(
    config: ControllerConfig,
    database: Database | None,
    backend: SlurmBackend | None,
    access: ExecutionAccess | None,
) -> RegistryAdmission | None:
    """
    Creates the registry-backed admission for `NEST_EXECUTION_REGISTRY=required`.

    Returns:
        [`admission.RegistryAdmission`] or `None`: `None` on the legacy path, or when
            no Slurm Platform is configured (nothing is submitted to Slurm then).

    Raises:
        [`db.DatabaseError`]: If the served Platform is not in the catalog.
    """
    if config.execution_registry != "required":
        inventory = config.platform.gpu_types if config.platform is not None else None
        if inventory is not None and inventory.limits:
            # load_controller_config refuses this; never serve the legacy path past caps.
            raise ValueError(
                "gpu_type_limits need NEST_EXECUTION_REGISTRY=required: the legacy path "
                "would run calls without counting them"
            )
        if config.auth == "session" and config.platform is not None:
            logger.warning(
                "NEST_EXECUTION_REGISTRY=legacy: Slurm submissions to %r are recorded only in "
                "the legacy jobs table and charge the Platform Profile's account, as before "
                "the Execution Registry; use this only for trusted Mode A deployments. "
                "Admission limits (NEST_LIMIT_*) are enforced only by the registry",
                config.platform.id,
            )
        return None
    if database is None or backend is None or config.platform is None or access is None:
        return None
    platform_id = environment_platform_id(database, config.platform.id)
    logger.info(
        "Execution registry required platform=%s platform_id=%s mode=%s",
        config.platform.id,
        platform_id,
        config.platform.ssh_mode,
    )
    if not config.limits.compute_quotas:
        logger.warning(
            "NEST_ADMISSION_POLICY=slurm: Nest enforces none of its NEST_LIMIT_* compute "
            "quotas (active Runs, per-request or per-Project CPUs, GPUs and walltime); Slurm "
            "associations, QoS and partition limits of account(s) on %r decide. Submission "
            "rate, build slots, batch-script policy, authorization, reservations, and the "
            "usage limits Projects and platform administrators set in the Console still "
            "apply. Trusted deployments only",
            config.platform.id,
        )
    if config.platform.ssh_mode == "B":
        logger.warning(
            "Platform %r uses legacy transport Mode B (Controller-managed key SSH), which "
            "the Execution Registry does not route yet: every submission to it is refused",
            config.platform.id,
        )
    if "user_owned" in config.execution_authorities:
        logger.warning(
            "NEST_EXECUTION_AUTHORITIES permits user_owned, but this Controller has no "
            "user-owned SSH session transport: such submissions are authorized against "
            "the Platform and Project policies and verified HPC bindings, then refused; "
            "they never fall back to the Controller's credentials. In every Project whose "
            "Platform and Project policies also permit user_owned, submissions that ask "
            "for no authority (every SDK and CLI submission) resolve to user_owned and are "
            "refused too, even where controller_owned is permitted"
        )
    return RegistryAdmission(
        database,
        backend,
        config.platform,
        platform_id,
        audit=access.audit,
        provider_approval=(access.provider_id if config.provider_approvals == "database" else None),
        # Environment mode: the list approves, but a recorded revocation refuses,
        # checked again in the attempt transaction.
        provider_revocations=(
            access.provider_id if config.provider_approvals == "environment" else None
        ),
        limits=config.limits,
        authorities=config.execution_authorities,
        legacy_workers=config.legacy_workers,
    )


def settle_threshold(config: ControllerConfig) -> timedelta:
    """
    How long a `submitted` or `running` attempt must be unchanged before the sweeper
    asks Slurm for its state: longer than an `Execute` waits for its result, so a
    call still waiting on another replica records the outcome itself.
    """
    return timedelta(seconds=config.result_timeout + 2 * config.ssh_timeout + 60)


def build_reconciler(
    config: ControllerConfig, admission: RegistryAdmission
) -> SubmissionReconciler | None:
    """
    The served Platform's reconciler of `submission_unknown` attempts from Slurm
    accounting (#314), or `None` when `NEST_SUBMISSION_RECONCILE` is off.
    """
    if not config.submission_reconcile:
        logger.info("Automatic reconciliation of unknown submissions is off")
        return None
    return SubmissionReconciler(
        admission.registry, admission.backend, admission.audit, admission.platform_id
    )


def build_collector(
    config: ControllerConfig, database: Database | None, admission: RegistryAdmission | None
) -> AccountingCollector | None:
    """
    The served Platform's Slurm accounting collector (#263), or `None` without the
    Execution Registry. It shares the admission's backend, and so its SSH
    transport, with every other Slurm query of this Controller.
    """
    if admission is None or database is None:
        return None
    logger.info(
        "Slurm accounting collector platform_id=%s interval=%g batch=%s deadline=%g",
        admission.platform_id,
        config.accounting_interval,
        config.accounting_batch,
        config.accounting_deadline,
    )
    return AccountingCollector(
        AccountingQueue(database),
        admission.backend,
        admission.platform_id,
        interval=config.accounting_interval,
        batch=config.accounting_batch,
        deadline=config.accounting_deadline,
        # The whole submission, environment build included, as restart recovery
        # bounds it: an attempt's worker sbatch never starts later than this.
        submission_limit=recovery_threshold(config).total_seconds(),
        inventory=admission.profile.gpu_types,
    )


def build_observer(
    config: ControllerConfig, admission: RegistryAdmission | None
) -> AttemptObserver | None:
    """
    The served Platform's batched observation of its live attempts' Slurm states
    (#462), or `None` while `NEST_OBSERVE_INTERVAL` is unset (the default) or
    without the Execution Registry. It shares the admission's backend, and so its
    SSH transport, with every other Slurm query of this Controller. An attempt
    whose job completed but whose outcome record is missing is failed after the
    same grace as the settle sweep ([`controller.settle_threshold`]).
    """
    if config.observe_interval is None or admission is None:
        return None
    logger.info(
        "Slurm observation pass platform_id=%s interval=%g chunk=%s",
        admission.platform_id,
        config.observe_interval,
        admission.backend.STATUS_CHUNK,
    )
    return AttemptObserver(
        admission, interval=config.observe_interval, pending_grace=settle_threshold(config)
    )


def build_archive(
    config: ControllerConfig, database: Database | None, admission: RegistryAdmission | None
) -> RunArchiver | None:
    """
    The run archive (#392, #431 Phase 1), or `None` when `NEST_ARCHIVE_BACKEND` is
    `none` (the default) or there is no Execution Registry. Sets the admission's
    fallback reads and returns the served Platform's archiver, which shares the
    admission's backend, and so its SSH transport.
    """
    if config.archive_backend == "none" or admission is None or database is None:
        return None
    store: ArchiveStore
    if config.archive_backend == "s3":
        s3 = config.archive_s3
        assert s3 is not None
        store = S3ArchiveStore(
            bucket=s3.bucket,
            region=s3.region,
            access_key_id=s3.access_key_id,
            secret_access_key=s3.secret_access_key.reveal(),
            endpoint_url=s3.endpoint_url,
            path_style=s3.path_style,
            prefix=s3.prefix,
        )
    else:
        assert config.archive_local_dir is not None
        store = LocalArchiveStore(config.archive_local_dir)
        logger.warning(
            "NEST_ARCHIVE_BACKEND=local: the run archive is a local directory, for development "
            "and tests only; it is not a durable deployment archive"
        )
    index = ArchiveIndex(database)
    admission.archive = ArchiveReader(index, store)
    sweeper = None
    if config.archive_sweep:
        assert config.retention_days is not None
        sweeper = RunSweeper(
            index,
            store,
            admission.backend,
            admission.platform_id,
            retention=timedelta(days=config.retention_days),
            batch=config.archive_batch,
            audit=AuditLog(database),
        )
    logger.info(
        "Run archiver platform_id=%s backend=%s interval=%g batch=%s sweep=%s retention_days=%s",
        admission.platform_id,
        config.archive_backend,
        config.archive_interval,
        config.archive_batch,
        "on" if sweeper is not None else "off",
        config.retention_days,
    )
    return RunArchiver(
        index,
        store,
        admission.backend,
        admission.platform_id,
        interval=config.archive_interval,
        batch=config.archive_batch,
        sweeper=sweeper,
    )


def build_session_cleaner(
    config: ControllerConfig, database: Database | None
) -> SessionCleaner | None:
    """
    The clean-up of the sessions of ended logins (#508), or `None` when
    `NEST_AUTH_SESSION_CLEANUP_INTERVAL` is unset (the default).
    """
    interval = config.session_cleanup_interval
    if interval is None or database is None:
        return None
    logger.info("Session clean-up enabled interval=%g", interval)
    return SessionCleaner(database, interval=interval)


SCRATCH_BATCH = 50
"""Most input.pkl deletions one scratch maintenance pass makes."""


def build_scratch(
    config: ControllerConfig, database: Database | None, admission: RegistryAdmission | None
) -> ScratchMaintainer | None:
    """
    Scratch maintenance of the served Platform (#431 Phase 2, PR C), or `None`
    when none of its tasks is enabled (the default) or there is no Execution
    Registry. Shares the admission's backend, and so its SSH transport.
    """
    enabled = config.input_delete_at_terminal or config.env_gc_days is not None
    if not (enabled or config.disk_check) or admission is None or database is None:
        return None
    logger.info(
        "Scratch maintenance platform_id=%s interval=%g input_delete=%s env_gc_days=%s disk=%s",
        admission.platform_id,
        config.scratch_interval,
        "on" if config.input_delete_at_terminal else "off",
        config.env_gc_days,
        "on" if config.disk_check else "off",
    )
    return ScratchMaintainer(
        ScratchIndex(database),
        admission.backend,
        admission.platform_id,
        interval=config.scratch_interval,
        batch=SCRATCH_BATCH,
        delete_inputs=config.input_delete_at_terminal,
        after_archive=config.archive_backend != "none",
        env_gc_days=config.env_gc_days,
        disk=(
            DiskThresholds(config.disk_high_percent, config.disk_critical_percent)
            if config.disk_check
            else None
        ),
        audit=AuditLog(database),
    )


def build_file_sets(config: ControllerConfig, database: Database | None) -> FileSetRpc | None:
    """
    The calls of the file sets (#527) on the database, with what a Project may hold
    from `NEST_FILES_PROJECT_BYTES` and `NEST_FILES_RETENTION_DAYS`; `None` without a
    database. The file store is off until a PR of #527 gives one: a call that needs it
    answers "unavailable, try again".
    """
    if database is None:
        return None
    return FileSetRpc(
        FileSetService(database),
        FileLimits(
            project_bytes=config.files_project_bytes,
            retention_days=config.files_retention_days,
        ),
    )


def build_server(config: ControllerConfig, guard: RpcGuard | None = None) -> grpc.Server:
    """
    The bounded gRPC server (H07): `max_workers` threads, at most
    `max_concurrent_rpcs` RPCs running or queued (more are refused with
    `RESOURCE_EXHAUSTED`), and the message, metadata and PING bounds of
    [`rpc_guard.server_options`].
    """
    rpc = config.rpc
    return grpc.server(
        futures.ThreadPoolExecutor(max_workers=rpc.max_workers, thread_name_prefix="nest-rpc"),
        interceptors=[guard or RpcGuard(rpc)],
        options=server_options(rpc),
        maximum_concurrent_rpcs=rpc.max_concurrent_rpcs,
    )


def record_start(config: ControllerConfig, database: Database | None) -> None:
    """
    Records the Controller's security-relevant configuration in the audit log:
    whether each protection is on and where credentials come from, never a value.
    """
    AuditLog(database).record(
        "controller.started",
        "succeeded",
        interface="controller",
        details={
            "auth": config.auth,
            "tls": config.tls is not None,
            "allow_plaintext": config.allow_plaintext,
            "allowed_projects": (
                "*" if "*" in config.allowed_projects else len(config.allowed_projects)
            ),
            "provider_approvals": config.provider_approvals,
            "executor": config.executor,
            "default_platform": config.default_platform,
            # Kept for audit consumers written before HPC Platforms; same value.
            "default_provider": config.default_platform,
            "ssh_modes_allowed": ",".join(config.ssh.allowed_modes),
            "ssh_identity_inline": config.ssh.private_key is not None,
            "database_sslmode": (config.database.effective_sslmode if config.database else None),
            "email_enabled": config.email is not None,
            "google_sign_in": config.google is not None,
            "execution_registry": config.execution_registry,
            "legacy_workers": config.legacy_workers,
            "execution_authorities": ",".join(config.execution_authorities),
            "grpc_allowed_peers": len(config.rpc.allowed_peers),
            "grpc_trusted_proxies": len(config.rpc.trusted_proxies),
            "grpc_peer_rate": config.rpc.peer_rate,
            "grpc_user_rate": config.rpc.user_rate,
            "grpc_max_message_bytes": config.rpc.max_message_bytes,
            "local_execution": config.rpc.local_execution,
            "admission_limits": config.limits.summary(),
            "admission_policy": config.limits.policy,
            "public_pilot": config.public_pilot,
        },
    )


def _add_port(server, config: ControllerConfig) -> int:
    if config.tls is None:
        return server.add_insecure_port(config.bind)
    credentials = grpc.ssl_server_credentials([config.tls.credentials()])
    return server.add_secure_port(config.bind, credentials)


def main():
    """
    Validates the configuration, starts the controller, and waits until it stops.

    Reads every setting through [`config.load_controller_config`]; see
    *Environment variables and defaults* for the contract. Invalid settings are
    all reported at once, before the listener starts, and the process exits with
    status 2. When `NEST_DATABASE_URL` is set, the database must be reachable and
    its schema current (see [`controller.open_database`]); otherwise the process
    exits with status 3 instead of running without persistence. Email delivery
    starts only with `NEST_EMAIL_ENABLED=true` and never contacts the SMTP server
    at startup (see [`mail.start_email_service`]). Google sign-in is served on
    `NEST_AUTH_HTTP_BIND` only when `NEST_GOOGLE_CLIENT_ID` is set, and never
    contacts Google at startup (see [`auth.start_auth_service`]). Serves RPCs on the
    bounded server of [`controller.build_server`] (`NEST_GRPC_*`, four worker threads
    by default) with port reuse disabled; with port 0 in `NEST_CONTROLLER_BIND` the
    system picks a free port, and the `Controller listening` log line reports the
    address actually bound. Uses TLS when
    `NEST_TLS_CERT_FILE` and `NEST_TLS_KEY_FILE` are set. Handles SIGTERM and SIGINT
    by allowing active RPCs up to ten seconds to finish.

    Raises:
        `SystemExit`: If the configuration is invalid.
    """
    configure_logging()
    try:
        settings = config_file.resolve(os.environ)
    except ConfigError as exc:
        logger.error("%s", exc)
        raise SystemExit(2) from None
    # The file's values join the process environment where it leaves them unset, so
    # every reader (logging, workers, child processes) sees one configuration.
    config_file.apply(settings, os.environ)
    configure_logging()
    logger.info("Controller configuration file %s", settings.describe())
    for message in config_file.warnings(settings):
        logger.warning("Configuration warning: %s", message)
    try:
        config = load_controller_config(settings.environ)
    except ConfigError as exc:
        logger.error("%s", ConfigError(settings.annotate(exc.problems)))
        raise SystemExit(2) from None
    for message in config.warnings:
        logger.warning("Configuration warning: %s", message)
    if config.tls is not None and config.tls.key_pem is not None:
        register_secret(config.tls.key_pem.reveal())

    try:
        database = open_database(config)
        jobs = (
            JobStore(
                database,
                config.platform.id,
                platform_id=environment_platform_id(database, config.platform.id),
            )
            if database is not None and config.platform is not None
            else None
        )
    except DatabaseError as exc:
        logger.error("%s", exc)
        raise SystemExit(3) from None
    email = start_email_service(config.email, database)
    # Stored runtime settings and this replica's heartbeat (#428). The database owns an
    # imported section; replicas reload on NOTIFY and freshen their drift reports.
    settings_monitor = SettingsMonitor(settings, database, nest_version=nest_version).start()

    guard = RpcGuard(config.rpc)
    server = build_server(config, guard)

    try:
        slurm_backend = build_backend(config)
    except BundleError as exc:
        logger.error("NEST_WORKER_BUNDLE is unusable: %s", exc)
        raise SystemExit(3) from None
    stage_worker_bundle(slurm_backend)
    access = build_access(config, database)
    try:
        admission = build_admission(config, database, slurm_backend, access)
    except DatabaseError as exc:
        logger.error("%s", exc)
        raise SystemExit(3) from None
    sweeper = (
        RecoverySweeper(
            admission,
            recovery_threshold(config),
            interval=300,
            settle_after=settle_threshold(config),
            abandon_after=timedelta(seconds=config.admission_abandon_after),
            reconciler=build_reconciler(config, admission) if admission is not None else None,
            expire_support_access=(
                ProjectStore(database).expire_support_access if database is not None else None
            ),
        )
        # Without the registry the sweep only removes expired support access.
        if admission is not None or database is not None
        else None
    )

    collector = build_collector(config, database, admission)
    observer = build_observer(config, admission)
    archiver = build_archive(config, database, admission)
    scratch = build_scratch(config, database, admission)
    session_cleaner = build_session_cleaner(config, database)

    detached = DetachedRunner(DETACHED_PREPARATIONS) if admission is not None else None
    packages = build_packages(config, admission, detached)
    execution_pb2_grpc.add_ExecutionServiceServicer_to_server(
        ExecutionService(
            slurm_backend,
            executor=config.executor,
            jobs=jobs,
            access=access,
            admission=admission,
            guard=guard,
            local_execution=config.rpc.local_execution,
            detached=detached,
            packages=packages,
            file_sets=build_file_sets(config, database),
        ),
        server,
    )

    stopping = False
    started = False

    def stop_server(signum, frame):
        """Stops accepting RPCs and gives active calls ten seconds to finish."""
        nonlocal stopping
        stopping = True
        logger.info("Controller stopping signal=%s", signum)
        if packages is not None:
            # First, so that calls that wait for packages end within the grace period.
            packages.close()
        if started:
            # Never stop the server while start() is still running.
            server.stop(grace=10)

    signal.signal(signal.SIGTERM, stop_server)
    signal.signal(signal.SIGINT, stop_server)

    auth = None
    try:
        logger.info("Controller configuration %s", json.dumps(config.summary(), sort_keys=True))
        port = _add_port(server, config)
        if not port:
            raise RuntimeError(f"Cannot bind Controller to {config.bind}")
        # The port actually bound: `NEST_CONTROLLER_BIND` may name port 0.
        listening = f"{config.bind.rpartition(':')[0]}:{port}"
        if sweeper is not None:
            # Attempts a stopped Controller left without a Slurm job ID become
            # unknown before any new submission is admitted.
            sweeper.start()
        if collector is not None:
            collector.start()
        if observer is not None:
            observer.start()
        if archiver is not None:
            archiver.start()
        if scratch is not None:
            scratch.start()
        if session_cleaner is not None:
            session_cleaner.start()
        if packages is not None:
            packages.start()
        if stopping:
            return
        server.start()
        started = True
        if stopping:
            # The handler did not stop the server while start() was running.
            server.stop(grace=10)
            server.wait_for_termination()
            return
        record_start(config, database)
        auth = start_auth_service(
            config.google,
            database,
            bootstrap_admin_email=config.bootstrap_admin_email,
            email=email,
            provider_policy=(
                ProviderPolicy(
                    config.provider_approvals, config.default_platform or config.executor
                )
                if config.auth == "session"
                else None
            ),
            # The Console reports the same eligibility the SDK's Project selection gets.
            eligibility=access,
            # Shown beside the Project usage limits only where admission applies them.
            admission_limits=config.limits if config.execution_registry == "required" else None,
            # The Console's Executions pages read the registry through `access`.
            admission=admission,
            # One per-User budget for those pages' SSH-reaching routes and the RPCs.
            execution_limiter=guard.users,
            runtime_settings=settings_monitor,
            workload=(
                WorkloadExchange(config.workload, database)
                if config.workload is not None and database is not None
                else None
            ),
        )
        if config.workload is not None:
            logger.info(
                "CI workload identity enabled audience=%s token_ttl=%g: service principals "
                "get no Controller HPC authority",
                config.workload.audience,
                config.workload.token_ttl,
            )
        if not stopping:
            logger.info(
                "Controller listening address=%s executor=%s slurm_configured=%s tls=%s auth=%s "
                "database=%s email=%s google_sign_in=%s",
                listening,
                config.executor,
                slurm_backend is not None,
                config.tls is not None,
                config.auth,
                database.describe() if database else "none",
                "enabled" if email.enabled else "disabled",
                auth.address or "disabled",
            )
        server.wait_for_termination()
    except KeyboardInterrupt:
        logger.info("Controller interrupted")
    except BaseException:
        logger.exception("Controller stopped unexpectedly")
        raise
    finally:
        if packages is not None:
            packages.close()
        server.stop(grace=0)
        if packages is not None:
            packages.join(2)
        if detached is not None:
            # Daemon threads: an execution still preparing is settled by restart
            # recovery from its durable fence, never resubmitted.
            detached.shutdown(wait=False)
        if sweeper is not None:
            sweeper.stop()
        if collector is not None:
            collector.stop()
        if observer is not None:
            observer.stop()
        settings_monitor.stop()
        if archiver is not None:
            archiver.stop()
        if scratch is not None:
            scratch.stop()
        if session_cleaner is not None:
            session_cleaner.stop()
        if auth is not None:
            auth.stop()
        if email.worker is not None:
            email.worker.stop(timeout=10)
        if database is not None:
            database.close()
        logger.info("Controller stopped")


if __name__ == "__main__":
    from .controller_cli import main as cli

    # Passes this module's own `main`, so `python -m` does not import it a second time.
    raise SystemExit(cli(serve=main))
