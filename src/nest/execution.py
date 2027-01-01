"""
Detached executions in the SDK (C03): [`remote.RemoteFunction.submit`] and the
[`execution.Execution`] handle it returns.

```python
>>> import nest
>>> @nest.remote(gpu=1)
... def compute(x):
...     return x * 2
>>> jobs = [compute.submit(i) for i in range(3)]   # doctest: +SKIP
>>> [job.result() for job in jobs]                 # doctest: +SKIP
[0, 2, 4]
```

`submit()` returns once the Controller has durably accepted the call (registered,
authorized and admitted, with its reservation); it does not wait for the
environment build, staging or Slurm. Independent submissions are independent
executions: nothing orders them, and whether they run at the same time is up to
Slurm. `.remote()` stays blocking.

Every submission carries a fresh idempotency key, and the SDK retries the
submission only when the Controller could not be reached or did not reply, with
the same key: the Controller answers a repeat with the same execution, so a lost
reply never runs the call twice. An execution handle is just its ID: it survives
the client process, and [`execution.Execution.attach`] rebuilds one from an ID.

States are the Controller's, from its per-attempt records: `PREPARING`, `QUEUED`,
`RUNNING`, `SUCCEEDED`, `FAILED`, `CANCELLED` and `UNKNOWN`. `UNKNOWN` means
`sbatch` may have run but no Slurm job ID arrived; Nest never resubmits such an
execution, and an operator reconciles it.
"""

from __future__ import annotations

import dataclasses
import re
import sys
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import grpc

from . import interconnect
from ._logging import get_logger, operation, request_context, strip_sgr
from .client import (
    ControllerFeatures,
    _attach_execution_id,
    _channel,
    _controller_error,
    _decode_remote_result,
    _execution_id_from,
    _may_have_arrived,
    _session,
    build_request,
    call_metadata,
    choose_gpu_type,
    choose_partition,
    require_request_features,
    warn_no_compute_network,
)
from .compute_network import offline_in
from .config import ClientConfig, load_client_config
from .errors import (
    IDEMPOTENCY_METADATA,
    ExecutionCancelledError,
    ExecutionFailedError,
    ExecutionOutcomeUnknownError,
    RemoteAccessDeniedError,
    SubmissionNotAcknowledgedError,
    UnsupportedFeatureError,
    check_executions_hint,
    failed_rpc,
    rpc_context,
    unsupported_features,
)
from .execution_search import (
    GPU_ENVIRONMENT_CAPABILITY,
    environment_digest_filter,
    gpu_type_filter,
)
from .gpu_type_selection import GpuTypeChoice
from .outcome import MAX_RANK
from .package_status import valid_names, warn_rebuild
from .partition_selection import PartitionChoice
from .polling import Pacer, is_rate_limited
from .progress import run_url
from .project_selection import ProjectChoice, forget_refused, select_project
from .proto import execution_pb2, execution_pb2_grpc

logger = get_logger(__name__)

__all__ = [
    "CancelOutcome",
    "Execution",
    "ExecutionLog",
    "ExecutionStatus",
    "PackageDownload",
    "RebuildNotice",
    "submit_call",
    "submit_remote",
]

DEFAULT_LOG_BYTES = 64 * 1024
"""Bytes [`execution.Execution.logs`] returns by default."""

MAX_LOG_BYTES = 1024 * 1024
"""Most bytes one [`execution.Execution.logs`] call returns."""

TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})
"""States after which nothing changes."""

SUBMIT_TIMEOUT = 120.0
"""Most seconds one `SubmitExecution` call may take; it only admits the call."""

STATUS_TIMEOUT = 60.0
"""Seconds one status, result or cancellation call may take."""

SUBMIT_RETRIES = 3
"""How many more times a submission is sent, with its key, when no reply arrived."""

_RETRYABLE = frozenset({grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED})


NO_MESSAGE_SHOWN = (
    "no message shown: none was recorded, or it is visible only to the submitter and Project admins"
)
"""
Said in place of an empty `error_message`. The wire carries no flag for "withheld"
(#338), and a failure such as a Slurm timeout has no message at all, so the note
covers both without claiming either.
"""


def error_text(kind: str | None, message: str | None) -> str:
    """`kind: message`, or the kind with a note when the message is empty."""
    kind = kind or "unknown_error"
    return f"{kind}: {message}" if message else f"{kind} ({NO_MESSAGE_SHOWN})"


@dataclass(frozen=True)
class PackageDownload:
    """
    How far a run's package download is, on a Platform whose compute nodes have no
    network.

    Attributes:
        phase (`str`): `waiting` (for a check of the lock or a free download),
            `downloading` or `checking` (the downloaded files' hashes).
        files (`int | None`): How many files the run's `uv.lock` needs; `None`
            until the wheels are chosen.
        files_done (`int`): How many files are in the store or downloaded.
        bytes (`int | None`): The files' total size; `None` when `uv.lock` does not
            give every file's size, or until the wheels are chosen.
        bytes_done (`int`): How many bytes are done.
    """

    phase: str
    files: int | None
    files_done: int
    bytes: int | None
    bytes_done: int

    @classmethod
    def from_proto(cls, download: execution_pb2.PackageDownload) -> PackageDownload:
        return cls(
            phase=download.phase,
            files=download.files if download.HasField("files") else None,
            files_done=download.files_done,
            bytes=download.bytes if download.HasField("bytes") else None,
            bytes_done=download.bytes_done,
        )

    def to_proto(self) -> execution_pb2.PackageDownload:
        message = execution_pb2.PackageDownload(
            phase=self.phase, files_done=self.files_done, bytes_done=self.bytes_done
        )
        if self.files is not None:
            message.files = self.files
        if self.bytes is not None:
            message.bytes = self.bytes
        return message


@dataclass(frozen=True)
class RebuildNotice:
    """
    A run whose environment works, but could not be rebuilt on this Platform: the
    packages that have no wheel this Platform could install again.

    Attributes:
        environment_id (`str`): The environment's cache key.
        packages (`int`): How many packages, by distinct name, have no wheel this
            Platform could install again.
        names (`tuple[str, ...]`): Their normalized names, sorted; empty for a
            caller who may not read the run's output (`artifact.read_sensitive`).
    """

    environment_id: str
    packages: int
    names: tuple[str, ...]

    @classmethod
    def from_proto(cls, notice: execution_pb2.RebuildNotice) -> RebuildNotice:
        return cls(
            environment_id=notice.environment_id,
            packages=notice.packages,
            names=tuple(valid_names(notice.names)),
        )

    def to_proto(self) -> execution_pb2.RebuildNotice:
        return execution_pb2.RebuildNotice(
            environment_id=self.environment_id, packages=self.packages, names=self.names
        )


@dataclass(frozen=True)
class ExecutionStatus:
    """
    An execution as the Controller reported it.

    Attributes:
        execution_id (`str`): The stable Nest execution ID.
        state (`str`): `PREPARING`, `QUEUED`, `RUNNING`, `SUCCEEDED`, `FAILED`,
            `CANCELLED` or `UNKNOWN`.
        acknowledgement (`str`): `ACCEPTED` (Nest durably accepted it; no Slurm job
            yet), `CONFIRMED` (Slurm accepted it) or `UNKNOWN`.
        attempt (`int`): The attempt number, `0` before the first.
        slurm_job_id (`int | None`): The Slurm job ID on `platform`.
        slurm_state (`str | None`): The last Slurm state recorded.
        platform (`str | None`): The HPC Platform it runs on.
        error_kind, error_message (`str | None`): Why it failed, if it did.
        cancel_requested (`bool`): Whether a cancellation was requested.
        evidence (`str`): `current` (just observed from Slurm), `recorded`,
            `unavailable` (Slurm could not be asked now), or
            `user_session_required` / `other_platform` (this Controller may not ask).
        terminal (`bool`): Whether the state can no longer change.
        exit_code (`int | None`): The Slurm job's exit status once it is final, as
            Slurm accounting reports it (`ExitCode`); `None` while unknown. A
            function that raised normally still exits 0: see `outcome`.
        exit_signal (`int | None`): The signal that ended the job (`0` for none),
            known together with `exit_code`.
        outcome (`str | None`): `returned` or `raised`, from the worker's outcome
            record; `None` when unknown.
        build_log_tail (`str | None`): When the call's environment build failed,
            the sanitized last lines of its log, without colour sequences (the
            Console shows them in colour), for a caller who may read the
            execution's output; `None` otherwise.
        interconnect (`dict | None`): The latest attempt's validated interconnect
            preflight report (`status`, constant `reason`, `node_count`,
            `recorded_at` and per-node GPU, ECC/XID, NVLink, peermem, RDMA,
            library and `NCCL_*` details), or `None` when the attempt has none
            (an older worker or attempt, or a Controller that predates it).
        package_download ([`execution.PackageDownload`] | None): How far the
            packages of a `PREPARING` execution are; `None` otherwise, or from a
            Controller that does not report it.
        rebuild_notice ([`execution.RebuildNotice`] | None): That the run's
            environment works but can't be rebuilt on this Platform; `None` when
            there is no notice, or from a Controller that does not report it.
    """

    execution_id: str
    state: str
    acknowledgement: str
    attempt: int = 0
    slurm_job_id: int | None = None
    slurm_state: str | None = None
    platform: str | None = None
    error_kind: str | None = None
    error_message: str | None = None
    cancel_requested: bool = False
    evidence: str = "recorded"
    terminal: bool = False
    exit_code: int | None = None
    exit_signal: int | None = None
    outcome: str | None = None
    build_log_tail: str | None = None
    interconnect: dict[str, Any] | None = None
    package_download: PackageDownload | None = None
    rebuild_notice: RebuildNotice | None = None

    @property
    def succeeded(self) -> bool:
        """Whether the execution finished and its function returned (`SUCCEEDED`)."""
        return self.state == "SUCCEEDED"

    def as_dict(self) -> dict[str, Any]:
        """The status as a JSON-ready dictionary, as `nest execution status --json` prints it."""
        return {**dataclasses.asdict(self), "succeeded": self.succeeded}

    @classmethod
    def from_proto(cls, status: execution_pb2.ExecutionStatus) -> ExecutionStatus:
        known = status.exit_code_known
        return cls(
            execution_id=status.execution_id,
            state=status.state,
            acknowledgement=status.acknowledgement,
            attempt=status.attempt,
            slurm_job_id=status.slurm_job_id or None,
            slurm_state=status.slurm_state or None,
            platform=status.platform or None,
            error_kind=status.error_kind or None,
            error_message=status.error_message or None,
            cancel_requested=status.cancel_requested,
            evidence=status.evidence or "recorded",
            terminal=status.terminal,
            exit_code=status.exit_code if known else None,
            exit_signal=status.exit_signal if known else None,
            outcome=status.outcome or None,
            build_log_tail=strip_sgr(status.environment_build.log_tail) or None,
            interconnect=(
                _interconnect_from_proto(status.interconnect)
                if status.HasField("interconnect")
                else None
            ),
            package_download=PackageDownload.from_proto(status.package_download)
            if status.HasField("package_download")
            else None,
            rebuild_notice=RebuildNotice.from_proto(status.rebuild_notice)
            if status.HasField("rebuild_notice")
            else None,
        )


def _interconnect_node_from_proto(
    node: execution_pb2.ExecutionInterconnectNode,
) -> dict[str, Any]:
    gpu = node.gpu
    ecc = node.ecc
    xid = node.xid
    nvlink = node.nvlink
    peermem = node.peermem
    libraries: dict[str, Any] = {}
    for library in node.libraries:
        entry: dict[str, Any] = {"loaded": library.loaded}
        if library.version:
            entry["version"] = library.version
        if library.name == "libibverbs.so.1" or library.providers:
            entry["providers"] = [str(provider) for provider in library.providers]
        libraries[library.name] = entry
    return {
        "node": node.node,
        "status": node.status,
        "reason": node.reason,
        "reason_code": node.reason_code or None,
        "started_at": node.started_at or None,
        "finished_at": node.finished_at or None,
        "devices": [str(device) for device in node.devices],
        "hcas": [
            {
                "name": hca.name,
                "ports": [
                    {
                        "port": port.port,
                        "state": port.state,
                        "link_layer": port.link_layer,
                        "rate": port.rate,
                    }
                    for port in hca.ports
                ],
            }
            for hca in node.hcas
        ],
        "verbs": {
            "loaded": node.verbs_loaded,
            "devices": [str(device) for device in node.verbs_devices],
        },
        "node_gpus": node.node_gpus if node.HasField("node_gpus") else None,
        "gpu": {
            "requested": gpu.requested if gpu.HasField("requested") else None,
            "visible": [str(visible) for visible in gpu.visible],
            "expected": gpu.expected if gpu.HasField("expected") else None,
            "count": gpu.count if gpu.HasField("count") else None,
            "driver": gpu.driver or None,
            "cuda": gpu.cuda or None,
            "models": [str(model) for model in gpu.models],
            "names": [str(name) for name in gpu.names],
        },
        "ecc": {
            "readable": ecc.readable,
            "uncorrected": ecc.uncorrected if ecc.HasField("uncorrected") else None,
            "corrected": ecc.corrected if ecc.HasField("corrected") else None,
        },
        "xid": {
            "readable": xid.readable,
            "errors": xid.errors if xid.HasField("errors") else None,
            "codes": [int(code) for code in xid.codes],
        },
        "nvlink": {
            "readable": nvlink.readable,
            "links": nvlink.links if nvlink.HasField("links") else None,
            "active": nvlink.active if nvlink.HasField("active") else None,
        },
        "peermem": {
            "readable": peermem.readable,
            "loaded": peermem.loaded if peermem.HasField("loaded") else None,
        },
        "checks": {str(key): str(value) for key, value in node.checks.items()},
        "libraries": libraries,
        "nccl_env": [str(name) for name in node.nccl_env],
    }


def _interconnect_from_proto(message: execution_pb2.ExecutionInterconnect) -> dict[str, Any]:
    """The normalized report shape an `ExecutionStatus.interconnect` carries."""
    raw = {
        "status": message.status,
        "reason": message.reason,
        "reason_code": message.reason_code or None,
        "mode": message.mode or None,
        "node_count": message.node_count,
        "recorded_at": message.recorded_at,
        "started_at": message.started_at or None,
        "finished_at": message.finished_at or None,
        "platform_id": message.platform_id or None,
        "slurm_job_id": message.slurm_job_id or None,
        "image_sha256": message.image_sha256 or None,
        "nodes": [_interconnect_node_from_proto(node) for node in message.nodes],
        "dropped_values": message.dropped_values,
    }
    return interconnect.normalize_stored_report(raw)


@dataclass(frozen=True)
class ExecutionLog:
    """
    A part of one of an execution's logs, from [`execution.Execution.logs`].

    The `output` stream is what the function wrote to stdout and stderr (one rank
    of a distributed call); the `worker` stream is the whole worker job log, with
    the platform's own lines and all ranks together. The bytes are as written;
    Nest neither redacts nor adds anything.

    Attributes:
        execution_id (`str`): The execution.
        exists (`bool`): `False` when there is no log: no Slurm job yet, or its
            output file does not exist (yet, or any more).
        data (`bytes`): The bytes read.
        offset (`int`): Where `data` starts in the log.
        next_offset (`int`): Where to read next to follow the log
            (`offset + len(data)`).
        size (`int`): The log's size when it was read.
        slurm_job_id (`int | None`): The job whose log this is.
        state (`str`): The execution's state, refreshed before the log was read.
        terminal (`bool`): Whether the execution is final: once `next_offset`
            reaches `size`, no more output follows.
        stream (`str`): `output` or `worker`; `legacy` from a Controller that
            predates separate logs, whose only log is the worker job log.
        source (`str`): Where `data` came from: `cluster`; `archive`, the run
            archive's copy once the cluster file is gone; or `excerpt`, the masked
            head and tail the database keeps, which leaves out the middle of a long
            log. `cluster` from a Controller that predates the archive.
    """

    execution_id: str
    exists: bool
    data: bytes = b""
    offset: int = 0
    next_offset: int = 0
    size: int = 0
    slurm_job_id: int | None = None
    state: str = ""
    terminal: bool = False
    stream: str = "output"
    source: str = "cluster"

    @property
    def text(self) -> str:
        """`data` decoded as UTF-8, with undecodable bytes replaced."""
        return self.data.decode(errors="replace")

    @property
    def complete(self) -> bool:
        """
        Whether to stop following: read to the end of a final execution's log, or
        of one whose state is `UNKNOWN`.

        `UNKNOWN` stops following as it stops [`execution.Execution.wait`]: Nest
        can no longer tell whether more output will come, so a follower does not
        poll forever. Check `state` to tell the two apart.
        """
        stopped = self.terminal or self.state == "UNKNOWN"
        return stopped and (not self.exists or self.next_offset >= self.size)

    @classmethod
    def from_proto(cls, log: execution_pb2.ExecutionLog) -> ExecutionLog:
        return cls(
            execution_id=log.execution_id,
            exists=log.exists,
            data=log.data,
            offset=log.offset,
            next_offset=log.next_offset,
            size=log.size,
            slurm_job_id=log.slurm_job_id or None,
            state=log.state,
            terminal=log.terminal,
            # An older Controller sends no stream: its only log is the worker job log.
            stream=log.stream or "legacy",
            source=log.source or "cluster",
        )


@dataclass(frozen=True)
class CancelOutcome:
    """
    What [`execution.Execution.cancel`] achieved.

    Attributes:
        outcome (`str`): `CANCELLED` (before any `sbatch`; no Slurm job exists),
            `CANCEL_REQUESTED` (`scancel` sent or pending; the execution is
            cancelled only once Slurm reports it, and a job that finished first
            keeps its own final state) or `ALREADY_FINAL`.
        signalled (`bool`): Whether `scancel` was sent during this call.
        status ([`execution.ExecutionStatus`]): The execution right after.
    """

    outcome: str
    signalled: bool
    status: ExecutionStatus


def _connected[T](
    config: ClientConfig,
    call: Callable[[Any, Any], T],
    *,
    project: Callable[[], ProjectChoice | None] = lambda: None,
    project_id: str | None = None,
    accepted: Callable[[], str | None] = lambda: None,
    submits: bool = False,
) -> T:
    """
    Runs `call(stub, session)` on a fresh channel, signing in once on a terminal
    when the Controller requires a session and none is stored (nothing ran then),
    and turns RPC errors into the SDK's typed exceptions. `submits` says whether
    the call can start work; only then does a refusal say "Nothing was run.".
    """
    session = _session(config, interactive=False)
    try:
        with _channel(config) as channel:
            stub = execution_pb2_grpc.ExecutionServiceStub(channel)
            try:
                return call(stub, session)
            except grpc.RpcError as exc:
                if not (
                    cast(grpc.Call, exc).code() == grpc.StatusCode.UNAUTHENTICATED
                    and session is None
                    and config.auth_url is not None
                    and sys.stdin.isatty()
                ):
                    raise
                session = _session(config, interactive=True)
                return call(stub, session)
    except grpc.RpcError as exc:
        chosen = project()
        sent_to = project_id or (chosen.project_id if chosen is not None else None)
        execution_id = accepted()
        error = _controller_error(
            exc,
            config.address,
            STATUS_TIMEOUT,
            auth_url=config.auth_url,
            hosted=config.profile == "hosted",
            tls=config.tls,
            submits=submits,
            project_id=sent_to,
            execution_id=execution_id,
            execution_url=run_url(config.auth_url, sent_to, execution_id)
            if execution_id is not None
            else None,
        )
        if error is None:
            raise
        if (
            isinstance(error, RemoteAccessDeniedError)
            and chosen is not None
            and chosen.source != "NEST_PROJECT_ID"
        ):
            # A refused saved choice is forgotten, as `.remote()` does.
            forget_refused(config, session.user_id if session is not None else None, chosen)
        raise error from exc


def check_idempotency_key(key: str) -> str:
    """Validates a caller-chosen idempotency key: 1 to 200 printable ASCII characters."""
    if not isinstance(key, str) or not re.fullmatch(r"[\x21-\x7e]{1,200}", key):
        raise ValueError("An idempotency key is 1 to 200 printable ASCII characters")
    return key


def submit_remote(
    func: Callable, resources: Any, project: Path | None, *args: Any, **kwargs: Any
) -> Execution:
    """
    Serializes a function call and submits it as a detached execution, under a new
    idempotency key. Every keyword argument reaches `func`; see
    [`execution.submit_call`] for a caller-chosen key.
    """
    return submit_call(func, resources, project, args, kwargs)


def submit_call(
    func: Callable,
    resources: Any,
    project: Path | None,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    idempotency_key: str | None = None,
) -> Execution:
    """
    Serializes `func(*args, **kwargs)` and submits it as a detached execution.
    `args` and `kwargs` are passed as containers, so no argument of `func` can
    collide with this function's own parameters (such as `idempotency_key`).

    Connection, session and Project selection follow
    [`client.execute_remote`]. The submission is sent with a new idempotency key
    and resent with the same key (at most `SUBMIT_RETRIES` more times) only when
    the Controller was unreachable or did not reply in time, so it is accepted at
    most once.

    Returns:
        [`execution.Execution`]: The handle of the accepted execution.

    Raises:
        `OSError`: If project environment files cannot be read.
        [`errors.PythonVersionMismatchError`]: If the project's `requires-python`
            excludes this client's Python minor version. Nothing was sent.
        [`source.SourcePackagingError`]: If the source project cannot be packaged,
            or its `uv.lock` installs local packages an environment build cannot
            install. Nothing was sent.
        `ConnectionError`: If the Controller stays unreachable.
        [`errors.AuthenticationRequiredError`], [`errors.RemoteAccessDeniedError`],
            [`errors.ProjectSelectionError`]: As for `.remote()`.
        [`errors.UnsupportedFeatureError`]: If the call sets `nodes`, `time`, `memory`
            or `job_name`, a partition or a GPU type (its own, from the environment
            or saved), or carries source, and the Controller does not honor it (see
            [`client.ControllerFeatures`]); a [`errors.DistributedUnsupportedError`]
            for `nodes`. Nothing was submitted, and the call is never sent without
            that argument.
        `grpc.RpcError`: If the Controller refused the submission otherwise, such
            as an admission limit (`RESOURCE_EXHAUSTED`).
    """
    with request_context(), operation(logger, "Detached submission"):
        request = build_request(func, resources, project, args, kwargs)
        payload = request.payload
        config = load_client_config()
        key = (
            check_idempotency_key(idempotency_key)
            if idempotency_key is not None
            else f"nest-submit-{uuid.uuid4().hex}"
        )
        logger.info(
            "Submitting detached execution address=%s key=%s gpu=%s cpu=%s nodes=%s time=%s "
            "memory=%s partition=%s job_name=%s payload_bytes=%s",
            config.address,
            key,
            resources.gpu,
            resources.cpu,
            resources.nodes,
            request.time or None,
            request.memory or None,
            request.partition or None,
            request.job_name or None,
            len(payload),
        )
        return _send_submission(config, request, key)


_UNPINNED = object()
"""No send has gone out yet, so no Nest User is pinned to the submission."""


class _RecoveryIdentityError(Exception):
    """A recovery would be sent as another Nest User than the original submission."""


def _send_submission(
    config: ClientConfig,
    request: execution_pb2.ExecuteRequest,
    key: str,
    project_id: str | None = None,
    *,
    ambiguous: bool = False,
    owner: Any = _UNPINNED,
    execution_id: str | None = None,
) -> Execution:
    """
    Sends one detached submission under `key`, resending the identical request
    (same bytes, so the same request digest) while no reply arrives.

    The Controller scopes an idempotency key to its Project and its submitting
    Nest User. The first send whose outcome is ambiguous pins both: every later send of this submission,
    including a `recover()`, goes to the same Project and only as the same User
    (a refreshed token of the same session is fine), so a recovery can never
    start a second execution under another User.

    Raises:
        [`errors.SubmissionNotAcknowledgedError`]: If no reply arrived after every
            resend; its `recover()` sends this same request under the same key
            again, which the Controller answers with the accepted execution,
            continues if it was never admitted, or accepts if it never arrived.
    """
    # Once any send may have been accepted, the outcome stays uncertain until a
    # reply arrives: a later refusal (a rate limit, an auth or policy error) does
    # not disprove the earlier acceptance, so the key is never dropped.
    unacknowledged = ambiguous
    pinned = owner
    # The ID of this key's execution, once any send's failure carried it.
    accepted_id = execution_id
    timeout = min(config.rpc_timeout, SUBMIT_TIMEOUT)
    choice: ProjectChoice | None = None
    partition: PartitionChoice | None = None
    gpu_type: GpuTypeChoice | None = None
    # The call's own partition and GPU type. A resend after a send that may have
    # been accepted (`ambiguous`, as `recover()` sends) keeps the request exactly
    # as it went out, both included, so its digest never changes under the same key.
    explicit_partition = request.partition
    explicit_gpu_type = request.gpu_type
    features = ControllerFeatures(config.address)  # this send's one channel

    def submit(stub, session) -> execution_pb2.ExecutionStatus:
        nonlocal choice, unacknowledged, pinned, partition, gpu_type, accepted_id
        token = session.access_token if session is not None else None
        user_id = session.user_id if session is not None else None
        if pinned is not _UNPINNED and user_id != pinned:
            raise _RecoveryIdentityError(
                f"the signed-in Nest User ({user_id or 'none'}) is not the one that sent "
                f"the submission ({pinned or 'none'}); nothing was sent"
            )
        project = project_id
        if project is None:
            if choice is None:
                with _channel(config) as channel:
                    choice = select_project(config, channel, token, user_id)
            project = choice.project_id if choice is not None else None
        plain = call_metadata(config, token, project)
        if not unacknowledged:
            # Nothing may have been accepted yet, so the partition and GPU type can
            # still be chosen (again, after signing in); afterwards they are fixed.
            partition = choose_partition(
                config, request, explicit_partition, user_id, features, stub, plain
            )
            gpu_type = choose_gpu_type(
                config, request, explicit_gpu_type, user_id, features, stub, plain
            )
        # Never send a field an older Controller would drop: check it honors them,
        # before anything is sent.
        require_request_features(
            features, stub, request, partition, metadata=plain, gpu_choice=gpu_type
        )
        metadata = (*call_metadata(config, token, project), (IDEMPOTENCY_METADATA, key))
        # A distributed call goes only through SubmitDistributed: a
        # Controller that predates it answers UNIMPLEMENTED, where SubmitExecution
        # would drop `nodes`.
        distributed = request.nodes > 0
        send = stub.SubmitDistributed if distributed else stub.SubmitExecution
        for retry in range(SUBMIT_RETRIES + 1):
            try:
                with rpc_context("the submission", timeout, submits=True):
                    reply, call = send.with_call(request, timeout=timeout, metadata=metadata)
                # The Platform has no compute network: say so once (#435).
                if offline_in(call.trailing_metadata()):
                    warn_no_compute_network(config.address)
                return reply
            except grpc.RpcError as exc:
                call = cast(grpc.Call, exc)
                code = call.code()
                received = _execution_id_from(call.initial_metadata()) or _execution_id_from(
                    call.trailing_metadata()
                )
                accepted_id = received or accepted_id
                if distributed and code == grpc.StatusCode.UNIMPLEMENTED:
                    raise unsupported_features(
                        config.address,
                        ("distributed",),
                        "it answered SubmitDistributed with UNIMPLEMENTED",
                    ) from exc
                # An ID with a transport status means it was accepted but not
                # acknowledged, whatever the code: keep the key's recovery.
                uncertain = code in _RETRYABLE or (received is not None and _may_have_arrived(call))
                if uncertain and pinned is _UNPINNED:
                    # This send may have been accepted for this User: pin them.
                    pinned = user_id
                unacknowledged = unacknowledged or uncertain
                if code not in _RETRYABLE or retry == SUBMIT_RETRIES:
                    raise
                delay = min(2.0**retry, 10.0)
                logger.warning(
                    "Submission not acknowledged status=%s key=%s; resending the same "
                    "idempotent request in %gs",
                    code.name,
                    key,
                    delay,
                )
                try:
                    time.sleep(delay)
                except KeyboardInterrupt as interrupt:
                    # Interrupted after a send that may have been accepted: keep the
                    # key, so the call can still be found instead of resubmitted.
                    interrupt.add_note(
                        f"Nest: a detached submission may have been accepted; recover it "
                        f"with nest.Execution.find({key!r}) in Project {project}, as the "
                        "same Nest User, never by submitting under a new key."
                    )
                    _attach_execution_id(interrupt, accepted_id)
                    raise
        raise AssertionError("unreachable")

    with request_context():
        try:
            status = ExecutionStatus.from_proto(
                _connected(
                    config,
                    submit,
                    project=lambda: choice,
                    project_id=project_id,
                    accepted=lambda: accepted_id,
                    submits=True,
                )
            )
        except Exception as exc:
            if not unacknowledged:
                failed = failed_rpc(exc)
                if accepted_id is not None:
                    _attach_execution_id(exc, accepted_id)
                elif (
                    failed is not None
                    and failed.submits
                    and _may_have_arrived(cast(grpc.Call, exc))
                ):
                    exc.add_note(
                        "Nest: no execution ID was received, so the Controller may or may not "
                        "have received this submission. "
                        + check_executions_hint(choice.project_id if choice else project_id)
                    )
                raise
            sent_to = project_id or (choice.project_id if choice is not None else None)
            sent_as = pinned
            if isinstance(exc, _RecoveryIdentityError):
                reason = f"Recovery refused: {exc}. Sign in as the original Nest User and"
            elif accepted_id is not None:
                reason = (
                    f"The Controller had accepted this submission as execution {accepted_id} "
                    f"(check `nest execution status {accepted_id}`) but did not acknowledge it "
                    f"(last error: {exc}). Call this error's recover() (it resends the same "
                    "request under the same key), or"
                )
            else:
                reason = (
                    "The Controller did not acknowledge the submission, and an earlier "
                    f"send may have been accepted (last error: {exc}). Call this error's "
                    "recover() (it resends the same request under the same key), or"
                )
            unconfirmed = SubmissionNotAcknowledgedError(
                f"{reason} call recover() again, or use "
                f"nest.Execution.find({key!r}, project_id={sent_to!r}) on the same "
                "Controller as the same Nest User; never submit again under a new key.",
                idempotency_key=key,
                project_id=sent_to,
                recover=lambda: _send_submission(
                    config,
                    request,
                    key,
                    sent_to,
                    ambiguous=True,
                    owner=sent_as,
                    execution_id=accepted_id,
                ),
            )
            _attach_execution_id(unconfirmed, accepted_id)
            raise unconfirmed from exc
    logger.info(
        "Detached execution accepted execution_id=%s state=%s acknowledgement=%s",
        status.execution_id,
        status.state,
        status.acknowledgement,
    )
    return Execution(status.execution_id, _last=status)


def _listing_time(value: datetime | str, argument: str) -> str:
    """A `list_executions` time bound, as the request carries it: RFC 3339."""
    if isinstance(value, str):
        return value
    if not isinstance(value, datetime):
        raise TypeError(f"{argument} must be a datetime or an RFC 3339 string")
    # A datetime without a time zone is local time; the Controller needs the offset.
    aware = value if value.tzinfo is not None else value.astimezone()
    return aware.isoformat()


def _search_text(value: str, argument: str) -> str:
    """
    `value` as a `list_executions` search filter takes it: empty is no filter, and
    one that is only blanks is refused, as the Controller would read it as none.
    """
    if not isinstance(value, str):
        raise TypeError(f"{argument} must be a string")
    if value and not value.strip():
        raise ValueError(f"{argument} must not be only blanks: pass an empty string for no filter")
    return value


def list_executions(
    limit: int = 0,
    page_token: str = "",
    *,
    states: Collection[str] = (),
    created_after: datetime | str | None = None,
    created_before: datetime | str | None = None,
    query: str = "",
    slurm_job_id: int | None = None,
    name: str = "",
    partition: str = "",
    submitter: str = "",
    gpu_type: str = "",
    environment_digest: str = "",
) -> execution_pb2.ListExecutionsResponse:
    """
    The newest executions of the selected Project on the Controller's Platform, as
    the registry records them (`ListExecutions`): how to find a call whose
    execution ID never arrived, or the runs that match what is known about them.

    Args:
        limit (`int`): Most executions to return; `0` is the Controller's default.
        page_token (`str`): An earlier response's `next_page_token`, read with the
            same filters as that listing.
        states (`Collection[str]`): Only executions in these states, as
            [`detached.STATES`][nest.detached.STATES] names them (`PREPARING`,
            `QUEUED`, `RUNNING`, `SUCCEEDED`, `FAILED`, `CANCELLED`, `UNKNOWN`);
            empty lists every state.
        created_after, created_before (`datetime | str | None`): Only executions
            created after, or before, this time, which is when Nest accepted the
            run. A `str` is sent as written, so it must be RFC 3339 with an
            offset, such as `"2026-03-01T00:00:00+01:00"`; the Controller refuses
            one without an offset. A `datetime` that carries a time zone is sent
            with its offset; one that does not is local time.
        query (`str`): Only runs matching this free text: all digits, a Slurm job
            ID; 8 or more hexadecimal characters, the start of an Execution ID;
            otherwise part of the function's or the Slurm job's name. Matches by
            job ID or Execution ID come first. Empty is no filter.
        slurm_job_id (`int | None`): Only runs with an attempt that had this
            Slurm job ID on this Platform.
        name (`str`): Only runs whose latest attempt's function or Slurm job
            name contains this text, ignoring case.
        partition (`str`): Only runs whose latest attempt is on this Slurm
            partition.
        submitter (`str`): Only runs submitted by the User with this ID, which
            `GetExecution` or an `ExecutionSummary` gives as `owner_user_id`;
            `"me"` is the signed-in User. It needs a User session: there is no
            "me" to a Controller used without signing in.
        gpu_type (`str`): Only runs whose latest attempt recorded this resolved
            logical GPU type (a lowercase name of letters, digits, `_`, `.` or
            `-`, at most 32 characters), else whose requested GPU type is this
            for a run from before types were resolved; as the run's resources
            show it, never measured hardware or a partition name. A run with
            none recorded matches no value. Empty is no filter.
        environment_digest (`str`): Only runs whose latest attempt recorded
            exactly this canonical environment digest (`sha256:` and 64
            lowercase hexadecimal characters). A run with none recorded matches
            no value. Empty is no filter.

    A search filter (`query`, `slurm_job_id`, `name`, `partition`, `submitter`) is
    sent only to a Controller that lists `execution_search` in `GetCapabilities`,
    on the connection of the listing, and `gpu_type` or `environment_digest` only
    to one that also lists `execution_search_gpu_environment` (#609): an older
    one would ignore the filter it does not know and answer with every run. A
    listing that uses none makes no `GetCapabilities` call. `gpu_type` and
    `environment_digest` are validated before anything is sent.

    Raises:
        ValueError: A filter is only blanks, `slurm_job_id` is not between 1 and
            2**63 - 1, `gpu_type` is not a GPU type name, `environment_digest` is
            not a canonical `sha256:` digest, or `submitter="me"` without a User
            session. Nothing is sent.
        TypeError: A filter or time bound is of another type than documented.
        UnsupportedFeatureError: A search filter was given and the Controller does
            not list `execution_search`, or `gpu_type` or `environment_digest`
            was given and it does not list `execution_search_gpu_environment`.
            Nothing was listed.
    """
    # Refused before anything is sent: the Controller would read each as no filter.
    filters = {
        argument: _search_text(value, argument)
        for argument, value in (
            ("query", query),
            ("name", name),
            ("partition", partition),
            ("submitter", submitter),
            ("gpu_type", gpu_type),
            ("environment_digest", environment_digest),
        )
    }
    # Refused before anything is sent: the Controller would refuse the shape too.
    gpu_type_filter(filters["gpu_type"])
    environment_digest_filter(filters["environment_digest"])
    if slurm_job_id is not None and not 1 <= slurm_job_id <= 2**63 - 1:
        raise ValueError(f"slurm_job_id must be between 1 and {2**63 - 1}, or None")
    bounds = {
        bound: None if value is None else _listing_time(value, bound)
        for bound, value in (("created_after", created_after), ("created_before", created_before))
    }
    config = load_client_config()
    choice: ProjectChoice | None = None
    features = ControllerFeatures(config.address)  # this listing's one channel

    def listing(stub, session):
        nonlocal choice
        token = session.access_token if session is not None else None
        user_id = session.user_id if session is not None else None
        who = filters["submitter"]
        if who == "me":
            # Resolved before anything is sent; an empty ID would be no filter.
            if not user_id:
                raise ValueError(
                    'submitter="me" needs a signed-in Nest User, and this listing has none; '
                    "name a User by its ID instead. Nothing was listed."
                )
            who = user_id
        searched = bool(
            filters["query"] or filters["name"] or filters["partition"] or who or slurm_job_id
        )
        recorded = bool(filters["gpu_type"] or filters["environment_digest"])
        with _channel(config) as channel:
            choice = select_project(config, channel, token, user_id, submits=False)
        project = choice.project_id if choice is not None else None
        metadata = call_metadata(config, token, project)
        if searched:
            # Never send a filter an older Controller would drop: check it honors them.
            features.require(stub, ("execution_search",), metadata=metadata, listed=True)
        if recorded:
            # A Controller from #491 lists execution_search but ignores fields 11
            # and 12: only the feature that names them honors the new filters.
            missing, reason = features.missing(
                stub, (GPU_ENVIRONMENT_CAPABILITY,), metadata=metadata
            )
            if missing:
                raise UnsupportedFeatureError(
                    f"Nest Controller at {config.address} does not support the recorded "
                    f"GPU type and environment digest filters: {reason}. gpu_type and "
                    f"environment_digest filters need a Nest Controller that lists "
                    f"{GPU_ENVIRONMENT_CAPABILITY}. Nothing was listed; ask the "
                    f"Controller's operator to upgrade it, or list without gpu_type or "
                    f"environment_digest.",
                    features=missing,
                )
        with rpc_context("the execution listing (ListExecutions)", STATUS_TIMEOUT):
            return stub.ListExecutions(
                execution_pb2.ListExecutionsRequest(
                    limit=limit,
                    page_token=page_token,
                    states=states,
                    created_after=bounds["created_after"] or "",
                    created_before=bounds["created_before"] or "",
                    slurm_job_id=slurm_job_id or 0,
                    query=filters["query"],
                    name=filters["name"],
                    partition=filters["partition"],
                    submitter=who,
                    gpu_type=filters["gpu_type"],
                    environment_digest=filters["environment_digest"],
                ),
                timeout=STATUS_TIMEOUT,
                metadata=metadata,
            )

    with request_context():
        return _connected(config, listing, project=lambda: choice)


class Execution:
    """
    The handle of a detached execution: its stable Nest execution ID.

    Every method asks the Controller; the handle holds no other state that
    matters, so it can be rebuilt anywhere with [`execution.Execution.attach`].
    Reading and cancelling need `run.read` and `run.cancel` (your own executions)
    in the execution's Project, as with any Run.
    """

    def __init__(self, execution_id: str, *, _last: ExecutionStatus | None = None):
        self.id = execution_id
        self._last = _last

    @classmethod
    def attach(cls, execution_id: str) -> Execution:
        """The handle of an existing execution, such as one submitted by another process."""
        if not (len(execution_id) == 32 and all(c in "0123456789abcdef" for c in execution_id)):
            raise ValueError("A Nest execution ID is 32 lowercase hexadecimal characters")
        return cls(execution_id)

    @classmethod
    def find(cls, idempotency_key: str, *, project_id: str | None = None) -> Execution | None:
        """
        The execution you submitted under `idempotency_key`, or `None` if the
        Controller has none it admitted. This is the primary recovery after a crash:
        it does not depend on the call's bytes. Only when it returns `None`, submit
        again under the same key ([`remote.RemoteFunction.submit_with_key`]); that
        works only if the call serializes to identical bytes, and an
        `idempotency_conflict` there does not mean nothing was accepted.

        Args:
            idempotency_key (`str`): The key it was submitted with, such as one
                passed to [`remote.RemoteFunction.submit_with_key`].
            project_id (`str`, *optional*): The Project it was submitted in;
                defaults to `NEST_PROJECT_ID`, else the Project selection.
        """
        check_idempotency_key(idempotency_key)
        config = load_client_config()

        def get(stub, session):
            token = session.access_token if session is not None else None
            chosen = project_id
            if chosen is None:
                with _channel(config) as channel:
                    choice = select_project(
                        config, channel, token, session.user_id if session else None, submits=False
                    )
                chosen = choice.project_id if choice is not None else None
            try:
                with rpc_context("the status read (GetExecution)", STATUS_TIMEOUT):
                    return stub.GetExecution(
                        execution_pb2.ExecutionRef(idempotency_key=idempotency_key),
                        timeout=STATUS_TIMEOUT,
                        metadata=call_metadata(config, token, chosen),
                    )
            except grpc.RpcError as exc:
                if cast(grpc.Call, exc).code() == grpc.StatusCode.NOT_FOUND:
                    return None
                raise

        with request_context():
            found = _connected(config, get)
        if found is None:
            return None
        status = ExecutionStatus.from_proto(found)
        return cls(status.execution_id, _last=status)

    def __repr__(self) -> str:
        state = self._last.state if self._last is not None else "?"
        return f"Execution({self.id!r}, last_state={state!r})"

    def _ref(self) -> execution_pb2.ExecutionRef:
        return execution_pb2.ExecutionRef(execution_id=self.id)

    def status(self) -> ExecutionStatus:
        """
        Asks the Controller for the execution's current state, including, once it
        is final, the job's `exit_code` and `exit_signal` and the function's
        `outcome`.
        """
        config = load_client_config()

        def get(stub, session):
            token = session.access_token if session is not None else None
            with rpc_context("the status read (GetExecution)", STATUS_TIMEOUT):
                return stub.GetExecution(
                    self._ref(), timeout=STATUS_TIMEOUT, metadata=call_metadata(config, token)
                )

        with request_context():
            status = _connected(config, get)
        self._last = ExecutionStatus.from_proto(status)
        if status.HasField("rebuild_notice"):
            warn_rebuild(status.rebuild_notice, self.id)
        return self._last

    def logs(
        self,
        tail: int = DEFAULT_LOG_BYTES,
        *,
        offset: int | None = None,
        stream: str = "output",
        rank: int | None = None,
    ) -> ExecutionLog:
        """
        Reads one of the execution's logs through the Controller: its last `tail`
        bytes, or, with `offset`, at most `tail` bytes from there. To follow a
        running execution, pass each answer's `next_offset` back as `offset` until
        [`execution.ExecutionLog.complete`].

        ```python
        print(job.logs().text)                        # the last 64 KiB of its output
        part = job.logs(offset=0)                     # from the start
        part = job.logs(offset=part.next_offset)      # what was written since
        ```

        `stream="output"` (the default) reads what the function wrote to stdout and
        stderr: rank 0's for a distributed call, or `rank`'s. A run whose worker
        predates separate output has none; the Controller refuses it
        (`FAILED_PRECONDITION`, `output_not_separated`). `stream="worker"` reads
        the whole worker job log, with the platform's own lines; only a Platform
        administrator may (`PERMISSION_DENIED`, `platform_admin_required`).

        Needs `run.read` in the execution's Project and, for the output, access to
        it, like `result()`; the worker log needs the Platform administrator role
        with any Project role instead. Every read is recorded in the Controller's
        audit log.

        Args:
            tail (`int`, *optional*, defaults to 64 KiB): Most bytes returned, 1 to
                1 MiB.
            offset (`int`, *optional*): Where to start reading; `None` reads the end.
            stream (`str`, *optional*, defaults to `"output"`): `output` or `worker`.
            rank (`int`, *optional*): The rank of a distributed call whose output to
                read; `None` reads rank 0's.

        Returns:
            [`execution.ExecutionLog`]: The bytes and where they lie in the log;
                `exists` is `False` when there is no log (yet).

        Raises:
            `ValueError`: If an argument is out of range.
        """
        if type(tail) is not int or not 1 <= tail <= MAX_LOG_BYTES:
            raise ValueError(f"tail must be between 1 and {MAX_LOG_BYTES} bytes")
        if offset is not None and (type(offset) is not int or offset < 0):
            raise ValueError("offset must be a non-negative integer")
        if stream not in ("output", "worker"):
            raise ValueError("stream must be 'output' or 'worker'")
        if rank is not None and (
            type(rank) is not int or not 0 <= rank <= MAX_RANK or stream != "output"
        ):
            raise ValueError(f"rank must be an integer from 0 to {MAX_RANK}, for the output stream")
        config = load_client_config()
        request = execution_pb2.ExecutionLogRequest(execution_id=self.id, limit=tail, stream=stream)
        if offset is not None:
            request.offset = offset
        if rank is not None:
            request.rank = rank

        def read(stub, session):
            token = session.access_token if session is not None else None
            with rpc_context("the log read (GetExecutionLog)", STATUS_TIMEOUT):
                return stub.GetExecutionLog(
                    request, timeout=STATUS_TIMEOUT, metadata=call_metadata(config, token)
                )

        with request_context():
            log = ExecutionLog.from_proto(_connected(config, read))
        if log.stream == "legacy" and (stream != "output" or rank is not None):
            # An older Controller ignored the request's stream and rank.
            raise RuntimeError(
                "This Controller predates separate logs: it has only the worker job log, "
                "so it cannot read a chosen stream or rank"
            )
        return log

    def wait(self, timeout: float | None = None, poll_interval: float = 5.0) -> ExecutionStatus:
        """
        Polls until the execution reaches a final state, or `UNKNOWN`.

        Each pause is jittered, so many executions watched together do not poll
        back to back. A `rate_limited` refusal from the Controller is retried with
        exponential, jittered backoff (never sooner than its `retry-after`) up to
        8 times in a row; after that, or for any other error, it is raised.

        Raises:
            `TimeoutError`: If `timeout` seconds pass first. Nothing is cancelled.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        interval = max(poll_interval, 0.1)
        pacer = Pacer()
        while True:
            try:
                status = self.status()
            except Exception as exc:
                pause = pacer.after_refusal(exc) if is_rate_limited(exc) else None
                if pause is None:
                    raise
                if deadline is not None and time.monotonic() + pause >= deadline:
                    raise TimeoutError(
                        f"Execution {self.id} could not be read within {timeout:g} seconds: "
                        "the Controller kept rate limiting the polls; it was not cancelled"
                    ) from exc
                time.sleep(pause)
                continue
            if status.terminal or status.state == "UNKNOWN":
                return status
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Execution {self.id} is still {status.state} after {timeout:g} seconds; "
                    "it was not cancelled"
                )
            pause = pacer.after_poll(interval)
            if deadline is not None:
                pause = min(pause, deadline - time.monotonic())
            time.sleep(max(pause, 0))
            interval = min(interval * 1.5, 30.0)

    def result(self, timeout: float | None = None, poll_interval: float = 5.0) -> Any:
        """
        Waits for the execution to finish and returns the function's value.

        Returns:
            `Any`: The deserialized return value. Only accept results from a trusted
                Controller: deserializing Python objects can execute code.

        Raises:
            [`errors.RemoteExecutionError`]: If the function raised.
            [`errors.ExecutionFailedError`]: If it failed for another reason.
            [`errors.ExecutionCancelledError`]: If it was cancelled.
            [`errors.ExecutionOutcomeUnknownError`]: If whether it was submitted is
                unknown (it is never resubmitted; an operator reconciles it).
            `TimeoutError`: If `timeout` seconds pass first. Nothing is cancelled.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        status = self.wait(timeout, poll_interval)
        details = {
            "execution_id": self.id,
            "state": status.state,
            "error_kind": status.error_kind,
            "slurm_job_id": status.slurm_job_id,
        }
        if status.state == "UNKNOWN":
            raise ExecutionOutcomeUnknownError(
                f"Execution {self.id}: whether Slurm accepted it is unknown "
                f"({status.error_kind or 'no Slurm job ID arrived'}). Nest never resubmits it; "
                "an operator reconciles it from Slurm's records.",
                **details,
            )
        if status.state == "CANCELLED":
            raise ExecutionCancelledError(f"Execution {self.id} was cancelled", **details)
        if status.state == "FAILED" and status.error_kind != "remote_application_error":
            raise ExecutionFailedError(
                f"Execution {self.id} failed: {error_text(status.error_kind, status.error_message)}",
                **details,
            )
        config = load_client_config()

        def fetch(stub, session):
            token = session.access_token if session is not None else None
            with rpc_context("the result read (GetExecutionResult)", STATUS_TIMEOUT):
                return stub.GetExecutionResult(
                    self._ref(), timeout=STATUS_TIMEOUT, metadata=call_metadata(config, token)
                )

        pacer = Pacer()
        while True:
            try:
                with request_context():
                    response = _connected(config, fetch)
                break
            except Exception as exc:
                # The terminal poll may have used the last token: only a read-only
                # rate_limited refusal is retried, as `wait` retries its polls.
                pause = pacer.after_refusal(exc) if is_rate_limited(exc) else None
                if pause is None or (deadline is not None and time.monotonic() + pause >= deadline):
                    raise
                time.sleep(pause)
        return _decode_remote_result(response.result)

    def cancel(self) -> CancelOutcome:
        """
        Asks the Controller to cancel the execution. Safe to repeat.

        Before any `sbatch` the execution is cancelled at once. Afterwards `scancel`
        is sent for its exact Slurm job, and the execution is `CANCELLED` only when
        Slurm reports it; a job that finished first keeps its own state. Check with
        [`execution.Execution.status`] or [`execution.Execution.wait`].
        """
        config = load_client_config()

        def cancel(stub, session):
            token = session.access_token if session is not None else None
            with rpc_context("the cancellation request", STATUS_TIMEOUT):
                return stub.CancelExecution(
                    self._ref(), timeout=STATUS_TIMEOUT, metadata=call_metadata(config, token)
                )

        with request_context():
            response = _connected(config, cancel)
        status = ExecutionStatus.from_proto(response.execution)
        self._last = status
        return CancelOutcome(response.outcome, response.signalled, status)
