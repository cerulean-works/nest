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
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from ._transaction import transaction
from .accounting import _CONTROLLER_OPERABLE
from .executions import FINAL_ATTEMPT_STATUSES

if TYPE_CHECKING:
    from .connection import Database

__all__ = [
    "ARCHIVE_STATUSES",
    "LOG_STATES",
    "ArchiveIndex",
    "ArchiveJob",
    "ArchivedObject",
    "ArchivedStream",
    "LogExcerpt",
]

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

    @property
    def distributed(self) -> bool:
        return bool(self.nodes)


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
                "b.slurm_job_id AS build_job_id, b.environment_id, j.tries "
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
            if rows:
                cursor.execute(
                    "UPDATE run_archive_jobs SET next_attempt_at = now() + %s, updated_at = now() "
                    "WHERE attempt_id = ANY(%s)",
                    (lease, [row["attempt_id"] for row in rows]),
                )
        return [ArchiveJob(**row) for row in rows]

    def archived(self, attempt_id: int) -> bool:
        """Marks a pending row `archived`; returns whether it was pending."""
        with transaction(self.database, None, "mark a run archived") as cursor:
            row = cursor.execute(
                "UPDATE run_archive_jobs SET status = 'archived', archived_at = now(), "
                "updated_at = now(), last_error = NULL "
                "WHERE attempt_id = %s AND status = 'pending' RETURNING attempt_id",
                (attempt_id,),
            ).fetchone()
        return row is not None

    def retry(
        self,
        attempt_id: int,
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
            `str | None`: The row's status now, or `None` when it was not pending.
        """
        with transaction(self.database, None, "retry a run archive job") as cursor:
            row = cursor.execute(
                "UPDATE run_archive_jobs SET tries = tries + 1, last_error = %(error)s, "
                "updated_at = now(), "
                "status = CASE WHEN tries + 1 >= %(max)s THEN 'failed' ELSE 'pending' END, "
                "next_attempt_at = now() + LEAST(%(backoff)s * power(2, LEAST(tries, "
                "%(doublings)s)), %(cap)s) "
                "WHERE attempt_id = %(attempt)s AND status = 'pending' RETURNING status",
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

    # Writes ------------------------------------------------------------------

    def record_excerpt(
        self, attempt_id: int, stream: str, rank: int | None, excerpt: LogExcerpt
    ) -> None:
        """Keeps a stream's excerpt; one already kept stays as it is."""
        with transaction(self.database, None, "record a log excerpt") as cursor:
            cursor.execute(
                "INSERT INTO run_log_excerpts "
                "(attempt_id, stream, rank, size, head, tail, tail_offset) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (
                    attempt_id,
                    stream,
                    rank,
                    excerpt.size,
                    excerpt.head,
                    excerpt.tail,
                    excerpt.tail_offset,
                ),
            )

    def record_object(
        self,
        attempt_id: int,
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
        `source` has none. One already indexed stays as it is.
        """
        with transaction(self.database, None, "index an archived object") as cursor:
            cursor.execute(
                "INSERT INTO run_artifacts "
                "(attempt_id, class, stream, rank, byte_offset, size, sha256, object_key, "
                "verified_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now()) "
                "ON CONFLICT DO NOTHING",
                (
                    attempt_id,
                    kind,
                    stream,
                    rank,
                    obj.byte_offset if segment else None,
                    obj.size,
                    obj.sha256,
                    obj.object_key,
                ),
            )

    def record_stream(
        self,
        attempt_id: int,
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
        """Records a stream's state; one already recorded stays as it is."""
        if state not in LOG_STATES:
            raise ValueError(f"Unknown log state {state!r}")
        with transaction(self.database, None, "record a log stream") as cursor:
            cursor.execute(
                "INSERT INTO run_log_streams "
                "(attempt_id, stream, rank, state, reason, size, gap_start, gap_end, sha256, "
                "manifest_key) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (
                    attempt_id,
                    stream,
                    rank,
                    state,
                    reason,
                    size,
                    gap[0] if gap else None,
                    gap[1] if gap else None,
                    sha256,
                    manifest_key,
                ),
            )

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
                "AND s.state <> 'incomplete' AND EXISTS (SELECT 1 FROM run_artifacts o "
                "WHERE o.attempt_id = s.attempt_id AND o.class = 'log' AND o.stream = s.stream "
                "AND o.rank IS NOT DISTINCT FROM s.rank)) AS archived, "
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
