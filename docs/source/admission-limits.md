# Admission limits for the trusted pilot

This page is for operators of a Controller that runs the Execution Registry. It
lists the limits Nest applies before it submits anything to Slurm, how to choose
between Nest quotas and Slurm-authoritative admission, and how Project limits and
Platform ceilings combine.

A registry-backed Controller (`NEST_EXECUTION_REGISTRY=required`, see
[Admit submissions through the Execution Registry](execution-registry)) bounds
what each User, Project and Platform may have in flight, server-side, for
`Execute`, `SubmitJob` and environment builds. The limits sit on top of RBAC, the
Provider approval, the Platform grant and the Slurm account registry, and replace
none of them.

These are **Nest quotas**, enforced before Nest asks Slurm for anything. They are
not Slurm policy: Slurm's own associations, QoS, partition limits and fairshare
still apply to every job Nest submits, and a job Nest admits can still wait or be
refused in Slurm. Nest controls only the jobs it submits; it claims no control over
anything a User runs with their own downstream SSH access (Mode B or otherwise).
These limits bound what runs at once, not how much is used over time: Nest shows
GPU-hours used as read-only showback (see [See GPU usage](gpu-usage)), with no
budget, quota or cost attached to them.

## What is limited

| Limit | Default | Scope | Refused as |
| --- | --- | --- | --- |
| `NEST_LIMIT_ACTIVE_PER_USER` | 8 | live attempts owned by one User, across Projects and Platforms | `RESOURCE_EXHAUSTED` (`limit_active_per_user`) |
| `NEST_LIMIT_ACTIVE_PER_PROJECT` | 32 | live attempts of one Project | `RESOURCE_EXHAUSTED` (`limit_active_per_project`) |
| `NEST_LIMIT_ACTIVE_PER_PLATFORM` | 128 | live attempts on one Platform | `RESOURCE_EXHAUSTED` (`limit_active_per_platform`) |
| `NEST_LIMIT_CPU_PER_PROJECT` | no cap (1,000,000) | CPUs requested by a Project's live attempts | `RESOURCE_EXHAUSTED` (`limit_cpu_per_project`) |
| `NEST_LIMIT_GPU_PER_PROJECT` | no cap (1,000,000) | GPUs requested by a Project's live attempts | `RESOURCE_EXHAUSTED` (`limit_gpu_per_project`) |
| `NEST_LIMIT_SUBMISSIONS_PER_MINUTE` | 30 | new attempts by one User in any 60 s, finished or not | `RESOURCE_EXHAUSTED` (`limit_submissions_per_minute`) |
| `NEST_LIMIT_CPU_PER_REQUEST` | no cap (1,000,000) | CPUs of one request, every node and rank together | `FAILED_PRECONDITION` (`limit_cpu_per_request`) |
| `NEST_LIMIT_GPU_PER_REQUEST` | no cap (1,000,000) | GPUs of one request, every node together | `FAILED_PRECONDITION` (`limit_gpu_per_request`) |
| `NEST_LIMIT_NODES_PER_REQUEST` | no cap (1,000,000) | `nodes` of one request | `FAILED_PRECONDITION` (`limit_nodes_per_request`) |
| `NEST_LIMIT_WALLTIME` | `1-00:00:00` | the `--time` of one request: a function call's `@nest.remote(time=...)`, or the Platform default | `FAILED_PRECONDITION` (`limit_walltime`; `limit_walltime_unbounded` for `UNLIMITED`, `0` or no time) |
| `NEST_LIMIT_MEMORY_PER_NODE` | no cap (100,000,000M, about 95 TiB) | the `--mem` of one request on each node: a function call's `@nest.remote(memory=...)`, or the Platform's `MEMORY_PER_GPU` times its GPUs per node | `FAILED_PRECONDITION` (`limit_memory_per_node`) |
| `NEST_LIMIT_ENVIRONMENT_BUILDS` | 2 | environment builds one Controller runs at once | `RESOURCE_EXHAUSTED` (`limit_environment_builds`) |
| `NEST_LIMIT_BATCH_SCRIPTS` | `trusted` | how `SubmitJob` batch scripts are admitted; see [Batch scripts](#batch-scripts) | `FAILED_PRECONDITION` (`limit_batch_scripts_unbounded`) with `refuse` |

A CI service principal's Executions (see [CI workload identity](workload-identity))
count against `NEST_LIMIT_ACTIVE_PER_USER` and `NEST_LIMIT_SUBMISSIONS_PER_MINUTE`
for that principal on its own, apart from every User's, and against the Project,
Platform, CPU and GPU limits together with everyone else's.

Every limit is a positive bound of at most 1,000,000 (`NEST_LIMIT_WALLTIME` is a
bounded Slurm time, `NEST_LIMIT_MEMORY_PER_NODE` a Slurm memory size such as
`512G`, in whole MiB); none can be switched off one at a time, and an invalid value
stops the Controller at start with every problem listed. A live attempt is one
that is `submitting`, `submitted`, `running` or `unknown`. These are the limits of
the default policy, `NEST_ADMISSION_POLICY=bounded`; see
[Slurm-authoritative admission](#slurm-authoritative-admission) for the
alternative.

The CPU, GPU, node and memory limits have no cap by default: how much compute one request
or one Project may hold is Slurm's decision (its QoS, association and partition
limits), not a second, more conservative Nest default. An operator who wants a
Nest cap sets the variable. Requests that Slurm could never start are refused
separately by the Platform's [job shape](configuration#job-shape). Earlier
releases defaulted to 128 CPUs and 8 GPUs per request and 512 CPUs and 16 GPUs per
Project; set those values explicitly to keep them.

## Slurm-authoritative admission

Nest runs work on existing HPC infrastructure; it is not a second scheduler.
`NEST_ADMISSION_POLICY` chooses who caps compute:

| `NEST_ADMISSION_POLICY` | Compute quotas | Who decides how much may run |
| --- | --- | --- |
| `bounded` (default) | Nest enforces every `NEST_LIMIT_*` above | Nest, and then Slurm |
| `slurm` | Nest enforces none of its compute quotas | Slurm associations, QoS, partition limits, scheduling and fairshare |

Under `slurm`, Nest does **not** refuse an otherwise authorized submission for
`NEST_LIMIT_ACTIVE_PER_USER`, `_PER_PROJECT`, `_PER_PLATFORM`,
`NEST_LIMIT_CPU_PER_REQUEST`, `NEST_LIMIT_GPU_PER_REQUEST`, `NEST_LIMIT_NODES_PER_REQUEST`,
`NEST_LIMIT_CPU_PER_PROJECT`, `NEST_LIMIT_GPU_PER_PROJECT`, `NEST_LIMIT_WALLTIME`
or `NEST_LIMIT_MEMORY_PER_NODE`. It sends the request to Slurm as asked: no resource is reduced and no Slurm
policy is bypassed. Limits a Project's Owners and Admins or a platform
administrator stored in the database still apply; see
[Project usage limits and Platform ceilings](#project-usage-limits-and-platform-ceilings). A request with no bounded time (`UNLIMITED`, `0`, or none and
no Platform default) is reserved with no walltime, and the partition's
`DefaultTime` and `MaxTime` decide. So is a time too long for the reservation to
store (over about 68 years), which Slurm still accepts or refuses. When Slurm refuses a job (for example `sbatch: error: ...
Job violates accounting/QOS policy`), the call fails with that sentence when it is one of
Slurm's known ones, otherwise with `The submission failed`. The attempt is recorded
`failed`, and its reservation is released. A job Slurm
queues is reported `PENDING` until Slurm runs it.

`slurm` is not unrestricted access to the cluster. Under either policy:

| Still applies | Why |
| --- | --- |
| Authentication, `run.submit` RBAC, Provider approval, Platform grant, Slurm account and partition mapping, execution authority, rechecked in the admission transaction | authorization |
| `NEST_LIMIT_SUBMISSIONS_PER_MINUTE` | protects the Controller and Slurm controller from bursts |
| `NEST_LIMIT_ENVIRONMENT_BUILDS` | build backpressure on each Controller |
| `NEST_LIMIT_BATCH_SCRIPTS` | the batch-script trust policy is separate; `refuse` still refuses every `SubmitJob` |
| `NEST_GRPC_RATE_LIMIT_PER_*`, `NEST_GRPC_MAX_*`, transport deadlines | [Public API security](public-api-security) |
| Idempotency, durable reservation of the effective allocation, attempt fencing, unknown-outcome handling, cancellation and reconciliation | the [Execution Registry](execution-registry) |

Each attempt still records its reservation in `execution_reservations` (the
effective allocation, as in [What is reserved](#what-is-reserved)), held until
the attempt is final exactly as in [Release](#release). Reservations count
nothing toward a quota under `slurm`, but they keep showing what Nest has
in flight and attribute it, under either policy.
If the database cannot verify authorization or record the attempt, admission
still fails closed with `UNAVAILABLE`.

### Configuration rules

The Controller refuses to start when:

- `NEST_ADMISSION_POLICY` is anything but `bounded` or `slurm`;
- `NEST_ADMISSION_POLICY=slurm` without `NEST_EXECUTION_REGISTRY=required`
  (the legacy path records no reservations, so it is no substitute);
- `NEST_ADMISSION_POLICY=slurm` together with any of the nine compute-quota
  variables above, set to a non-empty value. A quota that is configured but not
  enforced would be misleading, so unset it (Compose's empty `${VAR:-}` counts as
  unset);
- `NEST_PUBLIC_PILOT=true` with anything but `bounded` (see below).

```bash
# Trusted deployment where Slurm's association/QoS caps the shared account
NEST_EXECUTION_REGISTRY=required
NEST_ADMISSION_POLICY=slurm
NEST_LIMIT_SUBMISSIONS_PER_MINUTE=30   # optional; service protection
NEST_LIMIT_ENVIRONMENT_BUILDS=2        # optional; service protection
NEST_LIMIT_BATCH_SCRIPTS=refuse        # optional; independent of the policy
```

### Trusted deployments only

`slurm` gives every authorized User whatever the Controller's Slurm account may
take, so the account's association and QoS limits are the only cap on concurrent
compute, shared by every User of that account. Under Mode A every job runs as the
Controller's UNIX identity, so Slurm's per-user limits do not tell Nest Users
apart and isolate no one. Use it where every User is trusted with the
Controller's account, and where the cluster administrator has set the account's
`GrpTRES`, `GrpJobs`, `MaxTRESPerJob` and partition limits to what the deployment
may use. Two deployments sharing one account then share Slurm's caps, which is
what [HPC capacity](multi-environment#hpc-capacity) asks for anyway.

The public pilot (`NEST_PUBLIC_PILOT=true`) and the hosted deployments rely on
bounded admission, so the pilot refuses `slurm` at start. Keep hosted Main and
Release on `bounded`. Before they could use `slurm`, a reviewed policy would need
at least: scheduler-side evidence of the account's association/QoS limits
(`sacctmgr show assoc`, `sacctmgr show qos`) and the approved allocation they
enforce; an aggregate policy for accounts shared between deployments; and negative
tests that show a request above the approved allocation is refused or held by
Slurm, not just by Nest.

### Diagnostics

The Controller's `controller.started` audit record carries `admission_policy`,
and under `slurm` it logs a warning at start. Each `execution.admit` record and
the `Submission admitted` log line carry `admission_policy` and `quota_enforced`
(always `false` under `slurm`). Each reservation's `limits` names its `policy` and
lists only the limits that were enforced.

### Switching and rollback

Switching is a configuration change; no migration or data change is needed.
From `bounded` to `slurm`, unset the compute-quota variables, set
`NEST_ADMISSION_POLICY=slurm` and redeploy (recreate the container; a restart
does not change its environment). Live attempts keep their reservations. To go
back, set `bounded` (or unset it) and the quotas you want, and redeploy: attempts
admitted under `slurm` stay counted, so new admissions may be refused until
enough of them finish. A Controller older than this setting ignores
`NEST_ADMISSION_POLICY` and enforces its `NEST_LIMIT_*` defaults.

## Project usage limits and Platform ceilings

The `NEST_LIMIT_*` variables are one deployment-wide setting. On top of them, a
Project's Owners and Admins may set the Project's **own** limits in the Console
(*Project → Usage limits*), and platform administrators set a **ceiling** per
Platform that no Project may go above. They are stored in the database
(`project_usage_limits`, `platform_limit_ceilings`, migration
`0025_project_usage_limits`), take effect at the next admission, and need no
redeploy.

| Limit | Console label | Kind |
| --- | --- | --- |
| `gpu_per_request` | GPUs per job | per request |
| `cpu_per_request` | CPUs per job | per request |
| `nodes_per_request` | Nodes per job | per request |
| `walltime_seconds` | Wall time per job | per request, in seconds (set in minutes in the Console) |
| `gpu_per_project` | GPUs in use | held by the Project's live attempts |
| `cpu_per_project` | CPUs in use | held by the Project's live attempts |
| `active_per_project` | Jobs in flight | the Project's live attempts |

A Project value applies either on every Platform or on one Platform the Project
is granted. Values are whole numbers from 1 to 1,000,000 (wall time: up to
100,000,000 s). The per-User, per-Platform and per-minute limits stay
deployment-only.

### Who may change them

| Who | May |
| --- | --- |
| Project Owner, Admin | read; set and clear the Project's own limits, up to each Platform's ceiling, except a value a platform administrator set |
| Member, Viewer | read only |
| Platform administrator | set and clear ceilings; override or clear any Project's limits through the [privileged API](privileged-api), with a reason, still within the ceilings. An override is locked (see below) |
| Anyone else | nothing: another Project's limits are answered as not found |

Each check runs on the server on the caller's role **at the time of the call**,
deny-by-default: a demoted or removed Admin, a disabled User or a CLI session
cannot change anything, and a Platform the Project is not granted, or a forged
Platform or Project ID, is refused as not found. Changes are optimistic: each
write names the version it read (`expected_version`, `0` for none), and a write
based on an older version is refused with `409 version_conflict` instead of
overwriting someone else's change. A Platform value above that Platform's
ceiling is refused with `409 above_platform_ceiling`. A Project-wide value is
not refused against any ceiling; the ceiling still applies on its Platform at
admission.

A platform administrator's override **locks** the value it sets. While it is
locked, the Project's Owners and Admins cannot raise, lower or clear it: the
Console shows it read-only, marked *Set by a platform administrator*, and a
direct API call is refused with `409 locked_by_platform_override` (with the
row's `current_version`) and recorded as a denial in the audit log. Only a
platform administrator may change it, which keeps it locked, or clear it
through the privileged API; once it is cleared, the Project's admins may set
that limit again. The lock is enforced by the database too: a write to a locked
row, or one that locks a row, is refused unless its transaction is marked as an
override. The Project's other limits stay theirs to change.

### The effective limit

Admission applies, for each limit, the **smallest** of:

1. the Project's value (Project-wide, and for the Platform being used);
2. that Platform's ceiling;
3. the deployment's `NEST_LIMIT_*` value.

For the per-request limits every candidate bounds the one request. For
`*_per_project` limits, a Project-wide value and the deployment's bound all of
the Project's live attempts, while a Platform value and that Platform's ceiling
bound only its attempts on that Platform. Where two candidates are equal, the
refusal names the Project, then the ceiling, then the deployment.

The values are read inside the admission transaction (step 2 of
[Reservations](#reservations)) with share locks on the rows read, so a change
committed before the admission is applied, a change in progress is waited for,
and two replicas never see different limits for one admission. Each
reservation's `limits` records the effective values and their source:

```json
{"policy": "bounded", "...": "...",
 "effective": [{"limit": "gpu_per_project", "value": 4, "source": "project", "scope": "project"}]}
```

A refusal names its source in the status message ("the Project's own limit of
4", "this Platform's ceiling of 8") and in the `execution.admit` record
(`limit_source`: `project`, `platform_ceiling` or `deployment`; `limit_scope`
for a per-Project limit). Refusals of per-request limits are
`FAILED_PRECONDITION`; per-Project limits are `RESOURCE_EXHAUSTED`, as above.

**Lowering a limit never cancels or releases anything.** Attempts already
admitted keep running and keep their reservations; new admissions are refused
until enough of them finish. Raising a limit admits new work at once.

### Under `NEST_ADMISSION_POLICY=slurm`

Under `slurm` the deployment's compute quotas are not enforced, but **limits set
in the database are**: a Project's own limits and the Platform ceilings still
refuse work above them. They are an explicit choice by the Project's Owners and
Admins or a platform administrator, not a configured default, so Nest honours
them under either policy. A Project with a wall-time limit (its own or a
ceiling) refuses requests with no bounded time even under `slurm`. Slurm's
associations, QoS and partition limits apply on top as always.

### Read the limits and current use

A client that queues work can read what admission enforces for its Project, on
the Controller's Platform, instead of learning a limit from a refusal:

```bash
nest limits          # or: nest limits --json
```

```python
import nest

view = nest.project_limits()  # the Project .remote() would use
view.remaining("gpu_per_project")  # GPUs left now; None if Nest sets no cap
view.usage.gpus, view.usage.active_runs  # what the Project's live attempts hold
```

Both call `GetProjectLimits`. It needs the Execution Registry, and a Controller
that predates it is reported as unable to report limits. A User needs
`run.read` in the Project (every role has it); a
[CI service principal](workload-identity) needs its `run.read` grant.

| Field | Meaning |
| --- | --- |
| `limits[].name`, `limit`, `source` | each enforced limit and where it comes from: `project`, `platform_ceiling` or `deployment` |
| `limits[].scope` | `request` (one call), `project` (the Project's live attempts on every Platform), `platform` (those on this Platform) or `caller` (your own, in every Project) |
| `limits[].in_use` | what counts against it now; unset for a per-request limit |
| `usage`, `platform_usage` | the Project's live active Runs, CPUs and GPUs, on every Platform and on this one |

A name with both a Project-wide and a Platform bound has an entry for each, and
`remaining()` takes the tighter one. The reported names are
`active_per_user`, `active_per_project`, `cpu_per_project`, `gpu_per_project`,
`cpu_per_request`, `gpu_per_request`, `nodes_per_request` and
`walltime_seconds`; one of these with no entry is not capped by Nest. While Nest
enforces a walltime bound it is always listed, even at its largest value, because
a call must then have a bounded time.
The counts are admission's own: an attempt counts until the Controller records it
final, which for a job nothing asks about can lag Slurm until the settle sweep.
They are advisory, since other members submit too, so every call is still
admitted again.

Only your Project's totals are reported: no execution, member, other Project or
Slurm account. `NEST_LIMIT_ACTIVE_PER_PLATFORM`, which counts every Project's
Runs, the submission rate and the per-node memory limit are not reported. The
per-GPU-type caps are in
[`nest gpu-types list`](gpu-types), which service principals can't call.

### What these limits are not

They are Nest admission limits, not Slurm policy. Slurm may still queue or
refuse admitted work. Projects that share a Slurm account share that account's
association limits, so one Project's work can use up the account before another
reaches its own Nest limit; overcommitting the account (Project limits that add
up to more than it allows) is allowed, and the account's `GrpTRES` decides. Nest
counts only what it submits.

## What is reserved

Limits count what Slurm is asked to allocate, not only the counts in the RPC.

- **`Execute`.** The Controller pins the worker job with `--nodes=1 --ntasks=1` and
  an explicit `--cpus-per-task`, which override the worker script's own counts.
  It reserves the request's GPUs per node and CPUs, or the worker script's
  defaults where the request asks for `0`: **1 GPU and 1 CPU**. A CPU-only call
  on the Platform's [CPU partition](configuration#cpu-only-calls) is submitted
  with `--gpus-per-node=0` and reserved with **no GPU**. Anywhere else it holds,
  and is charged, one GPU, because `scripts/worker.sbatch` requests one, unless
  the Platform refuses such calls (`CPU_ONLY_ON_GPU_PARTITION=refuse`,
  `cpu_only_on_gpu_partition`). That GPU is not visible to the function (see
  [Run functions on GPUs](gpus)). The attempt's `cpu_only` option records which
  applied and how many GPUs the job holds. On a
  [CPU-only Platform](configuration#cpu-only-platforms) (`GPU=none`) every job is
  reserved with **no GPU** and a call asking for GPUs is refused
  (`platform_has_no_gpu`) before any limit is evaluated, so GPU limits and
  per-type caps never apply there; CPU, memory, node, walltime and job limits do.
- **Distributed `Execute` (`nodes=N`).** The whole job: `--nodes=N
  --ntasks-per-node=R --gpus-per-node=G --cpus-per-task=C`, with one rank per GPU
  (`R = G`, or one CPU-only rank per node), reserved as `N × G` GPUs, `N × R × C`
  CPUs and `N` nodes. The per-request and per-Project limits count those totals.
  See [Run distributed functions on several nodes](multinode).
- **`Execute` with an environment.** A cache miss runs the build job
  (`scripts/environment-smoke.sbatch`: one node, 10 minutes, and the Platform's
  [build allocation](configuration#environment-build): by default no GPU and
  4 CPUs) before the worker, within the same attempt. Since admission cannot know
  in advance whether the cache is warm, it reserves the larger of the two
  allocations, GPUs and CPUs each: by default the worker's GPUs (at least 1),
  at least 4 CPUs and at least 10 minutes. A Platform that sets
  `ENV_BUILD_GPUS` or `ENV_BUILD_CPUS` is reserved those values instead, so the
  reservation always matches what the build job asks Slurm for.
- **Walltime of a call.** `@nest.remote(time=...)` (`ExecuteRequest.time`) is the
  worker job's `--time`, reserved with the attempt; without it, the Platform's
  `NEST_SLURM_TIME`. With an environment, the larger of that and the build's 10
  minutes is reserved; the build itself keeps its own limit. A function call never
  runs unbounded: the SDK and the Controller refuse `time` of `0` or `UNLIMITED`
  (`INVALID_ARGUMENT`, `invalid_time`) before authorization, under either policy.
  Under `bounded`, a time above `NEST_LIMIT_WALLTIME` is refused
  (`limit_walltime`) before the execution is registered, so nothing is recorded,
  reserved or sent to Slurm. A Project's *Wall time per job* limit or a Platform
  ceiling ([Project usage limits](#project-usage-limits-and-platform-ceilings)) lowers that
  bound the same way, under either policy. Under `slurm`, `NEST_LIMIT_WALLTIME`
  itself is not enforced; on the legacy path (`NEST_EXECUTION_REGISTRY=legacy`)
  Nest sets no ceiling at all, and the partition's and QoS's limits decide. This
  is how a pilot runs long work without trusted batch scripts: the call's whole
  allocation, time included, stays known to admission.

  `NEST_LIMIT_WALLTIME` is therefore the longest job **any user** can choose, not
  only the bound of the operator's own default. Its default is one day. Set it to
  the longest function call you will allow (for example `01:00:00` for a
  35-minute evaluation) before deploying a Controller that accepts `time`.
- **Memory of a call.** `@nest.remote(memory=...)` (`ExecuteRequest.memory`) is
  the worker job's `--mem` on each node, in place of the Platform's
  `MEMORY_PER_GPU` times its GPUs per node. Memory is not a pooled quota: it is
  not summed per Project and not stored with the reservation, but each attempt's
  options record the requested size and the Platform value it replaced, and the
  admission audit record its `memory_mb`. Under `bounded`, a single-process call
  without `memory=` on a Platform without `MEMORY_PER_GPU` is submitted with the
  worker script's default passed explicitly (`--mem=1024M`, recorded as a
  `worker` default), so the limit counts what Slurm is asked for even if a
  deployed script was edited. Under `bounded`, a memory per node above
  `NEST_LIMIT_MEMORY_PER_NODE`, whether the call set it, `MEMORY_PER_GPU`
  derived it or it is that worker default, is refused (`limit_memory_per_node`)
  before the execution is registered: a limit below 1G therefore needs
  `memory=` on every call or a `MEMORY_PER_GPU` that fits. Under `slurm` and on
  the legacy path, no `--mem` is added and Slurm's partition and QoS
  limits decide (`sbatch` refuses a node size no node has). The SDK and the
  Controller refuse `0`, `K` sizes and fractions (`INVALID_ARGUMENT`,
  `invalid_memory`) under either policy. The environment build keeps its own
  memory. Until an operator sets `NEST_LIMIT_MEMORY_PER_NODE`, any user may ask for
  as much memory per node as Slurm grants; set it before deploying a Controller
  that accepts `memory` if Slurm's own limits are not enough.
- **Account.** The environment build is charged to the same Slurm account and partition that admission authorized and recorded for the attempt, never to the Platform Profile's default account. The one exception is a partition the operator names in the Platform's `ENV_BUILD_PARTITION`: the build then runs there, still under the attempt's account.
- **`SubmitJob`.** See [Batch scripts](#batch-scripts).

The per-request bounds (`*_PER_REQUEST`, `WALLTIME`) apply to these effective
values too, so a request that asks for nothing can still exceed a per-request
CPU bound below the build's CPUs (4 by default) when it needs an environment
build.

### Batch scripts

A `SubmitJob` script is a file on the cluster whose own `#SBATCH` directives
(`--nodes`, `--ntasks-per-node`, `--gres`, `--gpus`, `--array`, `--mem`, ...)
can allocate far more than the request's `gpu` and `cpu`. Command-line flags
override only the same options, and Nest does not read the script, so no
admission limit can bound its allocation. Nest therefore makes no claim to:

- `NEST_LIMIT_BATCH_SCRIPTS=trusted` (the default, which keeps the existing
  private deployment's `SubmitJob` working): batch jobs are admitted. They count
  against the active-attempt and per-minute limits, and reserve the counts they
  asked for, but the reservation is recorded with `bounded = false` and the
  audit record with `quota_enforced: false`. The CPU and GPU sums do not bound
  what those jobs hold.
- `NEST_LIMIT_BATCH_SCRIPTS=refuse`: every `SubmitJob` is refused before anything
  is registered. **Set this for a bounded pilot.** `Execute` is unaffected.

Worker jobs ask for `--mem` per node when the call sets
`@nest.remote(memory=...)` or the Platform sets `NEST_SLURM_MEMORY_PER_GPU`;
otherwise a single-process worker job gets the worker script's
`#SBATCH --mem=1G` (passed explicitly as `--mem=1024M` under `bounded`), and a
distributed call (`nodes=`) is refused
(`shape_memory_unset`). Under `bounded`, `NEST_LIMIT_MEMORY_PER_NODE` bounds the
memory per node; see [What is reserved](#what-is-reserved). Repeated requests are bounded by the per-minute limit and the
[per-User RPC rate limit](public-api-security); an idempotent retry of a request
Slurm already accepted is answered with the existing job and reserves nothing.

The status message names the limit, the current use and the bound, and says that
nothing was submitted. The SDK does not retry `RESOURCE_EXHAUSTED`.

## Reservations

Admission and reservation are one step. In the transaction that records the
`submitting` attempt ([`db.ExecutionRegistry.begin_attempt`]) the Controller:

1. checks the per-request bounds (also before registering anything);
2. rechecks that the submitter's session is still valid (a session rotated by a
   refresh counts while its family is live), the User active, and their
   membership one that may submit, together with the Platform grant, the login
   node, the Slurm account link and the Provider approval, share-locking each,
   and reads the Project's own limits and the Platform's ceilings
   ([Project usage limits](#project-usage-limits-and-platform-ceilings)), share-locking the
   rows read;
3. takes the exclusive `nest.admission` advisory lock, so admissions on every
   replica sharing the database apply one after another;
4. counts the reservations held by live attempts and refuses if this one would
   exceed a limit;
5. records the attempt's reservation (`execution_reservations`: owner, Project,
   Platform, CPUs, GPUs, walltime and the limits in force) and commits.

Only then does the Controller build the environment, stage the payload and run
`sbatch`. A refused or failed admission rolls back: no attempt, no reservation,
nothing on the cluster. When the database cannot answer, admission fails closed
with `UNAVAILABLE` (`database_unavailable`). A request refused at step 4 leaves
its execution registered and `pending`, so a retry with the same idempotency key
can proceed once there is room.

### Release

A reservation is never released by a counter. It is held exactly while its
attempt is live, so it is released once, when the attempt reaches a final state,
however many times that state is observed:

| Outcome | Attempt | Reservation |
| --- | --- | --- |
| Job completed, failed, timed out in Slurm, or was cancelled, as Slurm reports | `succeeded`, `failed`, `cancelled` | released |
| Refused by Slurm, or SSH failed before `sbatch` | `failed` | released |
| Job completed, but its result exceeds the RPC message bound | `failed` (`result_too_large`) | released |
| Environment build failed in Slurm, or nothing was built (staging or readiness check failed before a build job) | `failed` | released |
| Environment build timed out, its status could not be read, or its `sbatch` outcome is unknown | `unknown` (`environment_build_unknown`) | **held** until reconciled: the build job may still run |
| Client cancelled or its deadline passed before a side effect | `failed` (`client_gone`) | released |
| `sbatch` may have run but no job ID arrived | `unknown` | **held** until `nest-db execution reconcile` |
| Controller stopped before a job ID arrived | `unknown` after recovery | **held** until reconciled |
| `Execute` timed out, or the client went away, after `sbatch` | `submitted` | **held** until Slurm reports the job finished |
| `CancelJob` | unchanged until Slurm reports `CANCELLED` | **held** until then |
| Status query fails, or Slurm no longer knows the job | unchanged | **held** |

No timeout, RPC disconnect or restart releases a reservation whose job may be
running. To release reservations of jobs that finished while nobody asked for
their status, the recovery sweeper (every 5 minutes) also queries Slurm for
`submitted` and `running` attempts of the served Platform that have not changed
for `NEST_RESULT_TIMEOUT` + 2 × `NEST_SSH_TIMEOUT` + 60 s and that no RPC of this
Controller is waiting on, at most 50 per sweep, each sweep resuming after the last attempt the previous one queried, so jobs that stay pending or unreadable never keep later ones from being settled ([`admission.RegistryAdmission.settle`]).
With `NEST_OBSERVE_INTERVAL` set, a batched pass also asks Slurm for every live
attempt once per interval, without that wait, and releases a finished run's
reservation within one interval (see
[Observation of live attempts](configuration#observation-of-live-attempts)).

### Remaining lifecycle limitations

- A job Slurm has forgotten (past `MinJobAge`, with no accounting) keeps its
  reservation until an operator reconciles or finishes the attempt. `nest-db
  execution list` shows such attempts.
- An application error in the user's function completes the Slurm job and is
  recorded `failed` (`remote_application_error`); the reservation is released
  either way. See [Application failures](execution-registry#application-failures).
- A blocking `Execute` whose client goes away is not cancelled in Slurm, and it
  holds a Controller thread while its job runs. A
  [detached execution](detached-executions) returns at once and can be cancelled.
- Environment-build slots are per Controller replica and held in memory, and are
  freed once the build call returns. What bounds builds across replicas and
  restarts is the attempt's durable reservation, which covers the build's
  allocation and stays held (`unknown`) whenever the build may still be running.
  The build's Slurm job ID is in the attempt's `error_message` and in the
  `execution.environment_build_unknown` audit record. Once Slurm shows that job
  finished, reconcile with `nest-db execution reconcile ATTEMPT --not-submitted`
  (the worker never ran).
- The legacy path (`NEST_EXECUTION_REGISTRY=legacy`) enforces no admission
  limits; the Controller says so at start. Use it only for trusted Mode A. It is
  not Slurm-authoritative admission, which keeps the registry.

## Audit and observability

Every admission writes an `execution.admit` record to the
[security audit log](audit-log): `succeeded` with the execution, attempt,
Platform, account, CPUs, GPUs and walltime, or `denied` with the reason
(`limit_*`, `submitter_not_authorized`, `provider_denied`, ...) and, for a
limit, `limit`, `current`, `requested` and `limit_source` (with `limit_scope`
for a per-Project limit). Changes to Project limits and Platform ceilings are
recorded as `project.limits.*` and `platform.limit_ceiling.*`. Records carry the actor, session and
Project, never a token or a payload. The Controller's start record names the
policy (`admission_policy`), and the log line `Submission admitted` carries the
reservation, `admission_policy` and `quota_enforced`; the limits in force are in
each reservation's `limits`.

To see what is held now:

```sql
SELECT r.project_id, r.owner_user_id, a.status, r.cpu, r.gpu, r.walltime_seconds
FROM execution_reservations r JOIN execution_attempts a ON a.id = r.attempt_id
WHERE a.status IN ('submitting', 'submitted', 'running', 'unknown');
```

[`db.ExecutionRegistry.held_reservations`] gives the totals.

## Upgrade and rollback

`nest-db upgrade` applies `0018_admission_reservations`. It adds the
`execution_reservations` table and backfills a reservation (CPUs and GPUs, no
walltime) for every attempt that is live at the time, so the first admission
after the upgrade counts them. It changes no existing row.

`0025_project_usage_limits` adds `project_usage_limits` and
`platform_limit_ceilings`, empty: admission is unchanged until someone sets a
limit or a ceiling. An older Controller refuses to start on the new schema, as
for every migration.

To loosen limits, raise the `NEST_LIMIT_*` values and redeploy; no data changes.
Project limits and ceilings change in the Console or the privileged API, with no
redeploy.
To roll the Controller back, take a backup before `nest-db upgrade` as usual:
Nest has no down-migrations, and an older Controller refuses to start on a schema
with a migration it lacks, so restore that backup and deploy the previous image
(see [Store Controller records in PostgreSQL](database)). The older release
ignores the `NEST_LIMIT_*` variables.
