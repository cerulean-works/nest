# Errors

The client raises `RemoteExecutionError` when a worker returns a serialized Python
exception record. It is a subclass of `RuntimeError` and exposes `remote_type`,
`remote_message`, and `remote_traceback`.

SSH, Slurm, and deadline failures raise `InfrastructureError` subclasses instead.
The Controller reports their `kind` in the `nest-error-kind` trailing metadata and
the client raises the same class. They are also `grpc.RpcError`s. The timeout
classes are also `TimeoutError`s. See [Handle remote errors](../remote-errors) for
what each error means and when it is safe to call again.

[[autodoc]] errors.RemoteExecutionError

`ResultLoadError` is raised when the call succeeded but its return value cannot be
unpickled in the client's Python, such as a value that refers to a module that is
not installed locally. See [Results that cannot be loaded locally](../remote-errors#results-that-cannot-be-loaded-locally).

[[autodoc]] errors.ResultLoadError

`PythonVersionMismatchError` is a `ValueError`. The client raises it before sending a
call whose project excludes the client's Python version, and the worker reports it
as a `RemoteExecutionError` record when the remote interpreter's version differs.
Its subclass `PythonVersionUnverifiedError` is reported when the worker cannot
verify that version. See [Python version mismatch](../remote-errors#python-version-mismatch).

[[autodoc]] errors.PythonVersionMismatchError

[[autodoc]] errors.PythonVersionUnverifiedError

## Infrastructure errors

[[autodoc]] errors.InfrastructureError

[[autodoc]] errors.SSHError

[[autodoc]] errors.RemoteCommandError

[[autodoc]] errors.SlurmJobError

[[autodoc]] errors.SubmissionUnknownError

[[autodoc]] errors.DatabaseUnavailableError

[[autodoc]] errors.SessionUnavailableError

[[autodoc]] errors.WorkerBundleError

## Detached executions

`nest.Execution.result()` raises these when the execution ended without a result
(see [Detached executions](../detached-executions)).

[[autodoc]] errors.ExecutionStateError

[[autodoc]] errors.ExecutionFailedError

[[autodoc]] errors.ExecutionCancelledError

[[autodoc]] errors.ExecutionOutcomeUnknownError

[[autodoc]] errors.SubmissionNotAcknowledgedError

## Access

[[autodoc]] errors.AuthenticationRequiredError

[[autodoc]] errors.RemoteAccessDeniedError

[[autodoc]] errors.ProjectSelectionError

[[autodoc]] errors.UnsupportedFeatureError

[[autodoc]] errors.DistributedUnsupportedError

## Timeouts

[[autodoc]] errors.NestTimeoutError

[[autodoc]] errors.SSHTimeoutError

[[autodoc]] errors.QueueTimeoutError

[[autodoc]] errors.JobBlockedError

[[autodoc]] errors.ExecutionTimeoutError

[[autodoc]] errors.RpcTimeoutError

## File sets

A call on a file set ([File sets](client#file-sets)) raises `FileSetError` or
one of its classes below. The text is the message of the Controller as it was
sent: the SDK adds no address, no status and no kind to it. Each error holds
the kind the Controller answered in `reason` and the name of its status in
`status`, or `None` when it answered none. This holds when the answer names a
kind the Controller sends in `nest-error-kind` on a call on file sets, whatever
its status: `DatabaseUnavailableError`,
for example, carries the message of the Controller with the kind
`database_unavailable`.

With no kind, or any other kind (one the Controller sends on another call of
the protocol included), the message is not passed on. The error has a text Nest
writes itself, with the name of the
status: `ControllerRefusalError` for a refusal or for `INTERNAL`,
`RemoteAccessDeniedError` for `PERMISSION_DENIED` and `NOT_FOUND`, and the
class Nest uses for a sign-in, a timeout or a connection, with the hint Nest
writes for it. The call that ended is not chained to any error of a call on
file sets, so no message and no trailer of the wire reaches a traceback.

`FileSetUnknownError` is the one class under `FileSetError` whose text the SDK
writes itself. A call that changes a file set raises it when it ended without
an answer that says whether the Controller ran it; the other classes carry
what the Controller sent.

A refusal for which the Controller has no class here raises
`ControllerRefusalError`. Its `reason` is the reason at the end of its message,
or the kind of its trailer when the message ends with none. The errors of the
other calls of the SDK come as
they do there: for example `AuthenticationRequiredError` when a Nest session
is needed and none was accepted, `RemoteAccessDeniedError` when you may not
do what you asked, and `RpcTimeoutError` or `ConnectionError` when the
Controller does not answer.

[[autodoc]] errors.FileSetError

[[autodoc]] errors.FileSetNotFoundError

[[autodoc]] errors.FileSetStateError

[[autodoc]] errors.FileSetLimitError

[[autodoc]] errors.FileSetHashError

[[autodoc]] errors.FileSetFilesError

[[autodoc]] errors.FileSetBusyError

[[autodoc]] errors.FileSetUnavailableError

[[autodoc]] errors.FileSetUnknownError

### Errors made on your machine

[`nest.send_files()`](client#send-a-folder) also raises errors made on your
machine, before or while the files are sent. Each names the file or the folder
by its path, and none holds a link to the file store.

[[autodoc]] errors.InvalidManifestError

[[autodoc]] errors.FileChangedError

[[autodoc]] errors.FileTransferError

The SDK waits until a file is two seconds old before it hashes it, so that a
rewrite inside the second of its last change is seen on a file system that
keeps whole seconds. Two changes are not seen by that wait: a write made
through a memory mapping, which moves no time of the file, and a write from
another NFS client hidden by the attributes this machine has cached. For
both, the SHA-256 signed for each file on its upload is the second line of
defence: the file store refuses bytes of another hash.

`FileSetBusyError` ends a send in a second case: when the file store refused
the link of a file three times. Its message then names the file and its place
in the file set, and no kind is given (`reason` and `status` are `None`).

A third case ends a send when three rounds in a row over one page stored no
file of it and no refusal of a link counted in them. A round asks for new
links for the files of the page that still wait and sends their files with
them. So a page is not asked for its links without end when its links run
out before their files are sent, or the file store refuses them. The message
names the page and says why
([the example is with `nest.send_files()`](client#send-a-folder)), and no kind
is given there either.
