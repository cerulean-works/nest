"""
Slurm accounting per execution attempt: the collector's durable queue and the
stored record (migration 0031, #263).

The transaction that makes an attempt with a Slurm job ID final queues it
([`db.accounting.enqueue`]). Each Platform's collector claims due rows in batches
([`db.accounting.AccountingQueue.claim`]), asks Slurm once per batch, and stores
what Slurm reported ([`db.accounting.AccountingQueue.record`]) or retries with
backoff until a deadline, after which the row is `unavailable`
([`db.accounting.AccountingQueue.retry`]). Values are never filled in or assumed.

Every time is the database's own clock, so replicas agree on what is due.
"""

from __future__ import annotations

import weakref
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, LiteralString
from uuid import UUID

from psycopg.types.json import Jsonb

from ..backends.slurm import SlurmJobAccounting, parse_exit_code
from ._transaction import transaction

if TYPE_CHECKING:
    from .connection import Database

__all__ = [
    "ACCOUNTING_STATUSES",
    "AccountingQueue",
    "AttemptAccounting",
    "QueuedJob",
    "enqueue",
]

ACCOUNTING_STATUSES = ("pending", "recorded", "unavailable")
"""`pending` (queued or retrying), `recorded` (Slurm's final record is stored) and
`unavailable` (none arrived by the deadline)."""

_MAX_ERROR = 500
_MAX_BACKOFF_DOUBLINGS = 20

_FIELDS = (
    "status, enqueued_at, settled_at, tries, last_error, slurm_state, exit_code, "
    "submit_time, start_time, end_time, elapsed_seconds, alloc_tres, alloc_cpus, "
    "alloc_memory_mb, alloc_gpus, gpu_type, node_list, total_cpu_seconds, max_rss_bytes, "
    "raw_record"
)
_QUALIFIED = ", ".join(f"q.{name.strip()}" for name in _FIELDS.split(",")) + (
    # Read through to_jsonb so a schema before 0034 reads it as NULL.
    ", to_jsonb(q) ->> 'observed_gpu_type' AS observed_gpu_type"
    ", (to_jsonb(q) ->> 'observed_inventory_version')::integer AS observed_inventory_version"
)


@dataclass(frozen=True)
class QueuedJob:
    """
    One claimed queue row.

    Attributes:
        attempt_id (`int`): The execution attempt.
        slurm_job_id (`int`): Its Slurm job.
        enqueued_at (`datetime`): When its attempt became final.
        tries (`int`): Queries that did not settle it yet.
        submitted_after, submitted_before (`datetime`, *optional*): The attempt's
            own `sbatch`, by the database clock: from when it started (or the
            attempt was recorded) to when Nest received the job ID. Slurm's
            `Submit` of the job's record must fall in it, give or take clock skew.
        slurm_account, unix_user (`str`, *optional*): The account and HPC user
            the attempt pinned; a record must name the same ones.
        final_state (`str`, *optional*): The Slurm state Nest observed when the
            attempt became final.
        partition (`str`, *optional*): The partition the attempt was submitted to,
            as its `partition` option records it.
    """

    attempt_id: int
    slurm_job_id: int
    enqueued_at: datetime
    tries: int
    submitted_after: datetime | None = None
    submitted_before: datetime | None = None
    slurm_account: str | None = None
    unix_user: str | None = None
    final_state: str | None = None
    partition: str | None = None


@dataclass(frozen=True)
class AttemptAccounting:
    """
    One attempt's stored Slurm accounting, as the collector left it.

    Every field Slurm reported is `None` until `status` is `recorded`, and stays
    `None` when Slurm left it empty. `raw_record` names the Slurm account and the
    HPC user: it is for operators only and never reaches a browser or RPC reply.

    Attributes:
        status (`str`): One of [`db.accounting.ACCOUNTING_STATUSES`].
        enqueued_at (`datetime`): When the attempt became final.
        settled_at (`datetime`, *optional*): When it was recorded or given up.
        tries (`int`): Queries that did not settle it.
        last_error (`str`, *optional*): Why the latest query did not settle it.
        slurm_state, exit_code, alloc_tres, gpu_type, node_list (`str`, *optional*):
            As Slurm reported them.
        submit_time, start_time, end_time (`datetime`, *optional*): As Slurm
            reported them.
        elapsed_seconds, alloc_cpus, alloc_memory_mb, alloc_gpus, max_rss_bytes
            (`int`, *optional*): As Slurm reported them.
        total_cpu_seconds (`float`, *optional*): `TotalCPU`.
        raw_record (`str`, *optional*): The `sacct` lines, for operators.
        observed_gpu_type (`str`, *optional*): The logical GPU type Slurm allocated,
            mapped from `gpu_type` through the operator's inventory when recorded
            (0034); `None` when unknown or before 0034.
        observed_inventory_version (`int`, *optional*): The inventory version that
            mapping used; `None` when no inventory was consulted.
    """

    status: str
    enqueued_at: datetime
    settled_at: datetime | None = None
    tries: int = 0
    last_error: str | None = None
    slurm_state: str | None = None
    exit_code: str | None = None
    submit_time: datetime | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    elapsed_seconds: int | None = None
    alloc_tres: str | None = None
    alloc_cpus: int | None = None
    alloc_memory_mb: int | None = None
    alloc_gpus: int | None = None
    gpu_type: str | None = None
    node_list: str | None = None
    total_cpu_seconds: float | None = None
    max_rss_bytes: int | None = None
    raw_record: str | None = None
    observed_gpu_type: str | None = None
    observed_inventory_version: int | None = None

    @property
    def queue_wait_seconds(self) -> int | None:
        """Seconds from submission to start, when Slurm reported both."""
        if self.submit_time is None or self.start_time is None:
            return None
        return max(0, int((self.start_time - self.submit_time).total_seconds()))


_PRESENT: weakref.WeakSet[Database] = weakref.WeakSet()


def queue_exists(database: Database, cursor: Any) -> bool:
    """
    Whether the schema has migration 0031's queue; an older schema has not (the
    registry still runs on one in upgrade tests). Remembered per database once
    true, so a current schema pays for the catalog query only once.
    """
    if database in _PRESENT:
        return True
    row = cursor.execute(
        "SELECT to_regclass('execution_attempt_accounting') IS NOT NULL AS present"
    ).fetchone()
    if row and row["present"]:
        _PRESENT.add(database)
        return True
    return False


# Attempts the Controller may query with its own credentials, as
# `RegistryAdmission.operable` decides (the Platform is the collector's): Mode A,
# no HPC binding, and not `user_owned`. Any other attempt is never queued or named
# in a `sacct` call.
_CONTROLLER_OPERABLE = (
    "a.transport_mode = 'A' AND a.hpc_binding_id IS NULL "
    "AND a.execution_authority IS DISTINCT FROM 'user_owned'"
)


def enqueue(cursor: Any, attempt_id: int, platform_id: UUID | str, slurm_job_id: int) -> None:
    """
    Queues a final attempt's Slurm job for accounting, in the caller's transaction,
    so the attempt is never final without its queue row. Queuing it twice keeps the
    first row. An attempt the Controller may not query with its own credentials (a
    Mode B, bound or `user_owned` one) is not queued.
    """
    cursor.execute(
        "INSERT INTO execution_attempt_accounting (attempt_id, platform_id, slurm_job_id) "
        f"SELECT a.id, %s, %s FROM execution_attempts a WHERE a.id = %s AND {_CONTROLLER_OPERABLE} "
        "ON CONFLICT (attempt_id) DO NOTHING",
        (platform_id, slurm_job_id, attempt_id),
    )


class AccountingQueue:
    """The accounting queue and stored records of every Platform. Controller-internal."""

    def __init__(self, database: Database):
        self.database = database

    def claim(
        self,
        platform_id: UUID | str,
        *,
        interval: timedelta,
        limit: int,
        lease: timedelta,
        sbatch_limit: timedelta | None = None,
    ) -> list[QueuedJob]:
        """
        Claims up to `limit` due rows of a Platform for one `sacct` call, unless
        any collector of the Platform queried within `interval`.

        The Platform's last query time moves to now in the same transaction, so
        replicas together make at most one call per interval. Claimed rows are
        leased for `lease` (their next attempt moves forward), so a Controller that
        stops mid-batch leaves them due again, never lost. Rows another replica is
        claiming are skipped. With `sbatch_limit`, an attempt's `submitted_before`
        is at most its `sbatch_started_at` (its first `sbatch`, an environment
        build's when it had one) plus that limit (how long its whole submission
        could take), so a later reconciliation never widens its window.

        Returns:
            `list[QueuedJob]`: The claimed rows, oldest due first; empty when none
                is due or the interval has not passed.
        """
        if limit < 1:
            raise ValueError("limit must be at least 1")
        with transaction(self.database, None, "claim Slurm accounting jobs") as cursor:
            rows = cursor.execute(
                "SELECT q.attempt_id, q.slurm_job_id, q.enqueued_at, q.tries, "
                "COALESCE(a.sbatch_started_at, a.created_at) AS submitted_after, "
                # An attempt reconciled later got its submitted_at then, not at
                # sbatch: the window ends when its submission had to end.
                "CASE WHEN a.sbatch_started_at IS NOT NULL AND %(cap)s::interval IS NOT NULL "
                "THEN LEAST(COALESCE(a.submitted_at, a.finished_at, q.enqueued_at), "
                "a.sbatch_started_at + %(cap)s::interval) "
                "ELSE COALESCE(a.submitted_at, a.finished_at, q.enqueued_at) END "
                "AS submitted_before, "
                "a.slurm_account, a.unix_user, a.slurm_state AS final_state, "
                "(SELECT o.value #>> '{}' FROM execution_attempt_options o "
                "WHERE o.attempt_id = a.id AND o.name = 'partition') AS partition "
                "FROM execution_attempt_accounting q "
                "JOIN execution_attempts a ON a.id = q.attempt_id "
                "WHERE q.platform_id = %(platform)s AND q.status = 'pending' "
                "AND q.next_attempt_at <= now() "
                f"AND {_CONTROLLER_OPERABLE} "
                "ORDER BY q.next_attempt_at, q.attempt_id LIMIT %(limit)s "
                "FOR UPDATE OF q SKIP LOCKED",
                {"platform": platform_id, "limit": limit, "cap": sbatch_limit},
            ).fetchall()
            if not rows:
                return []
            slot = cursor.execute(
                "INSERT INTO accounting_collectors AS c (platform_id, last_query_at) "
                "VALUES (%s, now()) ON CONFLICT (platform_id) DO UPDATE "
                "SET last_query_at = now() WHERE c.last_query_at <= now() - %s "
                "RETURNING c.platform_id",
                (platform_id, interval),
            ).fetchone()
            if slot is None:
                return []
            cursor.execute(
                "UPDATE execution_attempt_accounting SET next_attempt_at = now() + %s "
                "WHERE attempt_id = ANY(%s)",
                (lease, [row["attempt_id"] for row in rows]),
            )
        return [QueuedJob(**row) for row in rows]

    def record(
        self,
        attempt_id: int,
        record: SlurmJobAccounting,
        *,
        observed_gpu_type: str | None = None,
        observed_inventory_version: int | None = None,
        observed_gpu_types: Mapping[str, str] | None = None,
    ) -> bool:
        """
        Stores Slurm's final record for a pending row; returns whether it did.
        `observed_gpu_type` is the logical type its typed GRES maps to, through
        inventory version `observed_inventory_version` (0034); `observed_gpu_types`
        maps each of its typed GRES the inventory maps (0051).
        """
        if (
            observed_gpu_type is not None or observed_gpu_types
        ) and observed_inventory_version is None:
            raise ValueError("An observed GPU type needs the inventory version that mapped it")
        # The 0034 and 0051 columns only with a value, so a schema before them still records.
        observed: LiteralString = (
            "observed_inventory_version = %s, " if observed_inventory_version is not None else ""
        )
        if observed_gpu_type is not None:
            observed = observed + "observed_gpu_type = %s, "
        types = Jsonb(dict(observed_gpu_types)) if observed_gpu_types else None
        if types is not None:
            observed = observed + "observed_gpu_types = %s, "
        observed_values = tuple(
            value
            for value in (observed_inventory_version, observed_gpu_type, types)
            if value is not None
        )
        with transaction(self.database, None, "record Slurm accounting") as cursor:
            row = cursor.execute(
                "UPDATE execution_attempt_accounting SET status = 'recorded', "
                + observed
                + "settled_at = now(), last_error = NULL, slurm_state = %s, exit_code = %s, "
                "submit_time = %s, start_time = %s, end_time = %s, elapsed_seconds = %s, "
                "alloc_tres = %s, alloc_cpus = %s, alloc_memory_mb = %s, alloc_gpus = %s, "
                "gpu_type = %s, node_list = %s, total_cpu_seconds = %s, max_rss_bytes = %s, "
                "raw_record = %s "
                "WHERE attempt_id = %s AND status = 'pending' RETURNING attempt_id",
                (
                    *observed_values,
                    # Only the base state: "CANCELLED by <uid>" names an HPC UID, which
                    # stays in raw_record for operators.
                    record.state.split()[0][:100] if record.state.split() else "UNKNOWN",
                    record.exit_code if parse_exit_code(record.exit_code) else None,
                    record.submit_time,
                    record.start_time,
                    record.end_time,
                    record.elapsed_seconds,
                    _bounded(record.alloc_tres, 2000),
                    record.alloc_cpus,
                    record.alloc_memory_mb,
                    record.alloc_gpus,
                    record.gpu_type,
                    _bounded(record.node_list, 2000),
                    record.total_cpu_seconds,
                    record.max_rss_bytes,
                    _bounded(record.raw, 16384) or None,
                    attempt_id,
                ),
            ).fetchone()
        return row is not None

    def retry(
        self,
        attempt_id: int,
        error: str,
        *,
        backoff: timedelta,
        max_backoff: timedelta,
        deadline: timedelta,
        query_failed: bool = False,
    ) -> str | None:
        """
        Records a query that did not settle a pending row.

        Past `deadline` from when it was queued, the row becomes `unavailable`,
        but only after a query Slurm answered (`query_failed` false): a failed
        query never gives a row up, so one SSH failure at the deadline does not.
        Otherwise it is due again after `backoff` doubled per earlier try, at most
        `max_backoff`, and before the deadline never later than it, so a try
        happens when the deadline passes.

        Returns:
            `str | None`: The row's status now (`pending` or `unavailable`), or
                `None` when it was no longer pending.
        """
        with transaction(self.database, None, "retry Slurm accounting") as cursor:
            row = cursor.execute(
                "UPDATE execution_attempt_accounting SET tries = tries + 1, last_error = %(error)s, "
                "status = CASE WHEN now() >= enqueued_at + %(deadline)s AND NOT %(failed)s "
                "THEN 'unavailable' ELSE 'pending' END, "
                "settled_at = CASE WHEN now() >= enqueued_at + %(deadline)s AND NOT %(failed)s "
                "THEN now() END, "
                "next_attempt_at = CASE WHEN now() >= enqueued_at + %(deadline)s "
                "THEN now() + LEAST(%(backoff)s * power(2, LEAST(tries, %(doublings)s)), %(cap)s) "
                "ELSE LEAST(now() + LEAST(%(backoff)s * power(2, LEAST(tries, %(doublings)s)), "
                "%(cap)s), enqueued_at + %(deadline)s) END "
                "WHERE attempt_id = %(attempt)s AND status = 'pending' RETURNING status",
                {
                    "error": error[:_MAX_ERROR],
                    "deadline": deadline,
                    "failed": query_failed,
                    "backoff": backoff,
                    "doublings": _MAX_BACKOFF_DOUBLINGS,
                    "cap": max_backoff,
                    "attempt": attempt_id,
                },
            ).fetchone()
        return row["status"] if row else None

    def get(self, attempt_id: int) -> AttemptAccounting | None:
        """An attempt's stored accounting, or `None` when it was never queued."""
        with transaction(self.database, None, "read Slurm accounting") as cursor:
            if not queue_exists(self.database, cursor):
                return None
            row = cursor.execute(
                f"SELECT {_QUALIFIED} FROM execution_attempt_accounting q WHERE q.attempt_id = %s",
                (attempt_id,),
            ).fetchone()
        return AttemptAccounting(**row) if row else None

    def for_execution(self, execution_id: str) -> dict[int, AttemptAccounting]:
        """Every attempt's stored accounting of one execution, by attempt number."""
        with transaction(self.database, None, "read Slurm accounting") as cursor:
            if not queue_exists(self.database, cursor):
                return {}
            rows = cursor.execute(
                f"SELECT a.attempt_number, {_QUALIFIED} FROM execution_attempt_accounting q "
                "JOIN execution_attempts a ON a.id = q.attempt_id WHERE a.execution_id = %s",
                (execution_id,),
            ).fetchall()
        return {row.pop("attempt_number"): AttemptAccounting(**row) for row in rows}

    def backlog(self, platform_id: UUID | str) -> tuple[int, datetime | None]:
        """How many rows of a Platform are pending, and when the oldest was queued."""
        with transaction(self.database, None, "read the Slurm accounting backlog") as cursor:
            row = cursor.execute(
                "SELECT count(*) AS pending, min(enqueued_at) AS oldest "
                "FROM execution_attempt_accounting WHERE platform_id = %s AND status = 'pending'",
                (platform_id,),
            ).fetchone()
        assert row is not None
        return row["pending"], row["oldest"]


def _bounded(value: str | None, limit: int) -> str | None:
    return value[:limit] if value is not None else None
