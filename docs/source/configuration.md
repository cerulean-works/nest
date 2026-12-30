# Environment variables and defaults

This page is the reference for every Nest setting, for users of the SDK and CLI
and for operators of a Controller.

Nest is configured through environment variables. The same names work for a
native process (`python -m nest.controller`), Docker Compose, and Dokploy. No project
checkout or `.env` file is required: Compose reads `.env` only as a convenience, and
a native process reads only its own environment. A Controller can instead read its
non-secret settings from a TOML file, with each environment variable still
overriding its key; see [Controller configuration file](controller-config-file).
Credentials can be given directly in the environment or as files; see
[Credential sources](#credential-sources). They never belong in the repository.

Every entry point reads settings through `nest.config`. The Controller validates the
whole environment before it starts listening and reports **every** problem at once,
each naming the variable to change, then exits with status 2 (status 3 means a
configured database is unreachable or not migrated):

```text
ERROR nest.controller pid=7 request_id=- Invalid Nest configuration:
  - NEST_SSH_TIMEOUT must be a positive number of seconds, got '0'
  - Slurm execution requires: NEST_SLURM_HOST, NEST_SLURM_WORKDIR (or define HPC Platforms with NEST_PLATFORMS)
```

An empty value means unset. Error messages never repeat secret values
(`NEST_DATABASE_PASSWORD`, `NEST_SSH_PRIVATE_KEY`, `NEST_TLS_KEY`,
`NEST_DATABASE_SSLKEY_DATA`, `NEST_SMTP_PASSWORD`, `NEST_GOOGLE_CLIENT_SECRET`,
`NEST_ARCHIVE_S3_SECRET_ACCESS_KEY`, `NEST_FILES_S3_SECRET_ACCESS_KEY`, the password
and query of `NEST_DATABASE_URL`). The
Controller logs a redacted `Controller configuration {...}` line at startup, and
its log handler masks inline passwords and keys if any message ever contains them.

## Credential sources

Every credential and every file a tool needs can come from either a direct
environment value or a file. The two forms of a pair are mutually exclusive:

| Direct value | File form | Kind |
| --- | --- | --- |
| `NEST_DATABASE_PASSWORD` | `NEST_DATABASE_PASSWORD_FILE` | One-line secret |
| `NEST_GOOGLE_CLIENT_SECRET` | `NEST_GOOGLE_CLIENT_SECRET_FILE` | One-line secret |
| `NEST_SMTP_PASSWORD` | `NEST_SMTP_PASSWORD_FILE` | One-line secret |
| `NEST_ARCHIVE_S3_SECRET_ACCESS_KEY` | `NEST_ARCHIVE_S3_SECRET_ACCESS_KEY_FILE` | One-line secret |
| `NEST_FILES_S3_SECRET_ACCESS_KEY` | `NEST_FILES_S3_SECRET_ACCESS_KEY_FILE` | One-line secret |
| `NEST_TLS_CERT`, `NEST_TLS_KEY` | `NEST_TLS_CERT_FILE`, `NEST_TLS_KEY_FILE` | PEM |
| `NEST_DATABASE_SSLROOTCERT_DATA`, `NEST_DATABASE_SSLCERT_DATA`, `NEST_DATABASE_SSLKEY_DATA` | `NEST_DATABASE_SSLROOTCERT`, `NEST_DATABASE_SSLCERT`, `NEST_DATABASE_SSLKEY` | PEM |
| `NEST_SMTP_CA` | `NEST_SMTP_CA_FILE` | PEM |
| `NEST_SSH_PRIVATE_KEY` | `NEST_SSH_IDENTITY_FILE` | PEM or OpenSSH key |
| `NEST_SSH_KNOWN_HOSTS_DATA` | `NEST_SSH_KNOWN_HOSTS` | `known_hosts` lines |
| `NEST_SSH_CONFIG` (container, Mode A) | `config` in the mounted `NEST_SSH_DIR` | SSH configuration |
| `NEST_PLATFORMS_ENV` | The `NEST_PLATFORM*` variables, or a Compose `env_file` | `NAME=value` lines |

The naming follows one rule: the direct form drops `_FILE`. A path setting named
after a libpq or OpenSSH option has no `_FILE`, so its direct form adds `_DATA`.

- **Unset and empty** values, including only spaces, mean unset.
- **Both forms set** is an error naming both variables; the value is never shown.
- **Files** must be absolute, readable, UTF-8 and not empty. A private key file
  must not be readable by group or others.
- **Nest's own messages about the file of a secret or of the TLS or database client
  certificate** name the setting and leave its value out. A message of libpq or OpenSSH
  about a file they read later can have its path. `nest-controller config show` shows the path only if that file exists, otherwise
  `<set, but no such file>` or `<set, but not an absolute path>`.
- **A one-line secret of fewer than 8 characters,** or such a `password` or `sslpassword`
  in `NEST_DATABASE_URL` (counted as libpq decodes it), can't be masked in the logs. The Controller warns at startup and names the setting.
- **One-line secrets** are trimmed. A line break inside one is an error. Any
  other character is allowed: the database password goes to libpq as its own
  keyword, never spliced into `NEST_DATABASE_URL`.
- **Multiline values** accept real line breaks or the two characters `\n`.
  Carriage returns are dropped and one final newline is added. Inline PEM must
  contain the matching `BEGIN CERTIFICATE` or `PRIVATE KEY` marker.

Tools that only read files get private generated copies. libpq's TLS files and
Mode B SSH files go into a new `0700` directory under the temporary directory
(tmpfs in the Compose deployments), and the container entrypoint writes Mode A SSH
files into the tmpfs `~/.ssh` (see
[Deploy on Dokploy from environment variables](dokploy#how-each-credential-is-delivered)).
gRPC TLS and the SMTP CA are passed as bytes, so they are never written. SSH,
`scp` and local workers start without any of these variables in their
environment.

A direct value is visible to anyone who can inspect the process or container
environment. Prefer the file form where a secret-file mount is available; see
[Security trade-offs](dokploy#security-trade-offs).

## Client

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_CONTROLLER_ADDRESS` | Unset: the [hosted gateway](hosted-connection) since v0.1.0a5 (`127.0.0.1:50051` with `NEST_PROFILE=local` or a TLS setting) | Controller `host:port` for each remote call. Setting it always overrides the hosted default. The only remote default is the hosted gateway over verified TLS; no plaintext or Tailnet address is ever a default. Release's verified private address is its Tailscale MagicDNS name, `nest-controller-release.tail8e5ba1.ts.net:50051` (Main's is `nest-controller.tail8e5ba1.ts.net:50051`, with Main's origin only); see [below](#why-the-hosted-controller-is-not-a-default). |
| `NEST_RPC_TIMEOUT` | `900` | Seconds allowed for each `Execute` RPC. Must be a positive number. When it expires, the call raises `RpcTimeoutError`. At most 1200 through a Cerulean-hosted public gateway (`NEST_PROFILE=hosted`, `grpc.nest.cerulean.works:443`, Main's `grpc.main.nest.cerulean.works:443`, or a staging gateway named in `NEST_HOSTED_SESSION_ADDRESS`): the gateway ends every call after 1200 s (`grpc_timeout_header_max`), even with time left, so the SDK refuses a longer value there. Direct connections, such as a Tailnet name, have no such limit. |
| `NEST_CONTROLLER_TLS` | `false` for loopback, `true` when a CA file is set | Use a TLS channel with server certificate verification. Accepts `true`/`false`, `1`/`0`, `yes`/`no`, `on`/`off`. |
| `NEST_CONTROLLER_TLS_CA_FILE` | Unset | Absolute path to PEM roots for the Controller's certificate. With TLS enabled, an unset file uses gRPC's default trust roots. |
| `NEST_PROJECT_ID` | Unset | ID of the Project your calls run in, sent as `x-nest-project-id` metadata. Always wins. When unset, a Controller with session authentication is asked which Projects you may run in, and the SDK uses your saved choice, the only eligible Project, or asks on a terminal; see [Choose the Project your calls run in](project-selection). |
| `NEST_PROFILE` | Unset: `hosted` when no Controller setting is set (v0.1.0a5 and later) | `hosted` uses the [hosted connection profile](hosted-connection): verified TLS to `grpc.nest.cerulean.works:443` with the hosted session. It cannot be combined with `NEST_CONTROLLER_ADDRESS`, `NEST_CONTROLLER_TLS`, `NEST_CONTROLLER_TLS_CA_FILE` or another `NEST_AUTH_URL`. `local` uses the local Controller (`127.0.0.1:50051`) or the one `NEST_CONTROLLER_ADDRESS` names: the one-line way back for private and self-hosted users. Unset, the hosted profile is the default (`nest.config.HOSTED_PROFILE_DEFAULT`) unless `NEST_CONTROLLER_ADDRESS`, `NEST_CONTROLLER_TLS` or `NEST_CONTROLLER_TLS_CA_FILE` is set. SDKs before v0.1.0a5 default to `local` and need `hosted` explicitly. |
| `NEST_CONTROLLER_KEEPALIVE` | `30` with the hosted profile or a Cerulean-hosted public gateway the SDK knows (`grpc.nest.cerulean.works:443`, `grpc.main.nest.cerulean.works:443`), else `0` | Seconds between HTTP/2 keepalive PINGs, `0` (off) or 20 to 300. A PING left unanswered for `NEST_CONTROLLER_KEEPALIVE_TIMEOUT` closes the connection: its calls fail with `UNAVAILABLE` then, instead of at their deadline, and the next call reconnects. Through a public gateway the SDK PINGs while it holds a connection for an operation (a `.remote()` call, a status read, a wait), even between calls, since the gateway's Envoy answers them. To any other address, a Tailnet name or a staging gateway named only in `NEST_HOSTED_SESSION_ADDRESS` included, it PINGs only during a call: a Controller reached directly refuses PINGs more often than every 20 seconds and any PING with no call open, and an older Controller without that 20-second floor refuses them more often than every 5 minutes, so leave it off for those. |
| `NEST_CONTROLLER_KEEPALIVE_TIMEOUT` | `10` | Seconds to wait for the answer to a keepalive PING before the connection counts as dead, 5 to 60. Raise it on a slow or congested link. Ignored when `NEST_CONTROLLER_KEEPALIVE` is `0`. It also applies to a keepalive set for a direct connection: before #350 such a connection waited up to 60 s (grpc's PING timeout). A connection that fails this way is a lost connection: a job the Controller already accepted keeps running, and the SDK never resends the call. |
| `NEST_PREFERENCES_FILE` | `$XDG_CONFIG_HOME/nest/preferences.json`, or `~/.config/nest/preferences.json` | Absolute path where saved Project choices are kept, mode `0600`, one per sign-in origin, Controller and Nest User. Partition choices (`nest partitions use`) are kept beside it in `partitions.json`, and GPU type choices (`nest gpu-types use`) in `gpu-types.json`, one per sign-in origin, Nest User and HPC Platform. None holds a secret. |
| `NEST_PARTITION` | Unset | The Slurm partition calls run on when `@nest.remote` names none, overriding the choice saved with `nest partitions use`; `auto` asks the Controller to place calls (sent only to a Controller that lists `partition_auto`, refused before anything is sent otherwise; see [Automatic placement](partitions#automatic-placement-auto)). One partition name: 1 to 64 ASCII letters, digits, `_`, `.` or `-`. See [Select a Slurm partition](partitions#where-the-partition-comes-from). |
| `NEST_GPU_TYPE` | Unset | The GPU type, such as `h200`, that calls require when `@nest.remote` names none, overriding the choice saved with `nest gpu-types use`. It is a hard requirement, sent only to a Controller that enforces GPU types (`gpu_type/v1`). None does yet, so calls that require a type are refused before anything is sent. A lowercase name of letters, digits, `_`, `.` or `-`, at most 32 characters. See [Explicit GPU types](gpu-types#where-the-gpu-type-comes-from). |
| `NEST_SERVICE_TOKEN` | Unset | A CI service session token (`nest_svc_...`) from the [workload exchange](workload-identity). Calls authenticate as that service principal instead of a User, with no browser. Needs `NEST_AUTH_URL` (or `NEST_PROFILE=hosted`), and is sent only to the Controller that origin pairs with; the hosted default alone never sends it. Never written to disk or logged. Can't be combined with `NEST_SERVICE_PRINCIPAL_ID`. |
| `NEST_SERVICE_PRINCIPAL_ID` | Unset | With `NEST_WORKLOAD_AUDIENCE`, the SDK requests the GitHub Actions job's OIDC token (the job needs `permissions: id-token: write`) and exchanges it at `NEST_AUTH_URL` for a service session, held in memory only. A UUID; not a secret. |
| `NEST_WORKLOAD_AUDIENCE` | Unset | The audience of that OIDC token: the Controller's `NEST_WORKLOAD_OIDC_AUDIENCE`. |
| `NEST_PROGRESS` | `auto` | How a blocking `.remote()` call reports its progress (submitted, environment build, queued on Slurm, running, finished or failed) while it waits. Always on stderr, never stdout. `auto`: one updating line with a spinner and the elapsed time when stderr is a terminal (and `TERM` is not `dumb`), else plain lines. `plain`: always plain lines without control codes. `off`: quiet, nothing is printed and no status polls are sent. The phases come from `GetExecution`, polled with the call's own session and Project once the Controller admits the call: every 5 to 30 seconds, at most once every 5 seconds per process, and no more once the call is running. Polls count against the Controller's `NEST_GRPC_RATE_LIMIT_PER_USER` and `NEST_GRPC_RATE_LIMIT_PER_PEER`: each pause is jittered by up to 20% so executions watched together do not poll back to back, a `rate_limited` refusal is retried up to 8 times in a row with exponential, jittered backoff (2 s, doubling to 60 s, never sooner than the Controller's `retry-after`, which gets up to 50% extra random delay on top; a `retry-after` above 300 s, or one that is not finite, is not waited out and the refusal is raised at once), and any other refusal ends them. A catch-up poll after the call ended is skipped while a poll is in flight or the polls are backing off. `Execution.wait()` and `Execution.result()` pace and retry their reads the same way, the result read included. Each poll of a queued call asks Slurm for the job's state through the Controller. A Controller that sends no execution ID, or refuses `GetExecution`, gets no polls, and the call is unaffected. The environment build shows only on a Controller whose `GetExecution` reports `stage`. `Environment ready (cached)` and `Environment built in …` (the recorded time of the build job) come from the Controller's build record (`environment_build`); without it the lines are `Environment ready` and `Environment built (about …)`, timed by the polls. |

Set these in the process running your Nest application. They do not configure
where the Controller listens. Invalid client settings raise `nest.config.ConfigError`
(a `ValueError`) from `.remote()`.

### Connection profiles

Instead of exporting the settings above in every shell, save them as named
profiles in `$XDG_CONFIG_HOME/nest/config.toml`, or `~/.config/nest/config.toml`,
and choose one with `nest profile use <name>` (saved in the file, for every shell)
or `NEST_PROFILE=<name>` (for one process). `nest profile list` marks the one in
use. `hosted` and `local` are built in and cannot be redefined:

```toml
profile = "main"                 # written by `nest profile use main`

[profiles.main]                  # Main, the development deployment, over the Tailnet
auth_url = "https://main.nest.cerulean.works"
controller_address = "nest-controller.tail8e5ba1.ts.net:50051"
controller_tls = false

[profiles.work]                  # your organization's own Nest
auth_url = "https://nest.example.com"
controller_address = "controller.example.com:50051"
controller_tls = true
project_id = "<project-id>"
```

| Key | Replaces |
| --- | --- |
| `controller_address` | `NEST_CONTROLLER_ADDRESS` |
| `controller_tls` | `NEST_CONTROLLER_TLS` |
| `controller_tls_ca_file` | `NEST_CONTROLLER_TLS_CA_FILE` |
| `auth_url` | `NEST_AUTH_URL` |
| `project_id` | `NEST_PROJECT_ID` |
| `rpc_timeout` | `NEST_RPC_TIMEOUT` |
| `partition` | `NEST_PARTITION` |
| `gpu_type` | `NEST_GPU_TYPE` |
| `progress` | `NEST_PROGRESS` |

A profile's values are checked exactly as the variables they replace. Any other key,
including a secret such as `NEST_SERVICE_TOKEN`, is an error: secrets stay in the
environment, and sessions stay in `credentials.json`, one per sign-in origin, so
switching profiles never signs you out. A profile saved with `nest profile use`
counts as `NEST_PROFILE`. A `NEST_*` variable set in the environment wins over the
profile, key by key, but the Controller and its sign-in origin never mix: when the
profile sets `controller_address`, `controller_tls`, `controller_tls_ca_file` or
`auth_url`, setting any of those variables too is an error that names them. With
no file, or no profile chosen, nothing changes.

### Command-line sign-in

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_AUTH_URL` | Unset: the CLI uses `https://nest.cerulean.works`, and `.remote()` uses it only for the hosted gateway (the hosted profile, the default since v0.1.0a5) | Origin of your Nest's sign-in, such as `https://nest.example.com` (the origin of `NEST_GOOGLE_REDIRECT_URL`). Must be `https://` (`http://` only for localhost), with no path, credentials, query or fragment. Read by `nest login`, `nest auth`, `nest logout`, `nest platforms` and [`login.ensure_session`]; `--url` overrides it. When set, `.remote()` sends that Nest's stored session to the Controller, whatever its address, as a bearer token. |
| `NEST_CLI_CREDENTIALS_FILE` | `$XDG_CONFIG_HOME/nest/credentials.json`, or `~/.config/nest/credentials.json` | Absolute path where CLI sessions are kept, one per sign-in origin, mode `0600`. A file other users can read is refused. Holds Nest sessions only, never HPC credentials. |

See [Sign in from the command line](cli-login).

### Sign-in origin

The CLI and the SDK resolve the sign-in origin the same way
([`config.resolve_auth_url`]), first match wins:

| Order | Source | CLI (`nest ...`) | SDK (`.remote()`, [`client.session_metadata`]) |
| --- | --- | --- | --- |
| 1 | `--url` | yes | not applicable |
| 2 | `NEST_AUTH_URL` | yes | yes; but a hosted origin (`https://nest.cerulean.works`, Main's `https://main.nest.cerulean.works`, or the retired `https://auth.nest.cerulean.works`) only for a hosted Controller, its MagicDNS name, or an address also set in `NEST_HOSTED_SESSION_ADDRESS` over TLS (otherwise `ConfigError`, before any session is read) |
| 3 | Hosted default, `https://nest.cerulean.works` | yes | only for the hosted gateway `grpc.nest.cerulean.works:443`; not for the MagicDNS name |
| - | Hosted profile (`NEST_PROFILE=hosted`) | not applicable | always `https://nest.cerulean.works`; another `NEST_AUTH_URL`, including the retired `https://auth.nest.cerulean.works`, is an error asking you to run `nest login` again |
| - | None | never | no session is sent and no sign-in starts |

Hosted users who connect by the MagicDNS name therefore set
`NEST_AUTH_URL=https://nest.cerulean.works` explicitly; without it the SDK
sends no session and the call fails with `AuthenticationRequiredError`.

The hosted session is a credential for Cerulean-hosted Nest, so naming its issuer
is not enough to send it elsewhere: with `NEST_AUTH_URL=https://nest.cerulean.works`
(or another hosted origin: a session stored for the retired
`https://auth.nest.cerulean.works` is bound the same way, to Main, and never moved),
any other `NEST_CONTROLLER_ADDRESS` (`nest.config.HOSTED_DEPLOYMENTS` lists each deployment's
MagicDNS name, and another deployment's Controller is always refused) is a configuration error unless `NEST_HOSTED_SESSION_ADDRESS` names
the same address and `NEST_CONTROLLER_TLS` is on. Use that only for a hosted
staging gateway you trust with the session; never in plaintext. A leftover
`NEST_AUTH_URL` therefore cannot hand the hosted session to a custom Controller.

An empty or blank value counts as unset. An invalid `--url` or `NEST_AUTH_URL` is
an error (exit status 2, or `ConfigError`); it never falls back to the hosted
default. `nest auth status --json` reports the origin as `auth_url` and where it
came from as `auth_url_source` (`--url`, `NEST_AUTH_URL` or `hosted default`; the
SDK's [`config.ClientConfig`] also reports `hosted profile`).

Sessions are stored per origin, so a session is only ever sent to the origin that
issued it and to the Controllers that origin applies to. Signing in to, refreshing
at or signing out of one Nest never replaces, revokes or deletes the session of
another. A credentials file written by an earlier SDK, holding one session, is
still read.

To opt out of hosted sign-in:

- **Self-hosted Nest:** set `NEST_AUTH_URL` (or pass `--url`) to your Nest's
  origin. Nothing contacts the hosted origin.
- **Local or stateless Controller** (`NEST_CONTROLLER_AUTH=none`): leave
  `NEST_AUTH_URL` unset and point `NEST_CONTROLLER_ADDRESS` anywhere but the hosted
  Controller, or set `NEST_PROFILE=local` for the loopback address (with SDKs
  before v0.1.0a5, leave it unset). The SDK sends no session and
  never starts a sign-in, even if you signed in to hosted Nest.

Controller deployment settings never depend on these defaults: the Controller's
own sign-in origin comes only from `NEST_GOOGLE_REDIRECT_URL`.

### Why the hosted Controller is not a default

The SDK's default since v0.1.0a5 is the hosted *gateway* over verified TLS (see
[Connect to Cerulean-hosted Nest](hosted-connection)), never the Controller's
private address below. The hosted Controller serves plaintext gRPC on port 50051; only the
access-controlled Tailnet encrypts it (see
[Share a Controller over Tailscale](tailscale-shared)), and every call carries a
bearer token. The SDK cannot tell whether a machine is on that Tailnet, and
outside it a name may resolve to an address that is not the Controller, so a
default would risk sending sessions in plaintext over an untrusted network. Until
the hosted Controller serves gRPC with TLS, hosted users set all of these
explicitly; the SDK never defaults TLS to `false`:

```bash
export NEST_AUTH_URL="https://nest.cerulean.works"
export NEST_CONTROLLER_ADDRESS="nest-controller-release.tail8e5ba1.ts.net:50051"
export NEST_CONTROLLER_TLS=false
export NEST_PROJECT_ID="<project-id>"
```

`nest-controller-release.tail8e5ba1.ts.net` is the Release Controller node's
MagicDNS name, verified end to end with `https://nest.cerulean.works` (sign-in,
automatic Project selection, a GPU `.remote()` call). Main, the development and
staging deployment, has its own node, `nest-controller.tail8e5ba1.ts.net`, and its
own database: its sessions come from its own origin,
`https://main.nest.cerulean.works` (the earlier `https://auth.nest.cerulean.works`
is retired), and the SDK refuses to send one deployment's
session to the other's Controller (`nest.config.HOSTED_DEPLOYMENTS`). `nest.cerulean.works:50051`
(`nest.config.HOSTED_CONTROLLER_ADDRESS`) is retired: `nest.cerulean.works` is now
the hosted Web Console origin, so the SDK refuses that address rather than send a
session to it in plaintext (see [Move the sign-in origin](origin-migration)). Use the MagicDNS name
rather than a Tailscale IP: a shared node's IP is assigned per Tailnet and is not
guaranteed to be the same for every recipient. `NEST_PROJECT_ID` may be left unset
against a current Controller (see [Choose the Project your calls run in](project-selection));
set it to pin a Project, as before.

The Tailnet path stays supported for existing users and as the rollback of the
[hosted connection profile](hosted-connection), which reaches the same Controller
through its public gateway with verified TLS. The hosted profile is the SDK's
default since v0.1.0a5; with earlier SDKs set `NEST_PROFILE=hosted` to use it.

For a non-loopback address, set `NEST_CONTROLLER_TLS=true` or provide a CA file
to use TLS. Set `NEST_CONTROLLER_TLS=false` explicitly for a plaintext deployment
on a trusted private network such as an authorized Tailnet.

## Controller

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_CONTROLLER_BIND` | `127.0.0.1:50051` | Listener `host:port`. Port `0` picks a free port, for tests and local tools; the `Controller listening address=` log line reports the one bound. Deployments need a fixed port: the image healthcheck probes the configured one. |
| `NEST_EXECUTOR` | `local` | `local` runs calls in a subprocess; `slurm` submits them to the default Provider Profile. Other values are rejected. |
| `NEST_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. The Controller rejects other values; workers fall back to `INFO`. |
| `NEST_SSH_TIMEOUT` | `60` | Seconds allowed for each SSH command or file transfer. When it expires, the call raises `SSHTimeoutError`, or `SubmissionUnknownError` during `sbatch`. |
| `NEST_RESULT_TIMEOUT` | `600` | Seconds the Controller polls a worker job for a blocking `.remote()` call. When it expires, the call raises `QueueTimeoutError` or `ExecutionTimeoutError`; the job keeps running to its own time limit. Detached `.submit()` calls do not wait on it. |
| `NEST_ENVIRONMENT_TIMEOUT` | `1800` | Seconds the Controller polls an environment build job. When it expires, the same timeout classes are raised. |
| `NEST_PACKAGE_DOWNLOAD_TIMEOUT` | `7200` | Seconds a run may wait for its packages on a Platform with a wheel store, counted from its admission. From 1200 to 86400; the Controller doesn't start with any other value. It has no effect yet, because no Platform can have a wheel store. |
| `NEST_POLL_INTERVAL` | `5` | Seconds between Slurm status queries. |
| `NEST_ACCOUNTING_INTERVAL` | `60` | Seconds between Slurm accounting (`sacct`) batch queries of the served Platform, shared by all of its Controller replicas. Each finished run's accounting is stored and shown in the Console (see [Executions in the browser](console-executions#for-operators-slurm-accounting)). Needs the Execution Registry. |
| `NEST_ACCOUNTING_BATCH` | `100` | Most jobs one accounting query names, 1 to 500. |
| `NEST_ACCOUNTING_DEADLINE` | `86400` | Seconds after a job ends that a missing or not yet final accounting record is retried before it is stored as `unavailable`. Nothing is assumed in its place. |
| `NEST_OBSERVE_INTERVAL` | Unset (off) | Seconds between the batched queries of the served Platform's live attempts (one `squeue`, then one `sacct` for the jobs that left the queue, per 200 attempts), shared by all of its Controller replicas, one pass at a time. A finished run is then recorded within one interval even when no client asks for its status, and its admission reservation and accounting are queued sooner. A whole number of seconds, from 10 to 86400. Unset or empty leaves it off: the recovery sweep then asks for an attempt only after 13 minutes unchanged, one at a time. Sites may limit `squeue` and `sacct` rates: choose the interval with the Platform's operator. Needs the Execution Registry. See [Observation of live attempts](#observation-of-live-attempts). |
| `NEST_SUBMISSION_RECONCILE` | `true` | Record the Slurm job of an attempt whose `sbatch` outcome was lost (`submission_unknown`) when exactly one job in Slurm accounting carries its Nest identifier. Read-only on the cluster; no match leaves the attempt `unknown` for an operator. `false` turns it off. See [Reconcile an unknown attempt](execution-registry#reconcile-an-unknown-attempt). Needs the Execution Registry. |
| `NEST_ADMISSION_ABANDON_AFTER` | `86400` | Seconds a `pending` execution with no attempt (its admission was refused, or stopped before recording an attempt) stays unchanged before the recovery sweep settles it `failed` with `error_kind` `admission_abandoned`, audited as `execution.settled`. 3600 (1 hour) to 2592000 (30 days). Never touches an execution with an attempt, and deletes nothing. See [Executions with no attempt](execution-registry#executions-with-no-attempt). Needs the Execution Registry. |
| `NEST_ARCHIVE_BACKEND` | `none` | The run archive (#392): `none` keeps no copy, and every log is read from the cluster as before. `s3` archives each finished run's logs, result and source archive into an S3-compatible bucket (`NEST_ARCHIVE_S3_*`); it needs the `s3` extra (`cerulean-nest[s3]`, included in the Controller image). `local` archives each finished run's logs, result and source archive into `NEST_ARCHIVE_LOCAL_DIR`, keeps a log excerpt of at most 64 KiB per stream in the database, and reads from them when the cluster file is missing. `local` is for development and tests only, not a durable deployment archive. Needs the Execution Registry. See [Run archive](console-executions#for-operators-run-archive). |
| `NEST_ARCHIVE_LOCAL_DIR` | Unset | The `local` backend's directory: an existing absolute path the Controller may write. Only with `NEST_ARCHIVE_BACKEND=local`. It holds the function's output and results, so keep it as private as the database. |
| `NEST_ARCHIVE_INTERVAL` | `60` | Seconds between the run archiver's batches. |
| `NEST_ARCHIVE_BATCH` | `20` | Most finished runs one archiver batch archives, 1 to 500. |
| `NEST_ARCHIVE_ALLOW_UNSAFE` | `false` | Required to start with `NEST_ARCHIVE_BACKEND=local`, which is for development and tests only and always needs this override. Set it only on a development or test deployment. `s3`, the durable backend, does not need it. |
| `NEST_ARCHIVE_S3_BUCKET` | Unset | The bucket, with `NEST_ARCHIVE_BACKEND=s3` (required). |
| `NEST_ARCHIVE_S3_REGION` | Unset | The region requests are signed for (SigV4), with `NEST_ARCHIVE_BACKEND=s3` (required). |
| `NEST_ARCHIVE_S3_ENDPOINT` | Unset | An S3-compatible service's `https://` URL, with no path, user or query (`http://` only to a loopback address). A port, when one is named, is from 1 to 65535. Unset uses AWS. |
| `NEST_ARCHIVE_S3_PATH_STYLE` | `false` | Path-style addressing (`<endpoint>/<bucket>/<key>`) instead of virtual hosts, as many S3-compatible services need. |
| `NEST_ARCHIVE_S3_PREFIX` | Unset | A key prefix inside the bucket, such as `main`, so deployments can share one bucket without sharing keys. Letters, digits, `_`, `-`, `.` and `/`. |
| `NEST_ARCHIVE_S3_ACCESS_KEY_ID` | Unset | The access key ID of the archive's own service credentials (required with `s3`). |
| `NEST_ARCHIVE_S3_SECRET_ACCESS_KEY_FILE` | Unset | A file holding the secret access key on one line (recommended). Or set `NEST_ARCHIVE_S3_SECRET_ACCESS_KEY` directly; one of them is required with `s3`. A secret: never logged, shown in errors or passed to child processes. Give the credentials only `GetObject`, `PutObject`, `ListBucket` (and no delete) on the bucket or prefix. Once the sweep runs, the archive holds the only copy: enable bucket versioning or Object Lock, and set no lifecycle expiration or transition rule on the prefix. Ambient `AWS_ENDPOINT_URL*` settings and `~/.aws/config` endpoints are ignored. |
| `NEST_ARCHIVE_SWEEP` | `false` | The verified sweep: delete a finished run's cluster copies of files the archive holds whole and verified, `NEST_RETENTION_DAYS` after the run ended and was archived. Each file is deleted only after its archived bytes are read back and match the recorded size and sha256 and the cluster file still matches them too; any mismatch keeps every remaining file of that run for good. Off by default; needs an archive, `NEST_RETENTION_DAYS` and `NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE`. See [Run archive](console-executions#for-operators-run-archive). |
| `NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE` | `false` | Required to start with `NEST_ARCHIVE_SWEEP=true` while the sweep's enablement gates are open (listed in [Run archive](console-executions#for-operators-run-archive)), with any backend; `NEST_ARCHIVE_ALLOW_UNSAFE` does not cover it. Set it only on a development or test deployment. |
| `NEST_RETENTION_DAYS` | Unset | Days after a run ended and was archived before the sweep deletes its cluster copies, 1 to 36500. Required by `NEST_ARCHIVE_SWEEP`, with no default; has no effect without it. Never applies to the archive, which keeps everything. |
| `NEST_FILES_BACKEND` | `none` | File transfer (#527): `none` keeps it off, and nothing changes. `s3` stores user files in an S3-compatible bucket (`NEST_FILES_S3_*`) and needs the `s3` extra (`cerulean-nest[s3]`, included in the Controller image). **Not usable yet:** the Controller refuses to start with `s3` until file transfer is complete, and no setting turns that refusal off. The other `NEST_FILES_S3_*` settings are checked before the refusal, so every problem in them is reported at once. |
| `NEST_FILES_LINK_SECONDS` | `900` | Seconds a file transfer link works, 60 to 900. A link is for one file only and is never logged. |
| `NEST_FILES_PROJECT_BYTES` | `500000000000` | The most bytes the file sets of a Project hold together: the files and the pages of their manifests. The default is 500 GB, which is 500 × 10^9 bytes. A page that does not fit is refused. An operator changes this limit; a lower limit deletes nothing that is stored. It is read with either backend. |
| `NEST_FILES_RETENTION_DAYS` | `30` | Days a sealed file set that is not kept stays, from 1 to 90. A Project can hold days of its own, from 1 to 90 as well; without them it uses this setting. It is read with either backend. |
| `NEST_FILES_S3_ENCRYPTION_AT_REST` | `false` | Required to set `NEST_FILES_BACKEND=s3`, as `true`: the operator's statement that the storage service encrypts stored data at rest. No API call can show whether it does, so the Controller cannot check it. It checks only that the bucket has a default encryption rule, which shows a configured rule and not that data is encrypted (decision 1 on #527). |
| `NEST_FILES_S3_BUCKET` | Unset | The bucket for user files, with `NEST_FILES_BACKEND=s3` (required). Its name must differ from the run archive's bucket name, whatever the endpoint: user files need a bucket of their own. An operator who uses two storage services therefore picks two different bucket names. |
| `NEST_FILES_S3_REGION` | Unset | The region requests are signed for (SigV4), with `NEST_FILES_BACKEND=s3` (required). |
| `NEST_FILES_S3_ENDPOINT` | Unset | An S3-compatible service's `https://` URL, with no path, user or query (`http://` only to a loopback address). A port, when one is named, is from 1 to 65535. Unset uses AWS. |
| `NEST_FILES_S3_PATH_STYLE` | `false` | Path-style addressing (`<endpoint>/<bucket>/<key>`) instead of virtual hosts, as many S3-compatible services need. |
| `NEST_FILES_S3_ACCESS_KEY_ID` | Unset | The access key ID of credentials made for file transfer (required with `s3`). It must not be the run archive's access key ID: user files need credentials of their own. |
| `NEST_FILES_S3_SECRET_ACCESS_KEY_FILE` | Unset | A file holding the secret access key on one line (recommended). Or set `NEST_FILES_S3_SECRET_ACCESS_KEY` directly; one of them is required with `s3`. A secret: never logged, shown in errors or passed to child processes. The credentials need, on this bucket only: read the bucket's versioning, encryption and Object Lock configuration; upload and read objects; list objects and their versions; delete objects and their versions. Ambient `AWS_ENDPOINT_URL*` settings and `~/.aws/config` endpoints are ignored. |

Before the Controller uses the file store, it checks the bucket. The check is not run at the Controller's start yet. A check ends in one of three outcomes:

- **`passed`**: the store answers as the design needs. Object Lock is off, versioning says whether it is on, the bucket has a default encryption rule, and uploads through a link follow what the link signed: bytes whose sha256 is not the signed one, an upload with a signed header left out, a link whose signature was changed by one character (every signed header as it is) and a body one byte longer than its link was signed for are each refused with an answer of 4xx, and the signed bytes are stored once and not replaced by a second upload.
- **`refused`** (a wrong answer): the store accepted something a link did not sign, says nothing about its versioning, has Object Lock on, answers 501 to a call, which says it does not support that call, answers an upload through a link with a redirect, sends an answer that is not an HTTP answer or one that cannot be read (a 200 whose body is not XML), or keeps a probe file after it said it removed it. The Controller does not start.
- **`not reachable`**: the checks could not reach the store: a connection error, a timeout or an answer of 500 or above, other than 501. The Controller starts, and file transfer stays unavailable.

A message of one of the two failures names the status or the type of the error, never the store's text or a link.

Each call of the check writes four small probe files under the prefix `nest-check/`, under a random name of its own. After the check, every page of the listing of their versions is read, and then they are removed with all their versions and delete markers, a thousand at a time, and the bucket is listed again: a store that still holds a version, a delete marker or an object of a probe file after the removal is `refused`, as it says it deletes and does not. A version made after the listing stays. When the outcome is `not reachable`, small probe files can stay in the bucket, under that prefix only. A later part of file transfer removes what is left under it.

The libraries of the SDK for the file store (`botocore`, `boto3` and `urllib3`) write a link's signature and the bytes of an answer into their DEBUG records. When the Controller makes the client of the file store, each of these loggers gets a level of its own: the stricter of `INFO` and the level it has at that moment. A logger that inherits `WARNING` from its parent keeps `WARNING`, one that inherits `DEBUG` gets `INFO`, and one that is already stricter stays as it is, so nothing is logged more than before. The level is the logger's own, so a root logger set to `DEBUG` later does not bring the records back. The client of the run archive uses the same loggers and is quieter as well.

Two paths lead to the file store and trust certificates separately. The SDK's own calls trust its bundle of certificates, or the file `AWS_CA_BUNDLE` names when it is set. An upload through a link is sent by the Python library of the Controller, which trusts the certificates of the operating system (`SSL_CERT_FILE` or `SSL_CERT_DIR` when they are set). The two must agree on the store's certificate: a store whose certificate only the SDK trusts passes the checks, and every upload through a link is then `not reachable`.

| `NEST_INPUT_DELETE_AT_TERMINAL` | `false` | Delete each final attempt's `input.pkl` from its own attempt directory, and nothing else (maintainer decision 6 on #431: it may hold user data and is never archived). Only once Slurm accounting has settled the attempt's job in `COMPLETED`, `FAILED`, `CANCELLED`, `TIMEOUT`, `OUT_OF_MEMORY` or `DEADLINE` (a requeued job reruns in the same directory), and with the run archive on, only after its archive is no longer pending. Needs the Execution Registry and `NEST_MAINTENANCE_ALLOW_UNSAFE`. Recommended on once validated and once its no-requeue gate is closed; see [Scratch maintenance](console-executions#for-operators-scratch-maintenance). |
| `NEST_ENV_GC_DAYS` | Unset (off) | Environment GC, at most daily: remove an environment no execution has asked for in this many days (1 to 3650), known to this database, asked for by no live execution, and whose use mark on the login node is as old; and stale runtimes of environments no live execution uses whose use mark is as old, once the image is that old. Never an environment the database does not know or one without a use mark. At most 2,000 environments per pass, continuing where the last pass stopped. Age-only: no size cap or LRU. With it on, cache hits renew `environments/<id>/.last-used` and need write access there. Needs the Execution Registry and `NEST_MAINTENANCE_ALLOW_UNSAFE`. Do not enable on a work directory another deployment also serves. |
| `NEST_MAINTENANCE_ALLOW_UNSAFE` | `false` | Required to start with `NEST_INPUT_DELETE_AT_TERMINAL=true` or `NEST_ENV_GC_DAYS` set while their enablement gate is open: Slurm can requeue a job after the registry records it final, and jobs are not yet submitted with requeue disabled. `NEST_ARCHIVE_ALLOW_UNSAFE` and `NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE` do not cover it. Set it only on a development or test deployment. See [Scratch maintenance](console-executions#for-operators-scratch-maintenance). |
| `NEST_DISK_CHECK` | `false` | Report how full the work and jobs directories' file systems are, each scratch pass, as `ok`, `high`, `critical` or `unknown` (a `nest.signal` line, the `disk_high`/`disk_critical` warnings and the Platform's storage summary). Needs the Execution Registry. |
| `NEST_DISK_HIGH_PERCENT` | `85` | The disk check's `high` level, in percent used; at most `NEST_DISK_CRITICAL_PERCENT`. |
| `NEST_DISK_CRITICAL_PERCENT` | `95` | The disk check's `critical` level, in percent used; at most 100. |
| `NEST_SCRATCH_INTERVAL` | `600` | Seconds between scratch maintenance passes (input.pkl deletion and the disk check; environment GC runs at most daily). |
| `NEST_PENDING_BLOCKED_TIMEOUT` | `120` | Seconds a job may stay pending for a reason it cannot outwait, such as `PartitionConfig`, `InvalidQOS`, a per-job limit, or a hold, before the call raises `JobBlockedError`. `0` stops at the first such observation. Set it above `NEST_RESULT_TIMEOUT` to wait for the full deadline instead. |
| `NEST_PENDING_LIMIT_TIMEOUT` | Unset | Seconds a job may stay pending on a QoS or association usage limit, such as `MaxGRESPerAccount`, before the call raises `JobBlockedError`. `0` stops at the first such observation. Unset waits until `NEST_RESULT_TIMEOUT`, since such limits clear as the account's other jobs finish. |
| `NEST_CANCEL_BLOCKED_JOBS` | `false` | Whether to `scancel` a job when the call raises `JobBlockedError`. The job is never resubmitted. |
| `NEST_TLS_CERT_FILE` | Unset | Absolute path to the PEM certificate chain. Set with a key to serve TLS. |
| `NEST_TLS_KEY_FILE` | Unset | Absolute path to the PEM private key. A certificate and a key, or neither. |
| `NEST_TLS_CERT` | Unset | The certificate chain inline, instead of `NEST_TLS_CERT_FILE`. |
| `NEST_TLS_KEY` | Unset | The private key inline, instead of `NEST_TLS_KEY_FILE`. A secret: passed to gRPC as bytes, never written to disk or logged. |
| `NEST_CONTROLLER_AUTH` | `session` with `NEST_DATABASE_URL`, otherwise `none` | `session` authenticates every gRPC call with a Nest CLI session and authorizes it with the Project policy (see [Security and limitations](security#authenticated-execution)). Needs `NEST_DATABASE_URL`. `none` serves every caller that can reach the listener. |
| `NEST_CONTROLLER_ALLOW_PLAINTEXT` | `false` | With `NEST_CONTROLLER_AUTH=session`, a non-loopback listener needs TLS (`NEST_TLS_*`) because every call carries a session token. `true` approves plaintext gRPC on a network that is already encrypted and access-controlled, such as an authorized Tailnet. Ignored with `NEST_CONTROLLER_AUTH=none`. |
| `NEST_EXECUTION_REGISTRY` | `required` with session authentication, else `legacy` | `required` admits every Slurm submission through the durable Execution Registry, which needs `NEST_CONTROLLER_AUTH=session` and, for a Mode A Platform, its `SSH_USER`. `legacy` keeps the trusted Mode A path that records only `jobs`; it is refused for a Mode B Platform under session authentication. See [Admit submissions through the Execution Registry](execution-registry). |
| `NEST_WORKER_BUNDLE` | `/opt/nest/worker-bundle` in the Controller image, otherwise unset | Absolute path of the worker bundle the Controller delivers to its Platforms: the Slurm scripts and this version of `nest` with its runtime dependencies (see [Worker bundle](deploy#worker-bundle)). The Controller verifies it at startup and refuses to start if it does not match its checksums, stages it at `NEST_SLURM_WORKDIR/releases/<bundle ID>/`, and every job runs from there. Unset (a source checkout) runs the Platform's legacy `NEST_SLURM_WORKDIR/project` checkout and logs a warning. |
| `NEST_LEGACY_WORKERS` | `refuse` | `refuse` refuses a registry-backed `Execute` whose Platform's worker script (the legacy `project/scripts/worker.sbatch`, without `NEST_WORKER_BUNDLE`) predates the outcome record (it declares no `# nest-worker-protocol: 2`), before anything is staged or submitted, with `FAILED_PRECONDITION` (`worker_protocol_unsupported`). `allow` admits it during a rollout: the job runs in the shared execution directory as before, and its completion is recorded as an unverified success (`worker_protocol` 1). See [Application failures](execution-registry#application-failures). |
| `NEST_EXECUTION_AUTHORITIES` | `controller_owned` | The execution authorities this deployment permits: `controller_owned` (Mode A, Controller SSH) and/or `user_owned` (Mode B, the User's own HPC account), comma-separated. The Platform and Project policies must permit an authority too. Anything but `controller_owned` needs `NEST_EXECUTION_REGISTRY=required`. `user_owned` submissions are authorized and then refused until the user-owned transport exists; they never fall back to the Controller's credentials. Where all three layers permit `user_owned`, submissions that ask for no authority (every SDK and CLI submission) resolve to `user_owned` and are refused too. See [Authorize execution authority and HPC account bindings](hpc-access). |
| `NEST_CONTROLLER_LOCAL_EXECUTION` | `true` on a loopback listener or without authentication, else `false` | Whether an authenticated Controller with `NEST_EXECUTOR=local` deserializes and runs calls in its own process. Refused with `NEST_EXECUTOR=slurm`. See [Public API security](public-api-security#the-controller-side-code-path). |
| `NEST_GRPC_MAX_WORKERS`, `NEST_GRPC_MAX_CONCURRENT_RPCS` | `4`, `32` | RPC worker threads, and RPCs running or queued at once; more get `RESOURCE_EXHAUSTED`. |
| `NEST_GRPC_MAX_MESSAGE_BYTES`, `NEST_GRPC_MAX_METADATA_BYTES` | `4194304`, `16384` | Largest message (after decompression) and request metadata. Change the message size only with the SDK and gateway. |
| `NEST_GRPC_RATE_LIMIT_PER_PEER`, `NEST_GRPC_RATE_LIMIT_PER_USER` | `600`, `300` | Calls per minute per client address (before authentication) and per Nest User (after); `0` turns one off. |
| `NEST_GRPC_RATE_BURST_PER_PEER`, `NEST_GRPC_RATE_BURST_PER_USER` | `max(5, rate // 10)` of the matching limit: `60`, `30` | Calls one client address or User may send back to back before the sustained rate applies (the token bucket's size; it refills at the rate limit). A whole number from 1 up to the matching `NEST_GRPC_RATE_LIMIT_PER_*`, which must be above 0; anything else stops the Controller at startup. Raise it to keep a low sustained rate while letting a client that polls many executions at once through, for example `NEST_GRPC_RATE_LIMIT_PER_USER=60` with `NEST_GRPC_RATE_BURST_PER_USER=30`. Unset keeps today's formula, so a deployment is unchanged until it sets one. |
| `NEST_GRPC_ALLOWED_PEERS`, `NEST_GRPC_TRUSTED_PROXIES` | Unset | Networks the Controller accepts connections from (origin bypass protection), and gateways whose `x-forwarded-for` is trusted. An IPv4-mapped peer is compared as its IPv4 address. Write IPv4 ranges as IPv4: an IPv4-mapped IPv6 entry such as `::ffff:10.0.0.0/104` is refused. See [Public API security](public-api-security). |
| `NEST_PUBLIC_PILOT` | `false` | `true` marks this Controller as the origin of the public gRPC gateway's bounded trusted pilot. Startup then fails unless session authentication, `NEST_EXECUTOR=slurm`, `NEST_EXECUTION_REGISTRY=required`, `NEST_LIMIT_BATCH_SCRIPTS=refuse`, `NEST_ADMISSION_POLICY=bounded`, `NEST_GRPC_ALLOWED_PEERS`, `NEST_GRPC_TRUSTED_PROXIES` inside them, nonzero rate limits, the 4 MiB message limit, no wildcard Provider approval, TLS or explicit private plaintext, and `NEST_ENVIRONMENT_TIMEOUT` plus `NEST_RESULT_TIMEOUT` under 1200 seconds all hold. See [Public gRPC gateway](public-grpc-gateway). |
| `NEST_ADMISSION_POLICY` | `bounded` | `bounded` enforces Nest's compute quotas (`NEST_LIMIT_*`). `slurm` leaves compute allocation to Slurm's associations, QoS and partition limits: it requires `NEST_EXECUTION_REGISTRY=required`, refuses explicit compute-quota variables, keeps the submission rate, build and batch-script limits, and is refused with `NEST_PUBLIC_PILOT=true`. Trusted deployments only. See [Slurm-authoritative admission](admission-limits#slurm-authoritative-admission). |
| `NEST_LIMIT_*` | See [Admission limits](admission-limits) | Per-User, per-Project and per-Platform admission limits enforced by the Execution Registry: `ACTIVE_PER_USER`, `ACTIVE_PER_PROJECT`, `ACTIVE_PER_PLATFORM`, `CPU_PER_REQUEST`, `GPU_PER_REQUEST`, `CPU_PER_PROJECT`, `GPU_PER_PROJECT`, `WALLTIME`, `SUBMISSIONS_PER_MINUTE`, `ENVIRONMENT_BUILDS`, and `BATCH_SCRIPTS` (`trusted` or `refuse`; set `refuse` for a bounded pilot). |
| `NEST_PROVIDER_ALLOWED_PROJECTS` | Unset (no Project) | Startup-only Provider approval, used only with `NEST_PROVIDER_APPROVALS=environment` (revocations recorded in the database still refuse new submissions then): Project IDs, comma-separated, whose members' Runs the Controller's Provider accepts, or `*` for every Project. Every job runs as the Controller's HPC account, so this is the operator's approval; no Project role grants it. Read only at start: after a change, recreate the Controller container (in Dokploy, **Deploy** again). Needs `NEST_CONTROLLER_AUTH=session`. It is never imported into the database by itself; see [Move Provider approvals to the database](project-onboarding#move-provider-approvals-to-the-database). |
| `NEST_PROVIDER_APPROVALS` | `environment` while `NEST_PROVIDER_ALLOWED_PROJECTS` is set, otherwise `database` | Where Provider approvals come from. `database` reads them from PostgreSQL at every submission (`nest-db provider`, or the [privileged management API](privileged-api)), so they change without a redeploy, on every Controller sharing the database; registry admission checks the approval again in the transaction that records the attempt. `environment` keeps `NEST_PROVIDER_ALLOWED_PROJECTS`. `database` together with `NEST_PROVIDER_ALLOWED_PROJECTS` is refused at start. Needs `NEST_CONTROLLER_AUTH=session`. |
| `NEST_PUBLIC_URL` | Unset | Advertised `grpc://`, `grpcs://`, `http://` or `https://` URL, logged at startup. Must not contain credentials or a query string. With email enabled it is also the base of links in messages, so it is required and must be `https://` (`http://` only for `localhost`). |

The four timing settings accept positive numbers, including fractions.

### HPC Platforms

An **HPC Platform** is one Slurm cluster that the operator connects Nest to. Its
**Platform Profile** is the operator's record for it: a permanent Platform ID, the
operator's label, the approved login nodes, the SSH mode and user, and the
Platform's Slurm defaults. Profiles are bootstrapped from environment variables
alone; users never supply SSH configuration. The Controller connects only to a
Platform's approved login nodes, using the first one.

These are kept apart on purpose:

- The **Platform ID** is the Platform's identity. It namespaces Slurm accounts and
  job records: the account `physics` on Platform `campus` and the account `physics`
  on Platform `lab` are different accounts. Never reuse an ID for a different
  cluster; with a database, the Controller refuses to start if a recorded Platform
  ID is given a different operator label.
- The **operator** label (`NEST_PLATFORM_<ID>_OPERATOR`) says who runs the cluster.
  It is metadata only, so several Platforms can share one operator.
- **Login nodes** are endpoints. Each `host[:port]` may be approved for only one
  Platform. Host names are compared without case, and an omitted port counts as
  22, so `login.example.edu` and `login.example.edu:22` are the same endpoint.
- The **Slurm account**, partition and time limit are per-Platform defaults.

**Several Platforms** use `NEST_PLATFORMS`, a comma-separated list of Platform IDs
(lowercase letters, digits and `_`, starting with a letter, at most 32), and
`NEST_PLATFORM_<ID>_*` settings with the ID in upper case:

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_PLATFORMS` | Unset | Platform IDs, comma-separated. |
| `NEST_DEFAULT_PLATFORM` | The first ID | The Platform the Controller uses for execution. Must be listed in `NEST_PLATFORMS`. |
| `NEST_PLATFORM_<ID>_LOGIN_NODES` | Required | Approved login nodes, comma-separated `host[:port]`. |
| `NEST_PLATFORM_<ID>_ACCOUNT` | Required | Default Slurm account on this Platform. |
| `NEST_PLATFORM_<ID>_WORKDIR` | Required with `NEST_EXECUTOR=slurm` | Absolute shared HPC directory. |
| `NEST_PLATFORM_<ID>_SSH_MODE` | `A` | `A` (trusted operator SSH) or `B` (managed SSH); see below. |
| `NEST_PLATFORM_<ID>_SSH_USER` | Unset | Remote user. Required in Mode B. |
| `NEST_PLATFORM_<ID>_PARTITION` | `h200_256gpu` | Default Slurm partition. |
| `NEST_PLATFORM_<ID>_PARTITIONS` | Unset | Other partitions calls may select with `partition=`; see [Selectable partitions](#selectable-partitions). |
| `NEST_PLATFORM_<ID>_GPU_TYPES`, `NEST_PLATFORM_<ID>_GPU_TYPES_FILE` | Unset | The Platform's GPU type inventory, inline JSON or a JSON file; see [GPU type inventory](#gpu-type-inventory). |
| `NEST_PLATFORM_<ID>_SLURM_PROFILES`, `NEST_PLATFORM_<ID>_SLURM_PROFILES_FILE` | Unset | The Platform's versioned Slurm profiles, inline JSON or a JSON file, read once at startup; set only one. Unset leaves only the `native` profile, which sets nothing and permits no `sbatch` option. See [Structured Slurm options](slurm-options#platform-slurm-profiles). |
| `NEST_PLATFORM_<ID>_PARTITION_<KEY>_*` | Unset | A listed partition's own job shape and maximum time; see [Selectable partitions](#selectable-partitions). |
| `NEST_PLATFORM_<ID>_TIME` | `00:05:00` | Default `sbatch --time`. |
| `NEST_PLATFORM_<ID>_CPUS_PER_NODE`, `_MEMORY_PER_GPU`, `_MEMORY_PER_CPU`, `_DISTRIBUTED_CPUS`, `_MAX_GPUS`, `_MAX_NODES` | Unset | The Platform's job shape; see [Job shape](#job-shape). |
| `NEST_PLATFORM_<ID>_CPU_PARTITION`, `_CPU_ONLY_ON_GPU_PARTITION` | Unset, `hold_gpu` | Where CPU-only calls run and what they hold elsewhere; see [CPU-only calls](#cpu-only-calls). |
| `NEST_PLATFORM_<ID>_GPU` | `available` | `none` for a Platform with no GPUs at all; see [CPU-only Platforms](#cpu-only-platforms). |
| `NEST_PLATFORM_<ID>_INTERCONNECT_PREFLIGHT`, `_INTERCONNECT_PREFLIGHT_TIMEOUT` | `warn`, `60` | See [Interconnect preflight](#interconnect-preflight). |
| `NEST_PLATFORM_<ID>_ENV_BUILD_GPUS`, `_ENV_BUILD_CPUS`, `_ENV_BUILD_PARTITION` | `0`, `4`, unset | The environment build job's allocation; see [Environment build](#environment-build). |
| `NEST_PLATFORM_<ID>_ENV_LINK_MODE` | `copy` | `copy` or `hardlink`; see [Environment build](#environment-build). |
| `NEST_PLATFORM_<ID>_WORKER_EXCLUDE` | unset | Nodes every worker job avoids (`--exclude`); worker jobs only, see `NEST_SLURM_WORKER_EXCLUDE`. |
| `NEST_PLATFORM_<ID>_ENV_BUILD_EXCLUDE`, `_ENV_BUILD_CONSTRAINT` | unset | Nodes the environment build job avoids and the features it requires; see [Environment build](#environment-build). |
| `NEST_PLATFORM_<ID>_ENV_BUILD_APPTAINER` | Unset | The container executable environment builds run, overriding `CONTAINER_EXECUTABLE` for builds only; see [Environment build](#environment-build). |
| `NEST_PLATFORM_<ID>_CONTAINER_EXECUTABLE` | `apptainer` | The container program every job on the Platform runs: `apptainer`, `singularity` (SingularityCE 4 or later), or an absolute path to either. See [Container program](#container-program-apptainer-or-singularityce). |
| `NEST_PLATFORM_<ID>_OPERATOR` | Unset | Operator label: lowercase letters, digits, `.`, `-` and `_`, at most 64. Input is lowercased. |
| `NEST_PLATFORM_<ID>_NAME` | Unset | Display name, 1 to 100 printable characters. |
| `NEST_PLATFORM_<ID>_COMPUTE_NETWORK` | `full` | Whether the compute nodes reach the network: `full` or `none` (input is lowercased; anything else is refused at startup). See [Compute nodes without a network](#compute-nodes-without-a-network). |

```bash
NEST_EXECUTOR=slurm
NEST_PLATFORMS=campus,lab
NEST_DEFAULT_PLATFORM=campus
NEST_PLATFORM_CAMPUS_OPERATOR=example-university
NEST_PLATFORM_CAMPUS_NAME=Campus GPU cluster
NEST_PLATFORM_CAMPUS_SSH_MODE=B
NEST_PLATFORM_CAMPUS_LOGIN_NODES=login1.example.edu,login2.example.edu:2222
NEST_PLATFORM_CAMPUS_SSH_USER=svc-nest
NEST_PLATFORM_CAMPUS_ACCOUNT=physics
NEST_PLATFORM_CAMPUS_PARTITION=gpu
NEST_PLATFORM_CAMPUS_TIME=02:00:00
NEST_PLATFORM_CAMPUS_WORKDIR=/scratch/svc-nest/nest
NEST_PLATFORM_LAB_OPERATOR=example-university
NEST_PLATFORM_LAB_LOGIN_NODES=lab-hpc
NEST_PLATFORM_LAB_ACCOUNT=physics
NEST_PLATFORM_LAB_WORKDIR=/home/svc-nest/nest
NEST_SSH_KNOWN_HOSTS=/run/secrets/nest_known_hosts
NEST_SSH_IDENTITY_FILE=/run/secrets/nest_ssh_key
```

Validation is strict, so a typo cannot silently drop a setting: a
`NEST_PLATFORM_*` variable that names no listed Platform or no field above is an
error, as is any `NEST_PLATFORM_*` or `NEST_DEFAULT_PLATFORM` without
`NEST_PLATFORMS`. `NEST_PLATFORMS` cannot be combined with `NEST_PROVIDERS`,
`NEST_PROVIDER_<ID>_*` or `NEST_SLURM_*`. The one exception is
`NEST_SLURM_SSH_MODE=B` on its own, which `compose.managed-ssh.yaml` always sets:
it is ignored, with a startup warning, because each Platform sets its own mode.
SSH credentials (`NEST_SSH_*`) are Controller-wide and are not per-Platform
settings.

With Docker Compose, put the Platform settings in an env file; see
[Deploy with Docker Compose](docker-compose#several-hpc-platforms). Where no file can
be mounted, put the same lines in one variable, `NEST_PLATFORMS_ENV` (real line
breaks or `\n`). Its values are literal, only the Platform names above are
accepted, and a name also set as its own variable is an error. The RPC API has
no Platform field yet, so every call uses the default Platform.

**One cluster** can still use the `NEST_SLURM_*` variables, which define the
Platform `default`. This is the form Compose passes through from `.env`:

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_SLURM_HOST` | Unset | Login node or Mode A SSH alias. Same as a one-entry `NEST_SLURM_LOGIN_NODES`; set only one. |
| `NEST_SLURM_LOGIN_NODES` | Unset | Approved login nodes, comma-separated `host[:port]`. |
| `NEST_SLURM_SSH_MODE` | `A` | `A` (trusted operator SSH) or `B` (managed SSH); see below. |
| `NEST_SLURM_SSH_USER` | Unset | Remote user. Required in Mode B; in Mode A it overrides the SSH config. |
| `NEST_SLURM_ACCOUNT` | Unset | Default Slurm account. |
| `NEST_SLURM_PARTITION` | `h200_256gpu` | Slurm partition for the team allocation. Set this to a partition available to the configured account for other deployments. |
| `NEST_SLURM_TIME` | `00:05:00` | Default `sbatch --time`, in a Slurm format such as `30`, `00:05:00` or `1-00:00:00`, for a call without `@nest.remote(time=...)`. Environment builds keep their script's limit. |
| `NEST_SLURM_WORKDIR` | Unset | Absolute shared HPC directory containing `project/`, `images/`, `environments/` and `jobs/`. |

With `NEST_EXECUTOR=slurm`, a login node, account and work directory are required.
In local mode a login node and account are enough to enable the job status and
cancel RPCs.

#### Job shape

These settings describe the Platform's hardware and scheduler limits. They are
operator values, not Nest quotas: Nest uses them only to size jobs and to refuse
requests that Slurm would accept but could never start. Each is also a Platform
field (`NEST_PLATFORM_<ID>_CPUS_PER_NODE`, ...; `NEST_PROVIDER_<ID>_*` for the
legacy form). Every one is unset by default, which checks nothing and keeps the
earlier behavior for single-process calls; distributed calls (`nodes=`) need
`MEMORY_PER_GPU` unless they set `memory=` themselves.

| Variable | Behavior | NCHC Nano4 `h200_256gpu` |
| --- | --- | --- |
| `NEST_SLURM_CPUS_PER_NODE` | Usable CPUs of one node (Slurm's `CPUEfctv`). A request whose `gpu × cpu` (distributed) or `cpu` exceeds it is refused (`shape_cpus_per_node`). | `104` |
| `NEST_SLURM_MEMORY_PER_GPU` | Slurm memory size (`200G`, `204800M`, ...). Each worker job asks for `--mem=` this times its GPUs per node, unless the call sets `@nest.remote(memory=...)`, which replaces it. A CPU-only call counts the worker's default GPU (one per node), held or not, unless `MEMORY_PER_CPU` is set. Unset, a single-process worker job without `memory=` gets the worker script's `#SBATCH --mem=1G`, and distributed calls without `memory=` are refused with `FAILED_PRECONDITION` (`shape_memory_unset`) before anything is registered or submitted. | `200G` |
| `NEST_SLURM_MEMORY_PER_CPU` | Slurm memory size (`4G`, `4096M`, ...). A CPU-only call (`gpu=0`) without `memory=` asks for `--mem=` this times its CPUs per node (tasks × `cpu`), in place of `MEMORY_PER_GPU`, on any partition. GPU calls keep `MEMORY_PER_GPU`. Unset, CPU-only calls keep `MEMORY_PER_GPU` as above (and the Controller warns at startup). | Site value |
| `NEST_SLURM_DISTRIBUTED_CPUS` | CPUs per rank when a distributed call asks for `cpu=0`. Default `1`; at most `CPUS_PER_NODE`. | `12` |
| `NEST_SLURM_MAX_GPUS` | Most GPUs one job could ever start with, such as the account's QoS `MaxTRESPA=gres/gpu`. Larger requests are refused (`shape_gpus`). | `256` |
| `NEST_SLURM_MAX_NODES` | Nodes in the partition. Larger `nodes` are refused (`shape_nodes`). | `151` |

The Nano4 column is what a read-only survey found on 2026-12-05; take your own
values from `scontrol show partition`, `scontrol show node` and
`sacctmgr show qos`, and update them when the site changes. A refused request
fails with `INVALID_ARGUMENT` (`FAILED_PRECONDITION` for `shape_memory_unset`) and
the reason in `nest-error-kind`, before anything is registered or submitted.

#### Selectable partitions

By default a call can only run on the Platform's default partition (`PARTITION`).
`PARTITIONS` lists the other partitions a call may select with
`@nest.remote(partition=...)`. Listing one is necessary but not sufficient: the
Project's Slurm account must also be entitled to it (`nest-db account
allow-partition`). See [Select a Slurm partition](partitions).

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_SLURM_PARTITIONS` | Unset | Comma-separated partition names, each 1 to 64 ASCII letters, digits, `_`, `.` or `-`, starting with a letter or digit. The default partition is always selectable and must not be listed. Unset, no other partition is selectable. |
| `NEST_SLURM_PARTITION_<KEY>_CPUS_PER_NODE`, `_MEMORY_PER_GPU`, `_MEMORY_PER_CPU`, `_DISTRIBUTED_CPUS`, `_MAX_GPUS`, `_MAX_NODES` | The Platform's | The listed partition's [job shape](#job-shape), used for shape checks, reservations and the worker's `--mem`. Each setting left unset is the Platform's. |
| `NEST_SLURM_PARTITION_<KEY>_MAX_TIME` | Unset | The longest time limit a call may have on the partition, as a bounded Slurm time. A longer one, including the Platform's `TIME` when the call sets none, is refused (`partition_walltime`), never shortened. The environment build (limit `00:10:00`) runs on `ENV_BUILD_PARTITION`, or on the call's partition without it; when that partition is the default or a listed one, a `MAX_TIME` shorter than the build is refused at startup. Unset checks nothing, and Slurm's own limit still applies. |

`<KEY>` is the partition name in upper case with `-` and `.` written as `_`: the
settings of `gpu-h100.long` are `<prefix>PARTITION_GPU_H100_LONG_*`. Startup
refuses two listed names that share a key, a `PARTITION_<KEY>_*` setting of a
partition that isn't listed, and a partition whose nodes couldn't hold the
environment build when `ENV_BUILD_PARTITION` is unset. Environment build settings
and the interconnect preflight are always the Platform's.

Only list partitions whose nodes share the Platform's CPU architecture, shared
work directory and runtime image: every partition uses the Platform's worker
runtime and environment cache.

#### CPU-only calls

`scripts/worker.sbatch` asks Slurm for one GPU by default (`#SBATCH
--gpus-per-node=1`), so a CPU-only call (`gpu=0`, the SDK default, as in
`@nest.remote(cpu=1)`) holds a GPU unless the Platform has a CPU partition.

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_SLURM_CPU_PARTITION` | Unset | The partition for CPU-only calls: the default partition, or one listed in `PARTITIONS` (startup refuses any other). A CPU-only call that names no partition runs there, and its worker job is submitted with `--gpus-per-node=0`, which overrides the script's GPU default, so it holds and is charged no GPU. Every Project may use it for CPU-only calls without `nest-db account allow-partition`, as it may use the default partition; a GPU call naming it still needs the entitlement. Size it with its own `PARTITION_<KEY>_CPUS_PER_NODE`, `_MEMORY_PER_CPU` and `_MAX_TIME`. A CPU partition other than the default needs the Execution Registry; the legacy path keeps the default partition. |
| `NEST_SLURM_CPU_ONLY_ON_GPU_PARTITION` | `hold_gpu` | What a CPU-only call gets on any other partition (the default partition when it isn't the CPU partition, or a partition the call names): `hold_gpu` submits it as before, holding the worker's default GPU, which admission reserves and counts against GPU limits and per-type caps, and Slurm accounting charges; `refuse` refuses it with `FAILED_PRECONDITION` (`cpu_only_on_gpu_partition`) before anything is registered or submitted, naming the CPU partition when there is one. |

Admission records what a CPU-only call holds with the attempt (the resolved
option `cpu_only`: `rule` `cpu_partition` or `hold_gpu`, the partition and
`gpus_held`), and the `execution.admit` audit record carries `cpu_only` and
`partition_origin` `cpu_partition` for a routed call. The Controller warns at
startup when CPU-only calls will hold a GPU (no `CPU_PARTITION` under `hold_gpu`)
or take their memory from `MEMORY_PER_GPU` (no `MEMORY_PER_CPU`).

`partition="auto"` still places only GPU calls (`partition_auto_invalid`): leave
`partition` unset for a CPU-only call. Distributed CPU-only calls (`nodes=`)
follow the same rules, one rank per node.

Before `--gpus-per-node=0` is relied on, check with a small approved job that the
site accepts it on the CPU partition (`scontrol show job <id>` shows no
`gres/gpu` in `ReqTRES`).

#### CPU-only Platforms

A Platform whose batch partitions have no GPUs at all (a CPU-only Slurm cluster)
sets its profile field `gpu` to `none`: `gpu = "none"` in its `nest.toml`
`[[platforms]]` entry, or `NEST_PLATFORM_<ID>_GPU=none` (`NEST_SLURM_GPU` for the
legacy settings). The default, `available`, is every Platform's behavior so far.
The profile field is the source of truth; the recorded Platform's `gpu` only
mirrors it for display. On `none`:

- **No GPU directive is ever sent.** Every worker job, single-process or
  distributed (`nodes=`), runs a copy of `scripts/worker.sbatch` without its
  `#SBATCH` GPU lines (any option naming `gpu`, such as `--gpus-per-task`,
  `--gpu-bind` or `--mem-per-gpu`, plus every `--gres` and TRES `gres/` request
  and `-G`, with `=` or a space),
  written to the attempt's own directory just before `sbatch` under the same worker
  bundle lease, and gets no `--gpus*`, `--gres` or `-G` flag. If the copy still
  names a GPU anywhere in an `#SBATCH` line, nothing is submitted.
  Neither `--gpus-per-node=0` nor the script's GPU default reaches Slurm, so a site
  whose submit filter refuses any GPU option accepts the job. The environment build
  script has no GPU line, and `ENV_BUILD_GPUS` must stay `0`.
- **Every job names its partition, account and time.** `PARTITION` is required
  (such a site may have no default partition, and Nest's built-in default is a GPU
  partition), as is `ACCOUNT` (the user's default account may not be usable).
  Worker jobs and `SubmitJob` batch scripts pass `--partition`, `--account` and
  `--time` (the call's `time=`, or `TIME`). Environment builds pass `--account` and
  their partition but keep the build script's own `#SBATCH --time`.
- **Memory comes with CPUs.** `MEMORY_PER_CPU` is required, and each listed
  partition may set its own (`PARTITION_<KEY>_MEMORY_PER_CPU`, which such sites
  often fix per partition). A call without `memory=` asks for its CPUs per node
  times that. A call whose `memory=` is more than that is refused with
  `INVALID_ARGUMENT` (`shape_memory_per_cpu`) before anything is registered or
  submitted, never silently clamped: ask for more `cpu`, or leave `memory` unset.
- **A call with GPUs is refused.** `gpu` above 0, on any partition and for
  `SubmitJob` too, is refused with `FAILED_PRECONDITION` (`platform_has_no_gpu`)
  before anything is registered or submitted, naming the Platform. GPU limits and
  per-type caps are never evaluated there; CPU, memory, node, time and job limits
  still are. `hold_gpu` and `cpu_only_on_gpu_partition` never apply: a CPU-only call
  holds no GPU wherever it runs, recorded as the `cpu_only` rule `no_gpu_platform`.
- **A batch script's directives are checked strictly.** A `SubmitJob` script is
  read from the login node after the call is authorized and before anything is
  registered or submitted, and is refused with `FAILED_PRECONDITION` unless:
  - it has plain Unix lines: no `\r` (including DOS `\r\n` line ends), `\v`, `\f`
    or NUL anywhere (`unsupported_batch_characters`, naming the character and its
    line);
  - it uses no other scheduler's directives `sbatch` would translate, `#PBS` or
    `#BSUB` at the start of a line anywhere (`#PBS -l nodes=1:gpus=2`,
    `naccelerators`, `accelerator=true`; `unsupported_batch_directive`). Every job
    on the Platform is also submitted with `--ignore-pbs`, so `sbatch` never
    translates them;
  - every `#SBATCH` line (and line of the deprecated `#SLURM` form `sbatch` still
    parses), anywhere in the script, is in a strict grammar: after the prefix,
    tokens separated by spaces or tabs only, each `-x`, `--name` or
    `--name=value`, where a bare value right after `-x` or `--name` is that
    option's (`-c 4`, `--gres gpu:1`). Names are letters, digits and `-`; values
    are letters, digits and `._:,=/@%+-` and a bare one does not start with `-`. A
    line with a quote, `\`, `` ` ``, `$`, a `#` comment or any other character, an
    attached short value (`-c4`, `-G1`), or a bare token that is no option's value
    is refused (`unsupported_batch_directive`, naming the line). Write such options
    in the plain forms; ask on an issue if a directive needs more;
  - no directive asks for GPUs: any `--gpus*` or other option naming `gpu`
    (`--gpus-per-node`, `--mem-per-gpu`), `-G` (`-G 1`), or a `--gres` or
    `--tres-per-task` list with an item of the GPU family of GRES, `gpu`, `shard` or
    `mps` (`--gres=gpu:2`, `--gres gpu:1`, `--gres=tmp:1,gpu:1`,
    `--gres=gpu:0,shard:1`, `--gres shard:1`, `--gres=mps:50`, and the TRES
    `type/name=count` form, `--tres-per-task=gres/gpu=1`), or `--ntasks-per-tres`
    (sbatch's alias of `--ntasks-per-gpu`), is refused with
    `platform_has_no_gpu`, naming the directives, even when the call's own `gpu` is
    0. Nest never removes them for you;
  - and every directive option is on a closed allowlist, spelled exactly (no
    abbreviations such as `--job` or `--gre`): `-J`/`--job-name`, `-N`/`--nodes`,
    `-n`/`--ntasks`, `--ntasks-per-node`, `-c`/`--cpus-per-task`, `--mem`,
    `--mem-per-cpu`, `-t`/`--time`, `-o`/`--output`, `-e`/`--error`,
    `-a`/`--array`, `-d`/`--dependency`, `--open-mode`, `--mail-type`,
    `--mail-user`, `--comment`, `--signal`, `--requeue`, `--no-requeue`,
    `-D`/`--chdir` and `--export`. `--requeue` and `--no-requeue` take no value;
    the others need one, and an `--export` item may not name an `SBATCH_*`,
    `SLURM_*`, `SALLOC_*` or `SRUN_*` variable (`--export=ALL,SBATCH_GPUS=1`), which
    the job's own `sbatch` or `srun` would read. Any other option is refused, not removed
    (`unsupported_batch_option`, naming the line and the option): the partition and
    account (`-p`, `-A`), which Nest sets from the Platform, `--exclusive`, `-C`,
    `-w`, `-x`, `--reservation`, and every GRES, GPU and TRES option (`--gres=tmp`
    too). The allowlist is closed by default and widened only through an issue.

  A script that passes is submitted as exactly the bytes
  that were checked: they are sent to `sbatch` from a private temporary copy under
  the script's own name, run from the call's `workdir`, so a later change to the
  file cannot add a GPU request. A script that cannot be read, or is larger than
  4 MiB, is refused (`batch_script_unreadable`). This holds under
  `NEST_LIMIT_BATCH_SCRIPTS=trusted` too; GPU Platforms submit batch scripts as
  before. These checks are a guard that gives a clear, early answer, not the
  security boundary: under `NEST_LIMIT_BATCH_SCRIPTS=trusted` a script's own
  commands can still run `sbatch` or `srun` with GPU options as the Platform's
  account, which only the site's policy can stop (see
  [Enabling a CPU-only Platform](#enabling-a-cpu-only-platform)). The definitive
  Nest guard, a command-line GPU override on every GPU-less `sbatch` once a site
  dry-run shows its submit filter accepts one, is tracked in #468.
- **No Slurm input variable reaches `sbatch`.** `sbatch` also reads options from
  the submitting shell's environment (`SBATCH_GRES`, `SBATCH_GPUS`, ...), which the
  job then inherits for its own `salloc`/`srun`. Every `sbatch` on the Platform
  (worker jobs, environment builds and `SubmitJob` scripts, with or without the
  Execution Registry) first unsets each exported `SBATCH_*`, `SLURM_*`, `SALLOC_*`
  and `SRUN_*` variable of the login shell, except `SLURM_CONF`, which selects the
  login node's own Slurm configuration. The submission command first removes every
  alias and the shell functions named as the commands it runs, and then runs each
  of them, `sbatch` included, through `command`, which no alias or function of the
  same name stands in for (in zsh, which expands aliases before running anything,
  that is what holds). If that removal fails, the environment cannot be listed, a
  variable is still set afterwards (a read-only one), or the final check does not
  positively report that none is left (a failing tool is never read as an empty
  result), nothing is submitted. GPU Platforms keep their environment. This is a guard against stray variables, not a boundary against
  the account's own shell: its rc files (`.bashrc`, `.zshenv`, ...) run before
  any Nest command and are outside Nest's trust boundary, since anyone who can
  write them can request GPUs directly as that account.
- **Slurm's refusal reaches the user, sanitized.** When `sbatch` itself refuses
  the job (a partition QoS with `DenyOnLimit`, for example), the call fails with
  `FAILED_PRECONDITION` (`slurm_submission_refused`) and Slurm's `error:` lines
  only, with hosts, addresses, paths, user, account, QoS, partition and job IDs
  removed. The Controller log keeps the full output. Nothing was submitted.

Startup fails closed rather than ignore a setting that only applies to GPUs:
`MEMORY_PER_GPU` and `MAX_GPUS` (also a partition's own), `GPU_TYPES` and
`GPU_TYPES_FILE` (the GPU type inventory, which per-type caps and
`partition="auto"` placement need, so neither is offered), `CPU_PARTITION`,
`CPU_ONLY_ON_GPU_PARTITION`, and `ENV_BUILD_GPUS` above 0 are refused with a
message naming each, and so is a Slurm profile (`SLURM_PROFILES`,
`SLURM_PROFILES_FILE` or `nest.toml`) whose `exclusive_nodes` declares a node with
GPUs, named by profile and field (`exclusive_nodes.<partition>.gpus`). Exclusive nodes with `gpus` 0 stay valid,
and reserve and count CPUs and memory as on any Platform. The Platform is recorded as `gpu: none` (see
[Platforms without GPUs](platforms#platforms-without-gpus)), and the Console
and `nest platforms` mark it "CPU only".

##### Enabling a CPU-only Platform

Nest's checks keep GPU requests out of what it submits, but Slurm and the site's
policy are the boundary: a trusted batch script can call `sbatch` or `srun`
itself, as the Platform's account. Before a Platform with `gpu = "none"` is
enabled for users, the operator's live check on that site must confirm all three:

1. **The account cannot reach a GPU.** The Slurm account(s) and QoS the Platform
   uses have no association with any GPU partition and cannot obtain GPU GRES
   (`sacctmgr show assoc`, `scontrol show partition`).
2. **The submission environment passes no Slurm input variables.** The login
   shell of the Platform's SSH user sets no `SBATCH_*`, `SLURM_*` (other than
   `SLURM_CONF`), `SALLOC_*` or `SRUN_*` variable. Nest unsets them before every
   `sbatch` and refuses to submit if one cannot be unset, so this confirms that
   nothing relies on them: in particular, a site that selects its cluster with
   `SBATCH_CLUSTERS` or `SLURM_CLUSTERS` would submit to the login node's default
   cluster instead.
3. **The site rejects a GPU request from that account.** A dry run with that
   account, such as `sbatch --test-only --account=<account> --partition=<partition>
   --gpus=1 --wrap=true`, is rejected by the site. `--test-only` submits nothing.

If any check fails, the Platform stays disabled, or is configured with
`gpu = "available"` as a GPU-capable Platform.

These checks, not Nest's, are the real `gpu = "none"` gate. The submission
account is shared by every user of the Platform, so its rc files are outside
Nest's trust boundary: whoever can write them can run `sbatch` with GPUs as that
account, whatever Nest checks. Set the account's login shell to `/bin/sh` (dash,
which reads no rc file for `ssh` commands unless `ENV` is set), or keep its rc
files, and the directory they are in, unwritable by jobs and by the users who
submit them.

#### GPU type inventory

A call may require a GPU type (`@nest.remote(gpu_type="h200")`) only on a Platform
whose operator configured this inventory, and only when the Project's Slurm account
is granted that type on the call's partition (`nest-db account allow-gpu-type`).
See [Explicit GPU types](gpu-types#configure-the-inventory) for the format. Its
optional `gpu_type_limits` caps live GPUs of a type per Project and in total, and
needs `NEST_EXECUTION_REGISTRY=required` (the Controller refuses to start without
it); see [Per-type limits](gpu-types#per-type-limits).

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_SLURM_GPU_TYPES` | Unset | The inventory as inline JSON. |
| `NEST_SLURM_GPU_TYPES_FILE` | Unset | Path to a JSON file holding the inventory, read once at startup; restart after a change. Set only one of the two. Unset, every explicit `gpu_type` is refused (`gpu_type_unsupported`) and the Controller doesn't list `gpu_type/v1`. |

Startup refuses invalid JSON, unknown keys, a partition that is neither
`PARTITION`, `ENV_BUILD_PARTITION` nor in `PARTITIONS`, and partitions of more than
one CPU architecture. Describing `ENV_BUILD_PARTITION` doesn't make it selectable.
The inventory holds no secrets, but it does describe the site's GPU nodes: keep the
file readable by the Controller only, as with other deployment configuration. An
inventory older than its `max_age_days` refuses explicit types
(`gpu_type_stale`) until it is re-verified; calls without a type are never
affected.

#### Environment build

On a cache miss, the environment build job (`scripts/environment-smoke.sbatch`)
runs `uv sync` in the runtime image before the worker. It needs no GPU, so by
default it asks for none. These Platform fields
(`NEST_PLATFORM_<ID>_ENV_BUILD_GPUS`, ...; `NEST_PROVIDER_<ID>_*` for the legacy
form) set its allocation. They apply to every build on that Platform and to no
other job; a call's `gpu` and `cpu` never change them.

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_SLURM_ENV_BUILD_GPUS` | `0` | GPUs per node, a whole number from `0`. `0` passes no GPU flag and the script has no GPU directive, so the job holds no GPU. Set `1` on a site whose GPU partition refuses a job without a GPU. At most `MAX_GPUS` when that is set. |
| `NEST_SLURM_ENV_BUILD_CPUS` | `4` | CPUs per task, passed as `--cpus-per-task`. At least `1`; an explicit value above `CPUS_PER_NODE` is refused at startup. Unset on a Platform whose `CPUS_PER_NODE` is below 4, the default is `CPUS_PER_NODE`. |
| `NEST_SLURM_ENV_BUILD_PARTITION` | Unset | Partition for the build, such as a CPU partition. Unset, the build runs on the call's partition (the one it selected with `partition=`, or the Platform's `PARTITION`). Set, it replaces that partition for the build only; the account stays the one admission authorized, and the worker keeps the call's partition. Its nodes must have the same CPU architecture (`uname -m`) as the login and worker nodes and see the same work directory and image: the runtime cache is keyed on the architecture, so a mismatch fails every cache miss with `Environment build completed but cache is not ready`. Same characters as `PARTITION`. |
| `NEST_SLURM_ENV_LINK_MODE` | `copy` | How the build puts packages from the uv cache into the environment. `copy` gives each environment its own copy, so each package is stored about twice. `hardlink` stores it once; where the filesystem cannot hardlink, uv warns in the build log and copies. Verify it on the Platform's filesystem before relying on it. See [Environment disk use](deploy#environment-disk-use). |
| `NEST_SLURM_ENV_BUILD_APPTAINER` | Unset | The container executable the build runs, which overrides `NEST_SLURM_CONTAINER_EXECUTABLE` for environment builds only; unset, builds run `CONTAINER_EXECUTABLE` (`apptainer` by default), as before. An absolute path on the build nodes (such as `/usr/bin/apptainer`), or a command name looked up on the build job's `PATH`. A batch job gets no login shell, so a `module load` or a `PATH` entry from the login node's shell profile may be missing on a compute node. The build checks it before anything else and, when it is not found, fails with `apptainer not found on <node>` (`singularity not found on <node>` when that is the program it looked for; exit status 4) instead of running `uv sync`. Letters, digits, `.`, `_`, `+`, `-` and, in a path, `/`; no `..`. Build only: worker jobs run `CONTAINER_EXECUTABLE`. See [Apptainer on the build nodes](deploy#apptainer-on-the-build-nodes). |
| `NEST_SLURM_ENV_BUILD_EXCLUDE` | Unset | A Slurm node list (such as `gpu[01-04,07],cpu12`) passed to the build job as `--exclude`, for nodes where the build cannot run, for example because `apptainer` is not installed there. Build only: a user's own jobs never get it. Refused at startup unless every comma-separated item starts with a letter or digit and holds letters, digits, `.`, `_`, `-` and `[n-m,k]` numeric ranges with `n` not above `m` (at most 1024 characters). When a build fails with `apptainer not found on <node>`, the Controller logs the node and the error suggests adding that node to this setting (only the build script's own line counts). |
| `NEST_SLURM_WORKER_EXCLUDE` | Unset | A Slurm node list (same grammar and 1024-character limit as `NEST_SLURM_ENV_BUILD_EXCLUDE`) passed to every worker job as `--exclude`, for nodes where a worker cannot run, for example because `apptainer` is not installed there. Worker jobs only; environment builds use `NEST_SLURM_ENV_BUILD_EXCLUDE`, so set both when the same nodes are bad for both. Users cannot add to, change or override it: a user's `slurm=` options never carry an exclude or node list. Refused at startup when invalid. When a worker job ends with exit code 127 on a single, plain node name that is not already listed here, the Controller logs that node and suggests adding it; 127 alone does not prove `apptainer` is missing (any command not found exits 127), so check the job log first. |
| `NEST_SLURM_ENV_BUILD_CONSTRAINT` | Unset | A Slurm feature expression (such as `a100&ib` or `(a100\|h100)&ib`) passed to the build job as `--constraint`, to require a feature that the nodes with the tooling share. Build only. Refused at startup unless it parses as Slurm feature names joined with `&`, `\|` and `^`, with parentheses, `*count` (a positive number) after a name or group, and an optional outer `[...]`; no other characters (not `?`). |

Nest never changes a partition, account or resource count on its own: the build
runs exactly where and with what these settings say, and a site that refuses it
fails the build with Slurm's own error (for example `JobBlockedError` with
`PartitionConfig`, or the `sbatch` message). Admission reserves the larger of the
build's and the worker's GPUs and CPUs; see
[What is reserved](admission-limits#what-is-reserved). The memory (`2G`) and
time limit (`00:10:00`) stay in the script.

A build ends with exit status 9 when its node can't run builds: the work directory or
the runtime image is missing there, the container program is of an unknown kind, or
another step of the script fails before the packages are looked at. With a wheel store,
the script also starts the container once before it installs anything. It ends a start
that takes 60 seconds, by force 10 seconds later, and then kills what is left of the
container's process group. After a start that worked, that group gets 2 seconds to end by
itself. A process that starts its own session or process group is ended only by Slurm
when the job ends, and that depends on the site's process tracking: according to Slurm's
documentation, `proctrack/cgroup` finds such a process and `proctrack/pgid` may not. Nest
hasn't tested this. The Controller attributes status 9 to the operator; see
[A node that can't run builds](deploy#a-node-that-cant-run-builds). Runs that wait for
the same environment don't fail with such a build: the next one submits its own, which may
get another node. So if every node has the problem, each waiting run submits its own build
and fails with it, one after another.

The build's partition must match the worker's CPU architecture, work directory
and runtime image; only the scheduler resources may differ. The execution and
audit records still show the call's partition: with `ENV_BUILD_PARTITION` set,
the partition a build actually ran on appears only in the Controller log
(`Environment build submitted ... partition=`) and in Slurm's accounting for the
build job. Recording each build's own allocation is tracked separately.

**Upgrading.** Earlier releases built every environment with 1 GPU and 12 CPUs
from the script's own directives, on the call's partition. After the upgrade a
build asks for no GPU and 4 CPUs, without any setting. To keep the old
allocation, set `ENV_BUILD_GPUS=1` and `ENV_BUILD_CPUS=12`. A rollback restores
the old script and the old flags; the new settings are then not read, and a
`NEST_PLATFORM_<ID>_ENV_BUILD_*` setting left in place fails the older
Controller's strict name check, so remove it before rolling back. The script and
the Controller change together: deploy the `scripts/` of the same commit (see
[Deploy a Slurm Controller](deploy)). The script's runtime-image requirements
are unchanged, so the published image stays compatible.

#### Container program: Apptainer or SingularityCE

Every Slurm job Nest submits starts its containers with one program: the worker
(single-process and distributed ranks, and the interconnect probe) and the
environment build. By default it is `apptainer`. A site that installs only
SingularityCE, with no `apptainer` command, sets the Platform's program instead:

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_SLURM_CONTAINER_EXECUTABLE` | `apptainer` | `apptainer`, `singularity`, or an absolute path whose last component is one of them (such as `/usr/bin/singularity`). Each path component holds only letters, digits, `.`, `_`, `+` and `-` (no `.` or `..` component, at most 1024 characters), so the batch scripts never quote it. Anything else is refused at startup. Only the operator sets it: no call, Console page or runtime setting can. |

- **The jobs behave the same with either program.** The scripts pass the same
  options (`--cleanenv`, `--home <WORKDIR>/home`, `--pwd /workspace`, `--bind
  <WORKDIR>:/workspace`, `--env`, and `--nv` only for a call that asks for GPUs),
  which mean the same in SingularityCE 4 as in Apptainer. SingularityCE also gets
  `--no-oci`, so its native runtime runs even where the host turns on its OCI mode
  (`oci mode = yes` in `singularity.conf`, or `SINGULARITY_OCI` in the job's
  environment); with `SINGULARITY_OCI` set, SingularityCE refuses `--no-oci` and
  the job fails before any container starts rather than running in OCI mode. A
  program named `singularity` that reports neither `singularity-ce version 4` or
  later nor `apptainer version` (Apptainer installs a `singularity` link to
  itself) stops the job before any container starts.
- **No isolation is lost.** With `--cleanenv`, only the host variables each
  program documents reach the container: a few always-passed ones (`TERM` and the
  proxy variables) and `<PREFIX>ENV_*` variables. Apptainer reads `APPTAINERENV_*`
  and the legacy `SINGULARITYENV_*`; SingularityCE reads only `SINGULARITYENV_*`,
  so it lets in a subset of what Apptainer does. Neither lets `--env` or a prefixed
  variable set `HOME`. Keep `APPTAINER*` and `SINGULARITY*` variables out of the
  Controller's SSH account environment unless you mean every job to see them.
- **A missing program fails with its name.** A worker on a node without it fails
  with `<program> not found on <node> (looked for '<value>')` and exit status 127,
  naming `CONTAINER_EXECUTABLE`; an environment build fails with exit status 4, as
  described under [Environment build](#environment-build). The Controller's
  `WORKER_EXCLUDE` suggestion names the configured program.
- **Environment builds** run `ENV_BUILD_APPTAINER` when it is set (it keeps
  working as before and overrides this setting for builds only), and this program
  otherwise.
- **GPU-less Platforms** (`GPU=none`) never get `--nv` with either program.
- **Unchanged Platforms are unchanged.** With the setting unset, every
  submission, script argument and container command is what it was before, and
  environments are not rebuilt (their IDs depend only on `pyproject.toml`,
  `uv.lock`, the image and the CPU architecture). Any other value is passed to
  `worker.sbatch` as its fourteenth argument; a Platform still on a legacy
  checkout whose script does not declare it
  (`# nest-worker-container-executable: 1`) refuses every call before anything is
  built or submitted.

Run `scripts/apptainer-smoke.sbatch <WORKDIR> <image> <program>` on a compute node
to check a program with the runtime image before switching a Platform to it.

#### Compute nodes without a network

Some sites give their compute nodes no outbound network, usually on purpose. Tell
Nest with `NEST_PLATFORM_<ID>_COMPUTE_NETWORK=none` (`NEST_SLURM_COMPUTE_NETWORK`
in the single-Platform form). The default, `full`, is what Nest has always assumed,
so a Platform that sets nothing is unchanged.

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_SLURM_COMPUTE_NETWORK` | `full` | `full`: compute nodes reach the Internet. `none`: they reach nothing outside the cluster. Read once at startup and recorded with the Platform (database migration `0043`); restart the Controller after a change. |

On a `none` Platform:

- **Users are told before and during a run.** The Console's *Connect* page and
  every run page say "Compute nodes on this Platform have no internet access", the
  Platforms API and `nest platforms show` report `compute_network: none`, and the
  SDK warns once per session (a `NoComputeNetworkWarning`) when a call is admitted
  there.
- **Environment builds run `uv sync` offline** (`UV_OFFLINE=1`), from the
  deployment's own uv cache (`<WORKDIR>/cache/uv`). A build whose packages are all
  in the cache still succeeds. When the offline `uv sync` fails (most often a
  package missing from the cache), the build fails at once with exit status 5
  instead of hanging on the network; the Controller reads that status from Slurm
  accounting (never from the build log) and the call fails with `The environment
  build failed with the network disabled (…): this Platform's compute nodes have
  no network; see <guide>`, pointing at uv's error in
  the build log. The script reserves 5 for that branch: any other exit 5 (a
  dependency's code, the verify step) leaves with 1. Without Slurm accounting the
  build still fails fast, with uv's own error.
- **A failure a missing network explains gets a hint.** When a function raises a
  known network error (such as `requests.exceptions.ConnectionError`,
  `socket.gaierror` or `huggingface_hub`'s `LocalEntryNotFoundError`), the run page
  and the SDK's exception say why and link the guide. Nest decides this from the
  exception type the worker records, not from the function's output. The notice
  and the hint follow the Platform's current setting: after you change it, the run
  pages of earlier runs follow the new value too.
- **Run it with the worker bundle** (`NEST_WORKER_BUNDLE`). Without one, the legacy
  `NEST_SLURM_WORKDIR/project` checkout's worker runs `uv run` there, which is not
  made offline: if that checkout's `.venv` is out of date, uv tries the network.

Nothing is tunnelled or proxied: Nest does not give the compute nodes a network.
Users pre-stage what their functions need; see
[Run where compute nodes have no network](offline-compute). Building environments
on such a Platform without a pre-filled cache is planned separately. Nest can't
download packages for such a Platform yet. The Controller refuses to start while
`WHEEL_STORE` is set.

With a store, the Controller will also check in the background whether environments that
are ready could be built again, and tell the users of those that can't (see
[Packages without a network](detached-executions#packages-without-a-network)). It does
one check at a time, apart from the checks that runs wait for, and keeps each result. An
environment is checked again after a change of uv, `packaging`, the allowed hosts or the
runtime image's Python or glibc version. This needs `packaging` 26.3 or newer on the
Controller, as the downloads do.

The store that is being built for this has requirements to check with the site early:

- It is a directory outside `WORKDIR`, which every function can change. Nest refuses one
  that is `WORKDIR`, contains it or lies inside it, also through a symbolic link. One
  beside it, such as `/a/nest-store` and `/a/nest`, is fine.
- It is given by its real path, without symbolic links, and belongs to the Controller's
  HPC account with mode 0700. Nest creates it and refuses one that is open to others or
  belongs to someone else; it never repairs one.
- **Each Platform of each deployment needs a store of its own.** `.nest-store`
  there is a directory, and Nest makes an empty directory in it whose name is the
  Platform's ID from its database. It refuses a store with any other name there. With a
  new database, use a new, empty directory; delete the old one yourself once no build
  runs. If two deployments start on one new store at the same moment, one gets it and
  the other is refused. Two names can only be there when something else put one there, and
  then every deployment is refused. Nest never removes a name: make sure which deployment
  uses the store, then remove the other name with `rmdir`. Nest doesn't clean up a store
  before its name has been there for 24 hours. A new store that fills up earlier refuses
  further downloads until then. A copy of a database has the same
  ID: Nest can't notice that two deployments then share a store.
- It takes 50 GB at most: wheels, unfinished downloads, and the copies that build jobs
  make where the filesystem has no hard links. A run whose downloads don't fit fails
  before they start. A wheel whose size `uv.lock` doesn't give is stopped once the limit
  is passed. Two Controllers that download at the same moment can go over it together.
  Measuring a slow store can take up to five minutes, and the Controller's other
  downloads on that Platform wait meanwhile. When that isn't enough, the Controller logs
  `Wheel store's size is not known`. It then goes on with the last size it measured and
  what its own downloads added since. If it has measured none since it started, it counts
  only its own downloads. The free space is always compared. On a network filesystem the
  limit is approximate: a login node can see for a moment what the store held before.
- **The compute nodes that build environments must see the store and be able to write to
  it.** Each build job links its wheels into a directory of its own there, or copies them
  when the filesystem has no hard links, and checks them again. A job that can't write
  there fails; it never uses the work directory instead.
- The login node needs `bash`, `curl`, `flock`, GNU coreutils and findutils in `/usr/bin`
  or `/bin`, and direct HTTPS access to `files.pythonhosted.org`: a proxy set in the
  account's environment is not used.
- Login nodes may have the same host name (`uname -n`) when their `/etc/machine-id`
  differs: Nest adds a short hash of it to the names of a node's own files. Compare both
  on all login nodes. Cloned machines can have the same in both, and Nest can't notice
  that.
- If the SSH host name leads to several login nodes, `flock` on the store's filesystem
  should exclude across them (a Lustre mount with `localflock` does not). Without that,
  two nodes can repair the same file at once. No wrong file is ever used, but a step then
  waits for the other node. If the Controller's log says `Wheel store step failed` with
  `tool=finalname`, the file's name stayed empty for the whole wait: the other node's
  step was killed, or the storage is too slow for a very large wheel. Run it again; if it
  comes back, check the lock.

#### Interconnect preflight

Before the function or ranks of a GPU call start, the worker checks the GPU and
high-speed network stack as the call's container sees it on every allocated node,
and records the result per attempt; see
[Interconnect preflight](multinode#interconnect-preflight). Every GPU call is
checked, whether single-process, single-node or multi-node; CPU-only calls
(`gpu=0`) are not. Like the job shape, these are Platform fields
(`NEST_PLATFORM_<ID>_INTERCONNECT_PREFLIGHT`, ...).

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_SLURM_INTERCONNECT_PREFLIGHT` | `warn` | `warn` checks and records `PASS`, `WARN`, `UNSUPPORTED` or `INCONCLUSIVE`, then starts the function or ranks whatever the result. `fail` starts them only on `PASS`; otherwise the call fails with `nest.interconnect.InterconnectPreflightError` and nothing of the user's runs. `off` skips the check (recorded as `SKIPPED`). Case-insensitive. |
| `NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT` | `60` | Seconds, 1 to 600, the time limit for each of the per-node probe step and the summary step (each has its own timeout, container start included, with a 10-second kill grace), so the worst case is about 2 × (timeout + 10 s). A node that has not reported within the probe limit makes the result `INCONCLUSIVE`; a summary that times out makes `warn` proceed and `fail` refuse. |

The check is read-only and short: it reads devices, sysfs and procfs, optional
tools such as `nvidia-smi`, and the image's libraries; it sends no traffic and
does not prove that NCCL will use RDMA. A missing optional tool or unreadable
optional file is recorded as `UNSUPPORTED`, never as success. It runs on each
allocated node inside the call's own container before the user's function or
ranks start; a single-node call's node reports its GPU model, driver and CUDA
version, ECC and XID state, NVLink state, `nvidia_peermem` (which matters only on
a multi-node call), RDMA/HCA ports, communication library versions and `NCCL_*`
variable names — never their values, node hostnames, interface names, NVLink
topology lines or the image path. The inter-node fabric is informational rather
than a failure on a single-node call. XID errors are always information only and
never decide the result, in `warn` and `fail` alike: the kernel log covers the
whole boot and every GPU on the node, and its timestamps cannot be compared
reliably with the job's start. ECC and NVLink decide the result only when
`nvidia-smi` lists the job's own GPUs — it ignores `CUDA_VISIBLE_DEVICES`, so the
node must list exactly as many GPUs as the job holds there and none may be in MIG
mode. Otherwise they are information only, and a call that would pass records the
`gpu_scope_unattributed` reason code because the node's GPUs cannot be told
apart from the job's. On a site that does not limit a job to its GPUs (for
example with device cgroups), ECC and NVLink are therefore information only for
jobs that hold part of a node. The worker reuses the environment's real image
SHA-256 when it computes one for the runtime identity; when a GPU call has no
project environment, it caches a digest by the image file's size, mtime and inode
for preflight provenance only, so repeated calls do not hash the whole SIF again.
The environment's runtime identity always hashes the image itself, never the
cache. Use `fail` only on a Platform whose nodes are expected to pass: on a
site without RDMA every multi-node GPU call could fail (single-node calls do not
require the inter-node fabric or peermem, and NVLink counts only when the job
holds two or more of the node's GPUs and `nvidia-smi` lists them all and none is
in MIG mode). `fail` also requires a deployed worker
script that runs the preflight; with an older script, a GPU call is refused with
`WorkerProtocolError` before anything is staged. In `warn` mode a failure of the
check or its summary never stops the call. The recorded result is stored with
the attempt (the Controller's collection time is `recorded_at`) and shown by
`GetExecution`, the Console and the SDK/CLI; the job's own code can change the
file after the preflight. Its trust boundary is simple: the report is what the job says about its node; its author can write into it, so it is no proof.
Retained text must fit the format table shared by report validation and stored
reads (fixed lists for statuses, modes, port states, link layers, check names
and library names; letters, digits, `_`, `-` and `.` for device, HCA and provider
names, starting with a letter or digit, with `:` only in a PCI address; digits
with fixed units or separators for rates and versions; letters, digits, spaces
and `()._+-` for GPU models, starting with a letter or digit); a value that does
not fit is dropped and counted in `dropped_values`, the rest of the report stays,
and a dropped value never changes a status. See
[Interconnect preflight](multinode#interconnect-preflight).

#### Migrating from Compute Provider settings

Earlier releases called a Platform a **Compute Provider** and used
`NEST_PROVIDERS`, `NEST_DEFAULT_PROVIDER` and `NEST_PROVIDER_<ID>_*`. These still
work unchanged and define the same Platform Profiles, with the same IDs, so job
records and database rows carry over. They are **deprecated**: the Controller logs
a warning at startup. To migrate, rename the variables, keeping every ID:

| Deprecated | Replacement |
| --- | --- |
| `NEST_PROVIDERS` | `NEST_PLATFORMS` |
| `NEST_DEFAULT_PROVIDER` | `NEST_DEFAULT_PLATFORM` |
| `NEST_PROVIDER_<ID>_<FIELD>` | `NEST_PLATFORM_<ID>_<FIELD>` |

Then optionally add `NEST_PLATFORM_<ID>_OPERATOR` and `_NAME`; the deprecated form
does not read them. `NEST_PROVIDER_ALLOWED_PROJECTS` is unrelated and keeps its
name. Single-cluster `NEST_SLURM_*` settings are not deprecated. With a database,
run `nest-db upgrade` first: migration `0011_platform_metadata` adds the operator and
display-name columns (see [Store Controller records in PostgreSQL](database)).

In Python, `nest.config.ProviderProfile` is an alias of
[`config.PlatformProfile`], `ControllerConfig.providers`, `default_provider` and
`provider` are aliases of `platforms`, `default_platform` and `platform`, and
`nest.db.sync_providers` is an alias of `nest.db.sync_platforms`. The startup
configuration summary reports `platforms` and `default_platform` (with each
Platform's `operator` and `name`) in place of `providers` and `default_provider`;
the `controller.started` audit record adds `default_platform` and keeps
`default_provider` with the same value.

### Observation of live attempts

A remote call's Slurm job can outlive the call that started it: a client whose
deadline passed, an execution started with `.submit()`, or a run nobody asks about
again. The Controller records what became of such a job only when something asks
Slurm for it:

- **Off (the default).** The recovery sweep, every 300 seconds, asks for a live
  attempt (`submitted` or `running`) only after it has been unchanged for
  `NEST_RESULT_TIMEOUT` + 2 × `NEST_SSH_TIMEOUT` + 60 seconds (780 seconds with
  the defaults), so that a call still waiting for its result records the outcome
  itself. It asks one job at a time, at most 50 attempts per sweep (two commands
  each at most), so a finished run nobody polls can show `running` for 13 minutes
  or more.
- **On (`NEST_OBSERVE_INTERVAL=<seconds>`).** A pass runs every `<seconds>` for
  the served Platform and asks for **every** live attempt at once: one `squeue` for
  all of them, then one `sacct` for only the jobs that have left the queue. Each
  command names at most 200 jobs, so the load on Slurm and the login node is two
  commands per interval for up to 200 live attempts, four for up to 400, whatever
  the number of attempts and of Controller replicas. A finished run is recorded
  within one interval of Slurm reporting it final.

Before turning it on, check two things on the cluster (the pass's reading of
accounting records relies on both; see the limits of that rule under *What it does
not change*):

- `MinJobAge` is not set below 60 seconds (`0` is fine). Slurm keeps an ended
  job's record in the controller's memory for at least that long and does not give
  the job's ID out again until then. `scontrol show config | grep MinJobAge` shows
  it.
- The cluster's clock and the database's differ by much less than `MinJobAge`.
  Compare the time on the login node (`date -u`) with `SELECT now()` on the
  database.

What it costs:

- **Slurm load.** At most two `squeue`/`sacct` commands per interval and per
  200 live attempts, against the same two per attempt with the sweep. Sites may
  rate-limit `squeue` and `sacct`: agree on an interval with the Platform's
  operator before lowering it, and keep the sweep's behaviour in mind when
  comparing.
- **Outcome records.** A completed `execution` attempt is settled only from its
  outcome record on the cluster, read with one more command per attempt. A pass
  reads at most 20 such records, starting again where the previous pass stopped,
  so a run beyond the 20th is recorded by the next pass.
- **Replicas.** Every Controller replica of a Platform must have the same
  `NEST_OBSERVE_INTERVAL`: the replicas share one pass per interval through the
  database, so a replica with a shorter interval would ask Slurm as soon as the
  others' interval allows, and not sooner. One pass runs at a time: the replica
  that starts one keeps the Platform's turn until it ends, and another replica
  starts a pass only when the interval has passed and no pass is running. A pass
  that lasts longer than the interval is followed at once by the next one. If a
  Controller stops in the middle of a pass, its turn ends by itself once it has
  gone twice `NEST_SSH_TIMEOUT` without being renewed (120 seconds with the
  default timeout of 60): another replica then takes the pass over, and the first
  applies nothing more of what it had read.

- **Earlier side effects.** An attempt nobody polls becomes final sooner, so its
  admission reservation is released and its Slurm accounting is queued within an
  interval. The accounting figures themselves do not change: they come from
  Slurm's own record, once per attempt.

What it does not change:

- Only a state Slurm reports settles an attempt. A failed query, a job Slurm no
  longer knows (`UNKNOWN`) or has no accounting record for yet, leaves the attempt
  as it was until a later pass. A job whose latest run ended `PREEMPTED` or
  `NODE_FAIL` is left to the recovery sweep and to status queries, which settle it
  as before: Slurm may have requeued it while its next run has no accounting record
  yet. A later pass records the next run once the queue lists it.
- A `squeue` answer fails its whole batch of up to 200 jobs unless it ended well,
  or ended with an error that its line about a job it no longer knows
  (`Invalid job id specified`) explains on its own: any other line, an error
  without a word, or an answer without the exit status leaves every job of the
  batch as it was, and the pass counts as failed. With several jobs named, Slurm
  leaves out those that have left the queue and ends well.
- A job whose newest accounting record says Slurm requeued it (`REQUEUED`,
  `REQUEUE_HOLD`, `REQUEUE_FED`) is left as it is until its next run has a record:
  the run before it has ended and does not count. Status queries and the recovery
  sweep answer the same.
- A record Slurm dates before the second in which the attempt's own submission began
  does not count for the attempt: Slurm may have given its job ID to this
  attempt's job after an older job had it. A record without a submit time that can
  be read leaves the job alone. This check is made by the pass only; a status query
  and the recovery sweep read the job ID's records as before. It has two limits:
  - No margin is allowed for a clock difference. If the cluster's clock runs
    behind the database's, Slurm dates the job's own record before the
    submission, the pass leaves the attempt as it is, and the recovery sweep
    settles it once it has not changed for its usual time.
  - A record of an older job with the same ID cannot be told apart from the
    job's own by its date:
    - If the cluster's clock runs ahead of the database's, such a record can
      fall into the time since the submission.
    - Slurm does not give an ID out again while it still holds the ended job's
      record, which is for at least `MinJobAge` (300 seconds by default). So
      this needs a clock that is ahead by more than that, or a controller that
      lost its state.
- An attempt an `Execute` call of the same Controller is still waiting on is not
  observed by the pass. An attempt whose outcome record is missing stays
  `remote_outcome_pending` for the same grace as with the sweep before it is
  failed.
- A Mode B (user-owned) attempt is never asked for with the Controller's
  credentials.
- The recovery sweep keeps running unchanged, as the fallback for a pass that
  failed.

The pass writes no accounting. Its metrics and alert are described in
[Slurm observation](monitoring#slurm-observation). To turn it off again, unset the
variable and restart the Controller: the sweep then applies again with its own
delay.

### SSH modes

**Mode A, trusted operator SSH**, is the original deployment. The Controller runs
`ssh -o BatchMode=yes [-p port] [-l user] <host>`, so the host is resolved through
the Controller user's SSH configuration: aliases, `ProxyCommand`, and the optional
Tailscale sidecar ([Deploy with Docker Compose](docker-compose)) all work. That
configuration must keep `StrictHostKeyChecking yes`.

**Mode B, managed SSH**, builds the whole command line from the environment:

```text
ssh -F none -o BatchMode=yes -o StrictHostKeyChecking=yes
    -o UserKnownHostsFile=<known_hosts> -o GlobalKnownHostsFile=<known_hosts>
    -o IdentitiesOnly=yes -o IdentityAgent=none -o ForwardAgent=no
    -o ClearAllForwardings=yes -i <key> -p <port, default 22> -l <user> <login node>
```

`-F none` skips every SSH configuration file, so no alias, proxy, or weakened
host-key setting can change the connection. Mode B never reads a `NEST_TAILSCALE_*`
setting. The login node must be reachable from the Controller's network directly.
This holds for every Platform in Mode B, whichever form defines it.

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_SSH_MODES_ALLOWED` | `A,B` | Modes Platforms may use. `B` forbids Mode A Platforms. |
| `NEST_SSH_KNOWN_HOSTS` | Unset | Absolute path to verified host keys (Mode B). |
| `NEST_SSH_KNOWN_HOSTS_DATA` | Unset | The same host keys inline, one `known_hosts` line per line or separated by `\n`. Host keys are public. |
| `NEST_SSH_IDENTITY_FILE` | Unset | Absolute path to the private key (Mode B). Must not be readable by group or others. |
| `NEST_SSH_PRIVATE_KEY` | Unset | The private key inline, with real line breaks or `\n`. A secret: in Mode B it is written to a private temporary file at startup; it is never logged. |
| `NEST_SSH_CONFIG` | Unset | Container only, Mode A: the SSH configuration inline. The entrypoint writes it to `~/.ssh/config`, `NEST_SSH_PRIVATE_KEY` to `~/.ssh/id_nest` and `NEST_SSH_KNOWN_HOSTS_DATA` to `~/.ssh/known_hosts`, all `0600` in tmpfs. It never replaces a different file from the mounted `NEST_SSH_DIR`, and it is refused if it weakens host-key checking. A native Controller uses its user's own `~/.ssh`. |

Mode B needs one host-key source and one key source; set only one of each pair.
Prefer files or your platform's secret store for the key. An inline key is
visible to anyone who can inspect the process or container environment.
In Mode A, `NEST_SSH_PRIVATE_KEY` and `NEST_SSH_KNOWN_HOSTS_DATA` are used only
together with `NEST_SSH_CONFIG`.

### Database

PostgreSQL persistence is opt-in. Without `NEST_DATABASE_URL` the Controller is
stateless. With it, the Controller verifies the database and its schema before
serving and exits with status 3 if either check fails; it never falls back to
running without the database. See [Store Controller records in PostgreSQL](database)
for TLS, pooling, migrations, and backups.

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_DATABASE_URL` | Unset (stateless) | Externally managed PostgreSQL, such as `postgresql://nest@db.example.internal:5432/nest`. Must name the host and database. A secret: its password and query string are always redacted. |
| `NEST_DATABASE_REQUIRED` | `false` | `true` makes an unset `NEST_DATABASE_URL` a configuration error. |
| `NEST_DATABASE_TLS_REQUIRED` | `false` | `true` accepts only a verified, encrypted connection: requires `sslmode=verify-full`, a CA (`NEST_DATABASE_SSLROOTCERT[_DATA]` or the URL's `sslrootcert`), a TCP host and no libpq `PGSSL*` variable, and refuses any connection the server's `pg_stat_ssl` does not report as encrypted. Required for hosted deployments; see [Verify the database connection with TLS](database-tls). |
| `NEST_DATABASE_PASSWORD` | Unset | The password directly. A secret: passed to libpq as its own keyword, so any character is safe, and never logged. Set only one of the URL password, this, and `NEST_DATABASE_PASSWORD_FILE`. |
| `NEST_DATABASE_PASSWORD_FILE` | Unset | Absolute path to a file holding the password, on one line. Do not also put a password in the URL. |
| `NEST_DATABASE_SSLMODE` | URL's `sslmode`, else libpq's `prefer` | One of `disable`, `allow`, `prefer`, `require`, `verify-ca`, `verify-full`. Use `verify-full` for remote databases. `verify-full` when only `NEST_DATABASE_SSLROOTCERT` is set. |
| `NEST_DATABASE_SSLROOTCERT` | Unset | Absolute path to the CA bundle that verifies the server certificate. |
| `NEST_DATABASE_INTERNAL_CA_FILE` | Unset (`compose.dokploy.yaml` sets it) | Absolute path to the `local-db` server's internal CA bundle ([database TLS](database-tls)). It is the CA, selecting `verify-full`, only when no CA is set any other way, `sslmode` is unset or `verify-ca`/`verify-full`, and the file exists; otherwise it has no effect. Allowed without `NEST_DATABASE_URL`. |
| `NEST_DATABASE_SSLCERT`, `NEST_DATABASE_SSLKEY` | Unset | Client certificate and key, set together. The key must not be readable by group or others. |
| `NEST_DATABASE_SSLROOTCERT_DATA`, `NEST_DATABASE_SSLCERT_DATA`, `NEST_DATABASE_SSLKEY_DATA` | Unset | The same PEM files inline. libpq reads only files, so Nest writes them to a private `0700` directory (`0600` files) each time it connects. The key is a secret. Same rules as the file forms, including `verify-full` when a CA is given. |
| `NEST_DATABASE_POOL_MIN_SIZE` | `1` | Connections kept open. `0` or more. |
| `NEST_DATABASE_POOL_MAX_SIZE` | `10` | Most connections the pool opens. At least 1 and at least the minimum. |
| `NEST_DATABASE_CONNECT_TIMEOUT` | `10` | Seconds to establish each connection. |
| `NEST_DATABASE_POOL_TIMEOUT` | `30` | Seconds an RPC waits for a free connection before failing with `database_unavailable`. |

Settings may not appear both in the URL query and as a variable, and
`NEST_DATABASE_*` settings without `NEST_DATABASE_URL` are rejected rather than
ignored. `nest-db` reads the same variables.

### Email delivery

Email is opt-in. Unless `NEST_EMAIL_ENABLED=true`, none of the other settings below
are read or validated, and the Controller never contacts an SMTP server. When it is
enabled, every required setting is checked before the Controller starts, and an
insecure transport is never chosen silently. See [Send email with SMTP](email) for
TLS, credential rotation, the outbox and retries.

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_EMAIL_ENABLED` | `false` | `true` turns on email delivery. Requires `NEST_DATABASE_URL`, `NEST_EMAIL_FROM`, `NEST_PUBLIC_URL` and `NEST_SMTP_HOST`. |
| `NEST_EMAIL_PROVIDER` | `smtp` | Transport. Only `smtp` is supported. |
| `NEST_EMAIL_FROM` | Unset | Verified sender, such as `Nest <nest@example.com>`: the `From` header and envelope sender of every message. Exactly one address. |
| `NEST_SMTP_HOST` | Unset | SMTP server host name. Its certificate must be valid for this name. |
| `NEST_SMTP_PORT` | `587` (`465` with implicit TLS) | SMTP server port. |
| `NEST_SMTP_STARTTLS` | `true` | Upgrade the connection with STARTTLS, failing if the server does not offer it. |
| `NEST_SMTP_IMPLICIT_TLS` | `false` | Use TLS from the first byte instead (SMTPS). Only one of the two TLS settings may be `true`; neither is an error, because Nest never sends mail unencrypted. |
| `NEST_SMTP_USERNAME` | Unset | Login name. Unset for a relay that needs no authentication. Needs a password. |
| `NEST_SMTP_PASSWORD_FILE` | Unset | Absolute path to a file holding the password, such as a mounted secret. Re-read for each connection, so rotation needs no restart. Must not be empty. |
| `NEST_SMTP_PASSWORD` | Unset | The password inline. A secret: never logged or echoed. Set only one of the two password settings. |
| `NEST_SMTP_CA_FILE` | Unset (system roots) | Absolute path to a PEM CA bundle for a relay with a private CA. Certificate verification is always on. |
| `NEST_SMTP_CA` | Unset | The same CA bundle inline. Set only one of the two. |
| `NEST_SMTP_TIMEOUT` | `30` | Seconds for the connection and each SMTP command. |
| `NEST_EMAIL_MAX_ATTEMPTS` | `5` | Delivery attempts per message, 1 to 100. |
| `NEST_EMAIL_RETRY_DELAY` | `60` | Seconds before the first retry after a transient failure; doubles per attempt. |
| `NEST_EMAIL_RETRY_MAX_DELAY` | `3600` | Longest wait between attempts. At least `NEST_EMAIL_RETRY_DELAY`. |
| `NEST_EMAIL_POLL_INTERVAL` | `15` | Seconds between outbox scans. Newly queued messages are sent without waiting. |
| `NEST_EMAIL_TIMEZONE` | `UTC` | IANA time zone name, such as `Asia/Taipei`, that times in messages (the test email's request time, an invitation's expiry) are printed in. Other zones print the local time with the zone and its offset, then UTC: `2026-12-10 11:35:31 (Asia/Taipei, UTC+08:00) · 03:35:31 UTC`. With `UTC` the output is UTC alone. An unknown name is a configuration error. The Console is unaffected: it shows times in the browser's zone. |

### Google sign-in

Google sign-in is opt-in and enabled by `NEST_GOOGLE_CLIENT_ID`. Without it none of
the settings below are read and no HTTP listener is opened; setting any of them
without the client ID is an error. When enabled, the Controller serves
`/auth/google/login`, the redirect URL's path, the `/auth/session` routes and the
`/auth/cli/` routes of [command-line sign-in](cli-login) on `NEST_AUTH_HTTP_BIND`. See
[Sign in with Google](authentication) for the OAuth client, the reverse proxy, and
the checks applied to each sign-in.

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_GOOGLE_CLIENT_ID` | Unset (disabled) | OAuth client ID of a Google **Web application** client, such as `1234-example.apps.googleusercontent.com`. ID tokens must name it as their audience. Requires `NEST_DATABASE_URL`, a client secret and `NEST_GOOGLE_REDIRECT_URL`. |
| `NEST_GOOGLE_CLIENT_SECRET_FILE` | Unset | Absolute path to a file holding the client secret, such as a mounted secret. Re-read for each code exchange, so rotation needs no restart. Must not be empty. |
| `NEST_GOOGLE_CLIENT_SECRET` | Unset | The client secret inline. A secret: never logged or echoed. Set only one of the two secret settings. |
| `NEST_GOOGLE_REDIRECT_URL` | Unset | The callback URL registered with the OAuth client, such as `https://nest.example.com/auth/google/callback`. Must be `https://` (`http://` only for `localhost` and `127.0.0.1`), have a path other than `/`, `/auth/google/login`, the `/auth/session` routes, `/auth/cli/...`, `/api/account/...` and `/api/v1/...`, and contain no credentials, query string or fragment. The auth listener serves its path; `https://` also makes cookies `Secure`. |
| `NEST_AUTH_HTTP_BIND` | `127.0.0.1:8080` | `host:port` of the plain-HTTP auth listener. Put a TLS-terminating reverse proxy in front of it. |
| `NEST_AUTH_ACCESS_TOKEN_TTL` | `900` | Seconds a browser or CLI access token is accepted. The session lifetimes apply to [CLI sessions](cli-login#sessions) too. 60 to 3600. See [Browser sessions](authentication#browser-sessions). |
| `NEST_AUTH_REFRESH_TTL` | `2592000` (30 days), or `NEST_AUTH_SESSION_MAX_LIFETIME` when that is shorter | Seconds a refresh session stays usable without being refreshed. Each refresh rotates it and starts this period again, never past the end of the login. Set it shorter to end unused logins earlier. At least `NEST_AUTH_ACCESS_TOKEN_TTL`. |
| `NEST_AUTH_SESSION_MAX_LIFETIME` | `2592000` (30 days) | Seconds after sign-in when the login ends however often it is refreshed; the User then signs in again. Stored at sign-in, so a change applies to new logins only. At least `NEST_AUTH_REFRESH_TTL` when that is set, at least `NEST_AUTH_ACCESS_TOKEN_TTL`, at most 7776000 (90 days). |
| `NEST_AUTH_SESSION_CLEANUP_INTERVAL` | Unset (off) | Seconds between the Controller's passes that delete the sessions of ended logins (signed out, revoked, expired, ended by reuse detection or by `NEST_AUTH_SESSION_MAX_LIFETIME`), in short batches. A login that can still be refreshed keeps every session. Needs `NEST_DATABASE_URL`. 60 to 2592000 (30 days). See [Sessions of ended logins](authentication#sessions-of-ended-logins). |
| `NEST_AUTH_LEGACY_ORIGINS` | Unset | Earlier sign-in origins this listener still answers during an origin move: up to 4 exact `https://` origins, comma-separated, never the origin of `NEST_GOOGLE_REDIRECT_URL`. Recognized by the request's `Host`. Browser pages redirect to the canonical origin by `GET` only, the Google callback is never forwarded, browser session cookies are refused there (`410 legacy_origin`) except for logout, and the CLI's JSON routes keep working for older clients. See [Move the sign-in origin](origin-migration). |

### CI workload identity

The exchange of GitHub Actions OIDC tokens for short-lived service sessions is
opt-in and enabled by `NEST_WORKLOAD_OIDC_AUDIENCE`. It's served by the auth
listener, so it needs Google sign-in, plus `NEST_DATABASE_URL` and
`NEST_CONTROLLER_AUTH=session`. Which repositories, refs, workflows and
environments are trusted is set per service principal in the database, never here.
Service principals get no Controller HPC authority unless the operator sets
`NEST_SERVICE_EXECUTION=enabled`, and then only what their `run.*` grants allow. See
[Authenticate CI workloads with GitHub Actions OIDC](workload-identity).

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_WORKLOAD_OIDC_AUDIENCE` | Unset (disabled) | The exact `aud` a workload token must carry, and every trust policy must name, such as `https://auth.nest.example.org/workload`. 1 to 255 printable ASCII characters. Choose one unique to this deployment. |
| `NEST_WORKLOAD_TOKEN_TTL` | `600` | Seconds a service session is accepted. 60 to 3600. Never refreshed: the job exchanges a new OIDC token instead. |
| `NEST_SERVICE_EXECUTION` | `disabled` | `enabled` lets granted service principals run CI Executions on this Controller: `Execute`, `SubmitExecution`, `GetExecution`, `GetExecutionResult`, `GetExecutionLog`, `CancelExecution`, `ListEligibleProjects` and `ListExecutions`, each still checked against the principal's `run.*` grants, and `GetCapabilities`, which needs no grant. `disabled` refuses them all with `noninteractive_auth_unavailable`, whatever is granted. `enabled` needs `NEST_WORKLOAD_OIDC_AUDIENCE`; `disabled` needs nothing. Review existing `run.*` grants before enabling it (see [Upgrade and rollback](workload-identity#upgrade-and-rollback)). Every supported Compose file forwards it, `disabled` by default; see [Run Nest from GitHub Actions](github-actions#for-operators-enable-ci-executions). |
| `NEST_SERVICE_SESSION_LIMIT_MAX` | `20` | The most `max_active_sessions` a Project's Owners and Admins may give a service principal in the Console (see [Session limit](ci-access-approval#session-limit)). 1 to 100. Needs `NEST_WORKLOAD_OIDC_AUDIENCE`. `nest-db service-principal set-limits` isn't bound by it. |

### Console connection profiles

The Management Console's **Connect to Project** page (see
[Manage Projects in the browser](console#connect-to-a-project)) shows copyable setup
commands built from these settings. Without them it offers no connection profile:
it explains how to install Nest and sign in, and shows the operator which of these
settings to set (see [Connect to a Project](console#connect-to-a-project)). Users can
never enter an endpoint there. Each setting needs Google sign-in
(`NEST_GOOGLE_CLIENT_ID`).

On **Main** (`https://main.nest.cerulean.works`) set
`NEST_CONSOLE_CONTROLLER_ADDRESS=grpc.main.nest.cerulean.works:443` and
`NEST_CONSOLE_CONTROLLER_TLS=true`: the hosted pilot profile never applies there, so
without them Main's Connect page offers no Project selection or run commands.

| Variable | Default | Description |
| --- | --- | --- |
| `NEST_CONSOLE_CONTROLLER_ADDRESS` | Unset | The Controller's `host:port` as its users reach it, such as `nest-controller-release.tail8e5ba1.ts.net:50051` (Release's Tailnet) or `grpc.main.nest.cerulean.works:443` (Main's public gateway, with `NEST_CONSOLE_CONTROLLER_TLS=true`, labelled *Public gateway*). Shown first. Only a plain `host:port` is accepted, so nothing in it can change the copied shell commands. The hosted public gateway is refused here: offer it with `NEST_CONSOLE_HOSTED_PROFILE`. |
| `NEST_CONSOLE_CONTROLLER_TLS` | Unset | Required with a non-loopback address: `true` when that address serves TLS, `false` only for an encrypted, access-controlled private network such as an authorized Tailnet. With the hosted sign-in origin, a non-hosted address must be `true`, because the SDK sends the hosted session to it only over TLS (the copied settings then also name it in `NEST_HOSTED_SESSION_ADDRESS`). |
| `NEST_CONSOLE_HOSTED_PROFILE` | `off` | `pilot` also offers the hosted connection profile (`NEST_PROFILE=hosted`), labelled as a pilot. Offered only on the canonical hosted sign-in origin (`https://nest.cerulean.works`), and only to Users an operator approved with `nest-db pilot approve` (default deny; see [Hosted pilot visibility](origin-migration#hosted-pilot-visibility)). On the earlier origin it is accepted, so an upgrade before the origin move still starts, but not offered; set it only once the operator has approved the [gateway pilot](public-grpc-gateway) and announced it to its cohort. It never changes the SDK's default. Since v0.1.0a5 the hosted profile is the SDK's default (`nest.config.HOSTED_PROFILE_DEFAULT` is `True`), so a Controller of v0.1.0a5 or later labels it, for approved Users only, as the default that needs no setting. Users not in the pilot are shown no hosted profile either way. |
| `NEST_CONSOLE_INSTALL_REF` | The release tag the image was built from (`NEST_BUILD_TAG`), else `main` | The Git ref of the one-time install command the *Connect* panel shows: `main` for a Main deployment, or the release tag, such as `v0.1.0a5`, for a Release deployment. Only `main` or a `vX.Y.Z[aN|bN|rcN]` tag is accepted. Unset, an image built from a checkout that is exactly a `v*` tag (or with `--build-arg NEST_BUILD_TAG`) defaults to that tag; one built with `NEST_BUILD_CHANNEL=release` (set once on the Release deployment) defaults to `v` plus its package version when that is a final or pre-release, else it warns and keeps the commit pin. `install_ref` in `nest.toml` and then this variable override the image's tag. With `main`, the panel installs the commit in `NEST_BUILD_REVISION` instead, when the Controller knows it. |
| `NEST_CONSOLE_LANGUAGES` | `en,zh-TW` | The Console's languages, a comma-separated list of `en` and `zh-TW` (Traditional Chinese, Taiwan); English is always offered. Unset or empty, both are offered. With only `en`, the Console has no language switcher, ignores the browser's `Accept-Language` and shows everything in English. With `en,zh-TW`, it starts in the language a person chose (kept in their profile and a `nest-locale` cookie), else the browser's, else English. An unknown language is refused at startup. `languages` in `nest.toml`. See [Console languages](console#console-languages). |
| `NEST_BUILD_TAG` | Set by the Controller image | The release tag (`vX.Y.Z[aN|bN|rcN]`) of the commit the image was built from, recorded only when that commit is exactly a tag; untagged images record nothing. Not an operator setting. It is the first default of `NEST_CONSOLE_INSTALL_REF`; an invalid value is ignored and the default stays `main`. |
| `NEST_BUILD_CHANNEL` | `main` (a build argument, also set in Compose) | The channel the image was built for: `release` on the Release deployment, set once in its environment, else `main`. On `release`, the *Connect* panel defaults to the tag `v` plus the package version (#424). |
| `NEST_BUILD_REVISION` | Set by the Controller image | The full 40-character commit the Controller was built from. Not an operator setting: the image records it at build time and its entrypoint sets it (see [Deploy](deploy#configuration)). Unless `NEST_CONSOLE_INSTALL_REF` names a release tag, the *Connect* panel's install command pins this commit, or falls back to `main` with a note when it is unset. Anything but a full lowercase commit is refused at startup. |

### Platform administrator bootstrap

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL` | Unset | The Google account that becomes the first `platform_admin` at its first sign-in with a verified address. Takes effect once: after the bootstrap is recorded in the database, changing or unsetting it grants and removes nothing. Requires `NEST_DATABASE_URL` and Google sign-in (`NEST_GOOGLE_CLIENT_ID`). Never logged. See [Bootstrap and recover platform administration](platform-admin). |

### Reserved settings

These names are part of the contract for features that do not exist yet. The
Controller refuses to start when one is set, rather than ignoring it:

| Variable | Planned use |
| --- | --- |
| `NEST_AUTH_TOKEN_FILE` | Static service tokens. Callers authenticate with Nest sessions (`NEST_CONTROLLER_AUTH`). |
| `NEST_INTEGRATIONS` | Optional integrations, comma-separated. |

Direct backend users can set [`backends.slurm.SlurmConfig`] instead. Review the
deployed batch scripts for memory and cluster-specific settings.

## Docker Compose

Compose uses the same contract. Each Controller definition passes an explicit list
of the variables above (all Controller settings except `NEST_PROVIDERS`, the
`NEST_PROVIDER_<ID>_*` family, the reserved settings and the pending-job timeouts)
so unrelated host variables never reach the Controller. Unset values become empty,
which means unset. The container listens on `0.0.0.0:50051` and defaults to Slurm
mode. Once `NEST_GOOGLE_CLIENT_ID` is set, `NEST_AUTH_HTTP_BIND` defaults to
`0.0.0.0:8080` inside the container; publish or route that port to your
TLS-terminating proxy. For several Platforms, use a `platforms.env` file or
`NEST_PLATFORMS_ENV`.

`compose.dokploy.yaml` is the environment-only deployment: no host file is mounted,
the Tailscale Auth Key comes from `NEST_TAILSCALE_AUTHKEY` and an optional Serve
configuration from `NEST_TAILSCALE_SERVE_CONFIG` (both reach only the sidecar), and
the `local-db` and `migrate` profiles add PostgreSQL and `nest-db upgrade`. See
[Deploy on Dokploy from environment variables](dokploy).

These variables configure Compose itself:

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_CONTROLLER_IMAGE` | `nest-controller:local` | The Controller image. The file-based Compose files build it from this checkout under this local tag; tags are shared by every Compose project on the Docker host, so give each deployment on one host its own (see [Run Main and Release side by side](multi-environment)). `compose.dokploy.yaml` never builds: there it is the digest reference of the image CI published (`ghcr.io/cerulean-works/nest-controller@sha256:...`), with `NEST_POSTGRES_TLS_IMAGE`, `NEST_GRPC_GATEWAY_IMAGE` and `NEST_GRPC_CERTIFICATES_IMAGE` for its other services (see [Deploy prebuilt, digest-pinned images](deploy-images)); unset there, it is a never-pullable `nest-image-not-set.invalid/...` reference, so the deploy fails closed. |
| `NEST_DEPLOY_CHANNEL` | unset | `compose.dokploy.yaml` deployments only: the channel the deployment runs, `main` or `release`. Read only by the deployment doctor's `preflight`, from its `--env-file` alone (never from the shell), which fails when the file's line is missing, unknown or interpolated, when a shell `NEST_DEPLOY_CHANNEL` or `--channel` disagrees with it, or when any prebuilt image's `works.cerulean.nest.channel` label does not name it. No container reads it. |
| `NEST_CONTROLLER_HOST_IP` | `127.0.0.1` | Host interface for the published gRPC port. Use the host's Tailscale IPv4 address for Tailnet clients. |
| `NEST_CONTROLLER_PORT` | `50051` | Published host port; the container always listens on port 50051. |
| `NEST_SSH_DIR` | `./ssh` | Mode A: existing host directory containing the SSH configuration, key, and verified host keys. The container uses a private copy at `/home/nest/.ssh`, so in-container paths such as `/home/nest/.ssh/tls.key` work for the file settings above. |

The optional `local-db` profile's PostgreSQL service also reads
`NEST_POSTGRES_IMAGE`, `NEST_POSTGRES_PASSWORD_FILE`, `NEST_POSTGRES_PORT` and
`NEST_POSTGRES_DATA_DIR`; see
[Run PostgreSQL with Docker Compose](database#run-postgresql-with-docker-compose).
The Controller never receives them.

See [Deploy with Docker Compose](docker-compose) for setup and operating commands.

**Mode B without host mounts.** `compose.managed-ssh.yaml` removes the SSH
directory mount and defaults `NEST_SLURM_SSH_MODE` to `B`:

```bash
export NEST_SLURM_LOGIN_NODES=login1.example.edu NEST_SLURM_SSH_USER=svc-nest
export NEST_SLURM_ACCOUNT=physics NEST_SLURM_WORKDIR=/scratch/svc-nest/nest
export NEST_SSH_KNOWN_HOSTS_DATA="$(cat known_hosts)"
export NEST_SSH_PRIVATE_KEY="$(cat id_ed25519)"
docker compose -f compose.yaml -f compose.managed-ssh.yaml up -d
```

**Optional Mode A Tailnet transport.** `compose.tailscale.yaml` also accepts the
following. They configure only the sidecar; the Controller never receives them, and
neither Mode B nor the SDK needs them.

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_TAILSCALE_AUTHKEY_FILE` | `./secrets/tailscale-authkey` | Private host file containing an official Tailscale Auth Key; mounted only into the sidecar as a Compose Secret. Dokploy: `../files/tailscale/authkey`. |
| `NEST_TAILSCALE_HOSTNAME` | `nest-controller` | Sidecar's name in your personal Tailnet. |
| `NEST_TAILSCALE_IMAGE` | `tailscale/tailscale:v1.104.4` | Official sidecar image, pinned to a version; may be overridden with a reviewed version or digest. |

The sidecar uses userspace SOCKS5 on `tailscale:1055`, a persistent state volume,
and `tag:nest-controller`. Configure the SSH alias using the supplied template
and restrict that tag to the Login Node's SSH port in your Tailnet policy.

The image healthcheck runs `python -m nest.healthcheck`, which reads the same
`NEST_CONTROLLER_BIND` and `NEST_TLS_*` settings.

## Deadlines and resources

| Operation | Default | Setting | Error when exceeded |
| --- | --- | --- | --- |
| Client `Execute` RPC | 900 seconds | `NEST_RPC_TIMEOUT` (client) | `RpcTimeoutError` |
| SSH commands and file transfers | 60 seconds | `NEST_SSH_TIMEOUT` | `SSHTimeoutError`; `SubmissionUnknownError` during `sbatch` |
| Worker job polling | 600 seconds | `NEST_RESULT_TIMEOUT` | `QueueTimeoutError` if the job never started, otherwise `ExecutionTimeoutError` |
| Environment build polling | 1,800 seconds | `NEST_ENVIRONMENT_TIMEOUT` | `QueueTimeoutError` or `ExecutionTimeoutError` |
| Recording a run that finished while no client asked for it | Sweep only (the default): one sweep after 780 seconds unchanged | `NEST_OBSERVE_INTERVAL`: within one interval | — |
| Job pending for a reason it cannot outwait | 120 seconds | `NEST_PENDING_BLOCKED_TIMEOUT` | `JobBlockedError` |
| Job pending on a QoS or association limit | Polling deadline | `NEST_PENDING_LIMIT_TIMEOUT` | `JobBlockedError` |
| Slurm job time limit | `00:05:00` | `@nest.remote(time=...)` per call, bounded by `NEST_LIMIT_WALLTIME` under `NEST_ADMISSION_POLICY=bounded` and by a Project limit or Platform ceiling under either policy (on `NEST_EXECUTION_REGISTRY=legacy`, only by Slurm's partition and QoS limits); otherwise `NEST_SLURM_TIME` or `NEST_PROVIDER_<ID>_TIME` | `ExecutionTimeoutError` (Slurm state `TIMEOUT`) |
| Environment build time limit | `00:10:00` | `#SBATCH --time` in `scripts/environment-smoke.sbatch` | `ExecutionTimeoutError` (Slurm state `TIMEOUT`) |

The client RPC deadline covers the whole call: environment preparation, queueing,
execution, and download. The Controller deadlines are counted separately, so the
default environment build deadline is longer than the client's. A long build can
end with `RpcTimeoutError` while the Controller keeps waiting. Raise
`NEST_RPC_TIMEOUT` or lower the Controller deadlines if you need the classified
Controller error. Status queries and downloads can extend each polling deadline by
up to one SSH timeout.

The job's time limit and the wait for its result are separate. `time=` lets the
job run longer, but a blocking `.remote()` still waits only
`NEST_RESULT_TIMEOUT` on the Controller (600 seconds by default; a public pilot
Controller keeps `NEST_ENVIRONMENT_TIMEOUT` plus `NEST_RESULT_TIMEOUT` under 1,200
seconds) and `NEST_RPC_TIMEOUT` on the client. When either expires, the call
raises `ExecutionTimeoutError` or `RpcTimeoutError` while the job keeps running
to its own limit. For work longer than that wait, such as a 35-minute
evaluation, use `.submit()`; see
[Submit detached executions](detached-executions#long-running-work).

No timeout cancels a submitted Slurm job, and Nest never retries a submission.
`JobBlockedError` cancels the job only when `NEST_CANCEL_BLOCKED_JOBS` is `true`.
[Handle remote errors](remote-errors) describes each error and when it is safe to
call again.

### Resources

`@nest.remote(gpu=..., cpu=..., nodes=..., time=..., memory=...)` defaults to
`gpu=0`, `cpu=0`, no `nodes`, no `time` and no `memory`. The Slurm Controller passes `gpu` to the worker
job as `--gpus-per-node`, `cpu` as `--cpus-per-task` and `time` as `--time`.
`time` is a Slurm time string (`"120"` is 120 minutes, `"2:00:00"`,
`"1-00:00:00"`) or a `datetime.timedelta`; unset, the Platform's
`NEST_SLURM_TIME` applies. `0`, `UNLIMITED` and unparsable values are refused when
the decorator is created and, from older clients, by the Controller
(`INVALID_ARGUMENT`, `invalid_time`). Under `NEST_ADMISSION_POLICY=bounded` a time
above `NEST_LIMIT_WALLTIME` is refused (`limit_walltime`) before anything is
registered; a Project's wall-time limit or a Platform ceiling, once set, bounds
it the same way under either policy; see [Admission limits](admission-limits).
Under `NEST_ADMISSION_POLICY=slurm`, `NEST_LIMIT_WALLTIME` itself is not
enforced, and on the legacy path (`NEST_EXECUTION_REGISTRY=legacy`) Nest sets no
ceiling at all: Slurm's partition and QoS limits decide. `cpu=0` asks for one CPU (a distributed call asks
for `NEST_SLURM_DISTRIBUTED_CPUS` per rank); `gpu=0` uses the worker script's
`#SBATCH` GPU directive, except on the Platform's
[CPU partition](#cpu-only-calls), where the job holds no GPU. `nodes` makes the call distributed; see
[Run distributed functions on several nodes](multinode) and
[Job shape](#job-shape). `memory` is the worker job's `--mem` per node, a Slurm
size such as `"32G"` or `"4096M"` (no suffix: MiB). Memory per node is chosen in
this order: the call's `memory`; for a CPU-only call, its CPUs per node times
`MEMORY_PER_CPU`; else the GPUs per node (the default one for a CPU-only call)
times the Platform's `MEMORY_PER_GPU`; else no `--mem`, so the worker script's `#SBATCH --mem=1G`
applies (under `NEST_ADMISSION_POLICY=bounded` the Controller passes that default
explicitly, `--mem=1024M`, and bounds it like any other). `0`, `K` sizes and fractions are refused (`INVALID_ARGUMENT`,
`invalid_memory`). Under `NEST_ADMISSION_POLICY=bounded` a memory per node above
`NEST_LIMIT_MEMORY_PER_NODE` is refused (`limit_memory_per_node`) before anything
is registered; under `slurm` and on the legacy path only Slurm's limits (such as
the partition's `MaxMemPerNode`) bound it. The worker exposes GPUs to the function only
when `gpu` is positive; see [Run functions on GPUs](gpus). Environment builds use
the Platform's build allocation (by default no GPU and 4 CPUs; see
[Environment build](#environment-build)) and the time limit in the deployed
`scripts/environment-smoke.sbatch`, whatever the call's `gpu`, `cpu` and `time`.
Use `gpu=1` for a smoke test on the team's Nano4 partition.
Negative counts are rejected before anything is submitted. The local Controller
does not allocate resources.

For deployment steps, see [Deploy a Slurm Controller](deploy); for local
execution, see [Run a local Controller](local-controller).

## Logging and troubleshooting

The Controller and worker commands write logs to **stderr** at `INFO` by default.
Set `NEST_LOG_LEVEL` to `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL` before
starting the Controller. The Controller rejects invalid values at startup; worker
commands warn and fall back to `INFO`.
`DEBUG` adds file sizes, SSH timings and runtime readiness checks; it does not
print serialized calls or dependency file contents.

```bash
NEST_LOG_LEVEL=DEBUG uv run python -m nest.controller 2>controller.log
```

Command log lines include a UTC timestamp, severity, module, process ID and
`request_id`. Execution stages also record elapsed milliseconds. Startup and
shutdown messages use `request_id=-` because they are outside any request.

The `nest.signal` logger writes at `INFO` whatever `NEST_LOG_LEVEL` is. Its lines,
such as `signal sign_in outcome=failed reason=busy`, are what the hosted pilot
monitor counts ([Monitor the hosted pilot](monitoring#sign-in-and-pilot-approval)).
They hold only values from fixed lists: no address, token, email or ID.

### Enable client logs

Importing Nest does not configure application logging. In your client program,
configure the `nest` logger before calling `.remote()`:

```python
import logging
import nest

handler = logging.StreamHandler()
handler.setFormatter(
    logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s request_id=%(request_id)s %(message)s",
        defaults={"request_id": "-"},
    )
)
logger = logging.getLogger("nest")
logger.setLevel(logging.INFO)  # Use DEBUG for additional detail.
logger.addHandler(handler)
logger.propagate = False
```

`NEST_LOG_LEVEL` configures the Controller and worker commands. The SDK follows
your application's Python logging configuration. Neither import nor the command
logging setup replaces the application's root logger handlers.

### Follow an execution

1. Find the `request_id` in the client's `Remote execution started` message.
2. Search the Controller log for that ID. RPC entries show the method and elapsed
   time. Errors include the original exception traceback; rejected RPCs show their
   gRPC status. Older clients without an ID receive a new one in the Controller log.
3. For Slurm execution, find `Execution scheduled` to map the request to its
   `job_id`, `execution_id`, `environment_id` and `job_dir`. Environment preparation
   separately records its build job ID and cache hits or misses.
4. Inspect `worker-<job_id>.out` or `env-<build_job_id>.out`: in the attempt's
   directory, `NEST_SLURM_WORKDIR/jobs/<execution ID>/attempts/<attempt>/`, for
   a call submitted through the Execution Registry (the Controller passes
   `sbatch --output`), otherwise in `NEST_SLURM_WORKDIR`, where the deployed
   batch scripts' `#SBATCH --output` names them.
   The worker and isolated user interpreter receive the request ID and log level
   explicitly, including when Apptainer clears the host environment.

Deploy the updated Python runtime **and** `scripts/worker.sbatch` together to
preserve the request ID and log level across Slurm workers. Existing three-argument
worker script invocations still work; their worker generates its own request ID.

Slurm polling records the initial state and later state changes at `INFO`, so an
unchanged queue state does not flood the log. A timeout records the job ID; it does
not cancel the job. A completed worker or RPC means a result was produced or
transported: a user function exception can still be returned as
[`errors.RemoteExecutionError`], with an error log at the worker and client.

Logs record metadata rather than function arguments, return values, serialized
payloads or the contents of `pyproject.toml` and `uv.lock`. Exception messages,
tracebacks and remote command error output can contain application-specific data.
