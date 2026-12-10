# Structured Slurm options and process binding

Background for operators and experienced users: how Nest models validated `sbatch`
and `srun` options, which ones it accepts, and how each value is chosen from the
request, the Project and the Platform's Slurm profile.

> [!NOTE]
> Calls accept `srun` step options of a distributed call today, with `.remote()` and
> `.submit()`, through a Controller that admits calls with the Execution Registry
> (see [In calls](#in-calls)). Allocation (`sbatch`) options, Project defaults and
> tuned Platform profiles are not available yet: the Controller resolves against
> the `native` profile only, so each option is the caller's own or omitted.

Nest-managed jobs follow progressive disclosure. A simple call sets only the
portable `gpu`, `cpu`, `nodes`, `memory` and `time` fields and gets the Platform's
defaults. An experienced user may override a small set of validated `sbatch`
allocation and `srun` step options:

```python
@nest.remote(
    gpu=8,
    nodes=2,
    slurm={"srun": {"cpu_bind": "cores", "mem_bind": "local", "distribution": "block:block"}},
)
def train(): ...
```

There are no user tiers and no raw flags. Slurm stays authoritative: these options
shape the request Nest submits; they never schedule.

## Supported options

| Option | Values | Flag |
|---|---|---|
| `srun.cpu_bind` | `none`, `cores`, `threads`, `sockets`, `ldoms` | `--cpu-bind` |
| `srun.gpu_bind` | `none` | `--gpu-bind` |
| `srun.mem_bind` | `none`, `local` | `--mem-bind` |
| `srun.distribution` | `block` or `*` at the node level, then up to two of `block`, `cyclic`, `fcyclic`, `*` (`block:cyclic`) | `--distribution` |
| `srun.hint` | `compute_bound`, `memory_bound`, `multithread`, `nomultithread` | `--hint` |
| `sbatch.qos` | A QoS name the Project is granted on the Platform (not accepted in calls yet) | `--qos` |

Names may be written with `_` or `-`. Values are exact, case-sensitive words from
the table, so a value can never carry a second flag, a shell metacharacter or a
path. The same checks run whenever options are constructed, whether parsed from a
mapping or rebuilt from a protocol message, a database row or a profile, so no layer
can carry an unvetted value to the command line.

Everything else is refused before anything is staged, with a stable reason code:

- `portable`: options that duplicate a portable field (`gpus`, `mem`, `time`,
  `nodes`, `cpus_per_task`, `partition`, ...). Set the portable field instead, so
  one value has one spelling: `mem`, `mem_per_cpu` and `mem_per_gpu` are all
  `memory=`, the memory per node (`sbatch --mem`) that `nest.remote` accepts
  today, a partition is selected with `@nest.remote(partition=...)` (see
  [Select a Slurm partition](./partitions)), and `job_name` is
  `@nest.remote(job_name=...)`, which keeps the `nest-` prefix.
- `managed`: options Nest owns: dependencies, requeue, paths (`chdir`, `output`),
  environment (`export`), the task layout (`ntasks`, `ntasks_per_node`) and
  `kill_on_bad_exit`.
- `unsupported`: `sbatch.exclusive` changes the allocation beyond what admission
  reserves and accounts for, so it is refused until it is. `sbatch.account` is
  not selectable per call today: the Controller chooses the account from the
  Project's grants and default on the Platform (see
  [Map Slurm accounts to Projects](./slurm-accounts)). Per-call account selection
  is not available. `srun.gpus_per_task` would hide a node's other GPUs from each
  rank.
- `unknown`, `duplicate` (the same option twice, in either spelling) and `invalid`
  (a raw flag such as `--cpu-bind`, a non-string or an out-of-vocabulary value).

## The managed rank contract

Step options apply only to a distributed call (`nodes=`), whose worker starts one
rank per GPU with `srun` and shows every rank all of its node's GPUs, selecting one
by `LOCAL_RANK` ([Run distributed functions on several nodes](./multinode)). Nest
refuses anything that would silently change that layout:

- `gpu_bind` other than `none` narrows each rank's visible GPUs.
- A node-level `cyclic`, `fcyclic`, `plane`, `plane=<n>` or `arbitrary`
  distribution does not keep consecutive ranks in blocks per node
  (`incompatible`); only the socket and core levels may vary.
- A step option on a single-process call is refused (`no_step`), not dropped,
  since that call has no `srun` step.

## How each option is resolved

Each option is resolved on its own, from the first layer that sets it:

1. **request**: the caller's value, when the Platform's Slurm profile lists it as
   overridable.
2. **project**: the Project's default on that Platform, checked the same way.
3. **profile**: the Platform's versioned Slurm profile.
4. **native**: nothing; the flag is omitted.

The default profile, `native` version 0, sets nothing and permits every step
option, so jobs keep today's command line until a reviewed tuned profile exists.
A request or Project value for `sbatch.qos` must also be overridable in the
profile (`not_permitted`). Whatever layer it comes from, including the profile's
own default, the QoS that would be submitted must be granted to the Project on
that Platform (`not_entitled`).

Slurm refuses `--hint` together with `--cpu-bind`. One layer that sets both is
refused (`conflict`); otherwise the highest layer that sets either decides, so a
request for `hint` replaces a profile's `cpu_bind` instead of combining with it.

Project and profile step defaults do not apply to a single-process call.

## In calls

`@nest.remote(slurm=...)` validates the mapping when the function is decorated, so
a refused option (any reason above, or `no_step` for step options without `nodes=`)
raises [`SlurmOptionError`](./api/slurm-options) before anything is sent. The SDK
sends the options in `ExecuteRequest.slurm` (field 8) with `.remote()` and
`.submit()` alike, and only to a Controller whose `GetCapabilities` lists `slurm`.
With any other Controller the call fails with `UnsupportedFeatureError` and nothing
is submitted: the options are never dropped silently.

The Controller parses the options again with the same vocabulary, before anything
is authorized or recorded, and refuses what it cannot enforce:

| Reason | Status | When |
|---|---|---|
| `invalid_slurm_option` | `INVALID_ARGUMENT` | Any refusal above, a `hint` and `cpu_bind` conflict, or step options on a single-process call. |
| `slurm_option_unsupported` | `FAILED_PRECONDITION` | Any `sbatch` option: this Controller does not enforce allocation options yet. |
| `slurm_options_unavailable` | `FAILED_PRECONDITION` | The Controller has no Execution Registry (legacy Slurm path or local executor). |
| `slurm_option_not_permitted` | `PERMISSION_DENIED` | The Platform's profile does not permit or grant the option (only with a tuned profile). |

An admitted call's flags reach only the worker's `srun` for the ranks, as its
thirteenth argument, such as `--cpu-bind=cores --mem-bind=local`; never `sbatch`,
and never the interconnect probe. The backend checks every flag again, and the
worker script repeats the check with the same vocabulary before any rank starts. A
worker script that does not declare `# nest-worker-srun-options: 1` would ignore
the argument, so such a call is refused (`WorkerProtocolError`) before the
environment build, staging or `sbatch`.

### Idempotency and provenance

Only the requested options enter the request digest, and nothing enters it when no
option is requested, so existing idempotency keys keep their digests. The two
spellings of a name (`cpu-bind`, `cpu_bind`) are one request; other options under
the same idempotency key are a conflict.

Each attempt records, in its resolved options, every resolved option by its
qualified name (`srun.cpu_bind`), with origin `request` (or the layer whose default
it is), and `slurm.profile`, the profile ID and version it was resolved against
(`{"id": "native", "version": 0}` today). A call without options records nothing
new.

### Mixed versions, rollout and rollback

- An older SDK never sends the field; nothing changes for it.
- A new SDK refuses to send options to a Controller without the `slurm` capability.
- A new Controller refuses options when the Platform's worker script predates them.
  Roll out the Controller and the worker bundle together (a bundled Controller stages
  its own worker script); unset calls run unchanged on either.
- Rolling the Controller back stops it listing `slurm`, so a new SDK refuses such
  calls instead of running them without their options. Attempts already recorded
  keep their `srun.*` and `slurm.profile` options; no schema change is involved.

## Validating a tuned profile on real Slurm

Synthetic tests prove the command line, not its effect, and say nothing about
performance. Before a tuned profile is enabled, an operator-approved run on the
target Platform (named account, partition, budget, walltime and job count) should
record for each binding (see
[Benchmark Slurm launch settings](performance-profiles) for the harness):

- per-rank CPU affinity (`taskset -p`, `SLURM_CPU_BIND`), memory policy
  (`numactl --show`) and visible GPUs (`CUDA_VISIBLE_DEVICES`, `nvidia-smi -L`);
- the rank layout: `RANK`, `LOCAL_RANK`, `NODE_RANK` and host per rank;
- that cancelling the job stops every rank, and the execution reconciles.
