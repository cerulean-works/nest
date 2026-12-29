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

## File sets

File transfer sends a folder as a **file set**; [File sets: the manifest,
paths and hashes](../file-manifest) says what a file set holds. Three calls of
the SDK read the file sets of your Project. Each needs a session of a User and
names the Project in its call: `NEST_PROJECT_ID`, else the Project selected as
[Choose the Project your calls run in](../project-selection) says. Each call
opens a connection for itself and closes it.

```python
import nest

days = nest.project_file_days()
page = nest.file_sets()
if page.next_after is not None:
    page = nest.file_sets(after=page.next_after)
if page.file_sets:
    found = nest.file_set(page.file_sets[0].file_set_id)
```

In a session of the command line, `nest.file_set()` and `nest.file_sets()` need
`projects:read`; `nest.project_file_days()` takes `jobs:run` or `projects:read`.
Every member of the Project may read.

The listing of the Projects names only those you may run in, so it names none
for a viewer. A viewer sets `NEST_PROJECT_ID` to the Project they read.

Each of the three calls waits 30 seconds for one call to the Controller, or
the seconds of `NEST_RPC_TIMEOUT` when those are fewer. Then it raises
`RpcTimeoutError`. A read submits nothing, so it is safe to make it again.

[[autodoc]] file_set_calls.file_set

[[autodoc]] file_set_calls.file_sets

[[autodoc]] file_set_calls.project_file_days

`nest.file_sets()` answers a page of at most 100 file sets, newest first. A
page that is full names its last file set in `next_after`, to ask for the page
after it; the last page answers `None` there. `held_bytes` is what the file sets
of the Project hold together, pages of manifests included; it comes with the
first page alone and is `None` on the others.

[[autodoc]] file_set_calls.FileSet

[[autodoc]] file_set_calls.FileSetPage

[[autodoc]] file_set_calls.ProjectFileDays

`FileRecord` and `FileLink` describe one file of a file set by its place in
the set. A `FileLink` also holds the link to the file in the file store and
the headers signed with it. It has no `as_dict()`, and `repr()` leaves the link
and the headers out: a link is a key to your files, so it is written nowhere.

[[autodoc]] file_set_calls.FileRecord

[[autodoc]] file_set_calls.FileLink

## Errors, the rate of calls and the seal on file sets

A call on a file set that the Controller refuses raises one of the classes
under `FileSetError`; [File sets](errors#file-sets) says what each means. The
text is the message of the Controller as it was sent, which comes through only
when its answer names a kind the Controller sends on a call on file sets. A
field over its bound, such as an ID that is no UUID or a page number under 0,
raises `ValueError` and sends nothing.

### The rate of the calls

A sender makes hundreds of calls on file sets, so the SDK paces its calls: it
sends 20 at once, then 20 more at once every 5 seconds, which is 4 calls a
second on average. So it stays under the limit of the Controller by default
(300 calls a minute, in a burst of 30). An operator who lowers that limit
meets the next point.

The rate is one for the process. Calls made from several threads take their
place in the same count, and so does the listing of Projects that each call
makes first when `NEST_PROJECT_ID` is not set. A call takes its place before it
waits for it, so a thread that wakes late sends outside its place; the
Controller then refuses it for its rate when it is over the limit, and the SDK
asks again.

The Controller refuses a call over that limit before anything was run, with
`RESOURCE_EXHAUSTED`. The SDK then waits and sends the same call again; nothing
can be done twice.

- With the kind `rate_limited`, the SDK waits as it does before a poll is sent
  again: 2 seconds, doubled each time, at most 60 seconds, and never less than
  the `retry-after` the Controller sends. It sends the same call again at
  most 8 times in a row. A `retry-after` over 300 seconds is not waited out: the
  refusal is raised at once.
- With no kind, the SDK waits 2, 4 and 8 seconds and sends the same call
  again at most 3 times.

The four calls that change something, which make a file set, put a page of
its manifest, mark it kept or not kept, and ask for its deletion, are sent
again only after a refusal with the kind `rate_limited`. Such a call refused
with no kind is not sent again: the Controller may have run it, and a file set
made twice is two file sets.

Each count is for one call. A refusal of a call that was answered, or whose
refusal was raised, before counts for nothing, in the thread that made it and
in any other.

Then the call raises `ControllerRefusalError`. A call that ended in any other
way is not sent again by the SDK.

When a call that changes something ends in any other way, because its answer
was lost, it came to its deadline, or a refusal came that does not say whether
anything ran, the SDK raises `FileSetUnknownError`. The SDK writes that text
itself. It names the change, and a read to look with first when the SDK has one;
it says that the answer of that read is no proof of what the call did. It asks
for no call to be made again, and holds nothing of the call that ended.

### The seal

A seal checks the files of the set in the file store against the manifest, and
it can be asked again safely: the same seal, with the same hash, answers the
sealed set. One call of a seal has a deadline of 300 seconds. After a lost
answer, a deadline or a busy gate (the Controller checks one seal at a time),
the SDK waits 2 seconds, then 4, 8 and 16, then 30 seconds each time, and asks
for the same seal again, for at most 20 minutes in all. Those 20 minutes hold
every wait and every call: a wait for a place in the rate and each wait after a
refusal is cut to what is left of them, and each call is given what is left
when it is sent when that is less than 300 seconds. No call is sent, and none
ends, after the 20 minutes.

When the 20 minutes are over and the seal still got no answer, the call raises
`FileSetStateError` with this text, where `{file_set_id}` is the ID of the set:

> The seal of the file set {file_set_id} got no answer in 20 minutes, so the
> set may still be sealed. Read it with `nest.file_set({file_set_id})`: its
> state is `ready` when it is sealed. To go on from what was sent, run
> `nest files upload DIR --resume {file_set_id}`.

The reading of the pages of a manifest, `GetFileSetPages`, writes no row in
the audit log when it is allowed, as its answer holds no name of a file.
`GetProjectFileDays`, the call under `nest.project_file_days()`, takes
`jobs:run` or `projects:read` in a session of the command line.

### What is not there yet

Before the next part of file transfer, no file goes through a link: the three
calls above send no file, read none and list no file, so a folder cannot be
sent from end to end. Today a file set is made only by a client that speaks
the protocol of the Controller itself; [File sets](../projects#file-sets) on
the page of Projects says who may do what with one.

The lower calls that make a file set, send its pages, read its files and seal
it are in `nest.file_set_calls`, for the code that sends a folder. That code
and the command `nest files` come with the next parts.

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
