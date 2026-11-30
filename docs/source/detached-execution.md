# Submit detached jobs and cancel them

`.remote()` sends a call and blocks until its result arrives. `.submit()` sends the
same call, returns as soon as the Controller has durably accepted it, and gives
you a handle to check on it, fetch its result or cancel it later, even from
another process after this one exits.

```python
import nest


@nest.remote(gpu=1)
def train(seed):
    ...
    return {"seed": seed, "loss": 0.1}


jobs = [train.submit(seed) for seed in range(3)]  # three independent Slurm jobs
print([job.execution_id for job in jobs])
results = [job.result() for job in jobs]  # waits for each in turn
```

The three calls have no implicit order: each may queue or run while the others
do, within your Project's admission limits and the cluster's capacity. Nest does
not promise they are allocated at the same time, and does not run a call only
after an earlier one finishes.

`.submit()` needs a Controller whose operator enabled detached submissions
(`NEST_DETACHED_SUBMISSIONS=enabled`). Otherwise it is refused with
`FAILED_PRECONDITION` (`detached_disabled`) and nothing is submitted; use
`.remote()` instead. `.remote()` is unchanged either way.

## Check, wait and fetch

```python
status = job.status()
print(status.state, status.acknowledgement, status.slurm_job_id, status.detail)

final = job.wait(timeout=3600)  # SUCCEEDED, FAILED or CANCELLED
value = job.result(timeout=3600)  # or raise, see below
```

Recreate a handle later from its ID, for example in a new Python session:

```python
job = nest.get_execution("3f736e60d38b4973a9b15bdc42bd8a74")
print(job.status().state)
```

The Controller authorizes every call against the execution's own Project:
reading needs `run.read` there, cancelling needs `run.cancel` (only the
submitter).

### States

| State | Meaning |
| --- | --- |
| `PREPARING` | Accepted and reserved; the environment and payload are being prepared for `sbatch`. |
| `QUEUED` | Slurm accepted the job; it has not started yet. |
| `RUNNING` | Slurm reports the job started. A job that completed but whose outcome record is not read yet also stays `RUNNING`. |
| `SUCCEEDED` | The function returned. `result()` returns its value. |
| `FAILED` | The function raised (`error_kind` `remote_application_error`: `result()` raises `RemoteExecutionError`, exactly as `.remote()` does), or the job failed, timed out or never reached Slurm (`result()` raises `ExecutionFailedError`). |
| `CANCELLED` | Cancelled before any Slurm job existed, or Slurm reported the job `CANCELLED`. `result()` raises `ExecutionCancelledError`. |
| `UNKNOWN` | Nest cannot tell whether Slurm accepted the job, for example when `sbatch` timed out. `wait()` and `result()` raise `ExecutionUnknownError`. |

`acknowledgement` tells how far the submission got: `accepted` (registered and
reserved, no Slurm job confirmed yet), `confirmed` (Slurm returned its job ID) or
`unknown`. `evidence` tells where the state comes from: `scheduler` when the
Controller queried Slurm for this answer, `registry` for the last recorded state
(for example when Slurm could not be queried just now), and `stale` when no
authorized channel can reach the scheduler (see [Mode B](#mode-b)).

Nest never reports success from missing evidence: a job Slurm no longer lists
keeps its last state, and `UNKNOWN` stays `UNKNOWN` until an operator reconciles
it. **Do not resubmit an `UNKNOWN` execution with a new call**: its job may still
run. Nest keeps its reservation and never resubmits it on its own.

## Cancel

```python
status = job.cancel()  # safe to repeat
```

- Before its `sbatch`, the execution becomes `CANCELLED` at once. No Slurm job is
  ever submitted for it.
- After its `sbatch`, the Controller cancels that exact Slurm job. The state stays
  `QUEUED` or `RUNNING` with `cancel_requested` until Slurm reports the job
  finished, then becomes `CANCELLED` (or `SUCCEEDED`, if the job finished first).
  The Controller resends the cancellation automatically while Slurm has not
  acted on it.
- An `UNKNOWN` execution records the request, but no job is guessed or signalled.
- A finished execution is left as it is.

A blocking `.remote()` call can be cancelled the same way, with the execution ID
from the `nest-execution-id` metadata. Before its `sbatch` it raises
`ExecutionCancelledError`.

## Retries and lost connections

`.submit()` sends a fresh idempotency key and retries a lost connection or reply
under that same key, so a call is accepted at most once. If your process exits
right after `.submit()` returns, the job still runs; keep its `execution_id` to
find it again.

## Mode B

Detached submission runs under the Controller's trusted Mode A identity. A
user-owned (Mode B) execution is never queried or cancelled with the
Controller's credentials: its state is reported with `evidence` `stale`, and
reconnecting the user's own SSH session is required to refresh or cancel it.
The Controller never falls back to Mode A.
