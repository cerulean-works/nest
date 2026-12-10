"""
Batched Slurm accounting collection (#263).

When an attempt with a Slurm job ID becomes final, the registry queues it in the
same transaction (migration 0031), so the queue survives a Controller restart. An
[`accounting.AccountingCollector`] runs on each Controller for the Platform it
serves and, every `NEST_ACCOUNTING_INTERVAL` seconds, makes at most one `sacct`
call for at most `NEST_ACCOUNTING_BATCH` due jobs (see
[`backends.slurm.SlurmBackend.accounting_batch`]). However many jobs end at once,
Slurm sees at most one accounting query per interval from each Controller.

For each job the call covered:

| `sacct` answered | Then |
| --- | --- |
| a final record | stored (`available`) |
| no record, or one not final yet (slurmdbd lag, a cancellation not applied yet) | retried with backoff (doubling from the interval, at most an hour) |
| the same, `NEST_ACCOUNTING_DEADLINE` after the job became final | stored as `unavailable` (`deadline`) |

A query that fails (SSH or `sacct` error) counts no try and applies no deadline:
nothing was learned, so its jobs are simply due again at the next run. An attempt
the Controller may not operate with its own credentials (Mode B or `user_owned`,
see [`admission.RegistryAdmission.operable`]) is never queried and is stored as
`unavailable` with that reason. Nothing is ever filled in or assumed.

The collector uses the admission's own backend, the same SSH transport and login
node as status and reconcile queries.
"""

from __future__ import annotations

import threading
import time
from datetime import timedelta
from typing import TYPE_CHECKING

from ._logging import get_logger
from .db.accounting import AccountingStore, QueuedJob
from .db.connection import DatabaseError
from .errors import InfrastructureError

if TYPE_CHECKING:
    from .admission import RegistryAdmission
    from .config import AccountingPolicy

logger = get_logger("nest.accounting")

__all__ = ["MAX_BACKOFF", "AccountingCollector"]

MAX_BACKOFF = 3600.0
"""Longest wait, in seconds, before a job without a final record is read again."""


class AccountingCollector:
    """
    Collects the served Platform's queued accounting records on a daemon thread.

    Args:
        admission ([`admission.RegistryAdmission`]): The Controller's admission:
            its database, Platform, backend and operability rule.
        policy ([`config.AccountingPolicy`]): Interval, batch size and deadline.
        clock (`Callable[[], float]`, *optional*): Wall-clock seconds, for tests.
    """

    def __init__(self, admission: RegistryAdmission, policy: AccountingPolicy, *, clock=time.time):
        self.admission = admission
        self.policy = policy
        self.store = AccountingStore(admission.registry.database)
        self._clock = clock
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="nest-accounting", daemon=True)
        self.calls = 0
        """`sacct` calls made so far."""

    @property
    def lease(self) -> timedelta:
        """How long a claimed job is left to this collector: longer than a query can take."""
        ssh_timeout = float(getattr(self.admission.backend.config, "ssh_timeout", 60) or 60)
        return timedelta(seconds=max(2 * self.policy.interval, 2 * ssh_timeout + 60))

    def backoff(self, tries: int) -> timedelta:
        """The wait before the next read of a job read `tries` times without a final record."""
        delay = self.policy.interval * (2 ** min(max(tries - 1, 0), 16))
        return timedelta(seconds=min(delay, max(MAX_BACKOFF, self.policy.interval)))

    def collect(self) -> int:
        """
        One run: claims up to a batch of due jobs and reads them with at most one
        `sacct` call.

        Returns:
            `int`: `sacct` calls made (0 or 1).

        Raises:
            [`db.DatabaseError`]: If the queue cannot be read or written.
        """
        admission = self.admission
        claimed = self.store.claim(admission.platform_id, limit=self.policy.batch, lease=self.lease)
        if not claimed:
            return 0
        query: list[QueuedJob] = []
        for job in claimed:
            attempt = admission.registry.get_attempt(job.attempt_id)
            refusal = "attempt_missing" if attempt is None else admission.operable(attempt)
            if refusal is not None:
                self.store.record_unavailable(job, refusal)
                continue
            query.append(job)
        if not query:
            return 0
        started = time.monotonic()
        self.calls += 1
        try:
            records = admission.backend.accounting_batch([job.slurm_job_id for job in query])
        except InfrastructureError as exc:
            logger.warning(
                "Slurm accounting not read jobs=%s kind=%s duration=%.2f",
                len(query),
                exc.kind,
                time.monotonic() - started,
            )
            self.store.release(query, f"query_failed:{exc.kind}")
            return 1
        now = self._clock()
        stored = deferred = expired = 0
        for job in query:
            record = records.get(job.slurm_job_id)
            if record is not None and record.final:
                self.store.record(job, record)
                stored += 1
            elif now - job.enqueued_at.timestamp() >= self.policy.deadline:
                self.store.record_unavailable(
                    job, "deadline", raw=record.raw if record is not None else None
                )
                expired += 1
            else:
                why = f"not_final:{record.state.split()[0]}" if record is not None else "no_record"
                self.store.defer(job, self.backoff(job.tries + 1), why)
                deferred += 1
        logger.info(
            "Slurm accounting read jobs=%s stored=%s deferred=%s unavailable=%s duration=%.2f",
            len(query),
            stored,
            deferred,
            expired,
            time.monotonic() - started,
        )
        return 1

    def run_once(self) -> None:
        """[`accounting.AccountingCollector.collect`], logging instead of raising."""
        try:
            self.collect()
            size, age = self.store.backlog(self.admission.platform_id)
        except DatabaseError as exc:
            logger.error("Slurm accounting collection failed: %s", exc)
            return
        except Exception:
            logger.exception("Slurm accounting collection failed")
            return
        if size:
            logger.info("Slurm accounting backlog size=%s oldest_age=%.0f", size, age or 0.0)

    def _run(self) -> None:
        while not self._stop.wait(self.policy.interval):
            self.run_once()

    def start(self) -> AccountingCollector:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)
