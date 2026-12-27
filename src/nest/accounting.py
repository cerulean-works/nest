"""
Collects Slurm accounting for final execution attempts in batches (#263).

The Execution Registry queues every attempt with a Slurm job ID when it becomes
final (see [`db.accounting`]). One [`accounting.AccountingCollector`] per
Controller drains its served Platform's queue: at most one `sacct` call per
interval (shared by every replica of the Platform through the database), naming
at most a batch of jobs, through the same backend and SSH transport as the
Controller's other Slurm queries. A record that is missing, or not final yet
(slurmdbd lags behind the controller), stays queued and is retried with backoff
until the deadline, after which it is stored as `unavailable`. Nothing is filled
in or assumed.

Metrics are not exported; each batch logs its size, duration and the backlog.
"""

from __future__ import annotations

import threading
import time
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from ._logging import get_logger
from .backends.slurm import MAYBE_REQUEUED_JOB_STATES, REQUEUED_JOB_STATES
from .db.connection import DatabaseError
from .db.executions import record_slurm_observation
from .errors import InfrastructureError
from .gpu_types import (
    PartitionCapability,
    PlatformCapabilities,
    observed_gpu_type,
    observed_gpu_types,
)

if TYPE_CHECKING:
    from .backends.slurm import SlurmBackend, SlurmJobAccounting
    from .db.accounting import AccountingQueue, QueuedJob

__all__ = ["AccountingCollector", "matching_record"]

logger = get_logger("nest.accounting")

MAX_BACKOFF = timedelta(hours=1)
"""The longest wait between two queries of one queued job."""

SUBMIT_SKEW = timedelta(minutes=5)
"""Clock difference allowed between the database and the Slurm controller when
matching a record's `Submit` to an attempt's `sbatch`."""

REQUEUE_GAP = timedelta(minutes=5)
"""Longest gap between a requeued run's `End` and its next run's `Submit`
(Slurm sets them at the same moment; this allows for epilog and rounding)."""

_MAX_REQUEUES = 100

_ALWAYS_REQUEUED = REQUEUED_JOB_STATES
"""States Slurm logs only for a run it requeued: a next run follows."""

_MAYBE_REQUEUED = MAYBE_REQUEUED_JOB_STATES
"""States Slurm logs both for a final run and for a run it requeued after a
preemption or node failure (`JobRequeue`)."""


def _base(state: str | None) -> str:
    return (state or "").split()[0] if (state or "").split() else ""


def _next_runs(current: SlurmJobAccounting, eligible: list[SlurmJobAccounting]):
    """The records whose `Submit` is when `current` ended, as a requeue sets it."""
    if current.end_time is None:
        return []
    start, end = current.end_time - timedelta(seconds=1), current.end_time + REQUEUE_GAP
    return [
        c
        for c in eligible
        if c is not current and start <= c.submit_time <= end  # ty: ignore[unsupported-operator]
    ]


def matching_record(
    job: QueuedJob, candidates: list[SlurmJobAccounting]
) -> tuple[SlurmJobAccounting | None, str | None]:
    """
    The record of `job`'s own Slurm job among those Slurm keeps under its job ID,
    or none when that cannot be told.

    A job ID is unique only while the job exists: Slurm may hand it out again
    after its counter wraps or its state is lost. Only records naming the
    Slurm account and HPC user the attempt pinned are considered (a record
    leaving either empty is not), and nothing is ever chosen by time alone:

    - the anchor is the record whose `Submit` falls within the attempt's own
      `sbatch` call: after it started (or the attempt was recorded) and before
      Nest received the job ID, give or take [`accounting.SUBMIT_SKEW`]. Slurm
      sets `Submit` during that call. Several records there are accepted only
      when they are one requeue chain from the earliest;
    - a run Slurm requeued is logged `REQUEUED` (`scontrol requeue`), or
      `PREEMPTED` or `NODE_FAIL` (preemption and node failure under
      `JobRequeue`), and Slurm gives its next run a new `Submit` at the moment
      it ends it. From such a record, the next is the one record submitted at
      its `End`, within [`accounting.REQUEUE_GAP`];
    - the last record of that chain is the job's. A `REQUEUED` end has a next
      run still to come. A `PREEMPTED` or `NODE_FAIL` end is the job's only when
      Nest observed the attempt end in that same state; otherwise its next run
      may not be in accounting yet.

    A missing anchor or next run leaves the attempt without a record for now;
    two possible anchors or next runs are ambiguous and none is attached. What
    remains assumed is that Slurm does not issue the same job ID, to the same
    account and user, during one `sbatch` call or at the moment it requeues it.

    Returns:
        `tuple`: The record, or `None` with why none is attached.
    """
    if not candidates:
        return None, "no accounting record yet"
    if job.submitted_after is None or job.submitted_before is None:
        return None, "attempt has no submission window to match"
    eligible = [
        c
        for c in candidates
        if c.submit_time is not None
        # A pinned identity must be reported and equal: a record that leaves the
        # account or user empty is not verified. An attempt that pinned no
        # account (Slurm's own default) checks the user only.
        and (job.slurm_account is None or c.account == job.slurm_account)
        and (job.unix_user is None or c.user == job.unix_user)
    ]
    low, high = job.submitted_after - SUBMIT_SKEW, job.submitted_before + SUBMIT_SKEW
    anchors = sorted(
        (c for c in eligible if low <= c.submit_time <= high),  # ty: ignore[unsupported-operator]
        key=lambda c: c.submit_time or low,
    )
    if not anchors:
        return None, "no accounting record from this attempt's submission (job ID reused?)"
    current, visited = anchors[0], [anchors[0]]
    for _ in range(_MAX_REQUEUES):
        state = _base(current.state)
        if state not in _ALWAYS_REQUEUED + _MAYBE_REQUEUED:
            break
        successors = _next_runs(current, eligible)
        if len(successors) > 1:
            return (
                None,
                f"requeued; {len(successors)} records could be its next run, none is attached",
            )
        if not successors:
            if state in _ALWAYS_REQUEUED:
                return None, "requeued; its next run is not in accounting yet"
            if state != _base(job.final_state):
                return (
                    None,
                    f"{state} may have been requeued; its next run is not in accounting yet",
                )
            break
        current = successors[0]
        visited.append(current)
    else:
        return None, "requeued too many times to follow"
    if any(not any(a is v for v in visited) for a in anchors):
        return None, f"{len(anchors)} accounting records match this attempt; none is attached"
    return current, None


class AccountingCollector:
    """
    Drains one Platform's accounting queue on a daemon thread.

    Args:
        queue ([`db.accounting.AccountingQueue`]): The queue.
        backend ([`backends.slurm.SlurmBackend`]): The served Platform's backend,
            shared with the Controller's other Slurm queries.
        platform_id (`UUID`): The served Platform.
        interval (`float`): Seconds between `sacct` calls of the Platform.
        batch (`int`): Most jobs one call names.
        deadline (`float`): Seconds after a job ends that it is retried before
            it is stored as `unavailable`.
        lease (`float`, *optional*): Seconds a claimed batch stays reserved for
            this collector; defaults to twice the backend's SSH timeout plus the
            interval, so a batch in progress is never claimed twice.
        submission_limit (`float`, *optional*): The longest an attempt's
            submission may take from its first `sbatch` (an environment build's,
            when it has one) to the worker's `sbatch` returning; the Controller
            passes its restart-recovery budget. Bounds the match window of an
            attempt reconciled later; `None` leaves it unbounded.
        inventory ([`gpu_types.PlatformCapabilities`], *optional*): The Platform's
            GPU type inventory. With it, each record's typed GRES is mapped to the
            logical type of the attempt's partition and stored as its observed
            GPU type ([`gpu_types.observed_gpu_type`]); unknown stays unknown.
    """

    def __init__(
        self,
        queue: AccountingQueue,
        backend: SlurmBackend,
        platform_id: UUID,
        *,
        interval: float,
        batch: int,
        deadline: float,
        lease: float | None = None,
        submission_limit: float | None = None,
        inventory: PlatformCapabilities | None = None,
    ):
        if interval <= 0 or batch < 1 or deadline <= 0:
            raise ValueError("interval, batch and deadline must be positive")
        self.queue = queue
        self.backend = backend
        self.platform_id = platform_id
        self.interval = timedelta(seconds=interval)
        self.batch = min(batch, backend.ACCOUNTING_BATCH_LIMIT)
        self.deadline = timedelta(seconds=deadline)
        self.submission_limit = (
            timedelta(seconds=submission_limit) if submission_limit is not None else None
        )
        self.lease = timedelta(
            seconds=lease if lease is not None else 2 * backend.config.ssh_timeout + interval
        )
        self.inventory = inventory
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="nest-accounting", daemon=True)

    def _observe(self, attempt_id: int, record: SlurmJobAccounting) -> None:
        """
        Records the final allocation Slurm accounting reported (partition, QoS,
        account, nodes) as the attempt's Slurm observation; it replaces what `squeue`
        showed. Never fails the batch.
        """
        try:
            record_slurm_observation(
                self.queue.database,
                attempt_id,
                "sacct",
                partition=record.partition,
                qos=record.qos,
                account=record.account,
                node_list=record.node_list,
            )
        except (DatabaseError, ValueError) as exc:
            logger.warning("Slurm observation not recorded attempt_id=%s: %s", attempt_id, exc)
        hint = self.backend.suggest_worker_exclude(record)
        if hint is not None:
            logger.warning("%s attempt_id=%s", hint, attempt_id)

    def observed(self, job: QueuedJob, record: SlurmJobAccounting) -> str | None:
        """The logical GPU type Slurm allocated to `job`, or `None` when unknown."""
        capability = self._capability(job, record)
        if capability is None or not record.alloc_tres:
            return None
        return observed_gpu_type(record.alloc_tres, capability)

    def observed_types(self, job: QueuedJob, record: SlurmJobAccounting) -> dict[str, str] | None:
        """Each typed GRES Slurm allocated to `job`, mapped to its logical GPU type
        ([`gpu_types.observed_gpu_types`]); `None` without an inventory partition."""
        capability = self._capability(job, record)
        if capability is None or not record.alloc_tres:
            return None
        return observed_gpu_types(record.alloc_tres, capability)

    def _capability(self, job: QueuedJob, record: SlurmJobAccounting) -> PartitionCapability | None:
        """The inventory partition `job` ran on, when the inventory says."""
        if self.inventory is None or job.partition is None or not record.alloc_tres:
            return None
        # An automatic placement submitted a list: map through the partition Slurm
        # reports it ran on, and only when it is one of them.
        submitted = job.partition.split(",")
        name = (
            submitted[0]
            if len(submitted) == 1
            else record.partition
            if record.partition in submitted
            else None
        )
        if name is None:
            return None
        return self.inventory.partition(name)

    def collect(self) -> int:
        """
        Runs one batch: claims due jobs (none when another collector of the
        Platform queried within the interval), asks Slurm once, and stores or
        retries each.

        Returns:
            `int`: How many jobs the call named; `0` when no call was made.
        """
        jobs = self.queue.claim(
            self.platform_id,
            interval=self.interval,
            limit=self.batch,
            lease=self.lease,
            sbatch_limit=self.submission_limit,
        )
        if not jobs:
            return 0
        started = time.monotonic()
        error: str | None = None
        # Only a query Slurm did not answer keeps a row from ever being given up;
        # an answer Nest cannot read or store counts toward the deadline, so one
        # poison record can't stay pending forever.
        query_failed = False
        try:
            records = self.backend.accounting_batch([job.slurm_job_id for job in jobs])
        except InfrastructureError as exc:
            records = {}
            error, query_failed = f"sacct query failed ({exc.kind})", True
            logger.warning(
                "Slurm accounting batch failed platform_id=%s jobs=%s kind=%s",
                self.platform_id,
                len(jobs),
                exc.kind,
            )
        except Exception as exc:
            records = {}
            error = f"sacct output not readable ({type(exc).__name__})"
            logger.exception(
                "Slurm accounting batch unreadable platform_id=%s jobs=%s",
                self.platform_id,
                len(jobs),
            )
        recorded = unavailable = 0
        for job in jobs:
            record, unmatched = matching_record(job, records.get(job.slurm_job_id, []))
            reason = error or unmatched
            if record is not None and record.final:
                try:
                    recorded += self.queue.record(
                        job.attempt_id,
                        record,
                        observed_gpu_type=self.observed(job, record),
                        observed_gpu_types=self.observed_types(job, record),
                        observed_inventory_version=(
                            self.inventory.version if self.inventory is not None else None
                        ),
                    )
                except DatabaseError as exc:
                    # Such as a value outside a column's CHECK; the rest of the
                    # batch is still stored or retried.
                    logger.warning(
                        "Slurm accounting record not stored attempt_id=%s job_id=%s: %s",
                        job.attempt_id,
                        job.slurm_job_id,
                        exc,
                    )
                    reason = "accounting record not storable"
                else:
                    self._observe(job.attempt_id, record)
                    continue
            reason = reason or (
                "no accounting record yet"
                if record is None
                else f"accounting record not final yet ({record.state.split()[0]})"
            )
            status = self.queue.retry(
                job.attempt_id,
                reason,
                backoff=self.interval,
                max_backoff=max(MAX_BACKOFF, self.interval),
                deadline=self.deadline,
                query_failed=query_failed,
            )
            if status == "unavailable":
                unavailable += 1
                logger.warning(
                    "Slurm accounting unavailable after the deadline attempt_id=%s job_id=%s "
                    "tries=%s reason=%s",
                    job.attempt_id,
                    job.slurm_job_id,
                    job.tries + 1,
                    reason,
                )
        pending, oldest = self.queue.backlog(self.platform_id)
        logger.info(
            "Slurm accounting batch platform_id=%s jobs=%s recorded=%s unavailable=%s "
            "duration_ms=%d backlog=%s oldest_enqueued_at=%s",
            self.platform_id,
            len(jobs),
            recorded,
            unavailable,
            (time.monotonic() - started) * 1000,
            pending,
            oldest.isoformat() if oldest else None,
        )
        return len(jobs)

    def _run(self) -> None:
        while not self._stop.wait(self.interval.total_seconds()):
            try:
                self.collect()
            except DatabaseError as exc:
                logger.error("Slurm accounting collection failed: %s", exc)
            except Exception:
                # The loop must outlive one bad batch; its rows stay queued.
                logger.exception("Slurm accounting collection failed")

    def start(self) -> AccountingCollector:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)
