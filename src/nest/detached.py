"""
Durable detached execution (C03) and its lifecycle view (C04).

`SubmitExecution` admits a call through [`admission.RegistryAdmission`] exactly as
`Execute` does: the execution, its `submitting` attempt and its reservation are
committed before anything is staged or submitted. It then hands the rest
(environment build, staging, the worker's `sbatch`) to a
[`detached.DetachedRunner`] worker on this Controller and answers without waiting
for the computation. The work goes on when the client disconnects or exits.

Acknowledgement states, from what the registry has recorded:

- `accepted`: durably registered and reserved; no Slurm job confirmed yet.
- `confirmed`: `sbatch` returned a Slurm job ID and it is recorded.
- `unknown`: `sbatch` may have run but no job ID was recorded; the attempt keeps
  its reservation and is never resubmitted automatically.

Lifecycle states ([`detached.describe`]) are derived from the latest attempt:
`PREPARING` (`submitting`), `QUEUED` (`submitted`), `RUNNING` (`running`),
`SUCCEEDED`, `FAILED`, `CANCELLED` and `UNKNOWN`. Each comes with its evidence:
`scheduler` when this call queried Slurm through the attempt's authorized
channel, `registry` for the last recorded state, and `stale` when no authorized
channel can reach the scheduler now (a Mode B attempt without the user's
session); a stale state is never refreshed with the Controller's credentials.

A Controller restart loses the runner's in-memory queue. That is safe: an attempt
that never passed its sbatch fence is settled by restart recovery as a known
failure with no Slurm job (see [`db.ExecutionRegistry.mark_interrupted`]), and one
that did becomes `unknown` and keeps its reservation until reconciled.
"""

from __future__ import annotations

import queue
import threading
from dataclasses import dataclass, field

import grpc

from ._logging import get_logger, request_context
from .admission import Admission, AdmissionRefusedError, BuildSlot, RegistryAdmission
from .backends.slurm import BuildProgress
from .db.connection import DatabaseError
from .db.executions import Attempt, Execution
from .errors import (
    ExecutionCancelledError,
    InfrastructureError,
    SlurmJobError,
    SubmissionFencedError,
)
from .outcome import WORKER_PROTOCOL

logger = get_logger("nest.detached")

__all__ = [
    "ACKNOWLEDGEMENTS",
    "STATES",
    "DetachedJob",
    "DetachedRunner",
    "ExecutionView",
    "describe",
]

STATES = ("PREPARING", "QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN")
"""Lifecycle states of an execution, from its latest attempt."""

TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})
"""States that never change again for that attempt."""

ACKNOWLEDGEMENTS = ("accepted", "confirmed", "unknown")
"""Submission acknowledgement states."""

_STATE_OF_ATTEMPT = {
    "submitting": "PREPARING",
    "submitted": "QUEUED",
    "running": "RUNNING",
    "succeeded": "SUCCEEDED",
    "failed": "FAILED",
    "cancelled": "CANCELLED",
    "unknown": "UNKNOWN",
}

REMOTE_APPLICATION_ERROR = "remote_application_error"

MAX_WAIT_SECONDS = 30.0
"""The longest `SubmitExecution` waits for Slurm to confirm the submission."""


@dataclass(frozen=True)
class ExecutionView:
    """
    What a User may see of an execution's lifecycle. See [`detached.describe`].
    """

    execution_id: str
    state: str
    acknowledgement: str
    cancel_requested: bool
    attempt: int = 0
    slurm_job_id: int = 0
    slurm_state: str = ""
    error_kind: str = ""
    error_message: str = ""
    evidence: str = "registry"
    detail: str = ""
    result_available: bool = False
    transport_mode: str = ""

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES


def describe(
    execution: Execution,
    attempt: Attempt | None,
    *,
    evidence: str = "registry",
    detail: str | None = None,
) -> ExecutionView:
    """
    The lifecycle view of an execution from its latest attempt.

    Nothing here infers an outcome from missing evidence: a job Slurm no longer
    reports keeps its last recorded state, `UNKNOWN` stays `UNKNOWN`, and a
    completed job whose outcome record is not read yet stays `RUNNING`.
    """
    cancel_requested = execution.cancel_requested_at is not None
    if attempt is None:
        # Registered, but its attempt was refused before anything was recorded.
        return ExecutionView(
            execution.execution_id,
            "PREPARING" if execution.status in ("pending", "active") else execution.status.upper(),
            "accepted",
            cancel_requested,
            evidence="registry",
            detail=detail or "No attempt is recorded for this execution",
        )
    state = _STATE_OF_ATTEMPT[attempt.status]
    if attempt.slurm_job_id is not None:
        acknowledgement = "confirmed"
    elif attempt.status == "unknown":
        acknowledgement = "unknown"
    else:
        acknowledgement = "accepted"
    explained = detail or _explain(attempt, cancel_requested)
    result_available = attempt.output_ref is not None and (
        attempt.status == "succeeded"
        or (attempt.status == "failed" and attempt.error_kind == REMOTE_APPLICATION_ERROR)
    )
    return ExecutionView(
        execution.execution_id,
        state,
        acknowledgement,
        cancel_requested,
        attempt=attempt.attempt_number,
        slurm_job_id=attempt.slurm_job_id or 0,
        slurm_state=attempt.slurm_state or "",
        error_kind=attempt.error_kind or "",
        error_message=attempt.error_message or "",
        evidence=evidence,
        detail=explained,
        result_available=result_available,
        transport_mode=attempt.endpoint.mode,
    )


def _explain(attempt: Attempt, cancel_requested: bool) -> str:
    status = attempt.status
    if status == "submitting":
        if cancel_requested:
            return (
                "Cancellation requested while the submission was in progress; the exact Slurm "
                "job is cancelled as soon as its ID is recorded"
            )
        return "Accepted; the environment and payload are being prepared for sbatch"
    if status in ("submitted", "running"):
        if attempt.error_kind == "remote_outcome_pending":
            return "The Slurm job completed; its outcome record has not been read yet"
        if cancel_requested:
            return (
                f"Cancellation requested; waiting for Slurm to report job {attempt.slurm_job_id} "
                "finished. Its reservation is kept until then"
            )
        return f"Slurm job {attempt.slurm_job_id} is {(attempt.slurm_state or status).lower()}"
    if status == "unknown":
        return (
            "Whether Slurm accepted or still runs this attempt's job is unknown. Its "
            "reservation is kept, nothing is resubmitted automatically, and an operator "
            "reconciles it (nest-db execution reconcile)"
        )
    if status == "cancelled" and attempt.slurm_job_id is None:
        return "Cancelled before any Slurm job was submitted; nothing ran"
    if status == "cancelled":
        return f"Slurm reported job {attempt.slurm_job_id} {attempt.slurm_state or 'CANCELLED'}"
    if status == "failed" and attempt.error_kind == REMOTE_APPLICATION_ERROR:
        return "The function raised; its error is returned as the result"
    return ""


@dataclass
class DetachedJob:
    """One admitted detached execution, waiting for its build, staging and sbatch."""

    admission: Admission
    payload: bytes
    gpu: int
    cpu: int
    pyproject_toml: bytes | None
    uv_lock: bytes | None
    build_slot: BuildSlot
    runner_slot: BuildSlot
    request_id: str | None = None
    settled: threading.Event = field(default_factory=threading.Event)
    """Set once the job's sbatch outcome is recorded, or it ended without one."""


class DetachedRunner:
    """
    Builds, stages and submits admitted detached executions on daemon threads.

    At most `workers` jobs are prepared at once and at most `queue` more wait;
    [`detached.DetachedRunner.slot`] refuses beyond that, before anything is
    registered. Nothing is ever resubmitted: every outcome is recorded through
    [`admission.RegistryAdmission`], exactly as for `Execute`.

    Args:
        admission ([`admission.RegistryAdmission`]): The registry-backed admission.
        workers (`int`): Worker threads (`NEST_DETACHED_WORKERS`).
        queue (`int`): Jobs that may wait for a worker (`NEST_DETACHED_QUEUE`).
    """

    def __init__(self, admission: RegistryAdmission, *, workers: int = 4, queue_size: int = 16):
        if workers < 1 or queue_size < 0:
            raise ValueError("workers must be positive and queue_size not negative")
        self.admission = admission
        self.workers = workers
        self.queue_size = queue_size
        self._slots = threading.BoundedSemaphore(workers + queue_size)
        self._queue: queue.Queue[DetachedJob | None] = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._stopped = False

    def start(self) -> DetachedRunner:
        with self._lock:
            if self._threads:
                return self
            for index in range(self.workers):
                thread = threading.Thread(
                    target=self._work, name=f"nest-detached-{index}", daemon=True
                )
                thread.start()
                self._threads.append(thread)
        return self

    def stop(self) -> None:
        """Stops taking jobs. Queued jobs are left to restart recovery (see the module)."""
        with self._lock:
            self._stopped = True
            threads, self._threads = self._threads, []
        for _ in threads:
            self._queue.put(None)

    def slot(self) -> BuildSlot:
        """
        Takes a place in the runner without waiting, before admission.

        Raises:
            [`admission.AdmissionRefusedError`]: `limit_detached_queue` with
                `RESOURCE_EXHAUSTED` when every place is taken.
        """
        if not self._slots.acquire(blocking=False):
            raise AdmissionRefusedError(
                "limit_detached_queue",
                f"This Controller is already preparing {self.workers} detached executions "
                f"with {self.queue_size} more waiting; nothing was submitted, retry shortly",
                grpc.StatusCode.RESOURCE_EXHAUSTED,
                {"workers": self.workers, "queue": self.queue_size},
            )
        return BuildSlot(self._slots)

    def submit(self, job: DetachedJob) -> None:
        self.start()
        with self._lock:
            stopped = self._stopped
        if stopped:
            # Left `submitting` for restart recovery, which settles it with no job.
            job.build_slot.release()
            job.runner_slot.release()
            job.settled.set()
            return
        self._queue.put(job)

    def _work(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            try:
                with request_context(job.request_id):
                    self.run(job)
            except Exception:  # Never let one job stop the worker.
                logger.exception(
                    "Detached execution worker failed execution_id=%s", job.admission.execution_id
                )
            finally:
                job.build_slot.release()
                job.runner_slot.release()
                job.settled.set()

    def run(self, job: DetachedJob) -> None:
        """Prepares and submits one job, recording every outcome. Never raises."""
        service = self.admission
        admission = job.admission
        backend = admission.backend
        submitted = False

        def fence() -> None:
            service.fence(admission)

        try:
            if not service.registry.touch_submitting(admission.attempt.id):
                logger.info(
                    "Detached execution settled before preparation; nothing submitted "
                    "execution_id=%s",
                    admission.execution_id,
                )
                return
            environment = None
            if job.pyproject_toml is not None and job.uv_lock is not None:
                build = BuildProgress(before_submit=fence)
                try:
                    env_dir = backend.prepare_environment_bytes(
                        pyproject_toml=job.pyproject_toml,
                        uv_lock=job.uv_lock,
                        progress=build,
                        account=admission.account,
                        partition=admission.partition,
                    )
                except (InfrastructureError, RuntimeError, ValueError) as exc:
                    if build.may_be_running and not isinstance(
                        exc, (SlurmJobError, ExecutionCancelledError, SubmissionFencedError)
                    ):
                        logger.exception("Environment build outcome unknown")
                        service.build_unknown(admission, exc, build.job_id)
                        return
                    raise
                environment = env_dir.rsplit("/", 1)[-1]
            job.build_slot.release()
            protocol = service.pin_worker_protocol(admission, backend)
            job_id, job_dir = backend.submit_payload(
                job.payload,
                gpu=job.gpu,
                cpu=job.cpu,
                environment_id=environment,
                execution_id=admission.execution_id,
                account=admission.account,
                partition=admission.partition,
                time=admission.time,
                bounded=admission.bounded,
                before_submit=fence,
                attempt=(admission.attempt.attempt_number if protocol >= WORKER_PROTOCOL else None),
            )
            submitted = True
            logger.info(
                "Detached worker submitted execution_id=%s job_id=%s job_dir=%s",
                admission.execution_id,
                job_id,
                job_dir,
            )
            if not service.submitted(admission, job_id):
                return  # Recorded by a later recovery sweep; reported unknown meanwhile.
            # A cancellation that arrived while sbatch ran is applied to the exact job.
            if service.registry.cancel_requested(admission.execution_id):
                attempt = service.registry.get_attempt(admission.attempt.id)
                if attempt is not None:
                    service.signal_cancel(attempt, force=True)
        except (InfrastructureError, RuntimeError, ValueError) as exc:
            kind = exc.kind if isinstance(exc, InfrastructureError) else "internal"
            logger.warning(
                "Detached execution not submitted execution_id=%s kind=%s",
                admission.execution_id,
                kind,
            )
            service.failed(admission, exc, submitted=submitted)
        except DatabaseError as exc:
            logger.error(
                "Detached execution left for recovery execution_id=%s: %s",
                admission.execution_id,
                exc,
            )
