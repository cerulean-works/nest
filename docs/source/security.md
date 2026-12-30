# Security and limitations

This page is for operators and users of a Nest deployment. It states what Nest
protects, what it does not, and its known limitations.

Nest currently uses Python object serialization for remote function execution.

Deserializing untrusted Python payloads may execute arbitrary code.

With a database, the Controller authenticates every gRPC call with a Nest session
and authorizes it with the Project policy (see
[Authenticated execution](#authenticated-execution)). It does not provide per-user
HPC identity management: every job runs as the Controller's configured HPC account.

Only trusted users should be granted access to the Controller.

**Authentication and authorization are not isolation.** Session authentication
decides *who* may submit to *which* Project; it does not sandbox what a submitted
function does. Every Run executes trusted, deserialized Python as the Controller's
single HPC account, in a work directory shared by all Projects, without an OS
sandbox or per-user HPC identity. A member of any approved Project can therefore
read or change what other Projects' Runs leave in that account. Approve only
Projects whose members you would trust with the account itself.

For the current team deployment, restrict network access using Tailscale Grants / ACLs.

Do not expose the Controller directly to the public Internet.

[Public API security and abuse controls](public-api-security) describes the
Controller-side bounds, rate limits and origin checks, and
[Admission limits](admission-limits) the per-User, per-Project and per-Platform
quotas. They limit abuse by authenticated, trusted callers; they do not make
it safe to run untrusted code.

The [shared Tailscale deployment](tailscale-shared) exposes only TCP 50051 to
accepted, policy-authorized recipients. All callers still submit work as the
Controller's single HPC SSH user. Node Sharing and Grants restrict network
reachability; they do not authenticate callers inside Nest or isolate jobs.

Project roles (see [Share Projects and manage roles](projects)) are enforced by
one server-side, deny-by-default policy on the Projects API and the gRPC execution
service alike. They grant no HPC authority: Run actions also need the Provider's
permission, which no Project role or Platform Admin role implies.

A CI service principal (see [CI workload identity](workload-identity)) is never a
Project member. It may run Executions only on a Controller where the operator set
`NEST_SERVICE_EXECUTION=enabled` (off by default, so `run.*` grants recorded by
earlier releases give no authority until then), and only where an explicit `run.submit` grant on
the Project and the served Platform is in force. It may read and cancel only its own
Executions with `run.read` and `run.cancel`, and always runs as the Controller's
Mode A account with the Project's mapped Slurm account: never Mode B, a person's
HPC binding or a fallback account. Grants are read on every request and checked
again, with the session, trust policy and principal locked, in the transaction
that records each attempt; the database refuses a service attempt without one.
`SubmitJob`, `GetJobStatus`, `CancelJob` and every User API refuse service
sessions.

## Authenticated execution

`NEST_CONTROLLER_AUTH=session`, the default when `NEST_DATABASE_URL` is set, makes
every gRPC call carry a Nest CLI session (`authorization: Bearer <access token>`,
sent by the SDK to the hosted Controller, or to any Controller when
`NEST_AUTH_URL` names the sign-in origin; see
[Sign in from the command line](cli-login)) and checks it with
[`authz.ExecutionAccess`], which uses the same [`authz.Authorizer`] as the Projects
API:

| RPC | Needs | Refused as |
| --- | --- | --- |
| `Execute`, `SubmitJob` | `run.submit` in the Project named by `NEST_PROJECT_ID`, a `jobs:run` scope, a Project approved for the Controller's Provider (durable approvals with `NEST_PROVIDER_APPROVALS=database`, or `NEST_PROVIDER_ALLOWED_PROJECTS`), and for Slurm the served Platform eligible for the Project | `NOT_FOUND` when not a member or the Platform is not eligible, `PERMISSION_DENIED` for the role, scope or Provider |
| `GetJobStatus` | `run.read` in the job's recorded Project, and the job's Platform (the served one) still eligible for it | `NOT_FOUND` |
| `CancelJob` | `run.cancel` in the job's recorded Project, being its submitter, and the job's Platform still eligible | `NOT_FOUND`, or `PERMISSION_DENIED` for someone else's Run |

- A call without an accepted session is refused with `UNAUTHENTICATED`. Browser
  session tokens are not accepted, and a revoked session, a disabled User or a
  removed member is refused from the next call on: nothing is cached.
- Reading a Run is one rule on every surface (gRPC, CLI and Console): `run.read`
  shows any member, viewers included, every Run's metadata (state, timeline,
  resources, Slurm accounting, function name, error kind). Its output and result,
  and its free-form text (error messages, a build's failure reason and last log
  lines), need `artifact.read_sensitive` (its
  submitter, or the Project's Owner or Admin; `PERMISSION_DENIED` or `403`
  otherwise, recorded), and its worker and build logs an active `platform_admin`
  as well. A non-member is refused as not found.
- Each submission records its Project and submitter with the job. A job recorded
  without a Project, such as one from before authentication, cannot be read or
  cancelled through an authenticated Controller.
- Unauthorized access is denied by default: with no Provider approval no Run is
  accepted, and without Google sign-in nobody can obtain a session. Durable
  approvals are read at every submission with no cache, and when the database
  cannot answer the call is refused (`UNAVAILABLE`), never treated as approved.
- Only an active `platform_admin` may create Projects, and the
  [privileged management API](privileged-api) serves administrators' browser
  sessions only. Being an administrator grants no Project role or compute.
- Session tokens travel only over TLS (`NEST_TLS_CERT_FILE` and `NEST_TLS_KEY_FILE`)
  or a loopback listener. On a network that is already encrypted and
  access-controlled, such as an authorized Tailnet, the operator approves plaintext
  gRPC explicitly with `NEST_CONTROLLER_ALLOW_PLAINTEXT=true`; the Controller
  refuses to start otherwise.
- Nest authorization and HPC permissions stay separate. A Nest session is never sent
  to a login node, and Slurm and UNIX permissions on the cluster are unchanged.

`NEST_CONTROLLER_AUTH=none`, the only mode without a database, serves every caller
that can reach the listener; the network restrictions above are then the only
access control, and the Controller logs a warning when it listens beyond loopback.

Every submission and cancellation, every refusal on either API, and identity,
session, invitation and Provider changes are recorded without secrets in the
[security audit log](audit-log).

## Platform authorization

HPC Platforms (see [Register HPC Platforms and login nodes](platforms)) are
authorized by the same server-side, deny-by-default policy as Projects. There is
no separate Platform role: a User may use a Platform only through an active
membership in a live Project that the operator granted the Platform to, and only
while the Platform is active. Every decision is made from the authenticated
principal and the immutable Project and Platform IDs, read from the database on
each call; a client can name a Platform or an approved login node only as a
reference to check, never as authority.

| Operation | Interfaces | Enforced by | Refused as |
| --- | --- | --- | --- |
| Discover Platforms, describe one | `GET /api/platforms[/<id or slug>]`, `nest platforms`, [`platforms.list_platforms`] | [`authz.PlatformCatalog.list_platforms`], `.resolve_platform` | not found (HTTP 404) |
| Read a Project's eligible Platforms and default | `GET /api/projects/<id>/platforms`, [`platforms.project_platforms`] | [`authz.PlatformCatalog.project_platforms`] (`project.platform.read`, any role) | not found for a non-member |
| Choose or clear a Project's default | `POST /api/projects/<id>/platforms/default` (browser only) | [`authz.PlatformCatalog.set_project_default`] (`project.platform.default.set`, Owner and Admin) | 403 for the role, 404 for a Platform that is not eligible |
| Select the Platform and login node of a submission | gRPC `Execute`, `SubmitJob` with the Execution Registry | [`authz.PlatformCatalog.select_platform`], `.select_login_node`, then [`authz.AccountResolver`] | `NOT_FOUND`, or `FAILED_PRECONDITION` with the reason |
| Submit, read or cancel a Slurm job on the served Platform | gRPC `Execute`, `SubmitJob` (legacy path), `GetJobStatus`, `CancelJob` | [`authz.ExecutionAccess`]: the Project check, then [`authz.PlatformCatalog.authorize_platform_action`] | `NOT_FOUND` |
| Register, change, disable Platforms, approve login nodes, grant Projects | `nest-db platform` on a host with the database credentials | The database: each change must name an operator, or is refused | not applied |

- **Fail closed.** A revoked grant, a disabled Platform, a removed member, a
  disabled User or a deleted Project is refused from the next call on, and a
  refused Platform is never replaced by another. A Controller whose served Platform
  is not in the catalog refuses every Platform-bound RPC. Running with trusted
  Mode A credentials never skips a check.
- **No existence leaks.** The Project check comes first, so a non-member learns
  nothing about a Project's Platforms. A Platform the caller may not use is
  answered exactly like one that does not exist, and no host, port, host key or
  SSH option is ever returned to a caller. An error message is the text of the error's
  kind; the full error is in the Controller log and, for a run, in its record, which a
  Platform administrator who may read the run's output sees.
- **Separate authorities.** No Project role, Organization role or `platform_admin`
  makes a Platform eligible, changes the catalog through an API, or grants a UNIX
  account, a Slurm account or any other HPC identity. Catalog changes are
  operator actions with database credentials; Slurm account choice is the
  [Slurm Account Registry](slurm-accounts)'s.
- **Audited.** Every catalog change, grant and default change is recorded by a
  database trigger with the operator or the acting User. Every refusal is recorded
  as the refused action (such as `run.submit` or `platform.resolve`) with the
  actor, session, Project, reason (such as `platform_not_authorized`) and Platform
  ID, never an endpoint credential. See [Review the security audit log](audit-log).

**Execution authority and HPC bindings.** Whose HPC identity a
registry-backed submission runs as is decided on the server from the deployment
(`NEST_EXECUTION_AUTHORITIES`), Platform and Project policies, before any login
node is selected. A client can only ask for an authority; one the policies do not
permit is refused, and `user_owned` (Mode B) never falls back to the Controller's
Mode A credentials. `user_owned` needs the caller's own HPC account binding
verified by an operator-recorded, independent attestation: a typed username or a
successful relay is no evidence. Each attempt pins its authority, policy versions
and binding version. No password, OTP, SSH key or session is stored. This is a
policy and audit control, not HPC isolation: Nest has no per-user UNIX, workspace
or job isolation yet, so do not admit untrusted users. See
[Authorize execution authority and HPC account bindings](hpc-access).

Future interfaces, such as the Relay, a Web UI or Mode B interactive SSH, must use
the same checks: resolve and authorize the Platform with
[`authz.PlatformCatalog`] after the Project check, bind it to the authenticated
principal, and answer refusals as not found. A Web UI may hide controls that will
be refused; that is never the check. None of these interfaces exists yet.

## Personal API tokens

A personal API token ([Read GPU usage from a service](usage-api)) reads GPU usage
for a service and nothing else. It is accepted only by `GET /api/v1/usage`, only in
the `Authorization: Bearer` header, and only from a server: a request carrying a
browser's `Origin` or `Sec-Fetch-Site` header is refused and no CORS header is
sent. Every other route, the Console, the sign-in and CLI session routes and the
gRPC Controller refuse it, so a token can't sign in, make tokens or run work.

- **Never more than its owner.** Each call intersects the token's scopes and
  Project allowlist with its owner's roles, read in the same database snapshot as
  the figures. A removed role, a lost `platform_admin`, a disabled or deleted
  owner, revocation and expiry take effect on the next call; nothing is cached.
  `admin.usage.read` needs an active `platform_admin` both to be granted and on
  every call, and lasts 90 days at most.
- **The secret is not stored.** A token is `nest_pat_<id>_<secret>`; the row keeps a
  16-byte salt and HMAC-SHA256 of the secret keyed by it, found by the id and
  compared with `hmac.compare_digest`. An unknown id costs the same HMAC. The
  secret is 256 random bits, so a slow KDF would add nothing but a cost any
  unauthenticated request could impose. The value is shown
  once, in the answer that made it (`Cache-Control: no-store`), and never logged.
- **Refusals don't say why.** A wrong, expired or revoked token is `401`; a
  Project it may not read is `404`, whether or not the Project exists. Each token
  is limited to 60 requests a minute.
- **Management is a browser's.** Tokens are made, rotated and revoked only with a
  browser session and its same-origin check. Disabling or deleting a User, or
  revoking all their sessions, revokes their tokens; a platform administrator can
  revoke anyone's, with a reason. Every change, and every API call with its query's
  shape, is in the security audit log, never the value, hash, name or address.

## Deployment credentials

Keep SSH keys, `known_hosts`, and the Tailscale Auth Key in the ignored `ssh/` and
`secrets/` directories, Dokploy File Mounts, or the deployment platform's
environment settings ([Deploy on Dokploy from environment variables](dokploy)),
never in Git, a committed `.env`, or Compose YAML. Keep `StrictHostKeyChecking yes` with a verified `known_hosts`; never use
`accept-new`, `no`, or `/dev/null` to work around a host-key error. The test suite
fails if a tracked file contains a private key or token, or weakens host-key
verification. See [How deployments are validated](deployment-architecture).

Every credential can also be given directly in the environment
([Credential sources](configuration#credential-sources)): the database password,
the Google client secret, the SMTP password, gRPC and database TLS keys, SSH keys,
`known_hosts`, Mode A SSH configuration, and in `compose.dokploy.yaml` the
Tailscale Auth Key. Set them from the platform's secret store or environment
panel, never in Git. Nest never logs them, masks them in its own log output,
and keeps them out of SSH, `scp` and local worker processes, so user code, Slurm
jobs and login nodes never receive them. Files that OpenSSH or libpq need are
generated in private tmpfs directories (`0700`, files `0600`) with literal writes
that never replace an existing file. Direct values remain visible through
`docker inspect`, `/proc/<pid>/environ` and the platform's stored settings to
anyone with that access, so prefer the `*_FILE` forms where a secret-file mount is
available; see [Security trade-offs](dokploy#security-trade-offs). Mode B always
uses `StrictHostKeyChecking=yes` and ignores every SSH configuration file. Inline
Mode A SSH configuration that weakens host-key checking is refused.

The Controller database (see [Store Controller records in PostgreSQL](database))
holds job metadata, not payloads or credentials. Connect to it with
`NEST_DATABASE_SSLMODE=verify-full` and a CA (with `compose.dokploy.yaml`'s
`local-db`, the deployment's own internal CA does this by default), keep its password in
`NEST_DATABASE_PASSWORD_FILE` or `NEST_DATABASE_PASSWORD` rather than the URL, and
store backups encrypted.
Nest redacts the URL's password and query string in every error and log line.
The optional `local-db` Compose profile reads a generated password from a file
and publishes PostgreSQL on `127.0.0.1` only, with no setting to change the
interface, because it has no TLS. Do not override its `ports` to publish it more
widely; databases other hosts reach need `verify-full` TLS.

Each `compose.dokploy.yaml` deployment with `local-db` has its own internal database
CA, whose private key is kept in a volume on the Docker host that only its
`postgres-tls` service mounts. This relaxes the earlier rule that a CA key stays off
the host, and only for this internal database TLS (decided 2026-12-20, #432). The
database is reachable only on the deployment's own internal network, the certificate
proves only that the server is that deployment's PostgreSQL, and no CA verifies
another deployment's database. Public gRPC certificates, and an operator CA used to
override the internal one, are unchanged: their CA keys stay off the host. See
[Security scope](database-tls#security-scope-the-internal-ca-key-stays-on-the-host).

Optional email delivery (see [Send email with SMTP](email)) always uses STARTTLS
or implicit TLS with a verified certificate, and never falls back to plaintext.
Keep the SMTP password in `NEST_SMTP_PASSWORD_FILE` from your secret manager.
Logs, errors and stored delivery errors never contain the password, recipient
addresses, message bodies, or invitation tokens. The `email_outbox` table does
hold recipients and, until delivery, bodies, so limit access to the database.

Optional Google sign-in (see [Sign in with Google](authentication)) verifies each
ID token's signature, issuer, audience, expiry, nonce and `email_verified`, binds
every callback to the browser that started it, and links Users by Google's `sub`,
never by email. Keep the client secret in `NEST_GOOGLE_CLIENT_SECRET_FILE`, and
serve the auth listener only through a TLS-terminating proxy.

Command-line sign-in (see [Sign in from the command line](cli-login)) is approved
in a signed-in browser, so no credential is typed into a terminal or passed in
`argv`. CLI sessions are scoped, short-lived and rotating, revocable with
`nest logout` or `nest-db sessions revoke`, and kept in a `0600` file. A Nest
session is not an HPC credential: it is never sent to a login node, and NCHC SSH
passwords and one-time codes are never asked for or stored by Nest sign-in.
Approve only sign-ins you started yourself: someone who sends you an approval link
is asking for your Nest account. With session authentication the SDK sends the CLI
session to the Controller over TLS or an approved encrypted network only, never to
an HPC login node.

The database also holds Users' names and email addresses, invited email
addresses, and identity-provider subject IDs (see
[Users, Projects and memberships](database#users-projects-and-memberships)).
Session secrets (refresh secrets and access tokens) and invitation tokens are
stored only as SHA-256 hashes, and
database errors that Nest logs name only the failing constraint, never row
values.

The first `platform_admin` is created once, from the verified Google account
named by `NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL`; later changes to the setting grant
nothing. Anyone holding the database credentials can grant the role with
`nest-db admin`, so treat those credentials as administrator credentials. Role
changes and bootstrap events are kept in an append-only audit log. See
[Bootstrap and recover platform administration](platform-admin).

## Reading lockfiles for offline packages

For a Platform whose compute nodes have no network, the Controller reads a user's
`uv.lock` in a separate child process, never in the Controller itself, so a bug in
uv's parser can't read the Controller's secrets (#435 Phase 2). The child gets an
empty environment, resource limits, its own session and, where the kernel supports
it, a Linux Landlock filesystem restriction (#500). It needs no new dependency or
privilege: the restriction uses the standard library and `prctl(PR_SET_NO_NEW_PRIVS)`
with the raw Landlock syscalls, and no image or container capability changes.

**Which kernels get the restriction.** Linux 5.13 or later when Landlock is enabled
in the kernel (`landlock` appears in `/sys/kernel/security/lsm`) and the container's
seccomp profile allows `landlock_create_ruleset`, `landlock_add_rule`,
`landlock_restrict_self` and `prctl`. That includes Linux 5.13 with Landlock ABI 1,
where the kernel always refuses to rename or link a file across directories, even
inside the allowed temporary directory; Linux 5.19 (ABI 2) handles those
cross-directory operations; and Linux 6.2 (ABI 3) or later also restricts
`truncate(2)`. Kernels before 6.2 (ABI 1 and 2) don't mediate `truncate(2)` on paths
outside the allowed tree, though opening them for reading or writing is still
refused. The live restriction tests run on an ABI 4 kernel; ABI 1–3 masking is
covered by unit tests, not a live kernel. Later ABIs add no further filesystem right
used here: network rights and device `ioctl` are not handled. The limitation is
filesystem access only; the kernel's Landlock does not mediate metadata calls such as
`stat(2)`, `chmod(2)`, `chown(2)`, `utime(2)`, `flock(2)`, `fcntl(2)` or `access(2)`,
and the child still relies on `uv export --offline` and its fixed empty environment
against the network.

**What the child and uv may open.** All other paths are denied for reading,
writing, creating, removing and executing, including `/proc`, `/sys`, home
directories and the Controller's environment, configuration, database or secret
files. The child's Landlock rules allow:

- the selection's private temporary directory (`project/`, `home/`, `cache/`): read,
  write, create regular files and directories, remove, rename and truncate, as the
  kernel's ABI allows, but not execute directly or create symlinks, FIFOs, sockets or
  device files;
- the configured `uv` binary: read and execute;
- the child's Python interpreter (`sys.executable`) and the dynamic loader
  (`ld-linux-x86-64.so.2` on x86_64, `ld-linux-aarch64.so.1` on aarch64): read and
  execute;
- the Python standard library and shared library under `sys.base_prefix/lib` or
  `lib64`, and the shared-library directories `/lib`, `/lib64`, `/usr/lib`,
  `/usr/lib64` and `/usr/local/lib`: read only;
- the `packaging` package directory: read, the child's only third-party import;
- `/etc/ld.so.cache` and, if present, `/etc/ld.so.preload`: read;
- `/dev/null`: read and write, for the child's `stdin`.

The dynamic loader can map any readable ELF file, including files the child writes
into its temporary directory, so a program such as `/usr/lib/git-core/git`, or an ELF
file the child writes there, can still run when invoked through the loader. It
remains inside the same Landlock ruleset and cannot open files outside the allowed
paths.

The child reports this on a dedicated pipe file descriptor that the Controller passes
to it: the child writes one fixed status word and closes the descriptor before it
reads the lock or starts uv, so uv never holds the channel. The Controller closes its
copy of the write end, reads at most 16 bytes non-blocking after ending the child
group, and treats any missing, oversized or unknown status as a failure; the status
is not part of the checked JSON answer and names no path or lock data. On a kernel
without Landlock (older than 5.13, not Linux, disabled, or the probe syscall reports
`ENOSYS`, `EOPNOTSUPP` or `EPERM` because seccomp blocks it), the child keeps the
earlier behavior with its empty environment, limits and separate session, and the
Controller logs one fixed warning per process. Any other probe failure — including
`EINVAL` or `EIO`, an unexpected exception, a failure to load libc on Linux, a
missing required Landlock right, or any failure applying the ruleset — does not leave
the child running unrestricted: it stops before reading the lock or starting uv, the
selection is reported as unavailable, and the Controller logs one fixed error per
process.

## Known limitations

- Experimental API with potential breaking changes.
- No isolation between Projects on the HPC side: all Runs share the Controller's
  HPC account and work directory.
- The wheel store for Platforms without a compute network (#435; it can't be turned on
  yet) doesn't separate Projects either. Projects may share one HPC user, and file
  permissions don't separate them. Batch scripts run outside the container and can
  change the store, even between the hash check and the installation. The finished
  `.venv` can also be changed by any Project's job, as in any environment today. Only
  separate HPC users close these gaps.
- No per-user HPC accounts.
- No automatic project source or data synchronization.
- No authentication without a database (`NEST_CONTROLLER_AUTH=none`, the
  [local development](local-controller) mode). `NEST_AUTH_TOKEN_FILE` (static
  service tokens) is reserved and rejected at startup.
- No OS sandbox or multi-tenant isolation for submitted code (see above).
- The SDK calls only the synchronous `Execute` RPC (`.remote()` waits for the
  result). Asynchronous `SubmitJob`, `GetJobStatus` and `CancelJob` are gRPC RPCs
  for prepared batch scripts, without an SDK wrapper; see
  [Execution service and RPCs](api/controller).
- The SDK does not choose an HPC Platform per call: Runs use the Project's
  default Platform (see [Default Platform](platforms#project-eligibility-and-default-platform)).
- Users cannot create their own Projects. A platform administrator creates them
  (the Console's *Platform* pages or the [privileged management API](privileged-api)),
  or an operator with `nest-db project create`, each time with an explicit Owner.
- Controller and backend deployment are managed by the host.

## Execution behavior

The client defaults to loopback and requires an explicit transport choice for
non-loopback addresses. TLS verifies the Controller's certificate and hostname.
The team deployment uses plaintext gRPC within its authorized Tailnet, with
access restricted by Tailscale and the host configuration.

Project dependency installation applies to the Slurm backend; a local Controller
uses its own environment.

Client RPC and backend polling deadlines do not cancel submitted Slurm jobs.
See [Environment variables and defaults](configuration) for current values and
[Handle remote errors](remote-errors) for failure handling.
