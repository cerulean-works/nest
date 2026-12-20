<p align="center"><img src=".github/assets/banner.png" alt="Nest" width="100%"></p>

[![Release](https://img.shields.io/github/v/release/cerulean-works/nest?include_prereleases&label=release)](https://github.com/cerulean-works/nest/releases)
![Python](https://img.shields.io/badge/python-3.14%2B-blue)
![Status](https://img.shields.io/badge/status-early_access-orange)

Nest runs Python functions on HPC clusters without Slurm scripts: decorate a
function, call `.local()` while you develop and `.remote()` to run it on the
cluster.

**Documentation:** [Quickstart](https://docs.cerulean.works/nest/release/guide/quickstart),
[guides and API reference](https://docs.cerulean.works/nest/release/guide/)

## Early Access

Nest is in **Early Access**: Cerulean-hosted Nest is open to an approved cohort of
trusted partners by invitation, and the API may change before 1.0. It is not a
public or self-service service: signing in grants no compute until an operator
approves your Project. See
[Hosted Early Access pilot](docs/source/early-access.md) for who can join, current
limits and troubleshooting.

The Quickstart installs the beta `v0.1.0b1` (package version `0.1.0b1`), the first
release on [PyPI](https://pypi.org/project/cerulean-nest/), once it is there, listed on the
[Releases page](https://github.com/cerulean-works/nest/releases), and the Release Console's *Connect* page shows it. `v0.1.0a5` was the
first release with sign-in, `.remote()` and `.submit()`. The development build `@main` is for developers and the
Main deployment, and can be incompatible with the hosted deployment. The older tags (`v0.1.0a1` to
`v0.1.0a4`) predate sign-in, so the authenticated Controller refuses them. See
[Install Nest](docs/source/installation.md#releases-and-main) and
[Release checklist](docs/source/releasing.md).

## Quickstart

You need [uv](https://docs.astral.sh/uv/), a Google account, an eligible Project
(an invitation to it, admission to the Early Access cohort, and the operator's
approval; see [Who can join](docs/source/early-access.md#who-can-join)) and a
terminal without `NEST_*` settings from another connection. No Tailscale,
Controller address, certificate or Project ID is needed.

**1. Install** the release `v0.1.0b1` from [PyPI](https://pypi.org/project/cerulean-nest/), once it is listed on the
[Releases page](https://github.com/cerulean-works/nest/releases) and the Release Console's *Connect* page shows it:

```bash
uv init --python 3.14 hello-nest
cd hello-nest
uv add "cerulean-nest==0.1.0b1"
```

Install the version the Release deployment runs: its Console's *Connect* page
shows it. If `cerulean-nest` 0.1.0b1 is not on PyPI yet, or PyPI lists it but the
Connect page still shows `v0.1.0a5`, stay on `v0.1.0a5` from Git until Release
moves: in the same project directory, run this **instead of** the `uv add` line
above (install one or the other, never both):

```bash
uv add "nest @ git+https://github.com/cerulean-works/nest@v0.1.0a5"
```

**2. Log in**, approving the CLI in a browser, then check your Project:

```bash
uv run nest login
uv run nest projects current    # "<project-id> (only eligible)": no Project ID needed
```

Since `v0.1.0a5` the hosted profile is the SDK's default: with no `NEST_*` settings, it connects to
`grpc.nest.cerulean.works:443` over verified TLS with the session from
`https://nest.cerulean.works`. Private and
self-hosted users set `NEST_PROFILE=local` or name their Controller with
`NEST_CONTROLLER_ADDRESS`; see
[Connect to Cerulean-hosted Nest](docs/source/hosted-connection.md).

**3. Create `main.py`:**

```python
import nest


@nest.remote(cpu=1)
def compute(x):
    """Returns twice the input value."""
    return x * 2


print(compute.local(21))  # runs here
print(compute.remote(21))  # runs on HPC
```

**4. Run**

```bash
uv run python main.py
```

```text
42
42
```

`.local()` runs the function in your process; `.remote()` sends it to the
Controller, which checks your session and Project and runs it as a Slurm job, and
**blocks** until the job finishes. Today:

- A CPU-only call still reserves one GPU unless the platform has a CPU partition.
- A client timeout (`NEST_RPC_TIMEOUT`, 900 s) does not cancel the Slurm job, and
  Nest never retries: do not blindly rerun a call that timed out or lost its
  connection; ask your operator.
- With several Projects, choose one with `uv run nest projects select` (scripts
  and CI set `NEST_PROJECT_ID`).

A refused call raises `AuthenticationRequiredError`, `RemoteAccessDeniedError` or,
for settings left from another connection, `ConfigError`, and names the reason;
see [Troubleshooting](docs/source/early-access.md#troubleshooting). Private
Tailnet, staging, self-hosted and local setups are in the
[full Quickstart](docs/source/quickstart.md#other-ways-to-connect).

## Project Dependencies

Nest supports project-specific Python environments managed by uv.

Given a project containing:

```text
my-project/
├── pyproject.toml
├── uv.lock
└── main.py
```

Nest finds it from where the function is defined, as it finds the source it
sends: no parameter is needed.

```python
import nest


@nest.remote(gpu=1)
def compute():
    """Formats a number with the project's humanize dependency."""
    import humanize

    return humanize.intcomma(1234567)


print(compute.remote())
```

When the nearest `pyproject.toml` above the calling code (or its uv workspace) has a
`uv.lock` that installs no local packages, Nest transfers both to the Controller. Without a `uv.lock` the call runs
in the standard runtime and Nest prints a hint; `source=False` sends neither source
nor dependency files. This uv project directory is unrelated to the Nest Project
your calls run in. `project=` is deprecated: remove it.

The HPC backend prepares an isolated Python environment and caches it for reuse.

The project's own modules are sent with each remote call automatically, from the
nearest `pyproject.toml` above the calling code, without `.git`, virtual
environments, caches or files with common credential names (a safety net, not a
guarantee: keep other private files out of the project). Dataset and output directories
and data, media and model files are left out by default (see the
[source packaging guide](docs/source/source-packaging.md) for the exact rules and
how to exclude or include more). Keep large data on the HPC filesystem.

## Remote Exceptions

Exceptions raised during remote function execution are returned as `RemoteExecutionError`.

```python
import nest
from nest.errors import RemoteExecutionError


@nest.remote(gpu=1)
def compute():
    """Raises an error to demonstrate remote exception handling."""
    raise ValueError("Something went wrong")


try:
    compute.remote()
except RemoteExecutionError as exc:
    print(exc.remote_type)
    print(exc.remote_message)
    print(exc.remote_traceback)
```

The original exception type, message, and remote traceback are preserved.

## Operator Guide

This section is for hosts who operate a Nest Controller; users do not need it.
The [Operator guide](https://docs.cerulean.works/nest/release/guide/#operator-guide)
lists every runbook.

- [Deploy on Dokploy from environment variables](docs/source/dokploy.md) with
  [compose.dokploy.yaml](compose.dokploy.yaml): the complete Controller
  (PostgreSQL and migrations, Google sign-in, Project and Platform authorization,
  the Execution Registry, Tailscale, SSH) configured only from Dokploy's
  Environment panel, with a
  [preflight and recovery runbook](docs/source/deployment-recovery.md).
- [Deploy with Docker Compose](docs/source/docker-compose.md) with
  [compose.yaml](compose.yaml), adding [PostgreSQL](docs/source/database.md) and
  [Google sign-in](docs/source/authentication.md) for authentication, and
  [Share a Controller over Tailscale](docs/source/tailscale-shared.md) for members
  on separate Tailnets.
- [Deploy a Slurm Controller](docs/source/deploy.md) for the HPC work directory
  (`NEST_SLURM_WORKDIR`), Slurm scripts and runtime, and
  [Build and roll out the HPC runtime image](docs/source/runtime-image.md) for
  `images/uv-python314.sif`, which includes Git for `uv.lock` Git dependencies.
- [Onboard a Project](docs/source/project-onboarding.md): create it for its
  Owner, approve it for the Provider, grant an HPC Platform and link a Slurm
  account, with `nest-db`, the privileged API or the Console's administration
  pages.
- [Release checklist](docs/source/releasing.md) before tagging a
  pre-release: a `v*` tag publishes docs and runtime image tags. The Release
  deployment runs the head of `release`, deployed only when the operator presses
  Deploy.

Requirements: Python 3.14+ (or the Controller image), SSH access to the HPC login
node, a Slurm account, and the Nest runtime and Apptainer image deployed in the
HPC work directory. Starting the Controller does not deploy the HPC runtime.

## Logging

Controller and worker commands log to stderr at `INFO` by default. Use
`NEST_LOG_LEVEL=DEBUG` for more detail. Logs include request IDs, execution timings,
Slurm job IDs, cache activity and state changes.

Client applications enable the `nest` logger using Python's `logging` module.
See [logging configuration and troubleshooting](docs/source/configuration.md#logging-and-troubleshooting)
for client setup and how to follow an execution across the Controller and workers.

## Security

Nest currently uses Python object serialization for remote function execution.

Deserializing untrusted Python payloads may execute arbitrary code.

With a database, the Controller authenticates every gRPC call with a Nest session
from Google sign-in and authorizes it with deny-by-default Project, Provider,
Platform and Slurm account policy. Without a database (`NEST_CONTROLLER_AUTH=none`,
for local development) it authenticates nobody.

Authentication is not isolation: every Run executes as the Controller's single HPC
account, in a shared work directory, without an OS sandbox or per-user HPC
identity. Only trusted users should be granted access to the Controller.

For the current team deployment, restrict network access using Tailscale Grants / ACLs.

Do not expose the Controller directly to the public Internet.

See [Security and limitations](docs/source/security.md).

## Known Limitations

- Experimental API with potential breaking changes.
- No multi-tenant isolation or OS sandbox for submitted code.
- No per-user HPC accounts: all Runs use the Controller's HPC identity.
- No automatic project source or data synchronization.
- The SDK wraps only the synchronous `Execute` call; `SubmitJob`, `GetJobStatus`
  and `CancelJob` are available as gRPC RPCs.
- No authentication without a database (local development mode).
- Users cannot create Projects themselves: a platform administrator or operator
  creates them for a named Owner.
- The public gateway (`grpc.nest.cerulean.works:443`) is offered only to the
  approved, trusted Early Access cohort. From `v0.1.0a5` it is the SDK's default
  (H09, approved for this cohort in #90); earlier SDKs need `NEST_PROFILE=hosted`.
  The cohort is operator policy, enforced through Project membership, Provider
  approval and Platform grants; there is no separate per-user allowlist. Broader
  or untrusted access needs a separate production rollout and security review.
- Controller and backend deployment are managed by the host.

## Development

See [Develop Nest and its docs](docs/source/developing.md) for tests and the docs
preview. Install development dependencies:

```bash
uv sync
```

Run the local examples:

```bash
uv run python examples/hello.py
uv run python examples/serialization.py
```

### Regenerate Protobuf Code

```bash
uv run python -m grpc_tools.protoc \
    -I src \
    --python_out=src \
    --pyi_out=src \
    --grpc_python_out=src \
    src/nest/proto/execution.proto
```

## License

Nest is licensed under the [Apache License 2.0](LICENSE).
