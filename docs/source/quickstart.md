# Quickstart

<!-- Blocks between `channel:` markers are deployment-specific. This committed text
     is the Release deployment's, published for the `release` branch and `v*` tags.
     The `main` docs build replaces each block with docs/channels/main/quickstart/
     <name>.md (scripts/render_docs_channel.py). Edit both versions together. -->

<!-- channel:intro -->

Run a Python function on HPC with Cerulean-hosted Nest: install it, log in, write
`main.py` and run it. This page is for a member of the approved
[hosted Early Access pilot](early-access). Operators who run a Controller start at
the [Operator guide](index#operator-guide) instead.

> [!NOTE]
> Nest is in **Early Access**: a trusted pilot by invitation, not a public service,
> and the API may change before 1.0. From `v0.1.0a5` on, the hosted profile is the
> SDK's default, so no setting is needed; the commit pinned below predates that
> and still needs `NEST_PROFILE=hosted`. See
> [Hosted Early Access pilot](early-access) for what is available, current limits
> and why the SDK is pinned to one commit.

<!-- /channel:intro -->

## Before you start

| You need | Where it comes from |
| --- | --- |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Install it once. uv downloads Python 3.14 for you if it is missing |
| A Google account | You sign in to Nest with it |
| An eligible Project | An invitation from the Project's Owner or an Admin, admission to the Early Access cohort, and the operator's Provider approval and Platform grant. See [Who can join](early-access#who-can-join) |
| A fresh terminal | One without `NEST_*` settings from another connection. Otherwise see [Settings left over from another connection](early-access#settings-left-over-from-another-connection) |

<!-- channel:no-settings -->

No Tailscale, VPN, Controller address, certificate file or Project ID is needed.

<!-- /channel:no-settings -->

## 1. Install

<!-- channel:install -->

Create a project and add the Nest SDK at the Early Access commit, the one the
operator confirmed on the hosted Release deployment on 2026-11-29:

```bash
uv init --python 3.14 hello-nest
cd hello-nest
uv add "nest @ git+https://github.com/cerulean-works/nest@5aeb74acf464f80ad6da9433dfad79c9b64af486"
```

`uv.lock` now pins exactly this commit. Run every command below from this directory
with `uv run`. Install this commit, not `main`: the development build `@main` can
be incompatible with the hosted deployment. Do not install the planned release
`v0.1.0a5` until it is listed on the
[Releases page](https://github.com/cerulean-works/nest/releases): until then it is
only planned, and the install may fail. Once it is listed and your operator
announces it, see [Install with uv](installation#install-with-uv). This
commit has the blocking `.remote()` call used below, but not `.submit()`. See
[Install for the hosted Early Access pilot](installation#install-for-the-hosted-early-access-pilot).

<!-- /channel:install -->

## 2. Log in

<!-- channel:login -->

From `v0.1.0a5` on, the hosted profile is the SDK's default, so a fresh terminal
needs no setting: just `uv run nest login`. The Early Access commit installed
above predates that default, so with it, opt in to the hosted profile in this
terminal, then sign in:

```bash
export NEST_PROFILE=hosted
uv run nest login
```

```text
Signing in to Cerulean-hosted Nest at https://nest.cerulean.works (set NEST_AUTH_URL or pass --url for another Nest).
To sign in to Nest, open this link in a browser:

    https://nest.cerulean.works/auth/cli/approve?code=BCDF-GHJK

and check that it shows the code BCDF-GHJK.
Nest will never ask for your NCHC password or one-time code there.
Waiting for approval...
Signed in to Nest.
```

The hosted profile sends your calls to `grpc.nest.cerulean.works:443` over verified
TLS with the session from `https://nest.cerulean.works`. With the pinned commit, set
`NEST_PROFILE=hosted` in every new terminal you run Nest from; with `v0.1.0a5` and
later, a fresh terminal needs nothing.

<!-- /channel:login -->

Open the link on any device, sign in with Google, check that the page shows the
same code, and choose **Approve**. Then check which Project your calls will run in:

```bash
uv run nest projects current
```

```text
3f0c1a2b-4d5e-4f60-8a7b-9c0d1e2f3a4b (only eligible)
```

`only eligible` means the Controller just listed exactly one Project you may run
in, so Nest uses it: you need no Project ID. `saved` is a choice you made earlier
that the Controller still lists. If the line ends in `(NEST_PROJECT_ID)` instead,
it is your own override, printed without asking the Controller: use
`uv run nest projects list` to see the Projects you may actually run in. Either way
the Controller authorizes every call again when it runs. With several Projects or
none, see [Several Projects, or none](#several-projects-or-none).

## 3. Create main.py

`uv init` created a `main.py`. Replace its contents with:

```python
import nest


@nest.remote(cpu=1)
def compute(x):
    """Returns twice the input value."""
    return x * 2


print(compute.local(21))  # runs here
print(compute.remote(21))  # runs on HPC
```

## 4. Run

```bash
uv run python main.py
```

```text
42
42
```

The first `42` was computed on your machine, the second on the cluster:

- `.local()` (or calling `compute(21)` directly) runs the function in your own
  Python process.
- `.remote()` sends it to the Controller, which checks your session, your
  Project role and the operator's approvals, runs it as a Slurm job on your
  Project's HPC Platform with one CPU (`cpu=1`), and returns the result. It
  **blocks** until the job finishes, up to 900 seconds by default
  (`NEST_RPC_TIMEOUT`). A timeout does **not** cancel the Slurm job, and Nest never
  retries a call: do not simply rerun a call that timed out or lost its
  connection, because it may already have run. See
  [How a call behaves today](early-access#how-a-call-behaves-today).
- No GPU was requested, so the function **sees** no GPU (`CUDA_VISIBLE_DEVICES=""`,
  no NVIDIA passthrough). That is not the same as allocating none: the default
  worker script asks Slurm for one GPU (`#SBATCH --gpus-per-node=1`), so the job
  normally still **holds** one. Nest's admission reserves that GPU and counts it
  against the Project's GPU limit, and the cluster's own accounting may charge it.
  See
  [Run functions on GPUs](gpus#limitations) and
  [What is reserved](admission-limits#what-is-reserved).
- This call sends no dependency files, so it builds no environment. A call with
  `@nest.remote(project=...)` whose `pyproject.toml` and `uv.lock` are new to the
  cluster first builds their Python environment in a **separate Slurm job**, before
  the call's own job. That build job uses the resources of the deployed build script,
  whatever the call requests: one GPU and 12 CPUs, for up to 10 minutes, with the
  default `scripts/environment-smoke.sbatch`. It is charged to the same Project
  account. Later calls with the same files reuse the environment. See
  [Use project dependencies](project-dependencies).
- A blocking `.remote()` returns only the function's value. It gets no Nest
  execution ID, so `nest execution status` and `nest execution logs`, which take
  that ID, cannot follow it.

<!-- channel:detached -->

Detached executions (`.submit()`, whose handle's `.id` is that execution ID) are
not in the Early Access commit installed above. See
[Submit detached executions](detached-executions) for what a later release adds.

<!-- /channel:detached -->

<!-- channel:example -->

The same program, with the same pinned dependency declared inline, is
[`examples/hosted_remote.py`](https://github.com/cerulean-works/nest/blob/main/examples/hosted_remote.py).

<!-- /channel:example -->

## Several Projects, or none

`uv run nest projects list` shows the Projects you may run in on this Controller.

- **One:** nothing to do; Nest uses it.
- **Several:** the first call in a terminal asks you and remembers the answer, or
  choose ahead of time with `uv run nest projects select`. Scripts, CI and
  notebooks never prompt: set `export NEST_PROJECT_ID="<project-id>"` there (see
  [Runs without a terminal](early-access#scripts-ci-notebooks-and-other-runs-without-a-terminal)).
- **None:** you need an invitation, or the operator has not approved your Project
  yet. A call fails with `ProjectSelectionError` (`none_eligible`) and nothing
  runs. See [No eligible Project](early-access#no-eligible-project).

Details: [Choose the Project your calls run in](project-selection).

## If a call is refused

A refused call runs nothing and names the reason, for example
`AuthenticationRequiredError` (log in again) or `RemoteAccessDeniedError` (your
role or the Project's approval). A `ConfigError` naming `NEST_PROFILE=hosted` means
the terminal still has settings from another connection; without `NEST_PROFILE`,
such settings take precedence over the hosted default instead. See
[Troubleshooting](early-access#troubleshooting) and
[Access and onboarding errors](remote-errors#access-and-onboarding-errors).
`uv run nest auth status --check` shows whether your session is accepted, and
[Sign in from the command line](cli-login) explains where it is stored. Never
paste a token, session file or password into a script, a shell history or an
issue.

## Next steps

- [Hosted Early Access pilot](early-access): who can join, current limits,
  troubleshooting and a clean-client check for new machines.
- [Use project dependencies](project-dependencies) when your function imports
  packages from your uv project.
- [Run functions on GPUs](gpus) with `@nest.remote(gpu=1)`.
- [Handle remote errors](remote-errors) in your application.

<!-- channel:console -->

- [Manage Projects in the browser](console): members and invitations at
  `https://nest.cerulean.works/console`. Its *Connect* page may not show the
  hosted profile or the pinned commit yet; use the install command on this page.

<!-- /channel:console -->

- [Remote functions and resources](api/remote) for the full API.

## Other ways to connect

<!-- channel:other-ways -->

These are not part of the hosted Early Access path above. Use them only when they
apply to you, in a terminal without `NEST_PROFILE=hosted`. Each names its
Controller, which takes precedence over the hosted default:

<!-- /channel:other-ways -->

- *Cerulean-hosted Nest over its private Tailnet:* for existing private users and
  rollback, with settings from your operator; see
  [Private Tailnet path](hosted-connection#private-tailnet-path).
- *Staging pilots:* only with the exact settings the operator gives you.
- *Your organization's own Nest:* see [Use a self-hosted Nest](#use-a-self-hosted-nest).
- *No cluster, one machine:* see [Local development](#local-development-flow-no-session).

## Use a self-hosted Nest

For a Nest your organization runs, the operator gives you its sign-in origin and
Controller address. Use them instead of the hosted profile:

```bash
unset NEST_PROFILE NEST_CONTROLLER_TLS_CA_FILE NEST_HOSTED_SESSION_ADDRESS NEST_PROJECT_ID
export NEST_AUTH_URL="https://nest.example.com"   # or: nest login --url https://nest.example.com
export NEST_CONTROLLER_ADDRESS="controller.example.com:50051"
export NEST_CONTROLLER_TLS=true                   # false only on a trusted private network
```

For a private CA, also set `NEST_CONTROLLER_TLS_CA_FILE=/path/to/ca.pem`. Then
follow steps 1 to 4 without `export NEST_PROFILE=hosted`, installing the SDK
version your operator names. With `NEST_AUTH_URL` set, `nest login`, `nest auth status`,
`nest logout` and `.remote()` all use that Nest, and the Cerulean-hosted sign-in
is never contacted. Without it, a Controller other than the hosted one receives
no session at all. See [Sign-in origin](configuration#sign-in-origin).

## Local development flow (no session)

For development on one machine, run a Controller without a database, Slurm or
sign-in, and call it over loopback:

```bash
# terminal 1
export NEST_EXECUTOR=local
export NEST_CONTROLLER_BIND=127.0.0.1:50051
uv run python -m nest.controller
```

```bash
# terminal 2: unset the shared Controller's settings first
unset NEST_PROFILE NEST_CONTROLLER_ADDRESS NEST_CONTROLLER_TLS NEST_CONTROLLER_TLS_CA_FILE \
      NEST_AUTH_URL NEST_HOSTED_SESSION_ADDRESS NEST_PROJECT_ID
export NEST_PROFILE=local    # the local Controller, not the hosted default
uv run python main.py
```

`NEST_PROFILE=local` selects the local Controller at `127.0.0.1:50051` instead of
the hosted default. This Controller uses
`NEST_CONTROLLER_AUTH=none`: it has no sign-in, no Projects and no authorization,
and runs every call it receives as a subprocess of the Controller, with the
Controller's own Python environment. It is safe only on loopback or another
network where everyone who can connect is trusted with your account. Never expose
it to a shared network. See [Run a local Controller](local-controller).
