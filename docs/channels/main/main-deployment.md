# Main development deployment

> [!WARNING]
> Main is Nest's **development and staging** deployment. It runs the `main` branch,
> unreleased, and can change, break or be reset without notice, including its
> database, sessions and Projects. It is not the hosted Early Access service: for
> that, use the [Release docs](https://docs.cerulean.works/nest/release/guide/quickstart).
> This page is published only in the `main` docs.

Use Main only if its operator gave you access, for example to try a change before
it is released. The [Quickstart](quickstart) in these docs walks through it step by
step; this page collects the settings.

## Addresses

| What | Main |
| --- | --- |
| Sign-in and Web Console origin | `https://main.nest.cerulean.works` |
| Web Console | `https://main.nest.cerulean.works/console` |
| Public gRPC gateway | `grpc.main.nest.cerulean.works:443`, verified TLS with a publicly trusted certificate |
| SDK to install | the development build, `cerulean-nest @ git+https://github.com/cerulean-works/nest@main`, or the exact commit Main runs (ask its operator) |

## Connect

In a terminal without settings from another connection:

macOS, Linux and WSL (bash):

```bash
unset NEST_PROFILE NEST_CONTROLLER_TLS_CA_FILE NEST_HOSTED_SESSION_ADDRESS NEST_PROJECT_ID
export NEST_AUTH_URL=https://main.nest.cerulean.works
export NEST_CONTROLLER_ADDRESS=grpc.main.nest.cerulean.works:443
export NEST_CONTROLLER_TLS=true
uv run nest login
uv run nest projects current
```

Windows (PowerShell):

```powershell
Remove-Item env:NEST_PROFILE, env:NEST_CONTROLLER_TLS_CA_FILE, env:NEST_HOSTED_SESSION_ADDRESS, env:NEST_PROJECT_ID -ErrorAction SilentlyContinue
$env:NEST_AUTH_URL = "https://main.nest.cerulean.works"
$env:NEST_CONTROLLER_ADDRESS = "grpc.main.nest.cerulean.works:443"
$env:NEST_CONTROLLER_TLS = "true"
uv run nest login
uv run nest projects current
```

A second `nest login` to Main replaces the account signed in there for every
terminal that shares the credentials file; see
[One account per sign-in origin](cli-login#one-account-per-sign-in-origin).

| Setting | Why |
| --- | --- |
| `NEST_AUTH_URL` | Sign in at Main's own origin. `nest login`, `nest auth status`, `nest logout` and `.remote()` then use Main's session |
| `NEST_CONTROLLER_ADDRESS` | Send calls to Main's public gateway. Without it, an SDK from `main` uses the hosted default, which is Release, and refuses Main's `NEST_AUTH_URL` |
| `NEST_CONTROLLER_TLS=true` | Required for a non-loopback address; the SDK never falls back to plaintext |
| No `NEST_PROFILE` | `NEST_PROFILE=hosted` selects the Release deployment and refuses Main's settings |

`grpc.main.nest.cerulean.works:443` is one of Main's own listed gateways, so the
SDK sends Main's session to it over TLS without `NEST_HOSTED_SESSION_ADDRESS`; that
override is only for unlisted addresses, so leave it unset. See
[Sign-in origin](configuration#sign-in-origin) for how the SDK decides which
session goes where.

## How Main differs from Release

- **Separate state.** Main has its own database: a Release session, Project,
  membership or approval does not exist on Main, and the reverse.
- **Unreleased SDK.** Install from `main`. An SDK from `main` can be incompatible
  with Release, and Release's pinned SDK with Main.
- **May be reset.** Do not keep results or Project setup on Main that you cannot
  recreate.

## Switch back to Release

macOS, Linux and WSL (bash):

```bash
unset NEST_AUTH_URL NEST_CONTROLLER_ADDRESS NEST_CONTROLLER_TLS
export NEST_PROFILE=hosted
```

Windows (PowerShell):

```powershell
Remove-Item env:NEST_AUTH_URL, env:NEST_CONTROLLER_ADDRESS, env:NEST_CONTROLLER_TLS -ErrorAction SilentlyContinue
$env:NEST_PROFILE = "hosted"
```

Then follow the [Release Quickstart](https://docs.cerulean.works/nest/release/guide/quickstart)
with its own install, in a separate uv project.
