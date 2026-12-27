"""
The privileged management API's service: platform administration through Nest (G03).

[`authz.AdminService`] is the one enforcement point for operations only an active
`platform_admin` may perform: the User directory, creating Projects with an
explicit Owner, Platform grants, Slurm account links, Provider approvals and audit
readback, granting or revoking `platform_admin` for another User, joining a
Project as time-limited support access ([`authz.AdminService.join_as_support`]),
and importing and editing the deployment's runtime settings
([`authz.AdminService.import_settings`], [`authz.AdminService.update_settings`]).
Every call:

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

Every authorization refusal (`browser_only`, `platform_admin_required`,
`self_role_change`, `self_deletion`) is recorded in the security audit log; a
validation or state refusal (unknown or inactive User, last administrator, a
blocked deletion, a bad reason) changes nothing and is not recorded. Runtime
settings writes are the exception: their refused actions (`invalid_settings`,
`version_conflict`, `not_imported`, `invalid_request`, `invalid_reason` and the
HTTP `cross_origin` guard) are also audited as `admin.settings.*` with outcome
`denied`. Being a `platform_admin`
grants no Project role, Platform, Slurm account, Provider approval or HPC
identity: creating a Project for someone else does not make the administrator a
member, and an approval made here is one of three independent checks a
submission needs (see *Onboard a Project*).

Registering Platforms, login nodes and Slurm accounts, and every other operation
not listed here, stays with the audited operator CLI (`nest-db`).
"""

from __future__ import annotations

from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from .._logging import get_logger
from ..audit import AuditLog, SecurityAuditEvent, redact_details
from ..db._transaction import as_uuid, audit_context, transaction
from ..db.accounts import ProjectAccountLink, SlurmAccount, SlurmAccountStore
from ..db.approvals import ProviderApproval, ProviderApprovalStore, normalize_provider
from ..db.bootstrap import AuditEvent, audit_events
from ..db.config_versions import (
    append_version,
    current_version,
    lock_section,
)
from ..db.connection import Database, DatabaseError
from ..db.executions import ExecutionRegistry, InterconnectResult
from ..db.identity import IdentityStore, UserNotActiveError
from ..db.platforms import Platform, PlatformNotFoundError, PlatformStore
from ..db.projects import (
    ASSIGNABLE_ROLES,
    LIVE_MEMBERSHIP,
    SUPPORT_DEFAULT_DURATION,
    SUPPORT_MAX_DURATION,
    Membership,
    Project,
    ProjectNotFoundError,
    ProjectStore,
    UserNotFoundError,
    like_pattern,
)
from ..db.scratch import ScratchIndex, StorageSummary
from ..mail import SUPPORT_ACCESS_KIND, EmailService, render_support_access
from ..runtime_settings import (
    DEPLOYMENT,
    SECTIONS,
    SettingsError,
    SettingsNotStoredError,
    SettingsValidationError,
    SettingsVersionConflictError,
    check_document,
    document_from_bootstrap,
    validate,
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
    "DeletionImpact",
    "DirectoryUser",
    "LastPlatformAdminError",
    "Page",
    "PlatformRoleChange",
    "ProjectAccess",
    "ProjectMember",
    "ProjectSummary",
    "ProviderPolicy",
    "SettingsChange",
    "SupportAccess",
    "UserDeletion",
    "UserDeletionBlockedError",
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


_DELETE_ATTEMPTS = 3
"""How many times a User deletion runs when PostgreSQL aborts it with a deadlock or a
serialization failure, which roll the whole transaction back."""

_RETRYABLE = frozenset({"40P01", "40001"})


class LastPlatformAdminError(Exception):
    """The change would leave no active `platform_admin`. Nothing was changed."""


class UserDeletionBlockedError(Exception):
    """
    The User cannot be deleted until something else changes first. Nothing was changed.

    Args:
        reason (`str`): `project_owner` (they own a live Project: transfer its
            ownership first), `last_project_admin` (no other active Owner or Admin
            would remain in a live Project) or `last_org_admin` (no other active
            `org_admin` would remain in an Organization).
        ids (`tuple[UUID, ...]`): The Projects or Organizations concerned.
    """

    def __init__(self, reason: str, ids: tuple[UUID, ...]):
        super().__init__(reason)
        self.reason = reason
        self.ids = ids


_USER_COLUMNS = (
    "u.id, u.display_name, u.email, u.status, u.created_at, u.disabled_at, u.deleted_at, "
    "COALESCE(array_agg(r.role ORDER BY r.role) FILTER (WHERE r.role IS NOT NULL), "
    "'{}'::text[]) AS platform_roles, "
    "(SELECT max(i.last_login_at) FROM user_identities i WHERE i.user_id = u.id) "
    "AS last_sign_in_at"
)


_SIGN_IN_KEY = (
    "COALESCE((SELECT max(i.last_login_at) FROM user_identities i WHERE i.user_id = u.id), "
    "'-infinity'::timestamptz)"
)
"""The directory's sort key by sign-in for the User row `u`: never signed in sorts earliest."""

_AFTER_SIGN_IN_KEY = (
    "(SELECT COALESCE(max(i.last_login_at), '-infinity'::timestamptz), %(after)s::uuid "
    "FROM user_identities i WHERE i.user_id = %(after)s)"
)
"""The same key, and ID, for the `after` cursor's User."""

USER_SORTS = ("joined", "last_sign_in")
"""How the User directory can be ordered: oldest first, or latest sign-in first."""


@dataclass(frozen=True)
class SettingsChange:
    """
    One immutable runtime-settings version written through the management API.

    Attributes:
        scope (`str`), section (`str`): Which document was written.
        version (`int`): The new stored version (1 for an import, else previous + 1).
        schema_version (`int`): The schema version the document uses.
        changed_fields (`tuple[str, ...]`): Field names added, removed or changed.
    """

    scope: str
    section: str
    version: int
    schema_version: int
    changed_fields: tuple[str, ...] = ()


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
        status (`str`): `active`, `disabled` or `deleted` (final).
        created_at (`datetime`): When the User first signed in.
        disabled_at (`datetime | None`): When the User lost access (disabled or
            deleted).
        platform_roles (`tuple[str, ...]`): Assigned platform roles, effective
            only while the User is active. A deleted User has none.
        deleted_at (`datetime | None`): When the User was deleted.
        last_sign_in_at (`datetime | None`): Their latest sign-in through any of
            their identities; `None` if they never signed in.
    """

    id: UUID
    display_name: str | None
    email: str | None
    status: str
    created_at: datetime
    disabled_at: datetime | None
    platform_roles: tuple[str, ...]
    deleted_at: datetime | None = None
    last_sign_in_at: datetime | None = None


@dataclass(frozen=True)
class SignInIdentity:
    """
    One of a User's sign-in identities, as administration shows it: the issuer and
    when it was last used. Never the subject.

    Attributes:
        issuer (`str`): OIDC issuer, such as `https://accounts.google.com`.
        created_at (`datetime`): When it was linked.
        last_login_at (`datetime | None`): Its latest sign-in.
    """

    issuer: str
    created_at: datetime
    last_login_at: datetime | None


@dataclass(frozen=True)
class ActiveSession:
    """
    One of a User's sessions that is neither revoked nor expired. No ID, secret
    or hash.

    Attributes:
        kind (`str`): `browser` (Console) or `cli`.
        created_at (`datetime`): When it started, or was last refreshed into
            this session.
        last_used_at (`datetime | None`): Its last recorded use, if any.
        expires_at (`datetime`): When it ends unless refreshed.
    """

    kind: str
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime


@dataclass(frozen=True)
class UserActivity:
    """
    When a User signed in and was last active, for platform administrators.

    Attributes:
        identities (`tuple[SignInIdentity, ...]`): Their identities, latest
            sign-in first.
        last_active_at (`datetime | None`): The latest of their sign-ins and
            session use (see [`db.IdentityStore.last_active`]).
        active_sessions (`tuple[ActiveSession, ...]`): Their live sessions,
            newest first.
    """

    identities: tuple[SignInIdentity, ...]
    last_active_at: datetime | None
    active_sessions: tuple[ActiveSession, ...]


@dataclass(frozen=True)
class DeletionImpact:
    """
    What deleting a User would affect, read in one transaction for the
    confirmation. Counts only; no session, token, identity subject or credential.

    Attributes:
        user (`DirectoryUser`): The User as stored now.
        owned_projects (`tuple[Project, ...]`): Live Projects they own. Deletion is
            refused until each one's ownership is transferred.
        sole_org_admin (`tuple[UUID, ...]`): Organizations where they are the only
            active `org_admin`. Deletion is refused until another is added.
        project_memberships (`int`): Live Projects they belong to, owned included.
            Memberships are kept for history and stop granting anything.
        organization_memberships (`int`): Organizations they belong to, likewise.
        active_executions (`int`): Their executions with an attempt in flight.
            Deletion cancels none of them; operator reconciliation still works.
        active_sessions (`int`): Browser and CLI sessions deletion revokes: every
            unrevoked one, an idle one past its expiry included.
        pending_invitations (`int`): Email invitations they sent that are still
            pending, and live invite links they created. Deletion revokes them all.
        hpc_bindings (`int`): Claimed or verified HPC account bindings, kept for
            history and no longer usable.
        blockers (`tuple[str, ...]`): Why deletion would be refused now:
            `self_deletion`, `already_deleted`, `project_owner`,
            `last_project_admin`, `last_org_admin`, `last_platform_admin`. Empty
            when it may proceed.
        sole_admin_projects (`tuple[Project, ...]`): Live Projects they do not own
            where no other active Owner or Admin would remain (the Owner is
            disabled). Deletion is refused until another Admin is added or the
            Owner is enabled again.
        sole_org_admin_names (`tuple[str, ...]`): The names of `sole_org_admin`, in
            the same order.
    """

    user: DirectoryUser
    owned_projects: tuple[Project, ...]
    sole_org_admin: tuple[UUID, ...]
    project_memberships: int
    organization_memberships: int
    active_executions: int
    active_sessions: int
    pending_invitations: int
    hpc_bindings: int
    blockers: tuple[str, ...]
    sole_admin_projects: tuple[Project, ...] = ()
    sole_org_admin_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class UserDeletion:
    """
    The result of deleting a User through Nest.

    Attributes:
        changed (`bool`): `False` when the User was already deleted: nothing was
            written or audited.
        user (`DirectoryUser`): The User as stored after the change.
        revoked_sessions (`int`): How many sessions this deletion revoked.
        revoked_invitations (`int`): How many pending email invitations and live
            invite links they had issued this deletion revoked.
    """

    changed: bool
    user: DirectoryUser
    revoked_sessions: int
    revoked_invitations: int = 0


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
        support_expires_at (`datetime | None`): When their support access ends, for
            a platform administrator who joined as support; `None` otherwise.
    """

    user_id: UUID
    display_name: str | None
    email: str | None
    role: str
    created_at: datetime
    support_expires_at: datetime | None = None


@dataclass(frozen=True)
class SupportAccess:
    """
    The result of [`authz.AdminService.join_as_support`].

    Attributes:
        membership ([`db.Membership`]): The support membership, with its expiry.
        notified (`int`): How many of the Project's Owner and Admins were emailed;
            0 when email delivery is disabled.
    """

    membership: Membership
    notified: int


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


def _optional_reason(reason: str | None) -> str | None:
    """An optional change reason: absent or blank is none; otherwise 1 to 1000
    characters after trimming."""
    if reason is None:
        return None
    if isinstance(reason, str) and not reason.strip():
        return None
    return require_reason(reason)


def _expected_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("expected_version must be the version you read, 0 when none was set")
    return value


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
        email ([`mail.EmailService`], *optional*): Where support access notices
            are queued. Without it, or when delivery is disabled, none is sent.
    """

    def __init__(
        self,
        database: Database,
        projects: ProjectService | None = None,
        audit: AuditLog | None = None,
        policy: ProviderPolicy | None = None,
        email: EmailService | None = None,
    ):
        self.database = database
        self.policy = policy
        self.email = email or EmailService()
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

    def is_admin(self, principal: Principal) -> bool:
        """
        Whether the caller could use this API now: an active `platform_admin`
        through a browser session. A description of the caller for the Console,
        not an authorization: every call here checks again, and a `False` is not
        recorded as a refusal.
        """
        if principal.session_kind != "browser":
            return False
        with transaction(self.database, None, "read a platform role") as cursor:
            return is_platform_admin(cursor, principal.user_id)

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
        deleted: bool = False,
        sort: str = "joined",
    ) -> Page[DirectoryUser]:
        """
        The User directory, oldest first, or with `sort="last_sign_in"` latest
        sign-in first and those who never signed in last. `email` keeps only Users whose last
        verified address matches, ignoring case; `search` only those whose name or
        address contains it, ignoring case, for finding a person without their ID.
        Deleted Users are left out, so they appear in no listing or picker built
        on this one; `deleted` lists only them instead, as history.

        Raises:
            `ValueError`: If `search` has fewer than [`authz.MIN_SEARCH`]
                non-space characters, or `sort` is not one of [`authz.USER_SORTS`].
        """
        if sort not in USER_SORTS:
            raise ValueError(f"sort must be one of {', '.join(USER_SORTS)}")
        limit = _limit(limit)
        cursor_id = as_uuid(after, "after") if after else None
        wanted = email.strip().lower() if email else None
        term = _search(search, MIN_SEARCH)
        with (
            self._admin(principal, "admin.user.list", "list Users") as conn,
            transaction(self.database, conn, "list Users") as cursor,
        ):
            if sort == "joined":
                order = "u.created_at, u.id"
                resume = (
                    "(u.created_at, u.id) > (SELECT created_at, id FROM users WHERE id = %(after)s)"
                )
            else:
                # Latest sign-in first, never-signed-in last: the cursor User's key, read now.
                order = f"{_SIGN_IN_KEY} DESC, u.id DESC"
                resume = f"({_SIGN_IN_KEY}, u.id) < {_AFTER_SIGN_IN_KEY}"
            rows = cursor.execute(
                f"SELECT {_USER_COLUMNS} FROM users u "
                "LEFT JOIN platform_role_assignments r ON r.user_id = u.id "
                f"WHERE (%(after)s::uuid IS NULL OR {resume}) "
                "AND (u.status = 'deleted') = %(deleted)s "
                "AND (%(email)s::text IS NULL OR lower(u.email) = %(email)s) "
                "AND (%(term)s::text IS NULL "
                "     OR lower(coalesce(u.display_name, '')) LIKE %(like)s ESCAPE '\\' "
                "     OR lower(coalesce(u.email, '')) LIKE %(like)s ESCAPE '\\') "
                f"GROUP BY u.id ORDER BY {order} LIMIT %(limit)s",
                {
                    "after": cursor_id,
                    "deleted": deleted,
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

    def user_activity(self, principal: Principal, user_id: UUID | str) -> UserActivity:
        """
        When a User signed in through each identity, when they were last active, and
        their live sessions (neither revoked nor expired). Never a subject, session
        ID, token or hash.

        Raises:
            `LookupError`: If there is no such User.
        """
        uid = as_uuid(user_id, "user_id")
        with (
            self._admin(principal, "admin.user.read", "read a User's activity") as conn,
            transaction(self.database, conn, "read a User's activity") as cursor,
        ):
            if cursor.execute("SELECT 1 FROM users WHERE id = %s", (uid,)).fetchone() is None:
                raise LookupError("No such User")
            identities = cursor.execute(
                "SELECT issuer, created_at, last_login_at FROM user_identities "
                "WHERE user_id = %s ORDER BY last_login_at DESC NULLS LAST, id",
                (uid,),
            ).fetchall()
            sessions = cursor.execute(
                "SELECT kind, created_at, last_used_at, expires_at FROM user_sessions "
                "WHERE user_id = %s AND revoked_at IS NULL AND expires_at > now() "
                "ORDER BY created_at DESC, id",
                (uid,),
            ).fetchall()
            last = self.identities.last_active([uid], conn=conn).get(uid)
        return UserActivity(
            identities=tuple(SignInIdentity(**row) for row in identities),
            last_active_at=last,
            active_sessions=tuple(ActiveSession(**row) for row in sessions),
        )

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

    # Deleting Users ------------------------------------------------------------

    def deletion_impact(self, principal: Principal, user_id: UUID | str) -> DeletionImpact:
        """
        What deleting a User would affect and whether it would be refused now, for
        the confirmation. Reads only; the deletion checks everything again.

        Raises:
            `LookupError`: If there is no such User.
        """
        uid = as_uuid(user_id, "user_id")
        with (
            self._admin(principal, "admin.user.read", "read a User's deletion impact") as conn,
            transaction(self.database, conn, "read a User's deletion impact") as cursor,
        ):
            row = cursor.execute(
                f"SELECT {_USER_COLUMNS} FROM users u "
                "LEFT JOIN platform_role_assignments r ON r.user_id = u.id "
                "WHERE u.id = %s GROUP BY u.id",
                (uid,),
            ).fetchone()
            if row is None:
                raise LookupError("No such User")
            owned, sole_projects, sole = self._deletion_blockers(cursor, uid)
            counts = cursor.execute(
                "SELECT "
                "(SELECT count(*) FROM organization_memberships WHERE user_id = %(u)s) "
                "  AS organization_memberships, "
                "(SELECT count(*) FROM executions WHERE owner_user_id = %(u)s "
                "  AND status = 'active') AS active_executions, "
                # Every session the deletion revokes (identity.delete_user), each recorded
                # as session.revoked: an idle one past its expiry included.
                "(SELECT count(*) FROM user_sessions WHERE user_id = %(u)s "
                "  AND revoked_at IS NULL) AS active_sessions, "
                "(SELECT count(*) FROM project_email_invitations WHERE invited_by_user_id = %(u)s "
                "  AND status = 'pending' AND expires_at > now()) "
                "+ (SELECT count(*) FROM project_invite_links WHERE created_by_user_id = %(u)s "
                "  AND revoked_at IS NULL AND expires_at > now() AND use_count < max_uses) "
                "  AS pending_invitations, "
                "(SELECT count(*) FROM hpc_account_bindings WHERE user_id = %(u)s "
                "  AND status IN ('claimed', 'verified')) AS hpc_bindings",
                {"u": uid},
            ).fetchone()
            assert counts is not None
            last_admin = False
            if "platform_admin" in row["platform_roles"] and row["status"] == "active":
                admins = {
                    a["user_id"]
                    for a in cursor.execute(
                        "SELECT r.user_id FROM platform_role_assignments r "
                        "JOIN users u ON u.id = r.user_id AND u.status = 'active' "
                        "WHERE r.role = 'platform_admin'"
                    ).fetchall()
                }
                last_admin = not admins - {uid}
            memberships = self.project_store.user_memberships(uid, conn=conn)
            projects = [p for p, role, _ in memberships if role == "owner"]
            sole_admin = [p for p, _, _ in memberships if p.id in sole_projects]
            names = {
                o["id"]: o["name"]
                for o in cursor.execute(
                    "SELECT id, name FROM organizations WHERE id = ANY(%s)", (list(sole),)
                ).fetchall()
            }
        blockers = [
            name
            for name, applies in (
                ("self_deletion", uid == principal.user_id),
                ("already_deleted", row["status"] == "deleted"),
                ("project_owner", bool(owned)),
                ("last_project_admin", bool(sole_projects)),
                ("last_org_admin", bool(sole)),
                ("last_platform_admin", last_admin),
            )
            if applies
        ]
        return DeletionImpact(
            user=self._user(row),
            owned_projects=tuple(projects),
            sole_org_admin=sole,
            project_memberships=len(memberships),
            organization_memberships=counts["organization_memberships"],
            active_executions=counts["active_executions"],
            active_sessions=counts["active_sessions"],
            pending_invitations=counts["pending_invitations"],
            hpc_bindings=counts["hpc_bindings"],
            blockers=tuple(blockers),
            sole_admin_projects=tuple(sole_admin),
            sole_org_admin_names=tuple(names.get(o, "") for o in sole),
        )

    @staticmethod
    def _deletion_blockers(
        cursor: psycopg.Cursor[dict[str, Any]], uid: UUID
    ) -> tuple[tuple[UUID, ...], tuple[UUID, ...], tuple[UUID, ...]]:
        # Live Projects the User owns; live Projects they administer where no other
        # active Owner or Admin would remain (only when the Owner is not active);
        # and Organizations where no other active org_admin would remain. A deleted
        # Project keeps its Owner row for history and blocks nothing. Support access
        # (0040) counts on neither side: a support Admin is not the Admin who would
        # remain, and leaving their own support access is never blocked.
        owned = cursor.execute(
            "SELECT m.project_id FROM project_memberships m "
            "JOIN projects p ON p.id = m.project_id AND p.deleted_at IS NULL "
            "WHERE m.user_id = %s AND m.role = 'owner' ORDER BY m.project_id",
            (uid,),
        ).fetchall()
        sole_projects = cursor.execute(
            "SELECT m.project_id FROM project_memberships m "
            "JOIN projects p ON p.id = m.project_id AND p.deleted_at IS NULL "
            "WHERE m.user_id = %(u)s AND m.role = 'admin' AND m.support_expires_at IS NULL "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM project_memberships o JOIN users u ON u.id = o.user_id "
            "  WHERE o.project_id = m.project_id AND o.role IN ('owner', 'admin') "
            "  AND o.support_expires_at IS NULL "
            "  AND o.user_id <> %(u)s AND u.status = 'active') "
            "ORDER BY m.project_id",
            {"u": uid},
        ).fetchall()
        sole = cursor.execute(
            "SELECT m.organization_id FROM organization_memberships m "
            "WHERE m.user_id = %(u)s AND m.role = 'org_admin' AND NOT EXISTS ("
            "  SELECT 1 FROM organization_memberships o JOIN users u ON u.id = o.user_id "
            "  WHERE o.organization_id = m.organization_id AND o.role = 'org_admin' "
            "  AND o.user_id <> %(u)s AND u.status = 'active') "
            "ORDER BY m.organization_id",
            {"u": uid},
        ).fetchall()
        return (
            tuple(r["project_id"] for r in owned),
            tuple(r["project_id"] for r in sole_projects),
            tuple(r["organization_id"] for r in sole),
        )

    def delete_user(
        self, principal: Principal, user_id: UUID | str, *, reason: str | None
    ) -> UserDeletion:
        """
        Deletes another User: a final, audited tombstone, not erasure.

        In one transaction, after the role-change lock every platform role change
        through Nest takes (so it serializes with them), the caller's own active
        `platform_admin` is read again and the target's row is locked. Then the
        User is marked `deleted`, every browser and CLI session and access token
        of theirs is revoked, and their platform roles end, recorded with the
        caller as actor and the reason. Every pending email invitation they sent
        and every live invite link they created is revoked, each recorded as
        `invitation.revoked` or `invite_link.revoked` with the caller as actor and
        the reason. From the commit on they cannot sign in
        (the same Google identity is refused, never re-created), refresh a
        session, or be admitted for new work: every check requires an active User.

        Kept as they are: the User row and identities, Project and Organization
        memberships (no longer granting anything), executions already admitted
        (none is cancelled), reservations, accounting, completed invitations and
        every audit record. No Project is deleted or transferred, and no Platform grant,
        Slurm account, Provider approval or service principal changes.

        If PostgreSQL aborts the transaction with a deadlock or a serialization
        failure, the whole deletion runs again, up to three times in all. Nothing
        is kept from an aborted attempt.

        Returns:
            [`authz.UserDeletion`]: `changed` is `False` when the User was already
            deleted.

        Raises:
            [`authz.AccessDeniedError`]: `browser_only`, `platform_admin_required`,
                or `self_deletion` when `user_id` is the caller.
            [`authz.UserDeletionBlockedError`]: `project_owner`,
                `last_project_admin` or `last_org_admin`.
            [`authz.LastPlatformAdminError`]: If no other active `platform_admin`
                would remain.
            [`db.UserNotFoundError`]: If there is no such User.
            `ValueError`: If the reason is missing, blank or too long.
        """
        uid = as_uuid(user_id, "user_id")
        action = "admin.user.delete"
        if principal.session_kind != "browser":
            raise self._deny(principal, action, "browser_only", details={"target": str(uid)})
        for attempt in range(1, _DELETE_ATTEMPTS + 1):
            try:
                refused: str | None = None
                changed = False
                revoked = 0
                invitations = 0
                row: dict[str, Any] | None = None
                with (
                    self.database.connection() as conn,
                    transaction(self.database, conn, "delete a User") as cursor,
                ):
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", (ROLE_CHANGE_LOCK,))
                    if not is_platform_admin(cursor, principal.user_id):
                        refused = "platform_admin_required"
                    elif uid == principal.user_id:
                        refused = "self_deletion"
                    if refused is None:
                        why = _reason(reason)
                        # Lock order: Projects, then invitations, then the User, the order
                        # every Project change and redemption already takes.
                        #
                        # First the live Projects they belong to, the row every membership
                        # change, invitation and redemption in them locks first.
                        # A concurrent demotion or removal of another Admin either commits
                        # first, and last_project_admin below sees it, or waits for this
                        # deletion. They can't issue an invitation in any other Project, so
                        # none is created and redeemed between the next two steps.
                        self._lock_member_projects(cursor, uid)
                        # Then the open invitations and invite links they issued. A
                        # redemption locks the invitation or link first and then needs a
                        # key-share lock on the issuer's row (the membership's
                        # added_by_user_id), so locking the User first would deadlock.
                        self._lock_issued_invitations(cursor, uid)
                        # Then lock the User: a concurrent sign-in, refresh, admission,
                        # membership or ownership transfer to them either committed before
                        # this lock, and is seen by the checks below (READ COMMITTED: each is
                        # a new statement), or waits and then finds them deleted (0024).
                        target = cursor.execute(
                            "SELECT status FROM users WHERE id = %s FOR UPDATE", (uid,)
                        ).fetchone()
                        if target is None:
                            raise UserNotFoundError("No such User")
                        if target["status"] != "deleted":
                            # Lock their Projects again: one they joined after the first
                            # lock and before the User lock is now locked too, so the
                            # check below reads every Project they belong to with its
                            # role changes held. A new membership after this point waits
                            # for the User lock (0024) and is refused. If this deadlocks
                            # with a concurrent Project change, the retry below runs the
                            # deletion again.
                            self._lock_member_projects(cursor, uid)
                            owned, sole_projects, sole = self._deletion_blockers(cursor, uid)
                            if owned:
                                raise UserDeletionBlockedError("project_owner", owned)
                            if sole_projects:
                                raise UserDeletionBlockedError("last_project_admin", sole_projects)
                            if sole:
                                raise UserDeletionBlockedError("last_org_admin", sole)
                            roles = cursor.execute(
                                "SELECT role FROM platform_role_assignments WHERE user_id = %s",
                                (uid,),
                            ).fetchall()
                            if any(r["role"] == "platform_admin" for r in roles):
                                admins = {
                                    a["user_id"]
                                    for a in cursor.execute(_ACTIVE_ADMINS_QUERY).fetchall()
                                }
                                if not admins - {uid}:
                                    raise LastPlatformAdminError(
                                        "At least one active platform administrator must remain"
                                    )
                            live = cursor.execute(
                                "SELECT count(*) AS n FROM user_sessions "
                                "WHERE user_id = %s AND revoked_at IS NULL",
                                (uid,),
                            ).fetchone()
                            revoked = live["n"] if live else 0
                            # The 0024 trigger records user.deleted in the security audit log,
                            # and the 0005 trigger each ended role in the platform audit log,
                            # both with the caller as actor and the reason, in this transaction.
                            with audit_context(cursor, actor_user_id=principal.user_id, reason=why):
                                changed = self.identities.delete_user(uid, conn=conn)
                                invitations = self._revoke_issued_invitations(
                                    cursor, uid, principal.user_id
                                )
                            for r in roles:
                                self.identities.revoke_platform_role(
                                    uid,
                                    r["role"],
                                    revoked_by_user_id=principal.user_id,
                                    reason=why,
                                    conn=conn,
                                )
                        row = cursor.execute(
                            f"SELECT {_USER_COLUMNS} FROM users u "
                            "LEFT JOIN platform_role_assignments r ON r.user_id = u.id "
                            "WHERE u.id = %s GROUP BY u.id",
                            (uid,),
                        ).fetchone()
                break
            except DatabaseError as exc:
                # A deadlock or serialization failure rolled the whole transaction
                # back, so nothing was changed: run it again from the start. Every
                # check and lock is taken again, and a deletion that committed in
                # between is found as already deleted.
                if exc.sqlstate not in _RETRYABLE or attempt == _DELETE_ATTEMPTS:
                    raise
                logger.warning(
                    "User deletion retried user_id=%s attempt=%s sqlstate=%s",
                    uid,
                    attempt,
                    exc.sqlstate,
                )
        if refused is not None:
            raise self._deny(principal, action, refused, details={"target": str(uid)})
        if changed:
            logger.info(
                "User deleted user_id=%s actor_user_id=%s revoked_sessions=%s "
                "revoked_invitations=%s",
                uid,
                principal.user_id,
                revoked,
                invitations,
            )
        assert row is not None
        return UserDeletion(
            changed, self._user(row), revoked if changed else 0, invitations if changed else 0
        )

    @staticmethod
    def _lock_member_projects(cursor: psycopg.Cursor[dict[str, Any]], uid: UUID) -> None:
        # Every live Project they belong to, whatever their role: promoting a member
        # to Admin locks the Project but not the User (the 0024 trigger share-locks
        # the User only for a new membership, Owner or org_admin), so a Project
        # where they are only a member could otherwise gain them as Admin after the
        # check below.
        cursor.execute(
            "SELECT p.id FROM projects p JOIN project_memberships m ON m.project_id = p.id "
            "WHERE m.user_id = %s AND p.deleted_at IS NULL "
            "ORDER BY p.id FOR NO KEY UPDATE OF p",
            (uid,),
        )

    @staticmethod
    def _lock_issued_invitations(cursor: psycopg.Cursor[dict[str, Any]], uid: UUID) -> None:
        # The rows _revoke_issued_invitations may change, in a stable order.
        cursor.execute(
            "SELECT id FROM project_email_invitations WHERE invited_by_user_id = %s "
            "AND status = 'pending' AND expires_at > now() ORDER BY id FOR UPDATE",
            (uid,),
        )
        cursor.execute(
            "SELECT id FROM project_invite_links WHERE created_by_user_id = %s "
            "AND revoked_at IS NULL AND expires_at > now() AND use_count < max_uses "
            "ORDER BY id FOR UPDATE",
            (uid,),
        )

    @staticmethod
    def _revoke_issued_invitations(
        cursor: psycopg.Cursor[dict[str, Any]], uid: UUID, actor: UUID
    ) -> int:
        # The same rows the impact counts. The 0009 triggers record each one as
        # invitation.revoked or invite_link.revoked, with the caller as actor and
        # the reason. _lock_issued_invitations locked them before the User row. An
        # invitation the User created concurrently share-locked their row, so it
        # committed before the deletion's lock and is seen here (READ COMMITTED),
        # or waited and was refused.
        emails = cursor.execute(
            "UPDATE project_email_invitations SET status = 'revoked', revoked_at = now(), "
            "revoked_by_user_id = %(a)s, updated_at = now() "
            "WHERE invited_by_user_id = %(u)s AND status = 'pending' AND expires_at > now()",
            {"u": uid, "a": actor},
        ).rowcount
        links = cursor.execute(
            "UPDATE project_invite_links SET revoked_at = now(), revoked_by_user_id = %(a)s "
            "WHERE created_by_user_id = %(u)s AND revoked_at IS NULL AND expires_at > now() "
            "AND use_count < max_uses",
            {"u": uid, "a": actor},
        ).rowcount
        return emails + links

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
            deleted_at=row["deleted_at"],
            last_sign_in_at=row["last_sign_in_at"],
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
                    "SELECT project_id, count(*) AS n FROM project_memberships m "
                    f"WHERE project_id = ANY(%s) AND {LIVE_MEMBERSHIP} GROUP BY project_id",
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
                "SELECT m.user_id, u.display_name, u.email, m.role, m.created_at, "
                "m.support_expires_at FROM project_memberships m "
                "JOIN users u ON u.id = m.user_id "
                f"WHERE m.project_id = %s AND {LIVE_MEMBERSHIP} "
                "ORDER BY m.role <> 'owner', m.created_at, m.user_id",
                (pid,),
            ).fetchall()
        members = [ProjectMember(**row) for row in rows]
        return ProjectAccess(project, platforms, links, approvals, members)

    # Support access -----------------------------------------------------------

    def join_as_support(
        self,
        principal: Principal,
        project_id: UUID | str,
        *,
        reason: str | None,
        role: str = "viewer",
        duration: timedelta | None = None,
        elevated: bool = False,
    ) -> SupportAccess:
        """
        Adds the calling administrator to a Project as time-limited support access.

        Being a `platform_admin` grants no Project role; this is the one audited way
        for an administrator to take one without the Owner. The grant is an
        ordinary membership with `role` that ends at its expiry, when the
        Controller's periodic sweep removes it (it confers nothing from that moment
        on). It is recorded in the Project's audit history and the platform and
        security audit logs with the reason, and the Project's Owner and Admins are
        emailed. They can remove it at any time like any other member's, and the
        administrator can leave. It never grants `owner`, and it never counts as the
        Owner or Admin who would remain in the deletion rules.

        Args:
            principal ([`authz.Principal`]): The administrator, who joins.
            project_id (`UUID`): A live Project they are not a member of.
            reason (`str`): Why, 1 to 1000 characters. Shown to the Owner and Admins.
            role (`str`, *optional*, defaults to `"viewer"`): `viewer`, or `member`
                or `admin` with `elevated`: those let them run work on the Project's
                HPC allocation or manage it, so they need a separate explicit choice.
            duration (`timedelta`, *optional*): How long it lasts, more than zero
                and at most [`db.SUPPORT_MAX_DURATION`]. Defaults to
                [`db.SUPPORT_DEFAULT_DURATION`].
            elevated (`bool`, *optional*): The explicit choice of `member` or `admin`.

        Raises:
            [`authz.AccessDeniedError`]: `browser_only` for a CLI or service session,
                `platform_admin_required` for anyone but an active `platform_admin`,
                `owner_by_transfer_only` for `owner`.
            [`db.SupportAccessExistsError`]: If they are already a member.
            [`db.ProjectNotFoundError`]: If there is no such live Project.
            `ValueError`: If the reason, role, duration or `elevated` is invalid.
        """
        action = "admin.support_access.grant"
        pid = as_uuid(project_id, "project_id")
        details: dict[str, object] = {"role": role}
        if role == "owner":
            # Checked before anything else so a refused attempt is always recorded.
            with self._admin(principal, action, "check an administrator", project_id=pid):
                pass
            raise self._deny(principal, action, "owner_by_transfer_only", pid, details)
        length = SUPPORT_DEFAULT_DURATION if duration is None else duration
        with self._admin(
            principal, action, "join a Project as support", project_id=pid, details=details
        ) as conn:
            why = _reason(reason)
            if role not in ASSIGNABLE_ROLES:
                raise ValueError(f"role must be one of {ASSIGNABLE_ROLES}")
            if role != "viewer" and elevated is not True:
                raise ValueError(
                    "support access as member or admin needs elevated=true: those roles can "
                    "run work on the Project's HPC allocation or manage it"
                )
            if not timedelta(0) < length <= SUPPORT_MAX_DURATION:
                raise ValueError("support access lasts more than zero and at most seven days")
            with transaction(self.database, conn, "join a Project as support") as cursor:
                now = cursor.execute("SELECT now() AS now").fetchone()
                assert now is not None
                with audit_context(cursor, actor_user_id=principal.user_id, reason=why):
                    membership = self.project_store.add_support_member(
                        pid,
                        principal.user_id,
                        role,
                        expires_at=now["now"] + length,
                        reason=why,
                        conn=conn,
                    )
                notified = self._notify_support_access(cursor, membership, why)
        logger.info(
            "Platform administrator joined a Project as support user_id=%s project_id=%s "
            "role=%s notified=%s",
            principal.user_id,
            pid,
            role,
            notified,
        )
        return SupportAccess(membership, notified)

    def _notify_support_access(
        self, cursor: psycopg.Cursor[dict[str, Any]], membership: Membership, reason: str
    ) -> int:
        """
        Queues the notice to the Project's active Owner and Admins, in the grant's
        transaction (sent if and only if it commits). Returns how many were queued.
        """
        if not self.email.enabled or self.email.config is None:
            return 0
        assert membership.support_expires_at is not None
        project = cursor.execute(
            "SELECT p.name, u.display_name FROM projects p, users u WHERE p.id = %s AND u.id = %s",
            (membership.project_id, membership.user_id),
        ).fetchone()
        assert project is not None
        recipients = cursor.execute(
            "SELECT u.id, u.email FROM project_memberships m JOIN users u ON u.id = m.user_id "
            "WHERE m.project_id = %s AND m.role IN ('owner', 'admin') "
            "AND m.support_expires_at IS NULL AND u.status = 'active' AND u.email IS NOT NULL "
            "ORDER BY m.role <> 'owner', u.id",
            (membership.project_id,),
        ).fetchall()
        rendered = render_support_access(
            self.email.config,
            project_id=str(membership.project_id),
            project_name=project["name"],
            administrator_name=project["display_name"],
            role=membership.role.title(),
            expires=membership.support_expires_at,
            reason=reason,
        )
        grant = (
            f"support:{membership.project_id}:{membership.user_id}:"
            f"{membership.created_at.timestamp():.6f}"
        )
        queued = 0
        for r in recipients:
            try:
                self.email.queue(
                    message_key=f"{grant}:{r['id']}",
                    kind=SUPPORT_ACCESS_KIND,
                    recipient=r["email"],
                    subject=rendered.subject,
                    body_text=rendered.body_text,
                    subject_ref=f"support:{membership.project_id}",
                    conn=cursor.connection,
                )
            except ValueError:
                # An address the outbox can't send to: skip it, never fail the grant.
                logger.warning(
                    "Support access notice not queued project_id=%s recipient_user_id=%s",
                    membership.project_id,
                    r["id"],
                )
                continue
            queued += 1
        return queued

    # Platforms and Slurm accounts --------------------------------------------

    def list_platforms(self, principal: Principal) -> list[Platform]:
        """Every Platform in the catalog, including disabled ones."""
        self._read(principal, "admin.platform.list", "list Platforms")
        return self.platforms.list_platforms()

    def platform_storage(self, principal: Principal, platform: UUID | str) -> StorageSummary:
        """
        A Platform's run storage health (#431 Phase 2): archive, sweep and
        input.pkl deletion counts and its latest disk check. Counts only: no
        path, host, file or run.

        Raises:
            [`db.PlatformNotFoundError`]: If there is no such Platform.
        """
        self._read(principal, "admin.platform.storage", "read run storage health")
        found = self.platforms.get_platform(platform)
        if found is None:
            raise PlatformNotFoundError("No such Platform")
        return ScratchIndex(self.database).summary(found.id)

    def platform_interconnect(
        self, principal: Principal, platform: UUID | str, *, limit: int = 50
    ) -> list[InterconnectResult]:
        """
        A Platform's recent interconnect preflight results, newest first, at most
        `limit` (1 to 100, default 50). Each names its execution, Project and
        attempt (the numeric `execution_attempts.id`, a bigint, not a UUID), and
        the recorded status and closed reason code (or none), never node names or
        report contents.

        Raises:
            `ValueError`: If `limit` is not an integer from 1 to 100.
            [`db.PlatformNotFoundError`]: If there is no such Platform.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        self._read(principal, "admin.platform.interconnect", "read interconnect preflight results")
        found = self.platforms.get_platform(platform)
        if found is None:
            raise PlatformNotFoundError("No such Platform")
        return ExecutionRegistry(self.database).interconnect_results(found.id, limit=limit)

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

    # Runtime settings ----------------------------------------------------------

    def read_runtime_settings(self, principal: Principal) -> None:
        """Checks that `principal` may read the runtime settings view (#428)."""
        self._read(principal, "admin.settings.read", "read the runtime settings")

    def record_settings_refusal(
        self,
        principal: Principal,
        action: str,
        reason: str,
        details: Mapping[str, object] | None = None,
    ) -> None:
        """
        Records a runtime settings write refused before its service method ran,
        such as the HTTP same-origin guard. The actor, session and action come from
        `principal` and `action`; `details` must never include request values.
        """
        if action not in ("admin.settings.import", "admin.settings.update"):
            raise ValueError(f"Not a runtime settings write action: {action}")
        self._denied_settings(principal, action, reason, details or {})

    @staticmethod
    def _is_settings_version_race(exc: DatabaseError) -> bool:
        """Whether a database error is a competing write on `config_versions`."""
        if exc.sqlstate == "23505":
            return True
        constraints = (
            "config_versions_sequence",
            "config_versions_deployment_version",
            "config_versions_platform_version",
        )
        if exc.constraint in constraints:
            return True
        message = str(exc)
        return any(name in message for name in constraints)

    def _version_after_race(self, *, scope: str, section: str) -> int | None:
        """Reads the winning version in a fresh transaction after a write lost a race."""
        try:
            with transaction(self.database, None, "read the stored settings version") as cursor:
                current = current_version(cursor, scope=scope, section=section)
        except DatabaseError:
            return None
        return current.version if current is not None else None

    def _denied_settings(
        self,
        principal: Principal,
        action: str,
        reason: str,
        details: Mapping[str, object],
    ) -> None:
        self.authorizer.denied(principal, action, None, reason, dict(details))

    @staticmethod
    def _audit_settings(
        cursor: Any,
        principal: Principal,
        *,
        event: str,
        resource_id: str,
        details: Mapping[str, object],
        reason: str | None,
    ) -> None:
        """Records the successful write in the same transaction, with values
        redacted by [`audit.redact_details`]."""
        with audit_context(cursor, actor_user_id=principal.user_id, reason=reason):
            cursor.execute(
                "SELECT nest_security_audit(%s, p_actor => %s, p_resource_type => %s, "
                "p_resource_id => %s, p_details => %s, p_session => %s)",
                (
                    event,
                    principal.user_id,
                    "runtime_settings",
                    resource_id,
                    Jsonb(redact_details(details)),
                    principal.session_id,
                ),
            )

    def import_settings(
        self,
        principal: Principal,
        *,
        bootstrap: Mapping[str, str],
        reason: str | None,
        scope: str = DEPLOYMENT,
        section: str = "console",
    ) -> SettingsChange:
        """
        Imports one deployment section from the current env and file bootstrap as
        version 1 (#428 item 3). Only the runtime fields explicitly set in env or
        file are stored; built-in defaults are not copied. A reason is required
        because the transition makes the database own the section.

        Refusals after authorization (`invalid_settings`, `version_conflict` when
        another version is already stored, `invalid_request`, `invalid_reason`) are
        recorded as `admin.settings.import` with outcome `denied`.

        Raises:
            [`authz.AccessDeniedError`]: Not an active platform admin through a
                browser session.
            [`runtime_settings.SettingsValidationError`]: Invalid values or fields.
            [`runtime_settings.SettingsVersionConflictError`]: Already imported.
            `ValueError`: Missing/invalid reason or unsupported section.
        """
        action = "admin.settings.import"
        base: dict[str, object] = {"scope": scope, "section": section}
        request_error = "invalid_request"
        changed = SettingsChange(scope, section, 0, 0)
        try:
            with (
                self._admin(principal, action, "import the runtime settings", details=base) as conn,
                transaction(self.database, conn, "import the runtime settings") as cursor,
            ):
                if scope != DEPLOYMENT or section != "console":
                    raise ValueError(
                        "only the deployment console section can be imported in this release"
                    )
                schema = SECTIONS[section]
                lock_section(cursor, scope=scope, section=section)
                current = current_version(cursor, scope=scope, section=section)
                if current is not None:
                    raise SettingsVersionConflictError(current.version)
                request_error = "invalid_reason"
                why = _reason(reason)
                request_error = "invalid_request"
                document, parse_problems = document_from_bootstrap(schema, bootstrap)
                if parse_problems:
                    raise SettingsValidationError(parse_problems)
                problems = validate(schema, document, bootstrap)
                if problems:
                    raise SettingsValidationError(problems)
                stored = append_version(
                    cursor,
                    scope=scope,
                    section=section,
                    version=1,
                    schema_version=schema.current.version,
                    document=document,
                    actor=str(principal.user_id),
                    reason=why,
                )
                changed_fields = tuple(spec.name for spec in schema.fields if spec.name in document)
                details: dict[str, object] = {
                    **base,
                    "version": stored.version,
                    "schema_version": stored.schema_version,
                }
                for spec in schema.fields:
                    if spec.name in document:
                        details[f"new_{spec.name}"] = document[spec.name]
                self._audit_settings(
                    cursor,
                    principal,
                    event="settings.imported",
                    resource_id=f"{scope}:{section}",
                    details=details,
                    reason=why,
                )
                changed = SettingsChange(
                    scope, section, stored.version, stored.schema_version, changed_fields
                )
        except SettingsValidationError as exc:
            self._denied_settings(
                principal,
                action,
                "invalid_settings",
                {**base, "problems": "; ".join(exc.problems)},
            )
            raise
        except SettingsVersionConflictError as exc:
            self._denied_settings(
                principal,
                action,
                "version_conflict",
                {**base, "current_version": exc.current_version},
            )
            raise
        except DatabaseError as exc:
            if not self._is_settings_version_race(exc):
                raise
            current_after = self._version_after_race(scope=scope, section=section)
            if current_after is None:
                raise
            conflict = SettingsVersionConflictError(current_after)
            self._denied_settings(
                principal,
                action,
                "version_conflict",
                {**base, "current_version": current_after},
            )
            raise conflict from None
        except SettingsNotStoredError:
            self._denied_settings(principal, action, "not_imported", base)
            raise
        except ValueError:
            self._denied_settings(principal, action, request_error, base)
            raise
        logger.info(
            "Runtime settings imported scope=%s section=%s version=%d actor_user_id=%s",
            scope,
            section,
            changed.version,
            principal.user_id,
        )
        return changed

    def update_settings(
        self,
        principal: Principal,
        *,
        bootstrap: Mapping[str, str],
        document: object,
        expected_version: object,
        reason: str | None = None,
        scope: str = DEPLOYMENT,
        section: str = "console",
    ) -> SettingsChange:
        """
        Writes version n+1 of one deployment section, if it is still at
        `expected_version` (optimistic concurrency). Every field changed from the
        previous version is recorded with its old and new value in the
        `settings.changed` audit event. The reason is optional and, when given,
        recorded with the version and the audit event.

        Refusals after authorization (`invalid_settings`, `version_conflict`,
        `not_imported`, `invalid_request`, `invalid_reason`) are recorded as
        `admin.settings.update` with outcome `denied`.

        Raises:
            [`authz.AccessDeniedError`]: Not an active platform admin through a
                browser session.
            [`runtime_settings.SettingsNotStoredError`]: Section not imported yet.
            [`runtime_settings.SettingsVersionConflictError`]: Stale version.
            [`runtime_settings.SettingsValidationError`]: Invalid document.
            `ValueError`: Invalid expected version, reason or section.
        """
        action = "admin.settings.update"
        base: dict[str, object] = {"scope": scope, "section": section}
        request_error = "invalid_request"
        changed = SettingsChange(scope, section, 0, 0)
        try:
            with (
                self._admin(principal, action, "change the runtime settings", details=base) as conn,
                transaction(self.database, conn, "change the runtime settings") as cursor,
            ):
                if scope != DEPLOYMENT or section != "console":
                    raise ValueError(
                        "only the deployment console section can be changed in this release"
                    )
                schema = SECTIONS[section]
                expected = _expected_version(expected_version)
                lock_section(cursor, scope=scope, section=section)
                current = current_version(cursor, scope=scope, section=section)
                if current is None:
                    raise SettingsNotStoredError(section)
                if current.version != expected:
                    raise SettingsVersionConflictError(current.version)
                request_error = "invalid_reason"
                why = _optional_reason(reason)
                request_error = "invalid_request"
                if isinstance(document, Mapping):
                    problems = validate(schema, document, bootstrap)
                else:
                    problems = check_document(schema, document)
                if problems:
                    raise SettingsValidationError(problems)
                assert isinstance(document, Mapping)
                stored = append_version(
                    cursor,
                    scope=scope,
                    section=section,
                    version=current.version + 1,
                    schema_version=schema.current.version,
                    document=document,
                    actor=str(principal.user_id),
                    reason=why,
                )
                old_document: Mapping[str, object] = (
                    current.document if isinstance(current.document, Mapping) else {}
                )
                changed_fields: list[str] = []
                details: dict[str, object] = {
                    **base,
                    "version": stored.version,
                    "schema_version": stored.schema_version,
                }
                for spec in schema.fields:
                    old_present = spec.name in old_document
                    new_present = spec.name in document
                    old_value = old_document.get(spec.name) if old_present else None
                    new_value = document.get(spec.name) if new_present else None
                    if old_present == new_present and old_value == new_value:
                        continue
                    changed_fields.append(spec.name)
                    details[f"old_{spec.name}"] = old_value
                    details[f"new_{spec.name}"] = new_value
                self._audit_settings(
                    cursor,
                    principal,
                    event="settings.changed",
                    resource_id=f"{scope}:{section}",
                    details=details,
                    reason=why,
                )
                changed = SettingsChange(
                    scope,
                    section,
                    stored.version,
                    stored.schema_version,
                    tuple(changed_fields),
                )
        except SettingsValidationError as exc:
            self._denied_settings(
                principal,
                action,
                "invalid_settings",
                {**base, "problems": "; ".join(exc.problems)},
            )
            raise
        except SettingsVersionConflictError as exc:
            self._denied_settings(
                principal,
                action,
                "version_conflict",
                {**base, "current_version": exc.current_version},
            )
            raise
        except DatabaseError as exc:
            if not self._is_settings_version_race(exc):
                raise
            current_after = self._version_after_race(scope=scope, section=section)
            if current_after is None:
                raise
            conflict = SettingsVersionConflictError(current_after)
            self._denied_settings(
                principal,
                action,
                "version_conflict",
                {**base, "current_version": current_after},
            )
            raise conflict from None
        except SettingsNotStoredError:
            self._denied_settings(principal, action, "not_imported", base)
            raise
        except SettingsError:
            raise
        except ValueError:
            self._denied_settings(principal, action, request_error, base)
            raise
        logger.info(
            "Runtime settings changed scope=%s section=%s version=%d fields=%s actor_user_id=%s",
            scope,
            section,
            changed.version,
            ",".join(changed.changed_fields),
            principal.user_id,
        )
        return changed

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
