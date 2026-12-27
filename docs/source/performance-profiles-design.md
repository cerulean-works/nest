# Design: benchmark-driven Slurm performance profiles

> [!WARNING]
> **Design proposal for Stage A of
> [#167](https://github.com/cerulean-works/nest/issues/167); nothing on this page
> changes what Nest runs.** It audits today's launch and resource defaults, lists
> what is known about the first target Platform, drafts a versioned profile
> evidence schema that extends the existing
> [Platform Slurm profiles](slurm-options#platform-slurm-profiles), and plans the
> benchmark. Running the benchmark (Stage B) needs a separate operator approval;
> changing any default (Stage C) needs reviewed Stage B evidence.

This page is for maintainers, reviewers and the operator who will approve Stage B.
It builds on [Benchmark Slurm launch settings](performance-profiles), which
documents the harness in `benchmarks/slurm-profiles/` and its runbook, and on
[Structured Slurm options](slurm-options) (#166), which owns the option vocabulary,
the resolution order and `NEST_PLATFORM_<ID>_SLURM_PROFILES`. Nothing here defines
a second option model or a second configuration setting.

Every site, partition, account, node and path below is a placeholder. The
Platforms are called the **first target Platform** (H200-class GPU nodes) and a
**contrasting Platform** (synthetic, for portability tests only).

## Summary

| Question | Answer in this design |
| --- | --- |
| What does Nest launch today? | One process per job, or one rank per GPU through `srun` for `nodes=`; no CPU, memory or GPU binding flags, no NCCL variables; every Platform's default Slurm profile is `native`, which sets nothing ([section 1](#1-audit-of-todays-launch-and-resource-defaults)). |
| What do we know about the first target Platform? | GPU model, driver API, task plugins, usable CPUs per node, memory per GPU and the HCAs are operator-reported; GPUs per node is inferred; CPU topology, SMT, NUMA, Slurm and Apptainer versions and the transport NCCL actually uses are unknown ([section 2](#2-topology-and-capability-inventory)). |
| What is a performance profile? | An operator `SLURM_PROFILES` entry, unchanged, plus a separate versioned **evidence document** that says which capabilities it needs, where each value came from and which report measured it ([section 3](#3-draft-profile-evidence-schema)). |
| How is a profile chosen at run time? | As today: request, then Project default, then the Platform's profile, then native omission, per field. Profile selection never grants authority. Benchmark evidence may justify only `srun` step defaults; a profile's existing allocation defaults (`sbatch.qos`, `sbatch.exclusive`) are operator policy and are carried over unchanged. |
| What runs in Stage B? | A single-node matrix of CPU/NUMA binding, distribution and CPUs-per-rank variants, then a two-node NCCL matrix, inside fixed allocations with warm-up, repeated trials and a balanced order ([section 4](#4-benchmark-plan)). |
| What must the operator decide? | The facts in [Open facts](#open-facts-the-operator-must-supply), the CPU partition setting, and the Stage B budget in the [approval checklist](#46-stage-b-budget-and-approval-checklist). |

## 1. Audit of today's launch and resource defaults

Audited on `dev` at `2cc2833`. Line numbers refer to that revision.

### 1.1 Allocation (`sbatch`)

| Setting | Default | Where |
| --- | --- | --- |
| SDK resource inputs | `gpu=0`, `cpu=0` (meaning "the Platform's default") | `src/nest/remote.py:375-376` |
| Script defaults | `--gpus-per-node=1`, `--cpus-per-task=1`, `--mem=1G`, `--time=00:05:00`, and a default `--partition` directive | `scripts/worker.sbatch:2-8` |
| Controller mirror of the script defaults | `WORKER_DEFAULT_GPUS = 1`, `WORKER_DEFAULT_CPUS = 1`, `WORKER_DEFAULT_MEMORY_MB = 1024` | `src/nest/backends/slurm.py:122-131` |
| Platform time limit | `TIME`, default `00:05:00` | `src/nest/config.py:324` |
| Single-process task layout | `--nodes=1 --ntasks=1` | `src/nest/backends/slurm.py:1887-1888` |
| Distributed task layout | `--nodes=N --ntasks-per-node=G` (one rank per GPU; one per node for `gpu=0`) | `src/nest/backends/slurm.py:921-929`, `1882-1886` |
| GPUs | `--gpus-per-node=G`, typed when an explicit GPU type is enforced; `--gpus-per-node=0` only for a CPU-only call on the CPU partition | `src/nest/backends/slurm.py:923`, `1893-1902` |
| CPUs per task | the call's `cpu`; else `1`; for a distributed rank the Platform's `DISTRIBUTED_CPUS` (default `1`) | `src/nest/backends/slurm.py:925-929`, `src/nest/config.py:730` |
| Memory per node | the call's `memory=`; else, for `gpu=0`, CPUs × `MEMORY_PER_CPU`; else GPUs × `MEMORY_PER_GPU`; else the script's `1G` (refused for a distributed call) | `src/nest/backends/slurm.py:931-939`, `check_worker_shape` |
| Placement | `WORKER_EXCLUDE` as `--exclude` on every worker job | `src/nest/backends/slurm.py:1907-1916` |
| Allocation options | `--qos`, `--account`, `--exclusive` only when the profile permits them and the Project's account is granted them | `src/nest/backends/slurm.py:1928`, `src/nest/slurm_options.py:829-957` |
| Environment build | no GPU, 4 CPUs, `00:10:00`, on the call's partition unless `ENV_BUILD_PARTITION` | `src/nest/config.py:321`, `732-735`; `src/nest/backends/slurm.py:816-832` |

### 1.2 Step launch (`srun`) and runtime

| Setting | Default | Where |
| --- | --- | --- |
| Single-process step | none: the function runs in the batch step | `scripts/worker.sbatch:430-433` |
| Rank step | `srun --kill-on-bad-exit=1 --ntasks-per-node=G --cpus-per-task=$SLURM_CPUS_PER_TASK`, plus the resolved structured step options | `scripts/worker.sbatch:528-532` |
| CPU binding, memory binding, distribution, SMT hint | nothing passed, so Slurm's own defaults and the site's `TaskPlugin` apply | `scripts/worker.sbatch:528-532` |
| GPU visibility | every rank sees all GPUs Slurm allocated to its node (`CUDA_VISIBLE_DEVICES` copied into Apptainer with `--nv`) and selects `LOCAL_RANK` | `scripts/worker.sbatch:258-312`, `380-405` |
| Rank environment | `RANK`, `LOCAL_RANK`, `NODE_RANK`, `WORLD_SIZE`, `LOCAL_WORLD_SIZE`, `NNODES`, `MASTER_ADDR`, `MASTER_PORT` (20000 + job ID mod 10000) | `scripts/worker.sbatch:390-397`, `450` |
| Container environment | `apptainer exec --cleanenv`; host `NCCL_*` variables are not passed in (the worker logs their names) | `scripts/worker.sbatch:140-149`, `478-480` |
| NCCL variables | none set by Nest | `scripts/worker.sbatch` (no `NCCL_` exports) |
| Interconnect preflight | `warn` by default, 60 s, every GPU call: a direct probe for a single-node call, one probe task per node with its own `srun --ntasks-per-node=1 --cpus-per-task=1` for a multi-node call; skipped for CPU-only calls; step options never reach it | `src/nest/interconnect.py:66-67`, `scripts/worker.sbatch:463-538` |

### 1.3 Slurm profiles and resolution

| Setting | Default | Where |
| --- | --- | --- |
| Platform profiles | only `native`, version 0: no defaults, every step option overridable, no allocation option | `src/nest/slurm_options.py:505`, `567` |
| Operator setting | `NEST_PLATFORM_<ID>_SLURM_PROFILES` or `_FILE`, read at startup; unknown keys are refused | `src/nest/config.py:362-363`, `src/nest/slurm_options.py:571-655` |
| Resolution | per field: permitted request, Project default, profile, native omission; step defaults never apply to a single-process call; `hint` and `cpu_bind` are one exclusive group | `src/nest/slurm_options.py:829-957` |
| Provenance | each attempt records every resolved option with its origin, and `slurm.profile` (ID, version, how it was chosen) | `src/nest/admission.py:540-555` |

### 1.4 CPU-only calls

A CPU-only call (`gpu=0`) does not always hold no GPU. What it gets depends on two
Platform settings:

| Platform setting | What a `gpu=0` call gets | Where |
| --- | --- | --- |
| `CPU_PARTITION` set (needs the Execution Registry unless it is the default partition) | Routed to that partition, `--gpus-per-node=0`, no GPU held | `src/nest/config.py:3166-3183`, `src/nest/admission.py:2090-2091`, `src/nest/backends/slurm.py:923`, `1900-1902`, `3064` |
| No `CPU_PARTITION`, `CPU_ONLY_ON_GPU_PARTITION=hold_gpu` (the default) | Runs on the GPU partition **holding the worker's default GPU**, reserved and charged; the Controller warns at startup | `src/nest/config.py:879-882`, `src/nest/admission.py:2092-2093`, `src/nest/controller.py:3335` |
| `CPU_ONLY_ON_GPU_PARTITION=refuse` | Refused (`cpu_only_on_gpu_partition`) before anything is submitted | `src/nest/admission.py:2094-2100`, `src/nest/controller.py:1599-1630` |
| Memory without `MEMORY_PER_CPU` | `MEMORY_PER_GPU` × the default GPU, even when no GPU is held | `src/nest/backends/slurm.py:931-937` |

Inside the job the worker never exposes a GPU to a CPU-only call: it sets
`CUDA_VISIBLE_DEVICES=` and omits `--nv`, logging any GPU the job holds anyway
(`scripts/worker.sbatch:258-268`).

> [!NOTE]
> **Pending operator answer.** Whether the first target Platform gets a
> `CPU_PARTITION` (and with it `MEMORY_PER_CPU` and the partition's own
> `CPUS_PER_NODE` and `MAX_TIME`) is waiting for the operator. Until it is set,
> CPU-only calls there hold a GPU, and the benchmark plan below treats CPU-only
> launch tuning as out of scope: a CPU-only result measured on a GPU node says
> nothing about a CPU partition's nodes.

### 1.5 What the audit means for profiles

- A profile can set the five `srun` step options and, as defaults, the allocation
  options `sbatch.qos` and `sbatch.exclusive`. Those still have to be granted to
  the Project's account. `sbatch.account` is request-only and no profile can set
  it. A profile cannot set CPUs per rank, SMT,
  memory, the partition or environment variables. Findings about those feed the
  Platform's shape settings (`DISTRIBUTED_CPUS`, `MEMORY_PER_GPU`,
  `MEMORY_PER_CPU`, `CPU_PARTITION`) through a normal configuration review, not a
  profile.
- Step defaults reach only distributed calls. Allocation defaults (`sbatch.qos`,
  `sbatch.exclusive`) reach **every** call, including single-process ones, and
  change what Slurm allocates. So this design limits benchmark-driven defaults to
  measured `srun` step options. A change to a profile's allocation defaults, or to
  a shape setting, is a separate configuration change with its own review, and it
  is never justified by this benchmark alone. A profile change that touches only
  `srun` defaults cannot affect a single-process call.
- Because `--cleanenv` drops host `NCCL_*` variables and the option model has no
  environment option, NCCL tuning by variable is outside every profile. The
  benchmark records NCCL's defaults; any NCCL setting is a separate reviewed
  contract.

## 2. Topology and capability inventory

Sources: the [benchmark page](performance-profiles), the
[interconnect preflight](multinode) and runtime image notes, the job-shape settings
example in [configuration](configuration), and the earlier Stage A baseline
profile. No new site inspection was done for this page.

Origin legend: **operator-reported** (from operator or owner evidence, not
independently measured by Nest), **recorded** (written by a Nest job or probe and
kept, with the record cited), **design-doc** (stated in Nest's own docs),
**assumed** (inferred, not observed), **unknown**. No fact below is upgraded beyond
the origin the earlier Stage A baseline profile gave it.

### First target Platform (H200-class GPU nodes)

| Fact | Value | Origin |
| --- | --- | --- |
| GPU model | NVIDIA H200 | operator-reported (worker jobs cited in the Design Doc acceptance record for #71) |
| CUDA driver API | 13.0 | operator-reported (worker log cited in the same record) |
| Runtime architecture | x86_64 (canonical runtime image; its digest is in the Platform's runtime manifest) | design-doc ([Run distributed functions on several nodes](multinode)) |
| Slurm task plugins | `task/cgroup,task/affinity`, cgroup v2, `ConstrainDevices=yes` | operator-reported (site policy evidence) |
| Usable CPUs per node | 104 (`CPUEfctv`) | operator-reported (configuration table) |
| Memory per GPU | 200G (configured value, not physical memory) | operator-reported |
| RDMA devices | eight InfiniBand HCAs (one per GPU) and two RoCE ports on a bonded Ethernet interface | operator-reported (read-only probe described in [multinode](multinode)) |
| Verbs stack in the runtime | packaged in the current image; an older image lacked it and its preflight reported `WARN` | design-doc ([runtime image](runtime-image)); the `WARN` is operator-reported |
| GPUs per node | 8 | **assumed** (from one HCA per GPU) until the Stage B `probe` measures it; the draft matrix's eight ranks per node rely on it |
| Shared account GPU cap | an account-wide `MaxTRESPA` GPU limit shared with every user of the account | operator-reported |
| CPU model, sockets, cores per socket, threads per core (SMT) | — | **unknown** |
| NUMA nodes per node, GPU-to-NUMA and HCA-to-NUMA affinity | — | **unknown** |
| Slurm version, Apptainer version, `SelectTypeParameters`, default `--cpu-bind` | — | **unknown** |
| GPU interconnect inside a node (NVLink/NVSwitch topology) | — | **unknown** |
| NCCL version | per user project (bundled with PyTorch) | recorded per run by the harness |
| Transport NCCL actually uses between nodes | — | **unknown**: visible HCAs and a `PASS` preflight show the stack is present, not that NCCL uses it |
| CPU partition for CPU-only calls | — | **pending operator answer** |

Other sites, including Arm GPU nodes, need their own inventory and profile: the
runtime image is x86_64 and no value above carries over.

### Contrasting Platform (synthetic)

`benchmarks/slurm-profiles/profiles/synthetic-contrast.json` describes a CPU-only
Platform without `task/affinity` but with SMT and four NUMA nodes. It contains no
measurements and is used only to test that the same candidate settings resolve
differently (there, every binding and hint is unsupported). It must never be
reviewed or enabled.

### Open facts the operator must supply

Before Stage B is approved, or measured by its first `probe` step if the operator
prefers:

1. Sockets, cores per socket, threads per core and NUMA nodes per node
   (`lscpu`, `numactl --hardware`).
2. GPU, HCA and CPU NUMA affinity (`nvidia-smi topo -m`).
3. Slurm version, `TaskPlugin`, `TaskPluginParam`, `SelectTypeParameters`, and
   whether a site default `--cpu-bind` applies (`scontrol show config`).
4. Apptainer version on the compute nodes.
5. Whether `--threads-per-core`, `--hint` and `--mem-bind=local` are permitted by
   site policy (a job submit plugin can refuse them).
6. The partition, account, QoS and Nest Project approved for benchmarking, and
   whether whole nodes may be held exclusively.
7. Whether the Platform gets a `CPU_PARTITION`, and its `MEMORY_PER_CPU`,
   `CPUS_PER_NODE` and `MAX_TIME`.

## 3. Draft profile evidence schema

### 3.1 Principle: one setting, one evidence document

The Controller already reads one versioned profile setting per Platform,
`NEST_PLATFORM_<ID>_SLURM_PROFILES`. This design keeps it as the only thing the
Controller reads and adds no Controller setting. What #167 adds is evidence: a
versioned document, kept in review history next to the benchmark report, that
justifies one operator profile entry at one version.

```text
benchmark report (nest.bench.report/v3, digest D)
        │ cited by
        ▼
evidence document (nest.bench.profile/v2) ── embeds ──► operator entry
        │ reviewed                                    (exact SLURM_PROFILES entry)
        ▼
NEST_PLATFORM_<ID>_SLURM_PROFILES  ── resolved per call ──► attempt records slurm.profile id@version
```

`nest.bench.profile/v1` (shipped with the harness) stays valid for planning. `v2`
differs in one way that matters: instead of a parallel `srun` map that an operator
copies by hand, it embeds the operator entry verbatim. Embedding alone does not
stop drift, and the document's own `status`, `origin` and `synthetic` fields are
self-declared: they do not authenticate anything. Trust comes from the promotion
gate in [3.7](#37-promotion-gate-stage-c): an operator approval record bound to
exact digests, independent job reconciliation, and a mandatory match between the
embedded entry and the entry to be deployed.

### 3.2 Fields

| Field | Meaning |
| --- | --- |
| `schema` | `nest.bench.profile/v2` |
| `platform` | The Platform ID in `NEST_PLATFORM_<ID>_*` |
| `entry` | The operator profile entry exactly as in `SLURM_PROFILES`: `id`, `version`, `defaults`, `overridable`, `restricted`, `exclusive_nodes`. Validated with `slurm_options.parse_profiles` |
| `status` | `proposed`, `reviewed` or `retired` |
| `synthetic` | `true` for a portability fixture; never `reviewed` |
| `applicability` | Conditions the evidence was gathered under: partition, GPU model, architecture, runtime image digest, driver API, Slurm and Apptainer versions, nodes and GPUs per node of the measured allocation |
| `capabilities` | Platform facts that decide whether a value is usable: `task_affinity`, `smt`, `threads_per_core`, `numa_nodes_per_node`, `gpus_per_node`, `cpus_per_node`, `rdma_devices`, `gpu_numa_affinity` |
| `fields` | One entry per option the `entry` sets (qualified name, such as `srun.cpu_bind`), each with `origin`, `evidence`, `requires` and `note` |
| `shape_findings` | Advisory findings outside the option model, for example "12 CPUs per rank beats 6"; they name the Platform setting they inform (`DISTRIBUTED_CPUS`) and are applied only by a separate configuration review |
| `supersedes` | The complete entry this one replaces (its `id`, `version`, `defaults`, `overridable`, `restricted`, `exclusive_nodes`), or `null` for a new entry; rollback restores it |
| `reports` | For each report: its digest, plan digest, harness SHA-256 and runtime image digest, the selected variant, and the job IDs with their `sacct` terminal states |
| `approval` | Filled in at promotion, not by the author: the reviewing operator, the date, and the digests and `entry` version approved; see [3.7](#37-promotion-gate-stage-c) |

Every value in `applicability`, `capabilities` and `fields` keeps the `v1` form
`{"value", "origin", "evidence"?, "note"?}`, with `origin` one of `measured`,
`operator-reported`, `recorded`, `design-doc`, `synthetic`, `assumed`, `unknown`
or `native` (`recorded` is new in `v2`).

### 3.3 Capability prerequisites

Each option a profile sets declares what it needs (`requires`), in terms of
`capabilities`:

| Option value | Requires |
| --- | --- |
| `srun.cpu_bind` other than `none` | `task_affinity: true` |
| `srun.hint` (any) | `task_affinity: true`; `multithread`/`nomultithread` also `smt` known |
| `srun.mem_bind=local` | `numa_nodes_per_node ≥ 1` known, and site policy permits it |
| `srun.distribution` with a socket or core level | `task_affinity: true` |
| `srun.gpu_bind` | only `none`; anything else breaks the managed rank contract and is refused |
| `sbatch.exclusive` | `exclusive_nodes` declared for the partition (already enforced) |

Rules, from strictest to weakest:

- A `reviewed` document may set a value only when every prerequisite is
  `measured`, `recorded` or `operator-reported` and true, and the value itself is
  `measured` with a report digest.
- A prerequisite that is `unknown` makes the value `unverified`: it may be
  benchmarked (the probe can tell) but not reviewed.
- A prerequisite that is false makes the value `unsupported`: not planned, not
  reviewed.
- Only `srun.*` values may carry `origin: measured`. An `sbatch.*` default in the
  `entry` must equal the one in the entry it replaces, with `origin` set to
  `operator-reported` (operator policy), unless a separate reviewed change alters
  it.

**Selecting values.** A tuned entry's `srun` defaults must be **one benchmarked
variant**, taken as a whole: a variant whose status is `ok`, which is complete,
reconciled and compared against an `ok` baseline. Winners from different variants
are never combined field by field, because an untested combination (`cpu_bind` from
one variant, `distribution` from another) has no evidence. The evidence applies
only within its `applicability`: the measured partition, node type, runtime digest
and driver, node counts, ranks (GPUs) per node, and CPUs per rank.

Nest has no per-shape defaults, and this design changes no resolution or
admission. So an entry's step defaults reach **every** distributed call that
resolves against it: through the Platform's `default`, by explicit selection, or
on any partition the Platform admits. The entry's **selectable scope** is that
whole set of calls. It covers every partition, node count, GPUs per node and CPUs
per rank that the Platform's shape settings (`MAX_NODES`, `MAX_GPUS`,
`CPUS_PER_NODE`, `PARTITIONS`) and `restricted` grants allow. Rules:

- An entry is promoted, whether as the default **or** only as selectable by name,
  only when the cited reports cover its entire selectable scope. Making it
  selectable by name does not narrow the scope, because explicit selection does
  not constrain shape.
- If the reports cover only part of that scope, the entry is not promoted. The
  operator either runs more Stage B measurements or narrows the Platform's own
  scope through a separate reviewed shape change. There is no silent fallback
  and no per-call guess.
- An admission-time applicability check (refuse a call whose effective shape the
  evidence does not cover) would allow narrower promotion. It would be a
  separate reviewed change to resolution and admission, and is not assumed here.

### 3.4 Names

Proposed, not final:

| ID | Meaning |
| --- | --- |
| `native` | Sets nothing. Always exists; the default until evidence justifies a change. Rolling a tuned *default* back means a defaults-only version of that entry (see [3.5](#35-override-precedence-and-fallback)), not a switch to `native@0` |
| `throughput` | Best measured compute and large-message collective throughput |
| `latency` | Best measured small-message collective latency |
| `auto` | **Not proposed as a profile ID.** Calls without `slurm=` already get the Platform's `default` profile; a second name for it would let `auto` and the default disagree. "Auto" is a documentation term for "the Platform's default" |

If one setting wins both, there is one tuned profile, not two. If nothing beats
the baseline beyond the noise threshold, the Platform keeps `native` and the report
says so.

### 3.5 Override precedence and fallback

Precedence is #166's and does not change: for each option, a permitted request,
then the Project × Platform default, then the selected profile, then native
omission. A request's `hint` replaces a profile's `cpu_bind` and the reverse.
Selecting a profile never grants a QoS, an account, exclusive nodes or a
restricted profile. Policy, entitlement, shape and admission checks run after
resolution exactly as today. A benchmark-driven change touches only `srun`
defaults, so it never changes the allocation (see [1.5](#15-what-the-audit-means-for-profiles)).

Fallback is explicit, never silent:

| Situation | Behaviour |
| --- | --- |
| A call selects a profile the Platform lacks | Refused (`slurm_profile_unknown`), as today |
| A Project default or request the current profile does not list as `overridable` | Refused (`slurm_option_not_permitted`, `PERMISSION_DENIED`), as today; `slurm_defaults_invalid` is only for stored defaults that no longer parse |
| A single-process call on a tuned default profile | Unaffected by the tuned `srun` defaults, which never apply to it. The entry's carried-over allocation defaults apply as they did before the change |
| A worker script without step-option support | Refused before staging (`WorkerProtocolError`), as today |
| The evidence document's prerequisites no longer hold (new image, driver, nodes) | Stage C proposal: the operator retires the document and rolls the entry back as in the next row; no automatic runtime fallback, because the Controller cannot observe the hardware before submission |
| Rollback | Publish a new version of the same entry whose `defaults` are the **previous version's defaults** (its `srun` and `sbatch` values exactly, so an operator's existing QoS or exclusive policy is kept), with unchanged `overridable`, `restricted` and `exclusive_nodes`, so every request and Project default that was accepted before stays accepted; attempts keep the `id@version` they ran with. Switching `default` to the built-in `native@0` is **not** a safe rollback: it permits no allocation option, so callers using `sbatch.qos`, `sbatch.account` or `sbatch.exclusive` through the tuned entry would be refused |

**Rollback contract.** A tuned entry may differ from the entry it replaces only in
its `srun` defaults and `version`. It keeps the same `sbatch` defaults,
`overridable`, `restricted` and `exclusive_nodes`. Then a rollout and a rollback
both change only step defaults: never the allocation, and never what a request or
Project default may set. The evidence document records the replaced entry under
`supersedes` in full, not just its `id@version`, so a rollback restores exactly
those defaults. The Stage C checker enforces this, and
before any change that narrows permissions it lists the stored Project defaults
the new entry would refuse.

An automatic, per-call fallback to `native` is deliberately not proposed: it
would make the effective launch depend on hidden state and would hide a broken
profile instead of refusing it.

### 3.6 What Stage C would change in code (not in this PR)

- `nest.bench.profile/v2` validation and the promotion checker of
  [3.7](#37-promotion-gate-stage-c). The checker is **required** before any tuned
  entry is deployed, not optional.
- Optional: an `evidence` key on a `SLURM_PROFILES` entry holding the report
  digest, so the Controller can log it at startup. Today `parse_profiles` refuses
  unknown keys, so this needs a reviewed change, and it fits the Platform document
  of the [runtime settings design](runtime-settings-design) when that lands.
- No change to resolution, admission or the worker.

### 3.7 Promotion gate (Stage C)

A tuned entry reaches `SLURM_PROFILES` only when all of the following hold. The
checker enforces the mechanical items, and the operator's review covers the rest.

1. **Trusted approval record.** The operator approves, in the Stage C review
   (the change request that edits the Platform configuration), one exact tuple:
   the `entry` `id` and `version`, the evidence document's digest, and each cited
   report's digest, plan digest, harness SHA-256 and runtime image digest. An
   evidence document's own `status: reviewed` means nothing without this record.
2. **Independent reconciliation.** Every job ID in the reports is reconciled
   against `sacct` by the operator, not taken from the report. Each one must be a
   job the Stage B approval covered, with the approved account, partition and
   `AllocTRES`, and in a terminal state. Planned jobs that are missing or
   duplicated, and jobs outside the approval, block promotion.
3. **Integrity.** The checker recomputes every digest. It refuses a report whose
   plan or harness digest differs from the approved one, any `synthetic` or
   `unknown`-prerequisite input, a selected variant that is not `ok`, and
   `measured` values on anything other than `srun.*`.
4. **Exact entry match.** The `entry` to be deployed must equal the embedded one
   byte for byte, after canonical JSON. Its `sbatch` defaults and permission
   metadata must equal those of `supersedes`. `supersedes` in turn must equal the
   entry **actually deployed** for that `id` at promotion time, read from the
   current Platform configuration, not only the snapshot the author submitted. A
   difference (someone changed the entry since) blocks promotion until the
   document is rebased.
5. **Applicability.** The Platform's current runtime image digest, driver,
   partition and node type match the document's `applicability`, and the reports
   cover the entry's whole selectable scope (see [3.3](#33-capability-prerequisites)):
   every node count, GPUs per node and CPUs per rank that the Platform's shape
   settings admit for calls that can resolve against this entry. A mismatch means
   the evidence is stale or incomplete: run Stage B again or narrow the scope
   through a separate review. Don't promote.

## 4. Benchmark plan

The harness and its runbook already exist; see
[Benchmark Slurm launch settings](performance-profiles). This section fixes what
Stage B measures and in what order.

### 4.1 Input matrix

Every variant runs in the same allocation as the baseline: only step-level flags
change (the profile's `srun` options plus the benchmark-only `cpus_per_task` and
`threads_per_core`); the allocation stays fixed.

| Dimension | Values | Notes |
| --- | --- | --- |
| CPU affinity | `native` (none passed), `cores`, `ldoms`; `threads` and `sockets` only if the probe shows SMT or more than one socket per NUMA node | `native` is the baseline and today's launch |
| NUMA/memory binding | `native`, `local` (with `cpu_bind=cores` or `ldoms`) | `local` without a CPU binding is not meaningful |
| Task distribution | `native` (no `--distribution`), explicit `block`, `block:block`, `block:cyclic` | Native omission is its own variant: the site's default can differ from an explicit `block`. The node level stays `block`, so global ranks stay contiguous per node |
| SMT / CPUs per rank | `cpus_per_task` = Platform default and half of it; `threads_per_core=1` with `cpu_bind=cores` | Benchmark-only; a finding informs `DISTRIBUTED_CPUS` |
| Hint | `nomultithread`, `compute_bound` | Exclusive with `cpu_bind`; run only if site policy permits |
| GPU visibility/binding | `gpu_bind=none` only | Correctness check, not a tuning variable: every rank must see all node GPUs and select `LOCAL_RANK`. Per-rank GPU binding needs a separately reviewed launcher contract and is excluded |

The draft single-node matrix in `benchmarks/slurm-profiles/` covers six variants
from these dimensions; the matrix submitted in Stage B is the one the operator
approves.

### 4.2 Workloads

| Workload | Measures | Why |
| --- | --- | --- |
| `probe` | CPU affinity, NUMA nodes of the bound CPUs, SMT, memory policy, visible GPUs and RDMA devices, GPU PCI NUMA node | Fills the unknown facts and verifies that a binding was applied |
| `cpu-triad` | STREAM-style memory bandwidth per rank (slowest rank per trial) | Sensitive to memory binding and NUMA placement |
| `gpu-matmul` | GPU matrix multiply throughput on the `LOCAL_RANK` GPU | Should be insensitive to CPU binding; a change here flags a measurement problem |
| `nccl-allreduce` | All-reduce bus bandwidth and latency at 8 B, 1 MiB, 64 MiB and 1 GiB (slowest rank per trial), with `NCCL_DEBUG=INFO` | Small sizes for latency, large for bandwidth; logs show the transport used |

Gaps to close before Stage B (small harness follow-ups, not in this PR):

- A **representative training step** (forward, backward and all-reduce of a
  fixed model on synthetic data) so that a binding which helps a micro-benchmark
  but not a real step is visible.
- A **locality summary** per variant: the share of ranks whose bound CPUs are on
  the same NUMA node as their `LOCAL_RANK` GPU. The probe records both; the report
  does not yet compare them.
- A **two-node matrix template** for inter-node NCCL. The harness accepts `nodes`
  up to 4, the Stage B per-job limit.

### 4.3 Procedure

1. **Dry timing** (one short job, counted in the budget): one step per workload,
   to size `time`, `rounds` and `trials`.
2. **Phase 1, single node, eight ranks**: all variants, balanced order (Williams
   design), 3 untimed warm-up and 10 timed trials per step, at least 3 rounds per
   job and 2 jobs on different nodes, so every variant has at least 60 samples per
   metric and both node-to-node and within-allocation drift are visible.
3. **Phase 2, two nodes, sixteen ranks** (only if Phase 1 completes cleanly):
   baseline plus at most the two best Phase 1 variants, NCCL and training-step
   workloads only, with the interconnect preflight result and NCCL transport logs.
4. **No retries.** A failed or unknown submission stops the run; nothing is
   resubmitted without a new approval.

### 4.4 Dispersion and outcomes

As implemented in `nest.bench.report/v3`: per variant and metric, sample count,
median, mean, standard deviation, coefficient of variation, minimum and maximum. A
change against the baseline is an `improvement` or `regression` only when it
exceeds both the threshold (3 %) and twice the larger coefficient of variation;
otherwise `inconclusive`; fewer than three samples is `insufficient-samples`.
Variant status (`failed`, `unreconciled`, `unavailable`, `incomplete`,
`binding-not-effective`, `unsupported`, `ok`) is reported before any comparison,
and a variant is compared only when it and the baseline are both `ok`.

### 4.5 Report schema

`nest.bench.report/v3` holds: plan digest, harness SHA-256, candidate (Nest
commit and runtime image digest), profile, allocation, baseline,
threshold, job IDs and their reconciliation against the plan, each job's
`AllocTRES` and node list as seen at start, the variant order, hosts, software
versions (Python, PyTorch, CUDA build, NCCL, NumPy), visible RDMA devices,
per-variant statistics, outcomes and NCCL transport classification
(`socket_fallback` flags a multi-node run that used only sockets), and the
report's own digest. Stage B step 1 added: the approval record it ran under
(`nest.bench.approval/v1`, bound to the plan digest, Platform, budget and claims directory), the
digest of the `sacct` reconciliation (`nest.bench.accounting/v2`), per-job
provenance (submission time, terminal state, exit code, `AllocTRES`, elapsed
time, GPU-hours, `srun --version` and the container program's `--version`), and a
`verdict`. Each job also proves, from inside its containers, which image file and
environment lock it used and that its environment holds what the lock installs
here
([Runtime proof](performance-profiles#runtime-proof)):
the report's `proof` holds what the plan approved and what each job's ranks
established, and a mismatch fails the `verdict`.
Only a report whose `verdict` is `ok` is evidence; see
[the runbook](performance-profiles#operator-runbook).

### 4.6 Stage B budget and approval checklist

Stage B starts only after the operator approves every line below in the relevant
HPC session.

- [ ] Platform, partition, Slurm account, QoS, Nest Project and HPC identity.
- [ ] Candidate Nest commit, harness SHA-256, runtime image digest, runtime file
      SHA-256 and benchmark environment lock SHA-256.
- [ ] Job count, including the environment build and dry-timing jobs
      (draft: 1 build + 1 dry timing + 2 Phase 1 + 1 Phase 2).
- [ ] GPU-hour ceiling from `plan` (`budget.gpu_hours_reserved`, an upper bound)
      for each phase, and walltime per job.
- [ ] Concurrency: at most one benchmark job at a time; the shared account GPU cap
      and other users' work considered.
- [ ] Isolation: no other users' jobs touched; exclusive nodes only if approved.
- [ ] Stop conditions: any failed or unknown submission, any unexpected
      `AllocTRES`, a budget overrun, or a broken rank layout.
- [ ] Cleanup: plan directory and benchmark environment removed or kept, as
      approved; no shared cache cleared.
- [ ] Baseline and rollback: none needed, nothing in Nest changes.
- [ ] Reporting: the full report, with host names, node lists, job IDs,
      `AllocTRES` and paths, stays operator-only. A sanitized summary is posted
      on #167: report digest, number of jobs and their terminal states, variant
      statistics and outcomes, failures, variability, and
      `unsupported`/`unverified` variants, with no host, node, account,
      partition or path names.

## 5. Out of scope

- Any change to defaults, the option vocabulary, resolution, admission, the worker
  or the proto.
- NCCL environment tuning, per-rank GPU binding and a raw-flag escape hatch.
- CPU-only launch tuning, until the CPU partition question is answered.
- Any live job, deployment, tag or permission change.
