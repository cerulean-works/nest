"""
What the scratch maintenance loop ([`scratch.ScratchMaintainer`]) reads and
records (migration 0049; #431 Phase 2, PR C): the final attempts whose
`input.pkl` may be deleted, the environments that environment GC may consider,
each Platform's latest disk report, and the storage summary platform admins read.

Every time is the database's own clock, so replicas agree on what is due.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from ..outcome import WORKER_PROTOCOL
from ._transaction import transaction
from .accounting import _CONTROLLER_OPERABLE
from .executions import FINAL_ATTEMPT_STATUSES

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .connection import Database

__all__ = [
    "DISK_LEVELS",
    "INPUT_OUTCOMES",
    "DiskReport",
    "InputJob",
    "ScratchIndex",
    "StorageSummary",
]

INPUT_OUTCOMES = ("deleted", "missing", "refused")
"""What a recorded input.pkl deletion found (see migration 0049)."""

DISK_LEVELS = ("ok", "high", "critical", "unknown")

_LIVE_EXECUTION_STATUSES = ("pending", "active")
"""An execution that may still run an attempt now. A `failed` one may be retried,
but a retry stages its environment again, so it holds nothing on the cluster."""

_HEX64 = frozenset("0123456789abcdef")

SETTLED_JOB_STATES = ("COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY", "DEADLINE")
"""Slurm base states after which input deletion may proceed. An allowlist: any
other state, including `PREEMPTED` and `NODE_FAIL` (which Slurm also logs for a
run it requeues), a transitional or an unknown one, is not due."""


def _environment_id(value: str) -> str:
    if len(value) != 64 or not set(value) <= _HEX64:
        raise ValueError("Invalid environment ID")
    return value


@dataclass(frozen=True)
class InputJob:
    """
    A final attempt whose `input.pkl` may be deleted.

    Attributes:
        attempt_id (`int`), execution_id (`str`), attempt_number (`int`): The attempt.
        slurm_job_id (`int | None`): Its worker job, for error context only.
    """

    attempt_id: int
    execution_id: str
    attempt_number: int
    slurm_job_id: int | None


@dataclass(frozen=True)
class DiskReport:
    """A Platform's latest disk check: `level`, `used_percent` (`None` when
    `unknown`) and `checked_at`."""

    level: str
    used_percent: int | None
    checked_at: datetime


@dataclass(frozen=True)
class StorageSummary:
    """
    A Platform's run storage health, for platform admins: counts only.

    Attributes:
        archive (`dict[str, int]`): Run archive rows by status (`pending`,
            `archived`, `failed`), and `refused` (failed for provenance).
        sweep (`dict[str, int]`): Swept and refused attempts.
        input_deletion (`dict[str, int]`): Recorded input.pkl outcomes.
        disk ([`db.scratch.DiskReport`] | `None`): The latest disk check.
    """

    archive: dict[str, int]
    sweep: dict[str, int]
    input_deletion: dict[str, int]
    disk: DiskReport | None


class ScratchIndex:
    """
    Reads and records for scratch maintenance.

    Args:
        database ([`db.Database`]): The Controller's database.
    """

    def __init__(self, database: Database):
        self.database = database

    # input.pkl ---------------------------------------------------------------

    def due_inputs(
        self,
        platform_id: UUID | str,
        *,
        limit: int,
        after_archive: bool,
        exclude: Iterable[int] = (),
    ) -> list[InputJob]:
        """
        The Platform's final attempts with no recorded input.pkl outcome, newest
        first, at most `limit`.

        Only an attempt that is final (succeeded, failed or cancelled), has its own
        attempt directory (a worker of the current protocol; an older one shares
        the execution's directory with its other attempts) and that the Controller
        reaches with its own credentials (Mode A, no HPC binding, not
        `user_owned`). Its Slurm job must be settled by Slurm accounting
        (`recorded`, 0031) in a state Slurm does not run again: a job Slurm
        requeued (after a node failure or preemption) reruns in the same attempt
        directory and reads `input.pkl` again, so until accounting has followed
        it to its last run, nothing is due. An attempt that never had a Slurm job
        has nothing to requeue. With `after_archive` (the run archive is on), also
        only once the attempt's archive is no longer pending, so nothing is
        removed from a directory the archiver may still be reading. Attempts in
        `exclude` (backing off after failed tries) are skipped.
        """
        if limit < 1:
            raise ValueError("limit must be at least 1")
        archive = (
            "AND EXISTS (SELECT 1 FROM run_archive_jobs j WHERE j.attempt_id = a.id "
            "AND j.status <> 'pending') "
            if after_archive
            else ""
        )
        with transaction(self.database, None, "read due input deletions") as cursor:
            rows = cursor.execute(
                "SELECT a.id AS attempt_id, a.execution_id, a.attempt_number, a.slurm_job_id "
                "FROM execution_attempts a JOIN executions e USING (execution_id) "
                "WHERE a.platform_id = %(platform)s AND a.status = ANY(%(final)s) "
                "AND e.kind = 'execution' AND a.worker_protocol >= %(protocol)s "
                f"AND {_CONTROLLER_OPERABLE} {archive}"
                "AND (a.slurm_job_id IS NULL OR EXISTS (SELECT 1 "
                "FROM execution_attempt_accounting acc WHERE acc.attempt_id = a.id "
                "AND acc.status = 'recorded' AND acc.slurm_state IS NOT NULL "
                "AND acc.slurm_state = ANY(%(settled)s))) "
                "AND a.id <> ALL(%(exclude)s) "
                "AND NOT EXISTS (SELECT 1 FROM attempt_input_deletions d "
                "WHERE d.attempt_id = a.id) "
                "ORDER BY a.id DESC LIMIT %(limit)s",
                {
                    "platform": platform_id,
                    "final": list(FINAL_ATTEMPT_STATUSES),
                    "protocol": WORKER_PROTOCOL,
                    "settled": list(SETTLED_JOB_STATES),
                    "exclude": sorted(set(exclude)),
                    "limit": limit,
                },
            ).fetchall()
        return [InputJob(**row) for row in rows]

    def record_input(
        self, attempt_id: int, platform_id: UUID | str, outcome: str, detail: str | None = None
    ) -> bool:
        """
        Records an attempt's input.pkl outcome once, only while the attempt is
        still final. Returns `False` when it was recorded already or is not final.
        """
        if outcome not in INPUT_OUTCOMES or (outcome == "refused") != (detail is not None):
            raise ValueError("Invalid input deletion outcome")
        with transaction(self.database, None, "record an input deletion") as cursor:
            row = cursor.execute(
                "INSERT INTO attempt_input_deletions (attempt_id, platform_id, outcome, detail) "
                "SELECT a.id, a.platform_id, %s, %s FROM execution_attempts a "
                "WHERE a.id = %s AND a.platform_id = %s AND a.status = ANY(%s) "
                "ON CONFLICT (attempt_id) DO NOTHING RETURNING attempt_id",
                (
                    outcome,
                    None if detail is None else detail[:200],
                    attempt_id,
                    platform_id,
                    list(FINAL_ATTEMPT_STATUSES),
                ),
            ).fetchone()
        return row is not None

    # Environment GC ------------------------------------------------------------

    def collectable_environments(
        self, platform_id: UUID | str, environment_ids: Iterable[str], *, days: int
    ) -> tuple[set[str], set[str]]:
        """
        Of `environment_ids` (directory names found on the Platform's login node),
        which environment GC may consider, in two sets:

        - **idle**: known (an attempt on this Platform ran an execution that asked
          for it) and referenced by no execution that may still run (`pending` or
          `active`, on any Platform). Their stale runtimes may be removed.
        - **expired**: idle, and no execution asked for it in the last `days` days
          (by its last change). These may be removed whole, if the login node's
          own marker agrees.

        An environment this database does not know is in neither set.
        """
        if days < 1:
            raise ValueError("days must be at least 1")
        digests = sorted({"sha256:" + _environment_id(e) for e in environment_ids})
        if not digests:
            return set(), set()
        with transaction(self.database, None, "read collectable environments") as cursor:
            rows = cursor.execute(
                "SELECT e.requested_options ->> 'environment_digest' AS digest, "
                "bool_or(e.status = ANY(%(live)s)) AS live, "
                "max(e.updated_at) < now() - make_interval(days => %(days)s) AS expired, "
                "bool_or(EXISTS (SELECT 1 FROM execution_attempts a "
                "WHERE a.execution_id = e.execution_id AND a.platform_id = %(platform)s)) "
                "AS known "
                "FROM executions e "
                "WHERE e.requested_options ->> 'environment_digest' = ANY(%(digests)s) "
                "GROUP BY 1",
                {
                    "live": list(_LIVE_EXECUTION_STATUSES),
                    "days": days,
                    "platform": platform_id,
                    "digests": digests,
                },
            ).fetchall()
        idle = {r["digest"][len("sha256:") :] for r in rows if r["known"] and not r["live"]}
        expired = {
            r["digest"][len("sha256:") :]
            for r in rows
            if r["known"] and not r["live"] and r["expired"]
        }
        return idle, expired

    def environment_live(self, environment_id: str) -> bool:
        """Whether an execution that may still run (on any Platform) asked for it."""
        with transaction(self.database, None, "read an environment's use") as cursor:
            row = cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM executions "
                "WHERE requested_options ->> 'environment_digest' = %s "
                "AND status = ANY(%s)) AS live",
                ("sha256:" + _environment_id(environment_id), list(_LIVE_EXECUTION_STATUSES)),
            ).fetchone()
        assert row is not None
        return bool(row["live"])

    # Disk --------------------------------------------------------------------

    def record_disk(self, platform_id: UUID | str, level: str, used_percent: int | None) -> None:
        """Records the Platform's latest disk check."""
        if level not in DISK_LEVELS or (level == "unknown") != (used_percent is None):
            raise ValueError("Invalid disk report")
        with transaction(self.database, None, "record a disk report") as cursor:
            cursor.execute(
                "INSERT INTO platform_disk_reports (platform_id, level, used_percent) "
                "VALUES (%s, %s, %s) ON CONFLICT (platform_id) DO UPDATE SET "
                "level = EXCLUDED.level, used_percent = EXCLUDED.used_percent, "
                "checked_at = now()",
                (platform_id, level, used_percent),
            )

    # Summary -----------------------------------------------------------------

    def summary(self, platform_id: UUID) -> StorageSummary:
        """The Platform's storage health; see [`db.scratch.StorageSummary`]."""
        with transaction(self.database, None, "read run storage health") as cursor:
            archive = cursor.execute(
                "SELECT count(*) FILTER (WHERE status = 'pending') AS pending, "
                "count(*) FILTER (WHERE status = 'archived') AS archived, "
                "count(*) FILTER (WHERE status = 'failed') AS failed, "
                "count(*) FILTER (WHERE status = 'failed' "
                "AND last_error LIKE 'provenance_mismatch%%') AS refused, "
                "count(*) FILTER (WHERE sweep_status = 'swept') AS swept, "
                "count(*) FILTER (WHERE sweep_status = 'refused') AS sweep_refused "
                "FROM run_archive_jobs WHERE platform_id = %s",
                (platform_id,),
            ).fetchone()
            inputs = cursor.execute(
                "SELECT outcome, count(*) AS n FROM attempt_input_deletions "
                "WHERE platform_id = %s GROUP BY outcome",
                (platform_id,),
            ).fetchall()
            disk = cursor.execute(
                "SELECT level, used_percent, checked_at FROM platform_disk_reports "
                "WHERE platform_id = %s",
                (platform_id,),
            ).fetchone()
        assert archive is not None
        counted = {r["outcome"]: r["n"] for r in inputs}
        return StorageSummary(
            archive={k: archive[k] for k in ("pending", "archived", "failed", "refused")},
            sweep={"swept": archive["swept"], "refused": archive["sweep_refused"]},
            input_deletion={k: counted.get(k, 0) for k in INPUT_OUTCOMES},
            disk=None if disk is None else DiskReport(**disk),
        )
