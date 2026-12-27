# Deploy a Slurm Controller

This page is for hosts who operate a Nest Controller. It covers the requirements,
a minimal native configuration, the HPC work directory every deployment needs, and
how to verify the deployment.

For a container deployment, start with [Deploy on Dokploy from environment
variables](dokploy) or [Deploy with Docker Compose](docker-compose). The one-time
HPC Platform setup described below is required for every method. After it, a
Controller deploy alone upgrades the HPC side: the Controller delivers its own
worker code to the cluster (see [Worker bundle](#worker-bundle)).

A shared Controller also needs PostgreSQL ([Store Controller records in
PostgreSQL](database)) and Google sign-in ([Sign in with Google](authentication)):
with `NEST_DATABASE_URL` set it authenticates every call
(`NEST_CONTROLLER_AUTH=session`) and admits Slurm submissions through the
[Execution Registry](execution-registry). The example below without a database is
the unauthenticated mode; restrict it to trusted networks.

## Requirements

- Python 3.14+
- Access to the target HPC Login Node via SSH
- A configured Slurm backend
- Apptainer, or SingularityCE 4 or later (see
  [Container program](configuration#container-program-apptainer-or-singularityce)),
  on the HPC nodes, and the Nest runtime image (see
  [One-time Platform setup](#one-time-platform-setup))

## Configuration

Example:

```bash
export NEST_EXECUTOR="slurm"
export NEST_CONTROLLER_BIND="$(tailscale ip -4):50051"

export NEST_SLURM_HOST="<ssh-host>"
export NEST_SLURM_ACCOUNT="<slurm-account>"
export NEST_SLURM_PARTITION="h200_256gpu"
export NEST_SLURM_WORKDIR="/home/your-user/nest"
```

Start the Controller:

```bash
uv run python -m nest.controller
```

The Controller image sets `NEST_WORKER_BUNDLE` to the worker bundle it carries.
A Controller run from a source checkout, as above, has no bundle unless you build
one and point `NEST_WORKER_BUNDLE` at it (see [Worker bundle](#worker-bundle));
without one, jobs run a legacy `project/` checkout on the cluster.

The image also records the commit it was built from, and its entrypoint sets
`NEST_BUILD_REVISION` to it, so the Console's *Connect* page installs the SDK of
that exact commit ([Connect to a Project](console#connect-to-a-project)). The
build reads the commit from the checkout's `.git` metadata (`HEAD` and its refs
only; see `docker/build-revision.sh`), which a Compose or Dokploy build of a Git
checkout has. A build context without it, such as a source archive or a `git
worktree`, records nothing unless you pass `--build-arg NEST_BUILD_REVISION=<full
commit>`; the Console then installs the development build and says so. Check the
recorded value with `docker compose exec controller cat /opt/nest/REVISION`. A
Controller run from a source checkout can set `NEST_BUILD_REVISION` itself; in the
image, the recorded commit wins over the environment, so a stale setting cannot
pin another commit.

When that commit is exactly a release tag (`v*`), the image also records the tag
(`/opt/nest/RELEASE_TAG`, read from the checkout's tag refs by
`docker/build-tag.sh`, or from `--build-arg NEST_BUILD_TAG=<tag>`), and the
entrypoint sets `NEST_BUILD_TAG`. The Console then defaults its install ref to it
unless `NEST_CONSOLE_INSTALL_REF` or `install_ref` is set. Untagged builds record
nothing and keep `main`. The same commit built before and after it is tagged
therefore gives different images. With `NEST_BUILD_CHANNEL=release` (a Compose build
argument, `main` by default; the Release deployment sets it once), the Console
instead defaults to `v` plus the package version, which is the tag because the
`release` branch only receives tagged trees; a `.dev`, local or post version logs a
warning and keeps the commit pin.

The Controller listens on the configured network address.

The same settings can instead live in a configuration file, `/etc/nest/nest.toml`
or the file `NEST_CONFIG_FILE` names; see
[Move to a configuration file](#move-to-a-configuration-file).

The Tailscale binding example requires a locally configured Tailscale network interface.

With a database and session authentication, a plaintext Tailnet listener also
needs `NEST_CONTROLLER_ALLOW_PLAINTEXT=true`, and the operator's UNIX user
(`NEST_SLURM_SSH_USER`). `NEST_SLURM_ACCOUNT` is then charged only if it is
registered and linked in the [Slurm Account Registry](slurm-accounts); see
[Onboard a Project](project-onboarding).


## HPC Work Directory

Nest uses `NEST_SLURM_WORKDIR` to configure the working directory on the HPC cluster.

```bash
export NEST_SLURM_WORKDIR="/home/your-user/nest"
```

The path must be absolute and accessible from both the HPC Login Node and Compute Nodes.

Nest uses the following directory structure:

```text
nest/
├── images/
│   └── uv-python314.sif        # the runtime image (operator)
├── releases/                   # worker bundles (the Controller)
│   ├── .lock
│   ├── .used/
│   └── <bundle ID>/
│       ├── SHA256SUMS
│       ├── bundle.json
│       ├── platform
│       ├── scripts/
│       └── site/
├── environments/               # cached user environments (jobs)
├── jobs/                       # execution inputs and outputs (the Controller)
├── home/                       # the containers' home directory (jobs)
└── cache/                      # the containers' uv and XDG caches (jobs)
```

Directory purposes:

- `images/`: Apptainer images used for remote execution.
- `releases/`: The Nest code and Slurm scripts jobs run, one directory per
  worker bundle. The Controller creates and maintains it; never edit it.
- `environments/`: Cached Python environments for user projects.
- `jobs/`: Execution inputs, outputs, and temporary files.
- `home/` and `cache/`: The containers' home directory and this deployment's uv and
  XDG caches. The Slurm scripts create them.

`images/uv-python314.sif` is built from the `hpc-runtime` target of the repository's
`Dockerfile`, which adds Git, CA certificates and the OpenSSH client so that
`uv.lock` files with Git dependencies install. See
[Build and roll out the HPC runtime image](runtime-image).

The Controller passes the configured working directory to Slurm jobs. Inside Apptainer, this directory is mounted at `/workspace`.

### Environment disk use

An environment's size is mostly the unpacked size of its dependencies. The uv cache
under `cache/uv` also keeps every package a build installed. The default,
`ENV_LINK_MODE=copy`, gives each environment its own copy. Opting in to
`ENV_LINK_MODE=hardlink` ([Environment build](configuration#environment-build))
lets the two share the same files:

| Link mode | First environment with a package | Each further environment with the same package |
| --- | --- | --- |
| `copy` (default), or a filesystem without hardlinks | About twice its unpacked size | About its unpacked size again |
| `hardlink` | About once its unpacked size, for cache and environment together | Almost nothing for that package |

A PyTorch environment with CUDA wheels takes about 5 GiB, so about 10 GiB with
copies. Each runtime image has its own environments (`runtimes/<runtime ID>`).

Each successful build writes the size to its log (`env-<job ID>.out` in the work
directory):

```text
Environment size: venv 5300.0 MiB, 5290.0 MiB of it hardlinked
```

Almost nothing hardlinked, with `ENV_LINK_MODE=hardlink`, means the filesystem
refused the links and uv copied; its warning is earlier in the log. For the current
total, measure both directories in one command, which counts a shared file once:

```bash
du -sh "$NEST_SLURM_WORKDIR"/cache/uv "$NEST_SLURM_WORKDIR"/environments
```

**Before relying on `hardlink`.** The cache and environments must be on one
filesystem that supports hardlinks, which they are when both are under the work
directory on an ordinary shared filesystem. Verify it there: set the mode, build one
environment, and check that the size line reports most of it hardlinked and that a
second call is a cache hit.

**Shared files are read-only.** Writing into a hardlinked file would change the
cache and every environment that holds it, so the build removes write permission
from those files. A function that edits an installed package's file in place gets
`PermissionError`; creating, replacing and deleting files still works. This stops
accidents, not intent: jobs run as the Controller's Slurm account, which can restore
the permission and can write the cache itself, as before
(see [Security](security)).

**Changing back to copies.** With `ENV_LINK_MODE=copy` or unset, the next call that uses a
hardlinked environment submits a build job that replaces its shared files with
writable copies. It keeps the environment ID, downloads nothing, and replaces each
file atomically, so running jobs are not disturbed. Switching to `hardlink` does
not convert existing environments.

**Rolling back the Controller.** An older Controller does not convert, and uses
hardlinked environments as they are, read-only. To roll back with private, writable
copies, first set `ENV_LINK_MODE=copy` (or unset it). Then either run one call per
environment, or convert them all on the cluster. The second way takes no build lock,
so do it only while the deployment has no queued or running jobs:

```bash
find "$NEST_SLURM_WORKDIR"/environments -path '*/.venv/*' -type f -links +1 -exec sh -c '
  set -e
  copy=
  trap "rm -f -- \"\$copy\"" EXIT
  trap "exit 1" HUP INT TERM
  for file; do
    copy=$(mktemp "${file%/*}/.nest-unshare.XXXXXXXX")
    cp -p -- "$file" "$copy"
    chmod u+w "$copy"
    mv -f -- "$copy" "$file"
  done' sh {} +
# Files whose cache entry was already removed are no longer shared, but still read-only.
find "$NEST_SLURM_WORKDIR"/environments -path '*/.venv/*' -type f ! -perm -u+w \
  -exec chmod u+w {} +
```

If a command fails, for example for lack of space, run both again. Then remove the
`ENV_LINK_MODE` setting and deploy the older Controller. The `nest-venv-files:
shared` line left in a converted runtime's `.ready` needs no edit: an older
Controller ignores it, and this one removes it at the next call.

**Reclaiming space.** Clearing the uv cache does not damage existing environments:
removing a hardlinked file from the cache leaves it in each environment. It frees
only what no environment holds, which in `copy` mode is the whole cache. The next
build that needs a removed package downloads it again. While no environment build is
queued or running, on a node with Apptainer (or SingularityCE: `singularity exec
--no-oci` with the same options):

```bash
apptainer exec --cleanenv --home "$NEST_SLURM_WORKDIR/home" \
  --env UV_CACHE_DIR=/workspace/cache/uv --bind "$NEST_SLURM_WORKDIR:/workspace" \
  "$NEST_SLURM_WORKDIR/images/uv-python314.sif" uv cache clean
```

Environments built with copies keep them until they are rebuilt; clearing the cache
reclaims the cache's copy. Nest never removes the
cache or an environment on its own.

Most of the space in `hardlink` mode is held by environments. An operator can delete
`environments/<environment ID>` directories that are no longer wanted, while the
deployment has no queued or running jobs; the next call that needs one rebuilds it.
Clear the cache afterwards to free what only the deleted environments held.

### Container isolation

Nest's containers do not see the host home directory of the account that submits
the jobs. Every container the Slurm scripts start (with `apptainer exec`, or
`singularity exec --no-oci` on a Platform whose `CONTAINER_EXECUTABLE` is
SingularityCE) passes `--home` with the
deployment's `home/` directory, and sets `UV_CACHE_DIR` to `/workspace/cache/uv` and
`XDG_CACHE_HOME` to `/workspace/cache`. Code in a worker can therefore reach only
its own deployment's work directory, plus whatever the site's Apptainer (or
SingularityCE) configuration binds by default.

- Each deployment keeps its own uv cache under its work directory. The first jobs
  after this change, and after a new work directory is set up, start with a cold
  cache and take longer.
- Python environments built before this change may use a uv-managed Python from
  the host home directory, which containers no longer see. On the first call that
  uses each such environment, the Controller submits an environment build job. That
  job keeps the environment if its Python still runs in the container, and rebuilds
  it otherwise. No manual cleanup is needed.
- **Rollout.** With a [worker bundle](#worker-bundle) (the Controller image), the
  scripts that build runtimes come with the Controller, so there is no order to
  follow. A Controller without one runs the legacy `project/` checkout: update the
  checkout first, then the Controller. A Controller updated first rejects every
  runtime an older checkout builds (`Environment build completed but cache is not
  ready`); updating the checkout fixes it, and no runtime needs to be removed.
- Give each deployment, and each Platform of a deployment, its own
  `NEST_SLURM_WORKDIR` (or `NEST_PLATFORM_<ID>_WORKDIR`). Never place one inside
  another deployment's work directory: its containers would see that deployment's
  files.
- The scripts rely on the site allowing `--home` with a custom directory
  (`user bind control = yes` in `apptainer.conf`, the default).

Changing `NEST_SLURM_WORKDIR` does not automatically migrate existing files or deploy the runtime image to the new location.

Users do not need to configure this directory. It is managed entirely by the host.

### One-time Platform setup

Once per Platform (each deployment's work directory), on the login node:

1. Create the work directory, readable and writable only by the Controller's
   Slurm account, on a filesystem the compute nodes mount at the same path:

   ```bash
   mkdir -p -m 700 "$NEST_SLURM_WORKDIR"/{images,jobs,environments}
   ```

2. Install the runtime image at `images/uv-python314.sif`; see
   [Build and roll out the HPC runtime image](runtime-image).
3. Give the Controller noninteractive SSH access to the login node as that
   account (see [SSH modes](configuration#ssh-modes)).

Nothing else is installed on the cluster: no Nest checkout, and no access to
GitHub or PyPI for Nest's own code. User environments still resolve their own
dependencies as before.

### Apptainer on the build nodes

This section says `apptainer`; on a Platform whose `CONTAINER_EXECUTABLE` is
`singularity` (see
[Container program](configuration#container-program-apptainer-or-singularityce))
read `singularity`, and the messages name it.

The environment build is a batch job: it runs without a login shell, so it sees
neither the login node's shell profile nor a `module load` done there. On a site
where `apptainer` is on `PATH` only after one of those, or where some nodes of
the build's partition lack it, a build fails with
`apptainer not found on <node> (looked for 'apptainer')` before `uv sync` runs.
The build log shows that line and the settings below to Platform administrators
(the Console's run page and `GetExecution`) and in the Controller log. When Slurm
accounting reports the build's exit status 4, the Controller attributes the failure
to the operator, and a Project member is told only that the environment build failed
for an operator-side reason, with the execution ID to send to the operator. Without
that exit status (accounting unavailable, for example) the failure is not attributed,
but members still never see the build log's lines that name a node or a Platform
setting. A failing `uv sync`, or a lockfile with Git dependencies on an image without
`git`, still shows the caller its own output.

Fix it with one of these Platform settings (see
[Environment build](configuration#environment-build)):

- `CONTAINER_EXECUTABLE` (`NEST_SLURM_CONTAINER_EXECUTABLE` or
  `NEST_PLATFORM_<ID>_CONTAINER_EXECUTABLE`): the absolute path of the container
  program on the compute nodes, for every job of the Platform. Or
  `ENV_BUILD_APPTAINER` (`NEST_SLURM_ENV_BUILD_APPTAINER` or
  `NEST_PLATFORM_<ID>_ENV_BUILD_APPTAINER`) for environment builds only; it
  overrides `CONTAINER_EXECUTABLE` there. Find it on a compute node, for example
  `srun --partition=<partition> --pty bash -lc 'command -v apptainer'` (with the
  site's `module load` first where needed), and check that it is the same on every
  node of the partition.
- `ENV_BUILD_PARTITION`: a partition whose nodes all have `apptainer` on the
  batch job's `PATH`, when only some partitions do.
- `ENV_BUILD_EXCLUDE` (`NEST_SLURM_ENV_BUILD_EXCLUDE` or
  `NEST_PLATFORM_<ID>_ENV_BUILD_EXCLUDE`): a Slurm node list, such as
  `gpu[01-04]`, that the build job never runs on, when every usable partition has
  some nodes without `apptainer`. The Controller logs the node of each
  `apptainer not found on <node>` failure, and the error suggests this setting.
  `ENV_BUILD_CONSTRAINT` (`--constraint`) instead requires a node feature that
  the good nodes share.

`ENV_BUILD_APPTAINER`, `ENV_BUILD_EXCLUDE` and `ENV_BUILD_CONSTRAINT` apply to the
environment build only. The worker job (`scripts/worker.sbatch`) runs the Platform's
`CONTAINER_EXECUTABLE` (`apptainer` from the batch job's `PATH` by default), so every
node a call's worker may land on also needs it; a node without it fails the call with
`apptainer not found on <node> (looked for '<CONTAINER_EXECUTABLE>')` and a hint naming
the setting (exit 127) in the job log.

`WORKER_EXCLUDE` (`NEST_SLURM_WORKER_EXCLUDE` or `NEST_PLATFORM_<ID>_WORKER_EXCLUDE`)
keeps worker jobs off such nodes: a Slurm node list passed to every worker `sbatch` as
`--exclude`, and to nothing else. Set it alongside `ENV_BUILD_EXCLUDE` when the same
nodes are bad for both. Users cannot add to or override it. When a worker job ends with
exit code 127 on a single node that `WORKER_EXCLUDE` does not already list, the
Controller logs that node and suggests adding it. Exit 127 means only that a command was
not found, not necessarily `apptainer`, so check the job log before excluding a node.

| Setting | Environment build | Worker job |
| --- | --- | --- |
| `ENV_BUILD_EXCLUDE` | `--exclude` | not applied |
| `ENV_BUILD_CONSTRAINT` | `--constraint` | not applied |
| `WORKER_EXCLUDE` | not applied | `--exclude` |
| `CONTAINER_EXECUTABLE` | when `ENV_BUILD_APPTAINER` is unset | the program it runs |
| `ENV_BUILD_APPTAINER` | the program it runs | not applied |

### A node that can't run builds

A build that fails with exit status 9 and `this node can't run builds: <reason> on <node>`
didn't fail because of its packages. As for a missing `apptainer`, the Controller
attributes it to the operator when Slurm accounting reports that status, suggests
`ENV_BUILD_EXCLUDE`, and tells a Project member only that the build failed for an
operator-side reason. The reason is one of these:

| Reason | What to check on the node |
| --- | --- |
| `the work directory is missing` | Is the filesystem with the Platform's work directory mounted? |
| `the container program is neither Apptainer nor SingularityCE 4 or later` | `<program> --version` |
| `a step before the build failed` | Can the job's user read the runtime image, write to the work directory and lock files there? The build log has the failing command's own error. |
| `the container doesn't start` | Only with a wheel store. Run `scripts/apptainer-smoke.sbatch` there. The script gives the container 60 seconds to start. |

### Worker bundle

The Controller image carries a *worker bundle* for its own version, at
`/opt/nest/worker-bundle` (`NEST_WORKER_BUNDLE`): the Slurm scripts the Controller
submits, and `nest` with its locked runtime dependencies, installed for the
compute nodes' machine and the runtime image's Python. `SHA256SUMS` lists every
file; the bundle ID is the sha256 of `SHA256SUMS`. It holds nothing specific to a
Platform: Platforms with different settings, such as `CONTAINER_EXECUTABLE`, run the
same bundle, and a new Controller version stages its new bundle once per Platform.

- **Staging.** At startup, and before its first submission if that did not
  succeed, the Controller checks `releases/<bundle ID>/` over its SSH connection.
  If it is absent, it uploads the bundle into `releases/.incoming-<bundle ID>.*`
  under an `flock` on `releases/.lock`, verifies every checksum and the ID on the
  cluster, makes the files read-only and renames the directory into place. An
  interrupted upload is never used, and the next staging removes it. Concurrent
  Controllers that share a work directory serialize on the lock; deployments with
  separate work directories (Main and Release) never touch each other's bundles,
  even when they share the account.
- **Integrity.** A directory named for the bundle that does not match its
  checksums, has unlisted files or symlinks, or anything world-writable, is
  refused: submissions fail with `FAILED_PRECONDITION`
  (`worker_bundle_unavailable`) before anything is staged or submitted, and the
  Controller does not replace it. Inspect it, remove it, and the Controller stages
  a fresh copy before the next submission. Before `sbatch`, the Controller checks the
  script it submits against the sealed checksums (see *Submission lease*); the job
  then verifies the whole bundle again before running any of its code, and refuses one for another machine
  (`platform`).
- **Pinning.** Jobs are submitted from `releases/<bundle ID>/scripts/` with the
  bundle ID as an argument, and run `python -m nest.worker` from
  `releases/<bundle ID>/site` in the runtime image. A job queued before a new
  Controller rolls out keeps its bundle, so old and new versions run side by
  side, and there is no rollout order between the cluster and the Controller.
- **Environments.** User environments are keyed by their `pyproject.toml` and
  `uv.lock` and by the runtime image (`environments/<environment ID>/runtimes/<runtime
  ID>`), not by the bundle: a new bundle never rebuilds them.
- **Garbage collection.** After staging, the Controller records the bundle's use
  in `releases/.used/` and removes bundles other than the current one and the
  three most recently used before it, unless `squeue` shows a queued or running job
  of the account whose script is in that bundle. If `squeue` fails, nothing is
  removed. A rollback to one of the kept versions reuses its bundle without an
  upload.
- **Submission lease.** Every submission holds a shared `flock` on
  `releases/.lock` until `sbatch` returns (the remote shell keeps it even if the
  SSH client times out). Under it, before `sbatch`, it checks that the bundle
  directory exists, that `SHA256SUMS` still hashes to the bundle ID and that the
  script to submit matches its checksum, and marks the bundle used. Garbage
  collection takes the lock exclusively across its queue snapshot and deletions,
  so a job is either already queued, and its bundle kept, or stopped before
  `sbatch`. A bundle that is gone is staged again and the call submitted; a script
  that was changed is refused like any other mismatch, so Slurm only ever runs a
  verified script. If another Controller holds the lock for longer than half of
  `NEST_SSH_TIMEOUT` (at most 30 seconds), the call fails as a plain
  infrastructure error, never as an unknown submission.
- **Timeouts.** An upload may take up to 600 seconds (or `NEST_SSH_TIMEOUT`, if
  longer); the Controller logs its size and duration. After an upload fails, submissions
  fail at once with the same error for 60 seconds instead of each waiting for its
  own upload, then try again.

Check a Platform's copy from where the Controller runs, for example
`docker compose exec controller python -m nest.worker_bundle status`. It prints the
bundle ID, its directory and its state: `staged` (verified), `absent` (staged at
the next startup or submission; `status --stage` stages it now), `mismatch`
(refused, with what to do), or `legacy` (no bundle set). Started as root, as
`docker compose exec` does, the command runs itself as the Controller's `nest`
user, so it uses the same SSH configuration (for example the `hpc` alias from
`NEST_SSH_CONFIG`) and Platform settings as the Controller. The Controller logs
`Worker bundle ready` with the ID once staged.

A bundle is built with `scripts/build-worker-bundle.sh OUTPUT_DIR`, which the
Controller image runs at build time for `NEST_WORKER_MACHINE` (default `x86_64`;
pass `--build-arg NEST_WORKER_MACHINE=aarch64` for ARM compute nodes). The
bundle's Python must match the runtime image's (3.14).

The build also precompiles `site/` into `unchecked-hash` `.pyc` files (`seal
--compile`), listed in `SHA256SUMS` and covered by verification like every other
file. Jobs keep `PYTHONDONTWRITEBYTECODE=1`, so nothing is written at run time, yet
`nest` and its dependencies are no longer recompiled from source in every
container. The bytecode only fits the interpreter that wrote it, so sealing fails
unless the Python running it is the runtime image's (`NEST_WORKER_PYTHON`). The
check compares the interpreter's cache tag (`cpython-314`), which names only the
major and minor version: the bytecode format can change between pre-releases, so
build the bundle with the same Python build as the runtime image, as the
Controller image does. Python rejects a `.pyc` whose magic number does not match
and compiles the source instead (without writing), so a mismatch costs start-up
time, not correctness.

### Worker start-up cost on contended nodes

A worker starts two or three containers (environment preparation and the user
call), and each one starts Apptainer and imports `nest` and its dependencies.
On a healthy node that costs about a second or two; the bundle's bytecode removes
roughly a fifth of the import time. On a node whose CPU is throttled or shared
with other jobs, the same steps can be an order of magnitude slower: a bare
`apptainer exec ... true` that takes about 0.1 s elsewhere can take a second or
more, and `import nest` about ten times longer. Jobs run with `--cpus-per-task=1`
by default, so they get a single core's share and feel this most; request more
CPUs (`cpu=`) if start-up matters, and note that it does not help when the node
itself is oversubscribed.

To tell a slow node from a slow bundle, compare the worker log's timestamps
between consecutive start-up lines (the batch script's first line, the end of
environment preparation, the start of the call) for jobs on different nodes. Gaps
that are long on one node and short on the others, with the same bundle ID and
image, point to the node; gaps that are long everywhere point to the bundle or the
image. Report a slow node to the site rather than changing Nest.

### Migrating from a Nest checkout

Before worker bundles, each Platform needed an operator-maintained checkout at
`NEST_SLURM_WORKDIR/project`, updated to the Controller's commit before each
deploy. A Controller with a worker bundle never reads it: after the upgrade, and
once no job submitted by an older Controller is queued or running
(`squeue --me`), remove it:

```bash
rm -rf "$NEST_SLURM_WORKDIR/project"
```

A Controller without `NEST_WORKER_BUNDLE` (a source checkout) still submits
`project/scripts/worker.sbatch` and logs a warning at startup. Rolling back to a
Controller release from before worker bundles needs that checkout again.

## Move to a configuration file

The Controller reads its non-secret settings from `nest.toml`
([Controller configuration file](controller-config-file)). Environment-only
deployments keep working unchanged: with no file at `/etc/nest/nest.toml` and no
`NEST_CONFIG_FILE`, the Controller reads only its environment, and logs a
deprecation warning naming each variable the file could hold. To move:

1. Run `nest-controller config show` where the Controller runs (for example
   `docker compose exec controller nest-controller config show`). It lists every
   setting that is set, with its file key; secrets are redacted.
2. Write those keys into `nest.toml`, starting from `nest.toml.example`. Leave
   secrets out (the database password, Google client secret, SMTP password, private
   keys and inline certificates): they stay in the environment, or in files the
   `*_file` keys name. Replace `NEST_PLATFORMS`, `NEST_PLATFORM_<ID>_*` and
   `NEST_PLATFORMS_ENV` with `[[platforms]]` tables.
3. Check the candidate before anything restarts, in the running Controller
   container, with the variables it replaces treated as unset. That container must
   already run a release with the configuration file: upgrade first, unchanged and
   environment-only, then migrate in a separate change. The old and new
   Platform forms cannot both be set (`NEST_PLATFORMS_ENV` together with
   `[[platforms]]` is refused), so a check that leaves them set fails even for a
   correct file. With Compose and Dokploy, pass the candidate as `NEST_CONFIG_TOML`
   and blank each moved variable; an empty value means unset:

   ```bash
   docker compose exec -T \
     -e NEST_CONFIG_TOML="$(cat nest.toml)" \
     -e NEST_PLATFORMS_ENV= -e NEST_GRPC_MAX_WORKERS= \
     controller nest-controller config check
   ```

   On Dokploy, run it from the deployment's terminal (or the host with the Compose
   project's `-p` name), with the candidate in a local `nest.toml`. Where the
   candidate is a file the container can read, use
   `nest-controller config check --file <path> --unset NEST_PLATFORMS_ENV --unset ...`
   instead. Fix every problem it reports (exit status 2) before going on.
4. Put the file where the Controller reads it. With Dokploy, paste the whole file
   into the **Environment** panel as `NEST_CONFIG_TOML`, with real line breaks or,
   like `NEST_PLATFORMS_ENV`, as one single-quoted line with `\n` between lines;
   `compose.dokploy.yaml` passes it to the Controller and `migrate`. Elsewhere,
   mount or copy it to `/etc/nest/nest.toml`, or set `NEST_CONFIG_FILE` to its
   absolute path.
5. In the same change, remove each moved variable from the environment, the same
   ones you blanked in step 3. A variable left set (and not empty) still overrides
   the file's key; the startup log names every such override. Some variables are
   always set by the image or the Compose files, such as `NEST_CONTROLLER_BIND`,
   `NEST_WORKER_BUNDLE` and `NEST_EXECUTOR`; those stay in the environment and in
   the warning (see [Precedence](controller-config-file#precedence)).
   `scripts/nest-deploy-doctor.py preflight` reads the same file, through the same
   loader and precedence, when `NEST_CONFIG_TOML` is set in the deployment's `.env` or
   the shell, or `NEST_CONFIG_FILE` in the shell (a candidate path; Compose does not
   pass it from `.env`) (it does not read `/etc/nest/nest.toml`, which
   lives in the container). A check that skips for a missing setting names both
   the file key and the variable, and an invalid file fails with the messages of
   `nest-controller config check` (including the Controller's value checks on the file's
   keys; paths inside the Controller container are not checked). It resolves a
   running peer's inline `NEST_CONFIG_TOML` the same way, and treats a peer that
   names `NEST_CONFIG_FILE`, or has a file mounted at `/etc/nest/nest.toml`, as not comparable (WARN). Run it from a checkout, or with Nest installed.
6. Restart (in Dokploy, **Deploy**) and confirm the startup log line
   `Controller configuration file NEST_CONFIG_TOML (inline)` (Dokploy) or
   `Controller configuration file /etc/nest/nest.toml` (a file), then
   `nest-controller config show` for the sources.

No database migration is involved. To roll back, restore the removed variables and
unset `NEST_CONFIG_TOML` (or remove the file) in the same change, then restart: the
Controller refuses the file and `NEST_PLATFORMS_ENV` together, so restore and unset
at once. A Controller release from before the configuration file ignores it, so
restore the variables before downgrading.

## Verify the deployment

The Controller host must be able to run noninteractive SSH commands against
`NEST_SLURM_HOST`. The work directory and runtime image from the
[one-time setup](#one-time-platform-setup) must already exist; the Controller
stages its worker bundle itself. `python -m nest.worker_bundle status` reports
`state: staged` once it has.

Review the batch scripts for your cluster's partition, account, time, memory,
and container requirements before use. [Onboard a Project](project-onboarding)
for an authenticated Controller, then, from a trusted client, run the
[quickstart](quickstart) with `NEST_CONTROLLER_ADDRESS` set to this Controller.
Set `NEST_CONTROLLER_TLS=false` for the plaintext Tailnet example above, or
configure the client [TLS settings](configuration#client) for a TLS deployment.

The Controller defaults to the team's `h200_256gpu` partition and a `00:05:00`
time limit. For other accounts, set `NEST_SLURM_PARTITION` to a partition the
account can use. Set `NEST_SLURM_TIME` to change the worker time limit.
Environment builds keep the `00:10:00` limit in `scripts/environment-smoke.sbatch`.
Site changes to the batch scripts belong in the repository: the worker bundle
carries the scripts, and a changed copy on the cluster is refused.
See [Environment variables and defaults](configuration) for all settings and
[Slurm backend](api/slurm) for direct backend configuration.
