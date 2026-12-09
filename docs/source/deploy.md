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

Nest expects the following directory structure:

```text
nest/
├── images/
│   └── uv-python314.sif
├── project/
│   ├── pyproject.toml
│   ├── uv.lock
│   ├── scripts/
│   └── src/
│       └── nest/
├── environments/
├── jobs/
├── home/
└── cache/
    └── uv/
```

Directory purposes:

- `images/`: Apptainer images used for remote execution.
- `project/`: The deployed Nest runtime and Slurm scripts.
- `environments/`: Cached Python environments for user projects.
- `jobs/`: Execution inputs, outputs, and temporary files.
- `home/`: `HOME` inside every Nest container. uv keeps any Python it downloads
  under `home/.local/share/uv/python`.
- `cache/`: `XDG_CACHE_HOME` inside every Nest container; `cache/uv` is the uv
  cache (`UV_CACHE_DIR`).

The batch scripts create `home/` and `cache/uv/` before they start a container.

The Nest runtime, Slurm scripts, and Apptainer image must be deployed by the host before starting remote executions.

`images/uv-python314.sif` is built from the `hpc-runtime` target of the repository's
`Dockerfile`, which adds Git, CA certificates and the OpenSSH client so that
`uv.lock` files with Git dependencies install. See
[Build and roll out the HPC runtime image](runtime-image).

The Controller passes the configured working directory to Slurm jobs. Inside Apptainer, this directory is mounted at `/workspace`.

### Containers do not see the host home directory

Apptainer mounts the submitting account's home directory into a container by
default. Nest's batch scripts (`worker.sbatch`, `environment-smoke.sbatch` and
`apptainer-smoke.sbatch`) replace it in every `apptainer exec`: they pass
`--home <workdir>/home:/workspace/home`, `UV_CACHE_DIR=/workspace/cache/uv` and
`XDG_CACHE_HOME=/workspace/cache`. Code in a worker can therefore no longer read or
write the account's home directory, and deployments that run as the same account
no longer share one uv cache. Everything else is unchanged: `--cleanenv`, GPU
passthrough, the `/workspace` bind and the frozen `uv run`.

`--home` is used rather than `--no-home`, because Apptainer does not let `--env`
set `HOME`, and `--no-home` alone leaves `HOME` pointing at a directory that is
not mounted. `--contain` and `--containall` are not used; `/tmp`, IPC and GPU
access are as before.

What this means for operators:

- **Give each deployment its own `NEST_SLURM_WORKDIR`,** never one inside another
  deployment's tree. The work directory now holds the deployment's home and caches
  as well as its runtime, environments and jobs.
- **The first job after the rollout runs with a cold cache.** Each deployment
  starts an empty uv cache under its work directory, so the first worker and
  environment build download and unpack their packages again and are slower.
  Later jobs use the new cache. The old cache under the account's home is no
  longer used; remove it only when no other tool needs it.
- A user environment whose interpreter uv downloaded into the old home directory
  (a project pinning a Python that the image does not provide) no longer finds it.
  Remove that environment's `environments/<id>/runtimes/<runtime>` directory, when
  no job uses it, so the next call rebuilds it. Environments that use the image's
  Python, the usual case, are unaffected.
- Site-wide Apptainer settings (`apptainer.conf`) are not changed. If a site's
  configuration refuses `--home`, containers fail to start with Apptainer's error
  and the site administrator decides whether to allow it.

Changing `NEST_SLURM_WORKDIR` does not automatically migrate existing files or deploy the runtime to the new location.

Users do not need to configure this directory. It is managed entirely by the host.

## Verify the deployment

The Controller host must be able to run noninteractive SSH commands against
`NEST_SLURM_HOST`. The runtime, image, scripts, and shared directories above must
already exist; starting the Controller does not deploy them.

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
See [Environment variables and defaults](configuration) for all settings and
[Slurm backend](api/slurm) for direct backend configuration.
