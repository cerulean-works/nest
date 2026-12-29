# Store Controller records in PostgreSQL

A Controller can keep its control-plane records in PostgreSQL: the HPC Platforms,
login nodes and Slurm accounts it may use, its Users and Projects, and every Slurm
job it submits. The records survive Controller restarts, upgrades, and host moves.
This page is for operators: it covers what is stored, how to
[configure the connection](#configure-the-connection), run
[migrations](#migrations), [back up and restore](#back-up-and-restore), and
[run PostgreSQL with Docker Compose](#run-postgresql-with-docker-compose).

The database is **externally managed** and **opt-in**:

- You provide the PostgreSQL server and an empty database, for example a managed
  cloud database or your organization's PostgreSQL cluster, and pass its URL in
  `NEST_DATABASE_URL`. The Controller never starts a server, never creates a
  database, and never falls back to SQLite, files, or memory. For development or a
  small self-hosted deployment, the optional `local-db` Compose profile can run the
  server for you (see [Run PostgreSQL with Docker Compose](#run-postgresql-with-docker-compose)).
- Without `NEST_DATABASE_URL`, the Controller runs stateless, as earlier releases
  did. Set `NEST_DATABASE_REQUIRED=true` to make a missing URL a startup error.
- When `NEST_DATABASE_URL` is set, the Controller checks the database before it
  accepts any RPC. It exits with status 3 if the database is unreachable, rejects
  the credentials or TLS settings, or has an out-of-date or modified schema. It
  never continues without the database it was given.
- Schema changes are applied only by the `nest-db upgrade` command, never by the
  Controller itself.

## What is stored

| Table | Contents |
| --- | --- |
| `provider_profiles` | One row per HPC Platform Profile, keyed by Platform ID (operator label and display name, login nodes, SSH mode and user, Slurm defaults). The environment stays the source of truth: the Controller rewrites these rows at every start, marks the default, and marks Platforms that were removed from the environment `active = false`. Rows are never deleted, so job records keep their Platform. A Platform ID is a permanent identity: the Controller refuses to start, and writes nothing, if the environment gives a recorded Platform a different operator label. If the recorded label is wrong, clear it with `UPDATE provider_profiles SET operator = NULL WHERE id = '<id>'`. |
| `jobs` | One row per `Execute` (kind `execution`) or `SubmitJob` (kind `batch`) request that reached Slurm: its Execution ID, provider, Slurm job ID, request ID, script and directories, resources, Nest's `status`, the last observed Slurm state, and the error kind and message on failure. |
| `email_outbox` | Messages queued for optional email delivery and their delivery status (see [Send email with SMTP](email)). Empty unless `NEST_EMAIL_ENABLED=true`. Each row keeps its recipient address; the body is cleared once the message is sent. |
| `users`, `user_identities`, `user_sessions`, `platform_role_assignments` | Nest Users, the external sign-in identities linked to them, signed-in sessions (stored as SHA-256 hashes of their secrets) and service-wide roles. See [Users, Projects and memberships](#users-projects-and-memberships). |
| `oidc_login_flows` | Google sign-ins started and not yet finished: SHA-256 hashes of the OAuth `state` and of the browser's sign-in cookie, with a 10-minute expiry (see [Sign in with Google](authentication)). Each row is deleted when its callback arrives or, once expired, when a later sign-in starts. Empty unless Google sign-in is enabled. |
| `organizations`, `organization_memberships` | Optional Organizations that group Projects, and their members' Organization roles. |
| `projects`, `project_memberships` | Nest Projects and their active members with their Project roles. |
| `project_email_invitations`, `project_invite_links`, `project_invitation_redemptions` | Pending email invitations, Invite Link grants, and each User's redemption of a link. Kept apart from memberships. |
| `platform_bootstrap`, `platform_audit_events` | The one-time record of how the first `platform_admin` was created, and the append-only audit log of platform role changes. See [Bootstrap and recover platform administration](platform-admin). |
| `hpc_platforms`, `hpc_login_nodes`, `hpc_platform_project_grants` | The HPC Platform Catalog: each Platform's immutable UUID and slug, its approved login nodes, and the Projects granted each Platform. See [Register HPC Platforms and login nodes](platforms). |
| `slurm_accounts`, `project_platform_accounts`, `project_platform_account_policies` | The Slurm Account Registry: accounts scoped to one Platform, and the accounts each Project may charge on each granted Platform. See [Map Slurm accounts to Projects](slurm-accounts). |
| `project_default_platforms` | Each Project's optional default Platform, one of its grants. See [Project eligibility and default Platform](platforms#project-eligibility-and-default-platform). |
| `hpc_platform_authority_policies`, `project_platform_authority_policies`, `hpc_account_bindings` | Versioned execution authority policies of each Platform and of each Project on a Platform, and each User's per-Platform HPC account binding versions with their verification and revocation state. No credential. See [Authorize execution authority and HPC account bindings](hpc-access). |
| `executions`, `execution_attempts`, `execution_attempt_options`, `execution_attempt_nodes` | The Platform-aware execution registry: each logical execution with its owner and Project, and each submission attempt with its Platform, login-node snapshot, HPC identity, Slurm account, resolved options and allocated nodes. See [Execution registry](#execution-registry). |
| `hosted_pilot_access` | Which Users the Console may show the hosted pilot connection profile (`approved` or `revoked`, never deleted), changed only by an operator with `nest-db pilot`. Visibility only: it authorizes nothing. See [Hosted pilot visibility](origin-migration#hosted-pilot-visibility). |
| `schema_migrations` | The applied schema versions and their checksums (see [Migrations](#migrations)). |

Every record has an `execution_id`, a UUID written as 32 lowercase hexadecimal
characters. The Controller generates it and stores the row before any SSH or Slurm
command. For an `execution` record the same ID names the remote execution
directory (`<workdir>/jobs/<execution_id>`, stored in `job_dir`) and is passed to
the worker job. So even a record whose submission outcome is `unknown` identifies
the directory to check for `output.pkl`:

```sql
SELECT execution_id, job_dir, error_message FROM jobs WHERE status = 'unknown';
```

`error_message` is the full error. Callers get the
[text of its kind](remote-errors#request-and-execution-ids-in-messages) instead.

A job record moves through these `status` values:

| Status | Meaning |
| --- | --- |
| `submitting` | Written before any SSH command. If it stays here, the Controller stopped or lost the database during submission. |
| `submitted` | `sbatch` returned the Slurm job ID. Batch jobs stay here; `slurm_state` is updated by each `GetJobStatus` call. |
| `succeeded` | An `Execute` worker finished, its function returned, and its result was returned. |
| `failed` | SSH or Slurm failed, and `error_kind` holds the [error kind](remote-errors); or the worker finished but its function raised (`remote_application_error`; Nest still returned its exception). |
| `unknown` | `sbatch` may have submitted a job, but no job ID arrived (`submission_unknown`); or an `Execute` worker finished but its outcome record could not be read (`remote_outcome_unreadable`) or, from a protocol 2 worker, is missing (`remote_outcome_missing`). |

Local execution (`NEST_EXECUTOR=local`) creates no job records. No user payloads,
results, or credentials are stored, nor are `SubmitJob` script arguments.

**If the database fails while the Controller runs**, a new Slurm request is refused
before any side effect, with gRPC status `UNAVAILABLE` and error kind
`database_unavailable` (`nest.errors.DatabaseUnavailableError`). Nothing was
submitted, so the call is safe to retry. Updates after a job was submitted are
logged as errors instead, and the RPC still returns its result, because the
job cannot be un-submitted. The pool reconnects on its own once the database is
back.

## Users, Projects and memberships

Migration `0003_identity_and_projects` adds the records that authentication and
shared Projects build on. [Google sign-in](authentication) creates Users,
identities and browser sessions, and the Projects API applies the authorization
policy to Projects and memberships (see
[Share Projects and manage roles](projects)), including invitations (see
[Invite people to a Project](invitations)). The data model and its rules are
enforced by the database.

**Separate identities.** Each kind of identity has its own key, and none is
derived from another:

| Identity | Key | Notes |
| --- | --- | --- |
| Nest User | `users.id`, a generated UUID | Never an email address. A User row exists only once a person has signed in or an operator has created it. |
| External sign-in identity | `user_identities (issuer, subject)` | The identity provider's stable subject ID (Google's `sub`) under its issuer, linked to one User. A changed email keeps the same User; a reused address on another subject is a different identity. These identity providers are unrelated to Compute Providers. |
| Nest Project | `projects.id`, a generated UUID | Independent of its name, its Owner, its Platforms and the Slurm accounts it may charge. Two Projects may share a name. |
| HPC Platform | `hpc_platforms.id`, a generated UUID, and the unique slug | Neither ever changes, and a Platform is never deleted. An environment profile (`provider_profiles.id`) is mirrored to the Platform whose slug is the profile ID. The operator label is metadata, not part of the key. |
| Slurm account | `slurm_accounts.id`, unique per `(platform_id, account_name)` | The Platform namespaces the account: the same account name on two Platforms is two accounts, and an account never moves to another Platform. Projects are only linked to accounts (`project_platform_accounts`); no Project or identity is keyed by an account name. UNIX users on a Platform are a separate namespace again (see [Execution registry](#execution-registry)). |

**Membership.** Users and Projects are many-to-many through `project_memberships`,
one row per (Project, User) (`UNIQUE (project_id, user_id)`), with a role of
`owner`, `admin`, `member` or `viewer`. Removing a member deletes the row, and
the member's access ends when that transaction commits.

**Exactly one Owner.** The Owner is the membership with role `owner`. The
database enforces exactly one per Project: a unique index allows at most one at
any moment, even across concurrent transactions, and a deferred constraint trigger
checks at commit that there is one. A Project and its first Owner are therefore
created in one transaction, and an Ownership Transfer demotes the old Owner and
promotes the new one in one transaction. [`db.ProjectStore`] applies these rules
for every caller:

- Creating a Project makes its creator the Owner.
- `owner` can be assigned only by the current Owner's transfer, never by adding a
  member, changing a role, or an invitation.
- The Owner cannot be removed or demoted; they transfer ownership first.
- Only the current Owner can transfer ownership or delete the Project. Deleting
  marks the Project `deleted_at`; its rows and job records are kept, and it no
  longer has members with access.
- Each change locks the Project row first, so concurrent changes to one Project
  apply one after another: of two racing transfers, the second finds its actor is
  no longer the Owner and fails. Writers that bypass the store are still stopped
  by the constraints.

**Creator, Owner and submitter are separate.** `projects.created_by_user_id`
records who created the Project, for audit only, and cannot be updated. The
current Owner is the `owner` membership. A job record's `project_id` and
`submitted_by_user_id` record the Run's Project and submitter. They are written
with the record, together or not at all, and a trigger rejects any later change,
so ownership transfers and membership changes never alter who submitted a Run.
Records written before authentication have neither. Projects and Users referenced
by job records cannot be deleted.

**Pending invitations are not memberships.** `project_email_invitations` holds an
invitation for a normalized email address, which needs no User row. At most one
invitation per address and Project is `pending`; its status (`pending`,
`accepted`, `declined`, `revoked`, `expired`) must match its timestamps. An
invitation's email delivery state is the `email_outbox` row whose `subject_ref` is
`invitation:<id>` (see [Send email with SMTP](email)), not a column here.
`project_invite_links` holds bounded, revocable Invite Link grants; its
`use_count` can never exceed `max_uses`, and `project_invitation_redemptions`
records each User's single redemption of a link. No invitation or link can grant
`owner`. Tokens are stored only as SHA-256 hashes.

**Sessions and other roles.** `user_sessions` stores browser and CLI sessions by
the hash of their secret, with an expiry and a revocation time; disabling a User
revokes all their sessions. Migration `0006_browser_session_rotation` makes each
row one refresh session in a *family* (`family_id`, capped by `family_expires_at`):
a refresh revokes the row as `rotated`, links it to its replacement
(`replaced_by_session_id`) and inserts the next row of the family. A revoked row
can never be restored, and a session's User, secret and family never change.
`session_access_tokens` holds the hashes of short-lived access tokens, each tied to
one session and deleted when that session is rotated or revoked. See
[Browser sessions](authentication#browser-sessions). Migration
`0007_cli_login_requests` adds `cli_login_requests`, the pending browser-approved
CLI sign-ins (hashes of their device and user codes, the requested scope, and the
decision, which moves only from `pending` to `approved` or `denied` and from
`approved` to `consumed`), and an immutable `scope` on `user_sessions`, set only for
`cli` sessions. See [Sign in from the command line](cli-login).
`platform_role_assignments` holds `platform_admin`,
and `organization_memberships` holds `org_admin` and `member`. Neither grants a
Project role, and no role grants Provider or HPC access. Migration
`0005_platform_admin_bootstrap` makes platform role assignments grant-or-revoke
only (their `granted_by_user_id` is cleared only by the foreign key when the
granting User is deleted; the audit log keeps the grantor), audits every change in `platform_audit_events`, and adds the one-time
`platform_bootstrap` record (see
[Bootstrap and recover platform administration](platform-admin)).

**Project audit history.** Migration `0008_project_audit` adds the append-only
`project_audit_events`, written by triggers on every Project creation, rename and
deletion and every membership addition, role change and removal, whoever makes
it. Projects can then only be soft-deleted: a direct `DELETE` or `TRUNCATE` on
`projects` is refused for every writer, so no Project row, membership history or
deletion record can be removed, and a deleted Project cannot be restored. See
[Audit history](projects#audit-history).

**Security audit log.** Migration `0009_security_audit` adds the append-only
`security_audit_events`: authorization decisions on the gRPC execution service and
the Projects API, the Controller's start, and, from triggers, every identity link,
sign-in, session revocation, User status change, CLI sign-in decision, invitation
and Invite Link event and Provider Profile change. It holds no token, code, email
address, message body or credential, and its rows are sealed into a SHA-256 hash
chain. See [Review the security audit log](audit-log).

**Invitation onboarding.** Migration `0010_invitation_onboarding` adds two
security audit triggers for the invitation flows (see
[Invite people to a Project](invitations)): `invite_link.exhausted` when an Invite
Link's last use is taken, and `invitation.email_failed` when the outbox gives up on
an invitation email. The invitation tables themselves are unchanged.

**HPC Platform metadata.** Migration `0011_platform_metadata` adds the nullable
`operator` and `display_name` columns to `provider_profiles`, filled from
`NEST_PLATFORM_<ID>_OPERATOR` and `_NAME` (see
[HPC Platforms](configuration#hpc-platforms)). Existing rows keep their IDs and job
records; their new columns stay `NULL` until a Platform with an operator label is
configured. A Platform without a label keeps any label already recorded. Run
`nest-db upgrade` before starting a Controller of this release.

**HPC Platform Catalog.** Migration `0012_hpc_platform_catalog` adds
`hpc_platforms` (immutable Platform IDs and slugs, optional operator metadata),
`hpc_login_nodes` (approved endpoints, transport modes, priority, health and
host-key pin references) and `hpc_platform_project_grants`, and records each
job's Platform in `jobs.platform_id`. Changes to all three tables must name an
operator and are recorded in the security audit log. Platforms are never deleted.
See [Register HPC Platforms and login nodes](platforms).

**Slurm Account Registry.** Migration `0013_slurm_account_registry` adds
`slurm_accounts` (`UNIQUE (platform_id, account_name)`), `project_platform_accounts`
(the accounts a Project may charge on a granted Platform, with permitted modes and
an optional default) and `project_platform_account_policies`, and records each
job's registered account and the origin of the choice in `jobs.slurm_account_id`
and `jobs.slurm_account_origin`. Composite foreign keys keep every link and job on
the account's own Platform. Changes must name an operator and are recorded in the
security audit log. Existing job records keep `NULL` in the new columns. See
[Map Slurm accounts to Projects](slurm-accounts).

**Project Platform policy.** Migration `0015_project_platform_policy` adds
`project_default_platforms` (at most one default Platform per Project, with a
foreign key to the Project's Platform grant, so revoking the grant clears it),
makes Project and Organization IDs immutable, and records Organization and
default-Platform changes in the security audit log. See
[Project eligibility and default Platform](platforms#project-eligibility-and-default-platform).

**Platform-role boundaries.** Migration `0016_platform_role_boundaries` refuses
a platform role assignment for a disabled User, whoever writes it. Each role
vocabulary stays in its own table: `platform_admin` in
`platform_role_assignments` (the Nest service), `org_admin` and `member` in
`organization_memberships` (one Organization), and `owner`, `admin`, `member` and
`viewer` in `project_memberships` (one Project). None of these tables references an
HPC Platform, a Slurm account or a login node, and none implies another. A
disabled User keeps their assignment but has no effective platform role until
they are re-enabled; a revoked assignment is deleted, so a later grant is a new,
separately audited assignment. Existing rows are not changed.

**Execution registry.** Migration `0014_execution_registry` adds the
Platform-aware execution registry described below. With
`NEST_EXECUTION_REGISTRY=required` (the default with session authentication) it is
the only record of new Slurm submissions, which write nothing to `jobs`; see
[Admit submissions through the Execution Registry](execution-registry). The legacy
path (`NEST_EXECUTION_REGISTRY=legacy`) still records in `jobs`, and existing
`jobs` rows are kept unchanged.

### Execution registry

The registry (`nest.db.ExecutionRegistry`) keeps a stable Nest `execution_id` for
each logical execution and one `execution_attempts` row per submission attempt.
Both are committed before the irreversible step they describe, so a Controller
that restarts finds every execution and its in-flight attempt again.

- **Executions** belong to one Nest User (`owner_user_id`) and one Project. Both,
  the requested options and the optional idempotency key never change. A repeated
  registration with the same key, Project and owner returns the same execution;
  the same key with a different request is refused.
- **Attempts** record the `platform_id` (an `hpc_platforms` ID), the selected
  `login_node_id` and a snapshot of its endpoint (`login_node_host`,
  `login_node_port`, `transport_mode` `A` or `B`, `host_key_pin_ref`), the
  HPC binding and its version, the effective UNIX user and UID, the charged Slurm
  account (`slurm_account_id` from `slurm_accounts`, its name, and
  `slurm_account_origin`, the selection step that chose it), and the source,
  environment and runtime digests. These columns never change.
  At most one attempt per execution is in flight (`submitting`, `submitted`,
  `running` or `unknown`); a `failed` attempt may be followed by a retry, which can
  use another login node.
- **Resolved options** (`execution_attempt_options`) keep each option's value and
  origin: `request` when set explicitly (with the default it overrode, if any) or
  `default` with the layer that supplied it. Rows are append-only.
- **Namespaces.** A Slurm job ID, Slurm account or node name means something only
  on its Platform: none is unique on its own, and every lookup also names the
  `platform_id`. The same account name on two Platforms stays two entitlements.
  Every read also takes the caller's Project, so a lookup by Slurm job ID, node
  or account never returns another Project's attempts. Only the restart recovery
  methods (`live_attempts`, `mark_interrupted`, `settle_abandoned`) span all Projects; they are for
  the Controller itself and are never exposed to Users.

An execution's own `status` always follows its attempts, and the database checks
this at commit for every writer: `pending` with no attempt, `active` while its
latest attempt is in flight, and otherwise that attempt's final status. A
`succeeded` or `cancelled` execution is final, and only a `failed` one can become
`active` again, through a new attempt.

The one exception is an execution whose admission never recorded an attempt
(0042). Once it has been `pending` and unchanged for `NEST_ADMISSION_ABANDON_AFTER`
(24 hours by default), the Controller's recovery sweep settles it `failed` with
`executions.error_kind` `admission_abandoned` and sets `finished_at`, and records
`execution.settled` in the security audit log. The schema allows `pending` to
become `failed` only with that error kind, a `failed` execution without an
attempt only with it, and the error kind on no other execution; a retry that
starts the first attempt clears it and `finished_at`, and is audited as
`execution.revived`. An execution with an attempt is never
settled this way, and no row is deleted. See
[Executions with no attempt](execution-registry#executions-with-no-attempt).

An attempt moves through these `status` values:

| Status | Meaning |
| --- | --- |
| `submitting` | Written before `sbatch`. |
| `submitted` | `sbatch` returned the Slurm job ID. |
| `running` | Slurm started the job; allocated nodes are in `execution_attempt_nodes`. |
| `succeeded`, `failed`, `cancelled` | Final. |
| `unknown` | `sbatch` may have run but no job ID arrived. It holds the execution, so nothing is resubmitted until it is reconciled to another status. |

After a restart, `ExecutionRegistry.mark_interrupted(older_than)` marks
`submitting` attempts older than `older_than` as `unknown` (a registry-backed
Controller does this at start and every five minutes), `live_attempts()` and
`nest-db execution list` list everything still to reconcile, and
`nest-db execution reconcile` resolves an `unknown` attempt from the evidence an
operator checked:

```sql
SELECT e.execution_id, a.attempt_number, a.platform_id, a.status, a.slurm_job_id
FROM execution_attempts a JOIN executions e USING (execution_id)
WHERE a.status IN ('submitting', 'submitted', 'running', 'unknown');
```

An attempt is recorded only while its Platform is active and granted to the
execution's Project, and its login node is still approved for the transport mode
with the same host, port and host-key pin reference (see
[Register HPC Platforms and login nodes](platforms)). `login_node_id` is not a
foreign key: an operator may later remove the node, and the attempt's snapshot
keeps its history correct. Its account must be active and linked to the Project
on that Platform for the attempt's mode (see
[Map Slurm accounts to Projects](slurm-accounts)); `native_default` names no
account and needs Mode B and the Project's permission. A composite foreign key
keeps the account on the attempt's own Platform.

## Configure the connection

```bash
export NEST_DATABASE_URL="postgresql://nest@db.example.internal:5432/nest"
export NEST_DATABASE_PASSWORD_FILE=/run/secrets/nest-db-password
export NEST_DATABASE_SSLMODE=verify-full
export NEST_DATABASE_SSLROOTCERT=/run/secrets/db-ca.crt
```

`NEST_DATABASE_URL` is a [libpq connection URL](https://www.postgresql.org/docs/current/libpq-connect.html#LIBPQ-CONNSTRING-URIS).
It must start with `postgresql://` and name the host and the database. Other libpq
parameters, such as `options=-csearch_path%3Dnest` or `target_session_attrs`, can
go in its query string. Its password and whole query string are always shown as
`***` in errors and logs. Prefer `NEST_DATABASE_PASSWORD_FILE`, or your platform's
secret injection, over a password inside the URL.

See [Environment variables and defaults](configuration#database) for every
setting. Each one is validated at startup together with the rest of the Controller
configuration, so a typo is reported with all other problems at once.

With a database, the Controller also requires a Nest session on every gRPC call
(`NEST_CONTROLLER_AUTH=session`). A non-loopback listener then needs TLS, or
`NEST_CONTROLLER_ALLOW_PLAINTEXT=true` on an already-encrypted network such as an
authorized Tailnet, and each Project whose Runs it accepts must be approved for
its Provider (`nest-db provider approve`, or `NEST_PROVIDER_ALLOWED_PROJECTS`; see
[Onboard a Project](project-onboarding#1-approve-the-project-for-the-provider)). Set `NEST_CONTROLLER_AUTH=none` to keep an unauthenticated
Controller. See [Authenticated execution](security#authenticated-execution).

### TLS

Use `NEST_DATABASE_SSLMODE=verify-full` with `NEST_DATABASE_SSLROOTCERT` for any
database reached over a network. `verify-full` encrypts the connection and checks
both the server certificate and the host name. Setting only
`NEST_DATABASE_SSLROOTCERT` selects `verify-full` automatically.

| `sslmode` | Encrypted | Server verified | Use |
| --- | --- | --- | --- |
| `verify-full` | Yes | Certificate and host name | Recommended. |
| `verify-ca` | Yes | Certificate only | When the host name cannot match the certificate. |
| `require` | Yes | No | Only on a trusted network path. |
| `prefer` (libpq default), `allow`, `disable` | Not guaranteed | No | Local development only. |

The Controller logs a warning at startup when a non-loopback database uses a mode
that does not guarantee encryption. For client-certificate authentication, set
`NEST_DATABASE_SSLCERT` and `NEST_DATABASE_SSLKEY`; the key must not be readable
by other users (`chmod 600`). If `sslmode` is already in the URL, do not also set
`NEST_DATABASE_SSLMODE`; Nest rejects the duplicate so only one value can apply.

`NEST_DATABASE_TLS_REQUIRED=true` turns this into a startup requirement for the
Controller, `migrate` and `nest-db`: anything but `verify-full` with a configured
CA is a configuration error, and a connection the server does not report as
encrypted (`pg_stat_ssl`) is refused. `nest-db tls-status` prints the client's TLS
settings and the server's view of the connection, without secrets, and exits 0
only for an encrypted `verify-full` connection. Hosted deployments use it with the
Dokploy `local-db` server's own TLS: see
[Verify the database connection with TLS](database-tls).

### Connection pool

The Controller keeps a pool of connections (psycopg's `ConnectionPool`): it opens
`NEST_DATABASE_POOL_MIN_SIZE` (1) connections at startup, grows to
`NEST_DATABASE_POOL_MAX_SIZE` (10) under load, checks each connection before
handing it out, and closes the pool on shutdown. An RPC that waits longer than
`NEST_DATABASE_POOL_TIMEOUT` (30 s) for a free connection fails with
`database_unavailable`. Each new connection may take up to
`NEST_DATABASE_CONNECT_TIMEOUT` (10 s).

Size the pool below the database's `max_connections`, minus what `nest-db`, backups
and other clients need. The Controller serves four RPCs at a time, so a maximum
above 4–5 per Controller is rarely useful. When several Controllers share a
database, or you use PgBouncer in transaction mode, count every Controller's
maximum.

### Database user

Create a dedicated role and database. The role that runs `nest-db upgrade` needs to
create tables in the target schema; the Controller then needs only `SELECT`,
`INSERT` and `UPDATE` on the Nest tables, plus `DELETE` on `project_memberships`,
`organization_memberships` and `platform_role_assignments` (removing a member or a
role deletes its row), on `oidc_login_flows` (a finished or expired sign-in
deletes its row) and, when `NEST_AUTH_SESSION_CLEANUP_INTERVAL` is set, on
`user_sessions` (the clean-up of ended logins deletes their sessions). For example:

```sql
CREATE ROLE nest LOGIN PASSWORD '...';
CREATE DATABASE nest OWNER nest ENCODING 'UTF8';
```

## Migrations

Nest keeps its whole schema in one ordered migration chain, packaged with Nest in
`nest/db/migrations/`. Each file is named `NNNN_description.sql`, numbered from
`0001` without gaps. `nest-db upgrade` applies pending files in order:

- Each migration runs in its own transaction together with its
  `schema_migrations` row, so a failing migration is rolled back completely and
  stops the run. Migrations applied before it stay applied.
- A PostgreSQL advisory lock is held for the whole run, so concurrent upgrades from
  several hosts or containers wait for each other instead of racing.
  `--lock-timeout` (60 s) bounds the wait.
- `schema_migrations` records each version's name and SHA-256 checksum. An applied
  migration is immutable: if its file is edited or renamed, `upgrade` and `verify`
  both refuse to continue.
- A database with a version this Nest does not know (it was migrated by a newer
  Nest) is rejected rather than used.

### Migration order and schema ownership

The chain is applied in this order on every install and upgrade. A fresh install
and a database upgraded release by release end with the same schema.

| Version | Migration | Adds |
| --- | --- | --- |
| 0001 | `providers_and_jobs` | `provider_profiles` (environment Platform profiles) and `jobs` |
| 0002 | `email_outbox` | `email_outbox` |
| 0003 | `identity_and_projects` | Users, sign-in identities, sessions, Organizations, Projects, memberships and invitations |
| 0004 | `oidc_login_flows` | `oidc_login_flows` |
| 0005 | `platform_admin_bootstrap` | `platform_bootstrap`, `platform_audit_events` |
| 0006 | `browser_session_rotation` | Session families and `session_access_tokens` |
| 0007 | `cli_login_requests` | `cli_login_requests` |
| 0008 | `project_audit` | `project_audit_events` |
| 0009 | `security_audit` | `security_audit_events` |
| 0010 | `invitation_onboarding` | Invitation audit triggers |
| 0011 | `platform_metadata` | Operator labels and display names on `provider_profiles` |
| 0012 | `hpc_platform_catalog` | **Platform Catalog:** `hpc_platforms`, `hpc_login_nodes`, `hpc_platform_project_grants`, `jobs.platform_id` |
| 0013 | `slurm_account_registry` | **Slurm Account Registry:** `slurm_accounts`, `project_platform_accounts`, `project_platform_account_policies`, `jobs.slurm_account_id` |
| 0014 | `execution_registry` | Execution registry: `executions`, `execution_attempts` and their options and nodes |
| 0015 | `project_platform_policy` | `project_default_platforms`; immutable Project and Organization IDs |
| 0016 | `platform_role_boundaries` | Platform roles can only be granted to an active User |
| 0019 | `hpc_access_policy` | **Execution authority:** `hpc_platform_authority_policies`, `project_platform_authority_policies`, `hpc_account_bindings`; each new attempt pins `execution_authority` and its policy versions |
| 0020 | `service_principals` | **CI workload identity:** `service_principals`, `workload_trust_policies`, `service_principal_grants`, `workload_token_uses`, `service_sessions` |
| 0021 | `attempt_worker_protocol` | Each `Execute` attempt pins `worker_protocol`, set once before `sbatch`, which decides its artifact directory and whether a completion without an outcome record can be a success |
| 0022 | `hosted_pilot_access` | Per-User hosted pilot visibility in the Console, operator managed with `nest-db pilot`, audited, never deleted; additive |
| 0023 | `attempt_submission_fence` | **Submission fence and cancellation:** each attempt's durable `sbatch` fence (`armed` until an `sbatch` may run, then `passed`), and its cancellation request (`cancel_requested_at`, `cancel_requested_by`, `cancel_signalled_at`), enforced by a trigger; additive, existing attempts stay unfenced and recover as before |
| 0024 | `user_deletion` | A final `deleted` User status with `deleted_at` (a tombstone; nothing is erased), refused from being undone; a deleted User gets no new membership, ownership or `org_admin`; `user.deleted` in the security audit log; additive |
| 0025 | `project_usage_limits` | **Usage limits:** `project_usage_limits` (a Project's own limits, Project-wide or per Platform) and `platform_limit_ceilings`, each versioned for optimistic concurrency; a platform administrator's override is `locked` and only another override may change or clear it; with their changes in the security audit log (`project.limits.*`, `platform.limit_ceiling.*`); admission reads them. Additive: no limit is set by the upgrade, so admission is unchanged until someone sets one |
| 0026 | `service_principal_executions` | **Service principal executions:** an Execution, its reservation and a cancellation request may name a service principal (`owner_service_principal_id`, `cancel_requested_by_service_principal_id`) instead of a User, with exactly one owner per Execution, owner-scoped idempotency, and a trigger that refuses a service attempt that is not `controller_owned` or whose `run.submit` grant is not in force. Additive: every existing row names a User and is unchanged, and nothing runs as a principal until `NEST_SERVICE_EXECUTION=enabled` |
| 0027 | `ci_access_requests` | **CI access requests:** `ci_access_requests`, a Project's request for CI access (repository and its numeric IDs, one ref, one workflow file, events, capabilities, Platform) and its decision; its request fields can't change and it is never deleted; a trigger allows only `pending` → `approved`, `rejected`, `withdrawn` or `expired`, and `approved` → `revoked`; each change in the security audit log (`ci_access.*`). Additive: no row exists after the upgrade, and the request table grants nothing (see below) |
| 0028 | `slurm_account_partitions` | **Partition entitlements:** `project_platform_account_partitions`, the partitions besides the Platform's default that calls charging a Project's linked Slurm account may select; rows hang off the account link and go with it; operator managed (`nest-db account allow-partition`), added or removed but never changed; each change in the security audit log (`slurm_account.partition.*`). Additive: no row exists after the upgrade, so no call can select another partition until an operator adds one (see below) |
| 0029 | `service_principal_limits` | **Service principal quotas:** an operator may change an active principal's `max_active_sessions` and `max_exchanges_per_hour` in place (`nest-db service-principal set-limits`); its name, description and ID stay immutable and a revoked principal's quotas can't change; each change in the security audit log (`service_principal.limits_changed`). Changes no row |
| 0030 | `attempt_call_identity` | **What each attempt ran:** `execution_attempts.python_version`, `function_module` and `function_name`, recorded at admission from `ExecuteRequest.python_version` and `ExecuteRequest.function` and never changed; `runtime_digest` (the worker image's `sha256:` digest) becomes set once while the attempt is `submitting` instead of immutable from insert. Labels for the Console and `GetExecution`, outside the request digest. Additive: earlier attempts keep NULL |
| 0031 | `attempt_accounting` | **Slurm accounting per attempt:** `execution_attempt_accounting`, queued in the transaction that makes an attempt with a Slurm job ID final, then `recorded` with what `sacct` reported (state, exit code, times, `AllocTRES` and its CPU, memory and GPU counts, nodes, `TotalCPU`, `MaxRSS` and the raw lines) or `unavailable` after the deadline; `accounting_collectors`, each Platform's last `sacct` call, which bounds the calls across replicas. Additive: earlier attempts are not queued |
| 0032 | `attempt_environment_builds` | **Environment build per attempt:** `attempt_environment_builds`, one row per attempt with an environment: its environment ID, `cache_hit` or `build`, the build's Slurm job ID, state (`pending`, `running`, `succeeded`, `failed`, enforced by a trigger), queued, started and finished times and the failure reason. Written best effort by the Controller for the Console and `GetExecution`; never decides whether the worker runs. Additive: earlier attempts have no row |
| 0033 | `slurm_account_gpu_types` | **GPU type entitlements:** `project_platform_account_gpu_types`, the `(partition, gpu_type)` pairs that calls charging a Project's linked Slurm account may require (`gpu_type=`); rows hang off the account link and go with it; operator managed (`nest-db account allow-gpu-type`), added or removed but never changed; each change in the security audit log (`slurm_account.gpu_type.*`). Additive: no row exists after the upgrade, so no call can require a GPU type until an operator adds one (see below) |
| 0034 | `gpu_type_usage` | **GPU usage by type:** `execution_reservations.gpu_type`, the logical GPU type each reservation's GPUs count against at admission (the explicit type, or the only one the inventory lists for the partition), which per-type limits count; `execution_attempt_accounting.observed_gpu_type` and `observed_inventory_version`, the logical type Slurm's typed GRES maps to through the inventory when the record arrives and that inventory's version (only on a `recorded` row). Additive: existing rows keep NULL (unattributed, unknown) |
| 0035 | `slurm_allocation_policy` | **Slurm allocation policy (#166):** `project_platform_account_slurm_grants`, a linked account's grants of a QoS, exclusive nodes or a restricted Slurm profile (`nest-db account allow-slurm-grant`), hung off the account link, added or removed but never changed (`slurm_account.slurm_grant.*`); `project_platform_slurm_defaults`, a Project's default Slurm options on a Platform (`nest-db account slurm-defaults`, `project.slurm_defaults.*`), hung off the Platform grant; `execution_attempt_slurm_observations`, what `squeue`/`sacct` last reported about an attempt's partition, QoS, account and nodes. All operator managed and audited. Additive: no grant or default exists after the upgrade |
| 0036 | `partition_auto_grant` | **Automatic partition placement grant (#193):** `project_platform_account_slurm_grants` may also hold `partition_auto` (value `true`), which lets calls charging the linked account ask for `partition="auto"` (`nest-db account allow-slurm-grant PLATFORM NAME partition_auto`). Operator managed, re-checked with every attempt and audited like the other Slurm grants. Additive: no grant exists after the upgrade |
| 0037 | `invitation_budget` | `project_invitation_resends`, one row per resent email invitation, so resends count against the hourly invitation limit; an index on `project_email_invitations (invited_by_user_id, created_at)` for that limit's count. Additive: earlier resends are not counted |
| 0038 | `environment_build_log_tail` | **Why a build failed (#234):** `attempt_environment_builds.log_tail`, the sanitized last lines (at most 40 lines and 2,000 characters as written; 4,000 allowed) of a build job's log that Slurm reported failed, read once by the Controller and written with the final state; only for `failed`, never changed afterwards (the 0032 trigger now also freezes it). Shown by `GetExecution` and the Console only to callers who may read the run's output. Additive: earlier builds keep NULL |
| 0039 | `failed_execution_finished_at` | **Every terminal execution has `finished_at` (#323):** `executions.finished_at` is also set for `failed` (a function that raised, a submission that failed, a job Slurm failed or timed out), and cleared when a retry starts; the check is now `executions_finished_at`. Existing `failed` executions are backfilled with their latest attempt's `finished_at`. Changes no other row |
| 0040 | `support_access` | **Support access (#335):** `project_memberships.support_expires_at` and `support_reason`, set exactly together on a platform administrator's time-limited support membership (never `owner`, expiry at most seven days after the write, both fixed once written); `project_audit_events.support_expires_at`; `platform_audit_events` events `support_access_granted`, `support_access_role_changed` and `support_access_ended`, and the security audit events `project.support_access.*`, all written by triggers. An expired grant grants nothing from its expiry; every Controller's recovery sweep deletes it. Revoking `platform_admin` deletes the holder's support grants. When an `admin` support grant ends or drops below `admin`, its pending invitations and Invite Links are revoked. Additive: every existing membership keeps NULL |
| 0041 | `attempt_worker_sbatch_at` | **Worker sbatch time (#352):** nullable `execution_attempts.worker_sbatch_at`, set once when the Controller passes the sbatch fence immediately before the worker's own sbatch (not an environment build's): when submission began, not proof Slurm accepted a job. Additive; existing attempts keep NULL and no time is estimated |
| 0042 | `abandoned_admission` | **Abandoned admissions are settled (#349):** `executions.error_kind`, `admission_abandoned` only while the execution is `failed` with no attempt (check `executions_error_kind`); `pending` may become `failed` only with it, and a retry back to `active` clears it and records `execution.revived` in the security audit log (triggers `executions_audit_settled` and `executions_audit_revived` record both moves in the same transaction). The 0014 transition and lifecycle functions are replaced to allow exactly this. A partial index on `executions (updated_at) WHERE status = 'pending'`. Changes no existing row: the Controller's recovery sweep settles `pending` executions with no attempt older than `NEST_ADMISSION_ABANDON_AFTER` |
| 0044 | `controller_requirements` | **Forward guard (#431):** `controller_requirements`, the features this database needs from every Controller that serves it (see [Controller requirements](#controller-requirements)). Created empty; storing a runtime settings version writes its requirements. Additive |
| 0045 | `run_archive` | **Run archive, Phase 1 (#392, #431):** `run_archive_jobs` (the archiver's queue: one row per final Mode A attempt with a Slurm job, `pending`, `archived` or `failed`), `run_log_excerpts` (at most 64 KiB of each log stream, masked when written), `run_artifacts` (each archived object's key, size, sha256 and `verified_at`: log segments, stream manifests, results, source archives; never `input.pkl`) and `run_log_streams` (each stream's `complete`, `complete_truncated` with its gap, or `incomplete` with a reason). Written only with `NEST_ARCHIVE_BACKEND` set; empty otherwise. Additive: no existing row changes |
| 0046 | `config_versions` | **Runtime settings storage (#428):** `config_versions`, immutable numbered versions of the non-secret settings documents (the deployment's `console` and `limits` sections; one per Platform later, #436 Phase 3), each with its schema version, actor, reason and time; `controller_replicas` and `config_drift_reports`, each Controller's lease and its per-section drift report (see [Runtime settings](#runtime-settings)). Storing a version registers its forward-guard requirements. A platform administrator imports the deployment `console` section from the Console as version 1 and edits it; the `limits` section stays read-only. Additive |
| 0047 | `attempt_log_paths` | **Attempt-specific log paths (#431 Phase 2):** `execution_attempts.worker_log_in_attempt` and `build_log_in_attempt`, set once when the Controller passes the attempt's sbatch fence for the worker or the environment build, saying that `sbatch --output` put that job's log in the attempt's own directory (`<attempt dir>/worker-<job>.out`, `env-<job>.out`) instead of the work directory under its Slurm job ID alone. Reads use the recorded place; the run archive copies a worker or build log only when its flag is set. Additive: existing attempts keep `false` |
| 0048 | `run_archive_sweep` | **Verified sweep (#431 Phase 2):** `run_archive_jobs.sweep_status` (`swept` or `refused`), `swept_at`, `swept_bytes` and `sweep_error`, recorded once per archived attempt by the sweep while it holds the attempt's claim (`sweep_token`, `sweep_lease_until`, renewed before every deletion, and `sweep_generation`, raised by every claim and fenced on the login node) (`NEST_ARCHIVE_SWEEP`, off by default), and a partial index of archived attempts not swept yet. Written only with the sweep on. Additive: existing rows keep NULL |
| 0049 | `scratch_maintenance` | **Scratch maintenance (#431 Phase 2):** `attempt_input_deletions`, what became of each final attempt's `input.pkl` (`deleted`, `missing` or `refused` with a detail), recorded once (`NEST_INPUT_DELETE_AT_TERMINAL`, off by default); `platform_disk_reports`, each Platform's latest disk level and percentage (`NEST_DISK_CHECK`, off by default). Written only with those settings on; empty otherwise. Additive |
| 0051 | `api_tokens` | **Personal API tokens and the Usage API (#457):** `api_tokens`, each User's tokens: name, scopes (`usage.read`, optionally `users.read_identity` and `admin.usage.read`), the Project allowlist or `all_projects`, a per-token salt and HMAC-SHA256 of the secret keyed by it (never the secret), creation, a mandatory expiry (at most a year, 90 days with `admin.usage.read`), last use, rotation and revocation with its reason. `execution_attempt_accounting.observed_gpu_types`, the inventory's logical type for each GRES of a mixed-type allocation, written by the collector from now on. Partial indexes for the GPU-hour reads' time ranges. Additive: existing rows keep NULL |
| 0052 | `user_locale` | **Console language (#466):** `users.locale`, the Console language a User chose (`en` or `zh-TW`, a CHECK on a short BCP 47 shape), set through `/api/account/locale` only while `NEST_CONSOLE_LANGUAGES` offers it. Additive: existing Users keep NULL, which follows the browser |
| 0053 | `package_downloads` | **Packages for compute nodes without a network (#435):** `attempt_package_downloads` (one row per run that waits for packages: phase, progress, reason code), `wheel_lists` (the wheels of each lock, per Platform), `wheel_checks` (wheels to check before their next use), `environment_selections` (whether a ready environment could be built again) and `attempt_environment_selections` (which run has which result). Additive: only new tables, empty on a Platform without a wheel store |
| 0054 | `slurm_observers` | **Batched observation of live attempts (#462):** `slurm_observers`, one row per Platform holding when a Controller last asked Slurm for the state of its live attempts and which pass is running (its token and last renewal), the lease that lets every replica of a Platform share one pass per `NEST_OBSERVE_INTERVAL` (off by default) and run one pass at a time, as `accounting_collectors` does for the accounting collector's `sacct`. Additive: empty while the setting is off |
| 0055 | `ended_session_cleanup` | **Sessions of ended logins (#508):** `user_last_active`, each User's last sign-in or session refresh kept current by a trigger on `user_sessions` and filled from existing sessions; indexes for session families, Users and references; with `NEST_AUTH_SESSION_CLEANUP_INTERVAL` set, the Controller deletes a login's sessions once every one is revoked or expired. Additive: no existing row changes or is deleted by the upgrade |
| 0056 | `attempt_interconnect` | **Interconnect preflight results per attempt:** `execution_attempts.interconnect_report` (the bounded, sanitized normalized preflight report: node numbers and `NCCL_*` variable names only, never hostnames, image paths, interface names, topology lines or `NCCL_*` values; at most 512 KiB from the Controller, JSONB text capped at 2 MiB), `interconnect_status` (`PASS`, `WARN`, `UNSUPPORTED`, `INCONCLUSIVE` or `SKIPPED`), `interconnect_reason` (one constant API-safe phrase, or NULL), `interconnect_node_count` (nodes checked; 0 when SKIPPED) and `interconnect_recorded_at` (the Controller's collection time, not the worker's clock). All five are set together once per final attempt, including fail-mode refusals and failed runs, and never changed afterwards (trigger `execution_attempt_interconnect`); a partial index on `(platform_id, interconnect_recorded_at DESC, id DESC)` serves the Platform's recent-results API. Additive: earlier attempts keep NULL and are never backfilled |
| 0057 | `file_sets` | **File sets of #527, part 3a:** `project_file_settings` (the days of retention a Project sets for itself, from 1 to 90), `file_sets` (each batch of files: its Project, inputs or artifacts, its state, the User who made it, a label, the totals, the hash of the manifest, when it expires and when it was last active), `file_set_pages` (each accepted page of a manifest: number, hash, files, bytes and size; append-only). Triggers hold the moves of a state and refuse a change of a sealed set. Additive: no existing table and no existing row changes. |
| 0058 | `file_set_activity` | **The time of activity of a page accepted (#527, part 4a):** `nest_file_set_page_counted()` is replaced. It writes the time of the last activity as the clock of the database at the statement, or the time that stands when that is later, and `updated_at` from the same value, where it wrote `now()`. No table and no column change, and no row is rewritten. |

The Platform Catalog (0012) owns Platform identity: the Platform UUID and slug, its
login nodes and its Project grants. The Slurm Account Registry (0013) owns Slurm
accounts, which reference the catalog's Platform, and the Project×Platform account
links, which reference the catalog's grant. Later
migrations only reference these tables. Composite foreign keys keep every
account link, job and execution attempt on its account's own Platform, and
revoking a Project's grant removes its account links and default Platform.

#### 0058: The time of activity of a page accepted

**Upgrade.** `nest-db upgrade` replaces one trigger function, `nest_file_set_page_counted()` (migration 0057). No table, no column and no row changes.

**What changed.** The function wrote the time of the last activity of a file set with `now()`, which the database fixes at the start of the transaction. A page is accepted in a transaction that can begin before another act marks the activity of the same file set and get its lock later; it then wrote a time before the last one, and the trigger that refuses a time that goes back stopped the page. The time is now read while the row of the file set is locked, right before it is written: the clock of the database at that reading, or the time that stands when that is later. `updated_at` is written from the same value. `FileSetStore.touched` writes the time of an upload the same way, in the transaction that signs the links.

**Rollback.** Restore the backup taken before the upgrade, as for every migration.

#### 0057: File sets

**Upgrade.** `nest-db upgrade` adds three tables: `project_file_settings`,
`file_sets` and `file_set_pages`, with their checks, indexes, triggers and
trigger functions. No existing table and no existing row changes, and no table
is rewritten. The tables of later parts are not made here: multipart uploads
come with part 5, copies on the cluster of a Platform with part 6, and the file
sets an attempt uses as its inputs with part 7, each in a migration of its own.

**What is stored.** A file set is a batch of files in the file store: the inputs
of runs, or the artifacts of one run. PostgreSQL holds what a run and what the
sweep need, and never a path of a user's files: the pages of the manifest,
which hold the paths, are in the file store. For each file set it holds the
Project it belongs to and its kind (`inputs` or `artifacts`), its state, the
User who made it, a label of at most 200 characters that the User chose, the
totals (how many files, how many bytes, how many pages and how many bytes the
pages take), the hash of the manifest once the set is sealed, whether the set is
kept, when it expires, the reason of a failure, when its names were removed and
when it was last active.

| State | Meaning |
| --- | --- |
| `uploading` | Inputs: the sender has not sealed the set yet. |
| `collecting` | Artifacts: the login node sends the files. |
| `ready` | Sealed. No page is added and no file changes. |
| `pending` | Artifacts: the run has ended and nothing was sent yet. |
| `failed` | Artifacts: a collection that did not fit the limit of the Project. It can start again. |
| `deleting` | A deletion was asked. A new run cannot use the set. |
| `deleted` | Nothing of the set is left in the file store. |

The database holds the moves of a state itself, in the trigger
`nest_file_sets_transition`. Every state but `deleted` can go to `deleting`;
`pending` goes to `collecting`, `uploading` and `collecting` go to `ready`,
`collecting` goes to `failed` and back to `collecting`, and `deleting` goes to
`deleted`. A page is added only as the next page of a set that is `uploading`
or `collecting`. An accepted page never changes or goes. A sealed set keeps its
hash and its totals, its Project, its creator and its state. The names of a set
(its label here, and the pages of the manifest in the file store) are removed
only with a deletion or after it; the totals, the hash and the audit events
stay. A set with no page is not sealed: a manifest has at least one page.

**The hash of a seal.** When a set is sealed, the Controller makes the hash of
its manifest itself, from the hashes of the pages it accepted, under the same
lock on the row of the set that keeps a page from being accepted. The seal is
refused when that hash is not the hash the sender expects, and the set then
stays open: a sealed set cannot be corrected afterwards.

**Direct SQL.** These rules hold for every writer, not for the store alone. A
row of `file_sets` is inserted only as a new set: `uploading` for inputs and
`pending` for artifacts, with no total, no seal and no reason of a failure. A
row is never deleted; a set is marked `deleted`. The totals of a set are what
its rows in `file_set_pages` say: only the trigger that accepts a page grows
them, and an `UPDATE` that writes other totals is refused. The names of a set
are removed once, and its label stays empty from then on.

**Who may change a file set.** [`authz.FileSetService`] checks the right of the
caller on each act and records it in the security audit log (see
[Review the security audit log](audit-log)); the rules are in
[File sets](projects#file-sets). The store checks no right: it takes the IDs of
the User and of the Project as the service has checked them, and a caller that
writes with the store alone is trusted as an operator is. Each act of the
service runs in one transaction that takes its locks in this order: the row of
the Project, then the row of the Project's file settings and the row of the
file set, each where the change needs it. The service reads the row of the file
set after it holds the Project, and the role of the caller after that, so a
Member removed while their change waits for that lock is refused and nothing
changes, and an act that waits there records the file set as it is by then. The
role is read against `db.projects.LIVE_MEMBERSHIP_AT_READ`: the clock of the
database as of that read, and not the start of the transaction. The condition
is written beside `LIVE_MEMBERSHIP`, which every other reader of a role keeps,
so that the two cannot drift apart. A support grant that ends while the caller
waits for a lock is refused too. A page is the one change whose row the store
locks and reads itself, after the row of the file settings; for a page the lock
of the Project is enough, and the role is read after that lock. A caller who
is not a member of the Project gets the answer of a file set that does not exist.
The service records the event of each allowed act in the same transaction, so
the event is written if and only if the act is. The file store is never read
or listed while a transaction is open: the rows of the pages are read in a
short transaction, and the page in the store is read, or the objects of the
set listed, after it has ended, so a slow store holds no connection of the
pool. This holds for the links of an upload, for the files missing, for the
file list and for the links of a download. Each of the three that writes an
event writes it in a second short transaction, which decides the right and
the state again under the locks, after the store answered and before the
caller gets its answer. The store itself writes no
event: a change made with the store alone, or with plain SQL, is not in the
security audit log. No table changes in part 3b and there is no migration.

**Limit of a Project.** The files and the pages of the manifest of every set
that is not `deleted` count towards `NEST_FILES_PROJECT_BYTES`, and a Project
has at most 100 sets in `uploading` at a time. Both are checked under a lock on
the row of the Project in `project_file_settings`, which is made in the same
transaction when the Project has none, so two transactions that accept a page
for one Project at the same time cannot both pass at the limit. A page that
does not fit is refused for inputs. For artifacts the set becomes `failed` with
the reason `limit`: the files stay on the cluster, and a new collection works
once there is room. `accept_page` raises nothing then and returns the set as it
is, so a caller with its own transaction commits as after any page and cannot
lose the failure by rolling back on an error. Such a set can be deleted as any
other, and the reason goes with the request for its deletion.
`project_file_settings.retention_days` holds the days a Project sets for itself,
from 1 to 90; without a row, or with NULL, the Project uses
`NEST_FILES_RETENTION_DAYS`.

**Older Controllers.** Nothing wrote these tables before part 3b. From
part 3b on, [`authz.FileSetService`] is the one path that makes and changes a
file set, and no RPC and no command of the CLI calls it yet.
Every foreign key of the migration refuses the removal of the row it points
to. A Project and a User are never removed: they are only marked deleted, as
before. **Deleting a Project works as before.** Its file sets stay as they are
and count as expired; the sweep of PR 9 deletes them. An older Controller does
not start on the new schema: `nest-db verify` refuses the migration it does not
have, as for every migration. A Controller that runs during the upgrade keeps
working.

**Rollback.** Restore the backup taken before the upgrade, as for every
migration. The file sets made since are lost with the backup.

#### 0056: Interconnect preflight results

**Upgrade.** `nest-db upgrade` adds five nullable columns to `execution_attempts`
(`interconnect_report`, `interconnect_status`, `interconnect_reason`,
`interconnect_node_count`, `interconnect_recorded_at`), their checks, a partial
index for a Platform's recent results and a trigger that keeps a recorded result
immutable. No existing row changes; the table is not rewritten. Attempts recorded
before the upgrade, and attempts whose worker wrote no `interconnect.json`, keep
NULL and are never backfilled.

**What is stored.** Every GPU call (single-process, single-node and multi-node)
records a preflight result once its attempt is final, including a `fail`-mode
refusal and a run whose function or ranks failed; a CPU-only call or a Platform
with `off` records `SKIPPED`. The Controller validates the untrusted worker JSON
(`nest.interconnect.parse_report`) into a bounded normalized report — size
limits, at most 256 nodes and a JSON nesting depth of at most 32 — and stores it
with its status, constant reason phrase, node count and collection time, all
together. `interconnect_recorded_at` (and the report's `recorded_at`) is the
Controller's own collection time, never the worker report's `finished_at`, so a
forged future timestamp cannot reorder the Platform's recent-results list. The
columns are written once and never updated; the report holds only bounded
diagnostic fields, constant reason phrases and their closed reason codes, node
numbers, `NCCL_*` variable names (never values), and the image SHA-256 (never
its path or URL) — never node hostnames, interface names, NVLink topology lines,
user output or log text. Retained text fields must fit one format table used by
`parse_report` and when a stored report is read: statuses, modes, reason codes,
port states, link layers, check names and statuses and library names are fixed
lists; device, HCA and provider names use letters, digits, `_`, `-` and `.`,
starting with a letter or digit (`:` only in a PCI address, `/` only in a
pre-R470 `MIG-GPU-<uuid>/<n>/<n>` device id); rates are a number with `Gb/sec`
and an optional speed name; versions are digits with their fixed separators; GPU
models use letters, digits, spaces and `()._+-`, starting with a letter or
digit; timestamps, platform IDs,
Slurm job IDs, SHA-256 digests and `NCCL_*` names use their fixed shapes. No
field allows `/`, `\`, `=`, `@`, quotes or line breaks, except that a rate
contains `Gb/sec` and a pre-R470 MIG device id contains `/`. A value that does
not fit is dropped from its field and
counted in the report's `dropped_values` counter; the rest of the report stays,
and a dropped value never changes a status or the run's result. XID errors are
always information only and never affect the result; ECC and NVLink affect it
only when `nvidia-smi` lists the job's own GPUs (as many as the job holds there,
none in MIG mode), and otherwise are information only.
Reports stored by an earlier shape are sanitized on read the same way, dropping
and counting values that do not fit the format table, and a missing `reason_code`
is filled from the constant phrase. A malformed or deeply nested report is
logged by exception type only and leaves the attempt unset; collection never
changes the attempt's outcome.
`GetExecution`, the Console run page and the channel execution detail API read
it under `run.read` as metadata, without the sensitive-output permission; the
Platform administrator recent-results route reads the summary columns and
returns the closed reason code in its `reason_code` field, or `null`, with the
same fallback through the stored report's constant phrase as the execution API's
`reason_code`.
The report is written inside the job's own container, and the job's own code can
change that file in the attempt directory after the preflight. Its trust
boundary is simple: the report is what the job says about its node; its author can write into it, so it is no proof. The Controller bounds and sanitizes it and
uses its own collection time, and no collection error changes the attempt's
outcome.

**Rollback.** Restore the backup taken before the upgrade, as for every
migration. Results recorded since are lost with the backup; a Controller from
before this migration ignores the new columns if the schema is kept instead.

#### 0055: Sessions of ended logins

**Upgrade.** `nest-db upgrade` first takes the lock of the sign-in cap (an
advisory lock of the application, which a new sign-in request of the command
line holds while it stores its request), then a table lock on `users`, on
`user_sessions` and on `cli_login_requests`, in that order. Then it creates
`user_last_active` and the trigger that keeps it up to date, fills it from the
existing sessions (for each User, the latest sign-in or refresh of any session
they ever had), and creates three indexes on `user_sessions` and two on
`cli_login_requests`. Migrations run in one transaction, and these locks are
held until it commits, the index builds included. Whatever waits for one of them
waits for the whole migration.

| A statement that was started before the migration and holds | Waits at | While it waits, the migration holds |
| --- | --- | --- |
| the lock of the sign-in cap: a new sign-in request of the command line | that lock, before any table | nothing |
| a lock on a row of `users`: a sign-in, a refresh, a sign-in decision or a CLI sign-in redeem past its request, a sign-out everywhere, a disabling, a deletion | `users` | nothing |
| a session of one login it is signing out | `user_sessions` | `users` |
| a sign-in request it is updating: the poll of a pending request | `cli_login_requests` | `users` and `user_sessions` |

Each of them then needs nothing the migration holds, so none is aborted as a
deadlocked transaction. A statement that starts after the migration took its
locks waits at its first lock, the lock of the sign-in cap or one of these
tables, until the migration commits. So CLI sign-ins (a new sign-in request and a
redeem), disabling and deleting Users, sign-out everywhere and refreshes wait
until the migration has finished. So does every other statement that locks a row
of `users` or writes to it, and every insert of a row that references a User: the
sign-in of a new User, a submission's check of its submitter, a change of status
or of the Console language. Plain reads go on.

The lock on `users` is first and in a mode that `SELECT ... FOR UPDATE` does not
pass, on purpose. The fill inserts rows that reference Users, and a disabling, a
deletion or a sign-out everywhere locks the User's row before it updates that
User's sessions. With any other order the migration and such a transaction can
wait for each other, and PostgreSQL then aborts one of them.

**Grants.** The Controller's role writes to `user_last_active` at every sign-in
and every refresh, also when `NEST_AUTH_SESSION_CLEANUP_INTERVAL` is unset, because
the trigger runs as that role. A deployment that grants the role's rights per
table (see [Database user](#database-user)) grants `INSERT` and `UPDATE` on it
once the migration has run, before the Controller starts; without them every
sign-in and every refresh fails.

How long they wait depends on the size of the tables. In a measurement on this
change, the whole migration took 0.7 to 0.9 seconds (three runs) on 25,000 Users
with 725,000 sessions (218 MB) and 50,000 sign-in requests. It ran on a shared
test server with `fsync` off, which is faster than a server with its default
settings, so take it as a lower bound. No existing row changes, and nothing is
deleted by the upgrade.

**What is deleted.** Nothing unless `NEST_AUTH_SESSION_CLEANUP_INTERVAL` is set.
Then the Controller deletes the sessions of a login once every session of that
login is revoked or has expired; see [Sessions of ended
logins](authentication#sessions-of-ended-logins). `session_access_tokens` rows
of those sessions go with them. The security audit log and the sign-in requests
of the command line keep their rows: the columns that named a deleted session
become NULL.

**Rollback.** Restore the backup taken before the upgrade, as for every
migration, and do so before starting a Controller of a version before `0055`.
Such a Controller does not start on the upgraded database: `nest-db verify`
refuses it with `The database has migration 0055_ended_session_cleanup, which
this Nest version does not have; upgrade Nest or restore a matching backup`.
Only the restored backup brings back sessions that the clean-up deleted.

#### Lock order

Transactions of the Controller take their locks in one order, and so never wait
for each other in a circle:

1. The family of a login (an advisory lock), by a refresh, a sign-out and the
   clean-up of ended logins.
2. The User: `FOR SHARE` by a sign-in, a refresh, a sign-in decision and the
   clean-up; `FOR UPDATE` by a sign-out everywhere, a disabling and a deletion.
3. The sessions of the User or of the family.
4. The sign-in requests that name one of these sessions: a redeem holds its
   request from the start and updates it at the end, a decision updates it last.

Two paths touch `cli_login_requests` without a User: a new sign-in request takes
the lock of the sign-in cap and then writes its request (its insert locks the
User's table through its foreign key, although it names no User yet), and a
poll of a pending request updates its request and commits. A CLI sign-in redeem
locks its request (`FOR UPDATE`) before the User and updates it again at the
end. So the table can be locked neither before nor after the User without a
deadlock: before, a redeem or a decision that holds a User waits for the
migration while the migration waits for that User; after, the migration waits
for a new request whose insert waits for the migration. Migration `0055` takes
the lock of the sign-in cap first, which a new request holds before it writes
its row, and then its table locks in the order of steps 2 to 4.

#### 0053: Package downloads

**Upgrade.** `nest-db upgrade` creates five empty tables. No existing table, row or
column changes. They stay empty until a Platform has a wheel store.

**What stays.** Runs are never deleted, so neither are their rows. Package names of
a refused environment are stored once per Platform, without a User, Project or run,
and are read only through a run that has this result, by those who may read the run's
output. Others who may see the run get only how many packages there are.

**Rollback.** Restore the backup taken before the upgrade, as for every migration.
Files in the wheel store are not part of the backup and need no restore.

#### 0052: Console language

**Upgrade.** `nest-db upgrade` adds the nullable column `users.locale` with a
check. No existing row changes; the table is not rewritten.

**Rollback.** Restore the backup taken before the upgrade, as for every
migration, or keep the column: a Controller from before it never reads it.
Users' saved languages are lost with the backup; they choose again.

#### 0051: Personal API tokens

**Upgrade.** `nest-db upgrade` creates the empty table `api_tokens`, adds the
nullable column `execution_attempt_accounting.observed_gpu_types` with two checks,
and builds three partial indexes on `execution_attempt_accounting` (recorded rows
by end time, unsettled rows, incomplete rows). No existing row changes. Building
the indexes reads the accounting table once; on a large table, upgrade in a quiet
period. Accounting recorded before the upgrade keeps counting a mixed-type
allocation's GPUs under Slurm's GRES names, as before.

**Rollback.** Restore the backup taken before the upgrade, as for every
migration. Tokens made since are lost with it, so services using them get `401`
until their owners make new ones.

#### 0049: Scratch maintenance

**Upgrade.** `nest-db upgrade` creates two empty tables,
`attempt_input_deletions` and `platform_disk_reports`. No existing row changes.
Nothing is deleted from the cluster unless `NEST_INPUT_DELETE_AT_TERMINAL=true`
or `NEST_ENV_GC_DAYS` is set.

**Rollback.** Restore the backup taken before the upgrade, as for every
migration. `input.pkl` files and environments already deleted are not restored
by that: an environment is rebuilt when a run next asks for it.

#### 0048: Run archive sweep

**Upgrade.** `nest-db upgrade` adds six nullable columns, one `bigint NOT NULL
DEFAULT 0` column (`sweep_generation`), four table checks and a partial index to
`run_archive_jobs`; PostgreSQL stores the default without rewriting the table,
and every existing row reads as not swept. Nothing is deleted from the cluster unless
`NEST_ARCHIVE_SWEEP=true` and `NEST_RETENTION_DAYS` are set.

**Rollback.** Restore the backup taken before the upgrade, as for every
migration. Cluster files a sweep deleted are not restored by that: their
archived copies stay in the store.

#### 0047: Attempt log paths

**Upgrade.** `nest-db upgrade` adds two `boolean NOT NULL DEFAULT false` columns
to `execution_attempts`; PostgreSQL stores the default without rewriting the
table. Existing attempts keep `false`, so their logs are read where they were
written. Stop every Controller, back up, run `nest-db upgrade` and `nest-db
verify`, then start the new version. From then on, worker and environment build
jobs submitted through the Execution Registry write their Slurm output into the
attempt's own directory. The deployed worker and build scripts do not change:
`sbatch --output` overrides their `#SBATCH --output`.

**Rollback.** Restore the backup taken before the upgrade, as for every
migration. An older Controller would look for the logs of runs submitted by
this release in the work directory and not find them there; they stay in each
attempt's directory.

#### 0046: Runtime settings

**Upgrade.** `nest-db upgrade` creates the empty tables `config_versions`,
`controller_replicas` and `config_drift_reports`, and the triggers described in
[Runtime settings](#runtime-settings). No existing row changes and the migration
writes no settings version, so every setting keeps coming from the environment and
`nest.toml` until a platform administrator imports the `console` section from the
Console. After the upgrade, each Controller records its lease and drift report
every 30 seconds.

**Rollback.** Restore the backup taken before the upgrade. While `config_versions`
is empty, only heartbeats are lost. After an import, restoring a backup is also the
only way back to an earlier Controller release: see the import fence under
[Controller requirements](#controller-requirements).

#### 0045: Run archive

**Upgrade.** `nest-db upgrade` creates four new tables, `run_archive_jobs`,
`run_log_excerpts`, `run_artifacts` and `run_log_streams`, and their indexes. No
existing table is locked, and no row is changed. Stop every Controller, back up,
run `nest-db upgrade` and `nest-db verify`, and start the new version; the
previous version refuses to start on the new schema. With `NEST_ARCHIVE_BACKEND`
unset (`none`) the tables stay empty and nothing else changes. See
[Run archive](console-executions#for-operators-run-archive).

**Rollback.** To stop archiving, set `NEST_ARCHIVE_BACKEND=none` and restart:
every read goes to the cluster again, and the tables stay as they are. To run
the older version, restore the backup taken before the upgrade, as for every
migration. Dropping the tables by hand is not supported.

#### 0044: Controller requirements

**Upgrade.** `nest-db upgrade` creates the empty table `controller_requirements`
(`requirement`, `added_at`, `added_by_version`). No existing row changes and no
row is written, so the Controller behaves exactly as before. Back up, run
`nest-db upgrade` and `nest-db verify`, and start the new version; the previous
version refuses to start on the new schema, as for every migration.

**Rollback.** Nest has no down-migrations. Restore the backup taken before the
upgrade and deploy the older version. While the table is empty, nothing else is
lost beyond what was written after the upgrade. Dropping the table by hand instead
does not unblock anything: once 0044 is applied, a missing, unreadable or malformed
`controller_requirements` refuses the database like an unsupported requirement
(see [Controller requirements](#controller-requirements)).

#### 0042: Abandoned admission

**Upgrade.** `nest-db upgrade` adds the nullable column `executions.error_kind`
with the check `executions_error_kind`, a partial index on the `updated_at` of
`pending` executions, and replaces the 0014 functions `nest_execution_transition`
(it also allows `pending` to `failed` with `error_kind` `admission_abandoned`, and
clears the error kind when a retry moves a `failed` execution to `active`) and
`nest_check_execution_lifecycle` (a `failed` execution without an attempt must
carry that error kind, and no execution with an attempt may), and adds the trigger
`executions_audit_settled` and `executions_audit_revived`, which record
`execution.settled` and `execution.revived` in the security audit log, in the
same transaction, when an execution is settled and when a settled one becomes
`active` again. No row is changed,
inserted or deleted. Adding the column and the check takes an `ACCESS EXCLUSIVE`
lock on `executions` and scans it to validate the check (every row is NULL);
building the index reads the `pending` rows. Admissions and status updates wait
until the migration commits.

Stop every Controller that uses the database, back up (see
[Back up and restore](#back-up-and-restore)), run `nest-db upgrade` and
`nest-db verify`, and start the new version. Once 0042 is applied, the previous
version refuses to start, so every Controller on the database moves together.

The new version's first recovery sweep, right after it starts, settles every
`pending` execution with no attempt that has been unchanged for
`NEST_ADMISSION_ABANDON_AFTER` (at most 100 per sweep, then 100 every five
minutes). To see which executions that is beforehand, run the read-only query in
[Executions with no attempt](execution-registry#executions-with-no-attempt).

**Rollback.** Restore the backup taken before the upgrade and deploy the older
version. Everything written after the upgrade is lost with the restore, including
the settled executions' new status; they are `pending` again in the backup.
Keeping the 0042 schema with the older version is not supported.

#### 0041: Worker sbatch time

**Upgrade.** `nest-db upgrade` adds one nullable column, `execution_attempts.worker_sbatch_at`.
No row is changed or backfilled; attempts recorded earlier keep NULL and the Console shows
no time for their worker step. Stop every Controller, back up, run `nest-db upgrade` and
`nest-db verify`, and start the new version; the previous version refuses to start on the
new schema.

**Rollback.** Stop every Controller on the database first. Restore the backup taken
before the upgrade (take a fresh one first, and test the restore on a disposable
database) and deploy the older version. Anything written after the upgrade is lost.

#### 0040: Support access

**Upgrade.** `nest-db upgrade` adds two nullable columns and two checks to
`project_memberships`, a partial index on the expiry, a trigger that refuses an
expiry outside the next seven days and any later change to it or to the reason,
and one nullable column to `project_audit_events`. It replaces the 0008 membership
audit trigger function (it now also records `support_expires_at` and, for a
support grant, its reason) and the event check of `platform_audit_events`, and adds
three triggers: one that writes the support events to the platform and security
audit logs; one on `platform_role_assignments` that deletes a User's support grants
when their `platform_admin` role is revoked; and one that, when an `admin` support
grant ends or drops below `admin`, revokes the pending email invitations and live
Invite Links it issued in that Project (recorded as `invitation.revoked` and
`invite_link.revoked`). No row is changed. Adding the checks scans
`project_memberships` under an `ACCESS EXCLUSIVE` lock, so membership changes wait
until the migration commits; the table is small (one row per Project member).

Stop every Controller that uses the database, back up (see
[Back up and restore](#back-up-and-restore)), run `nest-db upgrade` and
`nest-db verify`, and start the new version. Once 0040 is applied, the previous
version refuses to start, so every Controller on the database moves together.

**Rollback.** Restore the backup taken before the upgrade and deploy the older
version. Stop every Controller on the database first, so nothing writes between
the restore and the older version starting. Everything written after the upgrade
is lost with the restore: support grants and their audit entries, and also
ordinary changes such as memberships, invitations, executions and accounting
records. Keeping the 0040 schema with the older version is not supported.

#### 0039: Failed execution finished_at

**Upgrade.** `nest-db upgrade` replaces the 0014 check on `executions`
(`executions_check`: `finished_at` only for `succeeded` and `cancelled`) with
`executions_finished_at`, which requires `finished_at` exactly when the execution
is `succeeded`, `failed` or `cancelled`. Before adding it, it sets `finished_at` on
every `failed` execution that has none to its latest attempt's `finished_at`.
That attempt is the failed one (the 0014 lifecycle trigger keeps an execution's
status equal to its latest final attempt's) and its `finished_at` is always set
(the 0014 attempt check), so the value is the time it actually finished, not an
estimate. `updated_at` and every other column are left as they are, and no row is
inserted or deleted.

The whole migration runs in one transaction. Adding the check takes an `ACCESS
EXCLUSIVE` lock on `executions` and scans it, so admissions, status updates and
reads of executions wait until the migration commits; how long depends on the
number of executions and of `failed` rows to backfill. Do not assume either is
small: count them beforehand.

```sql
SELECT count(*) AS executions,
       count(*) FILTER (WHERE status = 'failed' AND finished_at IS NULL) AS to_backfill
FROM executions;
```

Treat the upgrade as a maintenance step:

1. Stop every Controller of the deployment (the previous version records a
   failed attempt without the execution's `finished_at`, which the new check
   refuses, so no older Controller may keep running against the upgraded schema).
2. Take a backup and confirm it restores (see [Back up and restore](#back-up-and-restore)).
3. Run `nest-db upgrade` and `nest-db verify`; re-run the count above and expect
   `to_backfill` to be 0.
4. Start the new version. Once 0039 is applied, the previous version refuses to
   start.

**Rollback.** Restore the backup taken before the upgrade and deploy the older
version. Executions and attempts recorded after the upgrade are lost with the
restore. The backfill only copies a time already recorded on the attempt, so
the attempt rows keep that information either way.

#### 0038: Environment build log tail

**Upgrade.** `nest-db upgrade` adds the nullable `log_tail` column (with a check
that only a `failed` build has one) to `attempt_environment_builds` and replaces
the 0032 transition trigger function so a final build's `log_tail` never changes.
It changes no existing row. Once 0038 is applied, the previous version refuses to
start, so deploy the new version right after the upgrade.

From this version on, an attempt whose environment build Slurm reported failed
has no Slurm job ID or state of its own (#298): the build job stays on its
`attempt_environment_builds` row. Attempts recorded earlier keep the build job's
ID and state in `execution_attempts.slurm_job_id` and `slurm_state`; they are not
rewritten. Such an attempt is `failed` with `error_kind` `slurm_job_failed` and an
`error_message` that starts with `Environment build <job> failed`, and its job ID
equals its build row's `slurm_job_id`.

**Rollback.** Restore the backup taken before the upgrade and deploy the older
version. Log tails written after the upgrade are lost with the restore.

#### 0037: invitation budget

**Upgrade.** `nest-db upgrade` adds the empty `project_invitation_resends` table
and builds the index on `project_email_invitations`. It changes no existing row.
Migrations run in a transaction, so the index is not built `CONCURRENTLY`:
creating, resending, accepting and revoking invitations wait while it builds,
which is short for this table. Once 0037 is applied, the previous version refuses
to start, so deploy the new version right after the upgrade.

**Rollback.** As with 0033, restore the backup taken before the upgrade and deploy
the older version. Recorded resends are lost with the restore.

#### 0036: Automatic partition placement grant

**Upgrade.** `nest-db upgrade` widens the `option` check of
`project_platform_account_slurm_grants` to accept `partition_auto` (whose value must
be `true`). It changes no existing row and adds no grant, so no call is placed
automatically until an operator grants it (see
[Automatic placement](partitions#automatic-placement-auto)). Once 0036 is applied,
the previous version refuses to start, so deploy the new version right after the
upgrade.

**Rollback.** As with 0035, restore the backup taken before the upgrade and deploy
the older version. `partition_auto` grants written after the upgrade are lost with
the restore; attempts keep their recorded placement in their resolved options.

#### 0035: Slurm allocation policy

**Upgrade.** `nest-db upgrade` adds the empty `project_platform_account_slurm_grants`,
`project_platform_slurm_defaults` and `execution_attempt_slurm_observations` tables
with their triggers and audit triggers, and lets an active platform administrator
remove grants and defaults, as 0033's GPU types. It changes no existing row. Calls
are admitted exactly as before until the operator configures a Platform's
`SLURM_PROFILES`; allocation options additionally need grants (see
[Structured Slurm options](slurm-options)). Once 0035 is applied, the previous
version refuses to start, so deploy the new version right after the upgrade.

**Rollback.** As with 0033, restore the backup taken before the upgrade and deploy
the older version. Grants, Project defaults and observations written after the
upgrade are lost with the restore; attempts keep their resolved options, which are
in `execution_attempt_options` (0014).

#### 0034: GPU type usage

**Upgrade.** `nest-db upgrade` adds the nullable `gpu_type` column (and a partial
index) to `execution_reservations` and `observed_gpu_type` to
`execution_attempt_accounting`, with `observed_inventory_version`. No existing row
changes. Live attempts admitted before the upgrade stay unattributed, and
per-type limits count their GPUs conservatively, against every capped type their
partition offers, until they finish. Once 0034 is applied, the previous version refuses to start, so deploy
the new version right after the upgrade.

**Rollback.** As with 0033, restore the backup taken before the upgrade and deploy
the older version. The attribution and observed types recorded after the upgrade
are lost with the restore; reservations still release with their attempts.

#### 0033: Slurm account GPU types

**Upgrade.** `nest-db upgrade` adds the empty `project_platform_account_gpu_types`
table, its triggers and its audit trigger, and lets an active platform
administrator remove its rows, as 0028's. It changes no existing row. Calls
without `gpu_type=` are admitted exactly as before. A call can require a GPU type
only once the operator describes it in the Platform's `GPU_TYPES` inventory and
entitles the Project's account to it on the call's partition with `nest-db
account allow-gpu-type` (see [GPU types](gpu-types)). Once 0033 is applied, the
previous version refuses to start, so deploy the new version right after the
upgrade.

**Rollback.** As with 0032, restore the backup taken before the upgrade and deploy
the older version. GPU type grants added after the upgrade are lost with the
restore; attempts already recorded keep the type in their options.

#### 0032: Attempt environment builds

**Upgrade.** `nest-db upgrade` adds the empty `attempt_environment_builds` table and
its transition trigger. No existing row changes. Attempts recorded before the
upgrade show no environment build step in the Console and leave
`ExecutionStatus.environment_build` unset. Once 0032 is applied, the previous version
refuses to start, so deploy the new version right after the upgrade.

**Rollback.** As with 0031, restore the backup taken before the upgrade and deploy
the older version. The build records written after the upgrade are lost with the
restore. They are display-only: no admission, idempotency or settlement decision
reads them.

#### 0031: Attempt accounting

**Upgrade.** `nest-db upgrade` adds the `execution_attempt_accounting` and
`accounting_collectors` tables. No existing row changes, and attempts that ended
before the upgrade are not queued: the Console shows their accounting as not
collected. Once 0031 is applied, the previous version refuses to start, so
deploy the new version right after the upgrade.

**Rollback.** As with 0030, restore the backup taken before the upgrade and
deploy the older version. The accounting stored after the upgrade is lost with
the restore. It is display-only: no admission, idempotency or settlement
decision reads it.

#### 0030: Attempt call identity

**Upgrade.** `nest-db upgrade` adds three nullable columns to `execution_attempts`
(`python_version`, `function_module`, `function_name`). It replaces the attempt
immutability trigger with one that covers the new columns and leaves out
`runtime_digest`. It also adds a trigger that lets `runtime_digest` be set once, only
while the attempt is `submitting`. No row changes. Attempts recorded before the
upgrade show these values as not recorded in the Console and leave them empty in
`GetExecution`. Once 0030 is applied, the previous version refuses to start, so
deploy the new version right after the upgrade.

**Rollback.** As with 0029, restore the backup taken before the upgrade and deploy
the older version. The values recorded after the upgrade are lost with the
restore. They are display-only: no admission, idempotency or settlement decision
reads them.

#### 0029: Service principal limits

**Upgrade.** `nest-db upgrade` replaces the `service_principals` immutability
trigger with one that leaves out `max_active_sessions` and
`max_exchanges_per_hour`, and adds a trigger that refuses a quota change on a
revoked principal and an audit trigger. It changes no row and no principal's
behaviour. Once 0029 is applied, the previous version refuses to start, so deploy
the new version right after the upgrade. See
[Change a principal's quotas](workload-identity#change-a-principals-quotas).

**Rollback.** As with 0028, restore the backup taken before the upgrade and deploy
the older version. Quotas changed after the upgrade are lost with the restore.

#### 0028: Slurm account partitions

**Upgrade.** `nest-db upgrade` adds the empty `project_platform_account_partitions`
table, its triggers and its audit trigger. It changes no existing row. Calls
without `partition=` are admitted exactly as before. A call can select a partition
other than the Platform's default only once the operator lists it in the
Platform's `PARTITIONS` and entitles the Project's account with `nest-db account
allow-partition` (see [Select a Slurm partition](partitions)). Once 0028 is
applied, the previous version refuses to start, so deploy the new version right
after the upgrade.

**Rollback.** As with 0027, the only supported rollback is to restore the backup
taken before the upgrade and deploy the older version with its configuration,
following the same steps (compare the saved and restored `nest-db execution list`
by attempt before the older Controller starts). Also remove the
`<prefix>PARTITIONS` and `<prefix>PARTITION_<KEY>_*` settings: the older
Controller refuses unknown `NEST_PLATFORM_<ID>_*` names. Attempts already
submitted to a selected partition keep running there, and Slurm decides what
happens to them.

#### 0027: CI access requests

**Upgrade.** `nest-db upgrade` adds the `ci_access_requests` table, its triggers
and its audit trigger. It changes no existing row, creates no service principal,
trust policy or grant. A Controller that is already running the previous version
never reads the table, but once 0027 is applied the previous version refuses to
start again, so deploy the new version right after the upgrade. The Console's
*CI access* pages work once the new Controller runs, and requests can be made and approved only while both `NEST_WORKLOAD_OIDC_AUDIENCE`
and `NEST_SERVICE_EXECUTION=enabled` are set. See
[Approve CI access requests](ci-access-approval).

A request never grants anything by itself. Authentication reads only the service principal
tables (`service_principals`, `workload_trust_policies`,
`service_principal_grants`). Approval writes rows there in the same transaction
that marks the request approved, as `nest-db service-principal` would.

**Rollback.** The only supported rollback is to restore the backup taken before
the upgrade and deploy the older version together with its configuration. Do not
keep the upgraded database and run only an older Controller: the older Nest
refuses to start on a database that has `0027_ci_access_requests` applied (`The
database has migration 0027_ci_access_requests, which this Nest version does not
have`), and its `nest-db` refuses to upgrade or manage it. Never delete rows from
`schema_migrations` to get around this.

1. Before the upgrade, take a backup and check that it restores (see
   [Back up and restore](#back-up-and-restore)).
2. To roll back, stop the Controller and anything else that writes to the
   database. Save the output of the *new* version's `nest-db execution list`: it
   names every attempt still in flight and its Slurm job ID.
3. Restore that backup and deploy the older image and configuration, but do not
   start the Controller yet. Run the older `nest-db execution list` on the
   restored database and compare the two lists by attempt: the `attempt` ID
   together with its `execution=` and `platform=`. Never match by
   `slurm_job_id` alone; each Platform's cluster numbers its own jobs, so two
   Platforms can have jobs with the same ID. The restored records are as of the
   backup, and the older Controller acts on them when it starts. A saved
   attempt is untracked after the restore when either:
   - the restored list does not have it: it was created after the backup, so
     Nest cannot track or cancel it, and admission limits do not count it; or
   - the restored list has it, but it may have reached `sbatch` after the
     backup: the restored line has a different `slurm_job_id` or none, or the
     saved line has none either (`submitting` or `unknown`). A restored
     `submitting` attempt may still carry the `armed` fence it had at the
     backup, and the older Controller would settle it as failed before `sbatch`
     and release its reservation while the job runs.

   For each untracked attempt:
   - Work on the cluster of its `platform=`. With a `slurm_job_id`, check with
     `sacct` there that the job ran under the saved `account=` and that its
     submit line (`SubmitLine`) passes the worker script the saved `execution=`
     ID. With no job ID (`slurm_job_id=-`, status `submitting` or `unknown`),
     `sbatch` may still have run: look for a job with that account and
     execution ID, as you would to
     [reconcile an unknown attempt](execution-registry#reconcile-an-unknown-attempt).
   - Once the evidence matches, cancel the job with `scancel` on that cluster,
     or let it finish, and tell its owner that Nest will not report its
     result. Either way, wait until `sacct` on that cluster shows the job in a
     final state. If the restored line is `unknown`, you can instead record the
     job you found with the older `nest-db`, as in
     [reconcile an unknown attempt](execution-registry#reconcile-an-unknown-attempt),
     and Nest tracks it again:

     ```bash
     nest-db execution reconcile ATTEMPT_ID --slurm-job-id N \
       --operator ops --reason "rollback: sacct shows job N for this execution"
     ```

   Do not start the older Controller until every untracked attempt is
   reconciled, its job is final in Slurm, or you have confirmed that it has no
   job. If the evidence for an attempt is unclear (more than one matching job,
   or Slurm accounting you cannot query), keep the Controller stopped and
   resolve it first; do not guess.

   For example, with two Platforms whose clusters both have a job 4711:

   ```text
   saved (new version, before the restore):
   attempt 41 execution=3f2a… number=1 platform=cluster-a status=running slurm_job_id=4711 account=proj-a …
   attempt 52 execution=e5c8… number=1 platform=cluster-a status=running slurm_job_id=4790 account=proj-a …
   attempt 57 execution=9c0d… number=1 platform=cluster-b status=running slurm_job_id=4711 account=proj-b …
   attempt 58 execution=b71e… number=1 platform=cluster-b status=unknown slurm_job_id=- account=proj-b …

   restored (older version):
   attempt 41 execution=3f2a… number=1 platform=cluster-a status=running slurm_job_id=4711 account=proj-a …
   attempt 52 execution=e5c8… number=1 platform=cluster-a status=submitting slurm_job_id=- account=proj-a …
   ```

   Attempt 41 is unchanged. Attempt 52 is in both lists, but it reached
   `sbatch` after the backup: check job 4790 on `cluster-a`, and cancel it or
   let it finish. Attempts 57 and 58 were created after the backup. Job 4711 on
   `cluster-b` is untracked even though the restored list has a job 4711,
   because that one is on `cluster-a`. Check and handle job 4711 on
   `cluster-b` only, and look for attempt 58's job on `cluster-b` under
   `proj-b`.
4. Check that `nest-db status` reports a usable schema, then start the
   Controller and check that it is healthy before you reopen access.

The restore drops every change made after the backup, including CI access
requests and the service principals approved through the Console. To revoke
those principals before you restore (for example, so a pipeline stops at once),
use the *new* version's `nest-db`, while the upgraded database is still running.
List them, then revoke each one by the name the query lists:

```sql
SELECT r.id, r.project_id, r.repository, p.name AS principal
FROM ci_access_requests r
JOIN service_principals p ON p.id = r.service_principal_id
WHERE r.status = 'approved' AND p.status = 'active';
```

```bash
nest-db service-principal revoke PRINCIPAL --operator ops --reason "rollback"
```

`tests/test_migration_chain.py` pins the SHA-256 of every released migration and
checks this order. It also upgrades a database populated at each release from
0011 and compares the result with a fresh install.

```console
$ nest-db upgrade
applied 0001_providers_and_jobs
Schema is at version 1 on postgresql://nest:***@db.example.internal:5432/nest
$ nest-db verify
Schema is current at version 1 on postgresql://nest:***@db.example.internal:5432/nest
$ nest-db status
applied  0001_providers_and_jobs
```

`nest-db` reads the same `NEST_DATABASE_*` settings as the Controller. In the
Controller image it is on the `PATH`; from a checkout use `uv run nest-db`.

| Exit status | Meaning |
| --- | --- |
| 0 | Success; for `verify` and `status`, the schema is current. |
| 1 | The schema is not current (pending, modified or unknown migrations), or a migration failed. |
| 2 | Invalid configuration, such as an unset `NEST_DATABASE_URL`. |
| 3 | The database is unreachable or rejected the connection. |

### Controller requirements

`controller_requirements` is the forward guard. Each row names a feature the
database needs from every Controller that serves it, for example
`platform_config_db` or `transport_agent` (see the
[Nest agent design](nest-agent-design#rollback)). The feature writes its row in the
same transaction as the first data that depends on it, with the Nest version that
wrote it. This release supports `config_db_settings` and
`config_schema_console_v1`, written when the deployment `console` section is
imported; it supports no other requirement. Storing a runtime settings version
records `config_db_settings` and `config_schema_<section>_v<N>` (see
[Runtime settings](#runtime-settings)).

A Controller reads the table at startup, together with the schema check. If a row
names a requirement its build does not support, it logs the requirement and exits
with status 3 instead of serving:

```text
The database requires `transport_agent` (written by Nest 0.3.0), which this Nest
version does not support; deploy a Nest version that supports it (0.3.0 or later).
Rolling back below it is not supported while it is listed: see "Controller
requirements" in the database docs
```

`nest-db verify` and `nest-db status` report the same problem and exit 1, so you
can check a rollback target with its own image before you switch to it.
`nest-db status` lists each requirement as `required` (supported) or `UNKNOWN`.
`nest-db upgrade` is not blocked by an unknown requirement, because upgrading to a
version that supports it is the fix.

The guard fails closed. Once 0044 is applied, a missing table (for example dropped
by hand, or lost in an inconsistent restore), a table that cannot be read, or a
malformed row is reported the same way and the Controller exits with status 3.
Restore the database from a backup taken with this release or later. A database
whose 0044 is still pending only reports the pending migration.

To roll back below the version that wrote a requirement, its feature must provide
a command that removes it and refuses while data still depends on it, then you
deploy the older version. This release provides no such command for
`config_db_settings` or `config_schema_console_v1`: importing the deployment
`console` section fences every earlier Controller release, so every earlier
release refuses to start on this database after the import. Going back to an
earlier release then means restoring a backup taken before the import; take a
backup before importing. Only someone with the `nest-db` (schema owner)
credentials could run such a command; never remove a row with a hand-written
`DELETE`.

The check runs at startup only. A Controller that is already running when a newer
one writes a requirement keeps serving, so the feature that writes a requirement's
first row must first make sure that every serving Controller supports it (#431
Phase 3). A Controller that predates the table (before 0044)
cannot read it; it refuses the newer schema anyway, so a rollback below 0044 is a
backup restore, as for every migration.

### Runtime settings

`config_versions` (0046) is the one store for settings that a platform admin will
change at run time instead of in the environment (see the
[runtime settings design](runtime-settings-design)). Each row is one version of one
document: the deployment's `console` or `limits` section (scope `deployment`), or
later one Platform's document (scope `platform`, #436 Phase 3). Rows are immutable:
an update, delete or truncate is refused, and a new row must be version `n+1` of
its document, so two writers that read the same version cannot both write.

Storing a version makes the database the source of truth for that section. The
insert trigger therefore records `config_db_settings` and
`config_schema_<section>_v<N>` in `controller_requirements` in the same transaction,
whoever writes the row, and sends `NOTIFY nest_config_changed` with the scope,
section, Platform and version. Each version references both requirement rows by
foreign key, so they cannot be deleted, renamed or truncated while a version they
protect exists; the trigger locks `controller_requirements` first, so a removal
running at the same time either finishes before the insert registers the rows
again, or waits for it and is refused. This release supports `config_db_settings`
and `config_schema_console_v1` (the deployment `console` section); it refuses to
start on a database that stores a requirement it does not support, such as
`config_schema_limits_v1`, instead of silently using its environment.

A platform administrator writes versions through the Console's *Runtime settings*
page, with a browser session, a CSRF-protected `POST`, the active `platform_admin`
role checked in the same transaction, and every write audited:

- **Import** (`POST /api/admin/settings/import`) copies the deployment `console`
  section from the current env and file values as version 1, with a required
  reason. Version 1 holds only the runtime fields explicitly set in env or file,
  not built-in defaults. Invalid values, unknown or startup-only fields, secrets
  and `*_FILE` paths are refused with the same validators and value-free messages
  as startup; `console.install_ref` naming a release newer than the running
  Controller and the hosted-session binding checks are refused too. Importing an
  already stored section is a `version_conflict`. Before the import is confirmed,
  the Console dialog warns that importing fences every earlier Controller release:
  after the import, every earlier release refuses to start on this database, and
  going back to an earlier release then means restoring a backup taken before the
  import, so take a backup first. The transition is audited as
  `settings.imported` with scope, section, version and new field values.
- **Edit** (`POST /api/admin/settings/console`) writes version `n+1` of the four
  `console.*` fields (`install_ref`, `controller_address`, `controller_tls`,
  `hosted_profile`) with `expected_version` optimistic concurrency. A stale or
  malformed version is refused, a stale one with `409 version_conflict` and
  `current_version`, so concurrent edits leave one winner and one conflict. A
  writer that loses a race on the `config_versions` unique index or the
  `config_versions_sequence` guard is mapped to the same `409 version_conflict`
  with `current_version`. Validation runs the same startup loaders and
  cross-checks as import and refuses values with surrounding whitespace or control
  characters; the reason is optional. Each changed field's old and new value is
  audited as `settings.changed` with scope, section and version;
  `audit.redact_details` still applies. Refused writes are audited as
  `admin.settings.import` / `admin.settings.update` with outcome `denied` and a
  machine-readable reason (`invalid_settings`, `version_conflict`, `not_imported`,
  `invalid_request`, `invalid_reason`, `cross_origin`, `platform_admin_required`
  or `browser_only`). A cross-origin refusal records only the actor, session,
  action, scope and section, never the request values.
- **Ownership and reload.** Once a section is stored, env and file values for its
  runtime fields are ignored, and each replica logs a drift warning naming the
  differing fields, never their values. Opening the section's stored version is
  display-only: it changes the Console connection display and hosted-session
  checks, not hosted pilot eligibility or approvals. Each replica refreshes on
  `NOTIFY nest_config_changed` (emitted in the writer's transaction) and on a
  periodic check, so the next Console render or `/api/connect` request uses the
  new version without a restart. Before a replica's first successful read of stored
  settings, the section is unavailable: `/api/connect` answers
  `503 config_unavailable` and the replica never uses env or file values for it.
  After that first read, an empty store means env and file own the section. A
  stored version that does not load fails closed (`config_invalid` on
  `/api/connect`) and never falls back to env, file or an earlier version; a later
  valid version repairs it. `config_versions` rows are immutable whatever writes
  them; the insert trigger enforces numbering and records the forward-guard
  requirements for whoever writes the row, and manual SQL inserts are validated on
  load. The trigger does not write the security audit log, so a direct SQL insert
  leaves no audit row yet; writes through the Console are audited by the admin
  service.

The `limits` section remains read-only in this release: editing deployment limits
is not implemented yet.

Each Controller replica also renews a lease in `controller_replicas` every 30
seconds (expiring after 90) and replaces its rows in `config_drift_reports`: per
section, the stored version it compared against (none while the section is not
stored), a SHA-256 digest of its own environment and file values for the section's
runtime fields, and the names, never the values, of the fields that differ.
Replicas whose lease expired more than seven days ago are removed. The Console's
*Runtime settings* page and `nest-controller config show --database` read these
tables; see [Controller configuration file](controller-config-file#check-and-show-the-configuration).

### Deploy or upgrade Nest

Migrations only add to the schema, so the order is always: back up, migrate,
then start the new Controller.

1. [Back up](#back-up-and-restore) the database.
2. Run `nest-db upgrade` with the **new** Nest version (new image or checkout).
3. Start or restart the Controller. It runs the equivalent of `nest-db verify`
   before serving.

With Compose:

```bash
docker compose build controller
docker compose run --rm --no-deps controller nest-db upgrade
docker compose up -d --wait
```

A Controller started against a database that is behind exits with status 3 and
logs `run nest-db upgrade`. Nest has no down-migrations. To roll back a Nest
release after migrating, restore the backup taken in step 1 and deploy the older
version.

**If `nest-db upgrade` fails**, the failing migration is rolled back completely:
none of its changes and no `schema_migrations` row are left, and every record
written before it is unchanged. Migrations applied before it in the same run stay
applied. The new Controller refuses to start until the schema is current. Fix the
cause, such as a connection or permission problem, and run `nest-db upgrade`
again: it continues from the failed migration. Otherwise, restore the backup and
deploy the older version as above.

### Add a migration

Every Nest component that needs tables, including future accounts and
authentication, adds files to this same chain. There is one `schema_migrations`
table and no per-component migration system or database.

1. Add `src/nest/db/migrations/NNNN_short_name.sql` with the next number. One
   number names one file; if another change already uses that number, take the
   next one before merging.
2. Write plain SQL without `BEGIN`, `COMMIT` or `ROLLBACK`; the runner wraps the
   file in a transaction. Statements that cannot run in a transaction, such as
   `CREATE INDEX CONCURRENTLY`, are not supported.
3. Never edit, rename or renumber a migration that has been released. Fix mistakes
   in a new migration.
4. Prefer additive, backward-compatible changes (new tables, nullable columns) so
   the previous Controller keeps working between `nest-db upgrade` and restart.
5. Add the new file's checksum to `RELEASED` in `tests/test_migration_chain.py`,
   and its version to [Migration order and schema ownership](#migration-order-and-schema-ownership).
6. Run the PostgreSQL tests (see [Develop Nest](developing)).

## Back up and restore

The Controller's database is the only state Nest keeps outside the HPC cluster.
Back it up with your provider's managed backups or point-in-time recovery, or with
`pg_dump`:

```bash
pg_dump --format=custom --no-owner --file=nest-$(date -u +%Y%m%dT%H%M%SZ).dump \
    "postgresql://nest@db.example.internal:5432/nest?sslmode=verify-full"
```

Use a `pg_dump` at least as new as the server. A dump taken while the Controller
runs is consistent. Store dumps encrypted; they contain job metadata such as
script paths and error messages, and personal data: Users' names and email
addresses, invited email addresses, and identity-provider subject IDs. They hold
no payloads or credentials; sessions and invitation tokens are stored only as
hashes.

To restore into an **empty** database:

```bash
docker compose stop controller            # or stop the native Controller
createdb --owner=nest nest_restored       # or have your provider create it
pg_restore --no-owner --role=nest --exit-on-error \
    --dbname="postgresql://nest@db.example.internal:5432/nest_restored" nest-20261115T120000Z.dump
NEST_DATABASE_URL=postgresql://nest@db.example.internal:5432/nest_restored nest-db verify
```

Then point `NEST_DATABASE_URL` at the restored database and start the Controller.
If `verify` reports pending migrations because the dump is from an older Nest, run
`nest-db upgrade` first. If it reports an unknown migration, the dump is from a
newer Nest: deploy that version instead. Restoring does not change anything on
the HPC cluster. Jobs submitted after the backup are missing from the restored
records, but are still in Slurm.

## Run PostgreSQL with Docker Compose

`compose.yaml` includes an optional PostgreSQL service for local development and
small self-hosted deployments. It starts **only** when you select the `local-db`
profile. The default `docker compose up -d` starts no database, so a Controller
there uses whatever external `NEST_DATABASE_URL` you configure, or none.

The profile is a convenience, not a production requirement. You take on the
database operations a managed service would otherwise do: backups, minor and
major PostgreSQL upgrades, and disk monitoring. The service:

- runs a pinned `postgres` image (`NEST_POSTGRES_IMAGE`), with a `pg_isready`
  health check;
- keeps its data in the named volume `<project>_postgres-data` (`nest_postgres-data`
  by default), which survives `docker compose down` and image updates. Only
  `docker compose down --volumes` or `docker volume rm` deletes it;
- reads the `nest` user's password from a file, mounted as a Compose secret. No
  password is set in `compose.yaml` or `.env`;
- publishes port 5432 on `127.0.0.1` only, for a native Controller, `nest-db`, or
  your own client on the same host. Containers in the project reach it as
  `postgres:5432`;
- has no TLS in this file (the Dokploy file's `local-db` can require it, see
  [Verify the database connection with TLS](database-tls)), so the interface is
  fixed: there is no setting that publishes it on
  another address. To reach it from another machine for maintenance, use an SSH
  tunnel (`ssh -L 5432:127.0.0.1:5432 host`). A Controller on another host needs a
  managed or separately operated PostgreSQL with `verify-full` TLS instead.
  Overriding `ports` in your own Compose file to publish it more widely sends
  passwords and job records unencrypted, and is not supported.

| Variable | Default | Behavior |
| --- | --- | --- |
| `NEST_POSTGRES_IMAGE` | `postgres:17.12-bookworm` | Official PostgreSQL image. Override only with a reviewed version; changing the major version needs the [upgrade procedure](#upgrade-postgresql). |
| `NEST_POSTGRES_PASSWORD_FILE` | `${NEST_SSH_DIR}/nest-postgres-password` | Host file holding the password. It must exist before the first start; the password is fixed when the volume is initialized. |
| `NEST_POSTGRES_PORT` | `5432` | Published host port. Change it if another PostgreSQL already uses 5432. |
| `NEST_POSTGRES_DATA_DIR` | `/var/lib/postgresql/data` | Where the volume is mounted in the container. Change it only when a new major image moves its data directory. |

### Start the database

Create the password file once. Its default location is inside `NEST_SSH_DIR`, so a
Controller container sees the same file as `/home/nest/.ssh/nest-postgres-password`:

```bash
(umask 077; openssl rand -hex 32 > ssh/nest-postgres-password)
docker compose --profile local-db up -d --wait postgres
```

To use the database from a Controller container, add to `.env`:

```bash
NEST_DATABASE_URL=postgresql://nest@postgres:5432/nest
NEST_DATABASE_PASSWORD_FILE=/home/nest/.ssh/nest-postgres-password
NEST_DATABASE_REQUIRED=true
```

Then apply the migrations and start the Controller. The Controller never applies
migrations, and it does not wait for or start the database:

```bash
docker compose run --rm --no-deps controller nest-db upgrade
docker compose up -d --wait controller
```

The Controller logs a warning that the connection is not encrypted, because
`postgres` is not a loopback address. On the private Compose network that is
expected.

A native Controller or `nest-db` on the same host uses the published port
instead, with the same password file:

```bash
export NEST_DATABASE_URL=postgresql://nest@127.0.0.1:5432/nest
export NEST_DATABASE_PASSWORD_FILE=$PWD/ssh/nest-postgres-password
uv run nest-db upgrade
uv run python -m nest.controller
```

To open a SQL shell: `docker compose --profile local-db exec postgres psql -U nest`.

### Operate the services independently

The Controller and the database are separate services with no Compose dependency,
so you can start, stop, update or replace either one alone:

| Task | Command |
| --- | --- |
| Start or update only the database | `docker compose --profile local-db up -d --wait postgres` |
| Start or update only the Controller | `docker compose up -d --wait controller` |
| Stop only the Controller | `docker compose stop controller` |
| Stop only the database | `docker compose --profile local-db stop postgres` |
| Stop everything, keep the data | `docker compose --profile local-db down` |
| Delete the database and its data | `docker compose --profile local-db down --volumes` |

Include `--profile local-db` in any command that should act on the `postgres`
service, or set `COMPOSE_PROFILES=local-db` in `.env` so every `docker compose`
command includes it. While the database is stopped, a running Controller refuses
new Slurm requests with `database_unavailable` and reconnects once it is back; a
Controller that starts while the database is down exits with status 3, and
Compose's restart policy retries it.

### Upgrade Nest

The [Deploy or upgrade Nest](#deploy-or-upgrade-nest) steps apply unchanged, using
the profile's own `pg_dump` for the backup:

```bash
docker compose --profile local-db exec -T postgres \
    pg_dump -U nest -d nest --format=custom > nest-before-upgrade.dump
docker compose build controller
docker compose run --rm --no-deps controller nest-db upgrade
docker compose up -d --wait controller
```

### Upgrade PostgreSQL

**Minor versions** (for example 17.12 to 17.13) keep the on-disk format. Set the
new tag in `NEST_POSTGRES_IMAGE`, then recreate only the database:

```bash
docker compose --profile local-db pull postgres
docker compose --profile local-db up -d --wait postgres
```

**Major versions** (for example 17 to 18) cannot read the old data directory. A
new image started on the old volume refuses to start. Move the data with a dump
and restore into a fresh volume, keeping the old volume until the new one is
verified:

1. Stop the Controller and take a dump with the **old** server:

   ```bash
   docker compose stop controller
   docker compose --profile local-db exec -T postgres \
       pg_dump -U nest -d nest --format=custom > nest-pg17.dump
   ```

2. Stop the database and copy the old volume aside, so you can roll back:

   ```bash
   docker compose --profile local-db stop postgres
   docker volume create nest_postgres-data-pg17
   docker run --rm -v nest_postgres-data:/from:ro -v nest_postgres-data-pg17:/to \
       --entrypoint cp postgres:17.12-bookworm -a /from/. /to/
   docker compose --profile local-db rm -f postgres
   docker volume rm nest_postgres-data
   ```

3. Set the new image in `.env`, for example `NEST_POSTGRES_IMAGE=postgres:18.7-bookworm`.
   Read the image's release notes: official `postgres:18` and later images keep
   their data under `/var/lib/postgresql/18/docker` and expect the volume at
   `/var/lib/postgresql`, so also set `NEST_POSTGRES_DATA_DIR=/var/lib/postgresql`.
4. Start the new, empty server. It initializes the volume with the same password
   file. Restore the dump and verify the schema:

   ```bash
   docker compose --profile local-db up -d --wait postgres
   docker compose --profile local-db exec -T postgres \
       pg_restore -U nest -d nest --no-owner --exit-on-error < nest-pg17.dump
   docker compose run --rm --no-deps controller nest-db verify
   docker compose up -d --wait controller
   ```

5. Once the Controller works, delete the copy: `docker volume rm nest_postgres-data-pg17`.

To roll back, restore the old `NEST_POSTGRES_IMAGE` and remove
`NEST_POSTGRES_DATA_DIR` from `.env`, then put the copy back:

```bash
docker compose stop controller
docker compose --profile local-db rm -sf postgres
docker volume rm nest_postgres-data
docker volume create nest_postgres-data
docker run --rm -v nest_postgres-data-pg17:/from:ro -v nest_postgres-data:/to \
    --entrypoint cp postgres:17.12-bookworm -a /from/. /to/
docker compose --profile local-db up -d --wait postgres
docker compose run --rm --no-deps controller nest-db verify
docker compose up -d --wait controller
```

The volume names above assume the default project name `nest`; `docker volume ls`
shows yours. Starting the new image on the old volume, with either data
directory, fails with an error rather than touching the old data. The database is
initialized with the `C.UTF-8` locale, so the image's operating-system version
does not change how text sorts. `tests/smoke_compose_postgres_upgrade.sh` runs this
whole procedure, including the rollback.

### Back up and restore the Docker-managed database

The volume holds a live data directory. Copying it while PostgreSQL runs does not
give a usable backup, so use `pg_dump`. The commands run inside the container, so
the client always matches the server version. A dump taken while the Controller
runs is consistent:

```bash
docker compose --profile local-db exec -T postgres \
    pg_dump -U nest -d nest --format=custom > nest-$(date -u +%Y%m%dT%H%M%SZ).dump
```

Run it from cron or a systemd timer, keep copies off the host, and store them
encrypted. To check a backup, or to restore, load it into an empty database next
to the current one, verify it, and switch the Controller over:

```bash
docker compose stop controller
docker compose --profile local-db exec -T postgres createdb -U nest nest_restored
docker compose --profile local-db exec -T postgres \
    pg_restore -U nest -d nest_restored --no-owner --exit-on-error < nest-20261115T120000Z.dump
NEST_DATABASE_URL=postgresql://nest@postgres:5432/nest_restored \
    docker compose run --rm --no-deps controller nest-db verify
```

Then set `NEST_DATABASE_URL=postgresql://nest@postgres:5432/nest_restored` in
`.env` and run `docker compose up -d --wait controller`. To restore under the
original name instead, drop it first, with the Controller stopped:
`docker compose --profile local-db exec -T postgres dropdb -U nest --force nest`,
then `createdb -U nest nest` and the same `pg_restore` into `nest`. The notes in
[Back up and restore](#back-up-and-restore) about older and newer dumps apply.

## Troubleshooting

| Startup error | Fix |
| --- | --- |
| `Cannot connect to PostgreSQL at ...: Connection refused` | Check the host and port, and that the Controller's network can reach the database. |
| `password authentication failed` | Check the user and `NEST_DATABASE_PASSWORD_FILE`. |
| `server does not support SSL, but SSL was required` | Enable TLS on the server, or lower `NEST_DATABASE_SSLMODE` for local development. |
| `certificate verify failed` | `NEST_DATABASE_SSLROOTCERT` must contain the CA that signed the server certificate. With `verify-full`, the URL's host must match the certificate. |
| `... is not encrypted (pg_stat_ssl), but NEST_DATABASE_TLS_REQUIRED=true` | The server accepted the connection without TLS. Enable TLS on the server and name it by a TCP host; see [Verify the database connection with TLS](database-tls#diagnose). |
| `The database has no Nest schema; run nest-db upgrade` | Run `nest-db upgrade` against this database. |
| `The schema is at version N but this Nest needs M` | Run `nest-db upgrade` with this Nest version. |
| `Migration ... was changed after it was applied` | Restore the original migration file; never edit applied migrations. |
| `Migration ... was renamed to ... after it was applied` | Restore the original file name; `nest-db status` marks it `RENAMED`. |
| `The database has migration ..., which this Nest version does not have` | Deploy the newer Nest that migrated this database, or restore a matching backup. |
