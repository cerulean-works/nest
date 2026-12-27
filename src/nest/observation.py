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
record yet) or a failed query leaves the attempt as it is. The sweep's age threshold
does not apply. Nothing here writes accounting: an attempt that becomes final
enqueues the accounting collector as every other final attempt does.

One pass per interval is shared by every replica of the Platform through the
database ([`db.ExecutionRegistry.claim_observation`]), so replicas do not multiply
the queries. The pass only reads states; its metrics are `nest.signal` lines (see
[`signals.SIGNALS`]).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Sequence
from datetime import timedelta
from typing import TYPE_CHECKING

from . import signals
from ._logging import get_logger
from .db.connection import DatabaseError
from .errors import InfrastructureError

if TYPE_CHECKING:
    from .admission import RegistryAdmission
    from .db.executions import Attempt

__all__ = ["OUTCOME_READS_PER_PASS", "AttemptObserver"]

logger = get_logger("nest.observation")

OUTCOME_READS_PER_PASS = 20
"""
Most attempts one pass reads the outcome record of. A `COMPLETED` `execution`
attempt is settled only from that record, read with one command on the login node
(as `settle` reads it); beyond this many, the pass leaves the rest for its next
one and resumes there, so none is starved. The Slurm queries name every live
attempt whatever this bound.
"""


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
                has no attempt to observe or another replica made the pass of this
                interval.
        """
        attempts = [
            attempt for attempt in self.admission.settleable() if attempt.slurm_job_id is not None
        ]
        if not attempts or not self.admission.registry.claim_observation(
            self.admission.platform_id, self.interval
        ):
            return False
        states, failed = self._query(attempts)
        self._apply(attempts, states, failed)
        return True

    def _query(self, attempts: list[Attempt]) -> tuple[dict[int, str], bool]:
        """
        Asks Slurm for the attempts' jobs, chunk by chunk, and returns what it
        reported, by job ID, and whether a command failed. A job Slurm reported
        nothing for is absent from the states, so its attempt stays as it is.
        """
        backend = self.admission.backend
        states: dict[int, str] = {}
        failed = False
        for chunk in _chunks(attempts, backend.STATUS_CHUNK):
            ids = [attempt.slurm_job_id for attempt in chunk if attempt.slurm_job_id is not None]
            queued, failed = self._command("squeue", failed, backend.queue_batch, ids)
            if queued is None:
                continue
            states.update({job_id: info.state for job_id, info in queued.items()})
            # Only the jobs that left the queue are looked up in accounting.
            left = [job_id for job_id in ids if job_id not in queued]
            if left:
                found, failed = self._command("sacct", failed, backend.final_states, left)
                states.update(found or {})
        return states, failed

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

    def _apply(self, attempts: list[Attempt], states: dict[int, str], failed: bool) -> None:
        """
        Applies the states to the attempts they were read for, and writes the
        pass's signal. An attempt Slurm reported nothing for is left as it is.
        """
        ordered = [a for a in attempts if a.id > self._cursor] + [
            a for a in attempts if a.id <= self._cursor
        ]
        reads = OUTCOME_READS_PER_PASS
        observed = changed = 0
        for attempt in ordered:
            assert attempt.slurm_job_id is not None
            state = states.get(attempt.slurm_job_id)
            if state is None:
                continue  # Not reported, or its query failed: left as it is.
            completed = state.split()[0] == "COMPLETED"
            if completed and reads == 0:
                continue  # Its outcome record is read by the next pass, from here.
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
            outcome="failed" if failed else "ok",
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
