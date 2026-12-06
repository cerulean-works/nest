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
| `remote(*args, **kwargs)` | Sends the function, arguments, and optional project files to the Controller. | The decoded remote result; blocks until completion or failure. |
| `submit_with_key(key, *args, **kwargs)` | `submit` under an idempotency key you choose and keep; repeating it returns the same execution. | An `nest.Execution` handle. |
| `submit(*args, **kwargs)` | Submits the same call as a durable detached execution (C03); returns once the Controller accepted it. Needs a Controller with the Execution Registry. | An `nest.Execution` handle; see [Detached executions](../detached-executions). |

The wrapper exposes `func` (the original function), `resources` (a `Resources`
instance), and `project` (a resolved `Path`, or `None`). It preserves the original
function's metadata with `functools.update_wrapper`.

Remote calls can raise `OSError` while reading dependency files,
`ConnectionError` when the Controller is unavailable, an
[`errors.InfrastructureError`] subclass for classified SSH, Slurm, and timeout
failures, `grpc.RpcError` for other RPC failures, or
[`errors.RemoteExecutionError`] for a remote Python exception.

<!-- nest.remote exports the decorator and shadows the module in attribute
     traversal. Keep the wrapper and resources explicit until doc-builder can
     resolve classes through that shadowed module. -->

## Detached executions

`submit()` returns an `nest.Execution` (C03). See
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
Environment builds use the resources in the deployed build script. The local
Controller does not allocate Slurm resources and refuses `nodes`.

`nest.remote.Resources(gpu=0, cpu=0, nodes=None)` is a frozen dataclass with
integer `gpu` and `cpu` fields and an optional integer `nodes`. It raises
`TypeError` for non-integer counts and `ValueError` for negative counts or
`nodes` below one, so `@nest.remote(cpu=-1)` fails when the decorator is created.
Nest creates it from the decorator arguments; callers normally do not need to
construct it directly.

Import the types from their defining module when needed:

```python
from nest.remote import RemoteFunction, Resources
```
