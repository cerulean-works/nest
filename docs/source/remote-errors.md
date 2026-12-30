# Handle remote errors

Exceptions raised during remote function execution are returned as `RemoteExecutionError`.

```python
import nest
from nest.errors import RemoteExecutionError


@nest.remote(gpu=1)
def compute():
    """Raises an error to demonstrate remote exception handling."""
    raise ValueError("Something went wrong")


try:
    compute.remote()
except RemoteExecutionError as exc:
    print(exc.remote_type)
    print(exc.remote_message)
    print(exc.remote_traceback)
```

The original exception type, message, and remote traceback are preserved.

The Controller records such a call as an application failure, not a success:
its Execution Registry attempt is `failed` with error kind
`remote_application_error`, so the same idempotency key may retry it. See
[Application failures](execution-registry#application-failures).

A `gpu=` function whose allocated GPUs are unusable does not run; it raises
`RemoteExecutionError` with `remote_type` `nest.gpu.GpuUnavailableError`. See
[GPU errors](gpus#gpu-errors).

## The remote traceback

`remote_traceback`, the exception's message and the run's output (`nest execution
logs`, the Console's Output tab) show the traceback as your function raised it:

```text
Traceback (most recent call last):
  File "pkg/boom.py", line 10, in explode
    return helper()
  File "pkg/boom.py", line 5, in helper
    return 1 / 0
           ~~^~~
ZeroDivisionError: division by zero
```

- **Only your frames.** The frames of Nest's worker that called your function
  are left out. The worker log, which Platform administrators read, records
  only the exception's type, never its message or traceback, since they may
  not be allowed to read your output.
- **Paths relative to your project.** A file of the [source project](source-packaging)
  Nest sent shows its path in the project and its lines, even for a function
  defined in the script you ran. A file of the standard library or an
  environment's packages shows its path there (`json/decoder.py`); any other
  file shows only its name. No frame shows a path of the HPC host (the worker's
  directory, the job's directory or a home directory).
- **Your file's name, not your machine's paths.** A function sent by value (one
  defined in the script you ran, a closure, a lambda) carries its file's path in
  the project, or only the file's name when the file is outside the project or no
  project is sent. Its lines are shown only from that same file as sent, when it
  holds exactly that code; a file you edited after it was imported shows as
  `boom.py (changed since it was imported)`, without lines. The call never carries a directory of your machine, also not
  as the module's `__file__` that such a function's globals keep. Code compiled
  from a string (`exec`, `python -`, a heredoc) has a name such as `<stdin>`
  instead of a file: it shows the project file that holds exactly that code at
  that line, when exactly one does, and otherwise the name as it is.
- **A bounded message.** When the traceback is longer than 60 lines, the
  exception's message shows its last 60 after a line saying how many were left
  out; `remote_traceback` keeps them all.

The SDK applies the same rules to a traceback from a worker that predates them,
except that their frames' lines stay as that worker sent them. It leaves out only
frames that follow such a worker's own entry frame, so a project file that happens
to be named `nest/worker.py` is never dropped. Only file names are rewritten: the
exception's own text (`remote_message`) is your code's and is never changed or
redacted. If the worker cannot format a traceback, it sends only the exception's
last line, as Python formats it.

## Results that cannot be loaded locally

`.remote()` and `job.result()` unpickle the function's return value in your
Python. A value that refers to a module your Python lacks cannot be loaded, even
though the remote call succeeded: for example, `torch.__version__` is a
`TorchVersion` (a `str` subclass), so returning it to a client without torch fails.
Nest raises `nest.errors.ResultLoadError` then, with the unpickling error as
`exc.__cause__` and the missing module, if any, as `exc.module`:

```text
nest.errors.ResultLoadError: The remote call succeeded, but its result could not be
loaded in this Python (ModuleNotFoundError: No module named 'torch'). The result
refers to the module 'torch', which this Python cannot import: return plain Python
types (str, int, float, list, dict) from the remote function, or install the trusted
distribution that provides 'torch' here (its name may differ from the module's), at
the version the remote environment uses.
```

Nothing failed remotely: the execution is `SUCCEEDED`, and progress shows the
phases it passed before `The remote call succeeded after …, but its result could
not be loaded here.` Return plain types (such as `str(torch.__version__)`), or
install the package where you call from, at the remote environment's version. A
module's name is not always its distribution's (`sklearn` is `scikit-learn`):
install the one your project's dependencies name, from a source you trust.
Loading a result still unpickles it, which runs code: accept results only from
executions you trust.

## Environment locked for another Nest

In a project environment, `import nest` loads the Nest the Platform's worker runs,
not the one `uv.lock` pins, which the build never installs (see
[`nest` itself is supplied by the worker](project-dependencies)). When the lock
pins `nest` and the environment lacks one of that Nest's dependencies, or has a
version it excludes, the call does not run and raises `RemoteExecutionError` with
`remote_type` `nest.errors.SuppliedNestRequirementsError`. The message names each
unmet requirement. It is deterministic: update the lock to the Nest the Platform
runs (`uv lock --upgrade-package <name>`, with the distribution name the message
gives, or pin its commit), then call again.

## Python version mismatch

Nest unpickles a call only with the Python minor version of the client that
pickled it (see [Python version](project-dependencies#python-version)). A mismatch
fails early, as `nest.errors.PythonVersionMismatchError`, instead of as an
unpickling or bytecode error:

- **Before submission.** The project's `requires-python` in `pyproject.toml` or
  `uv.lock` excludes your client's Python. `.remote()` and `.submit()` raise
  `PythonVersionMismatchError`, a `ValueError`, and nothing is sent. The message
  names the file and the specifier.
- **On the worker.** The remote interpreter's major.minor differs from the one
  your client recorded at submission. The call does not run and raises
  `RemoteExecutionError` with `remote_type`
  `nest.errors.PythonVersionMismatchError`. The message names both versions. The
  Controller records it as an application failure, like any other remote
  exception.
- **The worker cannot verify the version.** The check fails closed: if the
  environment's interpreter cannot be started, times out, fails or does not report
  its version, or the client's recorded version cannot be read or is malformed,
  the call does not run and raises `RemoteExecutionError` with `remote_type`
  `nest.errors.PythonVersionUnverifiedError`. No mismatch was observed, so calling
  again is safe. Releases before this type reported these cases as
  `PythonVersionMismatchError`.

To tell the two apart in a script, compare `exc.remote_type`: a mismatch is
deterministic, so retrying it fails again. `PythonVersionUnverifiedError` is a
subclass of `PythonVersionMismatchError`, but `remote_type` is a string that names
only the exact class. The Controller records both as `remote_application_error`;
the attempt's error message names the type.

A call without a [project environment](project-dependencies) runs in the Platform's Nest worker, which has no
`requires-python` of yours to change. For a mismatch there, call from a client on
the Python minor version the message names, or ask the Platform operator to update
the worker.

To fix a mismatch in a project environment, set the project's `requires-python` to
allow your client's Python minor version (for example `requires-python = ">=3.14"`),
then run `uv lock`.
The changed lock gives the environment a new ID, so the environment is rebuilt with
the runtime image's Python. This also fixes an environment that an earlier Nest
release built with another Python. That environment keeps its ID, and Nest reuses
it until the lock changes. A patch-level bound such as `>=3.14.2` is accepted from
any 3.14 client, because pickles are compatible within a minor version.

A Controller refuses a request whose `python_version` field is not a major.minor
such as `3.14` with `INVALID_ARGUMENT` (`nest-error-kind` `invalid_python_version`).
The SDK always sends a valid one.

## Connection and Controller failures

A remote Python exception is different from a failure to reach or run the
Controller:

| Exception | What to inspect |
| --- | --- |
| `RemoteExecutionError` | The function's remote type, message, and traceback. |
| `ResultLoadError` | The call succeeded, but its result could not be unpickled here; see [Results that cannot be loaded locally](#results-that-cannot-be-loaded-locally). |
| `AuthenticationRequiredError` | The Controller needs a Nest session and none was accepted (`UNAUTHENTICATED`). See [Access and onboarding errors](#access-and-onboarding-errors). |
| `RemoteAccessDeniedError` | The Controller's Project, Provider, Platform or Slurm account policy refused the call (`PERMISSION_DENIED` or `NOT_FOUND`). Nothing ran. |
| `ConnectionError` | The connection to the Controller failed (`UNAVAILABLE`). The message is worded for your connection; see [Connection failures](#connection-failures). |
| `InfrastructureError` subclasses | SSH, Slurm, or deadline failures; see the table below. |
| `grpc.RpcError` | `exc.code()` and `exc.details()` for any other Controller failure. |
| `OSError` | Whether the local project's `pyproject.toml` and `uv.lock` can be read. |
| `PythonVersionMismatchError` | The project's `requires-python` excludes your client's Python; see [Python version mismatch](#python-version-mismatch). Nothing was sent. |
| `ValueError` | Negative `gpu` or `cpu` counts, or an invalid client setting (`nest.config.ConfigError`), such as `NEST_RPC_TIMEOUT` or a `NEST_PROJECT_ID` that is not a UUID. |

Both access errors are `PermissionError`s. Every access refusal happens before
anything is submitted, so it is safe to call again once the cause is fixed.

## Connection failures

A call that cannot reach the Controller raises a plain `ConnectionError`. Its first
line names the endpoint, says where the connection failed when gRPC reports it (no
connection could be opened, the TLS handshake failed, or the server closed the
connection), and ends with gRPC's own details on one line. The original
`grpc.RpcError` is chained as `exc.__cause__`, for `exc.__cause__.code()` and
`exc.__cause__.details()`. The message never contains a token, a request header or
the call's payload.

The checks that follow depend on where the call went:

| Connection | The message says |
| --- | --- |
| Cerulean-hosted gateway: no setting (the default from `v0.1.0a5`), `NEST_PROFILE=hosted`, or a hosted public gateway such as `grpc.main.nest.cerulean.works:443` | Run `nest auth status --check` (is Nest up and is your session accepted?) and `uv run python scripts/verify-public-grpc.py <address>` from a Nest checkout (TLS and the gateway, without a session), and check that your network allows outgoing HTTPS (port 443). If both checks pass, the gateway may be refusing connections for a while: try again later or tell your operator. It needs no VPN or Tailnet. |
| A hosted public gateway with `NEST_CONTROLLER_TLS=false` | Set `NEST_CONTROLLER_TLS=true`: the gateway serves only verified TLS. The message does not claim TLS for this connection. |
| A hosted deployment's Tailnet name | Your machine must be on that Tailnet. |
| Any other address in `NEST_CONTROLLER_ADDRESS` (self-hosted or private) | Check `NEST_CONTROLLER_ADDRESS`, that your network reaches it (for example a VPN or Tailnet), `NEST_CONTROLLER_TLS`, and that the Controller is running. |
| The local Controller (`127.0.0.1:50051`: `NEST_PROFILE=local`, or the default before `v0.1.0a5`) | Start it, or unset `NEST_PROFILE` (or set it to `hosted`), or set `NEST_CONTROLLER_ADDRESS`. |

Nest never falls back to an unencrypted connection, never resends a call, and a lost
connection never cancels a Slurm job:

- Only when gRPC itself reports that no connection was established (its details
  say `failed to connect to all addresses`: the TLS handshake failed, nothing
  answered, or the server closed the connection before the call was sent) does the
  message say the call did not reach the Controller. Nothing was submitted then.
- In every other case the Controller may already have submitted a Slurm job that is
  still running, and the message says so. That includes a TLS error, a reset or a
  timeout on a connection that was already open, such as a `keepalive watchdog
  timeout` while `.remote()` waits for a long job. Check before calling again, as
  [below](#after-a-lost-call).
- A call that submits nothing, such as listing your Projects before a call or in
  `nest projects`, or reading or cancelling a detached execution, says instead
  that it is safe to try again.

### After a lost call

When a call that was sent ends with a transport error or a timeout, the message
says whether the Controller had sent its execution ID:

- **With an ID**, the message names it (and the progress line gives its Console
  link when there is one). Check it with `nest execution status <ID>`.
- **Without one**, the Controller may or may not have received the call. Run
  `nest execution list`, which prints your Project's newest executions on that
  Controller, before calling again. A call missing from that listing may still have
  arrived. A detached submission's `SubmissionNotAcknowledgedError` is recovered
  with its `recover()` or `nest.Execution.find(key)`, and has `execution_id` when a
  failed send carried one.

A gRPC status Nest does not turn into its own exception, such as `INTERNAL`, carries
the same advice as a note on the `grpc.RpcError`. On a call on file sets, the
message of the Controller comes through only with a kind it names; see
[File sets](api/errors#file-sets) for what the SDK writes otherwise.

An `RpcTimeoutError` names the deadline of the request that failed. The capability
check (`GetCapabilities`, 30 s), the Project listing (30 s at most), the three
reads on file sets (30 s, or fewer when `NEST_RPC_TIMEOUT` is) and status or
log reads (60 s) have their own deadlines, which `NEST_RPC_TIMEOUT` does not
raise beyond them. A failed capability check, Project listing or read on file
sets submitted nothing.

## Access and onboarding errors

An authenticated Controller checks, in this order: your Nest session, the Project
named by `NEST_PROJECT_ID`, your role in it, the operator's Provider approval, and
for Slurm runs the Project's HPC Platform and Slurm account. The first check that
fails ends the call. The message names the reason; the Controller's audit log
records the same reason for the operator.

| Status and message | Raised as | Cause | Fix |
| --- | --- | --- | --- |
| `UNAUTHENTICATED`: *requires a Nest session* | `AuthenticationRequiredError` | No sign-in origin applies to the Controller: `NEST_AUTH_URL` is unset in the process making the call and the Controller is not the hosted gateway (`NEST_PROFILE=hosted`; hosted users connecting by the MagicDNS name `nest-controller-release.tail8e5ba1.ts.net:50051` must set `NEST_AUTH_URL=https://nest.cerulean.works`); you never signed in, or the session expired (7 days), was revoked or belongs to another Nest; or your SDK predates session support | Set `NEST_AUTH_URL`; run `nest login` (the message names the origin), and check `nest auth status --check` says `accepted by Nest: yes`. If it does and the call is still refused, [update the SDK](installation#update-the-sdk) in the environment that runs the call. |
| `ConfigError`: *NEST_PROJECT_ID must be a Project ID (a UUID)* | `ConfigError` (a `ValueError`), before any RPC | `NEST_PROJECT_ID` is set but is not a UUID, such as a Project name | Use the Project's `id`, not its name. |
| `INVALID_ARGUMENT`: *Name the Project to run in with NEST_PROJECT_ID* | `ControllerRefusalError` | `NEST_PROJECT_ID` is unset | [Find your Project ID](get-access#find-and-choose-your-projects) and export it. |
| `NOT_FOUND`: *Project not found* | `RemoteAccessDeniedError` | The ID is wrong, you are not (or no longer) a member, or the Project was deleted. A Project you cannot see looks the same as one that does not exist | List your Projects and check the ID; ask an Owner or Admin to invite you. |
| `PERMISSION_DENIED`: *Not allowed to run.submit: role* | `RemoteAccessDeniedError` | You are a Viewer | Ask an Owner or Admin for the `member` role. |
| `PERMISSION_DENIED`: *Not allowed to run.submit: scope* | `RemoteAccessDeniedError` | The session lacks the `jobs:run` scope | Sign in again with `nest login`. |
| `PERMISSION_DENIED`: *Not allowed to run.submit: provider_denied* | `RemoteAccessDeniedError` | The operator has not approved the Project for this Controller's Provider, or revoked the approval | Ask the operator or a platform administrator to [approve the Project for the Provider](project-onboarding#1-approve-the-project-for-the-provider). |
| `NOT_FOUND`: *Platform not found* | `RemoteAccessDeniedError` | The Controller's HPC Platform is not granted to the Project, or is disabled | Ask the operator to [grant the Platform](project-onboarding). `nest platforms default --project-id ...` shows what is granted. |
| `FAILED_PRECONDITION`: *... [none_authorized]*, *[ambiguous]*, *[default_unavailable]* | `ControllerRefusalError` | No Platform is granted; several are and none is the default; or the Project's default Platform is disabled | Operator grants a Platform, or a Project Owner or Admin chooses the [default](platforms#choose-a-projects-default-platform). |
| `FAILED_PRECONDITION`: *... [limit_walltime]*, *[limit_walltime_unbounded]*, *[limit_cpu_per_request]*, *[limit_gpu_per_request]*, *[limit_nodes_per_request]*, *[limit_memory_per_node]*, *[limit_batch_scripts_unbounded]* | `ControllerRefusalError` | One request asks for more than a per-request limit allows, or has no bound where one is required. Nothing is submitted to Slurm. The refusal can still be audited, and an Execution may exist without an attempt (see [Executions with no attempt](execution-registry#executions-with-no-attempt)), so a missing ID isn't proof that nothing was recorded | Lower the request (`time=`, `cpu=`, `gpu=`, `nodes=`, `memory=`); see [Admission limits](admission-limits). |
| `RESOURCE_EXHAUSTED`: *... [limit_active_per_user]*, *[limit_active_per_project]*, *[limit_active_per_platform]*, *[limit_cpu_per_project]*, *[limit_gpu_per_project]*, *[limit_submissions_per_minute]*, *[limit_environment_builds]*, *[limit_detached_preparations]* | `ControllerRefusalError` | A concurrency, in-use or rate limit refuses the new work, or the Controller is already preparing as many detached runs as it allows | Wait for live runs to finish, or retry shortly; see [Admission limits](admission-limits). |
| `FAILED_PRECONDITION`: *... [platform_not_served]* | `ControllerRefusalError` | The Project's Platform is not the one this Controller submits to; Nest never runs it elsewhere | Use the Controller that serves that Platform, or change the Project's default. |
| `PERMISSION_DENIED`: *... [no_account]*, *[not_granted]* and other Slurm account reasons | `RemoteAccessDeniedError` | No Slurm account is linked to the Project on this Platform, or the account is not permitted for it | Ask the operator to [register and link a Slurm account](slurm-accounts#manage-accounts). |

`ControllerRefusalError` is a `RuntimeError` and a `grpc.RpcError`: `exc.status` is the gRPC status name, `exc.reason` the stable `[reason]` the message ends with (such as `limit_walltime`; `None` if there is none), and `exc.code()` and `exc.details()` still work. The same class carries `ABORTED` and `ALREADY_EXISTS` refusals (`[outcome_unknown]`, `[attempt_in_flight]`, `[execution_closed]`), `INVALID_ARGUMENT` and `OUT_OF_RANGE`. Statuses the Controller does not classify, such as `INTERNAL` or `UNKNOWN`, are not converted; the CLI shows them as `CODE: details`.

`ABORTED` with `[outcome_unknown]` or `[attempt_in_flight]` is not proof that no job exists: an earlier attempt may have reached Slurm. Do not resubmit blindly; check the execution (`nest execution status <id>`) first.

Every other error in this table is raised before a Slurm job is submitted. `provider_denied`
in particular means the Project is not approved for the Controller's Provider:
with `NEST_PROVIDER_APPROVALS=database` the next submission after an approval
succeeds, with no redeploy; with the startup-only `NEST_PROVIDER_ALLOWED_PROJECTS`
the operator must add the ID and redeploy. There is no self-service approval. Errors raised after these
checks pass, such as `Environment build <job> failed` or a
`RemoteExecutionError`, are [infrastructure or runtime failures](#infrastructure-failures-and-timeouts),
not access problems.

Do not ask the operator to turn authentication off (`NEST_CONTROLLER_AUTH=none`)
to work around one of these: that removes every access check for everyone who can
reach the Controller. Each refusal above has a fix that keeps the checks in place.

## Warnings that aren't failures

`nest.package_status.EnvironmentRebuildWarning` means that your call ran, but its
environment couldn't be built again on that Platform, and which packages are the reason
(see [Packages without a network](detached-executions#packages-without-a-network)). Choose
versions with a wheel that fits, and run `uv lock`, before the environment is removed.

To hide it, use `warnings.simplefilter("ignore", EnvironmentRebuildWarning)`. A filter
that turns warnings into errors has no effect on this one: it is logged instead, so that
you don't lose the result.

## Infrastructure failures and timeouts

The Controller classifies SSH and Slurm failures. It reports each one with a gRPC
status and an `nest-error-kind` trailing-metadata value, plus `nest-job-id` when
a Slurm job is involved. The client raises the matching class from `nest.errors`.
Every class is a `RuntimeError` and a `grpc.RpcError`, so existing
`except grpc.RpcError` handlers and `exc.code()` keep working. The timeout classes
are also `TimeoutError`s.

The message depends on the kind, and is the same text for every failure of that kind. See
[Request and execution IDs in messages](#request-and-execution-ids-in-messages).

| Exception | `nest-error-kind` | gRPC status | Meaning | Safe to call again? |
| --- | --- | --- | --- | --- |
| `SSHTimeoutError` | `ssh_timeout` | `DEADLINE_EXCEEDED` | An SSH command or file transfer took longer than `NEST_SSH_TIMEOUT` (60 s). | Yes if `exc.job_id` is `None`: nothing was submitted. Otherwise the job was submitted and SSH failed while Nest waited for it. Check that job first. |
| `QueueTimeoutError` | `queue_timeout` | `DEADLINE_EXCEEDED` | The job (`exc.job_id`) never started before the polling deadline. The message and `exc.pending_reason` give Slurm's last pending reason. | Check or cancel `exc.job_id` first. It is still queued. |
| `JobBlockedError` | `job_blocked` | `FAILED_PRECONDITION` | The job stayed pending for a reason it cannot outwait, such as `PartitionConfig`, so Nest stopped waiting early. A `QueueTimeoutError` subclass. See [Pending jobs](#pending-jobs). | Fix the cause first. The job is still queued unless the message says Nest cancelled it. |
| `ExecutionTimeoutError` | `execution_timeout` | `DEADLINE_EXCEEDED` | The job started but did not finish before the polling deadline, or Slurm ended it with `TIMEOUT`. | Check `exc.job_id` first. It may still be running. |
| `RpcTimeoutError` | (client-side) | `DEADLINE_EXCEEDED`, or an `INTERNAL` stream reset with HTTP/2 code 0 (`RST_STREAM with error code 0`), at the deadline or at the gateway's 1200 s limit | The client's `Execute` deadline (`NEST_RPC_TIMEOUT`, 900 s) expired. Through the public gateway, the gateway can end the call at that same deadline by resetting the stream with code 0, which grpc reports as `INTERNAL`; the SDK reports that reset as this error too. The gateway also ends every call after 1200 s; a reset or `DEADLINE_EXCEEDED` there while `NEST_RPC_TIMEOUT` was longer is this error too, and its message says to set `NEST_RPC_TIMEOUT` to at most 1200 s. Any other `INTERNAL`, including a reset with another code or one whose details grpc words differently, stays a plain `grpc.RpcError`, even at the deadline. | Not blindly. The Controller may still have submitted or be waiting for a job. |
| `SubmissionUnknownError` | `submission_unknown` | `UNKNOWN` | `sbatch` may have submitted a job, but Nest got no job ID: SSH timed out, was ended by a signal or lost its connection during the submission, or `sbatch` printed no ID. | Not blindly. See below. |
| `SSHError` | `ssh_error` | `UNAVAILABLE` | SSH could not reach or log in to the login node before running the command. | Yes, after fixing connectivity, unless `exc.job_id` names a job that was already submitted. |
| `RemoteCommandError` | `remote_command_error` | `INTERNAL` (`FAILED_PRECONDITION` for `SubmitJob` and `CancelJob`) | A remote command, such as a rejected `sbatch`, exited unsuccessfully. When Slurm refused the job with one of its known sentences, such as `Invalid qos specification`, the message has that sentence. | Yes when the message says that nothing, or not the run, was submitted. Otherwise ask your operator first. |
| `SlurmSubmissionRefusedError` | `slurm_submission_refused` | `FAILED_PRECONDITION` | On a [CPU-only Platform](configuration#cpu-only-platforms), `sbatch` failed, for example over a partition QoS limit. The message has Slurm's reason when it is one of its known sentences. A `RemoteCommandError` subclass. | Yes when the message says that the run was not submitted, after fixing the cause (fewer CPUs, a shorter time, fewer jobs at once). |
| `DatabaseUnavailableError` | `database_unavailable` | `UNAVAILABLE` | The Controller's PostgreSQL database could not record the request, so it was refused. | Yes. |
| `SlurmJobError` | `slurm_job_failed` | `INTERNAL` | The job ended in a failure state such as `FAILED`, `NODE_FAIL`, or `OUT_OF_MEMORY`. | Yes, after reading the job's output file. |

A Controller that has not been upgraded sends no `nest-error-kind`. Its timeouts
arrive as plain `grpc.RpcError`s with `INTERNAL` status.

Timeouts never cancel Slurm jobs. Nest never retries an RPC or a submission.

### Request and execution IDs in messages

For a failure that Nest itself doesn't describe, such as a failed SSH command, the message
is a fixed text for its kind, followed by an ID:

```text
Nest could not connect to the Platform's login node. Nothing was submitted. Try again
later. Request ID: 4f0c2b7d9a1e4c5f8b6a3d2e1f0c9b8a.
```

An error of a call ends with the call's request ID, and one shown by `nest execution
status`, `nest.Execution` or the Console with the execution ID. The Controller log has the
full error under the same ID, so give the ID to your operator. A Platform administrator who
may read the run's output sees the recorded error on the run's page in the Console and
with `nest execution status`.

The message says what is known about the submission:

| Message | Meaning |
| --- | --- |
| `Nothing was submitted.` | No Slurm job was started. |
| `The run was not submitted.` | The run has no Slurm job. Its environment build may have had one. |
| `Slurm job N was submitted: check it before you run the call again.` | The run's job may still be running, or may have finished. |
| None of these | Nest can't tell. Ask your operator before you run the call again. |

`Try again later` appears only when another run can't start a second job.

When `sbatch` refuses a job, the message has Slurm's reason if it is one of the sentences
Nest knows, compared as a whole; it then begins with `Slurm refused the job`. They cover what a caller can change: the account,
partition, QoS and time limit, the node count, the memory, CPU and GPU request, and the
submit and resource limits of an account or QoS. After anything else, such as the text of a
site's own submission plugin, the message is `The submission failed`, which says nothing
about the job; the Controller log has the text.

For `SubmitJob` the message also names what you can correct: a directory or script that
could not be opened, an empty script, one without a first line such as `#!/bin/sh`, or an
option in the script that `sbatch` doesn't accept. It doesn't repeat the path. The directory
is only named when `sbatch` was not reached.

A job's state and pending reason appear in a message only in the form Slurm gives them, such
as `CANCELLED by 1234` or `QOSMaxGRESPerUser`. Any other state is `UNKNOWN`, in the answer of
`GetJobStatus` too, and any other reason is `unknown`. That changes only what is shown, never
when a wait or a run ends. A recorded message about a job that failed, timed out or stayed in
the queue is shown when it has the form Nest writes; otherwise it has a fixed text for its
kind.

### Follow a blocking call by its execution ID

The Controller gives each `.remote()` call an execution ID. It sends the ID as
soon as it has admitted the call, before it waits for the job. The SDK logs it
once at INFO:

```text
... INFO nest.client request_id=... Execution accepted execution_id=4795d3a88c544e069e0be05db9626b03
```

An exception raised after admission has the ID as `exc.execution_id`, and its
traceback ends with a note naming it. That includes `RpcTimeoutError`,
`ConnectionError` and the other classes above. After a successful call,
`nest.client.last_execution_id()` returns it. `.remote()` itself still returns
only the function's value. Use the ID with the
[execution commands](detached-executions):

```bash
nest execution status 4795d3a88c544e069e0be05db9626b03         # state, Slurm job, exit code
nest execution status 4795d3a88c544e069e0be05db9626b03 --wait  # until it is final
nest execution logs 4795d3a88c544e069e0be05db9626b03 --follow  # what the function printed
```

```python
from nest.client import last_execution_id
from nest.errors import RpcTimeoutError

try:
    train.remote()
except RpcTimeoutError as exc:
    # The job keeps running; nothing was cancelled or retried.
    print(f"Follow it with: nest execution status {getattr(exc, 'execution_id', '?')}")
else:
    print(f"Finished as execution {last_execution_id()}")
```

There is no ID when the Controller refused the call before admission, such as an
access error, or when it runs calls on the legacy path
(`NEST_EXECUTION_REGISTRY=legacy`) or the local executor. A Controller up to
Nest v0.1.0a5 sends the ID only when the call ends, so a client timeout against
one carries no ID. Such calls otherwise behave exactly as before.

```python
import nest
from nest.errors import (
    ExecutionTimeoutError,
    QueueTimeoutError,
    RpcTimeoutError,
    SubmissionUnknownError,
)


@nest.remote(cpu=4)
def train():
    """Runs a long training step on four CPUs."""


try:
    train.remote()
except QueueTimeoutError as exc:
    print(f"Job {exc.job_id} is still queued; cancel it or wait longer.")
except ExecutionTimeoutError as exc:
    print(f"Job {exc.job_id} is still running or hit its Slurm time limit.")
except SubmissionUnknownError as exc:
    print(f"Check the queue before resubmitting: {exc}")
except RpcTimeoutError:
    print("The Controller did not reply in time; its job may still exist.")
```

### Pending jobs

A queued job is not a failure: Slurm reports why it has not started, and Nest
keeps that reason. Every state and reason change is logged with the job's
partition, QoS, and account, and the last reason appears in the error message
and in the `nest-pending-reason` trailing metadata (`exc.pending_reason`).
Nest sorts reasons into three groups:

| Group | Example reasons | What Nest does |
| --- | --- | --- |
| Queue congestion | `Priority`, `Resources`, `Dependency`, unrecognized reasons | Waits until `NEST_RESULT_TIMEOUT`, then raises `QueueTimeoutError`. |
| QoS or association usage limit | `MaxGRESPerAccount`, `QOSMaxGRESPerUser`, `AssocGrpGRES` | Logs a warning with the requested resources and a suggested fix, and waits until `NEST_RESULT_TIMEOUT`, because the limit clears as the account's other jobs finish. Set `NEST_PENDING_LIMIT_TIMEOUT` to stop sooner with `JobBlockedError`. |
| Cannot start without a change | `PartitionConfig`, `PartitionTimeLimit`, `BadConstraints`, `InvalidAccount`, `InvalidQOS`, `*PerJobLimit`, `JobHeldUser` | Logs a warning, and raises `JobBlockedError` once the job has been pending for such a reason for `NEST_PENDING_BLOCKED_TIMEOUT` (120 s). |

For example, a job blocked by the account's GPU limit ends with:

```text
Slurm job 4242 did not start within 600 seconds. Last state: PENDING. Pending
reason: MaxGRESPerAccount (partition=h200_256gpu qos=normal account=acct
requested=cpu=8,node=1,gres/gpu=8). Slurm is enforcing a QoS or association
limit ... The job was not cancelled.
```

`JobBlockedError` leaves the job queued, so an administrator can still release a
hold or fix a limit, unless `NEST_CANCEL_BLOCKED_JOBS=true`, in which case Nest
cancels it with `scancel`. Nest never resubmits it either way.

### Ambiguous submissions

An SSH command that times out, is ended by a signal or loses its connection during
`sbatch` does not tell Nest whether Slurm accepted the job.
Nest raises `SubmissionUnknownError` and does **not** resubmit, because a retry
could run the function twice. `exc.execution_id` is the run's execution ID, and the
Controller log has the path of the `output.pkl` that a submitted worker writes. Before
calling again:

1. Run `squeue --me --name=nest-worker` on the login node, or check
   `worker-<job_id>.out` files in `NEST_SLURM_WORKDIR` (or, with the Execution
   Registry, in `NEST_SLURM_WORKDIR/jobs/<execution ID>/attempts/<attempt>/`).
2. If a job exists, wait for it or `scancel` it.
3. Call `.remote()` again only once no job is running for that execution.

`SSHError` (SSH could not connect or log in) is not ambiguous: no job was submitted. Nest
raises it for a submission only when the last line of SSH's own errors says so, such as
`Connection refused` or `Permission denied`. After any other failure of SSH the run is
`unknown`, even if the login itself was cut off. It keeps its reservation: if the Controller
finds no job for it, an operator has to settle it, as
[Automatic reconciliation](execution-registry#automatic-reconciliation-from-slurm-accounting)
describes. For a `RemoteCommandError`, read the message: Slurm can also fail to answer
after it accepted the job, and the message then says so.

See [Errors](api/errors), [Client execution](api/client), and
[Environment variables and defaults](configuration).
