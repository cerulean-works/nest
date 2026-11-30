"""
Detached execution handles (C03/C04).

`fn.submit(...)` returns an [`execution.ExecutionHandle`] as soon as the Controller
has durably accepted the call, without waiting for its computation. The handle
names a stable Nest execution ID, so it can be recreated later, even from another
process, with [`execution.get_execution`]:

```python
>>> import nest
>>> @nest.remote(gpu=1)
... def train(seed):
...     ...
>>> jobs = [train.submit(seed) for seed in range(3)]   # doctest: +SKIP
>>> [job.result() for job in jobs]                     # doctest: +SKIP
```

Independent submissions have no implicit order: each may queue or run while the
others do, within the Controller's admission limits and the scheduler's capacity.
Nothing guarantees they are allocated at the same time.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from .client import call_controller, decode_result
from .errors import ExecutionCancelledError, ExecutionFailedError, ExecutionUnknownError
from .proto import execution_pb2

__all__ = ["ExecutionHandle", "ExecutionStatus", "get_execution"]

TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})


@dataclass(frozen=True)
class ExecutionStatus:
    """
    An execution's lifecycle state, as the Controller reported it.

    Attributes:
        execution_id (`str`): The stable Nest execution ID.
        state (`str`): `PREPARING`, `QUEUED`, `RUNNING`, `SUCCEEDED`, `FAILED`,
            `CANCELLED` or `UNKNOWN`.
        acknowledgement (`str`): `accepted` (durably registered and reserved, no
            Slurm job confirmed yet), `confirmed` (Slurm returned its job ID) or
            `unknown` (whether Slurm accepted a job is not known; it is never
            resubmitted automatically).
        cancel_requested (`bool`): Whether a cancellation was requested.
        attempt (`int`): The latest attempt's number.
        slurm_job_id (`int | None`): Its Slurm job, once confirmed.
        slurm_state (`str`): The last Slurm state recorded.
        error_kind, error_message (`str`): Why it failed, when it did.
        evidence (`str`): `scheduler` (Slurm was queried for this answer),
            `registry` (the last recorded state) or `stale` (no authorized
            channel can reach the scheduler now).
        detail (`str`): A human-readable explanation.
        result_available (`bool`): Whether [`execution.ExecutionHandle.result`]
            can fetch a result now.
    """

    execution_id: str
    state: str
    acknowledgement: str
    cancel_requested: bool = False
    attempt: int = 0
    slurm_job_id: int | None = None
    slurm_state: str = ""
    error_kind: str = ""
    error_message: str = ""
    evidence: str = "registry"
    detail: str = ""
    result_available: bool = False

    @property
    def terminal(self) -> bool:
        """Whether the state is final: `SUCCEEDED`, `FAILED` or `CANCELLED`."""
        return self.state in TERMINAL_STATES

    @classmethod
    def from_message(cls, message: execution_pb2.ExecutionStatus) -> ExecutionStatus:
        return cls(
            execution_id=message.execution_id,
            state=message.state,
            acknowledgement=message.acknowledgement,
            cancel_requested=message.cancel_requested,
            attempt=message.attempt,
            slurm_job_id=message.slurm_job_id or None,
            slurm_state=message.slurm_state,
            error_kind=message.error_kind,
            error_message=message.error_message,
            evidence=message.evidence,
            detail=message.detail,
            result_available=message.result_available,
        )


class ExecutionHandle:
    """
    A durable handle to one execution submitted with `.submit()`.

    Every method asks the Controller, which authorizes it against the
    execution's own Project; the handle holds no credentials or state beyond the
    execution ID and the last status it saw.

    Attributes:
        execution_id (`str`): The stable Nest execution ID.
        last_status ([`execution.ExecutionStatus`] | None): The latest status seen.
    """

    def __init__(self, execution_id: str, status: ExecutionStatus | None = None):
        self.execution_id = execution_id
        self.last_status = status

    def __repr__(self) -> str:
        state = self.last_status.state if self.last_status else "?"
        return f"ExecutionHandle({self.execution_id!r}, state={state})"

    def status(self) -> ExecutionStatus:
        """Returns the execution's current state, after the Controller queries Slurm."""
        message = call_controller(
            "GetExecution", execution_pb2.GetExecutionRequest(execution_id=self.execution_id)
        )
        self.last_status = ExecutionStatus.from_message(message)
        return self.last_status

    def cancel(self) -> ExecutionStatus:
        """
        Requests cancellation and returns the state afterwards. Safe to repeat.

        Before any Slurm job was submitted the execution is `CANCELLED` at once.
        Afterwards the Controller cancels its exact Slurm job, and the state
        becomes `CANCELLED` only once Slurm reports it; until then it keeps its
        reservation and shows `cancel_requested`. A finished execution is left as
        it is.
        """
        message = call_controller(
            "CancelExecution", execution_pb2.CancelExecutionRequest(execution_id=self.execution_id)
        )
        self.last_status = ExecutionStatus.from_message(message)
        return self.last_status

    def wait(self, timeout: float | None = None, poll_interval: float = 5.0) -> ExecutionStatus:
        """
        Polls until the execution is `SUCCEEDED`, `FAILED` or `CANCELLED`.

        Raises:
            [`errors.ExecutionUnknownError`]: If its outcome is `UNKNOWN`: Nest will
                not guess, and an operator must reconcile it.
            `TimeoutError`: If `timeout` seconds pass first. The execution goes on.
        """
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            current = self.status()
            if current.terminal:
                return current
            if current.state == "UNKNOWN":
                raise ExecutionUnknownError(
                    f"Execution {self.execution_id} has an unknown outcome: {current.detail} "
                    "Do not submit it again before an operator reconciles it.",
                    execution_id=self.execution_id,
                    error_kind=current.error_kind or None,
                )
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Execution {self.execution_id} is still {current.state} after {timeout:g} "
                    "seconds; it was not cancelled"
                )
            remaining = None if deadline is None else max(deadline - time.monotonic(), 0.0)
            time.sleep(poll_interval if remaining is None else min(poll_interval, remaining))

    def result(self, timeout: float | None = None, poll_interval: float = 5.0) -> Any:
        """
        Waits for the execution to finish and returns its result, decoded exactly as
        `.remote()` decodes it.

        Raises:
            [`errors.RemoteExecutionError`]: If the function raised.
            [`errors.ExecutionCancelledError`]: If it was cancelled.
            [`errors.ExecutionFailedError`]: If it failed otherwise, such as a Slurm
                job failure or timeout.
            [`errors.ExecutionUnknownError`]: If its outcome is unknown.
            `TimeoutError`: If `timeout` seconds pass first.
        """
        final = self.wait(timeout, poll_interval)
        if final.state == "CANCELLED":
            raise ExecutionCancelledError(
                f"Execution {self.execution_id} was cancelled: {final.detail}",
                job_id=final.slurm_job_id,
            )
        if not final.result_available:
            raise ExecutionFailedError(
                f"Execution {self.execution_id} failed ({final.error_kind or 'unknown'}): "
                f"{final.error_message or final.detail}",
                execution_id=self.execution_id,
                error_kind=final.error_kind or None,
                slurm_job_id=final.slurm_job_id,
            )
        response = call_controller(
            "GetExecutionResult",
            execution_pb2.GetExecutionRequest(execution_id=self.execution_id),
        )
        return decode_result(response.result)


def get_execution(execution_id: str) -> ExecutionHandle:
    """
    Recreates the handle of an earlier `.submit()`, for example in another process
    after the submitting one exited.
    """
    if not isinstance(execution_id, str) or len(execution_id) != 32:
        raise ValueError("An execution ID is 32 lowercase hexadecimal characters")
    return ExecutionHandle(execution_id)
