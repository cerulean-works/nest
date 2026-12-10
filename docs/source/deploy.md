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
- Apptainer on the HPC nodes and the Nest runtime image (see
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

The Controller listens on the configured network address.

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

### Container isolation

Nest's containers do not see the host home directory of the account that submits
the jobs. Every `apptainer exec` in the Slurm scripts passes `--home` with the
deployment's `home/` directory, and sets `UV_CACHE_DIR` to `/workspace/cache/uv` and
`XDG_CACHE_HOME` to `/workspace/cache`. Code in a worker can therefore reach only
its own deployment's work directory, plus whatever the site's Apptainer
configuration binds by default.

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

### Worker bundle

The Controller image carries a *worker bundle* for its own version, at
`/opt/nest/worker-bundle` (`NEST_WORKER_BUNDLE`): the Slurm scripts the Controller
submits, and `nest` with its locked runtime dependencies, installed for the
compute nodes' machine and the runtime image's Python. `SHA256SUMS` lists every
file; the bundle ID is the sha256 of `SHA256SUMS`.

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
(refused, with what to do), or `legacy` (no bundle set). The Controller logs
`Worker bundle ready` with the ID once staged. It reads the Controller's own
settings, so it checks the default Platform the Controller stages, including one
defined in `platforms.env`. `docker compose exec` runs commands as root; run as
root in the Controller image, the command first switches to the Controller's
`nest` user, so SSH uses the configuration, key and `known_hosts` the entrypoint
placed in that user's `~/.ssh`.

A bundle is built with `scripts/build-worker-bundle.sh OUTPUT_DIR`, which the
Controller image runs at build time for `NEST_WORKER_MACHINE` (default `x86_64`;
pass `--build-arg NEST_WORKER_MACHINE=aarch64` for ARM compute nodes). The
bundle's Python must match the runtime image's (3.14).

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
