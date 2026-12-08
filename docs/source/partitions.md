# Select a Slurm partition per call

By default every call runs on the Platform's default Slurm partition, which the
operator sets. To run a function on another partition (queue) that the operator
permits, name it on the decorator:

```python
import nest


@nest.remote(gpu=8, partition="16gpus")
def train(): ...


train.remote()  # blocking
job = train.submit()  # detached; also for distributed calls (nodes=)
```

`"16gpus"` is an example. Which partitions you may select depends on your
deployment. Ask its operator, who lists them in the Controller's configuration
([Selectable partitions](configuration#selectable-partitions)).

## What the Controller checks

- **Permitted partitions only.** The partition must be the Platform's default one,
  or one the operator lists for the Platform. If the operator limits it to some
  Slurm accounts, it must be permitted for the account your call is charged to.
  Anything else is refused with `PERMISSION_DENIED` (`partition_not_permitted`)
  before the call is registered or anything reaches Slurm. Nest never runs the
  call on another partition instead.
- **Nothing else changes.** Selecting a partition does not change the Platform,
  the Slurm account, the execution authority or the GPUs, CPUs, nodes and time
  you asked for.
- **That partition's limits.** The resource checks (`shape_gpus`,
  `shape_cpus_per_node`, `shape_nodes`), the `--mem` request and the admission
  reservation use the selected partition's values, not the default partition's.
  Walltime, admission and Project limits apply as for any call.
- **Slurm still decides.** Nest's check is an admission check. Slurm's own partition,
  QoS and association limits apply afterwards, and Slurm's refusal is reported as
  for any call.
- **One name.** `partition` is one Slurm partition name: letters, digits, `_`,
  `.` and `-`, at most 64 characters. Slurm's comma-separated multi-partition form,
  whitespace and anything resembling a flag raise `ValueError` when the decorator
  is created. The Controller refuses such a value from any client with
  `INVALID_ARGUMENT` (`invalid_partition`).
- **Service principals** (GitHub Actions workload identity) always run on the
  Platform's default partition. Naming another is refused
  (`service_partition_not_permitted`).

The environment build of a call with project dependencies runs on the selected
partition too, unless the operator configured a separate build partition
(`ENV_BUILD_PARTITION`). The worker always runs on the selected partition.

## Retries and records

The partition is part of the request. Submitting the same idempotency key with a
different `partition` is refused as `idempotency_conflict`. A call without
`partition` keeps the request digest it had before this option existed. Each
attempt records the partition it was submitted to and whether you requested it
(`explicit`) or it was the Platform's default (`platform`). The admission audit
record carries `partition` and `partition_origin` too.

`slurm={"sbatch": {"partition": ...}}` is not accepted:
`@nest.remote(partition=...)` is the only spelling
([Structured Slurm options](slurm-options)).

## Older Controllers and SDKs

A Controller older than this option (`ExecuteRequest` field 8) would ignore the
partition without an error and run the job on its default partition. Before it
sends `partition`, the SDK asks the Controller's `GetCapabilities` whether it
honors `partition`. It asks once per connection, and a call without `partition`
makes no extra request. If the Controller does not list it, or predates that RPC,
the SDK raises `nest.errors.UnsupportedFeatureError` before anything is
submitted. It never sends the call without the partition.

An older SDK never sends a partition, so its calls run on the default partition
as before. A Controller rolled back to a version without this option makes calls
with `partition=` fail as above. Calls without it are unaffected.
