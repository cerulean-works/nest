"""
The run archive's queue and index, and log excerpts (migration 0045; #392, #431
Phase 1).

Each Platform's archiver ([`archive.RunArchiver`]) queues the final attempts of
its Platform that have no row yet, claims due rows for a lease
([`db.archive.ArchiveIndex.claim`]), and for each records the log excerpts, the
archived and verified objects and the state of each log stream, then marks the
row `archived`, or retries it with backoff until it is `failed`. Reads
([`archive.ArchiveReader`]) use only verified objects. Large bytes never go into
PostgreSQL: the index names objects in the archive store.

Every time is the database's own clock, so replicas agree on what is due.

A claim is fenced: it gives its rows a new lease token, and every write for a row
(an excerpt, an object, a stream, renewing the lease, marking it archived,
retrying or refusing it) goes ahead only while the row is still pending under
that token and its lease has not run out, holding the row against a new claim
until it commits. The row is locked first, and only then are its token, status and
expiry checked, against the database's wall clock at that moment
(`clock_timestamp()`, not the transaction's start), so a write that waited for the
lock past the lease's end is refused. An archiver whose lease ran out writes nothing more, whether
or not another has claimed the row since
([`db.archive.LeaseLost`]). A write that meets a row recorded already with other
metadata is refused ([`db.archive.ArchiveConflict`]) instead of silently kept.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from ..outcome import WORKER_PROTOCOL
from ._transaction import transaction
from .accounting import _CONTROLLER_OPERABLE
from .executions import FINAL_ATTEMPT_STATUSES

if TYPE_CHECKING:
    from .connection import Database

__all__ = [
    "ARCHIVE_STATUSES",
    "LOG_STATES",
    "ArchiveConflict",
    "ArchiveIndex",
    "ArchiveJob",
    "ArchivedObject",
    "ArchivedStream",
    "LeaseLost",
    "LogExcerpt",
    "SweepCopy",
    "SweepJob",
]


class LeaseLost(Exception):
    """The archiver's claim on a row ended: it was claimed again, or finished."""


class ArchiveConflict(ValueError):
    """A row is recorded already with other metadata than a write brings."""


ARCHIVE_STATUSES = ("pending", "archived", "failed")
"""A queued attempt is `pending` (due or retrying), `archived` or `failed`."""

LOG_STATES = ("complete", "complete_truncated", "incomplete")
"""A stream's state: every byte archived, all but a recorded gap, or nothing
(with a reason)."""

_MAX_ERROR = 500
_MAX_BACKOFF_DOUBLINGS = 20


@dataclass(frozen=True)
class ArchiveJob:
    """
    One claimed queue row, with what the archiver needs to read the attempt.

    Attributes:
        attempt_id (`int`), execution_id (`str`), attempt_number (`int`): The attempt.
        project_id (`UUID`), platform_id (`UUID`): Its Project and Platform, for keys.
        slurm_job_id (`int`): Its worker job.
        status (`str`), error_kind (`str | None`): Its final status, to tell whether
            it left a result.
        worker_protocol (`int | None`): Its worker's protocol.
        nodes (`Any`): The `nodes` a distributed call asked for, as requested;
            empty or `None` for a single process.
        build_job_id (`int | None`), environment_id (`str | None`): Its environment
            build's Slurm job and lock, when a build job ran.
        tries (`int`): Earlier tries that did not finish it.
        lease_token (`UUID | None`): The claim's token, which every write for the
            row must carry.
        created_at (`datetime | None`): When the attempt was made.
        worker_log_in_attempt (`bool`), build_log_in_attempt (`bool`): Whether its
            worker and build jobs wrote their logs into its own directory (0047).
    """

    attempt_id: int
    execution_id: str
    attempt_number: int
    project_id: UUID
    platform_id: UUID
    slurm_job_id: int
    status: str
    error_kind: str | None
    worker_protocol: int | None
    nodes: Any
    build_job_id: int | None
    environment_id: str | None
    tries: int
    lease_token: UUID | None = None
    created_at: datetime | None = None
    worker_log_in_attempt: bool = False
    build_log_in_attempt: bool = False

    @property
    def distributed(self) -> bool:
        return bool(self.nodes)

    @property
    def worker_log_owner(self) -> tuple[str, int | None] | None:
        """Where its worker log is, as [`db.Attempt.worker_log_owner`]."""
        if not self.worker_log_in_attempt:
            return None
        own = self.worker_protocol is not None and self.worker_protocol >= WORKER_PROTOCOL
        return self.execution_id, self.attempt_number if own else None

    @property
    def build_log_owner(self) -> tuple[str, int] | None:
        """Where its build log is, as [`db.Attempt.build_log_owner`]."""
        return (self.execution_id, self.attempt_number) if self.build_log_in_attempt else None


@dataclass(frozen=True)
class LogExcerpt:
    """
    The head and tail of one log stream, masked when written.

    Attributes:
        size (`int`): The file's size when it was read.
        head (`str`): Its first bytes (at most 64 KiB, or the whole file when it
            is at most 128 KiB), decoded and masked.
        tail (`str`): Its last bytes from `tail_offset`, decoded and masked; empty
            when the head holds the whole file.
        tail_offset (`int`): Where the tail starts in the file.
    """

    size: int
    head: str
    tail: str
    tail_offset: int


@dataclass(frozen=True)
class ArchivedObject:
    """One verified object: `size` bytes at `object_key`, starting at `byte_offset`
    of its stream (`0` for a manifest or result)."""

    object_key: str
    size: int
    sha256: str
    byte_offset: int = 0

    @property
    def end(self) -> int:
        return self.byte_offset + self.size


@dataclass(frozen=True)
class ArchivedStream:
    """
    A log stream's archived state.

    Attributes:
        state (`str`): One of [`db.archive.LOG_STATES`].
        reason (`str | None`): Why an `incomplete` stream is.
        size (`int | None`): The file's size when it was archived.
        gap (`tuple[int, int] | None`): The bytes not archived, for
            `complete_truncated`.
        segments (`tuple[ArchivedObject, ...]`): Its verified log segments, in
            order.
    """

    state: str
    reason: str | None
    size: int | None
    gap: tuple[int, int] | None
    segments: tuple[ArchivedObject, ...] = ()

    @property
    def readable(self) -> bool:
        return self.state != "incomplete" and bool(self.segments)


@dataclass(frozen=True)
class SweepCopy:
    """
    One cluster file the archive holds whole: a `complete` log stream (`kind`
    `log`, with its `stream`, `rank` and segments in order) or the result
    (`kind` `result`, one object). `size` and `sha256` are the whole file's, as
    archived.
    """

    kind: str
    stream: str | None
    rank: int | None
    size: int
    sha256: str
    objects: tuple[ArchivedObject, ...]


@dataclass(frozen=True)
class SweepJob:
    """
    One archived attempt due for the sweep, with what the sweep needs to name its
    cluster files.

    Attributes:
        attempt_id (`int`), execution_id (`str`), attempt_number (`int`): The attempt.
        slurm_job_id (`int`): Its worker job.
        build_job_id (`int | None`): Its environment build's Slurm job, if one ran.
        worker_log_in_attempt (`bool`), build_log_in_attempt (`bool`): As in
            [`db.archive.ArchiveJob`].
        sweep_token (`UUID | None`): The sweep claim's token, which every renewal
            and the outcome must carry.
        sweep_generation (`int`): The claim's fencing token on the login node:
            higher than every earlier claim's.
    """

    attempt_id: int
    execution_id: str
    attempt_number: int
    slurm_job_id: int
    build_job_id: int | None
    worker_log_in_attempt: bool
    build_log_in_attempt: bool
    sweep_token: UUID | None = None
    sweep_generation: int = 0


class ArchiveIndex:
    """The run archive's queue, index and excerpts of every Platform. Controller-internal."""

    def __init__(self, database: Database):
        self.database = database

    # Queue -----------------------------------------------------------------

    def claim(self, platform_id: UUID | str, *, limit: int, lease: timedelta) -> list[ArchiveJob]:
        """
        Queues the Platform's final attempts that have no row yet (newest first,
        at most `limit` per call), then claims up to `limit` due rows for `lease`.

        Only an attempt the Controller reads with its own credentials is queued
        (Mode A, no HPC binding, not `user_owned`), of an `execution` (a batch
        job's output is wherever its script writes), with a Slurm job ID. Claimed
        rows are due again after `lease`, so a Controller that stops mid-batch
        leaves them due, never lost; rows another replica is claiming are skipped.
        """
        if limit < 1:
            raise ValueError("limit must be at least 1")
        with transaction(self.database, None, "claim run archive jobs") as cursor:
            cursor.execute(
                "INSERT INTO run_archive_jobs (attempt_id, platform_id) "
                "SELECT a.id, a.platform_id FROM execution_attempts a "
                "JOIN executions e USING (execution_id) "
                "WHERE a.platform_id = %(platform)s AND a.status = ANY(%(final)s) "
                "AND a.slurm_job_id IS NOT NULL AND e.kind = 'execution' "
                f"AND {_CONTROLLER_OPERABLE} "
                "AND NOT EXISTS (SELECT 1 FROM run_archive_jobs j WHERE j.attempt_id = a.id) "
                "ORDER BY a.id DESC LIMIT %(limit)s ON CONFLICT (attempt_id) DO NOTHING",
                {"platform": platform_id, "final": list(FINAL_ATTEMPT_STATUSES), "limit": limit},
            )
            rows = cursor.execute(
                "SELECT j.attempt_id, a.execution_id, a.attempt_number, e.project_id, "
                "a.platform_id, a.slurm_job_id, a.status, a.error_kind, a.worker_protocol, "
                "e.requested_options -> 'nodes' AS nodes, "
                "b.slurm_job_id AS build_job_id, b.environment_id, j.tries, "
                "a.created_at, a.worker_log_in_attempt, a.build_log_in_attempt "
                "FROM run_archive_jobs j "
                "JOIN execution_attempts a ON a.id = j.attempt_id "
                "JOIN executions e ON e.execution_id = a.execution_id "
                "LEFT JOIN attempt_environment_builds b ON b.attempt_id = a.id "
                "AND b.source <> 'cache_hit' AND b.slurm_job_id IS NOT NULL "
                "WHERE j.platform_id = %(platform)s AND j.status = 'pending' "
                "AND j.next_attempt_at <= now() "
                "ORDER BY j.next_attempt_at, j.attempt_id LIMIT %(limit)s "
                "FOR UPDATE OF j SKIP LOCKED",
                {"platform": platform_id, "limit": limit},
            ).fetchall()
            token = uuid4()
            if rows:
                cursor.execute(
                    "UPDATE run_archive_jobs SET next_attempt_at = now() + %s, updated_at = now(), "
                    "lease_token = %s WHERE attempt_id = ANY(%s)",
                    (lease, token, [row["attempt_id"] for row in rows]),
                )
        return [ArchiveJob(**row, lease_token=token) for row in rows]

    @staticmethod
    def _held(cursor, attempt_id: int, token: UUID | None, *, exclusive: bool = False) -> bool:
        """
        Locks a row until the transaction ends (a new claim skips it meanwhile),
        then tells whether this archiver still claims it: pending, under `token`,
        and its lease not run out by the database's wall clock now.

        The lock comes first and the check after it, in a statement of its own
        that reads the latest committed row: a predicate evaluated before a lock
        wait, or against the transaction's start time, could pass a lease that
        ran out while the row was locked.
        """
        cursor.execute(
            "SELECT 1 FROM run_archive_jobs WHERE attempt_id = %s "
            + ("FOR UPDATE" if exclusive else "FOR SHARE"),
            (attempt_id,),
        )
        row = cursor.execute(
            "SELECT 1 FROM run_archive_jobs WHERE attempt_id = %s AND status = 'pending' "
            "AND lease_token = %s AND next_attempt_at > clock_timestamp()",
            (attempt_id, token),
        ).fetchone()
        return row is not None

    @classmethod
    def _fence(cls, cursor, attempt_id: int, token: UUID | None) -> None:
        """
        Holds a row this archiver still claims until the transaction ends, or
        raises [`db.archive.LeaseLost`] (see `_held`).
        """
        if not cls._held(cursor, attempt_id, token):
            raise LeaseLost(f"The archive lease on attempt {attempt_id} ended")

    def renew(self, attempt_id: int, token: UUID | None, lease: timedelta) -> None:
        """Extends a claimed row's lease, or raises [`db.archive.LeaseLost`]."""
        with transaction(self.database, None, "renew a run archive lease") as cursor:
            row = (
                self._held(cursor, attempt_id, token, exclusive=True)
                and cursor.execute(
                    "UPDATE run_archive_jobs SET next_attempt_at = clock_timestamp() + %s, "
                    "updated_at = now() WHERE attempt_id = %s RETURNING attempt_id",
                    (lease, attempt_id),
                ).fetchone()
            )
        if not row:
            raise LeaseLost(f"The archive lease on attempt {attempt_id} ended")

    def archived(self, attempt_id: int, token: UUID | None) -> bool:
        """Marks a row this archiver claims `archived`; returns whether it still did."""
        with transaction(self.database, None, "mark a run archived") as cursor:
            row = (
                self._held(cursor, attempt_id, token, exclusive=True)
                and cursor.execute(
                    "UPDATE run_archive_jobs SET status = 'archived', archived_at = now(), "
                    "updated_at = now(), last_error = NULL, lease_token = NULL "
                    "WHERE attempt_id = %s RETURNING attempt_id",
                    (attempt_id,),
                ).fetchone()
            )
        return bool(row)

    def refuse(self, attempt_id: int, token: UUID | None, error: str) -> bool:
        """
        Marks a row this archiver claims `failed` at once, for a reason retrying
        cannot change (such as files whose provenance does not match the attempt);
        returns whether it still claimed it.
        """
        with transaction(self.database, None, "refuse a run archive job") as cursor:
            row = (
                self._held(cursor, attempt_id, token, exclusive=True)
                and cursor.execute(
                    "UPDATE run_archive_jobs SET status = 'failed', tries = tries + 1, "
                    "last_error = %s, updated_at = now(), lease_token = NULL "
                    "WHERE attempt_id = %s RETURNING attempt_id",
                    (error[:_MAX_ERROR], attempt_id),
                ).fetchone()
            )
        return bool(row)

    def retry(
        self,
        attempt_id: int,
        token: UUID | None,
        error: str,
        *,
        backoff: timedelta,
        max_backoff: timedelta,
        max_tries: int,
    ) -> str | None:
        """
        Records a try that did not archive a pending row: due again after
        `backoff` doubled per earlier try (at most `max_backoff`), or `failed`
        once it has had `max_tries`.

        Returns:
            `str | None`: The row's status now, or `None` when this archiver no
                longer claimed it.
        """
        with transaction(self.database, None, "retry a run archive job") as cursor:
            if not self._held(cursor, attempt_id, token, exclusive=True):
                return None
            row = cursor.execute(
                "UPDATE run_archive_jobs SET tries = tries + 1, last_error = %(error)s, "
                "updated_at = now(), lease_token = NULL, "
                "status = CASE WHEN tries + 1 >= %(max)s THEN 'failed' ELSE 'pending' END, "
                "next_attempt_at = now() + LEAST(%(backoff)s * power(2, LEAST(tries, "
                "%(doublings)s)), %(cap)s) "
                "WHERE attempt_id = %(attempt)s RETURNING status",
                {
                    "error": error[:_MAX_ERROR],
                    "max": max_tries,
                    "backoff": backoff,
                    "doublings": _MAX_BACKOFF_DOUBLINGS,
                    "cap": max_backoff,
                    "attempt": attempt_id,
                },
            ).fetchone()
        return row["status"] if row else None

    def backlog(self, platform_id: UUID | str) -> tuple[int, int]:
        """How many rows of a Platform are pending, and how many `failed`."""
        with transaction(self.database, None, "read the run archive backlog") as cursor:
            row = cursor.execute(
                "SELECT count(*) FILTER (WHERE status = 'pending') AS pending, "
                "count(*) FILTER (WHERE status = 'failed') AS failed "
                "FROM run_archive_jobs WHERE platform_id = %s",
                (platform_id,),
            ).fetchone()
        assert row is not None
        return row["pending"], row["failed"]

    # Sweep -------------------------------------------------------------------

    def claim_sweep(
        self, platform_id: UUID | str, *, retention: timedelta, limit: int, lease: timedelta
    ) -> list[SweepJob]:
        """
        Claims, for `lease`, the Platform's `archived` attempts not swept yet that
        ended, and were archived, at least `retention` ago by the database's
        clock (oldest first, at most `limit`), under a new sweep token. A row
        another sweeper holds is skipped while its claim lasts; one whose claim
        ran out is due again. Only an attempt in its own directory (worker
        protocol [`outcome.WORKER_PROTOCOL`] or later) is ever due: an older
        worker's files share one directory per execution.
        """
        if limit < 1 or retention <= timedelta(0) or lease <= timedelta(0):
            raise ValueError("limit, retention and lease must be positive")
        token = uuid4()
        with transaction(self.database, None, "claim attempts for the sweep") as cursor:
            rows = cursor.execute(
                "WITH due AS (SELECT j.attempt_id FROM run_archive_jobs j "
                "JOIN execution_attempts a ON a.id = j.attempt_id "
                "WHERE j.platform_id = %(platform)s AND j.status = 'archived' "
                "AND j.sweep_status IS NULL "
                "AND (j.sweep_lease_until IS NULL OR j.sweep_lease_until <= clock_timestamp()) "
                "AND a.status = ANY(%(final)s) "
                "AND a.slurm_job_id IS NOT NULL AND a.worker_protocol >= %(protocol)s "
                "AND GREATEST(COALESCE(a.finished_at, a.updated_at), j.archived_at) "
                "<= clock_timestamp() - %(retention)s "
                "ORDER BY j.archived_at, j.attempt_id LIMIT %(limit)s "
                "FOR UPDATE OF j SKIP LOCKED), "
                "claimed AS (UPDATE run_archive_jobs j SET sweep_token = %(token)s, "
                "sweep_lease_until = clock_timestamp() + %(lease)s, "
                "sweep_generation = j.sweep_generation + 1, updated_at = now() "
                "FROM due WHERE j.attempt_id = due.attempt_id "
                "RETURNING j.attempt_id, j.sweep_generation) "
                "SELECT c.attempt_id, c.sweep_generation, a.execution_id, a.attempt_number, a.slurm_job_id, "
                "b.slurm_job_id AS build_job_id, a.worker_log_in_attempt, "
                "a.build_log_in_attempt "
                "FROM claimed c JOIN execution_attempts a ON a.id = c.attempt_id "
                "LEFT JOIN attempt_environment_builds b ON b.attempt_id = a.id "
                "AND b.source <> 'cache_hit' AND b.slurm_job_id IS NOT NULL "
                "ORDER BY c.attempt_id",
                {
                    "platform": platform_id,
                    "final": list(FINAL_ATTEMPT_STATUSES),
                    "protocol": WORKER_PROTOCOL,
                    "retention": retention,
                    "limit": limit,
                    "token": token,
                    "lease": lease,
                },
            ).fetchall()
        return [SweepJob(**row, sweep_token=token) for row in rows]

    @staticmethod
    def _sweep_held(cursor, attempt_id: int, token: UUID | None) -> bool:
        """Locks the row, then tells whether `token` still holds its unexpired sweep claim."""
        cursor.execute(
            "SELECT 1 FROM run_archive_jobs WHERE attempt_id = %s FOR UPDATE", (attempt_id,)
        )
        row = cursor.execute(
            "SELECT 1 FROM run_archive_jobs WHERE attempt_id = %s AND status = 'archived' "
            "AND sweep_status IS NULL AND sweep_token = %s "
            "AND sweep_lease_until > clock_timestamp()",
            (attempt_id, token),
        ).fetchone()
        return row is not None

    def renew_sweep(self, attempt_id: int, token: UUID | None, lease: timedelta) -> None:
        """
        Extends a sweep claim before a deletion.

        Raises:
            [`db.archive.LeaseLost`]: If the claim ran out, was taken over, or the
                attempt was recorded already.
        """
        with transaction(self.database, None, "renew a sweep claim") as cursor:
            if not self._sweep_held(cursor, attempt_id, token):
                raise LeaseLost("The sweep claim on this attempt ended")
            cursor.execute(
                "UPDATE run_archive_jobs SET sweep_lease_until = clock_timestamp() + %s "
                "WHERE attempt_id = %s",
                (lease, attempt_id),
            )

    def sweep_copies(self, attempt_id: int) -> list[SweepCopy]:
        """
        The attempt's files the archive holds whole and verified: each `complete`
        log stream with its whole sha256 and segments, and the result. A
        truncated or incomplete stream, a manifest and the source archive are not
        among them.
        """
        with transaction(self.database, None, "read the sweep's archived copies") as cursor:
            streams = cursor.execute(
                "SELECT stream, rank, size, sha256 FROM run_log_streams "
                "WHERE attempt_id = %s AND state = 'complete' AND sha256 IS NOT NULL "
                "AND size IS NOT NULL ORDER BY stream, rank NULLS FIRST",
                (attempt_id,),
            ).fetchall()
            objects = cursor.execute(
                "SELECT class, stream, rank, object_key, size, sha256, byte_offset "
                "FROM run_artifacts WHERE attempt_id = %s AND class IN ('log', 'result') "
                "AND verified_at IS NOT NULL ORDER BY byte_offset NULLS FIRST",
                (attempt_id,),
            ).fetchall()
        copies = []
        for row in streams:
            segments = tuple(
                ArchivedObject(o["object_key"], o["size"], o["sha256"], o["byte_offset"])
                for o in objects
                if o["class"] == "log" and (o["stream"], o["rank"]) == (row["stream"], row["rank"])
            )
            copies.append(
                SweepCopy("log", row["stream"], row["rank"], row["size"], row["sha256"], segments)
            )
        for o in objects:
            if o["class"] == "result":
                obj = ArchivedObject(o["object_key"], o["size"], o["sha256"])
                copies.append(SweepCopy("result", None, None, o["size"], o["sha256"], (obj,)))
        return copies

    def record_sweep(
        self,
        attempt_id: int,
        token: UUID | None,
        *,
        swept_bytes: int,
        refused: str | None = None,
    ) -> bool:
        """
        Records an attempt's sweep once, only while `token` still holds its claim:
        `swept` with the bytes deleted, or `refused` with why. Releases the claim.
        Returns whether this call recorded it.
        """
        with transaction(self.database, None, "record a sweep") as cursor:
            if not self._sweep_held(cursor, attempt_id, token):
                return False
            cursor.execute(
                "UPDATE run_archive_jobs SET sweep_status = %s, swept_at = clock_timestamp(), "
                "swept_bytes = %s, sweep_error = %s, sweep_token = NULL, "
                "sweep_lease_until = NULL, updated_at = now() WHERE attempt_id = %s",
                (
                    "refused" if refused is not None else "swept",
                    swept_bytes,
                    refused[:_MAX_ERROR] if refused is not None else None,
                    attempt_id,
                ),
            )
        return True

    # Writes ------------------------------------------------------------------

    def record_excerpt(
        self,
        attempt_id: int,
        token: UUID | None,
        stream: str,
        rank: int | None,
        excerpt: LogExcerpt,
    ) -> None:
        """
        Keeps a stream's excerpt. One kept already stays as it is, if it was of
        the same file length and cut (its masked text may differ, as secrets are
        registered); otherwise [`db.archive.ArchiveConflict`].
        """
        with transaction(self.database, None, "record a log excerpt") as cursor:
            self._fence(cursor, attempt_id, token)
            row = cursor.execute(
                "INSERT INTO run_log_excerpts "
                "(attempt_id, stream, rank, size, head, tail, tail_offset) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1",
                (
                    attempt_id,
                    stream,
                    rank,
                    excerpt.size,
                    excerpt.head,
                    excerpt.tail,
                    excerpt.tail_offset,
                ),
            ).fetchone()
            if row is None:
                kept = cursor.execute(
                    "SELECT size, tail_offset FROM run_log_excerpts WHERE attempt_id = %s "
                    "AND stream = %s AND rank IS NOT DISTINCT FROM %s",
                    (attempt_id, stream, rank),
                ).fetchone()
                if kept is None or (kept["size"], kept["tail_offset"]) != (
                    excerpt.size,
                    excerpt.tail_offset,
                ):
                    raise ArchiveConflict("A different excerpt of this stream is kept already")

    def record_object(
        self,
        attempt_id: int,
        token: UUID | None,
        kind: str,
        stream: str | None,
        rank: int | None,
        obj: ArchivedObject,
        *,
        segment: bool,
    ) -> None:
        """
        Indexes an object whose size and sha256 the store has just verified. A
        segment (`kind` `log`) keeps its `byte_offset`; a `manifest`, `result` or
        `source` has none. One indexed already stays as it is if it is the same
        object; otherwise [`db.archive.ArchiveConflict`].
        """
        offset = obj.byte_offset if segment else None
        with transaction(self.database, None, "index an archived object") as cursor:
            self._fence(cursor, attempt_id, token)
            row = cursor.execute(
                "INSERT INTO run_artifacts "
                "(attempt_id, class, stream, rank, byte_offset, size, sha256, object_key, "
                "verified_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now()) "
                "ON CONFLICT DO NOTHING RETURNING 1",
                (attempt_id, kind, stream, rank, offset, obj.size, obj.sha256, obj.object_key),
            ).fetchone()
            if row is None:
                kept = cursor.execute(
                    "SELECT size, sha256, object_key FROM run_artifacts WHERE attempt_id = %s "
                    "AND class = %s AND stream IS NOT DISTINCT FROM %s "
                    "AND rank IS NOT DISTINCT FROM %s AND byte_offset IS NOT DISTINCT FROM %s",
                    (attempt_id, kind, stream, rank, offset),
                ).fetchone()
                if kept is None or (kept["size"], kept["sha256"], kept["object_key"]) != (
                    obj.size,
                    obj.sha256,
                    obj.object_key,
                ):
                    raise ArchiveConflict("A different object is indexed here already")

    def record_stream(
        self,
        attempt_id: int,
        token: UUID | None,
        stream: str,
        rank: int | None,
        *,
        state: str,
        reason: str | None = None,
        size: int | None = None,
        gap: tuple[int, int] | None = None,
        sha256: str | None = None,
        manifest_key: str | None = None,
    ) -> None:
        """
        Records a stream's state. One recorded already stays as it is if it is the
        same; otherwise [`db.archive.ArchiveConflict`].
        """
        if state not in LOG_STATES:
            raise ValueError(f"Unknown log state {state!r}")
        values = (
            state,
            reason,
            size,
            gap[0] if gap else None,
            gap[1] if gap else None,
            sha256,
            manifest_key,
        )
        with transaction(self.database, None, "record a log stream") as cursor:
            self._fence(cursor, attempt_id, token)
            row = cursor.execute(
                "INSERT INTO run_log_streams "
                "(attempt_id, stream, rank, state, reason, size, gap_start, gap_end, sha256, "
                "manifest_key) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING RETURNING 1",
                (attempt_id, stream, rank, *values),
            ).fetchone()
            if row is None:
                kept = cursor.execute(
                    "SELECT state, reason, size, gap_start, gap_end, sha256, manifest_key "
                    "FROM run_log_streams WHERE attempt_id = %s AND stream = %s "
                    "AND rank IS NOT DISTINCT FROM %s",
                    (attempt_id, stream, rank),
                ).fetchone()
                if kept is None or tuple(kept.values()) != values:
                    raise ArchiveConflict("This stream is recorded already with another state")

    # Reads -------------------------------------------------------------------

    def excerpt(self, attempt_id: int, stream: str, rank: int | None) -> LogExcerpt | None:
        """A stream's excerpt, or `None` when none was kept."""
        with transaction(self.database, None, "read a log excerpt") as cursor:
            row = cursor.execute(
                "SELECT size, head, tail, tail_offset FROM run_log_excerpts "
                "WHERE attempt_id = %s AND stream = %s AND rank IS NOT DISTINCT FROM %s",
                (attempt_id, stream, rank),
            ).fetchone()
        return LogExcerpt(**row) if row else None

    def stream(self, attempt_id: int, stream: str, rank: int | None) -> ArchivedStream | None:
        """A stream's archived state and verified segments, or `None` when not archived."""
        with transaction(self.database, None, "read an archived log stream") as cursor:
            row = cursor.execute(
                "SELECT state, reason, size, gap_start, gap_end FROM run_log_streams "
                "WHERE attempt_id = %s AND stream = %s AND rank IS NOT DISTINCT FROM %s",
                (attempt_id, stream, rank),
            ).fetchone()
            if row is None:
                return None
            segments = cursor.execute(
                "SELECT object_key, size, sha256, byte_offset FROM run_artifacts "
                "WHERE attempt_id = %s AND class = 'log' AND stream = %s "
                "AND rank IS NOT DISTINCT FROM %s AND verified_at IS NOT NULL "
                "ORDER BY byte_offset",
                (attempt_id, stream, rank),
            ).fetchall()
        gap = (row["gap_start"], row["gap_end"]) if row["gap_start"] is not None else None
        return ArchivedStream(
            row["state"],
            row["reason"],
            row["size"],
            gap,
            tuple(ArchivedObject(**s) for s in segments),
        )

    def result(self, attempt_id: int) -> ArchivedObject | None:
        """An attempt's verified archived result, or `None`."""
        with transaction(self.database, None, "read an archived result") as cursor:
            row = cursor.execute(
                "SELECT object_key, size, sha256 FROM run_artifacts "
                "WHERE attempt_id = %s AND class = 'result' AND verified_at IS NOT NULL",
                (attempt_id,),
            ).fetchone()
        return ArchivedObject(**row) if row else None

    def has_log(self, attempt_id: int, stream: str, rank: int | None) -> str | None:
        """
        Where a missing cluster log can be read from: `archive` (a readable
        archived stream), `excerpt`, or `None`. Reads nothing from the store.
        """
        with transaction(self.database, None, "find an archived log") as cursor:
            row: dict[str, Any] | None = cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM run_log_streams s WHERE s.attempt_id = %(a)s "
                "AND s.stream = %(s)s AND s.rank IS NOT DISTINCT FROM %(r)s "
                "AND (s.reason = 'provenance_mismatch' OR (s.state <> 'incomplete' "
                "AND EXISTS (SELECT 1 FROM run_artifacts o "
                "WHERE o.attempt_id = s.attempt_id AND o.class = 'log' AND o.stream = s.stream "
                "AND o.rank IS NOT DISTINCT FROM s.rank)))) AS archived, "
                "EXISTS (SELECT 1 FROM run_log_excerpts x WHERE x.attempt_id = %(a)s "
                "AND x.stream = %(s)s AND x.rank IS NOT DISTINCT FROM %(r)s) AS excerpt",
                {"a": attempt_id, "s": stream, "r": rank},
            ).fetchone()
        assert row is not None
        if row["archived"]:
            return "archive"
        if row["excerpt"]:
            return "excerpt"
        return None
