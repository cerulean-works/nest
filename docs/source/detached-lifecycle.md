# Detached execution, lifecycle and cancellation (C03/C04)

This page is for operators of a registry-backed Controller
(`NEST_EXECUTION_REGISTRY=required`). For the SDK, see
[Submit detached jobs and cancel them](detached-execution).

## Enable detached submissions

Detached submissions are off by default. `GetExecution`, `GetExecutionResult` and
`CancelExecution` serve every registry execution either way, including those of
blocking `Execute` calls.

| Variable | Default | Effect |
| --- | --- | --- |
| `NEST_DETACHED_SUBMISSIONS` | `disabled` | `enabled` serves `SubmitExecution` (the SDK's `.submit()`). Needs `NEST_EXECUTION_REGISTRY=required`. |
| `NEST_DETACHED_WORKERS` | `4` | Detached executions this Controller prepares (builds, stages and submits) at once. |
| `NEST_DETACHED_QUEUE` | `16` | Admitted detached executions that may wait for a worker. Beyond workers plus queue, a submission is refused before anything is registered (`limit_detached_queue`, `RESOURCE_EXHAUSTED`). |

Every detached execution is admitted exactly like `Execute`: `run.submit`, the
Project's Platform policy, execution authority (D01), the Slurm account (D08),
the environment-build slot and the admission limits and reservations (F02a),
all before anything is staged or submitted. Rolling back is unsetting
`NEST_DETACHED_SUBMISSIONS`: already accepted executions keep being followed and
remain cancellable.

## What happens to a detached execution

1. **Accepted.** The execution, its `submitting` attempt and its reservation are
   committed. The RPC may answer now (`acknowledgement` `accepted`).
2. **Prepared.** A detached worker on this Controller builds the environment if
   needed, pins the worker protocol and stages the payload. The client may have
   disconnected; nothing depends on it.
3. **The sbatch fence.** Immediately before its first `sbatch` (the environment
   build's or the worker's), the Controller records `sbatch_started_at` under the
   attempt's row lock, and refuses if the attempt was settled meanwhile or its
   execution has a cancellation request (migration 0023).
4. **Confirmed.** The Slurm job ID is recorded (`confirmed`). If `sbatch` may have
   run but no ID arrived, the attempt is `unknown` and keeps its reservation.
5. **Followed.** The reconciler (below) and every `GetExecution` query Slurm for
   the exact job through the attempt's own login node, and apply what Slurm
   reports, exactly as for `Execute`: a `COMPLETED` job settles only from its
   outcome record, never as a success without one.

### Lifecycle states

| State | Attempt status | Reservation |
| --- | --- | --- |
| `PREPARING` | `submitting` | Held |
| `QUEUED` | `submitted` | Held |
| `RUNNING` | `running` (or `submitted`/`running` with `remote_outcome_pending`) | Held |
| `SUCCEEDED` | `succeeded` | Released |
| `FAILED` | `failed` | Released |
| `CANCELLED` | `cancelled` | Released |
| `UNKNOWN` | `unknown` | Held until reconciled |

## Cancellation

`CancelExecution` needs `run.cancel` (only the submitter) and is recorded in the
audit log (`run.cancel`, then `execution.cancel` with its `action`) before
anything is done. The request is stored once on the execution
(`cancel_requested_at`, `cancel_requested_by`) and never changes; an execution
with a request never receives another attempt.

| When | What the Controller does | `action` |
| --- | --- | --- |
| Before the fence | Settles the attempt `cancelled` (`cancelled_before_submission`) in the same transaction; the reservation is released. The worker's fence then refuses its `sbatch`. | `settled_no_job` |
| During `sbatch` | Records the request; as soon as the job ID is recorded, the worker sends `scancel` for that exact job. | `deferred_until_job_id` |
| After `sbatch` | Sends `scancel <exact recorded job ID>` through the attempt's own Mode A login node. The attempt stays live, with its reservation, until Slurm reports the job finished. | `sent`, `refused`, `failed` |
| `unknown` | Records the request only. No job is guessed or signalled. | `outcome_unknown` |
| Finished | Nothing. | `none` |

`scancel` is sent at most once per two minutes per attempt across every replica
and restart (`cancel_sent_at`, claimed atomically), and resent by the reconciler
while Slurm has not reported the job finished. A cancellation never marks an
attempt `cancelled` on its own after `sbatch`: only Slurm's `CANCELLED` does, and a
job that finished first keeps its real outcome.

## Reconciliation and restart recovery

The recovery sweeper runs every 300 seconds as before, and now also follows
detached and cancel-requested attempts every 30 seconds:

- **Restart recovery** (`recovery_threshold`): a fenced `submitting` attempt that
  never passed its fence has no Slurm job, so it is settled `failed`
  (`interrupted_before_submission`), or `cancelled` with a request, and its
  reservation released. One that passed the fence becomes `unknown`
  (`controller_interrupted`) and keeps its reservation. Attempts recorded before
  migration 0023 are not fenced and keep the earlier behavior: `unknown`.
- **Detached reconciliation**: for each live detached or cancel-requested attempt
  with a job ID, resend a due `scancel`, then query Slurm and apply its state. A
  failed query, a job Slurm no longer reports (`UNKNOWN`), and attempts without a
  job ID are left as they are.
- Every decision is read from the registry and every transition is made under
  the attempt's row lock, so several replicas and restarts can run it at once.
  Nothing is ever resubmitted.

An `unknown` attempt is resolved only with operator evidence, as before:

```bash
nest-db execution list --status unknown
nest-db execution reconcile ATTEMPT_ID --slurm-job-id JOB_ID   --operator NAME --reason "sacct shows the job"
nest-db execution reconcile ATTEMPT_ID --not-submitted         --operator NAME --reason "sacct and squeue show no job"
```

## Mode B and execution authority

Only `controller_owned` Mode A attempts are queried or cancelled by the
Controller, through their own recorded login node on the served Platform. A
user-owned or Mode B attempt reports `evidence` `stale` and
`mode_b_session_required`, and is never queried or cancelled with the
Controller's credentials; this Controller still refuses user-owned submissions
(`user_owned_transport_unavailable`). Full Mode B readiness is not implied.

## Migration and rollback

Migration `0023_detached_lifecycle` adds nullable columns and triggers only
(`executions.cancel_requested_at/by`, `execution_attempts.sbatch_fenced`,
`sbatch_started_at`, `cancel_sent_at`). It is additive: an older Controller
ignores them, and attempts it records are unfenced (`sbatch_fenced` false), so
they keep the conservative `unknown` recovery. Run `nest-db migrate` before
starting the new Controller, as for every migration.

## R8 live cancellation runbook (operator-only)

This runbook is **not run automatically and must not be run without explicit
operator authorization** for each job it submits. It submits at most two bounded
jobs (CPU 1, GPU 1, worker walltime at most 300 seconds) on a trusted Mode A
Release or Main deployment with `NEST_DETACHED_SUBMISSIONS=enabled`. Keep
credentials, tokens and real user or account identifiers out of the evidence:
record execution IDs, attempt numbers, Slurm job IDs, states and timestamps only.

**Preconditions.** Exact candidate SHA deployed; `nest-db migrate` at 0023; held
reservations for the test Project recorded (`execution_reservations` joined to
live attempts); no other test job of yours queued.

### R8.3 — Cancel before sbatch (no Slurm job)

1. Submit a call with a dependency project that is not cached yet, so the
   attempt stays `PREPARING` during its environment build, or with
   `NEST_DETACHED_WORKERS=1` while another detached submission occupies the
   worker:

   ```python
   job = fn.submit()
   assert job.last_status.state == "PREPARING"
   status = job.cancel()
   ```

2. Expect `CANCELLED`, `slurm_job_id` empty, `error_kind`
   `cancelled_before_submission` and audit `execution.cancel` with action
   `settled_no_job`. If the build already passed its fence, expect
   `deferred_until_job_id` instead: the build finishes, the worker is never
   submitted, and the attempt settles `cancelled`.
3. Verify that no worker job exists for the execution: `sacct -X -u SERVICE_USER
   -S START -o JobID,JobName,State,Submit` and `squeue -u SERVICE_USER` over the
   test window list no worker job submitted after the attempt's `created_at`, and
   the attempt's directory (`<work root>/<execution ID>/attempts/1`) holds no
   `output.pkl`. Confirm its reservation is no longer held.

### R8.4 — Cancel after sbatch (exact job)

1. Submit `sleep 120` with `NEST_RPC_TIMEOUT` unchanged and wait for `QUEUED` or
   `RUNNING` with a `slurm_job_id`.
2. `job.cancel()`. Expect `cancel_requested` true and audit action `sent`.
3. Until Slurm reports the job finished, expect the state to stay `QUEUED` or
   `RUNNING` and the reservation to stay held.
4. Expect `CANCELLED` with `slurm_state` `CANCELLED`, confirmed by
   `sacct -j JOB_ID -X -o JobID,State,Elapsed`, and the reservation released.
5. Repeat `job.cancel()`: expect no second `scancel` within two minutes and an
   unchanged state.

### Evidence and pass criteria

- Exactly one attempt per execution; no second `sbatch`; every job the service
  user submitted in the test window (`sacct -X -u SERVICE_USER -S START`) is an
  attempt's recorded `slurm_job_id` or its environment build, so no orphan job.
- Terminal accounting matches the registry (`CANCELLED`, elapsed below the
  walltime), and held reservations for the Project return to the precondition
  totals.
- If any step answers `UNKNOWN`, stop: do not retry or cancel manually; record
  the attempt and reconcile with operator evidence only.

Passing repository tests (synthetic Slurm and PostgreSQL) does not establish this
live acceptance.
