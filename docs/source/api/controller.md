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
| `GetCapabilities` | Empty | `features` (repeated string): the request features honored, `distributed`, `execution_search`, `job_name`, `memory`, `partition`, `source` and `walltime`; `platform` (field 2): the slug of the Platform calls run on through the Execution Registry, empty otherwise |
| `ListPartitions` | Empty, in the `x-nest-project-id` Project | `platform`, `partitions` (repeated `PartitionInfo`: `name`, `is_default`, `entitled`, `cpus_per_node`, `max_gpus`, `max_nodes` (int32, 0 when unset), `max_time` (empty when unset)) |
| `GetProjectLimits` | Empty, in the `x-nest-project-id` Project | `platform`, `admission_policy`, `limits` (repeated `ProjectLimit`: `name`, `limit` (int64), `scope`, `source`, optional `in_use` (int64)), `usage` and `platform_usage` (`ResourceUsage`: `active_runs`, `cpus`, `gpus`) |
| `GetJobStatus` | `job_id` (int64) | `state` (string) |
| `SubmitJob` | `workdir`, `script`, `account`, `partition`, `time` (strings), `gpu` and `cpu` (int32), `script_args` (repeated string) | `job_id` (int64) |
| `CancelJob` | `job_id` (int64) | Empty response |
| `ListEligibleProjects` | Empty | `projects` (repeated `id`, `name`, `role`), `projects_required` (bool) |
| `GetExecution` | `execution_id` or `idempotency_key` | `ExecutionStatus`, including `exit_code_known`, `exit_code`, `exit_signal` (fields 15 to 17), `outcome` (18), what the latest attempt recorded: `python_version` (19), `function` (20, `module` and `qualname`) and `runtime_digest` (21), each empty when not recorded, `observed_slurm` (26), `placement` (27) and `interconnect` (28, the validated, sanitized per-attempt preflight report: status, constant `reason` and closed `reason_code`, Controller collection time `recorded_at`, per-node details by node number, `NCCL_*` variable names only, image SHA-256 only — never hostnames, image paths, interface names, NVLink topology lines or `NCCL_*` values; unset when none was stored; a troubleshooting hint written inside the job's container, not evidence); on a Platform with a wheel store also `package_download` (29) and `rebuild_notice` (30), see [Packages of a run](#packages-of-a-run) |
| `GetExecutionLog` | `execution_id`, optional `offset` (int64), `limit` (int64, 0 for 64 KiB, at most 1 MiB) | `exists`, `data` (bytes), `offset`, `next_offset`, `size`, `slurm_job_id`, `state`, `terminal` |
| `ListExecutions` | `states` (repeated string), `limit` (int32, 0 for 50, at most 200), `created_after` and `created_before` (RFC 3339 strings), `page_token`, and the run search `query`, `name`, `partition` and `submitter` (strings) and `slurm_job_id` (int64), in the `x-nest-project-id` Project | `executions` (repeated `ExecutionSummary`: `status` (`ExecutionStatus`), `stage`, `owner_kind`, `owner_user_id`, `owner_name`, `kind`, `gpu`, `nodes`, `matched_attempt`), `next_page_token` |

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
for a source archive). The SDK asks it once per connection, only before a call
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
UTC offset, or a `page_token` this call did not return, or did not return for the
request's filters once a run search filter is set, is
`INVALID_ARGUMENT`.
See [List executions](../detached-executions#list-executions).

The run search narrows the listing to runs that match every filter it sets, each
combined with the others, with `states` and with the time bounds: `slurm_job_id`
is a job ID of any of a run's attempts on the served Platform, `name` is text in
the latest attempt's function or Slurm job name, `partition` is a Slurm partition
of the latest attempt, and `query` is read as a job ID (all digits), as the first
characters of an Execution ID (8 to 32 hexadecimal characters) and as such a
name, so that a run matching any of them is listed, the job ID and Execution ID
matches first. `matched_attempt` is the number of the attempt that had the
searched job ID, 0 when none was searched. `submitter` is a User ID; a session
that may not list the
Project's members (`member.list`) may name only its own, and is refused with
`PERMISSION_DENIED` for any other. A listing that uses a search filter honors a
`page_token` only with the same search filters, states and time bounds; a listing
without one still honors a token from before the run search, whatever the states
and time bounds. A Controller that predates the search ignores its fields, so a
client sends them only after `GetCapabilities` lists `execution_search`.

`ListEligibleProjects` answers which of the caller's Projects this Controller would
accept a submission from now (role, Provider approval and the served Platform's
grant), for the SDK's [Project selection](../project-selection). It only reads,
records no per-Project refusal, and is advice: every submission is authorized
again. Without session authentication it answers `projects_required: false`.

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
| `x-nest-project-id` | The Project a submission (`Execute`, `ExecuteDistributed`, `SubmitExecution`, `SubmitDistributed`, `SubmitJob`) runs in, or `ListExecutions`, `ListPartitions` or `GetProjectLimits` reads. Required with session authentication. The SDK sends `NEST_PROJECT_ID`, or the Project it [selected](../project-selection). |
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
