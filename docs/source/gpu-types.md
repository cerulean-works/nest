# Explicit GPU types and runtime-compatible placement

Background for operators and experienced users: how Nest validates an explicit GPU
type against the Platform's capability inventory, and how it keeps H200 and GB200
runtimes and caches apart.

> [!NOTE]
> Explicit GPU types are not available in calls yet. The validator and resolver,
> [`gpu_types`](./api/gpu-types), exist, but `nest.remote` does not accept
> `gpu_type=`, and no job's command line changes. The example below shows the
> intended form.

GPU count, GPU type and partition are independent:

```python
@nest.remote(gpu=8, gpu_type="h200", partition="h200_32gpu", nodes=2)
def train(): ...
```

`gpu` stays GPUs per node. An explicit `gpu_type` is a strict requirement, not a
preference: Nest never runs an `h200` request on GB200 nodes or the other way round,
and never switches partition, account, Platform or execution authority to satisfy
it. Omitting `gpu_type` keeps today's behavior exactly: the job asks for an untyped
`--gpus-per-node=<n>` on its fixed or default partition, and its request digest is
unchanged. The names above are illustrative.

## Operator capability inventory

An explicit type is honored only on a Platform whose operator has published a
verified, versioned capability inventory. For each partition it records:

| Field | Meaning |
|---|---|
| CPU architecture | `x86_64` or `aarch64`, as `uname -m` reports it on the compute nodes |
| GPU types | Logical names, such as `h200`, each with how Slurm enforces it |
| Enforcement | Per GPU type: a typed GRES from the site's `gres.conf` (which may differ from the logical name, such as `nvidia_h200_141gb`), or a node feature the operator verified the scheduler enforces |
| Attestation | A node feature counts only when the operator explicitly attests that it selects only that GPU type; without the attestation it is refused. Within a partition, each GRES type and each feature names at most one GPU type |
| GPUs per node | Per GPU type: the count on each node of that type |
| Runtimes | Digest and architecture of each runtime image verified on those nodes; only images of the partition's own architecture are used, and when there are several the Controller names one |
| Work directory | The shared work directory the nodes mount; empty means unverified |
| Priority | Operator preference for automatic placement; fixed placement ignores it |

The inventory also records its Platform, version, verification time, maximum age
and source. For automatic placement it can name a validated default GPU type and
whether native multi-partition submission is verified; fixed placement ignores
both, so an omitted `gpu_type` stays untyped. Automatic partition placement
reads this same inventory rather than keeping its own. Nest never
infers a GPU type, a CPU architecture or a permission from a partition name, a GPU
name or free resource counts. On a partition that holds more than one GPU type, a
request for a type is accepted only when that type is enforced by a typed GRES or a
verified node feature; a type with only an unverified feature is refused, while the
partition's enforced types stay usable.

## Resolution

With an explicit type, the Controller refuses the call before anything is staged,
checking in this order. The grant is checked before the inventory, so a Project
without one only ever sees `not_entitled` and learns nothing about which types or
partitions exist.

| Code | Reason |
|---|---|
| `invalid` | The type is not a lowercase name of letters, digits, `_`, `.` or `-` (at most 32 characters) |
| `no_gpus` | `gpu=0`: a CPU-only call has no GPU type |
| `unsupported` | The Platform has no inventory |
| `stale` | The inventory is older than its maximum age (30 days by default) or dated in the future |
| `not_entitled` | The Project holds no current grant for that type on that partition |
| `unknown_partition` | The selected partition is not in the inventory |
| `unknown_type` | No partition on the Platform offers the type |
| `mismatch` | The selected partition does not offer the type |
| `unenforced` | The type's node feature is not verified as scheduler-enforced |
| `limit` | `gpu` exceeds that type's GPUs per node on the partition |
| `incompatible_runtime` | No runtime image is verified for the partition's architecture |
| `incompatible_build` | A separate environment build partition does not share the worker partition's architecture, runtime image and verified work directory |

Grants are per `(partition, gpu_type)` pair and read from current server-side
state, so a revoked grant refuses the next call. Admission limits, quotas and
account selection still apply unchanged; Slurm stays authoritative.

The accepted request lowers to exactly one of:

```text
--gpus-per-node=<n>                              # no type: today's flag
--gpus-per-node=<gres_type>:<n>                  # typed GRES
--gpus-per-node=<n> --constraint=<feature>       # verified node feature
```

Every value comes from the validated inventory, so caller text never reaches the
command line. Structured Slurm options refuse `sbatch.constraint`; if that ever
changes, a caller constraint must be refused together with an explicit type,
because `sbatch` keeps only the last `--constraint` and would drop the type's.

## Architecture and caches

H200 and GB200 nodes may need different runtime images. GB200 nodes have Grace
`aarch64` CPUs and cannot run an `x86_64` image or reuse an environment built on
`x86_64`. The runtime cache identity therefore hashes the image digest together
with the partition's architecture, and a partition whose verified image is for
another architecture is refused rather than given the closest match.

The current backend derives its runtime ID from the login node's `uname -m`. That
is correct only while login, build and worker nodes share an architecture;
integrating explicit types must key the environment cache by the worker
partition's architecture instead, before any `aarch64` partition is enabled.

## Records

Each attempt records the requested, resolved and, once Slurm reports it, observed
GPU type, with its origin (`request` or `native`), enforcement, architecture,
runtime digest and inventory version. The observed type comes from the typed GRES
in `sacct`'s `AllocTRES`; when Slurm records no typed GRES, several types or a type
the inventory does not map, it is reported as unknown rather than guessed.

## Compatibility

A Controller that enforces explicit types advertises the `gpu_type/v1` capability.
A client sends `gpu_type` only to such a Controller and otherwise refuses the call
locally, so an older Controller can never drop the constraint silently. Calls
without `gpu_type` work with every Controller version. The same rules apply to
`.remote()` and `.submit()`, to distributed calls (`gpu` per node on every node),
and to service principals within their existing restrictions.

This contract is the eligibility input for automatic placement; it does not
switch partitions or types itself.

## Operator acceptance

No live H200 or GB200 result is recorded for this contract yet. Accepting it on a
real Platform needs separate operator approval and, at minimum:

1. Inventory each partition from `scontrol show partition`, `scontrol show node`
   and the site's `gres.conf`, and verify that a request for a typed GRES or node
   feature cannot land on another type.
2. Verify the runtime image digest and `uname -m` on a compute node of each
   partition, and on the build partition.
3. Run one minimal job per type with the smallest GPU count and walltime, and record
   the execution ID, Slurm job ID and `sacct` `AllocTRES`.
4. Confirm that a mismatched type, an ungranted type and an `x86_64` image on an
   `aarch64` partition are refused before `sbatch`.
