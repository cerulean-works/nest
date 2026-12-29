"""
Registry-backed admission and lifecycle of Controller submissions (C01).

[`admission.RegistryAdmission`] is the one path every Slurm submission of a
registry-backed Controller (`NEST_EXECUTION_REGISTRY=required`) takes, for both
`Execute` and `SubmitJob`. Before anything irreversible happens on the cluster it:

1. selects the Platform with [`authz.PlatformCatalog.select_platform`] for the
   authenticated caller and the immutable Project (an ineligible Platform is
   refused, never replaced), checks that this Controller serves it, and resolves
   the execution authority (D01) with [`authz.AuthorityResolver`] from the
   deployment, Platform and Project policies and, for `user_owned`, the caller's
   verified HPC binding (D02), before any login node is selected;
2. lets the server choose an approved login node for the Platform's transport mode
   ([`authz.PlatformCatalog.select_login_node`]);
3. takes the HPC identity from the server's own records (an
   [`admission.HPCIdentitySource`]), never from the client;
4. resolves the Slurm account with D08's [`authz.AccountResolver`];
5. registers the execution and durably records its `submitting` attempt, with every
   resolved option and its provenance, the Platform, the login-node snapshot, the
   mode, the HPC identity, the account and its origin, and the source and
   environment digests ([`db.ExecutionRegistry.register`] and
   [`db.ExecutionRegistry.begin_attempt`], each committed before it returns).

Only then does the caller run `sbatch`. A refusal or a database failure at any of
these steps leaves nothing submitted, and the Controller never falls back to the
legacy path. Afterwards the attempt follows what happened: `submitted` with the
Slurm job ID, `failed` when Slurm or SSH refused it, `unknown` when `sbatch` may
have run but no job ID arrived (it is never resubmitted; see
[`db.ExecutionRegistry.reconcile`]), and `running`, `succeeded`, `failed` or
`cancelled` as Slurm reports it.

A remote call whose function raised still completes in Slurm (`COMPLETED`): the
worker returns the remote error record as its result. Its attempt is recorded as
`failed` with `slurm_state` `COMPLETED` and error kind `remote_application_error`
(see [`admission.completion`]), decided from the worker's plain-JSON outcome
record ([`outcome`]), never by unpickling the result; the execution stays open
for a retry. Before staging, the worker protocol the deployed script declares is
pinned on the attempt ([`admission.RegistryAdmission.pin_worker_protocol`]): a
protocol 2 attempt has its own artifact directory, so a retry never touches an
earlier attempt's result or record, and its completion is never a success
without a record. Every path that settles a `COMPLETED` job (`Execute`,
[`admission.RegistryAdmission.observe`] for `GetJobStatus`, and
[`admission.RegistryAdmission.settle`]) decides the same way, from the
attempt's own directory, so none of them records an application failure as a
success.

Execution authority (D01): a `user_owned` (Mode B, User SSH Proxy) submission
that the policies permit and whose caller has a verified binding is still refused
(`user_owned_transport_unavailable`): this Controller has no user-owned SSH
session transport yet (D03/D05). It never runs such a job with its own
credentials, and never falls back to `controller_owned`. Every admitted attempt
pins its authority and the policy versions it was admitted under.

Legacy transport Mode B (`NEST_SLURM_SSH_MODE=B`, the Controller's managed-key
SSH) keeps its meaning and is not reinterpreted as a User's session: the default
[`admission.ControllerIdentitySource`] still refuses it
(`hpc_binding_unavailable`), and even a verified identity is refused at the
transport step (`mode_b_transport_unavailable`), until D09 routes it.

Service principals (D10): a [`authz.ServiceCaller`] already authorized for
`run.submit` takes the same path with its own steps 1 to 4. The Platform is
only the one this Controller serves, still granted to the Project (a named other
Platform is refused as not found); the authority is `controller_owned` or
nothing; the transport mode must be A; the HPC identity is the Controller's own;
and the account is the Project's mapped default for Mode A (naming an account is
refused). Nothing falls back to a User's identity, Mode B or another account.
The execution is registered as the principal's, and step 5 rechecks its service
session, trust policy, principal and `run.submit` grant under lock in the
transaction that records the attempt, as it rechecks a User's membership.

Admission limits (F02a): with [`config.AdmissionLimits`], step 5 also rechecks the
submitter's session and membership and reserves the attempt's CPUs, GPUs and
walltime against per-owner (a User, or a service principal counted on its own as
one owner), per-Project and per-Platform bounds, atomically with
the attempt (see [`db.ExecutionRegistry.begin_attempt`]). The reservation is held
while the attempt is live and released only when it reaches a final state:
`succeeded`, `failed` (including a failure known to precede `sbatch`) or
`cancelled`. A timeout, a lost RPC or a restart never releases it, and neither does
`unknown`. [`admission.RegistryAdmission.settle`] polls Slurm for live attempts
nobody is waiting on, so a finished job's reservation is released even when no
client asks for its status. Under `NEST_ADMISSION_POLICY=slurm` the deployment's
compute quotas are left to Slurm, while the per-minute rate, build slots,
batch-script policy and the reservation itself are kept.

Project usage limits (F02c): the CPU, GPU, node, walltime and per-Project limits
checked in that transaction are the effective ones: the smallest of the limit the
Project's Owners and Admins set, the Platform's ceiling a platform administrator
set, and the deployment's `NEST_LIMIT_*` (see [`db.limits.effective_limits`]).
Limits stored in the database are enforced under either admission policy. A
refusal names the limit's source in its audit details (`limit_source`).
"""

from __future__ import annotations

import dataclasses
import hashlib
import threading
import time
from collections.abc import Callable, Collection, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

import grpc

from . import signals
from ._logging import get_logger, redact
from .audit import AuditLog
from .authz.accounts import (
    AccountResolution,
    AccountResolutionError,
    AccountResolver,
    HPCIdentity,
    resolve_account,
)
from .authz.hpc_access import AuthorityDecision, AuthorityRefusedError, AuthorityResolver
from .authz.platforms import (
    PlatformCatalog,
    PlatformResolutionError,
    PlatformSelection,
    select_endpoint,
)
from .authz.policy import Principal
from .authz.workload import ServiceCaller, actor_fields
from .backends.slurm import (
    BATCH_SCRIPT_LIMIT,
    ENVIRONMENT_BUILD_TIME,
    WORKER_DEFAULT_MEMORY_MB,
    BuildEvent,
    InvalidShapeError,
    SlurmBackend,
    SlurmJobInfo,
    batch_script_gpu_requests,
    batch_script_translated_directives,
    batch_script_unsupported_character,
    batch_script_unsupported_directive,
    batch_script_unsupported_option,
    check_worker_shape,
    environment_build_allocation,
    operator_side_build_failure,
    worker_shape,
)
from .config import (
    AUTO_PARTITION,
    WORKER_JOB_NAME,
    AdmissionLimits,
    JobShapePolicy,
    PartitionPolicy,
    PlatformProfile,
    call_memory_mb,
    environment_build_problem,
    slurm_job_name,
    slurm_time_seconds,
)
from .db.connection import Database, DatabaseError
from .db.executions import (
    FINAL_ATTEMPT_STATUSES,
    AccountNotPermittedError,
    AdmissionLimitError,
    AlreadyFinalError,
    Attempt,
    AttemptInFlightError,
    AuthorityNotPermittedError,
    BindingNotVerifiedError,
    CallIdentity,
    CancelResult,
    Execution,
    ExecutionClosedError,
    ExecutionRegistry,
    ExecutionRegistryError,
    GpuTypeCap,
    GpuTypeNotPermittedError,
    HPCPrincipal,
    IdempotencyConflictError,
    InvalidTransitionError,
    LimitPreflight,
    PartitionNotPermittedError,
    PlatformUnavailableError,
    ProviderNotApprovedError,
    Reservation,
    ResolvedOption,
    SlurmGrantNotPermittedError,
    Submitter,
    SubmitterNotAuthorizedError,
    check_request_limits,
)
from .db.platforms import (
    EndpointNotApprovedError,
    LoginEndpoint,
    NoLoginNodeError,
    Platform,
    PlatformNotFoundError,
)
from .error_texts import Submitted, submitted
from .errors import (
    DatabaseUnavailableError,
    GpuRuntimeMismatchError,
    InfrastructureError,
    RemoteCommandError,
    ResultTooLargeError,
    SharedArtifactsRetryError,
    SlurmJobError,
    SubmissionUnknownError,
    WorkerProtocolError,
)
from .gpu_types import (
    GpuTypeEntitlement,
    GpuTypeError,
    ResolvedGpuType,
    attributed_gpu_type,
    requested_digest_gpu_type,
    resolve_gpu_type,
)
from .outcome import (
    WORKER_PROTOCOL,
    InvalidOutcomeError,
    OutcomeUnreadableError,
    RemoteOutcome,
)
from .partition_discovery import (
    Candidate,
    DiscoveryUnavailableError,
    Exclusion,
    PlacementDecision,
    PlacementRefusedError,
    PlacementRequest,
    discover,
    select_placement,
)
from .slurm_options import (
    SBATCH,
    ResolvedSlurmOptions,
    SlurmEntitlement,
    SlurmOptionError,
    SlurmOptions,
    requested_digest_options,
)
from .slurm_options import resolve as resolve_slurm_options

if TYPE_CHECKING:
    from .archive import ArchiveReader
    from .submission_reconcile import SubmissionReconciler

logger = get_logger("nest.admission")

PARTITION_AUTO_GRANT = ("partition_auto", "true")
"""The Slurm grant (migration 0036) that lets calls charging a Project's linked
account on a Platform ask for automatic placement (`partition="auto"`)."""

PLACEMENT_REFUSALS = {
    "disabled": ("partition_auto_not_permitted", grpc.StatusCode.PERMISSION_DENIED),
    "stale": ("partition_auto_stale", grpc.StatusCode.UNAVAILABLE),
    "invalid": ("partition_auto_invalid", grpc.StatusCode.INVALID_ARGUMENT),
    "no_candidates": ("partition_auto_no_candidates", grpc.StatusCode.FAILED_PRECONDITION),
}
"""Error kind and status of each [`partition_discovery.PlacementRefusedError`] code."""

__all__ = [
    "Admission",
    "AdmissionRefusedError",
    "BuildSlot",
    "ControllerIdentitySource",
    "DuplicateSubmissionError",
    "HPCIdentitySource",
    "RecoverySweeper",
    "RegistryAdmission",
    "SubmissionFencedError",
    "SubmissionRequest",
    "TrustedHPCIdentity",
    "completion",
    "digest",
    "missing_outcome",
]

REMOTE_APPLICATION_ERROR = "remote_application_error"
"""Error kind of an attempt whose job completed but whose function raised."""

REMOTE_OUTCOME_INVALID = "remote_outcome_invalid"
"""Error kind of an attempt whose job completed with a malformed outcome record."""

REMOTE_OUTCOME_UNREADABLE = "remote_outcome_unreadable"
"""Error kind of an attempt whose outcome record is not a readable regular file."""

REMOTE_OUTCOME_MISSING = "remote_outcome_missing"
"""Error kind of a protocol 2 attempt whose job completed without an outcome record."""

REMOTE_OUTCOME_PENDING = "remote_outcome_pending"
"""
Error kind of a live attempt whose job completed but whose outcome record was not
there yet; the settle sweep decides once it has stayed so for a full threshold.
"""


_PENDING = (
    "The job completed, but its outcome record is not readable yet; the Controller "
    "reads it again before settling the attempt"
)


def build_failure_side(kind: str, reason: str | None) -> str:
    """
    The `side` of an environment build's `env_build` signal ([`signals.SIGNALS`]):
    `none` unless it failed; `operator` when its recorded reason is one the Controller
    attributed to the operator from Slurm's exit status (#427), never from log text;
    otherwise `user`.
    """
    if kind != "failed":
        return "none"
    return "operator" if operator_side_build_failure(reason) else "user"


def completion(
    remote: RemoteOutcome | InvalidOutcomeError | None,
    *,
    worker_protocol: int | None,
) -> tuple[str, str | None, str | None] | None:
    """
    How an `execution` job Slurm reports `COMPLETED` settles, from the worker's
    outcome record and the worker protocol pinned on its attempt.

    Args:
        remote: The parsed record; `None` when there is none; or the
            [`outcome.InvalidOutcomeError`] (or [`outcome.OutcomeUnreadableError`])
            raised reading it.
        worker_protocol: The attempt's pinned protocol. `None` for an attempt
            recorded before protocols were pinned.

    Returns:
        `(status, error_kind, error_message)`, or `None` when it cannot be decided
            yet. `succeeded` only when the call returned, or, for a legacy worker
            (protocol 1 or unpinned), when it wrote no record: an unverified
            success, identified by the attempt's `worker_protocol`. `failed` with
            `remote_application_error` when it raised, `remote_outcome_invalid`
            for a malformed record, `remote_outcome_unreadable` for a path that is
            not a readable regular file. A protocol 2 attempt without a record
            returns `None`: never a success (see
            [`admission.RegistryAdmission.settle`]). The message names only the
            exception type: the exception message and traceback are the caller's
            and stay in the result.
    """
    if isinstance(remote, OutcomeUnreadableError):
        return (
            "failed",
            REMOTE_OUTCOME_UNREADABLE,
            "The job completed, but its outcome record is not a readable regular file",
        )
    if isinstance(remote, InvalidOutcomeError):
        return (
            "failed",
            REMOTE_OUTCOME_INVALID,
            (
                f"The job completed, but its outcome record is invalid ({remote}); the "
                "result was returned to the caller unchanged"
            ),
        )
    if remote is not None and remote.raised:
        return (
            "failed",
            REMOTE_APPLICATION_ERROR,
            (
                f"The remote function raised {remote.error_type}; the job completed and "
                "the traceback was returned to the caller"
            ),
        )
    if remote is None and worker_protocol is not None and worker_protocol >= WORKER_PROTOCOL:
        return None
    return "succeeded", None, None


def missing_outcome() -> tuple[str, str, str]:
    """How a protocol 2 attempt whose record stayed missing for a full threshold settles."""
    return (
        "failed",
        REMOTE_OUTCOME_MISSING,
        "The job completed, but its worker wrote no outcome record; it is not a success",
    )


_ACCOUNT_DEFAULT_SOURCES = {
    "project_default": "project",
    "mode_a_operator_default": "platform",
    "mode_b_user_default": "hpc_identity",
}
_PLATFORM_DEFAULT_SOURCES = {
    "project_default": "project",
    "server_default": "server",
    "only_eligible": "catalog",
}
# Slurm states that settle an attempt observed by job status queries.
_RUNNING_STATES = ("RUNNING", "COMPLETING", "CONFIGURING", "STAGE_OUT", "SUSPENDED")
_FAILED_STATES = (
    "FAILED",
    "BOOT_FAIL",
    "DEADLINE",
    "NODE_FAIL",
    "OUT_OF_MEMORY",
    "PREEMPTED",
    "TIMEOUT",
)


GPU_TYPE_REFUSALS: dict[str, tuple[str, grpc.StatusCode]] = {
    "invalid": ("invalid_gpu_type", grpc.StatusCode.INVALID_ARGUMENT),
    "no_gpus": ("gpu_type_no_gpus", grpc.StatusCode.INVALID_ARGUMENT),
    "unsupported": ("gpu_type_unsupported", grpc.StatusCode.FAILED_PRECONDITION),
    "stale": ("gpu_type_stale", grpc.StatusCode.FAILED_PRECONDITION),
    "not_entitled": ("gpu_type_not_permitted", grpc.StatusCode.PERMISSION_DENIED),
    "unknown_partition": ("gpu_type_unknown_partition", grpc.StatusCode.FAILED_PRECONDITION),
    "unknown_type": ("gpu_type_unknown", grpc.StatusCode.INVALID_ARGUMENT),
    "mismatch": ("gpu_type_mismatch", grpc.StatusCode.INVALID_ARGUMENT),
    "unenforced": ("gpu_type_unenforced", grpc.StatusCode.FAILED_PRECONDITION),
    "limit": ("gpu_type_limit", grpc.StatusCode.INVALID_ARGUMENT),
    "incompatible_runtime": ("gpu_type_incompatible_runtime", grpc.StatusCode.FAILED_PRECONDITION),
    "incompatible_build": ("gpu_type_incompatible_build", grpc.StatusCode.FAILED_PRECONDITION),
}
"""The error kind and status of each [`gpu_types.GpuTypeError`] code when admission
refuses an explicit GPU type. Nothing is submitted for any of them."""


def digest(*parts: bytes) -> str:
    """A `sha256:<hex>` digest of `parts`, each length-prefixed."""
    hasher = hashlib.sha256()
    for part in parts:
        hasher.update(len(part).to_bytes(8, "big"))
        hasher.update(part)
    return "sha256:" + hasher.hexdigest()


class AdmissionRefusedError(Exception):
    """
    A submission was refused before anything was submitted.

    Attributes:
        reason (`str`): Machine-readable reason, such as `platform_not_served`,
            `hpc_binding_unavailable` or `not_permitted`.
        code (`grpc.StatusCode`): Status the RPC is answered with.
    """

    def __init__(
        self,
        reason: str,
        message: str,
        code: grpc.StatusCode = grpc.StatusCode.FAILED_PRECONDITION,
        details: Mapping[str, Any] | None = None,
    ):
        self.reason = reason
        self.code = code
        self.details = dict(details or {})
        super().__init__(message)


def no_gpu_refusal(platform: str, gpu: int) -> AdmissionRefusedError:
    """
    The refusal of a call with `gpu` GPUs on `platform`, a CPU-only Platform
    (`NEST_PLATFORM_<ID>_GPU=none`): `platform_has_no_gpu`, `FAILED_PRECONDITION`.
    """
    return AdmissionRefusedError(
        "platform_has_no_gpu",
        f"Platform {platform!r} is CPU only: it has no GPUs, but this call asks for "
        f"gpu={gpu}. Leave gpu unset (or 0) to run on its CPUs, or choose a Platform "
        "with GPUs. Nothing was submitted",
        grpc.StatusCode.FAILED_PRECONDITION,
        {"platform": platform, "gpu": gpu},
    )


def no_gpu_script_refusal(platform: str, directives: tuple[str, ...]) -> AdmissionRefusedError:
    """
    The refusal of a batch script whose `#SBATCH` directives ask for GPUs on
    `platform`, a CPU-only Platform: `platform_has_no_gpu`, `FAILED_PRECONDITION`.
    Nest never removes a caller's own GPU request.
    """
    shown = ", ".join(directive[:80] for directive in directives[:5])
    return AdmissionRefusedError(
        "platform_has_no_gpu",
        f"Platform {platform!r} is CPU only: it has no GPUs, but the batch script asks "
        f"for GPUs in its #SBATCH directives ({shown}). Remove them to run on its CPUs, "
        "or choose a Platform with GPUs. Nothing was submitted",
        grpc.StatusCode.FAILED_PRECONDITION,
        {"platform": platform, "gpu_directives": list(directives[:5])},
    )


def unsupported_directive_refusal(
    platform: str, prefixes: tuple[str, ...]
) -> AdmissionRefusedError:
    """
    The refusal of a batch script using another scheduler's directives (`#PBS`,
    `#BSUB`), which `sbatch` would translate, on `platform`, a CPU-only Platform:
    `unsupported_batch_directive`, `FAILED_PRECONDITION`.
    """
    return AdmissionRefusedError(
        "unsupported_batch_directive",
        f"Platform {platform!r} is CPU only, and its batch scripts may use only #SBATCH "
        f"directives, whose GPU requests Nest checks; this one uses {', '.join(prefixes)}. "
        "Write them as #SBATCH options. Nothing was submitted",
        grpc.StatusCode.FAILED_PRECONDITION,
        {"platform": platform, "directives": list(prefixes)},
    )


def unsupported_directive_line_refusal(platform: str, line: int, why: str) -> AdmissionRefusedError:
    """
    The refusal of a batch script with an `#SBATCH`/`#SLURM` line outside the strict
    directive grammar of `platform`, a CPU-only Platform (see
    [`backends.slurm.batch_script_unsupported_directive`]):
    `unsupported_batch_directive`, `FAILED_PRECONDITION`.
    """
    return AdmissionRefusedError(
        "unsupported_batch_directive",
        f"Platform {platform!r} is CPU only, and its batch scripts' #SBATCH directives "
        "may use only options written as -x, -x value, --name, --name=value or --name "
        "value, separated by spaces or tabs, with values of letters, digits and "
        f"._:,=/@%+- (no quotes, escapes, $, ` or # comments); line {line} has {why}. "
        "Nothing was submitted",
        grpc.StatusCode.FAILED_PRECONDITION,
        {"platform": platform, "line": line},
    )


def unsupported_option_refusal(
    platform: str, line: int, option: str, why: str
) -> AdmissionRefusedError:
    """
    The refusal of a batch script with a directive option a CPU-only Platform does
    not allow (see [`backends.slurm.batch_script_unsupported_option`]):
    `unsupported_batch_option`, `FAILED_PRECONDITION`.
    """
    return AdmissionRefusedError(
        "unsupported_batch_option",
        f"Platform {platform!r} is CPU only, and its batch scripts' #SBATCH directives "
        "may use only -J/--job-name, -N/--nodes, -n/--ntasks, --ntasks-per-node, "
        "-c/--cpus-per-task, --mem, --mem-per-cpu, -t/--time, -o/--output, -e/--error, "
        "-a/--array, -d/--dependency, --open-mode, --mail-type, --mail-user, --comment, "
        "--signal, --requeue, --no-requeue, -D/--chdir and --export, spelled out in "
        f"full; on line {line}, {option} {why}. Nest sets the partition and account "
        "itself. Nothing was submitted",
        grpc.StatusCode.FAILED_PRECONDITION,
        {"platform": platform, "line": line, "option": option},
    )


def unsupported_characters_refusal(
    platform: str, character: str, line: int
) -> AdmissionRefusedError:
    """
    The refusal of a batch script with a character Nest cannot read as sbatch does
    (`\r`, `\v`, `\f`, NUL) on `platform`, a CPU-only Platform:
    `unsupported_batch_characters`, `FAILED_PRECONDITION`.
    """
    return AdmissionRefusedError(
        "unsupported_batch_characters",
        f"Platform {platform!r} is CPU only, and its batch scripts are checked for GPU "
        f"requests, which needs plain lines; this one has the character {character} on "
        f"line {line}. "
        "Save it with Unix line endings (\\n) and without \\r, \\v, \\f or NUL "
        "characters. Nothing was submitted",
        grpc.StatusCode.FAILED_PRECONDITION,
        {"platform": platform, "character": character, "line": line},
    )


def unreadable_script_refusal(error: InfrastructureError) -> AdmissionRefusedError:
    """
    The refusal of a batch script a CPU-only Platform could not read to check:
    `batch_script_unreadable`. Only the kind of failure is shown; the Controller
    log keeps the rest.
    """
    too_large = isinstance(error, ResultTooLargeError)
    return AdmissionRefusedError(
        "batch_script_unreadable",
        (
            f"The batch script is larger than {BATCH_SCRIPT_LIMIT} bytes"
            if too_large
            else "The batch script could not be read from the working directory to check "
            "its #SBATCH directives"
        )
        + ", and a Platform without GPUs submits only a script it has checked. "
        "Nothing was submitted",
        (
            grpc.StatusCode.FAILED_PRECONDITION
            if too_large or isinstance(error, RemoteCommandError)
            else grpc.StatusCode.UNAVAILABLE
        ),
    )


def checked_batch_script(backend: SlurmBackend, platform: str, workdir: str, script: str) -> bytes:
    """
    Reads `script` from `workdir` on a CPU-only Platform and returns its bytes when it
    has only plain `\n` lines (see
    [`backends.slurm.batch_script_unsupported_character`]), uses no other
    scheduler's directives `sbatch` would translate (see
    [`backends.slurm.batch_script_translated_directives`]), writes every `#SBATCH`
    line in the strict grammar (see
    [`backends.slurm.batch_script_unsupported_directive`]), no directive asks for
    GPUs (see [`backends.slurm.batch_script_gpu_requests`]), and every directive
    option is on the allowlist (see
    [`backends.slurm.batch_script_unsupported_option`]); the caller submits exactly
    those bytes. Raises [`admission.AdmissionRefusedError`]
    otherwise, before anything is registered or submitted.
    """
    try:
        text = backend.read_batch_script(workdir, script)
    except InfrastructureError as exc:
        logger.warning("Batch script could not be checked script=%s: %s", script, exc)
        raise unreadable_script_refusal(exc) from None
    decoded = text.decode(errors="replace")
    unsupported = batch_script_unsupported_character(decoded)
    if unsupported is not None:
        raise unsupported_characters_refusal(platform, *unsupported)
    translated = batch_script_translated_directives(decoded)
    if translated:
        raise unsupported_directive_refusal(platform, translated)
    unparsable = batch_script_unsupported_directive(decoded)
    if unparsable is not None:
        raise unsupported_directive_line_refusal(platform, *unparsable)
    directives = batch_script_gpu_requests(decoded)
    if directives:
        raise no_gpu_script_refusal(platform, directives)
    # The allowlist is what keeps every other option out; the GPU check above only
    # gives a GPU request its clearer refusal.
    disallowed = batch_script_unsupported_option(decoded)
    if disallowed is not None:
        raise unsupported_option_refusal(platform, *disallowed)
    return text


_PER_REQUEST_LIMITS = frozenset(
    {
        "cpu_per_request",
        "gpu_per_request",
        "nodes_per_request",
        "walltime",
        "walltime_unbounded",
        "memory_per_node",
    }
)


def _limit_refusal(exc: AdmissionLimitError) -> AdmissionRefusedError:
    """
    A refusal for an admission limit: per-request bounds are the caller's to fix.
    Its details name the limit's source (`deployment`, `project` or
    `platform_ceiling`, F02c) and, for a per-Project limit, its scope.
    """
    details: dict[str, Any] = {
        "limit": exc.limit,
        "current": exc.current,
        "requested": exc.requested,
        "limit_source": exc.source,
    }
    if exc.scope is not None:
        details["limit_scope"] = exc.scope
    return AdmissionRefusedError(
        f"limit_{exc.reason}",
        str(exc),
        (
            grpc.StatusCode.FAILED_PRECONDITION
            if exc.reason in _PER_REQUEST_LIMITS
            else grpc.StatusCode.RESOURCE_EXHAUSTED
        ),
        details,
    )


def _memory_mb(request: SubmissionRequest) -> int | None:
    """
    A request's own memory per node in MiB, or `None` when it sets none. The
    Controller validated it before admission; a batch script never carries one.
    """
    if request.kind != "execution" or not request.memory:
        return None
    try:
        return call_memory_mb(request.memory)
    except ValueError as exc:
        raise AdmissionRefusedError(
            "invalid_memory", f"{exc}; nothing was submitted", grpc.StatusCode.INVALID_ARGUMENT
        ) from None


class DuplicateSubmissionError(Exception):
    """
    An idempotent repeat of a request Slurm already accepted. Nothing was submitted
    again.

    Attributes:
        execution ([`db.executions.Execution`]): The existing execution.
        attempt ([`db.executions.Attempt`]): Its latest attempt, which has a Slurm
            job ID.
    """

    def __init__(self, execution: Execution, attempt: Attempt):
        self.execution = execution
        self.attempt = attempt
        super().__init__(
            f"Execution {execution.execution_id} was already submitted"
            + (f" as Slurm job {attempt.slurm_job_id}" if attempt.slurm_job_id else "")
            + "; it is not submitted again"
        )


class SubmissionFencedError(Exception):
    """
    The attempt's durable `sbatch` fence refused: it was cancelled, or restart
    recovery settled it, before the `sbatch` about to run, which then didn't run.

    Attributes:
        cancelled (`bool`): Whether a cancellation closed the fence.
        status (`str | None`): The attempt's status when the fence refused.
    """

    def __init__(self, message: str, *, cancelled: bool, status: str | None):
        super().__init__(message)
        self.cancelled = cancelled
        self.status = status


def _slurm_attempt_options(slurm: ResolvedSlurmOptions) -> dict[str, ResolvedOption]:
    """
    The attempt's provenance of its structured Slurm options: one option per resolved
    value, named by section (`srun.cpu_bind`), with its origin (`request`, or the
    layer whose default it is), and `slurm.profile`, the profile resolved against.
    """
    options = {
        f"{option.section}.{option.name}": (
            ResolvedOption.requested(option.value)
            if option.origin == "request"
            else ResolvedOption.defaulted(option.value, option.origin)
        )
        for option in slurm.options
    }
    profile = {"id": slurm.profile_id, "version": slurm.profile_version}
    options["slurm.profile"] = (
        ResolvedOption.requested(profile)
        if slurm.profile_origin == "request"
        else ResolvedOption.defaulted(profile, "platform")
    )
    return options


def _already_finished(exc: InfrastructureError) -> bool:
    """Whether `scancel` refused because the job had already finished or left Slurm."""
    text = str(exc).lower()
    return "already completing or completed" in text or "invalid job id" in text


@dataclass(frozen=True)
class SubmissionRequest:
    """
    What a caller asked for, exactly as sent. Nothing here is trusted.

    Attributes:
        kind (`str`): `execution` (`Execute`) or `batch` (`SubmitJob`).
        gpu, cpu (`int`): Requested counts; `0` omits the flag.
        nodes (`int`): Nodes of a distributed call; `0` is a single process.
        platform (`str | None`): Platform asked for (`x-nest-platform`).
        account, partition, time (`str | None`): Slurm options asked for.
        memory (`str | None`): Memory per node asked for (`ExecuteRequest.memory`),
            a Slurm size such as `32G`; it overrides the Platform's
            `MEMORY_PER_GPU`.
        job_name (`str | None`): Slurm job name asked for
            (`ExecuteRequest.job_name`), before the `nest-` prefix is applied. The
            request digest holds the prefixed name, so the two spellings of one name
            are the same request.
        slurm ([`slurm_options.SlurmOptions`]): Structured Slurm options asked for
            (`ExecuteRequest.slurm`), validated already. Part of the request digest
            only when set, so the digest of a call without them is unchanged.
        workdir, script (`str | None`): The batch script (`SubmitJob`).
        script_args (`tuple[str, ...]`): Its arguments.
        source_digest (`str | None`): Digest of the serialized call (`Execute`).
        environment_digest (`str | None`): Digest of the environment files.
        project_source (`tuple[str, tuple[str, ...]] | None`): The verified digest
            and the ordered Python paths of the caller's source archive (E02), when
            the call carries one. It changes what the worker runs, so it is part of
            the request digest: one idempotency key never names two snapshots.
        idempotency_key (`str | None`): `x-nest-idempotency-key`.
        authority (`str | None`): Execution authority asked for
            (`x-nest-execution-authority`); only a request, never a grant.
        detached (`bool`): A detached `SubmitExecution` (C03), not a blocking
            `Execute`. Part of the request digest, so one idempotency key never
            names both.
        python_version (`str | None`): The client's Python major.minor
            (`ExecuteRequest.python_version`), validated already.
        function (`tuple[str, str] | None`): The called function's module and
            qualname (`ExecuteRequest.function`), validated already.
        gpu_type (`str | None`): The GPU type the call requires
            (`ExecuteRequest.gpu_type`), validated syntactically already. Part of the
            request digest only when set, so a call without one keeps its digest.

    `python_version` and `function` are recorded with each attempt for display
    and are not part of the request digest, so a retry from an SDK that sends
    them is the same request as one from an SDK that did not.
    """

    kind: str
    gpu: int = 0
    cpu: int = 0
    nodes: int = 0
    platform: str | None = None
    account: str | None = None
    partition: str | None = None
    time: str | None = None
    memory: str | None = None
    job_name: str | None = None
    slurm: SlurmOptions = field(default_factory=SlurmOptions)
    workdir: str | None = None
    script: str | None = None
    script_args: tuple[str, ...] = ()
    source_digest: str | None = None
    environment_digest: str | None = None
    project_source: tuple[str, tuple[str, ...]] | None = None
    idempotency_key: str | None = None
    authority: str | None = None
    detached: bool = False
    python_version: str | None = None
    function: tuple[str, str] | None = None
    gpu_type: str | None = None

    def requested_options(self) -> dict[str, Any]:
        """The options as requested, before any default; part of the request digest."""
        options: dict[str, Any] = {"gpu": self.gpu, "cpu": self.cpu}
        if self.nodes:
            # Only when set, so the digest of a single-process request is unchanged.
            options["nodes"] = self.nodes
        # `memory` and `job_name` only when set, so the digest of a call without them
        # is unchanged.
        for name in (
            "platform",
            "account",
            "partition",
            "time",
            "memory",
            "job_name",
            "workdir",
            "script",
        ):
            value = getattr(self, name)
            if value is not None:
                # The job name as submitted, so "train" and "nest-train" (the same
                # Slurm name) are one request under one idempotency key.
                options[name] = slurm_job_name(value) if name == "job_name" else value
        if self.kind == "batch":
            options["script_args"] = list(self.script_args)
        options.update(requested_digest_options(self.slurm))
        if self.source_digest is not None:
            options["source_digest"] = self.source_digest
        if self.environment_digest is not None:
            options["environment_digest"] = self.environment_digest
        if self.project_source is not None:
            # Only when sent, so the digest of a call without source is unchanged.
            archive_digest, python_paths = self.project_source
            options["project_source"] = {
                "digest": archive_digest,
                "python_paths": list(python_paths),
            }
        options.update(requested_digest_gpu_type(self.gpu_type))
        if self.authority is not None:
            options["execution_authority"] = self.authority
        if self.detached:
            options["detached"] = True
        return options


@dataclass(frozen=True)
class TrustedHPCIdentity:
    """
    The HPC identity a job runs as, built by the server from its own records.

    Attributes:
        identity ([`authz.HPCIdentity`]): What account selection needs.
        principal ([`db.HPCPrincipal`]): What the attempt records.
    """

    identity: HPCIdentity
    principal: HPCPrincipal


class HPCIdentitySource(Protocol):
    """
    Supplies the server-side HPC identity of a submission. Never consults client
    input: a client can neither assert a binding nor an entitlement nor a UNIX user.
    """

    def resolve(self, principal: Principal, platform: Platform, mode: str) -> TrustedHPCIdentity:
        """
        Raises:
            [`admission.AdmissionRefusedError`]: If no trusted identity exists.
        """
        ...


@dataclass(frozen=True)
class ControllerIdentitySource:
    """
    The identities this Controller can vouch for: in Mode A, the operator's own UNIX
    user from the Platform Profile (`SSH_USER`); in Mode B, none, since no verified
    per-User HPC binding exists yet, so Mode B is refused rather than run as the
    Controller.

    Args:
        profile ([`config.PlatformProfile`]): The served Platform Profile.
    """

    profile: PlatformProfile

    def resolve(self, principal: Principal, platform: Platform, mode: str) -> TrustedHPCIdentity:
        if mode == "B":
            raise AdmissionRefusedError(
                "hpc_binding_unavailable",
                "Mode B needs a verified HPC identity binding for your Nest account on "
                f"{platform.slug!r}, and this Controller has none; it never submits Mode B "
                "jobs with its own credentials",
            )
        if self.profile.ssh_user is None:
            raise AdmissionRefusedError(
                "hpc_identity_unconfigured",
                f"The operator's UNIX user for {platform.slug!r} is not configured",
            )
        return TrustedHPCIdentity(
            HPCIdentity.controller(platform.id), HPCPrincipal(unix_user=self.profile.ssh_user)
        )


@dataclass(frozen=True)
class _Authorized:
    """What [`admission.RegistryAdmission._authorize`] decided for one submission."""

    selection: PlatformSelection
    decision: AuthorityDecision
    mode: str
    endpoint: LoginEndpoint
    trusted: TrustedHPCIdentity
    resolution: AccountResolution
    account: str
    backend: SlurmBackend


@dataclass(frozen=True)
class Admission:
    """
    A submission the registry admitted: its execution and attempt are committed.

    Attributes:
        execution ([`db.executions.Execution`]): The logical execution.
        attempt ([`db.executions.Attempt`]): The `submitting` attempt.
        backend ([`backends.slurm.SlurmBackend`]): Connected to the attempt's login node.
        account (`str`): `--account`, as recorded.
        partition (`str`): `--partition`, as recorded.
        time (`str | None`): `--time`, as recorded.
        selection ([`authz.PlatformSelection`]): The Platform and why.
        resolution ([`authz.AccountResolution`]): The account and why.
    """

    execution: Execution
    attempt: Attempt
    backend: SlurmBackend
    account: str
    partition: str
    time: str | None
    selection: PlatformSelection
    resolution: AccountResolution
    details: Mapping[str, Any] = field(default_factory=dict)
    bounded: bool = False
    """Whether the job must be submitted pinned to its reservation (its nodes and tasks,
    explicit CPUs); see [`backends.slurm.SlurmBackend.submit_payload`]."""
    memory_mb: int | None = None
    """The memory per node the worker is submitted with explicitly, in MiB, as admitted
    and recorded: the call's own `memory=`, or under bounded admission the worker
    script's default when nothing else sets it (see
    [`admission.AdmissionService.worker_memory_mb`]); `None` leaves the
    `MEMORY_PER_GPU` of the Platform (or the selected partition) or the worker
    script's default."""
    shape: JobShapePolicy | None = None
    """The job shape of the resolved partition when the call selected a partition
    other than the Platform's default; `None` keeps the Platform's own shape."""
    gpu: ResolvedGpuType | None = None
    """The GPU type admitted for the call, with how Slurm enforces it and the runtime
    verified for its partition; `None` for untyped GPUs, as before."""
    slurm: ResolvedSlurmOptions | None = None
    """The structured Slurm options resolved and recorded for the attempt, or `None`
    when the call asked for none; see [`slurm_options.resolve`]."""
    placement: PlacementDecision | None = None
    """The automatic placement decision of a `partition="auto"` call, whose
    submitted partitions `partition` lists; `None` for fixed placement."""
    script: bytes | None = None
    """The batch script as read and checked on a CPU-only Platform, submitted as
    exactly these bytes; `None` submits the script file as it is."""

    @property
    def execution_id(self) -> str:
        return self.execution.execution_id


class BuildSlot:
    """An environment-build slot; [`admission.BuildSlot.release`] is idempotent."""

    def __init__(self, semaphore: threading.BoundedSemaphore | None):
        self._semaphore = semaphore
        self._lock = threading.Lock()

    def release(self) -> None:
        with self._lock:
            semaphore, self._semaphore = self._semaphore, None
        if semaphore is not None:
            semaphore.release()


class RegistryAdmission:
    """
    Admits a Controller's submissions through the Execution Registry and records
    their lifecycle. See the module documentation.

    Args:
        database ([`db.Database`]): Open database.
        backend ([`backends.slurm.SlurmBackend`]): The served Platform's backend.
        profile ([`config.PlatformProfile`]): The served Platform Profile.
        platform_id (`UUID`): The catalog Platform the profile is mirrored as.
        identities ([`admission.HPCIdentitySource`], *optional*): Defaults to
            [`admission.ControllerIdentitySource`] for `profile`.
        audit ([`audit.AuditLog`], *optional*): Defaults to one on `database`.
        limits ([`config.AdmissionLimits`], *optional*): Admission limits (F02a)
            checked and reserved with every attempt. Without them nothing is
            reserved, as before F02a.
        provider_approval (`str`, *optional*): With durable Provider approvals
            (`NEST_PROVIDER_APPROVALS=database`), the Provider whose approval of the
            Project is checked again in the transaction that records the attempt
            ([`db.ExecutionRegistry.begin_attempt`]), so a revocation between the
            `run.submit` check and the attempt is never missed.
        provider_revocations (`str`, *optional*): With environment-mode approvals
            (`NEST_PROVIDER_APPROVALS=environment`), the Provider whose recorded
            revocations are checked again in that transaction, for the same reason.
        authorities (`Collection[str]`, *optional*): The execution authorities this
            deployment permits (`NEST_EXECUTION_AUTHORITIES`); only
            `controller_owned` by default.
    """

    def __init__(
        self,
        database: Database,
        backend: SlurmBackend,
        profile: PlatformProfile,
        platform_id: UUID,
        *,
        identities: HPCIdentitySource | None = None,
        audit: AuditLog | None = None,
        provider_approval: str | None = None,
        provider_revocations: str | None = None,
        limits: AdmissionLimits | None = None,
        authorities: Collection[str] = ("controller_owned",),
        legacy_workers: str = "refuse",
    ):
        if legacy_workers not in ("refuse", "allow"):
            raise ValueError(f"Unknown legacy worker policy {legacy_workers!r}")
        self.legacy_workers = legacy_workers
        self.registry = ExecutionRegistry(database)
        self.limits = limits
        self._builds = threading.BoundedSemaphore(limits.environment_builds) if limits else None
        # Where the next settle() resumes, so a batch of jobs that stay pending or
        # unreadable never starves later ones.
        self._settle_cursor = 0
        # Attempts an RPC of this Controller is still waiting on; settle() skips them.
        self._waiting: set[int] = set()
        self._waiting_lock = threading.Lock()
        self.provider_approval = provider_approval
        self.provider_revocations = provider_revocations
        self.audit = audit or AuditLog(database)
        self.catalog = PlatformCatalog(database, self.audit)
        self.accounts = AccountResolver(database, self.audit)
        self.authority = AuthorityResolver(database, authorities, self.audit)
        self.backend = backend
        self.profile = profile
        self.platform_id = platform_id
        self.identities = identities or ControllerIdentitySource(profile)
        # Job IDs sbatch returned that could not be recorded yet, by attempt ID.
        self._unrecorded: dict[int, int] = {}
        self._unrecorded_lock = threading.Lock()
        # The run archive's reads (#392), set by the Controller when
        # NEST_ARCHIVE_BACKEND is configured; `None` reads only the cluster.
        self.archive: ArchiveReader | None = None

    def cache_architecture(self, partition: str) -> str | None:
        """
        The compute nodes' CPU architecture that names a call's runtime and
        environment cache, when the inventory verifies it for the whole route: the
        call's worker partition (every one of an automatic placement's
        comma-separated list) and its effective build partition
        (`ENV_BUILD_PARTITION`, else the worker's) are both described, with the same
        architecture. `None` when either isn't described (a partial inventory
        without limits, or an undescribed build partition), so the backend keeps the
        login node's `uname -m` rather than borrow another partition's.

        Raises:
            `ValueError`: If both are described with different architectures, which
                configuration refuses; never guess a cache key for that route.
        """
        inventory = self.profile.gpu_types
        if inventory is None:
            return None
        # An automatic placement's native list: every partition Slurm may pick.
        workers = partition.split(",")
        route = [*workers, self.profile.shape.env_build_partition or workers[0]]
        described = [inventory.partition(name) for name in route]
        if any(capability is None for capability in described):
            return None
        first = described[0]
        assert first is not None
        for other in described[1:]:
            assert other is not None
            if other.architecture != first.architecture:
                raise ValueError(
                    f"Partitions {first.name!r} ({first.architecture}) and {other.name!r} "
                    f"({other.architecture}) have different CPU architectures; their "
                    "environment cache can't be shared"
                )
        return first.architecture

    # Admission ----------------------------------------------------------------

    def admit(
        self,
        principal: Principal | ServiceCaller,
        project_id: UUID,
        request: SubmissionRequest,
        *,
        execution_id: str,
    ) -> Admission:
        """
        Resolves, registers and durably records an attempt for `request`. Nothing
        has been submitted when this returns or raises.

        Args:
            principal ([`authz.Principal`] or [`authz.ServiceCaller`]): The
                authenticated caller (a User, or a service principal), already
                authorized for `run.submit` in `project_id`.
            project_id (`UUID`): The execution's immutable Project.
            request ([`admission.SubmissionRequest`]): What was asked for.
            execution_id (`str`): The ID to give a newly registered execution.

        Raises:
            [`admission.AdmissionRefusedError`]: If the request may not run.
            [`admission.DuplicateSubmissionError`]: If it repeats an idempotency key
                whose request Slurm already accepted.
            [`authz.AccessDeniedError`]: If the session may not use Platforms.
            [`db.DatabaseError`]: If the database is unavailable.
        """
        with self._recorded(principal, project_id, request, execution_id):
            return self._admit(principal, project_id, request, execution_id)

    def authorize(
        self,
        principal: Principal | ServiceCaller,
        project_id: UUID,
        request: SubmissionRequest,
        *,
        execution_id: str,
    ) -> None:
        """
        Refuses `request` if its caller may not use this Platform's login node for it, by
        the rules and with the audit records of [`admission.RegistryAdmission.admit`].
        For work on the login node before the admission. It gives nothing back, because
        the admission decides all of it again: a permission may be withdrawn meanwhile.

        Reads the database only, and records nothing for a permitted request.

        Raises:
            As [`admission.RegistryAdmission.admit`].
        """
        with self._recorded(principal, project_id, request, execution_id):
            self._authorize(principal, project_id, request)

    @contextmanager
    def _recorded(
        self,
        principal: Principal | ServiceCaller,
        project_id: UUID,
        request: SubmissionRequest,
        execution_id: str,
    ) -> Generator[None]:
        """Records a refusal of the submission in the security audit log."""
        actor = actor_fields(principal)
        try:
            yield
        except AdmissionRefusedError as exc:
            logger.warning(
                "Submission refused user_id=%s service_principal_id=%s project_id=%s kind=%s "
                "reason=%s",
                actor["actor_user_id"],
                actor["details"].get("service_principal_id"),
                project_id,
                request.kind,
                exc.reason,
            )
            self.audit.record(
                "execution.admit",
                "denied",
                actor_user_id=actor["actor_user_id"],
                session_id=actor["session_id"],
                project_id=project_id,
                resource_type="execution",
                resource_id=execution_id,
                reason=exc.reason,
                details={
                    "kind": request.kind,
                    "platform_id": str(self.platform_id),
                    "gpu": request.gpu,
                    "cpu": request.cpu,
                    **actor["details"],
                    **exc.details,
                },
            )
            raise

    def _service_platform(self, project_id: UUID, request: SubmissionRequest) -> PlatformSelection:
        """
        The Platform of a service principal's submission: only the one this
        Controller serves, active and granted to the live Project now. A request
        naming another Platform is refused as not found, never served elsewhere.
        """
        platform = self.catalog.store.get_platform(self.platform_id)
        if (
            platform is None
            or not platform.active
            or not self.catalog.store.serves_project(platform.id, project_id)
        ):
            raise AdmissionRefusedError(
                "platform_not_found", "Platform not found", grpc.StatusCode.NOT_FOUND
            )
        if request.platform is not None:
            if request.platform.strip() not in (str(platform.id), platform.slug):
                raise AdmissionRefusedError(
                    "platform_not_found", "Platform not found", grpc.StatusCode.NOT_FOUND
                )
            return PlatformSelection(platform, "explicit", project_id)
        # The Controller's own Platform is the operator's choice for every principal.
        return PlatformSelection(platform, "server_default", project_id)

    def _service_account(
        self,
        caller: ServiceCaller,
        project_id: UUID,
        platform: Platform,
        identity: HPCIdentity,
        requested: str | None,
    ) -> AccountResolution:
        """
        The Slurm account of a service principal's Mode A submission: the
        Project's mapped default on the Platform (D08), never one it names.
        """
        actor = actor_fields(caller)
        try:
            if requested is not None:
                raise AccountResolutionError(
                    "account_not_permitted",
                    "A service principal's job charges the Project's mapped Slurm account; it "
                    "cannot name one",
                )
            return resolve_account(
                self.accounts.store.mapping(project_id, platform.id),
                mode="A",
                identity=identity,
            )
        except AccountResolutionError as exc:
            self.audit.record(
                "slurm_account.resolve",
                "denied",
                actor_user_id=None,
                session_id=actor["session_id"],
                project_id=project_id,
                resource_type="platform",
                resource_id=str(platform.id),
                reason=exc.reason,
                details={"platform_id": str(platform.id), "mode": "A", **actor["details"]},
            )
            raise

    def _authorize(
        self,
        principal: Principal | ServiceCaller,
        project_id: UUID,
        request: SubmissionRequest,
    ) -> _Authorized:
        """
        Everything that decides whether the caller may use the Platform's login node for
        `request`, and as whom. No command runs there before this has passed (D01).
        """
        service = principal if isinstance(principal, ServiceCaller) else None
        user = principal if isinstance(principal, Principal) else None
        if (service is None) == (user is None):
            raise TypeError("A submission is a User's or a service principal's")
        if service is not None and request.kind != "execution":
            # Batch scripts carry their own #SBATCH directives: never for a principal.
            raise AdmissionRefusedError(
                "batch_not_permitted",
                "A service principal may not submit batch scripts; nothing was submitted",
                grpc.StatusCode.PERMISSION_DENIED,
            )
        try:
            if service is not None:
                selection = self._service_platform(project_id, request)
            else:
                assert isinstance(principal, Principal)
                selection = self.catalog.select_platform(principal, project_id, request.platform)
        except PlatformNotFoundError:
            raise AdmissionRefusedError(
                "platform_not_found", "Platform not found", grpc.StatusCode.NOT_FOUND
            ) from None
        except PlatformResolutionError as exc:
            raise AdmissionRefusedError(exc.reason, str(exc)) from None
        platform = selection.platform
        if platform.id != self.platform_id:
            raise AdmissionRefusedError(
                "platform_not_served",
                f"This Controller does not submit to Platform {platform.slug!r}; it was "
                f"selected ({selection.origin}) but no other Platform is used instead",
            )
        if request.gpu > 0 and self.profile.cpu_only:
            # Before authority, accounts or limits: GPU caps never apply here.
            raise no_gpu_refusal(platform.slug, request.gpu)
        # D01: authorized before any login node, relay or staging is touched.
        try:
            decision = self.authority.resolve(principal, project_id, platform.id, request.authority)
        except AuthorityRefusedError as exc:
            raise AdmissionRefusedError(
                exc.reason,
                str(exc),
                (
                    grpc.StatusCode.INVALID_ARGUMENT
                    if exc.reason == "invalid_authority"
                    else grpc.StatusCode.PERMISSION_DENIED
                ),
                {"execution_authority": exc.authority},
            ) from None
        if decision.authority == "user_owned":
            # Verified and permitted, but there is no user-owned session transport
            # yet. Never the Controller's credentials, never controller_owned.
            raise AdmissionRefusedError(
                "user_owned_transport_unavailable",
                f"Running on {platform.slug!r} under your own HPC account is authorized, but "
                "this Controller has no user-owned SSH session transport yet; nothing was "
                "submitted, and the Controller's own credentials are never used instead",
                details=decision.details(),
            )
        mode = self.profile.ssh_mode
        if service is not None and mode != "A":
            raise AdmissionRefusedError(
                "service_mode_unsupported",
                f"A service principal runs only through the Controller's Mode A access to "
                f"{platform.slug!r}; this Controller uses Mode {mode}, so nothing was submitted",
                grpc.StatusCode.PERMISSION_DENIED,
            )
        try:
            if service is not None:
                endpoint = select_endpoint(
                    platform,
                    self.catalog.store.login_nodes(platform.id, include_disabled=False),
                    mode,
                )
            else:
                assert isinstance(principal, Principal)
                endpoint = self.catalog.select_login_node(
                    principal, platform.id, mode=mode, project_id=project_id
                )
        except NoLoginNodeError, EndpointNotApprovedError:
            raise AdmissionRefusedError(
                "no_login_node",
                f"Platform {platform.slug!r} has no approved login node for Mode {mode}",
            ) from None
        try:
            if service is not None:
                if self.profile.ssh_user is None:
                    raise AdmissionRefusedError(
                        "hpc_identity_unconfigured",
                        f"The operator's UNIX user for {platform.slug!r} is not configured",
                    )
                # The Controller's own identity, never a User's (no source consulted).
                trusted = TrustedHPCIdentity(
                    HPCIdentity.controller(platform.id),
                    HPCPrincipal(unix_user=self.profile.ssh_user),
                )
                resolution = self._service_account(
                    service, project_id, platform, trusted.identity, self._explicit_account(request)
                )
            else:
                assert isinstance(principal, Principal)
                trusted = self.identities.resolve(principal, platform, mode)
                resolution = self.accounts.resolve(
                    principal,
                    project_id,
                    mode=mode,
                    identity=trusted.identity,
                    platform=platform.id,
                    account=self._explicit_account(request),
                )
        except AccountResolutionError as exc:
            raise AdmissionRefusedError(
                exc.reason, str(exc), grpc.StatusCode.PERMISSION_DENIED
            ) from None
        except ValueError as exc:
            raise AdmissionRefusedError(
                "invalid_account", str(exc), grpc.StatusCode.INVALID_ARGUMENT
            ) from None
        backend = self._transport(endpoint)
        if trusted.identity.kind != "controller" or trusted.principal.binding_id is not None:
            # controller_owned runs as the Controller's own identity, never a User's.
            raise AdmissionRefusedError(
                "identity_not_allowed",
                "A controller_owned submission runs only as the Controller's own HPC identity",
                grpc.StatusCode.PERMISSION_DENIED,
            )
        if resolution.account_name is None:
            # Only Mode B resolves to the native default, and Mode B has no transport.
            raise AdmissionRefusedError(
                "native_default_unsupported", "The native Slurm default cannot be used here"
            )
        account = resolution.account_name
        return _Authorized(
            selection, decision, mode, endpoint, trusted, resolution, account, backend
        )

    def _admit(
        self,
        principal: Principal | ServiceCaller,
        project_id: UUID,
        request: SubmissionRequest,
        execution_id: str,
    ) -> Admission:
        granted = self._authorize(principal, project_id, request)
        service = principal if isinstance(principal, ServiceCaller) else None
        user = principal if isinstance(principal, Principal) else None
        selection, decision, mode = granted.selection, granted.decision, granted.mode
        endpoint, trusted, resolution = granted.endpoint, granted.trusted, granted.resolution
        platform, backend = selection.platform, granted.backend
        time_limit = request.time or self.profile.time
        placement: PlacementDecision | None = None
        effective = request
        early_slurm = None
        if request.kind == "execution" and request.partition == AUTO_PARTITION:
            # The QoS the call resolves to is part of what every candidate must allow.
            early_slurm = self._slurm(project_id, platform, request, resolution)
            placement = self._place(
                service,
                project_id,
                platform,
                request,
                resolution,
                time_limit,
                backend,
                early_slurm[0],
            )
            # Every later check sees the chosen partition (the first of a native
            # list, whose partitions share one contract) and the effective GPU type,
            # exactly as a fixed call naming them; the request digest stays the
            # request's own.
            effective = replace(
                request, partition=placement.submitted[0].partition, gpu_type=placement.gpu_type
            )
        # A CPU-only call that names no partition runs on the Platform's CPU
        # partition: the server's routing, not the caller's selection.
        cpu_partition = self.profile.shape.cpu_partition
        cpu_routed = (
            request.kind == "execution"
            and request.gpu == 0
            and effective.partition is None
            and cpu_partition is not None
            and cpu_partition != self.profile.partition
        )
        if cpu_routed:
            effective = replace(effective, partition=cpu_partition)
        selected = self._partition(
            service, project_id, platform, effective, resolution, time_limit, routed=cpu_routed
        )
        partition = (
            selected.name
            if selected is not None
            else (effective.partition or self.profile.partition)
        )
        # Only a selected non-default partition needs its entitlement held at the
        # attempt; the CPU partition is open to every Project's CPU-only calls.
        entitlement: str | tuple[str, ...] | None = (
            selected.name
            if selected is not None
            and selected.name != self.profile.partition
            and not self._open_cpu_partition(effective, selected.name)
            else None
        )
        shape = selected.shape if selected is not None else self.profile.shape
        cpu_only = self._cpu_only(effective, partition, shape)
        gpu = self._gpu_type(service, project_id, platform, effective, resolution, partition)
        gpu_entitlement: tuple[str, str] | tuple[tuple[str, str], ...] | None = (
            (gpu.partition, gpu.gpu_type) if gpu is not None and gpu.gpu_type is not None else None
        )
        submitted_partition = partition
        if placement is not None:
            submitted = tuple(c.partition for c in placement.submitted)
            submitted_partition = placement.partition_list
            # Every submitted partition's entitlement and GPU type grant is held.
            entitlement = tuple(p for p in submitted if p != self.profile.partition) or None
            if gpu is not None and gpu.gpu_type is not None:
                gpu_entitlement = tuple((p, gpu.gpu_type) for p in submitted)
                if request.gpu_type is None:
                    gpu = replace(gpu, requested=None, origin="default")
        slurm, slurm_grants = early_slurm or self._slurm(project_id, platform, request, resolution)
        if placement is not None:
            slurm_grants = (*slurm_grants, PARTITION_AUTO_GRANT)
        reservation = self._reservation(effective, time_limit, shape, partition)
        if slurm is not None and slurm.exclusive:
            # Whole nodes before GPU type attribution and caps, so every GPU an
            # exclusive job holds is attributed and counted under the admission lock.
            reservation = self._exclusive_reservation(
                slurm, reservation, partition, typed=gpu is not None
            )
        reservation, gpu_type_cap = self._gpu_type_usage(effective, reservation, partition, gpu)
        if (
            self.limits is not None
            and request.kind == "batch"
            and (self.limits.batch_scripts == "refuse")
        ):
            raise AdmissionRefusedError(
                "limit_batch_scripts_unbounded",
                "This Controller admits no SubmitJob batch scripts: their own #SBATCH "
                "directives can allocate more than any admission limit, so they cannot be "
                "bounded (NEST_LIMIT_BATCH_SCRIPTS=refuse). Nothing was submitted",
            )
        if self.limits is not None:
            try:
                # Before anything is registered: a request no limit could admit.
                check_request_limits(self.limits, reservation)
            except AdmissionLimitError as exc:
                raise _limit_refusal(exc) from None
        options = self._options(effective, selection, resolution, partition, time_limit, shape)
        if placement is not None:
            # Left to placement: the submitted list, with the whole decision (request,
            # evidence, candidates, exclusions) recorded beside it.
            options["partition"] = ResolvedOption.defaulted(submitted_partition, "placement")
            options["partition_placement"] = ResolvedOption.requested(placement.record())
        if gpu is not None:
            # The enforced type is shown with the execution; its provenance
            # (enforcement, architecture, runtime, inventory version) stays with
            # the attempt.
            options["gpu_type"] = (
                ResolvedOption.defaulted(gpu.gpu_type, "inventory")
                if gpu.origin == "default"
                else ResolvedOption.requested(gpu.gpu_type)
            )
            options["gpu_type_resolution"] = ResolvedOption.requested(gpu.record())
        if slurm is not None:
            options.update(_slurm_attempt_options(slurm))
        memory_mb = self.worker_memory_mb(effective, shape)
        if cpu_routed:
            options["partition"] = ResolvedOption.defaulted(partition, "cpu_partition")
        if cpu_only is not None:
            # What a CPU-only call holds, shown with the execution: no GPU on the
            # CPU partition, or the worker's default GPU under `hold_gpu`.
            held = worker_shape(effective.gpu, effective.cpu, effective.nodes, shape, memory_mb)
            options["cpu_only"] = ResolvedOption.defaulted(
                {"rule": cpu_only, "partition": partition, "gpus_held": held.gpus},
                "platform",
            )
            if cpu_only == "hold_gpu":
                logger.warning(
                    "CPU-only call holds %d GPU(s) on partition=%s "
                    "(CPU_ONLY_ON_GPU_PARTITION=hold_gpu) execution_id=%s",
                    held.gpus,
                    partition,
                    execution_id,
                )
        script = None
        if request.kind == "batch" and self.profile.cpu_only:
            # Authorized and within limits, and still before anything is registered:
            # the script's own GPU directives are checked, and these bytes are what is
            # submitted.
            script = checked_batch_script(
                backend, platform.slug, request.workdir or "", request.script or ""
            )
        try:
            execution, created = self.registry.register(
                project_id,
                user.user_id if user is not None else None,
                request.kind,
                request.requested_options(),
                idempotency_key=request.idempotency_key,
                execution_id=execution_id,
                owner_service_principal_id=(
                    service.service_principal_id if service is not None else None
                ),
            )
        except IdempotencyConflictError as exc:
            raise AdmissionRefusedError("idempotency_conflict", str(exc)) from None
        if not created:
            self._check_repeat(execution, project_id, detached=request.detached)
        if user is not None:
            submitter = Submitter(user.user_id, user.session_id)
        else:
            assert service is not None
            submitter = Submitter.service(service.service_principal_id, service.session_id)
        try:
            attempt = self.registry.begin_attempt(
                execution.execution_id,
                endpoint=endpoint,
                principal=trusted.principal,
                **resolution.job_fields(),
                options=options,
                source_digest=request.source_digest,
                environment_digest=request.environment_digest,
                call=CallIdentity(request.python_version, *(request.function or (None, None))),
                provider=self.provider_approval,
                provider_revocations=self.provider_revocations,
                submitter=submitter,
                reservation=reservation if self.limits is not None else None,
                limits=self.limits,
                authority=decision.pin(),
                partition_entitlement=entitlement,
                gpu_type_entitlement=gpu_entitlement,
                slurm_grants=slurm_grants,
                gpu_type_cap=gpu_type_cap if self.limits is not None else None,
            )
        except AuthorityNotPermittedError as exc:
            raise AdmissionRefusedError(
                "authority_policy_changed", str(exc), grpc.StatusCode.PERMISSION_DENIED
            ) from None
        except BindingNotVerifiedError as exc:
            raise AdmissionRefusedError(
                "hpc_binding_revoked", str(exc), grpc.StatusCode.PERMISSION_DENIED
            ) from None
        except AdmissionLimitError as exc:
            raise _limit_refusal(exc) from None
        except SubmitterNotAuthorizedError as exc:
            raise AdmissionRefusedError(
                "submitter_not_authorized", str(exc), grpc.StatusCode.PERMISSION_DENIED
            ) from None
        except ProviderNotApprovedError as exc:
            raise AdmissionRefusedError(
                "provider_denied", str(exc), grpc.StatusCode.PERMISSION_DENIED
            ) from None
        except ExecutionClosedError as exc:
            raise AdmissionRefusedError(
                "execution_closed", str(exc), grpc.StatusCode.ALREADY_EXISTS
            ) from None
        except AttemptInFlightError as exc:
            raise AdmissionRefusedError(
                "attempt_in_flight",
                f"{exc}; it is not submitted again. An attempt whose outcome is unknown "
                "must be reconciled first (nest-db execution reconcile)",
                grpc.StatusCode.ABORTED,
            ) from None
        except (PlatformUnavailableError, EndpointNotApprovedError) as exc:
            raise AdmissionRefusedError("platform_unavailable", str(exc)) from None
        except AccountNotPermittedError as exc:
            raise AdmissionRefusedError(
                "account_not_permitted", str(exc), grpc.StatusCode.PERMISSION_DENIED
            ) from None
        except PartitionNotPermittedError as exc:
            raise AdmissionRefusedError(
                "partition_not_permitted",
                str(exc),
                grpc.StatusCode.PERMISSION_DENIED,
                {"partition": submitted_partition},
            ) from None
        except GpuTypeNotPermittedError as exc:
            raise AdmissionRefusedError(
                "gpu_type_not_permitted",
                f"{exc}; nothing was submitted",
                grpc.StatusCode.PERMISSION_DENIED,
                {"partition": submitted_partition, "gpu_type": effective.gpu_type},
            ) from None
        except SlurmGrantNotPermittedError as exc:
            raise AdmissionRefusedError(
                "slurm_option_not_permitted",
                f"{exc}; nothing was submitted",
                grpc.StatusCode.PERMISSION_DENIED,
            ) from None
        details = {
            "execution_id": execution.execution_id,
            "attempt": attempt.attempt_number,
            "platform": platform.slug,
            "platform_origin": selection.origin,
            "login_node_id": endpoint.node_id,
            "mode": mode,
            **decision.details(),
            "account": resolution.account_name,
            "account_origin": resolution.origin,
            "partition": submitted_partition,
            "partition_origin": (
                "auto"
                if placement is not None
                else "explicit"
                if request.partition
                else "cpu_partition"
                if cpu_routed
                else "platform"
            ),
            **({"cpu_only": cpu_only} if cpu_only is not None else {}),
            **(
                {
                    "placement_mode": placement.mode,
                    "placement_candidates": ",".join(c.partition for c in placement.candidates),
                    "placement_observed_at": placement.observation.observed_at.isoformat(),
                }
                if placement is not None
                else {}
            ),
            **(
                {"gpu_type": gpu.gpu_type, "gpu_type_inventory_version": gpu.inventory[1]}
                if gpu is not None and gpu.inventory is not None
                else {}
            ),
            **(
                {
                    "slurm_profile": f"{slurm.profile_id}@v{slurm.profile_version}",
                    "slurm_profile_origin": slurm.profile_origin,
                    **({"exclusive": True} if slurm.exclusive else {}),
                    **(
                        {"qos": slurm.value(SBATCH, "qos")}
                        if slurm.value(SBATCH, "qos") is not None
                        else {}
                    ),
                }
                if slurm is not None
                else {}
            ),
            "cpu": reservation.cpu,
            "gpu": reservation.gpu,
            "nodes": reservation.nodes,
            "walltime_seconds": reservation.walltime_seconds,
            **({"memory_mb": reservation.memory_mb} if "memory" in options else {}),
            "reserved": self.limits is not None,
            "admission_policy": self.limits.policy if self.limits is not None else None,
            "quota_enforced": self.limits is not None
            and self.limits.compute_quotas
            and reservation.bounded,
        }
        actor = actor_fields(principal)
        if service is not None:
            details["service_principal_id"] = str(service.service_principal_id)
        logger.info(
            "Submission admitted " + " ".join(f"{key}=%s" for key in details),
            *details.values(),
        )
        self.audit.record(
            "execution.admit",
            "succeeded",
            actor_user_id=actor["actor_user_id"],
            session_id=actor["session_id"],
            project_id=project_id,
            resource_type="execution",
            resource_id=execution.execution_id,
            details={
                **details,
                **actor["details"],
                "platform_id": str(platform.id),
                "kind": request.kind,
            },
        )
        return Admission(
            execution,
            attempt,
            backend,
            granted.account,
            submitted_partition,
            time_limit,
            selection,
            resolution,
            details,
            bounded=self.limits is not None and reservation.bounded,
            memory_mb=memory_mb,
            shape=(
                selected.shape
                if selected is not None and selected.name != self.profile.partition
                else None
            ),
            gpu=gpu,
            slurm=slurm,
            placement=placement,
            script=script,
        )

    def _place(
        self,
        service: ServiceCaller | None,
        project_id: UUID,
        platform: Platform,
        request: SubmissionRequest,
        resolution: AccountResolution,
        time_limit: str | None,
        backend: SlurmBackend,
        slurm: ResolvedSlurmOptions | None,
    ) -> PlacementDecision:
        """
        Places a `partition="auto"` call (E09): discovers the Platform's partitions
        through the attempt's own login node with two fixed read-only queries, and
        keeps those the operator's inventory verifies, the Project's resolved account
        is entitled to (partition and GPU type grants), Slurm's limits and the
        account/QoS allow, and this Controller's own admission checks pass, for the
        call's unchanged shape, GPU type, account, QoS and runtime image. Returns one
        native `--partition=p1,p2` list when the inventory verified native
        multi-partition submission and every candidate shares one contract (GPU
        enforcement, work directory, job shape and time limits; a cold environment
        builds on `ENV_BUILD_PARTITION`), otherwise the single preferred candidate.
        Nothing is registered, reserved or submitted here; the caller holds one
        reservation for the result, and nothing ever switches the GPU type, account,
        principal, Platform or shape.

        Raises:
            [`admission.AdmissionRefusedError`]: `partition_not_permitted` for a service
                principal; `partition_auto_unavailable` (`FAILED_PRECONDITION`)
                without a verified inventory; `partition_auto_invalid`
                (`INVALID_ARGUMENT`) for a call without GPUs;
                `partition_auto_not_permitted` (`PERMISSION_DENIED`) without the
                Project's `partition_auto` grant; `partition_auto_discovery_unavailable`
                (`UNAVAILABLE`) when discovery or the runtime image could not be read;
                and see `PLACEMENT_REFUSALS`.
        """
        if service is not None:
            raise AdmissionRefusedError(
                "partition_not_permitted",
                "A service principal's job runs on the Platform's default partition with "
                "the Project's mapped Slurm account; it cannot ask for automatic placement. "
                "Nothing was submitted",
                grpc.StatusCode.PERMISSION_DENIED,
                {"partition": AUTO_PARTITION},
            )
        inventory = self.profile.gpu_types
        architecture = inventory.architecture if inventory is not None else None
        if inventory is None or architecture is None:
            raise AdmissionRefusedError(
                "partition_auto_unavailable",
                f"partition='auto' needs a verified capability inventory of {platform.slug!r} "
                "with one CPU architecture, and there is none; name a partition or leave it "
                "unset. Nothing was submitted",
                grpc.StatusCode.FAILED_PRECONDITION,
            )
        if request.gpu < 1:
            # Placement compares GPU partitions; a CPU-only call has its own route,
            # the Platform's CPU partition, when the call names no partition.
            raise AdmissionRefusedError(
                "partition_auto_invalid",
                "partition='auto' places GPU calls: set gpu=1 or more, or leave partition "
                "unset so a CPU-only call runs on the Platform's CPU partition"
                + (
                    f" ({self.profile.shape.cpu_partition!r})"
                    if self.profile.shape.cpu_partition is not None
                    else ", where it has one"
                )
                + ". Nothing was submitted",
                grpc.StatusCode.INVALID_ARGUMENT,
            )
        mapping = self.accounts.store.mapping(project_id, platform.id)
        link = mapping.link(resolution.account_name) if resolution.account_name else None
        if link is None or PARTITION_AUTO_GRANT[1] not in link.slurm_granted(
            PARTITION_AUTO_GRANT[0]
        ):
            raise AdmissionRefusedError(
                "partition_auto_not_permitted",
                f"partition='auto' is not enabled for this Project's Slurm account on "
                f"{platform.slug!r}; ask a Platform admin, or name a partition. Nothing was "
                "submitted",
                grpc.StatusCode.PERMISSION_DENIED,
            )
        try:
            runtime_digest = backend.runtime_digest()
            observation = discover(inventory.platform_id, backend.partition_query)
        except (DiscoveryUnavailableError, InfrastructureError, ValueError) as exc:
            logger.warning(
                "Partition discovery unavailable platform=%s error=%s",
                platform.slug,
                type(exc).__name__,
            )
            raise AdmissionRefusedError(
                "partition_auto_discovery_unavailable",
                f"partition='auto' could not read the partitions or runtime image of "
                f"{platform.slug!r} now ({type(exc).__name__}); nothing was submitted. Retry, "
                "or name a partition",
                grpc.StatusCode.UNAVAILABLE,
            ) from None
        seconds = (slurm_time_seconds(time_limit) or None) if time_limit else None
        # `UNLIMITED` or `0`: only a partition without a finite MaxTime grants it.
        unlimited = bool(time_limit) and seconds is None
        effective_type = request.gpu_type or inventory.default_gpu_type
        account = resolution.account_name or ""
        qos = slurm.value(SBATCH, "qos") if slurm is not None else None

        def allocation(policy: JobShapePolicy, fixed: SubmissionRequest) -> PlacementRequest:
            # What the worker job asks a partition for, with that partition's
            # defaults, exactly as `_reservation` and the submission lay it out; no
            # `--mem` leaves the worker script's own default, which Slurm allocates.
            shape = worker_shape(
                request.gpu,
                request.cpu,
                request.nodes,
                policy,
                self.worker_memory_mb(fixed, policy),
            )
            return PlacementRequest(
                nodes=shape.nodes,
                gpus_per_node=shape.gpus_per_node,
                gpu_type=request.gpu_type,
                cpus=shape.tasks_per_node * shape.cpus_per_task,
                memory_mb=shape.memory_mb or WORKER_DEFAULT_MEMORY_MB,
                time_seconds=seconds,
                time_unlimited=unlimited,
                account=account,
                qos=qos,
                runtime_digest=runtime_digest,
                architecture=architecture,
            )

        def fixed_call(partition: str) -> SubmissionRequest:
            return replace(request, partition=partition, gpu_type=effective_type)

        def shape_for(partition: str) -> PlacementRequest | Exclusion:
            policy = self.profile.partition_policy(partition)
            try:
                return allocation(
                    policy.shape if policy is not None else self.profile.shape,
                    fixed_call(partition),
                )
            except ValueError as exc:
                return Exclusion(partition, "shape", str(exc))

        # The effective (F02c) limits and the Project's live CPU and GPU, read once
        # without the admission lock: a filter only, rechecked atomically for the
        # one partition chosen.
        preflight: LimitPreflight | None = (
            self.registry.limit_preflight(project_id, platform.id, self.limits)
            if self.limits is not None
            else None
        )

        def admit(candidate: Candidate) -> Exclusion | None:
            # Every check a fixed call naming this partition would meet before
            # registration: F02a/F02c request limits (deployment, Project and
            # Platform ceiling), the per-Project CPU and GPU limits against the
            # snapshot, per-type cap attribution, exclusive node size, environment
            # build. Nothing is reserved here; the chosen partition is admitted
            # under the admission lock with every limit and live count rechecked.
            name = candidate.partition
            fixed = fixed_call(name)
            try:
                selected = self._partition(
                    service, project_id, platform, fixed, resolution, time_limit
                )
                gpu = self._gpu_type(service, project_id, platform, fixed, resolution, name)
                policy = selected.shape if selected is not None else self.profile.shape
                reservation = self._reservation(fixed, time_limit, policy, name)
                if slurm is not None and slurm.exclusive:
                    reservation = self._exclusive_reservation(
                        slurm, reservation, name, typed=gpu is not None
                    )
                reservation, _ = self._gpu_type_usage(fixed, reservation, name, gpu)
                if self.limits is not None:
                    try:
                        check_request_limits(self.limits, reservation)
                        if preflight is not None:
                            preflight.check(reservation)
                    except AdmissionLimitError as exc:
                        raise _limit_refusal(exc) from None
            except AdmissionRefusedError as exc:
                return Exclusion(name, f"admission:{exc.reason}", str(exc))
            return None

        def native_key(candidate: Candidate) -> object:
            policy = self.profile.partition_policy(candidate.partition)
            return (policy.shape, policy.max_time_seconds) if policy is not None else None

        try:
            # The call as asked on the Platform's own shape; each partition is
            # checked with its own defaults (`shape_for`).
            try:
                placement_request = allocation(self.profile.shape, request)
            except ValueError as exc:
                raise PlacementRefusedError("invalid", str(exc)) from None
            link_partitions = frozenset(link.partitions)
            entitled = [
                p.name
                for p in inventory.partitions
                if self.profile.partition_policy(p.name) is not None
                and (p.name == self.profile.partition or p.name in link_partitions)
            ]
            return select_placement(
                placement_request,
                observation,
                inventory,
                enabled=True,
                entitled_partitions=entitled,
                gpu_entitlement=GpuTypeEntitlement.of(link.gpu_types),
                admit=admit,
                # A cold environment builds on the worker's partition unless the
                # Platform names a build partition: never on a list.
                # Exclusive nodes are sized per partition: never on a list either.
                native=(
                    request.environment_digest is None
                    or self.profile.shape.env_build_partition is not None
                )
                and not (slurm is not None and slurm.exclusive),
                native_key=native_key,
                shape_for=shape_for,
            )
        except PlacementRefusedError as exc:
            kind, status = PLACEMENT_REFUSALS[exc.code]
            details: dict[str, Any] = {"partition": AUTO_PARTITION}
            if exc.decision is not None:
                details["placement_exclusions"] = [
                    {"partition": e.partition, "reason": e.reason} for e in exc.decision.exclusions
                ]
            raise AdmissionRefusedError(kind, str(exc), status, details) from None

    @staticmethod
    def _explicit_account(request: SubmissionRequest) -> str | None:
        """
        The account a request names: `SubmitJob`'s `account`, or an execution's
        `slurm={"sbatch": {"account": ...}}`. The Slurm Account Registry authorizes
        it as an explicit account (D08); whether the Platform's profile permits
        naming one is checked with the rest of the options.
        """
        if request.account is not None:
            return request.account
        if request.kind == "execution":
            return request.slurm.get(SBATCH, "account")
        return None

    def _slurm(
        self,
        project_id: UUID,
        platform: Platform,
        request: SubmissionRequest,
        resolution: AccountResolution,
    ) -> tuple[ResolvedSlurmOptions | None, tuple[tuple[str, str], ...]]:
        """
        Resolves the call's structured Slurm options before anything is registered:
        the request, then the Project's default on the Platform, then the selected
        (or default) Platform Slurm profile, each option checked against what the
        profile permits and what the Project's resolved account is granted. Returns
        the resolution (`None` when the call asks for nothing and neither a Project
        default nor a tuned default profile applies, so such a call resolves and
        records exactly what it did before) and the Slurm grants the attempt must
        still hold when it is recorded.

        Raises:
            [`admission.AdmissionRefusedError`]: `invalid_slurm_option`
                (`INVALID_ARGUMENT`) for an option the resolver refuses,
                `slurm_profile_unknown` (`INVALID_ARGUMENT`) for a profile the
                Platform does not define, `slurm_option_not_permitted`
                (`PERMISSION_DENIED`) for an option or profile the Platform does not
                permit or the Project is not granted, and `slurm_defaults_invalid`
                (`FAILED_PRECONDITION`) for a stored Project default that is not
                valid any more.
        """
        if request.kind != "execution":
            return None, ()
        profiles = self.profile.slurm_profiles
        mapping = self.accounts.store.mapping(project_id, platform.id)
        stored = mapping.slurm_defaults
        default = profiles.get(profiles.default)
        assert default is not None
        if not request.slurm and not stored and not default.defaults:
            return None, ()
        link = (
            mapping.link(resolution.account_name) if resolution.account_name is not None else None
        )
        requested_account = request.slurm.get(SBATCH, "account")
        entitlement = SlurmEntitlement(
            qos=link.slurm_granted("qos") if link is not None else frozenset(),
            # The registry accepted the named account as an explicit choice.
            accounts=(
                frozenset({resolution.account_name})
                if requested_account is not None
                and resolution.origin == "explicit"
                and resolution.account_name == requested_account
                else frozenset()
            ),
            exclusive=link is not None and "true" in link.slurm_granted("exclusive"),
            profiles=link.slurm_granted("profile") if link is not None else frozenset(),
        )
        try:
            project = SlurmOptions.parse(stored)
        except SlurmOptionError as exc:
            raise AdmissionRefusedError(
                "slurm_defaults_invalid",
                f"The Project's default Slurm options on {platform.slug!r} are not valid ({exc}); "
                "an operator must correct them. Nothing was submitted",
                grpc.StatusCode.FAILED_PRECONDITION,
            ) from None
        try:
            profile = profiles.select(request.slurm.profile, entitlement)
            resolved = resolve_slurm_options(
                request.slurm,
                distributed=request.nodes > 0,
                profile=profile,
                project=project,
                entitlement=entitlement,
            )
        except SlurmOptionError as exc:
            if exc.code == "unknown_profile":
                raise AdmissionRefusedError(
                    "slurm_profile_unknown",
                    f"{exc}; nothing was submitted",
                    grpc.StatusCode.INVALID_ARGUMENT,
                ) from None
            if exc.code in ("not_permitted", "not_entitled"):
                raise AdmissionRefusedError(
                    "slurm_option_not_permitted",
                    f"{exc}; nothing was submitted",
                    grpc.StatusCode.PERMISSION_DENIED,
                    {"option": exc.option} if exc.option else None,
                ) from None
            raise AdmissionRefusedError(
                "invalid_slurm_option",
                f"{exc}; nothing was submitted",
                grpc.StatusCode.INVALID_ARGUMENT,
            ) from None
        grants: list[tuple[str, str]] = []
        qos = resolved.value(SBATCH, "qos")
        if qos is not None:
            grants.append(("qos", qos))
        if resolved.exclusive:
            grants.append(("exclusive", "true"))
        if profile.restricted:
            grants.append(("profile", profile.id))
        return resolved, tuple(grants)

    def _exclusive_reservation(
        self,
        slurm: ResolvedSlurmOptions,
        reservation: Reservation,
        partition: str,
        *,
        typed: bool = False,
    ) -> Reservation:
        """
        The reservation of an exclusive job: Slurm allocates every CPU and GPU (GRES)
        of each of its nodes, and as much memory as requested, so whole nodes are
        reserved, from the node size the profile declares for the partition, with
        at least the GPUs per node the GPU type inventory verifies for its types.

        The node size is an aggregate GPU count, not a per-type node composition, so
        it cannot prove that every GPU an exclusive node holds is of an explicit
        `gpu_type` the call is entitled to. An exclusive call with an explicit type
        (`typed`) is refused rather than reserved by count alone.

        Raises:
            [`admission.AdmissionRefusedError`]: `slurm_exclusive_gpu_type_unproven`
                (`FAILED_PRECONDITION`) for an exclusive call with an explicit GPU
                type; `slurm_exclusive_unaccounted` (`FAILED_PRECONDITION`) when the
                profile declares no node size for the partition, so the allocation
                cannot be represented.
        """
        if typed:
            raise AdmissionRefusedError(
                "slurm_exclusive_gpu_type_unproven",
                "sbatch.exclusive would hold every GPU of whole nodes of partition "
                f"{partition!r}, and Nest cannot prove they are all of the requested "
                "gpu_type and entitled to it; nothing was submitted. Drop "
                "sbatch.exclusive or gpu_type",
                grpc.StatusCode.FAILED_PRECONDITION,
                {"option": f"{SBATCH}.exclusive", "partition": partition},
            )
        profile = self.profile.slurm_profiles.get(slurm.profile_id)
        size = profile.node_size(partition) if profile is not None else None
        if size is None:
            raise AdmissionRefusedError(
                "slurm_exclusive_unaccounted",
                f"sbatch.exclusive would hold whole nodes of partition {partition!r}, whose "
                f"node size Slurm profile {slurm.profile_id!r} does not declare, so the "
                "allocation cannot be reserved or accounted for; nothing was submitted",
                grpc.StatusCode.FAILED_PRECONDITION,
                {"option": f"{SBATCH}.exclusive", "partition": partition},
            )
        # Never fewer GPUs per node than the inventory verifies for the partition's
        # types (startup refuses such a profile; this keeps admission conservative).
        inventory = self.profile.gpu_types
        capability = inventory.partition(partition) if inventory is not None else None
        gpus = max(
            [size.gpus]
            + [rule.max_gpus_per_node for _, rule in (capability.gpu_types if capability else ())]
        )
        nodes = max(reservation.nodes, 1)
        return replace(
            reservation,
            cpu=max(reservation.cpu, size.cpus * nodes),
            gpu=max(reservation.gpu, gpus * nodes),
        )

    def worker_memory_mb(
        self, request: SubmissionRequest, shape: JobShapePolicy | None = None
    ) -> int | None:
        """
        The memory per node, in MiB, the worker job is submitted with explicitly
        (`--mem`), as reserved and checked against `NEST_LIMIT_MEMORY_PER_NODE`.

        The call's own `memory=` when it sets one. Otherwise, under bounded admission
        (`NEST_ADMISSION_POLICY=bounded`), a single-node call whose job shape (`shape`,
        the selected partition's; else the Platform's) derives no memory (no
        `MEMORY_PER_GPU`, nor `MEMORY_PER_CPU` for a CPU-only call) gets the worker
        script's default ([`backends.slurm.WORKER_DEFAULT_MEMORY_MB`]) passed
        explicitly, so the limit bounds what Slurm is asked for rather than an
        unchecked `#SBATCH --mem` in the deployed script. `None` otherwise: the
        shape's `MEMORY_PER_GPU` applies (and is reserved), a distributed call without
        either is refused earlier (`shape_memory_unset`), and under the `slurm`
        policy the script's own default applies, as before.
        """
        memory = _memory_mb(request)
        if (
            memory is None
            and request.kind == "execution"
            and not request.nodes
            and self.limits is not None
            and self.limits.compute_quotas
            and worker_shape(request.gpu, request.cpu, 0, shape or self.profile.shape).memory_mb
            is None
        ):
            return WORKER_DEFAULT_MEMORY_MB
        return memory

    def _partition(
        self,
        service: ServiceCaller | None,
        project_id: UUID,
        platform: Platform,
        request: SubmissionRequest,
        resolution: AccountResolution,
        time_limit: str | None,
        *,
        routed: bool = False,
    ) -> PartitionPolicy | None:
        """
        The partition a call (`kind` `execution`) selected, checked against the
        server's own policy. Returns `None` when it selected none, and for a batch
        script, whose partition is passed as before.

        A selected partition must be the Platform's default or one the operator
        lists in `<prefix>PARTITIONS`, and a listed one must also be entitled to
        the resolved Slurm account (0028; re-checked with the attempt). The call's
        shape must fit the partition, and its time limit, the Platform default when
        it sets none, must not exceed the partition's `MAX_TIME`. Nothing is
        changed to make the call fit: it is refused, and no other partition, account
        or resource is chosen instead. A service principal can't select one: it runs
        with the Project's mapped account on the Platform's own partition.

        `routed` marks the Platform's CPU partition chosen by the server for a
        CPU-only call that named none, which a service principal may run on too.
        The CPU partition needs no entitlement for a CPU-only call.

        Raises:
            [`admission.AdmissionRefusedError`]: `partition_not_permitted`
                (`PERMISSION_DENIED`) for a service principal or an account that
                isn't entitled; `partition_unknown` (`INVALID_ARGUMENT`) for a
                partition the Platform doesn't list; a shape reason or
                `partition_walltime` (`INVALID_ARGUMENT`) for a call that doesn't fit.
        """
        if request.kind != "execution" or request.partition is None:
            return None
        name = request.partition
        if service is not None and not routed:
            raise AdmissionRefusedError(
                "partition_not_permitted",
                "A service principal's job runs on the Platform's default partition with "
                "the Project's mapped Slurm account; it cannot select a partition. Nothing "
                "was submitted",
                grpc.StatusCode.PERMISSION_DENIED,
                {"partition": name},
            )
        policy = self.profile.partition_policy(name)
        if policy is None:
            raise AdmissionRefusedError(
                "partition_unknown",
                f"Partition {name!r} is not one that calls may select on {platform.slug!r}; "
                "nothing was submitted, and no other partition is used instead",
                grpc.StatusCode.INVALID_ARGUMENT,
                {"partition": name},
            )
        if name != self.profile.partition and not self._open_cpu_partition(request, name):
            link = (
                self.accounts.store.mapping(project_id, platform.id).link(resolution.account_name)
                if resolution.account_name is not None
                else None
            )
            if link is None or name not in link.partitions:
                raise AdmissionRefusedError(
                    "partition_not_permitted",
                    f"The Project's Slurm account {resolution.account_name!r} is not entitled "
                    f"to partition {name!r} on {platform.slug!r}; nothing was submitted",
                    grpc.StatusCode.PERMISSION_DENIED,
                    {"partition": name, "account": resolution.account_name},
                )
        try:
            # The call's own memory= counts: it satisfies a distributed call on a
            # partition without MEMORY_PER_GPU, as on the Platform's own shape.
            check_worker_shape(
                worker_shape(
                    request.gpu, request.cpu, request.nodes, policy.shape, _memory_mb(request)
                ),
                policy.shape,
            )
        except InvalidShapeError as exc:
            raise AdmissionRefusedError(
                exc.reason,
                f"{exc} (partition {name!r}); nothing was submitted",
                grpc.StatusCode.INVALID_ARGUMENT,
                {"partition": name},
            ) from None
        ceiling = policy.max_time_seconds
        build_problem = (
            environment_build_problem(policy, self.profile.partition_policy)
            if request.environment_digest is not None
            else None
        )
        if build_problem is not None:
            # A cold cache builds on the effective build partition (ENV_BUILD_PARTITION,
            # or this one). Configuration refuses such a profile; this only guards a
            # profile built another way. Refused whether or not the cache is warm, so
            # the outcome never depends on cache state.
            raise AdmissionRefusedError(
                "partition_build_incompatible",
                f"{build_problem[0].upper()}{build_problem[1:]}. Nothing was submitted",
                grpc.StatusCode.INVALID_ARGUMENT,
                {"partition": name},
            )
        if ceiling is not None:
            seconds = (slurm_time_seconds(time_limit) or None) if time_limit else None
            if seconds is None or seconds > ceiling:
                raise AdmissionRefusedError(
                    "partition_walltime",
                    f"The job's time limit {time_limit!r} exceeds partition {name!r}'s maximum "
                    f"{policy.max_time!r}; set a shorter time=. Nothing was submitted",
                    grpc.StatusCode.INVALID_ARGUMENT,
                    {"partition": name, "limit": ceiling, "requested": seconds},
                )
        return policy

    def _open_cpu_partition(self, request: SubmissionRequest, name: str) -> bool:
        """
        Whether a call may use partition `name` without an entitlement: a CPU-only
        execution on the Platform's `CPU_PARTITION`, which the operator opened to
        every Project's CPU-only calls.
        """
        return (
            request.kind == "execution"
            and request.gpu == 0
            and name == self.profile.shape.cpu_partition
        )

    def _cpu_only(
        self, request: SubmissionRequest, partition: str, shape: JobShapePolicy
    ) -> str | None:
        """
        What a CPU-only execution (`gpu=0`) holds on `partition`, whose job shape is
        `shape`: `cpu_partition` on the Platform's CPU partition, which holds no GPU;
        `hold_gpu` elsewhere when the operator allows it
        (`CPU_ONLY_ON_GPU_PARTITION=hold_gpu`), holding the worker script's default
        GPU, which is reserved and charged. `None` for a call with GPUs or a batch
        script.

        Raises:
            [`admission.AdmissionRefusedError`]: `cpu_only_on_gpu_partition`
                (`FAILED_PRECONDITION`) under `refuse`.
        """
        if request.kind != "execution" or request.gpu > 0:
            return None
        if shape.no_gpus:
            return "no_gpu_platform"
        if shape.gpu_free:
            return "cpu_partition"
        if self.profile.shape.cpu_only_on_gpu_partition == "hold_gpu":
            return "hold_gpu"
        cpu_partition = self.profile.shape.cpu_partition
        raise AdmissionRefusedError(
            "cpu_only_on_gpu_partition",
            f"This call asks for no GPU (gpu=0), but on partition {partition!r} its job "
            "would still hold one (the worker's default GPU), reserved and charged to the "
            "Project's account. "
            + (
                f"Leave partition unset (or name {cpu_partition!r}) to run on the Platform's "
                "CPU partition, or set gpu=1 to use the GPU."
                if cpu_partition is not None
                else "This Platform has no CPU partition: set gpu=1 to use the GPU, or ask "
                "the operator to set CPU_PARTITION or CPU_ONLY_ON_GPU_PARTITION=hold_gpu."
            )
            + " Nothing was submitted",
            grpc.StatusCode.FAILED_PRECONDITION,
            {
                "partition": partition,
                **({"cpu_partition": cpu_partition} if cpu_partition is not None else {}),
            },
        )

    def _gpu_type_usage(
        self,
        request: SubmissionRequest,
        reservation: Reservation,
        partition: str,
        gpu: ResolvedGpuType | None,
    ) -> tuple[Reservation, GpuTypeCap | None]:
        """
        Attributes the reservation's GPUs to a logical type
        ([`gpu_types.attributed_gpu_type`]) and finds the operator's cap on it.

        Where the inventory sets `gpu_type_limits`, a call is refused when its type
        cannot be known but could be a capped one, so no cap is bypassed by leaving
        the type out: an untyped GPU call on a partition with several types, one of
        them capped, or on a partition the inventory doesn't describe
        (`gpu_type_required`), and a batch script on a partition offering a capped
        type, whose own directives Nest cannot bound (`gpu_type_limit_unbounded`).
        Omitting the type is unchanged wherever no cap applies. Caps are counted
        only with the registry's reservations, so without admission limits a
        capped call is refused (`gpu_type_limit_unenforced`).
        """
        inventory = self.profile.gpu_types
        capped_here = None
        if inventory is not None and inventory.limits:
            capability = inventory.partition(partition)
            if capability is not None:
                capped_here = [name for name, _ in capability.gpu_types if inventory.limit(name)]
            # Even without `gpu`, the script's own directives can allocate GPUs.
            if request.kind == "batch" and (capability is None or capped_here):
                raise AdmissionRefusedError(
                    "gpu_type_limit_unbounded",
                    f"Partition {partition!r} has GPU types the operator limits, and a "
                    "batch script's own #SBATCH directives can allocate them beyond any "
                    "limit; submit the call with @nest.remote instead. Nothing was submitted",
                    grpc.StatusCode.FAILED_PRECONDITION,
                )
        if reservation.gpu < 1:
            return reservation, None
        explicit = gpu.gpu_type if gpu is not None else None
        attributed = attributed_gpu_type(inventory, partition, explicit)
        reservation = dataclasses.replace(reservation, gpu_type=attributed)
        if inventory is None or not inventory.limits:
            return reservation, None
        if attributed is None and (capped_here is None or capped_here):
            raise AdmissionRefusedError(
                "gpu_type_required",
                f"Partition {partition!r} has GPU types the operator limits, and Slurm may "
                "place a call without gpu_type on any of them; require one with gpu_type= "
                "(see `nest gpu-types list`). Nothing was submitted",
                grpc.StatusCode.FAILED_PRECONDITION,
            )
        self._check_build_gpu_type(request, partition, attributed)
        if attributed is None:
            return reservation, None
        limit = inventory.limit(attributed)
        if limit is None:
            return reservation, None
        if self.limits is None:
            # Live use is counted only with the reservations admission limits keep.
            raise AdmissionRefusedError(
                "gpu_type_limit_unenforced",
                f"The operator limits {attributed!r} GPUs, which this Controller can count "
                "only with its Execution Registry required; nothing was submitted",
                grpc.StatusCode.FAILED_PRECONDITION,
            )
        return reservation, self.gpu_type_cap(attributed)

    def gpu_type_cap(self, gpu_type: str) -> GpuTypeCap | None:
        """
        The operator's cap on `gpu_type` with the partitions that decide which
        unattributed reservations count against it, or `None` when it has none.
        """
        inventory = self.profile.gpu_types
        limit = inventory.limit(gpu_type) if inventory is not None else None
        if inventory is None or limit is None:
            return None
        return GpuTypeCap(
            limit,
            offered_on=tuple(
                p.name for p in inventory.partitions if p.capability(gpu_type) is not None
            ),
            described=tuple(p.name for p in inventory.partitions),
        )

    def _check_build_gpu_type(
        self, request: SubmissionRequest, partition: str, attributed: str | None
    ) -> None:
        """
        Refuses a call whose environment build would hold GPUs (`ENV_BUILD_GPUS`)
        that no cap can count, where the inventory sets `gpu_type_limits`. The build
        asks for untyped GPUs on its own partition (`ENV_BUILD_PARTITION`, else the
        call's), and its GPUs are reserved within the attempt's single reservation,
        attributed to the worker's type. That is counted correctly only when the
        build partition offers no capped type, or offers just the one type the
        reservation is attributed to. A CPU-only build is never refused.

        Raises:
            [`admission.AdmissionRefusedError`]: `gpu_type_limit_unbounded`.
        """
        inventory = self.profile.gpu_types
        if inventory is None or not inventory.limits or request.environment_digest is None:
            return
        build_gpus, _, build_partition = environment_build_allocation(
            self.profile.shape, partition=partition
        )
        if build_gpus < 1 or build_partition is None:
            return
        built_on = inventory.partition(build_partition)
        if built_on is not None:
            types = [name for name, _ in built_on.gpu_types]
            if not any(inventory.limit(name) for name in types) or types == [attributed]:
                return
        raise AdmissionRefusedError(
            "gpu_type_limit_unbounded",
            f"The environment build holds {build_gpus} GPU(s) on partition "
            f"{build_partition!r}, where Slurm may place it on a GPU type the operator "
            "limits that this call's reservation doesn't count; nothing was submitted. "
            "The operator can build without GPUs (ENV_BUILD_GPUS=0) or on a partition "
            "offering no limited type",
            grpc.StatusCode.FAILED_PRECONDITION,
        )

    def _gpu_type(
        self,
        service: ServiceCaller | None,
        project_id: UUID,
        platform: Platform,
        request: SubmissionRequest,
        resolution: AccountResolution,
        partition: str,
    ) -> ResolvedGpuType | None:
        """
        The GPU type a call (`kind` `execution`) requires, checked against the
        operator's inventory for the call's partition (`<prefix>GPU_TYPES`) and the
        resolved account's grants (0033; re-checked with the attempt), after the
        partition itself was authorized. Returns `None` without a type: untyped
        GPUs, as before.

        The type is a strict constraint: nothing is substituted, neither another
        type, partition, account nor runtime. A Project without the grant learns only
        that, never which types or partitions exist. A service principal can't
        require one, as it can't select a partition. When the Platform builds
        environments on `ENV_BUILD_PARTITION`, that partition must share the call's
        architecture, runtime and work directory in the inventory.

        Raises:
            [`admission.AdmissionRefusedError`]: `gpu_type_not_permitted`
                (`PERMISSION_DENIED`) without the grant or for a service principal;
                see `GPU_TYPE_REFUSALS` for the rest.
        """
        if request.kind != "execution" or request.gpu_type is None:
            return None
        if service is not None:
            raise AdmissionRefusedError(
                "gpu_type_not_permitted",
                "A service principal's job runs with untyped GPUs on the Platform's default "
                "partition; it cannot require a GPU type. Nothing was submitted",
                grpc.StatusCode.PERMISSION_DENIED,
                {"gpu_type": request.gpu_type},
            )
        link = (
            self.accounts.store.mapping(project_id, platform.id).link(resolution.account_name)
            if resolution.account_name is not None
            else None
        )
        try:
            return resolve_gpu_type(
                request.gpu_type,
                gpus_per_node=request.gpu,
                partition=partition,
                inventory=self.profile.gpu_types,
                entitlement=GpuTypeEntitlement.of(link.gpu_types if link is not None else ()),
                now=datetime.now(UTC),
                # The backend builds on the Platform's ENV_BUILD_PARTITION, whatever
                # partition the call selected.
                build_partition=self.profile.shape.env_build_partition,
            )
        except GpuTypeError as exc:
            kind, status = GPU_TYPE_REFUSALS[exc.code]
            raise AdmissionRefusedError(
                kind,
                f"{str(exc).rstrip('.')}; nothing was submitted",
                status,
                {"gpu_type": request.gpu_type, "partition": partition},
            ) from None

    def _reservation(
        self,
        request: SubmissionRequest,
        time_limit: str | None,
        policy: JobShapePolicy | None = None,
        partition: str | None = None,
    ) -> Reservation:
        """
        What the job is allocated, not just what was asked for.

        `Execute`: the worker's whole allocation as [`backends.slurm.worker_shape`]
        lays it out: one task on one node, or for a distributed call one rank per
        GPU on each of its nodes, with the request's GPUs and CPUs or the defaults
        where it asks for `0` (the default GPU is allocated for a CPU-only call
        except on the Platform's CPU partition, and reserved under `hold_gpu`).
        With an environment, a build may run first with its own allocation (the
        Platform's `ENV_BUILD_GPUS` and `ENV_BUILD_CPUS`, as
        [`backends.slurm.environment_build_allocation`] submits it), so the larger of
        the two is reserved. `SubmitJob`: only what was requested,
        marked not bounded.

        A time of `0` is Slurm's "no time limit", so it is no walltime (`None`),
        like `UNLIMITED`. `policy` is the selected partition's shape (see
        [`config.PartitionPolicy`]); unset, the Platform's. With an environment, the
        build's partition (`ENV_BUILD_PARTITION`, else `partition`) and GPUs are
        recorded with the reservation for per-type caps.
        """
        walltime = (slurm_time_seconds(time_limit) or None) if time_limit else None
        if request.kind == "batch":
            return Reservation(
                cpu=request.cpu, gpu=request.gpu, walltime_seconds=walltime, bounded=False
            )
        policy = policy or self.profile.shape
        shape = worker_shape(
            request.gpu,
            request.cpu,
            request.nodes,
            policy,
            self.worker_memory_mb(request, policy),
        )
        gpu, cpu = shape.gpus, shape.cpus
        build_gpus = build_partition = None
        if request.environment_digest is not None:
            build = slurm_time_seconds(ENVIRONMENT_BUILD_TIME)
            build_gpus, build_cpus, build_partition = environment_build_allocation(
                self.profile.shape, partition=partition
            )
            gpu, cpu = max(gpu, build_gpus), max(cpu, build_cpus)
            walltime = max(walltime, build) if walltime and build else walltime
        return Reservation(
            cpu=cpu,
            gpu=gpu,
            walltime_seconds=walltime,
            nodes=shape.nodes,
            memory_mb=shape.memory_mb,
            build_partition=build_partition,
            build_gpus=build_gpus,
        )

    def _check_repeat(self, execution: Execution, project_id: UUID, *, detached: bool) -> None:
        """
        Decides what a repeated idempotency key may do. Never resubmits blindly.

        A detached submission's key names its execution for good: any repeat,
        whatever state the execution is in, answers that execution
        ([`admission.DuplicateSubmissionError`]) and never starts another attempt,
        so a client retrying after a lost reply cannot run the call twice.
        """
        attempts = self.registry.attempts(execution.execution_id, project_id=project_id)
        latest = attempts[-1] if attempts else None
        if detached and latest is not None:
            raise DuplicateSubmissionError(execution, latest)
        if (
            latest is not None
            and latest.slurm_job_id is not None
            and latest.status
            in (
                "submitted",
                "running",
                "succeeded",
            )
        ):
            raise DuplicateSubmissionError(execution, latest)
        if latest is not None and latest.status == "unknown":
            raise AdmissionRefusedError(
                "outcome_unknown",
                f"Execution {execution.execution_id} has an attempt whose submission outcome "
                "is unknown; it is not submitted again until an operator reconciles it "
                "(nest-db execution reconcile)",
                grpc.StatusCode.ABORTED,
            )
        # A failed or cancelled attempt, or none: begin_attempt decides.

    def _transport(self, endpoint: LoginEndpoint) -> SlurmBackend:
        if endpoint.mode != "A" or self.backend.config.ssh_mode != "A":
            raise AdmissionRefusedError(
                "mode_b_transport_unavailable",
                "This Controller has no per-User Mode B transport; it never submits Mode B "
                "jobs with its own credentials",
            )
        try:
            return self.backend.for_endpoint(endpoint.host, endpoint.port)
        except ValueError:
            raise AdmissionRefusedError(
                "endpoint_not_served",
                "The selected login node is not one this Controller is configured to reach",
            ) from None

    def _options(
        self,
        request: SubmissionRequest,
        selection: PlatformSelection,
        resolution: AccountResolution,
        partition: str,
        time: str | None,
        shape: JobShapePolicy | None = None,
    ) -> dict[str, ResolvedOption]:
        platform_id = str(selection.platform.id)
        options = {
            "gpu": ResolvedOption.requested(request.gpu),
            "cpu": ResolvedOption.requested(request.cpu),
            **({"nodes": ResolvedOption.requested(request.nodes)} if request.nodes else {}),
            "platform": (
                ResolvedOption.requested(platform_id)
                if selection.origin == "explicit"
                else ResolvedOption.defaulted(
                    platform_id, _PLATFORM_DEFAULT_SOURCES[selection.origin]
                )
            ),
            "account": (
                ResolvedOption.requested(resolution.account_name)
                if resolution.origin == "explicit"
                else ResolvedOption.defaulted(
                    resolution.account_name, _ACCOUNT_DEFAULT_SOURCES[resolution.origin]
                )
            ),
            "partition": (
                ResolvedOption.requested(
                    partition, default=self.profile.partition, default_source="platform"
                )
                if request.partition
                else ResolvedOption.defaulted(partition, "platform")
            ),
        }
        if time is not None:
            options["time"] = (
                ResolvedOption.requested(time, default=self.profile.time, default_source="platform")
                if request.time
                else ResolvedOption.defaulted(time, "platform")
            )
        # The selected partition's shape, when it has its own; else the Platform's.
        shape = shape or self.profile.shape
        if request.memory:
            derived = worker_shape(request.gpu, request.cpu, request.nodes, shape).memory_mb
            options["memory"] = (
                ResolvedOption.requested(
                    request.memory,
                    default=f"{derived}M",
                    default_source="platform" if shape is self.profile.shape else "partition",
                )
                if derived is not None
                else ResolvedOption.requested(request.memory)
            )
        elif (memory := self.worker_memory_mb(request, shape)) is not None:
            # Bounded admission passes the worker script's default explicitly.
            options["memory"] = ResolvedOption.defaulted(f"{memory}M", "worker")
        if request.kind == "execution" and request.job_name:
            # Recorded as submitted (nest-prefixed); the Controller validated it.
            options["job_name"] = ResolvedOption.requested(
                slurm_job_name(request.job_name), default=WORKER_JOB_NAME, default_source="worker"
            )
        if request.kind == "batch":
            options["workdir"] = ResolvedOption.requested(request.workdir)
            options["script"] = ResolvedOption.requested(request.script)
            options["script_args"] = ResolvedOption.requested(list(request.script_args))
        return options

    # Bounds -------------------------------------------------------------------

    def environment_slot(self) -> BuildSlot:
        """
        Takes one of this Controller's environment-build slots
        (`NEST_LIMIT_ENVIRONMENT_BUILDS`) without waiting for one. Release it with
        [`admission.BuildSlot.release`] once the build is over.

        Raises:
            [`admission.AdmissionRefusedError`]: `limit_environment_builds` with
                `RESOURCE_EXHAUSTED` when every slot is taken.
        """
        if self._builds is None:
            return BuildSlot(None)
        if not self._builds.acquire(blocking=False):
            assert self.limits is not None
            raise AdmissionRefusedError(
                "limit_environment_builds",
                f"This Controller is already building {self.limits.environment_builds} "
                "environments; nothing was submitted, retry shortly",
                grpc.StatusCode.RESOURCE_EXHAUSTED,
                {"limit": self.limits.environment_builds},
            )
        return BuildSlot(self._builds)

    @contextmanager
    def waiting(self, admission: Admission) -> Generator[None]:
        """Marks an attempt as followed by an RPC of this Controller, for `settle`."""
        with self._waiting_lock:
            self._waiting.add(admission.attempt.id)
        try:
            yield
        finally:
            with self._waiting_lock:
                self._waiting.discard(admission.attempt.id)

    # Lifecycle ----------------------------------------------------------------

    def _write(self, what: str, admission: Admission, call) -> None:
        """
        Writes a lifecycle change after an irreversible step; never raises. A
        repeat of the final status another path already recorded is a no-op; any
        other refusal (a conflicting outcome, an unreachable database) is an error.
        """
        try:
            call()
        except AlreadyFinalError:
            logger.debug(
                "Execution attempt already settled what=%s execution_id=%s attempt=%s",
                what,
                admission.execution_id,
                admission.attempt.attempt_number,
            )
        except (DatabaseError, ExecutionRegistryError) as exc:
            logger.error(
                "Execution attempt update failed what=%s execution_id=%s attempt=%s: %s",
                what,
                admission.execution_id,
                admission.attempt.attempt_number,
                exc,
            )

    RECORD_RETRY_DELAYS = (0.0, 0.25, 1.0)
    """Seconds before each try to record a Slurm job ID that `sbatch` returned."""

    def submitted(self, admission: Admission, slurm_job_id: int) -> bool:
        """
        Durably records the Slurm job ID `sbatch` returned, retrying briefly.

        Returns:
            `bool`: Whether the job ID is committed. When it is not, the caller must
                not acknowledge the submission as successful: the attempt is still
                `submitting` without a job ID. The job ID is kept, and every
                [`admission.RegistryAdmission.recover`] tries to record it again (also
                after recovery has marked the attempt `unknown`), so the Controller
                reconciles it on its own while it keeps running.
        """
        attempt_id = admission.attempt.id
        for delay in self.RECORD_RETRY_DELAYS:
            if delay:
                time.sleep(delay)
            try:
                self.registry.record_submission(attempt_id, slurm_job_id)
                return True
            except ExecutionRegistryError as exc:
                logger.error(
                    "Slurm job ID refused by the registry execution_id=%s job_id=%s: %s",
                    admission.execution_id,
                    slurm_job_id,
                    exc,
                )
                break
            except DatabaseError as exc:
                logger.warning(
                    "Slurm job ID not recorded yet execution_id=%s job_id=%s: %s",
                    admission.execution_id,
                    slurm_job_id,
                    exc,
                )
        with self._unrecorded_lock:
            self._unrecorded[attempt_id] = slurm_job_id
        logger.error(
            "Slurm accepted job_id=%s for execution_id=%s attempt_id=%s, but the registry "
            "could not record it; it is not resubmitted and is recorded on the next "
            "recovery sweep, or with nest-db execution reconcile %s --slurm-job-id %s",
            slurm_job_id,
            admission.execution_id,
            attempt_id,
            attempt_id,
            slurm_job_id,
        )
        return False

    def _record_unrecorded(self) -> None:
        """Retries the job IDs [`admission.RegistryAdmission.submitted`] could not store."""
        with self._unrecorded_lock:
            pending = dict(self._unrecorded)
        for attempt_id, slurm_job_id in pending.items():
            try:
                self.registry.record_submission(attempt_id, slurm_job_id)
            except ExecutionRegistryError as exc:
                # Reconciled or settled meanwhile: that record stands.
                logger.warning(
                    "Kept Slurm job ID not recorded attempt_id=%s job_id=%s: %s",
                    attempt_id,
                    slurm_job_id,
                    exc,
                )
            except DatabaseError:
                continue
            else:
                logger.info(
                    "Slurm job ID recorded on recovery attempt_id=%s job_id=%s",
                    attempt_id,
                    slurm_job_id,
                )
            with self._unrecorded_lock:
                self._unrecorded.pop(attempt_id, None)

    def pin_worker_protocol(self, admission: Admission, backend: SlurmBackend) -> int:
        """
        Reads the deployed worker script's protocol and pins it on the attempt,
        before anything is staged or submitted, so its completion settles by the
        protocol it actually ran with.

        Returns:
            `int`: The protocol. With 2 or more, the caller stages the attempt in its
                own artifact directory (see [`admission.RegistryAdmission.artifact_dir`]).

        Raises:
            [`errors.WorkerProtocolError`]: If the worker predates the outcome record
                and legacy workers are refused (`NEST_LEGACY_WORKERS=refuse`).
            [`errors.SharedArtifactsRetryError`]: If the worker predates it, and an
                earlier attempt of the execution already reached Slurm in the
                shared directory this retry would use.
            [`admission.SubmissionFencedError`]: If the attempt was cancelled, or
                recovery settled it, meanwhile; nothing is submitted.
            [`errors.DatabaseUnavailableError`]: If it cannot be recorded; nothing is
                submitted then.
            [`errors.InfrastructureError`]: If the script cannot be read.
        """
        protocol = backend.worker_protocol()
        if protocol < WORKER_PROTOCOL and self.legacy_workers != "allow":
            raise WorkerProtocolError(
                f"The worker script on {self.profile.id!r} declares protocol {protocol}, which "
                f"predates the outcome record (protocol {WORKER_PROTOCOL}), so this Controller "
                "could not tell a function that raised from one that returned. Nothing was "
                "submitted. Update the Platform's Nest checkout, or allow legacy workers "
                "during the rollout (NEST_LEGACY_WORKERS=allow)."
            )
        if protocol < WORKER_PROTOCOL and self._shares_artifacts(admission):
            raise SharedArtifactsRetryError(
                f"Execution {admission.execution_id} already ran an attempt in its shared "
                f"execution directory, and the worker script on {self.profile.id!r} "
                f"(protocol {protocol}) would run this retry there too, where it could "
                "overwrite that attempt's result. Nothing was submitted. Retry with a new "
                "idempotency key, or once the Platform's worker declares protocol "
                f"{WORKER_PROTOCOL}."
            )
        try:
            self.registry.record_worker_protocol(admission.attempt.id, protocol)
        except (DatabaseError, ExecutionRegistryError) as exc:
            if isinstance(exc, InvalidTransitionError):
                # Refused because the attempt is no longer `submitting`: a cancellation
                # or recovery got there first, exactly as at the fence.
                try:
                    current = self.registry.get_attempt(admission.attempt.id)
                except DatabaseError:
                    current = None
                if current is not None and current.status != "submitting":
                    raise self._fenced(admission, current, "staging the payload") from exc
            logger.error(
                "Worker protocol not recorded execution_id=%s attempt=%s error=%s",
                admission.execution_id,
                admission.attempt.attempt_number,
                exc,
            )
            raise DatabaseUnavailableError(
                "The attempt's worker protocol could not be recorded; the run was not submitted"
            ) from exc
        logger.info(
            "Worker protocol pinned execution_id=%s attempt=%s protocol=%s",
            admission.execution_id,
            admission.attempt.attempt_number,
            protocol,
        )
        return protocol

    def check_gpu_runtime(self, admission: Admission, backend: SlurmBackend) -> None:
        """
        For a call admitted with an explicit GPU type, checks that the deployed worker
        runtime image is the one the inventory verified for its partition, before the
        environment build or anything else runs. Unlike
        `record_runtime_digest`, this decides: an unreadable or different image
        refuses the call. Untyped calls are not checked.

        Raises:
            [`errors.GpuRuntimeMismatchError`]: Nothing was built, staged or submitted.
        """
        resolved = admission.gpu
        if resolved is None or resolved.runtime is None:
            return
        expected = resolved.runtime.image_digest
        try:
            deployed = backend.runtime_digest()
        except (InfrastructureError, ValueError) as exc:
            raise GpuRuntimeMismatchError(
                f"gpu_type={resolved.gpu_type!r} needs the runtime image verified for partition "
                f"{resolved.partition!r}, and the deployed image could not be read "
                f"({type(exc).__name__}); nothing was submitted"
            ) from exc
        if deployed != expected:
            logger.warning(
                "GPU type runtime mismatch execution_id=%s partition=%s expected=%s deployed=%s",
                admission.execution_id,
                resolved.partition,
                expected,
                deployed,
            )
            raise GpuRuntimeMismatchError(
                f"gpu_type={resolved.gpu_type!r} on partition {resolved.partition!r} needs the "
                f"runtime image verified for its {resolved.architecture} nodes ({expected}), "
                f"but the deployed image is {deployed}; nothing was submitted"
            )

    def record_runtime_digest(self, admission: Admission, backend: SlurmBackend) -> str | None:
        """
        Records the `sha256:` digest of the worker runtime image (SIF) on the
        attempt's login node, while the attempt is still `submitting`, for the
        Console and `GetExecution` to show.

        Best effort: the digest identifies what ran, but never decides whether it
        runs. If the image cannot be read or the record cannot be written, the
        attempt keeps no digest (shown as not recorded) and the submission goes on;
        the fence before `sbatch` still stops a cancelled attempt.

        Returns:
            `str` | `None`: The digest recorded, or `None`.
        """
        try:
            runtime = backend.runtime_digest()
        except (InfrastructureError, ValueError) as exc:
            logger.warning(
                "Runtime digest not recorded execution_id=%s attempt=%s error=%s",
                admission.execution_id,
                admission.attempt.attempt_number,
                type(exc).__name__,
            )
            return None
        try:
            recorded = self.registry.record_runtime_digest(admission.attempt.id, runtime)
        except (DatabaseError, ExecutionRegistryError) as exc:
            logger.warning(
                "Runtime digest not recorded execution_id=%s attempt=%s error=%s",
                admission.execution_id,
                admission.attempt.attempt_number,
                type(exc).__name__,
            )
            return None
        if not recorded:
            return None
        logger.info(
            "Runtime digest recorded execution_id=%s attempt=%s runtime_digest=%s",
            admission.execution_id,
            admission.attempt.attempt_number,
            runtime,
        )
        return runtime

    def record_build(self, admission: Admission, event: BuildEvent) -> None:
        """
        Records one step of the attempt's environment build (0032) for the Console
        and `GetExecution`: a [`backends.slurm.BuildProgress`] observer. A failed
        build Slurm reported also keeps the sanitized end of its log (#234).

        Best effort, like [`admission.RegistryAdmission.record_runtime_digest`]: the
        record describes the build and never decides whether it or the worker runs,
        so a write that fails is logged and the submission goes on. A failure reason
        is redacted before it is stored. Never raises.
        """
        attempt_id = admission.attempt.id
        registry = self.registry
        try:
            if event.kind == "cache_hit":
                registry.record_build_cache_hit(attempt_id, event.environment_id)
            elif event.kind == "submitting":
                registry.record_build_submitting(attempt_id, event.environment_id)
            elif event.kind == "submitted" and event.job_id is not None:
                registry.record_build_submitted(attempt_id, event.job_id)
            elif event.kind == "running":
                registry.record_build_running(attempt_id)
            elif event.kind in ("succeeded", "failed"):
                if event.job_id is not None:
                    # Recorded even if the submitted step's write was lost.
                    registry.record_build_submitted(attempt_id, event.job_id)
                recorded = registry.record_build_finished(
                    attempt_id,
                    succeeded=event.kind == "succeeded",
                    reason=redact(event.reason) if event.reason else None,
                    log_tail=redact(event.log_tail) if event.log_tail else None,
                )
                if recorded:
                    signals.emit(
                        "env_build",
                        outcome=event.kind,
                        side=build_failure_side(event.kind, event.reason),
                    )
        except (DatabaseError, ExecutionRegistryError, ValueError) as exc:
            logger.warning(
                "Environment build step not recorded execution_id=%s attempt=%s step=%s error=%s",
                admission.execution_id,
                admission.attempt.attempt_number,
                event.kind,
                type(exc).__name__,
            )

    def _shares_artifacts(self, admission: Admission) -> bool:
        """
        Whether an earlier attempt of this execution reached Slurm in the shared
        execution directory (a legacy or unpinned worker), which a legacy retry
        would reuse.
        """
        earlier = self.registry.attempts(
            admission.execution_id, project_id=admission.execution.project_id
        )
        return any(
            attempt.id != admission.attempt.id
            and attempt.slurm_job_id is not None
            and (attempt.worker_protocol is None or attempt.worker_protocol < WORKER_PROTOCOL)
            for attempt in earlier
        )

    @staticmethod
    def artifact_dir(
        backend: SlurmBackend, execution_id: str, attempt_number: int, protocol: int | None
    ) -> str:
        """
        Where an attempt's payload, result and outcome record live: its own
        directory for protocol 2, the shared execution directory otherwise.
        """
        own = protocol is not None and protocol >= WORKER_PROTOCOL
        return backend.attempt_dir(execution_id, attempt_number if own else None)

    def completed(
        self,
        admission: Admission,
        remote: RemoteOutcome | InvalidOutcomeError | None,
        *,
        worker_protocol: int | None,
        output_ref: str | None = None,
    ) -> None:
        """
        Records that the job completed and its result was received, settled by
        [`admission.completion`]. A protocol 2 attempt whose record is not there
        yet stays live, marked `remote_outcome_pending`, for the settle sweep.
        """
        decided = completion(remote, worker_protocol=worker_protocol)
        if decided is None:
            logger.warning(
                "Outcome record missing; attempt left for settling execution_id=%s",
                admission.execution_id,
            )
            self._write(
                "outcome pending",
                admission,
                lambda: self.registry.note_outcome_pending(admission.attempt.id, _PENDING),
            )
            return
        status, error_kind, message = decided
        if status == "failed":
            logger.info(
                "Remote call failed execution_id=%s error_kind=%s",
                admission.execution_id,
                error_kind,
            )
        self._write(
            status,
            admission,
            lambda: self.registry.finish_attempt(
                admission.attempt.id,
                status,
                slurm_state="COMPLETED",
                output_ref=output_ref,
                error_kind=error_kind,
                error_message=message,
            ),
        )
        self._collect_interconnect(
            admission.attempt.id, kind=admission.execution.kind, job_dir=None
        )

    @staticmethod
    def read_outcome(
        backend: SlurmBackend, job_dir: str
    ) -> RemoteOutcome | InvalidOutcomeError | None:
        """
        Reads a completed attempt's outcome record from its artifact directory, for
        [`admission.completion`].

        Raises:
            [`errors.InfrastructureError`]: If it cannot be read now; the attempt must
                then be left as it is, since its outcome is unknown.
        """
        try:
            return backend.read_outcome(job_dir)
        except InvalidOutcomeError as exc:
            return exc

    def _collect_interconnect(
        self, attempt_id: int, *, kind: str | None = None, job_dir: str | None = None
    ) -> None:
        """
        Stores a final execution attempt's interconnect preflight report
        (`interconnect.json`, migration 0056) once, read from its artifact
        directory and re-validated by
        [`db.ExecutionRegistry.record_interconnect`]. Best effort: a missing,
        unreadable or malformed (including deeply nested) report, or any error
        reading or validating it, is logged by exception type only and never
        changes the attempt's outcome or fails a settlement. Never backfilled for
        an attempt whose worker wrote none.
        """
        try:
            attempt = self.registry.get_attempt(attempt_id)
            if (
                attempt is None
                or attempt.status not in FINAL_ATTEMPT_STATUSES
                or attempt.slurm_job_id is None
                or attempt.interconnect is not None
            ):
                return
            if kind is None:
                kind = self.registry.kind_of(attempt.execution_id)
            if kind != "execution":
                return
            if job_dir is None:
                job_dir = self.artifact_dir(
                    self.backend,
                    attempt.execution_id,
                    attempt.attempt_number,
                    attempt.worker_protocol,
                )
            raw = self.backend.read_interconnect(job_dir)
            if raw is None:
                return
            self.registry.record_interconnect(attempt.id, raw)
        except Exception as exc:  # noqa: BLE001 - collection never changes an outcome
            logger.warning(
                "Interconnect preflight result not recorded attempt_id=%s error=%s",
                attempt_id,
                type(exc).__name__,
            )

    def failed(self, admission: Admission, exc: Exception, *, submitted: bool) -> None:
        """
        Records the outcome of an error.

        Before the worker's `sbatch` (`submitted=False`) every error is a known
        failure, except [`errors.SubmissionUnknownError`], which leaves the attempt
        `unknown`. Afterwards only a Slurm job failure, or a result too large to
        return from a job that completed, settles the attempt; a timeout or a lost
        status query leaves it `submitted`, since the job may still run.

        Before the worker's `sbatch`, a job an error names is the environment
        build's (#298): it stays on the build's record (0032) and never becomes
        the attempt's Slurm job or state, so nothing takes the build for the worker.
        """
        kind = exc.kind if isinstance(exc, InfrastructureError) else "internal"
        job_id = exc.job_id if isinstance(exc, InfrastructureError) and submitted else None
        message = str(exc)
        # Callers get the text of the kind with the execution ID (nest/error_texts.py).
        logger.warning(
            "Execution attempt error execution_id=%s attempt=%s kind=%s submitted=%s error=%s",
            admission.execution_id,
            admission.attempt.attempt_number,
            kind,
            submitted,
            message,
        )
        slurm_state = exc.slurm_state if isinstance(exc, SlurmJobError) and submitted else None
        if submitted and slurm_state is not None and slurm_state.startswith("CANCELLED"):
            # Slurm reported the job cancelled: record what happened, not a failure.
            self._write(
                "cancelled",
                admission,
                lambda: self._settle_cancelled(
                    admission.attempt.id, slurm_state, slurm_job_id=job_id
                ),
            )
            return
        if isinstance(exc, SubmissionUnknownError) and not submitted:
            status = "unknown"
        elif not submitted or isinstance(exc, (SlurmJobError, ResultTooLargeError)):
            status = "failed"
        else:
            logger.warning(
                "Execution attempt still submitted after error execution_id=%s kind=%s",
                admission.execution_id,
                kind,
            )
            return
        self._write(
            status,
            admission,
            lambda: self.registry.finish_attempt(
                admission.attempt.id,
                status,
                slurm_job_id=job_id,
                slurm_state=slurm_state,
                error_kind=kind,
                error_message=message,
            ),
        )
        self._collect_interconnect(
            admission.attempt.id, kind=admission.execution.kind, job_dir=None
        )

    def submitted_state(self, admission: Admission) -> Submitted:
        """What the attempt's current record shows about its `sbatch`, for the answer to a
        failed call ([`error_texts.submitted`]); uncertain when it can't be read."""
        try:
            attempt = self.registry.get_attempt(admission.attempt.id)
        except DatabaseError as exc:
            logger.warning(
                "Submission state not read execution_id=%s error=%s", admission.execution_id, exc
            )
            return Submitted.UNCERTAIN
        if attempt is None:
            return Submitted.UNCERTAIN
        return submitted(attempt, admission.execution.kind)

    def build_unknown(self, admission: Admission, exc: Exception, build_job_id: int | None):
        """
        Records an environment build whose job may still be running (its submission
        or wait timed out, or its status could not be read) as `unknown`, so the
        attempt keeps its reservation, on every replica and across restarts, until
        an operator confirms the build is over (`nest-db execution reconcile
        --not-submitted`; the worker never ran). Never raises.
        """
        kind = exc.kind if isinstance(exc, InfrastructureError) else "internal"
        job = f"environment build job {build_job_id}" if build_job_id else "an environment build"
        message = (
            f"{job} may still be running ({kind}: {exc}); the worker was not submitted. "
            "Reconcile with --not-submitted once Slurm shows the build finished."
        )
        logger.error(
            "Environment build outcome unknown execution_id=%s attempt_id=%s build_job_id=%s "
            "error=%s",
            admission.execution_id,
            admission.attempt.id,
            build_job_id,
            message,
        )
        self._write(
            "unknown",
            admission,
            lambda: self.registry.finish_attempt(
                admission.attempt.id,
                "unknown",
                error_kind="environment_build_unknown",
                error_message=message,
            ),
        )
        self.audit.record(
            "execution.environment_build_unknown",
            "failed",
            project_id=admission.execution.project_id,
            actor_user_id=admission.execution.owner_user_id,
            resource_type="execution",
            resource_id=admission.execution_id,
            reason=kind,
            details={"attempt_id": admission.attempt.id, "build_job_id": build_job_id},
        )

    # Fence and cancellation (C03/C04) -----------------------------------------

    def fence(
        self, admission: Admission, step: str, *, worker: bool = False, log_in_attempt: bool = False
    ) -> None:
        """
        Passes the attempt's durable `sbatch` fence immediately before an `sbatch`
        ([`db.ExecutionRegistry.pass_sbatch_fence`]), recording whether that
        `sbatch` writes its log into the attempt's own directory.

        Raises:
            [`admission.SubmissionFencedError`]: If the fence is closed: the attempt
                was cancelled, or recovery settled it, meanwhile. Nothing may be
                submitted. A cancellation is reported with `cancelled` set.
            [`errors.DatabaseUnavailableError`]: If it cannot be recorded; nothing
                may be submitted then either.
        """
        try:
            passed = self.registry.pass_sbatch_fence(
                admission.attempt.id, worker=worker, log_in_attempt=log_in_attempt
            )
        except (DatabaseError, ExecutionRegistryError) as exc:
            logger.error(
                "Submission fence not recorded execution_id=%s attempt=%s step=%s error=%s",
                admission.execution_id,
                admission.attempt.attempt_number,
                step,
                exc,
            )
            raise DatabaseUnavailableError(
                f"The Controller could not record that {step} was about to run; the run was "
                "not submitted"
            ) from exc
        if passed:
            return
        raise self._fenced(admission, self.registry.get_attempt(admission.attempt.id), step)

    def stopped(self, admission: Admission, step: str) -> SubmissionFencedError | None:
        """
        Why an attempt that waited may not go on: it was cancelled, or recovery settled it.
        `None` if its row says neither.

        Raises:
            [`db.DatabaseError`]: If the row can't be read.
        """
        current = self.registry.get_attempt(admission.attempt.id)
        if (
            current is not None
            and current.status == "submitting"
            and current.cancel_requested_at is None
        ):
            return None
        return self._fenced(admission, current, step)

    @staticmethod
    def _fenced(admission: Admission, current: Attempt | None, step: str) -> SubmissionFencedError:
        """
        Logs that a cancellation or recovery stopped the attempt before `step`, and
        returns the [`admission.SubmissionFencedError`] to raise.
        """
        cancelled = current is not None and current.cancel_requested_at is not None
        nothing = (
            current is not None
            and submitted(current, admission.execution.kind) is Submitted.NOTHING
        )
        logger.warning(
            "Submission fenced before %s execution_id=%s attempt=%s status=%s cancelled=%s",
            step,
            admission.execution_id,
            admission.attempt.attempt_number,
            current.status if current else None,
            cancelled,
        )
        return SubmissionFencedError(
            f"Execution {admission.execution_id} was "
            + ("cancelled" if cancelled else "settled by the Controller's recovery")
            + f" before {step}; "
            + ("nothing was submitted" if nothing else "the run was not submitted"),
            cancelled=cancelled,
            status=current.status if current else None,
        )

    def settle_fenced(self, admission: Admission, exc: SubmissionFencedError) -> None:
        """
        After a fence refused because of a cancellation while the attempt was still
        `submitting` (its environment build had passed the fence and is now seen
        finished), cancels it: no worker job exists. Never raises.
        """
        if not exc.cancelled or exc.status != "submitting":
            return
        self._write(
            "cancelled",
            admission,
            lambda: self.registry.cancel_before_sbatch(
                admission.attempt.id,
                "Cancelled after its environment build finished and before the worker's "
                "sbatch; no worker job exists",
            ),
        )

    def operable(self, attempt: Attempt) -> str | None:
        """
        Why this Controller may not query, cancel or read the attempt through its
        own channel, or `None` when it may: the attempt must have run on the served
        Platform, over Mode A, as the Controller's own identity. A Mode B or
        `user_owned` attempt is never operated with the Controller's credentials.
        """
        if attempt.platform_id != self.platform_id:
            return "other_platform"
        if attempt.endpoint.mode != "A" or attempt.principal.binding_id is not None:
            return "user_session_required"
        if attempt.authority is not None and attempt.authority.authority != "controller_owned":
            return "user_session_required"
        return None

    def cancel(
        self, principal: Principal | ServiceCaller, project_id: UUID, execution_id: str
    ) -> tuple[CancelResult, bool]:
        """
        Cancels an execution (`CancelExecution`), already authorized for
        `run.cancel`. See [`db.ExecutionRegistry.request_cancel`]: before any
        `sbatch` it is cancelled at once; afterwards `scancel` is sent for the exact
        recorded Slurm job, and the attempt stays live, keeping its reservation,
        until Slurm reports a final state, which is recorded as it is (a job that
        completed first stays completed).

        Returns:
            `tuple[CancelResult, bool]`: The outcome, and whether `scancel` was sent
                now. A signal that could not be sent (or an attempt without a job ID
                yet) is retried by [`admission.RegistryAdmission.signal_cancels`].

        Raises:
            [`db.executions.ExecutionNotFoundError`]: If it is not in `project_id`.
            [`db.DatabaseError`]: If the database is unavailable.
        """
        actor = actor_fields(principal)
        result = self.registry.request_cancel(
            execution_id,
            project_id=project_id,
            user_id=actor["actor_user_id"],
            service_principal_id=(
                principal.service_principal_id if isinstance(principal, ServiceCaller) else None
            ),
        )
        signalled = False
        attempt = result.attempt
        if (
            result.outcome in ("requested", "already_requested")
            and attempt is not None
            and attempt.slurm_job_id is not None
            and attempt.status in ("submitted", "running")
            and self.operable(attempt) is None
        ):
            signalled = self._signal(attempt)
            if signalled:
                result = replace(result, attempt=self.registry.get_attempt(attempt.id) or attempt)
        self.audit.record(
            "execution.cancel",
            "succeeded",
            actor_user_id=actor["actor_user_id"],
            session_id=actor["session_id"],
            project_id=project_id,
            resource_type="execution",
            resource_id=execution_id,
            details={
                **actor["details"],
                "outcome": result.outcome,
                "attempt": attempt.attempt_number if attempt else None,
                "status": result.attempt.status if result.attempt else None,
                "slurm_job_id": attempt.slurm_job_id if attempt else None,
                "platform_id": str(attempt.platform_id) if attempt else None,
                "signalled": signalled,
            },
        )
        return result, signalled

    def after_submission(self, admission: Admission) -> None:
        """
        Right after a Slurm job ID was recorded: when a cancellation was requested
        while `sbatch` was in flight (past the fence, before the job ID), signals
        the job now instead of waiting for the sweep. Never raises.
        """
        try:
            attempt = self.registry.get_attempt(admission.attempt.id)
        except DatabaseError as exc:
            logger.error(
                "Attempt not reread after submission attempt_id=%s: %s", admission.attempt.id, exc
            )
            return
        if (
            attempt is not None
            and attempt.cancel_requested_at is not None
            and attempt.slurm_job_id is not None
            and attempt.status in ("submitted", "running")
        ):
            logger.info(
                "Cancellation requested during sbatch; signalling execution_id=%s job_id=%s",
                attempt.execution_id,
                attempt.slurm_job_id,
            )
            self._signal(attempt)

    def _signal(self, attempt: Attempt) -> bool:
        """Sends `scancel` for the attempt's exact recorded job; never raises."""
        assert attempt.slurm_job_id is not None
        try:
            self.backend.cancel(attempt.slurm_job_id)
        except InfrastructureError as exc:
            # A job that already finished refuses scancel; its state is observed, not
            # assumed. Anything else is retried by the sweep.
            logger.warning(
                "Cancellation signal not delivered attempt_id=%s job_id=%s kind=%s",
                attempt.id,
                attempt.slurm_job_id,
                exc.kind,
            )
            if not _already_finished(exc):
                return False
        try:
            self.registry.note_cancel_signalled(attempt.id)
        except (DatabaseError, ExecutionRegistryError) as exc:
            logger.error("Cancellation signal not recorded attempt_id=%s: %s", attempt.id, exc)
        logger.info(
            "Cancellation signalled execution_id=%s attempt=%s job_id=%s",
            attempt.execution_id,
            attempt.attempt_number,
            attempt.slurm_job_id,
        )
        return True

    CANCEL_RESIGNAL_AFTER = timedelta(minutes=2)
    """How long after a `scancel` the sweep sends it again while the job is still live."""

    def signal_cancels(self) -> int:
        """
        Sends `scancel` for the served Platform's live attempts whose cancellation
        was requested but not (recently) signalled: one recorded after its job ID
        arrived, a lost reply, or a request made before a restart. Only the exact
        recorded job of an attempt this Controller may operate is signalled.

        Returns:
            `int`: How many signals were delivered.
        """
        delivered = 0
        for attempt in self.registry.cancel_signal_candidates(
            self.platform_id, self.CANCEL_RESIGNAL_AFTER
        )[: self.SETTLE_BATCH]:
            if self.operable(attempt) is None and self._signal(attempt):
                delivered += 1
        return delivered

    # Job operations -----------------------------------------------------------

    def job_record(self, slurm_job_id: int) -> dict[str, Any] | None:
        """The owner of the served Platform's latest attempt with `slurm_job_id`."""
        return self.registry.job_owner(self.platform_id, slurm_job_id)

    def observe_allocation(self, attempt_id: int, info: SlurmJobInfo) -> None:
        """
        Records what Slurm reported about an attempt's allocation (its partition,
        QoS, account and nodes), from the `squeue` the Controller ran anyway. Never
        raises: a lost observation only leaves the previous one.
        """
        try:
            self.registry.record_slurm_observation(
                attempt_id,
                "squeue",
                partition=info.partition,
                qos=info.qos,
                account=info.account,
                node_list=info.node_list,
            )
        except (DatabaseError, ValueError) as exc:
            logger.warning("Slurm observation not recorded attempt_id=%s: %s", attempt_id, exc)

    def observe(
        self, record: Mapping[str, Any], state: str, *, pending_grace: timedelta | None = None
    ) -> bool:
        """
        Applies a Slurm state seen by a job status query to the attempt.

        `COMPLETED` settles an `execution` attempt only from the outcome record in
        the attempt's own artifact directory (see [`admission.completion`]). When it
        cannot be read now, the attempt is left as it is; when a protocol 2 record
        is missing, the attempt is marked `remote_outcome_pending`, and only the
        settle sweep (`pending_grace`) fails it (`remote_outcome_missing`), and only
        if it has stayed pending and unchanged for the whole `pending_grace`,
        checked under the lock that fails it. Never `succeeded` without a record,
        except for a legacy worker. A `batch` job has no record: `COMPLETED` is a
        success.

        Every path that applies Slurm's state to an attempt goes through here: an
        `Execute` call, a status query, the settle sweep and the batched observation
        pass ([`observation.AttemptObserver`]).

        Returns:
            `bool`: Whether the attempt's status changed, or its outcome was first
                marked pending. `False` for a state Nest does not apply (a job still
                pending, `UNKNOWN`, none), and when the attempt had already moved on.
        """
        attempt_id = record["attempt_id"]
        base = state.split()[0] if state else ""
        try:
            if base in _RUNNING_STATES:
                self.registry.record_running(attempt_id, slurm_state=base)
                return record.get("status") != "running"
            if base == "COMPLETED":
                return self._observe_completed(record, pending_grace=pending_grace)
            if base.startswith("CANCELLED"):
                self._settle_cancelled(attempt_id, base)
                return True
            if base in _FAILED_STATES:
                attempt = self.registry.finish_attempt(
                    attempt_id, "failed", slurm_state=base, error_kind="slurm_job_failed"
                )
                self._collect_interconnect(attempt.id)
                return True
        except ExecutionRegistryError:
            pass  # Already final, or moved on: the earlier record stands.
        except DatabaseError as exc:
            logger.error("Execution attempt state update failed attempt_id=%s: %s", attempt_id, exc)
        return False

    def _settle_cancelled(
        self, attempt_id: int, slurm_state: str, *, slurm_job_id: int | None = None
    ) -> None:
        """Records the cancellation Slurm reported, and logs the transition once."""
        attempt = self.registry.finish_attempt(
            attempt_id, "cancelled", slurm_job_id=slurm_job_id, slurm_state=slurm_state
        )
        logger.info(
            "Execution cancelled execution_id=%s attempt=%s job_id=%s slurm_state=%s",
            attempt.execution_id,
            attempt.attempt_number,
            attempt.slurm_job_id,
            slurm_state.split()[0],
        )
        self._collect_interconnect(attempt.id)

    def _observe_completed(
        self, record: Mapping[str, Any], *, pending_grace: timedelta | None
    ) -> bool:
        """See [`admission.RegistryAdmission.observe`]; whether the attempt changed."""
        attempt_id = record["attempt_id"]
        if record.get("status") in FINAL_ATTEMPT_STATUSES:
            return False  # Already settled; nothing to read.
        attempt = self.registry.get_attempt(attempt_id)
        if attempt is None or attempt.status in FINAL_ATTEMPT_STATUSES:
            return False
        kind = record.get("kind") or self.registry.kind_of(attempt.execution_id)
        if kind != "execution":
            self.registry.finish_attempt(attempt_id, "succeeded", slurm_state="COMPLETED")
            return True
        job_dir = self.artifact_dir(
            self.backend, attempt.execution_id, attempt.attempt_number, attempt.worker_protocol
        )
        try:
            remote = self.read_outcome(self.backend, job_dir)
        except InfrastructureError as exc:
            logger.warning(
                "Completed attempt not settled; its outcome record could not be read "
                "attempt_id=%s kind=%s",
                attempt_id,
                exc.kind,
            )
            return False
        decided = completion(remote, worker_protocol=attempt.worker_protocol)
        pending_for = None
        if decided is None:
            if pending_grace is None or attempt.error_kind != REMOTE_OUTCOME_PENDING:
                return self.registry.note_outcome_pending(attempt_id, _PENDING)
            # Fails only if still pending, and for the whole grace, under the row lock:
            # a mark made by a concurrent observation restarts the wait.
            decided, pending_for = missing_outcome(), pending_grace
        status, error_kind, message = decided
        self.registry.finish_attempt(
            attempt_id,
            status,
            slurm_state="COMPLETED",
            output_ref=f"{job_dir}/output.pkl",
            error_kind=error_kind,
            error_message=message,
            pending_for=pending_for,
        )
        self._collect_interconnect(attempt_id, kind="execution", job_dir=job_dir)
        return True

    # Recovery -----------------------------------------------------------------

    SETTLE_BATCH = 50
    """Most live attempts one [`admission.RegistryAdmission.settle`] queries Slurm for."""

    def settleable(self) -> list[Attempt]:
        """
        The live attempts of the served Platform whose Slurm state the sweeps may
        ask for, oldest first: `submitted` or `running` with a Slurm job ID, not
        one an RPC of this Controller is still waiting on (see
        [`admission.RegistryAdmission.waiting`]), and one this Controller may query
        through its own channel ([`admission.RegistryAdmission.operable`]): a Mode
        B or `user_owned` attempt is never asked for with its credentials.

        Both [`admission.RegistryAdmission.settle`] and the batched observation
        pass ([`observation.AttemptObserver`]) take their attempts from here, and
        apply what Slurm reports through [`admission.RegistryAdmission.observe`].
        """
        with self._waiting_lock:
            waiting = set(self._waiting)
        return [
            attempt
            for attempt in self.registry.live_attempts(self.platform_id)
            if attempt.status in ("submitted", "running")
            and attempt.slurm_job_id is not None
            and attempt.id not in waiting
            and self.operable(attempt) is None
        ]

    def settle(self, older_than: timedelta) -> int:
        """
        Applies Slurm's state to `submitted` and `running` attempts of the served
        Platform that no RPC of this Controller is waiting on and that have not
        changed for `older_than`, so a finished job releases its reservation even
        when no client asks for its status.

        Only a state Slurm reports settles an attempt. A failed query, a job Slurm
        no longer knows (`UNKNOWN`), and attempts without a job ID (`submitting`,
        `unknown`) are left as they are, so a reservation that may still be in use
        is never released.

        Each sweep queries at most `SETTLE_BATCH` attempts, resuming after the last
        one the previous sweep queried and wrapping around, so every eligible
        attempt is queried within a bounded number of sweeps however many stay
        pending or unreadable.

        Returns:
            `int`: How many attempts were queried.
        """
        now = time.time()
        eligible = [
            attempt
            for attempt in self.settleable()
            if now - attempt.updated_at.timestamp() > older_than.total_seconds()
        ]
        cursor = self._settle_cursor
        ordered = [a for a in eligible if a.id > cursor] + [a for a in eligible if a.id <= cursor]
        candidates = ordered[: self.SETTLE_BATCH]
        if candidates:
            self._settle_cursor = candidates[-1].id
        for attempt in candidates:
            assert attempt.slurm_job_id is not None
            try:
                state = self.backend.status(attempt.slurm_job_id)
            except InfrastructureError as exc:
                logger.warning(
                    "Live attempt not settled attempt_id=%s job_id=%s kind=%s",
                    attempt.id,
                    attempt.slurm_job_id,
                    exc.kind,
                )
                continue
            self.observe(
                {
                    "attempt_id": attempt.id,
                    "execution_id": attempt.execution_id,
                    "status": attempt.status,
                },
                state,
                pending_grace=older_than,
            )
        return len(candidates)

    def settle_abandoned(self, older_than: timedelta) -> list[Execution]:
        """
        Settles executions whose admission never recorded an attempt, once
        unchanged for `older_than` (see [`db.ExecutionRegistry.settle_abandoned`]).
        Each is recorded in the security audit log as `execution.settled` with
        reason `admission_abandoned`, in the same transaction.

        Returns:
            `list[Execution]`: The executions settled.
        """
        return self.registry.settle_abandoned(older_than)

    def recover(self, older_than: timedelta) -> list[Attempt]:
        """
        Marks attempts interrupted before a Slurm job ID arrived as `unknown`, for
        reconciliation (see [`db.ExecutionRegistry.mark_interrupted`]), after
        recording any Slurm job ID this Controller received but could not store.
        """
        self._record_unrecorded()
        # Settles attempts whose fence proves no sbatch ran; the rest become unknown.
        interrupted = self.registry.mark_interrupted(older_than)
        live = self.registry.live_attempts(self.platform_id)
        unknown = sum(1 for attempt in live if attempt.status == "unknown")
        if interrupted or unknown:
            logger.warning(
                "Execution attempts need reconciliation interrupted=%s unknown=%s; "
                "see nest-db execution list",
                len(interrupted),
                unknown,
            )
        return interrupted


class RecoverySweeper:
    """
    Runs [`admission.RegistryAdmission.recover`] at start and then every `interval`
    seconds on a daemon thread, until stopped, followed by
    [`submission_reconcile.SubmissionReconciler.run`] when `reconciler` is given,
    by [`admission.RegistryAdmission.settle`] when `settle_after` is given, and by
    [`admission.RegistryAdmission.settle_abandoned`] when `abandon_after` is given.
    A failed sweep is logged and retried.

    Each sweep first runs `expire_support_access`, when given: the Project store's
    removal of expired support access ([`db.ProjectStore.expire_support_access`]).
    Its failure is logged and does not stop the rest of the sweep. Without
    `admission` (a Controller without the execution registry) that is all a sweep
    does.
    """

    def __init__(
        self,
        admission: RegistryAdmission | None,
        older_than: timedelta,
        interval: float,
        *,
        settle_after: timedelta | None = None,
        abandon_after: timedelta | None = None,
        reconciler: SubmissionReconciler | None = None,
        expire_support_access: Callable[[], int] | None = None,
    ):
        self.admission = admission
        self.abandon_after = abandon_after
        self.expire_support_access = expire_support_access
        self.older_than = older_than
        self.settle_after = settle_after
        self.reconciler = reconciler
        self.interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="nest-recovery", daemon=True)

    def sweep(self) -> None:
        if self.expire_support_access is not None:
            try:
                self.expire_support_access()
            except DatabaseError as exc:
                logger.error("Support access expiry sweep failed: %s", exc)
        if self.admission is None:
            return
        try:
            self.admission.recover(self.older_than)
        except DatabaseError as exc:
            logger.error("Execution recovery sweep failed: %s", exc)
            return
        try:
            self.admission.signal_cancels()
        except DatabaseError as exc:
            logger.error("Execution cancellation sweep failed: %s", exc)
        if self.reconciler is not None:
            try:
                self.reconciler.run()
            except DatabaseError as exc:
                logger.error("Unknown submission reconciliation failed: %s", exc)
        if self.abandon_after is not None:
            try:
                self.admission.settle_abandoned(self.abandon_after)
            except DatabaseError as exc:
                logger.error("Abandoned admission sweep failed: %s", exc)
        if self.settle_after is None:
            return
        try:
            self.admission.settle(self.settle_after)
        except DatabaseError as exc:
            logger.error("Execution settle sweep failed: %s", exc)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.sweep()

    def start(self) -> RecoverySweeper:
        self.sweep()
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)
