# See your Executions in the browser

The Console's **Executions** page lists a Project's runs: every `.remote()` and
`.submit()` call, and every batch job, that the Controller admitted through its
Execution Registry. You can open a run to see its state, the evidence Nest
recorded for each attempt, its log, and whether it has a result. If you submitted
a run that is still live, you can cancel it there.

Open a Project in the Console and choose **Executions** in the sidebar
(`/console#/projects/<id>/executions`).

## Who sees what

One rule applies to another member's run, the same in the Console, the CLI and
the API. The server decides on every route, using the Controller's own checks:

| | Owner | Admin | Member | Viewer | Refused with (a member) |
| --- | --- | --- | --- | --- | --- |
| List runs and open one: state, error kind, timeline, resources, Slurm accounting, function name, interconnect preflight result | every run | every run | every run | every run | never refused |
| Read a run's **Output** (stdout and stderr), result and error text (`artifact.read_sensitive`) | every run | every run | own runs | no | `403`, `role` |
| Read the **Worker log** and **Environment build log** (active Platform administrators only) | every run | every run | every run | every run | `403`, `platform_admin_required`; `role` for a run before worker protocol 7 |
| Cancel a run (`run.cancel`) | own runs | own runs | own runs | no | `403`, `role` or `not_own_run` |

Without a role in the Project, every row is refused with `404 not_found`,
Platform administrators included.

A refusal never says whether a run exists to someone outside its Project: they
get `404 not_found`, exactly as for a run that doesn't exist. A member who may
open the run but lacks a permission gets `403 forbidden` with a `reason` naming
what is missing: `role` when their Project role doesn't allow it (the Output,
cancelling), `platform_admin_required` when only an active Platform
administrator may (the Worker log and the Environment build log).

- Every role with `run.read` sees every run of the Project, as `nest execution
  status`, `ListExecutions` and `GetExecution` show it. **Only mine** narrows the
  list to the runs you submitted.
- A run's **Output** and result stay with its submitter and the Project's Owner
  and Admins. Anyone else sees the note "Output is visible to the submitter and
  Project admins" instead of the log, and `nest execution logs` and the output
  route refuse them (`403 forbidden`, `role`; recorded as a refused
  `artifact.read_sensitive`). Free-form text is treated as output too: a run's
  and its attempts' error message, and a failed environment build's failure
  reason and last log lines. Everyone else sees the state, the error kind, the
  exit code and the times, without that text.
- Admins can read other members' output, but they can't cancel their runs.
- The **Worker log** and **Environment build log** are for active Platform
  administrators with any role in the run's Project, Owner to Viewer, whether
  or not they may read the run's Output. A Platform administrator who is a
  Member sees both tabs on another member's run, and the Output still says it is
  visible to the submitter and Project admins. Everyone else is refused with
  `403 forbidden` (`platform_admin_required`).
- The Worker log never gives away the Output. From worker protocol 7, a
  function that raises, calls `sys.exit("...")` or raises any other
  `BaseException` leaves only the exception's type in the worker log (`User
  function failed ... error_type=...`); the message and traceback go to the
  Output and the result. A run of an earlier worker may hold its output or
  error text in the worker log (before protocol 5 all its output; protocols 5
  and 6, including `v0.1.0b1`, a raised exception's message and traceback), so
  its Worker log also needs permission to read the Output (`403 forbidden`,
  `role`). The page says why the tab is missing, and the Environment build log
  stays offered.
- Someone who isn't a member of the Project gets "not available" for its runs,
  exactly as for a run that doesn't exist (`404`). That includes a Platform
  administrator: being one carries no Project permission, so Platform
  administrators read the Worker log and Environment build log only in Projects
  where they hold a role. To read them in a Project you aren't in, join it with
  [support access](platform-admin#join-a-project-as-support) (#335): it is
  audited, time-limited, and the Project's Owner and Admins are notified. Any
  support role, `viewer` included, then opens both tabs.
- The run page never hides these tabs silently: when you may open the run but
  not these logs, it says what is missing (the Platform administrator role, or
  a session allowed to read sensitive logs).

The page lists only the runs whose latest attempt is on the Controller's own HPC
Platform. A run in another Project returns "not available", in the same way as a
run that doesn't exist. When the Project isn't granted that Platform at all, the
page says the Project isn't set up to run there (the listing answers an empty
page with `reason` `platform_not_granted`) instead of failing.

## The list

The table has these columns: **Execution** (the ID, which you can copy; the
function's name, or the call's Slurm job name, when recorded, comes first, with
the ID after it where there is room), **State** (the run's state; a failed run's error
kind is on its run page), **Accepted** (when Nest accepted the run), **Duration**,
**Submitter**, **Resources** (CPU, GPU count and type, nodes, partition) and
**Slurm job** (the Slurm job ID). There is no separate finished-time column.
On narrow screens the table drops columns as the width shrinks, until only
**Execution** and **State** are left; open a run to see the rest.

- **Submitter** is "You", a member's name, or "Former member". A run submitted
  through [CI access](ci-access) shows `CI · owner/name (workflow.yml)`. In an
  Owner's or Admin's browser session it links to that CI access request, and the
  run page also shows the GitHub run and commit it came from and who requested
  and approved the access (a name is shown only while that person is a member).
  The pinned ref is shown to everyone who sees the run. A service principal an
  operator created shows its name.
- The list comes from Nest's records only; Slurm isn't asked about it. A run that
  started or ended since the last status read can still show its earlier state.
  To ask Slurm for the current state, open the run.
- **Duration** runs from the time Nest accepted the run to the end, so it
  includes time in the queue. The list doesn't use Slurm's start time; the run page shows the **Queue wait**.
- The search box finds a run by its Slurm job ID, its Execution ID or the first 8
  characters of one, or by part of a function's or a job's name. It searches once
  you stop typing, or at once on Enter. A run found by the job ID of an earlier
  attempt than its latest one says which attempt matched.
- Filter by state (several at once), by the time Nest accepted the run, by
  **Only mine**, a toggle button that shows a check while it's on, by **Submitter**
  (one of the Project's members) and by **Partition** (the partition's exact name,
  as Slurm reports it). The filters are kept in the page's address, so a link can
  be shared and Back steps through earlier choices; **Clear all** removes them all.
- **Accepted** offers the last 24 hours, 7 days or 30 days, or **Custom** for a
  range of your own. With Custom, a **Start** and an **End** appear; either may
  be left empty, for no bound on that side. The times are in your browser's own
  time zone, which the page names beside them, and they are compared with the
  time Nest accepted the run, not with when Slurm started it. A bound is applied
  once it is whole. A start that isn't before the end is marked on both fields
  and nothing is asked for until one of them is changed; the listing stays the
  one for the bounds asked before.
  A shared link's bounds are asked for exactly as they are until you edit them; a time you type that the clocks show twice is the earlier one as a **Start** and the later one as an **End**, and one they skip is the next one they show.
  A filter that can't be used, typed or from a link (30 February, part of a time, an unknown state, a value given twice), is marked invalid and nothing is listed until it is corrected or cleared.
- The submitter menu lists the Project's members by name (the first 12 characters
  of their ID for a member without a display name); its first choice, **Any
  submitter**, clears the filter. The menu is offered only when the Console could
  read the Project's members. A **Submitter** in a shared link who isn't among the
  members any more is still shown as chosen, so it can be cleared.
- **Partition** is applied once you stop typing, or at once on Enter; Escape clears
  the field, as it does the search box.
- The list shows 50 runs at a time, newest first; **Show more** loads the next 50.
- The function's name and the Python version are what the SDK sent with the
  call (`__module__`, `__qualname__` and the interpreter's major.minor). The
  Controller records them without opening the call's payload. Runs from SDKs or
  Controllers older than these records show **Not recorded**.

**Find a run from any page.** **Cmd+K** on a Mac (Ctrl+K elsewhere) opens the
[command menu](console), where a Slurm job ID, an Execution ID or the
first 8 characters of one finds the run in every Project you're a member of, not
only the one you're looking at. Nest is asked once you stop typing, and only for
an ID: a function's name is searched in a Project's list. Each match shows its
function (or short ID if none was recorded), its Project and its state; Enter
opens the run in its own Project. At most 10 runs, the newest first, are listed.
A run of a Project you're not a member of isn't listed, exactly as a run that
doesn't exist. If no run matches, or the search times out or fails, the menu says
which; Enter on a failed search asks again.

## A run

The run's page asks Slurm for the current state through the Controller's own
channel, exactly as `job.status()` does. It also says where the state came from:
"Just asked Slurm", "From Nest's records", or "Slurm couldn't be asked just now".
Nest never infers a missing state. A run Nest could not confirm with Slurm stays
**Unknown**. Nest never resubmits it, and an operator reconciles it (see
[Reconcile an unknown attempt](execution-registry#reconcile-an-unknown-attempt)).

- **Timeline**: what Nest recorded for each attempt, in order. That includes
  acceptance, the environment build, the `sbatch`, the Slurm job ID Nest recorded, any
  cancellation request and when `scancel` was sent, and the final state as
  Slurm reported it.
- **Environment build**: a call that ships environment files either finds its
  environment ready on the HPC system or runs a separate Slurm build job first.
  The timeline says which: **ready (cache hit)**, **build submitted** or **running**
  (with the build's job ID and how long it has run), **built in N min**, or
  **failed** with the reason. A build whose outcome Nest lost (the attempt is
  **Unknown**) says it was last seen queued or running; Nest never guesses its
  outcome. Runs from before Nest recorded builds, and calls without environment
  files, show no build step. A failed build is not the run's Slurm job: the
  attempt shows no "Slurm job recorded" step and no accounting for it, since the
  worker never ran (runs recorded before this change still show the build job
  there).
- **Interconnect preflight**: for every GPU call (single-process, single-node
  and multi-node), a compact status badge (`PASS`, `WARN`, `UNSUPPORTED`,
  `INCONCLUSIVE`, or `SKIPPED`) with a reason localized in the page's language.
  Expanding it shows each checked node, labeled by its number: its status and reason,
  GPU model and visibility, driver and CUDA version, ECC and XID state, NVLink
  state, `nvidia_peermem`, RDMA devices and verbs, HCA ports, communication
  library versions (NCCL, UCX, MPI) and the `NCCL_*` variable names. A Platform
  with the policy `off` and a CPU-only call show `SKIPPED` with no nodes. A run
  with multiple attempts shows a section per attempt that has a stored report.
  The report is sanitized metadata: every role that can open the run, including
  a Viewer who cannot read the output, sees this bounded diagnostic report and
  nothing else. It never contains user output, log text, node hostnames, image
  paths, interface names, NVLink topology lines or `NCCL_*` values — only node
  numbers, the image SHA-256, `NCCL_*` variable names and the sanitized check
  values. The page shape-checks each attempt's stored report before showing it,
  ignoring legacy or extra fields and treating a malformed report as unset; a
  stored report without a `reason_code` is resolved through a constant-phrase
  lookup to its closed code. Reasons are chosen by
  the Controller's closed reason code — a known constant phrase is mapped to its
  code first — and shown in the page's language (English and Traditional
  Chinese); an unknown code or phrase shows a generic localized sentence, never
  the stored English phrase. The report is written in the job's own container,
  and the job's own code can change that file after the preflight, so it is a
  hint for troubleshooting, not evidence. Attempts from before Nest stored the
  report, or whose worker wrote none, show nothing for it. See
  [Interconnect preflight](multinode#interconnect-preflight).
- **Downloading packages**: on a Platform whose compute nodes have no network, a
  run can wait for its packages before its environment is built. The state says so,
  with how far the download is: its size as the CLI gives it ("812 MB of 3.1 GB"),
  or the number of files while the total size is unknown. It says instead when the
  run waits for the download or its files are being checked. A download can be shared
  with other runs; the page says nothing about them.
- **An environment that can't be rebuilt**: also on such a Platform, a notice at the
  top of the page says when the latest attempt's environment works but can't be built
  again there, because some of its packages have no usable wheel. It doesn't change
  the run's result. The run's submitter and the Project's Owners and Admins see the
  packages' names, the first five until they choose **Show all names**; everyone else sees how
  many there are.
- **Build log** (under **Error**, when Slurm reported the build failed): the last
  lines of the build job's log, as the Controller read them once when the build
  failed, with the HPC system's work and home directories, Slurm accounts and
  HPC user hidden and URL credentials, tokens and secrets Nest knows of masked
  (at most 40 lines). Shown to whoever may open the run; empty when the log
  could not be read, and for builds from before this change.
- **Function** and **Python**: the called function's qualname and module, and
  the client's Python version, or **Not recorded** for an older run.
- **Slurm accounting**: for a finished run, what Slurm's accounting (`sacct`)
  reported about its latest attempt: the queue wait (start minus submit), run
  time and exit code with Slurm's final state; CPUs allocated and how many were
  busy on average (`TotalCPU` divided by run time); GPUs allocated, with their
  type when the GRES names one; memory allocated and the peak resident set
  (`MaxRSS`); and the nodes. A value Slurm didn't report shows as **Not
  reported**, never zero. The record appears within about one collector
  interval (`NEST_ACCOUNTING_INTERVAL`, 60 seconds by default) plus however long
  Slurm's accounting database takes to record the job; until then the page says
  it is waiting. If no final record arrives within a day
  (`NEST_ACCOUNTING_DEADLINE`), the page says so and nothing is assumed. Runs
  that ended before the Controller collected accounting show it as not
  collected. The Slurm account and the HPC UNIX user are never sent to the
  browser, whatever your role.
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

- **Output**: the end of what the function wrote to stdout and stderr, at most
  256 KiB, starting at the first whole line; rank 0's for a distributed run.
  Nest's own lines (container and staging steps, bundle and GPU checks) aren't
  in it. The page says when earlier output was left out. **Download output**
  gives up to the last 1 MiB as a text file, and `nest execution logs <ID>`
  reads all of it.
- **Worker log**: a second tab with the worker job's whole Slurm output file,
  shown only to Platform administrators with any role in the Project. Anyone
  else doesn't get the tab, and the route answers `403`
  (`platform_admin_required`). A run from before worker protocol 5, which keeps the function's output
  apart (a run of protocol 4 or earlier), has its output only here; its **Output** says so.
  Keeping the two apart is for readability, not isolation: in Mode A the job
  runs as the Controller's shared HPC identity, which can read and write both.
- **Colour and highlighting.** The Output, the Worker log and the Environment
  build log show the colour a program wrote itself (ANSI SGR sequences: the 16,
  256 and truecolor foregrounds, bold, dim, italic and underline), drawn in the
  Console's own light and dark terminal colours. Backgrounds are ignored, and
  every other control sequence, such as cursor movement or an OSC 8 link, is
  dropped, never acted on. Jobs on Slurm have no terminal, so most tools write
  no colour unless told to; Nest asks `uv` for colour in environment builds only,
  never in your function. A **Highlight** toggle above the log, on by default and
  remembered in this browser, also emphasises `Traceback (most recent call
  last):` blocks and `ERROR`/`WARNING` line prefixes, and mutes Nest's own lines
  in the Worker log. **Copy log** and the downloads give the log as written,
  escape sequences included. A failed build's excerpt on the run page keeps colour
  the same way.
- **Search the loaded log.** The magnifier button above the Output, Worker log or
  Environment build log opens a search bar for the log window currently shown.
  It matches literal text, ignoring case, across ANSI spans (a match may start in
  one colour and end in another) and never across lines; regular-expression and
  HTML characters have no special meaning. Every match is underlined and the
  current one is also outlined, so the log's own colours and contrast stay as
  they are. The bar shows the current match out of the total or **No matches**,
  offers previous and next buttons, and takes Enter for next, Shift+Enter for
  previous and Escape to close. It says **Only the loaded text is searched, not
  the full log.** Search sends no request, adds no server indexing or telemetry,
  keeps no query in storage or the address, and stops after 500 matches with a
  note to narrow the search. New text from a refresh or truncation recomputes
  the same query from its first match; switching stream or tab, closing the
  search, or losing the log closes it and forgets the query, and switching
  execution starts a fresh page. The failed build's excerpt on the run page is
  not the log window and is not searched.
- Both logs are shown as text, never as markup. Every secret the Controller
  has registered for masking is replaced with `***`: its SSH key line by line, its TLS key, its database and OAuth
  secrets, its S3 secret access keys, and its SMTP password. This is the masking Nest's own log output
  already uses. The worker doesn't redact anything itself. Anything else your
  code printed, such as a token from your own environment, is shown as printed,
  so don't print secrets. While a run is live, a last line without its newline
  is held back until it is complete, so a secret being written is never shown
  in part.
- **Environment build log** (a tab beside **Output** and **Worker log**, for
  platform administrators only): the end of the latest attempt's build job log,
  `<NEST_SLURM_WORKDIR>/env-<build job ID>.out`, read, windowed and masked
  exactly as the worker log. Everyone who may open the run sees the build's
  state; whoever may read its output also sees the failure reason and the
  sanitized last lines above, never the whole log. The tab is offered to an active platform
  administrator with any role in the Project; the server checks the role again
  on every read.
- While a run is live, the page reads its state and log again every 10 seconds.
  Use **Refresh** to read them sooner. Logs aren't streamed live.
- **Cancel run** works only on your own run. It has the effect of `job.cancel()`:
  before any `sbatch`, the run is cancelled at once. After that, Nest sends
  `scancel` for the recorded job, and the state changes when Slurm reports it.
  Nest never treats a cancellation request as proof that Slurm cancelled the run.

Every log read from the Console is recorded in the security audit log as
`run.read` with `read: output`, `read: worker_log` or `read: build_log`,
`via: console` and `source: cluster` before anything is read. With a
[run archive](#for-operators-run-archive), a read of a missing cluster file
that falls back is recorded again, with `source: archive` or `source:
excerpt`, before the archive is read. A worker log or build log read also
records `platform_admin_only: true` when only the Platform administrator role
allowed it, because the reader's Project role doesn't open the run's Output. A
refused worker log or build log read is recorded as a denied
`artifact.read_sensitive` (`platform_admin_required`).
Every cancellation is recorded as `run.cancel`.

When no log can be shown, the page says why:

| Shown | Meaning |
| --- | --- |
| No Slurm job yet | The run is still preparing; there is no output file yet |
| This run ended before a Slurm job started | It was cancelled or failed before submission; it never has a log |
| The job hasn't written any output yet | Slurm has the job, but its output file doesn't exist yet |
| The Slurm job left no log file | The run ended and its output file doesn't exist: the job never wrote one (for example, cancelled while queued), or it was removed since (see below) |
| The HPC login node couldn't be reached | The Controller couldn't read it now; nothing is guessed. Try again |
| A batch job writes its output wherever its own script says | Batch jobs have no worker log |
| This run started before Nest kept a function's output apart | Its worker is protocol 4 or earlier, before protocol 5: the output is only in the worker log, which only Platform administrators who may also read the Output see |

## For operators: Slurm accounting

When an attempt with a Slurm job ID ends, the same database transaction queues
it for accounting, so a Controller restart never loses one. Only attempts the
Controller may query with its own credentials are queued: Mode A, the
Controller's own HPC identity, `controller_owned`. A Mode B or `user_owned`
attempt is never named in a `sacct` call, and its page shows accounting as not
collected. A collector thread
in the Controller drains its Platform's queue: at most one `sacct` call per
`NEST_ACCOUNTING_INTERVAL` for the whole Platform, shared through the database
by every replica, naming at most `NEST_ACCOUNTING_BATCH` jobs (100 by default).
The call is `TZ=UTC sacct -n -P --jobs=<id>,... --format=...` without `-X`: the
allocation line gives the state, exit code, times, `AllocTRES`, nodes and
`TotalCPU`, and the step lines give `MaxRSS`. It runs through the Controller's
own SSH transport, as every other Slurm query does. Once a run's record is
stored, its exit code is read from it. Status reads (`GetExecution`, the run's
page) never ask Slurm for a queued run's accounting: while its record is pending
or after it is `unavailable`, the exit code is unknown. Only a run that ended
before the upgrade to migration 0031, and so was never queued, is still asked
per read, as before; those reads take tokens from the caller's
`NEST_GRPC_RATE_LIMIT_PER_USER` budget.

The collector runs `sacct` with `-D`, so every record Slurm keeps under a job ID
is returned. A job ID is unique only while the job exists: Slurm may reuse it
after its counter wraps or its state is lost. Only records that name the Slurm
account and HPC user the attempt pinned are considered (a record that leaves
either empty is not), and none is chosen by time alone:

- The anchor is the one record whose `Submit` falls within the attempt's own
  `sbatch` call, from when the call started to when the Controller received the
  job ID, with 5 minutes allowed for clock differences. Slurm sets `Submit`
  during that call. When the attempt built its environment first, the window
  starts at the build's `sbatch`. It never extends past that start plus the
  Controller's restart-recovery budget (`NEST_ENVIRONMENT_TIMEOUT` + 4 ×
  `NEST_SSH_TIMEOUT` + 300 s), the longest a whole submission may take, so an
  attempt reconciled later (whose job ID was recorded then) keeps a bounded
  window.
- A run Slurm requeued is logged `REQUEUED` (`scontrol requeue`), or
  `PREEMPTED` or `NODE_FAIL` (a preemption or node failure under the cluster's
  `JobRequeue`), and Slurm gives its next run a new `Submit` at the moment it
  ends it. From such a record, the next is the one record whose `Submit` is at
  or after its `End`, within 5 minutes.
- The last record of that chain is the run's. A `PREEMPTED` or `NODE_FAIL` run
  with no next run is the run's only when Nest saw the attempt end in that same
  state; otherwise its next run may not be in accounting yet.

Several records in the window are accepted only when they form one such chain
from the earliest. No anchor or a missing next run leaves the run without a
record until the deadline, when it is stored as `unavailable`. Two possible
anchors or next runs are ambiguous, and none is attached. The one assumption
left is that Slurm doesn't issue the same job ID, to the same account and user,
during one `sbatch` call or at the moment it requeues the job.

A job that `sacct` doesn't report yet, or reports without a final state, stays
queued and is asked again after the interval, doubling per try up to an hour.
At `NEST_ACCOUNTING_DEADLINE` (24 hours by default) after the job ended, it is
asked one last time and then stored as `unavailable`. A failed query never gives
a row up: only a query Slurm answers without a final record does, so one SSH
failure at the deadline doesn't. Only the base state is stored (`CANCELLED`,
never `CANCELLED by <uid>`); the full line stays in the raw record. Each batch logs its size, duration and the backlog (`Slurm accounting
batch ... backlog=... oldest_enqueued_at=...`).

`nest-db execution accounting <execution ID>` prints each attempt's stored
status, tries and last error, and the raw `sacct` lines. The raw record names
the Slurm account and the HPC user, so it is shown only to operators there; the
Console and `GetExecution` never include it.

## For operators: log retention

Nest keeps no copy of a log. The Console reads the function's output where the
worker wrote it, `<NEST_SLURM_WORKDIR>/jobs/<execution ID>/attempts/<attempt>/user.out`
(per rank `ranks/<rank>/user.out`), and the worker log where the worker script
wrote it, through the Controller's own SSH channel. A run submitted by this
release writes its worker log into its attempt's own directory,
`<NEST_SLURM_WORKDIR>/jobs/<execution ID>/attempts/<attempt>/worker-<job ID>.out`,
and its environment build log beside it as `env-<job ID>.out`. A run submitted
before migration 0047 keeps them at `<NEST_SLURM_WORKDIR>/worker-<job ID>.out`
and `env-<job ID>.out`, where the worker script names them by Slurm job ID
alone. It uses one bounded `wc`/`tail` per
read, with the transport's timeout. Both paths come from the recorded execution,
attempt and Slurm job IDs; nothing in the request names them.

Nest deletes these files only with the run archive's verified sweep turned on
(`NEST_ARCHIVE_SWEEP`, off by default; see [run archive](#for-operators-run-archive)),
`NEST_RETENTION_DAYS` after the run ended and was archived. Otherwise a log stays readable
until something else removes it: an operator's cleanup, or the HPC site's purge
policy for the work directory's file system. After that, the run's page shows
"The Slurm job left no log file" and keeps every other recorded detail of the run.
The registry records stay until the operator removes them. To keep logs for a
fixed time, run your own cleanup of `worker-*.out` files older than that time,
in the work directory and in each attempt's directory. Environment build logs
(`env-*.out`) follow the same rules. A Controller with
a [run archive](#for-operators-run-archive) still shows the log once the file
is gone.

## For operators: run archive

> [!NOTE]
> On a deployment, use `NEST_ARCHIVE_BACKEND=s3`. The `local` backend is for
> development and tests only: the Controller refuses to start with it unless
> `NEST_ARCHIVE_ALLOW_UNSAFE=1`. Enabling the archive on a deployment is an
> operator decision; the bucket, its credentials and the sweep's retention are
> deployment settings. Runs submitted before migration 0047 have their worker
> and build logs refused (see below).

Off by default. With `NEST_ARCHIVE_BACKEND` set (see
[Configuration](configuration#controller)), the Controller keeps a copy of each
finished run (#392, Phase 1 of the [Nest Agent design](nest-agent-design)):

- **What.** For every attempt that ended `succeeded`, `failed` or `cancelled`
  with a Slurm job, on this Controller's Platform, run as the Controller's own
  identity: the function's output (`user.out`, every rank of a distributed
  call), the worker log, the environment build log, the result (`output.pkl`)
  and the source archive (`source.tar.gz`). Never `input.pkl`, which may hold
  user data. A batch job (`SubmitJob`) is not archived.
- **How.** A background archiver reads each file through the same SSH channel
  and bounded reads as the Console, a batch every `NEST_ARCHIVE_INTERVAL`
  seconds, newest runs first (enabling it also archives earlier finished runs,
  a batch at a time). Each object is written, then verified against the store
  by size and sha256 before it is recorded. A log stream is stored as segments
  of at most 4 MiB, each checked against its sha256 on every read, with a
  verified manifest listing them. A stream longer than 256 MiB keeps its first
  and last 128 MiB, and the manifest records the gap. A result or source
  archive larger than that stays only on the cluster. A file is archived only
  once it has been unmodified for a few seconds and stays the same file while
  it is read: the login node identifies it by device, inode and its
  modification and change times to the nanosecond, at every window and once
  more after the last, so a file rewritten in place, even at the same size, is
  refused rather than archived as a mix, and so is one it cannot identify. Each
  file comes from the attempt's own directory, which only that attempt's
  `sbatch --output` names, so a Slurm job ID handed out again can never make
  the archive keep another run's log. A worker or build log the Controller did
  not record writing there (a run submitted before migration 0047) is not
  archived: nothing of it is kept, the run is logged as `archive_refused`, a
  read of that log from the archive answers `archive_unavailable`, and the run
  itself is unchanged. Two Controllers never archive the same run at once:
  each claim is fenced, and a Controller whose claim ran out writes nothing
  more, whether or not another has claimed the run since. A failed run is retried with backoff; after 10 tries it
  is logged as `archive_failed`.
- **Excerpts.** The database also keeps up to 64 KiB of each log stream (the
  whole file, or its first and last 32 KiB, cut to whole lines), with every
  secret the Controller registered masked when written and again when shown.
- **Reads.** The cluster file is always read first. Only when it is missing
  does a read fall back to the archived copy, then to the excerpt, for the
  Console's log views, `GetExecutionLog` (`source` in the answer) and
  `GetExecutionResult`. An excerpt read gives its head, then its tail, and
  `next_offset` skips what it leaves out, so a follower stops at the end. A
  result read from the archive is authorized again and recorded (`run.read`,
  `read: result`, `source: archive`) first. The same access rules apply whatever the source: the
  output stays with its submitter and the Project's Owners and Admins, the
  worker and build logs with Platform administrators who have a Project role.
  An archive that cannot be read now is `503 archive_unavailable`
  (`UNAVAILABLE` over gRPC); nothing else is guessed.
- **Retention.** Nothing in the archive expires. Cluster copies are deleted
  only by the verified sweep, below.
- **Sweep.** Off unless `NEST_ARCHIVE_SWEEP=true`, which also needs
  `NEST_RETENTION_DAYS` (no default). After each archive batch, the archiver
  takes runs archived successfully at least that many days after they ended
  and were archived, oldest first, and for each deletes its cluster copy of
  every file the archive holds whole: each log stream archived `complete`
  (never a truncated or missing one) and the result, only in the attempt's own
  directory. Before each file it reads every archived byte back from the store
  and checks each object's and the whole file's size and sha256 against the
  index; then the login node hashes the cluster file and deletes it only if it
  is still a regular file, reached without a symbolic link, of exactly that
  size and sha256, unchanged while hashed. The login node never deletes by a
  path it has not just checked: it works inside the file's directory (reached
  without a symbolic link, and pinned as its working directory), moves the
  file into a new private directory beside it,
  `.nest-sweep-<name>.<random>/f`, opens it once and checks it through that
  descriptor, and destroys the bytes through the same descriptor, so a file
  put under any of its names after the check is never what is destroyed. A
  file with another hard link anywhere is kept (`mismatch linked`), since
  destroying it would empty that link too, and so is a read-only one. A
  file that does not match is linked back to its name (or, if something took
  that name meanwhile, left in its `.nest-sweep-` directory for an operator).
  An interrupted sweep is finished or restored by the next one; a file whose
  destruction had begun is never restored. One that stopped after making its
  private directory and before moving the file into it leaves that directory,
  empty, beside the file. The sweep leaves it there and goes on: a directory
  beside the file is a quarantine, which refuses the sweep, only when it holds
  something, because nothing says that Nest and not a process running as the
  HPC identity made an empty one. Each stop of that kind leaves one empty
  directory behind. A directory of that shape beside a name that is gone
  and that holds no file named `f` is also left alone: the sweep answers
  `missing` for the run's file and removes nothing in that directory, not
  a file named `t` nor the directory when it is empty, because it knows the
  directory by the shape of its name only and nothing says that Nest made
  it. An operator who finds such a directory looks at what it holds and
  removes it by hand only when nothing there is needed. A file named `t` in
  that directory counts as Nest's mark only when it is an empty regular file
  that is not a link and has a link count of exactly 1, read without following
  links: when it is there and is not, the sweep answers `mismatch quarantine-busy`
  and touches nothing in the directory. A sweep stopped while it removes the
  emptied file and its mark can leave that directory with the mark `t` alone
  and empty; the next sweep then answers `missing` for that file. That leftover
  holds no bytes and is safe to remove. Each run is
  claimed by one Controller at a time (renewed before every deletion and
  checked when the outcome is recorded), and every claim has a newer
  generation: before deleting anything the sweep records it in the attempt
  directory's `.nest-sweep.fence`, under `flock` on `.nest-sweep.lock` beside
  it, and the login node refuses every later step of an older generation. So a
  Controller that paused past its claim deletes nothing once another has taken
  the run over, and replicas never sweep the same run. The sweep needs
  `flock` (util-linux) on the login node, with locks on the work directory's
  file system that exclude across login nodes (not Lustre's `localflock`).
  An unreadable fence is retried, never settled as a refusal. The fence, lock
  and quarantine guard against Nest's own Controllers acting late; they do not
  defend against processes running as the HPC identity, which in Mode A can
  already change or delete any run file. Replicas never sweep the same
  run at once: one holds the claim, and the login node refuses a step of an
  older generation before it deletes anything.
  A mismatch anywhere keeps every
  remaining file of that run for good (`sweep_refused` in the log); an error
  reaching the store, the database or the login node deletes nothing more and
  tries again later. The source archive and `input.pkl` are never swept, and
  neither is a run submitted by a worker older than the per-attempt directory
  layout. Each run's outcome is recorded on its archive row and audited as
  `artifact.swept` (`succeeded`, or `failed` with `copy_mismatch`); `swept_bytes`
  counts the bytes the recording sweep deleted. The record does not show a hard
  link emptied in the late-link window listed below. Once a run is swept, the
  archive holds its only copy: protect the bucket with versioning or Object
  Lock and no lifecycle expiration.
- **The sweep is not yet safe to enable.** A Controller with
  `NEST_ARCHIVE_SWEEP=true` refuses to start unless
  `NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE=true` is set too, whatever the backend
  (the backend's `NEST_ARCHIVE_ALLOW_UNSAFE` does not cover it). Set it only on
  a development or test deployment until these enablement gates are resolved:
  - *Concurrent append:* a process still writing to the file after its last
    hash and before its bytes are destroyed loses what it wrote, which the
    archive does not hold.
  - *Name windows (accepted as a limit, by decision on #431):* the sweep
    removes two names by name, `f` and `t`, at three points: after a
    truncation, the emptied file `f` and its mark `t`; in the recovery of an
    emptied quarantine, the same two; and in a restore, the quarantined name
    `f`, after the file is linked back under its old name. `sh` has no
    command that takes a name away only while it is
    still the inode that was checked, so in each of them a file put under the
    name between the last check and the removal is removed unverified. That
    can happen only inside the private directory, which the sweep makes with
    `mktemp -d` and in which Nest puts nothing but `f` and `t`: only a process
    running as the HPC identity can put a file there, and the sweep does not
    defend against one. The archived bytes are destroyed only through the
    checked descriptor, so the only file that can be removed unverified is
    one put into that directory on purpose. When the sweep makes its mark, a `t` that it finds is taken as the mark without another check; `set -C` refuses only a regular file or a dangling link under that name, and the sweep stops then. Anything else put there in that moment falls under the same window: it can leave no mark, or block the sweep until its timeout.
  - *Late hard links (accepted as a limit, by decision on #431):* the link
    count is read for the last time before the file is emptied. A hard link
    made between that read and the truncation is emptied with the checked
    file. A process running as the HPC identity can make one, since it owns
    the private directory; so can another user where the file system does not
    enforce the directory's mode. A link that exists by the last read makes the
    sweep keep the file (`linked`, or `changed` when it appeared during the
    check). The emptied link pointed at the checked inode, so the bytes the
    sweep checked are in the archive; anything written to the inode after the
    last check is lost with it. The audit does not show it: the run is recorded
    and audited as `artifact.swept` (`succeeded`) like any other swept run, and
    nothing in that record says that a second name was emptied.
  - *Fence and lock hardening:* `.nest-sweep.lock` and `.nest-sweep.fence`
    live in the attempt's own, mutable directory.
  - *flock site validation:* the work directory's file system must make
    `flock` exclude across login nodes (Phase 0 site check). The rule for an
    empty directory beside the file depends on this gate too: such a
    directory is known to be left by a sweep that stopped only under the
    lock. Where `flock` does not exclude across login nodes, a sweep on
    another login node may still be about to move the file into a directory
    that is empty when it is counted.
  - *Same-UID tampering* (the name windows and fence above, by a process
    running as the HPC identity) is outside the trusted Mode A model and
    becomes a blocking (P2) gate before any layout where the sweep runs as
    a different UID from the jobs (Phase 7 per-user agents).
- **Backend.** `s3` writes to an S3-compatible bucket (see
  [Configuration](configuration#controller)). Each object is checked against
  its size and sha256 before it is sent, sent with its sha256 checksum and
  `If-None-Match: *` (so it never replaces an object already there), and then
  verified by reading it back and hashing it, and against the store's own
  checksum when the store reports one. The service must support conditional
  writes (`If-None-Match`); one that refuses them fails the archive, which
  then retries and reports `archive_failed`. Errors name the S3 error code
  only. `local` writes into `NEST_ARCHIVE_LOCAL_DIR` and is for development
  and tests only: it is not a durable deployment archive.

Migration `0045_run_archive` adds four tables (`run_archive_jobs`,
`run_log_excerpts`, `run_artifacts`, `run_log_streams`), empty while the archive
is off. Migration `0047_attempt_log_paths` records, per attempt, whether its
worker and build logs are in its own directory. Migration
`0048_run_archive_sweep` adds the sweep's outcome to `run_archive_jobs`. To stop
sweeping, unset `NEST_ARCHIVE_SWEEP` and restart. To stop archiving, set `NEST_ARCHIVE_BACKEND=none` and restart: reads go
to the cluster only again. See [0045: Run archive](database#0045-run-archive)
for upgrade and rollback.

## For operators: scratch maintenance

Off by default. Three tasks keep a Platform's cluster storage in check (#431
Phase 2). Each needs the Execution Registry and runs on one background loop per
Controller, a pass every `NEST_SCRATCH_INTERVAL` seconds (600 by default). See
[Configuration](configuration#controller).

> **Not yet safe to enable on a deployment.** Input deletion and environment
> GC delete cluster files, and their enablement gate is open: Slurm can rerun a
> job after the Execution Registry has recorded it final. `scontrol requeue`
> reruns even a `COMPLETED` batch job, and a node failure or preemption can
> requeue a job (`JobRequeue`) after its attempt was settled. Nest submits jobs
> requeueable today, so no recorded state proves that a job will not run again
> in the same attempt directory and read `input.pkl` or its environment. Until
> jobs are submitted with requeue disabled and that is recorded per attempt (a
> follow-up on #431), the Controller refuses to start with
> `NEST_INPUT_DELETE_AT_TERMINAL=true` or `NEST_ENV_GC_DAYS` set unless
> `NEST_MAINTENANCE_ALLOW_UNSAFE=true` is set too. The archive and sweep
> overrides do not cover it. Set it only on a development or test deployment.
> The disk check deletes nothing and needs no override.

- **input.pkl at terminal** (`NEST_INPUT_DELETE_AT_TERMINAL=true`). A run's
  `input.pkl` holds the function and its arguments, which may be user data; it
  is never archived. With this on, each attempt that ended `succeeded`,
  `failed` or `cancelled` on this Controller's Platform, run as the
  Controller's own identity in its own attempt directory, has its `input.pkl`
  deleted, newest first. Only that one name is removed, and only when it is a
  regular file in the attempt's own directory, reached without a symbolic link;
  a link, a directory or a directory reached through a link is kept and
  recorded `refused`, for good. The check and the removal are two steps a
  moment apart: another writer of the attempt's directory can put something
  else at the name `input.pkl` between them, and what has that name when the
  file is removed is removed. This window is an accepted limit. The removal
  never follows a link and never leaves the attempt's own directory. No other
  file is touched, so the result, logs
  and source archive stay where the run left them. A live attempt is never
  touched: a retry of a failed run is a new attempt with its own directory and
  its own `input.pkl`. Slurm itself can requeue a job after a node failure or
  preemption and rerun it in the same attempt directory, so an attempt with a
  Slurm job waits until Slurm accounting has settled that job (`recorded`) in
  one of `COMPLETED`, `FAILED`, `CANCELLED`, `TIMEOUT`, `OUT_OF_MEMORY` or
  `DEADLINE`. Any other state, including `PREEMPTED` and `NODE_FAIL` (which
  Slurm also logs for a run it requeues) and any state not on that list, is
  not due, and neither is an attempt whose accounting is `unavailable`. This
  narrows the requeue window but does not close it (see the note above). With the run archive on, an attempt also waits until its archive is
  no longer pending. An attempt directory that exists but cannot be entered is
  retried, never recorded `missing`, and a failed try waits 10 minutes,
  doubling up to a day, before it is tried again, so it never holds the
  others back. Each attempt's outcome (`deleted`, `missing`
  or `refused`) is recorded once in `attempt_input_deletions`; a try the login
  node does not answer is retried on the next pass. Per maintainer decision 6
  on #431 this is recommended on once validated on a deployment; turning it on
  is an operator decision, since it deletes data on upgrade for every earlier
  run, a batch at a time.
- **Environment GC** (`NEST_ENV_GC_DAYS=<days>`, at least 1). At most once a
  day, the Controller lists `environments/` under the work directory and asks
  its database which of them it may consider. An environment is removed whole
  only when every one of these holds:
  1. an attempt on this Platform ran an execution that asked for it (an
     environment this database does not know is never removed);
  2. no `pending` or `active` execution on any Platform asks for it;
  3. no execution has asked for it in the last `NEST_ENV_GC_DAYS` days;
  4. on the login node, its use mark `.last-used` is a regular file last
     renewed more than `NEST_ENV_GC_DAYS` days ago. Every cache hit renews the
     mark under a shared `flock` on `environments/.gc.lock`, which GC holds
     exclusively while it checks and moves, so a submission that has just found
     the environment ready always wins. An environment with no mark (never used
     by a Controller of this release) is kept. The mark is read again after the
     move described below: if it was renewed in between, which takes a `flock`
     that doesn't exclude, the environment is put back at once.

  1 to 3 are read from the database for the whole pass and again right before
  each login-node command.

  On a Platform with a package store, compute nodes have no network, so an
  environment can only be built again if the store can get every wheel in its
  lock. There GC removes an environment, or a runtime in it, only if a check
  under today's `uv` and rules found, for every CPU architecture it was used on,
  that the lock has a wheel that fits for every package and that the store's
  size limits allow each of them and all together. One without a wheel that fits
  is kept for good; an operator can still remove it by hand. One that nobody has
  checked yet, whose wheels are over a limit, or whose lock doesn't give a
  wheel's size is kept too, and can be checked again after a day.

  The check doesn't ask the package index. A wheel that the index doesn't serve
  any more isn't noticed, whether it went before the check or after it. The
  environment can then be removed although it can't be built again. A limit that
  is lowered later doesn't change an earlier result either.

  GC needs the inventory to know the architecture. Without one it removes no
  environment on such a Platform, nor any runtime, and none is checked. The same
  goes for environments used on a partition that the inventory doesn't know (any
  more), and for all of them if `ENV_BUILD_PARTITION` is set to a partition that
  it doesn't describe. Describe it in the inventory then.

  The pass has up to 50 of those that a check could decide checked in the
  background, one at a time, from the `pyproject.toml` and `uv.lock` in the
  environment's own directory, if they still match its ID. No check starts later
  than 30 minutes after the pass, and checks for runs come first. So an old
  environment is usually removed by the pass a day after its check. An update of
  `uv` in the Controller makes all earlier results void. If `uv` doesn't answer,
  the pass removes nothing. The log line `Environment GC kept what may not be
  built again` has the counts.

  For an environment that meets 1 and 2, its stale runtimes
  (`runtimes/<runtime ID>` that the current image names for no architecture)
  are removed too, but only when the environment's use mark is as old as for
  removing it whole (4 above; a run staged since the database was read renews
  it), and only once the image itself was last replaced more than
  `NEST_ENV_GC_DAYS` days ago, so no job of the older image can have started
  since. Without a readable image, or when the image changed between hashing
  it and taking the lock, no runtime is removed. What GC removes is
  first moved into `environments/.gc-trash/` under the lock and deleted after
  it, in the background. A runtime is put back like an environment when the mark
  was renewed before the move. Putting back never replaces what a run has made
  anew under the same name; the old directory is deleted then. If a directory
  can't be put back, the command fails and deletes nothing: what it has moved
  stays in `.gc-trash/` and a pass at least 24 hours later deletes it. This also
  goes for a name that a run makes at the very moment of the move back. Such an
  environment or runtime is recorded as stranded: in `environment.collected`, with
  outcome `failed` and as a count, and as `env_gc outcome=stranded`. A copy could
  stop half-way, so GC only ever renames. If `.gc-trash/` is on another file system
  than `environments/`, the pass moves nothing and fails. An environment that is a
  mount point, or whose `runtimes` is on another file system, is kept, and the others
  go on. If a directory's inode number has changed after a move, `mv` has made a
  copy, and the command ends as after a failed put-back. What is mounted deeper
  inside an environment, such as a single runtime, moves along, but GC doesn't delete
  anything on another file system: the empty mount point and its parents stay in
  `.gc-trash/` until an operator unmounts it. A bind mount of the same file system
  can't be told apart, and its content is deleted. A removed
  environment costs a rebuild the next time a run asks for it. Removals are audited as `environment.collected` (counts
  only), once for each login-node command as soon as its answer arrives. One
  command removes at most 16 stale runtimes of an environment and leaves the
  rest for a later pass, so its answer holds a line for each removal and cannot
  overflow on runtime lines. When a command fails or times out, what its answer
  said it removed before that is still audited and signalled; a line that
  arrived only in part is not. **Limits of
  the record and of the pass, to be fixed in later changes:** removals whose
  lines never reached the Controller (a login node that stopped before it
  printed them, or a connection that broke or timed out before the Controller
  read them) cannot be audited; the listing of environments stops at
  20,000 names without saying so, so environments beyond them are not
  considered by that pass; and `environments/.gc-trash` is checked for being
  a link once, so a writer of `environments/` can replace it afterwards and
  have the removal run elsewhere. GC is age-only: the per-Platform size cap
  and LRU eviction in the
  [design](nest-agent-design) are not implemented. One pass considers at most
  2,000 idle environments, 400 per login-node command, and the next pass goes
  on after the last one, so environments that are kept every time never hold
  others back. With GC on, every cache hit renews the use mark, so the
  Controller's identity needs write access to `environments/` and each
  environment's directory (`.gc.lock`, `.last-used`); with GC off, a cache hit
  only reads, as before. A Controller with `NEST_ENV_GC_DAYS` off does not
  renew the use mark `.last-used` on its cache hits.
  Where a rename within `environments/` changes the
  inode number or isn't possible (some FUSE mounts, different GPFS filesets, some
  overlay file systems), GC stops after the first move of each pass and
  reports it, so it hardly makes progress there; what it moved is still deleted 24
  hours later.
  GC needs `flock` with locks that exclude across login nodes, as the
  sweep does. **Do not enable it on a work directory that another deployment
  also serves** (a Controller older than this release, or one with GC off,
  does not renew the use mark, and one with its own database has runs this
  database does not see), so an environment only it uses can look unused here.
- **Disk check** (`NEST_DISK_CHECK=true`). Each pass runs `df -P` on the work
  directory and the jobs directory and records the fullest one as `ok`, `high`
  (at least `NEST_DISK_HIGH_PERCENT`, 85) or `critical` (at least
  `NEST_DISK_CRITICAL_PERCENT`, 95), or `unknown` when the login node did not
  answer. `high` and `critical` are also logged as `disk_high` and
  `disk_critical` warnings. Only the level and percentage are kept: no path,
  host or file system name.

**Reporting.** Each outcome of these tasks, of the run archive and of the
sweep is a bounded `nest.signal` line, counted by `scripts/nest-monitor.py
controller` (see [Monitoring](monitoring#storage-signals)): archive
`archived`, `retry`, `failed` or `refused`; sweep `swept`, `refused` or
`retry`; input.pkl `deleted`, `missing`, `refused` or `retry`; environment GC
`removed`, `runtime_removed`, `stranded` or `failed`; disk `ok`, `high`, `critical` or
`unknown`. Platform administrators read the same picture as counts from
`GET /api/admin/platforms/<platform>/storage` (see
[Privileged API](privileged-api)), and the Console's
[Platform status](console#platform-status) page shows those counts and the latest disk check,
beside the Platform's recent interconnect preflight results.
Migration `0049_scratch_maintenance` adds
`attempt_input_deletions` and `platform_disk_reports`, empty while the tasks
are off. To stop a task, unset its setting and restart.

The routes behind the page are `GET /api/projects/<id>/executions` (with
`q`, `state`, `created_after`, `created_before`, `mine`, `submitter`,
`partition`, `limit` and `page_token`), and the submitter menu's names come from
`GET /api/projects/<id>/members`,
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
