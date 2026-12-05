"""
The privileged management API's service: platform administration through Nest (G03).

[`authz.AdminService`] is the one enforcement point for operations only an active
`platform_admin` may perform: the User directory, creating Projects with an
explicit Owner, Platform grants, Slurm account links, Provider approvals and audit
readback, and granting or revoking `platform_admin` for another User. Every call:

- needs a **browser** session (`browser_only` otherwise): no CLI scope grants
  platform administration;
- reads the caller's `platform_admin` role from the database in the same
  transaction as the change, share-locked, so a revoked or disabled administrator
  is refused from the next request on and a concurrent revocation cannot slip in
  between check and change (`platform_admin_required` otherwise);
- names the administrator as actor and requires a reason for every change, which
  the database's audit triggers record together with the PostgreSQL role.

Granting and revoking `platform_admin` adds a narrower policy on top (see
[`authz.AdminService.grant_platform_admin`]): never one's own role, never to a
disabled or missing User, and never removing the last active administrator.
Role changes through Nest serialize on one transaction-scoped lock, so
concurrent opposite revocations end with one of them refused, never with no
administrator; the operator CLI (`nest-db admin grant|revoke`) stays the recovery
path and is not subject to this policy.

Every refusal is recorded in the security audit log. Being a `platform_admin`
grants no Project role, Platform, Slurm account, Provider approval or HPC
identity: creating a Project for someone else does not make the administrator a
member, and an approval made here is one of three independent checks a
submission needs (see *Onboard a Project*).

Registering Platforms, login nodes and Slurm accounts, and every other operation
not listed here, stays with the audited operator CLI (`nest-db`).
"""

from __future__ import annotations

from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg

from .._logging import get_logger
from ..audit import AuditLog, SecurityAuditEvent
from ..db._transaction import as_uuid, audit_context, transaction
from ..db.accounts import ProjectAccountLink, SlurmAccount, SlurmAccountStore
from ..db.approvals import ProviderApproval, ProviderApprovalStore, normalize_provider
from ..db.bootstrap import AuditEvent, audit_events
from ..db.connection import Database
from ..db.identity import IdentityStore, UserNotActiveError
from ..db.platforms import Platform, PlatformStore
from ..db.projects import (
    Project,
    ProjectNotFoundError,
    ProjectStore,
    UserNotFoundError,
    like_pattern,
)
from .policy import Decision, Principal
from .service import (
    AccessDeniedError,
    Authorizer,
    ProjectService,
    is_platform_admin,
    require_reason,
)

logger = get_logger("nest.authz.admin")

__all__ = [
    "AdminService",
    "DirectoryUser",
    "LastPlatformAdminError",
    "Page",
    "PlatformRoleChange",
    "ProjectAccess",
    "ProjectMember",
    "ProjectSummary",
    "ProviderPolicy",
    "UserMembership",
]

MAX_PAGE = 200
"""Largest page the directory and listings return."""

MIN_SEARCH = 2
"""Fewest non-space characters a directory search (`q`) takes."""

ROLE_CHANGE_LOCK = 0x6E657374_726F6C65  # "nestrole"
"""The transaction-scoped advisory lock every platform role change through Nest takes
first, before the caller's authority is read, so those changes run one at a time."""

_ACTIVE_ADMINS_QUERY = (
    "SELECT r.user_id FROM platform_role_assignments r "
    "JOIN users u ON u.id = r.user_id AND u.status = 'active' "
    "WHERE r.role = 'platform_admin' FOR UPDATE OF r FOR SHARE OF u"
)


class LastPlatformAdminError(Exception):
    """The change would leave no active `platform_admin`. Nothing was changed."""


_USER_COLUMNS = (
    "u.id, u.display_name, u.email, u.status, u.created_at, u.disabled_at, "
    "COALESCE(array_agg(r.role ORDER BY r.role) FILTER (WHERE r.role IS NOT NULL), "
    "'{}'::text[]) AS platform_roles"
)


@dataclass(frozen=True)
class DirectoryUser:
    """
    One User in the administrator's directory. Minimal on purpose: no identity
    subject, session, token or credential is ever included.

    Attributes:
        id (`UUID`): The User ID.
        display_name (`str | None`): Name for display.
        email (`str | None`): Last verified address seen. Informational; it never
            identifies a User by itself.
        status (`str`): `active` or `disabled`.
        created_at (`datetime`): When the User first signed in.
        disabled_at (`datetime | None`): When the User was disabled.
        platform_roles (`tuple[str, ...]`): Assigned platform roles, effective
            only while the User is active.
    """

    id: UUID
    display_name: str | None
    email: str | None
    status: str
    created_at: datetime
    disabled_at: datetime | None
    platform_roles: tuple[str, ...]


@dataclass(frozen=True)
class PlatformRoleChange:
    """
    The result of granting or revoking `platform_admin` through Nest.

    Attributes:
        changed (`bool`): `False` when the User already had (grant) or did not
            have (revoke) the role: nothing was written or audited.
        user (`DirectoryUser`): The User as stored after the change, read in the
            same transaction.
    """

    changed: bool
    user: DirectoryUser


@dataclass(frozen=True)
class Page[T]:
    """
    One page of a listing.

    Attributes:
        items (`list`): The page.
        next_after (`str | None`): The cursor for the next page, `None` on the last.
    """

    items: list[T]
    next_after: str | None


@dataclass(frozen=True)
class ProviderPolicy:
    """
    Where the serving Controller takes Provider approvals from, so an
    administrator never mistakes a database change for an effective one.

    Attributes:
        source (`str`): `NEST_PROVIDER_APPROVALS`: `database` (approvals and
            revocations recorded here decide) or `environment`
            (`NEST_PROVIDER_ALLOWED_PROJECTS` decides what is approved; recorded
            revocations still refuse new submissions, recorded approvals do
            nothing until the cutover).
        provider (`str | None`): The Provider key this Controller checks.
    """

    source: str
    provider: str | None

    @property
    def approvals_effective(self) -> bool:
        """Whether an approval recorded in the database lets Runs through here."""
        return self.source == "database"


@dataclass(frozen=True)
class ProjectMember:
    """
    A Project member as administration lists them: who, and their role.

    Attributes:
        user_id (`UUID`): The User.
        display_name (`str | None`): Name for display.
        email (`str | None`): Last verified address seen.
        role (`str`): Their Project role.
        created_at (`datetime`): When they joined.
    """

    user_id: UUID
    display_name: str | None
    email: str | None
    role: str
    created_at: datetime


@dataclass(frozen=True)
class UserMembership:
    """
    One of a User's live Projects, with the User's role in it.

    Attributes:
        project ([`db.Project`]): The Project.
        role (`str`): The User's role.
        created_at (`datetime`): When the User joined it.
    """

    project: Project
    role: str
    created_at: datetime


@dataclass(frozen=True)
class ProjectSummary:
    """
    What the administrator's Project list shows beside each Project.

    Attributes:
        owner (`DirectoryUser | None`): Its Owner; `None` only if the Owner's User
            row is gone.
        member_count (`int`): How many members it has, the Owner included.
    """

    owner: DirectoryUser | None
    member_count: int


@dataclass(frozen=True)
class ProjectAccess:
    """
    Readback of everything that lets a Project's members compute, each granted
    independently.

    Attributes:
        project ([`db.Project`]): The Project.
        platforms (`list[db.Platform]`): Platforms granted to it.
        accounts (`list[db.ProjectAccountLink]`): Slurm accounts linked to it, on
            those Platforms.
        approvals (`list[db.ProviderApproval]`): Its Provider approval records,
            approved or revoked.
        members (`list[ProjectMember]`): Its members, Owner first.
    """

    project: Project
    platforms: list[Platform]
    accounts: list[ProjectAccountLink]
    approvals: list[ProviderApproval]
    members: list[ProjectMember] = field(default_factory=list)


def _limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE:
        raise ValueError(f"limit must be between 1 and {MAX_PAGE}")
    return limit


def _search(search: str | None, fewest: int) -> str | None:
    # The listings' one rule for `q`: absent filters nothing, anything else needs `fewest`
    # characters other than spaces, so a search of only spaces is refused, not empty.
    term = search.strip().lower() if search is not None else None
    if term is not None and len(term.replace(" ", "")) < fewest:
        raise ValueError(f"search needs at least {fewest} non-space characters")
    return term


def _reason(reason: str | None) -> str:
    return require_reason(reason)


class AdminService:
    """
    Platform administration through Nest. See the module documentation.

    Args:
        database ([`db.Database`]): Open database.
        projects ([`authz.ProjectService`], *optional*): Used to create Projects.
            Defaults to one on `database`.
        audit ([`audit.AuditLog`], *optional*): Where refusals are recorded.
            Defaults to one on `database`.
        policy ([`authz.ProviderPolicy`], *optional*): The serving Controller's
            Provider approval source, reported with every approval readback and
            change. `None` when it is not known, such as outside the Controller.
    """

    def __init__(
        self,
        database: Database,
        projects: ProjectService | None = None,
        audit: AuditLog | None = None,
        policy: ProviderPolicy | None = None,
    ):
        self.database = database
        self.policy = policy
        self.audit = audit or AuditLog(database)
        self.authorizer = (
            projects.authorizer if projects else Authorizer(database, None, self.audit)
        )
        self.projects = projects or ProjectService(database, self.authorizer)
        self.platforms = PlatformStore(database)
        self.accounts = SlurmAccountStore(database)
        self.approvals = ProviderApprovalStore(database)
        self.project_store = ProjectStore(database)
        self.identities = IdentityStore(database)

    # Authorization -------------------------------------------------------------

    def _deny(
        self,
        principal: Principal,
        action: str,
        reason: str,
        project_id: UUID | None = None,
        details: dict[str, object] | None = None,
    ) -> AccessDeniedError:
        self.authorizer.denied(principal, action, project_id, reason, details)
        return AccessDeniedError(action, Decision(False, reason))

    @contextmanager
    def _admin(
        self,
        principal: Principal,
        action: str,
        what: str,
        *,
        project_id: UUID | None = None,
        details: dict[str, object] | None = None,
    ) -> Generator[psycopg.Connection]:
        """
        Runs the block in one transaction, only if the caller is an active
        `platform_admin` through a browser session, checked in that transaction.
        """
        if principal.session_kind != "browser":
            raise self._deny(principal, action, "browser_only", project_id, details)
        allowed = False
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, what) as cursor,
        ):
            if is_platform_admin(cursor, principal.user_id):
                allowed = True
                yield conn
        if not allowed:
            raise self._deny(principal, action, "platform_admin_required", project_id, details)

    def _read(self, principal: Principal, action: str, what: str) -> None:
        with self._admin(principal, action, what):
            pass

    # Users -------------------------------------------------------------------

    def list_users(
        self,
        principal: Principal,
        *,
        limit: int = 50,
        after: UUID | str | None = None,
        email: str | None = None,
        search: str | None = None,
    ) -> Page[DirectoryUser]:
        """
        The User directory, oldest first. `email` keeps only Users whose last
        verified address matches, ignoring case; `search` only those whose name or
        address contains it, ignoring case, for finding a person without their ID.

        Raises:
            `ValueError`: If `search` has fewer than [`authz.MIN_SEARCH`]
                non-space characters.
        """
        limit = _limit(limit)
        cursor_id = as_uuid(after, "after") if after else None
        wanted = email.strip().lower() if email else None
        term = _search(search, MIN_SEARCH)
        with (
            self._admin(principal, "admin.user.list", "list Users") as conn,
            transaction(self.database, conn, "list Users") as cursor,
        ):
            rows = cursor.execute(
                f"SELECT {_USER_COLUMNS} FROM users u "
                "LEFT JOIN platform_role_assignments r ON r.user_id = u.id "
                "WHERE (%(after)s::uuid IS NULL OR (u.created_at, u.id) > "
                "       (SELECT created_at, id FROM users WHERE id = %(after)s)) "
                "AND (%(email)s::text IS NULL OR lower(u.email) = %(email)s) "
                "AND (%(term)s::text IS NULL "
                "     OR lower(coalesce(u.display_name, '')) LIKE %(like)s ESCAPE '\\' "
                "     OR lower(coalesce(u.email, '')) LIKE %(like)s ESCAPE '\\') "
                "GROUP BY u.id ORDER BY u.created_at, u.id LIMIT %(limit)s",
                {
                    "after": cursor_id,
                    "email": wanted,
                    "term": term,
                    "like": like_pattern(term) if term else None,
                    "limit": limit + 1,
                },
            ).fetchall()
        users = [self._user(row) for row in rows[:limit]]
        return Page(users, str(users[-1].id) if len(rows) > limit else None)

    def get_user(self, principal: Principal, user_id: UUID | str) -> DirectoryUser:
        """
        One User of the directory.

        Raises:
            `LookupError`: If there is no such User.
        """
        uid = as_uuid(user_id, "user_id")
        with (
            self._admin(principal, "admin.user.read", "read a User") as conn,
            transaction(self.database, conn, "read a User") as cursor,
        ):
            row = cursor.execute(
                f"SELECT {_USER_COLUMNS} FROM users u "
                "LEFT JOIN platform_role_assignments r ON r.user_id = u.id "
                "WHERE u.id = %s GROUP BY u.id",
                (uid,),
            ).fetchone()
        if row is None:
            raise LookupError("No such User")
        return self._user(row)

    def user_memberships(self, principal: Principal, user_id: UUID | str) -> list[UserMembership]:
        """
        A User's live Projects and their role in each, oldest membership first.

        Raises:
            `LookupError`: If there is no such User.
        """
        uid = as_uuid(user_id, "user_id")
        with (
            self._admin(principal, "admin.user.read", "read a User's Projects") as conn,
            transaction(self.database, conn, "read a User's Projects") as cursor,
        ):
            if cursor.execute("SELECT 1 FROM users WHERE id = %s", (uid,)).fetchone() is None:
                raise LookupError("No such User")
            # One query in the same transaction: each Project read with its membership.
            rows = self.project_store.user_memberships(uid, conn=conn)
        return [UserMembership(project, role, joined) for project, role, joined in rows]

    def grant_platform_admin(
        self, principal: Principal, user_id: UUID | str, *, reason: str | None
    ) -> PlatformRoleChange:
        """
        Makes another active User a `platform_admin`, effective at their next request.

        The caller's own authority is read in the changing transaction, after the
        role-change lock, so a caller revoked or disabled meanwhile is refused. The
        grant is recorded in the platform audit log with the caller as actor, and
        the reason; no operator name is recorded for a change made through Nest.
        It grants no Project role, Platform, Slurm account, Provider approval,
        HPC identity or service principal authority, and ends no session.

        Returns:
            [`authz.PlatformRoleChange`]: `changed` is `False` when they already
            were one.

        Raises:
            [`authz.AccessDeniedError`]: `browser_only`,
                `platform_admin_required`, or `self_role_change` when `user_id`
                is the caller.
            [`db.UserNotFoundError`]: If there is no such User.
            [`db.UserNotActiveError`]: If the User is disabled.
            `ValueError`: If the reason is missing, blank or too long.
        """
        return self._change_platform_admin(principal, user_id, grant=True, reason=reason)

    def revoke_platform_admin(
        self, principal: Principal, user_id: UUID | str, *, reason: str | None
    ) -> PlatformRoleChange:
        """
        Removes another User's `platform_admin`, effective at their next request.

        Their sessions are not ended: every privileged request reads the role
        again, so the next one is refused. Revoking never reopens the one-time
        bootstrap. Revoking a disabled User's dormant assignment is allowed.

        Returns:
            [`authz.PlatformRoleChange`]: `changed` is `False` when they were not one.

        Raises:
            [`authz.AccessDeniedError`]: As for
                [`authz.AdminService.grant_platform_admin`].
            [`authz.LastPlatformAdminError`]: If no other active `platform_admin`
                would remain.
            [`db.UserNotFoundError`]: If there is no such User.
            `ValueError`: If the reason is missing, blank or too long.
        """
        return self._change_platform_admin(principal, user_id, grant=False, reason=reason)

    def _change_platform_admin(
        self, principal: Principal, user_id: UUID | str, *, grant: bool, reason: str | None
    ) -> PlatformRoleChange:
        uid = as_uuid(user_id, "user_id")
        action = "admin.platform_role." + ("grant" if grant else "revoke")
        details: dict[str, object] = {"role": "platform_admin"}
        if principal.session_kind != "browser":
            raise self._deny(principal, action, "browser_only", details=details)
        refused: str | None = None
        changed = False
        row: dict[str, Any] | None = None
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "change a platform role") as cursor,
        ):
            # First: every web role change waits here for the one in progress, so its
            # authority check below sees that change committed.
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", (ROLE_CHANGE_LOCK,))
            if not is_platform_admin(cursor, principal.user_id):
                refused = "platform_admin_required"
            elif uid == principal.user_id:
                refused = "self_role_change"
            if refused is None:
                # The reason is checked only for an authorized caller, as elsewhere.
                why = _reason(reason)
                target = cursor.execute(
                    "SELECT status FROM users WHERE id = %s FOR SHARE", (uid,)
                ).fetchone()
                if target is None:
                    raise UserNotFoundError("No such User")
                if grant:
                    if target["status"] != "active":
                        raise UserNotActiveError(
                            "A disabled User cannot be granted a platform role"
                        )
                    changed = self.identities.grant_platform_role(
                        uid, granted_by_user_id=principal.user_id, reason=why, conn=conn
                    )
                else:
                    # The caller is one, so this holds by construction; checked anyway,
                    # with every active administrator locked, so no change elsewhere
                    # (the operator CLI included) can make it false before commit.
                    admins = {a["user_id"] for a in cursor.execute(_ACTIVE_ADMINS_QUERY).fetchall()}
                    if not admins - {uid}:
                        raise LastPlatformAdminError(
                            "At least one active platform administrator must remain"
                        )
                    changed = self.identities.revoke_platform_role(
                        uid, revoked_by_user_id=principal.user_id, reason=why, conn=conn
                    )
                if changed:
                    # The same change in the hash-chained security audit log, so the
                    # User's activity shows it; the platform audit log row is the
                    # trigger's (migration 0005), in this transaction too.
                    with audit_context(cursor, actor_user_id=principal.user_id, reason=why):
                        cursor.execute(
                            "SELECT nest_security_audit(%s, p_target => %s, "
                            "p_resource_type => 'platform_role', "
                            "p_resource_id => 'platform_admin')",
                            (action, uid),
                        )
                row = cursor.execute(
                    f"SELECT {_USER_COLUMNS} FROM users u "
                    "LEFT JOIN platform_role_assignments r ON r.user_id = u.id "
                    "WHERE u.id = %s GROUP BY u.id",
                    (uid,),
                ).fetchone()
        if refused is not None:
            raise self._deny(principal, action, refused, details={**details, "target": str(uid)})
        if changed:
            logger.info(
                "Platform role %s user_id=%s role=platform_admin actor_user_id=%s",
                "granted" if grant else "revoked",
                uid,
                principal.user_id,
            )
        assert row is not None
        return PlatformRoleChange(changed, self._user(row))

    def platform_role_history(
        self, principal: Principal, user_id: UUID | str, *, limit: int = 20
    ) -> list[AuditEvent]:
        """
        The platform audit log's entries about a User, newest first: who granted or
        revoked their platform role, when and why, whether through Nest (an actor
        User) or the operator CLI (an operator name and database role).

        Raises:
            `LookupError`: If there is no such User.
        """
        uid = as_uuid(user_id, "user_id")
        limit = _limit(limit)
        with (
            self._admin(principal, "admin.user.read", "read a User's role history") as conn,
            transaction(self.database, conn, "read a User's role history") as cursor,
        ):
            if cursor.execute("SELECT 1 FROM users WHERE id = %s", (uid,)).fetchone() is None:
                raise LookupError("No such User")
        return audit_events(self.database, target_user_id=uid, limit=limit)

    @staticmethod
    def _user(row: dict[str, Any]) -> DirectoryUser:
        return DirectoryUser(
            id=row["id"],
            display_name=row["display_name"],
            email=row["email"],
            status=row["status"],
            created_at=row["created_at"],
            disabled_at=row["disabled_at"],
            platform_roles=tuple(row["platform_roles"]),
        )

    # Projects ----------------------------------------------------------------

    def list_projects(
        self,
        principal: Principal,
        *,
        limit: int = 50,
        after: UUID | str | None = None,
        include_deleted: bool = False,
        search: str | None = None,
    ) -> Page[Project]:
        """
        Every Project, oldest first, whether or not the caller is a member.
        `search` keeps those whose name contains it (ignoring case) or whose ID
        starts with it.

        Raises:
            `ValueError`: If `search` has no character other than spaces.
        """
        limit = _limit(limit)
        self._read(principal, "admin.project.list", "list Projects")
        term = _search(search, 1)
        rows = self.project_store.list_projects(
            limit=limit + 1, after=after, include_deleted=include_deleted, search=term
        )
        items = rows[:limit]
        return Page(items, str(items[-1].id) if len(rows) > limit else None)

    def project_summaries(
        self, principal: Principal, projects: Iterable[Project]
    ) -> dict[UUID, ProjectSummary]:
        """
        The Owner and member count of each Project, read together in one query, for
        a page of [`authz.AdminService.list_projects`].
        """
        by_id = {p.id: p for p in projects}
        with (
            self._admin(principal, "admin.project.list", "summarize Projects") as conn,
            transaction(self.database, conn, "summarize Projects") as cursor,
        ):
            counts = {
                row["project_id"]: row["n"]
                for row in cursor.execute(
                    "SELECT project_id, count(*) AS n FROM project_memberships "
                    "WHERE project_id = ANY(%s) GROUP BY project_id",
                    (list(by_id),),
                ).fetchall()
            }
            owners = {
                row["id"]: self._user(row)
                for row in cursor.execute(
                    f"SELECT {_USER_COLUMNS} FROM users u "
                    "LEFT JOIN platform_role_assignments r ON r.user_id = u.id "
                    "WHERE u.id = ANY(%s) GROUP BY u.id",
                    (list({p.owner_user_id for p in by_id.values()}),),
                ).fetchall()
            }
        return {
            pid: ProjectSummary(owners.get(p.owner_user_id), counts.get(pid, 0))
            for pid, p in by_id.items()
        }

    def create_project(
        self,
        principal: Principal,
        name: str,
        *,
        owner_user_id: UUID | str | None = None,
        organization_id: UUID | str | None = None,
        reason: str | None,
    ) -> Project:
        """
        Creates a Project with an explicit first Owner, atomically (see
        [`authz.ProjectService.create_project`]). The Owner defaults to the caller.
        """
        # The reason is checked by ProjectService, after the caller is authorized.
        return self.projects.create_project(
            principal,
            name,
            owner_user_id=owner_user_id,
            organization_id=organization_id,
            reason=reason,
        )

    def project_access(self, principal: Principal, project_id: UUID | str) -> ProjectAccess:
        """
        The Project's Platform grants, Slurm account links and Provider approvals.

        Raises:
            [`db.ProjectNotFoundError`]: If there is no such Project.
        """
        pid = as_uuid(project_id, "project_id")
        self._read(principal, "admin.project.read", "read a Project's access")
        project = self.project_store.get_project(pid, include_deleted=True)
        if project is None:
            raise ProjectNotFoundError("No such Project")
        platforms = [
            platform
            for platform in self.platforms.list_platforms()
            if pid in self.platforms.granted_projects(platform.id)
        ]
        links: list[ProjectAccountLink] = []
        for platform in platforms:
            links.extend(self.accounts.mapping(pid, platform.id).links)
        approvals = self.approvals.list_approvals(project_id=pid, limit=1000)
        with transaction(self.database, None, "list a Project's members") as cursor:
            rows = cursor.execute(
                "SELECT m.user_id, u.display_name, u.email, m.role, m.created_at "
                "FROM project_memberships m JOIN users u ON u.id = m.user_id "
                "WHERE m.project_id = %s "
                "ORDER BY m.role <> 'owner', m.created_at, m.user_id",
                (pid,),
            ).fetchall()
        members = [ProjectMember(**row) for row in rows]
        return ProjectAccess(project, platforms, links, approvals, members)

    # Platforms and Slurm accounts --------------------------------------------

    def list_platforms(self, principal: Principal) -> list[Platform]:
        """Every Platform in the catalog, including disabled ones."""
        self._read(principal, "admin.platform.list", "list Platforms")
        return self.platforms.list_platforms()

    def list_accounts(self, principal: Principal, platform: UUID | str) -> list[SlurmAccount]:
        """
        A Platform's registered Slurm accounts.

        Raises:
            [`db.PlatformNotFoundError`]: If there is no such Platform.
        """
        self._read(principal, "admin.account.list", "list Slurm accounts")
        return self.accounts.list_accounts(platform)

    def grant_platform(
        self,
        principal: Principal,
        project_id: UUID | str,
        platform: UUID | str,
        *,
        reason: str | None,
    ) -> bool:
        """Grants the Project a Platform. Returns `False` when it already had it."""
        pid = as_uuid(project_id, "project_id")
        why = _reason(reason)
        with self._admin(
            principal, "admin.platform.grant", "grant a Platform", project_id=pid
        ) as conn:
            return self.platforms.grant_project(
                platform, pid, actor_user_id=principal.user_id, reason=why, conn=conn
            )

    def revoke_platform(
        self,
        principal: Principal,
        project_id: UUID | str,
        platform: UUID | str,
        *,
        reason: str | None,
    ) -> bool:
        """
        Withdraws the Project's Platform grant from the next submission on.
        Returns `False` when it had none.
        """
        pid = as_uuid(project_id, "project_id")
        why = _reason(reason)
        with self._admin(
            principal, "admin.platform.revoke", "revoke a Platform grant", project_id=pid
        ) as conn:
            return self.platforms.revoke_project(
                platform, pid, actor_user_id=principal.user_id, reason=why, conn=conn
            )

    def link_account(
        self,
        principal: Principal,
        project_id: UUID | str,
        platform: UUID | str,
        account: str,
        *,
        modes: Iterable[str],
        default: bool = False,
        reason: str | None,
    ) -> ProjectAccountLink:
        """Links one of the Platform's registered Slurm accounts to the Project."""
        pid = as_uuid(project_id, "project_id")
        why = _reason(reason)
        with self._admin(
            principal, "admin.account.link", "link a Slurm account", project_id=pid
        ) as conn:
            return self.accounts.link_project(
                pid,
                platform,
                account,
                modes=modes,
                default=default,
                actor_user_id=principal.user_id,
                reason=why,
                conn=conn,
            )

    def unlink_account(
        self,
        principal: Principal,
        project_id: UUID | str,
        platform: UUID | str,
        account: str,
        *,
        reason: str | None,
    ) -> None:
        """Stops the Project charging a Slurm account."""
        pid = as_uuid(project_id, "project_id")
        why = _reason(reason)
        with self._admin(
            principal, "admin.account.unlink", "unlink a Slurm account", project_id=pid
        ) as conn:
            self.accounts.unlink_project(
                pid, platform, account, actor_user_id=principal.user_id, reason=why, conn=conn
            )

    # Provider approvals --------------------------------------------------------

    def provider_policy(self, principal: Principal) -> ProviderPolicy | None:
        """The serving Controller's Provider approval source, or `None` if unknown."""
        self._read(principal, "admin.provider.policy", "read the Provider policy")
        return self.policy

    def list_approvals(
        self,
        principal: Principal,
        *,
        provider: str | None = None,
        project_id: UUID | str | None = None,
        status: str | None = None,
        limit: int = 50,
        after: tuple[str, UUID] | None = None,
    ) -> Page[ProviderApproval]:
        """Provider approval records, ordered by Provider then Project."""
        limit = _limit(limit)
        self._read(principal, "admin.provider.list", "list Provider approvals")
        rows = self.approvals.list_approvals(
            provider=provider, project_id=project_id, status=status, limit=limit + 1, after=after
        )
        items = rows[:limit]
        cursor = f"{items[-1].provider}:{items[-1].project_id}" if len(rows) > limit else None
        return Page(items, cursor)

    def approve(
        self,
        principal: Principal,
        provider: str,
        project_id: UUID | str,
        *,
        reason: str | None,
    ) -> bool:
        """
        Approves the Project for the Provider, effective from the next submission
        on every Controller using `NEST_PROVIDER_APPROVALS=database`. Returns
        `False` when it was already approved.
        """
        key = normalize_provider(provider)
        pid = as_uuid(project_id, "project_id")
        why = _reason(reason)
        with self._admin(
            principal,
            "admin.provider.approve",
            "approve a Project for a Provider",
            project_id=pid,
            details={"provider": key},
        ) as conn:
            return self.approvals.approve(
                key, pid, actor_user_id=principal.user_id, reason=why, conn=conn
            )

    def revoke_approval(
        self,
        principal: Principal,
        provider: str,
        project_id: UUID | str,
        *,
        reason: str | None,
    ) -> bool:
        """
        Revokes the approval from the next submission on. Running jobs are not
        cancelled. Returns `False` when the Project was not approved.
        """
        key = normalize_provider(provider)
        pid = as_uuid(project_id, "project_id")
        why = _reason(reason)
        with self._admin(
            principal,
            "admin.provider.revoke",
            "revoke a Provider approval",
            project_id=pid,
            details={"provider": key},
        ) as conn:
            return self.approvals.revoke(
                key, pid, actor_user_id=principal.user_id, reason=why, conn=conn
            )

    # Audit -------------------------------------------------------------------

    def audit_events(
        self,
        principal: Principal,
        *,
        limit: int = 50,
        before_id: int | None = None,
        event: str | None = None,
        project_id: UUID | str | None = None,
        actor_user_id: UUID | str | None = None,
        target_user_id: UUID | str | None = None,
        changes: bool = False,
    ) -> Page[SecurityAuditEvent]:
        """The security audit log, newest first; with `changes`, changes only (no reads)."""
        limit = _limit(limit)
        pid = as_uuid(project_id, "project_id") if project_id else None
        actor = as_uuid(actor_user_id, "actor_user_id") if actor_user_id else None
        target = as_uuid(target_user_id, "target_user_id") if target_user_id else None
        self._read(principal, "admin.audit.read", "read the audit log")
        rows = self.audit.events(
            limit=limit + 1,
            before_id=before_id,
            event=event,
            project_id=pid,
            actor_user_id=actor,
            target_user_id=target,
            changes=changes,
        )
        items = rows[:limit]
        return Page(items, str(items[-1].id) if len(rows) > limit else None)
