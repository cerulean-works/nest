# Structured Slurm options and process binding

Background for operators and experienced users: how Nest models validated `sbatch`
and `srun` options, which ones it accepts, and how each value is chosen from the
request, the Project and the Platform's Slurm profile.

> [!NOTE]
> Calls accept `srun` step options of a distributed call and `sbatch` allocation
> options (`qos`, `account`, `exclusive`), with `.remote()` and `.submit()`, through
> a Controller that admits calls with the Execution Registry (see
> [In calls](#in-calls)). Allocation options work only where the operator's Platform
> Slurm profile permits them (see [Platform Slurm profiles](#platform-slurm-profiles));
> without one, the `native` profile permits none and calls behave as before.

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
| `sbatch.qos` | A QoS name the Project's account is granted on the Platform | `--qos` |
| `sbatch.account` | A Slurm account linked to the Project for the mode (lowercase); request only | `--account` |
| `sbatch.exclusive` | `"true"` (or `True` in Python): whole nodes | `--exclusive` |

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
- `unsupported`: `sbatch.constraint` and `sbatch.gres` (GPUs are the portable
  `gpu` and `gpu_type`). `srun.gpus_per_task` would hide a node's other GPUs from
  each rank.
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

The default profile, `native` version 0, sets nothing, permits every step option
and no allocation option, so jobs keep today's command line until a reviewed tuned
profile exists. A request or Project value for an `sbatch` option must be
overridable in the profile (`not_permitted`). Whatever layer it comes from,
including the profile's own default, a QoS or exclusive allocation that would be
submitted must be granted to the Project's account on that Platform
(`not_entitled`). An account comes only from the request; Project defaults and
profiles cannot set one, since the Project's default account is the Slurm Account
Registry's (see [Map Slurm accounts to Projects](./slurm-accounts)).

Slurm refuses `--hint` together with `--cpu-bind`. One layer that sets both is
refused (`conflict`); otherwise the highest layer that sets either decides, so a
request for `hint` replaces a profile's `cpu_bind` instead of combining with it.

Project and profile step defaults do not apply to a single-process call.

## Platform Slurm profiles

The operator defines a Platform's profiles in `NEST_PLATFORM_<ID>_SLURM_PROFILES`
(inline JSON) or `NEST_PLATFORM_<ID>_SLURM_PROFILES_FILE`, read at startup:

```json
{
  "default": "tuned",
  "profiles": [
    {"id": "tuned", "version": 3,
     "defaults": {"srun": {"cpu_bind": "cores", "mem_bind": "local"}},
     "overridable": ["srun.cpu_bind", "srun.mem_bind", "sbatch.qos", "sbatch.account",
                     "sbatch.exclusive"],
     "exclusive_nodes": {"gpu": {"cpus": 112, "gpus": 8}}},
    {"id": "latency", "version": 1, "restricted": true,
     "defaults": {"sbatch": {"qos": "fast"}, "srun": {"hint": "nomultithread"}},
     "overridable": ["srun.hint"]}
  ]
}
```

- `default` is used by calls that select no profile (`native` when unset). The
  `native` profile always exists unless redefined, so `slurm={"profile": "native"}`
  keeps today's behavior.
- `version` is recorded with every attempt (`slurm.profile`); bump it on every
  change.
- `overridable` lists what a request or Project default may set; it defaults to
  every step option and never includes an allocation option unless listed.
- A `restricted` profile needs a `profile` grant of the Project's account. The
  default profile can't be restricted. Selecting a profile chooses defaults; it
  never grants a QoS, an account or exclusive nodes.
- `exclusive_nodes` declares, per partition, the CPUs and GPUs (GRES) of a whole
  node. It is one physical fact: the Controller refuses to start when two
  profiles declare different node sizes for a partition, or when a node size
  declares fewer GPUs than the GPU type inventory's largest `max_gpus_per_node`
  on that partition. Admission reserves at least the inventory's GPUs per node.
  `sbatch.exclusive` is admitted only on such a partition, and admission reserves
  every CPU and GPU of each node, because Slurm allocates all CPUs and
  GRES of an exclusive job's nodes (and only the memory it requested). The
  reservation is checked against the admission limits like any other. Elsewhere it
  is refused (`slurm_exclusive_unaccounted`). The node size is an aggregate GPU
  count, not a per-type composition, so it cannot prove that every GPU of an
  exclusive node is of an explicit `gpu_type` the call is entitled to: an exclusive
  call with an explicit `gpu_type` is refused (`slurm_exclusive_gpu_type_unproven`).
  Where the GPU type inventory caps GPU types (`gpu_type_limits`, see
  [Explicit GPU types](gpu-types)), the whole nodes' GPUs, even for a call that
  asks for none, are attributed and counted like any other reservation, under
  the same admission lock: on a partition with a single GPU type they count
  against that type's cap, and on a partition where Slurm could place them on a
  capped type among others the call is refused (`gpu_type_required`).
  The managed rank layout still runs one rank per requested GPU.

A tuned default profile applies to every call, including distributed calls without
`slurm=`; roll out the worker bundle first, since a worker without step options
refuses calls that would get step defaults.

### Grants and Project defaults

```bash
nest-db account allow-slurm-grant nano4 chem qos high --project-id "$PROJECT" "${ops[@]}"
nest-db account allow-slurm-grant nano4 chem exclusive --project-id "$PROJECT" "${ops[@]}"
nest-db account allow-slurm-grant nano4 chem profile latency --project-id "$PROJECT" "${ops[@]}"
nest-db account slurm-defaults nano4 --project-id "$PROJECT" \
    --set '{"srun": {"cpu_bind": "cores"}}' "${ops[@]}"
```

Grants hang off the Project's account link: unlinking the account or revoking the
Platform grant removes them. They are rechecked, share-locked, when the attempt is
recorded, so a grant removed during admission refuses the call before `sbatch`.
Project defaults are validated with the closed vocabulary when set, and again on
every call against the profile and grants then in force: a default the profile no
longer permits refuses the call rather than being dropped. Every change is in the
security audit log (`slurm_account.slurm_grant.*`, `project.slurm_defaults.*`).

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
| `slurm_options_unavailable` | `FAILED_PRECONDITION` | The Controller has no Execution Registry (legacy Slurm path or local executor). |
| `slurm_option_not_permitted` | `PERMISSION_DENIED` | The profile does not permit the option, the Project's account is not granted it (or lost the grant before the attempt was recorded), or a restricted profile is not granted. |
| `slurm_profile_unknown` | `INVALID_ARGUMENT` | The Platform has no such profile. |
| `slurm_exclusive_unaccounted` | `FAILED_PRECONDITION` | `sbatch.exclusive` on a partition whose node size the profile does not declare. |
| `slurm_exclusive_gpu_type_unproven` | `FAILED_PRECONDITION` | `sbatch.exclusive` together with an explicit `gpu_type`; drop one of them. |
| `slurm_defaults_invalid` | `FAILED_PRECONDITION` | The Project's stored defaults are not valid any more. |
| `account_not_permitted` | `PERMISSION_DENIED` | `sbatch.account` names an account not linked to the Project for the mode. |

A Controller from before allocation options (#299) refuses any `sbatch` option with
`slurm_option_unsupported`, and the SDK sends a profile selection only to a
Controller that lists `slurm_profile`.

An admitted call's `--qos` and `--exclusive` reach only the worker's `sbatch` (never
an environment build's), after the backend checks each again; an explicit account
is the job's own `--account`. Step flags reach only the worker's `srun` for the ranks, as its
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
(requested when the call selected it, else the Platform's default). A call without
options, on a Platform whose default profile sets nothing and a Project without
defaults, records nothing new.

### Observed Slurm metadata

Each attempt also records what Slurm itself reported about its allocation: the
partition, QoS, account and nodes from the `squeue` the Controller runs anyway
(while waiting for a blocking call, or answering `GetExecution`), replaced by the
accounting collector's final `sacct` record. `GetExecution` returns it in
`ExecutionStatus.observed_slurm` (field 26): `source`, `observed_at`, `partition`,
`qos`, `node_list`, `account_matches` and `mismatches` (any of `partition`, `qos`,
`account` that Slurm reports differently from what was submitted). The account name
itself is never in the reply. Nothing is filled in from the request: a field Slurm
did not report stays empty, and an attempt never observed leaves the field unset.

### Mixed versions, rollout and rollback

- An older SDK never sends the field; nothing changes for it.
- A new SDK refuses to send options to a Controller without the `slurm` capability.
- A new Controller refuses options when the Platform's worker script predates them.
  Roll out the Controller and the worker bundle together (a bundled Controller stages
  its own worker script); unset calls run unchanged on either.
- Rolling the Controller back stops it listing `slurm`, so a new SDK refuses such
  calls instead of running them without their options. Attempts already recorded
  keep their `srun.*`, `sbatch.*` and `slurm.profile` options.
- Allocation options, profiles and observations need migration 0035 (see
  [Database migrations](database#0035-slurm-allocation-policy)). Removing a
  Platform's `SLURM_PROFILES` returns it to the `native` profile: allocation options
  and restricted profiles are refused again, never dropped.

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
