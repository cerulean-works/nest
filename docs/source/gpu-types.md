# Explicit GPU types and runtime-compatible placement

GPU count, GPU type and partition are independent. A call that names no GPU type
runs exactly as before. A call that names one gets that type or is refused before
anything is staged or submitted. Nest never substitutes another type, for example
H200 for GB200 or the reverse.

> **Status.** The capability inventory, the resolver and their tests exist in
> [`nest.gpu_types`](./api/gpu-types). **No public SDK argument exists yet, and no
> call can request a GPU type.** The SDK, protocol, Controller and backend changes
> come after per-call partition selection and the structured Slurm option
> integration ([Structured Slurm options](./slurm-options)), so that a call has
> only one way to name a type. The spelling below is proposed.

```python
@nest.remote(gpu=8, gpu_type="h200", partition="h200_32gpu", nodes=2)
def train(): ...
```

`gpu` stays GPUs per node. The partition and GPU type names are examples; the
operator's inventory defines the real ones.

## The capability inventory

The operator publishes one inventory per Platform. It is server-side
configuration, never built from client input:

| Field | Meaning |
| --- | --- |
| `platform_id`, `version` | The Platform, and a version bumped on every change. |
| `verified_at`, `max_age_hours` | When the operator last checked it against the site, and how long that check stays valid. |
| `gpu_types` | The logical GPU types the Platform defines, such as `h200`. |
| `partitions[]` | For each partition: `cpu_architecture` (`x86_64` or `aarch64`, as `uname -m` reports on the compute nodes), `cuda_driver` (highest CUDA version the driver supports), `workdir`, optional `max_time_minutes`, and the `offers` described below. |
| `partitions[].offers[]` | Each GPU type on the partition: `gpu_type`, how Slurm enforces it (`enforcement` and `value`), `max_gpus_per_node` and `max_nodes`. |
| `runtimes[]` | At most one verified worker image per CPU architecture: `digest` (`sha256:`), `cpu_architecture` and the `cuda` version it needs. |

Unknown keys are refused, so a misspelled field cannot quietly weaken the inventory
([`PlatformCapabilities.from_dict`](./api/gpu-types)).

### How Slurm enforces a type

| `enforcement` | `value` | Flags | Use when |
| --- | --- | --- | --- |
| `gres` | The typed GRES name, such as `nvidia_h200` | `--gpus-per-node=nvidia_h200:8` | The site defines typed GRES. The name may differ from the logical type. |
| `constraint` | A node feature, such as `gpu_gb200` | `--gpus-per-node=8 --constraint=gpu_gb200` | The operator has verified that the feature selects only nodes of that type. |
| `partition` | none | `--gpus-per-node=8` | Every node in the partition has that type. Allowed only when the partition lists exactly one type. |

A partition that mixes GPU types must enforce each one with `gres` or `constraint`;
otherwise the inventory is refused. The flags replace the `--gpus-per-node=<gpu>`
that Nest sends today. Values must be plain names, so no inventory or caller text can
add another flag.

## What is checked before submission

For a call that names a GPU type, in this order:

1. The name is a single plain type (`h200`; not `h200:8`, `h200,gb200` or a flag).
   Matching is case-insensitive.
2. At least one GPU is requested: `gpu=0` with a type is refused.
3. The Platform has an inventory, and it is fresh: not older than `max_age_hours`
   and not dated in the future. A missing or stale inventory refuses every
   explicit type until the operator verifies the site again.
4. The Platform defines the type.
5. The Project is entitled to the type on this Platform with its Slurm account and
   execution authority. Entitlements are read for every request, so a revocation
   applies to the next call.
6. The partition is in the inventory and offers the type. The partition is the one
   the call will run on anyway: the Platform's fixed or default partition, or a
   separately authorized explicit one. Nest never picks a different partition,
   account, Platform or execution authority to satisfy a type.
7. The shape fits: `gpu` within `max_gpus_per_node`, nodes within `max_nodes`, and
   walltime within the partition limit. Project and Platform admission limits
   still apply afterwards.
8. A runtime image exists for the partition's CPU architecture, and the
   partition's driver supports the CUDA version the image needs.

Nest never infers a GPU type from a partition name, or a CPU architecture from a GPU
name. Only the inventory decides. Passing these checks does not guarantee a start
time: Slurm stays authoritative and may still queue or refuse the job.

## Architectures, runtime images and caches

A Grace (`aarch64`) GB200 partition cannot reuse an `x86_64` runtime image or
environment. Each architecture needs its own verified image, and environment caches
must be keyed by the compute nodes' architecture and image
([`GpuPlacement.cache_identity`](./api/gpu-types)). The current runtime ID hashes
the image and the **login node's** `uname -m`, which is not enough once compute
partitions have a different architecture from the login node. The integration
switches typed placements to the partition-scoped identity.

Environment builds are checked separately from worker placement. A build partition
must have the same CPU architecture and work directory as the worker partition
([`check_build_compatible`](./api/gpu-types)); otherwise the call is refused instead
of building an environment the workers cannot run.

## Idempotency and provenance

Only a requested type enters the request digest, and nothing enters it when no type
is requested, so existing idempotency keys keep their digests. Each attempt will
record the requested and resolved type, its origin (`request`, or `native` when no
type was named), the enforcement, the CPU architecture, the runtime image digest and
the inventory version ([`GpuPlacement.record`](./api/gpu-types)). The GPU type
actually observed comes separately from the worker and Slurm accounting.

## Integration and mixed versions

These steps remain, each on an updated `dev` and after per-call partition selection:

1. SDK: one canonical spelling shared by `.remote()` and `.submit()`, validated
   locally with [`parse_gpu_type`](./api/gpu-types) without network access.
2. Protocol: a new request field. A Controller that predates it would ignore an
   unknown field, so the client sends a type only to a Controller that advertises
   support. An older Controller therefore refuses the call instead of silently
   running on whatever GPU the partition gives. Calls without a type are unchanged
   in both directions.
3. Controller and admission: load the inventory from operator configuration,
   resolve with the Project's server-side entitlement, keep service-principal
   restrictions, and persist the record per attempt.
4. Backend: use the placement's flags in place of `--gpus-per-node=<gpu>`, and
   use the architecture-scoped cache identity for environment builds.
5. Distributed calls keep the managed rank contract: one rank per GPU, with every
   GPU on the node visible to each rank.

## Operator acceptance on real hardware

Synthetic tests prove the command line and the refusals, not the site. No live
H200 or GB200 result is claimed here. Before enabling explicit types on a Platform,
an operator-approved run (named account, partition, budget, walltime and job
count) should record, for each type and partition:

- `scontrol show node` GRES and features, compared with the inventory;
- for a mixed partition, that a typed request lands only on nodes of that type, and
  that a request for an absent type is refused by Nest and never reaches `sbatch`;
- `nvidia-smi -L` and `CUDA_VISIBLE_DEVICES` in the worker, and the GRES that
  `sacct` reports for the job;
- `uname -m` on the compute node, the runtime image digest, and that environment
  builds for `aarch64` and `x86_64` land in separate caches;
- that cancelling the job stops it and the execution reconciles.
