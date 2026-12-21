# How deployments are validated

Background for operators: how the Docker Compose and Tailscale deployments are
checked automatically, what those checks prove, and what you still have to verify
on your own deployment. For setup steps, see
[Deploy with Docker Compose](docker-compose) and
[Share a Controller over Tailscale](tailscale-shared).

## What is checked automatically

Every pull request runs these checks in CI. None needs credentials, a Tailnet,
HPC access, or Slurm, and none submits a job.

| Check | Command | What it proves |
| --- | --- | --- |
| Compose rendering | `python tests/check_shared_compose.py` | All Compose files render; the five Controller definitions pass the same `NEST_*` settings and never receive the Auth Key; file-based ones mount SSH files read-only; the shared and Dokploy deployments publish no host ports; the Dokploy file mounts no host file into the Controller, sends the Auth Key and PostgreSQL password only as secret files, and passes `migrate` only database settings. |
| Controller image | `docker run … -m unittest discover -s /tests` | RPCs, shutdown, the SSH SOCKS5 template, and the no-job gRPC probe work inside the image. |
| Local Compose deployment | `bash tests/smoke_compose.sh` | `compose.yaml` builds, starts healthy, copies SSH files privately without changing the host copy, executes calls, and stops cleanly. |
| Environment-only deployment | `bash tests/smoke_compose_env.sh` | `compose.dokploy.yaml` runs from a Dokploy-style `.env` alone: PostgreSQL and `nest-db upgrade`/`verify` with a URL-hostile `NEST_DATABASE_PASSWORD`; Mode A SSH files generated `0600` in tmpfs; inline gRPC TLS; Google sign-in from a direct secret; no secret in logs; restart and recreation regenerate files; database rows and the Tailscale node identity survive. |
| Controller-to-Login-Node SSH | `bash tests/smoke_tailnet_ssh.sh` | See below. |
| Repository hygiene | `uv run pytest tests/test_deployment_hygiene.py` | No private keys, Tailscale keys, or tokens are tracked; credential locations are ignored by Git and excluded from the image; no tracked file disables SSH host-key verification. |

### The SSH path test

`tests/smoke_tailnet_ssh.sh` starts the real `compose.tailscale.yaml` Controller
in Slurm mode with an SSH directory made from `docker/ssh_config.tailscale.example`
(only its placeholders replaced). The test override
`tests/compose.tailnet-fixture.yaml` makes two substitutions:

- The `tailscale` sidecar becomes a small SOCKS5 proxy on the same `tailscale:1055`
  address, standing in for userspace `tailscaled`.
- A disposable OpenSSH server plays the Login Node. It is on an internal network
  that only the proxy joins, as only `tailscaled` can reach the Tailnet. It has a
  stock `sshd` and an authorized key, and no Slurm.

The test then checks that:

1. The Controller cannot resolve the Login Node directly.
2. The SSH alias uses the SOCKS5 proxy, `BatchMode`, and strict host-key checking.
3. `ssh hpc 'hostname && id -un'` and `SlurmBackend`'s own SSH call reach the
   Login Node through the proxy as the `nest` user.
4. An empty or wrong `known_hosts` is refused with
   `Host key verification failed`, before authentication.
5. The Slurm-mode Controller answers `scripts/verify-grpc.py`, which never
   executes code or contacts Slurm.

## What still needs a real deployment

The checks above use stand-ins for the Tailnet and the Login Node. This is what
they cover, and what you must still check on your own deployment.

| Property | Covered by the automatic checks | Check on your deployment |
| --- | --- | --- |
| Docker Compose deployment works locally | `docker build`, `smoke_compose.sh` and the in-image tests. | — |
| Controller-to-HPC SSH connectivity | `smoke_tailnet_ssh.sh` through the real Compose Controller, SSH template, and a SOCKS5 sidecar stand-in. | `bash scripts/verify-tailnet.sh` with a real Auth Key, Tailnet policy, and Login Node. |
| No change to the HPC side | The fixture Login Node is a stock `sshd` with an authorized key. Nothing Tailscale- or Nest-specific runs there. | The Controller's public key must already be authorized for the HPC user, as for any SSH deployment. |
| Host-key verification stays enabled | Template, `verify-tailnet.sh`, and the SSH path test require `StrictHostKeyChecking yes`; unknown and changed keys are rejected; the hygiene test forbids weakening it anywhere in the repository. | The empty-`known_hosts` negative check in [Share a Controller](tailscale-shared#start-migrate-state-and-verify) on the real host. |
| No credentials are committed | The hygiene test scans tracked files and paths; `.gitignore` and `.dockerignore` are checked. | Keep Dokploy File Mounts and `secrets/` outside Git. |
| Connectivity tests submit no Slurm jobs | `verify-tailnet.sh` runs only `hostname && id -un`; `verify-grpc.py` stops before execution; the fixture Login Node has no Slurm at all. | — |

Not covered automatically: Tailscale enrollment and tags, Tailnet grants, Node
Sharing, Serve, Dokploy, and a real Login Node. These need your Tailnet and HPC
credentials; follow the checks in the deployment guides.

## How configuration reaches the Controller

The Controller reads its configuration only from `NEST_*` environment variables.
Every credential and generated file can come from the environment too
(`compose.dokploy.yaml`, [Deploy on Dokploy from environment variables](dokploy)).

The Controller service is defined in `compose.yaml`, `compose-nop.yaml` (the
default deployment without a published host port), `compose.tailscale-shared.yaml`
and `compose.dokploy.yaml`. `compose.tailscale.yaml` extends `compose.yaml`. The
shared file is self-contained because Dokploy rewrites YAML before Compose sees it.

Each file passes an explicit allowlist of `NEST_*` variables rather than
`env_file:`, so unrelated host or Dokploy variables never reach the Controller.
`tests/check_shared_compose.py` fails if the files' settings differ. The
`NEST_PROVIDER_<ID>_*` family cannot be listed in advance: multi-provider
deployments add those variables in an override file.

`NEST_SLURM_PARTITION` and `NEST_SLURM_TIME` (and the per-profile
`NEST_PROVIDER_<ID>_PARTITION` / `_TIME`) default to `h200_256gpu` and `00:05:00`,
are validated at startup, and pass through every Compose file. The `--time` option
overrides the `#SBATCH --time` line in `scripts/worker.sbatch`. Environment builds
receive no `--time` and keep the limit in `scripts/environment-smoke.sbatch`.

Since `v0.1.0a5` the SDK connects to Cerulean-hosted Nest by default (the
[hosted profile](hosted-connection)); earlier SDKs connect to `127.0.0.1:50051`.
To connect to your own Controller, set `NEST_CONTROLLER_ADDRESS` and select the
transport with `NEST_CONTROLLER_TLS` or `NEST_CONTROLLER_TLS_CA_FILE`; for one on
loopback, `NEST_PROFILE=local` is enough. The [quickstart](quickstart)
shows the team deployment settings.

### SSH settings

In Mode A, `NEST_SLURM_HOST` names an alias in the mounted `ssh/config`. The host,
user, port, proxy, and host-key database are in that file, not in the environment.
Mode B, managed SSH ([configuration](configuration)), builds the whole SSH command
line from the environment with `-F none` and `StrictHostKeyChecking=yes`, and
accepts `NEST_SSH_KNOWN_HOSTS` and `NEST_SSH_IDENTITY_FILE` paths or inline values.

### Caller authentication

With a database, the Controller authenticates every gRPC call with a Nest CLI
session from Google sign-in and authorizes it with the Project, Provider, Platform
and Slurm account policy (`NEST_CONTROLLER_AUTH=session`, the default when
`NEST_DATABASE_URL` is set). Session tokens travel over TLS (`NEST_TLS_CERT_FILE`
and `NEST_TLS_KEY_FILE`) or, with `NEST_CONTROLLER_ALLOW_PLAINTEXT=true`, inside an
encrypted network such as the Tailnet. See
[Authenticated execution](security#authenticated-execution) and
[Onboard a Project](project-onboarding).

### Images

The file-based deployments build the Controller image from their checkout;
`NEST_CONTROLLER_IMAGE` accepts a prebuilt image instead. `compose.dokploy.yaml`
never builds on the host: CI publishes every image it runs to GHCR, and the
deployment pins each by digest (see
[Deploy prebuilt, digest-pinned images](deploy-images)).

The HPC runtime image is published by CI to
`ghcr.io/cerulean-works/nest-hpc-runtime` with immutable commit tags, an SBOM and
provenance; see [Published images](runtime-image#published-images). Staging and
activating it on a cluster are operator steps.

## Known limitations

- **Mode A host-key checking depends on your `ssh/config`.** `SlurmBackend` does
  not pass `-o StrictHostKeyChecking=yes` in Mode A, so a permissive `ssh/config`
  could weaken verification. The hygiene test only covers files in this
  repository. Keep `StrictHostKeyChecking yes` in your own SSH configuration.
- **The healthcheck does not test SSH.** The image healthcheck proves only that
  the gRPC listener is up, on the port from `NEST_CONTROLLER_BIND`. A Controller
  with a broken SSH path stays healthy until the first call fails.
- **Sidecar preferences are not fully rechecked.** `TS_AUTH_ONCE=true` does not
  reapply `TS_EXTRA_ARGS` to existing state. `verify-tailnet.sh --shared` checks
  the persisted preferences, but the outbound mode does not check that
  `ShieldsUp` is still `true`. A plain `compose.yaml` deployment on a host already
  running Tailscale has no verification script.
- **One HPC identity for every caller.** Every caller uses one HPC SSH identity,
  and Runs are not isolated from one another on the cluster. Per-user HPC
  identities are not available. `NEST_AUTH_TOKEN_FILE` (static service tokens) is
  reserved and rejected at startup.
