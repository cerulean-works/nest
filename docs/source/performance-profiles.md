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

When the interconnect preflight is enabled, every GPU call runs a read-only probe
on each allocated node before the function or ranks start: directly in the batch
step for a single-node call, or one probe task per node with its own `srun` for a
multi-node call. CPU-only calls skip it. The rank launch below is unchanged by
it, and the benchmark does not include the preflight step.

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
(Python 3.9 or later), independent of the Nest SDK, Controller and worker. The
only Slurm commands it runs itself are `sbatch` and `sacct`, from `submit` and
`reconcile`, and `submit` refuses to run without an operator approval record for
the exact plan. It never cancels a job.

| Command | Where it runs | What it does |
| --- | --- | --- |
| `validate-profile PROFILE` | anywhere | Checks a Platform profile |
| `plan MATRIX --out DIR` | anywhere | Validates a matrix and its budget, writes `plan.json`, `profile.json`, a copy of the harness and one `job-N.sbatch` per job. Submits nothing |
| `approve --plan … --approver … --expires … --out APPROVAL` | anywhere | Writes the operator's approval record for one plan digest, its Platform and budget. Submits nothing |
| `submit --plan … --approval … --approval-digest …` | login node, after a GO | Checks the approval, budget and plan directory, then runs `sbatch` once per planned job, one job at a time, recording each in `submissions.json` |
| `prove …` | inside one `srun` task, before any workload | Proves from inside the task's container which image file and environment lock are in use, and writes `proof/rank<N>.json` |
| `run …` | inside one `srun` task | Probes the task's layout, runs one workload, writes one JSON record that says which image file, lock and environment its process ran in. The record is published by one rename, as a proof record is, so a task stopped while writing leaves none under its final name |
| `reconcile --plan … --approval …` | login node | Checks every submitted job against `sacct` and writes `accounting.json` |
| `report --plan … --results … --accounting …` | anywhere | Aggregates records into a report with dispersion, baseline comparison, provenance and a `verdict` |

### Plan, approval and accounting records

Every record carries a `sha256:` digest of its canonical JSON (sorted keys, no
whitespace), computed without its own `digest` field. Each command checks the
digest of what it reads and refuses an edited record.

| Schema | Written by | Binds |
| --- | --- | --- |
| `nest.bench.matrix/v2` | the operator | The plan's input. Its `runner` is an object, not a command line (see [Runner](#plan-approval-and-accounting-records)) |
| `nest.bench.plan/v3` | `plan` | The matrix as resolved: profile digest, harness SHA-256, `candidate` (Nest commit and runtime image digest, as provenance), the structured `runner` (container program, image file and environment lock by absolute path and SHA-256, options, the interpreter uv starts, the SHA-256 of the image's Python
  interpreter, the platform and Python version the lock is planned for
  (`target`) and the names and versions of the packages the lock installs
  there (`packages`)), allocation, variants, step order and `budget` (`max_jobs`, `max_gpu_hours`, `gpu_hours_reserved`, `max_nodes_per_job: 4`, `exclusive: false`) |
| `nest.bench.approval/v1` | `approve` | `approver`, the plan digest, the Platform ID, the budget (`jobs`, `nodes_per_job`, `max_gpu_hours`, copied from the plan), the operator's `claims_dir` and the validity window `approved_at` to `expires_at` (UTC) |
| `nest.bench.submissions/v1` | `submit` | The plan and approval digests, the scheduler variables scrubbed, the `SLURM_CONF` kept, and per planned job its index, Slurm job ID, submission time, `sbatch` command and terminal state; why the run stopped, if it did |
| `nest.bench.proof/v1` | `prove` | Per rank: the plan digest, the image file the container runtime reports it started and that file's SHA-256, the environment lock's SHA-256, the real file behind `sys.executable` and its SHA-256, where the process imports from, the process's environment against the lock's project environment, the packages the environment holds (`environment.installed`), and the problems found |
| `nest.bench.record/v2` | `run` | Per rank and step: the plan digest, the step, the layout, the metrics, and an attestation of the image file, lock and environment the process ran in |
| `nest.bench.accounting/v2` | `reconcile` | The plan, harness, candidate and approval, and per job the `sacct` state, exit code, account, partition, QoS, `AllocTRES`, node list, elapsed time, GPU-hours and runtime-proof summary, plus every problem found |
| `nest.bench.report/v3` | `report` | Everything above that the measurements depend on: the plan digest, harness SHA-256, candidate, approval, accounting digest, per-job provenance and the runtime proof, plus a `verdict` |

**Budget rules.** These are checked when planning and again by `submit` before
any `sbatch`:

- At most 4 nodes per job (`allocation.nodes`).
- No `--exclusive`. A matrix that sets `allocation.exclusive` is refused, and
  `submit` refuses a job script that differs from the planned one.
- No requeue. Every job is submitted with `--no-requeue`, so Slurm never reruns
  a preempted or failed benchmark job on its own. A site that forces requeue
  regardless still shows up in reconciliation as a second accounting record.
- An explicit, finite total GPU-hour cap, `budget.max_gpu_hours`. The plan's
  worst case must fit under it: every job holding its whole time limit, rounded up
  to whole minutes as Slurm schedules it, computed in integer GPU-seconds.
  `gpu_hours_reserved` is that bound rounded up to 0.001.
- GPUs only. A plan with `gpus_per_node: 0` cannot be approved: on a GPU
  partition Slurm may still allocate a default GPU, so its GPU use is not
  bounded. CPU-only tuning is out of scope for Stage B.

**Approval check.** `submit` refuses unless the approval's digest equals the
`--approval-digest` given in the GO, the record is unedited, it names this plan's
digest, Platform and exact budget, the time now is inside its validity window,
the plan is not for a synthetic profile and it names a complete candidate. The
approval is reloaded from its file and checked again before every `sbatch`, so an
approval file edited or removed mid-run stops the run before the next job.

**Runner.** The runner names what each job starts its containers with. It is an
object, never a command line, so no word of it can bring another image or
environment into use; the harness renders the container command from it:

```json
"runner": {
  "container": "apptainer",
  "image": {"path": "/path/to/runtime.sif", "sha256": "<sha256sum of the file>"},
  "environment_lock": {"path": "/path/to/bench-env/uv.lock", "sha256": "<sha256sum>"},
  "interpreter_sha256": "<sha256sum of the image's python>",
  "target": {"platform": "x86_64-manylinux_2_39", "python": "3.14"},
  "options": ["--nv"],
  "command": ["python"]
}
```

- `container` is the Platform's container program, the value a Platform's
  `CONTAINER_EXECUTABLE` has ([Container program](configuration#container-program-apptainer-or-singularityce)):
  `apptainer`, `singularity`, or an absolute path to either. The harness does not
  choose one for you.
- `image` and `environment_lock` name the runtime image file (for example the
  local SIF, whose hash differs from the OCI digest) and the benchmark
  environment's `uv.lock` by absolute path and SHA-256. Neither path, nor the
  plan directory (`plan --out`), may contain `:` or `,`: the job binds the plan
  directory into its containers, and `--bind` reads those characters as
  separators.
- `interpreter_sha256` is the SHA-256 of the image's Python interpreter, the real
  file behind `sys.executable` of a process that `command` starts in the lock's
  project. To get it, start a container from the approved image on the login
  node, with the lock's project bound in, and run there the same words a job
  runs to print the digest:

  ```text
  apptainer exec --cleanenv --bind /path/to/bench-env /path/to/runtime.sif \
    uv run --frozen --no-sync --project /path/to/bench-env python -I -c \
    'import hashlib, os, sys; print(hashlib.sha256(open(os.path.realpath(sys.executable), "rb").read()).hexdigest())'
  ```

  Each rank's proof then hashes that file again inside the job and fails when
  the digest differs or when the file lies below a directory the job binds from
  the host ([Runtime proof](#runtime-proof)).- `target` names the platform and Python version of the image's Python, as uv
  names them: `platform` is a Linux target on x86-64 or arm64 as `uv pip compile
  --python-platform` names it, with the machine first: `x86_64-manylinux_2_39`
  for a Linux image on x86-64 with glibc 2.39, `aarch64-manylinux_2_39` for
  Linux on arm64, or `x86_64-unknown-linux-gnu`. Every other target is refused
  when the matrix is read, as one the proof cannot check: uv's short names
  (`linux`, `windows`, `macos`) do not name their machine, and `auto` and
  `native` would let the machine that plans choose. `python` is the interpreter's
  version, `3.14` or `3.14.3`. To read both, start a container from the
  approved image and run there
  `python -I -c "import platform, sys; print(platform.platform(), sys.version)"`:
  the platform's name comes from the image's libc and machine, not from the
  host you plan on. Planning asks uv which packages the lock installs for this
  target and writes them into the plan (`runner.packages`); the approval covers
  that list, and a job's proof holds its environment to it.
- `options` may contain `--nv` and, for `singularity` only, `--no-oci`. Nothing
  else is accepted: `--bind`, `--env` and `--cleanenv` could bring another file
  into the container or hide what the runtime reports.
- `command` is the interpreter uv starts in the lock's project, `python` by
  default. The harness runs `uv run --frozen --no-sync --project
  /path/to/bench-env <interpreter> -I -S`, so the environment is the project the
  approved lock describes and the interpreter starts isolated and without
  `site`: no `PYTHON*` variable of the job's environment and no script directory
  adds to what it imports, and no `.pth` file or `sitecustomize` of the
  environment runs at its start. The container starts with a clean environment
  and receives only the
  variables listed under [Runtime proof](#runtime-proof). The project's
  environment must already hold exactly the packages the plan names, which are
  those the lock installs on the target's platform and Python version: uv
  changes nothing with these words, makes an empty environment when there is
  none, and a job whose environment is missing, empty, partly installed or
  holds more than the plan names stops at its proof
  ([Runtime proof](#runtime-proof)).
  The proof expects it at `/path/to/bench-env/.venv`: `UV_PROJECT_ENVIRONMENT`
  would move uv's environment elsewhere, and the job then stops at its proof, so
  leave it unset.

The plan's digest covers the whole runner, and the approval covers the plan's
digest, so an approval binds the container program, the image file, the lock,
the target and the packages the lock installs there
and the image's Python interpreter.
The `candidate` names the Nest commit and the runtime image's OCI digest as
provenance only: what runs is the runner's image file and lock.

`approve` refuses unless the image file and lock on disk have the planned hashes,
`submit` checks them before the first and every later `sbatch`, and each job
checks them again on the host before its first container. A file replaced after
approval, between jobs or while a job waits in the queue never runs. Inside the
job, each rank then proves what is actually in use (see
[Runtime proof](#runtime-proof)), which is what a path in a command line cannot
show.

`approve`, `submit` and `reconcile` re-validate every field of `plan.json` by
rebuilding it from its own fields and `profile.json`. A hand-made plan with a
self-consistent digest is therefore refused, and so is non-finite JSON (`NaN`,
`Infinity`). `submit` refuses a plan directory whose harness copy or job scripts
differ from the plan.

A plan or accounting record made before the runner was an object
(`nest.bench.plan/v2`, `nest.bench.accounting/v1`) is refused: make a new plan,
which needs a new approval and GO.

**Single use.** A plan is submitted at most once. `approve` binds the operator's
claims directory into the approval record (`approve --claims-dir`, default
`~/.nest-bench/claims`), and `submit` takes no claims directory of its own: an
approval naming another directory has another digest, which is not the GO's.
Before the first `sbatch`, `submit` creates `<digest>.claim` exclusively in that
directory and fsyncs the file and the directory. Two concurrent runs, or a replay
from a pristine copy of the plan directory, find the claim and stop. `submissions.json` is also created exclusively. Keep the
claims directory on persistent storage that only the operator's identity can
write, and never delete a claim: a plan that must run again needs a new plan,
approval and GO.

**Submission.** One job at a time:

- `submit` runs `sbatch` and `sacct` without any `SBATCH_*`, `SLURM_*`,
  `SALLOC_*`, `SRUN_*` or `SACCT_*` variables. Variables such as
  `SBATCH_EXCLUSIVE`, `SBATCH_ARRAY_INX` or `SLURM_CLUSTERS` would otherwise
  change the request without changing any digest. The ledger lists the names it
  scrubbed. `SLURM_CONF` alone is kept, because it selects which cluster's
  configuration the commands use; the ledger records its value.
- It passes the plan's allocation as options and the batch script on standard
  input. The script is rendered from the verified plan, not read from disk.
- Before each job it reloads the approval file and re-checks its digest and
  validity, `plan.json`, the harness copy, the job scripts and the image file and
  environment lock.
- Before its first container, each job checks the SHA-256 of the plan directory's
  `nest_bench.py` and `plan.json`, and of the image file and environment lock on
  the host, and exits if any changed.
- Then every rank proves, inside a container started exactly as its workload
  containers are, which image file, environment lock and environment are in use
  ([Runtime proof](#runtime-proof)). A rank that cannot prove all three makes the
  job fail before any workload step. A failed step fails the job too.
- `submit` records the job before and after `sbatch`. It keeps the cluster that
  `sbatch --parsable` reports, and polls `sacct` at `--poll-seconds` (default 60)
  until the job ends, for at most `--max-wait-hours` (default 48).
- Before the next job, the finished job must reconcile with `sacct` (as below),
  every rank must have left a proof of the approved image, lock and environment,
  every planned step must be in `steps.txt` with status 0, every rank's records
  must be present, `ok`, within the rank contract and attested to the proved
  runtime, and the GPU-hours used plus the worst case of the remaining jobs must
  fit the cap. A job that stopped at its proof names, in the ledger and on stderr,
  the problems its proofs found.

It stops at the first problem: an `sbatch` failure or missing job ID, a job that
does not end `COMPLETED` with exit code `0:0`, a job whose ranks did not prove
the approved runtime, a reconciliation or results problem, a budget that no longer fits, or a state still unknown when the wait
runs out. It never retries, resubmits or cancels. A job still running when the
wait runs out is left alone; check it with `squeue` and `sacct`.

**Reconciliation.** `reconcile` queries `sacct -X --duplicates` for every
submitted job, with times in epoch seconds. Without `--duplicates`, `sacct` shows
only the latest run under a job ID and hides requeued runs. Records submitted
more than five minutes before the job's ledger time belong to an earlier job with
a reused ID and are ignored. A job is reconciled only when:

- it has exactly one accounting record (a requeue adds one);
- a proof from every rank shows the approved image file, lock and environment
  (a completed job without one is not reconciled; the accounting record holds
  each job's proof summary);
- the record's `Submit` time matches the submission;
- it ended `COMPLETED` with exit code `0:0`;
- its job name is the planned one, and it ran on the cluster `sbatch` reported;
- it ran under the planned account, partition and QoS;
- `AllocTRES` is well formed (no malformed parts, repeated keys or non-numeric
  counts) and shows the planned node count and GPUs, and at least the planned
  CPUs;
- `ElapsedRaw` is within the time limit.

The run as a whole is unreconciled if any of these hold:

- the ledger is malformed (it is type-checked on load);
- a planned job was submitted twice or never, or two submissions share a job ID;
- a recorded `sbatch` command is not the planned one;
- a submission's outcome is unknown, or a job was submitted outside the
  approval's validity;
- the run stopped or did not finish;
- jobs ran as different Slurm users;
- the GPU-hours used exceed the approved cap. This counts elapsed time ×
  allocated GPUs over every accounted run, requeued ones included.

Rerun `reconcile` if `sacct` lags behind; it rewrites `accounting.json`.

**Verdict.** A report is evidence only when `verdict` is `ok`:

- the accounting record reconciled;
- the jobs that left results are exactly the submitted ones;
- each job's results carry the planned job index the ledger gives it;
- every completed job left results;
- every rank of every job proved the approved image file and environment lock,
  and the proof in the results is the one the accounting record holds;
- every record comes from the runtime its job proved;
- no variant has a failed step.

Without `--accounting` the verdict is `unreconciled`, whatever else the report
holds. With an accounting record it is `failed` when the reconciliation failed or
a variant has a failed step. In each of these cases every variant that would
otherwise be `ok` is `unreconciled`, so no comparison is made, `problems` names
each variant with a failed step, and `report` exits with status 1 after writing
the report.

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
the rank contract), `unreconciled` (the report's verdict is not `ok`: the jobs
or their proofs do not reconcile, below, or another variant has a failed step),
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
digest, the candidate Nest commit and runtime image, the full allocation and every
step's order. Records carry the plan digest;
`report` refuses records of another plan and `run` refuses an edited plan.
Records also carry Python, PyTorch, CUDA build, NCCL and NumPy versions, and each
job saves `srun --version`, the container program's `--version` and
`scontrol show job` (for `AllocTRES`). A step reads these versions, which imports
`torch` and `numpy`, only after its rank's proof holds: the record of a step
whose proof failed has `versions` null and imports nothing of the environment.

### Runtime proof

A path on a command line does not show what ran. Each job therefore proves,
runs once per rank before the first workload step, in a container the job starts
with the same words as every workload container of that job. Before a workload
step runs, the step's process compares the runtime it finds with its rank's
proof.

The proof is there to find mistakes: another image file than the approved one
where the runtime looks, a lock changed after the approval, an environment that
is stale, empty or mixed, or variables left over in the operator's shell. It is
not a defence against someone who forges the proof on purpose; see
[Limits](#runtime-proof).

Each rank's proof (`results/<job>/proof/rank<N>.json`) reads:

| What | How it is obtained | Must equal |
| --- | --- | --- |
| Image | The image file the container runtime says it started (`APPTAINER_CONTAINER` or `SINGULARITY_CONTAINER`), hashed with SHA-256 inside the container | The runner's `image.sha256` |
| Environment lock | The runner's `uv.lock`, read and hashed inside the container | The runner's `environment_lock.sha256` |
| Interpreter | The real file behind `sys.executable`, hashed inside the container | The runner's `interpreter_sha256`; and the file is not below a directory the job binds from the host |
| Import path | `sys.path` of the process and its `pyvenv.cfg`, read inside the container | Only the interpreter's own library (`stdlib` and `platstdlib` below its base prefix) and the environment's site directories; `include-system-site-packages = false`; and every entry of a site directory is a file that an installed distribution's `RECORD` lists |
| Environment | The directory of the process's `sys.executable` and its `pyvenv.cfg`, and the distributions installed in that environment (`importlib.metadata`), read inside the container | `/path/to/bench-env/.venv`, the lock's project environment, holding exactly the packages the plan names for the job's platform: nothing missing, nothing extra, nothing at another version |
| Interpreter and machine | `platform.python_version()`, `platform.machine()` and `platform.system()` inside the container | The runner's `target`: its `python` (as many parts as it names) and the machine and the system its `platform` names |

The digest scheme is unchanged: the proof record has its own digest, the plan
still binds the image file and lock by path and SHA-256, and the approval still
binds the plan's digest.

The environment is compared with the plan because nothing else does: the job
starts the interpreter with `uv run --frozen --no-sync`, and with these words uv
never reads the lock to check the environment. When the environment is missing uv
makes an empty one, and an environment that is empty, partly installed or at
other versions runs all the same. The proof therefore reads what the
environment holds, inside the container, and compares it with the packages the
plan names; a package that is missing, one the plan does not name, or another
version of one each fails the proof.

**What a site directory may hold.** A list of packages does not say what files
they left, so each rank walks every site directory of its environment. A file
passes when it is a row of the `RECORD` of a distribution installed there, a
directory when a listed file lies below it, and a distribution's own
`*.dist-info` directory is its own. The byte-code in `__pycache__` passes when
the source it was made from stands next to it and is listed; a hash-based file
that Python does not check against its source does not. Anything else fails the
proof: a loose module, a `sitecustomize.py`, a `.pth` file, or a directory no
distribution lists a file below, even one nobody imports. uv writes no such
file when it makes an environment (0.13.0), so there is none to allow.

The proof reads the site directories by path; the interpreter started without
`site`, so nothing in them has run. Only after this rank's proof holds does a
workload step add the site directories it proved to its import path, as a
start with `site` does, and only then is anything of the environment imported.
A workload that starts another Python process gets a normal start in that
child, which is fine since the proof has passed by then.

**What the plan names.** A `uv.lock` holds a package for every platform, Python
version and extra the project allows; a marker on each dependency says where it
is installed. Planning does not read the markers itself: it asks uv, in the
lock's directory and with no `UV_*` variable of the operator's shell, in two
steps. First `uv export --frozen --no-emit-project --no-hashes --no-header
--no-annotate` writes the frozen lock as one requirement per line, each with
its marker. Then `uv pip compile --no-deps --no-header --no-annotate -
--python-platform <target.platform> --python-version <target.python>` reads
that export and evaluates each marker for the target, so that what the target
does not install is left out. The plan holds what the second step prints, as
`runner.packages` (name and version). Planning refuses anything else by name,
and writes no plan: a line that is not a pin (`name==version`), a line with a
marker left, a pin the export does not hold, or a command that fails. The
default groups are exported and no extra: as `uv sync` installs them.

Planning reads the lock the matrix names and no other: its SHA-256 is compared
with the matrix's before the first command runs and again after the second, so
a lock that differs from the matrix's, or one that changes while uv runs, gives
no plan.

The list is made when the plan is written and bound by the plan's digest; it is
not made again when the plan is read, so `submit`, `reconcile` and `report` do
not need uv. The proof record holds the packages the environment holds
(`environment.installed`), and the report compares them with the plan's again
instead of trusting the record's `matches`; a record that lists problems of
its own is refused. A project whose lock installs no package for the target is
in sync with an empty environment.

**Limits of planning.** Planning needs uv on the machine that plans (0.13.0
is the version this was checked with). The first step reads the lock alone and
needs neither the cache nor the network; the second reads each pinned
package's metadata, so with an empty uv cache it reads the package index. The
list is what uv says for `target`. An image whose Python has another version,
machine or system than `target` names fails the proof, which reads the three
inside the container.

The interpreter is checked because the environment is the lock's project, but a
virtual environment's `python` is a link to another interpreter: the image's own,
or one the operator's environment names. The proof follows the link and hashes
the file it finds. A process that would import from anywhere else, the plan
directory or a directory named in `PYTHONPATH` for example, fails the proof as
well. Of the interpreter's library only the paths below its own base prefix
count: a `stdlib` or `platstdlib` that is a site directory or lies below a
directory the job binds from the host does not.

**The variables a container receives.** Every container of a job starts with
`--cleanenv`, so nothing of the batch script's environment reaches it except
what the harness passes itself. The list is fixed; a matrix cannot add to it or
take from it, as an added variable could change what a process imports or which
library it loads. Each variable of the list that is set in the step's task is
exported with the prefix the container program reads, `APPTAINERENV_` for
`apptainer` and `SINGULARITYENV_` for `singularity`, with its value as it is,
whatever `=` or comma it holds; a variable that is not set stays unset in the
container. Before that the task's shell unsets every variable with either prefix
that it finds, so one left in the environment a job was submitted from reaches no
container.

The job passes no variable with `--env`. That flag reads each of its words by
the number of `=` in it (Apptainer 1.0.3 to 1.4.0 and SingularityCE 3.11 to
4.2, where it is a `pflag` flag): with one `=` the whole word is one pair, commas
included, so `CUDA_VISIBLE_DEVICES=0,1` arrives whole; with two or more the
word is one comma-separated line of pairs, so `A=x,B=y` is two pairs and
`A=x=1,2` is refused; with none the word is refused. A value that holds both an
`=` and a comma cannot be given this way.

| Variable | Why it is passed |
| --- | --- |
| `TMPDIR` | Where the job's temporary directory is, on the host and in the container |
| `SLURM_JOB_ID`, `SLURM_STEP_ID`, `SLURM_PROCID`, `SLURM_LOCALID`, `SLURM_NODEID`, `SLURM_NTASKS`, `SLURM_NTASKS_PER_NODE`, `SLURM_CPUS_PER_TASK`, `SLURM_JOB_NUM_NODES`, `SLURM_STEP_NUM_NODES`, `SLURM_JOB_NODELIST`, `SLURMD_NODENAME`, `SLURM_CPU_BIND`, `SLURM_MEM_BIND`, `SLURM_TIME_FORMAT`, `SLURM_CONF` | What Slurm sets for the step: the harness reads the process's rank and node from them, and a distributed workload its layout |
| `NEST_BENCH_JOB_INDEX` | The job's index in the plan, set by the batch script |
| `MASTER_ADDR`, `MASTER_PORT` | Where the ranks of a distributed step find each other |
| `CUDA_VISIBLE_DEVICES` | The GPUs Slurm allocated to the step |
| `NCCL_DEBUG`, `NCCL_DEBUG_SUBSYS`, `NCCL_DEBUG_FILE` | NCCL's log, which the `nccl-allreduce` step writes to its results |

No `PYTHON*`, `UV_*`, `LD_*` or `PATH` variable is passed, and no other `NCCL_*`:
a process uses the image's own `PATH`.

A rank that cannot establish each of them still writes its record, with
`matches: false` and the problems it found. `srun --kill-on-bad-exit=1` then ends
the proof step at the first failing rank, so not every rank always leaves a
record; the job exits before any workload step, and `submit` stops before the
next job. When a later step finds another runtime than its rank proved (the
image file, the lock or the environment changed after the proof, or the
step's interpreter, import path or packages differ from what its rank proved),
that step
writes `unavailable` records without measurements, the job ends `FAILED`, and
the ledger's stop reason names those records. In both cases the ledger's stop
reason (`submissions.json`, `stopped`) and the job's Slurm output file name the
problems, for example:

```text
job 0 proof: rank 0: the image file /path/to/runtime.sif the runtime started has
SHA-256 <hash>, not the approved <hash>
```

**Cost.** Every rank reads the whole image file once per job to hash it, inside
the allocation, so this time counts in the job's elapsed time and in its
GPU-hours. As an estimate, not a measurement: about 10 seconds per rank for a
10 GB image read at roughly 1 GB/s per core, plus one cold read of the file per
node, which a shared file system may serve more slowly. Include it in the dry
timing that sizes the allocation's `time`.

**Limits.** The proof hashes the file at the path the container runtime reports,
not the file the runtime itself opened. Someone who can write the image
directory can swap a file out and back in the time between the runtime's start
and the proof's read, and that is not detected. The proof also trusts its
records: a record written by another process with a correct digest is accepted,
as is every other record of the harness (#445). The interpreter's hash is of the
file at the path the process resolves, and a proof made with the approved
interpreter in hand can be written without running the workload. The proof
finds mistakes; it does not defend against someone who forges it on purpose.

A reader of a proof record (`submit`, `reconcile`, `report`) also checks its
shape before it trusts it: a record whose keys or values have another form, or
whose `matches` is not what its own values give, is refused by name, for example
`results/7/proof/rank0.json: not a well-formed proof: its problems is not a list
of problems`, and a record that names another job than its results directory
belongs to. A workload record (`results/<job>/<variant>.<workload>.<round>.rank<N>.json`)
is read as strictly: every key is required and no other is allowed, the layout
names a host and its CPUs, and each metric has its name, unit, direction and
samples. A record of another shape is refused by name and never with a
traceback, for example `results/7/native.probe.0.rank0.json is not a
well-formed workload record: its status 'fine' is not one of ('ok', 'failed',
'unavailable')`. A well-formed record whose `job_index` names no job of the plan
is a reconciliation problem, which the report lists.

To read the proof in the report:

- `proof.approved` is what the plan's runner names: the container program, the
  image file, the environment lock, the interpreter's SHA-256, the target and
  the packages the lock installs there.
- `proof.method` says how each value was obtained.
- `proof.jobs` holds, per Slurm job ID, `ranks` (how many ranks proved the
  approved runtime), `image_sha256`, `environment_lock_sha256`, `environment`
  and `matches`. `ranks` counts only the ranks that matched. When none did, it
  is `0` and the three values are null; when some ranks matched and another is
  missing or found a problem, `ranks` counts the matching ones, the three values
  are theirs and `matches` is `false`. `problems` names what kept the job from
  matching.
- Every workload record carries a `runtime` attestation (the image file, its
  inode, size and modification time, the lock's SHA-256 and the environment). The
  report compares each with the job's proof, and a record that ran with another
  image file, lock or environment fails its step.

A job that cannot prove the approved runtime makes the report's `verdict` not
`ok` and every variant `unreconciled` or `failed`, so its measurements are never
compared with the baseline.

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
unless the operator redefines it. Removing the profile from `SLURM_PROFILES` also stops it applying, but a caller
that still selects it by name is then refused (`slurm_profile_unknown`) instead of
running native, so move those callers off it first.

To roll back a tuned default, don't switch `default` back to `native`. Publish a
new `version` of the same entry whose `defaults` are the previous version's
defaults exactly (its `srun` and `sbatch` values), with `overridable`,
`restricted` and `exclusive_nodes` unchanged, so every request and Project default
that was accepted before is still accepted; attempts keep the `id@version` they
ran with. The built-in `native@0` permits no allocation option, so switching
`default` to it would refuse callers that use `sbatch.qos`, `sbatch.account` or
`sbatch.exclusive` through the tuned entry. See
[Override precedence and fallback](performance-profiles-design#35-override-precedence-and-fallback).

## Operator runbook

A benchmark run needs a **GO from the operator in the relevant HPC session**,
naming the approval record's digest, before any submission, installation or
configuration change. Implementation and review alone authorize nothing. Do not
use shared Main or Release capacity without that approval. Everything below uses
placeholders: `/path/to/...` for paths, `<platform-id>` for the Platform.

1. **Prepare the approval request.** Write down the Platform, partition, Slurm
   account, QoS, Nest Project and HPC identity; the candidate Nest commit, runtime
   image digest, the container program, and the benchmark image file and
   environment lock with their SHA-256; the job count, *including any
   environment build and dry timing*; walltime per job; the total GPU-hour cap;
   concurrency (one benchmark job at a time) and the shared account's GPU limit
   across its other users; isolation (no other users' jobs touched, no
   `--exclusive`); stop conditions (any failed or unknown submission, unexpected
   `AllocTRES`, a budget overrun, a broken rank layout, a job that cannot prove
   the approved runtime); cleanup; and the baseline
   and rollback (none needed: nothing in Nest changes). See the
   [Stage B checklist](performance-profiles-design#46-stage-b-budget-and-approval-checklist).
2. **Prepare the runner.** Each step of the batch script runs
   `srun … <container program> exec … <image> uv run --frozen --no-sync --project
   /path/to/bench-env python nest_bench.py run …`. The image must reach PyTorch
   (and NumPy for `cpu-triad`) built for the Platform, for example the canonical
   runtime image with a pinned benchmark project. Describe that in the matrix's
   `runner` object:

   ```json
   "runner": {
     "container": "apptainer",
     "image": {"path": "/path/to/runtime.sif", "sha256": "<sha256sum of the file>"},
     "environment_lock": {"path": "/path/to/bench-env/uv.lock", "sha256": "<sha256sum>"},
     "interpreter_sha256": "<sha256sum of the image's python>",
     "target": {"platform": "x86_64-manylinux_2_39", "python": "3.14"},
     "options": ["--nv"],
     "command": ["python"]
   }
   ```

   Set `container` to the Platform's `CONTAINER_EXECUTABLE`, `--no-oci` when it is
   `singularity`, and the two hashes with `sha256sum`. `plan` refuses anything
   else in `options`, a relative path, a lock file not named `uv.lock` and a
   `runner` that is a command line ([Runner](#plan-approval-and-accounting-records)).

   The harness binds each job's own temporary home directory, the plan directory
   and the directories of the image file and the lock into the container, so a
   process inside can read the files it proves. It starts each container with
   `--cleanenv` and no `--env`: the variables a workload needs reach it under
   the container program's own prefix, as
   [the variables a container receives](#runtime-proof) says.
   Building the benchmark environment (`uv sync` in `/path/to/bench-env`) is a job
   and counts toward the budget; the benchmark jobs never sync it.
   Size `time` and `rounds` from a dry timing of one step per workload with this
   runner (interpreter start, PyTorch/CUDA import and NCCL setup on every rank add
   to each step, and every rank's hashing of the image before the first step
   adds to each job: see [Runtime proof](#runtime-proof)); that timing job is
   part of the approved budget too. The draft
   matrix's 72 steps in 45 minutes is a placeholder, not a measured fit.
3. **Plan.** Copy the draft matrix in `benchmarks/slurm-profiles/`, set
   `allocation.account` to the approved account (planning refuses `null`), set
   `candidate` to the exact Nest commit and runtime image digest, the runner's
   image file and environment lock as in step 2, and adjust variants, `jobs`,
   `rounds`, `allocation.nodes` (at most 4) and `budget` (`max_jobs` and the
   total `max_gpu_hours`) to the request. Then:

   ```bash
   python3 benchmarks/slurm-profiles/nest_bench.py plan my-matrix.json --out /path/to/plan
   ```

   Review `plan.json` (allocation, variants and their `support`, step count,
   `budget.gpu_hours_reserved` against `budget.max_gpu_hours`) and the
   `job-N.sbatch` files. Send the plan digest that `plan` prints, with the request,
   for approval. Changing anything afterwards changes the digest and needs a new
   approval.
4. **Record the approval.** After the operator approves that plan digest and
   budget, write the approval record from the reviewed plan:

   ```bash
   python3 /path/to/plan/nest_bench.py approve --plan /path/to/plan/plan.json \
       --approver <operator> --expires 2026-01-31T09:00:00Z \
       --claims-dir /path/to/operator/claims --out /path/to/approval.json
   ```

   It checks the image file and lock on disk, copies the plan digest, `<platform-id>`
   and budget from the plan, binds the claims directory and prints the approval
   digest. The operator's GO names that digest. Keep the record with
   the plan directory; it is not a secret, but it stays operator-only like the
   report.
5. **Submit, only after the GO**, on the login node with the approved identity:

   ```bash
   python3 /path/to/plan/nest_bench.py submit --plan /path/to/plan/plan.json \
       --approval /path/to/approval.json --approval-digest sha256:<digest from the GO>
   ```

   `submit` refuses before any `sbatch` if the approval does not match, has
   expired or is not yet valid, the budget rules fail, the image file or the lock
   changed, or the plan was already claimed in the approval's claims directory. It submits one job at
   a time and stops at the first failed or unknown submission or job. Do not
   resubmit or retry. A stopped run needs a new plan, approval and GO. If `submit`
   stopped because a job's state is unknown, check that job with `squeue` and
   `sacct` before doing anything else. If it stopped because a job could not
   prove its runtime, read the reason in `submissions.json` and in the proofs
   under `results/<job>/proof/`, report it, and stop: do not edit the plan, the
   image file or the lock to make the proof pass.
6. **Reconcile with Slurm accounting.**

   ```bash
   python3 /path/to/plan/nest_bench.py reconcile --plan /path/to/plan/plan.json \
       --approval /path/to/approval.json
   ```

   It exits with status 1 and lists every problem when a job is missing from
   `sacct`, was requeued, did not complete, ran outside the planned account,
   partition, QoS, nodes, GPUs or time limit, when a job's ranks did not prove
   the approved image file, lock and environment, or when the GPU-hours used
   exceed the approved cap. Rerun it if `sacct` is only lagging. Otherwise report the
   problem and stop; don't fix it by editing records.
7. **Verify the layout.** The report's `allocations` copies each job's
   `AllocTRES`, node list and state from `results/<job>/job.txt` as captured when
   the job started; `provenance` holds the terminal values from `sacct`. The
   layout checks refuse a step whose ranks ran on the wrong number of hosts, whose
   global ranks are not `node_rank × tasks_per_node + local_rank`, or whose ranks
   on one host see different or repeated GPU lists. Review CPU masks and memory
   locality in the probe records. NCCL transport from a single-node plan is
   labelled as no evidence of inter-node transport.
8. **Report.**

   ```bash
   python3 /path/to/plan/nest_bench.py report --plan /path/to/plan/plan.json \
       --results /path/to/plan/results --accounting /path/to/plan/accounting.json \
       --out report.json
   ```

   Only a report with `verdict: ok` is evidence. Check `proof` first (see
   [Runtime proof](#runtime-proof)): `proof.jobs[<job>].matches` must be `true`
   with `ranks` equal to the job's task count, and `proof.approved` must name the
   image file and lock the request named. A report whose jobs proved another
   runtime is not evidence, whatever its measurements say. A variant with a
   failed step, as after a record's attestation was edited, makes the verdict not
   `ok` too; the report's `problems` name the variant.

   The full report, with host names, node lists, job IDs, `AllocTRES` and paths,
   stays operator-only. Post a sanitized summary on the issue: report, plan and
   approval digests, the image file's and lock's SHA-256 that every job proved,
   the number of jobs and their terminal states, GPU-hours used against the cap,
   variant statistics and outcomes, failures, variability, and
   `unsupported`/`unverified` variants, with no host, node, account, partition or
   path names. Do not retry
   silently or expand the budget.
9. **Propose defaults.** A profile change cites the report digest for each
   measured value, states where it applies, keeps override precedence, and is
   reviewed separately from the harness. Its rollback publishes a defaults-only
   version of the same entry, as described
   [above](#map-a-benchmark-profile-to-an-operator-profile). Write the entry as
   described in [Platform Slurm profiles](slurm-options#platform-slurm-profiles);
   it reaches calls only when the operator sets it in the Platform's
   `SLURM_PROFILES` and, for a restricted profile, grants it to a Project's
   account. Promotion follows the
   [Stage C gate](performance-profiles-design#37-promotion-gate-stage-c).

## Develop and test

```bash
uv run pytest tests/test_slurm_profile_bench.py tests/test_slurm_profile_bench_approval.py
uv run ruff check benchmarks && uv run ruff format --check benchmarks
```

The tests cover matrix and profile validation, refusals, the two contrasting
profiles, plan determinism and budget, script rendering and quoting, the probe
against a fake sysfs/procfs node, NCCL log classification, report statistics and
outcomes, and a plan → run → report pass through the CLI on a fake two-node
allocation. `test_slurm_profile_bench_approval.py` runs plan → approve → submit →
reconcile → report against the `FakeHpc` test backend, whose `sbatch`, `srun`,
`sacct`, `scontrol`, `apptainer`, `singularity` and `uv` are local shims. It
also covers a missing, mismatched, edited, expired or not-yet-valid approval,
budget violations (more than 4 nodes, `--exclusive`, a GPU-hour overrun) and
accounting mismatches (`AllocTRES`, state, account, partition, elapsed time,
missing or requeued jobs, stray results).

For the runtime proof, the tests run whole jobs against the fake cluster: the
normal case with `apptainer` and with `singularity`; the approved image path on
the command line while the container program starts another image; the image
file or the lock replaced after the job's own check on the host; and a container
program that cannot start, so no rank leaves a proof. In each failing case no
workload step starts, `submit` stops before the next job, and reconciliation and
the report refuse the run. With either container program, each step of a job
(the proof, a `cpu_bind` variant and `nccl-allreduce` included) starts its
container with `--cleanenv` and no `--env`. `tests/test_slurm_profile_bench.py`
checks each value
of the runner object and the proof of one rank on its own, what planning takes
from uv's two answers and refuses, and that this repository's own `uv.lock` is
planned as real uv reads it for a Linux target (skipped where `uv` is not
installed; it reads the package index when uv's cache is empty). None of the tests
runs a real Slurm or container command.
