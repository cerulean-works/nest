# Explicit GPU types and runtime-compatible placement

Background for operators and experienced users: how Nest validates an explicit GPU
type against the Platform's capability inventory, and how it keeps H200 and GB200
runtimes and caches apart.

> [!NOTE]
> A Controller enforces explicit GPU types only on a Platform whose operator has
> configured a GPU type inventory (see [Configure the inventory](#configure-the-inventory))
> and only for calls admitted through the Execution Registry. Elsewhere it does not
> list `gpu_type/v1`, the SDK refuses a call that requires a type before anything is
> sent, and a type that reaches the Controller anyway is refused
> (`gpu_type_unsupported`). No job ever runs on untyped GPUs in place of a
> requested type. No live H200 or GB200 acceptance has been recorded yet.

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

## Where the GPU type comes from

GPU type names belong to a Platform's inventory, so, like
[partitions](./partitions), they are best chosen per Platform rather than written
into code. A call's type is, in this order:

1. `gpu_type=` on `@nest.remote` (or `remote.Resources`). This is a hard
   requirement, for a function that only runs on that hardware.
2. `NEST_GPU_TYPE`, for every call of the process.
3. The type saved with `nest gpu-types use` for the Platform the Controller runs
   calls on, for this account on this Nest. A type saved for another Platform never
   applies.
4. None: untyped GPUs, with nothing sent.

```console
$ nest gpu-types list            # does this Platform enforce GPU types?
$ nest gpu-types use h200        # calls on this Platform require h200
$ nest gpu-types current         # the type a call would require, and why
$ nest gpu-types forget          # back to untyped GPUs
```

`--platform SLUG` saves or shows the choice for another Platform. Saved types live
in `gpu-types.json` beside `NEST_PREFERENCES_FILE`. They are kept apart from saved
partitions, so a partition never implies a type and a type never implies a
partition. `use` warns when the Controller does not enforce GPU types. A CI
service principal has no saved choice and uses only the decorator or
`NEST_GPU_TYPE`.

The SDK fixes the type before the first send and keeps it for automatic resends
and `recover()`, so one idempotency key always carries one request.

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

## Configure the inventory

The inventory is Platform configuration, read once when the Controller starts
(restart it after a change). Give it inline as `<prefix>GPU_TYPES` or as a JSON
file named by `<prefix>GPU_TYPES_FILE`, not both, where `<prefix>` is the
Platform's `NEST_PLATFORM_<ID>_` (or `NEST_SLURM_` for the single legacy
Platform). Unset means no inventory: every explicit type is refused, as before.

```json
{
  "version": 3,
  "verified_at": "2026-12-01T00:00:00Z",
  "max_age_days": 30,
  "source": "change-1234",
  "partitions": {
    "h200_32gpu": {
      "architecture": "x86_64",
      "workdir": "scratch-a",
      "runtimes": ["sha256:<64 hex digits of the deployed SIF>"],
      "gpu_types": {
        "h200": {"gres_type": "nvidia_h200", "max_gpus_per_node": 8}
      }
    },
    "mixed": {
      "architecture": "x86_64",
      "runtimes": ["sha256:<64 hex digits of the deployed SIF>"],
      "gpu_types": {
        "a100": {"constraint": "a100", "scheduler_enforced": true, "max_gpus_per_node": 4}
      }
    }
  },
  "gpu_type_limits": {
    "h200": {"max_gpus_per_project": 16, "max_gpus": 32}
  }
}
```

| Key | Meaning |
|---|---|
| `version` | Whole number; bump it on every change. Attempts record it |
| `verified_at` | When you last verified it, ISO 8601 with a time zone |
| `max_age_days` | How long it is trusted, 1 to 366 (default 30); after that explicit types are refused as `gpu_type_stale` until you re-verify and restart |
| `source` | A label such as a change ticket, recorded only |
| `partitions` | Each partition calls may require a type on (the Platform's default `PARTITION` or one in its `PARTITIONS`), and optionally the Platform's `ENV_BUILD_PARTITION`. Describing the build partition only lets a typed call's environment build there be verified; it doesn't make it selectable for calls, and it needs no grant |
| `architecture` | `x86_64` or `aarch64`. All partitions of one Platform must share it: a Platform has one runtime image and one environment cache |
| `runtimes` | The SIF digests verified on the partition's nodes. The Controller checks the deployed image (`images/uv-python314.sif`) against it before every typed call |
| `workdir` | Identity of the shared work directory. Needed only when `ENV_BUILD_PARTITION` is another partition: describe that partition too, with the same `architecture`, a runtime in common and the same `workdir`, or typed calls are refused (`gpu_type_incompatible_build`) |
| `gpu_types` | Logical type → exactly one of `gres_type` or `constraint` (with `scheduler_enforced: true`), and `max_gpus_per_node` |
| `gpu_type_limits` | Optional. Logical type → `max_gpus_per_project` and/or `max_gpus` (1 to 100000; the first at most the second), each for a type some partition offers. See [Per-type limits](#per-type-limits) |

Unknown keys, malformed names and partitions the Platform doesn't run calls on are
configuration errors, so the Controller doesn't start rather than loosen a
constraint. Listing a type entitles no one. Grant each Project's Slurm account
each `(partition, type)` pair it may require:

```bash
ops=(--operator "$OPERATOR" --reason "$TICKET")
nest-db account allow-gpu-type nano4 chem h200_32gpu h200 --project-id "$PROJECT" "${ops[@]}"
nest-db account forbid-gpu-type nano4 chem h200_32gpu h200 --project-id "$PROJECT" "${ops[@]}"
nest-db account show nano4 --project-id "$PROJECT"   # gpu_types=h200_32gpu:h200
```

A grant on one partition says nothing about another, including the default. A
non-default partition still needs its own `allow-partition`. Each change is in the
security audit log (`slurm_account.gpu_type.added` and `.removed`), and an active
platform administrator may remove grants. Revoking a grant, unlinking the account
or revoking the Project's Platform grant refuses the next call; the grant is
re-checked, share-locked, when the attempt is recorded.

## Per-type limits

`gpu_type_limits` caps how many GPUs of one type live attempts may hold on the
Platform together: `max_gpus_per_project` for one Project, `max_gpus` for every
Project on this deployment. Admission counts them with its other limits, under the
same database lock, from the GPUs each live attempt reserves (the whole job, every
node; see [Admission limits](admission-limits)). A call that would go over is
refused before anything is recorded or submitted, with `RESOURCE_EXHAUSTED`
and `limit_gpu_type_per_project` or `limit_gpu_type_per_platform`, and its audit
details name `limit_source: gpu_type_inventory`. The caps apply under either
`NEST_ADMISSION_POLICY`, and only where the Execution Registry is required (which
keeps the reservations they count); otherwise a call on a limited type is refused
as `gpu_type_limit_unenforced`. Finished attempts release their GPUs, and a changed
limit applies only to new admissions.

An attempt's GPUs count against a type when admission knows the type
(`gpu_types.attributed_gpu_type`): the call's explicit `gpu_type`, or, for an
untyped call, the only type the inventory lists for its partition. The attribution
is recorded with each reservation (`execution_reservations.gpu_type`, migration
0034). So that no cap is bypassed by leaving the type out, once the inventory sets
any `gpu_type_limits`:

- The Controller must run with `NEST_EXECUTION_REGISTRY=required`, or it doesn't
  start: the legacy path keeps no reservations to count, so it would run untyped
  calls and batch scripts past every cap.
- Every partition calls can select (`PARTITION` and `PARTITIONS`) must be described
  in the inventory, or the Controller doesn't start; describe one without GPUs of a
  listed type with `"gpu_types": {}`.
- An untyped call on a partition with several types, one of them capped, is refused
  as `gpu_type_required` (`FAILED_PRECONDITION`): Slurm could place it on the capped
  type. The caller requires a type (`gpu_type=`, `NEST_GPU_TYPE` or `nest gpu-types
  use`). A CPU-only call counts too, as it holds the worker's default GPU, except
  on the Platform's CPU partition, where it holds none. Untyped
  calls where no cap applies (a single-type partition, or one without capped types)
  are admitted exactly as before.
- A batch script (`SubmitJob`) on a partition offering a capped type is refused as
  `gpu_type_limit_unbounded`, whatever GPUs it declares (even none), since its own
  `#SBATCH` directives could allocate the type beyond any count.
- A call whose environment build holds GPUs (`ENV_BUILD_GPUS` above 0) is refused as
  `gpu_type_limit_unbounded` when the build partition (`ENV_BUILD_PARTITION`, else
  the call's) isn't described, or offers a capped type other than the single type
  the call's reservation counts against: the build asks for untyped GPUs, so Slurm
  could place it on a capped type nothing counts. CPU-only builds (the default) are
  unaffected; the operator can build without GPUs or on a partition offering no
  capped type.
- A live GPU reservation attributed to no type counts against every capped type its
  attempt's partition offers (or any, when its partition isn't described or
  recorded). This covers attempts admitted before the 0034 upgrade or before the
  limits were set, so a cap never undercounts at cutover; it may overcount until
  they finish.
- A live call whose environment build may still hold GPUs (its build isn't
  recorded as finished) counts against a capped type, whatever its worker's
  attribution, when the build partition recorded with its reservation
  (`limits.build`, with the build's GPUs) may allocate that type with GPUs, or
  when no build was recorded with it (calls admitted before this release,
  including from schema `0033` and earlier, or before builds were recorded at
  all). Once the build finishes, only the worker's attribution counts. No observed
  hardware is inferred, and no migration is needed.
- A live batch script admitted before the limits were set, on such a partition,
  may hold any number of a capped type whatever it declared, so calls on that type
  are refused as `limit_gpu_type_unbounded` (`RESOURCE_EXHAUSTED`) until it ends.

`nest gpu-types list` shows both the GPUs attributed to each type
(`project_gpus_in_use`) and what admission counts against its per-Project cap
(`project_gpus_counted`, which adds the unattributed GPUs that may be of it), so a
refusal can be explained.

Another deployment that shares the HPC account (Main and Release) counts its own
reservations only. Slurm's own limits stay authoritative.

## Resolution

With an explicit type, the Controller refuses the call before anything is staged,
after the partition and Slurm account are authorized, checking in this order. The grant is checked before the inventory, so a Project
without one only ever sees `not_entitled` and learns nothing about which types or
partitions exist.

The error kind the SDK reports is in brackets.

| Code | Reason |
|---|---|
| `invalid` (`invalid_gpu_type`) | The type is not a lowercase name of letters, digits, `_`, `.` or `-` (at most 32 characters) |
| `no_gpus` (`gpu_type_no_gpus`) | `gpu=0`: a CPU-only call has no GPU type |
| `unsupported` (`gpu_type_unsupported`) | The Platform has no inventory |
| `stale` (`gpu_type_stale`) | The inventory is older than its maximum age (30 days by default) or dated in the future |
| `not_entitled` (`gpu_type_not_permitted`) | The Project holds no current grant for that type on that partition |
| `unknown_partition` (`gpu_type_unknown_partition`) | The selected partition is not in the inventory |
| `unknown_type` (`gpu_type_unknown`) | No partition on the Platform offers the type |
| `mismatch` (`gpu_type_mismatch`) | The selected partition does not offer the type |
| `unenforced` (`gpu_type_unenforced`) | The type's node feature is not verified as scheduler-enforced |
| `limit` (`gpu_type_limit`) | `gpu` exceeds that type's GPUs per node on the partition |
| `incompatible_runtime` (`gpu_type_incompatible_runtime`) | No runtime image is verified for the partition's architecture, or the deployed image is not the verified one (checked before the environment build) |
| `incompatible_build` (`gpu_type_incompatible_build`) | A separate environment build partition does not share the worker partition's architecture, runtime image and verified work directory |

`not_entitled` is `PERMISSION_DENIED`; `invalid`, `no_gpus`, `unknown_type`,
`mismatch` and `limit` are `INVALID_ARGUMENT`; the rest are
`FAILED_PRECONDITION`. A service principal can't require a type
(`gpu_type_not_permitted`), as it can't select a partition. Grants are per
`(partition, gpu_type)` pair and read from current server-side state, so a revoked
grant refuses the next call. Admission limits, quotas and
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

The environment build and the worker name a runtime on the compute node they run
on, from the image checksum and that node's `uname -m`. Where the inventory
describes both the call's partition and its effective build partition
(`ENV_BUILD_PARTITION`, else the call's), the Controller checks the cache under
their architecture too. So a login node of another architecture (an `x86_64` login
node in front of GB200 nodes, for example) neither misses a ready environment nor
rebuilds it on every call. Where either isn't described (no inventory, a partial
inventory, or an undescribed build partition), it keeps the login node's
`uname -m` rather than borrow another partition's architecture, logs that it did,
and a build whose runtime it can't then find says so. A route whose two partitions
differ in architecture is never given a cache key.

One Platform still supports one architecture: configuration refuses an inventory
that mixes them, and the deployed runtime image must be the one verified for the
call's partition. The Platform has one runtime image, one sealed worker bundle
(built for one machine) and one work directory, so run GB200 (`aarch64`)
partitions as their own Platform, with their own work directory, runtime image and
worker bundle of that architecture.

## Records

Each admitted attempt records the enforced type in its `gpu_type` option (shown in
the Console with the execution) and the full resolution in `gpu_type_resolution`:
requested and resolved type, origin, partition, GPUs per node, enforcement (GRES
type or constraint), architecture, runtime digest and inventory version. The
request digest includes the type only when one is set. Slurm accounting records
the typed GRES `sacct` reports in `AllocTRES` (the site name, such as
`nvidia_h200`), and, when the Controller has an inventory, the logical type it
maps to on the attempt's partition as the attempt's **observed GPU type**
(`execution_attempt_accounting.observed_gpu_type`, migration 0034;
`gpu_types.observed_gpu_type`). It is mapped with the inventory in force when the
record arrives, whose version is stored with it (`observed_inventory_version`, also
when the type stays unknown); `gpu_type_resolution` keeps the version the attempt
was admitted under. No typed GRES, more than one type, or a GRES the inventory doesn't map
leaves it unknown rather than guessed from the request. `GetExecution` returns it
as `ExecutionStatus.observed_gpu_type` (field 25) and the Console's executions API
as `accounting.observed_gpu_type`, so a type requested and a type observed can be
compared per attempt, and untyped calls are attributed too. The admission audit
event carries the type and inventory version.

## List the types

`nest gpu-types list` asks the Controller (`ListGpuTypes`, in the Project the SDK
would use) for the types the Project may require: each granted `(partition,
type)` pair with the partition's architecture, GPUs per node, the per-type limits
and the GPUs the Project's live attempts hold that are attributed to the type, plus the inventory's
version and whether it is stale. Only granted pairs are listed; nothing else about
the inventory is revealed. `--json` prints the same. It needs `run.read` in the
Project; a service principal is refused, and a Controller without an inventory
answers `FAILED_PRECONDITION` (`gpu_type_unsupported`). An older Controller
predates `ListGpuTypes`, and `list` says so.

## Compatibility

A Controller that enforces explicit types advertises the `gpu_type/v1` capability
(`gpu_types.PROTOCOL_CAPABILITY`), and the type travels in `ExecuteRequest.gpu_type`
(field 10). A client sends `gpu_type` only to such a Controller and otherwise
refuses the call locally (`UnsupportedFeatureError`, saying how to change a type
that came from `NEST_GPU_TYPE` or a saved choice), so an older Controller can never
drop the constraint silently. A Controller without an inventory never advertises
the capability and refuses a type that reaches it anyway: `invalid_gpu_type`
(`INVALID_ARGUMENT`) for a malformed name, otherwise `gpu_type_unsupported`
(`FAILED_PRECONDITION`), before anything is authorized or recorded. Calls without
`gpu_type` work with every Controller version and keep their digest. The same rules
apply to `.remote()` and `.submit()` and to distributed calls (`gpu` per node on
every node). A service principal is refused a type.

This contract is the eligibility input for automatic placement
([`partition="auto"`](partitions#automatic-placement-auto)), which takes the call's
GPU type (or the inventory's `default_gpu_type`) as a strict constraint and uses the
inventory's `priority` and `native_multi_partition`; fixed placement never switches
partitions or types.

## Not yet supported

- More than one CPU architecture per Platform (see
  [Architecture and caches](#architecture-and-caches)).
- A validated default type for fixed placement: the inventory's `priority`,
  `default_gpu_type` and `native_multi_partition` are used by automatic placement
  only.
- Per-type limits set by a Project's own administrators, or shown in the Console's
  *Usage limits* page; the caps are operator configuration only.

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
