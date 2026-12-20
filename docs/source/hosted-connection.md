# Connect to Cerulean-hosted Nest

The SDK has a first-party **hosted connection profile**. It reaches Cerulean-hosted
Nest through its public gRPC gateway, `grpc.nest.cerulean.works:443`, over verified
TLS, with the session you get from `nest login` at `https://nest.cerulean.works`, the
hosted Web Console and sign-in origin.
It needs no VPN or Tailnet.

> [!IMPORTANT]
> Since **v0.1.0a5**, the hosted profile is the SDK's default: with no `NEST_*`
> setting, `.remote()` and `nest login` use Cerulean-hosted Nest, with no Tailnet,
> Controller address or certificate file. It is approved (H09, #90) for the trusted
> [hosted Early Access pilot](early-access): a pilot by invitation, not general
> availability. The profile grants no compute by itself.
>
> **Mixed versions.** Earlier SDKs keep the local default (`127.0.0.1:50051`) and
> need `export NEST_PROFILE=hosted`. That includes the Early Access commit `5aeb74a`
> (no `.submit()`) that the pilot installed before v0.1.0a5, although its package
> metadata already says `0.1.0a5`. The setting is harmless with v0.1.0a5 and later.
>
> The default is `nest.config.HOSTED_PROFILE_DEFAULT` (`True`). Setting it back to
> `False` in a later SDK is the rollback. Operators find the procedure in the
> [rollout runbook](hosted-rollout).

## The flow

Install the release `v0.1.0b1` from [PyPI](https://pypi.org/project/cerulean-nest/), once it is listed on the
[Releases page](https://github.com/cerulean-works/nest/releases) and the Release Console's *Connect* page shows it (see
[Install with uv](installation#install-with-uv)); with no `NEST_*` settings it uses
the hosted profile:

```bash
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

Do not install the development build (`@main`) for this profile: it can be newer
than, and incompatible with, the Release deployment this profile connects to; see
[Releases and `@main`](installation#releases-and-main).

```python
import nest


@nest.remote(cpu=1)
def compute(x):
    return x * 2


print(compute.remote(21))
```

1. The first call finds no session. On a terminal it opens the browser approval of
   [command-line sign-in](cli-login) (or run `nest login` beforehand). Without a
   terminal it fails with `AuthenticationRequiredError` and asks you to run
   `nest login`; nothing runs.
2. It [chooses your Project](project-selection): your saved choice, your only
   eligible Project, or a prompt.
3. It runs the call and **blocks** until the Slurm job finishes. Later calls reuse
   and refresh the stored session. A client timeout does not cancel the job; see
   [How a call behaves today](early-access#how-a-call-behaves-today).

## What the profile fixes

| Setting | Hosted profile |
| --- | --- |
| Controller | `grpc.nest.cerulean.works:443` |
| Transport | TLS 1.2+ verified against the system's public roots, for that name. A failed handshake, an untrusted or expired certificate, or another name is an error; the SDK **never** falls back to plaintext and never overrides the expected name. |
| Session | Only the session of `https://nest.cerulean.works`. Another `NEST_AUTH_URL` is a configuration error; a session from the retired origin `https://auth.nest.cerulean.works` is never moved over, so run `nest login` again. |
| Keepalive | HTTP/2 PINGs every 30 seconds while the SDK holds a connection for an operation, such as a `.remote()` call (`NEST_CONTROLLER_KEEPALIVE`). One unanswered for 10 seconds (`NEST_CONTROLLER_KEEPALIVE_TIMEOUT`) closes the dead connection, so the call fails then instead of at its deadline, and the next call reconnects. |
| Retries | None: the channel never sends a call twice |
| Deadline | `NEST_RPC_TIMEOUT` (900 s), at most 1200 s, the gateway's longest deadline (`grpc_timeout_header_max`) and idle limit. The SDK refuses a longer value. |

`NEST_PROFILE=hosted` cannot be combined with `NEST_CONTROLLER_ADDRESS`,
`NEST_CONTROLLER_TLS` or `NEST_CONTROLLER_TLS_CA_FILE`; the SDK refuses the mix
instead of guessing. Naming the gateway explicitly
(`NEST_CONTROLLER_ADDRESS=grpc.nest.cerulean.works:443`) applies the same rules:
`NEST_CONTROLLER_TLS=true` is required, and a custom CA file is refused.

## Other Controllers keep working

| You use | Set | The hosted session |
| --- | --- | --- |
| A self-hosted Nest | `NEST_CONTROLLER_ADDRESS`, `NEST_CONTROLLER_TLS` (or a CA file) and `NEST_AUTH_URL` for its sign-in | Never sent: only that Nest's session is |
| A local or stateless Controller | `NEST_PROFILE=local` (v0.1.0a5 and later); nothing with earlier SDKs | Never sent; no sign-in starts |
| The hosted Controller over the Tailnet (rollback, existing users) | The settings in [Private Tailnet path](#private-tailnet-path) | Sent, over the Tailnet only |

The hosted default applies only when nothing names a Controller. `NEST_PROFILE=local`,
an explicit `NEST_CONTROLLER_ADDRESS`, `NEST_CONTROLLER_TLS` or
`NEST_CONTROLLER_TLS_CA_FILE` always win over it. A `NEST_AUTH_URL` naming another
Nest, without its Controller, is refused rather than sent to the hosted gateway: name
that Nest's Controller too. A CI service identity is never sent by default: it needs
`NEST_PROFILE=hosted` or `NEST_AUTH_URL=https://nest.cerulean.works` (see
[GitHub Actions](github-actions)). A session is only ever sent to the Controllers its sign-in origin
applies to: a lookalike such as `grpc.nest.cerulean.works.example.org` or another
port is a custom Controller and gets nothing.

## Remaining permissions and behavior without a terminal

- Signing in needs a browser where you are signed in to Nest with Google; the CLI
  shows a link and a code, and never asks for HPC passwords.
- Running needs an invitation to a Project, the operator's Provider approval and a
  Platform grant for it. The SDK cannot grant any of these; `nest projects list`
  shows what you may use.
- Without a terminal (CI, batch jobs, notebook kernels) nothing prompts: sign in
  beforehand with `nest login`, and set `NEST_PROJECT_ID` when you have several
  Projects.

## Private Tailnet path

This path is **not** part of the Early Access first run. It is for existing users
the operator connected privately before the public gateway opened, and for
rollback if the operator withdraws the public route. It needs Tailscale: Tailnet
membership, or a share of the Controller node the operator sent you (see
[Share a Controller over Tailscale](tailscale-shared)).

In a new terminal, or after clearing settings left from another connection:

```bash
unset NEST_PROFILE NEST_CONTROLLER_TLS_CA_FILE NEST_HOSTED_SESSION_ADDRESS NEST_PROJECT_ID
tailscale ping nest-controller-release.tail8e5ba1.ts.net    # the Controller must answer
export NEST_AUTH_URL="https://nest.cerulean.works"
export NEST_CONTROLLER_ADDRESS="nest-controller-release.tail8e5ba1.ts.net:50051"
export NEST_CONTROLLER_TLS=false    # plaintext gRPC, only inside the encrypted Tailnet
```

In PowerShell:

```powershell
Remove-Item env:NEST_PROFILE, env:NEST_CONTROLLER_TLS_CA_FILE, env:NEST_HOSTED_SESSION_ADDRESS, env:NEST_PROJECT_ID -ErrorAction SilentlyContinue
tailscale ping nest-controller-release.tail8e5ba1.ts.net    # the Controller must answer
$env:NEST_AUTH_URL = "https://nest.cerulean.works"
$env:NEST_CONTROLLER_ADDRESS = "nest-controller-release.tail8e5ba1.ts.net:50051"
$env:NEST_CONTROLLER_TLS = "false"    # plaintext gRPC, only inside the encrypted Tailnet
```

Use exactly this MagicDNS name, never a Tailscale IP address copied from someone
else: the SDK sends the hosted session only to the hosted Controller's own names,
and refuses `NEST_AUTH_URL=https://nest.cerulean.works` together with any other
address.

`NEST_PROFILE` must be unset: the SDK refuses it together with an explicit
address. `NEST_CONTROLLER_TLS=false` is safe only because the Tailnet encrypts and
access-controls the connection; never set it for a Controller on the public
Internet. Install the SDK commit your operator names, then follow steps 2 to 4 of
the [Quickstart](quickstart). See
[Why these settings are explicit](configuration#why-the-hosted-controller-is-not-a-default).
