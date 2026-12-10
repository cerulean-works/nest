# Select a Slurm partition

By default every call runs on its Platform's default partition. When the operator
allows it, calls can run on another partition, such as one with larger nodes.

Partition names belong to one HPC Platform: `16gpus` on one cluster means nothing
on another. So choose the partition from the command line, per Platform, and keep
your code free of site names:

```bash
nest partitions list          # the partitions your Project may select here
nest partitions use 16gpus    # calls on this Platform now run on 16gpus
nest partitions current       # what a call that names none runs on, and why
nest partitions forget        # back to the Platform's default partition
```

```python
import nest


@nest.remote(gpu=16)
def train():
    return "trained"


train.remote()  # blocking: runs on 16gpus
train.submit()  # detached; see "Submit detached executions and cancel them"
```

`16gpus` is only an example; `nest partitions list` shows what your Platform
offers. With nothing chosen, calls keep running on the default partition, exactly
as before, and nothing new is sent.

## Where the partition comes from

A call runs on the first of these that is set:

1. **`@nest.remote(partition="...")`**: an override for a function that needs
   specific hardware wherever it runs. Use it sparingly, since it ties the code to
   one site's partition names.
2. **`NEST_PARTITION`**: for every call of the process, such as one job script.
3. **The choice saved with `nest partitions use`** for the call's Platform: the
   Platform the SDK's Controller says it runs calls on. It is kept per sign-in
   origin, Nest account and Platform in `partitions.json`, beside
   `NEST_PREFERENCES_FILE` (by default `~/.config/nest/partitions.json`), mode
   `0600`. A name saved for one Platform never applies on another, so switching
   Controllers never carries a partition over.
4. **The Platform's default partition**, when none of these is set. No partition
   is sent at all.

The SDK asks the Controller which Platform it serves (`GetCapabilities`) only when
you have saved a choice on that Nest, so calls without one make no extra request.
A Controller that doesn't say which Platform it serves (older ones, or one without
the Execution Registry) gets no saved choice: its calls run on its default
partition, as before. A CI service principal never uses a saved choice (it can't
select a partition at all).

Whatever chose the partition, the Controller decides, as below: a partition you
may not use is refused, never swapped for another one.

### From the command line

`nest partitions` uses the same settings as the SDK (`NEST_PROFILE`,
`NEST_CONTROLLER_ADDRESS`, `NEST_AUTH_URL`, `NEST_PROJECT_ID`). Each subcommand
takes `--platform SLUG` to name a Platform instead of asking the Controller.

- `list [--json]` asks the Controller (`ListPartitions`) for the Platform's
  default partition and the ones the operator lists, with their GPU, CPU, node
  and time limits, and marks those your Project's Slurm accounts are not entitled
  to. `*` marks your saved choice. It needs the Project the SDK would use
  (`NEST_PROJECT_ID` or [your saved Project](project-selection)) and `run.read` in
  it; `--platform` must name the Controller's own Platform.
- `use NAME` checks the name's syntax, then, without `--platform`, that the
  Platform lists it: an unknown name is refused and nothing is saved, and a
  partition your Project isn't entitled to is saved with a warning. With
  `--platform`, or on a Controller that can't list partitions, it is saved
  unchecked; the Controller checks it on every call.
- `current [--json]` shows what a call that names no partition runs on, and why
  (`NEST_PARTITION`, `saved`, or `platform default`).
- `forget` removes the saved choice for the Platform.

`nest partition` is the same command.

### Automatic placement (`auto`)

`nest partitions use auto`, `NEST_PARTITION=auto` and `partition="auto"` ask the
Controller to choose the partition. They are accepted and saved, but no Nest
Controller places calls yet: the SDK sends `auto` only to a Controller whose
`GetCapabilities` lists `partition_auto`, and refuses the call with
[`errors.UnsupportedFeatureError`] before anything is sent otherwise. A call is
never run on the default partition instead. `auto` is therefore not usable as the
name of a real partition: the Controller refuses to start when `<prefix>PARTITIONS`
lists one. A Platform's default partition may still be called `auto`, since calls
on the default send no partition.

## What the Controller checks

The partition is a request, not a permission. The Controller runs the call there
only when **all** of these hold, and otherwise refuses it before anything is
submitted:

- The name is one Slurm partition name: 1 to 64 ASCII letters, digits, `_`, `.`
  or `-`, starting with a letter or digit. A list such as `a,b`, a flag, or
  anything with spaces is refused as `invalid_partition`. The SDK already refuses
  it when the decorator is created, when it reads `NEST_PARTITION`, and in
  `nest partitions use`.
- It is the Platform's default partition, or one the operator lists for the
  Platform. Any other name is refused as `partition_unknown`.
- For a listed partition, the Slurm account your call charges (the Project's
  account on that Platform) is entitled to it. Otherwise the call is refused as
  `partition_not_permitted`. Naming the default partition needs no entitlement,
  because calls without `partition` already run there.
- The call's `gpu`, `cpu` and `nodes` fit the partition's nodes and job-size
  limits (`shape_gpus`, `shape_cpus_per_node`, `shape_nodes`).
- The call's time limit, which is the Platform default when you set no `time=`,
  is within the partition's maximum when the operator sets one
  (`partition_walltime`). Nest never shortens a time limit for you.
- For a call with dependencies (`project=`), the partition its environment build
  would run on can hold the build (`partition_build_incompatible`), whether or not
  the environment is already cached.
- Admission limits and Project limits apply as they do for every call.

Nest never switches to another partition, account or resource size to make a call
fit. Selecting a partition also changes nothing else: the account, Platform,
execution authority and requested resources stay what they would have been
without it. Slurm still has the final say: its own association, QoS and partition
limits apply after Nest admits the job.

A GitHub Actions workload (a service principal) can't select a partition. Its
calls always run on the Platform's default partition with the Project's mapped
account (`partition_not_permitted`).

## Idempotency and records

A call's partition is part of its request digest, but only when it is set, so
calls without one keep their old digests. The SDK decides the partition (from the
decorator, `NEST_PARTITION` or the saved choice) before the first send and puts it
in the request, so a resend under the same idempotency key, including
`recover()`, carries the same partition even if the saved choice changed since. Reusing a detached idempotency key with
a different partition is refused as `idempotency_conflict`. Every attempt records
the partition it resolved to and whether it came from your request or the
Platform default. The admission audit record has `partition` and
`partition_origin`.

## Controllers that don't support it

A Controller that predates partition selection would ignore the field and run
the call on its default partition. To prevent that, the SDK asks the Controller
(`GetCapabilities`, once per connection, and only for a call that sets
`partition`, whether from the decorator, `NEST_PARTITION` or a saved choice)
whether it lists `partition`. If it doesn't, the SDK raises
[`errors.UnsupportedFeatureError`] and sends nothing; for a partition the call
didn't name itself, the message says how to change it. A Controller without the
Execution Registry refuses every call with a partition (`partition_unavailable`)
instead of dropping it.

## For operators: allow a partition

Two things must be in place, and neither one alone lets a call use a partition.

1. **List the partition for the Platform.** Set `PARTITIONS` in the Platform
   Profile, optionally with the partition's own job shape and maximum time. Any
   shape setting a partition leaves unset is inherited from the Platform, so set
   `CPUS_PER_NODE`, `MEMORY_PER_GPU` and `MAX_GPUS` for a partition whose nodes
   differ: an inherited value can give a wrong `--mem` or shape check. The
   Controller logs each partition's effective shape at startup
   (`Controller configuration ... "partitions"`); check it after a change. See
   [Selectable partitions](configuration#selectable-partitions).

   ```bash
   NEST_PLATFORM_NANO4_PARTITION=8gpus
   NEST_PLATFORM_NANO4_MAX_GPUS=8
   NEST_PLATFORM_NANO4_PARTITIONS=16gpus
   NEST_PLATFORM_NANO4_PARTITION_16GPUS_MAX_GPUS=16
   NEST_PLATFORM_NANO4_PARTITION_16GPUS_MAX_TIME=2-00:00:00
   ```

   Only list partitions whose nodes share the Platform's CPU architecture
   (`uname -m`), shared work directory and runtime image. Calls on any listed
   partition use the same environment cache and worker runtime, and Nest can't
   verify that from configuration. A restart is needed to apply the change.

2. **Entitle the Project's Slurm account.** In the database:

   ```bash
   ops=(--operator alice --reason "ticket 1234")
   nest-db account allow-partition nano4 chem 16gpus --project-id "$PROJECT" "${ops[@]}"
   nest-db account show nano4 --project-id "$PROJECT"
   #   link chem id=1 modes=A default=yes status=active kind=standard partitions=16gpus gpu_types=-
   nest-db account forbid-partition nano4 chem 16gpus --project-id "$PROJECT" "${ops[@]}"
   ```

   An entitlement belongs to one Project's link to one account on one Platform.
   Unlinking the account, or revoking the Project's Platform grant, removes it,
   whether an operator does it with `nest-db` or a platform administrator does it
   through the Console or the management API.
   Each change is recorded in the security audit log
   (`slurm_account.partition.added` and `.removed`). It takes effect for the next
   admission: the check runs again in the same transaction that records the
   attempt, so a concurrent `forbid-partition` either waits for the attempt or
   refuses it. Jobs already submitted are not affected.

The Slurm association must also let the account use the partition. Nest doesn't
grant that.

**Environment builds.** Without `ENV_BUILD_PARTITION`, a call's environment
build runs on the call's resolved partition, with the Platform's build allocation
(`ENV_BUILD_GPUS`, `ENV_BUILD_CPUS`). Startup refuses a listed partition that
couldn't hold that build, including one whose `MAX_TIME` is shorter than the
build's own `00:10:00` limit. With `ENV_BUILD_PARTITION` set, every build runs
there, whatever partition the call selected. If that build partition is the
default or a listed partition, startup checks the build against its
`CPUS_PER_NODE`, `MAX_GPUS` and `MAX_TIME` the same way. Any other build
partition is one you verify yourself.

**Batch scripts.** `SubmitJob` is unchanged. It is still refused under
`NEST_LIMIT_BATCH_SCRIPTS=refuse`, as it is in the hosted pilot. Under `trusted`,
partition entitlements don't constrain it: its `partition` field and a script's
own `#SBATCH --partition` are passed to Slurm as before.

## Upgrade, mixed versions and rollback

- **Upgrade.** `nest-db upgrade` applies migration
  `0028_slurm_account_partitions`, which only adds an empty table. Until an
  operator lists a partition and entitles an account, calls can only name the
  default partition, and calls without `partition` behave exactly as before.
- **New SDK, older Controller.** The SDK refuses to send a call with `partition`
  (see above). Calls without it work unchanged.
- **Older SDK, new Controller.** Older SDKs never send the field, so their calls
  run on the default partition as before.
- **New SDK, Controller without `ListPartitions`.** Such a Controller also doesn't
  name its Platform in `GetCapabilities`. So `nest partitions list` fails and asks
  for a Controller that names its Platform. `nest partitions use` needs
  `--platform`, and then saves the name unchecked. Calls to that Controller get no
  saved choice; the choice applies once a Controller of that Platform names it.
- **Rollback.** An older Controller refuses to start on a database with 0028
  applied. Follow the restore procedure in
  [Store Controller records in PostgreSQL](database#0028-slurm-account-partitions).
  Remove `<prefix>PARTITIONS` and `<prefix>PARTITION_<KEY>_*` before starting an
  older Controller: its strict name check refuses the unknown
  `NEST_PLATFORM_<ID>_*` settings.

Live acceptance on a real Slurm site (an actual partition, its association and its
limits) needs separate operator approval, and isn't covered by these tests.
