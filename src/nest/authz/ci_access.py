"""
Who may request, approve and revoke CI access from the Console (G02e).

[`authz.CIAccessService`] is the one server-side enforcement point for
[`db.CIAccessStore`]:

- a Project's Owners and Admins, through a browser session, may see the
  Project's requests, make one, withdraw a pending one and revoke an approved one
  (`project.ci_access.manage`). Members, Viewers and non-members may not; to a
  non-member the Project does not exist. A request names nothing but its own
  Project, read from the route and checked against the caller's role; a request
  ID is only ever looked up inside that Project.
- an active `platform_admin`, through a browser session, may list every
  Project's requests and approve, reject or revoke one, naming a reason. Only an
  approval makes anything effective: it creates the service principal, trust
  policy and grant exactly as `nest-db service-principal` would.

Each change reads the caller's current role (or platform role) in the
transaction that writes it. Requests and approvals are refused unless this
deployment both exchanges workload tokens (`NEST_WORKLOAD_OIDC_AUDIENCE`) and runs
service Executions (`NEST_SERVICE_EXECUTION=enabled`); withdrawing, rejecting and
revoking, which only take access away, are always allowed. Successful changes are
audited by the 0027 and 0020 triggers; refusals are recorded here.
"""

from __future__ import annotations

from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import psycopg

from .._logging import get_logger
from ..config import DEFAULT_SERVICE_SESSION_LIMIT_MAX
from ..db._transaction import as_uuid, transaction
from ..db.ci_access import (
    CIAccessError,
    CIAccessRequest,
    CIAccessStore,
    CIApproval,
    RepositoryIds,
    RepositoryLookup,
    gh_command,
    validate_request,
)
from ..db.connection import Database, DatabaseError
from ..db.service_principals import (
    ProjectPrincipal,
    ServicePrincipalStore,
    change_refusal,
    validate_repository,
)
from .policy import Action, Decision, Principal, decide
from .service import (
    AccessDeniedError,
    Authorizer,
    ProjectService,
    is_platform_admin,
    require_reason,
)

logger = get_logger("nest.authz.ci_access")

__all__ = [
    "CIAccessDisabledError",
    "CIAccessService",
    "CIAccessSettings",
    "CIProjectView",
    "GitHubIdMismatchError",
    "GitHubIdsRequiredError",
]


@dataclass(frozen=True)
class CIAccessSettings:
    """
    Whether this deployment can make CI access effective.

    Attributes:
        audience (`str | None`): `NEST_WORKLOAD_OIDC_AUDIENCE`; `None` when unset.
        service_execution (`bool`): `NEST_SERVICE_EXECUTION=enabled`.
        session_limit_max (`int`): `NEST_SERVICE_SESSION_LIMIT_MAX`.
    """

    audience: str | None = None
    service_execution: bool = False
    session_limit_max: int = DEFAULT_SERVICE_SESSION_LIMIT_MAX

    @property
    def missing(self) -> list[str]:
        """What is off: `workload_exchange`, `service_execution`."""
        missing = []
        if self.audience is None:
            missing.append("workload_exchange")
        if not self.service_execution:
            missing.append("service_execution")
        return missing

    @property
    def enabled(self) -> bool:
        return not self.missing


class CIAccessDisabledError(CIAccessError):
    """The deployment does not exchange workload tokens or run service Executions."""

    def __init__(self, missing: list[str]):
        self.missing = missing
        super().__init__("CI access is not enabled on this deployment")


class GitHubIdMismatchError(CIAccessError):
    """GitHub names other IDs (or another name) for the repository than were given."""


class GitHubIdsRequiredError(CIAccessError):
    """No IDs were given and GitHub can't say: the requester must paste them."""

    def __init__(self, repository: str):
        self.command = gh_command(repository)
        super().__init__("Paste the repository's numeric IDs: GitHub can't be asked now")


@dataclass(frozen=True)
class CIProjectView:
    """What the *CI access* tab shows for one Project."""

    project_id: UUID
    role: str
    settings: CIAccessSettings
    requests: list[CIAccessRequest]
    platforms: list[dict[str, Any]]
    access: dict[UUID, str] = field(default_factory=dict)
    names: dict[UUID, str] = field(default_factory=dict)
    principals: list[ProjectPrincipal] = field(default_factory=list)


def _strings(value: object, name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{name} must be a list of strings")
    return value


class CIAccessService:
    """
    CI access requests, each authorized for its caller. See the module documentation.

    Args:
        database ([`db.Database`]): Open database.
        projects ([`authz.ProjectService`], *optional*): For its authorizer.
        settings ([`authz.CIAccessSettings`], *optional*): The deployment's;
            default: not enabled.
        lookup ([`auth.GitHubRepositoryLookup`], *optional*): GitHub ID lookups;
            `None` turns them off (pasted IDs only).
    """

    def __init__(
        self,
        database: Database,
        projects: ProjectService | None = None,
        *,
        settings: CIAccessSettings | None = None,
        lookup: RepositoryLookup | None = None,
    ):
        self.database = database
        self.projects = projects or ProjectService(database)
        self.authorizer: Authorizer = self.projects.authorizer
        self.settings = settings or CIAccessSettings()
        self.lookup_service = lookup
        self.store = CIAccessStore(database)

    # Authorization -------------------------------------------------------------

    @contextmanager
    def _manager(
        self, principal: Principal, pid: UUID, event: str, details: dict[str, object] | None = None
    ) -> Generator[tuple[psycopg.Cursor[dict[str, Any]], str]]:
        """
        Runs the block in one transaction only if the caller is an Owner or Admin
        of the live Project, through a browser session, read with the Project row
        locked. Yields the cursor and the caller's role.
        """
        refused: Decision | None = None
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "manage a Project's CI access") as cursor,
        ):
            cursor.execute(
                "SELECT 1 FROM projects WHERE id = %s AND deleted_at IS NULL FOR NO KEY UPDATE",
                (pid,),
            )
            role = Authorizer.role_in(cursor, pid, principal.user_id)
            decision = decide(principal, role, Action.CI_ACCESS_MANAGE)
            if decision:
                assert role is not None
                yield cursor, role
            else:
                refused = (
                    Decision(False, "not_project_admin") if decision.reason == "role" else decision
                )
        if refused is not None:
            self.authorizer.denied(principal, event, pid, refused.reason, details or {})
            raise AccessDeniedError(event, refused)

    @contextmanager
    def _platform_admin(
        self, principal: Principal, event: str, details: dict[str, object] | None = None
    ) -> Generator[psycopg.Cursor[dict[str, Any]]]:
        """Runs the block only for an active `platform_admin` through a browser session."""
        if principal.session_kind != "browser":
            self.authorizer.denied(principal, event, None, "browser_only", details or {})
            raise AccessDeniedError(event, Decision(False, "browser_only"))
        allowed = False
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "administer CI access") as cursor,
        ):
            if is_platform_admin(cursor, principal.user_id):
                allowed = True
                yield cursor
        if not allowed:
            self.authorizer.denied(principal, event, None, "platform_admin_required", details or {})
            raise AccessDeniedError(event, Decision(False, "platform_admin_required"))

    def _require_enabled(self, principal: Principal, event: str, pid: UUID | None) -> None:
        missing = self.settings.missing
        if missing:
            self.authorizer.denied(
                principal, event, pid, "ci_access_disabled", {"missing": ",".join(missing)}
            )
            raise CIAccessDisabledError(missing)

    # The Project's tab ---------------------------------------------------------

    @staticmethod
    def _access(cursor: Any, requests: Iterable[CIAccessRequest]) -> dict[UUID, str]:
        """
        Each approved request's access by request ID: `active` when its principal,
        trust policy and grant all are, else the first that isn't
        (`principal_revoked`, `policy_revoked`, `grant_revoked`). Any of them may
        have been revoked outside the Console, with `nest-db service-principal`.
        """
        ids = [r.id for r in requests if r.service_principal_id]
        if not ids:
            return {}
        rows = cursor.execute(
            "SELECT r.id, p.status AS principal, t.status AS policy, g.status AS grant_status "
            "FROM ci_access_requests r "
            "JOIN service_principals p ON p.id = r.service_principal_id "
            "LEFT JOIN workload_trust_policies t ON t.id = r.trust_policy_id "
            "LEFT JOIN service_principal_grants g ON g.id = r.grant_id "
            "WHERE r.id = ANY(%s)",
            (ids,),
        ).fetchall()
        access: dict[UUID, str] = {}
        for row in rows:
            if row["principal"] != "active":
                access[row["id"]] = "principal_revoked"
            elif row["policy"] != "active":
                access[row["id"]] = "policy_revoked"
            elif row["grant_status"] != "active":
                access[row["id"]] = "grant_revoked"
            else:
                access[row["id"]] = "active"
        return access

    @staticmethod
    def _names(
        cursor: Any, user_ids: Iterable[UUID | None], *, members_of: UUID | None = None
    ) -> dict[UUID, str]:
        """People's names; with `members_of`, only of that Project's members now."""
        ids = list({u for u in user_ids if u})
        if not ids:
            return {}
        rows = cursor.execute(
            "SELECT u.id, COALESCE(u.display_name, u.email) AS name FROM users u "
            "WHERE u.id = ANY(%(ids)s) AND (%(pid)s::uuid IS NULL OR EXISTS ("
            "SELECT 1 FROM project_memberships m WHERE m.project_id = %(pid)s "
            "AND (m.support_expires_at IS NULL OR m.support_expires_at > now()) "
            "AND m.user_id = u.id))",
            {"ids": ids, "pid": members_of},
        ).fetchall()
        return {row["id"]: row["name"] for row in rows if row["name"]}

    def project_view(self, principal: Principal, project_id: UUID | str) -> CIProjectView:
        """
        The Project's requests, its granted Platforms and the deployment's state.

        Raises:
            [`authz.AccessDeniedError`]: `not_project_admin` for a Member or Viewer,
                invisible to a non-member.
        """
        pid = as_uuid(project_id, "project_id")
        with self._manager(principal, pid, "ci_access.read") as (cursor, role):
            self.store.expire(cursor, pid)
            requests = self.store.for_project(cursor, pid)
            platforms = cursor.execute(
                "SELECT p.id, p.slug, p.display_name FROM hpc_platforms p "
                "JOIN hpc_platform_project_grants g ON g.platform_id = p.id "
                "WHERE g.project_id = %s AND p.status = 'active' ORDER BY p.slug",
                (pid,),
            ).fetchall()
            return CIProjectView(
                pid,
                role,
                self.settings,
                requests,
                platforms,
                self._access(cursor, requests),
                self._names(
                    cursor,
                    [u for r in requests for u in (r.requested_by_user_id, r.decided_by_user_id)],
                    members_of=pid,
                ),
                ServicePrincipalStore.project_principals(cursor, pid),
            )

    def set_session_limit(
        self,
        principal: Principal,
        project_id: UUID | str,
        service_principal_id: UUID | str,
        max_active_sessions: object,
        reason: str | None = None,
    ) -> ProjectPrincipal:
        """
        Sets how many service sessions one of the Project's principals may hold at
        once, from the next exchange. No live session ends.

        Raises:
            [`authz.AccessDeniedError`]: For anyone but an Owner or Admin.
            [`db.ServicePrincipalNotFoundError`]: If the Project has no such principal.
            [`db.ServicePrincipalError`]: If it also acts in another Project.
            `ValueError`: For a value that is no integer or is out of bounds.
        """
        pid = as_uuid(project_id, "project_id")
        spid = as_uuid(service_principal_id, "service_principal_id")
        why = require_reason(reason) if reason else None
        with self._manager(
            principal,
            pid,
            "service_principal.limits_change",
            {"service_principal_id": str(spid)},
        ) as (cursor, _):
            # Checked after the role, so a refused caller learns nothing about bounds.
            if not isinstance(max_active_sessions, int) or isinstance(max_active_sessions, bool):
                raise ValueError("max_active_sessions must be a whole number")  # noqa: TRY004
            changed = self.store.principals.set_session_limit_in(
                cursor,
                pid,
                spid,
                max_active_sessions,
                ceiling=self.settings.session_limit_max,
                user_id=principal.user_id,
                reason=why,
            )
        logger.info(
            "Service principal session limit set id=%s project_id=%s max_active_sessions=%d",
            spid,
            pid,
            changed.principal.max_active_sessions,
        )
        return changed

    def lookup(
        self, principal: Principal, project_id: UUID | str, repository: object
    ) -> tuple[RepositoryIds | None, str]:
        """
        GitHub's IDs for a repository, for the request form, and the `gh api`
        command. Only a Project manager may ask, so the listener is no open proxy.
        """
        pid = as_uuid(project_id, "project_id")
        if not isinstance(repository, str):
            raise TypeError("repository must be a string")
        validate_repository(repository, "0", "0")
        with self._manager(principal, pid, "ci_access.lookup"):
            pass
        found = self.lookup_service.lookup(repository) if self.lookup_service else None
        return found, gh_command(repository)

    def request(self, principal: Principal, project_id: UUID | str, body: dict) -> CIAccessRequest:
        """
        Records a pending request for the Project. It grants nothing.

        `body` holds `repository`, `repository_id` and `repository_owner_id`
        (both may be empty when GitHub can say), `ref`, `workflow`, `events`,
        `capabilities`, `platform` (a granted Platform's ID, for `run.*`) and an
        optional `note`.

        Raises:
            [`authz.AccessDeniedError`]: For anyone but an Owner or Admin.
            [`authz.CIAccessDisabledError`]: When the deployment can't make it effective.
            [`authz.GitHubIdsRequiredError`]: No IDs given and GitHub can't say.
            [`authz.GitHubIdMismatchError`]: GitHub disagrees with the given IDs.
            `ValueError`: For a value `nest-db service-principal` would refuse.
        """
        pid = as_uuid(project_id, "project_id")
        with self._manager(principal, pid, "ci_access.request"):
            pass
        self._require_enabled(principal, "ci_access.request", pid)
        audience = self.settings.audience
        assert audience is not None
        repository = body.get("repository")
        given_id = body.get("repository_id") or ""
        given_owner = body.get("repository_owner_id") or ""
        if not isinstance(repository, str):
            raise TypeError("repository must be owner/name")
        if not isinstance(given_id, str) or not isinstance(given_owner, str):
            raise TypeError("repository IDs must be strings of digits")
        validate_repository(repository, "0", "0")
        found = self.lookup_service.lookup(repository) if self.lookup_service else None
        repository_id, owner_id = given_id.strip(), given_owner.strip()
        if found is not None:
            if found.full_name.lower() != repository.lower():
                raise GitHubIdMismatchError(
                    f"GitHub knows this repository as {found.full_name}: request that name"
                )
            if (repository_id and repository_id != found.repository_id) or (
                owner_id and owner_id != found.repository_owner_id
            ):
                raise GitHubIdMismatchError(
                    "The IDs given are not the ones GitHub has for this repository"
                )
            repository, repository_id, owner_id = (
                found.full_name,
                found.repository_id,
                found.repository_owner_id,
            )
        elif not repository_id or not owner_id:
            raise GitHubIdsRequiredError(repository)
        platform = body.get("platform")
        if platform is not None and not isinstance(platform, str):
            raise ValueError("platform must be a Platform ID")
        note = body.get("note")
        if note is not None and not isinstance(note, str):
            raise ValueError("note must be a string")
        spec = validate_request(
            audience=audience,
            repository=repository,
            repository_id=repository_id,
            repository_owner_id=owner_id,
            ref=body.get("ref"),  # ty: ignore[invalid-argument-type]
            workflow=body.get("workflow"),  # ty: ignore[invalid-argument-type]
            event_names=_strings(body.get("events"), "events"),
            capabilities=_strings(body.get("capabilities"), "capabilities"),
            platform_id=as_uuid(platform, "platform") if platform else None,
            note=note or None,
        )
        with self._manager(principal, pid, "ci_access.request") as (cursor, _):
            created = self.store.create(cursor, pid, principal.user_id, spec)
        logger.info("CI access requested request_id=%s project_id=%s", created.id, pid)
        return created

    def detail(
        self, principal: Principal, project_id: UUID | str, request_id: UUID | str
    ) -> tuple[CIAccessRequest, str | None, list[dict[str, Any]], list[dict[str, Any]]]:
        """
        One of the Project's requests, its access state once approved (see
        `_access`), and the principal's latest token exchanges and its
        Executions in this Project.
        """
        pid = as_uuid(project_id, "project_id")
        rid = as_uuid(request_id, "request_id")
        with self._manager(principal, pid, "ci_access.read") as (cursor, _):
            self.store.expire(cursor, pid)
            found = self.store.get(cursor, rid, project_id=pid)
            if found.service_principal_id is None:
                return found, None, [], []
            status = self._access(cursor, [found]).get(found.id)
            return (
                found,
                status,
                self.store.exchanges(cursor, found.service_principal_id),
                self.store.executions(cursor, pid, found.service_principal_id),
            )

    def withdraw(
        self, principal: Principal, project_id: UUID | str, request_id: UUID | str
    ) -> CIAccessRequest:
        """Withdraws one of the Project's pending requests."""
        pid = as_uuid(project_id, "project_id")
        rid = as_uuid(request_id, "request_id")
        with self._manager(principal, pid, "ci_access.withdraw") as (cursor, _):
            self.store.expire(cursor, pid)
            found = self.store.get(cursor, rid, project_id=pid, lock=True)
            return self.store.withdraw(cursor, found, principal.user_id)

    def revoke(
        self,
        principal: Principal,
        project_id: UUID | str,
        request_id: UUID | str,
        reason: str | None = None,
    ) -> CIAccessRequest:
        """
        Revokes one of the Project's approved requests: its grant on this
        Project, and its service principal only when that holds no other active
        grant. A Project's manager never takes away authority an operator gave
        the same principal in another Project; revoking it everywhere is
        `admin_revoke`'s. Taking access away needs no platform administrator.
        """
        pid = as_uuid(project_id, "project_id")
        rid = as_uuid(request_id, "request_id")
        why = require_reason(reason) if reason else None
        with self._manager(principal, pid, "ci_access.revoke") as (cursor, _):
            found = self.store.get(cursor, rid, project_id=pid, lock=True)
            revoked = self.store.revoke(
                cursor, found, principal.user_id, why, whole_principal=False
            )
        logger.info("CI access revoked request_id=%s project_id=%s", rid, pid)
        return revoked

    # Platform administration ---------------------------------------------------

    def admin_list(
        self, principal: Principal, *, status: str | None = "pending", limit: int = 50
    ) -> tuple[
        list[CIAccessRequest], dict[UUID, str], dict[UUID, str], dict[UUID, str], dict[UUID, str]
    ]:
        """
        Requests across Projects, with Project names, people's names, each
        request's access state (see `_access`) and Platform names.
        """
        with self._platform_admin(principal, "admin.ci_access.read") as cursor:
            self.store.expire(cursor)
            requests = self.store.listing(cursor, status=status, limit=limit)
            projects = {
                row["id"]: row["name"]
                for row in cursor.execute(
                    "SELECT id, name FROM projects WHERE id = ANY(%s)",
                    ([r.project_id for r in requests],),
                ).fetchall()
            }
            names = self._names(
                cursor,
                [
                    u
                    for r in requests
                    for u in (r.requested_by_user_id, r.decided_by_user_id, r.revoked_by_user_id)
                ],
            )
            platforms = {
                row["id"]: row["display_name"]
                for row in cursor.execute(
                    "SELECT id, display_name FROM hpc_platforms WHERE id = ANY(%s::uuid[])",
                    ([r.platform_id for r in requests if r.platform_id],),
                ).fetchall()
            }
            return (
                requests,
                projects,
                names,
                self._access(cursor, requests),
                platforms,
            )

    def admin_get(self, principal: Principal, request_id: UUID | str) -> CIAccessRequest:
        """One request, for a platform administrator."""
        rid = as_uuid(request_id, "request_id")
        with self._platform_admin(principal, "admin.ci_access.read") as cursor:
            self.store.expire(cursor)
            return self.store.get(cursor, rid)

    def approve(self, principal: Principal, request_id: UUID | str, reason: object) -> CIApproval:
        """
        Approves a pending request: one transaction creates its service principal,
        trust policy and grant, as `nest-db service-principal` would.

        Raises:
            [`authz.AccessDeniedError`]: `platform_admin_required` or `browser_only`.
            [`authz.CIAccessDisabledError`]: When the deployment can't make it effective.
            [`db.CIAccessStateError`]: If it is not pending, or has expired.
            [`db.ServicePrincipalError`]: If the schema refuses a write.
        """
        rid = as_uuid(request_id, "request_id")
        why = require_reason(reason if isinstance(reason, str) else None)
        details: dict[str, object] = {"request_id": str(rid)}
        with self._platform_admin(principal, "ci_access.approve", details):
            pass
        self._require_enabled(principal, "ci_access.approve", None)
        audience = self.settings.audience
        assert audience is not None
        try:
            with self._platform_admin(principal, "ci_access.approve", details) as cursor:
                found = self.store.get(cursor, rid, lock=True)
                approval = self.store.approve(
                    cursor, found, principal.user_id, why, audience=audience
                )
        except DatabaseError as exc:
            raise change_refusal(exc) from None
        logger.info(
            "CI access approved request_id=%s service_principal_id=%s",
            rid,
            approval.principal.id,
        )
        return approval

    def reject(
        self, principal: Principal, request_id: UUID | str, reason: object
    ) -> CIAccessRequest:
        """Rejects a pending request, naming a reason."""
        rid = as_uuid(request_id, "request_id")
        why = require_reason(reason if isinstance(reason, str) else None)
        with self._platform_admin(
            principal, "ci_access.reject", {"request_id": str(rid)}
        ) as cursor:
            self.store.expire(cursor)
            found = self.store.get(cursor, rid, lock=True)
            return self.store.reject(cursor, found, principal.user_id, why)

    def admin_revoke(
        self, principal: Principal, request_id: UUID | str, reason: object
    ) -> CIAccessRequest:
        """
        Revokes an approved request and its whole service principal, with every
        policy, grant and session it holds, naming a reason.
        """
        rid = as_uuid(request_id, "request_id")
        why = require_reason(reason if isinstance(reason, str) else None)
        with self._platform_admin(
            principal, "ci_access.revoke", {"request_id": str(rid)}
        ) as cursor:
            found = self.store.get(cursor, rid, lock=True)
            revoked = self.store.revoke(cursor, found, principal.user_id, why, whole_principal=True)
        logger.info("CI access revoked request_id=%s", rid)
        return revoked
