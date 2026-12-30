"""
Scratch maintenance of one Platform's cluster storage (#431 Phase 2, PR C).

Three tasks, each off by default, run by one daemon thread per served Platform
([`scratch.ScratchMaintainer`]):

- **input.pkl deletion** (`NEST_INPUT_DELETE_AT_TERMINAL`; maintainer decision 6
  on #431): a final attempt's `input.pkl`, which may hold user data and is never
  archived, is deleted from its own attempt directory. Never a live attempt's,
  never one whose Slurm job accounting has not settled (Slurm may requeue it
  into the same directory), never the result or any other file, and with the
  run archive on, only after the attempt's archive is no longer pending. A
  failed try backs off.
- **Environment GC** (`NEST_ENV_GC_DAYS`): environments no execution has asked
  for in that many days, and stale runtimes of environments no live execution
  uses, are removed. The database decides what may be considered
  ([`db.scratch.ScratchIndex.collectable_environments`]) and the login node's
  own use mark, renewed by every cache hit under a shared lock, must agree
  ([`backends.slurm.SlurmBackend.collect_environments`]). An environment this
  database does not know, or one without a use mark, is never removed. On a
  Platform with a package store, neither is one that couldn't be built again
  there, or of which nobody knows ([`scratch.Rebuildable`]); some of those are
  then checked in the background.
- **Disk reports** (`NEST_DISK_CHECK`): how full the work file systems are,
  as a level against `NEST_DISK_HIGH_PERCENT` and `NEST_DISK_CRITICAL_PERCENT`.

Each outcome is a bounded `nest.signal` line ([`signals`]) for the monitor
(#114); environment removals are also audited (`environment.collected`). Nothing
here holds a path, host or secret in what it records.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

from . import signals
from ._logging import get_logger
from .backends.slurm import MAX_GC_CHUNK, EnvironmentCollection
from .db.connection import DatabaseError
from .errors import InfrastructureError

if TYPE_CHECKING:
    from .audit import AuditLog
    from .backends.slurm import SlurmBackend
    from .db.scratch import ScratchIndex

__all__ = [
    "DiskThresholds",
    "EnvironmentReviewer",
    "Rebuildable",
    "ScratchMaintainer",
    "disk_level",
]

logger = get_logger(__name__)

ENV_GC_EVERY = timedelta(days=1)
"""How often environment GC runs at most."""
ENV_GC_PER_PASS = 2000
"""Most idle environments one GC pass considers, in chunks of
[`backends.slurm.MAX_GC_CHUNK`]; the next pass goes on after the last one."""
INPUT_BACKOFF = timedelta(minutes=10)
INPUT_MAX_BACKOFF = timedelta(days=1)
"""A failed input.pkl deletion waits `INPUT_BACKOFF`, doubled after each failed try
up to `INPUT_MAX_BACKOFF`, before it is tried again, so one that keeps failing
never holds the others back."""


class DiskThresholds:
    """`high` and `critical` percentages; `critical` is at least `high`."""

    def __init__(self, high: int, critical: int):
        if not 1 <= high <= critical <= 100:
            raise ValueError("Disk thresholds must satisfy 1 <= high <= critical <= 100")
        self.high = high
        self.critical = critical


def disk_level(used: int | None, thresholds: DiskThresholds) -> str:
    """`ok`, `high`, `critical`, or `unknown` without a reading."""
    if used is None:
        return "unknown"
    if used >= thresholds.critical:
        return "critical"
    if used >= thresholds.high:
        return "high"
    return "ok"


def _reason(exc: Exception) -> str:
    """A loggable reason without paths or the database's address."""
    if isinstance(exc, InfrastructureError):
        return f"{type(exc).__name__}: {exc.kind}"
    return type(exc).__name__


@dataclass
class Rebuildable:
    """
    Which environments could be built again on a Platform with a package store. One that is
    neither `supported` nor `refused` is unknown.

    Attributes:
        supported (`set[str]`): Its lock has a wheel that fits for every package, for each
            architecture the environment was used on, by today's settings. Whether the
            package index still serves them isn't known.
        refused (`set[str]`): Not so for one of them.
        unchecked (`dict[tuple[str, str], datetime | None]`): What a check could find out:
            the environment and an architecture, and when it was last tried.
    """

    supported: set[str] = field(default_factory=set)
    refused: set[str] = field(default_factory=set)
    unchecked: dict[tuple[str, str], datetime | None] = field(default_factory=dict)


class EnvironmentReviewer(Protocol):
    """What environment GC asks on a Platform with a package store
    ([`package_runs.PackageRuns`])."""

    def rebuildable(self, environment_ids: Collection[str]) -> Rebuildable | None: ...

    def review(self, unchecked: Mapping[tuple[str, str], datetime | None]) -> None: ...


class ScratchMaintainer:
    """
    Runs the enabled scratch tasks for one Platform on a daemon thread. See the
    module documentation.

    Args:
        index ([`db.scratch.ScratchIndex`]): Reads and records.
        backend ([`backends.slurm.SlurmBackend`]): The served Platform's backend.
        platform_id (`UUID`): The served Platform.
        interval (`float`): Seconds between passes.
        batch (`int`): Most input.pkl deletions one pass makes.
        delete_inputs (`bool`): Delete final attempts' input.pkl.
        after_archive (`bool`): The run archive is on: wait for each attempt's
            archive to finish first.
        env_gc_days (`int | None`): Environment GC's period; `None` is off.
        disk (`DiskThresholds | None`): Check disk usage; `None` is off.
        audit ([`audit.AuditLog`], *optional*): Records environment removals.
        reviewer ([`scratch.EnvironmentReviewer`], *optional*): On a Platform with a package
            store: environment GC leaves alone what it doesn't call `supported`.
    """

    def __init__(
        self,
        index: ScratchIndex,
        backend: SlurmBackend,
        platform_id: UUID,
        *,
        interval: float,
        batch: int,
        delete_inputs: bool = False,
        after_archive: bool = False,
        env_gc_days: int | None = None,
        disk: DiskThresholds | None = None,
        audit: AuditLog | None = None,
        reviewer: EnvironmentReviewer | None = None,
    ):
        if interval <= 0 or batch < 1 or (env_gc_days is not None and env_gc_days < 1):
            raise ValueError("interval, batch and env_gc_days must be positive")
        self.index = index
        self.backend = backend
        self.platform_id = platform_id
        self.interval = interval
        self.batch = batch
        self.delete_inputs = delete_inputs
        self.after_archive = after_archive
        self.env_gc_days = env_gc_days
        self.disk = disk
        self.audit = audit
        self.reviewer = reviewer
        self._last_gc: float | None = None
        self._gc_cursor = ""
        self._input_failures: dict[int, tuple[int, float]] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="nest-scratch", daemon=True)

    # input.pkl ---------------------------------------------------------------

    def delete_due_inputs(self) -> int:
        """
        Deletes the input.pkl of each due final attempt, or records why not.

        Returns:
            `int`: How many attempts were due.
        """
        now = time.monotonic()
        waiting = [a for a, (_, due) in self._input_failures.items() if due > now]
        jobs = self.index.due_inputs(
            self.platform_id, limit=self.batch, after_archive=self.after_archive, exclude=waiting
        )
        for job in jobs:
            try:
                answer = self.backend.delete_input(
                    job.execution_id, job.attempt_number, job_id=job.slurm_job_id
                )
            except (InfrastructureError, ValueError) as exc:
                tries = self._input_failures.get(job.attempt_id, (0, 0.0))[0] + 1
                wait = min(
                    INPUT_BACKOFF.total_seconds() * 2 ** min(tries - 1, 20),
                    INPUT_MAX_BACKOFF.total_seconds(),
                )
                self._input_failures[job.attempt_id] = (tries, now + wait)
                signals.emit("input_delete", outcome="retry")
                logger.warning(
                    "input.pkl deletion try failed execution_id=%s attempt=%s reason=%s",
                    job.execution_id,
                    job.attempt_number,
                    _reason(exc),
                )
                continue
            self._input_failures.pop(job.attempt_id, None)
            outcome, detail = (
                ("refused", answer.removeprefix("mismatch "))
                if answer.startswith("mismatch")
                else (answer, None)
            )
            if self.index.record_input(job.attempt_id, self.platform_id, outcome, detail):
                signals.emit("input_delete", outcome=outcome)
                log = logger.error if outcome == "refused" else logger.info
                log(
                    "input.pkl %s execution_id=%s attempt=%s%s",
                    outcome,
                    job.execution_id,
                    job.attempt_number,
                    f" reason={detail}" if detail else "",
                )
        return len(jobs)

    # Environment GC ------------------------------------------------------------

    def collect_environments(self) -> int:
        """
        Runs one environment GC pass.

        Returns:
            `int`: How many environments and runtimes were removed.
        """
        assert self.env_gc_days is not None
        found = self.backend.environment_ids()
        idle, expired = self.index.collectable_environments(
            self.platform_id, found, days=self.env_gc_days
        )
        if not idle:
            logger.info("Environment GC found=%s idle=0 removed=0", len(found))
            return 0
        # Each pass goes on after the last one's environments, wrapping around, so
        # environments kept every time (recent or unmarked) never hold others back.
        ordered = sorted(idle)
        start = next((i for i, env in enumerate(ordered) if env > self._gc_cursor), 0)
        considered = (ordered[start:] + ordered[:start])[:ENV_GC_PER_PASS]
        result, due = EnvironmentCollection(done=True), 0
        refused = unknown = 0
        unchecked: dict[tuple[str, str], datetime | None] = {}
        for i in range(0, len(considered), MAX_GC_CHUNK):
            asked = considered[i : i + MAX_GC_CHUNK]
            again = None
            if self.reviewer is not None:
                again = self.reviewer.rebuildable(asked)
                if again is None:
                    logger.warning(
                        "Environment GC can't tell which environments could be built again: "
                        "nothing more is removed"
                    )
                    break
            # Read again right before the command: a run may have been admitted since.
            idle, expired = self.index.collectable_environments(
                self.platform_id, asked, days=self.env_gc_days
            )
            chunk = [env for env in asked if env in idle]
            if again is not None:
                refused += sum(env in again.refused for env in chunk)
                unknown += sum(
                    env not in again.refused and env not in again.supported for env in chunk
                )
                unchecked.update((e, when) for e, when in again.unchecked.items() if e[0] in idle)
                chunk = [env for env in chunk if env in again.supported]
                expired &= set(chunk)
            if not chunk:
                self._gc_cursor = asked[-1]
                continue
            try:
                part = self.backend.collect_environments(
                    expired=[env for env in chunk if env in expired],
                    idle=chunk,
                    days=self.env_gc_days,
                )
            except InfrastructureError as exc:
                # What the login node said it removed before it stopped answering
                # is recorded, then the failure is raised.
                part = self.backend.arrived(exc)
                self._record_gc(part, part.stranded)
                raise
            self._gc_cursor = asked[-1]
            due += len(expired)
            result.removed += part.removed
            result.runtimes += part.runtimes
            result.kept.update(part.kept)
            result.image_unreadable = result.image_unreadable or part.image_unreadable
            # As soon as the chunk has answered: a later chunk that fails must not
            # lose the record of what this one removed.
            self._record_gc(part)
        logger.info(
            "Environment GC found=%s idle=%s considered=%s expired=%s removed=%s "
            "runtimes_removed=%s kept_unmarked=%s kept_recent=%s kept_otherfs=%s image=%s",
            len(found),
            len(ordered),
            len(considered),
            due,
            len(result.removed),
            len(result.runtimes),
            sum(1 for why in result.kept.values() if why == "unmarked"),
            sum(1 for why in result.kept.values() if why == "recent"),
            sum(1 for why in result.kept.values() if why == "otherfs"),
            "skipped" if result.image_unreadable else "checked",
        )
        if self.reviewer is not None:
            logger.info(
                "Environment GC kept what may not be built again refused=%s unknown=%s to_check=%s",
                refused,
                unknown,
                len(unchecked),
            )
            self.reviewer.review(unchecked)
        return len(result.removed) + len(result.runtimes)

    def _record_gc(
        self, part: EnvironmentCollection, stranded: Sequence[tuple[str, str | None]] = ()
    ) -> None:
        """Signals and audits what one command of environment GC removed, and what it moved
        away and could not put back for certain: a later pass deletes that."""
        for _ in part.removed:
            signals.emit("env_gc", outcome="removed")
        for _ in part.runtimes:
            signals.emit("env_gc", outcome="runtime_removed")
        details = {"environments": len(part.removed), "runtimes": len(part.runtimes)}
        if stranded:
            signals.emit("env_gc", outcome="stranded")
            runtimes = sum(runtime is not None for _, runtime in stranded)
            details["stranded_environments"] = len(stranded) - runtimes
            details["stranded_runtimes"] = runtimes
            logger.warning(
                "Environment GC could not put back environments=%s runtimes=%s: they stay in "
                "environments/.gc-trash for a day",
                len(stranded) - runtimes,
                runtimes,
            )
        if self.audit is not None and any(details.values()):
            self.audit.record(
                "environment.collected",
                "failed" if stranded else "succeeded",
                resource_type="platform",
                resource_id=str(self.platform_id),
                details=details,
            )

    # Disk --------------------------------------------------------------------

    def check_disk(self) -> str:
        """Checks the work file systems and records and signals their level."""
        assert self.disk is not None
        try:
            used: int | None = self.backend.disk_usage()
        except (InfrastructureError, ValueError) as exc:
            used = None
            logger.warning("Disk check failed reason=%s", _reason(exc))
        level = disk_level(used, self.disk)
        signals.emit("disk", level=level)
        self.index.record_disk(self.platform_id, level, used)
        if level in ("high", "critical"):
            logger.warning("disk_%s: work file system %s%% full", level, used)
        return level

    # Loop --------------------------------------------------------------------

    def run_once(self) -> None:
        """One pass of every enabled task; a failing task never stops the others."""
        if self.disk is not None:
            self._guarded("Disk check", self.check_disk)
        if self.delete_inputs:
            self._guarded("input.pkl deletion", self.delete_due_inputs)
        now = time.monotonic()
        if self.env_gc_days is not None and (
            self._last_gc is None or now - self._last_gc >= ENV_GC_EVERY.total_seconds()
        ):
            self._last_gc = now
            if not self._guarded("Environment GC", self.collect_environments):
                signals.emit("env_gc", outcome="failed")

    def _guarded(self, what: str, task) -> bool:
        try:
            task()
        except (DatabaseError, InfrastructureError, ValueError) as exc:
            logger.error("%s pass failed: %s", what, _reason(exc))
            return False
        except Exception:
            # The loop must outlive one bad pass.
            logger.exception("%s pass failed", what)
            return False
        return True

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.run_once()

    def start(self) -> ScratchMaintainer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)
