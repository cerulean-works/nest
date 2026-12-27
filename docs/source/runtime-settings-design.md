# Design: runtime settings in the database

> [!WARNING]
> **Design proposal.** Items 1 and 3 (batch 1) of the
> [phases](#9-phases-and-follow-up-issues) are implemented: the shared
> `config_versions` table with the deployment's `console` and `limits` sections,
> their schemas, `config show --database`, the Console's *Runtime settings* page
> with the replica drift heartbeat, import of the deployment `console` section and
> editing of the four `console.*` settings with the `settings.imported` and
> `settings.changed` audit (see
> [Runtime settings](database#runtime-settings)). Operator tooling, the remaining
> batches, export/diff/import, the `nest-db settings` recovery commands and
> database-backed Platforms remain proposals. It covers
> [#428](https://github.com/cerulean-works/nest/issues/428) (runtime-tunable
> Controller settings managed from the Console) and supersedes
> [#211](https://github.com/cerulean-works/nest/issues/211) (a `config/` directory
> of TOML files). It shares one mechanism with Phase 3 of the
> [Nest Agent and Platform onboarding design](https://github.com/cerulean-works/nest/pull/436)
> (#436, "Platforms in the database") and does not define a second one.
> Implementation follows in separate issues (see [Follow-up issues](#9-phases-and-follow-up-issues)).

This page is for maintainers and reviewers. It decides which Controller settings a
platform admin may change from the Management Console at run time, which stay in
the environment or `nest.toml`, how the two meet, and how a change is validated,
audited, reloaded and rolled back. Every host, account, node name and path below is
a placeholder.

## Summary

| Today | With this design |
| --- | --- |
| Every Controller setting comes from `NEST_*` variables or `nest.toml`, read once at startup. Changing an exclude list or the Console's install ref means editing the deployment and restarting the Controller. | Settings that are only needed after startup and are not secrets can be **imported** into the database and then changed in the Console. They apply at the next request or admission, with no restart. |
| Nothing records who changed a deployment setting, when, or from what. | Every change writes a new immutable version with actor, reason and old and new values, audited as `settings.changed` or `platform.changed`. |
| Main and Release are configured separately and can drift unnoticed. In the v0.1.0b1 rollout, Release lacked the env-build and worker exclude lists that Main had, and its first remote call failed. | Settings are exported as a `nest.toml`-shaped document. A diff against the other deployment's export is a release checklist step, and an import is reviewed field by field before it is written. |
| Bootstrap, secrets, network and TLS settings come from env or `nest.toml`. | Unchanged. They stay startup-only and never enter the database. |

## 1. Relation to #211 and the existing `nest.toml`

#211 proposed moving operator settings from flat variables into a `config/`
directory of TOML files (`nest.toml`, `limits.toml`, `grpc.toml`,
`platforms/<id>.toml`). Part of that has since shipped in a smaller form: one
`nest.toml` file (#393, #400), described in
[Controller configuration file](controller-config-file). The maintainer decided on
2026-12-14 that hosted Main moves to a mounted `nest.toml` file. This design keeps
that file as the bootstrap layer and moves *runtime* settings to the database
instead of more files.

**Kept from #211**

- **File-based bootstrap.** `nest.toml` (or `NEST_CONFIG_TOML`, or a mounted file)
  plus env is how a fresh deployment starts. A deployment that never imports
  anything behaves exactly as today. Env never stops working for bootstrap.
- **Secrets never in a config source other than env or `*_FILE`.** The file already
  refuses them; the database refuses them the same way, from the same list.
- **One validator per setting.** #211's plan to translate the file into the
  equivalent `NEST_*` mapping and reuse `config.load_controller_config` is what
  `nest.config_file` does. Database documents are validated the same way (see
  [Validation](#validation)).
- **Effective value and source.** `nest-controller config show` gains the source
  `database` (with the version), and the Console shows the same.
- **Real partition names as keys** (no `<KEY>` mangling), as `partition_settings`
  in `nest.toml` already does, and as the Platform document in #436 does.
- **Env over file** while a scope is not imported.

**Dropped from #211**

- **The `config/` directory split** (`limits.toml`, `grpc.toml`,
  `platforms/*.toml`, `NEST_CONFIG_DIR`) and the planned `conf.d/` second step.
  Runtime policy moves to the database; startup settings fit one file.
- **Files as the long-term home of runtime policy.** Limits and Platform placement
  (partitions, excludes, env-build allocation) are what admins change most; they
  move to the database, where changes are validated, versioned and audited without a
  redeploy.
- **"The set of Platforms is the set of files."** Platforms come from env or
  `nest.toml` until imported, then from the database (#436).
- **GPU type inventory in TOML.** It becomes a field of the Platform document (#436).
- **`SIGHUP` reload.** Replaced by database reload.
- **Turning legacy env names into startup errors** after a deprecation period. Env
  stays a supported bootstrap source; only env values for an *imported* scope are
  ignored, with a warning.
- Client settings (`~/.config/nest/config.toml`) stay out of scope, as in #211.

## 2. One mechanism, shared with #436

#436 Phase 3 stores each Platform as a versioned, validated, non-secret document in
`platform_config_versions`, audits each change as `platform.changed`, reloads on
`NOTIFY` and pins the version on every attempt. This design uses that mechanism for
every DB-backed setting and adds one more **scope**: the deployment.

| Scope | Holds | Document | Audit event |
| --- | --- | --- | --- |
| **Platform** (one per Platform) | Per-Platform settings: partitions and shapes, excludes, env-build allocation, Slurm profiles, GPU types | #436's Platform document | `platform.changed` (#436) |
| **Deployment** (exactly one) | Deployment-wide runtime settings: Console connection display, deployment limits | Same table, scope `deployment` | `settings.changed` |

### Proposed change to #436

To serve general settings without a second mechanism, #436 Phase 3 would make three
small changes:

1. **Table.** Name the table `config_versions` with a `scope` column (`platform`
   or `deployment`) and a nullable `platform_id` (set exactly when the scope is
   `platform`), instead of `platform_config_versions`. Everything else stays as #436
   describes: immutable rows, version `n+1` with an expected-version check
   (`version_conflict`), actor, reason, created at.
2. **Notify channel.** `NOTIFY nest_config_changed` with the scope and Platform UUID
   in the payload, instead of `nest_platform_changed`.
3. **Precedence wording.** #436's lead-in says "default < file < env < database".
   Its table is more precise: the database replaces env and file for a scope's
   runtime fields once that scope is imported, not key by key, and never for fields
   outside the scope's allowlist. The lead-in would say that, so the
   two pages read the same.

If #436 merges first with its current names, the first implementation issue here
renames them in the same migration that adds the deployment scope; no data exists
yet at that point.

### Precedence

[#436's precedence table](https://github.com/cerulean-works/nest/pull/436) is the
rule; this page does not redefine it. Read "Platform" there as "scope". The rule
this page relies on, so the two pages can be checked against each other:

> Before import, a scope is owned by env and file (default < file < env). After
> import, the database owns the scope's runtime fields, and env and file values for
> them are ignored with a drift warning. Fields outside the allowlist always stay
> with their startup source.

If #436 changes its table, this page changes with it. In detail:

- A scope that was never imported is owned by env and file (default < file < env,
  as [today](controller-config-file#precedence)). The Console shows it read-only,
  "set by the operator's environment", with each value's source.
- **Import** copies the scope's **runtime fields** (see
  [Document schema](#document-schema)) into version 1 and makes the database the
  source of truth for exactly those fields. Env and file values for them are then
  ignored; the Controller logs a warning naming each drifted field, never a value.
  The Console shows the drift.
- Fields outside the runtime allowlist are never in a document. They stay owned by
  their startup source (env, file or `nest-db`) after import, and the database can
  never override them. For an imported SSH-mode Platform, `SSH_MODE`, `SSH_USER`,
  `LOGIN_NODES` and host-key pins are such fields: the Console shows them read-only
  with their startup source.
- With no database (local Controller), env and file are the only sources.

Ownership of the runtime fields moves per scope, not per field. Per-field ownership
would let a document be half env and half database, which is hard to review, export
and roll back, and is not what #436 does.

### Document schema

Each scope has a versioned schema in code: `deployment/vN` and `platform/vN`. The
schema is a **positive allowlist** of runtime fields, including nested ones
(`partition_settings.<partition>.<field>`, the GPU type inventory, Slurm profiles),
each with its type, validator and built-in default.

- **Enforced everywhere.** Every write, import, revert, cross-deployment import and
  load checks the document against the schema. A known startup-only field (for
  example `login_nodes`, `ssh_user`, `allowed_peers`) is **refused by name**, as is
  an unknown field, a key in `SECRET_SETTINGS` or any `*_FILE` path. The Console
  hiding a field is never the control.
- **File-backed content.** `GPU_TYPES` and `SLURM_PROFILES` are imported as their
  validated, non-secret *content*, read from `GPU_TYPES_FILE` or
  `SLURM_PROFILES_FILE` at import time. The path itself is never stored, and no
  credential can appear in either format.
- **Set versus default.** A document holds only fields that are set. Import copies
  the fields that env or file set explicitly, not built-in defaults. A field absent
  from a document takes the current release's built-in default, shown with the
  source `default` and as "not set" in the Console. That is how a field added by a
  new release appears (see [Drift](#5-preventing-drift-between-deployments)).
- **Safety fields are always explicit.** The rule above is for fields where a
  default is safe. A field that bounds what admission accepts is a **safety field**
  in the schema and never takes an implicit default. Safety fields are the
  deployment limits (`limits.*`), and per Platform `MAX_GPUS`, `MAX_NODES`,
  `PARTITIONS` and every `PARTITION_<KEY>_MAX_*`.
  - A document must hold every safety field, either as a value or as the explicit
    value `unlimited` (for `PARTITIONS`, an explicit list, possibly empty).
    Intentionally unset is therefore stored as `unlimited`, distinct from a missing
    field.
  - Import writes the effective safety state explicitly: an env limit that is unset
    today, which means no limit, is stored as `unlimited`, not left out.
  - A document missing a safety field is invalid (missing or corrupted policy), and
    admission for the scope is refused with `config_invalid`.
  - A schema version that adds a safety field must give it, in its upgrade function,
    the value that keeps the previous effective behavior, never the new release's
    built-in default. A changed built-in default therefore never changes an existing
    deployment's limits.
- **Old documents.** Each stored version records its `schema_version`. A Controller
  reads older documents through pure, tested upgrade functions in code; stored rows
  are never rewritten, and the next edit writes the current schema. A document whose
  schema is newer than the running Controller knows is refused (the forward guard
  below prevents this in normal operation).
- **Fail closed.** If the current version of a scope fails to load (a manual
  database edit, a bug), admission for that scope is refused with `config_invalid`
  and an alert. It never falls back to an earlier version or a cached copy, so an
  invalid write cannot bypass the transactional admission check. Console renders may
  show the last valid values with a banner, since they decide nothing.
- **Validated with the current bootstrap.** A document is validated merged with the
  *current* env and file values, on write and on every load, not only on its own.
  Some checks depend on startup-only inputs, such as the sign-in origin for the
  hosted-session check, or `NEST_BUILD_CHANNEL`, `NEST_BUILD_TAG` and
  `NEST_BUILD_REVISION` for the install ref. So an env change, such as an origin
  move, that makes a stored `console.*` value invalid is caught at the next load.
- **Invalid at startup.** At startup there is no last valid copy, and earlier
  versions may be invalid under the new env too. If an imported scope's current
  version is invalid, the Controller still starts so admins can fix it. Admission
  for that scope fails closed, as above. The Console's affected fields show
  "invalid stored setting" with the named field and its error, instead of a value;
  for the Connect panel, that means no install command. `config check` exits
  non-zero and names the field. A platform admin repairs it by writing a new version
  or reverting to one that validates.
- **Database unreachable.** An imported scope never falls back to env or file:
  that would revive values flagged as drifted. With `NEST_DATABASE_URL` set, the
  Controller already does not serve when the database cannot be opened at startup
  (`open_database` raises `DatabaseError`); that stays the behavior. If the
  database is lost later, admission already fails without it, and Console renders
  keep the last loaded version with a banner. Unsetting `NEST_DATABASE_URL` on a
  deployment with imported scopes is unsupported, because a Controller without a
  database cannot read the forward guard. The Platform marker below makes that a
  startup error for imported Platforms.

## 3. Which settings move

### Rule

A setting is **Console-tunable** only if all of these hold:

1. It is not a secret, credential material or the path to one.
2. It is not needed before the database connects.
3. It does not decide the network, TLS or trust boundary: listeners, peers and
   proxies, TLS, sign-in, SSH identity, login nodes and host keys, or whose
   authority runs a job.
4. A bad value cannot lock platform admins out of the Console.
5. It takes effect at a defined read point (a request, a page render or an
   admission) without restarting anything.

Anything else is **startup-only**. A setting that would need a restart to take
effect is startup-only by rule 5; there is no "applies after restart" class in the
database.

### Deployment scope

| Setting (variable / `nest.toml` key) | Class | Applies at |
| --- | --- | --- |
| `NEST_CONSOLE_INSTALL_REF` / `console.install_ref` | Console, batch 1 | Next Console render |
| `NEST_CONSOLE_CONTROLLER_ADDRESS` / `console.controller_address` | Console, batch 1 | Next Console render |
| `NEST_CONSOLE_CONTROLLER_TLS` / `console.controller_tls` | Console, batch 1 | Next Console render |
| `NEST_CONSOLE_HOSTED_PROFILE` / `console.hosted_profile` | Console, batch 1 | Next Console render |
| `NEST_LIMIT_*` / `limits.*` (deployment-wide limits) | Console, batch 3 | Next admission |
| `NEST_RESULT_TIMEOUT`, `NEST_ENVIRONMENT_TIMEOUT`, `NEST_PENDING_BLOCKED_TIMEOUT`, `NEST_PENDING_LIMIT_TIMEOUT`, `NEST_CANCEL_BLOCKED_JOBS` | Candidate, later (see [Open questions](#10-open-questions)) | Next admission, pinned on the attempt |
| `NEST_ADMISSION_POLICY` / `limits.admission_policy` | Startup-only for now (open question) | — |
| `NEST_LOG_LEVEL` | Startup-only for now (open question) | — |
| `NEST_DATABASE_*` / `database.*` | Startup-only: needed before the database | — |
| `NEST_CONFIG_FILE`, `NEST_CONFIG_TOML` | Startup-only: bootstrap | — |
| `NEST_BUILD_CHANNEL`, `NEST_BUILD_TAG`, `NEST_BUILD_REVISION` | Build-time, baked into the image (#426); never in the database | — |
| `NEST_CONTROLLER_BIND`, `NEST_AUTH_HTTP_BIND`, `NEST_GRPC_*` (workers, message sizes, rate limits, allowed peers, trusted proxies) | Startup-only: network | — |
| `NEST_TLS_*`, `NEST_CONTROLLER_ALLOW_PLAINTEXT` | Startup-only: TLS | — |
| `NEST_CONTROLLER_AUTH`, `NEST_GOOGLE_*`, `NEST_AUTH_*` TTLs and legacy origins, `NEST_PUBLIC_URL`, `NEST_WORKLOAD_*` | Startup-only: sign-in and trust | — |
| `NEST_SSH_*` | Startup-only: identity and host-key trust | — |
| `NEST_EXECUTOR`, `NEST_WORKER_BUNDLE`, `NEST_LEGACY_WORKERS`, `NEST_SERVICE_EXECUTION`, `NEST_EXECUTION_REGISTRY`, `NEST_EXECUTION_AUTHORITIES`, `NEST_PUBLIC_PILOT`, `NEST_PROVIDER_APPROVALS` | Startup-only: process shape and authority | — |
| `NEST_EMAIL_*`, `NEST_SMTP_*` | Startup-only: credentials and a long-running loop | — |
| `NEST_ACCOUNTING_*`, `NEST_SUBMISSION_RECONCILE`, `NEST_ADMISSION_ABANDON_AFTER` | Startup-only: background loops | — |
| `NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL` | Startup-only: one-time bootstrap | — |
| Every entry of `SECRET_SETTINGS` and every `*_FILE` path | Startup-only: secret | — |

Already in the database and **not moved**: Platform limit ceilings and Project
limits (`platform_limit_ceilings`, `project_usage_limits`), hosted pilot approvals
(`hosted_pilot_access`), Provider approvals in `database` mode and CI access grants.
Deployment limits join the same admission read (the smallest of Project, Platform
ceiling and deployment value still wins), so there is one limits model, not two.
Hosted pilot approvals get a Console view (batch 4); their storage is unchanged.

### Platform scope

Per-Platform settings are fields of #436's Platform document. Of the current
`NEST_PLATFORM_<ID>_*` settings (and their `[[platforms]]` keys):

| Field | Class | Applies at |
| --- | --- | --- |
| `WORKER_EXCLUDE`, `ENV_BUILD_EXCLUDE`, `ENV_BUILD_CONSTRAINT` | Console, batch 2 | Next submission |
| `ENV_BUILD_GPUS`, `ENV_BUILD_CPUS`, `ENV_BUILD_PARTITION`, `ENV_BUILD_APPTAINER`, `ENV_LINK_MODE` | Console, batch 3 | Next environment build |
| `PARTITION`, `PARTITIONS`, `PARTITION_<KEY>_*`, `CPU_PARTITION`, `CPU_ONLY_ON_GPU_PARTITION`, `TIME` | Console, batch 3 | Next admission |
| `CPUS_PER_NODE`, `MEMORY_PER_GPU`, `MEMORY_PER_CPU`, `DISTRIBUTED_CPUS`, `MAX_GPUS`, `MAX_NODES` | Console, batch 3 | Next admission |
| `GPU_TYPES`, `SLURM_PROFILES` (and their `_FILE` forms, imported as content) | Console, batch 3 | Next admission |
| `INTERCONNECT_PREFLIGHT`, `INTERCONNECT_PREFLIGHT_TIMEOUT` | Console, batch 3 | Next submission |
| `NAME` | Console, batch 3 | Next render |
| `ACCOUNT`, `WORKDIR` | Console with a required reason (they change where jobs are charged and written) | Next admission |
| `OPERATOR` | Fixed at creation or import (#436) | — |
| `SSH_MODE`, `SSH_USER`, `LOGIN_NODES` | Startup-only for SSH-mode Platforms: trust boundary. Not in the document; refused if present. Shown read-only from env or file; login nodes and host-key pins keep their `nest-db platform` path | — |
| `transport`, agent enrolment and the other fields #436 adds | Owned by #436's Platform schema and its rules | — |

Each attempt already pins the Platform document version (#436), so a later edit
never changes how a past run is described or retried.

## 4. Change, validation, audit and reload

### Who can change what

- **Platform admins only**, from a browser session, checked in the same transaction
  as the write (`platform_admin_required`, `browser_only`), as for other privileged
  routes. Console writes keep the existing CSRF protection and are refused for a
  revoked or expired session. No setting is Project-scoped; Project Owners and
  Admins keep their existing Project limits and nothing else.
- **Export is admin-only.** An export holds operator metadata (operator labels,
  Slurm accounts, work directories), so only platform admins may export or diff,
  and each export is audited as `settings.exported`.
- **Recovery path (proposed, not shipped):** `nest-db settings show|import|set|revert|release` for when no
  admin can sign in. It writes the same versions and audit events with today's
  `--operator` and `--reason`, which are self-asserted (see #213). Until it ships
  there is no command to release a scope; going back after an import means
  restoring a backup taken before it.
- **Reason.** Optional by default, required for changes that widen what jobs may do
  or where they run: raising a deployment limit, changing `ACCOUNT` or `WORKDIR`,
  importing, releasing a scope and reverting. This follows the high-risk principle
  proposed in #213 and moves with it.

### Validation

- A Platform document is validated by building a `PlatformProfile` from it with the
  same code as `_profile` in `config.py` (#436). The deployment document is
  translated into its `NEST_*` mapping, as `nest.config_file` does for the file,
  and checked by the same loaders, including cross-checks such as an env-build
  partition that must exist, the Slurm hostlist syntax of excludes and the install
  ref pattern (`main` or `vX.Y.Z[aN|bN|rcN]`).
- Console connection values also pass the hosted-session binding checks
  (`hosted_session_refusal`): the Console never shows an install command that points
  at a plaintext public address or mixes the hosted profile with a different
  Controller.
- **Install ref not ahead of the deploy.** A stored `console.install_ref` is
  refused when it names a release newer than the running Controller's version, on
  write and on load. The rule "move it with the Release Deploy, never before" thus
  holds on the DB path too. Left unset, the ref keeps following the image (#426).
- **Display only.** The `console.*` settings change what the Connect panel shows,
  nothing else. They cannot turn on the hosted default (H09), approve a pilot User or
  change hosted pilot eligibility; those keep their own gates and storage.
- The document must match its [schema](#document-schema) (positive allowlist).
  Invalid values are refused **before** anything is stored, with the same messages
  as at startup.

### Audit

- `settings.changed` (deployment scope) and `platform.changed` (Platform scope, as
  extended by #436) carry the scope, the new version and each changed field with
  its old and new value. No setting in the database is a secret, so values can be
  recorded. `audit.redact_details` still applies.
- `settings.imported`, `settings.released`, `settings.reverted` and
  `settings.exported` record scope transitions and exports. A refused Console action is `admin.settings.*` with `denied`, as
  today.

### Reload

As #436 describes for Platforms: admission reads the current version of each scope
it uses inside its transaction, so admission is always exact; each replica refreshes
its in-memory copy on `NOTIFY nest_config_changed` and on a periodic check, so
Console renders converge within seconds. The attempt pins the Platform document
version and the deployment version it was admitted under.

## 5. Preventing drift between deployments

Main and Release keep separate databases; the design does not share settings
between them. It makes a difference visible and cheap to remove:

1. **Export.** `nest-controller settings export` (and a Console button) writes the
   effective non-secret settings of every scope as a `nest.toml`-shaped document,
   with each scope's source and version. The same shape as the bootstrap file means
   an export can also be put back into `nest.toml` (see [Rollback](#7-rollback)).
2. **Diff.** `nest-controller settings diff --against <export>` and a Console view
   list each key that differs, is missing or is extra, per scope. Platforms are
   matched by slug and operator label, never by UUID, since UUIDs differ between
   deployments. Keys that are meant to differ (`console.controller_address`,
   `console.install_ref`) are marked as such rather than hidden.
3. **Import from another deployment.** A platform admin uploads an export, reviews
   the field-by-field diff, and writes it as a new version of each chosen scope.
   Nothing is written without review.
4. **Release checklist.** Before promoting, the operator diffs Release against
   Main's export; an unexplained difference blocks the promotion. In the v0.1.0b1
   case this would have listed `worker_exclude` and `env_build_exclude` as missing
   on Release before the first remote call. The checklist also confirms that
   Release's install ref is either unset (following the image) or equals the release
   being deployed.
5. **New settings are visible.** A field added by a release is absent from every
   stored document, so it takes its built-in default with the source `default`. The
   Console marks it "not set (default)" on every scope, and the diff lists it, so an
   operator sees it instead of it changing behavior unnoticed.

## 6. Migration from env and file

1. **Read-only view.** The Console shows every setting's effective value and source,
   from the same code as `config show`. Nothing moves yet. This alone shows Main and
   Release drift.
2. **Import per scope.** A platform admin imports the deployment scope, or one
   Platform (#436), from the Console. Version 1 holds the runtime fields that env or
   file set explicitly (not built-in defaults, see [Document schema](#document-schema)).
   The forward guard entry is written in the same transaction (see
   [Rollback](#7-rollback)). Nothing else changes at that moment.
3. **Transition.** For an imported scope, env and file values are ignored with a
   drift warning at startup, never a value. Operators then remove those keys from
   the deployment at their pace. `config check` reports which env and file keys are
   now ignored, so the cleanup can be checked before a restart.

   **Imported SSH-mode Platforms keep a partial env form.** Their SSH fields stay
   env-owned, so the Platform stays listed in env, but today's loader requires
   `ACCOUNT` and `WORKDIR` there. The marker `NEST_PLATFORM_<ID>_SOURCE=database`
   (`source = "database"` in `[[platforms]]`) declares that the database holds the
   Platform's runtime fields. It is the env-side counterpart of #436's
   `hpc_platforms.source = env_imported`. The marker is valid only for a Platform
   whose catalog row has that source; any other source is a startup error:
   - The env loader then requires only the startup fields (`SSH_MODE`, `SSH_USER`,
     `LOGIN_NODES`, `OPERATOR`) and **refuses** runtime fields for that Platform,
     so no permanent drift is left in env.
   - The marker requires `NEST_DATABASE_URL`. The Platform's profile is completed
     from its current database version before the Controller serves. A missing or
     invalid document fails closed for that Platform (`config_invalid`), and the
     other Platforms are not affected.
   - Without the marker, the env keys remain allowed but ignored, with the drift
     warning, as the transition state. Release (see [Rollback](#7-rollback)) needs
     the marker removed and the runtime keys restored in env; until then each
     replica reports the Platform as not staged.
4. **Startup-only settings** stay in env or `nest.toml` permanently.
5. **Operator tooling reads effective values.** For an imported scope,
   `nest-deploy-doctor` (today `_platform_targets` reads `NEST_PLATFORM_*_ACCOUNT`,
   `WORKDIR` and `LOGIN_NODES` from container env), `config check` and `config
   show` take each field from its effective source, the database for runtime fields
   and env or file for the rest. They report each env or file key that is now
   ignored. The env templates (`deploy/environments/*.env.example`) stop describing
   imported settings, such as the install ref, as redeploy changes. This ships
   before any batch that moves `ACCOUNT` or `WORKDIR`.

## 7. Rollback

- **One change:** revert writes version `n+1` with the content of an earlier version.
  Audited; the old version stays.
- **A scope back to env: Release.** Release returns a scope's runtime fields to env
  and file ownership. It must not change any effective value, so it is checked, not
  trusted:
  1. **Stage.** The operator puts the scope's values into `nest.toml` or env, from
     the export, and restarts the replicas. The database still owns the scope, so
     nothing changes yet. Each replica computes the drift between its env and file
     values and the current version, field by field, as it already does for the
     drift warning. It records a **staging report** per scope: the document version
     and schema version it compared against, the digest of its own bootstrap values
     for the scope's runtime fields, the drifted field names (never values) and the
     time.
  2. **Release** takes the expected version and runs in one transaction under the
     scope's lock. It is refused unless all of these hold:
     - the current version still equals the expected one;
     - **every live replica** (every replica holding a current lease) has a report
       that names exactly that version and schema, is newer than both the version
       and the replica's own start, is within the freshness window, and reports no
       drift;
     - all those reports carry the same bootstrap digest.

     A report from version `n` never authorizes the release of `n+1`. Fields set in
     the document but unset in env count as drift: a missing deployment limit would
     mean no limit and widen admission. A concurrent edit or import fails with
     `version_conflict`. Admission and replica start read the scope's ownership under
     the same lock, so neither runs halfway through a release.
  3. On success, the scope is env-owned from the next read, and admission sees the
     same values. The release records the agreed bootstrap digest. Audited as
     `settings.released`.
  4. **Checked per admission, not per start.** For a released scope, every
     admission compares the replica's own bootstrap digest with the recorded one
     inside its transaction (one column read). It also requires the replica to hold
     a current lease. On a mismatch, or without a current lease, admission for that
     scope is refused (`config_invalid`, with the differing fields named in the log
     and the Console). This covers a replica that starts later with stale env, one
     that was offline during the release, and one whose lease lapsed during the
     release (a database blip, a long pause, a partition) and reconnects without
     restarting. Admission resumes once its env matches. A deliberate env change after
     release is accepted by a platform admin, who records the new digest (audited as
     `settings.bootstrap_accepted`). Scopes that were never imported are unaffected
     and behave as today.

  `config check --file` runs the same comparison against a candidate file before the
  restart, so drift is found before step 2.

  **Not releasable:** a scope with no env representation. A Console-created Platform
  (`source = console`, such as an agent-mode Platform) and any Platform whose
  `transport` is `agent` or that has a live `agent` attempt are refused; #436's
  transport rules and flip-back apply to them unchanged. Their rollback is revert or
  disable.
- **Controller rollback: forward guard.** An older Controller does not know DB-backed
  settings and would silently fall back to env. #436's forward guard (Phase 2b,
  `controller_requirements`) prevents that:
  - The guard must be in a **deployed** release before the first import. Import is
    refused while the guard table is absent.
  - The first import writes the entry `config_db_settings` in the same transaction,
    and each schema bump writes `config_schema_<scope>_vN` when its first document is
    stored. A Controller that does not know an entry refuses to start.
  - Batch 1 has no command to release a scope. Importing the deployment `console`
    section fences every earlier Controller release: after the import, every
    earlier release refuses to start on this database, and going back then means
    restoring a backup taken before the import, so take a backup first. A future
    recovery command would remove `config_db_settings` only when no scope is
    DB-owned, so every scope must be released first.
  - **Below the guard release** (a Controller that predates `controller_requirements`)
    a downgrade is unsupported while any entry exists. Release every scope, remove
    the entries, then downgrade; that Controller reads env and file, which the
    release check has shown to be equal.
- New tables and columns are additive; no migration rewrites existing rows.

## 8. Threat model summary

| Threat | Mitigation |
| --- | --- |
| A compromised or careless platform admin changes a setting to harm users (wrong install ref or Controller address in the Console, an exclude list that drops all nodes) | Platform admins are already trusted with Platforms, limits and grants. Every change is validated, versioned, attributed and revertible in one step. Console connection values pass the hosted-session checks, so a plaintext public address or a mixed profile is refused. |
| A secret leaks through the database, API or audit | No secret field exists in any document; secret keys and `*_FILE` paths are refused at write time. The API returns only what is stored. |
| Privilege widening through settings | Startup-only covers the network, TLS, sign-in, SSH identity, login nodes and execution authority. Slurm's account, QoS and partition limits stay the final authority, as today. |
| Database write access bypasses the Console | The Console path audits every write; the insert trigger enforces immutability, version numbering and forward-guard requirements, and documents are validated again on load. The trigger does not write the security audit log yet, so a direct SQL write leaves no audit row. An invalid current version fails closed: admission for that scope is refused with `config_invalid` and an alert, never served from an earlier or cached version. |
| Self-asserted operator name on the `nest-db` path | Recorded as declared, as today; #213 proposes authenticated operator identity. |
| An older Controller ignores DB settings after a rollback | Forward guard (#436 Phase 2b). |

## 9. Phases and follow-up issues

Depends on #436 Phase 2b (forward guard) and the Phase 3 storage. In priority order,
one issue each, filed after this design is accepted (#428 is Wave 2 for the next
version). Items 1 and 3 (batch 1) are implemented; the others remain proposals:

1. **Shared versions table, schema and deployment scope.** The `config_versions`
   change to #436, the versioned allowlist schemas with upgrade functions, the
   read-only Console view of effective values and sources, `config show` source
   `database`, and the replica drift heartbeat. *(Implemented.)*
2. **Operator tooling on effective values:** deploy-doctor, `config check` and
   `config show` read imported scopes from the database and flag ignored env keys;
   env templates updated. Before batches 2 and 3.
3. **Console connection display editable** (batch 1): import of the deployment
   scope, the four `console.*` settings, `settings.changed` audit. *(Implemented.)*
4. **Platform excludes editable** (batch 2): `WORKER_EXCLUDE`, `ENV_BUILD_EXCLUDE`,
   `ENV_BUILD_CONSTRAINT` in the Platform document. Needs #436 Phase 3 Import.
5. **Export, diff and import**, and the release checklist step.
6. **Remaining Slurm placement fields** (batch 3).
7. **Deployment limits** in the admission read (batch 3).
8. **Hosted pilot approvals Console view** (batch 4; storage unchanged).
9. **`nest-db settings` recovery commands (proposed, not shipped).**

### Acceptance tests (for the implementation issues)

- **Allowlist:** a startup-only field (top-level and nested), an unknown field, a
  secret key and a `*_FILE` path are each refused on write, import, revert,
  cross-deployment import and load, with the field named and no value echoed.
- **Old documents:** a `v1` document loads through the upgrade function under a `v2`
  Controller with the same effective values; a new field reports source `default`;
  a document newer than the Controller is refused.
- **Invalid stored config:** a current version edited in SQL to an invalid value
  makes admission refuse with `config_invalid`, not use a previous version. A stored
  `console.*` value made invalid by an env change (sign-in origin, build channel) is
  caught at the next load and at startup, and `config check` names it.
- **Database down:** with an imported scope and the database unreachable at startup,
  the Controller does not serve and does not fall back to env.
- **Install ref:** a ref newer than the running version is refused on write and on
  load; unset follows the image.
- **Stale staging report:** a no-drift report for version `n` does not authorize
  releasing `n+1`; a report older than the replica's start or the freshness window
  does not count; two replicas with different bootstrap digests block the release.
- **Joining replica:** a replica that comes back after a release with stale env
  refuses admission for that scope until its digest matches or an admin accepts it.
- **Lapsed lease:** a replica with stale env that loses its lease during a release
  and reconnects without restarting refuses admission for that scope; a replica
  with no current lease refuses admission for every released scope.
- **Safety fields:** a document missing a deployment limit or `MAX_GPUS` is refused
  on write and fails closed on load; an imported unset env limit is stored as
  `unlimited`; an upgrade across a schema version whose built-in default for a
  safety field changed keeps the old effective value.
- **Partial env form:** an imported SSH-mode Platform with only its SSH keys and
  the `SOURCE=database` marker in env starts and admits with the database's
  `ACCOUNT` and `WORKDIR`; with a runtime key next to the marker, or with the marker
  and no database URL, startup is refused; with a missing document, only that
  Platform's admission fails closed.
- **Tooling:** after import, deploy-doctor probes the database's `ACCOUNT` and
  `WORKDIR`, not stale env values, and lists the ignored env keys.
- **Concurrency:** two edits on the same version, and a release racing an edit or an
  import, leave exactly one winner and one `version_conflict`.
- **Stale env:** release is refused while any replica reports drift, including a
  limit set in the document but unset in env; it succeeds once staged values match,
  with no change to admission results.
- **Not releasable:** release of a Console-created or agent-transport Platform is
  refused.
- **Guard:** import is refused without the guard; a Controller missing an entry
  refuses to start; the entry cannot be removed while a scope is DB-owned.

## 10. Open questions

1. **Operator identity (#213).** The `nest-db` recovery path records a self-asserted
   operator, like every other `nest-db` change. Should DB-backed settings wait for
   authenticated operator identity, or ship with today's model?
2. **Admission policy.** Should `NEST_ADMISSION_POLICY` become tunable? Its `slurm`
   policy refuses explicit compute limits, so it would have to move together with
   the deployment limits.
3. **Timeouts.** Are `NEST_RESULT_TIMEOUT` and the pending timeouts worth moving
   (pinned per attempt), or should they stay startup-only?
4. **Log level.** A temporary, auto-expiring log-level change from the Console would
   help incident response. In scope, or separate?
5. **Deployment scope granularity.** One deployment document, or one per section
   (`console`, `limits`) so they can be imported separately?
6. **Required match before promotion.** Should the release checklist only require a
   reviewed diff, or should the Release Controller refuse to report ready while it
   differs from a pinned reference export?
7. **Console-edited SSH fields.** Should `SSH_USER` and `LOGIN_NODES` ever be
   Console-tunable for SSH-mode Platforms, or stay on the `nest-db` path until Mode A
   is retired (#436 Phase 8)?
