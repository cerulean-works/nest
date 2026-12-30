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

The acts on the objects of a set in the bucket (PR 4a) take a
[`file_objects.FileSetObjects`]. A page is written to the bucket outside any
transaction, after a short read of the right and checks that need no bucket; the
row of the page is accepted after that in a transaction, as before. A link is
given only for a file of an accepted page, read from the bucket. The bucket is
never read or listed while a transaction is open: a slow bucket then holds no
connection of the pool, and other acts of the Controller go on. A failure of
the bucket changes nothing and writes no row of the audit log.

The file list and the download links of a file set (PR 4a-2) are given only
while the set is `ready`: before the seal, the Controller has not checked that
every file is in the bucket, and a set asked for deletion gives none. Both
are read in one short transaction that locks nothing: the right, then one page
of the manifest from the bucket, which must hash to the page the Controller
accepted. Each call is recorded.
"""

from __future__ import annotations

import builtins
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, NoReturn
from uuid import UUID

from psycopg.pq import TransactionStatus

from ..audit import AuditLog, PendingEvent
from ..db._transaction import as_uuid, transaction
from ..db.connection import Database, DatabaseError
from ..db.file_sets import (
    FileLimits,
    FileSet,
    FileSetHashError,
    FileSetNotFoundError,
    FileSetStateError,
    FileSetStore,
    Page,
)
from ..db.projects import LIVE_MEMBERSHIP_AT_READ
from .policy import ALLOW, Action, Decision, Principal, Target, decide
from .service import HIDDEN_REASONS, AccessDeniedError, Authorizer

if TYPE_CHECKING:
    import psycopg

    # Imported where they are used, not here: `nest.manifest` and `nest.files`
    # import `nest.archive`, which imports this package while it is loaded.
    from ..file_objects import FileSetObjects, Link
    from ..manifest import Entry

__all__ = ["FileRecord", "FileSetService", "FileSetView", "MissingFile"]

_NO_SET = "No file set with that ID"
_NO_PROJECT = "No Project with that ID that is not deleted"
_LOCK_PROJECT = "SELECT 1 FROM projects WHERE id = %s AND deleted_at IS NULL FOR NO KEY UPDATE"
# The statement of `Authorizer.role_in`, with one change: the clock of the database is
# read at this statement and not at the start of the transaction. A support grant that
# ends while the caller waits for a lock is then refused. `tests/test_authz.py` holds
# this statement to the Authorizer's.
_ROLE_QUERY = (
    "SELECT m.role FROM project_memberships m "
    "JOIN projects p ON p.id = m.project_id AND p.deleted_at IS NULL "
    "JOIN users u ON u.id = m.user_id AND u.status = 'active' "
    "WHERE m.project_id = %s AND m.user_id = %s AND " + LIVE_MEMBERSHIP_AT_READ
)
# What a caller gets who asks to make a file set of artifacts.
_NO_ARTIFACTS = (
    "Only a file set of inputs is made through a caller: a file set of artifacts is "
    "made by the Controller for a run"
)
# What a caller gets who sends a page of a file set of artifacts, or seals one.
_RUN_OWN_SET = (
    "The pages of a file set of artifacts are the Controller's own act for a run: "
    "no caller sends a page of it or seals it"
)


@dataclass(frozen=True)
class FileSetView:
    """A file set as its caller may see it. `label` and `manifest_sha256` are `None`
    for a caller who may not read the names of the file set."""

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
    manifest_sha256: str | None = None
    kept: bool | None = None
    expires_at: datetime | None = None

    @classmethod
    def of(cls, found: FileSet, *, names: bool) -> FileSetView:
        """The view of a file set the store read. Its label and hash need `names`."""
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
            found.manifest_sha256 if names else None,
            found.kept,
            found.expires_at,
        )


_NO_UPLOADING = "is given no upload link and lists no missing file"
_NO_READY = "gives no file list and no download link"
# The states in which `FileSetStore.seal` seals a file set.
_OPEN_STATES = ("uploading", "collecting")
_SEALED_ALREADY = (
    "A file set that is ready is sealed already: the hash or the mark of keeping asked "
    "is not the one it has; delete the set and start a new one"
)
_NO_STORE = "no file store is set for this Controller"


@dataclass(frozen=True)
class MissingFile:
    """A file of an accepted page of a file set that is not in the bucket, or is
    there with another size than its record. Its place is where the file has in
    the file set."""

    place: int
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class FileRecord:
    """One file of a page of the manifest of a file set that is ready: its place
    in the set, its path, its size and its SHA-256, as the record of the page
    says. The place is where the file has in the set, over every page."""

    place: int
    path: str
    size: int
    sha256: str


DEFAULT_DAYS = "default"
"""In a row of the audit, the days of the deployment, where the column holds NULL;
the function that writes a row strips a null value from the details."""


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


def _same_seal(found: FileSet, manifest_sha256: str, kept: bool) -> bool:
    """One rule for the two places where a seal meets its file set: before the
    check of the files (`_seal_checked`) and again under the locks after it
    ([`FileSetService.seal`]).

    Answers whether the file set is `ready` with the hash and the mark of
    keeping that are asked for: the seal asked is the one it has. A file set
    that is not `ready` answers `False`.

    Raises [`db.FileSetStateError`]: The file set is `ready` with another hash or
        another mark of keeping.
    """
    if found.state != "ready":
        return False
    if found.manifest_sha256 == manifest_sha256 and found.kept == kept:
        return True
    raise FileSetStateError(_SEALED_ALREADY)


class FileSetService:
    """The file sets of the Projects, each act allowed to its caller and recorded.

    A caller who is not a member of the Project gets the same answer for a file set
    that exists and for one that does not exist, but the two answers do not take
    the same time: the first reads the row of the file set, and the second does not.

    Args:
        database ([`db.Database`]): The Controller's database.
        store ([`db.FileSetStore`], *optional*): Defaults to one on `database`.
        authorizer ([`authz.Authorizer`], *optional*): Records the refusals.
        audit ([`audit.AuditLog`], *optional*): Seals the events after each act.
        objects ([`file_objects.FileSetObjects`], *optional*): The rules of the
            bucket for the files of a set. None says that the file store is off
            for this Controller: the acts that need the bucket are refused as
            "unavailable, try again".
    """

    def __init__(
        self,
        database: Database,
        store: FileSetStore | None = None,
        authorizer: Authorizer | None = None,
        audit: AuditLog | None = None,
        objects: FileSetObjects | None = None,
    ):
        self.database = database
        self.store = store or FileSetStore(database)
        self.authorizer = authorizer or Authorizer(database)
        self.audit = audit or AuditLog(database)
        self.objects = objects

    def _objects(self) -> FileSetObjects:
        """The rules of the bucket. A Controller with the file store off has none."""
        from ..file_objects import FileSetStoreUnavailableError

        if self.objects is None:
            raise FileSetStoreUnavailableError(_NO_STORE)
        return self.objects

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

    def _record(
        self,
        cursor: psycopg.Cursor[Any],
        principal: Principal,
        event: str,
        project_id: UUID,
        details: Mapping[str, object],
        *,
        resource_type: str = "file_set",
        resource_id: str | None = None,
    ) -> PendingEvent:
        """Records an allowed act in the transaction of it. The row says where the
        call came from, as the row of a refusal does, and holds no secret.

        Answers the event. The act that records keeps it in the list of its
        events and gives that list to [`audit.AuditLog.log_and_seal`] after its
        transaction block ended without an error: its line is written then, and
        not when the block is left with an error.
        """
        return self.audit.record_on(
            cursor,
            event,
            actor_user_id=principal.user_id,
            session_id=principal.session_id,
            project_id=project_id,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details,
        )

    @contextmanager
    def _transaction(self, what: str) -> Generator[tuple[psycopg.Connection, psycopg.Cursor[Any]]]:
        """Opens the transaction of an act that records: a connection of the pool, and
        the transaction on it.

        Raises [`db.DatabaseError`]: The transaction is not open (`INTRANS`)
            when the block ends. Three cases leave it so: a statement failed and
            the block caught its error (the transaction is in error); the
            transaction was rolled back by hand (the connection is idle); the
            connection was lost or closed (its status is unknown to the
            driver). In none of them can the commit that ends the block commit
            the work of the act, and the driver raises nothing. So the helper
            looks before the connection goes back and commits: the act ends
            with an error, reports no change that was not made and writes no
            line.
        """
        with self.database.connection() as conn:
            with transaction(self.database, conn, what) as cursor:
                yield conn, cursor
            if conn.info.transaction_status != TransactionStatus.INTRANS:
                raise DatabaseError(
                    f"Cannot {what} in {self.database.describe()}: its transaction is "
                    "not open at the end of the block, and nothing of it was committed"
                )

    @contextmanager
    def _allowed(
        self,
        principal: Principal,
        file_set_id: UUID,
        action: Action,
        what: str,
        *,
        by_store: bool = False,
    ) -> Generator[_Grant]:
        """Runs the block in one transaction only if the caller may do `action` now.

        The transaction is opened by [`FileSetService._transaction`], which ends
        the act with an error when its transaction is not open at the end of
        the block.

        The row of the Project is locked first; the role of the caller and the row
        of the file set are read after the lock, so a removal or a demotion of the
        caller, or another act on the file set, cannot come between the check and
        the change.

        Args:
            by_store (`bool`, *optional*): The store locks and reads the row of
                the file set itself, later in the block, as the page of a
                manifest does. The block then gets the row as it was read before
                the lock of the Project.
        """
        refused: tuple[Action, Decision, UUID] | None = None
        with self._transaction(what) as (conn, cursor):
            seen = self.store.get(file_set_id, conn=conn)
            cursor.execute(_LOCK_PROJECT, (seen.project_id,))
            # Another act on the file set may have committed while this one waited
            # for the Project: the row is read again, locked, for the decision, the
            # block and the events. A page is the exception: the store locks the
            # settings of the Project before the row of the set, reads that row
            # itself and answers it as it is then.
            found = seen if by_store else self.store.get(file_set_id, conn=conn, lock=True)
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
        with self._reading(principal, file_set_id, "read a file set") as read:
            found, role = read.found, read.role
            seen = decide(principal, role, Action.FILE_SET_SEE)
            names = decide(principal, role, Action.FILE_SET_READ, self._target(found))
            view = FileSetView.of(found, names=bool(names))
        if not seen:
            self._refuse(principal, Action.FILE_SET_SEE, seen, found.project_id)
        return view

    @contextmanager
    def _reading(
        self, principal: Principal, file_set_id: UUID | str, what: str
    ) -> Generator[_Grant]:
        """The file set and the role of the caller, read in one transaction that
        locks nothing. The block can read more through the same transaction."""
        ident = as_uuid(file_set_id, "file_set_id")
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, what) as cursor,
        ):
            found = self.store.get(ident, conn=conn)
            yield _Grant(cursor, found, self._role_in(cursor, found.project_id, principal.user_id))

    def pages(self, principal: Principal, file_set_id: UUID | str) -> builtins.list[Page]:
        """
        The pages of the manifest the Controller accepted, for the creator of the file
        set and for the Owners and Admins of its Project.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        """
        with self._reading(principal, file_set_id, "read the pages of a manifest") as read:
            found, role = read.found, read.role
            allowed = decide(principal, role, Action.FILE_SET_READ, self._target(found))
            if allowed:
                pages = self.store.pages(found.id, conn=read.conn)
        if not allowed:
            self._refuse(principal, Action.FILE_SET_READ, allowed, found.project_id)
        return pages

    def manifest_page(self, principal: Principal, file_set_id: UUID | str, number: int):
        """
        The records of page `number` of the manifest of a file set that is ready,
        each with the place of its file in the set: the file list of the set, one
        page at a time. The creator of the file set, and the Owners and Admins of
        its Project, read it. A file set of artifacts that is ready is read by the
        same right.

        The page is read from the bucket and must hash to the page the
        Controller accepted. It is read after the transaction that read the
        right, the state and the rows of the pages, outside any transaction.
        Each call is recorded once the read ended well: the event
        `file_set.listed` holds the number of the page and how many records it
        holds, never a path.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`]: The file set is not `ready`, or the page
            was not accepted. No row is written.
        Raises [`file_objects.FileSetStoreUnavailableError`]: The bucket could not
            be read, or this Controller has the file store off. No row is written.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        allowed = Decision(False, "not_a_member")
        with self._reading(principal, ident, "read a page of the file list") as read:
            allowed = decide(principal, read.role, Action.FILE_SET_READ, self._target(read.found))
            if allowed:
                if read.found.state != "ready":
                    raise FileSetStateError(f"A file set that is {read.found.state} {_NO_READY}")
                # What the rows of the pages say is read in the transaction; the
                # page itself is read from the bucket after it, outside it.
                accepted = self._accepted_page(read.found, number, read.conn)
        if not allowed:
            self._refuse(principal, Action.FILE_SET_READ, allowed, read.found.project_id)
        placed = self._placed_page(read.found, number, accepted)
        records = [
            FileRecord(place, entry.path, entry.size, entry.sha256) for place, entry in placed
        ]
        # The event is written after the read ended well, in a transaction of its
        # own that decides the right and the state again under the locks.
        events: list[PendingEvent] = []
        with self._allowed(principal, ident, Action.FILE_SET_READ, "record a page read") as grant:
            if grant.found.state != "ready":
                raise FileSetStateError(f"A file set that is {grant.found.state} {_NO_READY}")
            events.append(
                self._record(
                    grant.cursor,
                    principal,
                    "file_set.listed",
                    grant.found.project_id,
                    {"page": number, "files": len(records)},
                    resource_id=str(grant.found.id),
                )
            )
        self.audit.log_and_seal(events)
        return records

    def download_links(self, principal: Principal, file_set_id: UUID | str, number: int):
        """
        One link to download a file for each record of page `number` of the
        manifest of a file set that is ready, each signed for its file in the
        bucket only. The creator of the file set, and the Owners and Admins of its
        Project, ask for them. A caller finds a path in the file list
        ([`FileSetService.manifest_page`]) and asks for the page that holds it.

        Asking for download links is no activity on the file set. The page is
        read from the bucket after the transaction that read the right, the
        state and the rows of the pages, outside any transaction. The links are
        signed after that read, under the locks, once the right and the state
        are decided again, as the links of an upload are. The event
        `file_set.links.issued` is written once the read and the signings ended
        well, with the direction `download`, the number of the page and counts; no
        link or path is recorded.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`]: As `manifest_page`. No row is written.
        Raises [`file_objects.FileSetStoreUnavailableError`]: As `manifest_page`.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        allowed = Decision(False, "not_a_member")
        with self._reading(principal, ident, "read a page before download links") as read:
            allowed = decide(principal, read.role, Action.FILE_SET_READ, self._target(read.found))
            if allowed:
                if read.found.state != "ready":
                    raise FileSetStateError(f"A file set that is {read.found.state} {_NO_READY}")
                accepted = self._accepted_page(read.found, number, read.conn)
        if not allowed:
            self._refuse(principal, Action.FILE_SET_READ, allowed, read.found.project_id)
        # Outside the transaction: the page is read from the bucket, then the
        # links are signed.
        placed = self._placed_page(read.found, number, accepted)
        events: list[PendingEvent] = []
        with self._allowed(
            principal, ident, Action.FILE_SET_READ, "record download links"
        ) as grant:
            if grant.found.state != "ready":
                raise FileSetStateError(f"A file set that is {grant.found.state} {_NO_READY}")
            # Under the locks, after the right and the state are decided again,
            # the links are signed, as `upload_links` signs its links.
            links = self._objects().download_links(str(grant.found.id), placed)
            events.append(
                self._record(
                    grant.cursor,
                    principal,
                    "file_set.links.issued",
                    grant.found.project_id,
                    {
                        "direction": "download",
                        "page": number,
                        "links": len(links),
                        "bytes": sum(entry.size for _, entry in placed),
                    },
                    resource_id=str(grant.found.id),
                )
            )
        self.audit.log_and_seal(events)
        return links

    def list(
        self, principal: Principal, project_id: UUID | str, *, after: UUID | str | None = None
    ) -> builtins.list[FileSetView]:
        """
        The file sets of a Project, newest first, 100 at a time; `after`, the ID of
        the last file set of a page, asks for the next page. A file set that is
        `deleted` is not listed. Every member of the Project lists them, viewers
        too. The label comes only with the right to read the names of that file
        set. Nothing is recorded: listing the sets of a Project shows no file name.

        Raises [`db.FileSetNotFoundError`]: No Project with that ID that is not
            deleted, the caller is not a member of it, or `after` is not the ID of
            a file set of this Project.
        Raises [`authz.AccessDeniedError`]: The session of the caller may not see
            the file sets of the Project.
        """
        pid = as_uuid(project_id, "project_id")
        views: list[FileSetView] = []
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "list the file sets of a Project") as cursor,
        ):
            role = self._role_in(cursor, pid, principal.user_id)
            seen = decide(principal, role, Action.FILE_SET_SEE)
            if seen:
                views = [
                    FileSetView.of(
                        found,
                        names=bool(
                            decide(principal, role, Action.FILE_SET_READ, self._target(found))
                        ),
                    )
                    for found in self.store.list(pid, after=after, conn=cursor.connection)
                ]
        if not seen:
            self._refuse(principal, Action.FILE_SET_SEE, seen, pid, hidden=_NO_PROJECT)
        return views

    def upload_links(
        self, principal: Principal, file_set_id: UUID | str, number: int
    ) -> builtins.list[Link]:
        """
        One link to send a file for each record of page `number` of the manifest, a
        page the Controller accepted. Only the User who made the file set asks for
        them, and only while the file set is `uploading`: a link given for a set
        that is not would outlive its seal. A set that is not `uploading` is
        refused before the bucket is read for anything, and again under the
        locks before a link is signed. Each link is signed for the key, the size
        and the SHA-256 of its file and lets the file not be replaced.

        Asking marks activity on the file set, so that a set is not deleted as
        idle while its files are still being sent. The time of that activity is the
        clock of the database when it is written, after the last link was signed and
        in the same transaction, with the row of the set still locked; it never goes
        back. The event `file_set.links.issued` is written with the direction
        `upload`, the number of the page and counts; no link or path is recorded.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`]: The file set is not `uploading`, or the
            page was not accepted.
        Raises [`file_objects.FileSetStoreUnavailableError`]: The bucket could not
            be read, or this Controller has the file store off.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        allowed = Decision(False, "not_a_member")
        with self._reading(principal, ident, "read a page before links are given") as read:
            allowed = decide(
                principal, read.role, Action.FILE_SET_PAGE_PUT, self._target(read.found)
            )
            if allowed:
                # The state is refused here, before the bucket is asked for
                # anything; it is decided again under the locks below.
                if read.found.state != "uploading":
                    raise FileSetStateError(
                        f"A file set that is {read.found.state} {_NO_UPLOADING}"
                    )
                # What the rows of the pages say is read in the transaction; the
                # page itself is read from the bucket after it, outside it.
                accepted = self._accepted_page(read.found, number, read.conn)
        if not allowed:
            self._refuse(principal, Action.FILE_SET_PAGE_PUT, allowed, read.found.project_id)
        placed = self._placed_page(read.found, number, accepted)
        events: list[PendingEvent] = []
        with self._allowed(
            principal, ident, Action.FILE_SET_PAGE_PUT, "give upload links"
        ) as grant:
            if grant.found.state != "uploading":
                raise FileSetStateError(f"A file set that is {grant.found.state} {_NO_UPLOADING}")
            links = self._objects().upload_links(str(grant.found.id), placed)
            found = self.store.touched(grant.found.id, conn=grant.conn)
            events.append(
                self._record(
                    grant.cursor,
                    principal,
                    "file_set.links.issued",
                    found.project_id,
                    {
                        "direction": "upload",
                        "page": number,
                        "links": len(links),
                        "bytes": sum(entry.size for _, entry in placed),
                    },
                    resource_id=str(found.id),
                )
            )
        self.audit.log_and_seal(events)
        return links

    def missing(
        self, principal: Principal, file_set_id: UUID | str, number: int
    ) -> builtins.list[MissingFile]:
        """
        The files of page `number` of the manifest, a page the Controller accepted,
        that are not in the bucket or are there with another size than their
        record. Only the User who made the file set asks, and only while the file
        set is `uploading`. No link is given here and nothing is recorded: asking
        which files are missing is not activity on the file set.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`]: The file set is not `uploading`, or the
            page was not accepted.
        Raises [`file_objects.FileSetStoreUnavailableError`]: The bucket could not
            be read, or this Controller has the file store off.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        allowed = Decision(False, "not_a_member")
        with self._reading(principal, ident, "read a page before its files are listed") as read:
            allowed = decide(
                principal, read.role, Action.FILE_SET_PAGE_PUT, self._target(read.found)
            )
            if allowed:
                if read.found.state != "uploading":
                    raise FileSetStateError(
                        f"A file set that is {read.found.state} {_NO_UPLOADING}"
                    )
                accepted = self._accepted_page(read.found, number, read.conn)
        if not allowed:
            self._refuse(principal, Action.FILE_SET_PAGE_PUT, allowed, read.found.project_id)
        # Outside the transaction: the page is read, and only the objects of the
        # places of this page are listed.
        placed = self._placed_page(read.found, number, accepted)
        sizes = self._objects().listed(str(read.found.id), accepted[1], accepted[1] + len(placed))
        return [
            MissingFile(place, entry.path, entry.size, entry.sha256)
            for place, entry in placed
            if sizes.get(place) != entry.size
        ]

    def _accepted_page(
        self, found: FileSet, number: int, conn: psycopg.Connection
    ) -> tuple[str, int]:
        """What the rows of the pages say of page `number` of the manifest of a file
        set: the hash the Controller accepted and the place of its first file. Read
        in the transaction of the caller, on its connection. A page that was accepted
        never changes, so the bucket can be read after the transaction.

        Raises [`db.FileSetStateError`]: No page with that number was accepted.
        """
        pages = self.store.pages(found.id, conn=conn)
        before = sum(page.files for page in pages if page.number < number)
        accepted = [page for page in pages if page.number == number]
        if not accepted:
            raise FileSetStateError(f"Page {number} of the manifest was not accepted")
        return accepted[0].sha256, before

    def _placed_page(
        self, found: FileSet, number: int, accepted: tuple[str, int]
    ) -> builtins.list[tuple[int, Entry]]:
        """The records of the page `accepted` names, each with the place of its file
        in the file set, read from the bucket and checked against the hash the
        Controller accepted. Called outside any transaction.
        """
        from ..file_objects import check_page

        data = self._objects().page(str(found.id), number, accepted[0])
        entries, _ = check_page(data)
        return [(accepted[1] + place, entry) for place, entry in enumerate(entries)]

    # Changes -----------------------------------------------------------------

    def set_days(self, principal: Principal, project_id: UUID | str, days: int | None) -> None:
        """
        Sets how many days the file sets of a Project stay, from 1 to 90, or
        `None` for the days of the deployment. An Owner or an Admin of the
        Project sets them, in a browser session.

        The same days again change nothing: no row of the event and no change of
        the time of the row. A change writes the event
        `project.file_settings.updated` with the days after the change
        (`retention_days`) and those before it (`was`); the word `"default"`
        stands for the days of the deployment, as a row holds no null value.
        The Commander ruled on the days of a Project
        of #527: "The same days again: no event and no change." and "The event
        holds both values".

        A lower number does not move the time of a file set that is sealed.
        The Commander ruled: "A lower number doesn't move the time of a sealed
        set."

        Raises [`db.FileSetNotFoundError`]: No Project with that ID that is not
            deleted, or the caller is not a member of it.
        Raises [`authz.AccessDeniedError`].
        Raises `ValueError`: `days` is not `None` and not a whole number from
            1 to 90. The right is checked first, so a caller without it never
            learns whether a number is valid.
        """
        pid = as_uuid(project_id, "project_id")
        decision = Decision(False, "not_a_member")
        events: list[PendingEvent] = []
        with self._transaction("set the days of a Project") as (conn, cursor):
            cursor.execute(_LOCK_PROJECT, (pid,))
            role = self._role_in(cursor, pid, principal.user_id)
            decision = decide(principal, role, Action.PROJECT_FILE_SETTINGS_UPDATE)
            if decision:
                # A `bool` is an `int` in Python and would pass the store.
                if days is not None and type(days) is not int:
                    raise ValueError("days must be a whole number from 1 to 90, or None")
                # The value in place is read under the lock of the Project, so
                # two calls that ask for other days do not both write an event.
                was = self.store.retention_days(pid, conn=conn)
                if was != days:
                    self.store.set_retention_days(pid, days, conn=conn)
                    events.append(
                        self._record(
                            cursor,
                            principal,
                            "project.file_settings.updated",
                            pid,
                            {
                                "retention_days": DEFAULT_DAYS if days is None else days,
                                "was": DEFAULT_DAYS if was is None else was,
                            },
                            resource_type="project",
                        )
                    )
        if not decision:
            self._refuse(
                principal, Action.PROJECT_FILE_SETTINGS_UPDATE, decision, pid, hidden=_NO_PROJECT
            )
        self.audit.log_and_seal(events)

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
        member. Only a file set of `inputs` is made through a caller: the right is
        checked first, and `kind` is then refused with a `ValueError` for anything
        else. The Controller makes a file set of artifacts itself for a run, with
        its pages and its seal (part 7 of #527); the store takes one for that act.

        Raises [`db.FileSetNotFoundError`]: No Project with that ID that is not deleted,
            or the caller is not a member of it.
        Raises [`authz.AccessDeniedError`], [`db.FileSetLimitError`].
        Raises `ValueError`: `kind` is not `inputs`.
        """
        pid = as_uuid(project_id, "project_id")
        decision = Decision(False, "not_a_member")
        found: FileSetView | None = None
        events: list[PendingEvent] = []
        with self._transaction("make a file set") as (conn, cursor):
            cursor.execute(_LOCK_PROJECT, (pid,))
            role = self._role_in(cursor, pid, principal.user_id)
            decision = decide(principal, role, Action.FILE_SET_CREATE)
            if decision:
                if kind != "inputs":
                    raise ValueError(_NO_ARTIFACTS)
                made = self.store.create(
                    pid, principal.user_id, kind, limits=limits, label=label, conn=conn
                )
                events.append(
                    self._record(
                        cursor,
                        principal,
                        "file_set.created",
                        pid,
                        {"kind": made.kind},
                        resource_id=str(made.id),
                    )
                )
                found = FileSetView.of(made, names=True)
        if found is None:
            self._refuse(principal, Action.FILE_SET_CREATE, decision, pid, hidden=_NO_PROJECT)
        self.audit.log_and_seal(events)
        return found

    def put_page(
        self, principal: Principal, file_set_id: UUID | str, data: bytes, *, limits: FileLimits
    ) -> FileSetView:
        """
        Accepts the next page of the manifest of a file set. Only the User who made the
        file set sends its pages. The page is its bytes: the Controller reads the
        number and the totals of the page from them and takes none from the caller.
        No page accepted is recorded: a sealed set is. A file set of artifacts takes
        no page from a caller: its pages are the Controller's own act for a run.

        The page reaches the bucket before the database, as the ruling orders. In a
        short read with no lock the right is checked first. Then, without the
        bucket, the page is checked: its form, a file of at most 64 MiB, a file set
        that is `uploading`, the number of the page due and the limits. A page
        refused here is written nowhere. Then its bytes go to the bucket, outside
        any transaction. Then the row of the page is accepted in a transaction,
        which decides the right again under the locks. A failure of the bucket
        changes nothing and writes no row of the audit log.

        The role is read again under the lock of the Project when the page is
        accepted, and that lock is enough, as the ruling says: a caller is the
        member they were when the lock of the Project became theirs.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`], [`db.FileSetLimitError`]: The page is not
            the next one or takes the Project over its limit, before anything is
            written; or as `FileSetStore.accept_page`, after the locks.
        Raises [`manifest.InvalidManifest`], [`file_objects.FileSetTooLargeError`]:
            The page is not in the exact form of a page, or lists a file over
            64 MiB.
        Raises [`file_objects.FileSetStoreUnavailableError`]: The bucket could not
            be written, or this Controller has the file store off.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        allowed = Decision(False, "not_a_member")
        with self._reading(principal, ident, "look at a file set before a page") as read:
            allowed = decide(
                principal, read.role, Action.FILE_SET_PAGE_PUT, self._target(read.found)
            )
            if allowed:
                checked = self._page_checked(read, data, limits)
        if not allowed:
            self._refuse(principal, Action.FILE_SET_PAGE_PUT, allowed, read.found.project_id)
        # Outside any transaction: the object is written first.
        self._objects().put_page(str(ident), checked[0], data)
        return self._page_accepted(principal, ident, checked, data, limits)

    def _page_checked(
        self, read: _Grant, data: bytes, limits: FileLimits
    ) -> tuple[int, int, int, int]:
        """Checks a page the caller may send against the file set as it was read,
        without the lock and without the bucket. Answers the number of the page and
        what it lists: the number, its files, their bytes and its own size.

        Raises [`db.FileSetStateError`]: The file set is of artifacts or is not
            `uploading`, or as `FileSetStore.check_page`.
        Raises [`db.FileSetLimitError`]: As `FileSetStore.check_page`.
        """
        from ..file_objects import check_page

        entries, number = check_page(data)
        if read.found.kind == "artifacts":
            raise FileSetStateError(_RUN_OWN_SET)
        if read.found.state != "uploading":
            raise FileSetStateError(f"A file set that is {read.found.state} takes no page")
        files = len(entries)
        total = sum(entry.size for entry in entries)
        self.store.check_page(
            read.found.id,
            number,
            files=files,
            bytes=total,
            size=len(data),
            limits=limits,
            conn=read.conn,
        )
        return number, files, total, len(data)

    def _page_accepted(
        self,
        principal: Principal,
        ident: UUID,
        page: tuple[int, int, int, int],
        data: bytes,
        limits: FileLimits,
    ) -> FileSetView:
        """Accepts in a transaction the page whose bytes are in the bucket."""
        from ..manifest import page_hash

        number, files, total, size = page
        with self._allowed(
            principal,
            ident,
            Action.FILE_SET_PAGE_PUT,
            "accept a page",
            by_store=True,
        ) as grant:
            found = self.store.accept_page(
                grant.found.id,
                number,
                page_hash(data),
                files=files,
                bytes=total,
                size=size,
                limits=limits,
                conn=grant.conn,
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

        The seal comes in this order. First, in a short read with no lock: the
        right, then the checks that need no bucket, which are the kind of the
        set, its state and the hash the caller gives against the hashes of the
        pages accepted. Then, outside any transaction, the check of the files
        against the manifest, on the thread that serves this call and under the
        gate of the Controller ([`file_objects.SEAL_GATE`]): so one seal is
        checked at a time in a Controller, and a second caller gets
        [`file_objects.FileSetBusyError`] at once. The pages and the parsed
        manifest are freed before the last transaction begins, which decides the
        right again under the locks and seals the set as before. A check that
        fails changes nothing and writes no row: the set stays as it was, and
        the caller is told which files are wrong. A seal of a large set can hold
        one thread of the server for a while.

        A seal asked again on a file set that is `ready`, with the same hash
        and the same mark of keeping, answers the sealed set: no second check
        and no second event. The Commander ruled on PR 4a-2 of #527: "If the set
        is `ready` already and its creator asks for the same seal with the same
        hash, the answer is the sealed set, with no second event and no second
        check. Another hash, or another value for `kept`, is refused." The same
        rule is asked again under the locks: a seal that read the set `uploading`
        and finds it `ready` after its check, because another seal of the same
        set ended meanwhile, is answered as sealed, with no change and no
        event; one with another hash or another mark of keeping is refused.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`], [`db.FileSetHashError`]: The file set is of
            artifacts, is in a state that takes no seal, has no page, or the
            hash is not the hash of the accepted pages; before the bucket is
            read, or as `FileSetStore.seal`, after the locks. No row is written.
        Raises [`file_objects.FileSetFilesError`]: The files in the bucket are
            not those of the pages, or the pages break a rule that holds over
            all of them (the reason `manifest`). The set stays open.
        Raises [`file_objects.FileSetBusyError`], [`file_objects.FileSetStoreUnavailableError`]:
            Another check runs in this Controller, or the bucket could not be
            read, or this Controller has the file store off.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        allowed = Decision(False, "not_a_member")
        second = Decision(False, "not_a_member")
        sealed: FileSetView | None = None
        hashes: builtins.list[str] | None = None
        with self._reading(principal, ident, "look at a file set before its seal") as read:
            allowed = decide(principal, read.role, Action.FILE_SET_SEAL, self._target(read.found))
            if allowed and kept:
                second = decide(
                    principal, read.role, Action.FILE_SET_KEEP, self._target(read.found)
                )
            elif allowed:
                second = ALLOW
            if allowed and second:
                hashes = self._seal_checked(read, manifest_sha256, kept)
                sealed = FileSetView.of(read.found, names=True) if hashes is None else None
        if not allowed:
            self._refuse(principal, Action.FILE_SET_SEAL, allowed, read.found.project_id)
        if not second:
            self._refuse(principal, Action.FILE_SET_KEEP, second, read.found.project_id)
        if sealed is not None:
            return sealed
        # Outside any transaction and with no row locked: the check reads the bucket.
        self._objects().check(str(ident), hashes or [])
        sealed = None
        events: list[PendingEvent] = []
        with self._allowed(principal, ident, Action.FILE_SET_SEAL, "seal a file set") as grant:
            # The refusal is recorded once the transaction has ended, so the record
            # of it is kept although nothing else is.
            under = (
                decide(principal, grant.role, Action.FILE_SET_KEEP, self._target(grant.found))
                if kept
                else ALLOW
            )
            if under and _same_seal(grant.found, manifest_sha256, kept):
                # Another seal of this set ended while this one was checked: the set
                # is sealed as asked, and this seal changes nothing and writes no row.
                sealed = FileSetView.of(grant.found, names=True)
            elif under:
                days = self._days(grant, limits)
                found = self.store.seal(
                    grant.found.id,
                    manifest_sha256,
                    retention_days=days,
                    kept=kept,
                    conn=grant.conn,
                )
                events.append(
                    self._record(
                        grant.cursor,
                        principal,
                        "file_set.sealed",
                        found.project_id,
                        {"kept": found.kept, "retention_days": days, **_totals(found)},
                        resource_id=str(found.id),
                    )
                )
        if not under:
            self._refuse(principal, Action.FILE_SET_KEEP, under, grant.found.project_id)
        if sealed is not None:
            return sealed
        self.audit.log_and_seal(events)
        return FileSetView.of(found, names=True)

    def _seal_checked(
        self, read: _Grant, manifest_sha256: str, kept: bool
    ) -> builtins.list[str] | None:
        """Checks a seal the caller may ask for against the file set and its pages as
        they were read, without the bucket. Answers the hashes of the pages
        accepted, which the check of the files reads; `None` when the seal is
        the one the file set has already.

        Raises [`db.FileSetStateError`]: The file set is of artifacts, takes no
            seal in its state, or is sealed already with another hash or another
            mark of keeping.
        Raises [`db.FileSetHashError`]: As `FileSetStore.seal`.
        """
        found = read.found
        if found.kind == "artifacts":
            raise FileSetStateError(_RUN_OWN_SET)
        if _same_seal(found, manifest_sha256, kept):
            return None
        if found.state not in _OPEN_STATES:
            raise FileSetStateError(
                f"A file set that is {found.state} is not sealed: it is not uploading or collecting"
            )
        pages = self.store.pages(found.id, conn=read.conn)
        if not pages:
            raise FileSetStateError(
                "A file set with no page is not sealed: a manifest has at least one page"
            )
        from ..manifest import manifest_hash

        if manifest_hash(page.sha256 for page in pages) != manifest_sha256:
            raise FileSetHashError(
                f"The hash the sender expects is not the hash of the {len(pages)} pages "
                "the Controller accepted; the file set is not sealed and stays open"
            )
        return [page.sha256 for page in pages]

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

        A call that asks for the mark the file set has already changes nothing: the
        file set is answered as it stands and no row is written. The time of
        expiry is set from the days of the Project only when a kept file set
        stops being kept.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`]: As `FileSetStore.set_kept`.
        """
        events: list[PendingEvent] = []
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
                events.append(
                    self._record(
                        grant.cursor,
                        principal,
                        "file_set.keep_changed",
                        found.project_id,
                        {"kept": found.kept},
                        resource_id=str(found.id),
                    )
                )
        self.audit.log_and_seal(events)
        return FileSetView.of(found, names=True)

    def request_deletion(
        self, principal: Principal, file_set_id: UUID | str, *, remove_names: bool = False
    ) -> FileSetView:
        """
        Asks for the deletion of a file set, with or without its names. The User who made
        the file set, whoever their role is now, and the Owners and Admins.

        A deletion asked again is answered as the set stands, and no row is written,
        as nothing changed. With the names, when they are still there on a set that is
        `deleting` or `deleted`, they are removed and `file_set.names_removed` is
        written alone. The right is checked first in every case.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`]: The file set is `deleted` and its names are
            not asked for, or are gone already. No row is written.
        """
        events: list[PendingEvent] = []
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
            # A deletion asked again changes nothing and is recorded by no row;
            # the names, when they go, are recorded alone.
            if grant.found.state != found.state:
                events.append(
                    self._record(
                        grant.cursor,
                        principal,
                        "file_set.delete_requested",
                        found.project_id,
                        {
                            "from_state": grant.found.state,
                            "remove_names": remove_names,
                            **_totals(found),
                        },
                        resource_id=str(found.id),
                    )
                )
            self._names_removed(principal, grant, found, events)
        self.audit.log_and_seal(events)
        return FileSetView.of(found, names=True)

    def _names_removed(
        self,
        principal: Principal,
        grant: _Grant,
        found: FileSet,
        events: builtins.list[PendingEvent],
    ) -> None:
        """Records that the names went in this act, when they did, in `events`."""
        if grant.found.names_removed_at is None and found.names_removed_at is not None:
            events.append(
                self._record(
                    grant.cursor,
                    principal,
                    "file_set.names_removed",
                    found.project_id,
                    {"state": found.state, **_totals(found)},
                    resource_id=str(found.id),
                )
            )

    def remove_names(self, principal: Principal, file_set_id: UUID | str) -> FileSetView:
        """
        Removes the names of a file set whose deletion was asked or that is deleted. The
        User who made it, whoever their role is now, and the Owners and Admins. The
        names go only with a deletion or after it: the store refuses another state.

        Raises [`db.FileSetNotFoundError`], [`authz.AccessDeniedError`]: As `get`.
        Raises [`db.FileSetStateError`]: The file set is not `deleting` or `deleted`.
        """
        events: list[PendingEvent] = []
        with self._allowed(
            principal,
            as_uuid(file_set_id, "file_set_id"),
            Action.FILE_SET_NAMES_REMOVE,
            "remove the names of a file set",
        ) as grant:
            found = self.store.remove_names(grant.found.id, conn=grant.conn)
            self._names_removed(principal, grant, found, events)
        self.audit.log_and_seal(events)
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
            if seen:
                # On the connection of the act: a second one is not taken.
                held = self.store.held_bytes(pid, conn=cursor.connection)
        if not seen:
            self._refuse(principal, Action.FILE_SET_SEE, seen, pid, hidden=_NO_PROJECT)
        return held

    def days(self, principal: Principal, project_id: UUID | str) -> int | None:
        """
        The days the Project set for its file sets, or `None` when the days of
        the deployment apply to it. Every member reads them, viewers too.
        Nothing is recorded: a read of the days is no change.

        Raises [`db.FileSetNotFoundError`]: No Project with that ID that is not
            deleted, or the caller is not a member of it.
        Raises [`authz.AccessDeniedError`]: The session of the caller may not
            read the Project.
        """
        pid = as_uuid(project_id, "project_id")
        days: int | None = None
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "read the days of a Project") as cursor,
        ):
            role = self._role_in(cursor, pid, principal.user_id)
            seen = decide(principal, role, Action.PROJECT_READ)
            if seen:
                days = self.store.retention_days(pid, conn=cursor.connection)
        if not seen:
            self._refuse(principal, Action.PROJECT_READ, seen, pid, hidden=_NO_PROJECT)
        return days
