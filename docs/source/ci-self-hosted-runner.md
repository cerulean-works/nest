# Run CI on a self-hosted runner

Nest's trusted CI can run on a dedicated self-hosted machine instead of
GitHub-hosted runners, which shortens the test shards and avoids queueing. The
repository is public, so the design keeps untrusted code off that machine: fork pull
requests always run on GitHub-hosted runners, and so does every job that publishes
or holds a deployment credential.

This page is for the operator who sets up the machine and for maintainers who turn
the pool on or off. The routing lives in `.github/workflows/ci-route.yml`; the host
kit in `scripts/ci-runner/`.

## What runs where

One `route` job per workflow run decides, once, where that run's jobs go. Its output
is the `runs-on` of the jobs below.

| Workflow | Jobs that can use the pool | Stays on GitHub-hosted runners |
| --- | --- | --- |
| Tests | `test (3.14, shard N/4)` | `coverage` |
| Code Quality | `Lint, Format and Type Check` | |
| Console | `Check, test and build the Console` | |
| Controller container | `smoke (...)`, every group | `test` (the summary check) |
| Docs, HPC runtime image, Release | none | everything: they publish, deploy or hold `packages: write` / `id-token: write` |

A run uses the pool only when the repository variable `NEST_CI_SELF_HOSTED` allows
it and the event is trusted:

| Event | `NEST_CI_SELF_HOSTED` unset or `false` | `dispatch` | `true` |
| --- | --- | --- | --- |
| Push to `dev`, `main` or `release` | GitHub-hosted | GitHub-hosted | **pool** |
| Pull request from a branch of this repository | GitHub-hosted | GitHub-hosted | **pool** |
| Pull request from a fork | GitHub-hosted | GitHub-hosted | GitHub-hosted |
| Manual run (`workflow_dispatch`, needs write access) | GitHub-hosted | **pool** | **pool** |
| Tag push, other branches, any other event | GitHub-hosted | GitHub-hosted | GitHub-hosted |

Any value other than exactly `true` or `dispatch` counts as off. A pull request
counts as a fork's when its head repository is not `cerulean-works/nest`, including
when the fork was deleted. The pool's label set is `self-hosted, linux, x64, nest-ci`;
no workflow asks for bare `self-hosted`.

`tests/test_ci_routing.py` runs the route job's own script against these cases. It
also checks that only the jobs in the table use the route, that none of them has a
write permission, an environment or a secret, that the publishing workflows never
mention the pool, and that the routed jobs bind no fixed host port or container name.

With the variable off, the only change from before is the `route / route` job
(a few seconds on a GitHub-hosted runner) and the new manual-run trigger of Tests,
Code Quality and Console.

## Turn the pool on, or fall back

Set the variable under **Settings → Secrets and variables → Actions → Variables**, or:

```bash
gh variable set NEST_CI_SELF_HOSTED --repo cerulean-works/nest --body dispatch  # try it
gh variable set NEST_CI_SELF_HOSTED --repo cerulean-works/nest --body true      # use it
gh variable set NEST_CI_SELF_HOSTED --repo cerulean-works/nest --body false     # fall back
```

**Before using it**, set `dispatch` and start each workflow by hand on the pool,
for example from a branch of this repository:

```bash
for workflow in tests.yml code-quality.yml console.yml controller-image.yml; do
  gh workflow run "$workflow" --repo cerulean-works/nest --ref dev
done
```

Compare the runs with the last GitHub-hosted runs of the same commit. Run all four
twice at the same time to check that concurrent runs don't collide. Set `true`
once they pass.

**To fall back** when the machine is down or misbehaving, set `false`. The setting
applies to runs that start afterwards. Jobs already waiting for the pool keep
waiting, so cancel those runs and re-run them; they then route to GitHub-hosted
runners.

## Host requirements

- A dedicated x64 machine used only for Nest CI, running Ubuntu 24.04 or later. Size
  it for the runners you configure: 4 runners × 8 vCPU / 14 GB fit a 32 vCPU / 64 GB
  machine with room for the host. Each runner keeps its own Docker images, so plan
  about 60 GB of fast disk per runner plus the system.
- **No secrets or deployment credentials.** Nothing on it may reach a Nest
  deployment, Dokploy or an HPC cluster: no SSH keys, cloud credentials, Tailnet
  membership, database passwords or tokens other than the one runner credential
  described below. Run it as a separate host from all of those.
- **No network path to the deployments.** It needs outbound HTTPS to GitHub and the
  package and image registries the jobs use (GitHub, Docker Hub, PyPI, the npm
  registry, Ubuntu and PostgreSQL apt mirrors, the Playwright browser downloads).
  Don't give it routes to private Nest networks, and allow no inbound access except
  the operator's administration path.
- **One unprivileged user per runner** (`nest-ci-1`, `nest-ci-2`, ...): a system
  user with no password, no login shell, no `sudo` and no membership in the `docker`
  group. Each user runs its own rootless Docker daemon. The root Docker daemon is
  disabled, because a job that reached it would be root on the host.

## Organization settings

An organization owner sets these once:

1. **A runner group limited to this repository.** Under **Organization settings →
   Actions → Runner groups**, create a group (the kit's default name is `nest-ci`),
   set **Repository access** to *Selected repositories* with only `nest`, and turn on
   **Allow public repositories**, which a public repository needs to use the group.
   Don't put the runners in the default group.
2. **Fork pull request approval.** Under the repository's **Settings → Actions →
   General**, set *Approval for running fork pull request workflows from
   contributors* to **Require approval for all external contributors**
   (`all_external_contributors`), or with the API:

   ```bash
   gh api -X PUT repos/cerulean-works/nest/actions/permissions/fork-pr-contributor-approval \
     -f approval_policy=all_external_contributors
   ```

   Fork pull requests never use the pool anyway; this keeps an unreviewed fork from
   running anything until a maintainer has looked at it.

## The runner credential

GitHub registration tokens expire after one hour. An ephemeral runner serves a single
job, so registering a new runner for every job needs a credential that can create
registrations. The kit supports two modes, set by `REGISTRATION_MODE` in
`runner.conf`.

### `jit` (default): a fresh single-use runner per job

The host stores one **fine-grained personal access token**. Before each job, root
uses it to create a just-in-time (JIT) runner configuration, which is valid for one
runner and one job, and hands that configuration to the runner's user. The token
itself:

- is created with **Resource owner: the organization** and only the organization
  permission **Self-hosted runners: Read and write**. Give it no repository access
  and no other permission. With that it can register, list and remove the
  organization's self-hosted runners. It can't read code, change settings, use
  secrets or deploy.
- has a **short expiry**. 90 days at most; follow the organization's policy if it
  is shorter. If the organization requires approval of fine-grained tokens, an
  owner approves it.
- is stored by `setup-runners.sh --credential` in `/etc/nest-ci-runner/credential`,
  owned by root with mode 0600, as a curl config header. It's read from a root-only
  file or typed with echo off. It is never printed, logged, put on a command line or
  in the environment, and runner users can't read it.

The JIT configuration is visible to that runner's own job, but it's only good for
the runner that job runs on, and GitHub removes that runner when the job ends.

**Trade-off.** The machine is meant to hold no secrets, and this token is the one
exception: someone who takes over the host could register or remove
organization runners until it expires or is revoked. It doesn't reach code,
secrets, deployments or clusters. Use `token` mode if that isn't acceptable.

**Rotate** before the expiry, or at once if the host may be compromised:

1. Create a new token with the same single permission.
2. `sudo scripts/ci-runner/setup-runners.sh --credential` (or `--credential FILE`
   with a root-only file you delete afterwards). The script checks that the new
   token can see the runner group before it replaces the old one. Running runners
   aren't interrupted.
3. Revoke the old token under **Settings → Developer settings → Personal access
   tokens**.

An expired or revoked token shows as `GitHub refused the registration` in
`journalctl -u 'nest-ci-runner@*'`. The runners stop taking jobs until you rotate,
and jobs routed to the pool wait. Fall back first if that happens during working
hours.

### `token`: no stored credential

`setup-runners.sh` registers each runner once with a registration token you create
under **Organization settings → Actions → Runners → New runner** and give it
interactively or as a root-only file. The token is used right away and not stored.
The runners stay registered between jobs (not ephemeral), so:

- each job still starts with the previous job's containers, networks, volumes and
  checkout removed (a job-started hook as well as the job-completed one), but the
  runner's processes and work directory persist between jobs;
- the runner's own registration credentials sit in its directory, readable by the
  jobs it runs. A job could copy them and pose as that runner later. Re-register
  (`setup-runners.sh --register`) and remove the old runners in GitHub if you
  suspect that;
- after an upgrade, a host rebuild, or a runner that GitHub removed after 14 days
  offline, re-run `sudo scripts/ci-runner/setup-runners.sh --register` with a fresh
  registration token.

## Install

On the machine, as root, from a checkout of this repository:

```bash
sudo bash scripts/ci-runner/provision-host.sh
sudo install -d -m 0755 /etc/nest-ci-runner
sudo install -m 0644 scripts/ci-runner/runner.conf.example /etc/nest-ci-runner/runner.conf
sudoedit /etc/nest-ci-runner/runner.conf   # RUNNER_VERSION, RUNNER_SHA256, sizes, mode
sudo bash scripts/ci-runner/setup-runners.sh
```

`provision-host.sh` installs Docker Engine with its rootless extras, disables the
root daemon, and installs the tools the jobs call: git, jq, curl, openssl, Python 3,
shellcheck, the PostgreSQL 17 client tools, and the system libraries of the Chromium
that `uv.lock`'s Playwright version downloads. On Ubuntu 24.04 it also adds the
AppArmor profile that rootless Docker needs. Re-run it after a Playwright upgrade.

`setup-runners.sh` then, for each runner N:

- creates user `nest-ci-N` (home `/var/lib/nest-ci/N`), gives it sub-UIDs, enables
  lingering, and installs its rootless Docker as a user service;
- copies the runner release you pinned, after checking its SHA-256;
- limits the runner and its user's Docker to CPUs (N−1)×C … N×C−1 and
  `MEMORY_PER_RUNNER`, so `nproc` in a job, and pytest's worker count with it, is
  `CPUS_PER_RUNNER`;
- installs and starts `nest-ci-runner@N.service` and the hourly
  `nest-ci-cleanup.timer`.

In `jit` mode it asks for the token if none is stored. In `token` mode it asks for a
registration token.

## How jobs stay apart

- **A Docker daemon per runner.** Each runner's jobs talk only to their user's
  rootless daemon, which has its own network namespace. Compose project names,
  container names, the fixed subnets of the gateway smoke tests, and
  `nest-deploy-doctor.py`'s check for other deployments on the host see only that
  runner's objects.
- **A fresh start for every job.** Before each run of a runner, `runner-prepare.sh`
  (root) stops everything the runner's user is running, including its systemd user
  services, Docker daemon and containers. It starts the daemon again and removes
  every container, network and volume, the work directory and the runner's temporary
  directory. Caches that only speed things up stay: the user's uv, pnpm and
  Playwright caches and Docker's image and build caches. No job depends on them.
- **Names per run.** Each smoke job sets `NEST_SMOKE_ID` to
  `<run id>-<attempt>-<group>`. `tests/smoke_isolation.sh` appends it to every
  Compose project, network, container, label and image name, and the Controller image
  is tagged `nest-controller:ci-<run id>-<attempt>-<group>`. The test shards name
  their containers `nest-ci-<run id>-<attempt>-shard-<N>-...`.
- **No fixed host ports.** The shards' PostgreSQL service and TLS PostgreSQL publish
  on a port Docker picks, and the smoke tests publish none or port 0. Rootless
  daemons share the host's ports, so this is what keeps concurrent runners apart.
- **Cleanup in the job.** Every routed job removes its containers or image tags in
  an `if: always()` step.

## Cleanup

| When | What | Script |
| --- | --- | --- |
| After each job (runner hook) | containers other than the runner's own service containers, unused networks and volumes, the checkout, temporary files | `job-cleanup.sh after-job` |
| Before each job | every process of the runner's user, then every container, network and volume, the work and temporary directories | `runner-prepare.sh` |
| Hourly, idle runners only | as after a job | `periodic-cleanup.sh` |
| Any of these, with the Docker data over `DISK_PRUNE_PERCENT` | all unused images and the build cache | `job-cleanup.sh` |

## Operate

```bash
systemctl status 'nest-ci-runner@*'        # one unit per runner
journalctl -u nest-ci-runner@2 -e          # a runner's registration and job log
journalctl -u nest-ci-cleanup -e           # hourly cleanup, disk warnings
```

**Upgrade the runner.** The runner updates itself when GitHub requires a newer
version. To move the installed base, for example before a deprecation deadline:
set `NEST_CI_SELF_HOSTED` to `false`, put the new `RUNNER_VERSION` and
`RUNNER_SHA256` in `runner.conf`, run `sudo scripts/ci-runner/setup-runners.sh --upgrade`
(it waits for running jobs to finish), check a manual run, then set the variable
back. In `token` mode, run `--register` afterwards.

**Disk full.** Jobs fail on writes and `nest-ci-cleanup` warns above 90%. Fall
back, then for each runner run its cleanup by hand:

```bash
sudo systemctl stop nest-ci-runner@1
sudo systemctl start nest-ci-runner@1      # runner-prepare.sh resets runner 1
sudo runuser -u nest-ci-1 -- env XDG_RUNTIME_DIR=/run/user/$(id -u nest-ci-1) \
  DOCKER_HOST=unix:///run/user/$(id -u nest-ci-1)/docker.sock docker system prune --all --force
```

If the disk is still full, lower `DISK_PRUNE_PERCENT` or give the machine more disk.

**A runner or the machine crashed.** systemd restarts a runner that exits, and every
start resets it, so a crash mid-job leaves only a failed job in GitHub. After a
reboot the runners come back on their own, because lingering starts their Docker
daemons. If a runner keeps failing to start, read its journal:

- *its rootless Docker did not start*: check the user's daemon with
  `journalctl _UID=$(id -u nest-ci-1) -e`. To rebuild its state, stop the runner,
  remove `/var/lib/nest-ci/1/.local/share/docker` as root, and start it again.
- *GitHub refused the registration*: the token expired or was revoked. Rotate it.

A stale runner in **Organization settings → Actions → Runners** can be removed there;
in `jit` mode the kit removes a runner that stopped before it took a job.

## Shards and sizing

The shard count is the single list `shard: [1, 2, 3, 4]` in `tests.yml`; the job
name and `NEST_TEST_SHARD` derive the count from it. pytest starts one worker per
CPU the runner sees (`nproc`): 4 on GitHub-hosted runners, `CPUS_PER_RUNNER` on the
pool.

Measured on GitHub-hosted runners, the last five successful `dev` pushes before this
change (#454 and the four before it) took:

| Workflow | Run wall time | Per job |
| --- | --- | --- |
| Tests | 311–425 s | shard jobs 265–338 s, of which pytest 215–256 s |
| Controller container | 225–238 s | `two-environments` 228 s, `public-grpc-networks` 203 s, `controller` 187 s; all ten groups about 21 runner-minutes together |
| Console | 80–108 s | |
| Code Quality | 17–23 s | |

A push or same-repository pull request routes 16 jobs (4 shards, 10 smoke groups,
Console, lint), about 42 runner-minutes on GitHub-hosted runners. On 4 pool runners
that becomes at least about 11 minutes of queueing, unless the pool makes the jobs
themselves at least twice as fast. Measure before settling the layout. Run the
manual runs above with `dispatch` and compare shard and smoke-group times. If the
smoke groups dominate, more runners with fewer CPUs each (for example 8 × 4) can
fit better than 4 × 8. Change `RUNNER_COUNT` and `CPUS_PER_RUNNER`, and the shard
list if the pytest step no longer dominates a shard. Record the numbers you measure
in the pull request that changes the layout.
