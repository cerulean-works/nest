"""File sets of #527, part 3b: who may do what with a file set, and what is recorded.

[`authz.FileSetService`] is to `db.FileSetStore` what `authz.LimitService` is to its
store: each function checks the right of the caller in the transaction of the act,
then calls the store. The caller is the [`authz.Principal`] the Controller made from
the session it checked. The User who made a file set is read from its row and is
never taken from the caller.

Each change locks the row of the Project, reads the row of the file set again,
locked, and then the role of the caller, and makes the change from what it
read. A removal or a demotion of the caller, or another act on the same file
set, so either waits for the act or comes first: the act is then refused, or
is made as the file set is by then. The role is read at the clock of the
database as of that read, not as of the start of the transaction, so a
support grant that ends while the caller waits for a lock is refused too. The locks come in this order: the Project, its row of
file settings, the file set. A page is the one case where the service locks no
row of a file set: the store locks the settings of the Project and then the row
of the set itself, and answers the file set as it is then.

The pages and the seal of a file set of artifacts are the Controller's own act for
a run: `put_page` and `seal` refuse such a set from any caller, after the right is
checked. The store still takes them, for that act, which comes with PR 7.

A caller who is not a member of the Project now gets the answer of a file set that
does not exist: a member who left, a support grant that expired, a User who is not
active, and one who never was a member. A member without the right gets
[`authz.AccessDeniedError`]. Each refusal is recorded in the security audit log,
after the transaction of the act has ended, so the record is kept although the
act is not.

An allowed act is recorded in the transaction of the act itself, so the event and
the act are committed together or not at all. The details hold counts, sizes, states
and times only: never the label of a file set, a path or a link.
"""

from __future__ import annotations

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, NoReturn
from uuid import UUID

from psycopg.types.json import Jsonb

from ..audit import AuditLog, redact_details
from ..db._transaction import as_uuid, audit_context, transaction
from ..db.connection import Database
from ..db.file_sets import (
    FileLimits,
    FileSet,
    FileSetNotFoundError,
    FileSetStateError,
    FileSetStore,
    Page,
)
from .policy import ALLOW, Action, Decision, Principal, Target, decide
from .service import HIDDEN_REASONS, AccessDeniedError, Authorizer

if TYPE_CHECKING:
    import psycopg

__all__ = ["FileSetService", "FileSetView"]

_NO_SET = "No file set with that ID"
_NO_PROJECT = "No Project with that ID that is not deleted"
_LOCK_PROJECT = "SELECT 1 FROM projects WHERE id = %s AND deleted_at IS NULL FOR NO KEY UPDATE"
# The statement of `Authorizer.role_in`, with one change: the clock of the database is
# read at this statement and not at the start of the transaction. A support grant that
# ends while the caller waits for a lock is then refused. `tests/test_authz.py` holds
# this statement to the Authorizer's. `_ROLE_NOW` is `db.projects.LIVE_MEMBERSHIP` with
# the clock of this statement.
_ROLE_NOW = "(m.support_expires_at IS NULL OR m.support_expires_at > clock_timestamp())"


class _LeftTheProject(Exception):
    """Raised inside the transaction of a page: the caller stopped being a
    member of the Project while the store waited for its locks, so the page
    written in that transaction is rolled back and is not accepted."""


_ROLE_QUERY = (
    "SELECT m.role FROM project_memberships m "
    "JOIN projects p ON p.id = m.project_id AND p.deleted_at IS NULL "
    "JOIN users u ON u.id = m.user_id AND u.status = 'active' "
    "WHERE m.project_id = %s AND m.user_id = %s AND " + _ROLE_NOW
)
# What a caller gets who sends a page of a file set of artifacts, or seals one.
_RUN_OWN_SET = (
    "The pages of a file set of artifacts are the Controller's own act for a run: "
    "no caller sends a page of it or seals it"
)


@dataclass(frozen=True)
class FileSetView:
    """A file set as its caller may see it. `label` is `None` for a caller who may
    not read the names of the file set."""

    id: UUID
    project_id: UUID
    kind: str
    state: str
    files: int
    bytes: int
    pages: int
    manifest_bytes: int
    created_at: datetime
    label: str | None

    @classmethod
    def of(cls, found: FileSet, *, names: bool) -> FileSetView:
        """The view of a file set the store read. Its label comes only with `names`."""
        return cls(
            found.id,
            found.project_id,
            found.kind,
            found.state,
            found.files,
            found.bytes,
            found.pages,
            found.manifest_bytes,
            found.created_at,
            found.label if names else None,
        )


def _totals(found: FileSet) -> dict[str, object]:
    """What a file set holds, for an audit event: counts and sizes only."""
    return {
        "kind": found.kind,
        "files": found.files,
        "bytes": found.bytes,
        "pages": found.pages,
        "manifest_bytes": found.manifest_bytes,
    }


@dataclass(frozen=True)
class _Grant:
    """A change allowed to its caller: the transaction, the file set and the role."""

    cursor: psycopg.Cursor[Any]
    found: FileSet
    role: str | None

    @property
    def conn(self) -> psycopg.Connection:
        return self.cursor.connection


class FileSetService:
    """The file sets of the Projects, each act allowed to its caller and recorded.

    Args:
        database ([`db.Database`]): The Controller's database.
        store ([`db.FileSetStore`], *optional*): Defaults to one on `database`.
        authorizer ([`authz.Authorizer`], *optional*): Records the refusals.
        audit ([`audit.AuditLog`], *optional*): Seals the events after each act.
    """

    def __init__(
        self,
        database: Database,
        store: FileSetStore | None = None,
        authorizer: Authorizer | None = None,
        audit: AuditLog | None = None,
    ):
        self.database = database
        self.store = store or FileSetStore(database)
        self.authorizer = authorizer or Authorizer(database)
        self.audit = audit or AuditLog(database)

    # Helpers -----------------------------------------------------------------

    @staticmethod
    def _target(found: FileSet) -> Target:
        """The file set as the policy sees it: who made it, read from its row."""
        return Target(file_set_created_by=found.created_by_user_id)

    @staticmethod
    def _role_in(cursor: psycopg.Cursor[Any], project_id: UUID, user_id: UUID) -> str | None:
        """The role of the User in the Project, as `Authorizer.role_in` reads it,
        at the clock of the database as of this statement.

        `None` when the User is not a member now: never was, left, a support grant
        that ended, a User who is not active or a Project that is deleted.
        """
        row = cursor.execute(_ROLE_QUERY, (project_id, user_id)).fetchone()
        return row["role"] if row else None

    def _refuse(
        self,
        principal: Principal,
        action: Action,
        decision: Decision,
        project_id: UUID,
        *,
        hidden: str = _NO_SET,
    ) -> NoReturn:
        """Records the refusal and answers: as not found for one who is not a member."""
        self.authorizer.denied(principal, str(action), project_id, decision.reason)
        if decision.reason in HIDDEN_REASONS:
            raise FileSetNotFoundError(hidden)
        raise AccessDeniedError(str(action), decision)

    @staticmethod
    def _record(
        cursor: psycopg.Cursor[Any],
        principal: Principal,
        event: str,
        project_id: UUID,
        details: Mapping[str, object],
        *,
        resource_type: str = "file_set",
        resource_id: str | None = None,
    ) -> None:
        """Records an allowed act in the transaction of it, with details made safe."""
        with audit_context(cursor, actor_user_id=principal.user_id):
            cursor.execute(
                "SELECT nest_security_audit(%s, p_actor => %s, p_project => %s, "
                "p_resource_type => %s, p_resource_id => %s, p_details => %s, p_session => %s)",
                (
                    event,
                    principal.user_id,
                    project_id,
                    resource_type,
                    resource_id,
                    Jsonb(redact_details(details)),
                    principal.session_id,
                ),
            )

    @contextmanager
    def _allowed(
        self, principal: Principal, file_set_id: UUID, action: Action, what: str
    ) -> Generator[_Grant]:
        """Runs the block in one transaction only if the caller may do `action` now.

        The row of the Project is locked first; the role of the caller and the row
        of the file set are read after the lock, so a removal or a demotion of the
        caller, or another act on the file set, cannot come between the check and
        the change.
        """
        refused: tuple[Action, Decision, UUID] | None = None
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, what) as cursor,
        ):
            seen = self.store.get(file_set_id, conn=conn)
            cursor.execute(_LOCK_PROJECT, (seen.project_id,))
            # Another act on the file set may have committed while this one waited
            # for the Project: the row is read again, locked, for the decision, the
            # block and the events. A page is the exception: the store locks the
            # settings of the Project before the row of the set, reads that row
            # itself and answers it as it is then.
            found = (
                seen
                if action == Action.FILE_SET_PAGE_PUT
                else self.store.get(file_set_id, conn=conn, lock=True)
            )
            # The role is read after the last lock the act takes here: a support
            # grant that ends while this call waits for that lock is then refused.
            role = self._role_in(cursor, seen.project_id, principal.user_id)
            decision = decide(principal, role, action, self._target(found))
            if decision:
                yield _Grant(cursor, found, role)
            else:
                refused = (action, decision, found.project_id)
        if refused is not None:
            self._refuse(principal, refused[0], refused[1], refused[2])

    # Reads --------------------------------------------------------------------

    def get(self, principal: Principal, file_set_id: UUID | str) -> FileSetView:
        """
        A file set as its caller may see it. Every member sees its ID, kind, state,
        totals and time of creation. Its creator, Owners and Admins see its label too.

        Raises [`db.FileSetNotFoundError`]: No file set with that ID, or the caller is
            not a member of its Project.
        Raises [`authz.AccessDeniedError`]: The session of the caller may not see it.
        """
        with self._reading(principal, file_set_id, "read a file set") as (found, role):
            seen = decide(principal, role, Action.FILE_SET_SEE)
            names = decide(principal, role, Action.FILE_SET_READ, self._target(found))
            view = FileSetView.of(found, names=bool(names))
        if not seen:
            self._refuse(principal, Action.FILE_SET_SEE, seen, found.project_id)
        return view

    @contextmanager
    def _reading(
        self, principal: Principal, file_set_id: UUID | str, what: str
    ) -> Generator[tuple[FileSet, str | None]]:
        """The file set and the role of the caller, read in one transaction."""
        ident = as_uuid(file_set_id, "file_set_id")
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, what) as cursor,
        ):
            found = self.store.get(ident, conn=conn)
            yield found, self._role_in(cursor, found.project_id, principal.user_id)

    def pages(self, principal: Principal, file_set_id: UUID | str) -> list[Page]:
        """
        The pages of the manifest the Controller accepted, for the creator of the file
        set and for the Owners and Admins of its Project.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        """
        with self._reading(principal, file_set_id, "read the pages of a manifest") as (found, role):
            allowed = decide(principal, role, Action.FILE_SET_READ, self._target(found))
        if not allowed:
            self._refuse(principal, Action.FILE_SET_READ, allowed, found.project_id)
        return self.store.pages(found.id)

    # Changes -----------------------------------------------------------------

    def create(
        self,
        principal: Principal,
        project_id: UUID | str,
        kind: str,
        *,
        limits: FileLimits,
        label: str = "",
    ) -> FileSetView:
        """
        Makes a file set of the Project, made by the caller: an Owner, an Admin or a
        member. `kind` is `inputs` or `artifacts`. A file set of artifacts made here
        takes no page and no seal from a caller: they are the Controller's own act
        for a run.

        Raises [`db.FileSetNotFoundError`]: No Project with that ID that is not deleted,
            or the caller is not a member of it.
        Raises [`authz.AccessDeniedError`], [`db.FileSetLimitError`].
        """
        pid = as_uuid(project_id, "project_id")
        decision = Decision(False, "not_a_member")
        found: FileSetView | None = None
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "make a file set") as cursor,
        ):
            cursor.execute(_LOCK_PROJECT, (pid,))
            role = self._role_in(cursor, pid, principal.user_id)
            decision = decide(principal, role, Action.FILE_SET_CREATE)
            if decision:
                made = self.store.create(
                    pid, principal.user_id, kind, limits=limits, label=label, conn=conn
                )
                self._record(
                    cursor,
                    principal,
                    "file_set.created",
                    pid,
                    {"kind": made.kind},
                    resource_id=str(made.id),
                )
                found = FileSetView.of(made, names=True)
        if found is None:
            self._refuse(principal, Action.FILE_SET_CREATE, decision, pid, hidden=_NO_PROJECT)
        self.audit.seal()
        return found

    def put_page(
        self,
        principal: Principal,
        file_set_id: UUID | str,
        number: int,
        sha256: str,
        *,
        files: int,
        bytes: int,
        size: int,
        limits: FileLimits,
    ) -> FileSetView:
        """
        Accepts the next page of the manifest of a file set. Only the User who made the
        file set sends its pages. No page accepted is recorded: a sealed set is.
        A file set of artifacts takes no page from a caller: its pages are the
        Controller's own act for a run.

        The store waits for the locks of its own rows after the role was read.
        The role is read once more after the page is written, in the same
        transaction: a caller who is not a member of the Project by then gets
        the answer of a file set that does not exist, and the page is not accepted.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`]: The file set is of artifacts, or as
            `FileSetStore.accept_page`.
        Raises [`db.FileSetStateError`], [`db.FileSetLimitError`]: As `FileSetStore.accept_page`.
        """
        left = False
        try:
            with self._allowed(
                principal,
                as_uuid(file_set_id, "file_set_id"),
                Action.FILE_SET_PAGE_PUT,
                "accept a page",
            ) as grant:
                if grant.found.kind == "artifacts":
                    raise FileSetStateError(_RUN_OWN_SET)
                found = self.store.accept_page(
                    grant.found.id,
                    number,
                    sha256,
                    files=files,
                    bytes=bytes,
                    size=size,
                    limits=limits,
                    conn=grant.conn,
                )
                # The store has waited for the locks of its rows since the role was read
                # in `_allowed`: a support grant may have ended in that wait.
                if self._role_in(grant.cursor, found.project_id, principal.user_id) is None:
                    raise _LeftTheProject
        except _LeftTheProject:
            left = True
        if left:
            # The transaction has been rolled back, so the page is not accepted. The
            # refusal is recorded once it has ended, as the other refusals are.
            self._refuse(
                principal,
                Action.FILE_SET_PAGE_PUT,
                Decision(False, "not_a_member"),
                grant.found.project_id,
            )
        return FileSetView.of(found, names=True)

    def seal(
        self,
        principal: Principal,
        file_set_id: UUID | str,
        manifest_sha256: str,
        *,
        limits: FileLimits,
        kept: bool = False,
    ) -> FileSetView:
        """
        Seals a file set. Only the User who made it seals it. It expires as the Project
        says, or as the deployment does when the Project sets no days. To seal it kept,
        the caller must also have the right to mark it kept. A file set of artifacts
        is not sealed by a caller: its pages and its seal are the Controller's own
        act for a run.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`], [`db.FileSetHashError`]: The file set is of
            artifacts, or as `FileSetStore.seal`.
        """
        with self._allowed(
            principal, as_uuid(file_set_id, "file_set_id"), Action.FILE_SET_SEAL, "seal a file set"
        ) as grant:
            # The refusal is recorded once the transaction has ended, so the record
            # of it is kept although nothing else is.
            second = (
                decide(principal, grant.role, Action.FILE_SET_KEEP, self._target(grant.found))
                if kept
                else ALLOW
            )
            if second:
                if grant.found.kind == "artifacts":
                    raise FileSetStateError(_RUN_OWN_SET)
                days = self._days(grant, limits)
                found = self.store.seal(
                    grant.found.id,
                    manifest_sha256,
                    retention_days=days,
                    kept=kept,
                    conn=grant.conn,
                )
                self._record(
                    grant.cursor,
                    principal,
                    "file_set.sealed",
                    found.project_id,
                    {"kept": found.kept, "retention_days": days, **_totals(found)},
                    resource_id=str(found.id),
                )
        if not second:
            self._refuse(principal, Action.FILE_SET_KEEP, second, grant.found.project_id)
        self.audit.seal()
        return FileSetView.of(found, names=True)

    def _days(self, grant: _Grant, limits: FileLimits) -> int:
        """How many days a file set of this Project stays: the days of the Project,
        or else those of the deployment."""
        days = self.store.retention_days(grant.found.project_id, conn=grant.conn)
        return limits.retention_days if days is None else days

    def set_kept(
        self, principal: Principal, file_set_id: UUID | str, kept: bool, *, limits: FileLimits
    ) -> FileSetView:
        """
        Marks a file set that is ready kept, so that it does not expire, or not kept. The
        User who made it while they are not a viewer, and the Owners and Admins.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`]: As `FileSetStore.set_kept`.
        """
        with self._allowed(
            principal,
            as_uuid(file_set_id, "file_set_id"),
            Action.FILE_SET_KEEP,
            "mark a file set kept",
        ) as grant:
            found = self.store.set_kept(
                grant.found.id, kept, retention_days=self._days(grant, limits), conn=grant.conn
            )
            if found.kept != grant.found.kept:
                self._record(
                    grant.cursor,
                    principal,
                    "file_set.keep_changed",
                    found.project_id,
                    {"kept": found.kept},
                    resource_id=str(found.id),
                )
        self.audit.seal()
        return FileSetView.of(found, names=True)

    def request_deletion(
        self, principal: Principal, file_set_id: UUID | str, *, remove_names: bool = False
    ) -> FileSetView:
        """
        Asks for the deletion of a file set, with or without its names. The User who made
        the file set, whoever their role is now, and the Owners and Admins.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`]: As `FileSetStore.request_deletion`.
        """
        with self._allowed(
            principal,
            as_uuid(file_set_id, "file_set_id"),
            # The two rights have the same callers, and are checked as one: the
            # one asked for when the names go with the deletion.
            Action.FILE_SET_NAMES_REMOVE if remove_names else Action.FILE_SET_DELETE,
            "ask for the deletion of a file set",
        ) as grant:
            found = self.store.request_deletion(
                grant.found.id, remove_names=remove_names, conn=grant.conn
            )
            self._record(
                grant.cursor,
                principal,
                "file_set.delete_requested",
                found.project_id,
                {"from_state": grant.found.state, "remove_names": remove_names, **_totals(found)},
                resource_id=str(found.id),
            )
            self._names_removed(principal, grant, found)
        self.audit.seal()
        return FileSetView.of(found, names=True)

    def _names_removed(self, principal: Principal, grant: _Grant, found: FileSet) -> None:
        """Records that the names went in this act, when they did."""
        if grant.found.names_removed_at is None and found.names_removed_at is not None:
            self._record(
                grant.cursor,
                principal,
                "file_set.names_removed",
                found.project_id,
                {"state": found.state, **_totals(found)},
                resource_id=str(found.id),
            )

    def remove_names(self, principal: Principal, file_set_id: UUID | str) -> FileSetView:
        """
        Removes the names of a file set whose deletion was asked or that is deleted. The
        User who made it while they are not a viewer, and the Owners and Admins. The
        names go only with a deletion or after it: the store refuses another state.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`]: The file set is not `deleting` or `deleted`.
        """
        with self._allowed(
            principal,
            as_uuid(file_set_id, "file_set_id"),
            Action.FILE_SET_NAMES_REMOVE,
            "remove the names of a file set",
        ) as grant:
            found = self.store.remove_names(grant.found.id, conn=grant.conn)
            self._names_removed(principal, grant, found)
        self.audit.seal()
        return FileSetView.of(found, names=True)

    def held_bytes(self, principal: Principal, project_id: UUID | str) -> int:
        """
        The bytes the file sets of the Project hold together, for every member of it.

        Raises [`db.FileSetNotFoundError`]: No Project with that ID that is not deleted,
            or the caller is not a member of it.
        """
        pid = as_uuid(project_id, "project_id")
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "read what a Project holds") as cursor,
        ):
            role = self._role_in(cursor, pid, principal.user_id)
            seen = decide(principal, role, Action.FILE_SET_SEE)
            held = self.store.held_bytes(pid)
        if not seen:
            self._refuse(principal, Action.FILE_SET_SEE, seen, pid, hidden=_NO_PROJECT)
        return held
