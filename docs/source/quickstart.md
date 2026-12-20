# Quickstart

<!-- Blocks between channel markers are deployment-specific. This committed text is the Release deployment's, published for the release branch and v* tags. The main docs build replaces each block with docs/channels/main/quickstart/NAME.md (scripts/render_docs_channel.py). Edit both versions together. -->

<!-- channel:intro -->

Run a Python function on HPC with Cerulean-hosted Nest: install it, log in, write
`main.py` and run it. This page is for a member of the approved
[hosted Early Access pilot](early-access). Operators who run a Controller start at
the [Operator guide](index#operator-guide) instead.

> [!NOTE]
> Nest is in **Early Access**: a trusted pilot by invitation, not a public service,
> and the API may change before 1.0. See
> [Hosted Early Access pilot](early-access) for what is available and current
> limits.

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

Install the release `v0.1.0b1` from [PyPI](https://pypi.org/project/cerulean-nest/) once it is listed on the
[Releases page](https://github.com/cerulean-works/nest/releases) and the Release Console's *Connect* page shows it. Create a project
and add the Nest SDK at that release:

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

`uv.lock` now pins the release. Run every command below from this
directory with `uv run`. Install the release, not `main`: the development build
`@main` can be incompatible with the hosted deployment. See
[Install with uv](installation#install-with-uv).

<!-- /channel:install -->

## 2. Log in

<!-- channel:login -->

Sign in:

```bash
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

Since `v0.1.0a5` the hosted profile is the SDK's default: with no `NEST_*`
settings, it sends your calls to `grpc.nest.cerulean.works:443` over verified TLS with the session from
`https://nest.cerulean.works`.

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
in, so Nest uses it: you need no Project ID.

If you may run in **several** Projects, the command instead exits with an error
that lists them. Save the one to run in, by ID or by a name only it has, and check
again:

```bash
uv run nest projects use 3f0c1a2b-4d5e-4f60-8a7b-9c0d1e2f3a4b
uv run nest projects current
```

```text
3f0c1a2b-4d5e-4f60-8a7b-9c0d1e2f3a4b (saved)
```

In a terminal, `uv run nest projects select` asks you by name instead. `saved` is a choice you made earlier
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

While `.remote()` waits, Nest reports each phase of the call on **stderr**, so
your program's own output on stdout stays as it was:

```text
nest: Submitted to Nest (execution 4795d3a88c544e069e0be05db9626b03)
nest: Queued on Slurm (job 12345)
nest: Running (job 12345)
nest: Finished in 41s
```

A call with a Python environment also shows how it became ready: `Environment ready
(cached)`, or on a first run `Building Python environment…` and
`Environment built in …` (the recorded time of the build job), then its worker
job queued and running like any other call. A job so short that it queued and
finished between two checks is named once as `Ran on Slurm (job N)`. In a terminal the
current phase is one updating line with a spinner and the elapsed time; in CI or
a pipe each phase is a plain line. If the call fails, the last line names the phase
it failed in and links to its page in the Console. To run quietly, set
`NEST_PROGRESS=off`: nothing is printed (see [Configuration](configuration#client)).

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
- Outside a uv project this call sends no dependency files, so it builds no
  environment. A call from a project whose `pyproject.toml` and `uv.lock` (found
  from the calling code, like the source) are new to the cluster first builds their Python environment in a **separate Slurm job**, before
  the call's own job. That build job uses the resources of the deployed build script,
  whatever the call requests: one GPU and 12 CPUs, for up to 10 minutes, with the
  default `scripts/environment-smoke.sbatch`. It is charged to the same Project
  account. Later calls with the same files reuse the environment. See
  [Use project dependencies](project-dependencies).
- A blocking `.remote()` returns only the function's value, but the SDK logs the
  call's Nest execution ID once at INFO, `nest.client.last_execution_id()` returns
  it, and an exception raised after admission carries it as `exc.execution_id`.
  `nest execution status` and `nest execution logs` take that ID; see
  [Follow a blocking call by its execution ID](remote-errors#follow-a-blocking-call-by-its-execution-id).

<!-- channel:detached -->

Use `.submit()` to submit a call now and collect its result later: its handle's
`.id` is that execution ID. See [Submit detached executions](detached-executions).

<!-- /channel:detached -->

<!-- channel:example -->

The same program, with the same release dependency declared inline, is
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
  `https://nest.cerulean.works/console`. Its *Connect* page shows the install
  command for this deployment; if it differs from this page, use this page.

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
Controller address. Save them as a profile in `~/.config/nest/config.toml`
(`$XDG_CONFIG_HOME/nest/config.toml` when that is set), on every system:

```toml
[profiles.work]
auth_url = "https://nest.example.com"
controller_address = "controller.example.com:50051"
controller_tls = true            # false only on a trusted private network
```

Then choose it, in any shell:

```bash
nest profile use work            # nest profile use hosted switches back
```

The choice holds in every shell, so there is nothing to export. `NEST_*` settings
in the environment still win over the profile key by key, but an old
`NEST_CONTROLLER_ADDRESS`, `NEST_CONTROLLER_TLS`, `NEST_CONTROLLER_TLS_CA_FILE` or
`NEST_AUTH_URL` left in a shell is refused by name rather than mixed with the
profile: remove it from your shell's startup file and open a new terminal. See [Connection profiles](configuration#connection-profiles).

For a private CA, also add `controller_tls_ca_file = "/path/to/ca.pem"`. Then
follow steps 1 to 4, installing the SDK version your operator names. With the
profile in use, `nest login`, `nest auth status`, `nest logout` and `.remote()`
all use that Nest, and the Cerulean-hosted sign-in is never contacted. Without it, a Controller other than the hosted one receives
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

In PowerShell:

```powershell
# terminal 1
$env:NEST_EXECUTOR = "local"
$env:NEST_CONTROLLER_BIND = "127.0.0.1:50051"
uv run python -m nest.controller
```

In a new terminal, without another Nest's `NEST_*` settings:

```bash
# terminal 2
NEST_PROFILE=local uv run python main.py   # or once: nest profile use local
```

In PowerShell:

```powershell
# terminal 2
$env:NEST_PROFILE = "local"
uv run python main.py
```

`NEST_PROFILE=local` selects the local Controller at `127.0.0.1:50051` instead of
the hosted default. This Controller uses
`NEST_CONTROLLER_AUTH=none`: it has no sign-in, no Projects and no authorization,
and runs every call it receives as a subprocess of the Controller, with the
Controller's own Python environment. It is safe only on loopback or another
network where everyone who can connect is trusted with your account. Never expose
it to a shared network. See [Run a local Controller](local-controller).
