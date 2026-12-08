# Automatic partition placement (E09)

> **Status: discovery and eligibility only.** This page records the contract that
> [`partition_placement`](./api/partition-placement) implements. `nest.remote` does
> not accept `partition="auto"` yet. The SDK spelling, protocol capability, admission
> reservation, attempt provenance and `sbatch` lowering land after per-call partition
> selection (#191), GPU type selection (#192) and the structured options integration
> (#166). Until then no job's command line changes.

A caller who opts in states hardware and workload requirements. Nest finds the
operator-approved partitions that can hold exactly that request, and Slurm makes the
final placement:

```python
@nest.remote(gpu=8, gpu_type="h200", partition="auto", nodes=2, time="02:00:00")
def train(): ...
```

`partition="auto"` is explicit opt-in. Omitting `partition` keeps the Platform's fixed
default placement. Slurm remains the scheduler: Nest never queues, races or retries
jobs across partitions.

## What stays fixed

The request is a hard constraint. Placement never changes:

- the GPU type. An explicit `gpu_type` is enforced on every candidate, so H200 is
  never swapped for GB200 or the other way around. A GPU call without a type uses
  the Platform's validated default type, or is refused if there is none;
- the Slurm account, QoS, Platform or HPC identity;
- the resource shape: nodes, GPUs and CPUs per node, memory per node, walltime.

## Discovery

The Controller runs one bounded, read-only query for the partitions the operator
approved for automatic placement:

```text
sinfo --noheader --exact --partition=<listed partitions> --format='%R|%a|%l|%D|%c|%m|%G|%b|%T'
```

The query is a constant command. Only validated, operator-listed partition names
reach it, and no caller text does. The transport's timeout bounds the query, and its
output is capped at 1 MiB. Rows for partitions nobody asked for are ignored, so
Slurm output can't add a candidate. Inexact values (`64+`), malformed GRES, unknown
time limits and conflicting rows all fail discovery instead of being guessed. The
snapshot records its source and the time the query returned. A decision refuses a
snapshot older than the policy's maximum age (two minutes by default) and refuses
one dated in the future.

A failed, timed-out, oversized or unparseable query refuses the call
(`discovery_unavailable`). Nothing is submitted, and Nest does not fall back to a
default partition.

## Eligibility

Every operator-listed partition is checked against the request. The first failing
check excludes it with a stable reason:

| Reason | Meaning |
|---|---|
| `not_auto_eligible` | The operator has not approved it for automatic placement |
| `not_entitled` | The Project's account is not entitled to select it |
| `account_not_accepted` | The partition does not accept the resolved account |
| `qos_not_permitted` | The requested QoS is not granted or not accepted there |
| `architecture_mismatch` | Its CPU architecture differs from the runtime image's |
| `runtime_unverified` | The runtime image digest is not verified on it |
| `node_limit`, `time_limit`, `gpu_limit` | The request exceeds an operator or Slurm limit |
| `cpu_only_refused` | The operator keeps it for GPU calls |
| `gpu_type_unsupported` | It has no verified GPUs of the requested type |
| `driver_incompatible` | Its driver does not verifiably support the CUDA version the runtime needs |
| `not_observed`, `unavailable` | Discovery did not report it, or Slurm reports it is not up |
| `gpu_type_unverified` | No observed node shows the typed GRES or node feature that enforces the type |
| `insufficient_nodes` | Too few usable nodes fit the per-node shape |
| `admission` | Quota admission (F02a/F02c) refuses it |

A GPU type counts only when Slurm enforces it, either through a typed GRES
(`--gres=gpu:h200:8`) or through a node feature the operator verified
(`--constraint=gb200`). A partition name, an untyped `gpu:4` GRES or a free GPU count
proves nothing. In a mixed partition, only the nodes that carry the requested type
count toward the node requirement.

Nodes count as usable only in states that can run a new job (`idle`, `mixed`,
`allocated`, `completing`, `planned`, `reserved`, cloud and powered-down states).
Drained, down, failed, maintenance and unrecognized states never count. Idle nodes
and partition visibility never grant eligibility, and they never promise a start
time.

If nothing is eligible, the call is refused (`no_eligible_partition`) before anything
is staged. The error lists every partition with its reason.

## One submission

- **Native multi-partition.** If the operator verified that the site accepts a
  comma-separated `--partition`, and every candidate shares one submission contract,
  Nest submits one job with `--partition=a,b`. The contract is the account, QoS, GPU
  arguments, CPU architecture, runtime digest and cache/work directory scope. Slurm
  then picks the partition.
- **Single candidate.** Otherwise Nest picks one candidate deterministically: the
  lowest operator priority, then the partition name.

Nest never submits one job per candidate and never makes speculative submissions.
The decision runs again with the current entitlement and admission inside the
transaction that records the attempt, so a grant revoked after an earlier check is
still enforced.

## Provenance

`PlacementDecision.record()` stores the requested options, the GPU type and its origin
(`request` or `policy_default`), the account, the candidates, every exclusion with its
reason, the submitted partition list, the policy version, and the observation's
source, time and age. The submitted list is not the placement: the actual partition
and GPU type stay empty until a scheduler observation fills them in.

## Operator policy

The Controller builds these records from operator-owned Platform policy. Clients can
never supply them.

- `PlacementPolicy`: enabled per Project × Platform and off by default. It holds the
  policy version, whether native multi-partition submission is verified, the maximum
  observation age and the default GPU type.
- `PartitionCapability` per partition: automatic-placement approval, architecture,
  GPU type bindings, verified runtime digests, driver CUDA version, cache scope,
  accepted accounts and QoS, limits, CPU-only use and priority.
- `PlacementEntitlement`: the resolved account and the partitions and QoS it may
  select, resolved server-side for each call.

Where these settings live, and how they are loaded, is decided with #191 (partition
policy) and #192 (GPU type inventory). They are not configurable yet.

## Out of scope

The following are not part of this slice:

- changing, cancelling or replacing a pending job;
- automatic retries and partition switching;
- routing across Platforms;
- new credentials;
- untrusted or public activation.

Later E09 transitions need the state-conditional cancellation, no-duplicate, race
and operator approval gates in the design. Acceptance on real H200 or GB200 partitions
needs a separately approved live run.
