# Design: runtime settings in the database

> [!WARNING]
> **Design proposal; nothing on this page is implemented.** It covers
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
   Its table is more precise: the database replaces env and file for a scope once
   that scope is imported, and not key by key. The lead-in would say that, so the
   two pages read the same.

If #436 merges first with its current names, the first implementation issue here
renames them in the same migration that adds the deployment scope; no data exists
yet at that point.

### Precedence

[#436's precedence table](https://github.com/cerulean-works/nest/pull/436) is the
rule; this page does not redefine it. Read "Platform" there as "scope". In short:

- A scope that was never imported is owned by env and file (default < file < env,
  as [today](controller-config-file#precedence)). The Console shows it read-only,
  "set by the operator's environment", with each value's source.
- **Import** copies the effective values into version 1 and makes the database the
  source of truth for every key in that scope. Env and file values for those keys
  are then ignored; the Controller logs a warning naming each drifted key, never a
  value. The Console shows the drift.
- With no database (local Controller), env and file are the only sources.

The unit is the whole scope, not a key. Per-key ownership would let a document be
half env and half database, which is hard to review, export and roll back, and is
not what #436 does.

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
| `SSH_MODE`, `SSH_USER`, `LOGIN_NODES` | Startup-only for SSH-mode Platforms: trust boundary. Imported read-only; login nodes and host-key pins keep their `nest-db platform` path | — |

Each attempt already pins the Platform document version (#436), so a later edit
never changes how a past run is described or retried.

## 4. Change, validation, audit and reload

### Who can change what

- **Platform admins only**, from a browser session, checked in the same transaction
  as the write (`platform_admin_required`, `browser_only`), as for other privileged
  routes. No setting is Project-scoped; Project Owners and Admins keep their
  existing Project limits and nothing else.
- **Recovery path:** `nest-db settings show|import|set|revert|release` for when no
  admin can sign in. It writes the same versions and audit events with today's
  `--operator` and `--reason`, which are self-asserted (see #213).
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
- A document with a key in `SECRET_SETTINGS`, a `*_FILE` path or an unknown key is
  refused. Invalid values are refused **before** anything is stored, with the same
  messages as at startup.

### Audit

- `settings.changed` (deployment scope) and `platform.changed` (Platform scope, as
  extended by #436) carry the scope, the new version and each changed field with
  its old and new value. No setting in the database is a secret, so values can be
  recorded. `audit.redact_details` still applies.
- `settings.imported`, `settings.released` and `settings.reverted` record scope
  transitions. A refused Console action is `admin.settings.*` with `denied`, as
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
   on Release before the first remote call.
5. **New settings are visible.** A new Platform field added by a release shows as
   "not set" on every Platform in the Console, and in the diff, instead of silently
   taking its default.

## 6. Migration from env and file

1. **Read-only view.** The Console shows every setting's effective value and source,
   from the same code as `config show`. Nothing moves yet. This alone shows Main and
   Release drift.
2. **Import per scope.** A platform admin imports the deployment scope, or one
   Platform (#436), from the Console. Version 1 is the current effective value of
   every key in the scope. Nothing else changes at that moment.
3. **Transition.** For an imported scope, env and file values are ignored with a
   drift warning at startup, never a value. Operators then remove those keys from
   the deployment at their pace. `config check` reports which env and file keys are
   now ignored, so the cleanup can be checked before a restart.
4. **Startup-only settings** stay in env or `nest.toml` permanently.

## 7. Rollback

- **One change:** revert writes version `n+1` with the content of an earlier version.
  Audited; the old version stays.
- **A scope back to env:** **Release** returns a scope to env and file ownership.
  The Controller uses env and file again from the next reload; the export of the
  last version is offered first, so its values can be put into `nest.toml`.
  Audited as `settings.released`.
- **Controller rollback:** an older Controller does not know DB-backed settings and
  would silently fall back to env. #436's forward guard (Phase 2b,
  `controller_requirements`) prevents that: the first import adds the entry
  `config_db_settings`, and a Controller that does not know it refuses to start.
  Rolling back further means exporting, releasing every scope and removing the entry
  with `nest-db`.
- New tables and columns are additive; no migration rewrites existing rows.

## 8. Threat model summary

| Threat | Mitigation |
| --- | --- |
| A compromised or careless platform admin changes a setting to harm users (wrong install ref or Controller address in the Console, an exclude list that drops all nodes) | Platform admins are already trusted with Platforms, limits and grants. Every change is validated, versioned, attributed and revertible in one step. Console connection values pass the hosted-session checks, so a plaintext public address or a mixed profile is refused. |
| A secret leaks through the database, API or audit | No secret field exists in any document; secret keys and `*_FILE` paths are refused at write time. The API returns only what is stored. |
| Privilege widening through settings | Startup-only covers the network, TLS, sign-in, SSH identity, login nodes and execution authority. Slurm's account, QoS and partition limits stay the final authority, as today. |
| Database write access bypasses the Console | Same as today's catalog: triggers audit every write whoever makes it, and documents are validated again on load; an invalid stored version is refused and the previous valid one is kept, with an alert. |
| Self-asserted operator name on the `nest-db` path | Recorded as declared, as today; #213 proposes authenticated operator identity. |
| An older Controller ignores DB settings after a rollback | Forward guard (#436 Phase 2b). |

## 9. Phases and follow-up issues

Depends on #436 Phase 2b (forward guard) and the Phase 3 storage. In priority order,
one issue each, filed after this design is accepted and the feature freeze lifts:

1. **Shared versions table and deployment scope.** The `config_versions` change to
   #436, the read-only Console view of effective values and sources, and `config
   show` source `database`.
2. **Console connection display editable** (batch 1): import of the deployment
   scope, the four `console.*` settings, `settings.changed` audit.
3. **Platform excludes editable** (batch 2): `WORKER_EXCLUDE`, `ENV_BUILD_EXCLUDE`,
   `ENV_BUILD_CONSTRAINT` in the Platform document. Needs #436 Phase 3 Import.
4. **Export, diff and import**, and the release checklist step.
5. **Remaining Slurm placement fields** (batch 3).
6. **Deployment limits** in the admission read (batch 3).
7. **Hosted pilot approvals Console view** (batch 4; storage unchanged).
8. **`nest-db settings` recovery commands.**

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
