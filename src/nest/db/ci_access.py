"""
CI access requests from the Console (G02e, migration 0027).

A Project's Owner or Admin asks for a GitHub Actions service principal for their
Project; a platform administrator approves or rejects it. A request is a record
only: while pending it grants nothing, and nothing here is ever read by
authentication or authorization. [`db.CIAccessStore.approve`] creates the service
principal, its trust policy and its grant in one transaction through the very
writes `nest-db service-principal create`, `trust` and `grant` use
([`db.ServicePrincipalStore.insert_principal`] and the rest), after the same
validation ([`db.validate_request`] calls [`db.validate_trust_policy`] and
[`db.validate_capabilities`]), so the Console and the CLI cannot diverge.

Who may do what is decided by [`authz.CIAccessService`]; these methods trust
their caller's authorization and run in its transaction.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

import psycopg

from ._transaction import audit_context
from .connection import Database
from .service_principals import (
    ServiceGrant,
    ServicePrincipal,
    ServicePrincipalStore,
    TrustPolicy,
    validate_capabilities,
    validate_principal,
    validate_repository,
    validate_trust_policy,
)

__all__ = [
    "CI_REQUEST_STATUSES",
    "GH_COMMAND",
    "MAX_OPEN_REQUESTS",
    "REQUESTABLE_CAPABILITIES",
    "REQUEST_TTL_DAYS",
    "CIAccessError",
    "CIAccessNotFoundError",
    "CIAccessRequest",
    "CIAccessStateError",
    "CIAccessStore",
    "CIApproval",
    "CIRequestSpec",
    "RepositoryIds",
    "RepositoryLookup",
    "gh_command",
    "principal_name",
    "validate_request",
]

REQUESTABLE_CAPABILITIES = ("run.submit", "run.read", "run.cancel", "project.read")
"""What a Project may ask for in the Console: a subset of [`db.SERVICE_CAPABILITIES`]."""

RUN_CAPABILITIES = frozenset({"run.submit", "run.read", "run.cancel"})

CI_REQUEST_STATUSES = ("pending", "approved", "rejected", "withdrawn", "expired", "revoked")

REQUEST_TTL_DAYS = 14
"""Days a request waits for an answer before it expires and can no longer be approved."""

MAX_OPEN_REQUESTS = 10
"""Most pending or approved requests one Project may hold at once."""

_COLUMNS = (
    "id, project_id, requested_by_user_id, repository, repository_id, repository_owner_id, "
    "ref, workflow, event_names, capabilities, platform_id, note, status, created_at, "
    "expires_at, decided_at, decided_by_user_id, decision_reason, service_principal_id, "
    "trust_policy_id, grant_id, revoked_at, revoked_by_user_id, revoke_reason"
)


class CIAccessError(Exception):
    """A CI access change was refused. Nothing was changed."""


class CIAccessNotFoundError(CIAccessError, LookupError):
    """No such request in this Project."""


class CIAccessStateError(CIAccessError):
    """
    The request is not in a state that allows the change.

    Attributes:
        status (`str`): Its status now.
    """

    def __init__(self, status: str, message: str):
        self.status = status
        super().__init__(message)


@dataclass(frozen=True)
class CIRequestSpec:
    """A validated request ([`db.validate_request`])."""

    repository: str
    repository_id: str
    repository_owner_id: str
    ref: str
    workflow: str
    event_names: tuple[str, ...]
    capabilities: tuple[str, ...]
    platform_id: UUID | None
    note: str | None


@dataclass(frozen=True)
class CIAccessRequest:
    """
    One CI access request.

    Attributes:
        status (`str`): `pending`, `approved`, `rejected`, `withdrawn`, `expired`
            or `revoked`. A pending request whose `expires_at` has passed reads
            as `expired`.
        service_principal_id, trust_policy_id, grant_id: What the approval
            created; `None` before.
    """

    id: UUID
    project_id: UUID
    requested_by_user_id: UUID
    repository: str
    repository_id: str
    repository_owner_id: str
    ref: str
    workflow: str
    event_names: tuple[str, ...]
    capabilities: tuple[str, ...]
    platform_id: UUID | None
    note: str | None
    status: str
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None
    decided_by_user_id: UUID | None
    decision_reason: str | None
    service_principal_id: UUID | None
    trust_policy_id: UUID | None
    grant_id: int | None
    revoked_at: datetime | None
    revoked_by_user_id: UUID | None
    revoke_reason: str | None


@dataclass(frozen=True)
class CIApproval:
    """What an approval created, in the transaction that recorded it."""

    request: CIAccessRequest
    principal: ServicePrincipal
    policy: TrustPolicy
    grant: ServiceGrant


def _request(row: Mapping[str, Any]) -> CIAccessRequest:
    values = {k: row[k] for k in CIAccessRequest.__dataclass_fields__}
    values["event_names"] = tuple(values["event_names"])
    values["capabilities"] = tuple(values["capabilities"])
    return CIAccessRequest(**values)


@dataclass(frozen=True)
class RepositoryIds:
    """What GitHub says about a public repository ([`auth.GitHubRepositoryLookup`])."""

    full_name: str
    repository_id: str
    repository_owner_id: str


class RepositoryLookup(Protocol):
    """Finds a public repository's numeric IDs, or `None` when it can't say now."""

    def lookup(self, repository: str) -> RepositoryIds | None: ...


GH_COMMAND = "gh api repos/{repository} --jq '.id, .owner.id'"
"""The command a requester runs to find a repository's numeric IDs themselves."""


def gh_command(repository: str) -> str:
    """The exact `gh api` command for a valid `owner/name` (only shell-safe characters)."""
    validate_repository(repository, "0", "0")
    return GH_COMMAND.format(repository=repository)


def principal_name(request_id: UUID) -> str:
    """The service principal an approval creates is named after its request."""
    return f"ci-{request_id.hex}"


def validate_request(
    *,
    audience: str,
    repository: str,
    repository_id: str,
    repository_owner_id: str,
    ref: str,
    workflow: str,
    event_names: Iterable[str],
    capabilities: Iterable[str],
    platform_id: UUID | None,
    note: str | None = None,
) -> CIRequestSpec:
    """
    A CI access request, checked exactly as `nest-db service-principal trust` and
    `grant` check what the approval will write: [`db.validate_trust_policy`] with
    this one ref and workflow and no environment, and [`db.validate_capabilities`].
    The Console may also ask only for [`db.REQUESTABLE_CAPABILITIES`], and every
    `run.*` capability needs a Platform.

    Raises:
        `ValueError`: For a value Nest does not accept.
    """
    if not isinstance(ref, str):
        raise TypeError("ref must be a string")
    if not isinstance(workflow, str):
        raise TypeError("workflow must be a string")
    if isinstance(event_names, str) or isinstance(capabilities, str):
        raise TypeError("events and capabilities must be lists")
    policy = validate_trust_policy(
        audience=audience,
        repository=repository,
        repository_id=repository_id,
        repository_owner_id=repository_owner_id,
        refs=[ref],
        workflows=[workflow],
        environments=(),
        event_names=list(event_names),
    )
    requested = list(capabilities)
    for item in requested:
        if item not in REQUESTABLE_CAPABILITIES:
            raise ValueError(
                f"Capability {str(item)[:40]!r} can't be requested here; use "
                f"{', '.join(REQUESTABLE_CAPABILITIES)}"
            )
    caps = validate_capabilities(requested, platform=platform_id is not None)
    if note is not None and not 1 <= len(note.strip()) <= 500:
        raise ValueError("note must be 1 to 500 characters")
    return CIRequestSpec(
        policy.repository,
        policy.repository_id,
        policy.repository_owner_id,
        policy.refs[0],
        policy.workflows[0],
        policy.event_names,
        tuple(caps),
        platform_id,
        note.strip() if note else None,
    )


class CIAccessStore:
    """
    Reads and changes CI access requests, in the caller's transaction.

    Args:
        database ([`db.Database`]): Open database.
    """

    def __init__(self, database: Database):
        self.database = database
        self.principals = ServicePrincipalStore(database)

    @staticmethod
    def expire(cursor: psycopg.Cursor[dict[str, Any]], project_id: UUID | None = None) -> None:
        """Marks pending requests past their deadline `expired`; nobody is the actor."""
        with audit_context(cursor):
            cursor.execute(
                "UPDATE ci_access_requests SET status = 'expired', decided_at = now() "
                "WHERE status = 'pending' AND expires_at <= now() "
                "AND (%(pid)s::uuid IS NULL OR project_id = %(pid)s)",
                {"pid": project_id},
            )

    @staticmethod
    def get(
        cursor: psycopg.Cursor[dict[str, Any]],
        request_id: UUID,
        *,
        project_id: UUID | None = None,
        lock: bool = False,
    ) -> CIAccessRequest:
        """
        One request, in `project_id` when given.

        Raises:
            [`db.CIAccessNotFoundError`]: If there is none (in that Project).
        """
        row = cursor.execute(
            f"SELECT {_COLUMNS} FROM ci_access_requests WHERE id = %(id)s "
            "AND (%(pid)s::uuid IS NULL OR project_id = %(pid)s)" + (" FOR UPDATE" if lock else ""),
            {"id": request_id, "pid": project_id},
        ).fetchone()
        if row is None:
            raise CIAccessNotFoundError("No such CI access request")
        return _request(row)

    @staticmethod
    def for_project(
        cursor: psycopg.Cursor[dict[str, Any]], project_id: UUID
    ) -> list[CIAccessRequest]:
        """A Project's requests, newest first."""
        rows = cursor.execute(
            f"SELECT {_COLUMNS} FROM ci_access_requests WHERE project_id = %s "
            "ORDER BY created_at DESC, id LIMIT 200",
            (project_id,),
        ).fetchall()
        return [_request(row) for row in rows]

    @staticmethod
    def listing(
        cursor: psycopg.Cursor[dict[str, Any]], *, status: str | None, limit: int
    ) -> list[CIAccessRequest]:
        """Every Project's requests, optionally of one status; pending oldest first."""
        if status is not None and status not in CI_REQUEST_STATUSES:
            raise ValueError(f"status must be one of {', '.join(CI_REQUEST_STATUSES)}")
        if not 1 <= limit <= 200:
            raise ValueError("limit must be 1 to 200")
        order = "created_at, id" if status == "pending" else "created_at DESC, id"
        rows = cursor.execute(
            f"SELECT {_COLUMNS} FROM ci_access_requests "
            f"WHERE (%s::text IS NULL OR status = %s) ORDER BY {order} LIMIT %s",
            (status, status, limit),
        ).fetchall()
        return [_request(row) for row in rows]

    @staticmethod
    def create(
        cursor: psycopg.Cursor[dict[str, Any]],
        project_id: UUID,
        user_id: UUID,
        spec: CIRequestSpec,
    ) -> CIAccessRequest:
        """
        Records a pending request. The caller has locked the live Project row.

        Raises:
            [`db.CIAccessError`]: If the Project holds too many open requests, or
                the Platform is not granted to it.
        """
        counted = cursor.execute(
            "SELECT count(*) AS n FROM ci_access_requests WHERE project_id = %s "
            "AND (status = 'approved' OR (status = 'pending' AND expires_at > now()))",
            (project_id,),
        ).fetchone()
        assert counted is not None
        if counted["n"] >= MAX_OPEN_REQUESTS:
            raise CIAccessError(
                f"A Project may hold at most {MAX_OPEN_REQUESTS} pending or approved requests"
            )
        if (
            spec.platform_id is not None
            and not cursor.execute(
                "SELECT 1 FROM hpc_platform_project_grants g JOIN hpc_platforms p "
                "ON p.id = g.platform_id AND p.status = 'active' "
                "WHERE g.platform_id = %s AND g.project_id = %s",
                (spec.platform_id, project_id),
            ).fetchone()
        ):
            raise CIAccessError("The Platform is not granted to the Project")
        with audit_context(cursor, actor_user_id=user_id):
            row = cursor.execute(
                "INSERT INTO ci_access_requests (project_id, requested_by_user_id, repository, "
                "repository_id, repository_owner_id, ref, workflow, event_names, capabilities, "
                "platform_id, note, expires_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "now() + make_interval(days => %s)) "
                f"RETURNING {_COLUMNS}",
                (
                    project_id,
                    user_id,
                    spec.repository,
                    spec.repository_id,
                    spec.repository_owner_id,
                    spec.ref,
                    spec.workflow,
                    list(spec.event_names),
                    list(spec.capabilities),
                    spec.platform_id,
                    spec.note,
                    REQUEST_TTL_DAYS,
                ),
            ).fetchone()
        assert row is not None
        return _request(row)

    def _decide(
        self,
        cursor: psycopg.Cursor[dict[str, Any]],
        request: CIAccessRequest,
        status: str,
        user_id: UUID,
        reason: str | None,
    ) -> CIAccessRequest:
        if request.status != "pending":
            raise CIAccessStateError(request.status, f"The request is {request.status}")
        with audit_context(cursor, actor_user_id=user_id, reason=reason):
            row = cursor.execute(
                "UPDATE ci_access_requests SET status = %s, decided_at = now(), "
                f"decided_by_user_id = %s, decision_reason = %s WHERE id = %s RETURNING {_COLUMNS}",
                (status, user_id, reason, request.id),
            ).fetchone()
        assert row is not None
        return _request(row)

    def withdraw(
        self, cursor: psycopg.Cursor[dict[str, Any]], request: CIAccessRequest, user_id: UUID
    ) -> CIAccessRequest:
        """Withdraws a pending request locked by this transaction."""
        return self._decide(cursor, request, "withdrawn", user_id, None)

    def reject(
        self,
        cursor: psycopg.Cursor[dict[str, Any]],
        request: CIAccessRequest,
        user_id: UUID,
        reason: str,
    ) -> CIAccessRequest:
        """Rejects a pending request locked by this transaction."""
        return self._decide(cursor, request, "rejected", user_id, reason)

    def approve(
        self,
        cursor: psycopg.Cursor[dict[str, Any]],
        request: CIAccessRequest,
        user_id: UUID,
        reason: str,
        *,
        audience: str,
    ) -> CIApproval:
        """
        Approves a pending request locked by this transaction: creates the service
        principal, its trust policy and its grant exactly as `nest-db
        service-principal create`, `trust` and `grant` would, naming the approving
        administrator as the operator, and records what it created. All or nothing.

        Raises:
            [`db.CIAccessStateError`]: If the request is not pending, or expired.
            `ValueError`: If a value no longer passes validation (such as the
                deployment's audience).
            [`db.ServicePrincipalError`]: If the schema refuses a write, such as a
                Platform no longer granted to the Project.
        """
        if request.status != "pending":
            raise CIAccessStateError(request.status, f"The request is {request.status}")
        live = cursor.execute(
            "SELECT expires_at > now() AS live FROM ci_access_requests WHERE id = %s",
            (request.id,),
        ).fetchone()
        assert live is not None
        if not live["live"]:
            raise CIAccessStateError("expired", "The request has expired")
        # The same validation the CLI runs before the same writes.
        principal_spec = validate_principal(
            principal_name(request.id), description=f"Console CI access request {request.id}"
        )
        policy_spec = validate_trust_policy(
            audience=audience,
            repository=request.repository,
            repository_id=request.repository_id,
            repository_owner_id=request.repository_owner_id,
            refs=[request.ref],
            workflows=[request.workflow],
            environments=(),
            event_names=request.event_names,
        )
        caps = validate_capabilities(request.capabilities, platform=request.platform_id is not None)
        with audit_context(
            cursor, actor_user_id=user_id, operator=f"console:{user_id}", reason=reason
        ):
            principal = self.principals.insert_principal(cursor, principal_spec)
            policy = self.principals.insert_trust_policy(cursor, principal, policy_spec)
            grant = self.principals.insert_grant(
                cursor, principal, request.project_id, request.platform_id, caps
            )
            row = cursor.execute(
                "UPDATE ci_access_requests SET status = 'approved', decided_at = now(), "
                "decided_by_user_id = %s, decision_reason = %s, service_principal_id = %s, "
                f"trust_policy_id = %s, grant_id = %s WHERE id = %s RETURNING {_COLUMNS}",
                (user_id, reason, principal.id, policy.id, grant.id, request.id),
            ).fetchone()
        assert row is not None
        return CIApproval(_request(row), principal, policy, grant)

    def revoke(
        self,
        cursor: psycopg.Cursor[dict[str, Any]],
        request: CIAccessRequest,
        user_id: UUID,
        reason: str | None,
        *,
        whole_principal: bool,
    ) -> CIAccessRequest:
        """
        Revokes an approved request locked by this transaction. Applies from the
        next request.

        With `whole_principal` (a platform administrator), its service principal
        is revoked, with every trust policy, grant and live session it holds
        (0020 cascade), as `nest-db service-principal revoke` does.

        Without it (the Project's own Owner or Admin), only the request's grant
        on this Project is revoked, so an operator's grants to the same principal
        for other Projects keep working. The principal is revoked too only if it
        then holds no active grant. The principal row is locked first, as every
        grant insert locks it, so a grant added concurrently is either seen here
        or added after the principal is revoked (and then refused).
        """
        if (
            request.status != "approved"
            or request.service_principal_id is None
            or request.grant_id is None
        ):
            raise CIAccessStateError(request.status, f"The request is {request.status}")
        with audit_context(
            cursor, actor_user_id=user_id, operator=f"console:{user_id}", reason=reason
        ):
            if whole_principal:
                self.principals.revoke_principal_in(cursor, request.service_principal_id)
            else:
                self.principals.revoke_project_grant_in(
                    cursor, request.service_principal_id, request.grant_id, request.project_id
                )
            row = cursor.execute(
                "UPDATE ci_access_requests SET status = 'revoked', revoked_at = now(), "
                f"revoked_by_user_id = %s, revoke_reason = %s WHERE id = %s RETURNING {_COLUMNS}",
                (user_id, reason, request.id),
            ).fetchone()
        assert row is not None
        return _request(row)

    # What the tab shows after approval ------------------------------------------

    @staticmethod
    def exchanges(
        cursor: psycopg.Cursor[dict[str, Any]], principal_id: UUID, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        """The principal's latest service sessions: when, which run, never a token."""
        return cursor.execute(
            "SELECT id, created_at, expires_at, revoked_at, revoked_reason, "
            "provenance ->> 'ref' AS ref, provenance ->> 'sha' AS sha, "
            "provenance ->> 'event_name' AS event_name, provenance ->> 'run_id' AS run_id, "
            "provenance ->> 'run_attempt' AS run_attempt "
            "FROM service_sessions WHERE service_principal_id = %s "
            "ORDER BY created_at DESC LIMIT %s",
            (principal_id, limit),
        ).fetchall()

    @staticmethod
    def executions(
        cursor: psycopg.Cursor[dict[str, Any]],
        project_id: UUID,
        principal_id: UUID,
        *,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """The principal's latest Executions in this Project only."""
        return cursor.execute(
            "SELECT execution_id, kind, status, created_at, finished_at FROM executions "
            "WHERE project_id = %s AND owner_service_principal_id = %s "
            "ORDER BY created_at DESC LIMIT %s",
            (project_id, principal_id, limit),
        ).fetchall()
