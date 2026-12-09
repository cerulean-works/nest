# Hosted Early Access pilot

Cerulean-hosted Nest is open to a small, **approved Early Access cohort** of trusted
partners. This page explains who can use it, how it behaves today, what to do when
something goes wrong, and how to check a new machine end to end. The four commands
themselves are in the [Quickstart](quickstart).

> [!IMPORTANT]
> Early Access is a **trusted pilot by invitation**, not a public or self-service
> service. Signing in gives you no compute: every call still needs an eligible
> Project that an operator approved. Nest runs your code as trusted Python under a
> shared HPC account; it is not built to isolate untrusted code or untrusted users
> from each other.

## What is available today

| Item | Value |
| --- | --- |
| SDK to install | Early Access commit `5aeb74acf464f80ad6da9433dfad79c9b64af486` of `cerulean-works/nest` (package version `0.1.0a5`), with Python 3.14 and uv. Blocking `.remote()` only: it has no `.submit()` |
| Sign-in and Console | `https://nest.cerulean.works` |
| gRPC endpoint | `grpc.nest.cerulean.works:443`, verified TLS against public roots |
| Connection setting | With this commit, `export NEST_PROFILE=hosted` in each terminal: it predates the hosted default. None with the `v0.1.0a5` release or later |

**Why this commit.** On 2026-11-29 the operator confirmed that the Release
deployment ran this exact commit, that its public gateway served verified TLS on
`grpc.nest.cerulean.works:443`, and that a signed-in SDK at this commit returned a
remote result there, with rate and resource limits enforced. That is a historical
check, not a live one made when you read this page.

**The Release Controller is newer than this SDK.** The Release Controller has since
been updated (to `ad64942`). A newer SDK has not yet been verified against it, so
the Quickstart keeps this commit, which still has the blocking `.remote()` call it
uses. The pin changes only after the maintainer approves a new compatible commit
and the operator announces it.

**Why a commit and not a tag.** Do not install the planned pre-release
`v0.1.0a5` until it is listed on the
[Releases page](https://github.com/cerulean-works/nest/releases): until then it is
only planned, and the install may fail. Once it is listed, the pin changes only
when the maintainer approves and the operator announces it. The development build `@main`
moves with every merge and can be incompatible with the Release deployment, so it
is no substitute. A full commit hash names exactly one tree, which is what the
Quickstart installs. See [Install Nest](installation#install-for-the-hosted-early-access-pilot).

**Not part of Early Access yet:**

- The **zero-env hosted default**. H09 approved it for this pilot (#90), and the
  `v0.1.0a5` release makes the hosted profile the SDK's default, so no setting is
  needed. The pinned commit predates that change, although it reports package
  version `0.1.0a5`: with it, `.remote()` without `NEST_PROFILE=hosted` still calls
  a local Controller at `127.0.0.1:50051`.
- Detached execution (submit now, collect later), cancellation from the SDK and
  lifecycle reconciliation ([Submit detached executions](detached-executions))
  came after this commit. The Release Controller includes them, but the pinned SDK
  has no `.submit()`, and they have not been validated on the live deployment.
  Only the blocking `.remote()` call described below is part of Early Access.
- The Console's *Connect* page may not show the hosted profile or this commit yet.
  Follow the Quickstart, not the Console, for the install command.
- The tagged release `v0.1.0a5` and its tagged docs. See
  [Move to a tagged release later](#move-to-a-tagged-release-later).

## Who can join

You can run remote calls once **all** of these hold. Each is granted by a person;
nothing in the SDK can grant it.

1. **Invitation to a Project.** A Project's Owner or Admin invites you by email or
   Invite Link, and you accept it signed in with Google. Your role must allow running
   (Owner, Admin or Member; a Viewer cannot run). See
   [Get access to a Project](get-access).
2. **Trusted cohort.** Cerulean admits the partner group to the Early Access
   pilot. This is **operator policy**, not a separate server-side check: no per-user
   allowlist on the gateway or the Controller decides who may run. The operator
   applies the policy through the Project memberships, approvals and grants below,
   which are what the server enforces. The operator may also mark you as a pilot
   user so the Console shows you the hosted profile; that mark only changes what
   the Console shows, and grants no access and revokes none.
3. **Provider approval.** The operator approves your Project for the hosted
   Controller's Provider.
4. **Platform grant and Slurm account.** The operator grants your Project the HPC
   Platform and links a Slurm account that a call naming no account can charge.

When these hold, the Project is **eligible**: `uv run nest projects list` shows it.
On every call the Controller checks your session, your Project membership and
role, the Provider approval, the Platform grant and Slurm account, and the
admission limits (items 1, 3 and 4), so access revoked there is refused at the next
call and nothing runs. Item 2 is not checked at run time.

**Leaving the pilot (operators).** Removing a user's Console pilot mark
(`nest-db pilot revoke`) does not stop them running. To end someone's access, remove
their Project membership, withdraw the Project's Provider approval or Platform
grant, or revoke their session or disable their account, as applicable. Then
confirm that a call is refused. Live tests of those refusals on the hosted
deployment are still pending (see the [rollout runbook](hosted-rollout)), so access
isolation is not yet established there.

## How a call behaves today

- **`.remote()` blocks.** It returns only when the Slurm job has finished, or raises
  an error. Your program waits the whole time, including time spent in the Slurm
  queue.
- **The client gives up after `NEST_RPC_TIMEOUT`** (900 seconds by default; the
  hosted profile accepts at most 1200 seconds, the gateway's idle limit). That
  raises `RpcTimeoutError`.
- **A timeout does not cancel the Slurm job.** Neither the client's deadline nor the
  Controller's polling deadline stops a job that was already submitted: it can keep
  running and charging its Project after your program has given up.
- **Do not blindly retry an ambiguous call.** Nest never resends a call by itself.
  After an `RpcTimeoutError`, a `SubmissionUnknownError`, an `ExecutionTimeoutError`,
  a dropped connection or a killed process, you cannot tell from the client whether
  a job ran. Running the program again may start a second job. Contact your operator
  with the time of the call and any job ID in the error before retrying. See
  [Infrastructure failures and timeouts](remote-errors#infrastructure-failures-and-timeouts).
- **A CPU-only call may still reserve a GPU.** `@nest.remote(cpu=1)` hides GPUs
  from your function, but the platform's default worker script asks Slurm for one
  GPU per job, so the job normally still holds one. Nest counts it against your
  Project's GPU limit and the cluster's accounting may charge it. See
  [Run functions on GPUs](gpus#limitations).
- **Limits.** The pilot limits how many calls each User and Project may have in
  flight and how often you may submit; a refusal names the limit and nothing runs.
  See [Admission limits for the trusted pilot](admission-limits).
- **Your code must be trusted.** It runs on a shared HPC account. Do not run code
  you would not run on your own account there.

## Troubleshooting

### Settings left over from another connection

The hosted profile fixes the Controller, its TLS settings and the sign-in origin, so
the SDK refuses a terminal that also names another Controller instead of guessing:

```text
nest.config.ConfigError: Invalid Nest configuration:
  - NEST_PROFILE=hosted fixes the Controller and its TLS settings; unset NEST_CONTROLLER_ADDRESS, or unset NEST_PROFILE to use a custom Controller
```

This happens after a private Tailnet connection, a staging pilot, a self-hosted Nest
or an old shell profile. Without `NEST_PROFILE` (the `v0.1.0a5` release and later),
such leftovers are not refused: an explicit Controller setting always wins over the
hosted default, so calls go to the Controller it names. Either way, open a new
terminal, or clear those settings and set the profile again (harmless with
`v0.1.0a5`, needed with the pinned commit):

```bash
unset NEST_AUTH_URL NEST_CONTROLLER_ADDRESS NEST_CONTROLLER_TLS NEST_CONTROLLER_TLS_CA_FILE \
      NEST_HOSTED_SESSION_ADDRESS NEST_PROJECT_ID
export NEST_PROFILE=hosted
```

Also remove those `export` lines from `~/.bashrc`, `~/.zshrc` or a `.env` file that
your tools load, or they come back in the next terminal. `NEST_PROJECT_ID` is
cleared too because it overrides the Project choice; set it again only if you chose
that Project for the hosted Controller on purpose.

### Expired session, or signed in to the wrong origin

`AuthenticationRequiredError`, or `uv run nest auth status --check` reporting that
the session is not accepted, means the session expired or was revoked. Sign in
again with `uv run nest login`. A session from the retired origin
`https://auth.nest.cerulean.works` belongs to a different deployment and is never
sent to the hosted gateway, and `NEST_AUTH_URL` set to any origin other than
`https://nest.cerulean.works` is refused together with the profile. Unset
`NEST_AUTH_URL` and log in again. See [Sign in from the command line](cli-login).

### Several eligible Projects

`uv run nest projects list` shows more than one Project. In a terminal, the first
call asks which one and remembers the answer; choose ahead of time with
`uv run nest projects select`. See [Choose the Project your calls run in](project-selection).

### No eligible Project

`uv run nest projects list` is empty and a call raises `ProjectSelectionError`
(`none_eligible`): one of the conditions in [Who can join](#who-can-join) is
missing. Check that you accepted the invitation with the same Google account you
log in with, then send your operator your Nest User ID (the `user:` line of
`uv run nest auth status`) and the Project name. Never send your session file or a
token.

### Scripts, CI, notebooks and other runs without a terminal

Nothing prompts without a terminal:

- Sign in beforehand, interactively, with `uv run nest login` on the same machine
  and account. Without a session, a call raises `AuthenticationRequiredError`
  instead of opening a browser.
- With several eligible Projects, set the Project explicitly; otherwise the call
  raises `ProjectSelectionError` (`ambiguous`) and lists them:

  ```bash
  export NEST_PROFILE=hosted
  export NEST_PROJECT_ID="<project-id>"    # from `uv run nest projects list`
  ```

- Keep the session file private. Do not copy it into CI secrets or containers you
  share. Ask your operator before running Nest from CI.

### Cannot connect to the hosted gateway

A `ConnectionError` that starts `Cannot connect to Cerulean-hosted Nest (Release) at
grpc.nest.cerulean.works:443 over verified TLS` means the gateway did not take the
call. The hosted connection needs no VPN or Tailnet. Check, in order:

1. `uv run nest auth status --check`: whether Nest is up and accepts your session.
2. `uv run python scripts/verify-public-grpc.py grpc.nest.cerulean.works:443` from a
   Nest checkout: TLS and the gateway, without sending a session or running anything.
3. That your network allows outgoing HTTPS (port 443).

If all of these pass, the gateway may be refusing connections for a while: try again
later or tell your operator. If the message says the call did not reach the
Controller (gRPC reported that no connection was established), nothing was
submitted. If it says a job may still be running, for example after a timeout
during a long call, do not retry blindly (see [How a call behaves today](#how-a-call-behaves-today)). See
[Connection failures](remote-errors#connection-failures).

### A call is refused

A refused call runs nothing and names its reason, for example
`RemoteAccessDeniedError` for your role or the Project's approval, or a
`RESOURCE_EXHAUSTED` limit. See
[Access and onboarding errors](remote-errors#access-and-onboarding-errors).

## Clean-client check for an approved partner

Run this once on a new machine, with the operator's agreement, to confirm that
onboarding works without any private setting. It submits **one** small Slurm job,
so agree on a time with the operator first.

1. Use a machine or user account with no Nest settings: `env | grep '^NEST_'`
   prints nothing, and no shell profile or `.env` file sets one. Do not connect to a
   Tailnet; nothing in this check needs it.
2. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and follow
   the [Quickstart](quickstart) exactly, with no extra settings and no Project ID.
3. Check the installed commit:

   ```bash
   grep -A2 '^name = "nest"' uv.lock    # must show 5aeb74acf464f80ad6da9433dfad79c9b64af486
   ```

4. After `uv run nest login`, `uv run nest projects current` ends in
   `(only eligible)` or `(saved)`, never `(NEST_PROJECT_ID)`.
5. `uv run python main.py` prints `42` twice. Note the time.
6. Send the operator the time, the date, your Nest User ID and the output. Never
   send tokens, the session file or HPC credentials. The operator confirms on their
   side that exactly one job ran for that call and that it finished.

Until an operator has confirmed such a run for your cohort, treat onboarding as
untested for you.

## Move to a tagged release later

When `v0.1.0a5` is listed on the
[Releases page](https://github.com/cerulean-works/nest/releases) and the operator
announces that the Release deployment runs it, change the commit in
`pyproject.toml` to `v0.1.0a5` as described in
[Install with uv](installation#install-with-uv). That release makes the hosted
profile the SDK's default, so `NEST_PROFILE=hosted` is no longer needed; keeping it
is harmless.
