"""
Nest Projects, their memberships, and the one-Owner rules.

A Project and its Users are many-to-many through `project_memberships`, one row
per (Project, User) with a fixed role. Every Project has exactly one Owner: the
membership whose role is `owner`. `created_by_user_id` only records who created
the Project, and a Run's submitter is stored on its job record; neither changes
when ownership does.

Each mutating method runs in one transaction that first locks the Project row,
so concurrent changes to the same Project's members apply one after another. The
database enforces the same invariants on its own (a unique index allows at most
one Owner and a deferred trigger requires at least one), so no interleaving of
concurrent writers, through this class or not, can commit a Project with no
Owner or two.

Who may call each method (for example, that only an Owner or Admin may add
members) is decided by the authorization layer, not here. The rules here hold
for every caller: no method assigns `owner` except an Owner's own transfer, and
the Owner can be neither removed nor demoted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg

from .._logging import get_logger
from ._transaction import as_uuid, audit_context, transaction
from .connection import Database
from .identity import UserDeletedError

logger = get_logger("nest.db.projects")

PROJECT_ROLES = ("owner", "admin", "member", "viewer")
"""Fixed V1 Project roles, most privileged first."""

ASSIGNABLE_ROLES = ("admin", "member", "viewer")
"""Roles that can be granted directly or by invitation. `owner` only moves by transfer."""

SUPPORT_DEFAULT_DURATION = timedelta(hours=24)
"""How long support access lasts when the administrator names no expiry."""

SUPPORT_MAX_DURATION = timedelta(days=7)
"""The longest support access can last. The database refuses a later expiry (0040)."""

SUPPORT_EXPIRED_REASON = "Support access expired"
"""The audit reason recorded when the periodic sweep removes an expired support grant."""

LIVE_MEMBERSHIP = "(m.support_expires_at IS NULL OR m.support_expires_at > now())"
"""SQL condition on a membership aliased `m`: not an expired support grant. An expired
grant confers nothing from its expiry on, before the sweep removes the row."""

LIVE_MEMBERSHIP_AT_READ = (
    "(m.support_expires_at IS NULL OR m.support_expires_at > clock_timestamp())"
)
"""SQL condition on a membership aliased `m`: `LIVE_MEMBERSHIP` against the clock of
the database when the statement runs, and not against the start of the transaction.
`authz.FileSetService` reads a role with it after the locks its act has taken: a
support grant that ends while the act waits for a lock confers nothing by then. It is
written beside `LIVE_MEMBERSHIP` so that the two do not drift apart; every other
reader keeps `LIVE_MEMBERSHIP`."""

_PROJECT_COLUMNS = (
    "p.id, p.name, p.organization_id, p.created_by_user_id, p.created_at, p.updated_at, "
    "p.deleted_at, p.deleted_by_user_id, o.user_id AS owner_user_id"
)
_PROJECT_FROM = "projects p JOIN project_memberships o ON o.project_id = p.id AND o.role = 'owner'"
_AUDIT_COLUMNS = (
    "id, occurred_at, project_id, event, target_user_id, old_role, new_role, "
    "actor_user_id, actor_operator, database_role, reason, support_expires_at"
)
_MEMBERSHIP_COLUMNS = (
    "project_id, user_id, role, added_by_user_id, created_at, updated_at, support_expires_at"
)


def like_pattern(text: str) -> str:
    """`text` as a `LIKE ... ESCAPE '\\'` substring pattern: its wildcards match themselves."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class ProjectError(Exception):
    """A Project or membership change was refused. Nothing was changed."""


class ProjectNotFoundError(ProjectError):
    """The Project does not exist or was deleted."""


class UserNotFoundError(ProjectError):
    """The User does not exist."""


class NoAccountForEmailError(ProjectError):
    """No single active User has this verified email address."""


class MemberNotFoundError(ProjectError):
    """The User is not a member of the Project."""


class DuplicateMemberError(ProjectError):
    """The User is already a member of the Project."""


class SupportAccessExistsError(DuplicateMemberError):
    """The administrator is already a member of the Project, by support access or not."""


class OwnerRuleError(ProjectError):
    """
    The change would break the one-Owner rule, or needs the Owner's authority.

    Raised when assigning `owner` outside a transfer, removing or demoting the
    Owner, or transferring or deleting a Project as anyone but its current Owner.
    """


@dataclass(frozen=True)
class Project:
    """
    A Nest Project.

    Attributes:
        id (`UUID`): Generated, immutable Project ID.
        name (`str`): Display name. Not unique and not a key.
        organization_id (`UUID | None`): Optional Organization.
        created_by_user_id (`UUID`): Who created the Project. Audit only.
        owner_user_id (`UUID`): The current Owner.
        created_at, updated_at (`datetime`): Row timestamps.
        deleted_at (`datetime | None`): When the Owner deleted the Project.
        deleted_by_user_id (`UUID | None`): Who deleted it.
    """

    id: UUID
    name: str
    organization_id: UUID | None
    created_by_user_id: UUID
    owner_user_id: UUID
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None
    deleted_by_user_id: UUID | None


@dataclass(frozen=True)
class ProjectAuditEvent:
    """
    One entry of a Project's audit history. Entries are never changed or deleted.

    Attributes:
        id (`int`): Increasing entry number.
        occurred_at (`datetime`): When the change committed its row.
        project_id (`UUID`): The Project.
        event (`str`): `project_created`, `project_renamed`, `project_deleted`,
            `member_added`, `member_role_changed` or `member_removed`.
        target_user_id (`UUID | None`): The member a membership event is about.
        old_role, new_role (`str | None`): The member's role before and after.
        actor_user_id (`UUID | None`): The User who made the change, when known.
        actor_operator (`str | None`): The operator who made it, when one did.
        database_role (`str`): The PostgreSQL role that wrote the change.
        reason (`str | None`): Reason given for the change.
        support_expires_at (`datetime | None`): When the membership was a support
            grant (0040), its expiry; `None` for every other membership.
    """

    id: int
    occurred_at: datetime
    project_id: UUID
    event: str
    target_user_id: UUID | None
    old_role: str | None
    new_role: str | None
    actor_user_id: UUID | None
    actor_operator: str | None
    database_role: str
    reason: str | None
    support_expires_at: datetime | None = None


@dataclass(frozen=True)
class Membership:
    """
    One User's active role in one Project.

    Attributes:
        project_id (`UUID`): The Project.
        user_id (`UUID`): The member.
        role (`str`): `owner`, `admin`, `member` or `viewer`.
        added_by_user_id (`UUID | None`): Who added the member. Audit only.
        created_at, updated_at (`datetime`): Row timestamps.
        support_expires_at (`datetime | None`): For a platform administrator's
            support access, when it ends; `None` for an ordinary membership.
    """

    project_id: UUID
    user_id: UUID
    role: str
    added_by_user_id: UUID | None
    created_at: datetime
    updated_at: datetime
    support_expires_at: datetime | None = None

    @property
    def support(self) -> bool:
        """Whether this is a platform administrator's time-limited support access."""
        return self.support_expires_at is not None


def drop_expired_support(cursor: psycopg.Cursor[Any], project_id: UUID, user_id: UUID) -> bool:
    """
    Removes the User's support access to the Project if it has expired, recorded as
    ended by expiry, so a grant the sweep has not reached yet never blocks a new
    membership. Runs in the caller's transaction and restores the caller's audit
    settings afterwards. Returns whether it removed one.
    """
    saved = cursor.execute(
        "SELECT current_setting('nest.audit_actor_user_id', true) AS a, "
        "current_setting('nest.audit_operator', true) AS o, "
        "current_setting('nest.audit_reason', true) AS r"
    ).fetchone()
    assert saved is not None
    values = saved if isinstance(saved, dict) else dict(zip("aor", saved, strict=True))
    cursor.execute(
        "SELECT set_config('nest.audit_actor_user_id', '', true), "
        "set_config('nest.audit_operator', '', true), "
        "set_config('nest.audit_reason', %s, true)",
        (SUPPORT_EXPIRED_REASON,),
    )
    try:
        gone = cursor.execute(
            "DELETE FROM project_memberships WHERE project_id = %s AND user_id = %s "
            "AND support_expires_at <= now() RETURNING user_id",
            (project_id, user_id),
        ).fetchone()
    finally:
        cursor.execute(
            "SELECT set_config('nest.audit_actor_user_id', %s, true), "
            "set_config('nest.audit_operator', %s, true), "
            "set_config('nest.audit_reason', %s, true)",
            (values["a"] or "", values["o"] or "", values["r"] or ""),
        )
    if gone is not None:
        logger.info("Support access expired project_id=%s user_id=%s", project_id, user_id)
    return gone is not None


def _assignable(role: str) -> str:
    if role == "owner":
        raise OwnerRuleError("The owner role cannot be granted directly; use transfer_ownership")
    if role not in ASSIGNABLE_ROLES:
        raise ValueError(f"Unknown Project role {role!r}; expected one of {ASSIGNABLE_ROLES}")
    return role


class ProjectStore:
    """
    Creates Projects and changes their memberships and ownership.

    Every method accepts `conn` to join a caller's transaction, for example to add
    the member and mark an invitation accepted atomically. Deferred checks then
    run when the caller commits.

    Args:
        database ([`db.Database`]): Open database.
    """

    def __init__(self, database: Database):
        self.database = database

    # Locking -----------------------------------------------------------------

    @staticmethod
    def _lock(cursor: psycopg.Cursor[dict[str, Any]], project_id: UUID) -> None:
        # NO KEY UPDATE serializes membership changes per Project without blocking
        # foreign-key checks from rows that merely reference the Project.
        row = cursor.execute(
            "SELECT id FROM projects WHERE id = %s AND deleted_at IS NULL FOR NO KEY UPDATE",
            (project_id,),
        ).fetchone()
        if row is None:
            raise ProjectNotFoundError("The Project does not exist or was deleted")

    @staticmethod
    def _refuse_deleted(cursor: psycopg.Cursor[dict[str, Any]], user_id: UUID) -> None:
        # A clear refusal for the usual case; a deletion racing this transaction is
        # refused by the 0024 trigger instead, which share-locks the User.
        row = cursor.execute("SELECT status FROM users WHERE id = %s", (user_id,)).fetchone()
        if row is not None and row["status"] == "deleted":
            raise UserDeletedError("A deleted User cannot be given a membership")

    @staticmethod
    def _membership(
        cursor: psycopg.Cursor[dict[str, Any]], project_id: UUID, user_id: UUID
    ) -> dict[str, Any]:
        row = cursor.execute(
            f"SELECT {_MEMBERSHIP_COLUMNS} FROM project_memberships "
            "WHERE project_id = %s AND user_id = %s FOR UPDATE",
            (project_id, user_id),
        ).fetchone()
        if row is None:
            raise MemberNotFoundError("The User is not a member of the Project")
        return row

    @staticmethod
    def _require_owner(
        cursor: psycopg.Cursor[dict[str, Any]], project_id: UUID, actor: UUID, action: str
    ) -> None:
        row = cursor.execute(
            "SELECT user_id FROM project_memberships "
            "WHERE project_id = %s AND role = 'owner' FOR UPDATE",
            (project_id,),
        ).fetchone()
        if row is None or row["user_id"] != actor:
            raise OwnerRuleError(f"Only the Project's current Owner can {action}")

    @staticmethod
    def _project(cursor: psycopg.Cursor[dict[str, Any]], project_id: UUID) -> Project:
        row = cursor.execute(
            f"SELECT {_PROJECT_COLUMNS} FROM {_PROJECT_FROM} WHERE p.id = %s", (project_id,)
        ).fetchone()
        assert row is not None
        return Project(**row)

    # Projects ------------------------------------------------------------------

    def create_project(
        self,
        name: str,
        *,
        created_by_user_id: UUID | str,
        owner_user_id: UUID | str | None = None,
        organization_id: UUID | str | None = None,
        conn: psycopg.Connection | None = None,
    ) -> Project:
        """
        Creates a Project and its first Owner, in one transaction.

        Args:
            name (`str`): Display name, 1 to 200 characters.
            created_by_user_id (`UUID`): The creator, recorded for audit.
            owner_user_id (`UUID`, *optional*): The first Owner. Defaults to the
                creator. A different Owner makes the creator no member at all.
            organization_id (`UUID`, *optional*): Organization to file it under.
            conn (`psycopg.Connection`, *optional*): Transaction to join.

        Raises:
            [`db.UserNotFoundError`]: If the creator or the Owner does not exist.
            `ValueError`: If the name is empty or too long.
        """
        creator = as_uuid(created_by_user_id, "created_by_user_id")
        owner = as_uuid(owner_user_id, "owner_user_id") if owner_user_id else creator
        org = as_uuid(organization_id, "organization_id") if organization_id else None
        if not 1 <= len(name.strip()) <= 200:
            raise ValueError("The Project name must be 1 to 200 characters")
        with transaction(self.database, conn, "create a Project") as cursor:
            if cursor.execute("SELECT 1 FROM users WHERE id = %s", (creator,)).fetchone() is None:
                raise UserNotFoundError("The creating User does not exist")
            if (
                owner != creator
                and cursor.execute("SELECT 1 FROM users WHERE id = %s", (owner,)).fetchone() is None
            ):
                raise UserNotFoundError("The Owner does not exist")
            self._refuse_deleted(cursor, owner)
            row = cursor.execute(
                "INSERT INTO projects (name, organization_id, created_by_user_id) "
                "VALUES (%s, %s, %s) RETURNING id",
                (name.strip(), org, creator),
            ).fetchone()
            assert row is not None
            cursor.execute(
                "INSERT INTO project_memberships (project_id, user_id, role) "
                "VALUES (%s, %s, 'owner')",
                (row["id"], owner),
            )
            project = self._project(cursor, row["id"])
        logger.info("Project created project_id=%s", project.id)
        return project

    def list_projects(
        self,
        *,
        limit: int = 50,
        after: UUID | str | None = None,
        include_deleted: bool = False,
        search: str | None = None,
    ) -> list[Project]:
        """
        Every Project, oldest first, for platform administration. Pages by the
        last Project ID of the previous page (`after`). `search` keeps only those
        whose name contains it, ignoring case, or whose ID starts with it.
        """
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        cursor_id = as_uuid(after, "after") if after else None
        term = search.strip().lower() if search else None
        with transaction(self.database, None, "list Projects") as cursor:
            rows = cursor.execute(
                f"SELECT {_PROJECT_COLUMNS} FROM {_PROJECT_FROM} "
                "WHERE (%(deleted)s OR p.deleted_at IS NULL) "
                "AND (%(after)s::uuid IS NULL OR (p.created_at, p.id) > "
                "     (SELECT created_at, id FROM projects WHERE id = %(after)s)) "
                "AND (%(term)s::text IS NULL OR lower(p.name) LIKE %(like)s ESCAPE '\\' "
                "     OR p.id::text LIKE %(prefix)s ESCAPE '\\') "
                "ORDER BY p.created_at, p.id LIMIT %(limit)s",
                {
                    "deleted": include_deleted,
                    "after": cursor_id,
                    "term": term,
                    "like": like_pattern(term) if term else None,
                    "prefix": like_pattern(term)[1:] if term else None,
                    "limit": limit,
                },
            ).fetchall()
        return [Project(**row) for row in rows]

    def get_project(
        self, project_id: UUID | str, *, include_deleted: bool = False
    ) -> Project | None:
        """Returns a Project with its current Owner, or `None`."""
        pid = as_uuid(project_id, "project_id")
        with transaction(self.database, None, "read a Project") as cursor:
            row = cursor.execute(
                f"SELECT {_PROJECT_COLUMNS} FROM {_PROJECT_FROM} WHERE p.id = %s", (pid,)
            ).fetchone()
        if row is None or (row["deleted_at"] is not None and not include_deleted):
            return None
        return Project(**row)

    def delete_project(
        self,
        project_id: UUID | str,
        *,
        actor_user_id: UUID | str,
        conn: psycopg.Connection | None = None,
    ) -> Project:
        """
        Marks a Project deleted. Only its current Owner can.

        The row, its memberships and its job records are kept for history, but the
        Project is no longer returned, listed, or changeable, and nobody has a role
        in it.

        Raises:
            [`db.ProjectNotFoundError`]: If it does not exist or was deleted.
            [`db.OwnerRuleError`]: If the actor is not the current Owner.
        """
        pid = as_uuid(project_id, "project_id")
        actor = as_uuid(actor_user_id, "actor_user_id")
        with transaction(self.database, conn, "delete a Project") as cursor:
            self._lock(cursor, pid)
            self._require_owner(cursor, pid, actor, "delete it")
            cursor.execute(
                "UPDATE projects SET deleted_at = now(), deleted_by_user_id = %s, "
                "updated_at = now() WHERE id = %s",
                (actor, pid),
            )
            project = self._project(cursor, pid)
        logger.info("Project deleted project_id=%s", pid)
        return project

    def rename_project(
        self, project_id: UUID | str, name: str, *, conn: psycopg.Connection | None = None
    ) -> Project:
        """
        Changes a Project's display name. Its ID never changes.

        Raises:
            [`db.ProjectNotFoundError`]: If it does not exist or was deleted.
            `ValueError`: If the name is empty or too long.
        """
        pid = as_uuid(project_id, "project_id")
        if not 1 <= len(name.strip()) <= 200:
            raise ValueError("The Project name must be 1 to 200 characters")
        with transaction(self.database, conn, "rename a Project") as cursor:
            self._lock(cursor, pid)
            cursor.execute(
                "UPDATE projects SET name = %s, updated_at = now() WHERE id = %s",
                (name.strip(), pid),
            )
            project = self._project(cursor, pid)
        logger.info("Project renamed project_id=%s", pid)
        return project

    # Memberships ---------------------------------------------------------------

    def add_member(
        self,
        project_id: UUID | str,
        user_id: UUID | str,
        role: str,
        *,
        added_by_user_id: UUID | str | None = None,
        conn: psycopg.Connection | None = None,
    ) -> Membership:
        """
        Adds a User to a Project with a role other than `owner`.

        Raises:
            [`db.DuplicateMemberError`]: If the User is already a member, whatever
                the role; change roles with [`db.ProjectStore.set_role`].
            [`db.OwnerRuleError`]: If `role` is `owner`.
            [`db.ProjectNotFoundError`], [`db.UserNotFoundError`]: If either is missing.
            [`db.UserDeletedError`]: If the User is deleted.
        """
        pid = as_uuid(project_id, "project_id")
        uid = as_uuid(user_id, "user_id")
        by = as_uuid(added_by_user_id, "added_by_user_id") if added_by_user_id else None
        _assignable(role)
        with transaction(self.database, conn, "add a Project member") as cursor:
            self._lock(cursor, pid)
            if cursor.execute("SELECT 1 FROM users WHERE id = %s", (uid,)).fetchone() is None:
                raise UserNotFoundError("The User does not exist")
            self._refuse_deleted(cursor, uid)
            drop_expired_support(cursor, pid, uid)
            row = cursor.execute(
                "INSERT INTO project_memberships (project_id, user_id, role, added_by_user_id) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (project_id, user_id) DO NOTHING "
                f"RETURNING {_MEMBERSHIP_COLUMNS}",
                (pid, uid, role, by),
            ).fetchone()
            if row is None:
                raise DuplicateMemberError("The User is already a member of the Project")
        logger.info("Project member added project_id=%s user_id=%s role=%s", pid, uid, role)
        return Membership(**row)

    def add_support_member(
        self,
        project_id: UUID | str,
        user_id: UUID | str,
        role: str,
        *,
        expires_at: datetime,
        reason: str,
        conn: psycopg.Connection | None = None,
    ) -> Membership:
        """
        Adds a platform administrator to a Project as time-limited support access.

        The membership is an ordinary one with `role` (never `owner`) that also
        records its expiry and reason. The database refuses an expiry in the past
        or more than [`db.SUPPORT_MAX_DURATION`] ahead. Who may do this (an active
        `platform_admin`) is decided by [`authz.AdminService.join_as_support`].

        Raises:
            [`db.SupportAccessExistsError`]: If the User is already a member.
            [`db.OwnerRuleError`]: If `role` is `owner`.
            [`db.ProjectNotFoundError`], [`db.UserNotFoundError`]: If either is missing.
        """
        pid = as_uuid(project_id, "project_id")
        uid = as_uuid(user_id, "user_id")
        _assignable(role)
        if not 1 <= len(reason.strip()) <= 1000:
            raise ValueError("reason must be 1 to 1000 characters")
        if expires_at.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware")
        with transaction(self.database, conn, "add support access") as cursor:
            self._lock(cursor, pid)
            if cursor.execute("SELECT 1 FROM users WHERE id = %s", (uid,)).fetchone() is None:
                raise UserNotFoundError("The User does not exist")
            self._refuse_deleted(cursor, uid)
            drop_expired_support(cursor, pid, uid)
            row = cursor.execute(
                "INSERT INTO project_memberships (project_id, user_id, role, added_by_user_id, "
                "support_expires_at, support_reason) VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (project_id, user_id) DO NOTHING "
                f"RETURNING {_MEMBERSHIP_COLUMNS}",
                (pid, uid, role, uid, expires_at, reason.strip()),
            ).fetchone()
            if row is None:
                raise SupportAccessExistsError("The User is already a member of the Project")
        logger.info(
            "Support access added project_id=%s user_id=%s role=%s expires_at=%s",
            pid,
            uid,
            role,
            row["support_expires_at"].isoformat(),
        )
        return Membership(**row)

    def expire_support_access(self, *, conn: psycopg.Connection | None = None) -> int:
        """
        Removes every expired support grant in a live Project, recording each in the
        Project, platform and security audit logs as ended by expiry. Returns how
        many it removed. Run periodically by the Controller (see
        [`admission.RecoverySweeper`]); an expired grant already confers nothing.
        """
        removed = 0
        with transaction(self.database, conn, "remove expired support access") as cursor:
            due = cursor.execute(
                "SELECT DISTINCT m.project_id FROM project_memberships m "
                "JOIN projects p ON p.id = m.project_id AND p.deleted_at IS NULL "
                "WHERE m.support_expires_at <= now() ORDER BY m.project_id"
            ).fetchall()
            with audit_context(cursor, reason=SUPPORT_EXPIRED_REASON):
                for row in due:
                    try:
                        self._lock(cursor, row["project_id"])
                    except ProjectNotFoundError:
                        continue
                    gone = cursor.execute(
                        "DELETE FROM project_memberships WHERE project_id = %s "
                        "AND support_expires_at <= now() RETURNING user_id",
                        (row["project_id"],),
                    ).fetchall()
                    for g in gone:
                        logger.info(
                            "Support access expired project_id=%s user_id=%s",
                            row["project_id"],
                            g["user_id"],
                        )
                    removed += len(gone)
        return removed

    def active_user_by_email(self, email: str, *, conn: psycopg.Connection | None = None) -> UUID:
        """
        The one active User whose last verified address is `email`, ignoring case.

        Raises:
            [`db.NoAccountForEmailError`]: If no active User has it, or several do
                (an address never identifies a User by itself; inviting the address
                is then the way to reach the right person).
        """
        wanted = email.strip().lower()
        if not wanted or "@" not in wanted:
            raise ValueError("email must be an email address")
        with transaction(self.database, conn, "find a User by email") as cursor:
            rows = cursor.execute(
                "SELECT id FROM users WHERE status = 'active' AND lower(email) = %s LIMIT 2",
                (wanted,),
            ).fetchall()
        if len(rows) != 1:
            raise NoAccountForEmailError("No single active User has this email address")
        return rows[0]["id"]

    def set_role(
        self,
        project_id: UUID | str,
        user_id: UUID | str,
        role: str,
        *,
        conn: psycopg.Connection | None = None,
    ) -> Membership:
        """
        Changes a non-Owner member's role to `admin`, `member` or `viewer`.

        Raises:
            [`db.OwnerRuleError`]: If `role` is `owner`, or the member is the Owner
                (ownership moves only by [`db.ProjectStore.transfer_ownership`]).
            [`db.MemberNotFoundError`]: If the User is not a member.
        """
        pid = as_uuid(project_id, "project_id")
        uid = as_uuid(user_id, "user_id")
        _assignable(role)
        with transaction(self.database, conn, "change a Project role") as cursor:
            self._lock(cursor, pid)
            if self._membership(cursor, pid, uid)["role"] == "owner":
                raise OwnerRuleError("The Owner's role changes only by transferring ownership")
            row = cursor.execute(
                "UPDATE project_memberships SET role = %s, updated_at = now() "
                f"WHERE project_id = %s AND user_id = %s RETURNING {_MEMBERSHIP_COLUMNS}",
                (role, pid, uid),
            ).fetchone()
        assert row is not None
        logger.info("Project role changed project_id=%s user_id=%s role=%s", pid, uid, role)
        return Membership(**row)

    def remove_member(
        self, project_id: UUID | str, user_id: UUID | str, *, conn: psycopg.Connection | None = None
    ) -> None:
        """
        Removes a non-Owner member. Their access ends when this commits.

        Job records they submitted keep them as submitter.

        Raises:
            [`db.OwnerRuleError`]: If the member is the Owner; transfer ownership first.
            [`db.MemberNotFoundError`]: If the User is not a member.
        """
        pid = as_uuid(project_id, "project_id")
        uid = as_uuid(user_id, "user_id")
        with transaction(self.database, conn, "remove a Project member") as cursor:
            self._lock(cursor, pid)
            if self._membership(cursor, pid, uid)["role"] == "owner":
                raise OwnerRuleError("The Owner cannot be removed; transfer ownership first")
            cursor.execute(
                "DELETE FROM project_memberships WHERE project_id = %s AND user_id = %s",
                (pid, uid),
            )
        logger.info("Project member removed project_id=%s user_id=%s", pid, uid)

    def transfer_ownership(
        self,
        project_id: UUID | str,
        *,
        actor_user_id: UUID | str,
        new_owner_user_id: UUID | str,
        previous_owner_role: str = "admin",
        conn: psycopg.Connection | None = None,
    ) -> Project:
        """
        Makes an existing member the Owner and demotes the current Owner, atomically.

        Only the current Owner can transfer. When two transfers race, the second
        runs after the first commits, finds its actor is no longer the Owner, and
        fails, so a Project never has two Owners or none.

        Args:
            project_id (`UUID`): The Project.
            actor_user_id (`UUID`): Who requests the transfer; must be the Owner.
            new_owner_user_id (`UUID`): An existing member other than the Owner.
            previous_owner_role (`str`, *optional*, defaults to `"admin"`): The
                former Owner's new role.
            conn (`psycopg.Connection`, *optional*): Transaction to join.

        Raises:
            [`db.OwnerRuleError`]: If the actor is not the Owner, or the target is
                the Owner already.
            [`db.MemberNotFoundError`]: If the target is not a member.
            [`db.UserDeletedError`]: If the target is a deleted User.
        """
        pid = as_uuid(project_id, "project_id")
        actor = as_uuid(actor_user_id, "actor_user_id")
        target = as_uuid(new_owner_user_id, "new_owner_user_id")
        _assignable(previous_owner_role)
        with transaction(self.database, conn, "transfer Project ownership") as cursor:
            self._lock(cursor, pid)
            self._require_owner(cursor, pid, actor, "transfer ownership")
            if target == actor:
                raise OwnerRuleError("The User is already the Project's Owner")
            if self._membership(cursor, pid, target)["support_expires_at"] is not None:
                raise OwnerRuleError("Support access cannot become the Project's Owner")
            self._refuse_deleted(cursor, target)
            # Demote first: the unique index allows at most one Owner at any moment.
            cursor.execute(
                "UPDATE project_memberships SET role = %s, updated_at = now() "
                "WHERE project_id = %s AND user_id = %s",
                (previous_owner_role, pid, actor),
            )
            cursor.execute(
                "UPDATE project_memberships SET role = 'owner', updated_at = now() "
                "WHERE project_id = %s AND user_id = %s",
                (pid, target),
            )
            cursor.execute("UPDATE projects SET updated_at = now() WHERE id = %s", (pid,))
            project = self._project(cursor, pid)
        logger.info(
            "Project ownership transferred project_id=%s from_user_id=%s to_user_id=%s",
            pid,
            actor,
            target,
        )
        return project

    # Queries -------------------------------------------------------------------

    def role_of(self, project_id: UUID | str, user_id: UUID | str) -> str | None:
        """
        Returns the User's current role, or `None` when they are not a member or
        the Project was deleted. Always read from the database, never cached.
        """
        pid = as_uuid(project_id, "project_id")
        uid = as_uuid(user_id, "user_id")
        with transaction(self.database, None, "read a Project role") as cursor:
            row = cursor.execute(
                "SELECT m.role FROM project_memberships m JOIN projects p ON p.id = m.project_id "
                f"WHERE m.project_id = %s AND m.user_id = %s AND p.deleted_at IS NULL "
                f"AND {LIVE_MEMBERSHIP}",
                (pid, uid),
            ).fetchone()
        return row["role"] if row else None

    def members(self, project_id: UUID | str) -> list[Membership]:
        """Returns the Project's active members, Owner first. Empty for a deleted Project."""
        pid = as_uuid(project_id, "project_id")
        with transaction(self.database, None, "list Project members") as cursor:
            rows = cursor.execute(
                f"SELECT {_MEMBERSHIP_COLUMNS} FROM project_memberships m WHERE project_id = %s "
                f"AND {LIVE_MEMBERSHIP} "
                "AND EXISTS (SELECT 1 FROM projects WHERE id = %s AND deleted_at IS NULL) "
                "ORDER BY array_position(%s::text[], role), created_at, user_id",
                (pid, pid, list(PROJECT_ROLES)),
            ).fetchall()
        return [Membership(**row) for row in rows]

    def projects_for_user(self, user_id: UUID | str) -> list[tuple[Project, str]]:
        """Returns every Project the User is currently a member of, with their role."""
        uid = as_uuid(user_id, "user_id")
        with transaction(self.database, None, "list a User's Projects") as cursor:
            rows = cursor.execute(
                f"SELECT {_PROJECT_COLUMNS}, m.role AS member_role FROM {_PROJECT_FROM} "
                "JOIN project_memberships m ON m.project_id = p.id "
                f"WHERE m.user_id = %s AND p.deleted_at IS NULL AND {LIVE_MEMBERSHIP} "
                "ORDER BY p.created_at, p.id",
                (uid,),
            ).fetchall()
        return [
            (Project(**{k: v for k, v in r.items() if k != "member_role"}), r["member_role"])
            for r in rows
        ]

    def user_memberships(
        self, user_id: UUID | str, *, conn: psycopg.Connection | None = None
    ) -> list[tuple[Project, str, datetime]]:
        """
        The User's live Projects with their role and when they joined, oldest membership
        first: one query, the Project read with its membership.
        """
        uid = as_uuid(user_id, "user_id")
        with transaction(self.database, conn, "list a User's memberships") as cursor:
            rows = cursor.execute(
                f"SELECT {_PROJECT_COLUMNS}, m.role AS member_role, m.created_at AS joined_at "
                f"FROM {_PROJECT_FROM} JOIN project_memberships m ON m.project_id = p.id "
                f"WHERE m.user_id = %s AND p.deleted_at IS NULL AND {LIVE_MEMBERSHIP} "
                "ORDER BY m.created_at, m.project_id",
                (uid,),
            ).fetchall()
        extra = ("member_role", "joined_at")
        return [
            (
                Project(**{k: v for k, v in r.items() if k not in extra}),
                r["member_role"],
                r["joined_at"],
            )
            for r in rows
        ]

    def audit_history(
        self, project_id: UUID | str, *, limit: int = 100, before_id: int | None = None
    ) -> list[ProjectAuditEvent]:
        """
        Returns a Project's audit history, newest first, including after deletion.

        Args:
            limit (`int`, *optional*, defaults to 100): At most this many, 1 to 1000.
            before_id (`int`, *optional*): Only entries older than this one, to page.
        """
        pid = as_uuid(project_id, "project_id")
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be 1 to 1000")
        with transaction(self.database, None, "read a Project's audit history") as cursor:
            rows = cursor.execute(
                f"SELECT {_AUDIT_COLUMNS} FROM project_audit_events WHERE project_id = %s "
                "AND (%s::bigint IS NULL OR id < %s::bigint) ORDER BY id DESC LIMIT %s",
                (pid, before_id, before_id, limit),
            ).fetchall()
        return [ProjectAuditEvent(**row) for row in rows]
