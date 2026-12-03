# Connect to Cerulean-hosted Nest

The SDK has a first-party **hosted connection profile**. It reaches Cerulean-hosted
Nest through its public gRPC gateway, `grpc.nest.cerulean.works:443`, over verified
TLS, with the session you get from `nest login` at `https://nest.cerulean.works`, the
hosted Web Console and sign-in origin.
It needs no VPN or Tailnet.

> [!IMPORTANT]
> The hosted profile is **not a default yet**. Without `NEST_PROFILE=hosted`,
> `.remote()` uses the local Controller (`127.0.0.1:50051`), as before. Members of
> the approved [hosted Early Access pilot](early-access) opt in explicitly with
> `NEST_PROFILE=hosted`; that is the path the [Quickstart](quickstart) follows. Early
> Access is a trusted pilot by invitation, not general availability, and grants no
> compute by itself.
>
> Making the profile the default is a separate, reviewed change of
> `nest.config.HOSTED_PROFILE_DEFAULT` that needs the H09 production rollout and
> security sign-off; turning it back off is the rollback. The gates, and their
> current status, are in the [rollout runbook](hosted-rollout).

## The flow

Install the SDK at the commit the hosted Release deployment runs (see
[Install for the hosted Early Access pilot](installation#install-for-the-hosted-early-access-pilot)),
and opt in:

```bash
uv add "nest @ git+https://github.com/cerulean-works/nest@5aeb74acf464f80ad6da9433dfad79c9b64af486"
export NEST_PROFILE=hosted   # needed until the hosted profile becomes the default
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
| Session | Only the session of `https://nest.cerulean.works`. Another `NEST_AUTH_URL` is a configuration error; a session from the earlier origin `https://auth.nest.cerulean.works` is never moved over, so run `nest login` again. |
| Keepalive | HTTP/2 PINGs every 30 seconds during a call (`NEST_CONTROLLER_KEEPALIVE`), never while idle |
| Retries | None: the channel never sends a call twice |
| Deadline | `NEST_RPC_TIMEOUT` (900 s), at most 1200 s, the gateway's idle limit |

`NEST_PROFILE=hosted` cannot be combined with `NEST_CONTROLLER_ADDRESS`,
`NEST_CONTROLLER_TLS` or `NEST_CONTROLLER_TLS_CA_FILE`; the SDK refuses the mix
instead of guessing. Naming the gateway explicitly
(`NEST_CONTROLLER_ADDRESS=grpc.nest.cerulean.works:443`) applies the same rules:
`NEST_CONTROLLER_TLS=true` is required, and a custom CA file is refused.

## Other Controllers keep working

| You use | Set | The hosted session |
| --- | --- | --- |
| A self-hosted Nest | `NEST_CONTROLLER_ADDRESS`, `NEST_CONTROLLER_TLS` (or a CA file) and `NEST_AUTH_URL` for its sign-in | Never sent: only that Nest's session is |
| A local or stateless Controller | Nothing (loopback default), or `NEST_PROFILE=local` once the hosted default is on | Never sent; no sign-in starts |
| The hosted Controller over the Tailnet (rollback, existing users) | The settings in [Private Tailnet path](#private-tailnet-path) | Sent, over the Tailnet only |

An explicit `NEST_CONTROLLER_ADDRESS` always overrides the hosted default, also
after H09. A session is only ever sent to the Controllers its sign-in origin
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

Use exactly this MagicDNS name, never a Tailscale IP address copied from someone
else: the SDK sends the hosted session only to the hosted Controller's own names,
and refuses `NEST_AUTH_URL=https://nest.cerulean.works` together with any other
address.

`NEST_PROFILE` must be unset: the SDK refuses it together with an explicit
address. `NEST_CONTROLLER_TLS=false` is safe only because the Tailnet encrypts and
access-controls the connection; never set it for a Controller on the public
Internet. Install the SDK commit your operator names, then follow steps 2 to 4 of
the [Quickstart](quickstart) without `export NEST_PROFILE=hosted`. See
[Why these settings are explicit](configuration#why-the-hosted-controller-is-not-a-default).

## Acceptance checklist (E08)

- [x] First-party hosted profile with verified TLS and no plaintext fallback
  (`tests/test_hosted_profile.py`: untrusted CA, wrong name and plaintext server all
  fail before any call reaches a Controller).
- [x] Explicit endpoint overrides, self-hosted deployments and local development
  unchanged; the Tailnet path kept for rollback.
- [x] Hosted sessions sent only to the hosted Controller; custom endpoints never
  receive them, even with `NEST_AUTH_URL` left set to the hosted issuer, unless the
  address is named again in `NEST_HOSTED_SESSION_ADDRESS` over TLS.
- [x] Installation, first-call sign-in, Project selection and execution without
  any `NEST_` setting, tested with the default switched on in the test only.
- [x] The hosted default stays inactive (`HOSTED_PROFILE_DEFAULT = False`) until H09.
- [ ] Staged validation against the live pilot gateway from an outside client
  without Tailscale (gates C1 and C2 of the
  [rollout runbook](hosted-rollout#evidence-matrix), run R5), then H09. The
  operator-confirmed signed-in remote call through `grpc.nest.cerulean.works:443`
  at commit `5aeb74acf464f80ad6da9433dfad79c9b64af486` on 2026-11-29 is historical
  evidence for the Early Access pilot. It does not replace an independent outside
  client, the [clean-client check](early-access#clean-client-check-for-an-approved-partner)
  or H09.
