# Nest — changes since v0.1.0a5 (unreleased)

> **Draft for the maintainer.** Entries for the next release after `v0.1.0a5`,
> collected as pull requests merge. The next version is not chosen yet: when it
> is, the release-prep pull request renames this file to `v<version>.md`, adds the
> changes merged without an entry here (`git log --first-parent v0.1.0a5..<candidate>`),
> and adds the release's gates and status.

## Install from PyPI

- **The distribution is renamed `cerulean-nest`** (#370), the name Nest is published
  under on PyPI from this release: `nest` belongs to another PyPI project. The
  package you import and the `nest` and `nest-db` commands are unchanged. The
  release-prep pull request moves the docs' release installs to
  `cerulean-nest==<version>`. The development build is now
  `cerulean-nest @ git+https://github.com/cerulean-works/nest@main`: uv refuses a
  `nest @ git+…@main` requirement once `main` builds `cerulean-nest`. The tags
  `v0.1.0a1` to `v0.1.0a5` still install only from Git, as
  `nest @ git+https://github.com/cerulean-works/nest@<tag>`. Both distributions
  install the same `nest` package, so remove the old one first
  (`uv remove nest`, or `pip uninstall nest`).
- **Releases are made by the `Release` workflow** (`.github/workflows/release.yml`),
  only by hand: `prepare` pushes the version change as `release-prep/v<version>` for an
  ordinary pull request, and `publish` publishes one exact commit of `main` to PyPI
  and as a GitHub Release, after its required workflows passed and the `pypi`
  environment's approval (see [Release checklist](../source/releasing.md)).

## SDK

- **Connection profiles.** Named profiles in `~/.config/nest/config.toml`
  (`$XDG_CONFIG_HOME/nest/config.toml`) hold the client settings for each Nest
  (Controller, TLS, sign-in origin, Project, timeout, partition, GPU type,
  progress), chosen with `nest profile use <name>` for every shell or
  `NEST_PROFILE=<name>` for one process; `nest profile list` shows them. `hosted`
  and `local` stay built in. Environment variables still win key by key, secrets
  stay in the environment, and sessions stay in `credentials.json`. This replaces
  the quickstart's `unset`/`export` blocks and their per-shell syntax (#374).
  Without the file nothing changes (#393).
- **Dependency files come from the source root; `project=` is deprecated.** A
  remote call now sends the `pyproject.toml` and `uv.lock` of its discovered source
  root (the same root whose source it sends, taken from that packaged source, so
  `.gitignore`, `[tool.nest.source] exclude`, symlink and size rules apply) and
  runs in the environment built from them, without `project=`. A source root with a `pyproject.toml` but no
  `uv.lock` runs in the standard runtime as before, with a one-line hint to run
  `uv lock`. A lock that installs local packages (uv workspace members, path
  dependencies) builds no environment either, with a hint, since the build gets
  only the two files; the workspace is still sent as source. `source=False` sends
  neither source nor dependency files. **Behaviour
  change:** a project with a `uv.lock` that used no `project=` now builds and uses
  its environment, and is refused before anything is sent when its
  `requires-python` excludes the client's Python; pass `source=False` to keep the
  old behaviour. `project=` keeps working in this release with a
  `DeprecationWarning` naming the discovered root, and a call whose `project=` is
  not the discovered source root is refused with `nest.client.ProjectConflictError`.
  **`project=` will be removed in a future release.** The same files give the same
  environment ID, so environments built with `project="."` are reused (#354).
- **Local packages import on the worker.** The local packages a source root's
  `uv.lock` installs from inside the root (workspace members and path/directory
  dependencies) are importable remotely even when your process never imported
  them: their import root (`<package>/src` or `<package>`) is put on `sys.path`
  ahead of the source root, relative to it. They import from the sent source and
  are not installed (no entry points, compiled extensions or own dependencies),
  as the hint now says (#366).
- **A remote traceback shows your code, not Nest's.** The exception's
  `remote_traceback` and message, and the run's output, leave out the worker's
  own frames and show your files relative to your project, with their lines, and
  never a path of the HPC host. A traceback longer than 60 lines is shown as its
  tail after a line saying how many were left out. The worker log keeps the
  complete traceback. The run's output changes once each Platform's worker
  checkout is updated; the SDK applies the same rules to an older worker's
  traceback (#327). A function defined in the script you ran shows its file
  (`boom.py`), not `<dynamic-code>`: cloudpickle 3.1.3 sends every such function
  under that name, so the SDK now names the file itself, relative to your project
  or by its name alone, and no longer sends your machine's paths with the call.
  This needs only the updated SDK.
- **A failed call says what happened to it.** A timeout reports the deadline of
  the request that failed (the capability check's 30 s, not `NEST_RPC_TIMEOUT`).
  A transport error or timeout on a submission names the execution ID when one
  arrived, and otherwise says the Controller may or may not have received the
  call (#321).
- **A dead connection fails fast and reconnects.** Through a Cerulean-hosted
  public gateway (the hosted profile, or Main's `grpc.main.nest.cerulean.works:443`
  as a custom Controller) the SDK sends an HTTP/2 keepalive PING every 30 s while
  it holds a connection, even between calls, and closes the connection when one
  goes unanswered for 10 s. A call on a dead connection then fails with
  `UNAVAILABLE` within about 40 s instead of at its deadline, and the next call
  opens a new connection. Before, Main had no keepalive, and the hosted profile
  waited up to a minute for an answer (grpc's PING timeout overrode its 20 s). `NEST_CONTROLLER_KEEPALIVE_TIMEOUT` (5 to 60 s)
  tunes the wait; `NEST_CONTROLLER_KEEPALIVE=0` turns it off. To a Controller
  reached directly (a Tailnet name) or a staging gateway named only in
  `NEST_HOSTED_SESSION_ADDRESS`, PINGs stay off unless set, and then go only
  during a call, now with the same 10 s timeout (before, up to 60 s). A call that
  fails this way is a lost connection, as before: a job the Controller accepted
  keeps running, and the SDK never resends the call. No gateway or Controller
  change (#350).
- **`nest execution list`** prints your Project's newest executions and their IDs
  (#321).
- **`nest limits` and `nest.project_limits()`** show the limits admission enforces
  for your Project (GPUs, CPUs, active Runs and the per-request bounds) and what
  its live Runs hold now, for a User's session or a CI service identity with
  `run.read`. They need a Controller with `GetProjectLimits` and the Execution
  Registry (#233).
- **A Python version the worker cannot verify** (the interpreter cannot be
  started, times out, fails or reports no version, or the client's recorded version
  cannot be read) is now reported with `remote_type`
  `nest.errors.PythonVersionUnverifiedError`, a subclass of
  `PythonVersionMismatchError`, instead of the mismatch type. Code that compares
  `remote_type` with the mismatch name should accept both. It takes effect once
  each Platform's worker checkout is updated (#251).
- **`nest --version`, `nest version` and `nest.__version__`** print the installed
  SDK version, read from the package metadata. They need no settings or network.
  `v0.1.0a5` and earlier have neither: use
  `python -c "import importlib.metadata as m; print(m.version('nest'))"` there
  (#262, #264).
- **`nest projects current` on a terminal** with several eligible Projects and no
  choice yet now says to choose with `nest projects select` or
  `nest projects use <ID>`, instead of saying there is no terminal. It still exits 1
  and never prompts. Without a terminal, and for a CI service identity, the
  message is unchanged (#262, #264).
- **pytest and pytest-cov are no longer installed with Nest.** They moved from
  the package's dependencies to the `test` dependency group (included in `dev`).
  An application that used pytest only because Nest pulled it in must now depend
  on it itself (#262, #264).
- **`job.logs()`, `nest execution logs` and `GetExecutionLog` now return the
  function's own output by default**, not the worker job log. `logs(rank=N)` /
  `--rank N` reads another rank of a distributed call. `logs(stream="worker")` /
  `--worker` (`ExecutionLogRequest.stream = "worker"`) reads the whole worker job
  log and needs an active `platform_admin`. For a run whose worker predates
  protocol 5, the default read fails with `FAILED_PRECONDITION`
  (`output_not_separated`). Older SDKs, which send no `stream`, get the output
  too. Against an older Controller, `logs()` labels its only log `legacy`, and
  asking for `stream="worker"` or a `rank` raises `RuntimeError` (#287).
- **A blocking `.remote()` call reports its progress on stderr** while it waits:
  submitted (with the execution ID), building the Python environment or ready,
  queued on Slurm (with the job ID), running, and finished with the elapsed time.
  A failure names the phase it failed in and links to the Console run page.
  Terminals get one updating spinner line; CI and pipes get plain lines.
  `NEST_PROGRESS=auto|plain|off` (default `auto`). Nothing is written to stdout.
  The SDK polls `GetExecution` (every 5 to 30 seconds, at most once every 5 seconds
  per process, and not once the call runs) only on a Controller that sent the
  execution ID (#289).
- **Progress says how the environment became ready** from the Controller's build
  record: `Environment ready (cached)` for a cache hit, and `Environment built in …`
  with the recorded time of the build job. Against a Controller without the record
  it says `Environment ready` or `Environment built (about …)` as before (#289).
- **A result that cannot be loaded locally raises `nest.errors.ResultLoadError`**
  instead of the raw unpickling error (such as `ModuleNotFoundError` for a
  `torch` type in a client without torch). The message says the remote call
  succeeded, names the missing module, and suggests returning plain Python types
  or installing the package locally; the original error is `__cause__`. Progress
  no longer blames the environment build: it reports the phases the polls missed
  (how the environment became ready, the Slurm job), then
  `The remote call succeeded after …, but its result could not be loaded here.`
  Code that caught the raw unpickling error should catch `ResultLoadError`
  (#320).

## Console

- **The *Connect* page installs the SDK this deployment runs (#395).** Unless
  `NEST_CONSOLE_INSTALL_REF` names a release tag, the install command pins the
  commit the Controller image was built from (`NEST_BUILD_REVISION`, recorded at
  build time from the checkout's `.git` metadata or a build argument), not
  `@main`, and the page names that commit. Only when the image recorded none
  does it fall back to `@main`, and it now says so. `GET /api/connect` adds
  `install_ref` (`tag`, `revision` or `main`) and `build_revision`.
- **The Release Console defaults its install ref to the image's release tag
  (#424).** An image built from a commit that is exactly a `v*` tag records that
  tag (`/opt/nest/RELEASE_TAG`, exported as `NEST_BUILD_TAG`), and the *Connect*
  page installs it when `NEST_CONSOLE_INSTALL_REF` and `install_ref` are unset, for
  builds from a tag checkout or `--build-arg NEST_BUILD_TAG`. The Release
  deployment builds the `release` head, which is not the tagged commit, so it still
  sets `NEST_CONSOLE_INSTALL_REF`. Untagged builds keep `main`; the file and the
  environment still win.
- **A Project's Owners and Admins set how many sessions a CI service principal
  holds at once** (`max_active_sessions`) on the *CI access* page, or with
  `POST /api/projects/<id>/ci-access/principals/<id>/limits`, up to the new
  `NEST_SERVICE_SESSION_LIMIT_MAX` (default 20). A principal that also acts in
  another Project stays the operator's (#235).
- **A run's Output shows only what the function printed.** The worker writes the
  function's stdout and stderr, with an uncaught exception's traceback, to its
  own file per attempt (per rank for a distributed call), and Nest's own lines
  stay in the worker job log. The run page's **Output** shows the former. A new
  **Worker log** tab shows the whole worker job log to Platform administrators
  only; everyone else gets `403 platform_admin_required` from
  `GET …/logs?stream=worker`. Runs from before this change say their output
  isn't available separately. Reads are audited as `read: output` or
  `read: worker_log` instead of `read: logs` (#287).
- **The run page no longer says a log is still coming for a run that ended.** A run
  that ended before Slurm had a job says it never had a log; an ended job with no
  log file says the job wrote none or the file was removed since (#278, #281).
- **A run submitted through CI access names its repository and workflow.** The
  Executions list and run page show `CI · owner/name (workflow.yml)` instead of
  "CI workflow", and the run page shows its pinned ref. For Owners and Admins in
  the browser, the label links to the CI access request and the run page adds the
  GitHub run and commit it came from and who requested and approved the access. A
  service principal an operator created is shown by its name (#286).

- **The run page shows the environment build as its own step** (#288): a cache
  hit, a build queued or running (with its Slurm job ID), built in N minutes, or
  failed with the reason. Platform administrators get an **Environment build
  log** tab (`env-<job>.out`, masked and audited like the worker log); other
  roles see only the state and reason.
- **A run's timeline shows when the worker's `sbatch` started, with one label.**
  Runs with and without an environment both say "Slurm submission started
  (sbatch)". The time is recorded when the Controller passes its durable fence
  immediately before the worker's `sbatch`, so it is when submission began, not proof
  Slurm accepted a job: the "Slurm job … recorded" row stays the evidence of that.
  Runs from before the upgrade show no time on that row. Needs the Controller
  database at schema `0041_attempt_worker_sbatch_at` (additive column, no backfill;
  run `nest-db upgrade`) (#352).

## Documentation

- The Quickstart shows the `nest projects use` step inline for users with several
  Projects (#262, #264).

## gRPC

- **`GetProjectLimits`** is a new RPC with new messages (`ProjectLimit`,
  `ResourceUsage`); no existing field changes. Older Controllers answer
  `UNIMPLEMENTED`. No migration (#233).
- **`ExecutionStatus.environment_build`** (field 24, message `EnvironmentBuild`)
  carries the latest attempt's environment build: source (`cache_hit` or
  `build`), state, build job ID, environment ID, queued, started and finished
  times and the failure reason. Unset for calls without environment files and
  attempts recorded before migration 0032 (#288).

## Operators

- **`nest.__version__` is the worker's inside an environment call (#395).** The
  worker links its bundle's `.dist-info` beside the `nest` it supplies, so
  `nest.__version__` and `importlib.metadata.version("nest")` report the worker
  bundle's version there instead of `0+unknown`. No copy per call and no new
  worker protocol: it takes effect once the Controller delivers the new bundle.
- **A Git-pinned `nest` no longer needs Git on the HPC (#375).** The environment
  build skips the Nest distribution a project's `uv.lock` pins, under either name
  (`uv sync --no-install-package nest --no-install-package cerulean-nest`, still
  installing its dependencies), so a project
  made as the Main quickstart says builds with a runtime image that has no Git.
  The worker supplies its own `nest` to the call instead, first on `sys.path`:
  user code importing `nest` gets the worker's version. When the lock pins `nest`,
  the worker first checks that the environment meets that `nest`'s requirements
  and otherwise fails the call before it runs with
  `nest.errors.SuppliedNestRequirementsError`, naming each unmet requirement (a
  lock made for an older `nest`). Worker protocol 6
  (`nest.outcome.SUPPLIED_NEST_PROTOCOL`); the Controller requires nothing new.
  Another Git dependency still needs Git, and the build's error now names it. A
  legacy `project/` checkout needs `scripts/*.sbatch` and its Nest code updated
  together.
- **Environment builds can hardlink packages from the uv cache** (opt-in). Set
  `NEST_SLURM_ENV_LINK_MODE=hardlink` (or `NEST_PLATFORM_<ID>_ENV_LINK_MODE`) to
  store each package once instead of twice, after verifying it on the Platform's
  filesystem. The default, `copy`, is the earlier behavior, and existing
  environments are not rebuilt. Hardlinked files are read-only, so a function that
  edits an installed package's file in place gets `PermissionError`. Setting `copy`
  again converts hardlinked environments in place on their next call. Before rolling
  back, convert them and remove the setting, which an older Controller refuses. The
  build log reports each environment's size
  ([Environment disk use](https://docs.cerulean.works/nest/main/guide/deploy#environment-disk-use))
  (#322).
- **The environment build finds Apptainer through a Platform setting (#376).**
  `NEST_SLURM_ENV_BUILD_APPTAINER` (or `NEST_PLATFORM_<ID>_ENV_BUILD_APPTAINER`)
  names the `apptainer` the build runs, an absolute path or a command on the
  build job's `PATH` (default `apptainer`, the earlier behavior). A build on a node
  without it now fails before `uv sync` with
  `apptainer not found on <node> (looked for '<value>')` and a hint naming this
  setting and `ENV_BUILD_PARTITION`, instead of `apptainer: command not found` and
  `uv sync failed with exit status 127`. Older Controllers refuse
  `NEST_PLATFORM_<ID>_ENV_BUILD_APPTAINER`; remove it before rolling back. See
  [Apptainer on the build nodes](https://docs.cerulean.works/nest/main/guide/deploy#apptainer-on-the-build-nodes).
- `NEST_PLATFORM_<ID>_ENV_BUILD_EXCLUDE` (and the `NEST_SLURM_` form) passes a Slurm
  node list to the environment build job as `--exclude`, and `ENV_BUILD_CONSTRAINT` a
  feature expression as `--constraint`, so a build can avoid nodes without Apptainer.
  Both are validated at startup, apply to the build only, and show in the Platform's
  diagnostics. A build failing with `apptainer not found on <node>` now logs the node
  and suggests the exclude setting (#403).
- `NEST_PLATFORM_<ID>_WORKER_EXCLUDE` (and the `NEST_SLURM_` form) passes a Slurm node
  list to every worker job as `--exclude`, so workers can avoid nodes without Apptainer
  as builds do with `ENV_BUILD_EXCLUDE`. Validated at startup, worker jobs only, shown in
  the Platform's diagnostics; users' options cannot change it. A worker exiting 127 on a
  node logs that node and suggests the setting (#410). Older Controllers refuse
  `NEST_PLATFORM_<ID>_WORKER_EXCLUDE`; remove it before rolling back.
- **A failed job's error names pending reasons only when it never started
  (#376).** A build or worker that started and then failed or timed out no longer
  ends its error with `Pending reasons seen: …`, which pointed at the queue
  instead of the build's own error. A job that never left the queue (a queue
  timeout, or a cancellation while pending) keeps them.
- **CPU-only calls and the CPU partition (#315).** A CPU-only call (`gpu=0`,
  such as the Quickstart's `@nest.remote(cpu=1)`) used to hold the worker
  script's default GPU and `MEMORY_PER_GPU` of memory on the default partition.
  Three new optional Platform settings (`NEST_SLURM_*` or
  `NEST_PLATFORM_<ID>_*`):
  - `CPU_PARTITION`: the default partition or one listed in `PARTITIONS`. CPU-only
    calls that name no partition run there with `--gpus-per-node=0`, holding and
    charged no GPU; every Project may use it for CPU-only calls (no
    `allow-partition` needed). A non-default CPU partition needs the Execution
    Registry.
  - `MEMORY_PER_CPU` (also per partition, `PARTITION_<KEY>_MEMORY_PER_CPU`):
    CPU-only calls without `memory=` ask for their CPUs times it per node.
  - `CPU_ONLY_ON_GPU_PARTITION`: `hold_gpu` (default) keeps the earlier behavior
    for a CPU-only call off the CPU partition; `refuse` refuses it with
    `FAILED_PRECONDITION` (`cpu_only_on_gpu_partition`).

  The attempt records what a CPU-only call holds (option `cpu_only`), and the
  admission audit carries `cpu_only` and `partition_origin=cpu_partition`. No
  migration, protobuf or worker protocol change.

  **Upgrade notes.** With none of the three set, nothing changes: CPU-only calls
  still hold one GPU (reserved, counted against GPU limits and per-type caps, and
  charged by Slurm) and `MEMORY_PER_GPU` (one GPU's worth) of memory, and the
  Controller now logs a startup warning saying so. To stop that, list a CPU
  partition the Projects' Slurm accounts may use and set, for example,
  `NEST_SLURM_PARTITIONS=cpu`, `NEST_SLURM_CPU_PARTITION=cpu`,
  `NEST_SLURM_PARTITION_CPU_CPUS_PER_NODE`, `NEST_SLURM_PARTITION_CPU_MEMORY_PER_CPU`
  and `NEST_SLURM_PARTITION_CPU_MAX_TIME` from `scontrol show partition`; then
  consider `NEST_SLURM_CPU_ONLY_ON_GPU_PARTITION=refuse` so CPU-only work never
  holds a GPU. Verify with one small approved job that the site accepts
  `--gpus-per-node=0` there (`ReqTRES` without `gres/gpu`). Rollback: unset the
  settings (or deploy the previous Controller); nothing is stored that an older
  Controller cannot read.
- **Unknown submissions are matched from `sacct` (#314).** For a
  `submission_unknown` attempt (its `sbatch` SSH call timed out), the Controller
  now records the job when exactly one job in Slurm accounting carries the
  attempt's Nest identifier and nothing else mentions the execution. Anything
  else, including no job at all, stays `unknown` for an operator: absence is
  never taken as proof that nothing was submitted. Read-only on the cluster (one
  bounded `sacct` search per attempt), audited as `execution.reconciled` with
  `via: automatic` and allowlisted evidence only; `NEST_SUBMISSION_RECONCILE=false`
  turns it off. `nest-db execution reconcile` stays the override and now records
  `via: manual`. Every attempt's `sbatch` now also carries
  `--comment=nest-attempt:<execution ID>:<attempt number>`; a site whose
  `job_submit` plugin rejects or rewrites `--comment` should check this before
  upgrading
  ([Reconcile an unknown attempt](https://docs.cerulean.works/nest/main/guide/execution-registry#reconcile-an-unknown-attempt)).
- **Abandoned admissions are settled (#349).** A `pending` execution with no
  attempt (its admission was refused, or stopped before recording one) used to
  stay `pending` for good. The recovery sweep now settles it `failed` with
  `error_kind` `admission_abandoned` and `finished_at` once it has been unchanged
  for `NEST_ADMISSION_ABANDON_AFTER` (default 24 hours, 1 hour to 30 days), and
  audits each as `execution.settled` in the same transaction. It never touches an execution with an
  attempt and deletes nothing; a later repeat with the same idempotency key still
  starts its first attempt (back to `active`, `finished_at` and error kind
  cleared, audited as `execution.revived`). **Migration `0042_abandoned_admission`** adds
  `executions.error_kind` and allows exactly this transition (no existing row
  changes). The first sweep after the upgrade settles the backlog, 100 per sweep
  ([Executions with no attempt](https://docs.cerulean.works/nest/main/guide/execution-registry#executions-with-no-attempt)).
- **Public gateway address clash (#111).** The Controller's dynamic `grpc-origin`
  address could be the gateway's fixed one (default `.2`), and the gateway then
  failed to start. New optional `NEST_GRPC_ORIGIN_IP_RANGE` keeps dynamic
  addresses inside a range you choose; `preflight` warns when the gateway's
  address is unreserved and fails when another container holds it, and
  `gateway-runtime` names the holder. Upgrading changes nothing: the default is
  empty and no address changes. Setting it on an existing deployment recreates
  `grpc-origin`
  ([Keep the gateway's address free](https://docs.cerulean.works/nest/main/guide/deployment-recovery#keep-the-gateways-address-free)).
- **Migration `0037_invitation_budget`** adds the `project_invitation_resends`
  table and an index on `project_email_invitations` (additive; no existing row
  changes; invitation writes wait while the index builds). Run `nest-db upgrade`
  before deploying a Controller with it. Resending an invitation now counts against
  the 200-an-hour invitation limit and is refused with `429 rate_limited` past it
  (#226, #227).
- **Migration `0032_attempt_environment_builds`** adds the
  `attempt_environment_builds` table (additive; no existing row changes). Run
  `nest-db upgrade` before deploying a Controller with it (#288).

- **Worker protocol 5** (`scripts/worker.sbatch`). Controllers with a worker
  bundle deliver it themselves. A Platform on the legacy `project/` checkout
  must update the script and the Nest code together; until then its runs keep
  their output only in the worker job log, which Project members can no longer
  read (#287).
- The Controller image is unchanged in behavior and no longer contains pytest.
  The `smoke (controller)` CI job installs the locked `test` group, hash-checked,
  outside the image's environment to run the test suite (#264).
- **`GetExecution` now reports `stage`** for a `PREPARING` execution, as
  `ListExecutions` already does: `preparing`, `environment_build`, `staging` or
  `submitting`. The field is additive (`ExecutionStatus.stage = 23`). Older SDKs
  ignore it, and newer SDKs show "Preparing" when an older Controller leaves it
  empty (#289).
- A waiting call from this SDK adds `GetExecution` polls until its job runs:
  every 5 s after a phase change, backing off to every 30 s, and at most one every
  5 s per client process. They count against `NEST_GRPC_RATE_LIMIT_PER_USER`/`_PER_PEER`.
  While the job is queued, each poll is one Slurm status query through the
  Controller (#289).
