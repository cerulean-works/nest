# Benchmark Slurm launch settings for performance profiles

Background for operators: how to measure whether tuned Slurm launch settings
(CPU and memory binding, task distribution) help on a Platform before they become
its default. This page covers what Nest launches today, what is known about NCHC
Nano4, the benchmark harness in `benchmarks/slurm-profiles/`, the profile data
format, and the runbook for an approved benchmark run.

The current launch-default audit, capability inventory, draft evidence schema and
Stage B benchmark plan are in
[Design: benchmark-driven Slurm performance profiles](performance-profiles-design).

Nest aims to give ordinary users HPC-tuned launch settings without asking them to
learn Slurm, while experienced users keep explicit overrides. A tuned default is
only worth using if measurements on the target Platform show it helps.

> [!NOTE]
> No benchmark has run on real hardware yet, and Nest's launch defaults are
> unchanged. Running the benchmark needs separate operator approval. The
> [structured Slurm option model](slurm-options) is wired into calls: a Controller
> that lists the `slurm` capability applies the operator's
> [Platform Slurm profile](slurm-options#platform-slurm-profiles) default to calls
> that select none, and a call can select a profile by name (which needs the
> `slurm_profile` capability). Until an operator defines a tuned profile for a
> Platform, its default stays `native`, which sets nothing unless redefined, so a benchmark result changes no call by itself.

## What Nest launches today

When the interconnect preflight is enabled, it runs one probe task per node with
its own `srun` before the ranks start. The rank launch below is unchanged by it,
and the benchmark does not include the preflight step.

| Setting | Single-process call | Distributed call (`nodes=`) | Source |
| --- | --- | --- | --- |
| Nodes, tasks | `--nodes=1 --ntasks=1` | `--nodes=N --ntasks-per-node=G` (one rank per GPU; one per node for `gpu=0`) | `backends/slurm.py` `worker_shape`, `submit` |
| GPUs | `--gpus-per-node=gpu`, or the script default of 1 (`--gpus-per-node=0` for `gpu=0` on the Platform's `CPU_PARTITION`) | same, per node | `WORKER_DEFAULT_GPUS`, `#SBATCH --gpus-per-node=1`, `JobShapePolicy.gpu_free` |
| CPUs | `--cpus-per-task=cpu`, or the script default of 1 | `cpu`, or the Platform's `DISTRIBUTED_CPUS` (Nano4: 12) | `JobShapePolicy` |
| Memory | The call's `memory=` per node; else, for `gpu=0`, `cpu × MEMORY_PER_CPU` when set; else `G × MEMORY_PER_GPU` when set; else the script default `--mem=1G` | The call's `memory=` per node; else, for `gpu=0`, `cpu × MEMORY_PER_CPU` per node; else `G × MEMORY_PER_GPU` per node (one of them required) | `worker_shape`, `JobShapePolicy` |
| Time | Platform `TIME` (default `00:05:00`) or the call's `time=` | same | `config.py` |
| Step launch | none: one process in the batch step | `srun --kill-on-bad-exit=1 --ntasks-per-node=G --cpus-per-task=$SLURM_CPUS_PER_TASK` | `scripts/worker.sbatch` |
| CPU binding, memory binding, distribution, SMT hint | Slurm's defaults (nothing passed) | Slurm's defaults (nothing passed) | — |
| GPU visibility | `CUDA_VISIBLE_DEVICES` from Slurm, passed into Apptainer with `--nv` | every rank sees all of its node's GPUs and selects `LOCAL_RANK` | `scripts/worker.sbatch` |
| NCCL variables | none set | none set | `docs/source/multinode.md` |
| Environment build | no GPU, 4 CPUs, `00:10:00` on the call's partition (Platform `ENV_BUILD_*`) | — | `JobShapePolicy`, `ENVIRONMENT_BUILD_TIME` |

The benchmark's **baseline** variant reproduces the distributed step launch exactly;
a test (`test_baseline_srun_matches_worker_script`) fails if `worker.sbatch`
changes without the harness following.

## What is known about Nano4 H200

Every fact below is marked with its origin. "Operator-reported" means taken from
operator- or owner-supplied evidence, not independently measured. Nothing here is
a benchmark result.

| Fact | Value | Origin |
| --- | --- | --- |
| Partition | `h200_256gpu` | operator-reported |
| GPU model | NVIDIA H200 | operator-reported (worker jobs) |
| CUDA driver API | 13.0 | operator-reported (worker log) |
| Runtime image | OCI `sha256:10b06cda…2873928`, x86_64 | operator-reported |
| Slurm task plugins | `task/cgroup,task/affinity`, cgroup v2, `ConstrainDevices=yes` | operator-reported (site policy evidence) |
| Usable CPUs per node | 104 (`CPUEfctv`) | operator-reported (configuration table) |
| Memory per GPU | 200G (configured) | operator-reported (configuration table) |
| InfiniBand HCAs | `mlx5_0`, `mlx5_3`–`mlx5_9` (one per GPU), RoCE `mlx5_1`/`mlx5_2` | operator-reported read-only probe |
| GPUs per node | 8 | **assumed** (inferred from one HCA per GPU) |
| Slurm version, Apptainer version, CPU model, sockets, NUMA nodes, SMT | — | **unknown** |
| NCCL version | — | per user project (comes with PyTorch); recorded by every run |
| Transport NCCL actually uses | — | **unknown**: visible HCAs do not show NCCL uses them |

The harness's `probe` workload fills the unknown rows from inside an approved
allocation. Other sites, including Arm nodes such as GB200, need their own profile:
the runtime image is x86_64 and no setting here carries over.

## The benchmark harness

`benchmarks/slurm-profiles/nest_bench.py` is one standard-library Python file
(Python 3.9 or later), independent of the Nest SDK, Controller and worker. It never
calls `sbatch`, `scancel` or any other Slurm command on its own: it writes batch
scripts, runs inside their `srun` tasks, and reads what they wrote.

| Command | Where it runs | What it does |
| --- | --- | --- |
| `validate-profile PROFILE` | anywhere | Checks a Platform profile |
| `plan MATRIX --out DIR` | anywhere | Validates a matrix, writes `plan.json`, `profile.json`, a copy of the harness and one `job-N.sbatch` per job; refuses a plan above the matrix's budget |
| `run …` | inside one `srun` task | Probes the task's layout, runs one workload, writes one JSON record |
| `report --plan … --results …` | anywhere | Aggregates records into a report with dispersion and baseline comparison |

**Controlled comparison.** Every variant runs in the same allocation, step after
step, so nodes, allocation and workload stay fixed and only the `srun` step options
change. Each (job, round) runs the variants in the next order of a Williams
design: over the design's orders (as many as there are variants, twice as many for
an odd count) every variant runs in every position, and directly after every other
variant, equally often, so drift within an allocation (clocks, temperature, caches,
NCCL state) is not attributed to one variant. A variant's workloads run together.
`plan.json` records the design under `order`, and `plan` warns when `jobs × rounds`
is not a multiple of its orders (`balanced: false`). Each step runs `warmup` untimed and `trials` timed iterations; `rounds`
repeats every step inside a job, and `jobs` repeats the whole allocation, to capture
node-to-node variation.

**Variants** set only these step options, each from a fixed vocabulary:

| Option | Accepted values | Notes |
| --- | --- | --- |
| `cpu_bind` | `none`, `cores`, `threads`, `sockets`, `ldoms` | no CPU lists or masks |
| `mem_bind` | `none`, `local` | no node lists |
| `distribution` | `block`, `block:{block,cyclic,fcyclic}[:{…}]` | node level stays `block`, so global ranks stay contiguous per node |
| `hint` | `multithread`, `nomultithread`, `compute_bound`, `memory_bound` | conflicts with `cpu_bind` and `threads_per_core` |
| `threads_per_core` | `1`, `2` | benchmark only |
| `cpus_per_task` | up to the allocation's CPUs per task | benchmark only; never changes the allocation |
| `gpu_bind` | `none` only | other values change which GPUs a rank sees |

Free-form flags, allocation-changing options (such as `--exclusive`) and anything
that changes GPU visibility or rank mapping are refused, matching the managed rank
contract of [Run distributed functions on several nodes](multinode) and the
[structured Slurm option model](slurm-options). A variant whose prerequisites the Platform profile says are
missing (for example CPU binding, or any `hint`, which implies a binding, without
`task/affinity`) is reported as
`unsupported` and not planned; one whose prerequisites are unknown is `unverified`
and planned, so the probe can tell.

**Workloads.**

- `probe`: rank identity, CPU affinity, the NUMA nodes those CPUs belong to, SMT,
  allowed memory nodes and memory policies, visible GPUs and RDMA devices.
- `cpu-triad`: NumPy STREAM-style triad bandwidth per rank; the slowest rank of
  each trial is recorded.
- `gpu-matmul`: PyTorch matrix multiply throughput on the rank's `LOCAL_RANK` GPU,
  plus the GPU's PCI NUMA node, to show CPU/GPU locality.
- `nccl-allreduce`: `torch.distributed` all-reduce bus bandwidth and latency per
  message size, the slowest rank bounding each trial, with `NCCL_DEBUG=INFO`
  logs written per step.

**Outcomes.** For each variant and metric the report gives sample count, median,
mean, standard deviation, coefficient of variation, minimum and maximum. Against
the baseline, a change counts as an `improvement` or `regression` only when it is
larger than both the matrix's threshold (default 3 %) and twice the larger
coefficient of variation; otherwise it is `inconclusive`, and fewer than three
samples are `insufficient-samples`. A variant's status is, in order of
precedence: `failed` (a failed step, or a rank layout or GPU visibility that breaks
the rank contract), `unreconciled` (the jobs do not match the plan, below),
`unavailable` (any of its workloads could not run there; listed under
`unavailable_workloads`), `incomplete` (planned steps missing),
`binding-not-effective` (ranks bound to cores still share CPUs: Slurm did not
apply the binding), `unsupported`, or `ok`. A variant's `summary` (improvement,
regression, mixed, inconclusive) is given only when it and the baseline are both
`ok`; otherwise it is `not-comparable`, so partial evidence never reads as a result.

**Job reconciliation.** Every batch script exports its plan job index, which each
record carries, and writes it to `results/<job>/job-index`. The report's
`reconciliation` lists, per planned job index, the Slurm job IDs that ran it, and
flags planned jobs that left nothing (`missing_job_indexes`, whose steps all count
as missing), job indexes run more than once (`duplicate_job_indexes`, such as a
resubmission), and jobs without a valid index. It is `complete` only when every
planned job ran exactly once.

**Transport evidence.** NCCL logs are classified into the channels NCCL reported
(`P2P`, `SHM`, `NET/IB`, `NET/Socket`, GPUDirect RDMA). RDMA devices visible to a
rank are reported separately: availability is not use, and a multi-node run that
only shows `NET/Socket` is flagged `socket_fallback`.

**Reproducibility.** A plan records its digest, the harness's SHA-256, the profile's
digest, the full allocation and every step's order. Records carry the plan digest;
`report` refuses records of another plan and `run` refuses an edited plan.
Records also carry Python, PyTorch, CUDA build, NCCL and NumPy versions, and each
job saves `srun --version`, `apptainer --version` and `scontrol show job` (for
`AllocTRES`).

## Profile data

A profile (`nest.bench.profile/v1`) is versioned Platform data:

- `platform`, `profile` (name), integer `version`, `status` (`proposed` or
  `reviewed`) and `synthetic`.
- `applicability`: the partition, GPU model, architecture, runtime digest, driver
  and other conditions the profile was derived under.
- `capabilities`: `task_affinity`, `smt`, `numa_nodes_per_node`, `gpus_per_node`,
  `cpus_per_node`, `rdma_devices`, which decide whether a step option is
  supported.
- `srun`: one entry per step option of the [option model's](slurm-options) `srun`
  namespace (`cpu_bind`, `mem_bind`, `gpu_bind`, `distribution`, `hint`). `null`
  means native (omitted). `threads_per_core` and `cpus_per_task` are benchmark
  variables only: a finding about CPUs per rank informs the portable `cpu` default
  (the Platform's `DISTRIBUTED_CPUS`), and the option model has no SMT control.

Every field is `{"value", "origin", "evidence"?, "note"?}`, with `origin` one of
`measured`, `operator-reported`, `design-doc`, `synthetic`, `assumed`, `unknown`
or `native`. A `measured` value must cite a report digest. A `reviewed` profile may
set a step value only from measured evidence; a `synthetic` profile describes no
hardware, cannot be reviewed, and its plans' batch scripts exit before any `srun`.

A profile only fills the Platform-default layer of the
[option precedence](slurm-options#how-each-option-is-resolved) (an authorized
explicit request, then the Project × Platform default, then the Platform profile,
then native omission). It never grants authority, never changes allocation, and
policy, entitlement, shape and admission checks still refuse conflicts. These step
fields map one-to-one onto the `srun` options of `nest.slurm_options`, whose
`SlurmProfile` carries the profile ID and version; the harness accepts a stricter
subset (node-level `distribution` stays `block`, so global ranks stay contiguous
per node). The profile ID and version belong in each attempt's provenance.

Two profiles ship:

- `profiles/nano4-h200.json`: the conservative **baseline**, every step option
  native, which is exactly today's launch.
- `profiles/synthetic-contrast.json`: a synthetic CPU-only Platform without
  `task/affinity` but with SMT and four NUMA nodes, used only to test that the same
  variants resolve differently on contrasting Platforms. Every binding and hint
  variant is unsupported there, so its only step default is native.

**Profile names.** A profile's `id` is chosen by the operator in the Platform's
`SLURM_PROFILES` setting, see
[Platform Slurm profiles](slurm-options#platform-slurm-profiles); the Platform's
`default` names the one calls get without `slurm=`, and `native` exists unless the
operator redefines it; by default it sets nothing. Names this work may propose, if measurements show distinct winners
for compute throughput and small-message collectives, are `throughput` and
`latency`, with the Platform's `default` staying `native` until evidence justifies
a change. These are proposals, not shipped names. No universal best setting is
assumed.

### Map a benchmark profile to an operator profile

A `nest.bench.profile/v1` file is evidence about one Platform; an operator profile
is the configuration the Controller reads. The operator writes the profile entry
by hand from a **reviewed** bench profile (`status` is `reviewed`, not `proposed`;
a `synthetic` profile can never be reviewed); no tool converts one into the other.

| `nest.bench.profile/v1` | Operator profile entry | Rule |
| --- | --- | --- |
| `platform` | The Platform in the setting's name, `NEST_PLATFORM_<ID>_SLURM_PROFILES` | The profile applies to that Platform only |
| `profile` | `id` | Choose the `id`; it is not copied automatically |
| `version` | `version` | Bump it on every change; it is recorded with every attempt |
| `srun.cpu_bind`, `mem_bind`, `distribution`, `hint` with a `value` | `defaults.srun.<option>` | Copy the `value`, which uses the vocabulary of [Supported options](slurm-options#supported-options) |
| `srun.<option>` with `value: null` (native) | Omit the option | Nothing is passed to Slurm |
| `srun.gpu_bind` | `defaults.srun.gpu_bind`, only `none` | Other values are refused |
| `threads_per_core`, `cpus_per_task` | None | Benchmark variables only; a finding on CPUs per rank informs the Platform's `DISTRIBUTED_CPUS` |
| `origin`, `evidence`, `note` on each field | None | Keep the report digest in the change request that adds the profile |
| `applicability`, `capabilities`, `status`, `synthetic` | None | Check that the Platform still matches before enabling |
| none (not benchmarked) | `defaults.sbatch`, `overridable`, `restricted`, `exclusive_nodes` | Operator policy; the harness neither measures nor sets them |

For example, a reviewed profile whose measured `cpu_bind` is `cores` and
`mem_bind` is `local`, with the other options native, becomes:

```json
{
  "default": "native",
  "profiles": [
    {"id": "tuned", "version": 1,
     "defaults": {"srun": {"cpu_bind": "cores", "mem_bind": "local"}},
     "overridable": ["srun.cpu_bind", "srun.mem_bind"]}
  ]
}
```

Leaving `default` as `native` means calls get today's launch unless they select
the profile with `slurm={"profile": "tuned"}`, which the SDK sends only to a
Controller that lists the `slurm_profile` capability (the `slurm` capability alone
covers step and allocation options). Setting `default` to `tuned` applies its step
defaults to every distributed call without `slurm=`, so roll the worker bundle out
first; a single-process call never gets step defaults. `native` always exists
unless the operator redefines it. To roll back, set `default` back to `native`.
Removing the profile from `SLURM_PROFILES` also stops it applying, but a caller
that still selects it by name is then refused (`slurm_profile_unknown`) instead of
running native, so move those callers off it first.

## Operator runbook

A benchmark run needs **explicit operator authorization in the relevant HPC
session before any submission, installation or configuration change**. Do not use shared
Main or Release capacity without that approval.

1. **Prepare the approval request.** Write down the Platform, partition, Slurm
   account, Nest Project and HPC identity; the candidate Nest commit, runtime image
   digest and benchmark environment lock; the job count *including any environment
   build*; the GPU-hour ceiling from `plan` (`budget.gpu_hours_reserved` is an upper
   bound); isolation (no other users' jobs touched; shared account capacity, such
   as Nano4's `MaxTRESPA gres/gpu=256` across every user of the account,
   considered); stop conditions (any failed or unknown submission, a budget
   overrun, or unexpected allocation); cleanup; and the baseline and rollback
   (none needed: nothing in Nest changes).
2. **Prepare the runner.** The batch script runs
   `srun … <runner> nest_bench.py run …`. The runner must reach PyTorch (and NumPy
   for `cpu-triad`) built for the Platform, for example the canonical runtime image
   with a pinned benchmark project:

   ```json
   "runner": ["apptainer", "exec", "--nv", "--bind", "/path/to/plan",
              "/path/to/runtime.sif", "uv", "run", "--frozen", "--no-sync",
              "--project", "/path/to/bench-env", "python"]
   ```

   Do not use `--cleanenv` unless you pass `SLURM_*`, `MASTER_ADDR`,
   `MASTER_PORT`, `CUDA_VISIBLE_DEVICES` and the `NCCL_*` variables with `--env`.
   Building the benchmark environment is a job and counts toward the budget.
   Size `time` and `rounds` from a dry timing of one step per workload with this
   runner (interpreter start, PyTorch/CUDA import and NCCL setup on every rank add
   to each step); that timing job is part of the approved budget too. The draft
   matrix's 72 steps in 45 minutes is a placeholder, not a measured fit.
3. **Plan.** Copy `matrix.nano4-h200.json`, set `allocation.account` to the
   approved account (planning refuses `null`), adjust variants, `jobs`, `rounds`
   and the budget to the approval, then:

   ```bash
   python3 benchmarks/slurm-profiles/nest_bench.py plan my-matrix.json --out /path/to/plan
   ```

   Review `plan.json` (allocation, variants and their `support`, step count,
   budget) and the `job-N.sbatch` files before submitting anything.
4. **Submit, only after approval**, from the plan directory, one `sbatch job-N.sbatch`
   per approved job. Record every job ID. Poll with bounded intervals (`squeue`,
   `sacct`); do not resubmit a job whose submission status is unknown.
5. **Verify the allocation.** The report's `allocations` copies each job's
   `AllocTRES`, node list and state from `results/<job>/job.txt` as captured when
   the job started; reconcile every job's terminal state separately with `sacct`.
   The layout checks refuse a step whose ranks ran on the wrong number of hosts,
   whose global ranks are not `node_rank × tasks_per_node + local_rank`, or whose
   ranks on one host see different or repeated GPU lists. Review CPU masks and
   memory locality in the probe records. NCCL transport from a single-node plan is
   labelled as no evidence of inter-node transport.
6. **Report.**

   ```bash
   python3 /path/to/plan/nest_bench.py report --plan /path/to/plan/plan.json \
       --results /path/to/plan/results --out report.json
   ```

   Publish the report with its digest, every job ID and state from `sacct`,
   failures, variability, and `unsupported`/`unverified` variants. Do not retry
   silently or expand the budget.
7. **Propose defaults.** A profile change cites the report digest for each
   measured value, states where it applies, keeps override precedence and a
   rollback to `native`, and is reviewed separately from the harness. Write the
   entry as described in
   [Platform Slurm profiles](slurm-options#platform-slurm-profiles) (see
   [the mapping](#map-a-benchmark-profile-to-an-operator-profile)); it reaches calls
   only when the operator sets it in the Platform's `SLURM_PROFILES` and, for a
   restricted profile, grants it to a Project's account.

## Develop and test

```bash
uv run pytest tests/test_slurm_profile_bench.py
uv run ruff check benchmarks && uv run ruff format --check benchmarks
```

The tests cover matrix and profile validation, refusals, the two contrasting
profiles, plan determinism and budget, script rendering and quoting, the probe
against a fake sysfs/procfs node, NCCL log classification, report statistics and
outcomes, and a plan → run → report pass through the CLI on a fake two-node
allocation. None of them submits a job.
