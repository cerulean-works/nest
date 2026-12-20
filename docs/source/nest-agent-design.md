# Design: Nest Agent, run archive and Platform onboarding

> [!WARNING]
> **Design proposal; nothing on this page is implemented.** It covers
> [#431](https://github.com/cerulean-works/nest/issues/431) (Nest Agent replaces
> Mode A), [#392](https://github.com/cerulean-works/nest/issues/392) (permanent run
> archive, cluster as scratch), Phase 3 of
> [#435](https://github.com/cerulean-works/nest/issues/435) (staging for Platforms
> whose compute nodes have no network) and Platform onboarding without a redeploy.
> It aligns with [#428](https://github.com/cerulean-works/nest/issues/428)
> (runtime settings in the database). Implementation follows in separate issues,
> phase by phase (see [Phases](#phases)).

This page is for maintainers and reviewers. It describes how Nest drops the
Controller-owned SSH path (Mode A) and its Tailscale route, how logs and run
artefacts are kept off the cluster, and how a platform admin adds a Platform from
the Console with no Controller restart. Every host, account and path below is a
placeholder.

## Summary

| Today | With this design |
| --- | --- |
| The Controller runs `sbatch`, `squeue`, `sacct`, `scancel` and file reads over its own SSH identity, usually through a Tailscale sidecar ([SSH modes](configuration#ssh-modes)). | A **Nest Agent** on the login node dials **out** to the Controller over verified TLS and runs a closed set of typed operations. No inbound SSH, no Tailnet. |
| Nest keeps no copy of a log; the Console reads it from the cluster ([log retention](console-executions#for-operators-log-retention)). Nothing is ever deleted; `NEST_RETENTION_DAYS` is reserved. | Logs, results and staged outputs go to one **run archive** in object storage, verified by size and sha256. The cluster is scratch: a file is swept only after its archived copy is verified. |
| Platforms come from `NEST_PLATFORMS` / `NEST_PLATFORM_<ID>_*`, read at startup. A new Platform means an env edit and a redeploy. | A platform admin creates a Platform in the Console. It is stored, validated, versioned and audited in the database. An agent enrols with a one-time token. The Platform is usable at once. |

## Terms

- **Platform ID**: the immutable slug (`[a-z][a-z0-9_]{0,31}`, the `<ID>` in
  `NEST_PLATFORM_<ID>_*`), together with the catalog's immutable UUID
  (`hpc_platforms.id`). Neither ever changes or is reused ([Platforms](platforms)).
- **Operator label**: `NEST_PLATFORM_<ID>_OPERATOR`. Today `sync_platforms` refuses
  to start the Controller when a recorded Platform is given a different label
  (`PlatformIdentityError`). This design keeps that rule for every source.
- **Execution authority** (`controller_owned`, `user_owned`) says *whose* UNIX
  identity runs a job ([HPC access](hpc-access)). **Transport** says *how* the
  Controller reaches the Platform. This design adds the transport `agent` next to
  `ssh`; it does not change what an authority means.
- **Platform agent**: an agent enrolled by a platform admin for a Platform. It runs
  under the Platform's operator-approved service account and serves
  `controller_owned` attempts. It is the direct replacement for Mode A.
- **User agent**: an agent enrolled by a Nest User for their own verified HPC
  binding. It serves `user_owned` attempts. It comes later (Phase 7) and reuses the
  same protocol.

## 1. Nest Agent

### Where it runs

```text
 SDK / CLI / Console                      HPC site (placeholder: login.example.org)
        |                                  +-----------------------------------+
        | gRPC/TLS (existing)              | login node                        |
        v                                  |  nest agent (systemd --user,      |
 +--------------+   gRPC/TLS :443, dialled |   UNIX user svc-nest)             |
 |  Controller  |<-------------------------|   - sbatch / squeue / sacct /     |
 |  + Postgres  |   OUT by the agent       |     scancel                       |
 +--------------+                          |   - tails logs, uploads archive   |
        |                                  |   - local journal (0600)          |
        | S3 API (Controller creds)        +-----------------|-----------------+
        v                                                    | shared FS
 +--------------+   presigned PUT (optional, Phase 4b)       v
 | object store |<------------------------------- <workdir>/jobs, releases,
 +--------------+                                   environments (scratch)
```

- A long-running process under one UNIX account on a login node, started with
  `nest agent start` (Linux `systemd --user` first; linger is checked, never
  enabled automatically). The lifecycle CLI (`start`, `stop`, `restart`, `status`,
  `logs`) follows the Design Doc §7 "Agent daemon lifecycle".
- It needs **outbound** TCP 443 to the Controller's public gRPC gateway with
  verified TLS, and nothing inbound. The Controller needs no route to the site, so
  the Tailscale sidecar is no longer needed for the HPC path.
- It is part of the `cerulean-nest` package (`nest agent ...`). No root, no
  container runtime of its own.
- Whether a site allows this (persistent user processes on login nodes, outbound
  HTTPS, daemon policy) is checked first, in Phase 0, and recorded without infra
  identifiers.

### Protocol

A new gRPC service on the existing listener, separate from `ExecutionService`:

| RPC | Purpose |
| --- | --- |
| `Enroll(EnrollRequest) → EnrollResponse` | Redeem a one-time token, register the agent's public key. Unary, unauthenticated except by the token. |
| `Connect(stream AgentMessage) ↔ stream ControllerMessage` | The control session: hello and version negotiation, proof of possession, heartbeats, commands and their results, log chunks with acknowledgements. |
| `PutArtifact(stream ArtifactChunk) → ArtifactReceipt` | Upload a result or staged output through the Controller when direct upload to the store is not used. |

The Controller sends **typed commands** from a closed enum. Each carries a
command ID, the attempt it is for, an idempotency key and an expiry:

| Command | Agent action |
| --- | --- |
| `EnsureBundle` | Fetch the worker bundle by ID from the Controller, verify its `SHA256SUMS`, install it under `releases/` with today's lock-and-rename. |
| `PrepareEnvironment` | Submit the environment build job for a lock hash, as the Controller does today. |
| `StageAttempt` | Create `jobs/<execution>/attempts/<n>/`, fetch `input.pkl` and the source archive by digest, verify them. |
| `Submit` | Render the batch script from the agent's own versioned template and the structured job spec, then `sbatch` with `--comment=nest-attempt:<execution>:<n>`. |
| `Cancel` | `scancel` the exact recorded job ID. |
| `Reconcile` | Look for an attempt's job in `sacct` by its comment, as `SubmissionReconciler` does. |
| `Sweep` | Delete named scratch classes of named attempts (see [Sweep](#sweep-and-environment-gc)). |
| `Stop`, `Suspend`, `Resume` | Lifecycle, as in the Design Doc §7. |

What the agent never does: run a string from the Controller in a shell, accept a
path, host or `sbatch` option that is not derived from attempt IDs and the
Platform's validated config, open a network connection on behalf of a job, or read
outside its work directory. Every path is computed on the agent from IDs; the
agent refuses symlinks, as `_read_window` does today. The Controller can therefore
not use an agent as a generic remote shell, and a malformed command is refused and
audited.

The agent **pushes** state: it polls `squeue`/`sacct` for its live attempts and
sends transitions, the job ID, exit code and accounting. The Controller settles an
attempt on that evidence with today's rules: a Slurm `UNKNOWN` never settles, and a
reservation is released only on proof.

### Identity and authentication

1. **Enrolment.** The agent generates an Ed25519 key pair locally (private key
   `0600` in its state directory, never sent). `Enroll` sends the token, the public
   key and **self-reported** facts: UNIX user and UID, host name, Slurm version,
   agent version. The Controller burns the token in the same transaction and
   records the agent as `pending_approval`.
2. **Approval.** A platform admin sees the reported facts in the Console and
   approves (or rejects) the agent. Approval binds `agent_id → platform_id` (UUID)
   and pins the approved UNIX user and UID. A token alone never activates an
   agent, so a stolen token yields at most a pending row an admin rejects.
3. **Session.** `Connect` opens with a Controller nonce; the agent signs it with
   its key; the Controller checks the key against the active agent row and
   returns a session generation. Each reconnect signs a fresh nonce. No bearer
   secret lives on disk except the private key.
4. **Fencing.** One active session per agent. A new session bumps the generation;
   results or chunks tagged with an older generation are refused.
5. **Rotation.** `nest agent rotate-key` sends a new public key signed by the old
   one; the Controller records the next key version. Revocation (below) is
   immediate and needs no agent cooperation.

The agent's reported UNIX identity is a claim. For a platform agent, the admin's
approval against the Platform's documented service account is the evidence, as
today's Mode A trusts the operator's SSH config. For user agents (Phase 7), the
User's verified HPC binding ([HPC access](hpc-access#hpc-account-bindings)) must
match, and a mismatch is refused.

### Execution path and existing guarantees

```text
admission (DB txn) ── pins platform_config_version, transport=agent, agent_id
   │
   ├─ agent offline / suspended ─► refused: agent_unavailable (UNAVAILABLE), nothing reserved
   │
   ▼
StageAttempt ─► result ok
   │
pass_sbatch_fence (row lock, as today) ─► send Submit(idempotency = attempt)
   │
   ├─ SubmitResult(job_id)           ─► attempt submitted
   ├─ SubmitResult(error, no sbatch) ─► failed, reservation released (fence proof)
   └─ stream lost / no reply         ─► unknown, reservation kept
                                        on reconnect: agent replays journal,
                                        else Reconcile by comment, else operator
```

- **sbatch fence.** The fence is passed in the Controller before `Submit` leaves.
  The agent writes `attempt → submitting` to its local journal before running
  `sbatch`, then `attempt → job_id` after. A repeated `Submit` for a journalled
  attempt returns the recorded job ID or `unknown`; it never runs `sbatch` twice.
- **Restart recovery.** Controller restart: `RegistryAdmission.recover` is
  unchanged; attempts past the fence become `unknown` and are resolved by the
  agent's journal replay on its next `Connect`, then by `Reconcile`. Agent restart:
  the journal survives; live attempts resume polling.
- **Offline agent.** New submissions to its Platform are refused at once with
  `agent_unavailable`; Nest does not queue them, and never falls back to SSH or
  another agent. Live jobs keep running on Slurm. Their status is shown as stale
  with "last seen" until the agent reconnects. Cancellation requests are recorded
  and delivered on reconnect, as pending cancellations are re-signalled today.
- **Limits.** Admission limits, Platform ceilings and Project grants apply before
  dispatch, exactly as now. Slurm stays the final authority.

### Log persistence (required to ship the agent)

The #431 requirement, served by the [run archive](#2-one-storage-and-retention-model):

1. **Stream, not read on demand.** The agent tails `user.out` (per rank), the
   worker log and the build log, and sends chunks on `Connect`:
   `(execution, attempt, stream, rank, offset, bytes, sha256)`.
2. **Acknowledged offsets.** The Controller writes chunks into archive segments,
   records each segment, and acknowledges the offset. The agent persists the last
   acknowledged offset per file. After a disconnect it resumes from there and
   backfills. Nothing depends on the agent being online once data is acknowledged.
3. **Bounded.** A per-attempt, per-stream cap (operator setting, default proposed
   256 MiB). Past it the agent keeps the head and a rolling tail, and the archive
   records a truncation marker with the number of bytes dropped.
4. **Integrity.** The attempt pins `agent_id`. The Controller accepts chunks only
   from that agent's current session generation, for attempts it dispatched,
   with contiguous offsets and matching hashes.
5. **Visible state.** Each stream has a `log_state`: `live`, `complete`, or
   `incomplete` with a reason (`agent_offline`, `truncated`, `upload_failed`,
   `agent_revoked`, `file_missing`). The run page shows it, e.g. "Log incomplete:
   the Platform agent has been offline since 14:02; it will resume when the agent
   reconnects."
6. **Reads.** `GetExecutionLog` and the Console's `/logs` and `/build-log` keep
   today's access rules: the submitter, Project roles, the narrowed admin
   worker/build-log access, and support access ([#335](https://github.com/cerulean-works/nest/issues/335)).
   Each read is audited as `run.read`, with a new detail `source: archive | cluster | excerpt`.
7. **Mode A** keeps today's read-through until it is retired, and gains
   archive-on-terminal from Phase 1.

### Upgrades and versioning

- The agent sends `agent_version` and `agent_protocol` in its hello. The
  Controller accepts a range `[min, max]` and answers `upgrade_required` outside
  it. The worker protocol (`outcome.WORKER_PROTOCOL`, pinned per attempt) is
  separate and unchanged: the agent only renders and submits the script for the
  worker bundle the Controller names.
- The Controller publishes the **recommended agent version** (from the Release's
  install ref) in the Console. `nest agent upgrade` installs it with `uv` and
  restarts the service. Automatic self-upgrade is off by default (site policy);
  if enabled later it must verify the package against the Release's published
  digests.
- Protocol changes are additive (new fields and commands), like the existing
  Protobuf rule. A command the agent does not know is refused with
  `unsupported_command`, never guessed.

### Failure modes

| Failure | Behaviour |
| --- | --- |
| Agent down or network lost | New submissions refused (`agent_unavailable`); live jobs continue; status stale; logs backfilled on reconnect; Console and monitoring ([#114](https://github.com/cerulean-works/nest/issues/114)) alert after a grace period. |
| Lost reply after `Submit` | Attempt `unknown`, reservation kept, journal replay then `Reconcile`. |
| Two agent processes for one enrolment (shared home on two login nodes) | Session generation fencing: the older session is closed; host pinning via `ConditionHost`. |
| Login node reboot, linger off | Agent stays down; Console shows offline; owner is told to enable linger with site approval. |
| Site kills the process | Same as down. The agent never evades site limits. |
| Controller rollback to a version without agent support | Agent gets `UNIMPLEMENTED`, retries with backoff; agent-transport attempts stay `unknown` until a capable Controller returns, then reconcile. See [Rollback](#rollback). |
| Object store unavailable | Chunks buffer on the cluster (they are the files themselves); offsets stay unacknowledged; nothing is swept; `upload_failed` alert after retry budget. |

## 2. One storage and retention model

Agent log persistence (#431), the off-cluster copy and retention (#392) and staged
outputs (#435) are one model. Every file a run produces has exactly one **class**,
and each class has one rule:

| Class | Examples | Where | Kept | Deleted when |
| --- | --- | --- | --- | --- |
| **Record** | Run record, state, timestamps, submitter, resources, exit code, Slurm accounting, audit trail, build `log_tail` | PostgreSQL | Forever | Never (a purge is a separate decision) |
| **Excerpt** | Head and tail of each log stream, 64 KiB each, secrets masked | PostgreSQL | Forever | Never |
| **Archive** | `user.out` per rank, worker log, build log, `output.pkl`, staged outputs | Object storage, encrypted at rest | Forever (maintainer decision on #392) | Never by Nest; see [open question 3](#7-open-questions) |
| **Scratch** | `input.pkl`, source archive, cluster copies of archive-class files | `<workdir>` on the cluster | Until safe | Inputs: attempt terminal. Archive-class copies: `NEST_RETENTION_DAYS` after the attempt ended **and** archive verified. |
| **Cache** | Environments, runtimes, staged inputs, wheel cache | Cluster shared storage | While useful | LRU or age under a size cap, never while a live attempt references it. A miss costs a rebuild or refetch. |

### Archive

- **Interface.** `ArchiveStore` with `put`, `get_range`, `head`, `list_prefix`. A
  local-filesystem backend for development and CI; an S3-compatible backend
  (endpoint, region, bucket, path-style, SigV4) for deployments, tested against a
  local S3-compatible server in CI. Settings live in the Controller config file
  ([#393](controller-config-file)); credentials only in env or `*_FILE`.
- **Keys.** `runs/<project>/<execution>/<attempt>/{logs/<stream>[/rank-<r>]/<offset>,result/output.pkl,outputs/<name>}`.
  IDs only, no user-supplied names in prefixes; output names are validated.
- **Index.** A `run_artifacts` table (one row per object or log segment):
  execution, attempt, class, stream, rank, offset, size, sha256, object key,
  writer (`controller` or `agent_id` plus generation), `verified_at`. Large bytes
  never go into PostgreSQL.
- **Verification.** An object is `verified` when the store's size and checksum
  match the recorded size and sha256 (S3 checksum header, or a Controller re-read
  for the local backend). Only verified objects allow a sweep.
- **Writers.** Mode A: the Controller reads the files over SSH at terminal and
  uploads them. Agent: logs stream through the Controller; results and outputs go
  through `PutArtifact`, or, if the site lets the login node reach the store
  ([open question 5](#7-open-questions)), straight to it with a presigned PUT the
  Controller issues per object (exact key, size and sha256, minutes of validity).
  The agent never holds store credentials.
- **Failures.** A failed archive is retried with backoff and alerted on
  (`archive_failed` to admins and #114). The cluster file is never deleted until
  its archive is verified.

### Reads

One resolution order for the Console log view, log downloads, `GetExecutionLog`
and `nest result`: **cluster file** (Mode A, while it exists) → **archive** →
**excerpt** (logs only). For agent Platforms the archive is the live source, since
logs stream there during the run. The run page shows where the text came from and
"Full log archived" or the `log_state` reason.

### Sweep and environment GC

- The sweep runs in the Controller's existing `RecoverySweeper` loop. It selects
  scratch files that are eligible (class rule above, attempt terminal, archive
  verified) and executes the deletion through the Platform's transport: over SSH
  for Mode A, as a `Sweep` command for an agent. A running attempt is never
  touched.
- Each batch is audited (`artifact.swept`: attempt, classes, bytes, outcome).
- Environments and runtimes record `last_used_at`; the sweep evicts by age or LRU
  under a per-Platform size cap, skipping any lock a live attempt uses. Old
  `releases/` bundles keep today's rule.
- Disk usage per class is reported to platform admins and to #114 (from #392
  Phase 1, item 5).

### Staging service (#435 Phase 3)

On a Platform whose compute nodes have no network (#435's
`COMPUTE_NETWORK = none`), the agent, which runs on a node that has network,
stages data around the job:

- **Before the job.** Declared inputs (packages, datasets, model weights; the SDK
  shape is not designed here) are fetched by the agent into the **cache** class on
  shared storage, content-addressed by sha256, from sources the Platform allows.
  The attempt waits in `staging`; the sbatch fence is passed only after staging
  succeeds. A staging failure fails the attempt before `sbatch`, with the
  reservation released.
- **After the job.** Files the function writes under
  `attempts/<n>/outputs/` and offline tracker directories are pushed by the agent
  into the **archive** class (same index, verification and sweep). Pushing tracker
  data to an external tracker service is a separate, per-Platform allowlisted
  destination.
- **Not a tunnel.** The agent does not proxy or tunnel traffic from compute nodes.
  A missing network on compute nodes is usually deliberate site policy. A proxy is
  out of scope by default; it may only be considered as a per-Platform opt-in with
  written site-operator approval, a destination allowlist and an audit record per
  connection (see [Threat model](#6-threat-model)).
- **Offline environment builds (#435 Phase 2)** would fit as one more **cache**
  entry: a per-lock wheel cache on shared storage, filled by the agent from
  `uv.lock` (hashes from the lock), consumed by an offline build job
  (`UV_OFFLINE=1`), evicted with its environment. It waits for site facts
  ([open question 9](#7-open-questions)).

## 3. Platform onboarding without a redeploy

### Flow

```text
platform admin (browser session)         Controller / DB                       login node
1. Create Platform (Console form) ──────► validate, insert hpc_platforms
                                          + platform_config_versions v1
                                          status=awaiting_agent, audit platform.changed
2. Issue enrolment token ───────────────► token hash stored, TTL 15 min,
   shown once as a command                audit platform.agent.token.issued
                                                                   3. nest agent enroll
                                          ◄────────────────────────── (token on stdin)
                                          token burned, agent pending_approval,
                                          audit platform.agent.enrolled
   Approve agent (reported UNIX user,  ──► agent active, bound to Platform UUID,
   UID, host shown)                       audit platform.agent.approved
                                                                   nest agent start
                                          ◄═════ Connect (signed nonce) ═════
4. Grant to Projects (as today)  ───────► Platform active; registry reloaded via
                                          NOTIFY; next admission uses it. No restart.
```

1. **Create.** The Console's Platforms page (platform admin, browser session only,
   like other privileged routes) takes: Platform ID (slug), display name, operator
   label, default Slurm account, work directory, default and selectable
   partitions with their job shapes, CPU-only policy, Slurm profiles, GPU type
   inventory, environment-build allocation, worker and env-build excludes,
   compute network (#435), and transport (`agent`). The values are validated with
   the **same validators** as `_profile` in `config.py`, by building a
   `PlatformProfile` from the stored document, so env, file and Console can never
   disagree on what is valid.
2. **Token.** "Add agent" issues a one-time enrolment token and shows it once,
   inside a command such as `nest agent enroll --controller <address>` that reads
   the token from a prompt or stdin, never argv. Rules:
   - 256 random bits, prefix `nest_enr_` so `audit.redact_details` and log
     redaction mask it; only its sha256 is stored.
   - Bound to the Platform UUID and the kind (`platform`); single use (burned in
     the enrolment transaction under a row lock); TTL 15 minutes by default,
     at most 1 hour; revocable before use.
   - Never logged, never returned again, never in an audit record (the record
     holds the token's ID only).
3. **Enrol.** As in [Identity and authentication](#identity-and-authentication).
   Agent enrolment **replaces** login nodes, `SSH_MODE`, `SSH_USER`, host-key pins
   and Controller SSH keys for agent-mode Platforms: such a Platform has none of
   them.
4. **Usable.** Once an approved agent is connected and the Platform is granted to
   a Project, admission accepts it. No restart, no redeploy.
5. **Disable and revoke** use the same path. Disabling the Platform refuses new
   admissions at once and suspends dispatch; live attempts are tracked to a final
   state. Revoking an agent ends its session, refuses its key and is audited; its
   live attempts show `agent_revoked` until an admin approves a replacement agent
   with the **same** UNIX user and UID, which may then adopt them.

### Storage, versioning and reload

- `hpc_platforms` gains `source` values `env` (today), `console` and
  `env_imported`, a `transport` (`ssh` or `agent`), a `status` with
  `awaiting_agent`, and `config_version`.
- A new `platform_config_versions` table holds the validated, non-secret
  configuration document per version: Platform UUID, version, document, actor,
  reason, created at. Rows are immutable. A change writes version `n+1` with an
  expected-version check (a stale edit is refused with `version_conflict`).
- Every attempt pins `platform_config_version`, as it pins policy versions today,
  so a later edit never changes how a past run is described.
- **Reload.** Admission reads the current version inside its transaction under
  the Platform's lock (as policy versions are rechecked). Each replica also
  refreshes its in-memory catalog on a PostgreSQL `NOTIFY nest_platform_changed`
  and on a periodic check, so displays converge within seconds and admission is
  always exact.
- **Audit.** `platform.changed` (existing trigger) gains `version` and the names of
  the changed fields with old and new values, like `project.limits.updated`. New
  events: `platform.agent.token.issued`, `.token.revoked`, `.token.expired`,
  `platform.agent.enrolled`, `.approved`, `.rejected`, `.revoked`, `.suspended`,
  and `agent.command` (each dispatched command: kind, attempt, outcome). Refused
  Console actions are `admin.platform.*` with `denied`, as today.

### Constraints

- **Platform ID immutable.** The slug and UUID never change (existing triggers).
  The operator label is fixed at creation for Console Platforms. For every source,
  a recorded Platform given a different operator label is refused: at startup for
  env (today's `PlatformIdentityError`), at write time for the Console.
- **Only platform admins** create, edit, approve agents for, disable or revoke a
  Platform, from a browser session, checked in the same transaction
  (`platform_admin_required`, `browser_only`).
- **Secrets stay out of the database.** The configuration document has no secret
  fields. Agent-mode Platforms need none; SSH-mode Platforms keep their keys in env
  or `*_FILE` ([Credential sources](configuration#credential-sources)).

### Precedence: env, file and database

Aligned with #428's model (default < file < env < database, with the effective
value and its source shown):

| Case | Source of truth | Console |
| --- | --- | --- |
| Env/file Platform, never imported (`source = env`) | Env/file, mirrored at each start (today) | Read-only, "set by the operator's environment" |
| Admin clicks **Import** (`source = env_imported`) | Database, starting from the env values as version 1 | Editable |
| Imported Platform still present in env | Database. Env values for it are ignored; the Controller logs a warning naming drifted fields (never values). The operator-label check still applies. | Shows the drift |
| Imported Platform removed from env | Database; it stays active | Unchanged |
| Console Platform (`source = console`) | Database | Editable |
| Console Platform whose slug appears in env | Refused at startup, as today's `PlatformSlugConflictError` | — |
| No database (local Controller, legacy executor) | Env/file only | — |

Env stays the bootstrap (a fresh deployment works from env alone) and the fallback
(deployments without a database). After import the database wins. SSH-mode
Platforms can be imported too, but their credentials stay in env.

## 4. Phases

Each phase ships alone and leaves Mode A working.

| Phase | Content | Depends on |
| --- | --- | --- |
| **0. Site feasibility** | Written result, without infra identifiers: persistent user process on a login node, linger, outbound 443 to the Controller, outbound to the object store, policy on daemons. Go/no-go for Phase 4. | — |
| **1. Archive foundation** (#392 a, b) | DB excerpts at terminal; `ArchiveStore` with the local backend; archive-on-terminal for Mode A with verification; fallback reads; `run.read` `source`. | — |
| **2. S3 and sweep** (#392 c, d, e) | S3 backend; sweep of verified scratch; environment and runtime GC; `NEST_RETENTION_DAYS` given its meaning; disk and archive-failure reporting. | 1 |
| **3. Platforms in the database** (#428-aligned) | `platform_config_versions`, Import, Console read-only then editable, hot reload, attempt pins config version. SSH-mode only. | — |
| **4. Platform agent** | Agent CLI and service, `Enroll`/`Connect`/`PutArtifact`, tokens and approval, typed commands, journal, log streaming into the archive, Console Platforms and agents pages, `transport = agent`. Behind `NEST_AGENT=disabled|enabled`, default disabled. Main only. | 0, 1, 3 |
| **5. Migrate Main, then Release** | [Migration](#5-migration-from-mode-a). Mode A deprecated; Tailscale sidecar optional. | 4 |
| **6. Staging service** (#435 Phase 3) | Declared inputs prefetch, outputs and tracker push, per-Platform destination allowlist. | 4, 2 |
| **7. User agents** | `user_owned` through user agents, bound to verified HPC bindings; Design Doc D11–D14. | 4 |
| **8. Retire Mode A** | Remove Mode A transport, `NEST_SSH_*` for HPC, the Tailscale compose files and docs. | 5 plus rollback window |

Phase 4 does not ship without log persistence: the agent can only be enabled on a
Controller with an archive configured.

## 5. Migration from Mode A

Per Platform, Main first, then Release:

1. **Import** the env Platform into the database (Phase 3). Nothing else changes.
2. **Enrol a platform agent** on a login node under the **same UNIX account** Mode
   A uses, so the work directory, environments, bundles and running attempts stay
   readable. Approve it.
3. **Switch** the Platform's transport to `agent` (a new config version, audited).
   New attempts go through the agent. Attempts pin their transport, so Mode A
   attempts already in flight stay on SSH until they finish.
4. **Observe** for an agreed window: submissions, cancellations, reconciliation,
   log completeness, archive verification.
5. **Remove** Tailscale from the deployment once no `ssh` attempt is live and the
   rollback window has passed. Remove the Controller's HPC SSH key last.

### Coexistence

One Controller can serve Mode A Platforms and agent Platforms at the same time.
Each attempt pins one transport; the Controller never switches a live attempt to
the other path and never falls back from agent to SSH on failure.

### Rollback

- **Flip back.** Set the Platform's transport to `ssh` (new version). Because the
  agent ran as Mode A's account in the same work directory and tags jobs with the
  same `--comment`, the Controller can operate agent-submitted attempts over SSH:
  status, cancel and reconciliation work as today. Archived logs stay readable.
- **Controller rollback** to a release without agent support: agent attempts
  cannot be operated; they become `unknown` with reservations kept, and are
  resolved by `nest-db execution reconcile` or after rolling forward. Keep the
  Tailscale path and SSH key in place until Phase 8 so this rollback stays possible.
- **Schema.** New tables and columns are additive; an older Controller ignores
  them. `transport = agent` rows are refused by an older Controller's admission
  rather than misread.

## 6. Threat model

| Threat | Impact | Mitigation |
| --- | --- | --- |
| **Agent host or account compromised** | Attacker holds the agent key and acts as that UNIX account. Equivalent to today's Mode A key theft, scoped to one Platform. | Key is per agent, per Platform, never reusable elsewhere. Typed commands only: the Controller cannot be driven to run arbitrary commands, and a forged agent can only return false results for its own attempts. Revoke in the Console; generation fencing ends live sessions. Every result and log segment records the agent that wrote it. |
| **Enrolment token theft or replay** | Attacker enrols their own agent. | Single use, 15-minute TTL, bound to one Platform, stored as a hash, never logged or shown again. Enrolment lands in `pending_approval`; the admin approves against the reported UNIX user, UID and host. Replay of a burned token is refused and audited. |
| **Malicious cluster user** (another account on the same login node) | Reads or tampers with the agent's files or job files. | Agent state and work directory `0700`/`0600`, `UMask=0077`. Symlinks refused; paths derived from IDs. Integrity of staged inputs and results checked by sha256. Multi-user isolation of job payloads is the site's UNIX and Slurm boundary, as today. |
| **Malicious Nest user** | Uses their job to reach other runs or the agent. | Their code runs as the Platform account in Mode A today; that trust boundary is unchanged for platform agents (trusted cohort only). User agents (Phase 7) move each user to their own UNIX identity. A job cannot send commands to the agent; the agent listens to nothing. |
| **Controller compromise** | Attacker can dispatch to every connected agent. | Still bounded to the typed command set and to Slurm operations under each agent's account: no shell, no arbitrary paths, no network proxy. Agents validate every `Submit` against the Platform config version they last received and refuse options outside the Slurm profiles. Controller has no HPC SSH key once Mode A is retired. |
| **Log and artefact confidentiality** | Logs and results leave the cluster. | TLS in transit; encryption at rest in the store (server-side if supported, else client-side with a Controller-held key). Store credentials only on the Controller; agents get per-object presigned URLs at most. Reads go through existing access rules and are audited as `run.read`. Excerpts mask secrets. |
| **Log forgery** | An agent writes chunks for runs it did not execute. | Chunks accepted only from the pinned agent's current generation, for dispatched attempts, with contiguous offsets and hashes. The content itself is produced by the job under the same account, so Nest attests "written by agent X", not the truth of the text. |
| **Network proxy through the agent** (#435) | Compute nodes reach networks the site deliberately closed. | Not offered. Only conceivable as a per-Platform opt-in with written site-operator approval, a destination allowlist and per-connection audit. |
| **Revocation** | A revoked or stopped agent keeps working. | Revocation is server-side and immediate: key refused, session closed, dispatch fenced, tokens for the Platform revoked. A revoked agent never regains a session; re-enrolment needs a new token and approval. Live jobs keep running on Slurm and are shown as such; cancelling them is a separate, explicit action. |

## 7. Open questions

For the maintainer:

1. **Agent ownership for the Mode A replacement.** Is a *platform agent* under the
   Platform's service account (this design's Phase 4) the agreed replacement, with
   per-user agents later (Phase 7)? Or should Phase 4 go straight to user agents?
2. **Approval step.** Keep the admin approval after enrolment (proposed), or let a
   token issued by a platform admin activate the agent directly?
3. **Archive retention.** #392's decision is "keep forever"; #431 asks
   `NEST_RETENTION_DAYS` to have an effect. Proposed: `NEST_RETENTION_DAYS` governs
   **cluster scratch** only, and the archive has no expiry. Is an optional archive
   retention wanted later?
4. **Per-attempt log cap.** Default 256 MiB per stream with head and rolling tail?
   And the DB excerpt size (64 KiB per stream)?
5. **Direct upload.** May the agent upload results to the object store directly
   with presigned URLs (needs login-node egress to the store), or must everything
   pass through the Controller?
6. **Inputs in the archive.** Should `input.pkl` and the source archive also be
   archived for reproducibility, or deleted at terminal as #392 proposes?
7. **HA.** One active platform agent per Platform in Phase 4, or several (one per
   login node) with per-attempt ownership from the start?
8. **Auto-upgrade.** Allow opt-in agent self-upgrade, or only `nest agent upgrade`
   by the account owner?
9. **#435 Phase 2.** Where the wheel download may run (login node through the
   agent, or elsewhere), cache size limits and how it combines with the Apptainer
   runtime image. Pending site facts.
10. **Site feasibility.** Which Platforms allow a persistent user process on a
    login node with outbound 443 (Phase 0)? Where they do not, is a
    scheduler-managed agent or keeping Mode A for that Platform acceptable?
11. **Console-created SSH Platforms.** Should the Console also create SSH-mode
    Platforms (credentials still in env), or only agent-mode ones (proposed)?
