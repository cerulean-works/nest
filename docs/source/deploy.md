# Deploy a Slurm Controller

This page is for hosts who operate a Nest Controller. It covers the requirements,
a minimal native configuration, the HPC work directory every deployment needs, and
how to verify the deployment.

For a container deployment, start with [Deploy on Dokploy from environment
variables](dokploy) or [Deploy with Docker Compose](docker-compose). The HPC work
directory and runtime described below are required for every method.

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
- A working Nest runtime and Apptainer environment on HPC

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

The work directory looks like this:

```text
nest/
├── images/
│   └── uv-python314.sif      # provided by the operator
├── releases/                 # worker bundles, staged by the Controller
│   └── <bundle ID>/
│       ├── MANIFEST.sha256
│       ├── pyproject.toml
│       ├── uv.lock
│       ├── scripts/
│       └── src/nest/
├── worker-envs/              # Nest's dependencies, one environment per bundle
├── environments/
├── jobs/
├── home/
└── cache/
```

Directory purposes:

- `images/`: Apptainer images used for remote execution.
- `releases/`: The Nest code jobs run, one directory per Controller version. See
  [Worker bundle](#worker-bundle).
- `worker-envs/`: Nest's own third-party dependencies, synced by jobs from a
  bundle's `uv.lock`.
- `environments/`: Cached Python environments for user projects.
- `jobs/`: Execution inputs, outputs, and temporary files.
- `home/` and `cache/`: The containers' home directory and this deployment's uv and
  XDG caches. The Slurm scripts create them.

### One-time Platform setup

The operator prepares each Platform once:

1. An SSH login the Controller can use noninteractively (`NEST_SLURM_HOST`, and the
   key and known-hosts file in the deployment's settings).
2. An empty work directory (`NEST_SLURM_WORKDIR`) that the login node and the
   compute nodes share, writable only by the SSH user (for example
   `mkdir -m 700`).
3. The runtime image at `images/uv-python314.sif` in it.

Nothing else is installed on the cluster. In particular, there is no Nest checkout
on the login node: deploying or upgrading the Controller also upgrades the HPC side.

### Worker bundle

The Controller image contains the Nest code that jobs run: the Slurm scripts
(`worker.sbatch`, `environment-smoke.sbatch`, and `apptainer-smoke.sbatch` for
checking a new runtime image), the `nest` package sources, `pyproject.toml` and `uv.lock`. Together with a
`MANIFEST.sha256` that lists each file's SHA-256, they form the *worker bundle*. Its
ID is the SHA-256 of the manifest, so it changes whenever any file changes.

- **Staging.** At startup, and before the first call if that failed, the Controller
  makes sure `releases/<bundle ID>/` exists over its SSH connection. Under an
  exclusive `flock` on `releases/.lock`, it uploads the bundle into a
  `releases/.staging-*` directory, checks every file against the manifest, makes it
  read-only, then renames it into place. An interrupted upload stays in its staging
  directory, is never used and is removed by the next staging. Controllers that
  share a work directory wait for each other.
- **Integrity.** The Controller and every job check the directory against the
  manifest before using it: exactly the listed files with their hashes, no
  symlinks, nothing writable by the group or others. Neither uses a bundle while
  the work directory or `releases/` is writable by every user. A job whose bundle
  fails the check exits before the function runs, and the Controller refuses to
  submit (see
  [Troubleshooting](#a-worker-bundle-does-not-match-its-manifest)).
- **Pinning.** Each job runs the scripts and code of the bundle it was submitted
  with (`releases/<bundle ID>/scripts/worker.sbatch`, with the ID as an argument).
  Jobs still queued when a newer Controller rolls out keep their bundle, so
  versions coexist and there is no deployment order to follow.
- **Dependencies.** Nest itself is never installed on the cluster: it runs from the
  bundle. Its third-party dependencies are synced from the bundle's `uv.lock` into
  `worker-envs/<bundle ID>-<architecture>` by the first job of each bundle, through
  the deployment's uv cache, the same way user environments resolve. The cluster
  needs no access to GitHub.
- **User environments** do not depend on the bundle. Their cache key is the
  project's `pyproject.toml` and `uv.lock`, and their runtime ID is the image and the
  architecture, as before. A new Controller version rebuilds no user environment.
- **Removal.** At startup, the Controller removes bundles it no longer needs, with
  their `worker-envs/`: it keeps its own, the two most recently used others (for a
  rollback) and every bundle a queued or running job of the SSH user still names in
  `squeue`. If `squeue` fails, it removes nothing.

To see the bundle the Controller uses and whether it is staged, run, where the
Controller runs and with its settings:

```bash
docker compose exec controller python -m nest.worker_bundle status
```

`status` exits 0 only if the bundle is present and intact. `stage` stages it now and
removes old bundles, as the Controller does at startup.

#### Upgrade from a Nest checkout

Before this version, each Platform needed a Nest checkout at
`NEST_SLURM_WORKDIR/project`, updated before every Controller deploy. The Controller
no longer reads or changes it. After the new Controller has run calls on each
Platform, and once no job submitted by an older Controller is queued or running
(`squeue --me`), the operator can remove it:

```bash
rm -rf "$NEST_SLURM_WORKDIR/project"
```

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
- Give each deployment, and each Platform of a deployment, its own
  `NEST_SLURM_WORKDIR` (or `NEST_PLATFORM_<ID>_WORKDIR`). Never place one inside
  another deployment's work directory: its containers would see that deployment's
  files.
- The scripts rely on the site allowing `--home` with a custom directory
  (`user bind control = yes` in `apptainer.conf`, the default).

Changing `NEST_SLURM_WORKDIR` does not migrate existing files or copy the runtime
image to the new location. The Controller stages its bundle there itself.

Users do not need to configure this directory. It is managed entirely by the host.

## Verify the deployment

The Controller host must be able to run noninteractive SSH commands against
`NEST_SLURM_HOST`. The work directory and the runtime image must already exist
([One-time Platform setup](#one-time-platform-setup)); the Controller stages its
worker bundle itself.

The batch scripts ship in the Controller image, so they are not edited per site:
the Controller passes the account, partition, time, CPUs, GPUs and memory to
`sbatch` from its settings, which override the scripts' `#SBATCH` defaults. Check
those settings against your cluster before use. [Onboard a Project](project-onboarding)
for an authenticated Controller, then, from a trusted client, run the
[quickstart](quickstart) with `NEST_CONTROLLER_ADDRESS` set to this Controller.
Set `NEST_CONTROLLER_TLS=false` for the plaintext Tailnet example above, or
configure the client [TLS settings](configuration#client) for a TLS deployment.

The Controller defaults to the team's `h200_256gpu` partition and a `00:05:00`
time limit. For other accounts, set `NEST_SLURM_PARTITION` to a partition the
account can use. Set `NEST_SLURM_TIME` to change the worker time limit.
Environment builds keep the `00:10:00` limit in `scripts/environment-smoke.sbatch`.
See [Environment variables and defaults](configuration) for all settings and
[Slurm backend](api/slurm) for direct backend configuration.

## Troubleshooting

### A worker bundle does not match its manifest

The Controller refuses to submit, with `FAILED_PRECONDITION`
(`worker_bundle_unavailable`), and the message names the directory, for example
`.../releases/<bundle ID>`. A file in it was changed, added or removed, or made
writable by the group or others. Jobs already queued for it exit before running the
function. Nest never repairs or deletes the directory itself, so it can be
inspected. Move it aside, and the Controller stages the bundle again at the next
call:

```bash
mv "$NEST_SLURM_WORKDIR/releases/<bundle ID>" "$NEST_SLURM_WORKDIR/releases/<bundle ID>.rejected"
```

Directories whose names are not bundle IDs are never used or removed by Nest.

### The bundle is not staged

If the cluster was unreachable at startup, the Controller logs `Worker bundle not
staged at startup` and stages it before the first call instead; that call reports
any error. `python -m nest.worker_bundle status` (see [Worker bundle](#worker-bundle))
shows the current state. A busy lock means that another Controller held
`releases/.lock` for more than five minutes; retry the call.
