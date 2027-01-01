"""
Platform-aware durable execution registry.

A logical execution has a stable Nest execution ID, an owner and an immutable
Project, and one record per submission attempt. Each attempt pins the Platform it
targets, a snapshot of the selected login-node endpoint and transport, the HPC
binding and effective UNIX identity, the `(platform_id, slurm_account)`
entitlement, and every resolved configuration option with its provenance.

Durability comes first: [`db.ExecutionRegistry.register`] and
[`db.ExecutionRegistry.begin_attempt`] commit before they return, so the caller
runs `sbatch` only once the attempt it is about to make is on disk. After a
Controller restart, [`db.ExecutionRegistry.live_attempts`] lists the attempts that
were in flight, and [`db.ExecutionRegistry.mark_interrupted`] turns those that
never received a Slurm job ID into `unknown`, which blocks a blind resubmission
until someone reconciles them.

A Slurm job ID, a Slurm account and a node name are never global identifiers:
every lookup by one also names the Platform. Who may read an execution is decided
by the authorization layer; every read method takes the caller's Project, so a
lookup can never cross a Project boundary. [`db.ExecutionRegistry.find_runs`]
takes several Projects instead, so it lists runs of those alone, and only the ones
the caller is authorized to read may be passed to it. The only other exceptions
are the recovery methods [`db.ExecutionRegistry.live_attempts`] and
[`db.ExecutionRegistry.mark_interrupted`], which serve the Controller's own
restart reconciliation across all Projects and must never back a User-facing API.

Platforms and login nodes come from the HPC Platform Catalog (D07): an attempt
takes the [`db.LoginEndpoint`] the server selected, and is recorded only while that
Platform is active and granted to the execution's Project and the node is still
approved for the transport mode, checked in the same transaction. The account it
charges comes from the Platform-scoped Slurm Account Registry (D08), as chosen by
[`authz.AccountResolver`], and must still be linked to the Project for that mode.

Admission limits (F02a): with a [`db.Reservation`] and
[`config.AdmissionLimits`], [`db.ExecutionRegistry.begin_attempt`] also checks that
the submitter's session and membership still allow it, takes the `nest.admission`
advisory lock, counts the reservations held by live attempts, and records the new
attempt's reservation, all in the transaction that records the attempt. A
reservation is held while its attempt is live and released only by the attempt
reaching a final state (see migration 0018). Under `NEST_ADMISSION_POLICY=slurm`
the compute quotas are not checked, but the reservation is recorded and held alike.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, LiteralString
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

from .. import interconnect, signals
from .._logging import get_logger
from ..backends.slurm import new_execution_id
from ..config import AdmissionLimits
from ..execution_search import Search
from ..gpu_types import GpuTypeLimit
from ..outcome import WORKER_PROTOCOL
from ._transaction import as_uuid, transaction
from .accounting import enqueue, queue_exists
from .connection import Database
from .hpc_access import AuthorityPin, effective_policy
from .identity import lock_session_family
from .limits import (
    EffectiveLimit,
    UsageTotals,
    effective_limits,
    max_value,
    project_usage,
)
from .platforms import DEFAULT_SSH_PORT, EndpointNotApprovedError, LoginEndpoint
from .projects import LIVE_MEMBERSHIP

logger = get_logger("nest.db.executions")

EXECUTION_STATUSES = ("pending", "active", "succeeded", "failed", "cancelled")
"""
Logical execution states. `succeeded` and `cancelled` are final; `failed` is
terminal until a retry starts a new attempt (back to `active`).
"""

ATTEMPT_STATUSES = (
    "submitting",
    "submitted",
    "running",
    "succeeded",
    "failed",
    "cancelled",
    "unknown",
)
"""Attempt states. `succeeded`, `failed` and `cancelled` are final."""

LIVE_ATTEMPT_STATUSES = ("submitting", "submitted", "running", "unknown")
"""Attempt states that hold an execution: no other attempt may start meanwhile."""

FINAL_ATTEMPT_STATUSES = ("succeeded", "failed", "cancelled")

ADMISSION_ABANDONED = "admission_abandoned"
"""
The `error_kind` of an execution settled `failed` because its admission never
recorded an attempt (0042, see [`db.ExecutionRegistry.settle_abandoned`]).
"""

# Attempt states Slurm must have accepted, so they always carry a Slurm job ID.
_NEEDS_SLURM_JOB = frozenset({"submitted", "running", "succeeded"})

_TRANSITIONS: dict[str, frozenset[str]] = {
    "submitting": frozenset({"submitted", "failed", "cancelled", "unknown"}),
    "submitted": frozenset({"running", "succeeded", "failed", "cancelled", "unknown"}),
    "running": frozenset({"succeeded", "failed", "cancelled", "unknown"}),
    "unknown": frozenset({"submitted", "running", "succeeded", "failed", "cancelled"}),
}
_EXECUTION_AFTER_ATTEMPT = {"succeeded": "succeeded", "failed": "failed", "cancelled": "cancelled"}
_MAX_ERROR_MESSAGE = 4000

_EXECUTION_COLUMNS = (
    "execution_id, project_id, owner_user_id, "
    # Added by 0026. Read through to_jsonb so a database not yet upgraded reads NULL.
    "(to_jsonb(executions) ->> 'owner_service_principal_id')::uuid "
    "AS owner_service_principal_id, kind, "
    "idempotency_key, request_digest, requested_options, status, created_at, updated_at, "
    "finished_at, "
    # Added by 0042. Read through to_jsonb so a database not yet upgraded reads NULL.
    "to_jsonb(executions) ->> 'error_kind' AS error_kind"
)
_ATTEMPT_COLUMNS = (
    "a.id, a.execution_id, a.attempt_number, a.platform_id, p.slug AS platform_slug, "
    "a.login_node_id, a.login_node_host, a.login_node_port, a.transport_mode, "
    "a.host_key_pin_ref, a.hpc_binding_id, "
    "a.hpc_binding_version, a.unix_user, a.unix_uid, a.slurm_account_id, a.slurm_account, "
    "a.slurm_account_origin, a.source_digest, "
    "a.environment_digest, a.runtime_digest, a.status, a.slurm_job_id, a.slurm_state, "
    "a.output_ref, a.usage_ref, a.error_kind, a.error_message, a.created_at, a.updated_at, "
    "a.submitted_at, a.finished_at, "
    # Added by 0019. Read through to_jsonb so a database not yet upgraded reads NULL.
    "to_jsonb(a) ->> 'execution_authority' AS execution_authority, "
    "(to_jsonb(a) ->> 'platform_authority_policy_version')::integer "
    "AS platform_authority_policy_version, "
    "(to_jsonb(a) ->> 'project_authority_policy_version')::integer "
    "AS project_authority_policy_version, "
    # Added by 0021, read the same way.
    "(to_jsonb(a) ->> 'worker_protocol')::integer AS worker_protocol, "
    # Added by 0023, read the same way.
    "to_jsonb(a) ->> 'sbatch_fence' AS sbatch_fence, "
    "(to_jsonb(a) ->> 'sbatch_started_at')::timestamptz AS sbatch_started_at, "
    # Added by 0041, read the same way.
    "(to_jsonb(a) ->> 'worker_sbatch_at')::timestamptz AS worker_sbatch_at, "
    # Added by 0047, read the same way: NULL (an older schema) is false.
    "COALESCE((to_jsonb(a) ->> 'worker_log_in_attempt')::boolean, false) "
    "AS worker_log_in_attempt, "
    "COALESCE((to_jsonb(a) ->> 'build_log_in_attempt')::boolean, false) "
    "AS build_log_in_attempt, "
    "(to_jsonb(a) ->> 'cancel_requested_at')::timestamptz AS cancel_requested_at, "
    "(to_jsonb(a) ->> 'cancel_requested_by')::uuid AS cancel_requested_by, "
    "(to_jsonb(a) ->> 'cancel_signalled_at')::timestamptz AS cancel_signalled_at, "
    # Added by 0026, read the same way.
    "(to_jsonb(a) ->> 'cancel_requested_by_service_principal_id')::uuid "
    "AS cancel_requested_by_service_principal_id, "
    # Added by 0030, read the same way.
    "to_jsonb(a) ->> 'python_version' AS python_version, "
    "to_jsonb(a) ->> 'function_module' AS function_module, "
    "to_jsonb(a) ->> 'function_name' AS function_name"
)
# The per-attempt preflight report (0056) is up to 512 KiB, so it is selected only
# where a caller may see it, never by a listing. Read through to_jsonb so a
# database not yet upgraded reads NULL.
_ATTEMPT_DETAIL_COLUMNS = (
    _ATTEMPT_COLUMNS + ", to_jsonb(a) -> 'interconnect_report' AS interconnect_report"
)
_ATTEMPT_FROM = "execution_attempts a JOIN hpc_platforms p ON p.id = a.platform_id"
# Restricts an attempt query to one Project; its parameter comes first.
_IN_PROJECT = "JOIN executions e ON e.execution_id = a.execution_id AND e.project_id = %s"
# A listing's keyset and order when every row has rank 0 (no ranked query).
_UNRANKED_KEYSET: LiteralString = (
    "AND (%(older_at)s::timestamptz IS NULL "
    "OR (created_at, execution_id) < (%(older_at)s, %(older_id)s::text)) "
)
_UNRANKED_ORDER: LiteralString = "ORDER BY created_at DESC, execution_id DESC"


def _job_match(param: LiteralString) -> LiteralString:
    """
    Whether the run has an attempt on the listing's Platform with the job ID bound
    as `param`: any of its attempts, not only the latest, found through the
    `(platform_id, slurm_job_id)` index.
    """
    return (
        "execution_id IN (SELECT execution_id FROM execution_attempts "
        f"WHERE platform_id = %(platform)s AND slurm_job_id = %({param})s)"
    )


def _name_match(param: LiteralString) -> LiteralString:
    """
    Whether the run's latest attempt is named like the pattern bound as `param`
    (escaped for `ESCAPE` already): its function (`module.qualname`) or its Slurm
    job name (its `job_name` option). A NULL one matches nothing.
    """
    return (
        "EXISTS (SELECT 1 FROM execution_attempts named "
        "WHERE named.id = latest.latest_attempt_id AND ("
        "named.function_module || '.' || named.function_name ILIKE "
        # One backslash reaches the statement: it escapes the next pattern character.
        f"%({param})s ESCAPE '\\' "
        "OR (SELECT o.value #>> '{}' FROM execution_attempt_options o "
        f"WHERE o.attempt_id = named.id AND o.name = 'job_name') ILIKE %({param})s "
        "ESCAPE '\\'))"
    )


@dataclass(frozen=True)
class _SearchSql:
    """
    What a search adds to a listing's statement, as
    [`db.executions._search_sql`] builds it. The defaults are a listing without one.
    """

    join: LiteralString = ""
    """A join naming each run's rank `search.rank`; empty when every rank is 0."""
    where: LiteralString = ""
    """The search's conditions, each parenthesized and combined by AND."""
    rank: LiteralString = "0 AS search_rank"
    matched: LiteralString = "0 AS matched_attempt"
    keyset: LiteralString = _UNRANKED_KEYSET
    order: LiteralString = _UNRANKED_ORDER


def _search_sql(search: Search | None, params: dict[str, Any]) -> _SearchSql:
    """
    The statement parts of `search`, binding its values into `params`. A filter is
    named only when it is set.
    """
    if search is None:
        return _SearchSql()
    conditions: list[LiteralString] = []
    if search.slurm_job_id is not None:
        params["search_job"] = search.slurm_job_id
        conditions.append(_job_match("search_job"))
    if search.name is not None:
        params["search_name"] = search.name
        conditions.append(_name_match("search_name"))
    if search.partition is not None:
        params["search_partition"] = search.partition
        conditions.append(
            "EXISTS (SELECT 1 FROM execution_attempt_options o "
            "WHERE o.attempt_id = latest.latest_attempt_id AND o.name = 'partition' "
            "AND %(search_partition)s = ANY(string_to_array(o.value #>> '{}', ',')))"
        )
    if search.gpu_type is not None:
        params["search_gpu_type"] = search.gpu_type
        # The latest attempt's recorded resolved type, else the execution's
        # requested type for older records: the same value a row's resources
        # show. Measured hardware (accounting) and partition names are never read.
        conditions.append(
            "COALESCE("
            "NULLIF((SELECT o.value #>> '{}' FROM execution_attempt_options o "
            "WHERE o.attempt_id = latest.latest_attempt_id AND o.name = 'gpu_type'), ''), "
            "executions.requested_options ->> 'gpu_type') = %(search_gpu_type)s"
        )
    if search.environment_digest is not None:
        params["search_environment_digest"] = search.environment_digest
        # The latest attempt's recorded digest; a missing one (NULL) matches nothing.
        conditions.append("latest.latest_environment_digest = %(search_environment_digest)s")
    if search.owner_user_id is not None:
        params["search_user"] = search.owner_user_id
        # A former member's runs name no owner in a listing, so none is found by one.
        conditions.append("owner_user_id = %(search_user)s AND owner.member")
    found = _SearchSql()
    if search.job_ids:
        params["job_ids"] = list(search.job_ids)
        found = replace(
            found,
            matched=(
                "(SELECT COALESCE(MAX(job.attempt_number), 0) FROM execution_attempts job "
                "WHERE job.execution_id = executions.execution_id "
                "AND job.platform_id = %(platform)s AND job.slurm_job_id = ANY(%(job_ids)s)) "
                "AS matched_attempt"
            ),
        )
    if search.query is not None:
        exact: list[LiteralString] = []
        if search.query.slurm_job_id is not None:
            params["query_job"] = search.query.slurm_job_id
            exact.append(_job_match("query_job"))
        if search.query.id_prefix is not None:
            params["query_prefix"] = search.query.id_prefix
            exact.append("starts_with(execution_id, %(query_prefix)s)")
        if not search.ranked:
            # A run matches when any way of reading the query does.
            if search.query.name is not None:
                params["query_name"] = search.query.name
                exact.append(_name_match("query_name"))
            conditions.append(" OR ".join(f"({part})" for part in exact))
        else:
            # Rank 0 for a job ID or Execution ID match, 1 for a name match alone.
            params["query_name"] = search.query.name
            found = replace(
                found,
                join=(
                    "JOIN LATERAL (SELECT CASE WHEN ("
                    + " OR ".join(f"({part})" for part in exact)
                    + ") THEN 0 ELSE 1 END AS rank) search ON true "
                ),
                rank="search.rank AS search_rank",
                keyset=(
                    "AND (%(older_at)s::timestamptz IS NULL "
                    "OR search.rank > %(older_rank)s "
                    "OR (search.rank = %(older_rank)s "
                    "AND (created_at, execution_id) < (%(older_at)s, %(older_id)s::text))) "
                ),
                order="ORDER BY search.rank, created_at DESC, execution_id DESC",
            )
            conditions.append(f"(search.rank = 0 OR {_name_match('query_name')})")
    if conditions:
        found = replace(found, where="".join(f"AND ({condition}) " for condition in conditions))
    return found


class ExecutionRegistryError(Exception):
    """An execution registry change was refused. Nothing was changed."""


class ExecutionNotFoundError(ExecutionRegistryError):
    """The execution or attempt does not exist (in the given Project)."""


class IdempotencyConflictError(ExecutionRegistryError):
    """The idempotency key was already used for a different request."""


class AttemptInFlightError(ExecutionRegistryError):
    """The execution already has an attempt in flight, possibly with an unknown outcome."""


class ExecutionClosedError(ExecutionRegistryError):
    """The execution already succeeded or was cancelled, so no new attempt may start."""


class InvalidTransitionError(ExecutionRegistryError):
    """The attempt cannot move to the requested status from its current one."""


class AlreadyFinalError(InvalidTransitionError):
    """
    The attempt is already in the final status requested, as when two paths (the
    call's completion and a status sweep) settle the same outcome. Nothing was
    changed; the first record stands.
    """


class PlatformUnavailableError(ExecutionRegistryError):
    """The Platform is unknown, disabled, or not granted to the execution's Project."""


class AccountNotPermittedError(ExecutionRegistryError):
    """The Slurm account is not an active account linked to the Project for the mode."""


class PartitionNotPermittedError(ExecutionRegistryError):
    """
    The Slurm partition the call selected is no longer one the Project's account
    is entitled to on the Platform (migration 0028).
    """


class GpuTypeNotPermittedError(ExecutionRegistryError):
    """
    The GPU type the call requires on its partition is no longer one the Project's
    account is entitled to on the Platform (migration 0033).
    """


class SlurmGrantNotPermittedError(ExecutionRegistryError):
    """
    A Slurm grant the call's options were admitted under (a QoS, exclusive nodes or
    a restricted profile) is no longer one the Project's account holds on the
    Platform (migration 0035).
    """


@dataclass(frozen=True)
class SlurmObservation:
    """
    What Slurm itself last reported about an attempt's allocation (migration 0035).
    Every field Slurm did not report is `None`.

    Attributes:
        attempt_id (`int`): The attempt.
        source (`str`): `squeue` or `sacct`.
        observed_at (`datetime`): When the Controller read it.
        partition, qos, account, node_list (`str | None`): As Slurm printed them.
    """

    attempt_id: int
    source: str
    observed_at: datetime
    partition: str | None = None
    qos: str | None = None
    account: str | None = None
    node_list: str | None = None


_OBSERVED_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _observed(value: str | None, pattern: re.Pattern[str] | None = _OBSERVED_NAME) -> str | None:
    """A reported value as stored: `None` when empty or not in the expected form."""
    if value is None:
        return None
    value = value.strip()
    if not value or value in ("(null)", "None"):
        return None
    if pattern is None:
        return value[:2000]
    return value if pattern.fullmatch(value) else None


class ProviderNotApprovedError(ExecutionRegistryError):
    """The Provider no longer accepts Runs from the execution's Project (G03)."""


class ListingTimeoutError(ExecutionRegistryError):
    """A listing read more history than its statement budget allows."""


class SubmitterNotAuthorizedError(ExecutionRegistryError):
    """
    The submitter's session was revoked or expired, the User was disabled, or their
    membership no longer allows `run.submit`, since the call was authorized. For a
    service principal: its service session, trust policy or principal was revoked
    or expired, or no grant in force gives it `run.submit` on the Project and
    Platform any more.
    """


class AuthorityNotPermittedError(ExecutionRegistryError):
    """
    The execution authority is not permitted for the Project on the Platform by the
    policies in force, or the policies changed since the attempt was resolved.
    """


class BindingNotVerifiedError(ExecutionRegistryError):
    """
    A `user_owned` attempt's HPC binding is not the execution owner's current,
    verified binding on the attempt's Platform (it was revoked, replaced, never
    verified, or belongs to someone else).
    """


class AdmissionLimitError(ExecutionRegistryError):
    """
    Admitting the attempt would exceed an admission limit (F02a). Nothing was recorded.

    Attributes:
        reason (`str`): Machine-readable limit, such as `active_per_user` or
            `gpu_per_project`.
        limit (`int`): The configured bound.
        current (`int`): What is already held (or, for a per-request limit, what was
            asked for).
        requested (`int`): What this attempt would add.
        source (`str`): Where the limit comes from: `deployment` (`NEST_LIMIT_*`),
            `project` (set by the Project's administrators) or `platform_ceiling`
            (a platform administrator's ceiling) (F02c).
        scope (`str | None`): For a per-Project limit, whether it counts the
            Project's live attempts on every Platform (`project`) or only on the
            attempt's Platform (`platform`).
    """

    def __init__(
        self,
        reason: str,
        limit: int,
        current: int,
        requested: int,
        message: str,
        *,
        source: str = "deployment",
        scope: str | None = None,
    ):
        self.reason = reason
        self.limit = limit
        self.current = current
        self.requested = requested
        self.source = source
        self.scope = scope
        super().__init__(message)


@dataclass(frozen=True)
class LimitUsage:
    """
    [`db.ExecutionRegistry.limit_usage`]: each enforced limit with what counts
    against it (`None` for a per-request limit), and the Project's live use on
    every Platform and on the asked one.
    """

    limits: tuple[tuple[EffectiveLimit, int | None], ...]
    usage: UsageTotals
    platform_usage: UsageTotals


@dataclass(frozen=True)
class Reservation:
    """
    What an attempt reserves while it is live.

    Attributes:
        cpu, gpu (`int`): CPUs and GPUs the whole job is allocated, across all its
            nodes and tasks, including the worker script's defaults.
        walltime_seconds (`int | None`): The `--time` it is submitted with.
        bounded (`bool`): Whether the job's allocation is pinned to `cpu` and `gpu`.
            `False` for a `SubmitJob` script, whose own directives Nest cannot
            bound: the counts are then only what was requested.
        nodes (`int`): Nodes the job is allocated.
        memory_mb (`int | None`): The `--mem` it is submitted with on each node, in
            MiB: the call's `memory=`, else the Platform's `MEMORY_PER_GPU` times
            its GPUs per node, else under bounded admission the worker script's
            default passed explicitly; `None` when none applies (the script's own
            default, under the `slurm` policy only). Checked against
            `NEST_LIMIT_MEMORY_PER_NODE`; not a pooled
            quota, so not stored with the reservation (the attempt's options
            record it).
        gpu_type (`str | None`): The logical GPU type its GPUs count against
            ([`gpu_types.attributed_gpu_type`], 0034); `None` attributes them to
            no type. Needs `gpu`.
        build_partition (`str | None`), build_gpus (`int | None`): For a call with
            an environment, the partition and GPUs per node of its environment
            build as admitted, recorded with the reservation's limits (`build`) so
            a per-type cap enabled later knows where a still-running build may
            hold GPUs. `None` without an environment.
    """

    cpu: int = 0
    gpu: int = 0
    walltime_seconds: int | None = None
    bounded: bool = True
    nodes: int = 1
    memory_mb: int | None = None
    gpu_type: str | None = None
    build_partition: str | None = None
    build_gpus: int | None = None

    def __post_init__(self) -> None:
        if self.gpu_type is not None and self.gpu < 1:
            raise ValueError("A reservation attributed to a GPU type needs GPUs")
        if self.build_gpus is not None and self.build_gpus < 0:
            raise ValueError("build_gpus must not be negative")


@dataclass(frozen=True)
class GpuTypeCap:
    """
    The operator's cap on one logical GPU type, with what admission counts against
    it (0034): live reservations attributed to the type, and conservatively every
    live GPU reservation attributed to no type whose attempt's partition offers
    the type, isn't described by the inventory, or isn't recorded. That covers
    attempts admitted before 0034, before the inventory or its limits, so a cap
    never undercounts what Slurm may already have allocated.

    Attributes:
        limit ([`gpu_types.GpuTypeLimit`]): The bounds.
        offered_on (`tuple[str, ...]`): Partitions the inventory offers the type on.
        described (`tuple[str, ...]`): Every partition the inventory describes.
    """

    limit: GpuTypeLimit
    offered_on: tuple[str, ...] = ()
    described: tuple[str, ...] = ()


@dataclass(frozen=True)
class Submitter:
    """
    Who is submitting, rechecked when the attempt is recorded: a Nest User or a
    service principal (D10), never both.

    Attributes:
        user_id (`UUID | None`): The Nest User; must own the execution.
        session_id (`UUID | None`): Their session, when the call carried one. For
            a service principal, its service session, which is required.
        service_principal_id (`UUID | None`): The service principal; must own the
            execution.
    """

    user_id: UUID | None
    session_id: UUID | None = None
    service_principal_id: UUID | None = None

    def __post_init__(self):
        if (self.user_id is None) == (self.service_principal_id is None):
            raise ValueError("A submitter is a User or a service principal")
        if self.service_principal_id is not None and self.session_id is None:
            raise ValueError("A service principal submits through a service session")

    @classmethod
    def service(cls, service_principal_id: UUID, session_id: UUID) -> Submitter:
        """A service principal submitting through one service session."""
        return cls(None, session_id, service_principal_id)

    def owns(self, execution: Mapping[str, Any]) -> bool:
        """Whether this submitter owns an `executions` row."""
        if self.service_principal_id is not None:
            return execution.get("owner_service_principal_id") == self.service_principal_id
        return (
            execution.get("owner_service_principal_id") is None
            and execution["owner_user_id"] == self.user_id
        )


_SUBMIT_ROLES = ["owner", "admin", "member"]
"""Project roles whose members may `run.submit`, as [`authz.policy`] decides."""


def check_request_limits(limits: AdmissionLimits, reservation: Reservation) -> None:
    """
    Checks the per-request bounds of `limits` that need no database. Under
    `NEST_ADMISSION_POLICY=slurm` these are compute quotas Nest does not enforce:
    Slurm's partition and QoS limits decide, so nothing is checked.

    Raises:
        [`db.AdmissionLimitError`]: If one is exceeded, or the walltime is
            unknown, which cannot be bounded.
    """
    if not limits.compute_quotas:
        return
    if reservation.cpu > limits.cpu_per_request:
        raise AdmissionLimitError(
            "cpu_per_request",
            limits.cpu_per_request,
            reservation.cpu,
            reservation.cpu,
            f"At most {limits.cpu_per_request} CPUs may be requested per submission",
        )
    if reservation.gpu > limits.gpu_per_request:
        raise AdmissionLimitError(
            "gpu_per_request",
            limits.gpu_per_request,
            reservation.gpu,
            reservation.gpu,
            f"At most {limits.gpu_per_request} GPUs may be requested per submission",
        )
    if reservation.nodes > limits.nodes_per_request:
        raise AdmissionLimitError(
            "nodes_per_request",
            limits.nodes_per_request,
            reservation.nodes,
            reservation.nodes,
            f"At most {limits.nodes_per_request} nodes may be requested per submission",
        )
    if reservation.walltime_seconds is None:
        raise AdmissionLimitError(
            "walltime_unbounded",
            limits.walltime_seconds,
            0,
            0,
            "The submission has no bounded Slurm time limit; request one such as 01:00:00",
        )
    if reservation.walltime_seconds > limits.walltime_seconds:
        raise AdmissionLimitError(
            "walltime",
            limits.walltime_seconds,
            reservation.walltime_seconds,
            reservation.walltime_seconds,
            f"The time limit may be at most {limits.walltime_seconds} seconds per submission",
        )
    if reservation.memory_mb is not None and reservation.memory_mb > limits.memory_per_node_mb:
        raise AdmissionLimitError(
            "memory_per_node",
            limits.memory_per_node_mb,
            reservation.memory_mb,
            reservation.memory_mb,
            f"At most {limits.memory_per_node_mb}M of memory may be requested per node "
            f"(NEST_LIMIT_MEMORY_PER_NODE), but the job asks for {reservation.memory_mb}M",
        )


def _storable_walltime(seconds: int | None) -> int | None:
    """The walltime as the reservation records it: positive and within an `integer`."""
    if seconds is None or not 0 < seconds <= MAX_RESERVED_WALLTIME:
        return None
    return seconds


def _check_service_submitter(
    cursor: Any, submitter: Submitter, project_id: UUID, platform_id: UUID
) -> None:
    """
    Re-checks a service principal (D10), holding the locks every revocation
    conflicts with until the attempt commits: the principal row (`FOR SHARE`;
    revoking it updates it), its service session and that session's trust policy,
    the grant giving `run.submit` on the Project and the attempt's Platform, and
    the Platform's grant to the Project. A revocation, expiry or Platform change
    that commits first refuses the attempt; one that starts later waits until the
    attempt and its reservation are committed. Expiry is read with the wall clock,
    after the locks were granted.
    """
    principal = cursor.execute(
        "SELECT status FROM service_principals WHERE id = %s FOR SHARE",
        (submitter.service_principal_id,),
    ).fetchone()
    if principal is None or principal["status"] != "active":
        raise SubmitterNotAuthorizedError("The service principal is revoked")
    # The trust policy before the session, the order revoking a policy uses.
    policy = cursor.execute(
        "SELECT tp.status FROM workload_trust_policies tp "
        "JOIN service_sessions s ON s.trust_policy_id = tp.id "
        "WHERE s.id = %s AND s.service_principal_id = %s FOR SHARE OF tp",
        (submitter.session_id, submitter.service_principal_id),
    ).fetchone()
    session = cursor.execute(
        "SELECT revoked_at, expires_at > clock_timestamp() AS live FROM service_sessions "
        "WHERE id = %s AND service_principal_id = %s FOR SHARE",
        (submitter.session_id, submitter.service_principal_id),
    ).fetchone()
    if (
        policy is None
        or policy["status"] != "active"
        or session is None
        or session["revoked_at"] is not None
        or not session["live"]
    ):
        raise SubmitterNotAuthorizedError("The service session was revoked or has expired")
    grant = cursor.execute(
        "SELECT 1 FROM service_principal_grants g "
        "JOIN projects p ON p.id = g.project_id AND p.deleted_at IS NULL "
        "JOIN hpc_platforms hp ON hp.id = g.platform_id AND hp.status = 'active' "
        "JOIN hpc_platform_project_grants pg "
        "ON pg.platform_id = g.platform_id AND pg.project_id = g.project_id "
        "WHERE g.service_principal_id = %s AND g.project_id = %s AND g.platform_id = %s "
        "AND g.status = 'active' AND 'run.submit' = ANY (g.capabilities) "
        "FOR SHARE OF g, pg",
        (submitter.service_principal_id, project_id, platform_id),
    ).fetchone()
    if grant is None:
        raise SubmitterNotAuthorizedError(
            "No grant in force gives the service principal run.submit on this Project and "
            "Platform any more"
        )


def _check_submitter(
    cursor: Any, submitter: Submitter, project_id: UUID, platform_id: UUID | None = None
) -> None:
    """
    Re-checks the session, User and membership, holding the locks every
    revocation conflicts with until the attempt commits. A service principal is
    re-checked by its own rules instead (see `_check_service_submitter`), which
    need the attempt's `platform_id`.

    The locks follow the order session rotation and revocation use (see
    `db.identity.lock_session_family`): the session family's advisory lock, then the User
    row (`FOR SHARE`), then the submitting session's row and the live session of
    its family (`FOR SHARE`), then the membership. So a revocation (`revoke_session`
    takes the family lock and updates the family's rows; `revoke_user_sessions` and
    a disable lock the User row `FOR UPDATE`; a removal or role change updates the
    membership) that commits first is seen here and refuses the attempt, and one
    that starts later waits until this attempt and its reservation are committed.
    """
    if submitter.service_principal_id is not None:
        if platform_id is None:
            raise ValueError("A service principal is re-checked on the attempt's Platform")
        _check_service_submitter(cursor, submitter, project_id, platform_id)
        return
    if submitter.session_id is not None:
        family = cursor.execute(
            "SELECT family_id FROM user_sessions WHERE id = %s AND user_id = %s",
            (submitter.session_id, submitter.user_id),
        ).fetchone()
        if family is None:
            raise SubmitterNotAuthorizedError("Your Nest session was revoked or has expired")
        lock_session_family(cursor, family["family_id"])
    user = cursor.execute(
        "SELECT status FROM users WHERE id = %s FOR SHARE", (submitter.user_id,)
    ).fetchone()
    if user is None or user["status"] != "active":
        raise SubmitterNotAuthorizedError("Your Nest account is disabled")
    if submitter.session_id is not None:
        # New statements after the locks: under READ COMMITTED they see every
        # revocation that committed while this transaction waited. A session
        # rotated by a refresh is still the same sign-in while its family has a
        # live session; a revocation (sign-out, an admin) revokes the whole family.
        # Only the submitting session's row is read and locked, besides whether
        # its family still has one that can be refreshed (at most one session of a
        # family is unrevoked, so user_sessions_family_live answers that directly).
        # The sessions a refresh rotated away are neither read nor locked: none can
        # be refreshed, and a revocation ends the family through its live session.
        own = cursor.execute(
            "SELECT revoked_at, revoked_reason, expires_at > now() AS live "
            "FROM user_sessions WHERE id = %s AND family_id = %s FOR SHARE",
            (submitter.session_id, family["family_id"]),
        ).fetchone()
        family_live = cursor.execute(
            "SELECT 1 FROM user_sessions WHERE family_id = %s AND revoked_at IS NULL "
            "AND expires_at > now() LIMIT 1 FOR SHARE",
            (family["family_id"],),
        ).fetchone()
        if (
            own is None
            or not own["live"]
            or family_live is None
            or (own["revoked_at"] is not None and own["revoked_reason"] != "rotated")
        ):
            raise SubmitterNotAuthorizedError("Your Nest session was revoked or has expired")
    member = cursor.execute(
        "SELECT 1 FROM project_memberships m "
        "JOIN projects p ON p.id = m.project_id AND p.deleted_at IS NULL "
        "WHERE m.project_id = %s AND m.user_id = %s AND m.role = ANY(%s) "
        f"AND {LIVE_MEMBERSHIP} FOR SHARE OF m",
        (project_id, submitter.user_id, _SUBMIT_ROLES),
    ).fetchone()
    if member is None:
        raise SubmitterNotAuthorizedError(
            "Your membership in the Project no longer allows submitting Runs"
        )


_ADMISSION_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('nest.admission', 0))"

MAX_RESERVED_WALLTIME = 2**31 - 1
"""Longest walltime, in seconds, `execution_reservations.walltime_seconds` (an
`integer`) can hold. A longer one can only pass admission under
`NEST_ADMISSION_POLICY=slurm`, where Slurm decides; it is recorded as unknown."""


_LIMIT_SOURCE_TEXT = {
    "deployment": "the limit of {limit}",
    "project": "the Project's own limit of {limit} (set by its Owners and Admins)",
    "platform_ceiling": "this Platform's ceiling of {limit} (set by a platform administrator)",
    "gpu_type_inventory": "the operator's limit of {limit} for this GPU type",
}

_CHECK_ORDER = (
    "submissions_per_minute",
    "active_per_user",
    "active_per_project",
    "active_per_platform",
    "cpu_per_project",
    "gpu_per_project",
    "gpu_type_per_project",
    "gpu_type_per_platform",
)

_REQUEST_LIMIT_TEXT = {
    "cpu_per_request": ("CPUs", "requested per submission"),
    "gpu_per_request": ("GPUs", "requested per submission"),
    "nodes_per_request": ("nodes", "requested per submission"),
    "walltime_seconds": ("seconds of time limit", "per submission"),
}


def _check_effective_request(effective: list[EffectiveLimit], reservation: Reservation) -> None:
    """
    The per-request checks of the effective limits (F02c), with the source of
    each. A deployment limit was already checked by [`db.check_request_limits`]
    unless the policy leaves it to Slurm; checking it again here is harmless.
    """
    asked = {
        "cpu_per_request": reservation.cpu,
        "gpu_per_request": reservation.gpu,
        "nodes_per_request": reservation.nodes,
        "walltime_seconds": reservation.walltime_seconds,
    }
    for limit in effective:
        if limit.scope != "request":
            continue
        value = asked[limit.name]
        bound = _LIMIT_SOURCE_TEXT[limit.source].format(limit=limit.value)
        if value is None:
            raise AdmissionLimitError(
                "walltime_unbounded",
                limit.value,
                0,
                0,
                "The submission has no bounded Slurm time limit, and "
                f"{bound} seconds applies; request one such as 01:00:00",
                source=limit.source,
            )
        if value > limit.value:
            what, per = _REQUEST_LIMIT_TEXT[limit.name]
            raise AdmissionLimitError(
                "walltime" if limit.name == "walltime_seconds" else limit.name,
                limit.value,
                value,
                value,
                f"{value} {what} {per} is above {bound}. Nothing was submitted",
                source=limit.source,
            )


@dataclass(frozen=True)
class LimitPreflight:
    """
    A read-only snapshot of the effective limits (F02c) and the Project's live CPU
    and GPU reservations, for choosing among candidate allocations before one is
    admitted (E09 `partition="auto"`).

    It filters only: nothing is reserved or locked past the read, and the one
    chosen allocation is checked again, atomically, by
    [`db.ExecutionRegistry.begin_attempt`]. A limit lowered or usage added after
    the read refuses there, never admits more.

    Attributes:
        effective (`tuple[db.limits.EffectiveLimit, ...]`): The effective limits.
        usage (`Mapping[str, int]`): `project_cpu`, `project_gpu`,
            `project_platform_cpu` and `project_platform_gpu` of live attempts.
    """

    effective: tuple[EffectiveLimit, ...]
    usage: Mapping[str, int]

    def check(self, reservation: Reservation) -> None:
        """
        Refuses an allocation the effective per-request limits, or the per-Project
        CPU and GPU limits with the snapshot's usage, would refuse.

        Raises:
            [`db.AdmissionLimitError`]: As [`db.ExecutionRegistry.begin_attempt`]
                would for the same limit.
        """
        _check_effective_request(list(self.effective), reservation)
        per_project = {
            "cpu_per_project": ("cpu", reservation.cpu, "CPUs reserved by the Project"),
            "gpu_per_project": ("gpu", reservation.gpu, "GPUs reserved by the Project"),
        }
        for limit in self.effective:
            if limit.name not in per_project:
                continue
            column, requested, what = per_project[limit.name]
            if limit.scope == "platform":
                current = self.usage[f"project_platform_{column}"]
                what += " on this Platform"
            else:
                current = self.usage[f"project_{column}"]
            if requested and current + requested > limit.value:
                above = _LIMIT_SOURCE_TEXT[limit.source].format(limit=limit.value)
                raise AdmissionLimitError(
                    limit.name,
                    limit.value,
                    int(current),
                    requested,
                    f"Admission limit reached: {what} would be {int(current) + requested}, "
                    f"above {above}. Nothing was submitted; retry once a Run finishes",
                    source=limit.source,
                    scope=limit.scope,
                )


def _gpu_type_occupancy(
    cursor: Any,
    project_id: UUID,
    platform_id: UUID,
    gpu_type: str,
    cap: GpuTypeCap,
    *,
    exclude_attempt: int | None = None,
) -> dict[str, Any]:
    """
    What live reservations on the Platform count against a capped GPU type:
    `project_gpu` (the Project's) and `gpu` (everyone's) GPUs attributed to it, or
    unattributed on a partition that offers it, isn't described or isn't
    recorded; and `unbounded`, how many of those are batch scripts, which may hold
    more than they declared.

    Whatever their attribution, the GPUs of a live attempt whose environment
    build may still hold an allocation (a call with an environment whose build
    isn't recorded as finished) count too, when the build's recorded partition
    may allocate the type with GPUs, or when no build was recorded with the
    reservation (admitted before builds were). Attribution covers only the
    worker's partition, and the reservation holds `max(worker, build)` GPUs.
    """
    return cursor.execute(
        "SELECT COALESCE(sum(r.gpu) FILTER (WHERE r.project_id = %(project)s), 0) "
        "AS project_gpu, COALESCE(sum(r.gpu), 0) AS gpu, "
        "count(*) FILTER (WHERE NOT r.bounded) AS unbounded "
        "FROM execution_reservations r JOIN execution_attempts a ON a.id = r.attempt_id "
        "JOIN executions e ON e.execution_id = a.execution_id "
        "LEFT JOIN execution_attempt_options o ON o.attempt_id = a.id "
        "AND o.name = 'partition' "
        "LEFT JOIN attempt_environment_builds b ON b.attempt_id = a.id "
        "WHERE r.platform_id = %(platform)s AND (r.gpu > 0 OR NOT r.bounded) "
        "AND a.status = ANY(%(live)s) AND a.id IS DISTINCT FROM %(attempt)s "
        "AND (r.gpu_type = %(gpu_type)s OR (r.gpu_type IS NULL AND ("
        "o.value IS NULL OR o.value #>> '{}' = ANY(%(offered)s) "
        "OR NOT o.value #>> '{}' = ANY(%(described)s))) "
        "OR (e.requested_options ? 'environment_digest' "
        "AND (b.state IS NULL OR b.state NOT IN ('succeeded', 'failed')) "
        "AND (NOT r.limits ? 'build' OR ((r.limits #>> '{build,gpus}')::int > 0 AND ("
        "r.limits #>> '{build,partition}' IS NULL "
        "OR r.limits #>> '{build,partition}' = ANY(%(offered)s) "
        "OR NOT r.limits #>> '{build,partition}' = ANY(%(described)s))))))",
        {
            "project": project_id,
            "platform": platform_id,
            "gpu_type": gpu_type,
            "offered": list(cap.offered_on),
            "described": list(cap.described),
            "live": list(LIVE_ATTEMPT_STATUSES),
            "attempt": exclude_attempt,
        },
    ).fetchone()


def _reserve(
    cursor: Any,
    attempt_id: int,
    execution: Mapping[str, Any],
    platform_id: UUID,
    reservation: Reservation,
    limits: AdmissionLimits,
    gpu_type_cap: GpuTypeCap | None = None,
) -> None:
    """
    Counts held reservations under the admission lock and records this attempt's,
    or raises [`db.AdmissionLimitError`] (rolling the attempt back).

    With `gpu_type_cap`, the GPUs of live reservations on this Platform that may
    hold the reservation's `gpu_type` are counted too (see [`db.GpuTypeCap`]):
    the Project's (`gpu_type_per_project`) and everyone's
    (`gpu_type_per_platform`). These caps come from the operator's inventory and
    apply under either admission policy.

    The CPU, GPU, node, walltime and per-Project limits are the effective ones
    (F02c, [`db.limits.effective_limits`]): the smallest of the Project's own
    limit, the Platform's ceiling and the deployment's `NEST_LIMIT_*`, read with
    their rows share-locked in this transaction. Under
    `NEST_ADMISSION_POLICY=slurm` the deployment's compute quotas
    ([`config.COMPUTE_QUOTAS`]) are not checked, but the per-minute submission
    rate and every limit stored in the database are; the reservation is recorded
    all the same, with the policy and the effective limits in its `limits`.
    """
    check_request_limits(limits, reservation)
    effective = effective_limits(cursor, execution["project_id"], platform_id, limits)
    _check_effective_request(effective, reservation)
    cursor.execute(_ADMISSION_LOCK)
    # The per-owner limits (active_per_user, submissions_per_minute) count the
    # execution's owner: a User, or a service principal on its own (D10), never
    # pooled with any User. Project and Platform limits count everyone.
    owner = {
        "user": execution["owner_user_id"],
        "service": execution.get("owner_service_principal_id"),
    }
    # A User's own Runs are those with that owner_user_id (a principal's have none),
    # so the User path names no 0026 column and works on a database not yet upgraded.
    same_owner: LiteralString = (
        "r.owner_user_id = %(user)s"
        if owner["service"] is None
        else "r.owner_service_principal_id = %(service)s"
    )
    held = cursor.execute(
        f"SELECT count(*) FILTER (WHERE {same_owner}) AS user_active, "
        "count(*) FILTER (WHERE r.project_id = %(project)s) AS project_active, "
        "count(*) FILTER (WHERE r.platform_id = %(platform)s) AS platform_active, "
        "COALESCE(sum(r.cpu) FILTER (WHERE r.project_id = %(project)s), 0) AS project_cpu, "
        "COALESCE(sum(r.gpu) FILTER (WHERE r.project_id = %(project)s), 0) AS project_gpu, "
        "count(*) FILTER (WHERE r.project_id = %(project)s AND r.platform_id = %(platform)s) "
        "AS project_platform_active, "
        "COALESCE(sum(r.cpu) FILTER (WHERE r.project_id = %(project)s "
        "AND r.platform_id = %(platform)s), 0) AS project_platform_cpu, "
        "COALESCE(sum(r.gpu) FILTER (WHERE r.project_id = %(project)s "
        "AND r.platform_id = %(platform)s), 0) AS project_platform_gpu "
        "FROM execution_reservations r JOIN execution_attempts a ON a.id = r.attempt_id "
        "WHERE a.status = ANY(%(live)s) AND a.id <> %(attempt)s",
        {
            **owner,
            "project": execution["project_id"],
            "platform": platform_id,
            "live": list(LIVE_ATTEMPT_STATUSES),
            "attempt": attempt_id,
        },
    ).fetchone()
    recent = cursor.execute(
        f"SELECT count(*) AS n FROM execution_reservations r WHERE {same_owner} "
        "AND r.created_at > now() - interval '60 seconds'",
        owner,
    ).fetchone()["n"]
    checks: list[tuple[str, int, int, int, str, str, str | None]] = [
        (
            "submissions_per_minute",
            limits.submissions_per_minute,
            recent,
            1,
            "new submissions",
            "deployment",
            None,
        ),
    ]
    if limits.compute_quotas:
        checks += [
            (
                "active_per_user",
                limits.active_per_user,
                held["user_active"],
                1,
                "your active Runs",
                "deployment",
                None,
            ),
            (
                "active_per_platform",
                limits.active_per_platform,
                held["platform_active"],
                1,
                "the Platform's active Runs",
                "deployment",
                None,
            ),
        ]
    per_project = {
        "active_per_project": ("active", 1, "the Project's active Runs"),
        "cpu_per_project": ("cpu", reservation.cpu, "CPUs reserved by the Project"),
        "gpu_per_project": ("gpu", reservation.gpu, "GPUs reserved by the Project"),
    }
    for limit in effective:
        if limit.name not in per_project:
            continue
        column, requested, what = per_project[limit.name]
        if limit.scope == "platform":
            current, what = held[f"project_platform_{column}"], what + " on this Platform"
        else:
            current = held[f"project_{column}"]
        checks.append(
            (limit.name, limit.value, current, requested, what, limit.source, limit.scope)
        )
    if gpu_type_cap is not None and reservation.gpu_type is not None:
        gpu_type_limit = gpu_type_cap.limit
        typed = _gpu_type_occupancy(
            cursor,
            execution["project_id"],
            platform_id,
            reservation.gpu_type,
            gpu_type_cap,
            exclude_attempt=attempt_id,
        )
        name = reservation.gpu_type
        if typed["unbounded"]:
            # A live batch script admitted before the cap (or before 0034) may hold
            # any number of these GPUs through its own #SBATCH directives, whatever
            # it declared: nothing can be counted against the cap until it ends.
            raise AdmissionLimitError(
                "gpu_type_unbounded",
                0,
                int(typed["unbounded"]),
                reservation.gpu,
                f"Admission limit reached: {typed['unbounded']} live batch script(s) on "
                f"this Platform may hold {name!r} GPUs beyond what they declared, so "
                f"{name!r} GPUs can't be counted against the operator's limit. Nothing was "
                "submitted; retry once they finish",
                source="gpu_type_inventory",
            )
        for reason, bound, current, what, scope in (
            (
                "gpu_type_per_project",
                gpu_type_limit.max_gpus_per_project,
                typed["project_gpu"],
                f"{name!r} GPUs reserved by the Project on this Platform",
                "platform",
            ),
            (
                "gpu_type_per_platform",
                gpu_type_limit.max_gpus,
                typed["gpu"],
                f"{name!r} GPUs reserved on this Platform",
                None,
            ),
        ):
            if bound is not None:
                checks.append(
                    (reason, bound, current, reservation.gpu, what, "gpu_type_inventory", scope)
                )
    # The order refusals were always reported in: the first exceeded limit names the reason.
    checks.sort(key=lambda check: _CHECK_ORDER.index(check[0]))
    for reason, bound, current, requested, what, source, scope in checks:
        if requested and current + requested > bound:
            window = " in the last minute" if reason == "submissions_per_minute" else ""
            above = _LIMIT_SOURCE_TEXT[source].format(limit=bound)
            raise AdmissionLimitError(
                reason,
                bound,
                int(current),
                requested,
                f"Admission limit reached: {what}{window} would be {int(current) + requested}, "
                f"above {above}. Nothing was submitted; retry once a Run finishes",
                source=source,
                scope=scope,
            )
    owner_column: LiteralString = (
        "owner_user_id" if owner["service"] is None else "owner_service_principal_id"
    )
    recorded = {**limits.summary(), "effective": [limit.summary() for limit in effective]}
    if reservation.build_gpus is not None:
        recorded["build"] = {
            "partition": reservation.build_partition,
            "gpus": reservation.build_gpus,
        }
    if gpu_type_cap is not None and reservation.gpu_type is not None:
        recorded["gpu_type"] = {
            "gpu_type": reservation.gpu_type,
            "max_gpus_per_project": gpu_type_cap.limit.max_gpus_per_project,
            "max_gpus": gpu_type_cap.limit.max_gpus,
        }
    # The 0034 column only when there is a type, so an untyped reservation still
    # records on a schema before it (upgrade tests).
    typed_column: LiteralString = ", gpu_type" if reservation.gpu_type is not None else ""
    typed_placeholder: LiteralString = ", %s" if reservation.gpu_type is not None else ""
    typed_value: tuple[Any, ...] = (
        (reservation.gpu_type,) if reservation.gpu_type is not None else ()
    )
    cursor.execute(
        f"INSERT INTO execution_reservations (attempt_id, project_id, {owner_column}, "
        f"platform_id, cpu, gpu, walltime_seconds, bounded, limits{typed_column}) "
        f"VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s{typed_placeholder})",
        (
            attempt_id,
            execution["project_id"],
            owner["user"] if owner["service"] is None else owner["service"],
            platform_id,
            reservation.cpu,
            reservation.gpu,
            _storable_walltime(reservation.walltime_seconds),
            reservation.bounded,
            _jsonb(recorded),
            *typed_value,
        ),
    )


@dataclass(frozen=True)
class CallIdentity:
    """
    What the caller said it ran, recorded with an attempt for display only (0030).

    It never selects what runs (the serialized call does) and is not part of the
    request digest. Each value was validated by the Controller before admission.

    Attributes:
        python_version (`str`, *optional*): The client's Python major.minor.
        function_module (`str`, *optional*): The called function's `__module__`.
        function_name (`str`, *optional*): Its `__qualname__`. Given together with
            `function_module`.
    """

    python_version: str | None = None
    function_module: str | None = None
    function_name: str | None = None

    def __post_init__(self) -> None:
        if (self.function_module is None) != (self.function_name is None):
            raise ValueError("A function's module and name are recorded together")


ENVIRONMENT_BUILD_STATES = ("pending", "running", "succeeded", "failed")
"""States of an attempt's environment build (0032); the last two are final."""

_FAILURE_REASON_LIMIT = 2000
_LOG_TAIL_LIMIT = 4000


@dataclass(frozen=True)
class EnvironmentBuild:
    """
    An attempt's environment build step (0032), for display only.

    Attributes:
        attempt_id (`int`): The attempt.
        environment_id (`str`): The environment's 64-hex directory name.
        source (`str`): `cache_hit` (ready already, no job) or `build`.
        state (`str`): One of [`db.executions.ENVIRONMENT_BUILD_STATES`].
        slurm_job_id (`int | None`): The build job; `None` for a cache hit or
            before `sbatch` answered.
        queued_at, started_at, finished_at: When it was submitted (or the cache
            was checked), first seen running, and finished.
        failure_reason (`str | None`): Why it failed, for `failed` only.
        log_tail (`str | None`): The sanitized last lines of a failed build's log
            (0038, #234); `None` when none were read. Shown only to callers who may
            read the execution's output.
    """

    attempt_id: int
    environment_id: str
    source: str
    state: str
    slurm_job_id: int | None
    queued_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    failure_reason: str | None
    log_tail: str | None = None

    @property
    def final(self) -> bool:
        return self.state in ("succeeded", "failed")


_BUILD_COLUMNS = (
    "b.attempt_id, b.environment_id, b.source, b.state, b.slurm_job_id, b.queued_at, "
    "b.started_at, b.finished_at, b.failure_reason, b.log_tail"
)


def _environment_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("Invalid environment ID")
    return value


@dataclass(frozen=True)
class HPCPrincipal:
    """
    The HPC identity an attempt ran as on its Platform.

    Attributes:
        unix_user (`str`): Effective UNIX user name.
        unix_uid (`int`, *optional*): Effective UNIX user ID, when known.
        binding_id (`str`, *optional*): The HPC binding that mapped the Nest User
            to this identity.
        binding_version (`int`, *optional*): The binding's version at submission.
            Given together with `binding_id`.
    """

    unix_user: str
    unix_uid: int | None = None
    binding_id: str | None = None
    binding_version: int | None = None


@dataclass(frozen=True)
class ResolvedOption:
    """
    One configuration option as an attempt resolved it.

    Attributes:
        value (`Any`): The JSON-serializable value used.
        origin (`str`): `request` when the caller set it explicitly, `default` when
            a default supplied it.
        default_value (`Any`, *optional*): The default that applied, or that the
            request overrode.
        default_source (`str`, *optional*): The layer that supplied the default,
            such as `platform`, `project` or `nest`. Required with `default_value`.
    """

    value: Any
    origin: Literal["request", "default"]
    default_value: Any = None
    default_source: str | None = None

    @classmethod
    def requested(
        cls, value: Any, *, default: Any = None, default_source: str | None = None
    ) -> ResolvedOption:
        """An option set explicitly, optionally recording the default it overrode."""
        return cls(value, "request", default, default_source)

    @classmethod
    def defaulted(cls, value: Any, source: str) -> ResolvedOption:
        """An option the caller left unset, supplied by the `source` layer's default."""
        return cls(value, "default", value, source)


@dataclass(frozen=True)
class Execution:
    """
    A logical execution. Its identity fields never change.

    Attributes:
        execution_id (`str`): Stable Nest execution ID (32 lowercase hex characters).
        project_id (`UUID`): The Project it runs in.
        owner_user_id (`UUID | None`): The Nest User who owns it, or `None` when a
            service principal does.
        kind (`str`): `execution` or `batch`.
        idempotency_key (`str | None`): The caller's idempotency key.
        request_digest (`bytes`): SHA-256 of the canonical request.
        requested_options (`dict`): Options exactly as requested.
        status (`str`): One of [`db.executions.EXECUTION_STATUSES`].
        created_at, updated_at (`datetime`): Row timestamps.
        finished_at (`datetime | None`): When its latest attempt ended `succeeded`,
            `failed` or `cancelled`, or when its abandoned admission was settled
            (`error_kind`); cleared when a retry starts a new attempt. `None` while
            `pending` or `active`.
        owner_service_principal_id (`UUID | None`): The service principal that
            owns it (D10), or `None` when a User does. Exactly one owner is set.
        error_kind (`str | None`): `admission_abandoned` while it is `failed`
            because its admission never recorded an attempt (see
            [`db.ExecutionRegistry.settle_abandoned`]); `None` otherwise.
    """

    execution_id: str
    project_id: UUID
    owner_user_id: UUID | None
    kind: str
    idempotency_key: str | None
    request_digest: bytes
    requested_options: dict[str, Any]
    status: str
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    owner_service_principal_id: UUID | None = None
    error_kind: str | None = None


@dataclass(frozen=True)
class Attempt:
    """
    One submission attempt of an execution.

    Attributes:
        id (`int`): Attempt record ID.
        execution_id (`str`): The execution.
        attempt_number (`int`): 1 for the first attempt, then increasing.
        platform_id (`UUID`): The Platform (Slurm namespace) it targeted.
        endpoint (`LoginEndpoint`): Snapshot of the login-node endpoint used.
        principal (`HPCPrincipal`): The HPC identity used.
        slurm_account_id (`int | None`): The registered Slurm account on
            `platform_id`; `None` only for `native_default`.
        slurm_account (`str | None`): Its name, passed as `--account`.
        slurm_account_origin (`str`): The account selection step that chose it.
        source_digest, environment_digest, runtime_digest (`str | None`): Digests.
        status (`str`): One of [`db.executions.ATTEMPT_STATUSES`].
        slurm_job_id (`int | None`): Slurm job ID on `platform_id`.
        slurm_state (`str | None`): Last Slurm state observed.
        output_ref, usage_ref (`str | None`): Where the output and usage records are.
        error_kind, error_message (`str | None`): Failure details.
        nodes (`tuple[str, ...]`): Allocated compute nodes, sorted.
        options (`dict[str, ResolvedOption]`): Resolved options by name.
        created_at, updated_at, submitted_at, finished_at: Timestamps.
        call ([`db.executions.CallIdentity`]): The Python version and function
            name the caller sent; empty for an attempt recorded before 0030 or
            from an SDK that did not send them.
        interconnect (`dict | None`): The attempt's validated interconnect
            preflight report (migration 0056, see
            [`interconnect.parse_report`]), or `None` when none was recorded
            (an older worker or attempt, a call that did not reach the check, or
            a listing that does not load it).
    """

    id: int
    execution_id: str
    attempt_number: int
    platform_id: UUID
    endpoint: LoginEndpoint
    principal: HPCPrincipal
    slurm_account_id: int | None
    slurm_account: str | None
    slurm_account_origin: str
    source_digest: str | None
    environment_digest: str | None
    runtime_digest: str | None
    status: str
    slurm_job_id: int | None
    slurm_state: str | None
    output_ref: str | None
    usage_ref: str | None
    error_kind: str | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    submitted_at: datetime | None
    finished_at: datetime | None
    nodes: tuple[str, ...] = ()
    options: dict[str, ResolvedOption] = field(default_factory=dict)
    authority: AuthorityPin | None = None
    """The execution authority and policy versions it was admitted under; `None`
    for an attempt recorded before migration 0019, which is not reinterpreted."""
    worker_protocol: int | None = None
    sbatch_fence: str | None = None
    """`armed` (no `sbatch` issued for it), `passed` (one may have run), or `None`
    for an attempt recorded before migration 0023 (see
    [`db.ExecutionRegistry.pass_sbatch_fence`])."""
    sbatch_started_at: datetime | None = None
    worker_sbatch_at: datetime | None = None
    """When the Controller passed the fence for the worker's own `sbatch` (0041);
    `None` before it, and for an attempt recorded earlier, which is not estimated."""
    worker_log_in_attempt: bool = False
    """Whether the worker job's Slurm output is in the attempt's own directory
    (0047, see [`backends.slurm.SlurmBackend.worker_log_dir`]); `False` for one
    written to the work directory under its Slurm job ID alone."""
    build_log_in_attempt: bool = False
    """The same for the attempt's environment build job's output."""

    @property
    def worker_log_owner(self) -> tuple[str, int | None] | None:
        """
        The `in_attempt` of [`backends.slurm.SlurmBackend.read_log_window`] for the
        worker's log: the execution and its attempt number, or `None` for a legacy
        worker's shared execution directory, as it was submitted; `None` for a log
        in the work directory.
        """
        if not self.worker_log_in_attempt:
            return None
        own = self.worker_protocol is not None and self.worker_protocol >= WORKER_PROTOCOL
        return self.execution_id, self.attempt_number if own else None

    @property
    def build_log_owner(self) -> tuple[str, int] | None:
        """The same for its environment build's log, always in its own directory."""
        return (self.execution_id, self.attempt_number) if self.build_log_in_attempt else None

    cancel_requested_at: datetime | None = None
    cancel_requested_by: UUID | None = None
    cancel_signalled_at: datetime | None = None
    cancel_requested_by_service_principal_id: UUID | None = None
    call: CallIdentity = field(default_factory=lambda: CallIdentity())
    interconnect: dict[str, Any] | None = None


@dataclass(frozen=True)
class InterconnectResult:
    """
    One recorded interconnect preflight result, for a Platform's recent-results
    view (0056).

    Attributes:
        attempt_id (`int`): The execution attempt's record ID.
        execution_id (`str`): The execution.
        project_id (`UUID`): The Project the execution belongs to.
        project_name (`str`): That Project's name (kept even when deleted).
        attempt (`int`): The attempt number.
        status (`str`): `PASS`, `WARN`, `UNSUPPORTED`, `INCONCLUSIVE` or `SKIPPED`.
        reason_code (`str | None`): The closed reason code, or `None`.
        node_count (`int`): Nodes checked (`0` when `SKIPPED`).
        recorded_at (`datetime`): When the Controller collected and stored the
            report, not a timestamp taken from the worker report.
    """

    attempt_id: int
    execution_id: str
    project_id: UUID
    project_name: str
    attempt: int
    status: str
    reason_code: str | None
    node_count: int
    recorded_at: datetime


@dataclass(frozen=True)
class ListedExecution:
    """
    One row of [`db.ExecutionRegistry.list_latest`].

    Attributes:
        execution ([`db.executions.Execution`]): The execution.
        attempt ([`db.executions.Attempt`]): Its latest attempt.
        owner_member (`bool`): Whether a User owns it who is still a member of its
            Project (and not deleted).
        owner_name (`str | None`): That member's display name; `None` when there
            is none or the owner is not a member.
        rank (`int`): With a ranked search (a query that can match by job ID or
            Execution ID and by name, see [`execution_search`]), 0 for a run that
            matches the first way and 1 for one that matches by name alone; 0
            otherwise.
        matched_attempt (`int`): With a search by job ID, the largest attempt of
            the run on the listed Platform that had one of the searched job IDs; 0
            when none does or no job ID is searched.
    """

    execution: Execution
    attempt: Attempt
    owner_member: bool
    owner_name: str | None
    rank: int = 0
    matched_attempt: int = 0


@dataclass(frozen=True)
class CancelResult:
    """
    What [`db.ExecutionRegistry.request_cancel`] did.

    Attributes:
        outcome (`str`): `cancelled` (settled before any `sbatch`; no Slurm job
            exists), `requested` (recorded; a job may exist and the attempt stays
            live until Slurm reports a final state), `already_requested`, `final`
            (no live attempt; the latest is final) or `none` (no attempt yet).
        execution ([`db.executions.Execution`]): The execution, as it now is.
        attempt ([`db.executions.Attempt`] or `None`): Its live or latest attempt.
    """

    outcome: str
    execution: Execution
    attempt: Attempt | None


_CANCELLED_BEFORE_SBATCH = (
    "Cancelled before any sbatch was issued for this attempt; no Slurm job exists"
)
_INTERRUPTED_BEFORE_SBATCH = (
    "The Controller stopped before issuing any sbatch for this attempt, so no Slurm job "
    "exists; nothing was submitted. Submit again to run it"
)


def request_digest(kind: str, requested_options: Mapping[str, Any]) -> bytes:
    """Returns the SHA-256 of the canonical JSON of a request's kind and options."""
    canonical = json.dumps(
        {"kind": kind, "options": dict(requested_options)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode()).digest()


def _build_failed(cursor: Any, attempt_id: int) -> bool:
    """Whether the attempt's recorded environment build (0032) failed."""
    row = cursor.execute(
        "SELECT 1 FROM attempt_environment_builds WHERE attempt_id = %s AND state = 'failed'",
        (attempt_id,),
    ).fetchone()
    return row is not None


def _remote_call_signal(attempt: Attempt, build_failed: bool) -> None:
    """The `remote_call` signal ([`signals.SIGNALS`]) of an attempt that just became final."""
    signals.emit(
        "remote_call",
        outcome=attempt.status,
        cause=signals.remote_call_cause(attempt.status, attempt.error_kind, build_failed),
    )


def _execution(row: dict[str, Any]) -> Execution:
    return Execution(
        execution_id=row["execution_id"],
        project_id=row["project_id"],
        owner_user_id=row["owner_user_id"],
        kind=row["kind"],
        idempotency_key=row["idempotency_key"],
        request_digest=bytes(row["request_digest"]),
        requested_options=row["requested_options"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        finished_at=row["finished_at"],
        owner_service_principal_id=row.get("owner_service_principal_id"),
        error_kind=row.get("error_kind"),
    )


def _attempt(
    row: dict[str, Any], nodes: Iterable[str] = (), options: Mapping[str, ResolvedOption] = {}
) -> Attempt:
    return Attempt(
        id=row["id"],
        execution_id=row["execution_id"],
        attempt_number=row["attempt_number"],
        platform_id=row["platform_id"],
        endpoint=LoginEndpoint(
            platform_id=row["platform_id"],
            platform_slug=row["platform_slug"],
            node_id=row["login_node_id"],
            host=row["login_node_host"],
            port=row["login_node_port"],
            mode=row["transport_mode"],
            host_key_pin_ref=row["host_key_pin_ref"],
        ),
        principal=HPCPrincipal(
            unix_user=row["unix_user"],
            unix_uid=row["unix_uid"],
            binding_id=row["hpc_binding_id"],
            binding_version=row["hpc_binding_version"],
        ),
        slurm_account_id=row["slurm_account_id"],
        slurm_account=row["slurm_account"],
        slurm_account_origin=row["slurm_account_origin"],
        source_digest=row["source_digest"],
        environment_digest=row["environment_digest"],
        runtime_digest=row["runtime_digest"],
        status=row["status"],
        slurm_job_id=row["slurm_job_id"],
        slurm_state=row["slurm_state"],
        output_ref=row["output_ref"],
        usage_ref=row["usage_ref"],
        error_kind=row["error_kind"],
        error_message=row["error_message"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        submitted_at=row["submitted_at"],
        finished_at=row["finished_at"],
        nodes=tuple(sorted(nodes)),
        options=dict(options),
        authority=(
            AuthorityPin(
                row["execution_authority"],
                row["platform_authority_policy_version"],
                row["project_authority_policy_version"],
            )
            if row.get("execution_authority") is not None
            else None
        ),
        worker_protocol=row.get("worker_protocol"),
        sbatch_fence=row.get("sbatch_fence"),
        sbatch_started_at=row.get("sbatch_started_at"),
        worker_sbatch_at=row.get("worker_sbatch_at"),
        worker_log_in_attempt=bool(row.get("worker_log_in_attempt")),
        build_log_in_attempt=bool(row.get("build_log_in_attempt")),
        cancel_requested_at=row.get("cancel_requested_at"),
        cancel_requested_by=row.get("cancel_requested_by"),
        cancel_signalled_at=row.get("cancel_signalled_at"),
        cancel_requested_by_service_principal_id=row.get(
            "cancel_requested_by_service_principal_id"
        ),
        call=CallIdentity(
            row.get("python_version"), row.get("function_module"), row.get("function_name")
        ),
        interconnect=(
            interconnect.normalize_stored_report(row["interconnect_report"])
            if isinstance(row.get("interconnect_report"), dict)
            else None
        ),
    )


def _has_fence(cursor: Any) -> bool:
    """Whether the schema has migration 0023's `sbatch_fence` column."""
    row = cursor.execute(
        "SELECT 1 FROM pg_attribute WHERE attrelid = 'execution_attempts'::regclass "
        "AND attname = 'sbatch_fence' AND NOT attisdropped"
    ).fetchone()
    return row is not None


def _check_authority(
    cursor: Any,
    endpoint: LoginEndpoint,
    execution: Mapping[str, Any],
    principal: HPCPrincipal,
    authority: AuthorityPin,
) -> None:
    """
    Re-checks the attempt's execution authority against the policies in force and,
    for `user_owned`, the owner's verified binding, under the Platform's authority
    lock (shared; policy changes take it exclusively) and a share lock on the
    binding, so a concurrent policy change or revocation waits or wins outright.
    """
    cursor.execute(
        "SELECT pg_advisory_xact_lock_shared(hashtextextended('nest.hpc_authority:' || %s, 0))",
        (str(endpoint.platform_id),),
    )
    policy = effective_policy(cursor, execution["project_id"], endpoint.platform_id)
    if (policy.platform_version, policy.project_version) != (
        authority.platform_policy_version,
        authority.project_policy_version,
    ):
        raise AuthorityNotPermittedError(
            "The execution authority policy changed since the submission was resolved"
        )
    if authority.authority not in policy.authorities:
        raise AuthorityNotPermittedError(
            f"Execution authority {authority.authority} is not permitted for this Project "
            "on the Platform"
        )
    if authority.authority == "controller_owned":
        if principal.binding_id is not None:
            raise ValueError("A controller_owned attempt runs as no User binding")
        return
    if principal.binding_id is None:
        raise BindingNotVerifiedError("A user_owned attempt needs its owner's verified binding")
    binding = cursor.execute(
        "SELECT user_id, platform_id, version, unix_user, unix_uid, status "
        "FROM hpc_account_bindings WHERE id::text = %s FOR SHARE",
        (principal.binding_id,),
    ).fetchone()
    if (
        binding is None
        or binding["status"] != "verified"
        or binding["user_id"] != execution["owner_user_id"]
        or binding["platform_id"] != endpoint.platform_id
        or binding["version"] != principal.binding_version
        or binding["unix_user"] != principal.unix_user
        or (principal.unix_uid is not None and binding["unix_uid"] != principal.unix_uid)
    ):
        raise BindingNotVerifiedError(
            "The HPC account binding is no longer the owner's verified binding on the Platform"
        )


def _check_endpoint(cursor: Any, endpoint: LoginEndpoint, project_id: UUID) -> None:
    """Re-checks a selected endpoint against the catalog, share-locking what it read."""
    platform = cursor.execute(
        "SELECT p.slug FROM hpc_platforms p "
        "JOIN hpc_platform_project_grants g ON g.platform_id = p.id AND g.project_id = %s "
        "WHERE p.id = %s AND p.status = 'active' FOR SHARE",
        (project_id, endpoint.platform_id),
    ).fetchone()
    if platform is None:
        raise PlatformUnavailableError("The Platform is not available to this Project")
    node = cursor.execute(
        "SELECT host, port, transport_modes, host_key_pin_ref FROM hpc_login_nodes "
        "WHERE id = %s AND platform_id = %s AND status = 'active' FOR SHARE",
        (endpoint.node_id, endpoint.platform_id),
    ).fetchone()
    expected_port = node and (
        node["port"] if node["port"] is not None or endpoint.mode == "A" else DEFAULT_SSH_PORT
    )
    if (
        node is None
        or endpoint.mode not in node["transport_modes"]
        or node["host"] != endpoint.host
        or expected_port != endpoint.port
        or node["host_key_pin_ref"] != endpoint.host_key_pin_ref
        or platform["slug"] != endpoint.platform_slug
    ):
        raise EndpointNotApprovedError(
            "The login node is not an approved endpoint of the Platform for this transport mode"
        )


def _check_account(
    cursor: Any,
    endpoint: LoginEndpoint,
    project_id: UUID,
    account: str | None,
    slurm_account_id: int | None,
    origin: str,
) -> None:
    """Re-checks the account choice against the Project's links, share-locking them."""
    if origin == "native_default":
        if account is not None or slurm_account_id is not None:
            raise ValueError("The native Slurm default names no account")
        allowed = cursor.execute(
            "SELECT allow_native_default FROM project_platform_account_policies "
            "WHERE project_id = %s AND platform_id = %s FOR SHARE",
            (project_id, endpoint.platform_id),
        ).fetchone()
        if endpoint.mode != "B" or allowed is None or not allowed["allow_native_default"]:
            raise AccountNotPermittedError(
                "The native Slurm default is not permitted for this Project and mode"
            )
        return
    if slurm_account_id is None or account is None:
        raise ValueError("Every account origin but native_default names a registered account")
    link = cursor.execute(
        "SELECT a.account_name, a.kind, l.modes FROM project_platform_accounts l "
        "JOIN slurm_accounts a ON a.id = l.slurm_account_id AND a.platform_id = l.platform_id "
        "WHERE l.project_id = %s AND l.platform_id = %s AND l.slurm_account_id = %s "
        "AND a.status = 'active' FOR SHARE",
        (project_id, endpoint.platform_id, slurm_account_id),
    ).fetchone()
    if (
        link is None
        or link["account_name"] != account
        or endpoint.mode not in link["modes"]
        or (endpoint.mode == "B" and link["kind"] == "chargeback")
    ):
        raise AccountNotPermittedError(
            "The Slurm account is not linked to this Project for this mode on the Platform"
        )


def _check_partition(
    cursor: Any,
    endpoint: LoginEndpoint,
    project_id: UUID,
    slurm_account_id: int | None,
    partition: str,
) -> None:
    """Re-checks a selected partition's entitlement for the account, share-locking it."""
    row = (
        cursor.execute(
            "SELECT 1 FROM project_platform_account_partitions WHERE project_id = %s "
            "AND platform_id = %s AND slurm_account_id = %s AND partition = %s FOR SHARE",
            (project_id, endpoint.platform_id, slurm_account_id, partition),
        ).fetchone()
        if slurm_account_id is not None
        else None
    )
    if row is None:
        raise PartitionNotPermittedError(
            f"The Project's Slurm account is not entitled to partition {partition!r} on the "
            "Platform"
        )


def _entitlement_pairs(
    value: tuple[str, str] | tuple[tuple[str, str], ...] | None,
) -> tuple[tuple[str, str], ...]:
    """One `(partition, gpu_type)` pair, or several, as a tuple of pairs."""
    if value is None:
        return ()
    pairs: list[tuple[str, str]] = []
    if len(value) == 2 and all(isinstance(item, str) for item in value):
        partition, gpu_type = value
        pairs.append((str(partition), str(gpu_type)))
    else:
        for item in value:
            partition, gpu_type = item
            pairs.append((str(partition), str(gpu_type)))
    return tuple(pairs)


def _check_gpu_type(
    cursor: Any,
    endpoint: LoginEndpoint,
    project_id: UUID,
    slurm_account_id: int | None,
    entitlement: tuple[str, str],
) -> None:
    """Re-checks an explicit GPU type's entitlement for the account, share-locking it."""
    partition, gpu_type = entitlement
    row = (
        cursor.execute(
            "SELECT 1 FROM project_platform_account_gpu_types WHERE project_id = %s "
            "AND platform_id = %s AND slurm_account_id = %s AND partition = %s "
            "AND gpu_type = %s FOR SHARE",
            (project_id, endpoint.platform_id, slurm_account_id, partition, gpu_type),
        ).fetchone()
        if slurm_account_id is not None
        else None
    )
    if row is None:
        raise GpuTypeNotPermittedError(
            f"The Project's Slurm account is not entitled to GPU type {gpu_type!r} on "
            f"partition {partition!r} on the Platform"
        )


def _check_slurm_grant(
    cursor: Any,
    endpoint: LoginEndpoint,
    project_id: UUID,
    slurm_account_id: int | None,
    grant: tuple[str, str],
) -> None:
    """Re-checks one Slurm grant of the account, share-locking it."""
    option, value = grant
    row = (
        cursor.execute(
            "SELECT 1 FROM project_platform_account_slurm_grants WHERE project_id = %s "
            "AND platform_id = %s AND slurm_account_id = %s AND option = %s AND value = %s "
            "FOR SHARE",
            (project_id, endpoint.platform_id, slurm_account_id, option, value),
        ).fetchone()
        if slurm_account_id is not None
        else None
    )
    if row is None:
        raise SlurmGrantNotPermittedError(
            f"The Project's Slurm account no longer holds the Slurm grant {option}={value!r} "
            "on the Platform"
        )


def record_slurm_observation(
    database: Database,
    attempt_id: int,
    source: str,
    *,
    partition: str | None = None,
    qos: str | None = None,
    account: str | None = None,
    node_list: str | None = None,
) -> bool:
    """
    Records what Slurm reported about an attempt's allocation, replacing the
    previous observation, except that a `squeue` observation never replaces one
    from `sacct` (Slurm's final record). Values not in a Slurm name's form are
    dropped, never stored. Does nothing when Slurm reported nothing, or on a
    database from before migration 0035.

    Returns:
        `bool`: Whether a row was written.
    """
    if source not in ("squeue", "sacct"):
        raise ValueError(f"Unknown Slurm observation source {source!r}")
    values = (
        _observed(partition),
        _observed(qos),
        _observed(account),
        _observed(node_list, None),
    )
    if not any(values):
        return False
    with transaction(database, None, "record a Slurm observation") as cursor:
        present = cursor.execute(
            "SELECT to_regclass('execution_attempt_slurm_observations') IS NOT NULL AS present"
        ).fetchone()
        if not (present and present["present"]):
            return False
        row = cursor.execute(
            "INSERT INTO execution_attempt_slurm_observations (attempt_id, source, "
            "partition, qos, account, node_list) VALUES (%s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (attempt_id) DO UPDATE SET source = EXCLUDED.source, "
            "observed_at = now(), partition = EXCLUDED.partition, qos = EXCLUDED.qos, "
            "account = EXCLUDED.account, node_list = EXCLUDED.node_list "
            "WHERE execution_attempt_slurm_observations.source = 'squeue' "
            "OR EXCLUDED.source = 'sacct' RETURNING attempt_id",
            (attempt_id, source, *values),
        ).fetchone()
    return row is not None


def _jsonb(value: Any) -> Jsonb:
    # Reject values PostgreSQL would store differently from what was given.
    json.dumps(value, allow_nan=False)
    return Jsonb(value)


class ExecutionRegistry:
    """
    Stores logical executions and their attempts.

    Every method runs in one transaction. Methods that change an execution first
    lock its row, so concurrent attempts, retries and duplicate registrations for
    one execution apply one after another. The database enforces the same rules
    on its own (one live attempt per execution, allowed status transitions,
    immutable identity and history), whoever writes.

    Args:
        database ([`db.Database`]): Open database.
    """

    def __init__(self, database: Database):
        self.database = database

    # Registration -------------------------------------------------------------

    def register(
        self,
        project_id: UUID | str,
        owner_user_id: UUID | str | None,
        kind: str,
        requested_options: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        execution_id: str | None = None,
        owner_service_principal_id: UUID | str | None = None,
    ) -> tuple[Execution, bool]:
        """
        Registers a logical execution, or returns the one already registered.

        With an `idempotency_key`, a repeated call for the same Project, owner and
        key returns the existing execution, provided the request is identical.

        Args:
            project_id (`UUID`): The Project. Never changes afterwards.
            owner_user_id (`UUID`): The owning Nest User. Never changes afterwards.
            kind (`str`): `execution` or `batch`.
            requested_options (`Mapping[str, Any]`): Options as the caller sent them.
            idempotency_key (`str`, *optional*): Printable ASCII, 1 to 200 characters.
            execution_id (`str`, *optional*): A pre-generated execution ID; one is
                generated when omitted.
            owner_service_principal_id (`UUID`, *optional*): The owning service
                principal (D10), instead of a User: pass `owner_user_id=None`.
                Idempotency keys are scoped to whichever owns the execution.

        Returns:
            `tuple[Execution, bool]`: The execution, and whether this call created it.

        Raises:
            [`db.executions.IdempotencyConflictError`]: If the key was used for a
                different request.
            [`db.DatabaseError`]: If the database refuses the row.
        """
        project = as_uuid(project_id, "project_id")
        if (owner_user_id is None) == (owner_service_principal_id is None):
            raise ValueError("An execution is owned by a User or a service principal")
        user = as_uuid(owner_user_id, "owner_user_id") if owner_user_id is not None else None
        service = (
            as_uuid(owner_service_principal_id, "owner_service_principal_id")
            if owner_service_principal_id is not None
            else None
        )
        if kind not in ("execution", "batch"):
            raise ValueError(f"Unknown execution kind {kind!r}")
        digest = request_digest(kind, requested_options)
        new_id = execution_id or new_execution_id()
        # A User's execution names only owner_user_id, so registering one needs no
        # 0026 column (a database not yet upgraded still works).
        owner_column: LiteralString = (
            "owner_user_id" if service is None else "owner_service_principal_id"
        )
        conflict: LiteralString = (
            "(project_id, owner_user_id, idempotency_key) WHERE idempotency_key IS NOT NULL"
            if service is None
            else "(project_id, owner_service_principal_id, idempotency_key) "
            "WHERE owner_service_principal_id IS NOT NULL AND idempotency_key IS NOT NULL"
        )
        with transaction(self.database, None, "register an execution") as cursor:
            row = cursor.execute(
                f"""
                INSERT INTO executions (execution_id, project_id, {owner_column}, kind,
                    idempotency_key, request_digest, requested_options)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT {conflict} DO NOTHING
                RETURNING {_EXECUTION_COLUMNS}
                """,
                (
                    new_id,
                    project,
                    user if service is None else service,
                    kind,
                    idempotency_key,
                    digest,
                    _jsonb(dict(requested_options)),
                ),
            ).fetchone()
            if row is not None:
                created = _execution(row)
                logger.info(
                    "Execution registered execution_id=%s project_id=%s kind=%s",
                    created.execution_id,
                    project,
                    kind,
                )
                return created, True
            existing = cursor.execute(
                f"SELECT {_EXECUTION_COLUMNS} FROM executions "
                f"WHERE project_id = %s AND {owner_column} = %s AND idempotency_key = %s",
                (project, user if service is None else service, idempotency_key),
            ).fetchone()
        assert existing is not None
        found = _execution(existing)
        if found.request_digest != digest:
            raise IdempotencyConflictError(
                "The idempotency key was already used for a different request"
            )
        return found, False

    # Attempts -----------------------------------------------------------------

    def begin_attempt(
        self,
        execution_id: str,
        *,
        endpoint: LoginEndpoint,
        principal: HPCPrincipal,
        account: str | None,
        slurm_account_id: int | None,
        slurm_account_origin: str,
        options: Mapping[str, ResolvedOption],
        source_digest: str | None = None,
        environment_digest: str | None = None,
        runtime_digest: str | None = None,
        call: CallIdentity | None = None,
        provider: str | None = None,
        provider_revocations: str | None = None,
        submitter: Submitter | None = None,
        reservation: Reservation | None = None,
        limits: AdmissionLimits | None = None,
        authority: AuthorityPin | None = None,
        partition_entitlement: str | tuple[str, ...] | None = None,
        gpu_type_entitlement: tuple[str, str] | tuple[tuple[str, str], ...] | None = None,
        slurm_grants: tuple[tuple[str, str], ...] = (),
        gpu_type_cap: GpuTypeCap | None = None,
    ) -> Attempt:
        """
        Durably records a new `submitting` attempt before anything is submitted.

        The attempt, its resolved options and the execution's `active` status are
        committed together before this returns, so the caller may then run the
        irreversible submission. In the same transaction, the endpoint's Platform
        must be active and granted to the execution's Project, and its login node
        must still be approved for the transport mode with the same host, port and
        host-key pin reference. Those rows are share-locked until commit, so a
        concurrent revocation or disablement either waits or wins outright.

        Args:
            execution_id (`str`): The registered execution.
            endpoint ([`db.LoginEndpoint`]): The login node the server selected,
                such as from [`authz.PlatformCatalog.select_login_node`].
            principal (`HPCPrincipal`): The HPC identity it will run as.
            account, slurm_account_id, slurm_account_origin: The charged account, as
                [`authz.AccountResolution.job_fields`] gives them (pass
                `**resolution.job_fields()`). The account must still be active and
                linked to the Project on the endpoint's Platform for its mode;
                `native_default` needs Mode B and the Project's permission.
            options (`Mapping[str, ResolvedOption]`): Every resolved option.
            source_digest, environment_digest, runtime_digest (`str`, *optional*):
                `sha256:<hex>` digests of what is submitted.
            call ([`db.executions.CallIdentity`], *optional*): The Python version
                and function name the caller sent, recorded for display (0030).
            provider (`str`, *optional*): With durable Provider approvals, the
                Provider whose approval of the Project is checked again here, and
                share-locked like the Platform grant, so a revocation that commits
                first refuses the attempt and one that comes later waits for it.
            provider_revocations (`str`, *optional*): With environment-mode
                approvals, the Provider whose recorded revocation of the Project is
                checked again here. The approval itself comes from the environment
                list; only a recorded revocation refuses, and a missing database
                record never grants anything.

        Both checks first take the Provider's approval lock in shared mode (every
        approval, revocation and import takes it exclusively), so a revocation in
        flight is waited for and one that starts later waits for this attempt.

        Args:
            submitter ([`db.Submitter`], *optional*): Who submits. Their
                session (unless only rotated) must still be valid, the User active,
                and their membership still one that may `run.submit` in the
                execution's Project, share-locked like the grant. They must own the
                execution.
            reservation ([`db.Reservation`], *optional*): What the attempt
                reserves while live. Needs `limits`.
            limits ([`config.AdmissionLimits`], *optional*): Checked under the
                exclusive `nest.admission` advisory lock against every reservation
                held by a live attempt, on every replica; the reservation is
                recorded with the attempt.

        Raises:
            [`db.executions.ExecutionNotFoundError`]: If the execution does not exist.
            [`db.executions.ExecutionClosedError`]: If it succeeded or was cancelled.
            [`db.executions.AttemptInFlightError`]: If an attempt is still in flight
                or has an unknown outcome.
            [`db.executions.PlatformUnavailableError`]: If the Platform is unknown,
                disabled or not granted to the execution's Project.
            [`db.executions.AccountNotPermittedError`]: If the account may not be
                charged by the Project in the endpoint's mode.
            [`db.executions.ProviderNotApprovedError`]: If `provider` no longer
                approves the Project, or `provider_revocations` has a revocation
                recorded for it.
            [`db.SubmitterNotAuthorizedError`]: If `submitter` may no
                longer submit.
            [`db.AdmissionLimitError`]: If `limits` would be exceeded.
            [`db.EndpointNotApprovedError`]: If the login node no longer matches an
                approved endpoint of the Platform.
            [`db.executions.AuthorityNotPermittedError`]: If `authority` is not
                permitted by the policies in force, or names other versions.
            [`db.executions.BindingNotVerifiedError`]: If a `user_owned` attempt's
                binding is not its owner's current, verified binding.
            [`db.DatabaseError`]: If the database refuses a row.

        Args:
            authority ([`db.AuthorityPin`]): The execution authority and the policy
                versions it was resolved under (D01). Required by every database at
                migration 0019 or later, which refuses an attempt without one; it
                is re-checked here against the policies in force, and a
                `user_owned` attempt against its owner's verified binding
                (`principal.binding_id` and `binding_version`). A
                `controller_owned` attempt names no binding.
            partition_entitlement (`str`, *optional*): A partition the call
                selected that is not the Platform's default. The charged account
                must still be entitled to it on the endpoint's Platform (0028), and
                that row is share-locked like the account link, so a concurrent
                `forbid-partition` either waits or refuses this attempt
                ([`db.executions.PartitionNotPermittedError`]). A tuple names every
                non-default partition of an automatic placement's native
                `--partition` list; each is checked.
            gpu_type_entitlement (`tuple[str, str]`, *optional*): The `(partition,
                gpu_type)` an explicit GPU type was admitted under. The charged
                account must still be entitled to it (0033), share-locked the same
                way ([`db.executions.GpuTypeNotPermittedError`]). A tuple of pairs
                names one per submitted partition of an automatic placement.
            slurm_grants (`tuple[tuple[str, str], ...]`, *optional*): The `(option,
                value)` Slurm grants the call's resolved options need (0035). The
                charged account must still hold each, share-locked the same way
                ([`db.executions.SlurmGrantNotPermittedError`]).
            gpu_type_cap ([`db.GpuTypeCap`], *optional*): The operator's cap on
                the reservation's `gpu_type`, counted under the admission lock with
                the other limits ([`db.AdmissionLimitError`] `gpu_type_per_project`
                or `gpu_type_per_platform`). Needs `reservation`.
        """
        if (principal.binding_id is None) != (principal.binding_version is None):
            raise ValueError("binding_id and binding_version must be given together")
        if (reservation is None) != (limits is None):
            raise ValueError("reservation and limits must be given together")
        if limits is not None and reservation is not None:
            # Refused before any database work: these need no count.
            check_request_limits(limits, reservation)
        with transaction(self.database, None, "record an execution attempt") as cursor:
            execution = cursor.execute(
                "SELECT status, project_id, owner_user_id, "
                "(to_jsonb(executions) ->> 'owner_service_principal_id')::uuid "
                "AS owner_service_principal_id "
                "FROM executions WHERE execution_id = %s FOR UPDATE",
                (execution_id,),
            ).fetchone()
            if execution is None:
                raise ExecutionNotFoundError("The execution does not exist")
            if submitter is not None and not submitter.owns(execution):
                raise SubmitterNotAuthorizedError("Only the execution's owner may submit it")
            if execution["owner_service_principal_id"] is not None and submitter is None:
                # A principal's attempt is always re-checked (the schema checks too).
                raise SubmitterNotAuthorizedError(
                    "A service principal's attempt needs its submitter"
                )
            if submitter is not None:
                # Before any other lock, in the order session revocation uses.
                _check_submitter(cursor, submitter, execution["project_id"], endpoint.platform_id)
            if execution["status"] in ("succeeded", "cancelled"):
                raise ExecutionClosedError(f"The execution already {execution['status']}")
            live = cursor.execute(
                "SELECT attempt_number, status FROM execution_attempts "
                "WHERE execution_id = %s AND status = ANY(%s)",
                (execution_id, list(LIVE_ATTEMPT_STATUSES)),
            ).fetchone()
            if live is not None:
                raise AttemptInFlightError(
                    f"Attempt {live['attempt_number']} is still {live['status']}"
                )
            for key in {provider, provider_revocations} - {None}:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock_shared("
                    "hashtextextended('nest.provider_approvals:' || %s, 0))",
                    (key,),
                )
            if provider_revocations is not None and (
                cursor.execute(
                    "SELECT 1 FROM provider_project_approvals WHERE provider = %s "
                    "AND project_id = %s AND status = 'revoked'",
                    (provider_revocations, execution["project_id"]),
                ).fetchone()
                is not None
            ):
                raise ProviderNotApprovedError(
                    f"Provider {provider_revocations!r} no longer accepts Runs from this Project"
                )
            if provider is not None and (
                cursor.execute(
                    "SELECT 1 FROM provider_project_approvals a "
                    "JOIN projects p ON p.id = a.project_id AND p.deleted_at IS NULL "
                    "WHERE a.provider = %s AND a.project_id = %s AND a.status = 'approved' "
                    "FOR SHARE OF a",
                    (provider, execution["project_id"]),
                ).fetchone()
                is None
            ):
                raise ProviderNotApprovedError(
                    f"Provider {provider!r} no longer accepts Runs from this Project"
                )
            _check_endpoint(cursor, endpoint, execution["project_id"])
            _check_account(
                cursor,
                endpoint,
                execution["project_id"],
                account,
                slurm_account_id,
                slurm_account_origin,
            )
            partitions = (
                (partition_entitlement,)
                if isinstance(partition_entitlement, str)
                else partition_entitlement or ()
            )
            for partition in partitions:
                _check_partition(
                    cursor,
                    endpoint,
                    execution["project_id"],
                    slurm_account_id,
                    partition,
                )
            for pair in _entitlement_pairs(gpu_type_entitlement):
                _check_gpu_type(
                    cursor,
                    endpoint,
                    execution["project_id"],
                    slurm_account_id,
                    pair,
                )
            for grant in slurm_grants:
                _check_slurm_grant(
                    cursor, endpoint, execution["project_id"], slurm_account_id, grant
                )
            if authority is not None:
                _check_authority(cursor, endpoint, execution, principal, authority)
            # The authority columns exist from 0019 on; without a pin the insert
            # names none, and a database at 0019 or later refuses it.
            pinned = (
                ()
                if authority is None
                else (
                    authority.authority,
                    authority.platform_policy_version,
                    authority.project_policy_version,
                )
            )
            authority_columns: LiteralString = (
                ""
                if authority is None
                else ", execution_authority, platform_authority_policy_version, "
                "project_authority_policy_version"
            )
            authority_values: LiteralString = "" if authority is None else ", %s, %s, %s"
            # Only when something was sent, so a call without it inserts as before 0030.
            called = (
                ()
                if call is None or call == CallIdentity()
                else (call.python_version, call.function_module, call.function_name)
            )
            call_columns: LiteralString = (
                ", python_version, function_module, function_name" if called else ""
            )
            call_values: LiteralString = ", %s, %s, %s" if called else ""
            # The fence exists from 0023 on (the Controller always runs on the
            # current schema); an older database records the attempt unfenced.
            fenced = _has_fence(cursor)
            fence_column: LiteralString = ", sbatch_fence" if fenced else ""
            fence_value: LiteralString = ", 'armed'" if fenced else ""
            row = cursor.execute(
                """
                INSERT INTO execution_attempts (execution_id, attempt_number, platform_id,
                    login_node_id, login_node_host, login_node_port, transport_mode,
                    host_key_pin_ref, hpc_binding_id, hpc_binding_version, unix_user, unix_uid,
                    slurm_account_id, slurm_account, slurm_account_origin, source_digest,
                    environment_digest, runtime_digest"""
                + fence_column
                + authority_columns
                + call_columns
                + """)
                SELECT %s, COALESCE(max(attempt_number), 0) + 1, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s"""
                + fence_value
                + authority_values
                + call_values
                + """
                FROM execution_attempts WHERE execution_id = %s
                RETURNING id
                """,
                (
                    execution_id,
                    endpoint.platform_id,
                    endpoint.node_id,
                    endpoint.host,
                    endpoint.port,
                    endpoint.mode,
                    endpoint.host_key_pin_ref,
                    principal.binding_id,
                    principal.binding_version,
                    principal.unix_user,
                    principal.unix_uid,
                    slurm_account_id,
                    account,
                    slurm_account_origin,
                    source_digest,
                    environment_digest,
                    runtime_digest,
                    *pinned,
                    *called,
                    execution_id,
                ),
            ).fetchone()
            assert row is not None
            if options:
                cursor.executemany(
                    "INSERT INTO execution_attempt_options "
                    "(attempt_id, name, value, origin, default_value, default_source) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    [
                        (
                            row["id"],
                            name,
                            _jsonb(option.value),
                            option.origin,
                            None if option.default_source is None else _jsonb(option.default_value),
                            option.default_source,
                        )
                        for name, option in options.items()
                    ],
                )
            if reservation is not None and limits is not None:
                _reserve(
                    cursor,
                    row["id"],
                    execution,
                    endpoint.platform_id,
                    reservation,
                    limits,
                    gpu_type_cap,
                )
            cursor.execute(
                "UPDATE executions SET status = 'active', updated_at = now(), finished_at = NULL "
                "WHERE execution_id = %s",
                (execution_id,),
            )
            attempt = self._load(cursor, row["id"])
        logger.info(
            "Execution attempt recorded execution_id=%s attempt=%s platform=%s node_id=%s",
            execution_id,
            attempt.attempt_number,
            endpoint.platform_slug,
            endpoint.node_id,
        )
        return attempt

    def record_submission(
        self, attempt_id: int, slurm_job_id: int, *, slurm_state: str | None = None
    ) -> Attempt:
        """Stores the Slurm job ID `sbatch` returned and marks the attempt `submitted`."""
        return self._transition(
            attempt_id,
            "submitted",
            "slurm_job_id = %s, slurm_state = COALESCE(%s, slurm_state), "
            "submitted_at = COALESCE(submitted_at, now())",
            (slurm_job_id, slurm_state),
            slurm_job_id=slurm_job_id,
        )

    def record_worker_protocol(self, attempt_id: int, protocol: int) -> None:
        """
        Pins the worker protocol the attempt's job will run with, before `sbatch`.

        Raises:
            [`db.executions.InvalidTransitionError`]: If the attempt is no longer
                `submitting`, or its protocol is already recorded.
        """
        with transaction(self.database, None, "record an attempt's worker protocol") as cursor:
            row = cursor.execute(
                "UPDATE execution_attempts SET worker_protocol = %s, updated_at = now() "
                "WHERE id = %s AND status = 'submitting' AND worker_protocol IS NULL "
                "RETURNING id",
                (protocol, attempt_id),
            ).fetchone()
        if row is None:
            raise InvalidTransitionError(
                "The worker protocol is recorded once, while the attempt is submitting"
            )

    def record_runtime_digest(self, attempt_id: int, runtime_digest: str) -> bool:
        """
        Records the `sha256:<hex>` digest of the runtime image the attempt's job
        will run in, once, while the attempt is still `submitting` (0030).

        Returns:
            `bool`: Whether it was recorded; `False` when the attempt is no longer
                `submitting` or already has a digest.

        Raises:
            `ValueError`: If `runtime_digest` is not `sha256:` and 64 hex digits.
        """
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", runtime_digest):
            raise ValueError("Invalid runtime digest")
        with transaction(self.database, None, "record an attempt's runtime digest") as cursor:
            row = cursor.execute(
                "UPDATE execution_attempts SET runtime_digest = %s, updated_at = now() "
                "WHERE id = %s AND status = 'submitting' AND runtime_digest IS NULL "
                "RETURNING id",
                (runtime_digest, attempt_id),
            ).fetchone()
        return row is not None

    def record_interconnect(
        self, attempt_id: int, raw: bytes | bytearray | str | Mapping[str, Any]
    ) -> bool:
        """
        Re-validates an untrusted worker `interconnect.json` report
        ([`interconnect.parse_report`]) and stores its bounded, normalized form on
        the attempt, once (migration 0056). A repeated or late write changes
        nothing.

        Returns:
            `bool`: Whether it was recorded; `False` when the attempt does not
                exist or already has a report.

        Raises:
            [`interconnect.InvalidInterconnectReport`]: If the report is
                malformed, inconsistent or too large.
        """
        report = interconnect.parse_report(raw)
        # Collection time is the Controller's clock: the worker report and its
        # timestamps are untrusted and cannot place a result in the admin list.
        recorded_at = datetime.now(UTC).replace(microsecond=0)
        report["recorded_at"] = recorded_at.isoformat(timespec="seconds")
        with transaction(self.database, None, "record an attempt's interconnect report") as cursor:
            row = cursor.execute(
                "UPDATE execution_attempts SET interconnect_report = %s, "
                "interconnect_status = %s, interconnect_reason = %s, "
                "interconnect_node_count = %s, interconnect_recorded_at = %s, "
                "updated_at = now() "
                "WHERE id = %s AND interconnect_report IS NULL RETURNING id",
                (
                    _jsonb(report),
                    report["status"],
                    report.get("reason"),
                    report["node_count"],
                    recorded_at,
                    attempt_id,
                ),
            ).fetchone()
        return row is not None

    # Environment builds (0032) ---------------------------------------------------
    #
    # Display-only records of an attempt's environment build. Each write is
    # conditional, so a repeated or late one changes nothing and returns `False`.

    def record_build_cache_hit(self, attempt_id: int, environment_id: str) -> bool:
        """Records that the attempt's environment was ready already: no build job."""
        environment = _environment_id(environment_id)
        with transaction(self.database, None, "record an environment cache hit") as cursor:
            row = cursor.execute(
                "INSERT INTO attempt_environment_builds "
                "(attempt_id, environment_id, source, state, finished_at) "
                "VALUES (%s, %s, 'cache_hit', 'succeeded', now()) "
                "ON CONFLICT (attempt_id) DO NOTHING RETURNING attempt_id",
                (attempt_id, environment),
            ).fetchone()
        return row is not None

    def record_build_submitting(self, attempt_id: int, environment_id: str) -> bool:
        """Records that a build job's `sbatch` is about to run (`pending`, no job ID)."""
        environment = _environment_id(environment_id)
        with transaction(self.database, None, "record an environment build") as cursor:
            row = cursor.execute(
                "INSERT INTO attempt_environment_builds "
                "(attempt_id, environment_id, source, state) "
                "VALUES (%s, %s, 'build', 'pending') "
                "ON CONFLICT (attempt_id) DO NOTHING RETURNING attempt_id",
                (attempt_id, environment),
            ).fetchone()
        return row is not None

    def record_build_submitted(self, attempt_id: int, slurm_job_id: int) -> bool:
        """Records the build job's Slurm job ID, once."""
        if type(slurm_job_id) is not int or slurm_job_id < 1:
            raise ValueError("slurm_job_id must be a positive integer")
        with transaction(self.database, None, "record an environment build job") as cursor:
            row = cursor.execute(
                "UPDATE attempt_environment_builds SET slurm_job_id = %s, updated_at = now() "
                "WHERE attempt_id = %s AND source = 'build' AND slurm_job_id IS NULL "
                "AND state IN ('pending', 'running') RETURNING attempt_id",
                (slurm_job_id, attempt_id),
            ).fetchone()
        return row is not None

    def record_build_running(self, attempt_id: int) -> bool:
        """Records that the build job was first seen running."""
        with transaction(self.database, None, "record an environment build start") as cursor:
            row = cursor.execute(
                "UPDATE attempt_environment_builds SET state = 'running', started_at = now(), "
                "updated_at = now() WHERE attempt_id = %s AND state = 'pending' "
                "RETURNING attempt_id",
                (attempt_id,),
            ).fetchone()
        return row is not None

    def record_build_finished(
        self,
        attempt_id: int,
        *,
        succeeded: bool,
        reason: str | None = None,
        log_tail: str | None = None,
    ) -> bool:
        """
        Records the build's final state: `succeeded`, or `failed` with `reason`
        (truncated to 2,000 characters) and, when it was read, the sanitized end
        of its log, `log_tail` (its last 4,000 characters; 0038). A final build
        never changes again.
        """
        if succeeded:
            reason = log_tail = None
        else:
            reason = (reason or "").strip()[:_FAILURE_REASON_LIMIT] or "The build failed"
            log_tail = (log_tail or "").strip()[-_LOG_TAIL_LIMIT:] or None
        with transaction(self.database, None, "record an environment build outcome") as cursor:
            row = cursor.execute(
                "UPDATE attempt_environment_builds SET state = %s, failure_reason = %s, "
                "log_tail = %s, finished_at = now(), updated_at = now() "
                "WHERE attempt_id = %s AND source = 'build' AND state IN ('pending', 'running') "
                "RETURNING attempt_id",
                ("succeeded" if succeeded else "failed", reason, log_tail, attempt_id),
            ).fetchone()
        return row is not None

    def environment_build(self, attempt_id: int) -> EnvironmentBuild | None:
        """
        One attempt's environment build, or `None`. Controller-internal: the caller
        has already authorized the attempt's execution.
        """
        with transaction(self.database, None, "read an environment build") as cursor:
            row = cursor.execute(
                f"SELECT {_BUILD_COLUMNS} FROM attempt_environment_builds b "
                "WHERE b.attempt_id = %s",
                (attempt_id,),
            ).fetchone()
        return EnvironmentBuild(**row) if row else None

    def record_slurm_observation(
        self,
        attempt_id: int,
        source: str,
        *,
        partition: str | None = None,
        qos: str | None = None,
        account: str | None = None,
        node_list: str | None = None,
    ) -> bool:
        """See [`db.executions.record_slurm_observation`]."""
        return record_slurm_observation(
            self.database,
            attempt_id,
            source,
            partition=partition,
            qos=qos,
            account=account,
            node_list=node_list,
        )

    def slurm_observation(self, attempt_id: int) -> SlurmObservation | None:
        """
        One attempt's last Slurm observation, or `None` (also on a database from
        before migration 0035). Controller-internal: the caller has already
        authorized the attempt's execution.
        """
        with transaction(self.database, None, "read a Slurm observation") as cursor:
            present = cursor.execute(
                "SELECT to_regclass('execution_attempt_slurm_observations') IS NOT NULL AS present"
            ).fetchone()
            if not (present and present["present"]):
                return None
            row = cursor.execute(
                "SELECT attempt_id, source, observed_at, partition, qos, account, node_list "
                "FROM execution_attempt_slurm_observations WHERE attempt_id = %s",
                (attempt_id,),
            ).fetchone()
        return SlurmObservation(**row) if row else None

    def environment_builds(
        self, execution_id: str, *, project_id: UUID | str
    ) -> dict[int, EnvironmentBuild]:
        """The execution's environment builds by attempt ID; `{}` outside `project_id`."""
        project = as_uuid(project_id, "project_id")
        with transaction(self.database, None, "read environment builds") as cursor:
            rows = cursor.execute(
                f"SELECT {_BUILD_COLUMNS} FROM attempt_environment_builds b "
                "JOIN execution_attempts a ON a.id = b.attempt_id "
                "JOIN executions e ON e.execution_id = a.execution_id "
                "WHERE a.execution_id = %s AND e.project_id = %s",
                (execution_id, project),
            ).fetchall()
        return {row["attempt_id"]: EnvironmentBuild(**row) for row in rows}

    def pass_sbatch_fence(
        self, attempt_id: int, *, worker: bool = False, log_in_attempt: bool = False
    ) -> bool:
        """
        Durably records, immediately before an `sbatch` (an environment build's or
        the worker's), that one may now run for the attempt.

        The update is conditional and takes the attempt's row lock: it passes only
        while the attempt is still `submitting` and nobody has asked to cancel it.
        Cancellation ([`db.ExecutionRegistry.request_cancel`]) and restart recovery
        ([`db.ExecutionRegistry.mark_interrupted`]) change the same row under the
        same lock, so either the fence passes first and the attempt is from then on
        treated as possibly submitted, or they win and no `sbatch` may follow.
        Passing it again (the worker after its environment build) is allowed.
        With `worker`, the time is also kept as `worker_sbatch_at` (once).

        `log_in_attempt` says the `sbatch` about to run writes its Slurm output into
        the attempt's own directory (0047): kept, once, as `worker_log_in_attempt`
        for the worker's fence and as `build_log_in_attempt` for the environment
        build's (the attempt's first fence when it builds), so a reader knows where
        the log is and the run archive that it is the attempt's own.

        Returns:
            `bool`: Whether the caller may run `sbatch`. `False` means it must not:
                the attempt was cancelled, settled or interrupted meanwhile.
        """
        with transaction(self.database, None, "pass an attempt's sbatch fence") as cursor:
            row = cursor.execute(
                "UPDATE execution_attempts SET sbatch_fence = 'passed', "
                "worker_log_in_attempt = CASE WHEN %(worker)s AND worker_sbatch_at IS NULL "
                "THEN %(log)s ELSE worker_log_in_attempt END, "
                "build_log_in_attempt = CASE WHEN NOT %(worker)s AND sbatch_started_at IS NULL "
                "THEN %(log)s ELSE build_log_in_attempt END, "
                "sbatch_started_at = COALESCE(sbatch_started_at, now()), "
                "worker_sbatch_at = CASE WHEN %(worker)s THEN COALESCE(worker_sbatch_at, now()) "
                "ELSE worker_sbatch_at END, updated_at = now() "
                "WHERE id = %(attempt)s AND status = 'submitting' AND cancel_requested_at IS NULL "
                "AND sbatch_fence IS NOT NULL RETURNING id",
                {"worker": worker, "log": log_in_attempt, "attempt": attempt_id},
            ).fetchone()
        return row is not None

    def request_cancel(
        self,
        execution_id: str,
        *,
        project_id: UUID | str,
        user_id: UUID | None,
        service_principal_id: UUID | None = None,
    ) -> CancelResult:
        """
        Records a request to cancel an execution's live attempt, in one transaction
        under the attempt's row lock.

        - A `submitting` attempt whose fence is still `armed` has had no `sbatch`:
          it is `cancelled` at once (error kind `cancelled_before_sbatch`), which
          releases its reservation and closes the execution. No Slurm job exists.
        - Any other live attempt (`submitting` past its fence, `submitted`,
          `running` or `unknown`) only records the request. A job may exist, so the
          attempt stays live and keeps its reservation until Slurm reports a final
          state; the caller signals the exact recorded job, if it has one.
        - A repeated request changes nothing (`already_requested`); an execution
          with no live attempt is answered as it stands (`final` or `none`).

        The requester is `user_id`, or `service_principal_id` for a service
        principal (D10); `None` for both is the Controller itself.

        Raises:
            [`db.executions.ExecutionNotFoundError`]: If the execution is not in
                `project_id`.
        """
        project = as_uuid(project_id, "project_id")
        if user_id is not None and service_principal_id is not None:
            raise ValueError("A cancellation is requested by a User or a service principal")
        with transaction(self.database, None, "cancel an execution") as cursor:
            execution = cursor.execute(
                f"SELECT {_EXECUTION_COLUMNS} FROM executions "
                "WHERE execution_id = %s AND project_id = %s FOR UPDATE",
                (execution_id, project),
            ).fetchone()
            if execution is None:
                raise ExecutionNotFoundError("The execution does not exist")
            live = cursor.execute(
                "SELECT id, status, sbatch_fence, cancel_requested_at FROM execution_attempts "
                "WHERE execution_id = %s AND status = ANY(%s) FOR UPDATE",
                (execution_id, list(LIVE_ATTEMPT_STATUSES)),
            ).fetchone()
            if live is None:
                latest = cursor.execute(
                    "SELECT id FROM execution_attempts WHERE execution_id = %s "
                    "ORDER BY attempt_number DESC LIMIT 1",
                    (execution_id,),
                ).fetchone()
                attempt = self._load(cursor, latest["id"]) if latest else None
                outcome = "final" if attempt is not None else "none"
                return CancelResult(outcome, _execution(execution), attempt)
            # A User's request names only cancel_requested_by (no 0026 column).
            requester: LiteralString = (
                "cancel_requested_by"
                if service_principal_id is None
                else "cancel_requested_by_service_principal_id"
            )
            requested_by = user_id if service_principal_id is None else service_principal_id
            if live["cancel_requested_at"] is not None:
                outcome = "already_requested"
            elif live["status"] == "submitting" and live["sbatch_fence"] == "armed":
                cursor.execute(
                    "UPDATE execution_attempts SET status = 'cancelled', updated_at = now(), "
                    f"cancel_requested_at = now(), {requester} = %s, "
                    "error_kind = 'cancelled_before_sbatch', error_message = %s, "
                    "finished_at = now() WHERE id = %s",
                    (requested_by, _CANCELLED_BEFORE_SBATCH, live["id"]),
                )
                cursor.execute(
                    "UPDATE executions SET status = 'cancelled', updated_at = now(), "
                    "finished_at = now() WHERE execution_id = %s",
                    (execution_id,),
                )
                outcome = "cancelled"
            else:
                cursor.execute(
                    f"UPDATE execution_attempts SET cancel_requested_at = now(), {requester} = %s "
                    "WHERE id = %s",
                    (requested_by, live["id"]),
                )
                outcome = "requested"
            attempt = self._load(cursor, live["id"])
            current = cursor.execute(
                f"SELECT {_EXECUTION_COLUMNS} FROM executions WHERE execution_id = %s",
                (execution_id,),
            ).fetchone()
            assert current is not None
        if outcome == "cancelled":
            signals.emit("remote_call", outcome="cancelled", cause="none")
        logger.info(
            "Execution cancellation outcome=%s execution_id=%s attempt=%s status=%s",
            outcome,
            execution_id,
            attempt.attempt_number,
            attempt.status,
        )
        return CancelResult(outcome, _execution(current), attempt)

    def cancel_before_sbatch(self, attempt_id: int, message: str) -> Attempt:
        """
        Cancels a `submitting` attempt whose cancellation was requested after an
        environment build's `sbatch`, once that build was seen to finish and before
        the worker's `sbatch` (which its fence then refused). No worker job exists,
        and the build is over, so the reservation is released.

        Raises:
            [`db.executions.InvalidTransitionError`]: If it is no longer `submitting`.
        """
        return self._transition(
            attempt_id,
            "cancelled",
            "error_kind = 'cancelled_before_sbatch', error_message = %s, finished_at = now()",
            (message[:_MAX_ERROR_MESSAGE],),
            expected="submitting",
        )

    def cancel_signal_candidates(
        self, platform_id: UUID | str, resignal_after: timedelta
    ) -> list[Attempt]:
        """
        Live attempts of `platform_id` with a recorded Slurm job whose cancellation
        was requested and not signalled within `resignal_after`, oldest first, so a
        lost `scancel` reply or a Controller restart never loses a cancellation.
        Controller-internal, like [`db.ExecutionRegistry.live_attempts`].
        """
        with transaction(self.database, None, "list pending cancellations") as cursor:
            rows = cursor.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM {_ATTEMPT_FROM} "
                "WHERE a.platform_id = %s AND a.status IN ('submitted', 'running') "
                "AND a.slurm_job_id IS NOT NULL AND a.cancel_requested_at IS NOT NULL "
                "AND (a.cancel_signalled_at IS NULL "
                "OR a.cancel_signalled_at < now() - %s::interval) ORDER BY a.id",
                (as_uuid(platform_id, "platform_id"), resignal_after),
            ).fetchall()
            return [self._load_attempt(cursor, row) for row in rows]

    def note_cancel_signalled(self, attempt_id: int) -> None:
        """
        Records that `scancel` was sent for the attempt's job. Leaves `updated_at`
        alone, so the settle sweep's idle wait is not restarted.
        """
        with transaction(self.database, None, "record a cancellation signal") as cursor:
            cursor.execute(
                "UPDATE execution_attempts SET cancel_signalled_at = now() "
                "WHERE id = %s AND cancel_requested_at IS NOT NULL",
                (attempt_id,),
            )

    def note_outcome_pending(self, attempt_id: int, message: str) -> bool:
        """
        Marks a live attempt whose job completed but whose outcome record is not
        readable yet (`error_kind` `remote_outcome_pending`, `slurm_state`
        `COMPLETED`), and restarts its idle time, so the settle sweep waits a full
        threshold before deciding. The attempt stays live and keeps its reservation.

        Returns:
            `bool`: Whether it was marked now; `False` if it already was, or is no
                longer `submitted` or `running`.
        """
        with transaction(self.database, None, "mark an outcome pending") as cursor:
            row = cursor.execute(
                "UPDATE execution_attempts SET updated_at = now(), slurm_state = 'COMPLETED', "
                "error_kind = 'remote_outcome_pending', error_message = %s "
                "WHERE id = %s AND status IN ('submitted', 'running') "
                "AND error_kind IS DISTINCT FROM 'remote_outcome_pending' RETURNING id",
                (message[:_MAX_ERROR_MESSAGE], attempt_id),
            ).fetchone()
        return row is not None

    def record_running(
        self, attempt_id: int, nodes: Iterable[str] = (), *, slurm_state: str = "RUNNING"
    ) -> Attempt:
        """Marks the attempt `running` and records the compute nodes allocated to it."""
        return self._transition(
            attempt_id, "running", "slurm_state = %s", (slurm_state,), nodes=nodes
        )

    def finish_attempt(
        self,
        attempt_id: int,
        status: str,
        *,
        slurm_job_id: int | None = None,
        slurm_state: str | None = None,
        output_ref: str | None = None,
        usage_ref: str | None = None,
        error_kind: str | None = None,
        error_message: str | None = None,
        pending_for: timedelta | None = None,
    ) -> Attempt:
        """
        Moves an attempt to `succeeded`, `failed`, `cancelled` or `unknown`.

        With `pending_for`, the move happens only if the attempt is still marked
        `remote_outcome_pending` and has stayed unchanged for at least that long,
        checked under the row lock that makes the move, so an earlier snapshot or a
        concurrent observation can never shorten the wait.

        A final status also updates the execution and stamps its `finished_at`:
        `succeeded` and `cancelled` close it, and `failed` leaves it open for a retry
        (which clears `finished_at` again).

        Repeating the final status the attempt already has changes nothing and
        raises [`db.executions.AlreadyFinalError`], so a caller can tell a repeated
        settlement from a conflicting one.

        `succeeded` needs a Slurm job ID, recorded earlier or given here (as when an
        `unknown` attempt is reconciled); `failed`, `cancelled` and `unknown` may
        have none, for an attempt that never reached Slurm.

        Raises:
            [`db.executions.ExecutionNotFoundError`]: If the attempt does not exist.
            [`db.executions.AlreadyFinalError`]: If the attempt already has `status`.
            [`db.executions.InvalidTransitionError`]: If the attempt is already final
                with another status, would be `succeeded` without a Slurm job ID, or
                (with `pending_for`) is not pending, or not for long enough yet.
        """
        if status not in (*FINAL_ATTEMPT_STATUSES, "unknown"):
            raise ValueError(f"Unknown final attempt status {status!r}")
        message = error_message[:_MAX_ERROR_MESSAGE] if error_message else None
        return self._transition(
            attempt_id,
            status,
            "submitted_at = CASE WHEN slurm_job_id IS NULL AND %s::bigint IS NOT NULL "
            "THEN now() ELSE submitted_at END, "
            "slurm_job_id = COALESCE(slurm_job_id, %s), "
            "slurm_state = COALESCE(%s, slurm_state), output_ref = COALESCE(%s, output_ref), "
            "usage_ref = COALESCE(%s, usage_ref), error_kind = %s, error_message = %s, "
            "finished_at = CASE WHEN %s THEN now() END",
            (
                slurm_job_id,
                slurm_job_id,
                slurm_state,
                output_ref,
                usage_ref,
                error_kind,
                message,
                status in FINAL_ATTEMPT_STATUSES,
            ),
            slurm_job_id=slurm_job_id,
            pending_for=pending_for,
        )

    def _transition(
        self,
        attempt_id: int,
        status: str,
        assignments: LiteralString,
        params: tuple,
        *,
        nodes: Iterable[str] = (),
        slurm_job_id: int | None = None,
        expected: str | None = None,
        pending_for: timedelta | None = None,
    ) -> Attempt:
        with transaction(self.database, None, f"mark an execution attempt {status}") as cursor:
            current = cursor.execute(
                "SELECT e.execution_id, a.status, a.slurm_job_id, a.error_kind, "
                "a.updated_at <= now() - %s::interval AS aged "
                "FROM execution_attempts a "
                "JOIN executions e USING (execution_id) WHERE a.id = %s FOR UPDATE",
                (pending_for or timedelta(0), attempt_id),
            ).fetchone()
            if current is None:
                raise ExecutionNotFoundError("The execution attempt does not exist")
            if current["status"] in FINAL_ATTEMPT_STATUSES and status == current["status"]:
                raise AlreadyFinalError(f"The attempt is already {status}")
            if pending_for is not None and not (
                current["error_kind"] == "remote_outcome_pending" and current["aged"]
            ):
                raise InvalidTransitionError(
                    "The attempt's outcome has not been pending for the full wait yet"
                )
            if expected is not None and current["status"] != expected:
                raise InvalidTransitionError(
                    f"The attempt is {current['status']}, no longer {expected}"
                )
            if current["status"] in FINAL_ATTEMPT_STATUSES or (
                status != current["status"] and status not in _TRANSITIONS[current["status"]]
            ):
                raise InvalidTransitionError(
                    f"An attempt cannot move from {current['status']} to {status}"
                )
            if (
                status in _NEEDS_SLURM_JOB
                and current["slurm_job_id"] is None
                and slurm_job_id is None
            ):
                raise InvalidTransitionError(
                    f"An attempt cannot be {status} without a Slurm job ID; "
                    "record the submission first"
                )
            row = cursor.execute(
                f"UPDATE execution_attempts a SET status = %s, updated_at = now(), "
                f"{assignments} WHERE a.id = %s RETURNING a.id, a.platform_id, a.slurm_job_id",
                (status, *params, attempt_id),
            ).fetchone()
            assert row is not None
            if (
                status in FINAL_ATTEMPT_STATUSES
                and row["slurm_job_id"] is not None
                and queue_exists(self.database, cursor)
            ):
                # Queued with the move, so no final attempt is ever left out (#263).
                enqueue(cursor, row["id"], row["platform_id"], row["slurm_job_id"])
            node_list = sorted(set(nodes))
            if node_list:
                cursor.executemany(
                    "INSERT INTO execution_attempt_nodes (attempt_id, node_name) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING",
                    [(attempt_id, node) for node in node_list],
                )
            build_failed = False
            if status in FINAL_ATTEMPT_STATUSES:
                final = _EXECUTION_AFTER_ATTEMPT[status]
                cursor.execute(
                    "UPDATE executions SET status = %s, updated_at = now(), "
                    "finished_at = now() WHERE execution_id = %s",
                    (final, current["execution_id"]),
                )
                if status == "failed":
                    build_failed = _build_failed(cursor, row["id"])
            attempt = self._load(cursor, row["id"])
        if status in FINAL_ATTEMPT_STATUSES:
            _remote_call_signal(attempt, build_failed)
        return attempt

    # Recovery -----------------------------------------------------------------

    def live_attempts(self, platform_id: UUID | str | None = None) -> list[Attempt]:
        """
        Returns every attempt still in flight, oldest first, for reconciliation
        after a restart. With `platform_id`, only that Platform's.

        Controller-internal: the result spans every Project, so it must never be
        returned to a User. User-facing reads go through the Project-scoped methods.
        """
        pid = as_uuid(platform_id, "platform_id") if platform_id is not None else None
        with transaction(self.database, None, "list live execution attempts") as cursor:
            rows = cursor.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM {_ATTEMPT_FROM} "
                "WHERE a.status = ANY(%s) AND (%s::uuid IS NULL OR a.platform_id = %s::uuid) "
                "ORDER BY a.id",
                (list(LIVE_ATTEMPT_STATUSES), pid, pid),
            ).fetchall()
            return [self._load_attempt(cursor, row) for row in rows]

    def claim_observation(
        self, platform_id: UUID | str, interval: timedelta, stale: timedelta
    ) -> UUID | None:
        """
        Takes the Platform's turn for one batched pass of its live attempts' Slurm
        states (`slurm_observers`, 0054; see [`observation.AttemptObserver`]) and
        returns the token of that pass, or `None` when this Controller may not run
        it now.

        A Controller gets the turn only when no Controller of the Platform asked
        Slurm within `interval` and no pass is running: there is no token, or the
        pass that holds one renewed its `pass_heartbeat_at` longer than `stale`
        ago, so its Controller stopped ([`db.ExecutionRegistry.renew_observation`]).
        The token is made here, on the replica that claims. The Platform's last
        query time, the token and the heartbeat move in one transaction, so every
        replica of the Platform together ask Slurm at most once per `interval` and
        never two passes at once, as the accounting collector shares its `sacct`
        calls ([`db.accounting.AccountingQueue.claim`]). The two leases are
        separate: neither pass delays the other. The times are the database's own
        clock, so replicas agree on when a pass is due and on when one is stale.

        Args:
            platform_id (`UUID | str`): The Platform whose live attempts a pass
                asks for.
            interval (`timedelta`): How long ago another Controller's last pass
                must have started.
            stale (`timedelta`): How long a pass may go without renewing before
                another Controller takes its turn.

        Returns:
            `UUID | None`: The token of the pass this Controller may run now, else
                `None`.
        """
        if interval <= timedelta(0):
            raise ValueError("interval must be positive")
        if stale <= timedelta(0):
            raise ValueError("stale must be positive")
        token = uuid4()
        with transaction(self.database, None, "claim the Slurm observation pass") as cursor:
            row = cursor.execute(
                "INSERT INTO slurm_observers AS o (platform_id, last_query_at, pass_token, "
                "pass_heartbeat_at) VALUES (%s, now(), %s, now()) "
                "ON CONFLICT (platform_id) DO UPDATE SET last_query_at = now(), "
                "pass_token = EXCLUDED.pass_token, pass_heartbeat_at = now() "
                "WHERE o.last_query_at <= now() - %s "
                "AND (o.pass_token IS NULL OR o.pass_heartbeat_at <= now() - %s) "
                "RETURNING o.platform_id",
                (as_uuid(platform_id, "platform_id"), token, interval, stale),
            ).fetchone()
        return token if row is not None else None

    def renew_observation(self, platform_id: UUID | str, token: UUID, stale: timedelta) -> bool:
        """
        Renews the turn of the pass that holds `token` (see
        [`db.ExecutionRegistry.claim_observation`]): whether its pass is still the
        one running, in one transaction. A pass calls this before each Slurm
        command and each outcome record it reads; one that is refused has lost its
        turn to a Controller that found the pass stale, and applies nothing more.

        Args:
            platform_id (`UUID | str`): The Platform of the pass.
            token (`UUID`): The token [`db.ExecutionRegistry.claim_observation`]
                returned.
            stale (`timedelta`): As for the claim.

        Returns:
            `bool`: Whether the pass still holds its turn.
        """
        if stale <= timedelta(0):
            raise ValueError("stale must be positive")
        pid = as_uuid(platform_id, "platform_id")
        with transaction(self.database, None, "renew the Slurm observation pass") as cursor:
            row = cursor.execute(
                "UPDATE slurm_observers SET pass_heartbeat_at = now() "
                "WHERE platform_id = %s AND pass_token = %s "
                "AND pass_heartbeat_at > now() - %s RETURNING platform_id",
                (pid, as_uuid(token, "token"), stale),
            ).fetchone()
        return row is not None

    def release_observation(self, platform_id: UUID | str, token: UUID) -> bool:
        """
        Ends the pass that holds `token` (see
        [`db.ExecutionRegistry.claim_observation`]), whether it ended well or with
        an error: the token is cleared where the row still holds it, so a pass
        that lost its turn never ends the pass of the Controller that took it.

        Args:
            platform_id (`UUID | str`): The Platform of the pass.
            token (`UUID`): The token [`db.ExecutionRegistry.claim_observation`]
                returned.

        Returns:
            `bool`: Whether this pass was still the one running.
        """
        with transaction(self.database, None, "release the Slurm observation pass") as cursor:
            row = cursor.execute(
                "UPDATE slurm_observers SET pass_token = NULL WHERE platform_id = %s "
                "AND pass_token = %s RETURNING platform_id",
                (as_uuid(platform_id, "platform_id"), as_uuid(token, "token")),
            ).fetchone()
        return row is not None

    def mark_interrupted(self, older_than: timedelta) -> list[Attempt]:
        """
        Settles `submitting` attempts last updated more than `older_than` ago: their
        Controller stopped between recording them and receiving a Slurm job ID.

        What the durable fence (migration 0023) proves decides how:

        - fence `armed`: no `sbatch` was issued, so no job can exist. The attempt
          becomes `failed` (error kind `interrupted_before_sbatch`), or `cancelled`
          (`cancelled_before_sbatch`) when its cancellation was requested, and its
          reservation is released. A Controller still working on it finds its
          fence closed and submits nothing.
        - fence `passed`, or an attempt recorded before the fence existed: `sbatch`
          may or may not have run, so it becomes `unknown` and keeps its
          reservation until Slurm or an operator settles it. Never resubmitted.

        `older_than` must exceed the longest submission any running Controller may
        still be making, so an attempt in progress elsewhere is never touched.

        Controller-internal, like [`db.ExecutionRegistry.live_attempts`]: it spans
        every Project and must never be exposed to a User.

        Returns:
            `list[Attempt]`: The attempts settled, as they now are.
        """
        if older_than <= timedelta(0):
            raise ValueError("older_than must be positive")
        with transaction(self.database, None, "mark interrupted execution attempts") as cursor:
            rows = cursor.execute(
                """
                UPDATE execution_attempts a SET
                    status = CASE
                        WHEN a.sbatch_fence IS DISTINCT FROM 'armed' THEN 'unknown'
                        WHEN a.cancel_requested_at IS NOT NULL THEN 'cancelled'
                        ELSE 'failed' END,
                    error_kind = CASE
                        WHEN a.sbatch_fence IS DISTINCT FROM 'armed' THEN 'controller_interrupted'
                        WHEN a.cancel_requested_at IS NOT NULL THEN 'cancelled_before_sbatch'
                        ELSE 'interrupted_before_sbatch' END,
                    error_message = CASE
                        WHEN a.sbatch_fence IS DISTINCT FROM 'armed' THEN a.error_message
                        ELSE %s END,
                    finished_at = CASE WHEN a.sbatch_fence = 'armed' THEN now() END,
                    updated_at = now()
                WHERE a.status = 'submitting' AND a.updated_at < now() - %s
                RETURNING a.id, a.execution_id, a.status
                """,
                (_INTERRUPTED_BEFORE_SBATCH, older_than),
            ).fetchall()
            for row in rows:
                if row["status"] in FINAL_ATTEMPT_STATUSES:
                    final = _EXECUTION_AFTER_ATTEMPT[row["status"]]
                    cursor.execute(
                        "UPDATE executions SET status = %s, updated_at = now(), "
                        "finished_at = now() WHERE execution_id = %s",
                        (final, row["execution_id"]),
                    )
            attempts = [self._load(cursor, row["id"]) for row in rows]
        for attempt in attempts:
            if attempt.status in FINAL_ATTEMPT_STATUSES:
                _remote_call_signal(attempt, False)
            if attempt.status == "unknown":
                logger.warning(
                    "Execution attempt interrupted before a Slurm job ID arrived "
                    "execution_id=%s attempt=%s platform_id=%s",
                    attempt.execution_id,
                    attempt.attempt_number,
                    attempt.platform_id,
                )
            else:
                logger.warning(
                    "Execution attempt interrupted before any sbatch; settled %s "
                    "execution_id=%s attempt=%s platform_id=%s",
                    attempt.status,
                    attempt.execution_id,
                    attempt.attempt_number,
                    attempt.platform_id,
                )
        return attempts

    ABANDON_BATCH = 100
    """Most executions one [`db.ExecutionRegistry.settle_abandoned`] settles."""

    def settle_abandoned(self, older_than: timedelta) -> list[Execution]:
        """
        Settles `pending` executions that have no attempt and were last updated
        more than `older_than` ago: their admission stopped before recording an
        attempt (the call was refused, the client went away or the Controller
        restarted), so nothing was submitted for them. Each becomes `failed` with
        error kind `admission_abandoned` and its `finished_at` set. A later retry
        with the same idempotency key may still start its first attempt, as for
        any failed execution.

        One conditional `UPDATE` re-checks `pending` and the absence of an attempt
        on each row it changes. An admission recording the first attempt holds the
        execution's row lock (see [`db.ExecutionRegistry.begin_attempt`]): such a
        row is skipped, or, when the admission commits first, no longer matches.
        A row this sweep settles first is retried by that admission instead (a
        trigger records `execution.revived`). Each settlement is recorded in the
        security audit log as `execution.settled` by a trigger in the same
        transaction, so none is ever settled without its record. An
        execution with an attempt, or updated within `older_than`, is never
        touched, and no row is deleted. Repeating the sweep changes nothing more.

        At most `ABANDON_BATCH` executions, oldest first, are settled per call.

        Controller-internal, like [`db.ExecutionRegistry.mark_interrupted`]: it
        spans every Project and must never be exposed to a User.

        Returns:
            `list[Execution]`: The executions settled, as they now are.
        """
        if older_than <= timedelta(0):
            raise ValueError("older_than must be positive")
        with transaction(self.database, None, "settle abandoned executions") as cursor:
            # Read by the 0042 trigger that audits each settlement in this transaction.
            cursor.execute(
                "SELECT set_config('nest.abandon_grace_seconds', %s, true)",
                (str(int(older_than.total_seconds())),),
            )
            rows = cursor.execute(
                f"""
                UPDATE executions SET status = 'failed', error_kind = %s,
                    finished_at = now(), updated_at = now()
                WHERE execution_id IN (
                    SELECT e.execution_id FROM executions e
                    WHERE e.status = 'pending' AND e.updated_at < now() - %s
                      AND NOT EXISTS (
                          SELECT 1 FROM execution_attempts a
                          WHERE a.execution_id = e.execution_id)
                    ORDER BY e.updated_at, e.execution_id
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED)
                  AND status = 'pending' AND updated_at < now() - %s
                  AND NOT EXISTS (
                      SELECT 1 FROM execution_attempts a
                      WHERE a.execution_id = executions.execution_id)
                RETURNING {_EXECUTION_COLUMNS}
                """,
                (ADMISSION_ABANDONED, older_than, self.ABANDON_BATCH, older_than),
            ).fetchall()
        settled = sorted((_execution(row) for row in rows), key=lambda e: e.created_at)
        for execution in settled:
            logger.warning(
                "Execution admission abandoned; settled failed execution_id=%s project_id=%s "
                "kind=%s created_at=%s",
                execution.execution_id,
                execution.project_id,
                execution.kind,
                execution.created_at.isoformat(),
            )
        return settled

    def reconcile(
        self,
        attempt_id: int,
        *,
        evidence: str,
        slurm_job_id: int | None = None,
        not_submitted: bool = False,
    ) -> Attempt:
        """
        Resolves an `unknown` attempt from evidence an operator has checked.

        Exactly one outcome is given: `slurm_job_id`, the job Slurm accepted for
        the attempt (it becomes `submitted`, and its later states are observed as
        usual), or `not_submitted`, when the operator verified that Slurm has no
        job for it (it becomes `failed` with error kind `reconciled_not_submitted`,
        so the execution may be retried). Only an `unknown` attempt is reconciled:
        an attempt Nest still knows the state of never is.

        Controller-internal, like [`db.ExecutionRegistry.live_attempts`]: it is
        served by `nest-db execution reconcile`, which records the operator and
        the evidence in the security audit log.

        Raises:
            [`db.executions.ExecutionNotFoundError`]: If the attempt does not exist.
            [`db.executions.InvalidTransitionError`]: If it is not `unknown`.
        """
        if (slurm_job_id is None) == (not not_submitted):
            raise ValueError("Give either slurm_job_id or not_submitted")
        evidence = evidence.strip()
        if not evidence:
            raise ValueError("Reconciling an unknown attempt needs the evidence checked")
        with transaction(self.database, None, "read an execution attempt") as cursor:
            row = cursor.execute(
                "SELECT status FROM execution_attempts WHERE id = %s", (attempt_id,)
            ).fetchone()
        if row is None:
            raise ExecutionNotFoundError("The execution attempt does not exist")
        if row["status"] != "unknown":
            raise InvalidTransitionError(
                f"Only an unknown attempt is reconciled; this one is {row['status']}"
            )
        if slurm_job_id is not None:
            return self._transition(
                attempt_id,
                "submitted",
                "slurm_job_id = %s, submitted_at = COALESCE(submitted_at, now()), "
                "error_message = %s",
                (slurm_job_id, evidence[:_MAX_ERROR_MESSAGE]),
                slurm_job_id=slurm_job_id,
                expected="unknown",
            )
        attempt = self.get_attempt(attempt_id)
        # A cancellation that was requested meanwhile is honoured: nothing runs.
        status = "cancelled" if attempt and attempt.cancel_requested_at else "failed"
        return self._transition(
            attempt_id,
            status,
            "error_kind = 'reconciled_not_submitted', error_message = %s, finished_at = now()",
            (evidence[:_MAX_ERROR_MESSAGE],),
            expected="unknown",
        )

    def held_reservations(self) -> dict[str, Any]:
        """
        Totals of the reservations held by live attempts, by scope, for operators
        and metrics. Controller-internal: it spans every Project.
        """
        with transaction(self.database, None, "count admission reservations") as cursor:
            totals = cursor.execute(
                "SELECT count(*) AS active, COALESCE(sum(r.cpu), 0) AS cpu, "
                "COALESCE(sum(r.gpu), 0) AS gpu, "
                "count(*) FILTER (WHERE a.status = 'unknown') AS unknown "
                "FROM execution_reservations r JOIN execution_attempts a ON a.id = r.attempt_id "
                "WHERE a.status = ANY(%s)",
                (list(LIVE_ATTEMPT_STATUSES),),
            ).fetchone()
        assert totals is not None
        return {key: int(value) for key, value in totals.items()}

    def reservation(self, attempt_id: int) -> dict[str, Any] | None:
        """The reservation of one attempt, with whether it is held. Controller-internal."""
        with transaction(self.database, None, "read an admission reservation") as cursor:
            return cursor.execute(
                "SELECT r.attempt_id, r.project_id, r.owner_user_id, "
                "(to_jsonb(r) ->> 'owner_service_principal_id')::uuid "
                "AS owner_service_principal_id, r.platform_id, r.cpu, "
                "r.gpu, r.walltime_seconds, r.bounded, r.limits, r.created_at, a.status, "
                "to_jsonb(r) ->> 'gpu_type' AS gpu_type, "
                "a.status = ANY(%s) AS held FROM execution_reservations r "
                "JOIN execution_attempts a ON a.id = r.attempt_id WHERE r.attempt_id = %s",
                (list(LIVE_ATTEMPT_STATUSES), attempt_id),
            ).fetchone()

    # Reads --------------------------------------------------------------------

    def job_owner(self, platform_id: UUID | str, slurm_job_id: int) -> dict[str, Any] | None:
        """
        Who owns the latest attempt that received `slurm_job_id` on `platform_id`,
        for authorizing a job operation, or `None`.

        Returns `project_id`, `submitted_by_user_id` (the execution's owner, `None`
        when a service principal owns it), `submitted_by_service_principal_id`,
        `execution_id`, `attempt_id`, `kind`, `status` and `created_at`; the same
        fields as a legacy `jobs` record, so [`authz.ExecutionAccess.authorize_job`]
        decides both alike. Controller-internal: it spans every Project and is used
        only to authorize, never returned to a User; a caller who may not see the
        Project is answered as not found.
        """
        with transaction(self.database, None, "find an execution attempt") as cursor:
            return cursor.execute(
                "SELECT e.project_id, e.owner_user_id AS submitted_by_user_id, "
                "(to_jsonb(e) ->> 'owner_service_principal_id')::uuid "
                "AS submitted_by_service_principal_id, "
                "e.execution_id, e.kind, a.id AS attempt_id, a.status, a.created_at "
                f"FROM {_ATTEMPT_FROM} JOIN executions e ON e.execution_id = a.execution_id "
                "WHERE a.platform_id = %s AND a.slurm_job_id = %s ORDER BY a.id DESC LIMIT 1",
                (as_uuid(platform_id, "platform_id"), slurm_job_id),
            ).fetchone()

    def find_by_key(
        self,
        project_id: UUID | str,
        owner_user_id: UUID | str | None,
        idempotency_key: str,
        *,
        owner_service_principal_id: UUID | str | None = None,
    ) -> Execution | None:
        """
        The execution `owner_user_id` (or, with `owner_user_id=None`, the service
        principal `owner_service_principal_id`) registered in `project_id` under
        `idempotency_key`, or `None`. Read-only: lets a repeated detached submission
        be recognized before any capacity check (see `SubmitExecution`).
        """
        if (owner_user_id is None) == (owner_service_principal_id is None):
            raise ValueError("Name the owning User or the owning service principal")
        user = as_uuid(owner_user_id, "owner_user_id") if owner_user_id is not None else None
        service = (
            as_uuid(owner_service_principal_id, "owner_service_principal_id")
            if owner_service_principal_id is not None
            else None
        )
        owner_column: LiteralString = (
            "owner_user_id" if service is None else "owner_service_principal_id"
        )
        with transaction(self.database, None, "find an execution by key") as cursor:
            row = cursor.execute(
                f"SELECT {_EXECUTION_COLUMNS} FROM executions WHERE project_id = %s "
                f"AND {owner_column} = %s AND idempotency_key = %s",
                (
                    as_uuid(project_id, "project_id"),
                    user if service is None else service,
                    idempotency_key,
                ),
            ).fetchone()
        return _execution(row) if row else None

    def execution_owner(self, execution_id: str) -> dict[str, Any] | None:
        """
        Who owns an execution and where its latest attempt ran, for authorizing an
        execution operation, or `None`.

        Returns the fields of [`db.ExecutionRegistry.job_owner`] (with `attempt_id`,
        `status` and `platform_id` of the latest attempt, `None` before the first),
        so [`authz.ExecutionAccess.authorize_job`] decides both alike.
        Controller-internal: it spans every Project and is used only to authorize.
        """
        with transaction(self.database, None, "find an execution") as cursor:
            return cursor.execute(
                "SELECT e.project_id, e.owner_user_id AS submitted_by_user_id, "
                "(to_jsonb(e) ->> 'owner_service_principal_id')::uuid "
                "AS submitted_by_service_principal_id, "
                "e.execution_id, e.kind, e.created_at, a.id AS attempt_id, a.status, "
                "a.platform_id FROM executions e LEFT JOIN LATERAL ("
                "SELECT id, status, platform_id FROM execution_attempts "
                "WHERE execution_id = e.execution_id ORDER BY attempt_number DESC LIMIT 1"
                ") a ON true WHERE e.execution_id = %s",
                (execution_id,),
            ).fetchone()

    def project_of(self, execution_id: str) -> UUID | None:
        """
        The Project of an execution, or `None`. Controller-internal, for audit
        records of operator actions such as reconciliation.
        """
        with transaction(self.database, None, "read an execution") as cursor:
            row = cursor.execute(
                "SELECT project_id FROM executions WHERE execution_id = %s", (execution_id,)
            ).fetchone()
        return row["project_id"] if row else None

    def kind_of(self, execution_id: str) -> str | None:
        """
        An execution's kind (`execution` or `batch`), or `None`. Controller-internal,
        for settling an attempt by its Slurm state; never returned to a User.
        """
        with transaction(self.database, None, "read an execution kind") as cursor:
            row = cursor.execute(
                "SELECT kind FROM executions WHERE execution_id = %s", (execution_id,)
            ).fetchone()
        return row["kind"] if row else None

    def limit_preflight(
        self, project_id: UUID, platform_id: UUID, limits: AdmissionLimits
    ) -> LimitPreflight:
        """
        Reads the effective limits of `project_id` on `platform_id` and the
        Project's live CPU and GPU reservations, without the admission lock, to
        filter candidate allocations (see [`db.LimitPreflight`]).
        """
        with transaction(self.database, None, "read admission limits") as cursor:
            effective = effective_limits(cursor, project_id, platform_id, limits)
            usage = cursor.execute(
                "SELECT COALESCE(sum(r.cpu), 0) AS project_cpu, "
                "COALESCE(sum(r.gpu), 0) AS project_gpu, "
                "COALESCE(sum(r.cpu) FILTER (WHERE r.platform_id = %(platform)s), 0) "
                "AS project_platform_cpu, "
                "COALESCE(sum(r.gpu) FILTER (WHERE r.platform_id = %(platform)s), 0) "
                "AS project_platform_gpu "
                "FROM execution_reservations r JOIN execution_attempts a ON a.id = r.attempt_id "
                "WHERE a.status = ANY(%(live)s) AND r.project_id = %(project)s",
                {
                    "project": project_id,
                    "platform": platform_id,
                    "live": list(LIVE_ATTEMPT_STATUSES),
                },
            ).fetchone()
        # An aggregate without GROUP BY always returns one row.
        return LimitPreflight(tuple(effective), {k: int(v) for k, v in (usage or {}).items()})

    def get_attempt(self, attempt_id: int) -> Attempt | None:
        """
        Returns one attempt by its record ID, or `None`. Controller-internal, for
        reconciliation; User-facing reads go through the Project-scoped methods.
        """
        with transaction(self.database, None, "read an execution attempt") as cursor:
            row = cursor.execute(
                f"SELECT {_ATTEMPT_DETAIL_COLUMNS} FROM {_ATTEMPT_FROM} WHERE a.id = %s",
                (attempt_id,),
            ).fetchone()
            return self._load_attempt(cursor, row) if row else None

    def get(self, execution_id: str, *, project_id: UUID | str) -> Execution | None:
        """Returns the execution if it belongs to `project_id`, else `None`."""
        project = as_uuid(project_id, "project_id")
        with transaction(self.database, None, "read an execution") as cursor:
            row = cursor.execute(
                f"SELECT {_EXECUTION_COLUMNS} FROM executions "
                "WHERE execution_id = %s AND project_id = %s",
                (execution_id, project),
            ).fetchone()
        return _execution(row) if row else None

    def attempts(self, execution_id: str, *, project_id: UUID | str) -> list[Attempt]:
        """Returns the execution's attempts in order, or `[]` outside `project_id`."""
        project = as_uuid(project_id, "project_id")
        with transaction(self.database, None, "read execution attempts") as cursor:
            rows = cursor.execute(
                f"SELECT {_ATTEMPT_DETAIL_COLUMNS} FROM {_ATTEMPT_FROM} "
                "JOIN executions e USING (execution_id) "
                "WHERE a.execution_id = %s AND e.project_id = %s ORDER BY a.attempt_number",
                (execution_id, project),
            ).fetchall()
            return [self._load_attempt(cursor, row) for row in rows]

    def interconnect_results(
        self, platform_id: UUID | str, *, limit: int = 50
    ) -> list[InterconnectResult]:
        """
        Recorded interconnect preflight results on a Platform, newest first, at
        most `limit` (1 to 100). Controller-internal: the platform administrator
        API authorizes the caller before reading across Projects.

        Raises:
            `ValueError`: If `limit` is not an integer from 1 to 100.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        with transaction(self.database, None, "read Platform interconnect results") as cursor:
            rows = cursor.execute(
                "SELECT a.id AS attempt_id, a.execution_id, e.project_id, "
                "p.name AS project_name, a.attempt_number AS attempt, "
                "a.interconnect_status AS status, "
                "COALESCE(a.interconnect_report ->> 'reason_code', '') AS reason_code, "
                "COALESCE(a.interconnect_reason, a.interconnect_report ->> 'reason', '') "
                "AS reason_phrase, "
                "a.interconnect_node_count AS node_count, "
                "a.interconnect_recorded_at AS recorded_at "
                "FROM execution_attempts a "
                "JOIN executions e ON e.execution_id = a.execution_id "
                "JOIN projects p ON p.id = e.project_id "
                "WHERE a.platform_id = %s AND a.interconnect_report IS NOT NULL "
                "ORDER BY a.interconnect_recorded_at DESC, a.id DESC LIMIT %s",
                (as_uuid(platform_id, "platform_id"), limit),
            ).fetchall()
        results = []
        for row in rows:
            phrase = row.pop("reason_phrase")
            code = row.pop("reason_code")
            reason_code = interconnect.normalize_reason_code(code, phrase, row.get("status"))
            results.append(InterconnectResult(**row, reason_code=reason_code))
        return results

    def gpu_type_usage(self, project_id: UUID | str, platform_id: UUID | str) -> dict[str, int]:
        """
        GPUs the Project's live attempts on the Platform hold, by the logical GPU
        type their reservations are attributed to (0034); unattributed GPUs are
        not counted.
        """
        project = as_uuid(project_id, "project_id")
        platform = as_uuid(platform_id, "platform_id")
        with transaction(self.database, None, "read GPU type usage") as cursor:
            rows = cursor.execute(
                "SELECT r.gpu_type, COALESCE(sum(r.gpu), 0) AS gpu "
                "FROM execution_reservations r JOIN execution_attempts a ON a.id = r.attempt_id "
                "WHERE r.project_id = %s AND r.platform_id = %s AND r.gpu_type IS NOT NULL "
                "AND a.status = ANY(%s) GROUP BY r.gpu_type",
                (project, platform, list(LIVE_ATTEMPT_STATUSES)),
            ).fetchall()
        return {row["gpu_type"]: int(row["gpu"]) for row in rows}

    def gpu_type_occupancy(
        self, project_id: UUID | str, platform_id: UUID | str, caps: Mapping[str, GpuTypeCap]
    ) -> dict[str, int]:
        """
        For each capped GPU type, the Project's live GPUs admission counts against
        its per-Project cap: those attributed to it and, conservatively,
        unattributed ones that may be of it (see `begin_attempt`'s
        `gpu_type_cap`).
        """
        project = as_uuid(project_id, "project_id")
        platform = as_uuid(platform_id, "platform_id")
        with transaction(self.database, None, "read GPU type occupancy") as cursor:
            return {
                name: int(_gpu_type_occupancy(cursor, project, platform, name, cap)["project_gpu"])
                for name, cap in caps.items()
            }

    def limit_usage(
        self,
        project_id: UUID | str,
        platform_id: UUID | str,
        limits: AdmissionLimits | None,
        *,
        owner_user_id: UUID | str | None = None,
        owner_service_principal_id: UUID | str | None = None,
    ) -> LimitUsage:
        """
        The limits admission enforces for the Project on the Platform, each with
        what counts against it now, and the Project's live use. Read in one
        transaction with the same functions admission uses
        ([`db.limits.effective_limits`], [`db.limits.project_usage`]).

        Exactly one of `owner_user_id` and `owner_service_principal_id` names the
        caller, whose own live attempts count against `active_per_user`. The
        per-Platform cap on active Runs (`active_per_platform`) counts other
        Projects, so it is not reported, nor are the submission rate and the
        per-node memory limit. A deployment count limit left at its maximum is no
        cap and has no entry. The deployment's walltime bound is reported whatever
        its value: while enforced, it also refuses a submission with no bounded
        time, so no value of it means uncapped. Without `limits` the Controller
        enforces none, and only the use is reported.
        """
        if (owner_user_id is None) == (owner_service_principal_id is None):
            raise ValueError("Name one owner")
        project = as_uuid(project_id, "project_id")
        platform = as_uuid(platform_id, "platform_id")
        entries: list[tuple[EffectiveLimit, int | None]] = []
        with transaction(self.database, None, "read a Project's limits and use") as cursor:
            total, by_platform = project_usage(cursor, project)
            here = by_platform.get(platform, UsageTotals())
            if limits is None:
                return LimitUsage((), total, here)
            if limits.compute_quotas and limits.active_per_user < max_value("active_per_user"):
                # As `_reserve` counts an owner's own live attempts.
                column: LiteralString = (
                    "r.owner_user_id"
                    if owner_service_principal_id is None
                    else "r.owner_service_principal_id"
                )
                held = cursor.execute(
                    "SELECT count(*) AS n FROM execution_reservations r "
                    "JOIN execution_attempts a ON a.id = r.attempt_id "
                    f"WHERE {column} = %s AND a.status = ANY(%s)",
                    (owner_user_id or owner_service_principal_id, list(LIVE_ATTEMPT_STATUSES)),
                ).fetchone()
                assert held is not None  # count(*) always answers one row
                own = EffectiveLimit(
                    "active_per_user", limits.active_per_user, "deployment", "caller"
                )
                entries.append((own, int(held["n"])))
            for limit in effective_limits(cursor, project, platform, limits):
                if (
                    limit.source == "deployment"
                    and limit.name != "walltime_seconds"
                    and limit.value >= max_value(limit.name)
                ):
                    continue
                in_use = None
                if limit.scope != "request":
                    usage = here if limit.scope == "platform" else total
                    in_use = {
                        "active_per_project": usage.active,
                        "cpu_per_project": usage.cpu,
                        "gpu_per_project": usage.gpu,
                    }[limit.name]
                entries.append((limit, in_use))
        return LimitUsage(tuple(entries), total, here)

    def list_for_project(self, project_id: UUID | str, *, limit: int = 100) -> list[Execution]:
        """Returns a Project's executions, newest first."""
        project = as_uuid(project_id, "project_id")
        with transaction(self.database, None, "list executions") as cursor:
            rows = cursor.execute(
                f"SELECT {_EXECUTION_COLUMNS} FROM executions WHERE project_id = %s "
                "ORDER BY created_at DESC, execution_id LIMIT %s",
                (project, limit),
            ).fetchall()
        return [_execution(row) for row in rows]

    def list_latest(
        self,
        project_id: UUID | str,
        *,
        platform_id: UUID | str,
        limit: int,
        statuses: Collection[str] = (),
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        older_than: tuple[datetime, str] | None = None,
        owner_service_principal_id: UUID | str | None = None,
        owner_user_id: UUID | str | None = None,
        search: Search | None = None,
        older_rank: int = 0,
    ) -> list[ListedExecution]:
        """
        A Project's executions whose latest attempt is on `platform_id`, newest
        first (by creation time, then execution ID), each with that attempt and its
        owner's display name.

        Every row is read from one snapshot, so an attempt is reported in the status
        it was selected by. An execution registered without any attempt (its
        admission was refused) is not listed: nothing was reserved or prepared for
        it. Without `created_after`, a filter that matches few rows reads the
        Project's whole history to find them, so the query is cancelled after 10
        seconds.

        Args:
            limit (`int`): Most executions to return.
            statuses (`Collection[str]`, *optional*): Only those whose latest attempt
                has one of these [`db.executions.ATTEMPT_STATUSES`]; empty lists all.
            created_after (`datetime`, *optional*): Only those created after it.
            created_before (`datetime`, *optional*): Only those created before it.
            older_than (`tuple[datetime, str]`, *optional*): Only those after this
                creation time and execution ID in the listing's order: the last row of
                the previous page, so rows created at the same instant are neither
                skipped nor repeated.
            owner_service_principal_id (`UUID`, *optional*): Only those this service
                principal owns.
            owner_user_id (`UUID`, *optional*): Only those this User owns.
            search ([`execution_search.Search`], *optional*): Only the runs it
                matches, in its order when it is ranked; combined with every other
                filter by AND, before the limit or page. Its recorded GPU type and
                environment digest read the latest attempt (see
                [`execution_search`]).
            older_rank (`int`): The rank of the row `older_than` names (0 without
                a ranked search).

        Raises:
            ListingTimeoutError: The query ran past its 10 seconds.
        """
        return self._list(
            "project_id = %(project)s",
            {
                "project": as_uuid(project_id, "project_id"),
                "platform": as_uuid(platform_id, "platform_id"),
                "statuses": list(statuses) or None,
                "after": created_after,
                "before": created_before,
                "older_at": older_than[0] if older_than is not None else None,
                "older_id": older_than[1] if older_than is not None else None,
                "older_rank": older_rank,
                "service": (
                    as_uuid(owner_service_principal_id, "owner_service_principal_id")
                    if owner_service_principal_id is not None
                    else None
                ),
                "user": (
                    as_uuid(owner_user_id, "owner_user_id") if owner_user_id is not None else None
                ),
                "limit": limit,
            },
            search,
        )

    def find_runs(
        self,
        project_ids: Collection[UUID | str],
        *,
        platform_id: UUID | str,
        search: Search,
        limit: int,
        owner_service_principal_id: UUID | str | None = None,
    ) -> list[ListedExecution]:
        """
        The runs of `project_ids` whose latest attempt is on `platform_id` and
        which `search` matches by Slurm job ID or Execution ID, newest first
        (by creation time, then Execution ID), each as [`db.ExecutionRegistry.list_latest`]
        lists it.

        For looking one run up when the caller may read several Projects; a
        caller that reads one lists it with `list_latest`. A job ID is matched on
        `platform_id` only. The authorization layer decides which Projects a
        caller may pass: a run of any other Project is never returned.

        Args:
            project_ids (`Collection[UUID | str]`): Exactly the Projects the caller
                may read, whose runs alone may be returned; none names none.
            platform_id (`UUID`): The Platform the runs are listed on.
            search ([`execution_search.Search`]): A query by job ID or Execution ID
                (`names=False`), with no other filter.
            limit (`int`): Most executions to return.
            owner_service_principal_id (`UUID`, *optional*): Only those this service
                principal owns; a caller that is one must be passed here.

        Raises:
            ValueError: `search` is not such a query.
            ListingTimeoutError: The query ran past its 10 seconds.
        """
        query = search.query
        if (
            query is None
            or not query.exact
            or query.name is not None
            or search.slurm_job_id is not None
            or search.name is not None
            or search.partition is not None
            or search.owner_user_id is not None
            or search.gpu_type is not None
            or search.environment_digest is not None
        ):
            raise ValueError("Runs are found across Projects by job ID or Execution ID only")
        projects = [as_uuid(project, "project_id") for project in project_ids]
        if not projects:
            return []
        return self._list(
            "project_id = ANY(%(projects)s)",
            {
                "projects": projects,
                "platform": as_uuid(platform_id, "platform_id"),
                "statuses": None,
                "after": None,
                "before": None,
                "older_at": None,
                "older_id": None,
                "older_rank": 0,
                "service": (
                    as_uuid(owner_service_principal_id, "owner_service_principal_id")
                    if owner_service_principal_id is not None
                    else None
                ),
                "user": None,
                "limit": limit,
            },
            search,
        )

    def _list(
        self, project_filter: LiteralString, params: dict[str, Any], search: Search | None
    ) -> list[ListedExecution]:
        """
        [`db.ExecutionRegistry.list_latest`] and [`db.ExecutionRegistry.find_runs`]
        over the runs `project_filter` names, a restriction bound to `%(project)s`
        or `%(projects)s` that every other condition is combined with by AND.
        """
        # Only a service principal's listing names the 0026 column, as find_by_key does.
        service_filter: LiteralString = (
            "AND owner_service_principal_id = %(service)s " if params["service"] is not None else ""
        )
        user_filter: LiteralString = (
            "AND owner_user_id = %(user)s " if params["user"] is not None else ""
        )
        found = _search_sql(search, params)
        with transaction(self.database, None, "list executions") as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cursor.execute("SET LOCAL statement_timeout = '10s'")
            try:
                rows = cursor.execute(
                    f"SELECT {_EXECUTION_COLUMNS}, latest_attempt_id, owner.member AS owner_member, "
                    "owner.display_name AS owner_name, "
                    f"{found.rank}, {found.matched} "
                    "FROM executions JOIN LATERAL ("
                    "SELECT id AS latest_attempt_id, status AS latest_status, "
                    "platform_id AS latest_platform_id, "
                    "environment_digest AS latest_environment_digest FROM execution_attempts "
                    "WHERE execution_id = executions.execution_id "
                    "ORDER BY attempt_number DESC LIMIT 1"
                    ") latest ON true "
                    f"{found.join}"
                    # The owner while still a member of the Project and not deleted
                    # (a deleted User keeps a membership row), or no row.
                    "LEFT JOIN LATERAL (SELECT true AS member, u.display_name FROM users u "
                    "JOIN project_memberships m ON m.user_id = u.id "
                    "WHERE u.id = executions.owner_user_id AND m.project_id = executions.project_id "
                    f"AND {LIVE_MEMBERSHIP} "
                    "AND u.status <> 'deleted') owner ON true "
                    f"WHERE {project_filter} AND latest_platform_id = %(platform)s "
                    "AND (%(statuses)s::text[] IS NULL OR latest_status = ANY(%(statuses)s)) "
                    "AND (%(after)s::timestamptz IS NULL OR created_at > %(after)s) "
                    "AND (%(before)s::timestamptz IS NULL OR created_at < %(before)s) "
                    f"{service_filter}{user_filter}{found.where}"
                    f"{found.keyset}"
                    f"{found.order} LIMIT %(limit)s",
                    params,
                ).fetchall()
            except psycopg.errors.QueryCanceled:
                raise ListingTimeoutError(
                    "The listing read past its 10 seconds; narrow it with created_after"
                ) from None
            if not rows:
                return []
            ids = [row["latest_attempt_id"] for row in rows]
            attempts = {
                row["id"]: row
                for row in cursor.execute(
                    f"SELECT {_ATTEMPT_COLUMNS} FROM {_ATTEMPT_FROM} WHERE a.id = ANY(%s)",
                    (ids,),
                ).fetchall()
            }
            nodes: dict[int, list[str]] = {}
            for row in cursor.execute(
                "SELECT attempt_id, node_name FROM execution_attempt_nodes "
                "WHERE attempt_id = ANY(%s)",
                (ids,),
            ).fetchall():
                nodes.setdefault(row["attempt_id"], []).append(row["node_name"])
            options: dict[int, dict[str, ResolvedOption]] = {}
            for row in cursor.execute(
                "SELECT attempt_id, name, value, origin, default_value, default_source "
                "FROM execution_attempt_options WHERE attempt_id = ANY(%s) ORDER BY name",
                (ids,),
            ).fetchall():
                options.setdefault(row["attempt_id"], {})[row["name"]] = ResolvedOption(
                    value=row["value"],
                    origin=row["origin"],
                    default_value=row["default_value"],
                    default_source=row["default_source"],
                )
        return [
            ListedExecution(
                _execution(row),
                _attempt(
                    attempts[row["latest_attempt_id"]],
                    nodes.get(row["latest_attempt_id"], ()),
                    options.get(row["latest_attempt_id"], {}),
                ),
                bool(row["owner_member"]),
                row["owner_name"],
                row["search_rank"],
                row["matched_attempt"],
            )
            for row in rows
        ]

    def find_by_slurm_job(
        self, platform_id: UUID | str, slurm_job_id: int, *, project_id: UUID | str
    ) -> Attempt | None:
        """
        Returns the latest attempt of `project_id` that received `slurm_job_id` on
        `platform_id`, or `None`.

        Slurm job IDs repeat across Platforms and after a Slurm reset, so a job ID
        is never looked up without its Platform, and never outside a Project: an
        attempt of another Project is answered as not found.
        """
        with transaction(self.database, None, "find an execution attempt") as cursor:
            row = cursor.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM {_ATTEMPT_FROM} {_IN_PROJECT} "
                "WHERE a.platform_id = %s AND a.slurm_job_id = %s ORDER BY a.id DESC LIMIT 1",
                (
                    as_uuid(project_id, "project_id"),
                    as_uuid(platform_id, "platform_id"),
                    slurm_job_id,
                ),
            ).fetchone()
            return self._load_attempt(cursor, row) if row else None

    def attempts_on_node(
        self, platform_id: UUID | str, node_name: str, *, project_id: UUID | str, limit: int = 100
    ) -> list[Attempt]:
        """
        Returns `project_id`'s attempts allocated `node_name` on `platform_id`,
        newest first.
        """
        with transaction(self.database, None, "find attempts on a node") as cursor:
            rows = cursor.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM {_ATTEMPT_FROM} {_IN_PROJECT} "
                "JOIN execution_attempt_nodes n ON n.attempt_id = a.id "
                "WHERE a.platform_id = %s AND n.node_name = %s ORDER BY a.id DESC LIMIT %s",
                (
                    as_uuid(project_id, "project_id"),
                    as_uuid(platform_id, "platform_id"),
                    node_name,
                    limit,
                ),
            ).fetchall()
            return [self._load_attempt(cursor, row) for row in rows]

    def attempts_for_account(
        self,
        platform_id: UUID | str,
        slurm_account: str,
        *,
        project_id: UUID | str,
        limit: int = 100,
    ) -> list[Attempt]:
        """
        Returns `project_id`'s attempts charged to `slurm_account` on `platform_id`,
        newest first. Another Project charging the same account sees only its own.
        """
        with transaction(self.database, None, "find attempts for an account") as cursor:
            rows = cursor.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM {_ATTEMPT_FROM} {_IN_PROJECT} "
                "WHERE a.platform_id = %s AND a.slurm_account = %s "
                "ORDER BY a.created_at DESC, a.id DESC LIMIT %s",
                (
                    as_uuid(project_id, "project_id"),
                    as_uuid(platform_id, "platform_id"),
                    slurm_account,
                    limit,
                ),
            ).fetchall()
            return [self._load_attempt(cursor, row) for row in rows]

    @classmethod
    def _load(cls, cursor: Any, attempt_id: int) -> Attempt:
        row = cursor.execute(
            f"SELECT {_ATTEMPT_DETAIL_COLUMNS} FROM {_ATTEMPT_FROM} WHERE a.id = %s",
            (attempt_id,),
        ).fetchone()
        assert row is not None
        return cls._load_attempt(cursor, row)

    @staticmethod
    def _load_attempt(cursor: Any, row: dict[str, Any]) -> Attempt:
        nodes = [
            r["node_name"]
            for r in cursor.execute(
                "SELECT node_name FROM execution_attempt_nodes WHERE attempt_id = %s",
                (row["id"],),
            ).fetchall()
        ]
        options = {
            r["name"]: ResolvedOption(
                value=r["value"],
                origin=r["origin"],
                default_value=r["default_value"],
                default_source=r["default_source"],
            )
            for r in cursor.execute(
                "SELECT name, value, origin, default_value, default_source "
                "FROM execution_attempt_options WHERE attempt_id = %s ORDER BY name",
                (row["id"],),
            ).fetchall()
        }
        return _attempt(row, nodes, options)
