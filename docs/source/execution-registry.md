# Admit submissions through the Execution Registry

This page is for operators running a Controller with session sign-in.

With session authentication (`NEST_CONTROLLER_AUTH=session`), the Controller admits
every Slurm submission, from both `Execute` and `SubmitJob`, through the durable
Execution Registry (`NEST_EXECUTION_REGISTRY=required`, the default). The registry,
not the legacy `jobs` table, is the record of these runs. This page covers what the
Controller does before `sbatch`, how to provision a Platform for it, how failures
are handled, and the explicit legacy path.

## What happens before `sbatch`

For each submission the Controller, on the server side and in this order:

1. authenticates the Nest CLI session and checks `run.submit` in the Project named
   by `x-nest-project-id`, recording the decision in the security audit log, as
   before;
2. selects the HPC Platform with the central Project-to-Platform policy: the
   Platform named in `x-nest-platform`, which must be eligible, or else the
   Project's default, the server default or the only eligible Platform (see
   [Register HPC Platforms and login nodes](platforms)). An ineligible or disabled
   Platform is refused, never replaced, and a Platform this Controller does not
   serve is refused (`platform_not_served`) instead of running elsewhere;
   then resolves the execution authority (`controller_owned` or `user_owned`)
   from the deployment, Platform and Project policies and, for `user_owned`, the
   caller's verified HPC binding. An authority the policies do not permit is
   refused, never replaced, and `user_owned` never falls back to the Controller's
   credentials (see [Authorize execution authority and HPC account bindings](hpc-access));
3. chooses an approved login node of that Platform for its transport mode;
4. takes the HPC identity from its own configuration: in Mode A, the operator's
   UNIX user (`SSH_USER` of the Platform Profile). Nothing the client sends can
   name a UNIX user, an HPC binding or an entitlement;
5. resolves the Slurm account with the Platform-scoped account registry (see
   [Map Slurm accounts to Projects](slurm-accounts)): the requested account, which
   must be linked to the Project, or the Project default, or the Platform's Mode A
   operator default;
6. registers the execution and records its `submitting` attempt, committing both:
   the requested options, every resolved option with its origin (`request` or the
   default's layer: `project`, `platform`, `server` or `catalog`), the Platform,
   the login-node snapshot, the mode, the execution authority and the policy
   versions it was admitted under, the UNIX user, the account and its origin,
   and the digests of the serialized call and of the environment files.

Only then does it stage files and run `sbatch`, with the recorded account,
partition and time limit. If any step refuses, or the database cannot commit,
nothing reaches the cluster, and the Controller never falls back to the legacy
path or to another Platform or account. Grants, links and node approvals are read
again in the transaction that records the attempt, so a revocation either wins
outright or waits for it.

Each successful response, and each error after admission, carries the execution ID
in the `nest-execution-id` trailing metadata.

## Provision a Platform

The Controller infers no authority from its environment. Grant the environment
Platform and link an account explicitly, with an operator name and reason that the
audit log keeps:

```bash
nest-db platform grant default --project-id "$PROJECT" --operator ops --reason "onboard Project"
nest-db account register default proj --operator ops --reason "onboard Project"
nest-db account link default proj --project-id "$PROJECT" --modes A --default \
  --operator ops --reason "onboard Project"
```

and set the operator's UNIX user, which every attempt records as its HPC identity:

```bash
NEST_PLATFORM_DEFAULT_SSH_USER=nestop   # or NEST_SLURM_SSH_USER for the NEST_SLURM_* form
```

`NEST_SLURM_ACCOUNT` (the Platform Profile's account) is not charged for
registry-backed runs unless it is registered and linked like any other account,
for example as the Platform's Mode A operator default
(`nest-db account set-mode-a-default`).

## Idempotency and retries

Send `x-nest-idempotency-key` (1 to 200 printable ASCII characters) to make a
submission idempotent for its owner and Project:

| Earlier request with the same key | Result |
| --- | --- |
| Submitted (`SubmitJob`) | The same `job_id`, without a new `sbatch` |
| Submitted (`Execute`) | `ALREADY_EXISTS` |
| Still being submitted, or outcome `unknown` | `ABORTED`; nothing is submitted |
| Failed (including a function that raised), or reconciled as not submitted | A new attempt, in its own artifact directory |
| A different request | `FAILED_PRECONDITION` (`idempotency_conflict`) |
| Any state, for a detached `SubmitExecution` | The same execution in its current state; never a new attempt |

Concurrent requests with one key submit at most once: the registry allows a single
attempt in flight per execution.

## Failures

| What happened | Attempt | Client sees |
| --- | --- | --- |
| Refused by policy (Platform, login node, identity, account) | None | `NOT_FOUND`, `PERMISSION_DENIED` or `FAILED_PRECONDITION` with the reason |
| Database unavailable or commit failed before `sbatch` | None | `UNAVAILABLE`, `nest-error-kind: database_unavailable` |
| SSH or `sbatch` refused the job | `failed` | The classified error, with the [text of its kind](remote-errors#request-and-execution-ids-in-messages) |
| `sbatch` may have run, but no job ID arrived | `unknown` | `UNKNOWN`, `nest-error-kind: submission_unknown` |
| Slurm accepted the job | `submitted`, then `running`, `succeeded`, `failed` or `cancelled` as `Execute` or `GetJobStatus` observe it | The result or job ID |
| The job completed, but the function raised | `failed`, `slurm_state` `COMPLETED`, `remote_application_error` | The remote error record (`RemoteExecutionError`), unchanged |
| The job completed, but its outcome record could not be read, or is missing | stays `submitted` until a status query or the settle sweep reads it (see [Application failures](#application-failures)) | The result, unchanged |
| The Platform's worker script predates the outcome record | `failed`, `worker_protocol_unsupported`, before anything is staged | `FAILED_PRECONDITION`, `nest-error-kind: worker_protocol_unsupported` |
| The Platform's copy of the Controller's worker bundle does not match its checksums, or its upload did not verify | `failed`, before anything is staged or submitted | `FAILED_PRECONDITION`, `nest-error-kind: worker_bundle_unavailable`; the Controller log says what to do (see [Worker bundle](deploy#worker-bundle)) |
| Slurm accepted the job, but its job ID could not be stored (after brief retries) | `submitting`; the Controller records the kept job ID at its next recovery sweep, also after the attempt was marked `unknown` | `UNKNOWN`, `nest-error-kind: submission_unknown`, with the job ID in `nest-job-id`; never a success |
| A timeout or lost status query while waiting | stays `submitted` | The classified error; the job is not cancelled |

An `unknown` attempt is never resubmitted. A `submission_unknown` attempt whose
job Slurm accounting shows unambiguously is recorded automatically (see
[Reconcile an unknown attempt](#reconcile-an-unknown-attempt)).
At start, and every five minutes, the
Controller settles `submitting` attempts older than
`NEST_ENVIRONMENT_TIMEOUT + 4 × NEST_SSH_TIMEOUT + 5 minutes`: their Controller
stopped between recording them and receiving a job ID. What happens depends on the
attempt's durable `sbatch` fence (migration 0023):

| Fence | Proves | Recovery |
| --- | --- | --- |
| `armed` | No `sbatch` (environment build or worker) was issued | `failed` (`interrupted_before_sbatch`), or `cancelled` (`cancelled_before_sbatch`) if cancellation was requested; the reservation is released |
| `passed` | An `sbatch` may have run | `unknown` (`controller_interrupted`); the reservation is kept until it is reconciled |
| none (recorded before 0023) | Nothing | `unknown` (`controller_interrupted`), as before |

Every `sbatch` first passes the fence with a conditional, row-locked update that
succeeds only while the attempt is still `submitting` and nobody asked to cancel
it. Recovery and cancellation lock the same row, so a Controller that is still
working on an attempt that was settled meanwhile finds its fence closed and
submits nothing. See [Detached executions](detached-executions) for cancellation.

### Executions with no attempt

An execution is registered, and committed, before its first attempt, so a request
refused at that step (a usage limit, a revoked grant or binding, an account,
partition or GPU type not permitted, an unavailable Platform) leaves the
execution `pending` with no attempt, as does a Controller that stops between the
two commits. Such an execution never reached Slurm, holds no reservation and
counts against no limit, and it has no `finished_at`. A repeat with the same
idempotency key, detached or not, starts its first attempt; without a key it is
never used again.

At start, and every five minutes, the Controller's recovery sweep settles such an
execution once it has been unchanged for `NEST_ADMISSION_ABANDON_AFTER` (24 hours
by default; see [Configuration](configuration)): it becomes `failed` with
`error_kind` `admission_abandoned` and its `finished_at` set, and `GetExecution`
(by execution ID or idempotency key) shows it as `FAILED` and final. It has no
attempt and so no Platform, so `ListExecutions` and the Console's run list, which
list a Platform's executions by their latest attempt, do not show it, before or
after it is settled; nothing about a Platform is assumed for it.
Each is recorded in the security audit log as `execution.settled` (reason
`admission_abandoned`) by a trigger in the same transaction, so a settlement is
never committed without its record, and logged as a warning. The rule (migration 0042):

- Only a `pending` execution with no attempt that is older than the grace period
  is settled. An execution with an attempt, or updated within the grace period,
  is never touched, and no row is deleted.
- One conditional `UPDATE` re-checks `pending` and the absence of an attempt on
  every row it changes, and skips a row an admission holds locked while it
  records the first attempt. If the admission commits first, the row no longer
  matches; if the sweep commits first, the admission starts the first attempt of
  a `failed` execution, as a retry does, and the execution becomes `active`
  again: `finished_at` and `error_kind` are cleared, and a trigger records
  `execution.revived` in the security audit log in the same transaction. A
  repeated sweep changes nothing.
- A later repeat with the same idempotency key still starts its first attempt,
  as for any `failed` execution, and is audited as `execution.revived`.
- Only the status changes: no row is ever deleted.
- Each sweep settles at most 100, oldest first; the rest follow at the next sweep.
  Every replica sweeps; they never settle the same row twice.

The schema allows a `pending` execution to become `failed` only with this error
kind, and a `failed` execution without an attempt only with it.

To see what the next sweeps will settle, an operator can run this read-only query:

```sql
SELECT e.execution_id, e.project_id, e.kind, e.created_at
FROM executions e
WHERE e.status = 'pending'
  AND NOT EXISTS (SELECT 1 FROM execution_attempts a WHERE a.execution_id = e.execution_id)
  AND e.updated_at < now() - interval '1 day'
ORDER BY e.updated_at;
```

The refusal itself is in the Controller log and, for policy refusals, the
security audit log.

### Settling an outcome

Every final attempt stamps its execution's `finished_at` in the same
transaction: `succeeded`, `failed` (a function that raised, a submission that
failed before `sbatch`, a job Slurm failed or timed out) and `cancelled` alike
(0039). A retry clears it while the new attempt is in flight.

The Execute RPC, a status query and the settle sweep may each see the same
completion. The first to lock the attempt settles it; a later one that reports the
same final status changes nothing and is logged at debug level only. A later one
that reports a different outcome (`succeeded` after `cancelled`, say) is refused
and logged as an error: `Execution attempt update failed ... cannot move from
<status> to <status>`.

## Application failures

A function that raises is still a job Slurm completed: the worker writes the
remote error record as the result (`output.pkl`) and exits successfully. To tell
the two apart without unpickling that result, which would run code the caller
controls inside the Controller, the worker also writes a plain-JSON outcome
record, `outcome.json`, next to it:

```json
{"nest_outcome": 1, "status": "raised", "error_type": "builtins.RuntimeError"}
```

### Worker protocol and per-attempt artifacts

Before staging an `Execute`, the Controller reads the protocol that the worker
script declares (`# nest-worker-protocol: 2` in `scripts/worker.sbatch` of its
[worker bundle](deploy#worker-bundle), or of the Platform's legacy `project/`
checkout without one) and pins it on the attempt (`worker_protocol`,
migration `0021_attempt_worker_protocol`), before `sbatch`. The pinned value, not
whatever is deployed later, decides how the attempt settles.

A protocol 2 attempt has its own artifact directory,
`<work root>/<execution ID>/attempts/<attempt number>/`, holding its
`input.pkl`, `output.pkl` and `outcome.json`; the worker publishes both result
files atomically (written beside their name, then renamed), and the job only
completes when both exist. A retry under the same idempotency key is a new
attempt in a new directory, so it can never change, clear or truncate an earlier
attempt's result or outcome record, even while that attempt's `Execute` is still
downloading it. Each attempt's `output_ref` points at its own `output.pkl`.

From protocol 5 the worker also writes what the function prints to stdout and
stderr to `user.out` in the attempt's directory (each rank of a distributed call
to `ranks/<rank>/user.out`), and only Nest's own lines to the job's Slurm output
file (#287). `GetExecutionLog` and the Console read that file as the run's
**Output**; the job's log is for Platform administrators. An attempt pinned to an
earlier protocol has no `user.out`: its output is only in the job's log. A
Controller with a worker bundle runs protocol 5 itself; a legacy `project/`
checkout needs its `scripts/worker.sbatch` and Nest code updated together.

From protocol 7 the job's log never holds the message or traceback of an
exception the call raised, `sys.exit("...")` and every other `BaseException`
included: the worker logs only the exception's type, and the message and
traceback go to `user.out` and the error record (#430). Earlier workers logged
the whole exception, so the job's log of an attempt pinned below protocol 7 (or
to no protocol) is treated as holding the run's output: reading it also needs
permission to read the output (see
[Who sees what](console-executions#who-sees-what)). Code the function leaves
running after it returns, such as a thread or an `atexit` handler, can still
write to the job's log.

A worker script that declares no protocol predates the outcome record. By
default the Controller refuses it (`NEST_LEGACY_WORKERS=refuse`): the `Execute`
fails with `FAILED_PRECONDITION` (`worker_protocol_unsupported`) before anything
is staged, and the attempt is `failed` with that kind, so the call can be retried
once the Platform's legacy Nest checkout is updated. A Controller with a worker
bundle always runs its own protocol. During a rollout an operator can set
`NEST_LEGACY_WORKERS=allow`: such an attempt (`worker_protocol` 1) runs in the
shared execution directory, as before, and its completion without a record is an
**unverified** success. Anything that depends on a verified success must exclude
attempts whose `worker_protocol` is not 2 or more. Attempts recorded before
migration 0021 have no `worker_protocol` and settle the same way.

The shared directory gives such an attempt no isolation from a retry, so a
legacy attempt never reuses it: a same-key retry that would run on a legacy
worker after an earlier attempt of the execution reached Slurm in the shared
directory (a legacy or unpinned attempt) is refused before anything is staged,
with `FAILED_PRECONDITION` (`retry_needs_isolated_worker`). Retry with a new
idempotency key, or once the Platform's worker declares protocol 2: a protocol 2
retry runs in its own directory and leaves the earlier attempt's files alone.

### How a completed `Execute` settles

When Slurm reports `COMPLETED`, the Controller reads at most 1 KiB of the
attempt's own `outcome.json` over SSH and parses it strictly. The same rule
applies however the completion is seen, by `Execute`, `GetJobStatus` or the
settle sweep, so none of them overwrites another's record:

| Outcome record | Attempt | `error_kind` | Execution |
| --- | --- | --- | --- |
| `returned` | `succeeded` | — | `succeeded` (closed) |
| `raised` | `failed`, `slurm_state` `COMPLETED` | `remote_application_error` | `failed`, open for a retry |
| Malformed | `failed`, `slurm_state` `COMPLETED` | `remote_outcome_invalid` | `failed`, open for a retry |
| Not a readable regular file (a directory, a dangling link, no permission) | `failed`, `slurm_state` `COMPLETED` | `remote_outcome_unreadable` | `failed`, open for a retry |
| Missing, protocol 2 | stays `submitted` or `running`, marked `remote_outcome_pending`, keeping its reservation | then `remote_outcome_missing`, `failed` | `failed`, open for a retry |
| Missing, legacy worker (`worker_protocol` 1 or none) | `succeeded`, unverified | — | `succeeded` (closed) |
| Could not be read now (SSH failed) | left as it was; read again later | — | unchanged |

A missing record is never a success for a protocol 2 attempt: its worker always
writes one, so a missing record means the shared filesystem has not caught up,
or the file was removed. `Execute` and `GetJobStatus` only mark such an attempt
`remote_outcome_pending`. The settle sweep (or, with `NEST_OBSERVE_INTERVAL`
set, its batched observation pass) reads it again once the attempt has
been unchanged for a full settle threshold after that, and fails it
(`remote_outcome_missing`) only if the record is still missing then; a record
that appears in the meantime settles the attempt as usual. That wait is checked
in the same locked transaction that fails the attempt, against the attempt as it
is then, so a mark made by a concurrent status query or another replica's sweep
restarts the wait rather than being failed at once.

The attempt's `error_message` names only the exception type, or a fixed reason;
it never quotes the record. The exception message and traceback belong to the
caller and are delivered to the client unchanged in the result; the Controller
does not store them. A failed attempt releases its admission reservation like
any other failure. Slurm and transport failures keep their own kinds, such as
`slurm_job_failed`. Batch jobs (`SubmitJob`) have no outcome record: `COMPLETED`
is a success.

The legacy path (`NEST_EXECUTION_REGISTRY=legacy`) runs each `Execute` once in
its own execution directory and records the same outcome in `jobs`: `failed`
with `remote_application_error`. It has no settle sweep, so a record that cannot
be read makes the row `unknown` (`remote_outcome_unreadable`), and a protocol 2
worker that left none makes it `unknown` (`remote_outcome_missing`): never
`succeeded`, and distinct from a job still in flight. `NEST_LEGACY_WORKERS` does
not apply to it.

### Roll out

1. With a worker bundle (the Controller image), nothing on the cluster needs
   updating. A Controller without one: update each Platform's legacy Nest
   checkout (the worker script and worker) first, or set
   `NEST_LEGACY_WORKERS=allow` for the rollout.
2. Run `nest-db upgrade` (migration `0021_attempt_worker_protocol` is additive),
   then update the Controller.
3. Once every Platform's worker declares protocol 2, unset `NEST_LEGACY_WORKERS`.

## Reconcile an unknown attempt

### Automatic reconciliation from Slurm accounting

For an `unknown` attempt with error kind `submission_unknown` (the `sbatch` SSH
call timed out or dropped), the Controller looks for its job in Slurm accounting
and records it when the evidence is a single unambiguous match.
It runs after each recovery sweep (at start, then every five minutes), queries at
most five attempts per sweep, and asks again about an attempt it left `unknown`
no sooner than ten minutes later. It is read-only on the cluster: one bounded
`sacct` search per attempt, with the SSH timeout and at most 4 MiB of output.
Nothing is submitted, changed or cancelled.

For each attempt it runs, as the Controller's own Slurm user,

```bash
TZ=UTC sacct -X -n -P --user=<attempt UNIX user> \
  --starttime=<sbatch_started_at - 5 min> --endtime=<now, at most sbatch_started_at + 6 h> \
  --format=JobIDRaw,Submit,Account,User,State,Comment,SubmitLine
```

and looks for the job only by identifiers Nest puts on the `sbatch` command line,
which a batch script cannot set (`SubmitLine` records the command line, not the
script's `#SBATCH` lines):

- `--comment=nest-attempt:<execution ID>:<attempt number>`, which the Controller
  puts on every attempt's `sbatch` (worker and `SubmitJob`) from this release on;
- for a worker execution submitted before that: the worker script
  `worker.sbatch` followed by the execution ID, and, for a worker of protocol 2
  or later, the attempt number in its place among the worker's arguments.

A match must also have the attempt's UNIX user and Slurm account, and a `Submit`
time inside the window. A job already recorded for another attempt is ignored.

| Evidence | Outcome |
| --- | --- |
| Exactly one job matches, and no other job's record mentions the execution ID | The job is recorded as the attempt's Slurm job (`submitted`); status queries and the settle sweep follow it from there |
| No match, several matches, a job that mentions the execution ID but does not match, `sacct` failed or printed a line Nest cannot read | Left `unknown`, with its reservation; the Controller logs `Unknown submission left for an operator` with the reason and the candidate job IDs, and searches again later |

Finding no job never settles an attempt as not submitted: accounting can lag or
miss records, and an `sbatch` whose SSH call timed out can still be accepted
later, so absence is not proof. A job that reaches accounting late is found by
a later search. Only an operator records "not submitted", with the command
below. `controller_interrupted` and `environment_build_unknown` attempts are not
reconciled automatically.

Each change goes through the same `unknown`-only, row-locked transition as the
manual command, so a concurrent operator reconciliation or another replica
either wins or finds the attempt already settled; only the change that took
place is recorded. The evidence is stored as the attempt's `error_message`, where only a
Platform administrator who may read the run's output sees it, and
in an `execution.reconciled` audit event with `interface` `controller`, reason
`sacct_match`, and details `via: automatic`, how it matched, the window, the
`sacct` user, and the job's ID, submit time, state, account and user, plus the
Controller's request ID from a worker's arguments. Only these allowlisted
fields are kept: never the job's `SubmitLine` or `Comment`, since a batch job's
arguments are the caller's and may carry secrets. Set
`NEST_SUBMISSION_RECONCILE=false` to turn automatic reconciliation off. The
manual command below always stays available and takes precedence: it works on
any `unknown` attempt, whatever its error kind.

### Reconcile by hand

Check the cluster (for example with `sacct` for the attempt's account, and the
execution directory named in the error), then record what you found:

```bash
nest-db execution list
nest-db execution reconcile ATTEMPT_ID --slurm-job-id 123456 \
  --operator ops --reason "sacct shows job 123456 for this execution directory"
nest-db execution reconcile ATTEMPT_ID --not-submitted \
  --operator ops --reason "no job in sacct; execution directory has no output"
```

The first makes the attempt `submitted`, and status queries follow it (a
completed execution then settles from its outcome record, as above); the second
marks it `failed` (`reconciled_not_submitted`), so a retry with the same
idempotency key may start a new attempt. Only an `unknown` attempt can be
reconciled, and the operator and evidence are recorded as an
`execution.reconciled` event in the security audit log, with `via: manual`.
Since #314, look for the attempt's tag first:
`sacct -X -P --user=<user> -S <sbatch_started_at> --format=JobIDRaw,Comment,SubmitLine`
shows `--comment=nest-attempt:<execution ID>:<attempt number>` in `SubmitLine`.

## Job status and cancellation

`GetJobStatus` and `CancelJob` find a job by its Slurm job ID on the served
Platform only, and authorize against the newest record with that ID, a registry
attempt or a legacy `jobs` row, so a job ID that Slurm reused never authorizes
against an older record, and a job of another Project is `NOT_FOUND`. Any
member may read, and only the submitter cancels.

`GetExecution`, `GetExecutionResult` and `CancelExecution` address an
execution by its Nest execution ID instead, with the same rules; see
[Detached executions](detached-executions).

## Legacy path

`NEST_EXECUTION_REGISTRY=legacy` keeps the trusted Mode A behavior from before the
registry: submissions are recorded only in `jobs` and charge the Platform
Profile's account. It is an explicit choice, logged at start as a warning and
recorded in the `controller.started` audit event. It is refused for a Mode B
Platform under session authentication, and it is the only behavior without
session authentication (`NEST_CONTROLLER_AUTH=none`), where no Nest User could own
an execution. Historical `jobs` rows are never migrated or changed, and remain
readable through `GetJobStatus`.

`Execute` with `NEST_EXECUTOR=local` runs on the Controller itself and does not
use the registry.

## Limitations

- **Mode B.** Nest has no verified per-User HPC binding or per-User transport
  yet. A Mode B Platform is refused (`hpc_binding_unavailable`); even with a
  binding, the Controller refuses (`mode_b_transport_unavailable`) rather than use
  its own SSH credentials. Mode B end-to-end submission is not supported.
- **One served Platform.** A Controller submits only to its default Platform
  Profile's environment Platform; a Project whose request resolves elsewhere is
  refused.
- **Nodes, usage and runtime digest.** Allocated compute nodes, usage records and
  the runtime (container image) digest are not collected yet; `output_ref` is
  recorded for `Execute` (`<execution directory>/output.pkl`).
- `GetJobStatus` and `CancelJob` take a Slurm job ID, so they cannot address an
  `unknown` attempt, which has none; reconcile it first.
  `CancelExecution` addresses it by execution ID and records the request, but
  nothing can be signalled until it is reconciled.
