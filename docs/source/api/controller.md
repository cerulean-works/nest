# Execution service and RPCs

The Controller implements the `nest.ExecutionService` gRPC service defined in
[`execution.proto`](https://github.com/cerulean-works/nest/blob/main/src/nest/proto/execution.proto).
It starts with four RPC worker threads (`NEST_GRPC_MAX_WORKERS`) and a plaintext
gRPC listener, or a TLS listener when `NEST_TLS_CERT_FILE` and `NEST_TLS_KEY_FILE`
are set, bounded and guarded as described in
[Public API security and abuse controls](../public-api-security). See
[Deploy a Slurm Controller](../deploy) for setup and
[Security and limitations](../security) before granting access.

## RPC messages

| RPC | Request fields | Response fields |
| --- | --- | --- |
| `Execute` | `payload` (bytes), `gpu`, `cpu` and `nodes` (int32, must be `0`), optional `environment` | `result` (bytes) |
| `SubmitExecution` | As `Execute`, with `x-nest-idempotency-key` metadata | `ExecutionStatus`: `execution_id`, `state`, `acknowledgement`, `attempt`, `slurm_job_id`, `slurm_state`, `platform`, `error_kind`, `error_message`, `cancel_requested`, `evidence`, `terminal`, `created_at`, `updated_at` |
| `GetExecution` | `ExecutionRef`: `execution_id`, or `idempotency_key` in the `x-nest-project-id` Project | `ExecutionStatus` |
| `GetExecutionResult` | `ExecutionRef` | `result` (bytes) |
| `CancelExecution` | `ExecutionRef` | `outcome`, `signalled` (bool), `execution` (`ExecutionStatus`) |
| `ExecuteDistributed` | As `Execute`, with `nodes` of at least 1 | `result` (bytes) |
| `SubmitDistributed` | As `SubmitExecution`, with `nodes` of at least 1 | `ExecutionStatus` |
| `GetCapabilities` | Empty | `features` (repeated string): the request features honored, including `distributed`, `execution_search`, `execution_search_gpu_environment`, `job_name`, `memory`, `partition`, `source` and `walltime`; `platform` (field 2): the slug of the Platform calls run on through the Execution Registry, empty otherwise |
| `ListPartitions` | Empty, in the `x-nest-project-id` Project | `platform`, `partitions` (repeated `PartitionInfo`: `name`, `is_default`, `entitled`, `cpus_per_node`, `max_gpus`, `max_nodes` (int32, 0 when unset), `max_time` (empty when unset)) |
| `GetProjectLimits` | Empty, in the `x-nest-project-id` Project | `platform`, `admission_policy`, `limits` (repeated `ProjectLimit`: `name`, `limit` (int64), `scope`, `source`, optional `in_use` (int64)), `usage` and `platform_usage` (`ResourceUsage`: `active_runs`, `cpus`, `gpus`) |
| `GetJobStatus` | `job_id` (int64) | `state` (string) |
| `SubmitJob` | `workdir`, `script`, `account`, `partition`, `time` (strings), `gpu` and `cpu` (int32), `script_args` (repeated string) | `job_id` (int64) |
| `CancelJob` | `job_id` (int64) | Empty response |
| `ListEligibleProjects` | Empty | `projects` (repeated `id`, `name`, `role`), `projects_required` (bool) |
| `GetExecution` | `execution_id` or `idempotency_key` | `ExecutionStatus`, including `exit_code_known`, `exit_code`, `exit_signal` (fields 15 to 17), `outcome` (18), what the latest attempt recorded: `python_version` (19), `function` (20, `module` and `qualname`) and `runtime_digest` (21), each empty when not recorded, `observed_slurm` (26), `placement` (27) and `interconnect` (28, the validated, sanitized per-attempt preflight report: status, constant `reason` and closed `reason_code`, Controller collection time `recorded_at`, per-node details by node number, `NCCL_*` variable names only, image SHA-256 only — never hostnames, image paths, interface names, NVLink topology lines or `NCCL_*` values; unset when none was stored; a troubleshooting hint written inside the job's container, not evidence); on a Platform with a wheel store also `package_download` (29) and `rebuild_notice` (30), see [Packages of a run](#packages-of-a-run) |
| `GetExecutionLog` | `execution_id`, optional `offset` (int64), `limit` (int64, 0 for 64 KiB, at most 1 MiB) | `exists`, `data` (bytes), `offset`, `next_offset`, `size`, `slurm_job_id`, `state`, `terminal` |
| `ListExecutions` | `states` (repeated string), `limit` (int32, 0 for 50, at most 200), `created_after` and `created_before` (RFC 3339 strings), `page_token`, and the run search `query`, `name`, `partition`, `submitter`, `gpu_type` and `environment_digest` (strings) and `slurm_job_id` (int64), in the `x-nest-project-id` Project | `executions` (repeated `ExecutionSummary`: `status` (`ExecutionStatus`), `stage`, `owner_kind`, `owner_user_id`, `owner_name`, `kind`, `gpu`, `nodes`, `matched_attempt`), `next_page_token` |
| `CreateFileSet` | `kind` (`inputs`), `label` (at most 200 characters), in the `x-nest-project-id` Project | `FileSet`: `file_set_id`, `project_id`, `kind`, `state`, `files`, `bytes` (int64), `pages` (int32), `manifest_bytes` (int64), `created_at` (ISO 8601 text), optional `label`, `manifest_sha256`, `kept` and `expires_at` |
| `GetFileSet` | `file_set_id` | `FileSet` |
| `PutFileSetPage` | `file_set_id`, `data` (bytes): the next page of the manifest, at most 1 MiB | `FileSet`, as it stands after the page was accepted |
| `GetFileSetUploadLinks` | `file_set_id`, `number` (int32), `after` (int32) | `FileSetLinks`: `links` (repeated `FileLink`: `place`, `path`, `size` (int64), `sha256`, `url`, `headers` (map of strings to strings)), optional `next_after` (int32) |
| `GetFileSetMissingFiles` | `file_set_id`, `number` (int32) | `FileSetFiles`: `files` (repeated `FileRecord`: `place`, `path`, `size` (int64), `sha256`) |
| `SealFileSet` | `file_set_id`, `manifest_sha256`, `kept` (bool) | `FileSet`: the file set, `ready` |
| `ListFileSets` | Empty, optional `after` (the `file_set_id` of the last file set of the page before), in the `x-nest-project-id` Project | `FileSetList`: `file_sets` (repeated `FileSet`), optional `next_after`, optional `held_bytes` (int64), on the first page only |
| `GetFileSetPages` | `file_set_id` | `FileSetPages`: `page_sha256` (repeated string), the hash of each page by its number |
| `GetFileSetFiles` | `file_set_id`, `number` (int32) | `FileSetFilesPage`: `files` (repeated `FileRecord`: `place`, `path`, `size` (int64), `sha256`), optional `next_number` (int32) |
| `GetFileSetDownloadLinks` | `file_set_id`, `number` (int32), `after` (int32) | `FileSetLinks`: `links` (repeated `FileLink`: `place`, `path`, `size` (int64), `sha256`, `url`, `headers` (map of strings to strings)), optional `next_after` (int32) |
| `SetFileSetKept` | `file_set_id`, `kept` (bool) | `FileSet`: the file set, as it stands after its mark of keeping was set |
| `GetProjectFileDays` | Empty, in the `x-nest-project-id` Project | `ProjectFileDays`: `retention_days` (int32), `own` (bool) |
| `DeleteFileSet` | `file_set_id`, `remove_names` (bool) | `FileSet`: the file set, as it stands after the call |

See [File set calls](#file-set-calls) for what the thirteen calls on file sets
take, answer and refuse.

`environment` contains `pyproject_toml` and `uv_lock` bytes. When supplied, both
must be nonempty. `gpu` and `cpu` must not be negative; `0` omits the Slurm flag.
`nodes` (field 5) must not be negative; `0`, the value an older client sends, is a
single-process call, and a positive count is a distributed call (see
[Run distributed functions on several nodes](../multinode)). A distributed call
goes only through `ExecuteDistributed` or `SubmitDistributed`, which are
authorized (`run.submit`), admitted, shape-checked and audited exactly as
`Execute` and `SubmitExecution` and need `nodes` of at least 1
(`INVALID_ARGUMENT` otherwise). `Execute` and `SubmitExecution` refuse `nodes`
above 0 with `FAILED_PRECONDITION` (`distributed_rpc_required`) before anything
is authorized or recorded. They are separate RPCs so that a Controller that
predates distributed calls answers `UNIMPLEMENTED`, which the SDK reports as
`DistributedUnsupportedError`, instead of dropping the unknown field and running
the call as one process.

`ExecuteRequest.python_version` (field 13) and `ExecuteRequest.function` (field 14,
a `FunctionName` with `module` and `qualname`) are sent by the SDK on every call
and need no feature: an older Controller drops them, which only means nothing is
recorded. A Controller that reads them refuses a malformed value with
`INVALID_ARGUMENT` (`invalid_python_version`, `invalid_function_name`) before
anything is recorded. It records valid values with the attempt, outside the
request digest, so retrying under one idempotency key with or without them is the
same request.

`GetCapabilities` lists the request features this Controller honors: fields an
older Controller would drop without an error (`distributed` for `nodes`,
`walltime` for `time`, `memory` for `memory`, `job_name` for `job_name`, `source`
for a source archive, `execution_search_gpu_environment` for the recorded
`gpu_type` and `environment_digest` filters of `ListExecutions`). The SDK asks it once per connection, only before a call
that sets one of them, and raises `UnsupportedFeatureError` before submitting
when the feature is missing or the RPC is `UNIMPLEMENTED`. It needs a session
with session authentication, like every execution RPC, and counts against the
caller's rate limit, but reveals nothing about a Project. Its `platform` names the
Platform the Controller admits calls on through the Execution Registry (empty
without the registry, where no call can select a partition); the SDK keys a saved
partition choice by it. A new optional request field adds its own feature name.
`partition_auto` (`partition: "auto"`, automatic placement, see
[Automatic placement](../partitions#automatic-placement-auto)) is listed only by a
Controller with the Execution Registry and a verified capability inventory of one
CPU architecture; the SDK refuses such a call before sending it elsewhere. Any
other Controller refuses a client that sends `partition: "auto"` anyway in
`Execute`, `ExecuteDistributed`, `SubmitExecution` and `SubmitDistributed` before
anything is authorized or recorded (`FAILED_PRECONDITION`,
`partition_auto_unavailable`). A placing Controller refuses it as
`partition_auto_not_permitted` without the Project's grant,
`partition_auto_discovery_unavailable` when Slurm cannot be read,
`partition_auto_no_candidates` when nothing fits and `partition_auto_invalid` for
a call without GPUs, always before `sbatch`; `GetExecution` returns the recorded
decision as `placement`.
`auto` is never read as a literal partition name, even on a Platform whose
default partition is called `auto`; an unset partition still runs there.
`SubmitJob` keeps passing its `partition` to `sbatch` as written.
`gpu_type/v1` (`gpu_type`, field 10) is listed only by a Controller that enforces
GPU types against its operator's verified capability inventory. None does yet:
`Execute`, `ExecuteDistributed`, `SubmitExecution` and `SubmitDistributed` refuse
a `gpu_type` before anything is authorized or recorded, with `INVALID_ARGUMENT`
(`invalid_gpu_type`) for a malformed name and otherwise `FAILED_PRECONDITION`
(`gpu_type_unsupported`), and never run the call on untyped GPUs. See
[Explicit GPU types](../gpu-types).

`ListPartitions` answers `nest partitions list`: the Platform's default partition,
then those the operator lists in `<prefix>PARTITIONS` in order, each with its
job-shape ceilings and `entitled`, whether the `x-nest-project-id` Project may
select it (always for the default; for a listed one, when one of the Project's
active Slurm accounts on the Platform, usable in its SSH mode, is entitled to it).
It is advice only: a call is admitted again against the account it resolves to. A
User needs `run.read` in the Project and its grant of the Platform, as for
`ListExecutions` (`NOT_FOUND` otherwise); a service principal is refused
(`noninteractive_auth_unavailable`), and a Controller without the Execution
Registry answers `FAILED_PRECONDITION` (`detached_unavailable`).

`GetProjectLimits` answers `nest limits`: see
[Read the limits and current use](../admission-limits#read-the-limits-and-current-use)
for the values and who may ask.

`SubmitJob` passes each `script_args` element to the script, after its path,
verbatim as one argument, so an element is never an `sbatch` option. Slurm job
operations require a configured backend, even when `Execute` uses local mode.
Cancellation requests do not wait for a job to stop.

`GetExecution` reports the worker job's exit code only once the execution is
final, from a `sacct` query made when asked (`exit_code_known` false otherwise,
with `exit_code` and `exit_signal` 0), and `outcome` (`returned` or `raised`) from
the recorded outcome. `GetExecutionLog` returns at most `limit` bytes of the latest
attempt's worker job output file (`<NEST_SLURM_WORKDIR>/worker-<job ID>.out`, a
path the Controller derives from the recorded job ID): the last `limit` bytes
without `offset`, otherwise from `offset`; pass `next_offset` back to follow a live
log. `exists` is false when there is no job or file yet, and a symbolic link or
non-regular file is never read. `GetExecutionResult` and `GetExecutionLog` need
`run.read` in the execution's Project and, since an execution's result and log are
sensitive artifacts, `artifact.read_sensitive`: an Owner or Admin reads every
execution's, a member only their own, and a viewer none (`PERMISSION_DENIED`); a CLI
session needs `jobs:run`. A service principal reads those of the executions it
submitted. Each allowed log read is recorded in the audit log
(`run.read`, `read: logs`) before the file is read. A batch job is refused with
`FAILED_PRECONDITION` (`execution_no_log`), an attempt this Controller may not read
with `user_session_required` or `other_platform`, and an out-of-range `limit` or a
negative `offset` with `INVALID_ARGUMENT`. See
[Exit codes and logs](../detached-executions#exit-codes-and-logs).

`ListExecutions` lists a Project's executions whose latest attempt is on this
Controller's Platform, newest first, for dashboards and scripts. It reads the
registry only: each `status` has `evidence` `recorded` and no exit code, and nothing
is asked of Slurm. A live job therefore shows the state last recorded, by a
`GetExecution` or by the settle sweep, which reaches an attempt only once it has been
unchanged for longer than a blocking call waits (about 13 minutes by default); call
`GetExecution` on a live row for its current state. A `PREPARING`
execution also has a `stage`: `preparing` (nothing sent to Slurm yet),
`environment_build` (its environment build job was submitted), `staging` (the
environment is ready; the call is staged and the worker submitted) or, for a batch
job, `submitting`. A User needs `run.read` in the Project, the same check as
`GetExecution` for each row, so any member, a viewer included, sees every member's
executions. The owner fields are filled only for a session that may also list the
members (a CLI session with `projects:read`, which `nest login` asks for by default):
`owner_kind` is `user` or `service`, and `owner_user_id` and `owner_name` name a User
owner only while they are still a member of the Project and not deleted. A service
principal sees only its own executions. The answer is the newest `limit` rows that
match, ordered by `created_at` and then `execution_id`, with `next_page_token` set
when more matched: pass it back as `page_token`, with the same filters, for the next
rows, none skipped or repeated when several share a creation time. `created_after`
also bounds how much history is read, so a dashboard should pass it: a listing whose
query runs past 10 seconds is `DEADLINE_EXCEEDED`. An execution whose admission
was refused, and so has no attempt, is not listed. An unknown state, a `limit`
outside 0 to 200, a `created_after` or `created_before` that is not RFC 3339 with a
UTC offset, a `gpu_type` that is not a lowercase type name of at most 32 characters
or an `environment_digest` that is not canonical, or a `page_token` this call did
not return, or did not return for the request's complete filter set once a run
search filter is set, is `INVALID_ARGUMENT` without echoing the invalid value.
See [List executions](../detached-executions#list-executions).

The run search narrows the listing to runs that match every filter it sets, each
combined with the others, with `states` and with the time bounds: `slurm_job_id`
is a job ID of any of a run's attempts on the served Platform, `name` is text in
the latest attempt's function or Slurm job name, `partition` is a Slurm partition
of the latest attempt, and `query` is read as a job ID (all digits), as the first
characters of an Execution ID (8 to 32 hexadecimal characters) and as such a
name, so that a run matching any of them is listed, the job ID and Execution ID
matches first. `gpu_type` is the latest attempt's recorded resolved logical GPU
type (its `gpu_type` option), or the call's recorded requested type when the
attempt recorded none; it is never inferred from measured accounting hardware, a
node or a partition. `environment_digest` is the exact canonical `sha256:` digest
recorded on the latest attempt. A run whose latest attempt recorded neither value,
or recorded a different one, never matches. `matched_attempt` is the number of
the attempt that had the searched job ID, 0 when none was searched. `submitter` is
a User ID; a session that may not list the
Project's members (`member.list`) may name only its own, and is refused with
`PERMISSION_DENIED` for any other. A listing that uses a search filter honors a
`page_token` only with the same search filters (including `gpu_type` and
`environment_digest`), states and time bounds; a listing without one still honors
a token from before the run search, whatever the states and time bounds. A
Controller that predates the search ignores its fields, so a client sends them
only after `GetCapabilities` lists `execution_search`; a Controller from #491
lists that but ignores fields 11 and 12, so `gpu_type` and `environment_digest`
are sent only after `GetCapabilities` lists `execution_search_gpu_environment`.
Every Controller with this release lists that feature, and the SDK refuses either
recorded filter with `UnsupportedFeatureError` against one that does not, before
listing anything.

`ListEligibleProjects` answers which of the caller's Projects this Controller would
accept a submission from now (role, Provider approval and the served Platform's
grant), for the SDK's [Project selection](../project-selection). It only reads,
records no per-Project refusal, and is advice: every submission is authorized
again. Without session authentication it answers `projects_required: false`.

## File set calls

Thirteen RPCs serve the acts of a User who sends files to a file set of a
Project, reads one or deletes it (see [File sets](../projects#file-sets) and
[File sets: the manifest, paths and hashes](../file-manifest)). They run
[`authz.FileSetService`], so each checks the right of the caller before
anything else, as the page of Projects says, and writes the rows of the
[audit log](../audit-log) named below. No call of the SDK and no command of
the CLI reaches them before the next parts of #527.

Each call needs a session of a User. A service principal is refused with
`PERMISSION_DENIED` (`noninteractive_auth_unavailable`). A call without an
accepted session fails with `UNAUTHENTICATED`. A CLI session needs `jobs:run`
for `CreateFileSet`, `PutFileSetPage`, `GetFileSetUploadLinks`,
`GetFileSetMissingFiles`, `SealFileSet`, `GetFileSetPages`, `GetFileSetFiles`,
`GetFileSetDownloadLinks`, `SetFileSetKept` and `DeleteFileSet`, and
`projects:read` for `GetFileSet` and `ListFileSets`. `GetProjectFileDays` takes
either. A browser session needs nothing more.

| Call | Who | When |
| --- | --- | --- |
| `CreateFileSet` | A Member, an Admin or the Owner of the Project | The file store is set for the Controller |
| `GetFileSet` | Every member of the Project | In any state |
| `PutFileSetPage` | The User who made the file set | The file set is `uploading` and the page is the next one |
| `GetFileSetUploadLinks` | The User who made the file set | The file set is `uploading` and the page was accepted |
| `GetFileSetMissingFiles` | The User who made the file set | The file set is `uploading` and the page was accepted |
| `SealFileSet` | The User who made the file set | The file set is `uploading` or `collecting` and has a page |
| `ListFileSets` | Every member of the Project | Any state of the file sets; those that are `deleted` are left out |
| `GetFileSetPages` | The User who made the file set, an Admin or the Owner of the Project | In any state |
| `GetFileSetFiles` | The User who made the file set, an Admin or the Owner of the Project | The file set is `ready` and the page was accepted |
| `GetFileSetDownloadLinks` | The User who made the file set, an Admin or the Owner of the Project | The file set is `ready` and the page was accepted |
| `SetFileSetKept` | The User who made the file set while they are not a Viewer, an Admin or the Owner of the Project | The file set is `ready` |
| `GetProjectFileDays` | Every member of the Project | Always |
| `DeleteFileSet` | The User who made the file set, an Admin or the Owner of the Project | The file set is not `deleted`; with `remove_names`, a set that is `deleting` or `deleted` too |

The User who made a file set keeps the rights of its maker when their role in
the Project changes. One who is not a member of the Project gets the answer of
a file set that does not exist.

- **`CreateFileSet`** makes a file set of inputs, made by the caller and
  named by `label`. `kind` must be `inputs`: a file set of artifacts is made
  by the Controller for a run and not by a caller. A Viewer may not make a
  file set. The answer is the new file set, in the state `uploading`.
- **`GetFileSet`** answers a file set as its caller may see it. Every member
  sees its ID, its Project, its kind, its state, its totals and its time of
  creation. Its maker, the Owners and the Admins see its label too. For any
  other member `label` is absent; it is never an empty string that looks like
  a name.
- **`PutFileSetPage`** sends the next page of the manifest as its bytes, in
  the exact form that `nest.manifest.page` writes it. The Controller takes the
  number and the totals of the page from its bytes and nothing from the
  caller. The page is checked first, written to the file store, and then
  accepted; a page that is refused is written nowhere. The answer is the
  file set as it stands after the page was accepted. No page accepted is
  recorded in the audit log: a sealed file set is.
- **`GetFileSetUploadLinks`** answers one link for each file of page `number`
  of the manifest, from the place `after` on. A link is given whether the
  file is in the file store or not, so ask `GetFileSetMissingFiles` first and
  send only the files it names. A link is signed for one file, its size and
  its SHA-256, and lets no object be replaced. Asking for links is activity
  on the file set: an idle set is not deleted while its files are still being
  sent. The answer comes in pieces (below).
- **`GetFileSetMissingFiles`** answers the files of an accepted page that
  are not in the file store or are there with another size than their
  record. Asking is no activity on the file set and writes no row.
- **`SealFileSet`** seals the file set with `manifest_sha256`, the hash of its
  manifest, kept (`kept: true`) or not. To seal a file set kept, the caller
  needs the right to mark it kept too, which its maker has while they are not
  a Viewer. Before the file set becomes `ready`, the Controller checks the
  files in the file store against the manifest (see
  [File sets](../projects#file-sets)). One check runs in a Controller at a
  time: a second caller gets `UNAVAILABLE` (`busy`) at once. A seal of a
  large set can hold one thread of the server for a while, so a client
  should give the call a deadline of its own. A seal asked again on a file
  set that is `ready`, with the same hash and the same mark of keeping,
  answers the sealed set without a second check. Another hash, or another
  mark of keeping, is refused.
- **`ListFileSets`** answers the file sets of the Project given in
  `x-nest-project-id`, newest first and 100 at a time, without those that are
  `deleted`. The first page carries `held_bytes`, what the file sets of the
  Project hold together in bytes. A page that is full names its last file set
  in `next_after`; send that ID as `after` for the page after. Each file set is
  answered as its caller may see it, as `GetFileSet` answers it: the label
  comes only with the right to read the names of that file set.
- **`GetFileSetPages`** answers in `page_sha256` the hash of each page of the
  manifest the Controller accepted, by number of page, up to 1,000. The
  answer holds no name of a file and has no trailer: it is never cut and has
  no field to ask for more.
- **`GetFileSetFiles`** answers in `files` the records of page `number` of
  the manifest of a file set that is `ready`, each with the place of its file
  in the set. `next_number` is the number of the page after, and is absent
  when this page is the last. An answer holds the records of one page, up to
  1,000, and is never cut.
- **`GetFileSetDownloadLinks`** answers one link for each file of page
  `number`, from the place `after` on, for a file set that is `ready`. The
  answer holds the links of that page alone and comes in pieces (below), as the
  links of an upload do. Asking is no activity on the file set. A link is
  signed for the object of one file and for nothing else; its `headers` are
  empty. The `path`, `size` and `sha256` of a link are those of the
  manifest, so a client can check the file it receives.
- **`SetFileSetKept`** marks a file set that is `ready` kept (`kept: true`),
  so that it does not expire, or not kept. A call that asks for the mark the
  file set has already changes nothing: the file set is answered as it stands,
  its row does not change and no row is written in the audit log. The time of
  expiry is set from the days of the Project only when a kept file set stops
  being kept. The answer is the file set as it stands after.
- **`GetProjectFileDays`** answers in `retention_days` how many days a file
  set of the Project that is not kept stays, and in `own` whether the Project
  set that number (`true`) or the days of the deployment apply (`false`). No
  call sets it: an Owner or an Admin sets it in the page of the Project.
- **`DeleteFileSet`** asks for the deletion of the file set and answers it as
  it stands after, in the state `deleting`. With `remove_names`, the names go
  with its deletion. Asked again on a file set whose deletion was asked, the
  call answers the set as it stands and nothing is written, as nothing
  changed. With `remove_names`, when the names are still there on a file set
  that is `deleting` or `deleted`, the names are removed, the set is answered
  with an empty `label`, and `file_set.names_removed` is written alone. A
  file set that is `deleted` is not deleted again, unless the call removes
  names that are still there. The right is checked first in every case.

### What a call takes, at most

| Call | At most |
| --- | --- |
| `CreateFileSet` | A `label` of 200 characters, with no control character |
| `PutFileSetPage` | A page of 1 MiB with 1,000 records; a file of 64 MiB |
| `GetFileSetUploadLinks`, `GetFileSetMissingFiles` | A `number` from 0 to 999; an `after` of 0 or more |
| `SealFileSet` | A `manifest_sha256` of 64 lowercase hexadecimal characters |
| `GetFileSetPages` | Nothing but the ID; an answer of 1,000 hashes |
| `GetFileSetFiles`, `GetFileSetDownloadLinks` | A `number` from 0 to 999; for the links, an `after` of 0 or more |
| `GetFileSetDownloadLinks` | An answer of 3 MiB, cut in pieces (below) |
| `ListFileSets` | An answer of 100 file sets |
| `SetFileSetKept`, `GetProjectFileDays`, `DeleteFileSet` | Nothing but the ID of a file set, where the call has one |
| Every call | One ID of a file set, where the call has one |

The gateway allows 4 MiB by message. Every answer of these calls is one small
message, the records of one page, the hashes of the pages of one manifest or a
piece of the links of one page, under that bound. A field over its bound ends
the call with `INVALID_ARGUMENT` before the service is asked: a page over
1 MiB (kind `manifest`), a number of a page outside 0 to 999, a negative
`after`, an `after` of `ListFileSets` that is not a UUID, an ID that is not
a UUID, a label over 200 characters or with a control character (U+0000 to
U+001F and U+007F to U+009F, the set a path in a manifest refuses), a
`kind` other than `inputs`, or a
hash that is not 64 lowercase hex letters. A page that names a file over 64 MiB (kind
`file_too_large`) and a page that is not in the exact form of a page of the
manifest (kind `manifest`) are refused with `INVALID_ARGUMENT` too, before
anything is written. The message of that second refusal is one fixed
sentence: the text of the service names a file of the page, and the message
of a refused call is logged.

### The links in pieces

An answer of `GetFileSetUploadLinks` or of `GetFileSetDownloadLinks` is cut
when it would pass 3 MiB as gRPC encodes it. The bound counts the links only,
for uploads and downloads alike: `next_after` is not counted, so an answer
can pass the bound by its few bytes. gRPC accepts a message of 4 MiB by
default. It then holds the links of the places from `after` on, up to the
last that fits, and
`next_after`, the place of the first link not given. Ask again with that place
as `after`, until `next_after` is absent; each place is given once. A link
that is alone over the bound is answered alone, with `next_after` naming the
place after it.

On the stand-in of the file store that the tests use, an answer of 1,000
links whose paths are the longest a manifest takes (1,024 bytes) is 1,699,760
bytes: the cut is never reached there. The size of an answer was not measured
on a real file store, whose links may be longer. The cut at 3 MiB holds
whatever the store answers.

### How a refusal reaches the client

A refusal sets `nest-error-kind` and says in its message what was refused.

| Status | `nest-error-kind` | When |
| --- | --- | --- |
| `NOT_FOUND` | `not_found` | There is no file set with that ID for the caller: there is none, or the caller is not a member of its Project. Both give the same answer. |
| `PERMISSION_DENIED` | The reason: `role` or `scope` | The caller is a member without the right, or a CLI session lacks the scope |
| `PERMISSION_DENIED` | `browser_only` | The caller is a member with the right, but the session is not a browser session: no CLI scope grants the action, and a session that is neither a browser nor a CLI session is refused the same way |
| `INVALID_ARGUMENT` | None, `manifest` or `file_too_large` | A field over its bound (above) |
| `FAILED_PRECONDITION` | `state` | The file set takes no page, no upload link, no question about its files or no seal in its state; a page was not accepted; another hash or mark of keeping was asked of a set that is `ready`; the file set is not `ready` where its file list or its download links are asked or it is marked kept; its deletion is asked again on a set that is `deleted`, without the names or with names that are gone already |
| `FAILED_PRECONDITION` | `limit` or `sets` | A page or a new file set takes the Project over its bytes (`limit`), or a new file set takes it over its count of file sets in `uploading` (`sets`) |
| `FAILED_PRECONDITION` | `manifest_hash` | The hash is not the hash of the pages the Controller accepted |
| `FAILED_PRECONDITION` | `missing`, `size`, `page`, `place`, `unknown` or `manifest` | A file fault: the files in the file store are not those of the pages, or the pages break a rule over all of them (below) |
| `UNAVAILABLE` | `busy` | Another seal is being checked in this Controller |
| `UNAVAILABLE` | `file_store_off` | The file store is off for this Controller: the operator has to turn it on |
| `UNAVAILABLE` | `file_store` | The file store is set for this Controller and cannot be reached or refuses; the caller can ask again later |
| `UNAVAILABLE` | `database_unavailable` | The database of the Controller is unavailable |
| `FAILED_PRECONDITION` | `file_sets_unavailable` | This Controller has no database, or authentication is off on it, so it takes no call on file sets. With no database the message is "This Controller has no database, so it takes no call on file sets. Ask the operator of this Controller."; with authentication off it is "Authentication is off on this Controller, so it takes no call on file sets. Ask the operator of this Controller." |
| `INTERNAL` | None | An error of the Controller that is none of those above: the service was asked and could not finish, or the answer could not be built. The message is one fixed sentence, "The Controller could not finish the call. Try again later."; the log of the Controller has the type of the error and never its text |
| `UNIMPLEMENTED` | None | The Controller predates these calls |

The thirteen calls stand under the same two rules. A Controller that has no
database, or that has authentication off, takes none of them: each ends with
`FAILED_PRECONDITION` and `file_sets_unavailable` before any part of its request
is read. In each of them, an error outside those the call ends on by itself,
from the service or made while its answer was built, ends the call with
`INTERNAL` and the one fixed sentence.

### The three trailers of a file fault

A file fault is the one error of these calls that answers more than its kind.
With `FAILED_PRECONDITION` and the kind of the fault come three more trailing
metadata:

| Key | Value |
| --- | --- |
| `nest-file-set-places` | The first places, in the file set, of the files the fault concerns: at most five, from 0, apart by a comma. It means one thing more for each kind. `missing`, `size` and `unknown`: the places of the files. `page`: the numbers of the pages that are wrong, not places of files. `place`: empty, as an object that is not at a place has none. `manifest`: empty, as no file is named |
| `nest-file-set-count` | How many files the fault concerns. For `page` it is how many pages are wrong. For `place` it is 1, which means at least one: the listing stops at the first key that is not a place. For `manifest` it is 0 |
| `nest-file-set-start-again` | `true` when sending the files again cannot help, so the file set is to be deleted and a new one started; `false` when it can |

The message of the status says the same in words: which fault it is, how many
files it concerns and the first of them by their place. It holds no key of an
object, no bucket name and no link. A file fault changes nothing: the file set
stays as it was and no row is written in the audit log. When files are
missing, `GetFileSetMissingFiles` answers all of them.

The reason `manifest` comes at a seal alone: the manifest of the file set
breaks a rule that holds over all of its pages. Its message is "The manifest
of the file set breaks a rule over its pages: <kind>.", where `<kind>` is one
of these sentences, each for one rule:

- "it has more pages than a file set takes"
- "a page is not in the form the Controller accepts"
- "its pages are together larger than a file set takes"
- "a page stands where another page is due"
- "the paths are not in order over its pages, or one is in it twice"
- "it has more files than a file set takes"
- "it has no page"
- "a page with no record stands with other pages"
- "two paths are the same after Unicode normalization, or one path is both a
  file and a folder"

For `manifest` the count is 0 and no place is given: no page is named. The
text names no path either. `nest-file-set-start-again` is `true`, so the file
set is to be deleted and a new one started.

### A Controller with the file store off

No Controller has a file store today. When none is set for the Controller,
a call that needs the file store answers `UNAVAILABLE` with the kind
`file_store_off` and the message "This Controller has the file store off.
Ask the operator to turn it on." `CreateFileSet` is refused at once, before
the service is asked: a file set made there could not receive a file.
`GetFileSet` needs no file store and answers as before, as `ListFileSets`,
`GetFileSetPages`, `GetProjectFileDays`, `SetFileSetKept` and `DeleteFileSet`
do. `GetFileSetFiles` and `GetFileSetDownloadLinks` ask the file store for a
page of the manifest. The six other calls ask the service, which answers
`UNAVAILABLE` when it needs the file store. A file store that is set but
cannot be reached or that refuses answers `UNAVAILABLE` with the kind
`file_store` and "unavailable, try again" in the message. Nothing changes on
the file set in either case.

### What is written to a log

No call on a file set gives a request, an answer or a link to a log, and no
text of an error holds a link, a key of an object or the name of a bucket. A
link is only in the body of the answer that carries it. The Controller logs
the ID of a file set and of its Project, the kind of a file set, the number of
a page, counts, and whether a set was sealed kept; it logs no path. The status
and the message of a refused call are logged, which is why a page that is
refused answers one fixed sentence. Every refusal ends with a status, so no
traceback is written for it. An error the Controller did not expect ends the
call with `INTERNAL`: the log then holds the name of the call and the type of
the error, never its text.

### The audit events

- **`file_set.created`**, **`file_set.links.issued`** (with the direction
  `upload`, the number of the page, how many links and their bytes) and
  **`file_set.sealed`** are written for an allowed act, in the transaction of
  the act. Each row names the Project and has the file set as its resource.
- **`file_set.listed`** (the number of the page and how many records it
  holds), **`file_set.links.issued`** (with the direction `download`, the
  number of the page, how many links and their bytes), **`file_set.keep_changed`**
  (the mark of keeping as it stands after), **`file_set.delete_requested`**
  (the state the file set was in and its totals) and
  **`file_set.names_removed`** (the state of the file set and its totals) are
  written for an allowed act of `GetFileSetFiles`, `GetFileSetDownloadLinks`,
  `SetFileSetKept` and `DeleteFileSet`, each in the transaction of the act.
  `GetFileSetFiles` writes one row for each call, since a page of the manifest
  is read from the file store each time. `SetFileSetKept` writes a row only
  when the mark of keeping changed; `DeleteFileSet` with `remove_names` writes
  `file_set.names_removed` only when the names went in that act.
- **`file_set.create`**, **`file_set.see`**, **`file_set.page.put`** and
  **`file_set.seal`** are written with the outcome `denied` and the reason when
  the right or the scope of the caller is refused; `file_set.keep` when the
  mark of keeping is; `file_set.read` for `GetFileSetPages`, `GetFileSetFiles`
  and `GetFileSetDownloadLinks`; `file_set.delete` and `file_set.names.remove`
  for `DeleteFileSet`; `file_set.see` for `ListFileSets`; and `project.read`
  for `GetProjectFileDays`. Such a row names the actor, the session and the
  Project, and no resource.
- `GetFileSet`, `PutFileSetPage`, `GetFileSetMissingFiles`, `ListFileSets`,
  `GetFileSetPages` and `GetProjectFileDays` write no row when they are
  allowed. The pages of a manifest hold no name of a file, and the listing of
  the sets of a Project shows no name either. A file fault at a seal writes no
  row.

The row of an allowed act says where the call came from, as the row of a refusal
does. Over gRPC it holds `grpc` in `interface`, the ID of the request and, in
its details, the address of the client. An act the Controller does on its own
says `controller` without anything more. The line on `nest.audit` is written
after the transaction of the act commits, never when the act is rolled back.

No row holds a path, a link or a key, and the label of a file set is never
written. See [Review the security audit log](../audit-log).

## Packages of a run

Only a Platform with a wheel store has these, and no Platform can have one yet (see
[Compute nodes without a network](../configuration#compute-nodes-without-a-network)).
Older clients ignore both fields, and older Controllers never send them.

| Field | Where | Content |
| --- | --- | --- |
| `package_download` (`PackageDownload`) | `GetExecution` and `ListExecutions`, while the stage is `downloading_packages` | `phase` (`waiting`, `downloading` or `checking`), `files_done` and `bytes_done`, and `files` and `bytes`, which are unset while they aren't known |
| `rebuild_notice` (`RebuildNotice`) | `GetExecution`, and a repeated submission's answer | `environment_id`, `packages` (how many have no usable wheel) and `names` |

A run that waits for a download that another run started shows the progress, and
nothing about the other run.

`names` are part of the run's output: only a caller who may read that
(`artifact.read_sensitive`) gets them, decided for every answer. Anyone else who may
read the run gets the number.

A blocking call that returned a result, or an exception of the function, has the notice
in its trailing metadata: `nest-rebuild-notice-bin`, a serialized `RebuildNotice` with at
most 20 names. The caller's right to see names is read when the call ends. If that takes
longer than two seconds, the reply goes out without the notice.

## Request metadata

| Key | Value |
| --- | --- |
| `authorization` | `Bearer <access token>` of a Nest CLI session. Required with `NEST_CONTROLLER_AUTH=session`. |
| `x-nest-project-id` | The Project a submission (`Execute`, `ExecuteDistributed`, `SubmitExecution`, `SubmitDistributed`, `SubmitJob`) runs in, or `ListExecutions`, `ListPartitions` or `GetProjectLimits` reads, or `CreateFileSet` makes a file set in. Required with session authentication. The SDK sends `NEST_PROJECT_ID`, or the Project it [selected](../project-selection). |
| `x-forwarded-for` | Read only from a peer in `NEST_GRPC_TRUSTED_PROXIES` (the public gateway), for rate limits, logs and the `client_address` of audit records. |
| `x-nest-request-id` | Optional 32-character hex correlation ID, used in logs and audit records. |
| `x-nest-platform` | Optional HPC Platform slug or ID for a registry-backed submission. It must be eligible for the Project; it is refused, never replaced. |
| `x-nest-idempotency-key` | Optional key (1 to 200 printable ASCII characters) that makes a registry-backed submission idempotent for its owner and Project. |

A registry-backed submission (`NEST_EXECUTION_REGISTRY=required`) answers with its
execution ID in the `nest-execution-id` trailing metadata. See
[Admit submissions through the Execution Registry](../execution-registry) for its
refusals and failure statuses.

With session authentication, a call without an accepted session fails with
`UNAUTHENTICATED`, a submission without a Project with `INVALID_ARGUMENT`, a
Project or job the caller cannot see with `NOT_FOUND`, and a refusal by role,
scope or Provider with `PERMISSION_DENIED`. See
[Authenticated execution](../security#authenticated-execution).

## Error statuses

Classified SSH and Slurm failures set the `nest-error-kind` trailing metadata, and
`nest-job-id` when a job is involved. Clients can tell timeouts apart without
parsing messages:

| `nest-error-kind` | Status |
| --- | --- |
| `ssh_timeout`, `queue_timeout`, `execution_timeout` | `DEADLINE_EXCEEDED` |
| `submission_unknown` | `UNKNOWN` |
| `ssh_error` | `UNAVAILABLE` |
| `remote_command_error` | `INTERNAL` for `Execute` and `GetJobStatus`; `FAILED_PRECONDITION` for `SubmitJob` and `CancelJob` |
| `slurm_job_failed`, `infrastructure_error` | `INTERNAL` |
| `rate_limited` (with `retry-after` seconds) | `RESOURCE_EXHAUSTED` |
| `origin_not_allowed` | `PERMISSION_DENIED` |
| `limit_environment_builds` | `RESOURCE_EXHAUSTED` |
| `client_gone` | `CANCELLED` |
| `result_too_large` | `RESOURCE_EXHAUSTED` |
| `distributed_rpc_required` | `FAILED_PRECONDITION` (`nodes` sent through `Execute` or `SubmitExecution`) |

The calls on file sets set `nest-error-kind` on a refusal and when the file store
is off or did not answer; the three trailers of a file fault follow it. See
[File set calls](#file-set-calls).

Admission limits ([Admission limits](../admission-limits)) answer
`RESOURCE_EXHAUSTED` or `FAILED_PRECONDITION` with the limit's reason in the
status message.

A `DEADLINE_EXCEEDED` status without `nest-error-kind` is the caller's own RPC
deadline. The Controller never retries `sbatch`. See
[Handle remote errors](../remote-errors).

## Service handlers

[[autodoc]] controller.ExecutionService

## Server entry point

[[autodoc]] controller.main

[[autodoc]] controller.build_backend

[[autodoc]] controller.open_database

[[autodoc]] controller.build_access

[[autodoc]] controller.build_admission

[[autodoc]] controller.recovery_threshold

[[autodoc]] controller.settle_threshold

[[autodoc]] controller.build_server

[[autodoc]] controller.record_start

## Registry-backed admission

[[autodoc]] admission.RegistryAdmission

[[autodoc]] admission.SubmissionRequest

[[autodoc]] admission.Admission

[[autodoc]] admission.HPCIdentitySource

[[autodoc]] admission.ControllerIdentitySource

[[autodoc]] admission.AdmissionRefusedError

[[autodoc]] admission.DuplicateSubmissionError

[[autodoc]] admission.RecoverySweeper

[[autodoc]] admission.BuildSlot

## Abuse controls

[[autodoc]] rpc_guard.RpcGuard

[[autodoc]] rpc_guard.TokenBuckets

[[autodoc]] rpc_guard.client_address

[[autodoc]] rpc_guard.server_options
