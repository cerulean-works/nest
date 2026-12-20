# Executor and workers

These entry points implement function execution behind the Controller. SDK
users normally call [the wrapper's `.remote()` method](remote#wrapped-functions) instead.

## Local subprocess executor

The local Controller uses the current interpreter to start a separate worker
process. `execute` returns a worker error record as a dictionary; the client is
responsible for turning it into [`errors.RemoteExecutionError`].

[[autodoc]] executor.execute

## Worker entry point

The worker reads serialized input and writes serialized output. An optional user
interpreter selects the prepared project environment.

[[autodoc]] worker.main

## Source archive

The Controller verifies a call's source archive before it records or stages
anything, and the worker script verifies and extracts it once per job (worker
protocol 4). See [Send your local source code](../source-packaging).

[[autodoc]] source.verify

[[autodoc]] source.extract

[[autodoc]] source.python_paths

[[autodoc]] source.InvalidSourceError

[[autodoc]] worker.extract_source

## Outcome record

Next to the result, the worker writes a plain-JSON record of whether the call
returned or raised, which the Controller reads instead of the result. See
[Application failures](../execution-registry#application-failures).

[[autodoc]] outcome.RemoteOutcome

[[autodoc]] outcome.parse

## GPU check

Before a GPU-requesting call, the worker confirms that the GPUs Slurm assigned are
usable. See [Run functions on GPUs](../gpus).

[[autodoc]] gpu.check_gpu_access

[[autodoc]] gpu.GpuAccess

[[autodoc]] gpu.GpuUnavailableError

## Python version check

cloudpickle loads a call only in the Python minor version that pickled it. The client
checks the project's `requires-python` before sending, and the worker checks the
interpreter before unpickling. See [Python version](../project-dependencies#python-version).

[[autodoc]] python_version.check_project

[[autodoc]] python_version.check_interpreter

[[autodoc]] worker.check_python_version

## User environment runner

The worker invokes this runner in isolated Python mode and supplies a
`cloudpickle` bootstrap next to the input file.

[[autodoc]] user_runner.main
