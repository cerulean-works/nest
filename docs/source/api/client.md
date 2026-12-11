# Client execution

Most callers should use [the wrapper's `.remote()` method](remote#wrapped-functions). This lower-level
function serializes a trusted call, reads optional environment files, invokes the
Controller, and decodes the worker's result.

The Controller address is resolved for each call. See
[Environment variables and defaults](../configuration) for connection settings
and deadlines, and [Handle remote errors](../remote-errors) for recovery examples.

[[autodoc]] client.execute_remote

A blocking call's execution ID is logged once the Controller admits it, carried
by the exceptions it raises as `execution_id`, and returned by
`last_execution_id()`; see
[Follow a blocking call by its execution ID](../remote-errors#follow-a-blocking-call-by-its-execution-id).

[[autodoc]] client.last_execution_id

While it waits, a blocking call reports its progress on stderr, as
`NEST_PROGRESS` chooses (see [Environment variables and defaults](../configuration#client)):

[[autodoc]] progress.Progress

For direct gRPC calls, such as `SubmitJob`, pass the same session and Project
metadata that `.remote()` sends:

```python
from nest.client import session_metadata

stub.SubmitJob(request, timeout=30, metadata=session_metadata())
```

[[autodoc]] client.build_request

[[autodoc]] client.discover_source

[[autodoc]] client.ProjectConflictError

## Usage limits

[Read the limits and current use](../admission-limits#read-the-limits-and-current-use)
explains the values.

[[autodoc]] usage.project_limits

[[autodoc]] usage.ProjectLimits

[[autodoc]] usage.Limit

[[autodoc]] usage.ResourceUsage

## Source packaging

Remote calls send the caller's local source project; see
[Send your local source code](../source-packaging).

[[autodoc]] source.discover

[[autodoc]] source.package

[[autodoc]] source.SourceRoot

[[autodoc]] source.SourcePackage

[[autodoc]] source.local_packages

[[autodoc]] source.local_import_roots

[[autodoc]] source.unsent_local_packages

[[autodoc]] source.SourcePackagingError

[[autodoc]] client.session_metadata

[[autodoc]] client.call_metadata

[[autodoc]] client.channel_options

## Controller features

Before a call that sets `nodes` or `time`, which a Controller older than Nest
v0.1.0a5 would drop without an error, the SDK checks that the Controller honors
them with `GetCapabilities`. A call with default values makes no extra request.

[[autodoc]] client.ControllerFeatures

[[autodoc]] client.required_features

## Partition selection

When `@nest.remote` names no partition, each call chooses one as described in
[Select a Slurm partition](../partitions#where-the-partition-comes-from):
`NEST_PARTITION`, else the choice `nest partitions use` saved for the Controller's
Platform, else the Platform's default (nothing sent).

[[autodoc]] partition_selection.resolve_partition

[[autodoc]] partition_selection.PartitionChoice

[[autodoc]] partition_selection.PartitionStore

[[autodoc]] partition_selection.PartitionKey

[[autodoc]] partition_selection.partition_key

[[autodoc]] client.choose_partition

## GPU type selection

When `@nest.remote` names no `gpu_type`, each call chooses one as described in
[Explicit GPU types](../gpu-types#where-the-gpu-type-comes-from): `NEST_GPU_TYPE`,
else the choice `nest gpu-types use` saved for the Controller's Platform, else
none (untyped GPUs, nothing sent). A type is sent only to a Controller that lists
`gpu_type/v1`.

[[autodoc]] gpu_type_selection.resolve_gpu_type_choice

[[autodoc]] gpu_type_selection.GpuTypeChoice

[[autodoc]] gpu_type_selection.GpuTypeStore

[[autodoc]] client.choose_gpu_type

## Project selection

When `NEST_PROJECT_ID` is unset, each call chooses its Project as described in
[Choose the Project your calls run in](../project-selection).

[[autodoc]] project_selection.select_project

[[autodoc]] project_selection.list_eligible

[[autodoc]] project_selection.forget_refused

[[autodoc]] project_selection.ProjectChoice

[[autodoc]] project_selection.EligibleProject

[[autodoc]] project_selection.PreferenceStore

[[autodoc]] project_selection.PreferenceKey

[[autodoc]] project_selection.preference_key

[[autodoc]] project_selection.is_interactive
