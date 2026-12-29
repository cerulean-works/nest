"""
File sets of #527 (migration 0057): what the Controller keeps about a batch of
files in the file store, and the limit of a Project.

A file set is the inputs of runs or the artifacts of one run. The store holds
the files and the pages of the manifest; these tables hold the state, the totals
and the hash of each page, and never a path of a user's files.

The states and their moves are held by the database (see the migration). This
module checks each rule first and answers a typed error; a change made by direct
SQL that breaks a rule is refused by a trigger.

The limit of bytes of a Project is checked when a page is accepted, as a new
file set holds no bytes. The row of the Project's file settings is locked for
the transaction, so two transactions that accept a page for one Project at the
same time cannot both pass at the limit: the second reads the bytes of the
first. The same lock is taken when a file set is made, for the limit of the
sets that are uploading.

The rights of the caller are not checked here: `nest.authz.FileSetService`
checks them and writes the audit events. It gives the store the IDs of the User
and the Project it has checked.

`start_collection` and `accept_page` are also the Controller's own act for a run
of the Project: the login node sends the pages of the artifacts of that run. The
checks the Commander asked for on that path (the login node the run was admitted
on, the set the Controller made for that run, and an audit event that names the run
and the recorded submitter) come with PR 7.
"""

from __future__ import annotations

import builtins
import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from psycopg import sql

from ._transaction import as_uuid, transaction

if TYPE_CHECKING:
    import psycopg

    from .connection import Database

__all__ = [
    "FILE_SET_BYTES",
    "FILE_SET_FILES",
    "FILE_SET_PAGES",
    "FILE_SET_PAGE_BYTES",
    "FILE_SET_PAGE_FILES",
    "FILE_SET_STATES",
    "OPEN_FILE_SETS",
    "UPLOADING_IDLE_DAYS",
    "FileLimits",
    "FileSet",
    "FileSetError",
    "FileSetHashError",
    "FileSetLimitError",
    "FileSetNotFoundError",
    "FileSetStateError",
    "FileSetStore",
    "Page",
]

FILE_SET_STATES = (
    "uploading",
    "collecting",
    "ready",
    "pending",
    "failed",
    "deleting",
    "deleted",
)
"""Every state of a file set, as the check of the migration holds them."""

FILE_SET_FILES = 100_000
"""The most files one file set holds: the `SET_FILES` of `nest.manifest`."""

FILE_SET_PAGES = 1_000
"""The most pages the manifest of one file set holds: the `SET_PAGES` of
`nest.manifest`."""

FILE_SET_BYTES = 128 * 1024 * 1024
"""The most bytes the pages of one manifest hold together: the `SET_MANIFEST_BYTES`
of `nest.manifest`."""

FILE_SET_PAGE_FILES = 1_000
"""The most files one page of a manifest lists: the `PAGE_FILES` of `nest.manifest`."""

FILE_SET_PAGE_BYTES = 1024 * 1024
"""The most bytes one page of a manifest holds: the `PAGE_BYTES` of `nest.manifest`."""

# The five numbers above are copies, not imports: `nest.manifest` imports
# `nest.archive`, which imports this package, so importing it here is a cycle.
# A test fails when a copy differs from the number it copies.

OPEN_FILE_SETS = 100
"""The most file sets in `uploading` one Project has at a time."""

LIST_ROWS = 100
"""The rows one call of `FileSetStore.list` answers, at the most."""

UPLOADING_IDLE_DAYS = 7
"""Days after its last activity that a file set still in `uploading` is deleted,
as it was never sealed. The sweep of a later PR reads the time."""

_OPEN_STATES = ("uploading", "collecting")
"""The states in which a file set takes a page."""

_ALL_BUT_DELETED = FILE_SET_STATES[:-1]
"""Every state from which a deletion can be asked."""

_WRITES = {
    "state": sql.SQL("state = %s"),
    "failure": sql.SQL("failure = %s"),
    "label": sql.SQL("label = %s"),
}
"""How `_change` writes each column it may change with a value. The columns come
from this table alone, never from a caller."""

_NOW_WRITES = {
    "names_removed_at": sql.SQL("names_removed_at = now()"),
}
"""The columns `_change` writes with the time of the database, as of the start
of the transaction."""

_ACTIVITY = sql.SQL("last_activity_at = %s, updated_at = GREATEST(updated_at, %s)")
"""What a change that marks activity writes: one time, read with the row locked
right before the statement and given twice. It is the clock of the database at
that reading and not the start of the transaction, since the act that marks
the activity (the signing of the links) ends after that start. The old time
stays when it is later, and `updated_at` is written from the same value."""

_UPDATES = {
    False: sql.SQL("UPDATE file_sets SET {}, updated_at = now() WHERE id = %s"),
    True: sql.SQL("UPDATE file_sets SET {} WHERE id = %s"),
}
"""The statements of `_change`: the first for any change, the second for one that
marks activity, which writes `updated_at` itself."""

_NOW = object()
"""A value for `_change` that writes the time of the database."""

_NO_SET = "No file set with that ID"
"""What is said when there is no file set the caller names: the same text
wherever it comes from, so no call tells whether an ID is a file set
elsewhere."""

_HEX64 = frozenset("0123456789abcdef")


class FileSetError(ValueError):
    """A file set cannot be made, changed or read as asked."""


class FileSetHashError(FileSetError):
    """
    The hash of the manifest that the sender expects is not the hash of the pages
    the Controller accepted. The file set is not sealed and stays open.

    The caller tells the sender. The set still takes its pages, so the pages that
    are missing can be sent and the seal asked for again; when the pages accepted
    are not those the sender hashed, the caller asks for the deletion of the set,
    and the sender makes a new one.
    """


class FileSetNotFoundError(FileSetError):
    """There is no file set or Project with that ID."""


class FileSetStateError(FileSetError):
    """The state of the file set, or its contents, refuses what is asked."""


class FileSetLimitError(FileSetError):
    """
    The limit of the Project refuses.

    Attributes:
        reason (`str`): `limit` when the bytes do not fit; `sets` when the
            Project has its file sets in `uploading` already.
    """

    reason: str

    def __init__(self, reason: str):
        super().__init__(f"The limit of the Project is reached: {reason}")
        self.reason = reason


@dataclass(frozen=True)
class FileLimits:
    """
    What a Project may hold, from the settings of the deployment.

    Attributes:
        project_bytes (`int`): The most bytes the file sets of a Project hold
            together: their files and the pages of their manifests
            (`NEST_FILES_PROJECT_BYTES`).
        retention_days (`int`): How many days a sealed file set that is not kept
            stays, from 1 to 90: the value of the Project, or else
            `NEST_FILES_RETENTION_DAYS`.
        open_sets (`int`): The most file sets in `uploading` at a time.
    """

    project_bytes: int
    retention_days: int
    open_sets: int = OPEN_FILE_SETS

    def __post_init__(self) -> None:
        if self.project_bytes < 1:
            raise ValueError("project_bytes must be at least 1")
        if not 1 <= self.retention_days <= 90:
            raise ValueError("retention_days must be from 1 to 90")
        if self.open_sets < 1:
            raise ValueError("open_sets must be at least 1")


@dataclass(frozen=True)
class FileSet:
    """One row of `file_sets`. The times are those of the database's clock."""

    id: UUID
    project_id: UUID
    kind: str
    state: str
    created_by_user_id: UUID
    label: str
    files: int
    bytes: int
    pages: int
    manifest_bytes: int
    manifest_sha256: str | None
    kept: bool
    expires_at: datetime | None
    failure: str | None
    names_removed_at: datetime | None
    last_activity_at: datetime
    created_at: datetime
    updated_at: datetime
    sealed_at: datetime | None


@dataclass(frozen=True)
class Page:
    """One row of `file_set_pages`: a page of the manifest the Controller accepted."""

    number: int
    sha256: str
    files: int
    bytes: int
    size: int
    accepted_at: datetime


_COLUMNS = (
    "id, project_id, kind, state, created_by_user_id, label, files, bytes, pages, "
    "manifest_bytes, manifest_sha256, kept, expires_at, failure, names_removed_at, "
    "last_activity_at, created_at, updated_at, sealed_at"
)
"""The columns of `file_sets`, in the order of the fields of `FileSet`."""


_FileSets = list[FileSet]
"""A list of file sets. The class has a method named `list`, so its own
annotations use this name."""


def _file_set(row: dict[str, Any]) -> FileSet:
    return FileSet(**{name: row[name] for name in FileSet.__dataclass_fields__})


def _digest(value: str, name: str) -> str:
    """`value` when it is the hash of a page or of a manifest: 64 lowercase hex letters."""
    if len(value) != 64 or not set(value) <= _HEX64:
        raise ValueError(f"{name} must be 64 lowercase hex letters")
    return value


def _manifest_hash(page_hashes: Iterable[str]) -> str:
    """
    The hash of a manifest: over the raw 32 bytes of each page hash, in order.

    A copy of the lines of `nest.manifest.manifest_hash`, which this module
    cannot import (a cycle, as for the numbers above); a test holds the two to
    each other. The hashes come from `file_set_pages`, where a check holds each
    to 64 lowercase hex letters.
    """
    whole = hashlib.sha256()
    for text in page_hashes:
        whole.update(bytes.fromhex(text))
    return whole.hexdigest()


def _page_totals(files: int, bytes: int, size: int) -> None:
    """Checks the totals of a page that need no row: its counts and its size."""
    if files < 0 or bytes < 0 or size < 1:
        raise ValueError("A page lists a count from 0 and has a size from 1 byte")
    if files > FILE_SET_PAGE_FILES or size > FILE_SET_PAGE_BYTES:
        raise FileSetStateError("A page lists at most 1,000 files and is at most 1 MiB")


class FileSetStore:
    """
    Writes and reads the file sets of the Projects, with the limit of a Project.

    Args:
        database ([`db.Database`]): The Controller's database.
    """

    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _read(cursor: psycopg.Cursor[Any], ident: UUID, *, lock: bool = False) -> dict[str, Any]:
        """The row of the file set, locked when `lock`; `FileSetNotFoundError` without one."""
        row = cursor.execute(
            f"SELECT {_COLUMNS} FROM file_sets WHERE id = %s" + (" FOR UPDATE" if lock else ""),
            (ident,),
        ).fetchone()
        if row is None:
            raise FileSetNotFoundError(_NO_SET)
        return row

    @staticmethod
    def _require_project(cursor: psycopg.Cursor[Any], project_id: UUID) -> None:
        """The Project exists and is not deleted, locked for the transaction. Call
        this before `_lock_project`: the row of the settings points at the Project,
        so it cannot be made for a Project that is not there."""
        found = cursor.execute(
            "SELECT 1 FROM projects WHERE id = %s AND deleted_at IS NULL FOR SHARE", (project_id,)
        ).fetchone()
        if found is None:
            raise FileSetNotFoundError("No Project with that ID that is not deleted")

    @staticmethod
    def _lock_project(cursor: psycopg.Cursor[Any], project_id: UUID) -> None:
        """
        Locks the row of the Project's file settings for this transaction, and
        makes it first when the Project has none. Every transaction that adds
        to what a Project holds takes this lock before it reads what the Project
        holds, so two of them at the same time see each other's bytes.
        """
        cursor.execute(
            "INSERT INTO project_file_settings (project_id) VALUES (%s) "
            "ON CONFLICT (project_id) DO NOTHING",
            (project_id,),
        )
        cursor.execute(
            "SELECT project_id FROM project_file_settings WHERE project_id = %s FOR UPDATE",
            (project_id,),
        )

    @staticmethod
    def _held(cursor: psycopg.Cursor[Any], project_id: UUID) -> int:
        """The bytes the file sets of the Project hold, of every set that is not `deleted`."""
        row = cursor.execute(
            "SELECT COALESCE(sum(bytes + manifest_bytes), 0) AS held FROM file_sets "
            "WHERE project_id = %s AND state <> 'deleted'",
            (project_id,),
        ).fetchone()
        assert row is not None
        return int(row["held"])

    def get(
        self,
        file_set_id: UUID | str,
        *,
        conn: psycopg.Connection | None = None,
        lock: bool = False,
    ) -> FileSet:
        """
        The file set with that ID, as it is when the statement runs.

        Args:
            file_set_id: Its ID.
            lock (`bool`, *optional*): Locks its row for the transaction, and so waits
                for a transaction that holds it: the file set is then read as that
                transaction made it. Take the lock of the Project, and that of its
                file settings, before this one.
            conn (`psycopg.Connection`, *optional*): The caller's transaction.

        Raises:
            [`db.FileSetNotFoundError`]: There is no file set with that ID.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        with transaction(self.database, conn, "read a file set") as cursor:
            return _file_set(self._read(cursor, ident, lock=lock))

    def pages(
        self, file_set_id: UUID | str, *, conn: psycopg.Connection | None = None
    ) -> builtins.list[Page]:
        """
        The pages of the manifest the Controller accepted, by number.

        Args:
            file_set_id: The file set.
            conn (`psycopg.Connection`, *optional*): The caller's transaction.

        Raises [`db.FileSetNotFoundError`]: There is no file set with that ID.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        with transaction(self.database, conn, "read the pages of a manifest") as cursor:
            self._read(cursor, ident)
            rows = cursor.execute(
                "SELECT number, sha256, files, bytes, size, accepted_at FROM file_set_pages "
                "WHERE file_set_id = %s ORDER BY number",
                (ident,),
            ).fetchall()
        return [Page(**row) for row in rows]

    def list(
        self,
        project_id: UUID | str,
        *,
        after: UUID | str | None = None,
        conn: psycopg.Connection | None = None,
    ) -> _FileSets:
        """
        The file sets of a Project, those `deleted` left out, newest first, in
        pages of `LIST_ROWS`. A page ends with the oldest row it holds; `after`, the ID
        of that row, asks for the next page. A caller that asks for one page after
        the other, each time with the last ID it had, sees every set once.

        Args:
            project_id: The Project.
            after (`UUID` | `str`, *optional*): No page before this one: the page
                starts at the newest set when unset.
            conn (`psycopg.Connection`, *optional*): The caller's transaction.

        Raises:
            [`db.FileSetNotFoundError`]: `after` is not the ID of a file set of
                this Project.
        """
        pid = as_uuid(project_id, "project_id")
        cursor_id = as_uuid(after, "after") if after else None
        with transaction(self.database, conn, "list the file sets of a Project") as cursor:
            # One statement finds the cursor in this Project or nowhere, and
            # both answers say the same: a file set of another Project and no
            # file set at all.
            found = (
                cursor_id is not None
                and cursor.execute(
                    "SELECT 1 FROM file_sets WHERE project_id = %s AND id = %s", (pid, cursor_id)
                ).fetchone()
            )
            if cursor_id is not None and not found:
                raise FileSetNotFoundError(_NO_SET)
            rows = cursor.execute(
                f"SELECT {_COLUMNS} FROM file_sets WHERE project_id = %s "
                "AND state <> 'deleted' "
                "AND (%s::uuid IS NULL OR (created_at, id) < "
                "(SELECT created_at, id FROM file_sets WHERE id = %s)) "
                "ORDER BY created_at DESC, id DESC LIMIT %s",
                (pid, cursor_id, cursor_id, LIST_ROWS),
            ).fetchall()
        return [_file_set(row) for row in rows]

    def held_bytes(self, project_id: UUID | str, *, conn: psycopg.Connection | None = None) -> int:
        """
        The bytes the file sets of a Project hold together: the files and the
        pages of their manifests, of every file set that is not `deleted`. A
        file set whose deletion was asked still counts: its files can be in the
        store until it is `deleted`.

        Args:
            project_id: The Project.
            conn (`psycopg.Connection`, *optional*): The caller's transaction.
        """
        pid = as_uuid(project_id, "project_id")
        with transaction(self.database, conn, "read the bytes a Project holds") as cursor:
            return self._held(cursor, pid)

    def create(
        self,
        project_id: UUID | str,
        user_id: UUID | str,
        kind: str,
        *,
        limits: FileLimits,
        label: str = "",
        conn: psycopg.Connection | None = None,
    ) -> FileSet:
        """
        Makes an empty file set of the Project, made by the User: `uploading` for
        inputs, `pending` for artifacts.

        Args:
            project_id, user_id: As the Controller checked them. The User is
                written from `user_id` and never from a field a caller sent.
            kind (`str`): `inputs` or `artifacts`.
            limits ([`db.FileLimits`]): What the Project may hold.
            label (`str`, *optional*): A label of at most 200 characters, with no
                control character (U+0000 to U+001F and U+007F to U+009F).
            conn (`psycopg.Connection`, *optional*): The caller's transaction.

        Raises:
            [`db.FileSetNotFoundError`]: No Project with that ID that is not deleted.
            [`db.FileSetLimitError`]: The Project has as many file sets in
                `uploading` as `limits.open_sets` allows and this one would be the
                next; `reason` is `sets`. A set of artifacts is `pending` and is
                not refused.
            `ValueError`: `kind` is neither of the two, the label is over 200
                characters or it holds a control character.
        """
        pid = as_uuid(project_id, "project_id")
        uid = as_uuid(user_id, "user_id")
        if kind not in ("inputs", "artifacts"):
            raise ValueError("kind must be inputs or artifacts")
        if len(label) > 200:
            raise ValueError("A label has at most 200 characters")
        # The rule of a path in a manifest. It is imported here, in the function:
        # `nest.manifest` imports this package's neighbours at its own import.
        from ..manifest import has_control

        if has_control(label):
            raise ValueError("A label has no control character")
        ident = uuid4()
        with transaction(self.database, conn, "make a file set") as cursor:
            self._require_project(cursor, pid)
            self._lock_project(cursor, pid)
            open_sets = cursor.execute(
                "SELECT count(*) AS sets FROM file_sets WHERE project_id = %s AND state = 'uploading'",
                (pid,),
            ).fetchone()
            assert open_sets is not None
            # A set of artifacts starts as `pending`, so it is never one of the
            # sets in `uploading` that the limit counts.
            if kind == "inputs" and int(open_sets["sets"]) >= limits.open_sets:
                raise FileSetLimitError("sets")
            cursor.execute(
                "INSERT INTO file_sets (id, project_id, kind, state, created_by_user_id, label) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (ident, pid, kind, "uploading" if kind == "inputs" else "pending", uid, label),
            )
            row = self._read(cursor, ident)
        return _file_set(row)

    def check_page(
        self,
        file_set_id: UUID | str,
        number: int,
        *,
        files: int,
        bytes: int,
        size: int,
        limits: FileLimits,
        conn: psycopg.Connection | None = None,
    ) -> None:
        """
        Checks that page `number` could be accepted now, as `accept_page` checks it,
        and writes nothing. It locks no row, so the answer says what the file set
        is when the statement runs. The service checks a page here before its
        bytes are written to the bucket: a page that is refused reaches neither
        the bucket nor the database.

        Raises: As `accept_page`, and [`db.FileSetLimitError`] also for a file
            set of artifacts, which here fails nothing.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        _page_totals(files, bytes, size)
        with transaction(self.database, conn, "check a page of a manifest") as cursor:
            row = self._read(cursor, ident)
            if self._check_page(cursor, ident, row, number, files, bytes, size, limits):
                raise FileSetLimitError("limit")

    def _check_page(
        self,
        cursor: psycopg.Cursor[Any],
        ident: UUID,
        row: dict[str, Any],
        number: int,
        files: int,
        bytes: int,
        size: int,
        limits: FileLimits,
    ) -> bool:
        """Checks a page against the row of its file set, read without a lock or
        with one. Answers whether it takes the Project over its limit."""
        if row["state"] not in _OPEN_STATES:
            raise FileSetStateError(f"A file set that is {row['state']} takes no page")
        if number != row["pages"]:
            raise FileSetStateError(
                f"Page {number} of the manifest comes where page {row['pages']} is due"
            )
        if row["pages"] >= FILE_SET_PAGES:
            raise FileSetStateError(f"A manifest holds at most {FILE_SET_PAGES} pages")
        if row["files"] + files > FILE_SET_FILES:
            raise FileSetStateError(f"A file set holds at most {FILE_SET_FILES} files")
        if row["manifest_bytes"] + size > FILE_SET_BYTES:
            raise FileSetStateError(f"A manifest holds at most {FILE_SET_BYTES} bytes of pages")
        return self._held(cursor, row["project_id"]) + bytes + size > limits.project_bytes

    def accept_page(
        self,
        file_set_id: UUID | str,
        number: int,
        sha256: str,
        *,
        files: int,
        bytes: int,
        size: int,
        limits: FileLimits,
        conn: psycopg.Connection | None = None,
    ) -> FileSet:
        """
        Accepts a page of the manifest as the next page of the file set. The
        trigger of the migration then grows the totals of the file set.

        The bytes of the files the page lists and the size of the page itself
        count towards the limit of the Project. For inputs, a page over the
        limit is refused and the file set stays as it was. For artifacts, the
        file set becomes `failed` with the reason `limit`: the files stay on
        the cluster, and a new collection works once there is room. Then nothing
        is raised: the file set is returned as it is then, `failed`. The caller
        commits as after any page, so a caller with its own `conn` cannot lose
        the `failed` by rolling back on an error.

        Args:
            file_set_id: The file set.
            number (`int`): The number of the page; the first is 0.
            sha256 (`str`): The hash of the page, as `nest.manifest.page_hash`
                gives it: 64 lowercase hex letters.
            files (`int`): How many files the page lists.
            bytes (`int`): How many bytes those files hold together.
            size (`int`): The size of the page itself, in bytes.
            limits ([`db.FileLimits`]): What the Project may hold.
            conn (`psycopg.Connection`, *optional*): The caller's transaction.

        Raises:
            [`db.FileSetNotFoundError`]: No file set with that ID.
            [`db.FileSetStateError`]: The file set takes no page in its state, the
                page is not the next one, or it takes the file set over a limit
                of the manifest format.
            [`db.FileSetLimitError`]: The page takes the Project over its limit
                and the file set is one of inputs; `reason` is `limit`. For an
                artifact set nothing is raised: the file set returned is `failed`.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        digest = _digest(sha256, "sha256")
        _page_totals(files, bytes, size)
        with transaction(self.database, conn, "accept a page of a manifest") as cursor:
            self._lock_project(cursor, self._read(cursor, ident)["project_id"])
            row = self._read(cursor, ident, lock=True)
            over = self._check_page(cursor, ident, row, number, files, bytes, size, limits)
            if over and row["kind"] == "inputs":
                raise FileSetLimitError("limit")
            if over:
                # Artifacts: the failure is written and nothing is raised. The
                # file set is returned as it is then, with or without a caller's
                # transaction.
                cursor.execute(
                    "UPDATE file_sets SET state = 'failed', failure = 'limit', "
                    "updated_at = now() WHERE id = %s",
                    (ident,),
                )
            else:
                cursor.execute(
                    "INSERT INTO file_set_pages (file_set_id, number, sha256, files, bytes, size) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (ident, number, digest, files, bytes, size),
                )
            found = self._read(cursor, ident)
        return _file_set(found)

    def _change(
        self,
        cursor: psycopg.Cursor[Any],
        ident: UUID,
        states: tuple[str, ...],
        act: str,
        **values: object,
    ) -> dict[str, Any]:
        """Changes a file set that is in one of `states`, with its row locked."""
        row = self._read(cursor, ident, lock=True)
        if row["state"] not in states:
            raise FileSetStateError(f"A file set that is {row['state']} {act}")
        pieces: list[sql.SQL] = []
        args: list[object] = []
        activity = False
        for column, value in values.items():
            if value is _NOW and column == "last_activity_at":
                activity = True
                continue
            if value is _NOW:
                pieces.append(_NOW_WRITES[column])
            else:
                pieces.append(_WRITES[column])
                args.append(value)
        if activity:
            # The row is locked since the top of this method, so the time read here
            # is that of the row the statement changes right after.
            read = cursor.execute(
                "SELECT GREATEST(last_activity_at, clock_timestamp()) AS marked "
                "FROM file_sets WHERE id = %s",
                (ident,),
            ).fetchone()
            assert read is not None
            # The cursors of the store give rows that are dictionaries.
            at = read["marked"]
            pieces.append(_ACTIVITY)
            args += [at, at]
        cursor.execute(
            _UPDATES[activity].format(sql.SQL(", ").join(pieces)),
            (*args, ident),
        )
        return self._read(cursor, ident)

    def touched(
        self, file_set_id: UUID | str, *, conn: psycopg.Connection | None = None
    ) -> FileSet:
        """
        Marks activity on a file set that is `uploading`: its time of last
        activity becomes that of the database at the statement that writes it,
        which comes after the links were signed, and never goes back. The sweep
        reads the time to delete a set that was never sealed, so every act that
        gives an upload link calls this.

        Raises:
            [`db.FileSetStateError`]: The file set is not `uploading`.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        with transaction(self.database, conn, "mark activity on a file set") as cursor:
            row = self._change(
                cursor,
                ident,
                ("uploading",),
                "is not one that takes upload links",
                last_activity_at=_NOW,
            )
        return _file_set(row)

    def start_collection(
        self, file_set_id: UUID | str, *, conn: psycopg.Connection | None = None
    ) -> FileSet:
        """
        Starts the collection of an artifact set that is `pending`, or starts one
        again that is `failed`.

        Raises [`db.FileSetStateError`]: The file set is not `pending` or `failed`.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        with transaction(self.database, conn, "start a collection") as cursor:
            row = self._change(
                cursor,
                ident,
                ("pending", "failed"),
                "is not collected: it is not pending or failed",
                state="collecting",
                failure=None,
            )
        return _file_set(row)

    def seal(
        self,
        file_set_id: UUID | str,
        manifest_sha256: str,
        *,
        retention_days: int,
        kept: bool = False,
        conn: psycopg.Connection | None = None,
    ) -> FileSet:
        """
        Seals a file set that is uploading or collecting: it becomes `ready` with
        the hash of its manifest, and it expires `retention_days` days from now
        unless it is kept.

        `manifest_sha256` is the hash the sender expects. Under the lock of the
        row of the file set the store makes the hash of the manifest itself, from
        the hashes of the pages the Controller accepted, in their order, as
        `nest.manifest.manifest_hash` makes it. No page is accepted while the lock
        is held, so that hash covers exactly the pages that are sealed. The two
        hashes must be the same: a sealed set cannot be corrected afterwards. The
        database holds both as well, for a seal made by direct SQL.

        Args:
            file_set_id: The file set.
            manifest_sha256 (`str`): The hash of the manifest as the sender gives
                it: 64 lowercase hex letters.

        Raises:
            [`db.FileSetStateError`]: The file set is not uploading or
                collecting, or it has no page: a manifest has at least one page.
            [`db.FileSetHashError`]: The hash the sender expects is not the hash
                of the accepted pages. The file set stays open.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        digest = _digest(manifest_sha256, "manifest_sha256")
        if not 1 <= retention_days <= 90:
            raise ValueError("retention_days must be from 1 to 90")
        expires = "NULL" if kept else "now() + make_interval(days => %s)"
        with transaction(self.database, conn, "seal a file set") as cursor:
            row = self._read(cursor, ident, lock=True)
            if row["state"] not in _OPEN_STATES:
                raise FileSetStateError(
                    f"A file set that is {row['state']} is not sealed: "
                    "it is not uploading or collecting"
                )
            pages = cursor.execute(
                "SELECT sha256 FROM file_set_pages WHERE file_set_id = %s ORDER BY number",
                (ident,),
            ).fetchall()
            if not pages:
                raise FileSetStateError(
                    "A file set with no page is not sealed: a manifest has at least one page"
                )
            if _manifest_hash(page["sha256"] for page in pages) != digest:
                raise FileSetHashError(
                    f"The hash the sender expects is not the hash of the {len(pages)} pages "
                    "the Controller accepted; the file set is not sealed and stays open"
                )
            cursor.execute(
                "UPDATE file_sets SET state = 'ready', sealed_at = now(), manifest_sha256 = %s, "
                f"kept = %s, expires_at = {expires}, updated_at = now() WHERE id = %s",
                (digest, kept, ident) if kept else (digest, kept, retention_days, ident),
            )
            found = self._read(cursor, ident)
        return _file_set(found)

    def set_kept(
        self,
        file_set_id: UUID | str,
        kept: bool,
        *,
        retention_days: int,
        conn: psycopg.Connection | None = None,
    ) -> FileSet:
        """
        Marks a ready file set kept, so that it does not expire, or not kept, so
        that it expires `retention_days` days after it was sealed. A call that
        asks for the mark the file set has already changes nothing: its row is
        answered as it stands, with its time of expiry.

        Raises [`db.FileSetStateError`]: The file set is not `ready`.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        if not 1 <= retention_days <= 90:
            raise ValueError("retention_days must be from 1 to 90")
        with transaction(self.database, conn, "mark a file set kept or not kept") as cursor:
            row = self._read(cursor, ident, lock=True)
            if row["state"] != "ready":
                raise FileSetStateError(
                    f"A file set that is {row['state']} is not marked kept: it is not ready"
                )
            if row["kept"] == kept:
                return _file_set(row)
            cursor.execute(
                "UPDATE file_sets SET kept = %s, expires_at = CASE "
                "WHEN %s THEN NULL ELSE sealed_at + make_interval(days => %s) END, "
                "updated_at = now() WHERE id = %s",
                (kept, kept, retention_days, ident),
            )
            found = self._read(cursor, ident)
        return _file_set(found)

    def request_deletion(
        self,
        file_set_id: UUID | str,
        *,
        remove_names: bool = False,
        conn: psycopg.Connection | None = None,
    ) -> FileSet:
        """
        Asks for the deletion of a file set that is not `deleted`: it becomes
        `deleting`, and no new run can use it. The files are removed from the
        store when nothing uses the file set. A set that is `failed` loses its
        reason here: the reason is kept while the state is `failed` only.

        With `remove_names`, the label is removed here and the sweep removes the
        pages of the manifest from the store. The totals, the hash and the audit
        events stay.

        A set whose deletion was asked is answered as it stands: its row does not
        change and no time of activity is marked, as nothing changed. If the names
        are asked for again and are still there, they are removed; the same holds
        for a set that is `deleted`. The Commander ruled on a deletion asked again:
        "The set is answered, and nothing is written, since nothing changed."

        Raises [`db.FileSetStateError`]: The file set is `deleted` and its names
            are not asked for, or are gone already.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        with transaction(self.database, conn, "ask for the deletion of a file set") as cursor:
            row = self._read(cursor, ident, lock=True)
            names_go = remove_names and row["names_removed_at"] is None
            if row["state"] in ("deleting", "deleted"):
                if row["state"] == "deleted" and not names_go:
                    raise FileSetStateError("A file set that is deleted is not deleted again")
                if names_go:
                    row = self._change(
                        cursor,
                        ident,
                        ("deleting", "deleted"),
                        "is not changed",
                        label="",
                        names_removed_at=_NOW,
                    )
                return _file_set(row)
            changes: dict[str, object] = {"state": "deleting", "failure": None}
            if names_go:
                changes.update(label="", names_removed_at=_NOW)
            found = self._change(cursor, ident, _ALL_BUT_DELETED, "is not deleted again", **changes)
        return _file_set(found)

    def remove_names(
        self,
        file_set_id: UUID | str,
        *,
        delete: bool = False,
        conn: psycopg.Connection | None = None,
    ) -> FileSet:
        """
        Removes the names of a file set: its label here, and the sweep removes the
        pages of the manifest from the store, which hold the paths. The totals,
        the hash and the audit events stay.

        The names go with a deletion or after it. A file set that is not
        `deleting` or `deleted` is refused, unless `delete` is set: the deletion
        is asked in the same call then, and a set that is `failed` loses its
        reason as `request_deletion` clears it.

        Raises [`db.FileSetStateError`]: The file set is not `deleting` or `deleted`,
            and `delete` is not set.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        with transaction(self.database, conn, "remove the names of a file set") as cursor:
            row = self._read(cursor, ident, lock=True)
            if row["names_removed_at"] is not None:
                return _file_set(row)
            if row["state"] not in ("deleting", "deleted"):
                if not delete:
                    raise FileSetStateError(
                        "The names of a file set are removed with its deletion or after it: "
                        f"this one is {row['state']}"
                    )
                cursor.execute(
                    "UPDATE file_sets SET state = 'deleting', failure = NULL, updated_at = now() "
                    "WHERE id = %s",
                    (ident,),
                )
            found = self._change(
                cursor,
                ident,
                ("deleting", "deleted"),
                "is not changed",
                label="",
                names_removed_at=_NOW,
            )
        return _file_set(found)

    def mark_deleted(
        self, file_set_id: UUID | str, *, conn: psycopg.Connection | None = None
    ) -> FileSet:
        """
        Marks a file set `deleted`: nothing of it is left in the store. From
        then on it counts no more towards the limit of the Project.

        Raises [`db.FileSetStateError`]: The file set is not `deleting`.
        """
        ident = as_uuid(file_set_id, "file_set_id")
        with transaction(self.database, conn, "mark a file set deleted") as cursor:
            row = self._change(
                cursor,
                ident,
                ("deleting",),
                "is not marked deleted: it is not deleting",
                state="deleted",
            )
        return _file_set(row)

    def retention_days(
        self, project_id: UUID | str, *, conn: psycopg.Connection | None = None
    ) -> int | None:
        """How many days the file sets of the Project stay, or `None` when the
        Project uses the default of the deployment.

        Args:
            project_id: The Project.
            conn (`psycopg.Connection`, *optional*): The caller's transaction.
        """
        pid = as_uuid(project_id, "project_id")
        with transaction(self.database, conn, "read the file settings of a Project") as cursor:
            row = cursor.execute(
                "SELECT retention_days FROM project_file_settings WHERE project_id = %s",
                (pid,),
            ).fetchone()
        return None if row is None else row["retention_days"]

    def set_retention_days(
        self, project_id: UUID | str, days: int | None, *, conn: psycopg.Connection | None = None
    ) -> None:
        """
        Sets how many days the file sets of the Project stay, or `None` for the
        default of the deployment. The row of the settings of the Project is made
        here when the Project has none. The value is used when a file set is sealed;
        one that is sealed keeps its time.

        Raises [`db.FileSetNotFoundError`]: No Project with that ID that is not deleted.
        """
        pid = as_uuid(project_id, "project_id")
        if days is not None and not 1 <= days <= 90:
            raise ValueError("days must be from 1 to 90, or None")
        with transaction(self.database, conn, "set the file settings of a Project") as cursor:
            self._require_project(cursor, pid)
            self._lock_project(cursor, pid)
            cursor.execute(
                "INSERT INTO project_file_settings (project_id, retention_days) VALUES (%s, %s) "
                "ON CONFLICT (project_id) DO UPDATE SET retention_days = EXCLUDED.retention_days, "
                "updated_at = now()",
                (pid, days),
            )
