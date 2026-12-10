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
from .db.connection import DatabaseError
from .errors import InfrastructureError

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


def matching_record(
    job: QueuedJob, candidates: list[SlurmJobAccounting]
) -> tuple[SlurmJobAccounting | None, str | None]:
    """
    The record of `job`'s own Slurm job among those Slurm keeps under its job ID,
    or none when that cannot be told.

    A job ID is unique only while the job exists: Slurm may hand it out again
    after its counter wraps or its state is lost. A record is a candidate only
    when all of these hold:

    - its `Submit` falls within the attempt's own `sbatch`: after it started (or
      the attempt was recorded) and before Nest received the job ID, give or
      take [`accounting.SUBMIT_SKEW`]. Slurm sets `Submit` while `sbatch` runs,
      so this window is that call's duration, typically seconds;
    - it names the Slurm account and the HPC user the attempt pinned, when Slurm
      reports them;
    - it is not a `REQUEUED` record (an earlier run of a requeued job).

    A record is attached only when exactly one candidate remains. Several
    candidates are ambiguous and none is attached; nothing is chosen by time.
    What remains assumed is that Slurm does not issue the same job ID twice, to
    the same account and user, during one `sbatch` call.

    Returns:
        `tuple`: The record, or `None` with why none is attached.
    """
    if not candidates:
        return None, "no accounting record yet"
    if job.submitted_after is None or job.submitted_before is None:
        return None, "attempt has no submission window to match"
    low, high = job.submitted_after - SUBMIT_SKEW, job.submitted_before + SUBMIT_SKEW
    matching = [
        c
        for c in candidates
        if c.submit_time is not None
        and low <= c.submit_time <= high
        and (c.account is None or job.slurm_account is None or c.account == job.slurm_account)
        and (c.user is None or job.unix_user is None or c.user == job.unix_user)
        and (c.state.split() or [""])[0] != "REQUEUED"
    ]
    if not matching:
        return None, "no accounting record from this attempt's submission (job ID reused?)"
    if len(matching) > 1:
        return None, f"{len(matching)} accounting records match this attempt; none is attached"
    return matching[0], None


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
    ):
        if interval <= 0 or batch < 1 or deadline <= 0:
            raise ValueError("interval, batch and deadline must be positive")
        self.queue = queue
        self.backend = backend
        self.platform_id = platform_id
        self.interval = timedelta(seconds=interval)
        self.batch = min(batch, backend.ACCOUNTING_BATCH_LIMIT)
        self.deadline = timedelta(seconds=deadline)
        self.lease = timedelta(
            seconds=lease if lease is not None else 2 * backend.config.ssh_timeout + interval
        )
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="nest-accounting", daemon=True)

    def collect(self) -> int:
        """
        Runs one batch: claims due jobs (none when another collector of the
        Platform queried within the interval), asks Slurm once, and stores or
        retries each.

        Returns:
            `int`: How many jobs the call named; `0` when no call was made.
        """
        jobs = self.queue.claim(
            self.platform_id, interval=self.interval, limit=self.batch, lease=self.lease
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
                    recorded += self.queue.record(job.attempt_id, record)
                    continue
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
