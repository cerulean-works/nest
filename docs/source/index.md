# Nest

Nest is a Python SDK for running Python functions on HPC clusters without writing
Slurm scripts. Decorate a function, call it with `.local()` while you develop, and
with `.remote()` to run it on the cluster.

```python
import nest


@nest.remote(cpu=1)
def compute(x):
    return x * 2


print(compute.remote(21))  # 42, computed by a Slurm job
```

Nest is in **Early Access**: Cerulean-hosted Nest is open to an approved cohort of
trusted partners by invitation, not as a public or self-service service, and the
API may change before 1.0. See [Hosted Early Access pilot](early-access).

## Quickstart

**[Run your first remote function in four steps](quickstart):** install, log in,
write `main.py`, run, once `v0.1.0b1` is on [PyPI](https://pypi.org/project/cerulean-nest/) and listed on the
[Releases page](https://github.com/cerulean-works/nest/releases), and the Release Console's *Connect* page shows it (until then,
`v0.1.0a5` from Git; see [Install Nest](installation#install-with-uv)):

```bash
uv init --python 3.14 hello-nest
cd hello-nest
uv add "cerulean-nest==0.1.0b1"
uv run nest login
uv run python main.py
```

You need uv, a Google account and an eligible Project; no Tailscale, Controller
address, Project ID or `NEST_*` setting: the hosted profile is the SDK's default
since `v0.1.0a5` (see [Install Nest](installation)).

No access yet? See [Who can join](early-access#who-can-join). Something wrong? See
[Troubleshooting](early-access#troubleshooting). Working alone without a cluster?
[Run a local Controller](local-controller): stateless, with no sign-in.

## User guide

- Write and run functions: [project dependencies](project-dependencies),
  [GPUs](gpus), [remote errors](remote-errors).
- Accounts and Projects: [sign in from the command line](cli-login),
  [choose the Project your calls run in](project-selection),
  [roles](projects), [invitations](invitations) and the
  [Management Console](console).
- Connections: [the Cerulean-hosted profile](hosted-connection) (public gateway,
  the SDK's default from `v0.1.0a5` for the Early Access pilot), its
  [private Tailnet path](hosted-connection#private-tailnet-path) and
  [client settings](configuration#client).

## Operator guide

For hosts who run a Controller, its database, Google sign-in, SSH connection, Slurm
scripts and HPC runtime, and approve each Project:

1. Deploy: [on Dokploy from environment variables](dokploy), or
   [with Docker Compose](docker-compose) plus [PostgreSQL](database) and
   [Google sign-in](authentication). [Preflight and recover](deployment-recovery)
   a deployment.
2. Prepare the cluster: [Deploy a Slurm Controller](deploy) and
   [Build and roll out the HPC runtime image](runtime-image).
3. Share it: [over Tailscale](tailscale-shared), or through the
   [public gRPC gateway pilot](public-grpc-gateway), which serves the trusted
   Early Access cohort, with its [rollout runbook](hosted-rollout).
4. [Onboard a Project](project-onboarding): Provider approval, Platform grant and
   Slurm account, through `nest-db`, the [privileged API](privileged-api) or the
   Console.

## Reference

- [Remote functions and resources](api/remote): decorator, wrapper and resource counts.
- [Execution service and RPCs](api/controller): Controller handlers, messages and metadata.
- [Environment variables and defaults](configuration): addresses, paths and deadlines.
- [Security and limitations](security): the trust model and feature limits.

## Contributing

[Develop Nest and its docs](developing) covers tests and the docs preview;
[Release checklist](releasing) covers versions, tags and what a pre-release
needs.
