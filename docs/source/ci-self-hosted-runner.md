# Run CI on a self-hosted runner

Nest's trusted CI can run on a dedicated self-hosted machine instead of
GitHub-hosted runners, which shortens the test shards and avoids queueing. The
repository is public, so the design keeps untrusted code off that machine. Fork pull
requests run only on GitHub-hosted runners, and so does every job that publishes or
holds a deployment credential. Three layers enforce that, described in
[Trust boundary](#trust-boundary).

This page is for the operator who sets up the machine and for maintainers who turn
the pool on or off. The routing lives in `.github/workflows/ci-route.yml`; the host
kit in `scripts/ci-runner/`.

## What runs where

One `route` job per workflow run decides, once, where that run's jobs go. Its output
is the `runs-on` of the jobs below. The route keeps the workflows in the repository
from asking for the pool on an untrusted event. It is not a security boundary on its
own: a pull request runs the workflow files of its own merge commit, so a fork could
edit them. The pool refuses such jobs (see [Trust boundary](#trust-boundary)).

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

## Trust boundary

Three required layers keep untrusted code off the machine. No single one of them
may be all that stands in the way.

1. **The pool's job check.** Every job runs `job-started.sh` as the runner's
   job-started hook, before any step or service container. It is root-owned on the
   host, in `/opt/nest-ci-runner/container`, and mounted read-only into each runner
   container, so no job can change it. It reads the job's event from what the runner
   sets from GitHub's job message (`GITHUB_EVENT_NAME`, `GITHUB_REF`,
   `GITHUB_REPOSITORY` and the payload at `GITHUB_EVENT_PATH`; a workflow can't
   override `GITHUB_*` variables), and the allowed repository from a root-owned file
   next to it. It fails the job unless it is:
   - a push to `dev`, `main` or `release` of `cerulean-works/nest`;
   - a pull request whose head repository is `cerulean-works/nest` and not a fork;
   - a manual (`workflow_dispatch`) or scheduled run of `cerulean-works/nest`.

   It refuses everything else, including `pull_request_target`, `workflow_run`, a
   missing or unreadable payload and a missing repository setting.
   `tests/test_ci_routing.py` runs it against fixture payloads, among them a fork pull
   request whose edited workflow asks for `runs-on: [self-hosted, nest-ci]`.

   The check has to run inside the job's container: only the runner learns which
   job it got. It is still the host's: the root-owned unit that starts and removes
   the container also supplies the check, read-only.
2. **Fork pull request approval.** The repository requires approval for every
   external contributor's workflow runs. A maintainer must never approve a fork pull
   request that changes anything under `.github/`.
3. **Runner scoping.** The runners are registered to this repository only, so no
   other repository's workflows can use them. With the organization alternative
   (`RUNNER_SCOPE=org`), a runner group limited to this repository does the same.

Set the approval policy once:

```bash
gh api -X PUT repos/cerulean-works/nest/actions/permissions/fork-pr-contributor-approval \
  -f approval_policy=all_external_contributors
```

That is **Settings → Actions → General → Approval for running fork pull request
workflows from contributors → Require approval for all external contributors**.
Repository runners need no further setting; for `RUNNER_SCOPE=org`, see
[Organization runners](#organization-runners).

## How jobs are isolated

Each job runs in a **disposable runner container**, one per job:

- `nest-ci-runner@N.service`, a root-owned systemd unit, mints a single-use
  registration, then starts runner N's container from the runner image. The runner
  takes one job and exits; the container is removed with everything in it, and the
  unit starts the next one.
- The container runs on the **sysbox-runc** runtime. It has a user namespace of its
  own: its root is an unprivileged user on the host. Inside, it runs a Docker
  daemon of its own for the job's service containers, Compose projects and image
  builds. It is not `--privileged`, has no added capabilities, no host devices, and
  no Docker socket or other directory of the host, except the read-only
  entrypoint and job check.
- The job runs as the image's unprivileged `runner` user, without sudo. That user is
  in the container's `docker` group and can therefore become the container's root;
  the boundary is the container, not that user.
- Runner N has CPUs (N−1)×C … N×C−1 (`nproc`, and with it pytest's worker count,
  is `CPUS_PER_RUNNER`), `MEMORY_GB_PER_RUNNER` of memory with no swap, and at most
  `PIDS_PER_RUNNER` processes. Its container has a Docker network of its own, so
  runner containers can't reach each other.
- Its traffic leaves through the host's Docker networking, so the host's egress
  rules apply to it and to its inner containers.

This design gets the job a Docker daemon of its own without giving it the host's,
which a job could use to become root on the host, and starts every job from the
same image, with nothing of an earlier job. The fallback, a rootless Docker daemon
per job under an unprivileged host user, keeps the job's files on the host between
setup and cleanup, which root then has to handle with care, and needs unprivileged
user namespaces opened up on the host.

**Nothing carries over.** A job's files, its Docker images and containers, the runner
binaries it ran, any `.env` it wrote, processes and anything else it changed are in
its container or the container's inner Docker storage, and are removed with it.
These outlive a job, and no job can write them:

| Shared component | Why a job can't change it |
| --- | --- |
| The runner image | Root builds it on the host from pinned inputs (`scripts/ci-runner/image/Dockerfile`); every container starts from it, and a job's changes stay in that container's own layer. |
| `/opt/nest-ci-runner/container` (entrypoint, job check, repository) | Root-owned on the host, mounted read-only. |
| The host's kernel, Docker and sysbox | Shared by every container. This is what the container isolation relies on; keep them updated. |

Every job pulls its images again, since no image cache outlives a job. This costs
time, not trust: later jobs never rely on anything an earlier job left.

**Names per run.** Each smoke job sets `NEST_SMOKE_ID` to `<run id>-<attempt>-<group>`.
`tests/smoke_isolation.sh` appends it to every Compose project, network, container,
label and image name, and the Controller image is tagged
`nest-controller:ci-<run id>-<attempt>-<group>`. The test shards name their containers
`nest-ci-<run id>-<attempt>-shard-<N>-...`, and they publish on ports Docker picks.
Each job has a Docker daemon of its own anyway, on the pool as on GitHub-hosted
runners; the names keep jobs apart on any shared daemon.

## Host requirements

- A dedicated x64 machine used only for Nest CI, running Ubuntu 24.04 or later, with
  a kernel sysbox supports. The defaults (4 runners × 8 vCPU × 12 GB, 12 GB for the
  host) fit a 32 vCPU / 64 GB machine. `setup-runners.sh` refuses settings that don't
  fit the machine's memory or CPUs.
- Docker Engine, with its data root on a disk with room for the runner image and,
  through sysbox's storage (`SYSBOX_DATA_ROOT`), every running job's images.
  `provision-host.sh` installs Docker if it is missing, and leaves an existing
  installation's data root, log rotation and prune timers as they are. The runner
  image is the only image the kit adds outside containers; the host's own prune
  timer removes old ones after an upgrade.
- **Egress rules on the host** that stop the host and its containers from opening
  connections to private, CGNAT and link-local addresses (IPv4 and IPv6), loaded
  before Docker. The jobs need outbound HTTPS to GitHub and the package and image
  registries they use (Docker Hub, PyPI, the npm registry, Ubuntu and PostgreSQL apt
  mirrors, the Playwright browser downloads), and nothing private. The kit never
  changes the firewall.
- **No secrets or deployment credentials.** Nothing on it may reach a Nest
  deployment, Dokploy or an HPC cluster: no SSH keys, cloud credentials, Tailnet
  membership, database passwords or tokens other than the one registration token
  described below. Allow no inbound access except the operator's administration
  path.
- No host user runs jobs, and none needs the `docker` group: the units are root's,
  and the jobs run in the containers. A dedicated unprivileged runner account
  prepared for the rootless fallback can stay; the kit doesn't use it or its
  directories.

## The registration token

GitHub registration tokens expire after one hour, and every job gets a runner of its
own. So the host keeps one **fine-grained personal access token**. Before each job,
root uses it to create a just-in-time (JIT) runner configuration, valid for one
runner and one job.

### What the token is

- **Resource owner:** `cerulean-works`. **Repository access:** only
  `cerulean-works/nest`. **Permissions:** only the repository permission
  **Administration: Read and write**, which GitHub requires to register repository
  runners. No other permission.
- **Expiry:** 90 days at most, or the organization's policy if shorter. An
  organization owner approves it if the organization requires that.
- **Where it lives:** `/etc/nest-ci-runner/credential` on the host, owned by root,
  mode 0600, as a curl config header. `setup-runners.sh --credential` reads it from a
  root-only file or from the terminal with echo off. Only root's own scripts read
  it. It is never printed, logged, put on a command line or in the environment, and
  never inside a runner container: a container gets only its own single-use JIT
  configuration.

### What it can reach

GitHub's Administration permission covers repository creation, deletion, settings,
teams and collaborators. Besides registering, listing and removing this repository's
runners, a holder of the token could therefore:

- change the repository's settings, including branch protection and rulesets,
  Actions settings and the fork approval policy;
- add or remove collaborators and team access;
- archive, rename, transfer or delete the repository.

It can't read the repository's secrets, push code or reach any other repository. The
machine is meant to hold no secrets, and this token is the one exception. Two
things keep it away from jobs:

- **Root-only on the host, used only by root.** It is read only by the root-owned
  unit's scripts, outside any container. A job's container doesn't contain it, can't
  mount it and has no way to the host's root: its own root is an unprivileged user
  on the host.
- **Nothing for a job to plant.** Root never reads or runs anything a job wrote: it
  starts each container from the root-built image and removes it afterwards. A job
  can't leave anything behind for root, or for the next job, to trip over.

Rotate it before it expires, and at once if the machine may be compromised:

1. Create a new token with the same repository and single permission.
2. `sudo scripts/ci-runner/setup-runners.sh --credential` (or `--credential FILE`
   with a root-only file you delete afterwards). It checks that the new token can
   list the repository's runners before it replaces the old one. Running jobs aren't
   interrupted.
3. Revoke the old token under **Settings → Developer settings → Personal access
   tokens**.
4. If the machine may be compromised: also review the repository's settings,
   collaborators, rulesets and Actions runners, and remove runners you don't expect.

An expired or revoked token shows as `GitHub refused the registration` in
`journalctl -u 'nest-ci-runner@*'`, once a minute per runner. The runners stop
taking jobs, and jobs routed to the pool wait. Fall back first if that happens
during working hours.

### Organization runners

`RUNNER_SCOPE=org` registers the runners in an organization runner group instead.
The token is then an organization token whose only permission is the organization
permission **Self-hosted runners: Read and write**. That token can't touch the
repository's settings, but it can register runners with any labels into any runner
group of the organization. So no other workflow in the organization that holds
secrets may run on self-hosted labels. An organization owner creates the group under
**Organization settings → Actions → Runner groups**, with **Repository access** set
to *Selected repositories* with only `nest` and **Allow public repositories** turned
on. Set `RUNNER_GROUP` to its name, store the organization token with
`setup-runners.sh --credential`, and restart the runners. Everything else is the
same.

## Install

On the machine, as root, from a checkout of this repository:

```bash
sudo install -d -m 0755 /etc/nest-ci-runner
sudo install -m 0644 scripts/ci-runner/runner.conf.example /etc/nest-ci-runner/runner.conf
sudoedit /etc/nest-ci-runner/runner.conf   # RUNNER_VERSION, RUNNER_SHA256, sizes
sudo bash scripts/ci-runner/provision-host.sh
sudo bash scripts/ci-runner/setup-runners.sh
```

`provision-host.sh` installs Docker Engine if it is missing, and the sysbox release
pinned in `runner.conf` from its upstream `.deb`, after checking the `.deb`'s
SHA-256. The sysbox installer adds the `sysbox-runc` runtime to
`/etc/docker/daemon.json`, adds a `bip` and `default-address-pools` there if those
aren't set, and restarts Docker only if no container exists; otherwise, restart Docker
when it is idle. With `SYSBOX_DATA_ROOT`, it points sysbox's storage at that
directory. It refuses to change sysbox while runner containers are running.

`setup-runners.sh` does the following, touching only root-owned paths and its own
Docker objects:

- installs the kit's scripts in `/opt/nest-ci-runner/bin`, and the container
  entrypoint, the job check and the repository it accepts in
  `/opt/nest-ci-runner/container`;
- builds the runner image from `scripts/ci-runner/image/Dockerfile`: Ubuntu 24.04 by
  digest; the runner release you pinned, checked against its SHA-256; Docker Engine;
  Git, Python, shellcheck, the PostgreSQL 17 client tools and Chromium's system
  libraries at `uv.lock`'s Playwright version;
- creates a Docker network per runner;
- asks for the token if none is stored, then starts `nest-ci-runner@1` …
  `nest-ci-runner@N`.

Both scripts are safe to run again.

## Operate

```bash
systemctl status 'nest-ci-runner@*'          # one unit per runner
journalctl -u nest-ci-runner@2 -e            # registration and container start
docker ps --filter label=org.cerulean-works.nest-ci.runner   # the running jobs
```

**Upgrade the runner image.** Each job starts from the image, so keep
`RUNNER_VERSION` current: if GitHub requires a newer version, the runner updates
itself at the start of every job until you do. Put the new `RUNNER_VERSION` and
`RUNNER_SHA256` in `runner.conf`, or pull a new revision of this repository for a
new base image or Playwright version, and run
`sudo scripts/ci-runner/setup-runners.sh --upgrade`. Running jobs finish on the old
image; jobs that start afterwards use the new one. Check a manual run with
`NEST_CI_SELF_HOSTED=dispatch` if the change is large.

**Upgrade sysbox.** Set `NEST_CI_SELF_HOSTED` to `false`, wait for running jobs, stop
the runners (`sudo systemctl stop 'nest-ci-runner@*'`), put the new
`SYSBOX_VERSION` and `SYSBOX_SHA256` in `runner.conf`, run `provision-host.sh`, start
the runners again and set the variable back.

**Disk full.** A job's files live in its container and sysbox's storage until the
job ends. If the data disk fills, fall back, check `docker system df` and the
host's prune timer, and reduce `RUNNER_COUNT` or add disk.

**A runner or the machine crashed.** systemd restarts a runner whose container ended
and removes any container left behind before it starts a new one, so a crash
mid-job leaves only a failed job in GitHub. After a reboot the runners come back on
their own. If a runner keeps failing to start, read its journal:

- *the container's Docker daemon did not start*: the container's own dockerd failed
  under sysbox. Check `systemctl status sysbox` and the kernel's support for
  sysbox, then restart the runner.
- *GitHub refused the registration*: the token expired or was revoked. Rotate it.
- *no runner image yet* or *no Docker network*: run `setup-runners.sh` again.

A stale runner under the repository's **Settings → Actions → Runners** can be
removed there. The kit removes a runner that stopped before it took a job.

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
