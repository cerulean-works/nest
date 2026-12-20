# Design: Nest Agent, run archive and Platform onboarding

> [!WARNING]
> **Design proposal.** Only Phase 1 (archive foundation, with the local backend
> only) is implemented; see [Run archive](console-executions#for-operators-run-archive).
> Nothing else on this page is. It covers
> [#431](https://github.com/cerulean-works/nest/issues/431) (Nest Agent replaces
> Mode A), [#392](https://github.com/cerulean-works/nest/issues/392) (permanent run
> archive, cluster as scratch), Phase 3 of
> [#435](https://github.com/cerulean-works/nest/issues/435) (staging for Platforms
> whose compute nodes have no network) and Platform onboarding without a redeploy.
> It aligns with [#428](https://github.com/cerulean-works/nest/issues/428)
> (runtime settings in the database). Implementation follows in separate issues,
> phase by phase (see [Phases](#4-phases)).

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
| `EnsureBundle` | Fetch the worker bundle by ID, verify it against a digest the agent trusts independently of the Controller (see [Bundle trust anchor](#upgrades-and-versioning)), install it under `releases/` with today's lock-and-rename. |
| `PrepareEnvironment` | Submit the environment build job for a lock hash, as the Controller does today. |
| `StageAttempt` | Create `jobs/<execution>/attempts/<n>/`, fetch `input.pkl` and the source archive by digest, verify them. |
| `Submit` | Check the attempt's pinned worker protocol is in the range the agent advertised, render the batch script from the agent's versioned template and the structured job spec, then `sbatch` with `--comment=nest-attempt:<execution>:<n>` (see [at-most-once](#at-most-once-sbatch)). |
| `Cancel` | `scancel` the exact recorded job ID. |
| `Reconcile` | Look for an attempt's job in `sacct` by its comment, as `SubmissionReconciler` does. |
| `Sweep` | Delete named scratch classes of named attempts (see [Sweep](#sweep-and-environment-gc)). |
| `Probe` | Submit the zero-resource accounting probe job for [activation](#independent-identity-evidence). |
| `Quiesce` | Finish or abandon received commands and report the journal, for [flip-back](#rollback). |
| `Stop`, `Pause`, `Resume` | [Lifecycle](#lifecycle-stop-pause-and-revoke), as in the Design Doc §7. |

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

1. **Enrolment.** The agent generates an Ed25519 key pair locally. The private
   key and the journal live in a **login-node-local** state directory (`0700`,
   files `0600`) that compute nodes do not mount, never in `$HOME` or the work
   directory on the shared file system, which every job of the same account can
   read. The service unit pins the host (`ConditionHost`). Phase 0 confirms that
   such a persistent node-local path exists; without one, the Platform cannot run a
   platform agent (see "Job impersonates the agent" in the [threat model](#6-threat-model)). `Enroll` sends the token, the public
   key and **self-reported** facts: UNIX user and UID, host name, Slurm version,
   agent version. The Controller burns the token in the same transaction and
   records the agent as `pending_approval`.
2. **Approval and activation gate.** A platform admin sees the reported facts in
   the Console and approves (or rejects) the agent. Approval alone does not
   activate it. Activation is **fail-closed** (see
   [Independent identity evidence](#independent-identity-evidence)): the reported
   UNIX user and UID must match a `verified` binding for the agent's principal on
   that Platform, and both §7 proofs must pass over an independent channel.
   Activation then marks the agent `verified`. Until then, or after any
   mismatch, the agent is
   `pending_activation`: it may hold a control-only session that carries only
   `Probe` and `Stop` (see
   [Command authorization](#command-authorization)). Approval binds
   `agent_id → platform_id` (UUID) and pins the binding ID and version. A token
   alone never activates an agent, so a stolen token yields at most a pending row
   an admin rejects.
3. **Session.** `Connect` opens with a Controller nonce. The agent signs a
   statement that binds the nonce to its `agent_id`, the Controller's deployment
   ID (audience), a timestamp, and the TLS exporter value where the agent's TLS
   session ends at the Controller. Behind a TLS-terminating gateway the exporter
   is not available, so the binding is nonce, audience and a 60-second validity.
   The Controller checks the signature against the active agent key and returns a
   session generation. Each reconnect signs a fresh statement.
   **Bounded session.** A session lasts at most 60 minutes and ends after
   2 minutes without a heartbeat. Before expiry the agent renews on the same
   stream by signing a fresh nonce. At every renewal the Controller rechecks the
   agent's status, key version, Platform status and binding version, and ends the
   session if any changed. Nothing renews without a fresh signature. No bearer secret
   lives on disk except the private key. A session from a source address or host
   name not seen before for that agent is allowed but alerted on and audited
   (`platform.agent.session_new_source`).
4. **Fencing.** One active session per agent. A new session bumps the generation;
   results or chunks tagged with an older generation are refused.
5. **Rotation.** `nest agent rotate-key` sends a new public key signed by the old
   one. The new key is `pending` until a platform admin approves it; the old key
   stays valid until then, so a stolen key cannot lock the real agent out by
   rotating. Every request and decision is audited
   (`platform.agent.key_rotation_requested`, `.key_rotated`). Revocation (below) is
   immediate and needs no agent cooperation.

### Independent identity evidence

The agent's reported UNIX user, UID and host are **claims**; an admin's click is
not evidence either. The Design Doc §7 requires the effective UID and Slurm
accounting to be proven independently of what the agent reports. One rule
applies to both kinds of agent, so user agents never get weaker proof:

- **Binding.** The agent's principal must have a `verified` HPC binding on the
  Platform ([HPC access](hpc-access#hpc-account-bindings)). For a platform agent the
  principal is the Platform's **service account**: the binding model is extended
  with a service principal per Platform, verified by an operator recording an
  independent site or operator attestation with an evidence reference, as for
  Users today. For a user agent it is the User's own verified binding. A `claimed`
  binding, a typed name or the agent's `whoami` never counts.
- **Proof that the enrolled key runs as that UID.** A verified binding says which
  account the agent should be, not that the enrolled key runs as it. Design Doc
  §7 asks for the effective UID **and** Slurm accounting to be proven
  independently of the agent. This design keeps that requirement. Both proofs
  must come over a channel the agent does not control:

  1. **Challenge job.** The Controller sends `Probe` with a fresh nonce. The agent
     signs `(nonce, agent_id, Platform UUID)` with its enrolled key and submits a
     fixed zero-resource job (no user code) whose **job name** carries the nonce
     and that signature. This binds the job to the key holder.
  2. **Accounting, read independently.** The Controller reads that job's
     accounting record (user, UID, account) and the user's Slurm associations
     **over its own channel, never from the agent**, and checks them against the
     binding and the signature.
  3. **File access.** `controller_ssh_challenge`: the agent signs a nonce the
     Controller placed in a `0600` file owned by the bound UID.

  | Platform | Independent channel | Trust level after activation |
  | --- | --- | --- |
  | **Migration Platform** (the Controller still has its Mode A SSH) | The Controller's own SSH reads the accounting and associations (step 2) and places the file nonce (step 3). Together they give both §7 proofs. | `verified` |
  | **Platform whose site provides accounting outside the agent** (an operator export or API) | Step 2 reads from that source. Step 3 is not available. | Stays `pending_activation` until both §7 proofs are established: the site accounting gives the accounting proof, and a second independent proof of the UID is still needed ([open question 13](#7-open-questions)) |
  | **Agent-only Platform** (created in the Console, no Controller SSH, no site source) | None | Stays `pending_activation` (`Probe` and `Stop` only, no work) until independent evidence exists ([open question 13](#7-open-questions)) |

  **No proof, no work.** Only a `verified` agent runs work. Where the UID cannot
  be proven over an independent channel, the agent stays `pending_activation`.
  It runs **no** work on the unproven UID, `controller_owned` included, and
  receives only `Probe` and `Stop`. Trusted-cohort membership is not identity
  proof. Each attempt pins the verification evidence of the agent that ran it.
  This design meets §7 as written; relaxing §7 would be a Design Doc change
  decided by the maintainer, outside this design.

  The agent's own `sacct` output is recorded as `agent_reported` and is **never**
  evidence. After activation, every attempt's job owner is compared with the
  pinned binding, using the independent channel where there is one; a mismatch
  suspends the agent and is audited.
- **Fail closed.** No verified binding, a failed challenge or a mismatch, or a
  binding that is revoked or replaced, leaves the agent inactive or suspends it.
  No independent channel means no activation. Nothing falls back to another identity.

### Command authorization

Commands come in two classes, and the session says which ones the agent may
receive:

| Class | Commands | Needs |
| --- | --- | --- |
| **Work** | `EnsureBundle`, `PrepareEnvironment`, `StageAttempt`, `Submit`, `Cancel`, `Reconcile`, `Sweep` | Registration `active` (activation passed), desired `running`, admission `enabled` (except `Cancel` and `Reconcile`, allowed while paused), Platform active. Attempt-scoped ones also need the attempt pinned to this agent and Platform, with its authority, policy and binding versions still current, rechecked in the attempt's transaction as admission does today. |
| **Control** | `Probe`, `Quiesce`, `Stop`, `Pause`, `Resume` | Only the command the agent's state calls for (table below), never work. |

| Agent state | Session mode | Commands it may receive |
| --- | --- | --- |
| `pending_activation` | control-only | `Probe` (fixed probe job, no user code, no attempt) and `Stop` |
| `active`, running | full | Work and `Pause`, `Stop`, `Quiesce` |
| `active`, paused | full | `Cancel`, `Reconcile`, `Resume`, `Stop`, `Quiesce` |
| `stop_pending` | control-only | `Stop` only |
| `quiesce_pending` (flip-back) | control-only | `Quiesce` only |
| `suspended` | control-only | `Quiesce`, `Stop` |
| `revoked` | none | No session at all |

- **Session grant.** At each session start or renewal the Controller sends a
  **grant** signed with its grant key, whose public half the agent pinned at
  enrolment: `agent_id`, generation, session mode, the allowed command kinds and an
  absolute expiry. The agent keeps only the latest grant and refuses any command
  outside it, so a Controller bug or a stale message cannot turn a control-only
  session into a full one.
- **Command envelope:** command ID, kind, audience (`agent_id`, Platform UUID,
  Controller deployment ID), attempt (if any), generation, grant ID, and an
  **absolute** `not_after` in Controller time, at most 2 minutes after dispatch.
  The agent measures its clock offset at session start and refuses work commands
  while the offset exceeds 5 seconds. Control commands that only **reduce**
  authority (`Stop`, `Pause`, `Quiesce`) skip the clock-offset and `not_after`
  checks, so a skewed agent can still be stopped or quiesced. They still need a
  valid grant, audience and generation, and they are idempotent.
- **Grant key rotation.** The Controller rolls its grant key by sending, inside a
  grant signed with the current key, the next public key and the time it takes
  effect. The agent accepts both keys during the overlap, then only the new one.
  If the grant key is compromised, rolling with it is not trusted: every agent
  re-enrols with a new token and approval, which pins the new key. A compromised
  grant key is already inside the Controller-compromise blast radius
  ([Threat model](#6-threat-model)).
- **Agent checks**, before any side effect and again immediately before the
  `sbatch`, `scancel` or delete call: audience and generation are its own, the
  kind is in the current grant, `not_after` has not passed, the attempt is known
  (other than for `StageAttempt`, which creates it), and the command ID is not
  already journalled (replay). Every refusal is reported and audited. Each dispatch
  is audited as `agent.command`.

### Relation to Mode B and delegated execution (D13)

- **Mode B** (User SSH Proxy: local OpenSSH through a Controller relay, the user's
  own password and MFA) is unchanged. It needs the user at a terminal; a user agent
  is the headless alternative for the same `user_owned` authority. Both can be
  permitted on one Platform. Each attempt pins one of them and never falls back to
  the other. The existing transport `B` (Controller-managed key SSH) keeps its
  meaning until Mode A and it are retired together in Phase 8.
- **Delegated execution** (Design Doc D13, proposed Mode C): an account owner's
  user agent is the natural executor for a delegation, since it already runs under
  the owner's identity. This design adds no delegation. A later D13 design would
  add the delegation record and consent; the agent would only need to accept
  attempts whose pinned delegation names its owner. The §5 isolation gate (no
  arbitrary code under someone else's personal account without an approved threat
  model) still applies.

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

- **sbatch fence.** The fence is passed in the Controller before `Submit` leaves,
  as today. See [at-most-once](#at-most-once-sbatch) for what happens after.
- **Worker protocol.** The agent's hello advertises the worker-protocol range its
  script template supports (today `outcome.WORKER_PROTOCOL` up to
  `SUPPLIED_NEST_PROTOCOL = 6`). Admission refuses an attempt whose required
  protocol (distributed, source, supplied Nest, ...) is outside the range of the
  Platform's agent, with `agent_protocol_unsupported`, before anything is staged.
  A new protocol becomes mandatory only after every agent of the Platform reports
  it, following today's practice for workers.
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

### At-most-once `sbatch`

The guarantee does not rest on the agent's journal alone:

- **Controller invariant.** `Submit` is sent **at most once** per fenced attempt
  and never re-sent, by this Controller or another replica: sending it is recorded
  in the same row lock that passes the fence. After `unknown`, only journal replay,
  `Reconcile`, or an operator's `nest-db execution reconcile` resolves the attempt.
- **Agent order.** On `Submit` the agent (1) refuses it if its expiry has passed,
  journalling `expired, no sbatch`; (2) refuses it if the attempt is already in the
  journal and replays the recorded outcome; (3) otherwise looks for a job with the
  attempt's `--comment` in `squeue` and `sacct`, and reports it as found if there
  is one; (4) only then journals `submitting`, runs `sbatch`, and journals the job
  ID. Step 3 covers a lost or wiped journal, a replacement agent adopting
  attempts, and a second process on another login node.
- **Release proof.** Only an explicit journalled `no sbatch` (expired or refused
  before step 4) releases the reservation. Expiry seen by the Controller, silence,
  a lost stream, or `sacct` returning nothing (slurmdbd may lag) never does, as in
  `SubmissionReconciler` today.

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
   256 MiB) split into a **head** (the first half) and a **tail window** (the
   second half). Bytes up to the head limit are uploaded and kept. Bytes beyond it
   are uploaded as tail segments; when the tail window is full, the Controller
   deletes the oldest whole tail segments and records the gap they leave. Gaps
   always fall on segment boundaries, so every kept byte has an exact offset.
4. **Integrity.** The attempt pins `agent_id`. The Controller accepts chunks only
   from that agent's current session generation, for attempts it dispatched,
   with contiguous offsets (within the head, and within the tail after the
   recorded gap) and matching hashes. An acknowledgement is sent only after the
   segment object is written and its index row is committed.
5. **End of stream.** When the attempt is final and the agent has read the file to
   its end, it sends `StreamEnd`: the final size, the sha256 of the whole file as
   it read it, and the gap it skipped, if any. The Controller checks that the
   index covers `[0, head)` and `[gap end, final size)` with no hole, that every
   segment is verified in the store, and that the gap matches its own record. Only
   then does it write a **stream manifest** object (segment list, hashes, gap,
   whole-file sha256) and mark the stream `complete` or `complete_truncated`. A
   stream without a verified manifest is never swept from the cluster.
6. **Visible state.** Each stream has a `log_state`: `live`, `complete`,
   `complete_truncated` (with the gap shown), or `incomplete` with a reason (`agent_offline`, `truncated`, `upload_failed`,
   `agent_revoked`, `file_missing`). The run page shows it, e.g. "Log incomplete:
   the Platform agent has been offline since 14:02; it will resume when the agent
   reconnects."
7. **Reads.** `GetExecutionLog` and the Console's `/logs` and `/build-log` keep
   today's access rules, per stream, whatever the source (cluster, archive or
   excerpt); see [Reads](#reads). Each read is audited as `run.read`, with a new
   detail `source: archive | cluster | excerpt`.
8. **Mode A** keeps today's read-through until it is retired, and gains
   archive-on-terminal from Phase 1.

### Lifecycle: stop, pause and revoke

This incorporates the Design Doc §7 "Agent daemon lifecycle and remote
management" as normative requirements. The **owner** is the agent's principal:
platform admins for a platform agent (browser session), the User for a user agent.

- **Separate states.** Each agent has independent dimensions, stored with a
  generation, command ID and timestamps:

  | Dimension | Values | Source |
  | --- | --- | --- |
  | Registration | `pending_approval`, `pending_activation`, `active`, `suspended`, `revoked` | Controller (authorization) |
  | Desired lifecycle | `running` or `stopped`; admission `enabled` or `paused` | Owner |
  | Connectivity | `online` or `offline`, last heartbeat | Session |
  | Observed service | `running`, `stop_pending`, `stop_acknowledged`, `stopped_verified` (only if independently observable), `unknown` | Agent reports |

  Offline is not stopped. A disconnect is never shown as stopped.
- **Remote Stop, online.** In one transaction the Controller fences new
  admission and dispatch and records a Stop command with a new version. It sends
  the typed Stop on the session. The agent validates it, writes its local stopped
  intent first, disables autostart (`systemctl --user disable nest-agent.service`),
  acknowledges, then stops itself. Retries reuse the command ID. The Console shows
  "Stopping" or "Stop acknowledged", and "Stopped" only on evidence.
- **Remote Stop, offline.** New admission and dispatch are refused at once and
  `stop_pending` is recorded. On the next authenticated reconnect the session is
  **control-only**: it can only receive and acknowledge the Stop, with no work, no
  log upload of new attempts and no renewed command authority. An agent that
  never reconnects stays `stop_pending`.
- **Local start after Stop.** Needs a fresh owner action on the host
  (`nest agent start`) and a new generation. The Controller re-evaluates
  registration, binding and policy. The Console never restarts a stopped or
  revoked agent, and an older or replayed command never overrides a newer stop or
  revocation.
- **Pause and Resume** (optional) only toggle new dispatch; they keep the session
  and survive restarts.
- **Revoke** works without the agent: key refused, session ended, dispatch fenced,
  and the row kept for history. Revocation alone does not prove the local process
  is gone, and the Console says so.
- **Stop is not job cancellation.** Accepted jobs stay tracked under their
  original identity, shown as stale while no agent can query them.
- **Phase 4 acceptance** includes tests for: stop while online and offline,
  control-only handshake, local stopped intent surviving restart and boot, autostart
  disabled, a stale command not overriding a newer stop, revoke while offline,
  and a stop racing an admission.

### Ingress limits

The Controller bounds what agents can push, per agent and per Platform: one
active session per agent; at most a configured number of sessions per Platform;
`Enroll` attempts per token and per source address; heartbeat and message rate on
`Connect`; log chunk bytes per second and unacknowledged bytes in flight
(backpressure through flow control, never by dropping acknowledged data);
concurrent `PutArtifact` streams and their total size per attempt. A breach slows
or refuses the agent and is audited (`agent.limit_exceeded`); it never settles an
attempt.

### Upgrades and versioning

- The agent sends `agent_version` and `agent_protocol` in its hello. The
  Controller accepts a range `[min, max]` and answers `upgrade_required` outside
  it. The worker protocol (pinned per attempt) is separate; the agent advertises
  the range its template renders, and admission checks it (see
  [Worker protocol](#execution-path-and-existing-guarantees)).
- The Controller publishes the **recommended agent version** (from the Release's
  install ref) in the Console. `nest agent upgrade` installs it with `uv` and
  restarts the service. Automatic self-upgrade is off by default (site policy);
  if enabled later it must verify the package against the Release's published
  digests.
- **Bundle trust anchor.** The installed `cerulean-nest` package ships the worker
  bundle digests of its own release. A bundle from a newer release is accepted
  only if its digest is in the release's `SHA256SUMS` fetched by the agent from the
  public release host over verified TLS (the GitHub Release of the tag), never
  from the Controller. A bundle that matches neither is refused
  (`bundle_untrusted`) and audited.
- Protocol changes are additive (new fields and commands), like the existing
  Protobuf rule. A command the agent does not know is refused with
  `unsupported_command`, never guessed.

### Failure modes

| Failure | Behaviour |
| --- | --- |
| Agent down or network lost | New submissions refused (`agent_unavailable`); live jobs continue; status stale; logs backfilled on reconnect; Console and monitoring ([#114](https://github.com/cerulean-works/nest/issues/114)) alert after a grace period. |
| Lost reply after `Submit` | Attempt `unknown`, reservation kept, journal replay then `Reconcile`. |
| Two agent processes for one enrolment | Session generation fencing: the older session is closed; the node-local key and `ConditionHost` make it unlikely; `Submit` checks Slurm by comment before `sbatch`. |
| Journal lost or wiped | `Submit` checks Slurm by comment first; live attempts are rediscovered by `Reconcile`; log offsets restart from the archive's last acknowledged offset, which the Controller sends on `Connect`. |
| Login node reboot, linger off | Agent stays down; Console shows offline; owner is told to enable linger with site approval. |
| Site kills the process | Same as down. The agent never evades site limits. |
| Controller rollback | Guarded: an older Controller refuses to start on a database that needs agent support. See [Rollback](#rollback). |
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

- **Target (decided).** The maintainer chose NCHC's S3-compatible object storage,
  the service Flock already uses (Design Doc §15, #392), so data stays with the
  site operator. Still open, for ops before the first deployment: the bucket and
  allocation, quota and cost, who owns the dedicated service-account credentials,
  server-side or client-side encryption, and whether login or compute nodes can
  reach the endpoint ([open question 5](#7-open-questions)).
- **Interface.** `ArchiveStore` with `put`, `get_range`, `head`, `list_prefix`. The
  S3 backend is generic (endpoint, region, bucket, path-style, SigV4), with no
  NCHC-specific code, and follows Flock's client conventions; it is tested against
  a local S3-compatible server in CI. A local-filesystem backend exists for
  development and tests only. Settings live in the Controller config file
  ([#393](controller-config-file)); credentials only in env or `*_FILE`.
- **Keys.** `runs/<project>/<execution>/<attempt>/{logs/<stream>[/rank-<r>]/<offset>,result/output.pkl,outputs/<name>}`;
  a build log under the attempt that submitted the build (`logs/build`): a build
  job ID Slurm hands out again never maps two logs to one key (see [Reads](#reads)).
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

The source never changes who may read what:

- **Per-stream access.** `user.out` (file, archive or excerpt) stays readable by
  the submitter and the Project's Owner and Admins, as today. Platform admins who
  have a Project role read worker and build logs and their excerpts only, as
  decided in [#433](https://github.com/cerulean-works/nest/issues/433). Non-members
  get `404`; support access follows [#335](https://github.com/cerulean-works/nest/issues/335).
- **Masking at read.** The archive holds raw bytes. Secret masking is applied on
  every read, from any source, as the Console does for cluster reads today;
  excerpts are masked when written and again when read. Member-facing build-log
  views also follow [#427](https://github.com/cerulean-works/nest/issues/427)
  (no node host names or `NEST_*` hints).
- **Build logs.** A build belongs to a lock hash that several Projects may share.
  Its log is archived once, under the attempt that submitted the build (whose
  own directory it was written to), and is read only through that attempt. The reading attempt's Project
  rules apply, so access to the log never extends past who could read it today.

### Sweep and environment GC

- The sweep runs in the Controller's existing `RecoverySweeper` loop. It selects
  scratch files that are eligible (class rule above, attempt terminal, archive
  verified; for a log, a verified stream manifest) and executes the deletion through the Platform's transport: over SSH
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
                                          + config_versions v1 (scope platform)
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
- A new `config_versions` table holds the validated, non-secret configuration
  document per version: `scope` (`platform` here; #428 adds `deployment`),
  Platform UUID (set exactly when the scope is `platform`), version, document, actor,
  reason, created at. Rows are immutable. A change writes version `n+1` with an
  expected-version check (a stale edit is refused with `version_conflict`).
- Every attempt pins `platform_config_version`, as it pins policy versions today,
  so a later edit never changes how a past run is described.
- **Reload.** Admission reads the current version inside its transaction under
  the Platform's lock (as policy versions are rechecked). Each replica also
  refreshes its in-memory catalog on a PostgreSQL `NOTIFY nest_config_changed` (scope and Platform UUID in the payload)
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
| **0. Site feasibility** | Written result, without infra identifiers: persistent user process on a login node, linger, outbound 443 to the Controller, outbound to the object store, policy on daemons, a persistent login-node-local directory that compute nodes do not mount, whether the site offers Slurm accounting outside the agent (see [Independent identity evidence](#independent-identity-evidence)), and whether the work directory's file system keeps nanosecond timestamps (`stat -c %y` on a file there shows non-zero nanoseconds; the run archive's file identity relies on it, see `archive.SETTLE_SECONDS`), and whether `flock` on that file system excludes across login nodes (a Lustre mount with `localflock` does not; the run archive's sweep fence relies on it). Go/no-go for Phase 4. | — |
| **1. Archive foundation** (#392 a, b) | DB excerpts at terminal; `ArchiveStore` with the local backend; archive-on-terminal for Mode A with verification; fallback reads; `run.read` `source`. | — |
| **2. S3 and sweep** (#392 c, d, e) | S3 backend; sweep of verified scratch; environment and runtime GC; `NEST_RETENTION_DAYS` given its meaning; disk and archive-failure reporting. | 1 |
| **2b. Forward guard** | `controller_requirements` table and the startup check (see [Rollback](#rollback)). Must be in a deployed release before Phase 3 writes its first row. | — |
| **3. Platforms in the database** (#428-aligned) | `config_versions` (scope `platform`), Import, Console read-only then editable, hot reload, attempt pins config version. SSH-mode only. | 2b |
| **4. Platform agent** | Agent CLI and service, `Enroll`/`Connect`/`PutArtifact`, tokens, approval and the fail-closed activation gate with service-account bindings, bounded sessions, command authorization, typed commands, journal, the lifecycle (stop, control-only handshake, revoke) with its acceptance tests, log streaming with stream manifests, Console Platforms and agents pages, `transport = agent`. Behind `NEST_AGENT=disabled|enabled`, default disabled. Main only. | 0, 2, 3 |
| **5. Migrate Main, then Release** | [Migration](#5-migration-from-mode-a). Mode A deprecated; Tailscale sidecar optional. | 4 |
| **6. Staging service** (#435 Phase 3) | Declared inputs prefetch, outputs and tracker push, per-Platform destination allowlist. | 4, 2 |
| **7. User agents** | `user_owned` through user agents, bound to verified HPC bindings; Design Doc D11–D14. | 4 |
| **8. Retire Mode A** | Remove Mode A transport, `NEST_SSH_*` for HPC, the Tailscale compose files and docs. | 5 plus rollback window |

Phase 4 does not ship without log persistence: the agent can only be enabled on a
Controller with a **durable deployment archive** configured (the S3 backend from
Phase 2; the local backend is refused outside development).

After this design is approved, each phase is split into implementation issues for
dispatch; this PR files none.

## 5. Migration from Mode A

Per Platform, Main first, then Release:

1. **Import** the env Platform into the database (Phase 3). Nothing else changes.
2. **Enrol a platform agent** on a login node under the **same UNIX account** Mode
   A uses, so the work directory, environments, bundles and running attempts stay
   readable. Approve it. The Controller activates it at `verified` trust with
   the challenge job and the file challenge, reading accounting over the
   existing Mode A channel. This is why the SSH key and route stay until
   activation, and through the rollback window.
3. **Switch** the Platform's transport to `agent` (a new config version, audited).
   New attempts go through the agent. Attempts pin their transport, so Mode A
   attempts already in flight stay on SSH until they finish.
4. **Observe** for an agreed window: submissions, cancellations, reconciliation,
   log completeness, archive verification.
5. **Remove** Tailscale from the deployment once no `ssh` attempt is live and the
   rollback window has passed. Remove the Controller's HPC SSH key last.

### Coexistence

One Controller can serve Mode A Platforms and agent Platforms at the same time.
Each attempt pins one transport. The Controller never falls back from agent to SSH
on failure, and a live attempt changes transport only through the explicit,
audited flip-back below.

### Rollback

- **Flip back** (Platform level, Controller unchanged). Bumping the generation
  only stops the Controller accepting messages; it cannot stop a `Submit` or
  `Sweep` an agent already received. So flip-back waits for proof of quiescence
  before SSH may act:
  1. **Fence** (one audited transaction, `platform.transport.flip_back_started`):
     stop dispatch of work to the Platform's agents, write a config version with
     transport `ssh` for **new** attempts, and set each agent to
     `quiesce_pending`. An online agent receives `Quiesce` on its **current**
     session before anything is closed. An offline agent receives it on its next
     reconnect, whose session is control-only, carrying `Quiesce`.
  2. **Quiesce.** The agent writes a local fence record for its generation, so it
     starts no further command even if an old message arrives later. It waits for
     every in-flight operation and child process (`sbatch`, `scancel`, deletes,
     uploads) to exit, and acknowledges with its journal: every command received,
     its outcome, and confirmation that nothing is running.
  3. **Re-pin**, per attempt (audited `platform.transport.flipped_back`), only on
     proof:
     - An attempt with **no outstanding command** (every command dispatched for it
       has an acknowledged outcome) moves to `ssh` at once. The agent acts on
       Slurm only through commands, so nothing can still change it.
     - An attempt with an **outstanding command** (dispatched, outcome not
       acknowledged) is released only by proof specific to that command: the
       agent's `Quiesce` acknowledgement (its journal gives each command's outcome
       and confirms nothing is running), the evidence in this table, or the
       verified fence below, which releases a command only after all four of its
       steps. Nothing else releases it.

       | Outstanding command | What else releases it |
       | --- | --- |
       | `Submit` | SSH `Reconcile` finds the attempt's job by its comment, in any state: the one `sbatch` happened. "Not found" in `sacct` is not proof. |
       | `Cancel` | Nothing needed: `scancel` of the exact job ID is idempotent, so SSH may also cancel. |
       | `Reconcile` | Nothing needed: it only reads. |
       | `Sweep`, `StageAttempt` | Nothing else. A final Slurm state says nothing about a delayed filesystem change. |
       | Archive upload in progress (`PutArtifact`, log or output upload, staging push) | Nothing else. It blocks SSH from sweeping or rewriting the files being read until it is acknowledged. |
       | `PrepareEnvironment`, `EnsureBundle` | Nothing else. They block SSH from building that lock or installing that bundle. |

       Until released the attempt stays `unknown` (or keeps its final state, if
       Slurm already reported one) with its reservation rules unchanged, and SSH
       only reads: no `sbatch`, `scancel`, sweep, staging or other write to its
       paths.
     - **Verified fence.** If an agent never acknowledges, an operator may record
       a fence with `nest-db agent fence --evidence <ref>`. A parent process
       exiting is not enough. The fence releases commands only after these steps,
       in order; each needs the previous one:
       1. **Process tree empty.** The agent runs every operation (`sbatch`,
          `scancel`, deletes, uploads) as a child inside its service unit's
          control group, never detached. The evidence is an empty control group,
          or an equivalent check covering every process of the agent, so it
          covers child processes and uploads.
       2. **Unit stopped and disabled**, so nothing restarts it.
       3. **Every `sbatch` reconciled.** `Reconcile` over SSH accounts for every
          `Submit` and `PrepareEnvironment` the agent was sent, including an RPC
          Slurm accepted before the kill. Each one's job is found by its comment,
          or an operator settles it with today's override (`nest-db execution
          reconcile --not-submitted`, with evidence). "Not found" in `sacct` is
          not proof. While any is unaccounted for, the fence stops here and those
          attempts stay `unknown`.
       4. **Per-command verification** of every remaining outstanding command:
          - `Sweep`: the remaining files are compared with the verified archive.
          - `StageAttempt`, `EnsureBundle`: the staged files or bundle are
            re-verified against their digests, or removed and staged again.
          - Uploads: incomplete objects are discarded, and a fresh upload runs.

       On a migration Platform the Controller collects the evidence for steps 1
       and 2 over its own SSH; elsewhere a site operator records it with a
       reference. A command whose step does not complete stays outstanding: its
       attempt stays `unknown` (or keeps its final state) and SSH stays read-only
       on its paths.

       The fence record is audited and revokes the agent.

  Time is not proof. The absolute `not_after` and the agent's check before each
  side effect narrow the window, but a frozen process, a buffered message or a
  Slurm call already sent can outlive any deadline. So only an acknowledgement,
  command-specific evidence, or a completed verified fence (all four steps)
  releases an attempt. If an agent
  never returns and nobody records a fence, its outstanding attempts stay as they
  are, with SSH read-only.

  Because the agent ran as Mode A's account in the same work directory and tagged
  jobs with the same `--comment`, the Controller then operates those attempts over
  SSH, and logs fall back to cluster reads (archived segments stay readable).
  There is one writer per attempt at every point. A late `Sweep` only removes
  scratch with a verified archive copy, so reads fall back to the archive. An
  agent that reconnects later gets only a control-only `Quiesce` session until an
  admin resumes it.
- **Acceptance (Phase 4 and 5)** includes tests for: flip-back with the agent
  online, offline, and reconnecting later; a command delivered just before the
  fence; a buffered or delayed command arriving after `not_after`; an agent process
  frozen between its check and `sbatch` and resumed late; a `Submit` whose side
  effect is ambiguous; and SSH refusing write operations on an attempt with an
  outstanding command; a job already final in Slurm while a delayed `Sweep` for
  it is still outstanding, which must stay blocked; a fence attempted while a child
  process of a killed agent survives, which must be refused; and an `sbatch`
  accepted by Slurm just before the kill, which must stay `unknown` until found.
- **Controller rollback.** An older Controller predates `transport` and the new
  `status` and cannot refuse them by itself. A **forward guard** therefore ships
  in a release *before* Phase 3: a `controller_requirements` table listing
  features a database needs (for example `platform_config_db`, `transport_agent`).
  From that release on, a Controller refuses to start when the database lists a
  feature it does not know. Phase 3 and Phase 4 add their entries when their first
  row is written. Rolling back below the guard release is not supported once such
  a row exists; this follows the existing expand, gate and cut-over steps
  ([HPC access rollback](hpc-access#rollback)). The two requirements are removed
  separately:
  - `transport_agent` can be removed with `nest-db` once every Platform is flipped
    back and no `agent` attempt is live (it refuses otherwise). This allows a
    rollback to a Controller with database Platforms but no agent support.
  - `platform_config_db` is different: flipping a Platform to SSH does **not** give
    the source of truth back to env. Console and imported Platforms live only in
    the database. Removing it needs `nest-db platform export --env`, which writes
    the `NEST_PLATFORM_<ID>_*` lines for every database Platform (an agent-only
    Platform without login nodes cannot be exported and must be disabled first),
    then the operator sets them in the environment, and `nest-db platform
    release-to-env` returns each Platform to `source = env` only where env matches
    the current version exactly. Until all of that is done, rollback below
    database-Platform support is refused.
- Keep the Tailscale path and SSH key in place until Phase 8 so both rollbacks
  stay possible. New tables and columns are additive.

## 6. Threat model

| Threat | Impact | Mitigation |
| --- | --- | --- |
| **Agent host or account compromised** | Attacker holds the agent key and acts as that UNIX account: can forge state, accounting and logs for every attempt on that Platform, and run anything as the account. Comparable to today's Mode A key theft, scoped to one Platform. | Key is per agent, per Platform, never reusable elsewhere. Rotation needs admin approval. New-source sessions are alerted on. Revoke in the Console; generation fencing ends live sessions. Every result and log segment records the agent that wrote it. |
| **Job impersonates the agent** (platform agent: jobs and agent share one UNIX account) | A user's job reads the agent key, connects from anywhere, fences out the real agent and forges transitions, accounting and logs for *other users'* attempts (settling them, releasing reservations early). Mode A never put a Controller credential where jobs could read it. | Key and journal on login-node-local storage that compute nodes do not mount, host-pinned. Sessions from new sources alerted and audited. Transitions must be monotonic and name the attempt's recorded job ID. **Residual risk:** a job running as the same account can usually log in to the login node and read the key anyway. Platform agents are therefore limited to the trusted cohort, like Mode A, where a job can already cancel or read other users' work as the shared account. User agents (Phase 7) remove the shared account. |
| **Enrolment token theft or replay** | Attacker enrols their own agent. | Single use, 15-minute TTL, bound to one Platform, stored as a hash, never logged or shown again. Enrolment lands in `pending_approval`; activation also needs a verified binding, admin approval against the reported identity, and the challenge checks wherever an independent channel exists, so a stolen token cannot activate an agent under another identity. Replay of a burned token is refused and audited. |
| **Malicious cluster user** (another account on the same login node) | Reads or tampers with the agent's files or job files. | Agent state and work directory `0700`/`0600`, `UMask=0077`. Symlinks refused; paths derived from IDs. Integrity of staged inputs and results checked by sha256. Multi-user isolation of job payloads is the site's UNIX and Slurm boundary, as today. |
| **Malicious Nest user** | Uses their job to reach other runs or the agent. | Their code runs as the Platform account in Mode A today; that trust boundary is unchanged for platform agents (trusted cohort only), plus the impersonation risk above. User agents (Phase 7) move each user to their own UNIX identity. The agent listens on no port. |
| **Controller compromise** | **Full code execution as every connected agent's account**, the same blast radius as Mode A. The typed command set is not a boundary here: the Controller supplies `input.pkl` (a pickle), the source archive and the job spec, each of which runs code on compute nodes, and that code can read the agent's key. | Honest scope: no shell command, path or network proxy through the agent, but not a sandbox. Two bounds are kept: the agent verifies worker bundles against digests pinned in its installed package or fetched from the release host, never from the Controller; and an optional operator-owned local policy file on the login node (allowed Slurm accounts, partitions and profiles) is checked on every `Submit`, so a Controller cannot widen them. Controller has no HPC SSH key once Mode A is retired. |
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
5. **Direct upload and storage ops.** Besides the open ops items in [Archive](#archive), may the agent upload results to the object store directly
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
12. **Node-local state.** Is a persistent login-node-local directory (outside the
    shared file system) available on each target Platform? If not, is the
    residual job-to-agent impersonation risk acceptable for the trusted cohort, or
    must such Platforms wait for user agents?
13. **Independent evidence for agent-only Platforms.** How can an agent-only
    Platform obtain independent Slurm accounting evidence, for example a site
    accounting API, a scheduler-signed record or an operator-run attestation?
    Until one exists, such Platforms stay pending.
