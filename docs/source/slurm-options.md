# Structured Slurm options and process binding (E04)

> **Status: contract and resolver only.** This page records the option model that
> [`slurm_options`](./api/slurm-options) implements. `nest.remote` does not accept
> `slurm=` yet: the SDK parameter, request digest, protocol field, admission and
> worker `srun` lowering land in follow-up changes, sequenced after the open
> walltime, source packaging, preflight and limits work. Until then no job's
> command line changes.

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
| `sbatch.qos` | A QoS name the Project is granted on the Platform | `--qos` |

Names may be written with `_` or `-`. Values are exact, case-sensitive words from
the table, so a value can never carry a second flag, a shell metacharacter or a
path. The same checks run whenever options are constructed, whether parsed from a
mapping or rebuilt from a protocol message, a database row or a profile, so no layer
can carry an unvetted value to the command line.

Everything else is refused before anything is staged, with a stable reason code:

- `portable`: options that duplicate a portable field (`gpus`, `mem`, `time`,
  `nodes`, `cpus_per_task`, ...). Set the portable field instead, so one value has
  one spelling.
- `managed`: options Nest owns: dependencies, requeue, paths (`chdir`, `output`),
  environment (`export`), the task layout (`ntasks`, `ntasks_per_node`) and
  `kill_on_bad_exit`.
- `unsupported`: `sbatch.exclusive` changes the allocation beyond what admission
  reserves and accounts for, so it is refused until it is. `sbatch.account` is not
  selectable per call: the Controller chooses the account from the Project's grants
  and default on the Platform (see [Map Slurm accounts to Projects](./slurm-accounts)).
  `sbatch.partition` has one spelling, `@nest.remote(partition=...)`, which the
  Controller checks against the Platform's permitted partitions
  ([Select a Slurm partition per call](./partitions)), so it is refused here rather
  than resolved twice. `srun.gpus_per_task` would hide a node's other GPUs from each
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

## Idempotency and provenance

Only the requested options enter the request digest, and nothing enters it when no
option is requested, so existing idempotency keys keep their digests. Each attempt
will record the requested options, every resolved option with its origin, and the
profile ID and version ([`ResolvedSlurmOptions.record`](./api/slurm-options)).

## Integration and rollout plan

These steps remain, each on an updated `dev`:

1. SDK: a `slurm=` argument on `nest.remote`, shared by `.remote()` and
   `.submit()`, parsed locally without network access.
2. Protocol: a new `ExecuteRequest` field, the next free number (6 is source, 7
   time and 8 the per-call partition). A Controller that predates it would ignore an unknown field, so
   the client must refuse to send explicit options unless the Controller
   advertises support, rather than have them silently discarded. Rolling back the
   Controller then fails such calls safely; calls without options are unaffected.
3. Admission: resolve against the Platform profile, Project defaults and QoS
   grants; persist the record per attempt.
4. Backend and worker: append `sbatch` flags to the allocation, and pass the
   resolved `srun` flags to the worker as validated words, behind a new worker
   protocol version so an older worker is refused instead of ignoring them.

## Real Slurm acceptance

Synthetic tests prove the command line, not its effect, and say nothing about
performance. Before a tuned profile is enabled, an operator-approved run on the
target Platform (named account, partition, budget, walltime and job count) should
record for each binding:

- per-rank CPU affinity (`taskset -p`, `SLURM_CPU_BIND`), memory policy
  (`numactl --show`) and visible GPUs (`CUDA_VISIBLE_DEVICES`, `nvidia-smi -L`);
- the rank layout: `RANK`, `LOCAL_RANK`, `NODE_RANK` and host per rank;
- that cancelling the job stops every rank, and the execution reconciles.
