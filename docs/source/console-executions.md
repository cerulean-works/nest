# See your Executions in the browser

The Console's **Executions** page lists a Project's runs: every `.remote()` and
`.submit()` call, and every batch job, that the Controller admitted through its
Execution Registry. You can open a run to see its state, the evidence Nest
recorded for each attempt, its log, and whether it has a result. If you submitted
a run that is still live, you can cancel it there.

Open a Project in the Console and choose **Executions** in the sidebar
(`/console#/projects/<id>/executions`).

## Who sees what

You see exactly the runs whose output you may read. The server decides on every
route, using the Controller's own checks:

| | Owner | Admin | Member | Viewer |
| --- | --- | --- | --- | --- |
| List runs and open one, with its log and whether it has a result | every run | every run | own runs | no |
| Cancel a run (`run.cancel`) | own runs | own runs | own runs | no |

A member's list always shows only their own runs. **Only mine**, offered to
Owners and Admins, narrows their list to the runs they submitted. Opening
another member's run is refused as private, and so is any run for a viewer.
The Executions entry isn't shown to viewers. Admins can read other members'
runs, but they can't cancel them.

This boundary is narrower than the gRPC `ListExecutions` and `GetExecution`,
which show every role the Project's run metadata (the
[Project role matrix](projects#roles): "Read ... Runs"). In the Console, a run's
details (its error message, its attempts and whether it has a result) are
treated as part of its output (`artifact.read_sensitive`), as for
`GetExecutionLog` and `GetExecutionResult`.

The page lists only the runs whose latest attempt is on the Controller's own HPC
Platform. A run in another Project returns "not available", in the same way as a
run that doesn't exist.

## The list

Each row shows the execution ID (which you can copy), its state, the submitter,
when Nest accepted it and when it finished, its duration, its resources
(CPU, GPU count and type, nodes, partition), its Slurm job ID, and the error
kind when it failed. The function's name and the call's Slurm job name, when
recorded, appear under the ID.

- The list comes from Nest's records only; Slurm isn't asked about it. A run that
  started or ended since the last status read can still show its earlier state.
  To ask Slurm for the current state, open the run.
- **Duration** runs from the time Nest accepted the run to the end, so it
  includes time in the queue. Slurm's own start time isn't recorded.
- Filter by state, by the time Nest accepted the run, and by **Only mine**. The
  list shows 50 runs at a time, newest first; **Show more** loads the next 50.
- The function's name and the Python version are what the SDK sent with the
  call (`__module__`, `__qualname__` and the interpreter's major.minor). The
  Controller records them without opening the call's payload. Runs from SDKs or
  Controllers older than these records show **Not recorded**.

## A run

The run's page asks Slurm for the current state through the Controller's own
channel, exactly as `job.status()` does. It also says where the state came from:
"Just asked Slurm", "From Nest's records", or "Slurm couldn't be asked just now".
Nest never infers a missing state. A run Nest could not confirm with Slurm stays
**Unknown**. Nest never resubmits it, and an operator reconciles it (see
[Reconcile an unknown attempt](execution-registry#reconcile-an-unknown-attempt)).

- **Timeline**: what Nest recorded for each attempt, in order. That includes
  acceptance, the environment build, the `sbatch`, Slurm's job ID, any
  cancellation request and when `scancel` was sent, and the final state as
  Slurm reported it.
- **Environment build**: a call that ships environment files either finds its
  environment ready on the HPC system or runs a separate Slurm build job first.
  The timeline says which: **cache hit, no build**, **queued** or **running**
  (with the build's job ID and how long it has run), **built in N min**, or
  **failed** with the reason. A build whose outcome Nest lost (the attempt is
  **Unknown**) says it was last seen queued or running; Nest never guesses its
  outcome. Runs from before Nest recorded builds, and calls without environment
  files, show no build step.
- **Function** and **Python**: the called function's qualname and module, and
  the client's Python version, or **Not recorded** for an older run.
- **Environment and runtime**: the attempt's environment digest (or "None sent"
  when the call shipped no environment files), its source digest, and its
  runtime image. The runtime image is the `sha256:` digest of the worker image
  (SIF) that the Controller found on the login node before staging, or **Not
  recorded**. It also lists the worker protocol and the compute nodes. If the
  Controller can't read the image, the run still goes ahead without a recorded
  digest.
- **Result**: the page says whether the function returned a value or raised.
  It never opens the result: a result is a pickled Python object, and unpickling
  one can run code. Neither the Controller nor the browser unpickles it. Read it
  with the SDK:

  ```python
  import nest

  value = nest.Execution.attach("<execution ID>").result()
  ```

- **Log**: the end of the worker job's log, at most 256 KiB, starting at the
  first whole line. The page says when earlier output was left out.
  **Download log** gives up to the last 1 MiB as a text file, and
  `nest execution logs <ID>` reads all of it. The log is shown as text, never as
  markup. Every secret the Controller has registered for masking is replaced
  with `***`: its SSH key line by line, its TLS key, its database and OAuth
  secrets, and its SMTP password. This is the masking Nest's own log output
  already uses. The worker doesn't redact anything itself. Anything else your
  code printed, such as a token from your own environment, is shown as printed,
  so don't print secrets. While a run is live, a last line without its newline
  is held back until it is complete, so a secret being written is never shown
  in part.
- **Environment build log** (a tab beside **Log**, for platform administrators
  only): the end of the latest attempt's build job log,
  `<NEST_SLURM_WORKDIR>/env-<build job ID>.out`, read, windowed and masked
  exactly as the worker log. Members, Owners and Admins see the build's state
  and failure reason, never the log. The tab is offered to an active platform
  administrator who may also open the run; the server checks the role again
  on every read.
- While a run is live, the page reads its state and log again every 10 seconds.
  Use **Refresh** to read them sooner. Logs aren't streamed live.
- **Cancel run** works only on your own run. It has the effect of `job.cancel()`:
  before any `sbatch`, the run is cancelled at once. After that, Nest sends
  `scancel` for the recorded job, and the state changes when Slurm reports it.
  Nest never treats a cancellation request as proof that Slurm cancelled the run.

Every log read from the Console is recorded in the security audit log as
`run.read` with `read: logs` (or `read: build_log`) and `via: console` before
anything is read. A refused build log read is recorded as denied
(`platform_admin_required`). Every cancellation is recorded as `run.cancel`.

When no log can be shown, the page says why:

| Shown | Meaning |
| --- | --- |
| No Slurm job yet | The run is still preparing; there is no output file yet |
| This run ended before a Slurm job started | It was cancelled or failed before submission; it never has a log |
| The job hasn't written any output yet | Slurm has the job, but its output file doesn't exist yet |
| The Slurm job left no log file | The run ended and its output file doesn't exist: the job never wrote one (for example, cancelled while queued), or it was removed since (see below) |
| The HPC login node couldn't be reached | The Controller couldn't read it now; nothing is guessed. Try again |
| A batch job writes its output wherever its own script says | Batch jobs have no worker log |

## For operators: log retention

Nest keeps no copy of a log. The Console reads the worker job's Slurm output file
where the worker script wrote it, `<NEST_SLURM_WORKDIR>/worker-<job ID>.out`,
through the Controller's own SSH channel. It uses one bounded `wc`/`tail` per
read, with the transport's timeout. Its path comes from the recorded Slurm job
ID; nothing in the request names it.

Nest never deletes these files. `NEST_RETENTION_DAYS` is still reserved and has
no effect (see [Configuration](configuration)). A log therefore stays readable
until something else removes it: an operator's cleanup, or the HPC site's purge
policy for the work directory's file system. After that, the run's page shows
"The log file no longer exists" and keeps every other recorded detail of the run.
The registry records stay until the operator removes them. To keep logs for a
fixed time, run your own cleanup of `worker-*.out` files older than that time.
Environment build logs (`env-*.out`) follow the same rules.

The routes behind the page are `GET /api/projects/<id>/executions` (with
`state`, `created_after`, `created_before`, `mine`, `limit` and `page_token`),
`GET .../executions/<execution ID>`, `GET .../executions/<execution ID>/logs`
(with `download=1` for the file), `GET .../executions/<execution ID>/build-log`
(platform administrators; `download=1` too; `403 platform_admin_required`
otherwise) and `POST .../executions/<execution ID>/cancel`.
They are served by the auth listener inside the Controller process. The routes that reach the HPC system (one run, its logs and its cancellation)
take a token from the same per-User budget as the gRPC calls,
`NEST_GRPC_RATE_LIMIT_PER_USER`. When it is spent, they answer `429
rate_limited` with `Retry-After`, and nothing reaches the login node. A
page's 10-second polling uses about 12 calls a minute. On a
Controller without the Execution Registry, they answer `409
executions_unavailable`, and the page says that this Nest doesn't record
executions.
