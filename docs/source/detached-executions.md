# Submit detached executions and cancel them

`.remote()` sends a call and blocks until its result arrives. `.submit()` sends the
same call as a **detached execution**: it returns as soon as the Controller has
durably accepted it, and the call keeps going on the Controller and in Slurm even
if your process exits. You get back an execution handle whose ID stays valid.

```python
import nest


@nest.remote(gpu=1)
def compute(x):
    return x * 2


jobs = [compute.submit(i) for i in range(3)]
print([job.id for job in jobs])  # stable Nest execution IDs
print([job.result() for job in jobs])  # waits for each: [0, 2, 4]
```

Detached executions need a Controller that runs the Execution Registry
(`NEST_EXECUTION_REGISTRY=required`, the default with session sign-in). Any
other Controller refuses `.submit()` with `FAILED_PRECONDITION`
(`detached_unavailable`); `.remote()` still works there.

> [!NOTE]
> The Early Access commit `5aeb74a`, which the hosted pilot installed before
> `v0.1.0a5`, predates this page and has no `.submit()`. The release `v0.1.0b1`
> includes detached executions (see [Install Nest](installation#install-with-uv));
> whether they were validated on the live Release deployment is stated in the
> [release notes](https://github.com/cerulean-works/nest/releases).

## Which Slurm account is charged

A detached execution charges the same Slurm account as the same call sent with
`.remote()`. That is the account the call names with
`slurm={"sbatch": {"account": ...}}` (see [Slurm options](slurm-options); a
service identity cannot name one), or else the Project's default account on the
Platform, or else the Platform's Mode A operator default. If none applies, the call
is refused (see
[How the account is chosen](slurm-accounts#how-the-account-is-chosen)). It is
chosen when the Controller accepts the call and recorded on the attempt, so the
environment build and the worker job charge it even if the Project's links change
before they are submitted. The Controller's `NEST_SLURM_ACCOUNT` is not charged
unless it is registered and linked like any other account.

## What `.submit()` guarantees

- **Durable acceptance.** When `.submit()` returns, the Controller has already
  authenticated you, checked `run.submit` in the Project, chosen the Platform,
  Slurm account and execution authority, applied the admission limits, and
  committed the execution with its reserved resources. The environment build,
  upload and `sbatch` happen afterwards, on the Controller.
- **At most once.** Every `.submit()` call sends an idempotency key: a new random
  one, or yours with `.submit_with_key(key, ...)`. If the Controller could not be
  reached or did not answer in time, the SDK resends the same request with the
  same key (up to three more times). The Controller answers a repeated key with
  the execution it already accepted, in whatever state it is in, even while it
  is too busy to accept new work, and never starts a second attempt.
- **Recoverable when every reply is lost.** If no reply arrives at all, `.submit()`
  raises [`errors.SubmissionNotAcknowledgedError`]: the Controller may have
  accepted the call. Call its `recover()`, which resends the identical request
  under the same key. The Controller answers the execution it accepted,
  continues one it recorded but never admitted, or accepts the call now if it
  never arrived. Never recover by calling `.submit()` again: that sends a new key
  and can run the call twice.
- **Independent.** Calls submitted one after another have no order between them.
  Several can be queued or running at once, within your admission limits
  (`NEST_LIMIT_ACTIVE_PER_USER` and the others) and the Controller's eight
  concurrent preparations; whether they actually run at the same time is decided
  by Slurm. A further call over a limit is refused with `RESOURCE_EXHAUSTED`
  before anything is recorded. There is no dependency graph between executions.
- **`.remote()` is unchanged.** It still blocks, with the same deadline and
  errors as before.

## Long-running work

Every worker job has a Slurm time limit. Without `time=` it is the Platform
default (`NEST_SLURM_TIME`, `00:05:00` unless the operator changed it), and Slurm
stops a longer call with state `TIMEOUT`. Ask for the time the call needs on the
decorator, and submit it detached:

```python
from datetime import timedelta

import nest


@nest.remote(gpu=1, time="0:45:00")  # or time=timedelta(minutes=45)
def evaluate(checkpoint): ...


job = evaluate.submit_with_key("eval-2026-12-06-step-12000", "step-12000")
print(job.id)  # your process may exit now
result = job.result()  # later, from this or another process (Execution.find)
```

- **Format.** A Slurm time string (`"45"` is 45 minutes, `"2:00:00"`,
  `"1-00:00:00"`) or a `datetime.timedelta` (rounded up to whole seconds). `0`
  and `UNLIMITED` are refused: every call runs bounded. An invalid value raises
  `ValueError` when the decorator is created, and the Controller refuses it from
  any client with `INVALID_ARGUMENT` (`invalid_time`) before anything is recorded.
- **Ceiling.** Under `NEST_ADMISSION_POLICY=bounded` the Controller refuses a time
  above `NEST_LIMIT_WALLTIME` (one day by default; ask your operator for your
  deployment's value) with `FAILED_PRECONDITION` (`limit_walltime`), before the
  call is registered or anything is sent to Slurm. The admitted time is reserved
  with the call and recorded on its attempt. Slurm's partition and QoS limits
  still apply on top.
- **Why `.submit()`.** A blocking `.remote()` waits at most the Controller's
  `NEST_RESULT_TIMEOUT` (600 seconds by default) and the client's
  `NEST_RPC_TIMEOUT`, and the public gateway drops a call that stays silent much
  longer. A `.remote()` of a 35-minute job therefore raises a timeout while the
  job keeps running to its own limit; nothing cancels it, and its result is not
  returned to that call. `.submit()` holds no connection while the job runs:
  `job.result()` polls in short requests for as long as you let it.
- **Retries.** The time is part of the request: submitting the same key with a
  different `time` is refused as `idempotency_conflict`. A call without `time`
  keeps the request digest it had before this option existed.
- **Older Controllers.** A Controller older than this option (`ExecuteRequest`
  field 7) would ignore `time` without an error and run the job with its default
  limit. So before sending `time`, the SDK asks the Controller's
  `GetCapabilities` whether it honors `walltime` (once per connection; a call
  without `time` makes no extra request). If not, or if the Controller predates
  that RPC, it raises `nest.errors.UnsupportedFeatureError` before anything is
  submitted, naming the minimum Controller (Nest v0.1.0a5 or later). It never
  sends the call without `time`.

## The execution handle

| Method | Does |
| --- | --- |
| `job.id` | The stable Nest execution ID (32 hexadecimal characters). |
| `job.status()` | Asks the Controller for the current state, and once it is final the job's exit code and the function's outcome. |
| `job.logs(tail=65536, offset=None, stream="output", rank=None)` | Reads what the function printed (or, for a Platform administrator, with `stream="worker"`, the worker job's log): its last `tail` bytes, or `tail` bytes from `offset` (see [Exit codes and logs](#exit-codes-and-logs)). |
| `job.wait(timeout=None)` | Polls until the execution is final, or `UNKNOWN`, with jittered pauses. A `rate_limited` refusal is retried up to 8 times in a row with exponential, jittered backoff, never sooner than the Controller's `retry-after` (plus random jitter; above 300 s the refusal is raised instead). `job.result()` retries its result read the same way. A timeout raises `TimeoutError` and cancels nothing. |
| `job.result(timeout=None)` | Waits, then returns the function's value, or raises (below). |
| `job.cancel()` | Asks the Controller to cancel it. Safe to repeat. |
| `nest.Execution.attach(id)` | A handle for an existing ID, such as one printed by another process. |
| `nest.Execution.find(key)` | The execution you submitted and the Controller admitted under an idempotency key in the Project, or `None`. The primary recovery after a crash. |
| `fn.submit_with_key(key, ...)` | `.submit()` under a key you choose and keep, 1 to 200 printable ASCII characters. Submitting again under it, even from a new process, returns the same execution. |

### Surviving a crash

To make sure a call runs once even if your own process dies mid-submission, give
it a stable key derived from your work, such as `"train-2026-12-01-seed-3"`:

```python
job = train.submit_with_key("train-2026-12-01-seed-3", seed=3)
```

After a crash, in a new process, on the same Controller, signed in as the same
Nest User and in the same Project (a key is scoped to all three):

1. Look it up first. `nest.Execution.find(key)` returns the execution the
   Controller admitted under the key, whatever your code looks like now.
2. Only if that returns `None`, submit again under the same key. This works only
   if the call serializes to the same bytes as before (the same code and
   arguments; some objects, such as sets of strings, can pickle differently in a
   new interpreter). If it does not, the Controller refuses with
   `idempotency_conflict`. That refusal does **not** by itself mean the original
   was lost: look it up again.
3. If the same-key resend was refused with `idempotency_conflict` and `find(key)`
   still returns `None` once the process that first submitted it has exited and
   no resend of it can still be in flight, nothing was admitted under the key,
   and submitting under a new key is safe. Before that point, never resubmit
   under a new key.

```python
job = nest.Execution.find("train-2026-12-01-seed-3") or train.submit_with_key(
    "train-2026-12-01-seed-3", seed=3
)
```

Within one process, `SubmissionNotAcknowledgedError.recover()` resends the
original bytes, so it is not affected. Once any send may have been accepted,
`.submit()` keeps the key and raises `SubmissionNotAcknowledgedError` even if a
later resend is refused, for example by a rate limit or an expired sign-in: a
refusal of a resend does not disprove the first acceptance. `recover()` only
sends as the Nest User the submission was first sent as: if you are signed in as
someone else, it refuses, sends nothing and keeps the key, so sign in as the
original User and call it again. The key is also logged (`key=...`) with every
submission and resend, and a Ctrl-C after a send that may have been accepted
carries it in the interrupt's note.

A key belongs to you and the Project. Reusing it for a different call is refused
with `idempotency_conflict` and submits nothing.

Reading needs `run.read` in the execution's Project; cancelling needs
`run.cancel`, which only the submitter has. Someone outside the Project gets
`NOT_FOUND`, as if the execution did not exist.

### States

| State | Meaning |
| --- | --- |
| `PREPARING` | Accepted; the environment build, upload or `sbatch` is in progress. |
| `QUEUED` | Slurm accepted the job; it is waiting for resources. |
| `RUNNING` | Slurm is running the job. |
| `SUCCEEDED` | The function returned. `result()` returns its value. |
| `FAILED` | The function raised (`error_kind` `remote_application_error`: `result()` raises [`errors.RemoteExecutionError`] with its traceback), or something outside it failed (`result()` raises [`errors.ExecutionFailedError`]). |
| `CANCELLED` | Cancelled. `result()` raises [`errors.ExecutionCancelledError`]. |
| `UNKNOWN` | `sbatch` may have run, but no Slurm job ID arrived (for example SSH timed out during `sbatch`). Nest never resubmits it. The Controller records its job from Slurm accounting when exactly one job carries the attempt's Nest identifier; otherwise, including when no job is found, an operator reconciles it (see [Reconcile an unknown attempt](execution-registry#reconcile-an-unknown-attempt)). `result()` raises [`errors.ExecutionOutcomeUnknownError`]. |

`status().acknowledgement` tells how far the submission got: `ACCEPTED` (Nest
recorded it, no Slurm job yet), `CONFIRMED` (Slurm accepted it, and
`slurm_job_id` is set) or `UNKNOWN`.

`status().evidence` tells where the state comes from: `current` (the Controller
just asked Slurm through its own channel), `recorded` (from its records),
`unavailable` (Slurm could not be asked right now, or no longer reports the job;
the recorded state is shown, never a guess), or `user_session_required` /
`other_platform` (this Controller may not ask on your behalf).

### Packages without a network

This is for Platforms with a wheel store, which none can have yet (see
[Compute nodes without a network](configuration#compute-nodes-without-a-network)).

- **While packages are downloaded**, `status().package_download` says how far that is.
  `nest execution status` and the progress line of a blocking call show it as
  `Downloading packages (312 MB of 1.2 GB)`.
- **An environment that works may not be possible to build again**, for example because
  the store came later, and a package in `uv.lock` has no wheel that Nest can use.
  `status().rebuild_notice` then has the number of such packages and their names, and
  the SDK warns once per environment and process with a
  `nest.package_status.EnvironmentRebuildWarning`, also after a blocking call. The run
  itself isn't affected.

Only the run's submitter and the Project's Owners and Admins get the names. Others who
may see the run get the number. `nest execution status <id>` prints every name; the
warning has at most 20.

The Controller finds this out in the background, after a run with a ready environment
was submitted. The first run of an environment therefore often shows nothing, and a
later one does. A very short run, or one submitted while much waits for its check or
just before the Controller stops, can also stay without the notice.

## Exit codes and logs

Once an execution is final, `status()` also reports:

| Field | Meaning |
| --- | --- |
| `exit_code`, `exit_signal` | Slurm's `ExitCode` of the worker job (`<status>:<signal>` in `sacct`), from the Controller's stored Slurm accounting record, which appears within about one `NEST_ACCOUNTING_INTERVAL` (60 s by default) plus Slurm's accounting lag after the job ends (see [Executions in the browser](console-executions#for-operators-slurm-accounting)). `None` while the execution is live, until that record is stored, or when accounting reports no final state; never a guess. |
| `outcome` | `returned` or `raised`, from the worker's outcome record. `None` when unknown: not final, a failure outside the function, or a legacy worker. |

A function that raised still exits `0`: the worker records the exception and the
job completes, so the state is `FAILED` with `outcome` `raised`. A job Slurm killed
reports its signal, for example `exit_signal` `9` after a cancellation, and a
non-zero `exit_code` means the job itself failed. The state (`SUCCEEDED` or not)
is what decides pass or fail; the exit code says how the job ended.

`job.logs()` returns an [`execution.ExecutionLog`]: a bounded part of what your
function wrote to standard output and standard error, in the order it wrote them.
Nest's own lines (container and staging steps, bundle and GPU checks) aren't in
it; they stay in the worker job's log. Nest neither redacts the bytes nor adds
anything to them.

```python
log = job.logs()  # the last 64 KiB
print(log.text)
part = job.logs(offset=0)  # up to 64 KiB from the start
while not part.complete:  # follow a running execution
    print(part.text, end="")
    time.sleep(5)
    part = job.logs(offset=part.next_offset)
print(part.text, end="")
```

- `tail` is at most 1 MiB per call (64 KiB by default). Without `offset` you get
  the end of the log; with it, at most `tail` bytes from there. `next_offset` is
  where the next read continues, and `complete` is true once the log is read to
  its end and the execution is final or `UNKNOWN`. `UNKNOWN` stops a follower as
  it stops `job.wait()`, because Nest can no longer tell whether more output will
  come; check `part.state` to tell it from a final state.
- `exists` is `False` while there is no log yet (no Slurm job, or no output file),
  or when the file is gone. Where the Controller runs the run archive, a gone
  file is read from the archive instead: `source` says where `data` came from,
  `cluster`, `archive`, or `excerpt` (the masked head and tail Nest kept, which
  leaves out the middle of a long log). `nest execution logs` says so on stderr
  and in `--json`. Each rank of a distributed call has its own output:
  `logs()` reads rank 0's, `logs(rank=N)` another's (0 to 999999).
- Only the call itself is captured: from just before your function runs until it
  returns or raises. An exception it raises is written there with its
  traceback, shown as in [Handle remote errors](remote-errors#the-remote-traceback):
  your frames only, with paths relative to your project. Output of C extensions
  and of processes the function starts is captured too.
- `stream="worker"` reads the whole worker job log instead: Nest's own lines, and
  for runs from before this separation your function's output too. Only an
  active Platform administrator who may also read the run's output may read it
  (`PERMISSION_DENIED`, `platform_admin_required` otherwise); a CI service
  identity never may.
- A run whose worker predates separate output (worker protocol 5) has its
  output only in the worker job log, so `logs()` is refused with
  `FAILED_PRECONDITION` (`output_not_separated`).
- The Controller reads each file over its own SSH channel from a path it derives
  itself: the output from the attempt's directory
  (`<NEST_SLURM_WORKDIR>/jobs/<execution ID>/attempts/<attempt>/user.out`, or
  `ranks/<rank>/user.out` there), the worker log from `worker-<job ID>.out` in
  the same directory (the `sbatch --output` the Controller passed; for a run
  submitted before migration 0047, `<NEST_SLURM_WORKDIR>/worker-<job ID>.out`,
  the worker script's `#SBATCH --output`), from the IDs it recorded. Nothing you send names a path. The file
  is opened once and read from that descriptor, and only when it is a regular
  file reached without a symbolic link below the configured directory: a link
  in place of the file, its attempt or its rank directory is reported as no log
  and never followed.
- The separation is for readability, and keeps Nest's own lines to Platform
  administrators; it isn't isolation. In Mode A the job runs as the
  Controller's shared HPC identity, which can read and write both files.
- A Controller from before this change has only the worker job log. It ignores
  `stream` and `rank`: `logs()` then returns that log with `stream` `legacy`,
  and asking it for `stream="worker"` or a `rank` raises `RuntimeError` rather
  than return a log that isn't the one asked for.
- The log holds whatever the job printed, including anything your function
  prints. In Mode A the job runs as the Controller's shared HPC identity, inside
  the trusted boundary of [Security and limitations](security); do not print
  secrets.

Reading a log or a result needs the access to read the execution (`run.read` in its
Project and the served Platform still granted; anyone else gets `NOT_FOUND`), and,
as both are sensitive artifacts, `artifact.read_sensitive`: an Owner or Admin reads
every execution's, a member only their own, and a viewer none (`PERMISSION_DENIED`,
recorded as a refused `artifact.read_sensitive`). A CLI session needs `jobs:run`. Each
allowed read is recorded in the audit log as `run.read` with `read: output` (or
`read: worker_log`) and `source: cluster` before anything is read; a read whose record cannot be written is refused.
With a [run archive](console-executions#for-operators-run-archive), a finished
run's missing log is read from its archived copy or excerpt instead, recorded
again with `source: archive` or `source: excerpt` first, and the answer's
`source` says which. A batch job
submitted with `SubmitJob` has no worker log (`execution_no_log`), and such
refusals are not recorded as reads. Every read is recorded, so `--follow` adds one
audit row per poll: 720 an hour at the default 5-second interval.

### Use it in CI

`nest execution` lists executions, reads one by ID and asks the Controller to
cancel one by its ID from the configured Controller, so a CI job can decide pass
or fail, or request cancellation:

```bash
nest execution status "$EXECUTION_ID" --wait --timeout 3600 --json > status.json
status=$?
nest execution logs "$EXECUTION_ID" --tail 1048576 > job.log
exit $status
```

To cancel a run from an automated step, pass `--yes`; a terminal invocation asks
first, and `--json` alone is not consent. A declined answer, an empty line, EOF or
any other invalid terminal answer sends no request and exits `1` (without a
terminal and without `--yes` it exits `2`; Ctrl+C at the prompt sends no request
and exits `130`). A request accepted after `sbatch` is reported as
`CANCEL_REQUESTED` (with whether `scancel` was sent now, and if not, why the
Controller did or could not send it), not as proof that Slurm stopped the job:
check `nest execution status "$EXECUTION_ID"`. If the reply is lost, times out or
the command is interrupted after sending, it reports the outcome as unconfirmed,
does not retry automatically and does not claim the job stopped:

```bash
nest execution cancel "$EXECUTION_ID" --yes --json
```

| Command | Prints | Exit status |
| --- | --- | --- |
| `nest execution list [--limit N] [--page CURSOR] [--search TEXT] [--job-id N] [--name TEXT] [--state STATE] [--since TIME] [--until TIME] [--partition NAME] [--submitter ID\|me] [--json]` | The selected Project's newest executions on this Controller's Platform, or those matching the search options (see [Finding runs](#finding-runs)): ID, recorded state and Slurm job (default 20, at most 200). The same permission as `status`; a service principal sees only its own | `0` once listed; `1` when the Controller has no run search and a search option was given |
| `nest execution status ID [--json]` | State, Slurm job, exit code and signal, outcome, error, a failed environment build's last log lines (for who may read the output), and the latest attempt's interconnect preflight result (`interconnect: STATUS — reason (N nodes)`) when one was stored | `0` `SUCCEEDED`; `4` `FAILED`, `CANCELLED` or `UNKNOWN`; `5` not final yet |
| `nest execution status ID --wait [--timeout S]` | The same, once final (or `UNKNOWN`) | As above; `5` if the timeout passed first (nothing is cancelled) |
| `nest execution logs ID [--rank N] [--tail BYTES] [--offset N] [--json]` | What the function printed, as raw bytes, or one JSON object with `text`, `data_base64`, `stream` and the offsets | `0` once read |
| `nest execution logs ID --worker [...]` | The whole worker job log (Platform administrators only) | `0` once read |
| `nest execution logs ID --follow [--interval S] [--timeout S]` | New output as it arrives, until the execution is final (or `UNKNOWN`) | As `status --wait`; when the timeout passes first (checked after every read), as `status` at that read: `5` if not final yet |
| `nest execution cancel ID [--yes] [--json]` | Asks the Controller to cancel one execution by its Nest execution ID (never a Slurm job ID, pattern or several IDs). Asks on a terminal unless `--yes` is given; a non-interactive call without `--yes`, a no, EOF, an invalid answer or Ctrl+C sends no request. Prints the Controller's answer — `CANCEL_REQUESTED` (accepted; whether `scancel` was sent now, and why not when it was not), `CANCELLED` (before `sbatch`; no Slurm job exists) or `ALREADY_FINAL` (nothing to cancel) — and the returned status; `--json` prints `outcome`, `signalled` and `status`, with prompts and diagnostics on stderr | `0` accepted or already final; `1` refused, outcome unknown, or a declined, empty, EOF or invalid terminal answer (no request sent); `2` needs a terminal answer or `--yes`; `3` Controller unreachable or connection lost; `130` interrupted |

Every command also exits `1` when you are not signed in, or the execution is not
found or not yours to read, `2` for an invalid argument, and `3` when the
Controller is unreachable. A failure to read never exits `0`. `--json` from
`status` holds every `ExecutionStatus` field plus `succeeded`; `interconnect` is
the stored preflight report (`null` when the attempt has none), with each report
and node carrying the constant English `reason` and its closed `reason_code`, and
`recorded_at` is the Controller's collection time. Reports identify nodes by
number and `NCCL_*` variables by name only; they never include node hostnames,
image paths, interface names, NVLink topology lines or `NCCL_*` values. The
report is written inside the job's own container, so the job's own code can
change it after the preflight; treat it as a troubleshooting hint, not evidence.
`build_log_tail` is the build failure excerpt described above.

A CI service identity uses the same commands once its service principal is
granted `run.read` in the Project; until then, service tokens are refused on every
execution RPC.

## List executions

`ListExecutions` lists a Project's executions on the Controller's Platform, newest
first, for a dashboard or a script that watches several at once. It takes the
Project from `x-nest-project-id`, like a submission, and optionally `states` (such as
`PREPARING`, `QUEUED` and `RUNNING` for what is live), `limit` (50 unless set, at
most 200) and `created_after` and `created_before` (RFC 3339 times with an offset). Each row holds the
`ExecutionStatus` that `GetExecution` returns, as recorded (no exit code), whether a
User or a service principal owns it and which User, with their display name (only
when your session may list the Project's members, and only for a current member),
the kind and the requested GPUs and nodes. When more executions matched than `limit`,
`next_page_token` is set: pass it back as `page_token`, with the same filters, for the
next rows. Pages follow creation time and then execution ID, so executions created at
the same instant are neither skipped nor repeated. The listing asks Slurm nothing, so a job that started or ended since its last
status read shows its earlier state until the Controller's settle sweep reaches it;
`GetExecution` on a live row reads its current state.

### Finding runs

`nest execution list` takes options that narrow the listing to the runs you are
after, and [`execution.list_executions`] the same arguments. Each combines with the
others, with `--state` (repeatable) and with `--since` and `--until`.

| Option | Only the runs that ... |
| --- | --- |
| `--search TEXT` | match `TEXT`. All digits: a Slurm job ID, matched by any attempt of the run. Eight or more hexadecimal characters: the start of an Execution ID. Anything else (a name, or text that could be either): part of the function's name (`module.qualname`) or of the Slurm job name, ignoring case. Matches by job ID or Execution ID come first, then those by name alone; within each, newest first. |
| `--job-id N` | had Slurm job `N` on this Platform. |
| `--name TEXT` | have `TEXT` in the name of the latest attempt's function or Slurm job. |
| `--state STATE` | are in this state. |
| `--since TIME`, `--until TIME` | Nest accepted after, or before, `TIME`. `TIME` is ISO 8601: a date (`2026-03-01`, that day's local midnight) or a date-time, with an offset (`2026-03-01T09:30:00+02:00`) or in your local time. This is when Nest accepted the run, not when Slurm started it. |
| `--partition NAME` | run their latest attempt on partition `NAME`. |
| `--submitter ID\|me` | were submitted by this Nest User; `me` is the signed-in User. |

When `--search TEXT` or `--job-id N` finds a run by the job ID of an earlier
attempt, the row shows the latest attempt, so the text output adds
`(matched earlier attempt N)`; `--json` then includes `matched_attempt`.

When more runs matched than `--limit` prints, the note on the next page names
`--page`: repeat the command with that option added and every other option
unchanged, as the next page continues the same listing. With such options set
and nothing matching, the command prints `No executions match.`

A Controller without run search ignores `--search`, `--job-id`, `--name`,
`--partition` and `--submitter` and would answer with every run. So the SDK and
the CLI ask `GetCapabilities` first, and refuse to list with one of them until it
lists the `execution_search` feature. With any other Controller they fail with
`UnsupportedFeatureError` (`Nest Controller at ... does not support run search
filters ... Nothing was listed`), and the CLI exits 1 with that message. Ask the
Controller's operator to upgrade it, or list without those options; a listing
that uses none of them works with any Controller.

A `PREPARING` row also tells where the preparation is, from what the Controller has
durably recorded for the attempt; nothing is guessed:

| Stage | Meaning |
| --- | --- |
| `preparing` | Accepted; nothing has been sent to Slurm yet. |
| `downloading_packages` | The run waits for a check or download of its packages, which other runs may share. Only on a Platform with a wheel store (see below). |
| `environment_build` | The environment build job was submitted. |
| `staging` | The environment is ready; the call is being staged and the worker submitted. |
| `submitting` | A batch job's `sbatch` is in progress. |

Any member of the Project, a viewer included, may list it and sees every member's
executions, as each could be read with `GetExecution`. A service principal with
`run.read` sees only the executions it submitted. A listed execution's result and
log stay sensitive artifacts: only an Owner or Admin, or the member who submitted
it, reads them (see [Exit codes and logs](#exit-codes-and-logs) and
[Roles](projects#roles)). See
[`ListExecutions`](api/controller#rpc-messages) for the fields and errors.

## Cancelling

```python
outcome = job.cancel()
print(outcome.outcome)  # CANCELLED, CANCEL_REQUESTED or ALREADY_FINAL
job.wait()
```

On the command line, `nest execution cancel ID` asks the Controller to cancel one
execution by its Nest execution ID and asks for confirmation first; see
[Use it in CI](#use-it-in-ci).

- **Before `sbatch`** (`PREPARING`, nothing submitted yet): the execution is
  `CANCELLED` at once. No Slurm job exists, and its reserved resources are
  released.
- **After `sbatch`**: the outcome is `CANCEL_REQUESTED`. The Controller sends
  `scancel` for the exact Slurm job it recorded (`outcome.signalled`), and the
  execution stays `QUEUED` or `RUNNING`, with its resources still reserved, until
  Slurm reports a final state. If the job finished before the cancellation took
  effect, it keeps the state Slurm reported (for example `SUCCEEDED`).
  Once Slurm reports the job cancelled, the execution is `CANCELLED` with
  `slurm_state` `CANCELLED` and no `error_kind` or `error_message`, and the
  Controller logs `Execution cancelled execution_id=... job_id=...`.
- **While `sbatch` is in flight**: the request is recorded, and the job is
  signalled as soon as its ID arrives.
- **`UNKNOWN`**: the request is recorded, nothing is released, and no job can be
  signalled until an operator reconciles the execution.

A cancellation request is durable. If a `scancel` reply is lost, or the
Controller restarts, its recovery sweep signals the job again.

## How the Controller stays consistent

Each attempt carries a durable **`sbatch` fence** (see
[Admit submissions through the Execution Registry](execution-registry#failures)).
Immediately before every `sbatch`, the Controller passes the fence with a
row-locked update. The update succeeds only while the attempt is still being
submitted and nobody has asked to cancel it. A cancellation, or restart recovery,
locks the same row. As a result:

- A cancelled execution is never submitted afterwards.
- When the Controller stops before any `sbatch`, recovery settles the execution
  as `FAILED` (`interrupted_before_sbatch`) and releases its resources. It does
  not report `UNKNOWN`, because no job can exist.
- When the Controller stops at or after `sbatch` without a job ID, the
  execution becomes `UNKNOWN` and keeps its reservation. A job ID that `sbatch`
  returned but the database could not store is recorded at the next sweep.
- A reservation is released only when the attempt reaches a final state, and
  only on proof: the fence shows that no `sbatch` happened, or Slurm reports a
  final state. A timeout, a lost reply, a cancellation request or missing
  accounting never releases it.

The Controller asks Slurm only for attempts it is allowed to operate: attempts
on the Platform it serves, run under its own Mode A identity. Nothing ever runs,
queries or cancels a Mode B or `user_owned` execution with the Controller's
credentials. Such executions are refused at admission today.

## Operator notes

- `nest-db execution list` shows live attempts. A `submission_unknown`
  attempt whose job `sacct` shows unambiguously is recorded by the Controller;
  any `unknown` attempt can be resolved with
  `nest-db execution reconcile`, which stays the override (see
  [Reconcile an unknown attempt](execution-registry#reconcile-an-unknown-attempt)).
  If its cancellation had been requested and the operator confirms that Slurm
  has no job (`--not-submitted`), it becomes `cancelled`.
- Audit events: `execution.admit` (submission), `run.cancel` (authorization),
  and `execution.cancel` (the outcome: `cancelled`, `requested`,
  `already_requested`, `final` or `none`, plus whether `scancel` was sent).
  Every log read is `run.read` `succeeded` with `read: output` (and `rank` for a
  distributed call) or `read: worker_log`, its `offset`, `limit` and `source`
  (`cluster`, `archive` or `excerpt`), never the log's contents. A refused worker log read is a denied
  `artifact.read_sensitive` with `reason` `platform_admin_required`.
- `status()` of a final execution runs one `sacct` query per call for its exit
  code; `logs()` runs one `wc`/`tail` per call. Both are read-only and use the
  Controller's existing SSH channel and limits.
- The sweep runs every five minutes, at start, and on each Controller replica. It
  re-signals pending cancellations at most every two minutes per job, and only
  for the exact recorded job ID on the served Platform.

## Live cancellation check (operator only)

This is a bounded check, on a real cluster and the exact candidate commit, that
deadlines and cancellation after `sbatch` behave as described above (see also the
[hosted rollout](hosted-rollout)). **It submits at most three short jobs, so do
not run it without explicit operator authorization** for that scope. It
complements the synthetic CI tests (`tests/test_detached.py`); neither replaces
the other.

Record the following before you start:

- the deployment under test (Main or Release) and its database;
- the candidate commit;
- the Platform;
- the Project, a test Project only;
- the approved account;
- the job limit: CPU 1, GPU 1 if required, worker walltime at most 300 s.

Keep tokens, real user IDs and account names out of the record. Use the
execution IDs and Slurm job IDs only.

1. **Baseline.** Record the held reservation count for the database of the
   deployment under test, and the test account's jobs in `squeue`, with the service account as usual.
   Expected: no live test attempts.
2. **Cancel before `sbatch` (no job).** Submit a call with a project
   environment whose build is not cached, and cancel it within a few seconds,
   while `status()` is `PREPARING` and before `slurm_job_id` is set:

   ```python
   job = compute.submit(1)
   print(job.id)
   print(job.cancel())
   ```

   Expected: `CANCELLED` with `error_kind` `cancelled_before_sbatch`, or, if
   the build had already been submitted, `CANCEL_REQUESTED` followed by
   `CANCELLED` once the build finishes. Then check:

   - No worker job for this execution ID appears in `sacct`. Its directory has
     no `attempts/1/output.pkl`.
   - The reservation is no longer held.

   If the call reached `sbatch` first, record that and go to step 3. Do not
   submit again to "get" a pre-`sbatch` case.
3. **Cancel after `sbatch`.** Submit a call that sleeps 120 s, wait until
   `status().state` is `QUEUED` or `RUNNING` with a `slurm_job_id`, then cancel.

   Expected:
   - The outcome is `CANCEL_REQUESTED` with `signalled=True`.
   - `scancel` targeted only that job ID, as the Controller log line
     `Cancellation signalled ... job_id=` shows.
   - While Slurm still reports the job, `status()` stays `QUEUED` or `RUNNING`
     and the reservation stays held.
   - After Slurm reports it, `status()` is `CANCELLED` with no `error_kind`
     (`cancelled_before_sbatch` is only for step 2), `sacct` shows the job
     `CANCELLED`, and the Controller logs `Execution cancelled ... job_id=`.
     Only then is the reservation released.

   Calling `cancel()` again returns `ALREADY_FINAL` and sends no new `scancel`.
4. **Terminal accounting and release.** Check `sacct` for both executions'
   Slurm job IDs: the state, the elapsed time, and that AllocTRES stays within
   the approved bound. Check that `execution_reservations` joined with
   `execution_attempts` shows nothing held for them, and that the held totals
   are back to the baseline.
5. **No duplicates or orphans.** For each execution ID, check:
   - exactly one attempt exists;
   - at most one worker job ran under the account in the test window;
   - no live attempt is `unknown`.

   For every test job in `squeue`, check that it maps to one of the recorded
   executions.

Stop on any deviation, such as:

- an extra job;
- a reservation released while Slurm still reports the job;
- `CANCELLED` reported without Slurm saying so;
- an `UNKNOWN` attempt.

Record the evidence, and leave the attempts for reconciliation. Never cancel
jobs you did not submit for this check. Restart recovery (Controller restart
mid-submission) is covered by CI. Run it live only under a separately approved
maintenance window.
