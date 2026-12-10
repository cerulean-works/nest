"""
Slurm accounting per attempt (#263): the durable queue and the stored records.

An attempt that becomes final with a Slurm job ID is queued in the same
transaction (see [`db.ExecutionRegistry.finish_attempt`]). A Controller's
[`accounting.AccountingCollector`] claims its Platform's due jobs in batches,
reads them with one `sacct` call, and stores each final record here, or defers the
job with backoff, or (after the deadline) stores it as `unavailable`. Stored
records never change.

The Slurm account, HPC UNIX user and raw `sacct` lines are kept for operators
(`nest-db execution accounting`); [`db.accounting.AttemptAccounting.public`] is
what an RPC client or the Console gets, and has none of them.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from psycopg import sql

from ..backends.slurm import JobAccounting
from ._transaction import transaction
from .connection import Database

__all__ = ["AccountingStore", "AttemptAccounting", "QueuedJob"]

UNAVAILABLE_REASONS = ("deadline", "user_session_required", "other_platform", "attempt_missing")
"""Why a record is `unavailable`."""

_MAX_ERROR = 100


@dataclass(frozen=True)
class QueuedJob:
    """
    A final attempt waiting for its accounting record.

    Attributes:
        attempt_id (`int`): The attempt.
        platform_id (`UUID`): Its Platform.
        slurm_job_id (`int`): Its Slurm job ID on that Platform.
        enqueued_at (`datetime`): When it became final.
        tries (`int`): Queries so far that answered without a final record.
    """

    attempt_id: int
    platform_id: UUID
    slurm_job_id: int
    enqueued_at: datetime
    tries: int


@dataclass(frozen=True)
class AttemptAccounting:
    """
    One attempt's stored accounting record. See migration 0031 for the columns.

    `status` is `available` (Slurm reported a final record) or `unavailable`
    (with `reason`); an unavailable record has no values.
    """

    attempt_id: int
    slurm_job_id: int
    status: str
    reason: str | None
    state: str | None
    exit_status: int | None
    exit_signal: int | None
    submit_time: datetime | None
    start_time: datetime | None
    end_time: datetime | None
    queue_wait_seconds: int | None
    elapsed_seconds: int | None
    alloc_tres: str | None
    alloc_cpus: int | None
    alloc_gpus: int | None
    gpu_type: str | None
    alloc_memory_bytes: int | None
    alloc_nodes: int | None
    node_list: str | None
    total_cpu_seconds: float | None
    max_rss_bytes: int | None
    slurm_account: str | None
    slurm_user: str | None
    raw: str | None
    recorded_at: datetime

    @property
    def exit_code(self) -> tuple[int, int] | None:
        """`(exit status, signal)` when Slurm reported it."""
        if self.exit_status is None or self.exit_signal is None:
            return None
        return self.exit_status, self.exit_signal

    def public(self) -> dict[str, Any]:
        """
        What Project members may see: everything but the Slurm account, the HPC
        UNIX user and the raw `sacct` lines (which hold both).
        """
        return {
            "status": self.status,
            "reason": self.reason,
            # The state word only: Slurm writes "CANCELLED by <uid>", the numeric
            # HPC user who cancelled it, which members never see.
            "state": state_word(self.state),
            "exit_code": self.exit_status,
            "exit_signal": self.exit_signal,
            "submit_time": _iso(self.submit_time),
            "start_time": _iso(self.start_time),
            "end_time": _iso(self.end_time),
            "queue_wait_seconds": self.queue_wait_seconds,
            "elapsed_seconds": self.elapsed_seconds,
            "alloc_tres": self.alloc_tres,
            "alloc_cpus": self.alloc_cpus,
            "alloc_gpus": self.alloc_gpus,
            "gpu_type": self.gpu_type,
            "alloc_memory_bytes": self.alloc_memory_bytes,
            "alloc_nodes": self.alloc_nodes,
            "node_list": self.node_list,
            "total_cpu_seconds": self.total_cpu_seconds,
            "max_rss_bytes": self.max_rss_bytes,
            "recorded_at": _iso(self.recorded_at),
        }


def state_word(state: str | None) -> str | None:
    """Slurm's state without what follows it, such as `CANCELLED` for `CANCELLED by 1000`."""
    words = (state or "").split()
    return words[0][:100] if words else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _time(value: int | None) -> datetime | None:
    return datetime.fromtimestamp(value, UTC) if value is not None else None


_COLUMNS = (
    "attempt_id, slurm_job_id, status, reason, state, exit_status, exit_signal, "
    "submit_time, start_time, end_time, queue_wait_seconds, elapsed_seconds, alloc_tres, "
    "alloc_cpus, alloc_gpus, gpu_type, alloc_memory_bytes, alloc_nodes, node_list, "
    "total_cpu_seconds, max_rss_bytes, slurm_account, slurm_user, raw, recorded_at"
)


def enqueue(cursor: Any, attempt_id: int) -> None:
    """
    Queues a final attempt that has a Slurm job ID, inside the caller's
    transaction (the one that made it final). Does nothing for an attempt
    without a job ID, or one already queued or recorded. On a schema before
    migration 0031 (which a Controller refuses to start on, but `nest-db` tools
    may run against mid-upgrade) there is no queue, and nothing is queued.
    """
    if (
        cursor.execute("SELECT to_regclass('attempt_accounting_queue') AS t").fetchone()["t"]
        is None
    ):
        return
    cursor.execute(
        "INSERT INTO attempt_accounting_queue (attempt_id, platform_id, slurm_job_id) "
        "SELECT a.id, a.platform_id, a.slurm_job_id FROM execution_attempts a "
        "WHERE a.id = %s AND a.slurm_job_id IS NOT NULL "
        "AND a.status IN ('succeeded', 'failed', 'cancelled') "
        "AND NOT EXISTS (SELECT 1 FROM attempt_accounting r WHERE r.attempt_id = a.id) "
        "ON CONFLICT (attempt_id) DO NOTHING",
        (attempt_id,),
    )


class AccountingStore:
    """
    The accounting queue and records on `database`.

    Args:
        database ([`db.Database`]): Open database.
    """

    def __init__(self, database: Database):
        self.database = database

    def claim(self, platform_id: UUID, *, limit: int, lease: timedelta) -> list[QueuedJob]:
        """
        Takes up to `limit` of the Platform's due jobs, oldest due first, and moves
        each one's next read `lease` ahead, so another collector skips them and a
        collector that stops mid-query leaves them to be read again after it.
        """
        with transaction(self.database, None, "claim queued accounting jobs") as cursor:
            rows = cursor.execute(
                "UPDATE attempt_accounting_queue q SET next_try_at = now() + %s "
                "WHERE q.attempt_id IN ("
                "  SELECT attempt_id FROM attempt_accounting_queue "
                "  WHERE platform_id = %s AND next_try_at <= now() "
                "  ORDER BY next_try_at, attempt_id LIMIT %s FOR UPDATE SKIP LOCKED) "
                "RETURNING q.attempt_id, q.platform_id, q.slurm_job_id, q.enqueued_at, q.tries",
                (lease, platform_id, limit),
            ).fetchall()
        jobs = [QueuedJob(**row) for row in rows]
        return sorted(jobs, key=lambda job: job.attempt_id)

    def record(self, job: QueuedJob, accounting: JobAccounting) -> None:
        """Stores a final record for a claimed job and removes it from the queue."""
        exit_code = accounting.exit_code
        self._store(
            job,
            {
                "status": "available",
                # "CANCELLED by <uid>" names an HPC user: only the word is stored;
                # the full line stays in `raw`, for operators.
                "state": state_word(accounting.state) or "UNKNOWN",
                "exit_status": exit_code[0] if exit_code else None,
                "exit_signal": exit_code[1] if exit_code else None,
                "submit_time": _time(accounting.submit_time),
                "start_time": _time(accounting.start_time),
                "end_time": _time(accounting.end_time),
                "queue_wait_seconds": accounting.queue_wait_seconds,
                "elapsed_seconds": accounting.elapsed_seconds,
                "alloc_tres": (accounting.alloc_tres or "")[:2000] or None,
                "alloc_cpus": accounting.alloc_cpus,
                "alloc_gpus": accounting.alloc_gpus,
                "gpu_type": (accounting.gpu_type or "")[:100] or None,
                "alloc_memory_bytes": accounting.alloc_memory_bytes,
                "alloc_nodes": accounting.alloc_nodes,
                "node_list": (accounting.node_list or "")[:4000] or None,
                "total_cpu_seconds": accounting.total_cpu_seconds,
                "max_rss_bytes": accounting.max_rss_bytes,
                "slurm_account": (accounting.account or "")[:100] or None,
                "slurm_user": (accounting.user or "")[:100] or None,
                "raw": accounting.raw or None,
            },
        )

    def record_unavailable(self, job: QueuedJob, reason: str, *, raw: str | None = None) -> None:
        """
        Stores a claimed job as `unavailable` and removes it from the queue. `raw`
        keeps the last non-final lines Slurm returned, for operators; no value is
        taken from them.
        """
        if reason not in UNAVAILABLE_REASONS:
            raise ValueError(f"Unknown accounting unavailability reason {reason!r}")
        self._store(job, {"status": "unavailable", "reason": reason, "raw": raw or None})

    def _store(self, job: QueuedJob, values: dict[str, Any]) -> None:
        names = ["attempt_id", "slurm_job_id", *values]
        params = [job.attempt_id, job.slurm_job_id, *values.values()]
        with transaction(self.database, None, "store an accounting record") as cursor:
            cursor.execute(
                sql.SQL(
                    "INSERT INTO attempt_accounting ({}) VALUES ({}) "
                    "ON CONFLICT (attempt_id) DO NOTHING"
                ).format(
                    sql.SQL(", ").join(map(sql.Identifier, names)),
                    sql.SQL(", ").join(sql.Placeholder() * len(names)),
                ),
                params,
            )
            cursor.execute(
                "DELETE FROM attempt_accounting_queue WHERE attempt_id = %s", (job.attempt_id,)
            )

    def defer(self, job: QueuedJob, delay: timedelta, why: str) -> None:
        """Leaves a claimed job queued after a query without its final record."""
        with transaction(self.database, None, "defer a queued accounting job") as cursor:
            cursor.execute(
                "UPDATE attempt_accounting_queue SET tries = tries + 1, "
                "next_try_at = now() + %s, last_error = %s WHERE attempt_id = %s",
                (delay, why[:_MAX_ERROR] or None, job.attempt_id),
            )

    def release(self, jobs: Iterable[QueuedJob], why: str) -> None:
        """
        Makes claimed jobs due again after a query that could not run: no Slurm
        answer, so no try is counted and no deadline applies.
        """
        ids = [job.attempt_id for job in jobs]
        if not ids:
            return
        with transaction(self.database, None, "release queued accounting jobs") as cursor:
            cursor.execute(
                "UPDATE attempt_accounting_queue SET next_try_at = now(), last_error = %s "
                "WHERE attempt_id = ANY(%s)",
                (why[:_MAX_ERROR] or None, ids),
            )

    def backlog(self, platform_id: UUID) -> tuple[int, float | None]:
        """The Platform's queued jobs, and the oldest one's age in seconds."""
        with transaction(self.database, None, "read the accounting backlog") as cursor:
            row = cursor.execute(
                "SELECT count(*) AS size, "
                "extract(epoch FROM now() - min(enqueued_at))::float8 AS age "
                "FROM attempt_accounting_queue WHERE platform_id = %s",
                (platform_id,),
            ).fetchone()
        assert row is not None
        return int(row["size"]), row["age"]

    def queued(self, attempt_id: int) -> QueuedJob | None:
        """The attempt's queue entry, or `None` when it is not queued."""
        with transaction(self.database, None, "read a queued accounting job") as cursor:
            row = cursor.execute(
                "SELECT attempt_id, platform_id, slurm_job_id, enqueued_at, tries "
                "FROM attempt_accounting_queue WHERE attempt_id = %s",
                (attempt_id,),
            ).fetchone()
        return QueuedJob(**row) if row else None

    def queued_among(self, attempt_ids: Iterable[int]) -> set[int]:
        """Which of these attempts are still waiting in the queue."""
        ids = sorted(set(attempt_ids))
        if not ids:
            return set()
        with transaction(self.database, None, "read queued accounting jobs") as cursor:
            rows = cursor.execute(
                "SELECT attempt_id FROM attempt_accounting_queue WHERE attempt_id = ANY(%s)",
                (ids,),
            ).fetchall()
        return {row["attempt_id"] for row in rows}

    def for_attempts(self, attempt_ids: Iterable[int]) -> dict[int, AttemptAccounting]:
        """The stored records of these attempts, by attempt ID."""
        ids = sorted(set(attempt_ids))
        if not ids:
            return {}
        with transaction(self.database, None, "read accounting records") as cursor:
            rows = cursor.execute(
                f"SELECT {_COLUMNS} FROM attempt_accounting WHERE attempt_id = ANY(%s)",
                (ids,),
            ).fetchall()
        return {row["attempt_id"]: AttemptAccounting(**row) for row in rows}

    def get(self, attempt_id: int) -> AttemptAccounting | None:
        """The attempt's stored record, or `None`."""
        return self.for_attempts([attempt_id]).get(attempt_id)
