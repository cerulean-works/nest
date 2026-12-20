# Remote functions and resources

Use `@nest.remote(...)` to wrap a Python function. Calling the wrapper directly or
using `.local()` runs it in the current process; `.remote()` sends it to the
Controller and blocks until a result or error arrives.

Start with [Run your first remote function](../quickstart). For dependency files,
see [Use project dependencies](../project-dependencies).

## Decorator

[[autodoc]] remote

## Wrapped functions

The decorator returns a `nest.remote.RemoteFunction`. The implementation is in
[`remote.py`](https://github.com/cerulean-works/nest/blob/main/src/nest/remote.py).

| Method | Behavior | Result |
| --- | --- | --- |
| `local(*args, **kwargs)` | Calls the original function in the current process. | The function's return value; local exceptions propagate directly. |
| `__call__(*args, **kwargs)` | Delegates to `local`. | The same result as calling `.local()`. |
| `remote(*args, **kwargs)` | Sends the function, arguments, and optional project files to the Controller. | The decoded remote result; blocks until completion, failure, or the Controller's `NEST_RESULT_TIMEOUT` (the job keeps running after a timeout). |
| `submit_with_key(key, *args, **kwargs)` | `submit` under an idempotency key you choose and keep; repeating it returns the same execution. | An `nest.Execution` handle. |
| `submit(*args, **kwargs)` | Submits the same call as a durable detached execution; returns once the Controller accepted it. Needs a Controller with the Execution Registry. | An `nest.Execution` handle; see [Detached executions](../detached-executions). |

The wrapper exposes `func` (the original function), `resources` (a `Resources`
instance), and `project` (a resolved `Path`, or `None`). It preserves the original
function's metadata with `functools.update_wrapper`.

Remote calls can raise `OSError` while reading dependency files,
`ConnectionError` when the Controller is unavailable, an
[`errors.InfrastructureError`] subclass for classified SSH, Slurm, and timeout
failures, `grpc.RpcError` for other RPC failures, or
[`errors.RemoteExecutionError`] for a remote Python exception.

Once the Controller admits a `.remote()` call, the SDK logs its execution ID
(`Execution accepted execution_id=...`). Any exception raised after that has it
as `execution_id`, timeouts included. After a successful call,
`nest.client.last_execution_id()` returns it. Use it with `nest execution status`
and `nest execution logs`; see
[Follow a blocking call by its execution ID](../remote-errors#follow-a-blocking-call-by-its-execution-id).

<!-- nest.remote exports the decorator and shadows the module in attribute
     traversal. Keep the wrapper and resources explicit until doc-builder can
     resolve classes through that shadowed module. -->

## Detached executions

`submit()` returns an `nest.Execution`. See
[Submit detached executions and cancel them](../detached-executions).

[[autodoc]] execution.Execution

[[autodoc]] execution.ExecutionStatus

[[autodoc]] execution.ExecutionLog

[[autodoc]] execution.CancelOutcome

## Resource requests

The Slurm Controller requests `gpu` with `sbatch --gpus-per-node` and `cpu` with
`--cpus-per-task` for the worker job. `cpu=0` (the default) means the Platform
default: one CPU, or `NEST_SLURM_DISTRIBUTED_CPUS` per rank for a distributed
call. `nodes=N` runs a distributed call with one rank per GPU on each of `N`
nodes; see [Run distributed functions on several nodes](../multinode).
Environment builds do not use `gpu` or `cpu`: they ask for the Platform's
build allocation (by default no GPU and 4 CPUs; see
[Environment build](../configuration#environment-build)). The local
Controller does not allocate Slurm resources and refuses `nodes`.

`time` sets the worker job's `sbatch --time`: a Slurm time string such as
`"120"` (minutes), `"2:00:00"` or `"1-00:00:00"`, or a `datetime.timedelta`,
which the decorator converts to `H:MM:SS` (`D-HH:MM:SS` from one day), rounding
up to whole seconds. Unset, the Platform's `NEST_SLURM_TIME` applies. The
Controller refuses a time above its `NEST_LIMIT_WALLTIME` under bounded admission
(`limit_walltime`). Environment builds keep their own limit. A long `time` does
not lengthen how long `.remote()` waits: use `.submit()` for long work; see
[Long-running work](../detached-executions#long-running-work). The local
Controller ignores `time`. A Controller older than Nest v0.1.0a5 would drop
`time` (and `nodes`) silently, so the SDK first checks the Controller's
`GetCapabilities` (once per connection, only for a call that sets one) and
raises [`errors.UnsupportedFeatureError`] before anything is submitted when it
does not honor them.

`memory` sets the worker job's `sbatch --mem`: the memory **per node**, as a
Slurm size in whole MiB with an optional `M`, `G` or `T` suffix (either case),
such as `"32G"`, `"4096M"` or `"1T"`; no suffix means MiB, as in `sbatch --mem`.
`0` (all of a node's memory in Slurm), `K` sizes, fractions and Slurm's
per-CPU/per-GPU forms are refused. It replaces the Platform's memory, which is
the GPUs per node times `NEST_SLURM_MEMORY_PER_GPU` when that is set (for a
CPU-only call, its CPUs times `NEST_SLURM_MEMORY_PER_CPU` when that is set) and
otherwise the worker script's `#SBATCH --mem=1G`, so a CPU-only call can ask for
memory too. Unset, nothing changes. For a distributed call it is the memory of
each node, shared by that node's ranks, and it lets the call run on a Platform
without `MEMORY_PER_GPU` (which otherwise refuses it with `shape_memory_unset`).
The Controller refuses a size above its `NEST_LIMIT_MEMORY_PER_NODE` under
bounded admission (`limit_memory_per_node`), and there also bounds the worker
script's 1G default, which it then passes explicitly. Environment builds keep their own
memory, and the local Controller ignores `memory`. A Controller that does not
list the `memory` capability (any Controller before this field) is never sent
the call: the SDK raises [`errors.UnsupportedFeatureError`] instead of letting it
run with less memory.

```python
@nest.remote(cpu=8, memory="64G", time="1:00:00")
def preprocess(path):
    return path
```

`partition` selects the one Slurm partition each call's worker job runs on, such
as `@nest.remote(gpu=16, partition="16gpus")`. Unset, calls run on the Platform's
default partition. The Controller decides whether the call may use it: the
partition must be the default or one the operator lists, and your Project's
Slurm account must be entitled to it. The call's shape and time limit must also
fit. Otherwise nothing runs, and no other partition is used instead. The SDK
sends it only to a Controller whose `GetCapabilities` lists `partition`. See
[Select a Slurm partition](../partitions).

`job_name` sets the worker job's `sbatch --job-name`, the name `squeue` and
`sacct` show. Nest always keeps the `nest-` prefix, so operators can tell Nest
jobs apart: `job_name="train-resnet"` names the job `nest-train-resnet`, and a
value that already starts with `nest-` is used as written (`"nest-train-resnet"`
gives the same name; the prefix is never doubled). The part after the prefix must
be 1 to 64 ASCII letters, digits, `.`, `_` or `-`; anything else is refused
(`invalid_job_name`). Unset, the job keeps the worker script's `nest-worker`.
Names need not be unique: Nest tracks, waits for and cancels jobs only by their
Slurm job ID. Environment builds keep their own name, and the local Controller
ignores `job_name`. The SDK sends it only to a Controller whose `GetCapabilities`
lists `job_name`, and otherwise raises [`errors.UnsupportedFeatureError`] before
anything is submitted.

```python
@nest.remote(gpu=1, job_name="train-resnet")  # squeue shows nest-train-resnet
def train(config):
    return config
```

`nest.remote.Resources(gpu=0, cpu=0, nodes=None, time=None, memory=None,
partition=None, job_name=None)` is a frozen dataclass with integer `gpu` and
`cpu` fields, an optional integer `nodes`, an optional Slurm time string `time`,
an optional Slurm memory size `memory`, an optional partition name `partition`
and an optional job name `job_name`. It raises `TypeError` for non-integer
counts, or for a `time`, `memory`, `partition` or `job_name` that is not a
string. It raises `ValueError` for negative counts, `nodes` below one, a `time`
that is not a bounded, positive Slurm time (`0` and `UNLIMITED` included), a
`memory` that is not a bounded, positive Slurm size, a `partition` that is not
one Slurm partition name, or a `job_name` that is not a valid job name. So
`@nest.remote(cpu=-1)`, `@nest.remote(time="UNLIMITED")`,
`@nest.remote(memory="0")`, `@nest.remote(partition="a,b")` and
`@nest.remote(job_name="my job")` fail when the decorator is created.
Nest creates it from the decorator arguments; callers normally do not need to
construct it directly.

Import the types from their defining module when needed:

```python
from nest.remote import RemoteFunction, Resources
```
