"""
Observes the final Slurm state of live attempts without a client poll (#462).

A finished job's attempt stays `submitted` or `running`, with its reservation, until
a status query applies Slurm's state to it. Without a client asking, only the
recovery sweep's [`admission.RegistryAdmission.settle`] does, and only after an
attempt has been unchanged for a threshold of minutes, one job at a time.

With `NEST_OBSERVE_INTERVAL` set (off by default), one
[`observation.AttemptObserver`] per Controller asks Slurm for every live attempt of
the served Platform at once, every interval seconds:

1. one `squeue` for all attempts that have a Slurm job ID
   ([`backends.slurm.SlurmBackend.queue_batch`]);
2. one `sacct` for only the jobs that have left the queue
   ([`backends.slurm.SlurmBackend.final_states`]).

Each command names at most [`backends.slurm.SlurmBackend.STATUS_CHUNK`] jobs, so a
Platform pays two commands per chunk of live attempts per interval, whatever their
number, against up to two per attempt with `settle`.

What Slurm reported is applied through [`admission.RegistryAdmission.observe`], the
one path that records an attempt's state, to the same attempts `settle` takes
([`admission.RegistryAdmission.settleable`]) and with the same `pending_grace`: only
a state Slurm reports settles an attempt, and a job it does not know (`UNKNOWN`, no
record yet) or a failed query leaves the attempt as it is. A `squeue` answer that
failed without saying which job it no longer knows fails its whole batch, and a
record Slurm dates from before the attempt's own submission is not the job's. The
sweep's age threshold does not apply. Nothing here writes accounting: an attempt that becomes final
enqueues the accounting collector as every other final attempt does.

One pass per interval is shared by every replica of the Platform through the
database ([`db.ExecutionRegistry.claim_observation`]), so replicas do not multiply
the queries. The pass holds the Platform's turn while it runs, renewing it before
each Slurm command and each outcome record it reads
([`db.ExecutionRegistry.renew_observation`]) and ending it when it ends, well or
with an error ([`db.ExecutionRegistry.release_observation`]). A pass that lasts
longer than the interval is followed at once by the next one, never by a second
pass beside it. A Controller that stops in the middle of a pass keeps the turn
until its heartbeat is older than [`observation.pass_stale_after`] allows; then
another Controller takes it over, and the first applies nothing more. The pass only reads
states; its metrics are `nest.signal` lines (see [`signals.SIGNALS`]).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from . import signals
from ._logging import get_logger
from .db.connection import DatabaseError
from .errors import InfrastructureError

if TYPE_CHECKING:
    from .admission import RegistryAdmission
    from .db.executions import Attempt

__all__ = ["OUTCOME_READS_PER_PASS", "PASS_STALE_MIN", "AttemptObserver", "pass_stale_after"]

logger = get_logger("nest.observation")

OUTCOME_READS_PER_PASS = 20
"""
Most attempts one pass reads the outcome record of. A `COMPLETED` `execution`
attempt is settled only from that record, read with one command on the login node
(as `settle` reads it); beyond this many, the pass leaves the rest for its next
one and resumes there, so none is starved. The Slurm queries name every live
attempt whatever this bound.
"""


PASS_STALE_MIN = timedelta(seconds=120)
"""Least time a pass may go without renewing its turn before another Controller
of the Platform takes it over. A pass renews before each Slurm command and each
outcome record it reads, and each of those is one SSH command that ends within
the backend's SSH timeout; see [`observation.pass_stale_after`]."""


def pass_stale_after(ssh_timeout: float) -> timedelta:
    """
    How long a pass may go without renewing its turn before another Controller
    takes it over: twice the backend's SSH timeout, at least
    [`observation.PASS_STALE_MIN`] (120 seconds with the default timeout of 60).

    A pass renews its turn right before each command it sends, and every command
    ends within `ssh_timeout` (it is stopped then). So a pass that is still
    running is never silent for longer than one command and a database round trip.
    One that is silent longer has a Controller that stopped in the middle of it.
    """
    return max(timedelta(seconds=2 * ssh_timeout), PASS_STALE_MIN)


def _bucket(count: int) -> str:
    """The `observed` label of [`signals.SIGNALS`] for so many attempts."""
    return "none" if count == 0 else "few" if count < 10 else "many"


def _chunks(attempts: Sequence[Attempt], size: int) -> Iterator[list[Attempt]]:
    for start in range(0, len(attempts), size):
        yield list(attempts[start : start + size])


class AttemptObserver:
    """
    Observes the served Platform's live attempts on a daemon thread.

    Args:
        admission ([`admission.RegistryAdmission`]): The admission whose attempts,
            backend and state transitions are used.
        interval (`float`): Seconds between two passes of the Platform, shared by
            every replica of it.
        pending_grace (`timedelta`): How long an attempt whose outcome record is
            missing stays pending before a pass fails it, as for `settle`.
    """

    def __init__(self, admission: RegistryAdmission, *, interval: float, pending_grace: timedelta):
        if interval <= 0:
            raise ValueError("interval must be positive")
        self.admission = admission
        self.interval = timedelta(seconds=interval)
        self.pending_grace = pending_grace
        # How long a pass of this backend may go without renewing its turn.
        self.stale = pass_stale_after(admission.backend.config.ssh_timeout)
        # Where the next pass resumes reading outcome records; see
        # [`observation.OUTCOME_READS_PER_PASS`].
        self._cursor = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="nest-observation", daemon=True)

    def observe(self) -> bool:
        """
        Runs one pass: asks Slurm for every live attempt of the Platform, in
        batches, and applies what it reported.

        Returns:
            `bool`: Whether this Controller asked Slurm; `False` when the Platform
                has no attempt to observe or another Controller holds the pass
                of this interval.
        """
        attempts = [
            attempt for attempt in self.admission.settleable() if attempt.slurm_job_id is not None
        ]
        if not attempts:
            return False
        registry = self.admission.registry
        token = registry.claim_observation(self.admission.platform_id, self.interval, self.stale)
        if token is None:
            return False
        try:
            states, failed, held = self._query(attempts, token)
            if held:
                self._apply(attempts, states, failed, token)
            else:
                # It read states and applies none of them.
                signals.emit("observe", outcome="failed", observed="none", changed="none")
        finally:
            self._release(token)
        return True

    def _query(self, attempts: list[Attempt], token: UUID) -> tuple[dict[int, str], bool, bool]:
        """
        Asks Slurm for the attempts' jobs, chunk by chunk, and returns what it
        reported, by job ID, whether a command failed, and whether the pass still
        holds its turn. A job Slurm reported nothing for is absent from the states,
        so its attempt stays as it is. The turn is renewed before each command; a
        pass that lost it is ended there, and nothing it read is applied.
        """
        backend = self.admission.backend
        states: dict[int, str] = {}
        failed = False
        # When each job's own submission began: the earliest of the attempts that
        # name the job ID. A job ID with no such time is left out of the answer.
        submitted: dict[int, list[datetime]] = {}
        for attempt in attempts:
            if attempt.sbatch_started_at is not None:
                assert attempt.slurm_job_id is not None
                submitted.setdefault(attempt.slurm_job_id, []).append(attempt.sbatch_started_at)
        begun = {job_id: min(times) for job_id, times in submitted.items()}
        for chunk in _chunks(attempts, backend.STATUS_CHUNK):
            if not self._renew(token, "its next Slurm command"):
                return states, failed, False
            ids = list(dict.fromkeys(a.slurm_job_id for a in chunk if a.slurm_job_id is not None))
            queued, failed = self._command("squeue", failed, backend.queue_batch, ids)
            if queued is None:
                continue
            states.update({job_id: info.state for job_id, info in queued.items()})
            # Only the jobs that left the queue are looked up in accounting.
            left = [job_id for job_id in ids if job_id not in queued]
            if left:
                if not self._renew(token, "its next Slurm command"):
                    return states, failed, False
                # Each job is asked for its own runs only: a record Slurm dates
                # from before the attempt's submission is not the job's.
                found, failed = self._command(
                    "sacct", failed, lambda ids: backend.final_states(ids, since=begun), left
                )
                states.update(found or {})
        return states, failed, True

    def _renew(self, token: UUID, before: str) -> bool:
        """Renews the pass's turn; whether the pass still holds it. One that lost
        it, or cannot find out, says so with its Platform, so that an operator
        sees that two passes met."""
        try:
            held = self.admission.registry.renew_observation(
                self.admission.platform_id, token, self.stale
            )
        except DatabaseError as exc:
            logger.error(
                "Slurm observation pass could not renew its turn platform=%s: %s; it stops "
                "here and applies nothing more of what it read",
                self.admission.platform_id,
                exc,
            )
            return False
        if not held:
            logger.warning(
                "Slurm observation pass gave up its turn platform=%s before %s: another "
                "Controller took the pass over; nothing more of what it read is applied",
                self.admission.platform_id,
                before,
            )
        return held

    def _release(self, token: UUID) -> None:
        """Ends the pass, also when it failed; one that lost its turn ends nothing."""
        try:
            self.admission.registry.release_observation(self.admission.platform_id, token)
        except DatabaseError as exc:
            # The turn ends by itself: the heartbeat grows stale.
            logger.error(
                "Slurm observation pass could not release its turn platform=%s: %s",
                self.admission.platform_id,
                exc,
            )

    def _command[T, R](
        self, command: str, failed: bool, run: Callable[[list[int]], R], job_ids: list[int]
    ) -> tuple[R | None, bool]:
        """Runs one Slurm command and counts it; a failure is logged, never raised."""
        try:
            result = run(job_ids)
        except InfrastructureError as exc:
            logger.warning(
                "Slurm observation query failed command=%s jobs=%s kind=%s",
                command,
                len(job_ids),
                exc.kind,
            )
        except Exception:
            logger.exception(
                "Slurm observation query unreadable command=%s jobs=%s", command, len(job_ids)
            )
        else:
            signals.emit("slurm_command", command=command)
            return result, failed
        signals.emit("slurm_command", command=f"{command}_failed")
        return None, True

    def _apply(
        self, attempts: list[Attempt], states: dict[int, str], failed: bool, token: UUID
    ) -> None:
        """
        Applies the states to the attempts they were read for, and writes the
        pass's signal. An attempt Slurm reported nothing for is left as it is.
        """
        ordered = [a for a in attempts if a.id > self._cursor] + [
            a for a in attempts if a.id <= self._cursor
        ]
        reads = OUTCOME_READS_PER_PASS
        observed = changed = 0
        lost = False
        for attempt in ordered:
            assert attempt.slurm_job_id is not None
            state = states.get(attempt.slurm_job_id)
            if state is None:
                continue  # Not reported, or its query failed: left as it is.
            completed = state.split()[0] == "COMPLETED"
            if completed and reads == 0:
                continue  # Its outcome record is read by the next pass, from here.
            if completed and not self._renew(token, "its next outcome record"):
                # Nothing more is applied by a pass that lost its turn.
                lost = True
                break
            observed += 1
            changed += self.admission.observe(
                {
                    "attempt_id": attempt.id,
                    "execution_id": attempt.execution_id,
                    "status": attempt.status,
                },
                state,
                pending_grace=self.pending_grace,
            )
            if completed:
                reads -= 1
                self._cursor = attempt.id
        signals.emit(
            "observe",
            outcome="failed" if failed or lost else "ok",
            observed=_bucket(observed),
            changed="none" if changed == 0 else "some",
        )

    def _run(self) -> None:
        while not self._stop.wait(self.interval.total_seconds()):
            try:
                self.observe()
            except DatabaseError as exc:
                logger.error("Slurm observation pass failed: %s", exc)
                self._signal_failure()
            except Exception:
                # The loop must outlive one bad pass; nothing else changes by it.
                logger.exception("Slurm observation pass failed")
                self._signal_failure()

    def _signal_failure(self) -> None:
        signals.emit("observe", outcome="failed", observed="none", changed="none")

    def start(self) -> AttemptObserver:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)
