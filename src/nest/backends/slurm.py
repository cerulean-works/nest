import hashlib
import re
import shlex
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import ClassVar

from .. import interconnect, outcome, user_output
from .. import partition_discovery as discovery
from .. import python_version as nest_python
from .. import source as nest_source
from .._logging import current_request_id, get_logger, operation, redact
from ..compute_network import (
    DEFAULT_COMPUTE_NETWORK,
    ENV_BUILD_OFFLINE_EXIT,
    NO_NETWORK,
    OFFLINE_BUILD_MESSAGE,
    OFFLINE_BUILD_REASON,
    check_compute_network,
)
from ..config import (
    DEFAULT_CONTAINER_EXECUTABLE,
    DEFAULT_PARTITION,
    JobShapePolicy,
    _feature_expression,
    _hostlist,
    container_executable,
    hostlist_contains,
    load_log_level,
    slurm_job_name,
)
from ..config import ENVIRONMENT_BUILD_TIME as _ENVIRONMENT_BUILD_TIME
from ..error_texts import BEFORE_SBATCH, BUILD_NOT_READY, CANCEL_FAILED, CONTAINER_TEXT
from ..errors import (
    ExecutionTimeoutError,
    InfrastructureError,
    JobBlockedError,
    QueueTimeoutError,
    RemoteCommandError,
    SessionUnavailableError,
    SlurmJobError,
    SlurmSubmissionRefusedError,
    SSHError,
    SSHTimeoutError,
    SubmissionUnknownError,
    WorkerBundleError,
    WorkerProtocolError,
)
from ..gpu_types import ARCHITECTURES, GpuTypeCapability, gpu_flags
from ..slurm_options import is_allocation_flag, is_step_flag
from ..wheel_store import BUILD_NODE_FAILED_EXIT
from ..worker_bundle import KEEP_PREVIOUS, RELEASES, WorkerBundle
from .transport import (
    ControllerSSHTransport,
    ExecutionAuthority,
    Operation,
    SlurmTransport,
    TransportCapabilities,
)

logger = get_logger(__name__)

_FAILED_STATES = (
    "FAILED",
    "CANCELLED",
    "OUT_OF_MEMORY",
    "NODE_FAIL",
    "BOOT_FAIL",
    "PREEMPTED",
    "DEADLINE",
    "REVOKED",
)
"""Slurm states that end a job unsuccessfully, other than `TIMEOUT`."""

_STARTED_STATES = (
    "RUNNING",
    "COMPLETING",
    "SUSPENDED",
    "STOPPED",
    "SIGNALING",
    "STAGE_OUT",
    "RESIZING",
)
"""Slurm states showing that a job left the queue and started on a node."""

_RAN_STATES = ("FAILED", "OUT_OF_MEMORY", "TIMEOUT")
"""Final states only a job that started can reach, even one that ended between polls."""

_EXECUTION_ID = re.compile(r"[0-9a-f]{32}")
"""Execution IDs: a UUID4 as 32 lowercase hexadecimal characters."""


@dataclass(frozen=True)
class StagedSource:
    """
    A source archive the Controller verified ([`source.verify`]) and stages for the
    worker.

    Attributes:
        archive (`bytes`): The gzip-compressed tar, as the caller sent it.
        digest (`str`): `sha256:` of the uncompressed tar.
        python_paths (`tuple[str, ...]`): Archive directories for `sys.path`.
    """

    archive: bytes
    digest: str
    python_paths: tuple[str, ...]


def new_execution_id() -> str:
    """Returns a new Execution ID: a UUID4 as 32 lowercase hexadecimal characters."""
    return uuid.uuid4().hex


WORKER_SCRIPT = "project/scripts/worker.sbatch"
"""The worker script of a legacy Nest checkout, used when no worker bundle is set."""
ENVIRONMENT_SCRIPT = "project/scripts/environment-smoke.sbatch"
"""The environment build script of a legacy Nest checkout."""

_OUTPUT_PATH = re.compile(r"/(?:[A-Za-z0-9_.-]+/)+(?:worker|env)-%j\.out")
"""An `sbatch --output` Nest passes: an attempt's own directory (see
`SlurmBackend.log_path`), then the job's log name with Slurm's `%j` for its ID."""

_GPU_FREE_SCRIPT = re.compile(r"/(?:[A-Za-z0-9_.-]+/)+worker\.sbatch")
"""Where a GPU-less job's copy of the worker script is written: an attempt's own
directory (see `SlurmBackend.submit`'s `gpu_free_script`)."""

GPU_GRES_NAMES = frozenset({"gpu", "shard", "mps"})
"""The GPU family of Slurm GRES: GPUs, and GPU shares (`shard`, CUDA `mps`). A
Platform without GPUs refuses every one of them."""

_STRIP_GPU_DIRECTIVES = (
    r"/^#S(BATCH|LURM)([[:space:]].*)?([Gg][Pp][Uu]|--gres|[Gg][Rr][Ee][Ss]\/|[[:space:]]-G)/d"
)
"""`sed -E` program that drops every directive line (`#SBATCH`, or Slurm's legacy
`#SLURM`) naming GPUs from a batch script:
any option mentioning `gpu` (`--gpus`, `--gpus-per-node`, `--gpus-per-task`,
`--gpu-bind`, `--mem-per-gpu`, `--cpus-per-gpu`, ...), every `--gres` and TRES
`gres/` request (so the whole GPU family, `gpu`, `shard` and `mps`), and `-G`, with
`=` or a space."""

_GPU_DIRECTIVE_CHECK = r"^[[:space:]]*#S(BATCH|LURM).*(gpu|gres|[[:space:]]-g)"
"""`grep -Ei` pattern the stripped copy must not match, broader than the strip (any
case, leading blanks): if it does, the submission is refused before `sbatch`."""

_SCHEDULER_VARIABLES = ("SBATCH", "SLURM", "SALLOC", "SRUN")
"""Prefixes (before `_`) of the input variables `sbatch` reads options from, such as
`SBATCH_GRES`, `SBATCH_GPUS` and `SBATCH_PARTITION`, and of the `SALLOC_*`/`SRUN_*`
variables a job's own commands would read. A Platform without GPUs submits without
them (see [`backends.slurm.SlurmBackend.submit`]), except `SLURM_CONF`."""
_KEPT_SCHEDULER_VARIABLE = "SLURM_CONF"
"""Kept: it selects the login node's own Slurm configuration, not what a job asks for."""
_SCHEDULER_NAME = "(" + "|".join(_SCHEDULER_VARIABLES) + ")_[A-Za-z0-9_]*"

_SUBMIT_MARKER = "nest-sbatch-started"
"""Printed before `sbatch`. In the output, it shows that the submission began. Missing, it
only shows that it did not when the command itself ended, not when SSH did."""

_NO_SESSION = re.compile(
    r"(?:^|\n)(?:"
    r"ssh: connect to host \S+ port \S+: [^\n]+"
    r"|ssh: Could not resolve hostname [^\n]+"
    r"|(?:kex_exchange_identification|banner exchange): [^\n]+"
    r"(?:\nConnection (?:closed|reset) by [^\n]+)?"
    r"|Connection timed out during banner exchange(?:\nConnection to [^\n]+ timed out)?"
    r"|Unable to negotiate with [^\n]+"
    r"|Host key verification failed\."
    r"|\S+@\S+: Permission denied \([a-z,-]+\)\."
    r"|Received disconnect from [^\n]+: Too many authentication failures"
    r"(?:\nDisconnected from [^\n]+)?"
    r"|\S+: terminating, [0-9]+ bad configuration options"
    r")\n*\Z"
)
"""How the errors of `ssh` end when it never had a session, so no remote command started
(OpenSSH 9.6: `ssh.c`, `sshconnect.c`, `sshconnect2.c`, `kex.c` and `readconf.c`). A session
that is lost can end with `Connection reset by ...`, which a login can too, or with nothing,
when it is that of a control socket (`packet.c`, `clientloop.c`, `mux.c`). If the last thing a
login script prints is one of these lines, a session lost without a line of its own looks
the same."""

_NO_CONTROL_SOCKET = "Connection closed by UNKNOWN port 65535"
"""All that `ssh` prints when the control socket of
[`backends.transport.LocalOpenSSHTransport`] is gone, or a `ProxyCommand` ended without a
word."""

_PROXY_REFUSED = re.compile(
    r"(?:^|\n)nc: (?:"
    r"connection failed, SOCKSv5 error: [^\n]+"
    r"|authentication method negotiation failed"
    r"|read failed \([0-9]+/(?:3|4|6|18)\): [^\n]+"
    r"|getaddrinfo for host \"[^\n]+\" port [^\n]+: [^\n]+"
    r")\nConnection closed by UNKNOWN port 65535\n*\Z"
)
"""How the errors of `ssh` end when its `ProxyCommand` is `nc -X 5` and `nc` got no connection
from the proxy. `nc` prints these lines only before it passes data on (netcat-openbsd 1.219
to 1.229: `socks.c`, and `remote_connect` in `netcat.c`). It says nothing about a proxy that
refuses the connection itself, which leaves only the last line."""

_MASTER_LOST = "read from master failed: "
"""`ssh` asked the master of a control socket for a session and got no answer (`mux.c`). It
then connects by itself, so its last line says nothing about the first session."""


def _never_connected(stderr: str) -> bool:
    """Whether the errors of `ssh`, after exit status 255, show that it had no session."""
    text = stderr.replace("\r", "")
    if text.strip() == _NO_CONTROL_SOCKET:
        return True
    if _MASTER_LOST in text:
        return False
    return _NO_SESSION.search(text) is not None or _PROXY_REFUSED.search(text) is not None


_SQUEUE_FORMAT = "%T|%r|%P|%q|%a|%N"
"""`squeue` fields: state, reason, partition, QoS, account, and allocated nodes
(empty while pending), separated by `|`."""

_REQ_TRES = re.compile(r"(?:^|\s)ReqTRES=(\S+)")
"""Requested trackable resources in `scontrol show job --oneliner` output."""

WORKER_DEFAULT_GPUS = 1
"""GPUs per node `scripts/worker.sbatch` requests when the Controller passes none."""
WORKER_DEFAULT_CPUS = 1
"""CPUs per task `scripts/worker.sbatch` requests when the Controller passes none."""
WORKER_DEFAULT_MEMORY_MB = 1024
"""Memory per node, in MiB, `scripts/worker.sbatch` requests (`#SBATCH --mem=1G`) when
the Controller passes none. Under bounded admission the Controller passes it explicitly
instead, so `NEST_LIMIT_MEMORY_PER_NODE` bounds what Slurm is asked for even if a
deployed script was edited."""
ENVIRONMENT_BUILD_TIME = _ENVIRONMENT_BUILD_TIME
"""Time limit of the environment build (`scripts/environment-smoke.sbatch`)."""

RUNTIME_READY_MARK = "nest-runtime-home: workdir"
"""The line `scripts/environment-smoke.sbatch` writes to a runtime's `.ready`: the
runtime was built with the deployment's own home directory, not the host home."""
RUNTIME_SHARED_MARK = "nest-venv-files: shared"
"""The line it adds when the venv holds files hardlinked with the uv cache."""

PENDING_QUEUED = "queued"
"""Pending reason category: normal queue congestion that clears on its own."""

PENDING_LIMIT = "limit"
"""Pending reason category: a QoS or association usage limit that clears as usage drops."""

PENDING_BLOCKED = "blocked"
"""Pending reason category: the job cannot start until its request or the cluster changes."""

_BLOCKED_REASONS = {
    "PartitionConfig": (
        "The request does not fit partition {partition}; check the GPU and CPU counts, the "
        "time limit, and the partition."
    ),
    "PartitionNodeLimit": (
        "The request needs more nodes than partition {partition} allows; request fewer "
        "resources or use another partition."
    ),
    "PartitionTimeLimit": (
        "The time limit exceeds the maximum of partition {partition}; request a shorter time "
        "limit or use another partition."
    ),
    "BadConstraints": (
        "No node in partition {partition} satisfies the requested constraints or resources; "
        "check the GPU and CPU counts and the partition."
    ),
    "InvalidAccount": (
        "Account {account} is invalid or not allowed here; check the Slurm account for "
        "partition {partition}."
    ),
    "InvalidQOS": (
        "QoS {qos} is invalid for account {account} or partition {partition}; check the "
        "account and partition."
    ),
    "AccountNotAllowed": (
        "Account {account} may not use partition {partition}; use another account or partition."
    ),
    "QOSNotAllowed": "QoS {qos} may not use partition {partition}; use another partition.",
    "DependencyNeverSatisfied": (
        "A job this one depends on failed, so it can never start; cancel it."
    ),
    "JobHeldUser": "The job is held; release it with `scontrol release {job_id}` or cancel it.",
    "JobHeldAdmin": "An administrator held the job; ask them to release it, or cancel it.",
}
"""Pending reasons that never clear on their own, with a suggested fix for each."""

_LIMIT_HINT = (
    "Slurm is enforcing a QoS or association limit ({reason}) for account {account} and "
    "QoS {qos}, for example on GPUs already in use. The job starts once usage drops below "
    "the limit. To start sooner, request fewer resources, use another account or QoS, or "
    "ask an administrator to raise the limit."
)
_PER_JOB_LIMIT_HINT = (
    "The job alone exceeds a per-job QoS or association limit ({reason}) for account "
    "{account} and QoS {qos}, so it can never start; request fewer resources or a shorter "
    "time limit."
)
_QUEUED_HINT = "The job is waiting in the queue ({reason}); this is normal congestion."


def _is_limit_reason(reason: str) -> bool:
    """Returns whether a pending reason names a QoS or association limit."""
    return reason.startswith(("QOS", "Assoc", "Max"))


def _is_per_job_limit(reason: str) -> bool:
    """Returns whether a limit reason concerns the job's own size, not shared usage."""
    return "PerJob" in reason or reason.startswith(("QOSMin", "AssocMin"))


def classify_pending_reason(reason: str | None) -> str:
    """
    Classifies a Slurm pending reason by whether waiting can clear it.

    Unknown reasons count as normal queueing, so an unfamiliar reason never stops
    Nest from waiting early.

    Args:
        reason (`str`, *optional*): Reason reported by `squeue`, such as `Priority`,
            `MaxGRESPerAccount`, or `PartitionConfig`.

    Returns:
        `str`: [`backends.slurm.PENDING_BLOCKED`] for reasons that need a change to the
            request or the cluster, including per-job limits the job alone exceeds;
            [`backends.slurm.PENDING_LIMIT`] for QoS and association usage limits; and
            [`backends.slurm.PENDING_QUEUED`] otherwise.
    """
    if not reason:
        return PENDING_QUEUED
    if reason in _BLOCKED_REASONS:
        return PENDING_BLOCKED
    if _is_limit_reason(reason):
        if _is_per_job_limit(reason):
            return PENDING_BLOCKED
        return PENDING_LIMIT
    return PENDING_QUEUED


@dataclass(frozen=True)
class SlurmJobInfo:
    """
    A job's Slurm state and, while it is queued, why it has not started.

    Attributes:
        job_id (`int`): Slurm job ID.
        state (`str`): State such as `PENDING`, `RUNNING`, or `COMPLETED`.
        reason (`str`, *optional*): Slurm's reason for the state, such as `Priority`
            or `MaxGRESPerAccount`. `None` when Slurm reports none.
        partition (`str`, *optional*): Partition or partitions the job was submitted to.
        qos (`str`, *optional*): Quality of service.
        account (`str`, *optional*): Slurm account.
        requested (`str`, *optional*): Requested resources (`ReqTRES` from
            `scontrol show job`), when Nest looked them up.
        node_list (`str`, *optional*): Allocated nodes (`squeue %N`), once the job
            has started.
    """

    job_id: int
    state: str
    reason: str | None = None
    partition: str | None = None
    qos: str | None = None
    account: str | None = None
    requested: str | None = None
    node_list: str | None = None

    @property
    def pending_category(self) -> str | None:
        """[`backends.slurm.classify_pending_reason`] of a `PENDING` job, else `None`."""
        if self.state != "PENDING":
            return None
        return classify_pending_reason(self.reason)

    def hint(self) -> str | None:
        """Returns a suggested action for a `PENDING` job's reason, or `None`."""
        category = self.pending_category
        if category is None or not self.reason:
            return None
        fields = {
            "reason": self.reason,
            "job_id": self.job_id,
            "partition": self.partition or "?",
            "qos": self.qos or "?",
            "account": self.account or "?",
        }
        if self.reason in _BLOCKED_REASONS:
            template = _BLOCKED_REASONS[self.reason]
        elif category == PENDING_BLOCKED:
            template = _PER_JOB_LIMIT_HINT
        elif category == PENDING_LIMIT:
            template = _LIMIT_HINT
        else:
            template = _QUEUED_HINT
        return template.format(**fields)

    def describe(self) -> str:
        """Returns `key=value` diagnostics for logs and error messages."""
        fields = {
            "job_id": self.job_id,
            "state": self.state,
            "reason": self.reason,
            "partition": self.partition,
            "qos": self.qos,
            "account": self.account,
            "requested": self.requested,
        }
        return " ".join(f"{key}={value}" for key, value in fields.items() if value is not None)


@dataclass(frozen=True)
class SlurmAccounting:
    """
    One job's allocation record from `sacct`, as Slurm reported it.

    Fields Slurm left empty are `None`; they are never filled in or assumed zero.

    Attributes:
        job_id (`int`): Slurm job ID.
        state (`str`): Slurm state, such as `COMPLETED` or `FAILED`.
        exit_code (`str`, *optional*): `<exit status>:<signal>`.
        elapsed (`str`, *optional*): Elapsed time, such as `00:01:02`.
        account (`str`, *optional*): Slurm account charged.
        user (`str`, *optional*): HPC UNIX user that ran the job.
        node_list (`str`, *optional*): Allocated nodes.
        alloc_tres (`str`, *optional*): Allocated trackable resources.
    """

    job_id: int
    state: str
    exit_code: str | None = None
    elapsed: str | None = None
    account: str | None = None
    user: str | None = None
    node_list: str | None = None
    alloc_tres: str | None = None


_SUBMISSION_TAG = re.compile(r"nest-attempt:([0-9a-f]{32}):([1-9][0-9]{0,8})")
"""The `--comment` Nest puts on an attempt's `sbatch` (see `submission_tag`)."""


def submission_tag(execution_id: str, attempt_number: int) -> str:
    """
    The `--comment` that identifies an attempt's `sbatch` in Slurm accounting:
    `nest-attempt:<execution ID>:<attempt number>`. It is a command-line option,
    so it overrides any `#SBATCH --comment` of the script and shows in `sacct`'s
    `SubmitLine`, which a script cannot write; reconciliation (see
    [`submission_reconcile`]) relies on that.

    Raises:
        `ValueError`: If the execution ID or attempt number is malformed.
    """
    tag = f"nest-attempt:{execution_id}:{attempt_number}"
    if not _SUBMISSION_TAG.fullmatch(tag):
        raise ValueError("Invalid execution ID or attempt number for a submission tag")
    return tag


@dataclass(frozen=True)
class SlurmSubmissionRecord:
    """
    One job allocation record from a `sacct` search by user and time window
    ([`backends.slurm.SlurmBackend.submission_records`]), as evidence of what was
    submitted. Fields Slurm left empty are `None`.

    Attributes:
        job_id (`int`): Slurm job ID (`JobIDRaw`).
        submit_time (`datetime`, *optional*): `Submit`, in UTC.
        account (`str`, *optional*): Slurm account charged.
        user (`str`, *optional*): HPC UNIX user that submitted it.
        state (`str`): Slurm state.
        comment (`str`, *optional*): `Comment`, when the site stores it.
        submit_line (`str`, *optional*): `SubmitLine`: the `sbatch` command line,
            its words joined by single spaces (empty words vanish).
        raw (`str`): The line exactly as `sacct` printed it.
    """

    job_id: int
    state: str
    raw: str
    submit_time: datetime | None = None
    account: str | None = None
    user: str | None = None
    comment: str | None = None
    submit_line: str | None = None


@dataclass(frozen=True)
class SlurmJobAccounting:
    """
    One job's `sacct` record with its steps, parsed for storage
    ([`backends.slurm.SlurmBackend.accounting_batch`]).

    Fields Slurm left empty, or reported in a form Nest does not parse, are
    `None`; nothing is filled in or assumed zero.

    Attributes:
        job_id (`int`): Slurm job ID.
        state (`str`): Slurm state of the allocation, such as `COMPLETED` or
            `CANCELLED by 1000`.
        exit_code (`str`, *optional*): `<exit status>:<signal>`.
        submit_time, start_time, end_time (`datetime`, *optional*): In UTC.
        elapsed_seconds (`int`, *optional*): `ElapsedRaw`.
        account (`str`, *optional*): Slurm account charged.
        user (`str`, *optional*): HPC UNIX user that ran the job.
        node_list (`str`, *optional*): Allocated nodes.
        alloc_tres (`str`, *optional*): `AllocTRES` as reported.
        alloc_cpus, alloc_memory_mb, alloc_gpus (`int`, *optional*): From `AllocTRES`.
        gpu_type (`str`, *optional*): The typed GPU GRES in `AllocTRES`, such as `a100`.
        total_cpu_seconds (`float`, *optional*): `TotalCPU` of the allocation.
        max_rss_bytes (`int`, *optional*): The largest `MaxRSS` of its steps.
        partition, qos (`str`, *optional*): The allocation's `Partition` and `QOS`.
        raw (`str`): The job's lines exactly as `sacct` printed them.
    """

    job_id: int
    state: str
    exit_code: str | None = None
    submit_time: datetime | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    elapsed_seconds: int | None = None
    account: str | None = None
    user: str | None = None
    node_list: str | None = None
    alloc_tres: str | None = None
    alloc_cpus: int | None = None
    alloc_memory_mb: int | None = None
    alloc_gpus: int | None = None
    gpu_type: str | None = None
    total_cpu_seconds: float | None = None
    max_rss_bytes: int | None = None
    partition: str | None = None
    qos: str | None = None
    raw: str = ""

    @property
    def final(self) -> bool:
        """Whether Slurm reports a final state with an end time, so nothing more changes."""
        base = self.state.split()[0] if self.state else ""
        return base in FINAL_JOB_STATES and self.end_time is not None


_SIZE_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5}
_SIZE = re.compile(r"([0-9]+(?:\.[0-9]+)?)([KMGTP]?)")
_CPU_TIME = re.compile(r"(?:(?:([0-9]+)-)?([0-9]+):)?([0-9]+):([0-9]+(?:\.[0-9]+)?)")
_GPU_TYPE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def parse_size(value: str | None, default_unit: str = "") -> int | None:
    """
    Parses a Slurm size such as `MaxRSS` (`"1234K"`, `"1.5G"`) or a TRES `mem`
    value (`"16G"`) to bytes.

    Args:
        value (`str`, *optional*): The field.
        default_unit (`str`, *optional*, defaults to `""`): The unit of a bare
            number: `""` for bytes, `"M"` for TRES memory.

    Returns:
        `int | None`: Bytes, or `None` when unset or malformed; never a guess.
    """
    match = _SIZE.fullmatch((value or "").strip())
    if match is None:
        return None
    return int(float(match.group(1)) * _SIZE_UNITS[match.group(2) or default_unit])


def parse_cpu_time(value: str | None) -> float | None:
    """
    Parses Slurm's `TotalCPU` (`[DD-[HH:]]MM:SS[.mmm]`) to seconds.

    Returns:
        `float | None`: Seconds, or `None` when unset or malformed.
    """
    match = _CPU_TIME.fullmatch((value or "").strip())
    if match is None:
        return None
    days, hours, minutes, seconds = match.groups()
    return int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes) * 60 + float(seconds)


def parse_slurm_time(value: str | None) -> datetime | None:
    """
    Parses a `sacct` timestamp printed under `TZ=UTC` (`2026-12-10T01:02:03`).

    Returns:
        `datetime | None`: An aware UTC time, or `None` for `Unknown`, `None` or
            anything malformed.
    """
    try:
        parsed = datetime.fromisoformat((value or "").strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(frozen=True)
class AllocatedTres:
    """
    The counts Nest reads from an `AllocTRES`, each `None` when not reported.

    Attributes:
        cpus (`int`, *optional*): `cpu`.
        memory_mb (`int`, *optional*): `mem`, in MiB.
        gpus (`int`, *optional*): `gres/gpu`, or the sum of its typed entries.
        gpu_type (`str`, *optional*): The first typed GPU GRES, such as `a100`.
    """

    cpus: int | None = None
    memory_mb: int | None = None
    gpus: int | None = None
    gpu_type: str | None = None


def parse_tres(value: str | None) -> AllocatedTres:
    """
    Reads the CPU, memory and GPU counts and the GPU type from an `AllocTRES` such
    as `billing=4,cpu=4,gres/gpu:a100=1,gres/gpu=1,mem=16G,node=1`. An entry in a
    form Nest does not parse stays `None`.
    """
    cpus = memory_mb = gpus = typed = None
    gpu_type = None
    for item in (value or "").split(","):
        name, _, amount = item.strip().partition("=")
        if name == "cpu" and amount.isdigit():
            cpus = int(amount)
        elif name == "mem":
            size = parse_size(amount, "M")
            if size is not None:
                memory_mb = size // 1024**2
        elif name == "gres/gpu" and amount.isdigit():
            gpus = int(amount)
        elif name.startswith("gres/gpu:") and amount.isdigit():
            kind = name.removeprefix("gres/gpu:")
            if _GPU_TYPE.fullmatch(kind):
                # A job with GPUs of two types reports both; the first is shown.
                gpu_type = gpu_type or kind
                typed = (typed or 0) + int(amount)
    return AllocatedTres(cpus, memory_mb, gpus if gpus is not None else typed, gpu_type)


BUILD_EXIT_SECONDS = 12.0
BUILD_EXIT_PAUSE = 3.0
FINAL_JOB_STATES = frozenset({*_FAILED_STATES, "COMPLETED", "TIMEOUT"})
"""Slurm states after which a job's `ExitCode` no longer changes."""

# Runtime image digests by (login node host, port, image path): the image's stat
# key and its digest (see `SlurmBackend.runtime_digest`).
_RUNTIME_DIGESTS: dict[tuple[str, int | None, str], tuple[str, str]] = {}

_EXIT_CODE = re.compile(r"([0-9]{1,3}):([0-9]{1,3})")


def parse_exit_code(value: str | None) -> tuple[int, int] | None:
    """
    Parses Slurm's `ExitCode` (`<exit status>:<signal>`, as `sacct` reports it).

    Args:
        value (`str`, *optional*): The field, such as `"0:0"`, `"1:0"` or `"0:9"`.

    Returns:
        `tuple[int, int] | None`: `(exit status, signal)`, each 0 to 255, or `None`
            for anything else (unset, malformed or out of range); never a guess.
    """
    match = _EXIT_CODE.fullmatch((value or "").strip())
    if match is None:
        return None
    status, signal = int(match.group(1)), int(match.group(2))
    if status > 255 or signal > 255:
        return None
    return status, signal


@dataclass(frozen=True)
class LogWindow:
    """
    A part of a job's Slurm output file, from
    [`backends.slurm.SlurmBackend.read_log_window`].

    Attributes:
        data (`bytes`): The bytes read, as the job wrote them.
        offset (`int`): Where `data` starts in the file.
        size (`int`): The file's size when it was read. Smaller than `offset` only
            when the read started past the end, such as after the file was replaced.
        end (`int | None`): Where the next read continues when `data` is not the
            file's bytes one for one, such as a masked excerpt; `None` for a plain
            read.
        identity (`str | None`): The file read, as its device and inode and its
            modification and change times to the nanosecond on the login node, so
            a reader of several windows can tell the file was replaced or
            rewritten between them; `None` when unknown.
        age (`int | None`): Seconds since the file was last modified, by the login
            node's clock; `None` when unknown.
    """

    data: bytes
    offset: int
    size: int
    end: int | None = None
    identity: str | None = None
    age: int | None = None

    @property
    def next_offset(self) -> int:
        """Where the next read continues: `end`, or else `offset + len(data)`."""
        return self.offset + len(self.data) if self.end is None else self.end


UNKNOWN_STATE = "UNKNOWN"
"""The state of a job neither `squeue` nor `sacct` knows, or whose state has no usual form."""

_STATE = re.compile(r"[A-Z][A-Z_]{1,31}\+?(?: by [0-9]{1,10})?")
"""A state as `squeue` and `sacct` print it, such as `CANCELLED by 1234` or `CANCELLED+`."""

_REASON = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}|\([A-Za-z][A-Za-z0-9_]{0,63}\)")
_NODES_UNAVAILABLE = "ReqNodeNotAvail"
_REASON_SENTENCES = frozenset(
    {
        (
            "Nodes required for job are DOWN, DRAINED or reserved for jobs in higher "
            "priority partitions"
        ),
    }
)
"""Slurm's only usual pending reason that isn't one word."""

_DETAIL = re.compile(r"[A-Za-z0-9_.,:/=+@*-]{1,200}")
"""A partition, QoS, account or resource list."""


def shown_state(state: str) -> str:
    """`state` as a caller sees it: [`backends.slurm.UNKNOWN_STATE`] unless it has the form
    of a Slurm state. Whether a job has ended is decided from the state as it was read."""
    return state if _STATE.fullmatch(state) else UNKNOWN_STATE


def shown_reason(reason: str) -> str:
    """`reason` as a caller sees it: `unknown` unless it is one word or a sentence of
    Slurm's. Of `ReqNodeNotAvail, UnavailableNodes:...` only the first word is shown."""
    if _REASON.fullmatch(reason) or reason in _REASON_SENTENCES:
        return reason
    head, found, _ = reason.partition(",")
    return head if found and head == _NODES_UNAVAILABLE else "unknown"


def _shown(info: SlurmJobInfo) -> SlurmJobInfo:
    """`info` as a caller sees it. The log has it as it was read."""

    def detail(value: str | None) -> str | None:
        return value if value is not None and _DETAIL.fullmatch(value) else None

    return replace(
        info,
        state=shown_state(info.state),
        reason=shown_reason(info.reason) if info.reason else info.reason,
        partition=detail(info.partition),
        qos=detail(info.qos),
        account=detail(info.account),
        requested=detail(info.requested),
    )


def _pending_detail(info: SlurmJobInfo) -> str:
    """Returns a message fragment naming a pending job's reason, context, and fix."""
    info = _shown(info)
    if info.state != "PENDING" or not info.reason:
        return ""
    context = " ".join(
        f"{key}={value}"
        for key, value in (
            ("partition", info.partition),
            ("qos", info.qos),
            ("account", info.account),
            ("requested", info.requested),
        )
        if value is not None
    )
    detail = f" Pending reason: {info.reason}"
    if context:
        detail += f" ({context})"
    if info.reason == "unknown":
        return f"{detail}."
    return f"{detail}. {info.hint()}"


def _pending_history(reasons: list[str]) -> str:
    """Returns a message fragment listing the pending reasons seen, oldest first."""
    if not reasons:
        return ""
    shown = dict.fromkeys(map(shown_reason, reasons))
    return f" Pending reasons seen: {', '.join(shown)}."


REQUEUED_JOB_STATES = ("REQUEUED", "REQUEUE_HOLD", "REQUEUE_FED")
"""States Slurm logs only for a run it requeued: a next run follows under the same
job ID."""

_SQUEUE_STATUS = "nest-rc"
"""Name of the line the batched queue query prints after `squeue`'s output, with
its exit status."""

MAYBE_REQUEUED_JOB_STATES = ("PREEMPTED", "NODE_FAIL")
"""States Slurm logs both for a job's last run and for a run it requeued: whether
another record follows under the job ID is known only once it is there, or once
Slurm was seen to report that state as the job's."""


def latest_job_state(states: Sequence[str]) -> str:
    """
    The state of a job Slurm keeps several `sacct` records for under one job ID: a
    job it requeued (each run has its own record) or, after its counter wrapped, an
    older job that had the ID before.

    That of its newest record, as it is: `sacct -D` prints a job's records oldest
    first, so the last line that is not empty is the newest. A newest record that
    is a requeue marker ([`backends.slurm.REQUEUED_JOB_STATES`]) means that the job
    is not final yet: its next run is not in accounting, and no older record stands
    for it. A run still active (`PENDING`, `RUNNING`, ...) is a record of its own,
    so it is never hidden by an earlier final one.

    Args:
        states (`Sequence[str]`): The records' states, in the order Slurm printed
            them, oldest first.

    Returns:
        `str`: The state to report; empty when there is no record.
    """
    lines = [state.strip() for state in states if state.strip()]
    return lines[-1] if lines else ""


def _positive(job_ids: list[int]) -> list[int]:
    """The distinct positive job IDs named, sorted; `ValueError` when one is not."""
    ids = sorted({int(job_id) for job_id in job_ids})
    if not ids or ids[0] <= 0:
        raise ValueError("Name positive Slurm job IDs")
    return ids


def _chunks[T](items: list[T], size: int) -> Iterator[list[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _field(value: str | None) -> str | None:
    """Returns a stripped `squeue` field, or `None` when Slurm left it unset."""
    value = (value or "").strip()
    return None if value in ("", "None", "(null)", "n/a") else value


@dataclass(frozen=True)
class SlurmConfig:
    """
    Stores SSH connection details, Slurm defaults, and remote working paths.

    Attributes:
        ssh_host (`str`): SSH host name or configured SSH alias.
        account (`str`): Default Slurm account.
        partition (`str`, *optional*, defaults to `"h200_256gpu"`): Default Slurm partition.
        time (`str`, *optional*): Default `sbatch --time` value. Omits the flag if unset.
        work_root (`str`, *optional*): Absolute directory for staged execution payloads.
        worker_workdir (`str`, *optional*): Remote Nest directory containing the
            `images` and `environments` directories, the staged worker bundles under
            `releases`, and, without a worker bundle, a legacy `project` checkout.
        worker_bundle ([`worker_bundle.WorkerBundle`], *optional*): The worker bundle
            this Controller delivers. Jobs then run scripts and code from
            `worker_workdir/releases/<bundle ID>/`, staged before the first
            submission. Unset uses the legacy `worker_workdir/project` checkout.
        ssh_timeout (`float`, *optional*, defaults to `60`): Seconds allowed for each
            SSH command or file transfer.
        result_timeout (`float`, *optional*, defaults to `600`): Default polling
            deadline for a worker job, in seconds.
        environment_timeout (`float`, *optional*, defaults to `1800`): Default polling
            deadline for an environment build job, in seconds.
        poll_interval (`float`, *optional*, defaults to `5`): Default seconds between
            Slurm status queries.
        blocked_timeout (`float`, *optional*, defaults to `120`): Seconds a job may stay
            pending for a reason it cannot outwait, such as `PartitionConfig`, before
            Nest stops waiting with [`errors.JobBlockedError`]. `0` stops at the first
            such observation.
        limit_timeout (`float`, *optional*): Seconds a job may stay pending on a QoS or
            association usage limit, such as `MaxGRESPerAccount`, before Nest stops
            waiting with [`errors.JobBlockedError`]. Unset waits until the polling
            deadline, since such limits clear as other jobs finish.
        cancel_blocked (`bool`, *optional*, defaults to `False`): Whether to `scancel`
            a job when Nest stops waiting with [`errors.JobBlockedError`]. The job is
            never resubmitted.
        ssh_mode (`str`, *optional*, defaults to `"A"`): `"A"` resolves `ssh_host`
            through the local user's SSH configuration. `"B"` (managed SSH) ignores
            every SSH configuration file and requires `ssh_user`, `identity_file`,
            and `known_hosts_file`; host keys are always strictly checked.
        ssh_user (`str`, *optional*): Remote user passed with `-l`.
        ssh_port (`int`, *optional*): Remote port passed with `-p`.
        identity_file (`str`, *optional*): Private key for Mode B.
        known_hosts_file (`str`, *optional*): Verified host keys for Mode B.
        max_result_bytes (`int`, *optional*): Largest result
            [`backends.slurm.SlurmBackend.wait_result`] downloads; a larger one is
            never read past this bound and raises [`errors.ResultTooLargeError`].
            Unset downloads any size, as before.
        allowed_hosts (`tuple[str, ...]`, *optional*): Approved login nodes. When
            nonempty, `ssh_host` must be one of them.
        shape ([`config.JobShapePolicy`], *optional*): The Platform's site values for
            worker job shapes. Unset checks nothing and adds no memory request.
        platform_id (`str`, *optional*): The Platform's ID, recorded in a distributed
            call's interconnect report. Empty records none.
        compute_network (`str`, *optional*, defaults to `"full"`): Whether the
            Platform's compute nodes reach the network (see [`compute_network`]). On
            `none`, environment builds run `uv sync` offline and a build that needs
            downloads fails fast with [`compute_network.OFFLINE_BUILD_MESSAGE`].
        environment_marks (`bool`, *optional*, defaults to `False`): Renew an
            environment's use mark on every cache hit, under the shared lock
            environment GC takes exclusively. Set only with `NEST_ENV_GC_DAYS`; off,
            a cache hit only reads, as before.
        container_executable (`str`, *optional*, defaults to `"apptainer"`): The
            Platform's `CONTAINER_EXECUTABLE` (see [`config.PlatformProfile`]): the
            container program its jobs run. Any other value than the default is
            passed to the worker script as its fourteenth argument, so a Platform
            that leaves it unset submits exactly what it did before.
    """

    ssh_host: str
    account: str
    partition: str = DEFAULT_PARTITION
    time: str | None = None
    work_root: str | None = None
    worker_workdir: str | None = None
    ssh_timeout: float = 60
    result_timeout: float = 600
    environment_timeout: float = 1800
    poll_interval: float = 5
    blocked_timeout: float = 120
    limit_timeout: float | None = None
    cancel_blocked: bool = False
    ssh_mode: str = "A"
    ssh_user: str | None = None
    ssh_port: int | None = None
    identity_file: str | None = None
    known_hosts_file: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    max_result_bytes: int | None = None
    shape: JobShapePolicy = field(default_factory=JobShapePolicy)
    platform_id: str = ""
    worker_bundle: WorkerBundle | None = None
    compute_network: str = DEFAULT_COMPUTE_NETWORK
    environment_marks: bool = False
    container_executable: str = DEFAULT_CONTAINER_EXECUTABLE

    def __post_init__(self):
        check_compute_network(self.compute_network)
        if not container_executable(self.container_executable):
            raise ValueError(f"Invalid container executable {self.container_executable!r}")
        if not re.fullmatch(r"[a-z0-9_-]{0,64}", self.platform_id):
            raise ValueError(f"Invalid Platform ID {self.platform_id!r}")
        if self.max_result_bytes is not None and self.max_result_bytes < 1:
            raise ValueError("max_result_bytes must be positive")
        if self.blocked_timeout < 0 or (self.limit_timeout is not None and self.limit_timeout < 0):
            raise ValueError("Pending timeouts cannot be negative")
        if self.ssh_mode not in ("A", "B"):
            raise ValueError(f"Unknown SSH mode {self.ssh_mode!r}")
        if self.allowed_hosts and self.ssh_host not in self.allowed_hosts:
            raise ValueError(f"SSH host {self.ssh_host!r} is not an approved login node")
        if self.ssh_host.startswith("-"):
            raise ValueError("SSH host cannot start with '-'")
        if self.ssh_mode == "B":
            missing = [
                name
                for name in ("ssh_user", "identity_file", "known_hosts_file")
                if not getattr(self, name)
            ]
            if missing:
                raise ValueError("Managed SSH (mode B) requires " + ", ".join(missing))


def _seconds(timeout: float | None) -> dict[str, float]:
    """The `timeout` argument of a command, or nothing for the usual limit."""
    return {} if timeout is None else {"timeout": timeout}


def environment_id(pyproject_toml: bytes, uv_lock: bytes) -> str:
    """
    The SHA-256 ID of a Python environment, computed locally from its files.

    Hashes each file's name, byte length and contents, so the Controller knows the
    ID, and can record it, before anything is staged or built on the cluster.

    Returns:
        `str`: 64 lowercase hexadecimal characters.
    """
    hasher = hashlib.sha256()
    for name, content in (("pyproject.toml", pyproject_toml), ("uv.lock", uv_lock)):
        hasher.update(name.encode())
        hasher.update(b"\0")
        hasher.update(len(content).to_bytes(8, "big"))
        hasher.update(content)
    return hasher.hexdigest()


_APPTAINER_MISSING = re.compile(
    r"^error: (?:apptainer|singularity) not found on ([A-Za-z0-9][A-Za-z0-9._-]{0,252}) \(looked for ",
    re.MULTILINE,
)

_BUILD_NODE_FAILED = re.compile(
    r"^error: this node can't run builds: [^\n]{1,100} on "
    r"([A-Za-z0-9](?:[A-Za-z0-9._-]{0,251}[A-Za-z0-9_-])?)\.$",
    re.MULTILINE,
)

_USER_SIDE_BUILD_FAILURE = re.compile(r"^error: uv sync failed with exit status ", re.MULTILINE)

APPTAINER_MISSING_EXIT = (4, 0)
"""The `ExitCode` of a build whose script found no `apptainer`. `environment-smoke.sbatch`
exits 4 only there, before any of the build's own code runs: once that check passed, an
`EXIT` trap turns any later exit status 4 (a dependency, uv, the verify step) into 1."""

OPERATOR_SIDE_BUILD_REASON = " (operator-side: no apptainer on the build node)"
"""Ends the message of an environment build failure the Controller attributed to the
operator (#427), and so its recorded failure reason and error message. Written only by
[`backends.slurm.SlurmBackend`] from Slurm's exit code, never read from the build log."""

BUILD_NODE_FAILED_REASON = " (operator-side: the build node can't run builds)"
"""The same for a build that ended with [`wheel_store.BUILD_NODE_FAILED_EXIT`] (#435)."""

_OPERATOR_SIDE_BUILDS = (
    (_APPTAINER_MISSING, APPTAINER_MISSING_EXIT, OPERATOR_SIDE_BUILD_REASON),
    (_BUILD_NODE_FAILED, BUILD_NODE_FAILED_EXIT, BUILD_NODE_FAILED_REASON),
)
"""The build script's own line, the exit status it leaves with then, and how the
Controller's message ends when both are there."""

_OPERATOR_ONLY_LINE = re.compile(
    r"^(?:error: (?:apptainer|singularity) not found on .*"
    r"|error: this node can't run builds.*"
    r"|error: (?:the wheel store\b|this job can't write to the wheel store\b).*"
    r"|.*(?:\bNEST_SLURM_|\bNEST_PLATFORM_|\bENV_BUILD_\w|\bWORKER_EXCLUDE\b).*)(?:\n|$)",
    re.MULTILINE,
)
"""A build log line meant for operators: the script's `apptainer not found on <node>` (or
`singularity`, when that is the program it looked for), what it says about a node that
can't run builds or a wheel store that a node can't use, and the hints naming Platform
settings, or the Controller's exclude suggestion."""


def operator_side_build_failure(reason: str | None) -> bool:
    """
    Whether an environment build's failure reason (or the attempt's error message) is one
    the Controller attributed to the operator ([`backends.slurm.OPERATOR_SIDE_BUILD_REASON`],
    #427, or [`backends.slurm.BUILD_NODE_FAILED_REASON`]). A Project member is then shown
    [`backends.slurm.operator_side_build_message`].
    """
    return bool(reason) and reason.endswith((OPERATOR_SIDE_BUILD_REASON, BUILD_NODE_FAILED_REASON))


def _wait_forms() -> dict[str, re.Pattern[str]]:
    """The messages of [`backends.slurm.SlurmBackend._wait_job`] by their kind."""
    job = r"(?:Slurm job|Environment build) (?P<job>[0-9]{1,19})"
    seconds = r"[0-9][0-9.e+-]{0,30} seconds"
    state = rf"(?:{_STATE.pattern})"
    reason = f"(?:{'|'.join([_REASON.pattern, *map(re.escape, sorted(_REASON_SENTENCES))])})"
    seen = rf"(?: Pending reasons seen: {reason}(?:, {reason})*\.)?"
    context = " ?".join(
        rf"(?:{key}=(?P<{key}>{_DETAIL.pattern}))?"
        for key in ("partition", "qos", "account", "requested")
    )
    # `is_wait_message` compares the spaces and the advice.
    pending = (
        rf"(?P<pending> Pending reason: (?P<reason>{reason})(?: \({context}\))?\."
        r"(?: [^\n]{1,900}?)??)?"
    )
    kept = r" The job was not cancelled\."
    ends = "|".join(
        (
            r"Nest requested its cancellation and will not resubmit it\.",
            re.escape(f"{CANCEL_FAILED}."),
            r"The job was not cancelled; cancel it with `scancel (?P=job)` or fix the cause\.",
        )
    )
    why = "on a QoS or association limit|for a reason it cannot outwait"
    operator = "|".join(re.escape(end[2]) for end in _OPERATOR_SIDE_BUILDS)
    offline = re.escape(f": {OFFLINE_BUILD_MESSAGE}{OFFLINE_BUILD_REASON}")
    return {
        "slurm_job_failed": re.compile(
            rf"{job} failed: {state}{seen}(?:{operator})?(?:{offline})?"
        ),
        "execution_timeout": re.compile(
            rf"{job} (?:exceeded its Slurm time limit: {state}{seen}"
            rf"|did not finish within {seconds}\. Last state: {state}\.{seen}{kept})"
        ),
        "queue_timeout": re.compile(
            rf"{job} did not start within {seconds}\. Last state: {state}\.{pending}{seen}{kept}"
        ),
        "job_blocked": re.compile(
            rf"{job} stopped waiting after {seconds} pending (?:{why}): {reason}\."
            rf"{pending} (?:{ends})"
        ),
    }


_WAIT_FORMS = _wait_forms()


def is_wait_message(kind: str, message: str) -> bool:
    """
    Whether `message` has exactly the form in which a wait for a job writes the messages of
    `kind`: `slurm_job_failed`, `execution_timeout`, `queue_timeout` or `job_blocked`.
    """
    found = _WAIT_FORMS[kind].fullmatch(message)
    if found is None:
        return False
    fields = found.groupdict()
    if not fields.get("pending"):
        return True
    info = SlurmJobInfo(
        job_id=int(fields["job"]),
        state="PENDING",
        reason=fields["reason"],
        partition=fields["partition"],
        qos=fields["qos"],
        account=fields["account"],
        requested=fields["requested"],
    )
    return fields["pending"] == _pending_detail(info)


def member_build_log(log_tail: str | None) -> str | None:
    """
    A failed build's log excerpt as a Project member may see it (#427): without the lines
    meant for operators, whatever the failure was attributed to, so a node name or a
    Platform setting never reaches them even from an excerpt that could not be attributed.
    The build's own output stays; it loses only lines that mimic the operator's.
    """
    if not log_tail:
        return log_tail
    return _OPERATOR_ONLY_LINE.sub("", log_tail).strip("\n") or None


def operator_side_build_message(execution_id: str | None) -> str:
    """What a Project member is told about an operator-side environment build failure."""
    if not execution_id:
        return (
            "The environment build failed for an operator-side reason. "
            "Contact the Nest operator of this deployment."
        )
    return (
        "The environment build failed for an operator-side reason "
        f"(execution {execution_id}). Contact the Nest operator of this deployment "
        "and give them the execution ID."
    )


def environment_build_allocation(
    policy: JobShapePolicy, gpu: int = 0, cpu: int = 0, partition: str | None = None
) -> tuple[int, int, str | None]:
    """
    The GPUs per node, CPUs per task and partition of an environment build job.

    `gpu` and `cpu` are explicit overrides; `0` takes the Platform's
    `ENV_BUILD_GPUS` (default `0`: no GPU flag, so the job holds no GPU) and
    `ENV_BUILD_CPUS` (default 4). The Platform's `ENV_BUILD_PARTITION`, when set,
    replaces `partition` (the call's); otherwise `partition` is kept. Admission
    reserves exactly this allocation. A Platform without GPUs refuses an allocation
    that asks for GPUs.
    """
    gpus = gpu or policy.env_build_gpus
    if policy.no_gpus and gpus > 0:
        raise ValueError("A Platform without GPUs cannot build an environment with GPUs")
    return (
        gpus,
        cpu or policy.env_build_cpus,
        policy.env_build_partition or partition,
    )


@dataclass(frozen=True)
class WorkerShape:
    """
    The allocation a worker job holds: nodes, tasks per node, GPUs per node, CPUs per
    task and memory per node, after the worker script's and the Platform's defaults.

    A single-process call (`distributed` false) is one task on one node. A
    distributed call runs one rank per requested GPU on each node (one per node for
    `gpu=0`), every rank seeing all of its node's GPUs.
    """

    nodes: int
    tasks_per_node: int
    gpus_per_node: int
    cpus_per_task: int
    memory_mb: int | None
    distributed: bool

    @property
    def gpus(self) -> int:
        """GPUs of the whole job."""
        return self.nodes * self.gpus_per_node

    @property
    def cpus(self) -> int:
        """CPUs of the whole job."""
        return self.nodes * self.tasks_per_node * self.cpus_per_task

    @property
    def tasks(self) -> int:
        """Ranks of the whole job."""
        return self.nodes * self.tasks_per_node


class InvalidShapeError(ValueError):
    """A request Slurm would accept but could never start on this Platform."""

    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


class ShapeMemoryUnsetError(InvalidShapeError):
    """
    A distributed call without `memory=` on a Platform whose operator has not set
    `MEMORY_PER_GPU`.
    """

    def __init__(self):
        super().__init__(
            "shape_memory_unset",
            "Distributed calls (nodes=) need a deliberate memory request per node: "
            "memory= on the call, or the Platform's memory per GPU (per CPU for a "
            "CPU-only call), which is not configured; without either every node would get "
            "the worker script's default memory. Set memory= (for example memory='64G'), "
            "or the operator must set NEST_SLURM_MEMORY_PER_GPU or _MEMORY_PER_CPU (or "
            "NEST_PLATFORM_<ID>_MEMORY_PER_GPU or _MEMORY_PER_CPU)",
        )


BATCH_SCRIPT_LIMIT = 4 * 1024 * 1024
"""The largest batch script, in bytes, a CPU-only Platform reads and checks: Slurm's
own default `max_script_size`."""

BATCH_COMMAND_LIMIT = 100 * 1024
"""Most bytes of a batch job's command that come from its caller
([`backends.slurm.batch_command_bytes`]). Linux takes 128 KiB in one argument, which the
whole command is to `ssh`; the rest is for what Nest adds."""


def batch_command_bytes(
    workdir: str, script: str, script_args: Iterable[str], options: Iterable[str]
) -> int:
    """
    The bytes a caller's values take in the remote command of a batch job, quoted as
    [`backends.slurm.SlurmBackend.submit`] quotes them. A CPU-only Platform's command names
    the script twice.
    """
    values = (workdir, script, script, *script_args, *options)
    return sum(len(shlex.quote(value).encode()) + 1 for value in values)


# The comment prefixes sbatch reads options from: `#SBATCH`, and the deprecated
# `#SLURM` it still parses (with a warning).
_DIRECTIVE_MAGIC = ("#SBATCH", "#SLURM")
# The other script formats sbatch translates into its own options unless given
# `--ignore-pbs` (`xlate_batch_script`): lines beginning, at their first column and
# in this case, with `#PBS` or `#BSUB`, anywhere in the script.
_TRANSLATED_MAGIC = ("#PBS", "#BSUB")
# Long options whose value lists GRES/TRES (`gpu:1`, `gres/gpu:1`), matched as getopt
# does, by any unambiguous prefix of at least `--gr`/`--tr`.
_GRES_OPTIONS = ("--gres", "--tres-per-task", "--tres-bind")
# The strict directive grammar of a Platform without GPUs: after the prefix, tokens
# separated by spaces or tabs only, each `-x`, `--name` or `--name=value`, or a bare
# value (not starting with `-`) for the option just before it.
_DIRECTIVE_CHARACTERS = re.compile(r"[A-Za-z0-9._:,=/@%+ \t-]*")
_SHORT_OPTION = re.compile(r"-[A-Za-z0-9]")
_LONG_OPTION = re.compile(r"--([A-Za-z0-9][A-Za-z0-9-]*)(?:=([A-Za-z0-9._:,=/@%+-]+))?")
_DIRECTIVE_VALUE = re.compile(r"[A-Za-z0-9._:,=/@%+][A-Za-z0-9._:,=/@%+-]*")


def _gpu_gres(item: str) -> bool:
    """Whether one GRES/TRES list item (`gpu:2`, `shard:1`, `gres/mps:50`, or the TRES
    `type/name=count` form, `gres/gpu=1`, `gres/gpu:a100=1`) is of the GPU family
    ([`backends.slurm.GPU_GRES_NAMES`]), whatever its count or type."""
    item = item.strip().removeprefix("gres/").removeprefix("gres:")
    return re.split(r"[:=]", item, maxsplit=1)[0] in GPU_GRES_NAMES


# The blanks of C's `isspace`, which sbatch uses to split arguments.
_C_SPACE = " \t\n\v\f\r"
# Characters a batch script on a Platform without GPUs may not contain: sbatch reads
# lines and arguments around them differently from a plain `\n` split, and NUL
# ends a C string early.
_UNSUPPORTED_SCRIPT_CHARACTERS = frozenset("\r\v\f\0")


def batch_script_unsupported_character(text: str) -> tuple[str, int] | None:
    """
    The first character of a batch script that a Platform without GPUs refuses
    (`\r`, including a DOS `\r\n` line end, `\v`, `\f` or NUL), escaped, with its
    1-based line number (lines split on `\n`, as sbatch splits them); `None` when the
    script has none, so the directive checks read it exactly as sbatch does.
    """
    for number, line in enumerate(text.split("\n"), start=1):
        for character in line:
            if character in _UNSUPPORTED_SCRIPT_CHARACTERS:
                return repr(character)[1:-1], number
    return None


def batch_script_translated_directives(text: str) -> tuple[str, ...]:
    """
    The other schedulers' directive prefixes a batch script uses that `sbatch` would
    translate into its own options (`#PBS`, `#BSUB`), matched as `sbatch` matches
    them: a line beginning with the prefix, in that case, anywhere in the script.
    A Platform without GPUs refuses them rather than check a second grammar.

    Returns:
        `tuple[str, ...]`: Each prefix found, once, in order.
    """
    found: list[str] = []
    for line in text.split("\n"):
        for magic in _TRANSLATED_MAGIC:
            if line.startswith(magic) and magic not in found:
                found.append(magic)
    return tuple(found)


def _directive_lines(text: str) -> Iterator[tuple[int, str]]:
    """Each `#SBATCH`/`#SLURM` line of a script, anywhere in it (lines split on `\n`
    only, as sbatch splits them), as its 1-based number and the text after the prefix.
    A prefix after leading blanks counts too, though sbatch ignores it."""
    for number, line in enumerate(text.split("\n"), start=1):
        stripped = line.lstrip(_C_SPACE)
        magic = next((m for m in _DIRECTIVE_MAGIC if stripped.startswith(m)), None)
        if magic is not None:
            yield number, stripped[len(magic) :]


def _directive_options(rest: str) -> list[tuple[str, str | None, str]] | str:
    """
    The options of one directive line (the text after its prefix) under the strict
    grammar, as `(name, value, as written)`: a name is `-x` or `--name`, and a value
    is `--name=value`'s or a bare token's. A bare value binds to the option right
    before it when that option has no value yet (`-x value`, `--name value`); any
    other bare token is refused. Returns why the line is refused instead, when it
    has a character outside the grammar (`\\`, quotes, `` ` ``, `$`, `#`, ...) or a
    token that is none of these forms.
    """
    if not _DIRECTIVE_CHARACTERS.fullmatch(rest):
        bad = next(c for c in rest if not _DIRECTIVE_CHARACTERS.fullmatch(c))
        return f"the character {repr(bad)[1:-1]!r}"
    options: list[tuple[str, str | None, str]] = []
    bindable = False
    for token in re.split(r"[ \t]+", rest.strip(" \t")) if rest.strip(" \t") else ():
        if _SHORT_OPTION.fullmatch(token):
            options.append((token, None, token))
            bindable = True
        elif match := _LONG_OPTION.fullmatch(token):
            options.append((f"--{match[1]}", match[2], token))
            bindable = match[2] is None
        elif bindable and _DIRECTIVE_VALUE.fullmatch(token):
            name, _, written = options[-1]
            options[-1] = (name, token, f"{written} {token}")
            bindable = False
        else:
            return f"the token {token!r}"
    return options


def batch_script_unsupported_directive(text: str) -> tuple[int, str] | None:
    """
    The first `#SBATCH`/`#SLURM` line, anywhere in a batch script, that the strict
    grammar of a Platform without GPUs refuses (see `_directive_options`), as its
    1-based number and why; `None` when every directive line is in the grammar.
    """
    for number, rest in _directive_lines(text):
        parsed = _directive_options(rest)
        if isinstance(parsed, str):
            return number, parsed
    return None


# The only directive options a batch script may use on a Platform without GPUs, by
# exact spelling (no getopt abbreviations), and whether each takes a value. Closed by
# default: partition, account, exclusivity, node selection, reservations and every
# GRES/GPU/TRES option are refused, and the list is widened only through an issue.
_ALLOWED_DIRECTIVE_OPTIONS: dict[str, bool] = {
    **dict.fromkeys(("-J", "--job-name"), True),
    **dict.fromkeys(("-N", "--nodes"), True),
    **dict.fromkeys(("-n", "--ntasks"), True),
    "--ntasks-per-node": True,
    **dict.fromkeys(("-c", "--cpus-per-task"), True),
    "--mem": True,
    "--mem-per-cpu": True,
    **dict.fromkeys(("-t", "--time"), True),
    **dict.fromkeys(("-o", "--output"), True),
    **dict.fromkeys(("-e", "--error"), True),
    **dict.fromkeys(("-a", "--array"), True),
    **dict.fromkeys(("-d", "--dependency"), True),
    "--open-mode": True,
    "--mail-type": True,
    "--mail-user": True,
    "--comment": True,
    "--signal": True,
    "--requeue": False,
    "--no-requeue": False,
    **dict.fromkeys(("-D", "--chdir"), True),
    "--export": True,
}


def batch_script_unsupported_option(text: str) -> tuple[int, str, str] | None:
    """
    The first directive option, on any `#SBATCH`/`#SLURM` line in the strict grammar,
    that a Platform without GPUs does not allow: its 1-based line number, the option
    as written, and why (not on the allowlist, which matches names exactly; a value
    on a flag; no value where one is needed; or an `--export` item naming a Slurm
    input variable, `SBATCH_*`, `SLURM_*`, `SALLOC_*` or `SRUN_*`). `None` when every option is
    allowed. Lines outside the grammar are left to
    [`backends.slurm.batch_script_unsupported_directive`].
    """
    for number, rest in _directive_lines(text):
        parsed = _directive_options(rest)
        if isinstance(parsed, str):
            continue
        for name, value, written in parsed:
            takes_value = _ALLOWED_DIRECTIVE_OPTIONS.get(name)
            if takes_value is None:
                return number, name, "is not allowed"
            if takes_value and value is None:
                return number, name, "needs a value"
            if not takes_value and value is not None:
                return number, written, "takes no value"
            if name == "--export" and value is not None:
                # Only the job's own environment, but its `sbatch`/`srun` would read
                # them; the submission environment carries none either.
                for item in value.split(","):
                    variable = item.split("=", 1)[0]
                    if re.fullmatch(_SCHEDULER_NAME, variable):
                        return number, name, f"names the Slurm variable {variable}"
    return None


def batch_script_gpu_requests(text: str) -> tuple[str, ...]:
    """
    The directives of a batch script that ask for GPUs: every `#SBATCH` line, and
    every line of sbatch's deprecated but still parsed `#SLURM` form, anywhere in the
    script, read with the strict grammar (see `_directive_options`). A directive
    asks for GPUs when it names a `--gpu*` option (or any long option with `gpu` in
    its name, such as `--mem-per-gpu`), `-G` (`-G 1`), or a GRES/TRES list with an
    item of the GPU family, `gpu`, `shard` or `mps` (`--gres=gpu:2`, `--gres gpu:1`,
    `--gres=tmp:1,gpu:1`, `--gres=gpu:0,shard:1`, `--gres=mps:50`,
    `--tres-per-task=gres/gpu:1`). A line outside the grammar counts as one, whole:
    it cannot be read, so it is never taken to ask for none.

    Returns:
        `tuple[str, ...]`: Each GPU-requesting option, as written, in order.
    """
    found: list[str] = []
    for _, rest in _directive_lines(text):
        parsed = _directive_options(rest)
        if isinstance(parsed, str):
            found.append(rest.strip(_C_SPACE))
            continue
        for name, value, written in parsed:
            lowered = name.lower()
            if (
                name == "-G"
                or "gpu" in lowered
                # sbatch's alias of `--ntasks-per-gpu`.
                or lowered == "--ntasks-per-tres"
                or (
                    len(lowered) >= 4
                    and any(o.startswith(lowered) for o in _GRES_OPTIONS)
                    and any(_gpu_gres(item) for item in (value or "").lower().split(","))
                )
            ):
                found.append(written)
    return tuple(found)


_SCRUB_NAMES = (
    "unalias",
    "unset",
    "command",
    "printf",
    "[",
    "test",
    "env",
    "sed",
    "awk",
    "false",
    "grep",
    "echo",
    "cd",
    "mkdir",
    "mktemp",
    "trap",
    "rm",
    "cat",
    "sbatch",
)
"""The names a Platform without GPUs' submission command calls, all through
`command`: any shell function of the same name is removed first (see
[`backends.slurm._scheduler_unmask`])."""


def _scheduler_unmask() -> str:
    """
    The first line of a Platform without GPUs' submission command, ending in a
    newline: it removes every alias (`\\unalias -a`) and every shell function named
    as one of `_SCRUB_NAMES` (`\\unset -f`), and sets `nest_unmasked=1` only when
    both succeed; [`backends.slurm._scheduler_scrub`] refuses otherwise. Every
    command after it is called through `command`, which no alias or function of the
    same name can stand in for. That, not `unalias`, is what holds in zsh, which
    expands aliases as it parses the whole command string, before this line runs;
    dash and bash read the string a line at a time, so there `unalias` applies to
    the rest. zsh is switched to its `sh` emulation first, where `unset -f` of a
    name that is no function succeeds and `command` runs builtins, as in dash and
    bash (which have no `emulate`, so that step is not checked). Not a boundary:
    the account's own rc files run before any of this (see the CPU-only Platforms
    documentation).
    """
    return (
        "\\builtin emulate sh 2>/dev/null; nest_unmasked= && \\unalias -a && "
        f"\\unset -f {shlex.join(_SCRUB_NAMES)} && nest_unmasked=1\n"
    )


def _scheduler_scrub() -> str:
    """
    The shell fragment, ending in `&& `, that unsets every exported Slurm input
    variable (`SBATCH_*`, `SLURM_*`, `SALLOC_*`, `SRUN_*`; not `SLURM_CONF`) before a
    Platform without GPUs runs `sbatch`, so the submission environment cannot add a
    GPU request (`SBATCH_GRES=gpu:1`) nor pass one to the job's own commands. It
    calls everything through `command`, after
    [`backends.slurm._scheduler_unmask`] removed the aliases and functions of those
    names. Fails closed, before the submission marker, so `sbatch` provably never
    ran: if that removal failed, if the environment cannot be listed (`env` fails or
    prints nothing, before the unset or for the final check), if any variable
    cannot be unset (a read-only one) or is still set afterwards, or if the final
    check does not positively report that none is left (`awk` printing `clear`):
    a failing tool is never read as an empty result.
    """
    names = shlex.quote(f"s/^({_SCHEDULER_NAME})=.*/\\1/p")
    # Prints `clear` (and exits 0) only when no variable is left: no other outcome,
    # a failure with any status included, is read as their absence.
    clear = shlex.quote(
        f"/^{_SCHEDULER_NAME}=/ && !/^{_KEPT_SCHEDULER_VARIABLE}=/ {{ left = 1 }} "
        'END { if (!left) print "clear" }'
    )
    refused = shlex.quote(
        "nest: the Slurm input variables (SBATCH_*, SLURM_*, SALLOC_*, SRUN_*) could "
        "not be cleared from the submission environment; nothing was submitted"
    )
    listed = 'nest_env=$(command env) && command [ -n "$nest_env" ]'
    # The listing is fed to sed and awk as a here-document, not through a pipe, so
    # each capture's status is that tool's own.
    listing = "<<NEST_ENV\n$nest_env\nNEST_ENV\n)"
    # Each step's status is checked: the unmasking, the listing, the names sed found
    # in it, every unset, and the final listing and verdict. The names are letters,
    # digits and `_` only, so splitting them needs no command.
    return (
        '{ { command [ "$nest_unmasked" = 1 ] && '
        f"{listed} && "
        f"nest_names=$(command sed -n -E {names} {listing} && "
        "nest_failed= && "
        "for nest_var in $nest_names; do "
        f'command [ "$nest_var" = {_KEPT_SCHEDULER_VARIABLE} ] || '
        'command unset "$nest_var" || nest_failed=1; '
        f'done && command [ -z "$nest_failed" ] && {listed} && '
        f"nest_verdict=$(command awk {clear} {listing} && "
        'command [ "$nest_verdict" = clear ]; } '
        f"|| {{ command printf '%s\\n' {refused} >&2; command false; }}; }} && "
    )


def worker_shape(
    gpu: int, cpu: int, nodes: int, policy: JobShapePolicy, memory_mb: int | None = None
) -> WorkerShape:
    """
    The allocation of a worker job for a request's `gpu`, `cpu`, `nodes` (`0`: a
    single process, not distributed) and `memory_mb` under the Platform's site
    values.

    `0` GPUs or CPUs take the worker script's default (one each), except that a
    CPU-only call (`gpu=0`) on the Platform's CPU partition, or on any partition of a
    CPU-only Platform (`policy.gpu_free`), holds no GPU and is submitted with
    `--gpus-per-node=0`, distributed or not; a distributed rank with `0` CPUs takes the Platform's
    `DISTRIBUTED_CPUS`. Memory per node is, in order: the call's own `memory_mb`
    (`@nest.remote(memory=...)`); for a CPU-only call, the node's CPUs times
    `MEMORY_PER_CPU`, when set; else the node's requested GPUs (the worker's default
    one for a CPU-only call, held or not) times `MEMORY_PER_GPU`, when set;
    otherwise no `--mem` is passed and the worker script's `#SBATCH --mem` applies,
    which [`backends.slurm.check_worker_shape`] refuses for a distributed call.
    """
    if gpu < 0 or cpu < 0 or nodes < 0:
        raise ValueError("Resource counts cannot be negative")
    if memory_mb is not None and memory_mb < 1:
        raise ValueError("Memory must be positive")
    if gpu and policy.no_gpus:
        # Admission refuses it first (platform_has_no_gpu); never submitted.
        raise ValueError("A Platform without GPUs cannot run a call with GPUs")
    distributed = nodes > 0
    gpus_per_node = gpu or (0 if policy.gpu_free else WORKER_DEFAULT_GPUS)
    if distributed:
        tasks_per_node = gpu or 1
        cpus_per_task = cpu or policy.distributed_cpus
    else:
        tasks_per_node = 1
        cpus_per_task = cpu or WORKER_DEFAULT_CPUS
    if memory_mb is not None:
        memory = memory_mb
    elif gpu == 0 and policy.memory_per_cpu_mb is not None:
        memory = tasks_per_node * cpus_per_task * policy.memory_per_cpu_mb
    elif policy.memory_per_gpu_mb is not None:
        # A CPU-only call keeps the default GPU's memory even where it holds no GPU.
        memory = (gpu or WORKER_DEFAULT_GPUS) * policy.memory_per_gpu_mb
    else:
        memory = None
    return WorkerShape(
        nodes=max(nodes, 1),
        tasks_per_node=tasks_per_node,
        gpus_per_node=gpus_per_node,
        cpus_per_task=cpus_per_task,
        memory_mb=memory,
        distributed=distributed,
    )


def check_worker_shape(shape: WorkerShape, policy: JobShapePolicy) -> None:
    """
    Refuses a shape the Platform could never start. Validity only: how much may run
    at once is left to Slurm's account and QoS limits, which make an oversized job
    pend forever (`QOSMaxGRESPerAccount`) instead of rejecting it.

    Raises:
        [`backends.slurm.ShapeMemoryUnsetError`]: If the call is distributed with
            no `memory=` and the Platform has no `MEMORY_PER_GPU`, so no node would
            get a deliberate memory request.
        [`backends.slurm.InvalidShapeError`]: If the job needs more GPUs than one job
            can hold (`MAX_GPUS`), more CPUs on a node than it has (`CPUS_PER_NODE`),
            or more nodes than the partition has (`MAX_NODES`); or, on a CPU-only
            Platform, more memory per node than its CPUs on the node may hold
            (`shape_memory_per_cpu`: CPUs times `MEMORY_PER_CPU`, which such a site
            fixes per partition and enforces by refusing the job).
    """
    if shape.distributed and shape.memory_mb is None:
        raise ShapeMemoryUnsetError()
    if policy.max_gpus is not None and shape.gpus > policy.max_gpus:
        raise InvalidShapeError(
            "shape_gpus",
            f"The job needs {shape.gpus} GPUs ({shape.nodes} node(s) x {shape.gpus_per_node}), "
            f"but at most {policy.max_gpus} can ever be allocated to one job on this "
            "Platform; Slurm would queue it forever",
        )
    node_cpus = shape.tasks_per_node * shape.cpus_per_task
    if policy.cpus_per_node is not None and node_cpus > policy.cpus_per_node:
        raise InvalidShapeError(
            "shape_cpus_per_node",
            f"Each node needs {node_cpus} CPUs ({shape.tasks_per_node} task(s) x "
            f"{shape.cpus_per_task}), but a node has {policy.cpus_per_node}; request fewer "
            "CPUs per task",
        )
    if policy.max_nodes is not None and shape.nodes > policy.max_nodes:
        raise InvalidShapeError(
            "shape_nodes",
            f"The job asks for {shape.nodes} nodes, but the partition has {policy.max_nodes}",
        )
    per_cpu = policy.memory_per_cpu_mb
    if (
        policy.no_gpus
        and per_cpu is not None
        and shape.memory_mb is not None
        and shape.memory_mb > node_cpus * per_cpu
    ):
        # Refused, never clamped: a smaller allocation than asked for would fail later
        # and less clearly, out of memory.
        raise InvalidShapeError(
            "shape_memory_per_cpu",
            f"memory= asks for {shape.memory_mb}M per node, but on this CPU-only Platform "
            f"memory comes with CPUs: {per_cpu}M per CPU, so {node_cpus} CPU(s) per node "
            f"hold at most {node_cpus * per_cpu}M. Ask for more CPUs (cpu=) or less memory, "
            "or leave memory unset to get exactly that",
        )


_BUNDLE_VERIFY = r"""
verify_bundle() {
    # $1: directory, $2: bundle ID. Succeeds only for an exact, complete copy.
    [ -f "$1/SHA256SUMS" ] && [ ! -L "$1" ] || return 1
    [ "$(sha256sum < "$1/SHA256SUMS" | cut -d' ' -f1)" = "$2" ] || return 1
    (cd "$1" && sha256sum --quiet --strict --check SHA256SUMS) >/dev/null 2>&1 || return 1
    [ -z "$(find "$1" ! -type f ! -type d -print -quit)" ] || return 1
    [ -z "$(find "$1" -perm -0002 -print -quit)" ] || return 1
    [ "$(find "$1" -type f | wc -l)" -eq "$(( $(wc -l < "$1/SHA256SUMS") + 1 ))" ] || return 1
}
"""
"""Shell function the Controller and the worker use to verify a staged bundle: the
ID, every checksum, no symlinks or special files, nothing world-writable, and no file
`SHA256SUMS` does not list."""

_BUNDLE_STAGED = "nest-bundle: staged"
_BUNDLE_ABSENT = "nest-bundle: absent"
_BUNDLE_MISMATCH = "nest-bundle: mismatch"
_BUNDLE_UPLOAD_MISMATCH = "nest-bundle: upload-mismatch"
_BUNDLE_REMOVED = "nest-bundle: removed "
_EXIT_MISMATCH = 65
_EXIT_UPLOAD_MISMATCH = 66
_EXIT_GUARD = 67
_EXIT_LEASE_BUSY = 68
BUNDLE_UPLOAD_TIMEOUT = 600
"""Seconds allowed for a bundle upload (at least `ssh_timeout`): it moves ~20 MB."""
BUNDLE_RETRY_AFTER = 60
"""Seconds after a failed staging before submissions try it again, instead of each
waiting for its own upload."""


@dataclass
class _BundleStaging:
    """Whether a backend's worker bundle is staged; shared by its endpoint copies."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    staged: bool = False
    archive: bytes | None = None
    failed_at: float | None = None
    failure: InfrastructureError | None = None


@dataclass(frozen=True)
class BundleStatus:
    """
    The state of a Platform's staged worker bundle, as diagnostics report it.

    Attributes:
        bundle_id (`str`): The Controller's bundle ID; empty without a bundle.
        directory (`str`): Where jobs run it from (or the legacy checkout).
        state (`str`): `staged`, `absent`, `mismatch`, or `legacy` (no bundle set).
        detail (`str`): What to do about it, in one sentence.
    """

    bundle_id: str
    directory: str
    state: str
    detail: str


BUILD_LOG_TAIL_BYTES = 8 * 1024
"""Bytes read from the end of a failed environment build's log for its excerpt."""

BUILD_LOG_TAIL_LINES = 40
"""Most lines a build log excerpt keeps (see [`backends.slurm.build_log_excerpt`])."""

BUILD_LOG_TAIL_CHARS = 2000
"""Most characters a build log excerpt keeps."""

_SGR = re.compile(r"\x1b\[[0-9;:]*m")
"""A colour/weight sequence (`ESC [ … m`): the one terminal sequence a build log keeps (#381)."""
_TERMINAL_CONTROL = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI, SGR included (kept by `_strip_terminal_control`)
    r"|\x1b[\]PX^_][^\x07\x1b\n]*(?:\x07|\x1b\\)?"  # OSC (links too), DCS, SOS, PM, APC
    r"|\x1b[ -/]*[0-~]?"  # other escapes, or a lone ESC
    r"|[\x00-\x08\x0b-\x1f\x7f]"
)


def _strip_terminal_control(text: str, *, keep_sgr: bool) -> str:
    """`text` without terminal control sequences; SGR colour sequences stay when `keep_sgr`."""
    return _TERMINAL_CONTROL.sub(
        lambda m: m.group(0) if keep_sgr and _SGR.fullmatch(m.group(0)) else "", text
    )


_URL_USERINFO = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@")
_GITHUB_TOKEN = re.compile(r"(gh[opsur]_|github_pat_)[A-Za-z0-9_]+")
_AUTHORIZATION_HEADER = re.compile(r"(?im)\b((?:proxy-)?authorization\s*[:=]\s*)\S.*$")
_QUERY_CREDENTIAL = re.compile(
    r"(?i)([?&;](?:[a-z0-9_.-]*(?:token|password|passwd|secret|signature|sig|key|auth|"
    r"credential)s?)=)[^&;#\s'\"]+"
)
_HOME_DIRECTORY = re.compile(r"/(home|Users)/[^/\s:'\"]+")


def build_log_excerpt(
    data: bytes,
    *,
    truncated: bool,
    paths: tuple[str, ...] = (),
    names: tuple[str, ...] = (),
) -> str | None:
    """
    The last lines of a failed environment build's log (`env-<job>.out`) as they
    may be returned to the call's own Project (#234): never the whole log.

    The build runs as the Platform's service user in its shared work directory, so
    the excerpt hides what is not the caller's: each of `paths` (the work
    directories) becomes `<workdir>`, any `/home/<name>` becomes `/home/<user>`,
    and each of `names` (the Slurm accounts and the HPC user) becomes `<hidden>`
    where it stands as a word. URL credentials and GitHub tokens are masked as the
    build script masks them, as are `Authorization` header values and credential
    query parameters (`?token=`, `&password=`, `api_key=` and the like), and every
    secret this Controller knows of (see
    [`_logging.redact`]) as `***`. Terminal control sequences are removed, except
    SGR colour sequences (`ESC [ … m`), which the Console renders (#381).

    Args:
        data (`bytes`): The end of the log as read.
        truncated (`bool`): The log is longer than `data`, so its first line may be
            partial and is dropped.
        paths (`tuple[str, ...]`, *optional*): Directories to hide.
        names (`tuple[str, ...]`, *optional*): Account and user names to hide.

    Returns:
        `str | None`: At most [`backends.slurm.BUILD_LOG_TAIL_LINES`] whole lines
            and [`backends.slurm.BUILD_LOG_TAIL_CHARS`] characters, or `None` when
            nothing is left. When even the last line is longer than
            `BUILD_LOG_TAIL_CHARS`, the excerpt is instead that line's last
            `BUILD_LOG_TAIL_CHARS` characters (the end, where a command usually
            prints its error), so it may start mid-line; masking has already run.
    """
    text = data.decode("utf-8", errors="replace")
    if truncated:
        text = text.partition("\n")[2]

    def mask(text: str) -> str:
        for path in sorted(
            {p.rstrip("/") for p in paths if p and p.strip("/")}, key=len, reverse=True
        ):
            text = text.replace(path, "<workdir>")
        text = _HOME_DIRECTORY.sub(r"/\1/<user>", text)
        for name in sorted({n for n in names if n and len(n) > 1}, key=len, reverse=True):
            text = re.sub(rf"(?<![\w.-]){re.escape(name)}(?![\w-])", "<hidden>", text)
        text = _URL_USERINFO.sub(r"\1***@", text)
        text = _GITHUB_TOKEN.sub(r"\1***", text)
        text = _AUTHORIZATION_HEADER.sub(r"\1***", text)
        text = _QUERY_CREDENTIAL.sub(r"\1***", text)
        text = redact(text)
        return text

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    plain = mask(_strip_terminal_control(text, keep_sgr=False))
    # Colour is kept (#381) only where masking leaves the same visible text: a secret that a colour
    # sequence splits is not found in the coloured line, so that line falls back to the plain one.
    coloured = mask(_strip_terminal_control(text, keep_sgr=True)).split("\n")
    plain_lines = plain.split("\n")
    if len(coloured) == len(plain_lines):
        text = "\n".join(
            c if _SGR.sub("", c) == p else p for c, p in zip(coloured, plain_lines, strict=True)
        )
    else:
        text = plain
    lines = [line.rstrip() for line in text.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    lines = lines[-BUILD_LOG_TAIL_LINES:]
    while lines and sum(len(line) + 1 for line in lines) - 1 > BUILD_LOG_TAIL_CHARS:
        lines.pop(0)
    while lines and not lines[0]:
        lines.pop(0)
    if not lines:
        last = plain.strip()[-BUILD_LOG_TAIL_CHARS:]
        return last or None
    return "\n".join(lines)


@dataclass(frozen=True)
class BuildEvent:
    """
    One step of an environment build, as [`backends.slurm.BuildProgress`] reports it.

    Attributes:
        kind (`str`): `cache_hit` (ready already; no job), `submitting` (the
            build's `sbatch` is about to run), `submitted` (it returned
            `job_id`), `running` (Slurm first reported the job started),
            `succeeded` (it finished and the environment is ready) or `failed`
            (Slurm reported a failure state, or it finished without a ready
            environment). A build whose outcome is lost reports nothing more.
        environment_id (`str`): The environment's 64-hex directory name.
        job_id (`int | None`): The build job, once known.
        reason (`str | None`): Why it failed, for `failed`.
        log_tail (`str | None`): The sanitized last lines of the build's log
            ([`backends.slurm.build_log_excerpt`]), for a `failed` build Slurm
            reported, when they could be read.
    """

    kind: str
    environment_id: str
    job_id: int | None = None
    reason: str | None = None
    log_tail: str | None = None


class BuildProgress:
    """
    Follows one environment build for [`backends.slurm.SlurmBackend.prepare_environment_bytes`].

    Args:
        before_submit (`Callable[[], None]`, *optional*): Called after staging and
            the readiness check, immediately before the build's `sbatch`. An
            exception it raises propagates with no build job submitted.
        observer (`Callable[[BuildEvent], None]`, *optional*): Told each
            [`backends.slurm.BuildEvent`]. It only observes: an exception it
            raises is logged and never changes the build.

    Attributes:
        started (`bool`): A build submission began, so a build job may exist.
        job_id (`int | None`): The build's Slurm job ID, once `sbatch` returned it.
        done (`bool`): The build job reached a final state Slurm reported.
        environment_id (`str | None`): The environment checked or built.
    """

    def __init__(
        self,
        before_submit: Callable[[], None] | None = None,
        observer: Callable[[BuildEvent], None] | None = None,
    ) -> None:
        self.before_submit = before_submit
        self.observer = observer
        self.started = False
        self.job_id: int | None = None
        self.done = False
        self.environment_id: str | None = None

    def _notify(self, kind: str, reason: str | None = None, log_tail: str | None = None) -> None:
        if self.observer is None or self.environment_id is None:
            return
        try:
            self.observer(BuildEvent(kind, self.environment_id, self.job_id, reason, log_tail))
        except Exception:
            logger.exception("Environment build observer failed event=%s", kind)

    def cache_hit(self, environment_id: str) -> None:
        self.environment_id = environment_id
        self._notify("cache_hit")

    def submitting(self, environment_id: str | None = None) -> None:
        if environment_id is not None:
            self.environment_id = environment_id
        if self.before_submit is not None:
            self.before_submit()
        self.started = True
        self._notify("submitting")

    def submitted(self, job_id: int) -> None:
        self.job_id = job_id
        self._notify("submitted")

    def running(self) -> None:
        self._notify("running")

    def finished(self) -> None:
        self.done = True

    def succeeded(self) -> None:
        self._notify("succeeded")

    def failed(self, reason: str, log_tail: str | None = None) -> None:
        self._notify("failed", reason, log_tail)

    @property
    def may_be_running(self) -> bool:
        """Whether a build job may exist that Slurm has not reported finished."""
        return self.started and not self.done


ENVIRONMENT_USE_MARK = ".last-used"
"""The file in an environment's directory whose modification time is its last use:
renewed by every cache hit, read by environment GC."""
ENVIRONMENT_GC_LOCK = ".gc.lock"
"""The lock in `environments/` that cache hits hold shared and environment GC exclusively."""
ENVIRONMENT_GC_TRASH = ".gc-trash"
"""Where environment GC moves what it removes, under the lock, before deleting it."""
MAX_LISTED_ENVIRONMENTS = 20000
"""Most environments one GC pass lists."""
GC_RUNTIME_LINES_PER_ENVIRONMENT = 16
"""Stale runtimes one GC command removes at most per idle environment, and so
the most runtime lines its answer holds per idle environment. The command counts
its moves and is left at this many; the rest stay for a later pass. The answer's
limit is sized with the same number, so it cannot overflow on runtime lines."""
MAX_GC_CHUNK = 400
"""Most idle environments one GC command considers, so its command line stays far
below the kernel's limit on one argument (128 KiB)."""


@dataclass
class EnvironmentCollection:
    """
    What one environment GC pass did on the login node.

    Attributes:
        removed (`list[str]`): Environments removed whole.
        runtimes (`list[tuple[str, str]]`): Stale runtimes removed, by environment
            and runtime ID.
        kept (`dict[str, str]`): Expired environments kept, with why: `unmarked`
            (no use mark), `recent` (used within the period), `absent` or `otherfs`
            (it or its `runtimes` is on another file system than the trash; also for an
            `idle` one).
        stranded (`list[tuple[str, str | None]]`): Environments, or runtimes of one, that
            were moved or copied away and are not back for certain. They stay in the trash
            for a day. The command ends at the first one.
        image_unreadable (`bool`): No runtime was considered: the image could not
            be read, or was replaced within the period.
        done (`bool`): The pass finished.
    """

    removed: list[str] = field(default_factory=list)
    runtimes: list[tuple[str, str]] = field(default_factory=list)
    kept: dict[str, str] = field(default_factory=dict)
    stranded: list[tuple[str, str | None]] = field(default_factory=list)
    image_unreadable: bool = False
    done: bool = False


class SlurmBackend:
    """
    The shared Slurm execution core: stages files and manages Slurm jobs.

    Every remote command runs through a [`backends.transport.SlurmTransport`],
    which owns the connection. The default is the Controller's own noninteractive
    SSH ([`backends.transport.ControllerSSHTransport`], trusted Mode A), exactly as
    before. Operations a transport cannot perform without the user's live session
    raise [`errors.SessionUnavailableError`] before any command runs.
    """

    def __init__(self, config: SlurmConfig, transport: SlurmTransport | None = None):
        """
        Stores the backend configuration without connecting to the cluster.

        Args:
            config ([`backends.slurm.SlurmConfig`]): Slurm defaults, paths and, for
                the default transport, SSH settings.
            transport ([`backends.transport.SlurmTransport`], *optional*): Runs the
                remote commands. Defaults to the Controller's SSH from `config`.

        Raises:
            `ValueError`: If a user-owned transport is paired with a configuration
                carrying Controller SSH credentials, which it must never reach.
        """
        if transport is None:
            transport = ControllerSSHTransport(config)
        elif transport.capabilities.execution_authority != ExecutionAuthority.CONTROLLER_OWNED and (
            config.ssh_mode != "A" or config.identity_file or config.known_hosts_file
        ):
            raise ValueError(
                "A user-owned transport cannot use Controller SSH credentials; "
                "give it a configuration without ssh_mode B, identity_file or "
                "known_hosts_file"
            )
        self.config = config
        self.transport = transport
        self._bundle = _BundleStaging()

    @property
    def capabilities(self) -> TransportCapabilities:
        """What the transport can do: authority, interaction and offline limits."""
        return self.transport.capabilities

    def for_endpoint(self, host: str, port: int | None) -> SlurmBackend:
        """
        The same backend connected to another approved login node.

        Only the host and port change: the transport's identity, credentials,
        host-key file and every Slurm default stay the same.

        Raises:
            `ValueError`: If `host` is not one of `allowed_hosts` (or the configured
                host, when no list is set).
        """
        allowed = self.config.allowed_hosts or (self.config.ssh_host,)
        if host not in allowed:
            raise ValueError(f"SSH host {host!r} is not an approved login node")
        if (host, port) == (self.config.ssh_host, self.config.ssh_port):
            return self
        backend = SlurmBackend(
            replace(self.config, ssh_host=host, ssh_port=port),
            self.transport.for_endpoint(host, port),
        )
        # Login nodes share the work directory: one staging serves every endpoint.
        backend._bundle = self._bundle
        return backend

    def _require_session(self, operation: Operation, job_id: int | None = None) -> None:
        """
        Refuses an operation the transport cannot perform now, before any command.

        Raises:
            [`errors.SessionUnavailableError`]: If the user's session is not active
                and the transport cannot perform `operation` offline.
        """
        transport = self.transport
        capabilities = transport.capabilities
        if capabilities.allows_offline(operation) or transport.session_active():
            return
        how = (
            "Reconnect from an interactive terminal to answer the HPC password and MFA "
            "prompts, then try again."
            if capabilities.interactive_required
            else "Reconnect the session, then try again."
        )
        raise SessionUnavailableError(
            f"Slurm {operation} needs an active {capabilities.execution_authority} SSH "
            f"session to {transport.target}, and none is available. {how} Nest does not "
            "use the Controller's SSH instead.",
            job_id=job_id,
            interactive_required=capabilities.interactive_required,
            operation=str(operation),
        )

    @property
    def build_container_executable(self) -> str:
        """
        The container executable environment builds run: the Platform's
        `ENV_BUILD_APPTAINER` when the operator set it, which overrides for builds only,
        otherwise its `CONTAINER_EXECUTABLE`. With neither set it is `apptainer`, the
        build script's argument as before.
        """
        return self.config.shape.env_build_apptainer or self.config.container_executable

    def worker_script(self, name: str = "worker.sbatch") -> str:
        """
        The path of a batch script the Controller submits. Runs no command.

        Args:
            name (`str`, *optional*, defaults to `"worker.sbatch"`): `worker.sbatch`
                or `environment-smoke.sbatch`.

        Returns:
            `str`: The absolute script path in the staged worker bundle
                (`<worker_workdir>/releases/<bundle ID>/scripts/<name>`), or, without a
                bundle, the legacy checkout's path relative to `worker_workdir`.
        """
        bundle = self.config.worker_bundle
        if bundle is None:
            return WORKER_SCRIPT if name == "worker.sbatch" else ENVIRONMENT_SCRIPT
        if not self.config.worker_workdir:
            raise ValueError("worker_workdir is not configured")
        return f"{self.config.worker_workdir.rstrip('/')}/{bundle.script(name)}"

    def _bundle_dirs(self, bundle: WorkerBundle) -> tuple[str, str]:
        if not self.config.worker_workdir or not self.config.worker_workdir.startswith("/"):
            raise ValueError("worker_workdir must be an absolute path")
        releases = f"{self.config.worker_workdir.rstrip('/')}/{RELEASES}"
        return releases, f"{releases}/{bundle.bundle_id}"

    def _bundle_preamble(self, bundle: WorkerBundle) -> str:
        releases, staged = self._bundle_dirs(bundle)
        return (
            f"set -eu\numask 022\nrel={shlex.quote(releases)}\nid={bundle.bundle_id}\n"
            f"dst={shlex.quote(staged)}\n{_BUNDLE_VERIFY}"
        )

    def bundle_status(self) -> BundleStatus:
        """
        Checks the Platform's copy of this Controller's worker bundle. Changes nothing.

        Returns:
            [`backends.slurm.BundleStatus`]: `staged` when the copy verifies,
                `absent` when the next submission stages it, `mismatch` when a
                directory with the bundle's ID does not verify, `legacy` without a
                bundle.

        Raises:
            [`errors.InfrastructureError`]: If the check cannot run over SSH.
        """
        bundle = self.config.worker_bundle
        workdir = (self.config.worker_workdir or "").rstrip("/")
        if bundle is None:
            return BundleStatus(
                "",
                f"{workdir}/project",
                "legacy",
                "No worker bundle is set (NEST_WORKER_BUNDLE); jobs run the Platform's "
                "legacy project/ checkout.",
            )
        _, staged = self._bundle_dirs(bundle)
        self._require_session(Operation.SUBMIT)
        output = self._run_remote(
            self._bundle_preamble(bundle)
            + 'if [ ! -e "$dst" ]; then echo "'
            + _BUNDLE_ABSENT
            + '"; '
            + 'elif verify_bundle "$dst" "$id"; then echo "'
            + _BUNDLE_STAGED
            + '"; '
            + 'else echo "'
            + _BUNDLE_MISMATCH
            + '"; fi'
        )
        if _BUNDLE_STAGED in output:
            return BundleStatus(bundle.bundle_id, staged, "staged", "Verified.")
        if _BUNDLE_ABSENT in output:
            return BundleStatus(
                bundle.bundle_id,
                staged,
                "absent",
                "The Controller stages it at startup and before the next submission.",
            )
        return BundleStatus(bundle.bundle_id, staged, "mismatch", self._mismatch_hint(staged))

    @staticmethod
    def _mismatch_hint(staged: str) -> str:
        return (
            f"{staged} exists but does not match its checksums, so Nest will not run it. "
            "Something other than the Controller changed it. Inspect it, then remove the "
            "directory on the login node; the Controller stages a fresh copy before the "
            "next submission."
        )

    @operation(logger, "Slurm ensure_worker_bundle")
    def ensure_worker_bundle(self) -> BundleStatus | None:
        """
        Makes sure the Platform holds a verified copy of this Controller's worker bundle.

        Checks `releases/<bundle ID>/` first. If it is absent, uploads the bundle to
        `releases/.incoming-<bundle ID>.*` under an `flock` on `releases/.lock`,
        verifies every checksum and the ID on the cluster, makes the files read-only
        and renames the directory into place atomically, so concurrent Controllers
        never see a partial copy and an interrupted upload is never used (the next
        staging removes it). Then records the bundle as used and removes staged
        bundles beyond the current one and the [`worker_bundle.KEEP_PREVIOUS`] most
        recently used, unless a queued or running job of this account refers to them
        (garbage collection is skipped when `squeue` fails). Runs once per Controller
        process; later calls return at once.

        Returns:
            [`backends.slurm.BundleStatus`] or `None`: `None` without a bundle, or
                when an earlier call already staged it.

        Raises:
            [`errors.WorkerBundleError`]: If a directory with the bundle's ID exists
                and does not verify, or the uploaded copy does not verify.
            [`errors.InfrastructureError`]: If staging fails over SSH; nothing is
                used then, and the next call tries again.
        """
        bundle = self.config.worker_bundle
        if bundle is None or self._bundle.staged:
            return None
        with self._bundle.lock:
            if self._bundle.staged:
                return None
            failed_at, failure = self._bundle.failed_at, self._bundle.failure
            if (
                failed_at is not None
                and failure is not None
                and time.monotonic() - failed_at < BUNDLE_RETRY_AFTER
            ):
                # The same error, at once, rather than another full upload.
                logger.warning(
                    "Worker bundle upload failed %.0f s ago; not retried before %s s bundle_id=%s",
                    time.monotonic() - failed_at,
                    BUNDLE_RETRY_AFTER,
                    bundle.bundle_id,
                )
                raise failure.with_traceback(None)
            return self._stage(bundle)

    def _stage(self, bundle: WorkerBundle) -> BundleStatus:
        """`ensure_worker_bundle`'s work, under its lock."""
        status = self.bundle_status()
        if status.state == "mismatch":
            raise WorkerBundleError(status.detail)
        if status.state == "absent":
            try:
                self._upload_bundle(bundle)
            except WorkerBundleError:
                # Refused uploads are reported as they are, every time.
                raise
            except InfrastructureError as exc:
                self._bundle.failed_at, self._bundle.failure = time.monotonic(), exc
                raise
        self._collect_bundles(bundle)
        self._bundle.staged = True
        self._bundle.archive = None
        self._bundle.failed_at = None
        logger.info(
            "Worker bundle ready bundle_id=%s directory=%s uploaded=%s",
            bundle.bundle_id,
            status.directory,
            status.state == "absent",
        )
        return BundleStatus(bundle.bundle_id, status.directory, "staged", "Verified.")

    def _upload_bundle(self, bundle: WorkerBundle) -> None:
        """Uploads, verifies and atomically publishes the bundle; see `ensure_worker_bundle`."""
        _, staged = self._bundle_dirs(bundle)
        if self._bundle.archive is None:
            self._bundle.archive = bundle.archive()
        script = self._bundle_preamble(bundle) + (
            'mkdir -p "$rel"\n'
            'exec 9>"$rel/.lock"\n'
            "flock -x 9\n"
            'if [ -e "$dst" ]; then\n'
            "    cat > /dev/null\n"
            f'    if verify_bundle "$dst" "$id"; then echo "{_BUNDLE_STAGED}"; exit 0; fi\n'
            f'    echo "{_BUNDLE_MISMATCH}" >&2; exit {_EXIT_MISMATCH}\n'
            "fi\n"
            # Leftovers of interrupted uploads: only ever created under this lock.
            'rm -rf "$rel"/.incoming-*\n'
            'tmp=$(mktemp -d "$rel/.incoming-$id.XXXXXX")\n'
            'tar -xzf - -C "$tmp" --no-same-owner --no-same-permissions\n'
            'chmod 755 "$tmp"\n'
            'find "$tmp" -type f -exec chmod a-w {} +\n'
            'if ! verify_bundle "$tmp" "$id"; then\n'
            '    rm -rf "$tmp"\n'
            f'    echo "{_BUNDLE_UPLOAD_MISMATCH}" >&2; exit {_EXIT_UPLOAD_MISMATCH}\n'
            "fi\n"
            'mv -T "$tmp" "$dst"\n'
            f'echo "{_BUNDLE_STAGED}"\n'
        )
        # A longer deadline than other commands: the archive is ~20 MB.
        transport = self.transport
        if isinstance(transport, ControllerSSHTransport):
            timeout = max(self.config.ssh_timeout, BUNDLE_UPLOAD_TIMEOUT)
            transport = ControllerSSHTransport(replace(self.config, ssh_timeout=timeout))
        started = time.monotonic()
        try:
            output = transport.check(script, self._bundle.archive).decode(errors="replace")
        except RemoteCommandError as exc:
            if exc.returncode == _EXIT_MISMATCH:
                raise WorkerBundleError(self._mismatch_hint(staged)) from exc
            if exc.returncode == _EXIT_UPLOAD_MISMATCH:
                raise WorkerBundleError(
                    f"The uploaded worker bundle {bundle.bundle_id} did not match its "
                    "checksums on the cluster and was removed; nothing was used. Check the "
                    "login node's disk space and quota, then try again."
                ) from exc
            raise
        if _BUNDLE_STAGED not in output:
            raise WorkerBundleError(
                f"Staging worker bundle {bundle.bundle_id} gave no confirmation: {output!r}"
            )
        logger.info(
            "Worker bundle uploaded bundle_id=%s directory=%s bytes=%s elapsed_s=%.1f",
            bundle.bundle_id,
            staged,
            len(self._bundle.archive),
            time.monotonic() - started,
        )

    def _collect_bundles(self, bundle: WorkerBundle) -> None:
        """Records the bundle's use and removes unreferenced old bundles; never fails."""
        script = self._bundle_preamble(bundle) + (
            'mkdir -p "$rel/.used"\n'
            'touch "$rel/.used/$id"\n'
            'exec 9>"$rel/.lock"\n'
            "flock -x 9\n"
            f'keep=$(ls -t "$rel/.used" | head -n {KEEP_PREVIOUS + 1})\n'
            # Queued and running jobs of this account, by the script they run.
            'active=$(squeue --noheader --user="$(id -un)" --format=%o) || exit 0\n'
            'for dir in "$rel"/*; do\n'
            "    old=${dir##*/}\n"
            '    case "$old" in *[!0-9a-f]*) continue ;; esac\n'
            '    [ ${#old} -eq 64 ] && [ "$old" != "$id" ] || continue\n'
            '    printf "%s\\n" "$keep" | grep -qx "$old" && continue\n'
            '    printf "%s\\n" "$active" | grep -qF "$rel/$old/" && continue\n'
            '    rm -rf "$dir" "$rel/.used/$old"\n'
            f'    echo "{_BUNDLE_REMOVED}$old"\n'
            "done\n"
        )
        try:
            output = self._run_remote(script)
        except InfrastructureError as exc:
            logger.warning(
                "Worker bundle cleanup skipped bundle_id=%s error=%s", bundle.bundle_id, exc
            )
            return
        for line in output.splitlines():
            if line.startswith(_BUNDLE_REMOVED):
                logger.info("Worker bundle removed bundle_id=%s", line[len(_BUNDLE_REMOVED) :])

    def _bundle_guard(self, bundle: WorkerBundle, script: str) -> str:
        """
        The lease a submission holds on its bundle until `sbatch` returns.

        A shared `flock` on `releases/.lock` (garbage collection takes it exclusively
        across its queue snapshot and deletions), waited for at most half the SSH
        timeout. Then: the bundle directory exists (else exit 67: stage it again),
        `SHA256SUMS` still hashes to the bundle ID and the script to submit to its
        checksum in the Controller's copy (else exit 65: refused), and a fresh use
        mark. A job is therefore either queued before the collector reads the queue,
        so its bundle is kept, or refused before `sbatch`; and Slurm only ever runs
        a verified script. The remote shell keeps the lock even if the SSH client
        gives up, so an uncertain submission is covered too.
        """
        releases, staged = self._bundle_dirs(bundle)
        rel, dst = shlex.quote(releases), shlex.quote(staged)
        wait = max(1, min(30, int(self.config.ssh_timeout / 2)))
        return (
            f"exec 9>{rel}/.lock && flock -s -w {wait} 9 || exit {_EXIT_LEASE_BUSY}; "
            f"test -d {dst} || exit {_EXIT_GUARD}; "
            f'test "$(sha256sum < {dst}/SHA256SUMS | cut -d" " -f1)" = {bundle.bundle_id} '
            f'&& test "$(sha256sum < {dst}/scripts/{script} | cut -d" " -f1)" = '
            f"{bundle.file_sha256(f'scripts/{script}')} || exit {_EXIT_MISMATCH}; "
            f"mkdir -p {rel}/.used && touch {rel}/.used/{bundle.bundle_id}"
        )

    def _submit_pinned(self, name: str, **kwargs) -> int:
        """
        Submits a bundle script under its lease (see `_bundle_guard`).

        Without a bundle, a plain `submit` of the legacy checkout's script. If the
        lease shows the bundle gone (nothing was submitted), stages it again and
        submits once more; if Slurm refuses the job, the next submission checks the
        bundle again.
        """
        bundle = self.config.worker_bundle
        if bundle is None:
            return self.submit(script=self.worker_script(name), **kwargs)
        for attempt in (1, 2):
            self.ensure_worker_bundle()
            try:
                return self.submit(
                    script=self.worker_script(name),
                    guard=self._bundle_guard(bundle, name),
                    **kwargs,
                )
            except RemoteCommandError as exc:
                self._bundle.staged = False
                if exc.returncode == _EXIT_MISMATCH:
                    _, staged = self._bundle_dirs(bundle)
                    raise WorkerBundleError(self._mismatch_hint(staged)) from exc
                if exc.returncode == _EXIT_LEASE_BUSY:
                    raise InfrastructureError(
                        "Another Controller has held the Platform's worker bundles locked "
                        "(staging or cleanup) for too long; nothing was submitted. Try again."
                    ) from exc
                if exc.returncode != _EXIT_GUARD:
                    raise
                if attempt == 2:
                    raise WorkerBundleError(
                        f"Worker bundle {bundle.bundle_id} disappeared from the Platform again "
                        "right after staging; nothing was submitted. Check what removes "
                        "releases/ on the login node."
                    ) from exc
                logger.warning(
                    "Worker bundle gone before submission bundle_id=%s; staging it again",
                    bundle.bundle_id,
                )
        raise AssertionError("unreachable")

    def _ssh_bounded(self, command: str, limit: int) -> bytes:
        """
        Runs a command and returns its standard output, reading at most `limit`
        bytes of it into memory.

        Raises:
            [`errors.ResultTooLargeError`]: If the output exceeds `limit`.
            [`errors.SSHTimeoutError`], [`errors.SSHError`],
            [`errors.RemoteCommandError`]: As [`backends.slurm.SlurmBackend._ssh`].
        """
        return self.transport.run_bounded(command, limit)

    def _ssh(self, command: str, input: bytes | None = None) -> bytes:
        """
        Runs a remote command through the transport and classifies its failures.

        Args:
            command (`str`): Shell command to execute on the login node.
            input (`bytes`, *optional*): Data written to the command's standard input.

        Returns:
            `bytes`: Raw standard output.

        Raises:
            [`errors.SSHTimeoutError`]: If the command exceeds the transport's
                timeout. The remote operation's status is unknown.
            [`errors.SSHError`]: If SSH itself fails (exit status 255).
            [`errors.RemoteCommandError`]: If the remote command exits unsuccessfully.
        """
        return self.transport.check(command, input)

    def _run_remote(self, command: str, *, timeout: float | None = None) -> str:
        """
        Runs a text command through the transport.

        Args:
            command (`str`): Shell command to execute on the login node.
            timeout (`float`, *optional*): Seconds, instead of the transport's own.

        Returns:
            `str`: Standard output with leading and trailing whitespace removed.

        Raises:
            [`errors.SSHTimeoutError`]: If the command exceeds the transport's
                timeout (60 seconds by default). Its status remains unknown.
            [`errors.SSHError`]: If SSH cannot reach or authenticate to the host.
            [`errors.RemoteCommandError`]: If the remote command exits unsuccessfully.
        """
        if timeout is not None:
            result = self.transport.run(command, timeout=timeout)
            if result.returncode != 0:
                raise self.transport.error(result)
            return result.stdout.decode(errors="replace").strip()
        return self._ssh(command).decode(errors="replace").strip()

    def partition_query(self, command: str) -> str:
        """
        Runs one of the fixed, read-only partition discovery queries
        ([`partition_discovery.SINFO_COMMAND`] or
        [`partition_discovery.SCONTROL_COMMAND`]) for automatic placement, reading at
        most [`partition_discovery.MAX_OUTPUT_BYTES`] of its output. Any other command
        is refused, so no caller text ever reaches the login node through it.

        Raises:
            `ValueError`: If `command` is not one of the two queries.
            [`errors.ResultTooLargeError`]: If the output is larger than the bound.
            [`errors.SSHTimeoutError`], [`errors.SSHError`],
            [`errors.RemoteCommandError`]: As [`backends.slurm.SlurmBackend._ssh`].
        """
        if command not in (discovery.SINFO_COMMAND, discovery.SCONTROL_COMMAND):
            raise ValueError("Not a partition discovery query")
        self._require_session(Operation.STATUS)
        return self._ssh_bounded(command, discovery.MAX_OUTPUT_BYTES).decode(errors="replace")

    @operation(logger, "Slurm submit")
    def read_batch_script(self, workdir: str, script: str) -> bytes:
        """
        Reads a batch script from the login node as `sbatch` would find it (`script`
        resolved from `workdir`), at most [`backends.slurm.BATCH_SCRIPT_LIMIT`]
        bytes, so it can be checked and then submitted as exactly those bytes
        (`script_bytes` of [`backends.slurm.SlurmBackend.submit`]).

        Raises:
            [`errors.ResultTooLargeError`]: If the script is larger than the limit.
            [`errors.RemoteCommandError`]: If it is not a readable regular file.
            [`errors.SSHTimeoutError`], [`errors.SSHError`]: As the transport.
        """
        self._require_session(Operation.SUBMIT)
        command = (
            f"cd {shlex.quote(workdir)} && test -f {shlex.quote(script)} && "
            f"head -c {BATCH_SCRIPT_LIMIT + 1} -- {shlex.quote(script)}"
        )
        return self.transport.run_bounded(command, BATCH_SCRIPT_LIMIT)

    def submit(
        self,
        workdir: str,
        script: str = "hello.sbatch",
        gpu: int = 1,
        *,
        cpu: int = 0,
        account: str | None = None,
        partition: str | None = None,
        time: str | None = None,
        inherit_time: bool = True,
        script_args: tuple[str, ...] = (),
        single_task: bool = False,
        nodes: int | None = None,
        tasks_per_node: int | None = None,
        memory_mb: int | None = None,
        job_name: str | None = None,
        guard: str | None = None,
        gpu_enforcement: GpuTypeCapability | None = None,
        allocation_options: tuple[str, ...] = (),
        comment: str | None = None,
        no_gpu: bool = False,
        exclude: str | None = None,
        constraint: str | None = None,
        output: str | None = None,
        gpu_free_script: str | None = None,
        script_bytes: bytes | None = None,
    ) -> int:
        """
        Submits a batch script from a remote working directory exactly once.

        Never retries. When the outcome is ambiguous, raises
        [`errors.SubmissionUnknownError`] instead of submitting again.

        Args:
            workdir (`str`): Remote directory in which to run `sbatch`.
            script (`str`, *optional*, defaults to `"hello.sbatch"`): Script path,
                resolved from `workdir` when relative.
            gpu (`int`, *optional*, defaults to `1`): GPUs per node. Omits the GPU
                flag when `0`; script directives can still request GPUs.
            cpu (`int`, *optional*, defaults to `0`): CPUs per task, passed as
                `--cpus-per-task`. Omits the flag when `0`, so script directives apply.
            account (`str`, *optional*): Account override. Uses the configured account
                when unset or empty.
            partition (`str`, *optional*): Partition override. Uses the configured
                partition when unset or empty.
            time (`str`, *optional*): Time limit override. When unset or empty, uses
                the configured limit if `inherit_time` is set. Omits the flag otherwise.
            inherit_time (`bool`, *optional*, defaults to `True`): Whether an unset
                `time` falls back to the configured limit. When `False`, an unset
                `time` omits the flag, so the script's `#SBATCH --time` applies.
            script_args (`tuple[str, ...]`, *optional*, defaults to `()`): Arguments
                appended after the script path.
            single_task (`bool`, *optional*, defaults to `False`): Pass `--nodes=1`
                and `--ntasks=1`, which override the script's own node and task
                counts, so the job holds at most one node and one task.
            nodes, tasks_per_node (`int`, *optional*): Pass `--nodes` and
                `--ntasks-per-node` for a distributed worker, in place of
                `single_task`. GPUs stay per node (`--gpus-per-node`), never per task:
                with `ConstrainDevices` a per-task binding hides the other GPUs of the
                node from each rank and breaks NCCL peer-to-peer transfers.
            memory_mb (`int`, *optional*): Memory per node, passed as `--mem`.
            job_name (`str`, *optional*): Job name, passed as `--job-name`, which
                overrides the script's `#SBATCH --job-name`. It always carries the
                `nest-` prefix (see [`config.slurm_job_name`]). Omits the flag when
                unset, so the script's name applies.
            gpu_enforcement ([`gpu_types.GpuTypeCapability`], *optional*): How Slurm
                enforces the call's admitted GPU type: a typed GRES
                (`--gpus-per-node=<gres_type>:<gpu>`) or an enforced node feature
                (`--gpus-per-node=<gpu> --constraint=<feature>`). Needs `gpu` of at
                least 1. Unset keeps the untyped `--gpus-per-node=<gpu>`.
            guard (`str`, *optional*): Shell commands run in the same remote shell
                before `sbatch`. When they fail, the shell exits before reaching
                `sbatch`, so nothing was submitted. Used to hold the worker bundle's
                lease across the submission.
            allocation_options (`tuple[str, ...]`, *optional*): `sbatch` flags of the
                call's structured allocation options, as lowered by
                [`slurm_options.ResolvedSlurmOptions.sbatch_args`] (`--qos=<name>`,
                `--exclusive`). Each must be one [`slurm_options.is_allocation_flag`]
                accepts. Empty passes nothing, as before.
            comment (`str`, *optional*): The attempt's
                [`backends.slurm.submission_tag`], passed as `--comment`, so
                reconciliation can find the job in Slurm accounting. Unset passes
                nothing.
            no_gpu (`bool`, *optional*, defaults to `False`): Pass
                `--gpus-per-node=0`, which overrides the script's own GPU directive,
                so the job holds no GPU: a CPU-only call on the Platform's CPU
                partition. Needs `gpu` of `0`.
            output (`str`, *optional*): The job's Slurm output file, an absolute
                path ending in `worker-%j.out` or `env-%j.out` (see
                [`backends.slurm.SlurmBackend.log_path`]), passed as `--output`,
                which overrides the script's `#SBATCH --output`. Its directory is
                made before `sbatch`; if that fails, nothing is submitted. Unset
                keeps the script's.
            gpu_free_script (`str`, *optional*): Submit a copy of `script` written
                to this path (an absolute path ending in `worker.sbatch`) without its
                `#SBATCH` GPU directives, so the job requests no GPU at all and no GPU
                flag is passed: a job on a CPU-only Platform. Written after `guard`
                and before `sbatch`; if that fails, nothing is submitted. Needs
                `gpu` of `0` and not `no_gpu`.
            script_bytes (`bytes`, *optional*): Submit exactly these bytes, as read
                and checked by [`backends.slurm.SlurmBackend.read_batch_script`],
                instead of whatever `script` holds by then: they are written to a
                private temporary directory under the script's own file name (so
                Slurm's default job name is unchanged), submitted from `workdir`,
                and removed afterwards. Not with `gpu_free_script`.

        Returns:
            `int`: Job ID parsed from the last line of `sbatch --parsable` output.

        Raises:
            `TypeError`: If `script_args` is a string.
            `ValueError`: If the GPU or CPU count is negative, `job_name` is not a
                valid job name, or a Platform without GPUs is asked for GPUs or a
                GPU type.
            [`errors.SubmissionUnknownError`]: If SSH times out during submission, is
                ended by a signal or loses its connection, or `sbatch` succeeds without a
                decimal job ID. A job may exist.
            [`errors.SSHError`]: If SSH reports that it could not connect or log in.
            [`errors.RemoteCommandError`]: If `cd` or `sbatch` exits unsuccessfully.
                Slurm did not accept the job.
        """
        if isinstance(script_args, str):
            raise TypeError("script_args must be a tuple of strings")

        if gpu < 0:
            raise ValueError("GPU count cannot be negative")

        if cpu < 0:
            raise ValueError("CPU count cannot be negative")

        if self.config.shape.no_gpus and (gpu > 0 or gpu_enforcement is not None):
            raise ValueError("A Platform without GPUs cannot request GPUs or a GPU type")

        if isinstance(allocation_options, str) or not all(
            map(is_allocation_flag, allocation_options)
        ):
            raise ValueError("Invalid sbatch allocation options")

        args = [
            "sbatch",
            "--parsable",
            # A Platform without GPUs never lets sbatch translate `#PBS`/`#BSUB`
            # lines into options Nest did not check; GPU Platforms keep their argv.
            *(("--ignore-pbs",) if self.config.shape.no_gpus else ()),
            f"--account={account or self.config.account}",
            f"--partition={partition or self.config.partition}",
        ]

        if job_name is not None:
            # Always nest-prefixed, so operators can tell Nest jobs apart in squeue.
            args.append(f"--job-name={slurm_job_name(job_name)}")

        if comment is not None:
            if not _SUBMISSION_TAG.fullmatch(comment):
                raise ValueError("Invalid submission tag")
            args.append(f"--comment={comment}")

        if nodes is not None:
            if nodes < 1 or (tasks_per_node is not None and tasks_per_node < 1):
                raise ValueError("Node and task counts must be positive")
            args.append(f"--nodes={nodes}")
            if tasks_per_node is not None:
                args.append(f"--ntasks-per-node={tasks_per_node}")
        elif single_task:
            args.extend(("--nodes=1", "--ntasks=1"))

        if (no_gpu or gpu_free_script is not None) and (gpu > 0 or gpu_enforcement is not None):
            raise ValueError("A job without GPUs cannot request GPUs or a GPU type")
        if gpu_free_script is not None and (
            no_gpu
            or not _GPU_FREE_SCRIPT.fullmatch(gpu_free_script)
            or "/../" in gpu_free_script
            or "/./" in gpu_free_script
        ):
            raise ValueError("Invalid GPU-free script path")

        if gpu_enforcement is not None:
            if gpu < 1 or not gpu_enforcement.enforced:
                raise ValueError("A GPU type needs GPUs and a scheduler-enforced capability")
            # The capability's names were validated when the inventory was read.
            args.extend(gpu_flags(gpu, gpu_enforcement))
        elif gpu > 0:
            args.append(f"--gpus-per-node={gpu}")
        elif no_gpu:
            # Overrides the worker script's `#SBATCH --gpus-per-node` default.
            args.append("--gpus-per-node=0")

        if cpu > 0:
            args.append(f"--cpus-per-task={cpu}")

        # Platform placement settings (`ENV_BUILD_*` for the build, `WORKER_EXCLUDE` for the
        # worker); a user's options never reach them: `allocation_options` is a closed list.
        if exclude is not None:
            if not _hostlist(exclude):
                raise ValueError("Invalid Slurm node list")
            args.append(f"--exclude={exclude}")
        if constraint is not None:
            if not _feature_expression(constraint):
                raise ValueError("Invalid Slurm feature expression")
            args.append(f"--constraint={constraint}")

        if memory_mb is not None:
            if memory_mb < 1:
                raise ValueError("Memory must be positive")
            args.append(f"--mem={memory_mb}M")

        time_limit = time or (self.config.time if inherit_time else None)

        if time_limit:
            args.append(f"--time={time_limit}")

        args.extend(allocation_options)

        if output is not None:
            if not _OUTPUT_PATH.fullmatch(output) or "/../" in output or "/./" in output:
                raise ValueError("Invalid Slurm output path")
            args.append(f"--output={output}")

        if script_bytes is not None and gpu_free_script is not None:
            raise ValueError("Submit either the checked script bytes or a GPU-free copy")
        if script_bytes is not None and len(script_bytes) > BATCH_SCRIPT_LIMIT:
            raise ValueError("The batch script is too large")
        if script_bytes is None:
            args.append(script if gpu_free_script is None else gpu_free_script)

        # The marker shows whether the remote shell reached sbatch if SSH later fails.
        # A guard runs before the marker: if it fails, sbatch provably never ran.
        prelude = f"{{ {guard}; }} && " if guard is not None else ""
        # On a Platform without GPUs every command below is called through `command`,
        # past any alias or shell function of the same name (see `_scheduler_unmask`);
        # GPU Platforms keep their command exactly.
        c = "command " if self.config.shape.no_gpus else ""
        if output is not None:
            prelude += f"{c}mkdir -p -- {shlex.quote(output.rsplit('/', 1)[0])} && "
        if gpu_free_script is not None:
            # Under the guard's lease: the copy is of the very script it checked.
            # Fails closed: a copy that still looks like it asks for a GPU, or one
            # grep could not check (any status but 1, "no match"), is never submitted.
            copy = shlex.quote(gpu_free_script)
            refused = shlex.quote(
                "nest: the GPU-free copy of the worker script still names a GPU, or "
                "could not be checked; nothing was submitted"
            )
            prelude += (
                f"{c}sed -E {shlex.quote(_STRIP_GPU_DIRECTIVES)} -- {shlex.quote(script)} "
                f"> {copy} && {{ {c}grep -Eiq {shlex.quote(_GPU_DIRECTIVE_CHECK)} -- {copy}; "
                f"{c}[ $? -eq 1 ] || {{ {c}echo {refused} >&2; {c}false; }}; }} && "
            )
        if script_bytes is not None:
            # The checked bytes, from standard input: what is submitted is what was
            # checked, whatever the file holds by now. Slurm keeps its own copy, so
            # the directory goes when the shell exits.
            name = shlex.quote(PurePosixPath(script).name or "script")
            prelude += (
                f"nest_dir=$({c}mktemp -d) && {c}trap '{c}rm -rf -- \"$nest_dir\"' EXIT && "
                f'nest_script="$nest_dir"/{name} && {c}cat > "$nest_script" && '
            )
        if self.config.shape.no_gpus:
            prelude += _scheduler_scrub()
        submit = c + shlex.join(args)
        if script_bytes is not None:
            submit += ' "$nest_script"'
        if script_args:
            submit += " " + shlex.join(script_args)
        command = f"{c}cd {shlex.quote(workdir)} && {prelude}{c}echo {_SUBMIT_MARKER} && {submit}"
        if self.config.shape.no_gpus:
            command = _scheduler_unmask() + command
        unknown = (
            f"The Slurm submission status of {script} is unknown and Nest will not resubmit "
            "it. Check the queue (for example `squeue --me`) before submitting again."
        )

        self._require_session(Operation.SUBMIT)
        try:
            result = self.transport.run(command, script_bytes)
        except SSHTimeoutError as exc:
            raise SubmissionUnknownError(
                f"sbatch over SSH timed out after {self.transport.timeout:g} seconds. {unknown}"
            ) from exc

        stdout = result.stdout.decode(errors="replace")

        if result.returncode < 0:
            # A signal ended the local `ssh`. The remote command may go on, and what it
            # printed may be lost, so a missing marker shows nothing.
            raise SubmissionUnknownError(
                f"Signal {-result.returncode} ended SSH during the submission. {unknown}"
            )
        if result.returncode != 0:
            error = self.transport.error(result)
            if isinstance(error, SSHError) and (
                _SUBMIT_MARKER in stdout
                or not _never_connected(result.stderr.decode(errors="replace"))
            ):
                raise SubmissionUnknownError(f"SSH disconnected during sbatch: {error}. {unknown}")
            if (
                self.config.shape.no_gpus
                and isinstance(error, RemoteCommandError)
                and _SUBMIT_MARKER in stdout
            ):
                raise SlurmSubmissionRefusedError(str(error), returncode=result.returncode)
            if isinstance(error, RemoteCommandError) and _SUBMIT_MARKER not in stdout:
                message = f"{BEFORE_SBATCH}{error}"
                error = RemoteCommandError(message, returncode=result.returncode)
                error.before_sbatch = True
            raise error

        lines = [line.strip() for line in stdout.splitlines()]
        lines = [line for line in lines if line and line != _SUBMIT_MARKER]
        job_id = lines[-1].split(";")[0].strip() if lines else ""

        if not job_id.isdecimal():
            output = "\n".join(lines)
            raise SubmissionUnknownError(f"Unexpected sbatch output: {output!r}. {unknown}")

        logger.info(
            "Slurm job submitted job_id=%s script=%s gpu=%s cpu=%s nodes=%s partition=%s",
            job_id,
            script,
            gpu,
            cpu,
            nodes or (1 if single_task else None),
            partition or self.config.partition,
        )
        return int(job_id)

    def status(self, job_id: int) -> str:
        """
        Looks up a job's state in the active queue, then in accounting history.

        Args:
            job_id (`int`): Slurm job ID.

        Returns:
            `str`: First state reported by `squeue` or `sacct`, or `"UNKNOWN"` when
                neither returns a state.

        Raises:
            [`errors.RemoteCommandError`]: If a remote query fails, except an invalid
                job ID from `squeue`.
            [`errors.SSHError`]: If SSH cannot reach the host.
            [`errors.SSHTimeoutError`]: If an SSH command exceeds `ssh_timeout`.
        """
        return self.job_info(job_id).state

    def job_info(self, job_id: int) -> SlurmJobInfo:
        """
        Looks up a job's state and pending reason with `squeue`, then `sacct`.

        Args:
            job_id (`int`): Slurm job ID.

        Returns:
            [`backends.slurm.SlurmJobInfo`]: State, reason, partition, QoS, and account
                from `squeue` while the job is active. Only the state, from `sacct`,
                once it has left the queue, or `"UNKNOWN"` when neither knows the job.
                A job Slurm requeued, or whose ID it reused, has several `sacct`
                records: the state is that of its latest run
                ([`backends.slurm.latest_job_state`]).

        Raises:
            [`errors.RemoteCommandError`]: If a remote query fails, except an invalid
                job ID from `squeue`.
            [`errors.SSHError`]: If SSH cannot reach the host.
            [`errors.SSHTimeoutError`]: If an SSH command exceeds `ssh_timeout`.
        """
        job_id = int(job_id)
        self._require_session(Operation.STATUS, job_id)

        # Check active jobs
        try:
            output = self._run_remote(
                f"squeue --noheader --jobs={job_id} --format={shlex.quote(_SQUEUE_FORMAT)}"
            )
        except RemoteCommandError as exc:
            if "Invalid job id specified" not in str(exc):
                raise
            output = ""

        if output:
            fields = output.splitlines()[0].split("|")
            return self._queue_info(job_id, fields)

        # Check job accounting history. With -D, a job Slurm requeued has one record
        # per run, as in `final_states` and the accounting collector's query.
        output = self._run_remote(f"sacct -X -n -P -D --jobs={job_id} --format=State")

        if output:
            state = latest_job_state([line.strip() for line in output.splitlines()])
            if state:
                return SlurmJobInfo(job_id=job_id, state=state)

        return SlurmJobInfo(job_id=job_id, state="UNKNOWN")

    STATUS_CHUNK = 200
    """Most jobs one `squeue` or `sacct` of [`backends.slurm.SlurmBackend.queue_batch`]
    and [`backends.slurm.SlurmBackend.final_states`] names, so a long job list stays
    within the command-line limit."""
    _STATUS_BYTES = 1024 * 1024
    """Most `squeue` output one batch reads."""
    _QUEUE_BATCH_FORMAT = "%i|" + _SQUEUE_FORMAT

    @operation(logger, "Slurm queue batch")
    def queue_batch(self, job_ids: list[int]) -> dict[int, SlurmJobInfo]:
        """
        Reads the state of several jobs that may still be in the active queue, in
        one `squeue` per [`backends.slurm.SlurmBackend.STATUS_CHUNK`] jobs. Read-only.

        A job `squeue` does not list has left the queue (or is not known to the
        controller); it is absent from the result, never reported `UNKNOWN`, and
        [`backends.slurm.SlurmBackend.final_states`] is asked for it. When Slurm
        lists none of the jobs named, the result is empty as well.

        The answer is read from what `squeue` printed and from how it ended. With
        several jobs named, `squeue` lists those still in the queue and ends well,
        leaving out the others. Asked for one job it no longer knows, it prints
        `Invalid job id specified` and ends with an error: that line is expected
        for a job that has left the queue. Any other line, an answer without the
        exit status, or an error that is not explained by that line alone makes the
        whole chunk fail, also when `squeue` listed some of its jobs. A job it left
        out is then not known to have left the queue, and a state read from
        accounting could be that of an earlier run of its job ID.

        Args:
            job_ids (`list[int]`): Slurm job IDs, each positive.

        Returns:
            `dict[int, SlurmJobInfo]`: What `squeue` reported, by job ID: the state
                and, while the job is active, the reason, partition, QoS, account
                and nodes.

        Raises:
            `ValueError`: If no job is named, or one is not positive.
            [`errors.SessionUnavailableError`]: If the transport cannot read now.
            [`errors.InfrastructureError`]: If the remote query failed, printed
                another error or ended with an error it does not explain.
        """
        ids = _positive(job_ids)
        queued: dict[int, SlurmJobInfo] = {}
        self._require_session(Operation.STATUS)
        for chunk in _chunks(ids, self.STATUS_CHUNK):
            # Its rows, its error lines and its exit status arrive together.
            output = self._ssh_bounded(
                "{ squeue --noheader --jobs="
                + ",".join(map(str, chunk))
                + f" --format={shlex.quote(self._QUEUE_BATCH_FORMAT)}; "
                'echo "' + _SQUEUE_STATUS + '=$?"; } 2>&1',
                self._STATUS_BYTES,
            ).decode(errors="replace")
            wanted = set(chunk)
            failures: list[str] = []
            departed = False
            status: int | None = None
            for line in output.splitlines():
                fields = [*line.split("|"), *[""] * 6]
                if fields[0].strip().isdigit() and int(fields[0]) in wanted:
                    job_id = int(fields[0])
                    queued[job_id] = self._queue_info(job_id, fields[1:])
                elif line.startswith(_SQUEUE_STATUS + "="):
                    digits = line[len(_SQUEUE_STATUS) + 1 :].strip()
                    if digits.isdigit():
                        status = int(digits)
                elif "Invalid job id specified" in line and line.strip():
                    departed = True
                elif line.strip():
                    failures.append(line.strip())
            # A job that is not listed has left the queue only when `squeue`
            # ended well, or ended with an error that the line about a job it
            # no longer knows explains on its own. Nothing else of the chunk is
            # answered.
            if failures or status is None or (status != 0 and (queued or not departed)):
                raise RemoteCommandError(
                    "Remote command failed:\n"
                    + ("\n".join(failures) if failures else f"squeue ended with status {status}")
                )
        return queued

    @operation(logger, "Slurm final state batch")
    def final_states(
        self, job_ids: list[int], since: Mapping[int, datetime] | None = None
    ) -> dict[int, str]:
        """
        Reads the state of several jobs from Slurm accounting, in one `sacct` per
        [`backends.slurm.SlurmBackend.STATUS_CHUNK`] jobs. Read-only.

        Every record Slurm keeps under a job ID is read (`-D`), as the accounting
        collector does, so a job Slurm requeued is reported in the state of its
        latest run ([`backends.slurm.latest_job_state`]). A job accounting does not
        know yet (slurmdbd lags behind the controller) is absent from the result,
        never `UNKNOWN`.

        A job whose latest run ended [`backends.slurm.MAYBE_REQUEUED_JOB_STATES`] is
        left out too: Slurm may have requeued it while its next run has no record
        yet, and this read cannot tell that from a job that ended there.
        [`backends.slurm.SlurmBackend.job_info`] still reports such a state.

        With `since`, Slurm may have given a job ID to a newer job: a record
        submitted before the second in which that job's own submission began does
        not count, and a record whose submit time is missing or cannot be read
        leaves the whole job out. No margin is allowed for a clock difference:
        a wrong final state cannot be taken back, and a record left out only means
        the job is settled later, by the sweep.

        Args:
            job_ids (`list[int]`): Slurm job IDs, each positive.
            since (`Mapping[int, datetime]`, *optional*): For each job ID, when
                its own submission began. A record Slurm dates before the second
                in which that began is not the job's (`Submit` has no fraction of
                a second). A job ID that is absent here is left out.

        Returns:
            `dict[int, str]`: The state `sacct` reported, by job ID.

        Raises:
            `ValueError`: If no job is named, or one is not positive.
            [`errors.SessionUnavailableError`]: If the transport cannot read now.
            [`errors.InfrastructureError`]: If the remote query fails.
        """
        self._require_session(Operation.STATUS)
        states: dict[int, list[str]] = {}
        dropped: set[int] = set()
        for chunk in _chunks(_positive(job_ids), self.STATUS_CHUNK):
            # Under TZ=UTC, so `Submit` parses as parse_slurm_time expects.
            output = self._ssh_bounded(
                "TZ=UTC sacct -X -n -P -D --jobs="
                + ",".join(map(str, chunk))
                + " --format=JobID,Submit,State",
                self._STATUS_BYTES,
            ).decode(errors="replace")
            wanted = set(chunk)
            for line in output.splitlines():
                job, _, rest = line.partition("|")
                if not (job.strip().isdigit() and int(job) in wanted):
                    continue
                job_id = int(job)
                submitted, _, state = rest.rpartition("|")
                if not state.strip():
                    continue
                if since is not None:
                    when = parse_slurm_time(submitted)
                    if when is None or since.get(job_id) is None:
                        dropped.add(job_id)  # Not known to be the job's own record.
                        continue
                    # Cut to the whole second: `Submit` has no fraction of one, so
                    # a record of the job's own submission shares its second.
                    if when < since[job_id].replace(microsecond=0):
                        continue  # A record of a job that had the ID before.
                states.setdefault(job_id, []).append(state.strip())
        settled = {}
        for job, found in states.items():
            if job in dropped:
                continue
            state = latest_job_state(found)
            if state.split()[0] not in MAYBE_REQUEUED_JOB_STATES:
                settled[job] = state
        return settled

    def _queue_info(self, job_id: int, fields: list[str]) -> SlurmJobInfo:
        # Fields `squeue` left out are empty, as before this was shared with the
        # batch: a short answer names the state and reason at the least.
        fields = [*fields, *[""] * 6]
        return SlurmJobInfo(
            job_id=job_id,
            state=fields[0].strip(),
            reason=_field(fields[1]),
            partition=_field(fields[2]),
            qos=_field(fields[3]),
            account=_field(fields[4]),
            node_list=_field(fields[5]),
        )

    def _with_details(self, info: SlurmJobInfo) -> SlurmJobInfo:
        """
        Adds the requested resources from `scontrol show job`, when available.

        The lookup only enriches diagnostics, so any failure is logged and ignored.

        Args:
            info ([`backends.slurm.SlurmJobInfo`]): Job to enrich.

        Returns:
            [`backends.slurm.SlurmJobInfo`]: `info` with `requested` set when
                `scontrol` reported `ReqTRES`, otherwise `info` unchanged.
        """
        try:
            output = self._run_remote(f"scontrol show job --oneliner {int(info.job_id)}")
        except InfrastructureError as exc:
            logger.debug("scontrol lookup failed job_id=%s error=%s", info.job_id, exc)
            return info
        match = _REQ_TRES.search(output)
        return replace(info, requested=match.group(1)) if match else info

    @operation(logger, "Slurm cancel")
    def cancel(self, job_id: int) -> None:
        """
        Requests job cancellation with `scancel` without waiting for a state change.

        Args:
            job_id (`int`): Slurm job ID.

        Raises:
            [`errors.RemoteCommandError`]: If the remote cancellation command fails.
            [`errors.SSHError`]: If SSH cannot reach the host.
            [`errors.SSHTimeoutError`]: If the SSH command exceeds `ssh_timeout`.
        """
        job_id = int(job_id)
        self._require_session(Operation.CANCEL, job_id)
        logger.info("Cancelling Slurm job job_id=%s", job_id)
        self._run_remote(f"scancel {job_id}")

    _LOG_PREFIXES: ClassVar[dict[str, str]] = {"worker": "worker", "environment": "env"}
    """`#SBATCH --output` prefixes of the deployed worker and environment build scripts."""

    _LOG_MARKER = b"nest-log\n"
    """Printed before a log's contents, so a missing log differs from an empty one."""

    DEFAULT_LOG_BYTES = 64 * 1024
    """Bytes [`backends.slurm.SlurmBackend.read_log`] returns from a log's end by default."""

    @operation(logger, "Slurm read_log")
    def read_log(
        self, job_id: int, *, job: str = "worker", limit: int = DEFAULT_LOG_BYTES
    ) -> bytes | None:
        """
        Reads the end of a job's Slurm output file. Read-only.

        Args:
            job_id (`int`): Slurm job ID.
            job (`str`, *optional*, defaults to `"worker"`): `"worker"` for a worker
                job, `"environment"` for an environment build.
            limit (`int`, *optional*): Most bytes returned, from the end of the log.

        Returns:
            `bytes | None`: The last `limit` bytes, or `None` when the log does not
                exist (yet, or any more).

        Raises:
            `ValueError`: If `job` or `limit` is invalid or `worker_workdir` is missing.
            [`errors.SessionUnavailableError`]: If the transport cannot read now.
            [`errors.InfrastructureError`]: If the remote read fails.
        """
        prefix = self._LOG_PREFIXES.get(job)
        if prefix is None:
            raise ValueError(f"Unknown job kind {job!r}")
        if limit < 1:
            raise ValueError("limit must be positive")
        if not self.config.worker_workdir:
            raise ValueError("worker_workdir is not configured")
        job_id = int(job_id)
        self._require_session(Operation.LOGS, job_id)
        path = shlex.quote(f"{self.config.worker_workdir.rstrip('/')}/{prefix}-{job_id}.out")
        marker = self._LOG_MARKER
        command = f"test -f {path} || exit 0; printf {shlex.quote(marker.decode())}; tail -c {limit} {path}"
        try:
            output = self._ssh_bounded(command, limit + len(marker))
        except InfrastructureError as exc:
            exc.job_id = job_id
            raise
        if not output.startswith(marker):
            return None
        return output[len(marker) :]

    MAX_LOG_BYTES = 1024 * 1024
    """Most bytes [`backends.slurm.SlurmBackend.read_log_window`] returns at once."""

    _LOG_HEADER = re.compile(
        rb"nest-log ([0-9]{1,19}) ([0-9]{1,19})"
        rb"(?: ([0-9]{1,20}:[0-9]{1,20}@[0-9:._@-]{1,80}) (-?[0-9]{1,19}))?\n"
    )

    @operation(logger, "Slurm read_log_window")
    def read_log_window(
        self,
        job_id: int,
        *,
        offset: int | None = None,
        limit: int = DEFAULT_LOG_BYTES,
        job: str = "worker",
        in_attempt: tuple[str, int | None] | None = None,
    ) -> LogWindow | None:
        """
        Reads a bounded part of a worker job's Slurm output file. Read-only.

        The path is fixed by this backend ([`backends.slurm.SlurmBackend.log_path`]):
        with `in_attempt`, `worker-<job_id>.out` in that attempt's own directory,
        where a Controller that recorded it passed `sbatch --output`; otherwise
        `<worker_workdir>/worker-<job_id>.out`, the worker script's own
        `#SBATCH --output` (for an environment build, `env-<job_id>.out`). Only
        validated IDs and integers become part of it. A path that is not a regular
        file, or is a symbolic link, is reported as no log and never followed. All
        of a distributed call's ranks write to this one file.

        Args:
            job_id (`int`): Slurm job ID of a worker job (or a build job).
            job (`str`, *optional*, defaults to `"worker"`): `"worker"`, or
                `"environment"` for an environment build's log.
            offset (`int`, *optional*): Where to start reading. `None` reads the
                last `limit` bytes.
            limit (`int`, *optional*): Most bytes returned, 1 to
                [`backends.slurm.SlurmBackend.MAX_LOG_BYTES`].
            in_attempt (`tuple[str, int | None]`, *optional*): The execution ID and
                attempt number (`None` for a legacy worker's shared directory) whose
                directory holds the log; unset reads the work directory's.

        Returns:
            [`backends.slurm.LogWindow`] or `None`: The bytes read and where they
                lie in the file, or `None` when the file does not exist (yet, or any
                more). An `offset` at or past the end returns no bytes.

        Raises:
            `ValueError`: If an argument is invalid or `worker_workdir` is missing.
            [`errors.SessionUnavailableError`]: If the transport cannot read now.
            [`errors.InfrastructureError`]: If the remote read fails or answers
                something other than a log window.
        """
        if type(job_id) is not int or job_id < 1:
            raise ValueError("job_id must be a positive integer")
        if offset is not None and (type(offset) is not int or offset < 0):
            raise ValueError("offset must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= self.MAX_LOG_BYTES:
            raise ValueError(f"limit must be between 1 and {self.MAX_LOG_BYTES}")
        root, relative = self.log_path(job_id, job=job, in_attempt=in_attempt)
        self._require_session(Operation.LOGS, job_id)
        return self._read_window(root, relative, offset=offset, limit=limit, job_id=job_id)

    def log_path(
        self, job_id: int | str, *, job: str = "worker", in_attempt: tuple[str, int | None] | None
    ) -> tuple[str, str]:
        """
        Where a worker or environment build job's Slurm output is: a root the
        operator configured and a path below it. Runs no command.

        With `in_attempt`, the attempt's own directory
        ([`backends.slurm.SlurmBackend.attempt_dir`]) under `work_root`, which only
        that attempt's `sbatch --output` names, so the file is its job's whatever
        ID Slurm hands out later (#431). Without, `worker_workdir`, where the job
        scripts' `#SBATCH --output` writes it by job ID alone. `job_id` may be
        `"%j"`, Slurm's placeholder, for the `--output` of a submission.

        Returns:
            `tuple[str, str]`: The root and the relative path,
                `<execution_id>[/attempts/<n>]/<prefix>-<job_id>.out` or
                `<prefix>-<job_id>.out`.

        Raises:
            `ValueError`: If an argument is invalid or the root is not configured.
        """
        prefix = self._LOG_PREFIXES.get(job)
        if prefix is None:
            raise ValueError(f"Unknown job kind {job!r}")
        if job_id != "%j" and (type(job_id) is not int or job_id < 1):
            raise ValueError("job_id must be a positive integer")
        name = f"{prefix}-{job_id}.out"
        if in_attempt is None:
            if not self.config.worker_workdir:
                raise ValueError("worker_workdir is not configured")
            return self.config.worker_workdir, name
        execution_id, attempt = in_attempt
        self.attempt_dir(execution_id, attempt)  # Validates both, and work_root.
        assert self.config.work_root is not None
        directory = execution_id if attempt is None else f"{execution_id}/attempts/{attempt}"
        return self.config.work_root, f"{directory}/{name}"

    @operation(logger, "Slurm read_output_window")
    def read_output_window(
        self,
        execution_id: str,
        attempt: int,
        *,
        rank: int | None = None,
        job_id: int | None = None,
        offset: int | None = None,
        limit: int = DEFAULT_LOG_BYTES,
    ) -> LogWindow | None:
        """
        Reads a bounded part of the user function's own output file (#287): what it
        wrote to stdout and stderr, kept out of the job's log by a worker of
        protocol [`outcome.USER_OUTPUT_PROTOCOL`]. Read-only.

        The path is fixed by this backend from the attempt's artifact directory
        ([`backends.slurm.SlurmBackend.attempt_dir`]): `<attempt>/user.out`, or
        `<attempt>/ranks/<rank>/user.out` for a rank of a distributed call. Only a
        validated execution ID and integers become part of it. A path that is not a
        regular file, or is a symbolic link, is reported as no output and never
        followed.

        Args:
            execution_id (`str`): ID from [`backends.slurm.new_execution_id`].
            attempt (`int`): Attempt number.
            rank (`int`, *optional*): The rank of a distributed call; `None` for a
                single process.
            job_id (`int`, *optional*): The attempt's Slurm job ID, for errors.
            offset (`int`, *optional*): Where to start reading. `None` reads the
                last `limit` bytes.
            limit (`int`, *optional*): Most bytes returned, 1 to
                [`backends.slurm.SlurmBackend.MAX_LOG_BYTES`].

        Returns:
            [`backends.slurm.LogWindow`] or `None`: As
                [`backends.slurm.SlurmBackend.read_log_window`].

        Raises:
            `ValueError`: If an argument is invalid or `work_root` is missing.
            [`errors.SessionUnavailableError`]: If the transport cannot read now.
            [`errors.InfrastructureError`]: If the remote read fails or answers
                something other than a log window.
        """
        if rank is not None and (type(rank) is not int or not 0 <= rank <= outcome.MAX_RANK):
            raise ValueError(f"rank must be an integer from 0 to {outcome.MAX_RANK}")
        if offset is not None and (type(offset) is not int or offset < 0):
            raise ValueError("offset must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= self.MAX_LOG_BYTES:
            raise ValueError(f"limit must be between 1 and {self.MAX_LOG_BYTES}")
        if type(attempt) is not int:
            raise ValueError("Invalid attempt number")
        self.attempt_dir(execution_id, attempt)  # Validates both, and work_root.
        assert self.config.work_root is not None
        relative = f"{execution_id}/attempts/{attempt}"
        if rank is not None:
            relative = f"{relative}/ranks/{rank}"
        self._require_session(Operation.LOGS, job_id)
        return self._read_window(
            self.config.work_root,
            f"{relative}/{user_output.USER_OUTPUT_FILE}",
            offset=offset,
            limit=limit,
            job_id=job_id,
        )

    ARCHIVED_FILES: ClassVar[tuple[str, ...]] = ("output.pkl", nest_source.ARCHIVE_FILE)
    """The files of an attempt's artifact directory the run archive copies (#392):
    its serialized result and its source archive. Never `input.pkl`, which may hold
    user data."""

    @operation(logger, "Slurm read_artifact_window")
    def read_artifact_window(
        self,
        execution_id: str,
        attempt: int,
        name: str,
        *,
        job_id: int | None = None,
        offset: int = 0,
        limit: int = DEFAULT_LOG_BYTES,
    ) -> LogWindow | None:
        """
        Reads a bounded part of one of an attempt's
        [`backends.slurm.SlurmBackend.ARCHIVED_FILES`] in its own artifact directory
        ([`backends.slurm.SlurmBackend.attempt_dir`]), for the run archive (#392).
        Read-only, and never unpickled or extracted.

        The path and the checks are those of
        [`backends.slurm.SlurmBackend.read_output_window`]: only a validated
        execution ID, an integer and a name from the fixed list become part of it,
        and a path that is not a regular file, or is a symbolic link, is reported
        as no file.

        Returns:
            [`backends.slurm.LogWindow`] or `None`: The bytes read, or `None` when
                the file does not exist (yet, or any more).

        Raises:
            `ValueError`: If an argument is invalid, `name` is not in the list, or
                `work_root` is missing.
            [`errors.SessionUnavailableError`]: If the transport cannot read now.
            [`errors.InfrastructureError`]: If the remote read fails.
        """
        if name not in self.ARCHIVED_FILES:
            raise ValueError(f"The run archive does not read {name!r}")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= self.MAX_LOG_BYTES:
            raise ValueError(f"limit must be between 1 and {self.MAX_LOG_BYTES}")
        if type(attempt) is not int:
            raise ValueError("Invalid attempt number")
        self.attempt_dir(execution_id, attempt)  # Validates both, and work_root.
        assert self.config.work_root is not None
        self._require_session(Operation.RESULT, job_id)
        return self._read_window(
            self.config.work_root,
            f"{execution_id}/attempts/{attempt}/{name}",
            offset=offset,
            limit=limit,
            job_id=job_id,
        )

    def archived_file_path(
        self,
        kind: str,
        execution_id: str,
        attempt: int,
        *,
        rank: int | None = None,
        job_id: int | None = None,
    ) -> tuple[str, str]:
        """
        Where the run archive read one of an attempt's files, in the attempt's own
        directory only: its function output (`output`, per `rank`), its worker or
        environment build log (`worker`, `build`, named by `job_id`) or its result
        (`result`). Runs no command.

        Returns:
            `tuple[str, str]`: `work_root` and the path below it.

        Raises:
            `ValueError`: If an argument is invalid or `work_root` is missing.
        """
        if type(attempt) is not int:
            raise ValueError("Invalid attempt number")
        self.attempt_dir(execution_id, attempt)  # Validates both, and work_root.
        assert self.config.work_root is not None
        relative = f"{execution_id}/attempts/{attempt}"
        if kind == "output":
            if rank is not None and (type(rank) is not int or not 0 <= rank <= outcome.MAX_RANK):
                raise ValueError(f"rank must be an integer from 0 to {outcome.MAX_RANK}")
            ranked = f"{relative}/ranks/{rank}" if rank is not None else relative
            return self.config.work_root, f"{ranked}/{user_output.USER_OUTPUT_FILE}"
        if kind in ("worker", "build"):
            if job_id is None:
                raise ValueError("A log's path needs its job ID")
            job = "worker" if kind == "worker" else "environment"
            return self.log_path(job_id, job=job, in_attempt=(execution_id, attempt))
        if kind == "result":
            return self.config.work_root, f"{relative}/output.pkl"
        raise ValueError(f"Unknown archived file kind {kind!r}")

    _SWEEP_ANSWER = re.compile(
        rb"nest-sweep (deleted|missing|noroot|fence|fenced|mismatch [a-z-]{1,20})\n"
    )

    SWEEP_QUARANTINE = ".nest-sweep-"
    """Prefix of the private directory a file is moved into, beside itself, while the
    sweep checks it: `.nest-sweep-<name>.<random>/f`."""

    SWEEP_FENCE = ".nest-sweep.fence"
    """The file in an attempt's directory holding the newest sweep generation that
    fenced it; `.nest-sweep.lock` beside it serializes every remote sweep step."""

    def attempt_fence_path(self, execution_id: str, attempt: int) -> tuple[str, str]:
        """`work_root` and an attempt's directory below it, where its sweep is fenced."""
        if type(attempt) is not int:
            raise ValueError("Invalid attempt number")
        self.attempt_dir(execution_id, attempt)  # Validates both, and work_root.
        assert self.config.work_root is not None
        return self.config.work_root, f"{execution_id}/attempts/{attempt}"

    def _sweep_prelude(self, root: str, fence: str, generation: int) -> str:
        """
        Shell that enters the attempt's directory `<root>/<fence>` (its physical path
        must be exactly that: no symbolic link below `root`), holds
        `.nest-sweep.lock` there until the command ends, and refuses (`fenced`) a
        `generation` older than the one recorded in `.nest-sweep.fence`, which it
        raises to `generation` otherwise. The working directory then pins the
        attempt's directory whatever is renamed above it.
        """
        if not self._RELATIVE_LOG_PATH.fullmatch(fence) or ".." in fence.split("/"):
            raise ValueError("Invalid attempt directory")
        if type(generation) is not int or generation < 1:
            raise ValueError("generation must be a positive integer")
        lock, mark = ".nest-sweep.lock", self.SWEEP_FENCE
        return (
            f"r=$(cd -P -- {shlex.quote(root)} 2>/dev/null && pwd -P) "
            "|| { echo 'nest-sweep noroot'; exit 0; }; "
            f'a="$r/{fence}"; '
            "cd -P -- \"$a\" 2>/dev/null || { echo 'nest-sweep missing'; exit 0; }; "
            '[ "$(pwd -P)" = "$a" ] || { echo \'nest-sweep mismatch path\'; exit 0; }; '
            f"{{ test -L {lock} || test -L {mark}; }} "
            "&& { echo 'nest-sweep mismatch fence'; exit 0; }; "
            f"exec 9>>{lock} || exit 1; flock -x -w 30 9 || exit 1; "
            f"g=0; ! test -e {mark} || g=$(cat {mark}) || exit 1; "
            "case $g in ''|*[!0-9]*) echo 'nest-sweep mismatch fence'; exit 0;; esac; "
            f"[ \"$g\" -le {generation} ] || {{ echo 'nest-sweep fenced'; exit 0; }}; "
            f'[ "$g" -eq {generation} ] || '
            f"{{ printf '%s\\n' {generation} > {mark}.tmp && mv -f -- {mark}.tmp {mark}; }} "
            "|| exit 1; "
        )

    def _sweep_answer(self, command: str, job_id: int | None) -> str:
        try:
            output = self._ssh_bounded(command, 256)
        except InfrastructureError as exc:
            exc.job_id = job_id
            raise
        answer = self._SWEEP_ANSWER.fullmatch(output)
        if answer is None:
            raise InfrastructureError(
                "The login node answered something other than a sweep result", job_id=job_id
            )
        result = answer.group(1).decode()
        if result == "noroot":
            raise InfrastructureError(
                "The work directory could not be resolved on the login node", job_id=job_id
            )
        return result

    @operation(logger, "Slurm sweep_fence")
    def sweep_fence(
        self, root: str, fence: str, *, generation: int, job_id: int | None = None
    ) -> str:
        """
        Fences an attempt's directory for sweep `generation` before anything else
        of its sweep happens, so every remote step of an older generation is
        refused from then on (#431 Phase 2).

        Returns:
            `str`: `fence`; `fenced` when a newer generation fenced it already;
                `missing` when the directory is gone; or `mismatch <why>`.

        Raises:
            `ValueError`, [`errors.SessionUnavailableError`],
            [`errors.InfrastructureError`]: As
                [`backends.slurm.SlurmBackend.delete_verified_file`].
        """
        self._require_session(Operation.PREPARE, job_id)
        command = self._sweep_prelude(root, fence, generation) + "echo 'nest-sweep fence'"
        return self._sweep_answer(command, job_id)

    @operation(logger, "Slurm delete_verified_file")
    def delete_verified_file(
        self,
        root: str,
        relative: str,
        *,
        fence: str,
        generation: int,
        size: int,
        sha256: str,
        job_id: int | None = None,
    ) -> str:
        """
        Deletes the bytes of `<root>/<relative>` only when it is the file the run
        archive holds, exactly `size` bytes with sha256 `sha256`. The one write the
        run archive's sweep makes (#431 Phase 2). `relative` lies in the attempt's
        directory `fence`.

        1. The command runs fenced ([`backends.slurm.SlurmBackend.sweep_fence`]):
           in the attempt's directory, pinned as its working directory, under
           its lock, and refused (`fenced`) for an older `generation`.
        2. Only when the name is a regular file (a symbolic link is neither
           followed nor moved), it moves it into a new private directory beside
           it, `.nest-sweep-<name>.<random>/f` (`mktemp -d`, then a rename into
           it). Anything put at the old name afterwards is not touched.
        3. It opens what it moved, read-write, once, and checks through that
           descriptor: a writable regular file, the same size, device, inode,
           link count and nanosecond times as the moved name before and after
           hashing, exactly that size and sha256, and no other hard link
           (`linked`), since destroying the inode empties every link to it.
        4. It marks the quarantine directory (`t`). A `t` that is there is
           taken as the mark without another check; otherwise `set -C` makes it.
           Then it destroys the bytes through that descriptor (truncating the
           inode it hashed, by `/proc/$$/fd/3`), not by any name, so a file
           swapped in under a name after the check is never what is destroyed.
           Only then does it remove the emptied name, the mark and the directory
           when it is empty, after checking that the name is still that inode.

        On a mismatch it puts the file back with `ln -P -T`, which never replaces
        a file or enters a directory that took the old name meanwhile (then the
        file stays in its quarantine directory for an operator). The quarantined
        name is then removed by name.
        The sweep removes two names by name, `f` and `t`, at three points,
        and each removal has a window that `sh` cannot close: no command takes
        a name away only while it is still the inode that was checked, so a
        file put under the name after that last check can be removed instead.
        - After a truncation: the emptied name `f` and the mark `t`, removed
          after the last check of `f`.
        - In the recovery of an emptied quarantine: the same two names, removed
          after the check that `f` is empty.
        - In a restore: the quarantined name, removed after the link-back, by
          which time the file itself is under its old name.
        What can be removed unverified is a file put under one of those names
        inside the private directory between the last check and the removal.
        The directory is made with `mktemp -d` and Nest puts nothing in it but
        `f` and `t`, so only a process running as the HPC identity can put a
        file there, and the sweep does not defend against one. The archived
        bytes are destroyed only through the checked descriptor. These windows
        are accepted as a limit of `sh` (decision on #431).
        When the sweep makes its mark, a `t` that it finds is taken as the mark without another check; `set -C` refuses only a regular file or a dangling link under that name, and the sweep stops then. Anything else put there in that moment falls under the same window: it can leave no mark, or block the sweep until its timeout.
        A sweep interrupted after step 2
        is finished or restored by the next: one quarantine directory and no
        file at the old name are checked the same way; more than one is refused.
        When that directory holds no file named `f`, the answer is `missing` and
        the directory is left exactly as it is: Nest removes nothing in it, not
        a file named `t` nor the directory when it is empty, since it knows the
        directory by its name's shape only and nothing says Nest made it.
        A file `t` in that directory counts as Nest's mark only when it is an
        empty regular file that is not a link and has a link count of exactly 1,
        read without following links. When it is there and is not that, the
        answer is `mismatch quarantine-busy` and nothing in the directory is
        touched.
        A marked quarantine is never restored: its file is removed when it is
        empty (the destruction finished) and otherwise kept for an operator.
        One interrupted between the `mktemp -d` of step 2 and the rename leaves
        an empty directory of the shape `mktemp` makes beside the intact file.
        It is left there and is not a quarantine: only a directory beside the
        file that holds something counts as one and refuses the sweep, since
        nothing says that Nest made an empty one. So the next sweep goes on,
        and each stop of that kind leaves one empty directory behind. Only a
        listing of the directory that ends well and prints nothing says
        empty; any other outcome, such as a listing that failed, says it
        holds something.

        The fence, lock and quarantine guard against Nest's own Controllers
        acting late (a paused or partitioned sweeper, an interrupted command).
        They are not a defence against processes running as the HPC identity,
        which in Mode A can already change or delete any run file.

        Returns:
            `str`: `deleted`; `missing` when there is no such file (any more);
                `fenced` when a newer sweep generation fenced the attempt; or
                `mismatch <why>` when there is one but it is not that file, which
                is kept.

        Raises:
            `ValueError`: If an argument is invalid.
            [`errors.SessionUnavailableError`]: If the transport cannot write now.
            [`errors.InfrastructureError`]: If `root` cannot be resolved (the work
                directory may be unmounted, so nothing is known), the remote
                command fails, or the login node answers something else.
        """
        if not self._RELATIVE_LOG_PATH.fullmatch(relative) or ".." in relative.split("/"):
            raise ValueError("Invalid file path")
        if not relative.startswith(fence + "/"):
            raise ValueError("The file is not in the attempt's directory")
        sub, _, name = relative[len(fence) + 1 :].rpartition("/")
        if name.startswith("."):
            raise ValueError("Invalid file path")
        if type(size) is not int or size < 0 or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError("size and sha256 must describe the archived file")
        self._require_session(Operation.PREPARE, job_id)
        fd = "/proc/$$/fd/3"
        prefix = shlex.quote(f"{self.SWEEP_QUARANTINE}{name}.")
        enter = (
            f'd="$a/{sub}"; '
            "cd -P -- \"$d\" 2>/dev/null || { echo 'nest-sweep missing'; exit 0; }; "
            '[ "$(pwd -P)" = "$d" ] || { echo \'nest-sweep mismatch path\'; exit 0; }; '
            if sub
            else ""
        )
        command = (
            self._sweep_prelude(fence=fence, root=root, generation=generation)
            + enter
            + f"n={shlex.quote(name)}; p={prefix}; "
            'e() { test -e "$1" || test -L "$1"; }; '
            # A quarantine is a directory below the prefix that holds something. An
            # empty one is not counted and never removed: nothing says that Nest
            # made it, since anything running as the HPC identity can (#431). What
            # the listing of the directory prints says empty, and only that:
            # `ls -A --` of an empty directory prints nothing and ends well,
            # so the `.` that follows it is the whole output. A directory
            # that holds something makes `ls` print its entries before the
            # `.`; a name of newlines alone does too. A listing that fails or
            # is killed is not followed by the `.`, so it says the directory
            # holds something.
            'c=0; for x in ./"$p"*; do test -d "$x" && ! test -L "$x" '
            '&& { s=$(ls -A -- "$x" 2>/dev/null && echo .); '
            "case $s in .) ;; *) c=$((c + 1)); qd=$x;; esac; }; done; "
            'if e "$n"; then '
            "[ $c -eq 0 ] || { echo 'nest-sweep mismatch quarantine-busy'; exit 0; }; "
            '{ test -f "$n" && ! test -L "$n"; } '
            "|| { echo 'nest-sweep mismatch not-a-file'; exit 0; }; "
            'qd=$(mktemp -d "./${p}XXXXXXXX") || exit 1; '
            'mv -- "$n" "$qd/f" || exit 1; '
            "else [ $c -eq 0 ] && { echo 'nest-sweep missing'; exit 0; }; "
            "[ $c -eq 1 ] || { echo 'nest-sweep mismatch quarantine-busy'; exit 0; }; "
            # No file in that directory: nothing is finished or restored, and
            # nothing there is removed. The directory is known by its name's
            # shape only, so Nest did not show that it made it or a `t` in it.
            "e \"$qd/f\" || { echo 'nest-sweep missing'; exit 0; }; "
            # Nest's mark is an empty regular file with no other hard link: the
            # one Nest makes always has a link count of 1. A `t` that is there and
            # is not exactly that is not shown to be Nest's, so nothing in the
            # directory is touched: not by the marked branch below, and not by
            # the mark the resume path makes. The link count is read without
            # following a link (`stat` without `-L`).
            'if e "$qd/t" && ! { test -f "$qd/t" && ! test -L "$qd/t" '
            '&& ! test -s "$qd/t" '
            '&& [ "$(stat -c \'%h\' -- "$qd/t")" = 1 ]; }; '
            "then echo 'nest-sweep mismatch quarantine-busy'; exit 0; fi; "
            # Marked: an earlier sweep verified this file and began destroying
            # it. Its emptied inode is never put back under the old name.
            'if test -e "$qd/t" && test -f "$qd/f" && ! test -L "$qd/f" '
            f'&& ! test -s "$qd/f" && [ {size} -gt 0 ]; then '
            'rm -f -- "$qd/f" "$qd/t" && rmdir -- "$qd"; '
            "echo 'nest-sweep deleted'; exit 0; fi; "
            'fi; q="$qd/f"; '
            ": nest-sweep-quarantined; "
            'k() { ! test -e "$qd/t" && ln -P -T -- "$q" "$n" 2>/dev/null '
            '&& { rm -f -- "$q"; rmdir -- "$qd"; }; '
            'echo "nest-sweep mismatch $1"; exit 0; }; '
            '{ test -f "$q" && ! test -L "$q"; } || k not-a-file; '
            'test -w "$q" || k read-only; '
            '{ command exec 3<>"$q"; } 2>/dev/null || k unreadable; '
            f"b=$(stat -L -c '%s %d:%i %h %y %z' {fd}) || exit 1; "
            "o=$(stat -c '%s %d:%i %h %y %z' -- \"$q\" 2>/dev/null) || k gone; "
            '[ "$b" = "$o" ] || k changed; '
            "h=$(sha256sum <&3) || exit 1; h=${h%% *}; "
            "o=$(stat -c '%s %d:%i %h %y %z' -- \"$q\" 2>/dev/null) || k gone; "
            '[ "$b" = "$o" ] || k changed; '
            f'set -- $b; i=$2; [ "$1" = {size} ] && [ "$h" = {sha256} ] || k digest; '
            '[ "$3" = 1 ] || k linked; '
            ": nest-sweep-verified; "
            # The mark is made with `set -C`, in a subshell so that no later
            # redirection inherits it. A `t` that is there is taken as the mark
            # without another check. `set -C` refuses only a regular file or a
            # dangling link under that name, and the sweep stops then. Anything
            # else put under that name in that moment falls under the accepted
            # window: it can leave no mark, or block the sweep until its
            # timeout.
            'test -e "$qd/t" || { ( set -C; : > "$qd/t" ) 2>/dev/null || exit 1; }; '
            ": nest-sweep-marked; "
            f": > {fd} || exit 1; "
            ": nest-sweep-truncated; "
            f"set -- $(stat -L -c '%s %d:%i' {fd}); "
            # The bytes are destroyed through that descriptor alone. The emptied
            # name and the mark are then removed by name, after checking that
            # the name is still the inode that was checked. That removal has
            # a window: no
            # command takes a name away only while it is still that inode, so a
            # file put under the name inside the private directory after that
            # last check can be removed instead. The window is accepted (the
            # decision on #431): the directory is Nest's own, made with
            # `mktemp -d`, and only a process running as the HPC identity can
            # put a file there.
            '[ "$1" = 0 ] && [ "$2" = "$i" ] || exit 1; '
            '[ "$(stat -c \'%d:%i\' -- "$q" 2>/dev/null)" = "$i" ] '
            '&& rm -f -- "$q" "$qd/t" && rmdir -- "$qd" 2>/dev/null; '
            "echo 'nest-sweep deleted'"
        )
        return self._sweep_answer(command, job_id)

    _RELATIVE_LOG_PATH = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*")

    def _read_window(
        self, root: str, relative: str, *, offset: int | None, limit: int, job_id: int | None
    ) -> LogWindow | None:
        """
        Reads `limit` bytes of `<root>/<relative>` from `offset` (or its end); see the
        callers. `root` is operator configuration; `relative` is built by the caller
        from validated IDs and integers only.

        The file is opened once, on a descriptor, and everything is read from that
        descriptor. It is read only when what was opened is a regular file whose
        resolved path is exactly `<root, resolved>/<relative>`: a symbolic link in
        any component below `root` (the file, its attempt or rank directory), or one
        swapped in between the check and the open, changes the resolved path and is
        reported as no log. Opening a FIFO put in its place blocks only until the
        transport's timeout.
        """
        if not self._RELATIVE_LOG_PATH.fullmatch(relative) or ".." in relative.split("/"):
            raise ValueError("Invalid log path")
        start = str(offset) if offset is not None else f"$(( s > {limit} ? s - {limit} : 0 ))"
        fd = "/proc/$$/fd/3"
        command = (
            f"r=$(cd -P -- {shlex.quote(root)} 2>/dev/null && pwd -P) || exit 0; "
            f'p="$r/{relative}"; '
            'test -f "$p" || exit 0; '
            'exec 3<"$p" 2>/dev/null || exit 0; '
            f'test -f {fd} && [ "$(readlink {fd})" = "$p" ] || exit 0; '
            # %y and %z are the times to the nanosecond: "date time zone".
            f"m=$(stat -L -c '%s %d:%i %y %z %Y' {fd}) || exit 1; set -- $m; "
            f"s=$(($1)); st={start}; a=$(( $(date +%s) - $9 )); "
            "printf 'nest-log %s %s %s@%s_%s@%s_%s %s\\n' "
            '"$s" "$st" "$2" "$3" "$4" "$6" "$7" "$a"; '
            f'if [ "$st" -lt "$s" ]; then tail -c +$((st + 1)) <&3 | head -c {limit}; fi'
        )
        try:
            output = self._ssh_bounded(command, limit + 256)
        except InfrastructureError as exc:
            exc.job_id = job_id
            raise
        if not output:
            return None
        header = self._LOG_HEADER.match(output)
        if header is None:
            raise InfrastructureError(
                "The login node answered something other than a log window", job_id=job_id
            )
        size, begin = int(header.group(1)), int(header.group(2))
        identity = header.group(3).decode() if header.group(3) else None
        age = int(header.group(4)) if header.group(4) else None
        data = output[header.end() :][:limit]
        # A file that grew between measuring and reading is at least that long.
        if data:
            size = max(size, begin + len(data))
        return LogWindow(data=data, offset=begin, size=size, identity=identity, age=age)

    _ACCOUNTING_FIELDS: ClassVar[tuple[str, ...]] = (
        "JobID",
        "State",
        "ExitCode",
        "Elapsed",
        "Account",
        "User",
        "NodeList",
        "AllocTRES",
    )

    @operation(logger, "Slurm accounting")
    def accounting(self, job_id: int) -> SlurmAccounting | None:
        """
        Reads a job's allocation record from Slurm accounting (`sacct`). Read-only.

        Reports what Slurm recorded and nothing more: it does not decide whether
        the user's function succeeded, and a missing record is `None`, never zero
        usage.

        Args:
            job_id (`int`): Slurm job ID.

        Returns:
            [`backends.slurm.SlurmAccounting`] or `None`: The record, or `None`
                when accounting does not know the job.

        Raises:
            [`errors.SessionUnavailableError`]: If the transport cannot read now.
            [`errors.InfrastructureError`]: If the remote query fails.
        """
        job_id = int(job_id)
        self._require_session(Operation.ACCOUNTING, job_id)
        output = self._run_remote(
            f"sacct -X -n -P --jobs={job_id} --format={','.join(self._ACCOUNTING_FIELDS)}"
        )
        line = output.splitlines()[0] if output else ""
        if not line.strip():
            return None
        fields = [*line.split("|"), *[""] * len(self._ACCOUNTING_FIELDS)]
        return SlurmAccounting(
            job_id=job_id,
            state=fields[1].strip() or "UNKNOWN",
            exit_code=_field(fields[2]),
            elapsed=_field(fields[3]),
            account=_field(fields[4]),
            user=_field(fields[5]),
            node_list=_field(fields[6]),
            alloc_tres=_field(fields[7]),
        )

    ACCOUNTING_BATCH_LIMIT = 500
    """Most jobs one [`backends.slurm.SlurmBackend.accounting_batch`] call names."""
    _ACCOUNTING_BATCH_BYTES = 8 * 1024 * 1024
    _RAW_RECORD_BYTES = 16384
    _BATCH_FIELDS: ClassVar[tuple[str, ...]] = (
        "JobIDRaw",
        "State",
        "ExitCode",
        "Submit",
        "Start",
        "End",
        "ElapsedRaw",
        "Account",
        "User",
        "NodeList",
        "AllocTRES",
        "TotalCPU",
        "MaxRSS",
        # Last, so the positions above never move.
        "Partition",
        "QOS",
    )

    @operation(logger, "Slurm accounting batch")
    def accounting_batch(self, job_ids: list[int]) -> dict[int, list[SlurmJobAccounting]]:
        """
        Reads several jobs' accounting records, with their steps, in one `sacct`
        call. Read-only.

        With `-D`, every record Slurm keeps under a job ID is returned, oldest
        first: a job ID Slurm reused (after its counter wrapped, or a reset
        accounting database) or a requeued job has several. Which one belongs to
        an attempt is the caller's decision (see [`accounting.matching_record`]);
        none is chosen here.

        The allocation line gives the state, exit code, times, `AllocTRES`, nodes
        and `TotalCPU` (summed over its steps); the step lines give `MaxRSS`, of
        which the largest is kept. Times are printed under `TZ=UTC`. A job
        accounting does not report is absent from the result, never zero usage.

        Args:
            job_ids (`list[int]`): Slurm job IDs, at most
                [`backends.slurm.SlurmBackend.ACCOUNTING_BATCH_LIMIT`].

        Returns:
            `dict[int, list[SlurmJobAccounting]]`: The records Slurm reported, by
                job ID, in the order Slurm printed them.

        Raises:
            `ValueError`: If no job, or too many, are named, or one is not positive.
            [`errors.SessionUnavailableError`]: If the transport cannot read now.
            [`errors.InfrastructureError`]: If the remote query fails.
        """
        ids = sorted({int(job_id) for job_id in job_ids})
        if not ids or len(ids) > self.ACCOUNTING_BATCH_LIMIT or ids[0] <= 0:
            raise ValueError(f"Name 1 to {self.ACCOUNTING_BATCH_LIMIT} positive Slurm job IDs")
        self._require_session(Operation.ACCOUNTING)
        output = self._ssh_bounded(
            f"TZ=UTC sacct -n -P -D --jobs={','.join(map(str, ids))} "
            f"--format={','.join(self._BATCH_FIELDS)}",
            self._ACCOUNTING_BATCH_BYTES,
        ).decode(errors="replace")
        wanted = set(ids)
        # Each allocation line starts a record; the step lines that follow it
        # belong to it. With -D a reused or requeued job ID has several records.
        groups: list[tuple[int, list[str], list[list[str]], list[str]]] = []
        last: dict[int, int] = {}
        for line in output.splitlines():
            if not line.strip():
                continue
            fields = [*line.split("|"), *[""] * len(self._BATCH_FIELDS)]
            job = fields[0].strip()
            head = job.split(".", 1)[0]
            if not head.isdigit() or int(head) not in wanted:
                continue
            if job == head:
                last[int(head)] = len(groups)
                groups.append((int(head), fields, [fields], [line]))
            elif int(head) in last:
                _, _, rows, lines = groups[last[int(head)]]
                rows.append(fields)
                lines.append(line)
        records: dict[int, list[SlurmJobAccounting]] = {}
        for job_id, allocation, rows, lines in groups:
            reported = [v for v in (parse_size(r[12]) for r in rows) if v is not None]
            elapsed = allocation[6].strip()
            tres = parse_tres(allocation[10])
            records.setdefault(job_id, []).append(
                SlurmJobAccounting(
                    job_id=job_id,
                    state=allocation[1].strip() or "UNKNOWN",
                    exit_code=_field(allocation[2]),
                    submit_time=parse_slurm_time(allocation[3]),
                    start_time=parse_slurm_time(allocation[4]),
                    end_time=parse_slurm_time(allocation[5]),
                    elapsed_seconds=int(elapsed) if elapsed.isdigit() else None,
                    account=_field(allocation[7]),
                    user=_field(allocation[8]),
                    node_list=_field(allocation[9]),
                    alloc_tres=_field(allocation[10]),
                    total_cpu_seconds=parse_cpu_time(allocation[11]),
                    max_rss_bytes=max(reported) if reported else None,
                    alloc_cpus=tres.cpus,
                    alloc_memory_mb=tres.memory_mb,
                    alloc_gpus=tres.gpus,
                    gpu_type=tres.gpu_type,
                    partition=_field(allocation[13]),
                    qos=_field(allocation[14]),
                    raw="\n".join(lines)[: self._RAW_RECORD_BYTES],
                )
            )
        return records

    SUBMISSION_SEARCH_BYTES = 4 * 1024 * 1024
    """Most `sacct` output one [`backends.slurm.SlurmBackend.submission_records`] reads."""
    _SUBMISSION_FIELDS: ClassVar[tuple[str, ...]] = (
        "JobIDRaw",
        "Submit",
        "Account",
        "User",
        "State",
        # Free text last, so a `|` in them never moves the fields above.
        "Comment",
        "SubmitLine",
    )
    _UNIX_USER = re.compile(r"[A-Za-z_][A-Za-z0-9._-]{0,63}")

    @operation(logger, "Slurm submission search")
    def submission_records(
        self, user: str, start: datetime, end: datetime
    ) -> list[SlurmSubmissionRecord]:
        """
        Lists the job allocations of `user` that Slurm accounting holds for the
        window from `start` to `end`, with each job's `Comment` and `SubmitLine`.
        Read-only, one bounded `sacct` call (times under `TZ=UTC`); it submits,
        changes and cancels nothing.

        Used to reconcile an attempt whose `sbatch` outcome is unknown (see
        [`submission_reconcile`]). An empty result is not, alone, proof that
        nothing was submitted: accounting can lag, and the caller decides what
        counts as evidence.

        Args:
            user (`str`): HPC UNIX user whose jobs are listed.
            start, end (`datetime`): Timezone-aware bounds of the window.

        Returns:
            `list[SlurmSubmissionRecord]`: The records, in the order `sacct`
                printed them.

        Raises:
            `ValueError`: If the user name or window is invalid.
            [`errors.InfrastructureError`]: If a line is not a record of the
                requested fields with a numeric job ID; no partial result is
                returned.
            [`errors.ResultTooLargeError`]: If the output exceeds
                [`backends.slurm.SlurmBackend.SUBMISSION_SEARCH_BYTES`].
            [`errors.SessionUnavailableError`]: If the transport cannot read now.
            [`errors.InfrastructureError`]: If the remote query fails (an `sacct`
                without `SubmitLine` fails too).
        """
        if not self._UNIX_USER.fullmatch(user):
            raise ValueError("Invalid UNIX user name")
        if start.tzinfo is None or end.tzinfo is None or not start < end:
            raise ValueError("The search window needs timezone-aware bounds, start before end")
        self._require_session(Operation.ACCOUNTING)
        stamp = "%Y-%m-%dT%H:%M:%S"
        output = self._ssh_bounded(
            f"TZ=UTC sacct -X -n -P --user={user} "
            f"--starttime={start.astimezone(UTC).strftime(stamp)} "
            f"--endtime={end.astimezone(UTC).strftime(stamp)} "
            f"--format={','.join(self._SUBMISSION_FIELDS)}",
            self.SUBMISSION_SEARCH_BYTES,
        ).decode(errors="replace")
        records = []
        for line in output.splitlines():
            if not line.strip():
                continue
            parts = line.split("|")
            if len(parts) < len(self._SUBMISSION_FIELDS) or not parts[0].strip().isdigit():
                # Never silently drop a record that could be the job sought.
                raise InfrastructureError("sacct printed a record Nest cannot read")
            records.append(
                SlurmSubmissionRecord(
                    job_id=int(parts[0].strip()),
                    state=parts[4].strip() or "UNKNOWN",
                    raw=line,
                    submit_time=parse_slurm_time(parts[1]),
                    account=_field(parts[2]),
                    user=_field(parts[3]),
                    comment=_field(parts[5]),
                    submit_line=_field("|".join(parts[6:])),
                )
            )
        return records

    def execution_dir(self, execution_id: str) -> str:
        """
        Returns the remote execution directory for an Execution ID. Runs no command.

        Args:
            execution_id (`str`): ID from [`backends.slurm.new_execution_id`].

        Returns:
            `str`: `<work_root>/<execution_id>`.

        Raises:
            `ValueError`: If the ID is malformed, or `work_root` is missing or relative.
        """
        if not _EXECUTION_ID.fullmatch(execution_id):
            raise ValueError("Invalid execution ID")
        if not self.config.work_root:
            raise ValueError("Slurm work_root is not configured")
        work_root = self.config.work_root
        if not work_root.startswith("/"):
            raise ValueError("Slurm work_root must be an absolute path")
        return f"{work_root.rstrip('/')}/{execution_id}"

    def attempt_dir(self, execution_id: str, attempt: int | None) -> str:
        """
        Returns an attempt's artifact directory. Runs no command.

        Args:
            execution_id (`str`): ID from [`backends.slurm.new_execution_id`].
            attempt (`int`, *optional*): Attempt number, for a worker that speaks
                [`outcome.WORKER_PROTOCOL`]. `None` selects the shared execution
                directory, as a legacy worker uses.

        Returns:
            `str`: `<work_root>/<execution_id>/attempts/<attempt>`, or the execution
                directory.

        Raises:
            `ValueError`: If the ID or attempt number is malformed, or `work_root`
                is missing or relative.
        """
        execution = self.execution_dir(execution_id)
        if attempt is None:
            return execution
        if type(attempt) is not int or not 1 <= attempt < 10**9:
            raise ValueError("Invalid attempt number")
        return f"{execution}/attempts/{attempt}"

    def worker_protocol(self) -> int:
        """
        Reads the protocol the deployed worker script declares
        (`# nest-worker-protocol: N`), before a submission. A script without the
        line predates the outcome record: protocol 1.

        Raises:
            `ValueError`: If `worker_workdir` is not configured.
            [`errors.SessionUnavailableError`], [`errors.SSHError`],
            [`errors.RemoteCommandError`], [`errors.SSHTimeoutError`]: If the
                script cannot be read; nothing is submitted then.
        """
        if not self.config.worker_workdir:
            raise ValueError("worker_workdir is not configured")
        if self.config.worker_bundle is not None:
            # The bundle's own script: what every job of this Controller runs.
            match = re.search(
                r"^# nest-worker-protocol: ([1-9][0-9]{0,2})$",
                self.config.worker_bundle.read_script("worker.sbatch"),
                re.MULTILINE,
            )
            return int(match.group(1)) if match else 1
        self._require_session(Operation.SUBMIT)
        script = shlex.quote(f"{self.config.worker_workdir.rstrip('/')}/{WORKER_SCRIPT}")
        output = self._run_remote(
            f"test -r {script} && sed -n 's/^# nest-worker-protocol: \\([1-9][0-9]\\{{0,2\\}}\\)$/\\1/p' "
            f"{script} | head -n 1"
        )
        return int(output) if output.isdigit() else 1

    def require_worker_features(
        self,
        *,
        distributed: bool,
        source: bool,
        worker_protocol: int | None = None,
        step_options: bool = False,
    ) -> int | None:
        """
        Refuses a call the deployed worker script cannot run: a distributed call
        before [`outcome.DISTRIBUTED_PROTOCOL`], a call with source before
        [`outcome.SOURCE_PROTOCOL`], or any call on a Platform whose
        `CONTAINER_EXECUTABLE` is not `apptainer` when the script does not declare it
        (see [`backends.slurm.SlurmBackend.worker_container_executable`]). The
        Controller calls it before an environment build too, so such a call never
        spends a build first.

        Args:
            distributed (`bool`): The call runs ranks on several nodes.
            source (`bool`): The call carries the caller's source archive.
            worker_protocol (`int`, *optional*): The protocol, when the caller
                already read it; read here otherwise (only when either feature is
                asked for).
            step_options (`bool`, *optional*, defaults to `False`): The call sets
                structured `srun` step options, which need a worker script that
                declares them (see
                [`backends.slurm.SlurmBackend.worker_step_options`]).

        Returns:
            `int` | `None`: The protocol read or given, or `None` when neither
                feature is asked for and none was given.

        Raises:
            [`errors.WorkerProtocolError`]: If the worker predates a feature the
                call needs; nothing was staged or submitted.
            [`errors.InfrastructureError`]: If the script cannot be read.
        """
        container = self.config.container_executable
        if container != DEFAULT_CONTAINER_EXECUTABLE and not self.worker_container_executable():
            logger.error("The deployed worker script does not run %r", container)
            raise WorkerProtocolError(CONTAINER_TEXT)
        if step_options and not self.worker_step_options():
            raise WorkerProtocolError(
                "The call sets structured Slurm step options (slurm={'srun': ...}), but the "
                "deployed worker script does not apply them; update the Platform's Nest "
                "checkout. Nothing was staged or submitted"
            )
        if not (distributed or source):
            return worker_protocol
        protocol = worker_protocol if worker_protocol is not None else self.worker_protocol()
        if distributed and protocol < outcome.DISTRIBUTED_PROTOCOL:
            raise WorkerProtocolError(
                f"The deployed worker script declares protocol {protocol}, which predates "
                f"distributed calls (protocol {outcome.DISTRIBUTED_PROTOCOL}); update the "
                "Platform's Nest checkout. Nothing was staged or submitted"
            )
        if source and protocol < outcome.SOURCE_PROTOCOL:
            raise WorkerProtocolError(
                f"The deployed worker script declares protocol {protocol}, which predates "
                f"source packaging (protocol {outcome.SOURCE_PROTOCOL}); update the "
                "Platform's Nest checkout, or call with @nest.remote(source=False) to send "
                "no source. Nothing was staged or submitted"
            )
        return protocol

    def worker_interconnect_preflight(self) -> bool:
        """
        Whether the deployed worker script runs the interconnect preflight on every
        GPU call: it declares both `# nest-worker-interconnect-preflight: 1` (honors
        the preflight arguments) and
        `# nest-worker-interconnect-preflight-all-gpu: 1` (also runs the check for a
        single-process or single-node GPU call, which an older script skipped). Read
        before a GPU submission the Platform requires to pass. A script from before
        either line could not enforce `fail`, so it is refused before staging.

        Raises:
            Like [`backends.slurm.SlurmBackend.worker_protocol`].
        """
        return self._worker_declares(
            "nest-worker-interconnect-preflight"
        ) and self._worker_declares("nest-worker-interconnect-preflight-all-gpu")

    def worker_step_options(self) -> bool:
        """
        Whether the deployed worker script applies structured `srun` step options
        (`# nest-worker-srun-options: 1`, its thirteenth argument), read before a
        call that sets any. A script without the line would ignore them.

        Raises:
            Like [`backends.slurm.SlurmBackend.worker_protocol`].
        """
        return self._worker_declares("nest-worker-srun-options")

    def worker_container_executable(self) -> bool:
        """
        Whether the deployed worker script runs the container program it is given
        (`# nest-worker-container-executable: 1`, its fourteenth argument), read before
        a submission on a Platform whose `CONTAINER_EXECUTABLE` is not `apptainer`. A
        script without the line would run `apptainer` regardless.

        Raises:
            Like [`backends.slurm.SlurmBackend.worker_protocol`].
        """
        return self._worker_declares("nest-worker-container-executable")

    def _worker_declares(self, marker: str) -> bool:
        """Whether the deployed worker script has the line `# <marker>: 1`."""
        if not self.config.worker_workdir:
            raise ValueError("worker_workdir is not configured")
        if self.config.worker_bundle is not None:
            text = self.config.worker_bundle.read_script("worker.sbatch")
            return f"\n# {marker}: 1\n" in f"\n{text}"
        self._require_session(Operation.SUBMIT)
        script = shlex.quote(f"{self.config.worker_workdir.rstrip('/')}/{WORKER_SCRIPT}")
        output = self._run_remote(f"grep -c '^# {marker}: 1$' {script} || true")
        return output.strip() not in ("", "0")

    @operation(logger, "Slurm stage_payload")
    def stage_payload(
        self,
        payload: bytes,
        execution_id: str | None = None,
        *,
        attempt: int | None = None,
        python_version: str | None = None,
    ) -> str:
        """
        Uploads a payload as `input.pkl` in the attempt's artifact directory (see
        [`backends.slurm.SlurmBackend.attempt_dir`]), and removes any outcome
        record already there, so it is never read as this attempt's. With
        `python_version`, writes it beside the payload as
        [`python_version.VERSION_FILE`] in the same command, for the worker to
        check before unpickling; without, removes any such file there.

        Args:
            payload (`bytes`): Serialized function and arguments.
            execution_id (`str`, *optional*): Execution ID naming the directory. The
                Controller passes the ID it already recorded; omitted, a new one is
                generated.
            attempt (`int`, *optional*): Attempt number, for a protocol 2 worker.
            python_version (`str`, *optional*): The client's Python major.minor
                (`ExecuteRequest.python_version`), such as `3.14`.

        Returns:
            `str`: The artifact directory under `work_root`.

        Raises:
            `ValueError`: If the ID or `python_version` is malformed, or `work_root`
                is missing or relative.
            [`errors.SSHError`] or [`errors.RemoteCommandError`]: If the upload fails.
            [`errors.SSHTimeoutError`]: If the upload exceeds `ssh_timeout`.
        """
        if python_version is not None and not nest_python.is_version(python_version):
            raise ValueError(f"Invalid Python version {python_version!r}")
        job_dir = self.attempt_dir(execution_id or new_execution_id(), attempt)
        self._require_session(Operation.SUBMIT)
        input_path = f"{job_dir}/input.pkl"
        logger.info(
            "Staging payload host=%s job_dir=%s payload_bytes=%s",
            self.transport.target,
            job_dir,
            len(payload),
        )

        outcome_path = f"{job_dir}/{outcome.OUTCOME_FILE}"
        version_path = shlex.quote(f"{job_dir}/{nest_python.VERSION_FILE}")
        record_version = (
            f"printf %s {shlex.quote(python_version)} > {version_path}"
            if python_version is not None
            else f"rm -f {version_path}"
        )
        command = (
            f"mkdir -p {shlex.quote(job_dir)} && rm -f {shlex.quote(outcome_path)} && "
            f"{record_version} && cat > {shlex.quote(input_path)}"
        )
        self._ssh(command, input=payload)
        return job_dir

    @operation(logger, "Slurm stage_source")
    def stage_source(
        self, source: StagedSource, execution_id: str, *, attempt: int | None = None
    ) -> str:
        """
        Uploads a verified source archive and its manifest (`source.tar.gz`,
        `source.json`; see [`source`]) into the attempt's artifact directory,
        removing any earlier extraction there. The worker script verifies and
        extracts it before the call runs.

        Returns:
            `str`: The artifact directory.

        Raises:
            `ValueError`: If the ID is malformed, or `work_root` is missing or relative.
            [`errors.InfrastructureError`]: If the upload fails over SSH.
        """
        job_dir = self.attempt_dir(execution_id, attempt)
        self._require_session(Operation.SUBMIT)
        logger.info(
            "Staging source host=%s job_dir=%s digest=%s archive_bytes=%s",
            self.transport.target,
            job_dir,
            source.digest,
            len(source.archive),
        )
        manifest = nest_source.manifest(source.digest, source.python_paths)
        directory = shlex.quote(job_dir)
        archive = shlex.quote(f"{job_dir}/{nest_source.ARCHIVE_FILE}")
        record = shlex.quote(f"{job_dir}/{nest_source.MANIFEST_FILE}")
        extracted = shlex.quote(f"{job_dir}/{nest_source.SOURCE_DIR}")
        self._ssh(
            f"mkdir -p {directory} && rm -rf {extracted} {record} && cat > {archive} && "
            f"printf %s {shlex.quote(manifest.decode())} > {record}",
            input=source.archive,
        )
        return job_dir

    def submit_payload(
        self,
        payload: bytes,
        gpu: int = 1,
        *,
        cpu: int = 0,
        environment_id: str | None = None,
        execution_id: str | None = None,
        account: str | None = None,
        partition: str | None = None,
        time: str | None = None,
        bounded: bool = False,
        before_submit: Callable[[], None] | None = None,
        attempt: int | None = None,
        nodes: int = 0,
        worker_protocol: int | None = None,
        source: StagedSource | None = None,
        partition_shape: JobShapePolicy | None = None,
        memory_mb: int | None = None,
        job_name: str | None = None,
        python_version: str | None = None,
        gpu_enforcement: GpuTypeCapability | None = None,
        step_options: tuple[str, ...] = (),
        allocation_options: tuple[str, ...] = (),
        submission_tag: str | None = None,
        log_in_attempt: bool = False,
    ) -> tuple[int, str]:
        """
        Stages a serialized call and submits the deployed worker batch script once.

        The Execution ID names the remote directory and is passed to the worker, so a
        caller that records it before calling can always find the execution, even
        when the submission outcome is unknown.

        Args:
            payload (`bytes`): Serialized function and arguments.
            gpu (`int`, *optional*, defaults to `1`): GPU count passed to
                [`backends.slurm.SlurmBackend.submit`] and to the worker script, which
                exposes the allocated GPUs to the function only when it is positive.
            cpu (`int`, *optional*, defaults to `0`): CPUs per task passed to
                [`backends.slurm.SlurmBackend.submit`]; `0` keeps the script's value.
            environment_id (`str`, *optional*): Prepared environment's 64-character
                lowercase hexadecimal ID. Omitting it selects the Nest runtime.
            execution_id (`str`, *optional*): Execution ID from
                [`backends.slurm.new_execution_id`]. Omitted, a new one is generated.
            account, partition, time (`str`, *optional*): Passed to
                [`backends.slurm.SlurmBackend.submit`]; unset uses the configured
                defaults, as before. The registry-backed Controller passes the values
                it resolved and recorded.
            bounded (`bool`, *optional*, defaults to `False`): Pin the allocation to
                [`backends.slurm.worker_shape`]: one node, one task, and an explicit
                `--cpus-per-task`, so the job holds exactly what admission reserved (a
                distributed call is always submitted with its full shape). With `gpu`
                `0` the worker's own GPU default still applies, and is reserved.
            before_submit (`Callable[[], None]`, *optional*): Called after staging,
                immediately before `sbatch`. An exception it raises propagates and
                nothing is submitted.
            attempt (`int`, *optional*): Attempt number. Given, the payload, result
                and outcome record live in the attempt's own directory and the
                worker receives it as its seventh argument; only a worker that
                declares protocol 2 (see
                [`backends.slurm.SlurmBackend.worker_protocol`]) honors it.
            nodes (`int`, *optional*, defaults to `0`): Nodes of a distributed call;
                `0` runs one process on one node. A distributed call is submitted as
                [`backends.slurm.worker_shape`] lays it out (`--nodes`,
                `--ntasks-per-node`, explicit GPUs and CPUs) and needs a worker of
                [`outcome.DISTRIBUTED_PROTOCOL`].
            worker_protocol (`int`, *optional*): The deployed worker's protocol, when
                the caller already read it; a distributed call or a call with source
                reads it otherwise.
            source ([`backends.slurm.StagedSource`], *optional*): The caller's
                verified source archive, staged beside the payload (see
                [`backends.slurm.SlurmBackend.stage_source`]). Needs a worker of
                [`outcome.SOURCE_PROTOCOL`].
            partition_shape ([`config.JobShapePolicy`], *optional*): The site values of
                the partition the call selected (see [`config.PartitionPolicy`]), used for
                the job's layout and memory in place of the Platform's own. Unset uses
                the Platform's. The interconnect preflight stays the Platform's.
            memory_mb (`int`, *optional*): Memory per node of the call
                (`@nest.remote(memory=...)`, or the worker default bounded admission
                passes explicitly), passed as `--mem`. It takes precedence over the
                `MEMORY_PER_GPU` of the Platform or the selected partition; see
                [`backends.slurm.worker_shape`].
            job_name (`str`, *optional*): The call's job name
                (`@nest.remote(job_name=...)`), passed as `--job-name` with the
                `nest-` prefix (see [`config.slurm_job_name`]). Unset keeps the worker
                script's `nest-worker`.
            python_version (`str`, *optional*): The client's Python major.minor
                (`ExecuteRequest.python_version`), staged beside the payload (see
                [`backends.slurm.SlurmBackend.stage_payload`]) so the worker refuses
                to unpickle the call with another version. Unset checks nothing.
            gpu_enforcement ([`gpu_types.GpuTypeCapability`], *optional*): How Slurm
                enforces the GPU type admission resolved for the call, passed to
                [`backends.slurm.SlurmBackend.submit`]. Needs `gpu` of at least 1;
                checked before anything is staged. Unset keeps untyped GPUs.
            step_options (`tuple[str, ...]`, *optional*): `srun` flags of the
                ranks' step, as lowered by
                [`slurm_options.ResolvedSlurmOptions.srun_args`] (such as
                `--cpu-bind=cores`). Each must be one
                [`slurm_options.is_step_flag`] accepts. Only a distributed call has
                a step, and the worker must declare the thirteenth argument (see
                [`backends.slurm.SlurmBackend.worker_step_options`]). Empty passes
                nothing, as before.
            allocation_options (`tuple[str, ...]`, *optional*): `sbatch` flags of the
                call's allocation options (see
                [`backends.slurm.SlurmBackend.submit`]), checked before anything is
                staged. They reach only the worker's `sbatch`, never an environment
                build's.
            submission_tag (`str`, *optional*): The attempt's
                [`backends.slurm.submission_tag`], passed to the worker's `sbatch`
                as `--comment` (never to an environment build's), checked before
                anything is staged. Unset passes nothing.
            log_in_attempt (`bool`, *optional*, defaults to `False`): Write the
                worker job's Slurm output into the attempt's own directory
                (`sbatch --output`, see [`backends.slurm.SlurmBackend.log_path`])
                instead of the work directory. Needs `execution_id`.

        Every worker job also requests `--mem` per node when the call sets
        `memory_mb` or the Platform (or the selected partition) sets
        `MEMORY_PER_GPU` (or, for a CPU-only call, `MEMORY_PER_CPU`). A CPU-only
        call on the Platform's CPU partition (its shape's `gpu_free`) is submitted
        with `--gpus-per-node=0`, so it holds no GPU.

        Returns:
            `tuple[int, str]`: Submitted job ID and the attempt's artifact directory.

        Raises:
            `ValueError`: If required working paths are missing or invalid, the
                environment ID is invalid, a resource count is negative, or the job
                name or Python version is invalid.
            [`errors.WorkerProtocolError`]: If the call is distributed, or carries
                source, and the deployed worker predates it; nothing was staged.
            [`errors.SubmissionUnknownError`]: If a worker job may have been
                submitted; the message names its execution directory.
            [`errors.InfrastructureError`]: If staging or submission fails over SSH.
        """
        if not self.config.worker_workdir:
            raise ValueError("worker_workdir is not configured")

        if log_in_attempt:
            if execution_id is None:
                raise ValueError("An attempt's own log needs its execution ID")
            self.log_path("%j", in_attempt=(execution_id, attempt))  # Validates.

        if environment_id is not None and not re.fullmatch(r"[0-9a-f]{64}", environment_id):
            raise ValueError("Invalid environment ID")

        if gpu < 0 or cpu < 0 or nodes < 0:
            raise ValueError("Resource counts cannot be negative")
        if gpu_enforcement is not None and (gpu < 1 or not gpu_enforcement.enforced):
            raise ValueError("A GPU type needs GPUs and a scheduler-enforced capability")

        # Validate before any SSH command.
        if job_name is not None:
            job_name = slurm_job_name(job_name)
        if python_version is not None and not nest_python.is_version(python_version):
            raise ValueError(f"Invalid Python version {python_version!r}")
        if isinstance(step_options, str) or not all(map(is_step_flag, step_options)):
            raise ValueError("Invalid srun step options")
        if step_options and nodes <= 0:
            raise ValueError("srun step options need a distributed call")
        if isinstance(allocation_options, str) or not all(
            map(is_allocation_flag, allocation_options)
        ):
            raise ValueError("Invalid sbatch allocation options")
        if submission_tag is not None and not _SUBMISSION_TAG.fullmatch(submission_tag):
            raise ValueError("Invalid submission tag")
        execution_id = execution_id or new_execution_id()
        self.attempt_dir(execution_id, attempt)
        shape = worker_shape(gpu, cpu, nodes, partition_shape or self.config.shape, memory_mb)
        # Distributed calls need protocol 3 and calls with source protocol 4.
        self.require_worker_features(
            distributed=shape.distributed,
            source=source is not None,
            worker_protocol=worker_protocol,
            step_options=bool(step_options),
        )
        preflight = self.config.shape.interconnect_preflight
        # Every GPU call is checked, single-node and single-process alike; see
        # scripts/worker.sbatch.
        if preflight == "fail" and gpu > 0 and not self.worker_interconnect_preflight():
            raise WorkerProtocolError(
                "The Platform requires a passing interconnect preflight, but the deployed "
                "worker script does not run one; update the Platform's Nest checkout. "
                "Nothing was staged or submitted"
            )

        container = self.config.container_executable

        # The worker bundle the job runs, before anything of the call is staged.
        self.ensure_worker_bundle()
        bundle = self.config.worker_bundle

        # Upload the source, then the payload, into the attempt's directory
        if source is not None:
            self.stage_source(source, execution_id, attempt=attempt)
        job_dir = self.stage_payload(
            payload, execution_id, attempt=attempt, python_version=python_version
        )
        if attempt is None:
            execution_id = job_dir.rsplit("/", 1)[-1]

        # Prepare script arguments
        script_args = (
            execution_id,
            environment_id or "",
            self.config.worker_workdir,
            current_request_id(),
            load_log_level()[0],
            # The worker enables GPU passthrough only for an explicit request, since the
            # script's own `#SBATCH` GPU default applies when `gpu` is `0`.
            str(gpu),
            "" if attempt is None else str(attempt),
        )
        if shape.distributed:
            # Protocol 3: run one rank per task through srun. A script without the
            # interconnect preflight ignores the last three.
            script_args += (
                "distributed",
                preflight,
                str(self.config.shape.interconnect_preflight_timeout),
                self.config.platform_id,
            )
        elif gpu > 0:
            # Single-node and single-process GPU calls run the same preflight; a
            # script without the preflight marker ignores these arguments.
            script_args += (
                "",
                preflight,
                str(self.config.shape.interconnect_preflight_timeout),
                self.config.platform_id,
            )
        if bundle is not None or step_options:
            # The twelfth argument pins the job to its bundle; a single-process call
            # leaves the distributed arguments empty, which the script reads as unset.
            script_args += ("",) * (11 - len(script_args)) + (
                bundle.bundle_id if bundle is not None else "",
            )
        if step_options:
            # The thirteenth: the ranks' srun flags, one word each, which the script
            # checks against the same closed vocabulary before using them.
            script_args += (" ".join(step_options),)
        if container != DEFAULT_CONTAINER_EXECUTABLE:
            # The fourteenth: the Platform's container program. Only passed when it is
            # not the script's own default, so an unchanged Platform submits as before.
            script_args += ("",) * (13 - len(script_args)) + (container,)

        if before_submit is not None:
            before_submit()

        # Only passed when set: a CPU-only job on the CPU partition holds no GPU, by
        # overriding the script's default; on a CPU-only Platform no GPU directive is
        # sent at all, and the job runs a copy of the script without its own.
        no_gpu: dict[str, bool | str] = {}
        if (partition_shape or self.config.shape).no_gpus:
            no_gpu = {"gpu_free_script": f"{job_dir}/worker.sbatch"}
        elif shape.gpus_per_node == 0:
            no_gpu = {"no_gpu": True}
        # Only passed when set; the operator's exclude, which no user option can change.
        worker_exclude = self.config.shape.worker_exclude
        placement = {"exclude": worker_exclude} if worker_exclude is not None else {}
        # Only passed when set: an attempt's own log, named by its directory.
        output = (
            {"output": "/".join(self.log_path("%j", in_attempt=(execution_id, attempt)))}
            if log_in_attempt
            else {}
        )
        # Submit Slurm job exactly once; an ambiguous outcome is reported, not retried.
        try:
            if shape.distributed:
                job_id = self._submit_pinned(
                    "worker.sbatch",
                    workdir=self.config.worker_workdir,
                    gpu=shape.gpus_per_node,
                    cpu=shape.cpus_per_task,
                    account=account,
                    partition=partition,
                    time=time,
                    script_args=script_args,
                    nodes=shape.nodes,
                    tasks_per_node=shape.tasks_per_node,
                    memory_mb=shape.memory_mb,
                    job_name=job_name,
                    gpu_enforcement=gpu_enforcement,
                    allocation_options=allocation_options,
                    comment=submission_tag,
                    **output,
                    **no_gpu,
                    **placement,
                )
            else:
                job_id = self._submit_pinned(
                    "worker.sbatch",
                    workdir=self.config.worker_workdir,
                    gpu=gpu,
                    cpu=(shape.cpus_per_task if bounded else cpu),
                    account=account,
                    partition=partition,
                    time=time,
                    script_args=script_args,
                    single_task=bounded,
                    memory_mb=shape.memory_mb,
                    job_name=job_name,
                    gpu_enforcement=gpu_enforcement,
                    allocation_options=allocation_options,
                    comment=submission_tag,
                    **output,
                    **no_gpu,
                    **placement,
                )
        except SubmissionUnknownError as exc:
            logger.error(
                "Worker submission status unknown execution_id=%s job_dir=%s",
                execution_id,
                job_dir,
            )
            raise SubmissionUnknownError(
                f"{exc} Execution ID: {execution_id}; a submitted worker writes "
                f"{job_dir}/output.pkl."
            ) from exc

        logger.info(
            "Execution scheduled execution_id=%s job_id=%s environment_id=%s job_dir=%s",
            execution_id,
            job_id,
            environment_id or "none",
            job_dir,
        )
        return job_id, job_dir

    def _wait_job(
        self,
        job_id: int,
        label: str,
        timeout: float,
        poll_interval: float,
        *,
        on_started: Callable[[], None] | None = None,
        on_observed: Callable[[SlurmJobInfo], None] | None = None,
    ) -> None:
        """
        Polls a job until it completes, classifying failures, timeouts, and blockers.

        Every change of state or pending reason is logged. A QoS or association
        limit, or a reason the job cannot outwait, is logged as a warning with the
        job's partition, QoS, account, and requested resources, plus a suggested fix.
        Pending reasons seen while polling are kept in the messages of a job that
        never started (a queue timeout, or a failure such as a cancellation while
        pending); a job that started reports how it ended without them. Normal
        congestion, such as `Priority` or `Resources`, only ever ends in the
        polling deadline.

        Args:
            job_id (`int`): Slurm job ID to poll.
            label (`str`): Job description used in messages, such as `"Slurm job"`.
            timeout (`float`): Nonnegative polling deadline in seconds. `0` checks once.
            poll_interval (`float`): Positive interval between status queries.
            on_started (`Callable[[], None]`, *optional*): Called once, when Slurm
                first reports the job in a started state (not for a job first seen
                already final). An exception it raises is logged and ignored.
            on_observed (`Callable[[SlurmJobInfo], None]`, *optional*): Called with
                what `squeue` reported whenever the job's partition, QoS, account or
                nodes change, so the caller can record them. An exception it raises
                is logged and ignored.

        Raises:
            `ValueError`: If `timeout` is negative or `poll_interval` is not positive.
            [`errors.SlurmJobError`]: If the job enters a failure state.
            [`errors.ExecutionTimeoutError`]: If Slurm reports `TIMEOUT`, or the job
                started but did not finish before the deadline.
            [`errors.JobBlockedError`]: If the job stayed pending for longer than
                `blocked_timeout` for a reason it cannot outwait, or longer than
                `limit_timeout` on a usage limit. Cancels the job first only when
                `cancel_blocked` is set.
            [`errors.QueueTimeoutError`]: If the job never started before the deadline.
            [`errors.InfrastructureError`]: If a status query fails over SSH. Its
                `job_id` is set to the polled job.
        """
        if timeout < 0 or poll_interval <= 0:
            raise ValueError("Timeout cannot be negative and poll interval must be positive")

        deadline = time.monotonic() + timeout
        previous: tuple[str, str | None] | None = None
        requested: str | None = None
        started = False
        reasons: list[str] = []
        category: str | None = None
        category_since = 0.0
        observed: tuple[str | None, ...] = (None, None, None, None)
        logger.info("Waiting for Slurm job job_id=%s timeout_s=%s", job_id, timeout)

        while True:
            try:
                info = self.job_info(job_id)
            except InfrastructureError as exc:
                # The job exists; let callers find it before calling again.
                exc.job_id = job_id
                raise

            state = info.state
            shown = shown_state(state)
            allocation = (info.partition, info.qos, info.account, info.node_list)
            if on_observed is not None and any(allocation) and allocation != observed:
                observed = allocation
                try:
                    on_observed(info)
                except Exception:
                    logger.exception("Job observation callback failed job_id=%s", job_id)
            actionable = info.pending_category in (PENDING_LIMIT, PENDING_BLOCKED)
            if (state, info.reason) != previous:
                previous = (state, info.reason)
                requested = None
                if actionable:
                    info = self._with_details(info)
                    requested = info.requested
                    logger.warning(
                        "Slurm job pending on %s %s hint=%s",
                        info.pending_category,
                        info.describe(),
                        info.hint(),
                    )
                else:
                    logger.info("Slurm state changed %s", info.describe())
            elif actionable and requested:
                # Reuse the resources looked up when the reason first appeared.
                info = replace(info, requested=requested)

            if state == "COMPLETED":
                return

            pending_category = info.pending_category
            if info.reason and pending_category is not None and info.reason not in reasons:
                reasons.append(info.reason)
            # Reasons a job waited for before it ran do not explain how it ended (#376):
            # they are reported only for a job that never started.
            ran = started or state.startswith(_RAN_STATES)
            history = "" if ran else _pending_history(reasons)

            if state.startswith("TIMEOUT"):
                raise ExecutionTimeoutError(
                    f"{label} {job_id} exceeded its Slurm time limit: {shown}{history}",
                    job_id=job_id,
                )

            if state.startswith(_FAILED_STATES):
                error = SlurmJobError(f"{label} {job_id} failed: {shown}{history}", job_id=job_id)
                # The final state Slurm reported, so a cancellation is recorded as one.
                error.slurm_state = state.split()[0]
                raise error

            if not started and state.startswith(_STARTED_STATES):
                started = True
                if on_started is not None:
                    try:
                        on_started()
                    except Exception:
                        logger.exception("Job start callback failed job_id=%s", job_id)
            now = time.monotonic()

            if pending_category != category:
                category, category_since = pending_category, now
            limit = {
                PENDING_BLOCKED: self.config.blocked_timeout,
                PENDING_LIMIT: self.config.limit_timeout,
            }.get(category or "")
            if limit is not None and now - category_since >= limit:
                raise self._blocked(label, info, now - category_since)

            if now >= deadline:
                if started:
                    raise ExecutionTimeoutError(
                        f"{label} {job_id} did not finish within {timeout:g} seconds. "
                        f"Last state: {shown}.{history} The job was not cancelled.",
                        job_id=job_id,
                    )
                raise QueueTimeoutError(
                    f"{label} {job_id} did not start within {timeout:g} seconds. "
                    f"Last state: {shown}.{_pending_detail(info)}{history} "
                    "The job was not cancelled.",
                    job_id=job_id,
                    pending_reason=shown_reason(info.reason) if info.reason else None,
                )

            time.sleep(poll_interval)

    def _blocked(self, label: str, info: SlurmJobInfo, waited: float) -> JobBlockedError:
        """
        Builds the error for a job Nest stopped waiting for, cancelling it if configured.

        A job is never resubmitted. A failed cancellation is reported in the message
        rather than replacing the diagnostic.

        Args:
            label (`str`): Job description used in messages, such as `"Slurm job"`.
            info ([`backends.slurm.SlurmJobInfo`]): Last observation of the pending job.
            waited (`float`): Seconds the job has been pending for this kind of reason.

        Returns:
            [`errors.JobBlockedError`]: The error to raise.
        """
        job_id = info.job_id
        if self.config.cancel_blocked:
            try:
                self.cancel(job_id)
                outcome = "Nest requested its cancellation and will not resubmit it."
            except InfrastructureError as exc:
                logger.error("Cancelling blocked job failed job_id=%s error=%s", job_id, exc)
                outcome = f"{CANCEL_FAILED}."
        else:
            outcome = (
                f"The job was not cancelled; cancel it with `scancel {job_id}` or fix the cause."
            )
        logger.error("Stopped waiting for pending job %s waited_s=%.1f", info.describe(), waited)
        if info.pending_category == PENDING_LIMIT:
            why = "on a QoS or association limit"
        else:
            why = "for a reason it cannot outwait"
        reason = shown_reason(info.reason) if info.reason else None
        return JobBlockedError(
            f"{label} {job_id} stopped waiting after {waited:g} seconds pending {why}: "
            f"{reason}.{_pending_detail(info)} {outcome}",
            job_id=job_id,
            pending_reason=reason,
        )

    @operation(logger, "Slurm wait_result")
    def wait_result(
        self,
        job_id: int,
        job_dir: str,
        timeout: float | None = None,
        poll_interval: float | None = None,
        on_observed: Callable[[SlurmJobInfo], None] | None = None,
    ) -> bytes:
        """
        Waits for a job to complete and downloads its serialized result over SSH.

        Args:
            job_id (`int`): Slurm job ID to poll.
            job_dir (`str`): Remote execution directory containing `output.pkl`.
            timeout (`float`, *optional*): Seconds allowed for polling. Defaults to
                `result_timeout` (600 seconds). Remote queries and the final download
                can extend the total duration.
            poll_interval (`float`, *optional*): Seconds between queries. Defaults to
                `poll_interval` (5 seconds).
            on_observed (`Callable[[SlurmJobInfo], None]`, *optional*): See
                `_wait_job`: called with the allocation `squeue` reports.

        Returns:
            `bytes`: Nonempty contents of the completed job's `output.pkl`.

        Raises:
            [`errors.SlurmJobError`]: If the job enters a failure state.
            [`errors.QueueTimeoutError`]: If the job is still queued at the deadline.
            [`errors.ExecutionTimeoutError`]: If the job is still running at the
                deadline or Slurm ended it with `TIMEOUT`.
            [`errors.ResultTooLargeError`]: If the result exceeds `max_result_bytes`.
            [`errors.InfrastructureError`]: If a remote command fails or the result
                file is empty. Timeouts never cancel the job.
        """
        self._require_session(Operation.RESULT, job_id)
        self._wait_job(
            job_id,
            "Slurm job",
            self.config.result_timeout if timeout is None else timeout,
            self.config.poll_interval if poll_interval is None else poll_interval,
            on_observed=on_observed,
        )

        return self.download_result(job_id, job_dir)

    def download_result(self, job_id: int, job_dir: str) -> bytes:
        """
        Downloads a completed job's serialized result over SSH, bounded by
        `max_result_bytes`. Never waits, unpickles or resubmits.

        Args:
            job_id (`int`): The job's Slurm ID, attached to any error.
            job_dir (`str`): The attempt's artifact directory containing `output.pkl`.

        Returns:
            `bytes`: Nonempty contents of `output.pkl`.

        Raises:
            [`errors.ResultTooLargeError`]: If the result exceeds `max_result_bytes`.
            [`errors.InfrastructureError`]: If a remote command fails or the result
                file is empty.
        """
        self._require_session(Operation.RESULT, job_id)
        # Download binary result through SSH stdout
        output_path = f"{job_dir}/output.pkl"
        logger.info("Downloading result job_id=%s job_dir=%s", job_id, job_dir)
        limit = self.config.max_result_bytes
        try:
            if limit is None:
                result = self._ssh(f"cat {shlex.quote(output_path)}")
            else:
                # The remote side sends at most one byte past the bound, and the local
                # read stops there too, so the result never fills memory.
                result = self._ssh_bounded(f"head -c {limit + 1} {shlex.quote(output_path)}", limit)
        except InfrastructureError as exc:
            exc.job_id = job_id
            raise

        if not result:
            raise InfrastructureError("Worker returned an empty result file", job_id=job_id)

        logger.debug("Result downloaded job_id=%s result_bytes=%s", job_id, len(result))
        return result

    _OUTCOME_PRESENT = b"nest-outcome-present\n"
    _OUTCOME_ABSENT = b"nest-outcome-absent\n"
    _OUTCOME_NO_ACCESS = b"nest-outcome-no-access\n"

    def read_outcome(self, job_dir: str) -> outcome.RemoteOutcome | None:
        """
        Reads a completed worker's outcome record (`outcome.json`) over SSH, at most
        [`outcome.MAX_OUTCOME_BYTES`] of it, and parses it as plain JSON. The
        result file is never read or unpickled here.

        Args:
            job_dir (`str`): The attempt's artifact directory, as returned by
                [`backends.slurm.SlurmBackend.submit_payload`] or
                [`backends.slurm.SlurmBackend.attempt_dir`].

        Returns:
            [`outcome.RemoteOutcome`] or `None`: `None` when no record exists there.

        Raises:
            [`outcome.OutcomeUnreadableError`]: If the path exists but is not a
                regular file, or the directory or file cannot be read.
            [`outcome.InvalidOutcomeError`]: If the record is not valid.
            [`errors.SessionUnavailableError`], [`errors.SSHError`],
            [`errors.RemoteCommandError`], [`errors.SSHTimeoutError`]: If it cannot
                be read now; the outcome is unknown.
        """
        self._require_session(Operation.RESULT)
        directory = shlex.quote(job_dir)
        path = shlex.quote(f"{job_dir}/{outcome.OUTCOME_FILE}")
        present, absent, no_access = (
            marker.decode().strip()
            for marker in (self._OUTCOME_PRESENT, self._OUTCOME_ABSENT, self._OUTCOME_NO_ACCESS)
        )
        data = self._ssh(
            f"if [ -e {directory} ] && ! [ -x {directory} ]; then echo {no_access}; "
            f"elif [ -e {path} ] || [ -L {path} ]; then "
            f"if [ -f {path} ] && [ -r {path} ]; then echo {present} && "
            f"head -c {outcome.MAX_OUTCOME_BYTES + 1} {path}; else echo {no_access}; fi; "
            f"else echo {absent}; fi"
        )
        if data == self._OUTCOME_ABSENT:
            return None
        if data == self._OUTCOME_NO_ACCESS:
            raise outcome.OutcomeUnreadableError(
                "The outcome record is not a readable regular file"
            )
        if not data.startswith(self._OUTCOME_PRESENT):
            raise RemoteCommandError("Unexpected reply while reading the worker's outcome record")
        return outcome.parse(data[len(self._OUTCOME_PRESENT) :])

    def read_interconnect(self, job_dir: str) -> bytes | None:
        """
        Reads an attempt's bounded interconnect preflight record (`interconnect.json`)
        over SSH, at most [`interconnect.MAX_REPORT_BYTES`] plus one byte so an
        oversized file is rejected by [`interconnect.parse_report`].

        Args:
            job_dir (`str`): The attempt's artifact directory, as returned by
                [`backends.slurm.SlurmBackend.submit_payload`] or
                [`backends.slurm.SlurmBackend.attempt_dir`].

        Returns:
            `bytes` or `None`: The raw JSON record, or `None` when no record exists
                there (for example an older worker, a CPU-only call in `off` mode, or
                an attempt stopped before the preflight wrote it).

        Raises:
            [`interconnect.InterconnectUnreadableError`]: If the path exists but is
                not a readable regular file.
            [`errors.SessionUnavailableError`], [`errors.SSHError`],
            [`errors.RemoteCommandError`], [`errors.SSHTimeoutError`]: If it cannot
                be read now.
        """
        self._require_session(Operation.RESULT)
        directory = shlex.quote(job_dir)
        path = shlex.quote(f"{job_dir}/interconnect.json")
        present, absent, no_access = (
            marker.decode().strip()
            for marker in (self._OUTCOME_PRESENT, self._OUTCOME_ABSENT, self._OUTCOME_NO_ACCESS)
        )
        data = self._ssh(
            f"if [ -e {directory} ] && ! [ -x {directory} ]; then echo {no_access}; "
            f"elif [ -e {path} ] || [ -L {path} ]; then "
            f"if [ -f {path} ] && [ -r {path} ]; then echo {present} && "
            f"head -c {interconnect.MAX_REPORT_BYTES + 1} {path}; else echo {no_access}; fi; "
            f"else echo {absent}; fi"
        )
        if data == self._OUTCOME_ABSENT:
            return None
        if data == self._OUTCOME_NO_ACCESS:
            raise interconnect.InterconnectUnreadableError(
                "The interconnect report is not a readable regular file"
            )
        if not data.startswith(self._OUTCOME_PRESENT):
            raise RemoteCommandError(
                "Unexpected reply while reading the worker's interconnect report"
            )
        return data[len(self._OUTCOME_PRESENT) :]

    def stage_environment_files(self, project_dir: str) -> str:
        """
        Reads a local project's environment files and stages them on the cluster.

        Args:
            project_dir (`str`): Local directory containing `pyproject.toml` and `uv.lock`.

        Returns:
            `str`: Remote directory returned by
                [`backends.slurm.SlurmBackend.stage_environment_bytes`].

        Raises:
            `OSError`: If either local environment file cannot be read.
            `ValueError`: If environment files are empty or `worker_workdir` is missing.
            [`errors.InfrastructureError`]: If staging or remote hash verification fails.
            [`errors.SSHTimeoutError`]: If an SSH command or upload exceeds `ssh_timeout`.
        """
        project = Path(project_dir)

        return self.stage_environment_bytes(
            pyproject_toml=(project / "pyproject.toml").read_bytes(),
            uv_lock=(project / "uv.lock").read_bytes(),
        )

    @operation(logger, "Slurm stage_environment_bytes")
    def stage_environment_bytes(
        self,
        *,
        pyproject_toml: bytes,
        uv_lock: bytes,
    ) -> str:
        """
        Caches environment files in a remote directory identified by their contents.

        Hashes each file's name, byte length, and contents to identify the environment.
        Reuses files when their remote SHA-256 hashes match. Otherwise, uploads each
        file through a temporary path and verifies both hashes after replacement.
        This stages dependency files without building a Python environment.

        Args:
            pyproject_toml (`bytes`): Contents of the project's `pyproject.toml`.
            uv_lock (`bytes`): Contents of the project's `uv.lock`.

        Returns:
            `str`: Directory under `worker_workdir/environments` named with the
                environment's SHA-256 ID.

        Raises:
            `ValueError`: If `worker_workdir` is missing or either file is empty.
            [`errors.InfrastructureError`]: If a remote command, upload, or hash
                verification fails.
            [`errors.SSHTimeoutError`]: If an SSH command or upload exceeds `ssh_timeout`.
        """
        if not self.config.worker_workdir:
            raise ValueError("worker_workdir is not configured")

        if not pyproject_toml or not uv_lock:
            raise ValueError("Environment files cannot be empty")

        self._require_session(Operation.PREPARE)

        names = ("pyproject.toml", "uv.lock")
        files = {
            "pyproject.toml": pyproject_toml,
            "uv.lock": uv_lock,
        }

        env_id = environment_id(pyproject_toml, uv_lock)

        env_dir = f"{self.config.worker_workdir.rstrip('/')}/environments/{env_id}"

        paths = {name: f"{env_dir}/{name}" for name in names}
        expected = [hashlib.sha256(files[name]).hexdigest() for name in names]

        # Check remote cache
        def remote_hashes() -> list[str]:
            """
            Reads remote checksums for the two cached environment files.

            Returns:
                `list[str]`: SHA-256 checksums in `names` order, or an empty list if
                    either remote file is absent.

            Raises:
                [`errors.InfrastructureError`]: If the remote checksum command fails.
                [`errors.SSHTimeoutError`]: If the SSH command exceeds `ssh_timeout`.
            """
            quoted = [shlex.quote(paths[name]) for name in names]

            # With environment GC on, a found environment's use mark is renewed,
            # under a shared lock GC takes exclusively, before it is used, so GC
            # never removes an environment a submission has just found ready.
            # Off, a cache hit only reads.
            mark = ""
            if self.config.environment_marks:
                mark = f"touch -- {shlex.quote(f'{env_dir}/{ENVIRONMENT_USE_MARK}')} && "
            command = (
                (f"{self._environment_use_lock()} && " if mark else "")
                + f"if [ -f {quoted[0]} ] && [ -f {quoted[1]} ]; then "
                f"{mark}sha256sum {' '.join(quoted)}; "
                f"fi"
            )

            output = self._run_remote(command)

            return [line.split()[0] for line in output.splitlines()]

        if remote_hashes() == expected:
            logger.info("Environment files cache hit environment_id=%s", env_id)
            return env_dir

        logger.info("Environment files cache miss environment_id=%s", env_id)

        self._run_remote(f"mkdir -p {shlex.quote(env_dir)}")

        # upload files atomically
        for name, content in files.items():
            remote_path = paths[name]
            temp_path = f"{remote_path}.tmp-{uuid.uuid4().hex}"

            command = (
                f"cat > {shlex.quote(temp_path)} && "
                f"mv -f -- {shlex.quote(temp_path)} "
                f"{shlex.quote(remote_path)}"
            )

            self._ssh(command, input=content)

        actual = remote_hashes()
        if actual != expected:
            logger.error(
                "Environment verification failed environment_id=%s env_dir=%s expected_hashes=%s actual_hashes=%s",
                env_id,
                env_dir,
                expected,
                actual,
            )

            raise InfrastructureError("Environment file verification failed")

        return env_dir

    def build_environment(
        self,
        env_dir: str,
        gpu: int = 0,
        *,
        cpu: int = 0,
        account: str | None = None,
        partition: str | None = None,
        log_in_attempt: tuple[str, int] | None = None,
        wheel_store: tuple[str, str] | None = None,
    ) -> int:
        """
        Submits the environment build script for a staged environment directory.

        The build asks for the Platform's environment-build allocation
        ([`config.JobShapePolicy`] `env_build_*`): by default no GPU flag and
        `--cpus-per-task=4`, on the call's partition. The script is also told the
        Platform's `ENV_LINK_MODE`, its container executable
        ([`backends.slurm.SlurmBackend.build_container_executable`]) and
        `COMPUTE_NETWORK` (on `none`, `uv sync` runs offline). The time limit stays the
        one in `scripts/environment-smoke.sbatch`.

        Args:
            env_dir (`str`): Directory under `worker_workdir/environments` whose name
                is a 64-character lowercase hexadecimal environment ID.
            gpu (`int`, *optional*, defaults to `0`): GPUs per node for the build.
                `0` uses the Platform's `ENV_BUILD_GPUS`; with that also `0`, no GPU
                flag is passed and the job holds no GPU.
            cpu (`int`, *optional*, defaults to `0`): CPUs per task passed to
                [`backends.slurm.SlurmBackend.submit`]; `0` uses the Platform's
                `ENV_BUILD_CPUS`.
            account, partition (`str`, *optional*): The Slurm account and partition
                to charge. The registry-backed Controller passes the ones it
                authorized for the execution, so the build is never charged to the
                Platform Profile's default account instead. Unset uses the defaults.
                The Platform's `ENV_BUILD_PARTITION`, when the operator sets it,
                takes the place of `partition`; the account is never changed.
            log_in_attempt (`tuple[str, int]`, *optional*): The execution ID and
                attempt number whose own directory gets the build's Slurm output
                (`env-<job>.out`, see [`backends.slurm.SlurmBackend.log_path`]);
                unset writes it to the work directory.
            wheel_store (`tuple[str, str]`, *optional*): The Platform's wheel store and
                the SHA-256 of this run's list in it (see [`wheel_store`]). The build
                then installs those wheels only.

        Returns:
            `int`: Environment build job ID. Does not wait for completion.

        Raises:
            `ValueError`: If `worker_workdir` is missing, the directory or its ID is
                invalid, a resource count is negative, or a Platform without GPUs is
                asked for GPUs.
            [`errors.SubmissionUnknownError`]: If a build job may have been submitted.
            [`errors.InfrastructureError`]: If submission fails over SSH.
        """
        if not self.config.worker_workdir:
            raise ValueError("worker_workdir is not configured")

        env_id = Path(env_dir).name

        if not re.fullmatch(r"[0-9a-f]{64}", env_id):
            raise ValueError("Invalid environment ID")

        expected_dir = Path(self.config.worker_workdir) / "environments" / env_id

        if Path(env_dir) != expected_dir:
            raise ValueError("Invalid environment directory")

        if gpu < 0 or cpu < 0:
            raise ValueError("Resource counts cannot be negative")

        gpu, cpu, partition = environment_build_allocation(self.config.shape, gpu, cpu, partition)
        output = (
            {"output": "/".join(self.log_path("%j", job="environment", in_attempt=log_in_attempt))}
            if log_in_attempt is not None
            else {}
        )
        return self._submit_pinned(
            "environment-smoke.sbatch",
            workdir=self.config.worker_workdir,
            gpu=gpu,
            cpu=cpu,
            account=account,
            partition=partition,
            # The build script sets its own limit; the worker job default is often too short.
            inherit_time=False,
            exclude=self.config.shape.env_build_exclude,
            constraint=self.config.shape.env_build_constraint,
            script_args=(
                env_id,
                self.config.worker_workdir,
                self.config.shape.env_link_mode,
                self.build_container_executable,
                self.config.compute_network,
                *(wheel_store or ()),
            ),
            **output,
        )

    def build_log_tail(
        self,
        job_id: int,
        *,
        account: str | None = None,
        in_attempt: tuple[str, int] | None = None,
        store: str | None = None,
    ) -> str | None:
        """
        The sanitized last lines of an environment build's log (`env-<job_id>.out`)
        for its failure to be explained to the call's Project (#234), as
        [`backends.slurm.build_log_excerpt`] makes them. Best effort: a log that
        is missing, empty, not a regular file (a symbolic link, a FIFO or a
        directory is never followed or read), or cannot be read now is `None`, and
        nothing is raised.

        Args:
            job_id (`int`): The build job.
            account (`str`, *optional*): The Slurm account it was charged to,
                hidden from the excerpt like the Platform's default account.
            in_attempt (`tuple[str, int]`, *optional*): The attempt whose own
                directory holds the log, as the build was submitted.
            store (`str`, *optional*): The wheel store's path, to hide.
        """
        # The build runs code the caller's lockfile pulls in, as the service user, in
        # the shared work directory: it could put a link where its log goes. The
        # windowed read never follows one and reads only a regular file.
        try:
            window = self.read_log_window(
                job_id, job="environment", limit=BUILD_LOG_TAIL_BYTES, in_attempt=in_attempt
            )
        except (InfrastructureError, ValueError) as exc:
            logger.warning(
                "Environment build log not read job_id=%s error=%s", job_id, type(exc).__name__
            )
            return None
        if window is None or not window.data:
            return None
        config = self.config
        return build_log_excerpt(
            window.data,
            truncated=window.offset > 0,
            paths=tuple(p for p in (config.worker_workdir, config.work_root, store) if p),
            names=tuple(n for n in (account, config.account, config.ssh_user) if n),
        )

    def _build_exit(self, job_id: int) -> tuple[int, int] | None:
        """
        A failed build's exit status and signal from Slurm's accounting, or `None` if it
        stays unknown.

        The queue can report the failure a few seconds before accounting does, so a missing
        or unfinished record and a failed query are asked for again, every
        [`backends.slurm.BUILD_EXIT_PAUSE`] seconds. No query starts later than
        [`backends.slurm.BUILD_EXIT_SECONDS`] after the first.
        """
        last = time.monotonic() + BUILD_EXIT_SECONDS
        while True:
            try:
                record = self.accounting(job_id)
                state = record.state.split()[0] if record is not None else "no record"
                if record is not None and state in FINAL_JOB_STATES:
                    return parse_exit_code(record.exit_code) if state == "FAILED" else None
            except (InfrastructureError, ValueError) as error:
                state = type(error).__name__
            if time.monotonic() + BUILD_EXIT_PAUSE > last:
                logger.warning(
                    "Environment build exit status not known job_id=%s last=%s", job_id, state
                )
                return None
            time.sleep(BUILD_EXIT_PAUSE)

    def _attribute_build_failure(self, exc: SlurmJobError, job_id: int) -> None:
        """
        Marks a failed build as operator-side (#427) when Slurm accounting reports the exit
        status the build script gives a node without `apptainer`
        ([`backends.slurm.APPTAINER_MISSING_EXIT`]) or one that can't run builds
        ([`wheel_store.BUILD_NODE_FAILED_EXIT`]), the excerpt shows the line that belongs to
        it, and no `uv sync` failed: the message gains
        [`backends.slurm.OPERATOR_SIDE_BUILD_REASON`] or
        [`backends.slurm.BUILD_NODE_FAILED_REASON`], and the excerpt the exclude suggestion.
        The script keeps both statuses for itself, so the build's own code cannot make them.
        Without accounting nothing is attributed; [`backends.slurm.member_build_log`] still
        keeps the operator's lines from members.
        """
        tail = exc.log_tail or ""
        shown = [end for end in _OPERATOR_SIDE_BUILDS if end[0].search(tail)]
        if not shown or _USER_SIDE_BUILD_FAILURE.search(tail):
            return
        try:
            record = self.accounting(job_id)
        except (InfrastructureError, ValueError) as error:
            logger.warning(
                "Environment build exit status not read job_id=%s error=%s",
                job_id,
                type(error).__name__,
            )
            return
        exit_code = parse_exit_code(record.exit_code) if record is not None else None
        for line, status, reason in shown:
            if exit_code == status:
                exc.args = (f"{exc}{reason}",)
                exc.log_tail = self._suggest_exclude(job_id, tail, line)

    def _attribute_offline_build(self, exc: SlurmJobError, job_id: int) -> None:
        """
        Explains a failed build on a Platform whose compute nodes have no network (#435)
        when Slurm accounting reports the exit status the build script gives a `uv sync`
        that failed offline ([`compute_network.ENV_BUILD_OFFLINE_EXIT`]): the message
        becomes [`compute_network.OFFLINE_BUILD_MESSAGE`] and ends with
        [`compute_network.OFFLINE_BUILD_REASON`]. The script sets that status itself, so
        no output of the build makes it, and the build log is never read for it. On a
        `full` Platform, or without accounting, nothing changes.
        """
        if self.config.compute_network != NO_NETWORK:
            return
        try:
            record = self.accounting(job_id)
        except (InfrastructureError, ValueError) as error:
            logger.warning(
                "Environment build exit status not read job_id=%s error=%s",
                job_id,
                type(error).__name__,
            )
            return
        if record is None or parse_exit_code(record.exit_code) != ENV_BUILD_OFFLINE_EXIT:
            return
        logger.warning(
            "Environment build's offline uv sync failed on a Platform without compute network "
            "job_id=%s platform=%s",
            job_id,
            self.config.platform_id or "-",
        )
        exc.args = (f"{exc}: {OFFLINE_BUILD_MESSAGE}{OFFLINE_BUILD_REASON}",)

    def _suggest_exclude(
        self, job_id: int, log_tail: str | None, line: re.Pattern[str] = _APPTAINER_MISSING
    ) -> str | None:
        """
        Records the node of the build script's own `line` (`apptainer not found on <node>`,
        or that the node can't run builds) in the Controller log and, when the Platform's `ENV_BUILD_EXCLUDE` lacks it, adds a line to
        the excerpt suggesting `ENV_BUILD_EXCLUDE`. Only for a failure
        [`backends.slurm.SlurmBackend._attribute_build_failure`] attributed to the operator,
        so the build's own output never plants a node in it.
        """
        # The last one is the script's: the build's own code may have run before it.
        nodes = line.findall(log_tail or "")
        if not nodes:
            return log_tail
        node = nodes[-1]
        found = "found no apptainer" if line is _APPTAINER_MISSING else "can't run on its node"
        logger.warning("Environment build %s job_id=%s node=%s", found, job_id, node)
        exclude = self.config.shape.env_build_exclude
        if exclude is not None and hostlist_contains(exclude, node):
            return log_tail
        verb = "add" if exclude is not None else "set"
        return (
            f"{log_tail}\nhint: to keep builds off this node, {verb} {node} in the Platform's "
            "ENV_BUILD_EXCLUDE (NEST_SLURM_ENV_BUILD_EXCLUDE or "
            "NEST_PLATFORM_<ID>_ENV_BUILD_EXCLUDE)."
        )

    def suggest_worker_exclude(self, record: SlurmJobAccounting) -> str | None:
        """
        The operator hint for a worker that exited 127 (command not found, such as a
        missing container program, the Platform's `CONTAINER_EXECUTABLE`): the node it
        ran on and the `WORKER_EXCLUDE` to set or extend. `None` when the exit was not
        127, the node is unknown, or the Platform's `WORKER_EXCLUDE` already names it. Only a single, plain node name
        is suggested; a node list is left to the operator.
        """
        if parse_exit_code(record.exit_code) != (127, 0):
            return None
        node = (record.node_list or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}", node):
            return None
        exclude = self.config.shape.worker_exclude
        if exclude is not None and hostlist_contains(exclude, node):
            return None
        verb = "add" if exclude is not None else "set"
        return (
            f"worker job {record.job_id} exited 127 on node {node}; if the command not found "
            f"is {self.config.container_executable}, {verb} {node} in the Platform's "
            "WORKER_EXCLUDE (NEST_SLURM_WORKER_EXCLUDE or NEST_PLATFORM_<ID>_WORKER_EXCLUDE), "
            "or set its CONTAINER_EXECUTABLE to the program's absolute path on that node."
        )

    @operation(logger, "Slurm wait_environment")
    def wait_environment(
        self,
        job_id: int,
        timeout: float | None = None,
        poll_interval: float | None = None,
        *,
        on_started: Callable[[], None] | None = None,
    ) -> None:
        """
        Polls an environment build job until it completes or fails.

        Args:
            job_id (`int`): Environment build job ID.
            timeout (`float`, *optional*): Positive polling deadline in seconds.
                Defaults to `environment_timeout` (1,800 seconds). Remote queries can
                extend the total duration.
            poll_interval (`float`, *optional*): Positive interval between status
                queries, in seconds. Defaults to `poll_interval` (5 seconds).
            on_started (`Callable[[], None]`, *optional*): Called once, when Slurm
                first reports the job started.

        Raises:
            `ValueError`: If `timeout` or `poll_interval` is not positive.
            [`errors.SlurmJobError`]: If the build enters a failure state.
            [`errors.QueueTimeoutError`]: If the build is still queued at the deadline.
            [`errors.ExecutionTimeoutError`]: If the build is still running at the
                deadline or Slurm ended it with `TIMEOUT`. The build is not cancelled.
            [`errors.InfrastructureError`]: If a status query fails over SSH.
        """
        timeout = self.config.environment_timeout if timeout is None else timeout
        poll_interval = self.config.poll_interval if poll_interval is None else poll_interval

        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("Timeout and poll interval must be positive")

        self._wait_job(job_id, "Environment build", timeout, poll_interval, on_started=on_started)

    def login_architecture(self) -> str:
        """
        The login node's `uname -m`, for a Platform whose inventory doesn't describe the
        compute nodes' architecture.

        Raises:
            `ValueError`: If it is none of `gpu_types.ARCHITECTURES`.
            [`errors.InfrastructureError`]: If the command fails.
        """
        self._require_session(Operation.PREPARE)
        found = self._run_remote("uname -m")
        if found not in ARCHITECTURES:
            raise ValueError("Unknown CPU architecture of the login node")
        return found

    def runtime_id(self, architecture: str | None = None, *, timeout: float | None = None) -> str:
        """
        Hashes the remote container image checksum and the compute nodes' CPU
        architecture, exactly as `environment-smoke.sbatch` and `worker.sbatch`
        name a runtime on the node they run on.

        Args:
            architecture (`str`, *optional*): The compute nodes' architecture as
                `uname -m` reports it there (one of `gpu_types.ARCHITECTURES`), such
                as the Platform inventory's. Unset uses the login node's `uname -m`,
                right only when the login and compute nodes share it.
            timeout (`float`, *optional*): Seconds, instead of `ssh_timeout`.

        Returns:
            `str`: SHA-256 runtime ID for `images/uv-python314.sif` and the
                architecture.

        Raises:
            `ValueError`: If `worker_workdir` is missing or `architecture` is unknown.
            [`errors.InfrastructureError`]: If the remote runtime identity command fails.
            [`errors.SSHTimeoutError`]: If the SSH command exceeds `ssh_timeout`.
        """
        if not self.config.worker_workdir:
            raise ValueError("worker_workdir is not configured")
        if architecture is not None and architecture not in ARCHITECTURES:
            raise ValueError(f"Unknown CPU architecture {architecture!r}")

        self._require_session(Operation.PREPARE)
        image = f"{self.config.worker_workdir.rstrip('/')}/images/uv-python314.sif"

        quoted = shlex.quote(image)
        arch = "arch=$(uname -m)" if architecture is None else f"arch={architecture}"

        command = (
            f"test -r {quoted} && "
            f"image_hash=$(sha256sum {quoted} | cut -d' ' -f1) && "
            f"{arch} && "
            """printf '%s:%s' "$image_hash" "$arch" | """
            "sha256sum | cut -d' ' -f1"
        )

        return self._run_remote(command, **_seconds(timeout))

    def runtime_digest(self) -> str:
        """
        The `sha256:` digest of the deployed worker runtime image
        (`images/uv-python314.sif`), the value `gpu_types.RuntimeArtifact` and the
        image manifest's `sif_sha256` name.

        Hashing the image takes a while, so the digest is remembered per login node
        and image path with the file's device, inode, size, modification and change
        times: a replaced image (a new inode) or a rewrite (a new change time) is
        hashed again, all in the same single SSH command.

        Raises:
            `ValueError`: If `worker_workdir` is missing or the output is malformed.
            [`errors.InfrastructureError`]: If the image cannot be read.
            [`errors.SSHTimeoutError`]: If the SSH command exceeds `ssh_timeout`.
        """
        if not self.config.worker_workdir:
            raise ValueError("worker_workdir is not configured")
        self._require_session(Operation.SUBMIT)
        image = f"{self.config.worker_workdir.rstrip('/')}/images/uv-python314.sif"
        cache_key = (self.config.ssh_host, self.config.ssh_port, image)
        cached = _RUNTIME_DIGESTS.get(cache_key)
        quoted = shlex.quote(image)
        known = shlex.quote(cached[0]) if cached is not None else "''"
        output = self._run_remote(
            f"test -r {quoted} && key=$(stat -L -c '%d:%i:%s:%.9Y:%.9Z' {quoted}) && "
            """printf '%s\\n' "$key" && """
            f'if [ "$key" != {known} ]; then sha256sum {quoted} | cut -d" " -f1; fi'
        )
        lines = output.split()
        if not lines or not re.fullmatch(r"[0-9]+:[0-9]+:[0-9]+:[0-9.]+:[0-9.]+", lines[0]):
            raise ValueError("Malformed runtime image identity")
        if len(lines) == 1 and cached is not None and cached[0] == lines[0]:
            return cached[1]
        if len(lines) != 2 or not re.fullmatch(r"[0-9a-f]{64}", lines[1]):
            raise ValueError("Malformed runtime image digest")
        digest = f"sha256:{lines[1]}"
        _RUNTIME_DIGESTS[cache_key] = (lines[0], digest)
        return digest

    def _environments_dir(self) -> str:
        if not self.config.worker_workdir:
            raise ValueError("worker_workdir is not configured")
        return f"{self.config.worker_workdir.rstrip('/')}/environments"

    def _environment_use_lock(self) -> str:
        """Shell holding a shared lock on `environments/.gc.lock` until the command ends."""
        envs = shlex.quote(self._environments_dir())
        wait = max(1, min(30, int(self.config.ssh_timeout / 2)))
        return f"mkdir -p {envs} && exec 9>>{envs}/{ENVIRONMENT_GC_LOCK} && flock -s -w {wait} 9"

    @operation(logger, "Slurm environment_ids")
    def environment_ids(self) -> list[str]:
        """
        The environment directories under `worker_workdir/environments`, by name
        (64 hexadecimal characters; anything else there is left out). At most
        [`backends.slurm.MAX_LISTED_ENVIRONMENTS`].

        Raises:
            `ValueError`: If `worker_workdir` is missing.
            [`errors.InfrastructureError`]: If the listing fails.
        """
        envs = shlex.quote(self._environments_dir())
        self._require_session(Operation.PREPARE)
        output = self._ssh_bounded(
            f"cd -P -- {envs} 2>/dev/null || exit 0; for d in *; do "
            'case "$d" in *[!0-9a-f]*) continue ;; esac; '
            '[ ${#d} -eq 64 ] && test -d "$d" && ! test -L "$d" && printf "%s\\n" "$d"; '
            "done | head -n " + str(MAX_LISTED_ENVIRONMENTS),
            65 * MAX_LISTED_ENVIRONMENTS + 1,
        )
        return [line for line in output.decode().split() if re.fullmatch(r"[0-9a-f]{64}", line)]

    _GC_LINE = re.compile(
        r"nest-gc (removed|unmarked|recent|absent|otherfs) ([0-9a-f]{64})"
        r"|nest-gc runtime ([0-9a-f]{64}) ([0-9a-f]{64})"
        r"|nest-gc (noroot|mismatch|filesystem|busy|noimage|done)"
        r"|nest-gc stranded ([0-9a-f]{64})(?: ([0-9a-f]{64}))?"
    )

    @operation(logger, "Slurm collect_environments")
    def collect_environments(
        self, *, expired: list[str], idle: list[str], days: int
    ) -> EnvironmentCollection:
        """
        Removes unused environments and stale runtimes on the login node, the
        one write environment GC makes (#431 Phase 2). The caller decides from
        the database which environments are `expired` (removable whole) and
        `idle` (their stale runtimes removable); this only checks the login
        node's own evidence and fails closed:

        - Everything happens under an exclusive `flock` on
          `environments/.gc.lock`, which every cache hit holds shared while it
          renews the environment's use mark (`.last-used`; see
          [`backends.slurm.SlurmBackend.stage_environment_bytes`]). An `expired`
          environment is removed only when that mark is a regular file last
          renewed more than `days` days ago; one without the mark (never used by
          a Controller that renews it) or with a fresh one is kept.
        - A runtime (`<environment>/runtimes/<runtime ID>`) of an `idle`
          environment is removed only when its ID is none of the current image's
          (one per architecture in `gpu_types.ARCHITECTURES`, named as the build
          and worker scripts name them), the image itself was last replaced
          more than `days` days ago, so no job of the old image can have started
          since, and the environment's use mark is older than `days` days, as for
          removing it whole. Without a readable image, or when the image changed
          between hashing it and taking the lock, no runtime is removed.
        - A directory is moved into `environments/.gc-trash/` under the lock, and
          deleted after the lock is released, in the background. After the move
          the use mark is read again: if it was renewed since the first look
          (possible only where `flock` doesn't work between the nodes), the
          directory is put back in the same command. If a run has made it anew
          meanwhile, the new one stays. If it can't be put back, the command says so
          (`stranded`), fails and deletes nothing; a pass after 24 hours deletes what
          it moved.
        - A move must be a rename, never a copy: a copy can stop half-way and pass for
          a directory that a run has made. Nothing is moved when the trash is on another
          file system. After each move the directory must still have its inode number.
          If it hasn't, that is a failed put-back, too.
        - What is mounted inside a directory moves along with it, and is not deleted.

        Returns:
            [`backends.slurm.EnvironmentCollection`]: What was removed and kept.

        One command removes at most
        [`backends.slurm.GC_RUNTIME_LINES_PER_ENVIRONMENT`] stale runtimes of an
        idle environment; the rest stay for a later pass. So the answer of one
        command holds at most that many runtime lines per idle environment. When
        the command fails, times out or overflows, the
        error carries what it printed before, and
        [`backends.slurm.SlurmBackend.arrived`] reads from it the removals
        whose lines arrived whole.

        Raises:
            `ValueError`: If an ID or `days` is invalid, or `worker_workdir` is missing.
            [`errors.InfrastructureError`]: If the command fails, the directory
                cannot be resolved or the lock is busy.
        """
        for env in (*expired, *idle):
            if not re.fullmatch(r"[0-9a-f]{64}", env):
                raise ValueError("Invalid environment ID")
        if type(days) is not int or days < 1:
            raise ValueError("days must be a positive integer")
        if not set(expired) <= set(idle) or len(idle) > MAX_GC_CHUNK:
            raise ValueError(f"At most {MAX_GC_CHUNK} idle environments, expired among them")
        self._require_session(Operation.PREPARE)
        environments = self._environments_dir()
        envs = shlex.quote(environments)
        image = shlex.quote(f"{environments.removesuffix('/environments')}/images/uv-python314.sif")
        minutes = days * 1440
        archs = " ".join(sorted(ARCHITECTURES))
        wait = max(1, min(30, int(self.config.ssh_timeout / 2)))
        lock, trash, mark = ENVIRONMENT_GC_LOCK, ENVIRONMENT_GC_TRASH, ENVIRONMENT_USE_MARK
        command = (
            f"cd -P -- {envs} 2>/dev/null || {{ echo 'nest-gc noroot'; exit 0; }}; "
            f"{{ test -L {lock} || test -L {trash}; }} && {{ echo 'nest-gc mismatch'; exit 0; }}; "
            "keep=; s=; "
            f'if test -r {image} && [ -n "$(find {image} -maxdepth 0 ! -cmin -{minutes} -print)" ]; '
            f"then s=$(stat -L -c '%d %i %s %Y %Z' {image}) && "
            f"h=$(sha256sum < {image}) && h=${{h%% *}} && for a in {archs}; do "
            """keep="$keep $(printf '%s:%s' "$h" "$a" | sha256sum | cut -d' ' -f1)"; """
            "done || keep=; fi; "
            f"exec 9>>{lock} || exit 1; flock -x -w {wait} 9 || {{ echo 'nest-gc busy'; exit 0; }}; "
            # The image hashed is the one runtimes are judged by only if it was not
            # replaced (or changed) before the lock was taken.
            f"""[ -n "$s" ] && [ "$(stat -L -c '%d %i %s %Y %Z' {image} 2>/dev/null)" = "$s" ] """
            "|| keep=; "
            "[ -n \"$keep\" ] || echo 'nest-gc noimage'; "
            f"mkdir -p {trash} || exit 1; "
            # An answer that is missing never counts as the same.
            f"v=$(stat -c %d -- {trash}); "
            'same() { [ -n "$v" ] && [ "$(stat -c %d -- "$1" 2>/dev/null)" = "$v" ]; }; '
            "same . || { echo 'nest-gc filesystem'; exit 0; }; "
            f"t=$(mktemp -d {trash}/XXXXXXXX) || exit 1; "
            'aged() { test -f "$1" && ! test -L "$1" && '
            f'[ -n "$(find "$1" -maxdepth 0 -mmin +{minutes} -print)" ]; }}; '
            # Ends the command before it deletes anything.
            'lost() { echo "nest-gc stranded $w"; exit 1; }; '
            # Moves a directory out. Fails when nothing was moved. What `mv` returns
            # says too little: only the same inode proves a rename. A copy, or a part of
            # one, ends the command.
            'out() { b=$(stat -c %d:%i -- "$1" 2>/dev/null); '
            '[ -n "$b" ] && [ "${b%%:*}" = "$v" ] || return 1; mv -- "$1" "$2"; '
            'test -e "$2" || test -L "$2" || return 1; '
            '[ "$(stat -c %d:%i -- "$2" 2>/dev/null)" = "$b" ] || lost; }; '
            # Puts back what `out` has just moved, never over another. Fails when a run
            # has made the name anew: then ours is deleted. That is only certain when the
            # name is there before our move: afterwards, it could be a part of a copy.
            'back() { if test -e "$2" || test -L "$2"; then return 1; fi; '
            'mv -nT -- "$1" "$2"; '
            '[ "$(stat -c %d:%i -- "$2" 2>/dev/null)" = "$b" ] || lost; }; '
            f"for id in {' '.join(expired)}; do "
            '{ test -d "$id" && ! test -L "$id"; } || { echo "nest-gc absent $id"; continue; }; '
            f'm="$id/{mark}"; '
            '{ test -f "$m" && ! test -L "$m"; } || { echo "nest-gc unmarked $id"; continue; }; '
            'aged "$m" || { echo "nest-gc recent $id"; continue; }; '
            '{ same "$id" && { ! test -d "$id/runtimes" || same "$id/runtimes"; }; } '
            '|| { echo "nest-gc otherfs $id"; continue; }; '
            'w=$id; out "$id" "$t/$id" || continue; '
            # A run may have renewed the mark between the look and the move.
            f'if ! aged "$t/$id/{mark}" && back "$t/$id" "$id"; '
            'then echo "nest-gc recent $id" || exit 1; continue; fi; '
            # A removal whose line cannot be written ends the command: what
            # was removed before is in the lines that arrived.
            'echo "nest-gc removed $id" || exit 1; '
            "done; "
            'if [ -n "$keep" ]; then '
            f"for id in {' '.join(idle)}; do "
            '{ test -d "$id/runtimes" && ! test -L "$id" && ! test -L "$id/runtimes"; } '
            "|| continue; "
            f'm="$id/{mark}"; n=0; '
            'for r in "$id"/runtimes/*; do rid=${r##*/}; '
            'case "$rid" in *[!0-9a-f]*) continue ;; esac; [ ${#rid} -eq 64 ] || continue; '
            'case " $keep " in *" $rid "*) continue ;; esac; '
            '{ test -d "$r" && ! test -L "$r"; } || continue; '
            # Only in an environment no Controller staged a run for within the
            # period, as for removing it whole. Looked at before each move: a run
            # may have come since the last one.
            'aged "$m" || break; '
            'same "$id/runtimes" || { echo "nest-gc otherfs $id"; break; }; '
            # Counted as soon as it is moved, before its line is written: the
            # count does not depend on the line. At the limit the loop is left:
            # the rest stay for a later pass. The number is the constant the
            # answer's limit is sized with. A line which cannot be written ends
            # the whole command: no more moves, no `nest-gc done`, and a
            # failure for the caller. The one directory moved before it has
            # no line; it stays in the trash and a later pass deletes it.
            'w="$id $rid"; mkdir -p "$t/$id" && out "$r" "$t/$id/$rid" || continue; '
            # As for an environment. The next look at the mark ends the loop.
            'if ! aged "$m" && back "$t/$id/$rid" "$r"; then continue; fi; '
            'n=$((n + 1)); echo "nest-gc runtime $id $rid" || exit 1; '
            f'[ "$n" -lt {GC_RUNTIME_LINES_PER_ENVIRONMENT} ] || break; '
            "done; done; fi; "
            "exec 9>&-; "
            # Deleting can take long on a parallel file system: it runs on after
            # this command answers, and a leftover from an interrupted one is
            # deleted by a later pass. Something mounted at any depth has moved along: its
            # content isn't ours to delete, so an empty mount point and its parents stay.
            f"old=$(find {trash} -mindepth 1 -maxdepth 1 -type d -mmin +1440 -print); "
            'nohup rm -rf --one-file-system -- "$t" $old </dev/null >/dev/null 2>&1 & '
            "echo 'nest-gc done'"
        )
        # One line of at most 200 bytes per environment, and room for the
        # runtime lines of each idle one. At most one line for a stranded one.
        limit = (
            200 * len(expired) + (200 + 150 * GC_RUNTIME_LINES_PER_ENVIRONMENT) * len(idle) + 4096
        )
        result = EnvironmentCollection()
        for raw in self._ssh_bounded(command, limit).decode(errors="replace").splitlines():
            found = self._GC_LINE.fullmatch(raw.strip())
            if found is None:
                raise InfrastructureError(
                    "The login node answered something other than a GC result"
                )
            if found.group(1) == "removed":
                result.removed.append(found.group(2))
            elif found.group(1) is not None:
                result.kept[found.group(2)] = found.group(1)
            elif found.group(3) is not None:
                result.runtimes.append((found.group(3), found.group(4)))
            elif found.group(5) == "noimage":
                result.image_unreadable = True
            elif found.group(5) == "done":
                result.done = True
            elif found.group(5) == "noroot":
                return result
            elif found.group(5) == "filesystem":
                logger.warning(
                    "Environment GC moved nothing: %s is on another file system than environments/",
                    ENVIRONMENT_GC_TRASH,
                )
                raise InfrastructureError("Environment GC refused: another file system")
            else:
                raise InfrastructureError(f"Environment GC refused: {found.group(5)}")
        if not result.done:
            raise InfrastructureError("Environment GC did not finish")
        return result

    def arrived(self, error: InfrastructureError) -> EnvironmentCollection:
        """
        What an environment GC command reported it removed, or could not put back, before
        it failed, timed out or overflowed, read from the error's `partial_output` (what
        the transport read before it raised).

        A line is used only when it arrived whole (it ends with a newline): a cut
        line, and whatever came after it, is never reported as removed.
        """
        result = EnvironmentCollection()
        output = error.partial_output
        if not output:
            return result
        for raw in output[: output.rfind(b"\n") + 1].splitlines():
            # Decoded after the cut: a line is read as text only once it is whole.
            line = raw.decode("utf-8", errors="replace")
            found = self._GC_LINE.fullmatch(line.strip())
            if found is None:
                continue
            if found.group(1) == "removed":
                result.removed.append(found.group(2))
            elif found.group(3) is not None:
                result.runtimes.append((found.group(3), found.group(4)))
            elif found.group(6) is not None:
                result.stranded.append((found.group(6), found.group(7)))
        return result

    _INPUT_ANSWER = re.compile(
        rb"nest-input (deleted|missing|noroot|noenter|mismatch [a-z-]{1,20})\n"
    )

    @operation(logger, "Slurm delete_input")
    def delete_input(self, execution_id: str, attempt: int, *, job_id: int | None = None) -> str:
        """
        Deletes a final attempt's `input.pkl` (maintainer decision 6 on #431): only
        a regular file of that name, in the attempt's own directory, whose
        physical path must be exactly `<work_root>/<execution>/attempts/<n>` (no
        symbolic link below `work_root`). Nothing else is removed.

        The check and the removal are two steps a moment apart: another writer
        of the attempt's directory can change what has the name `input.pkl`
        between them, and what has that name when the file is removed is
        removed. This window is an accepted limit. The removal never follows a
        link and never leaves the attempt's own directory, which the shell
        stays in.

        Returns:
            `str`: `deleted`, `missing` (no such file or directory), or
                `mismatch <why>` when something else has the name or the path is
                not the attempt's own; then nothing is removed.

        Raises:
            `ValueError`: If an argument is invalid or `work_root` is missing.
            [`errors.InfrastructureError`]: If `work_root` cannot be resolved,
                the command fails, or the login node answers something else.
        """
        root, relative = self.attempt_fence_path(execution_id, attempt)
        self._require_session(Operation.PREPARE, job_id)
        command = (
            f"r=$(cd -P -- {shlex.quote(root)} 2>/dev/null && pwd -P) "
            "|| { echo 'nest-input noroot'; exit 0; }; "
            f'a="$r/{relative}"; '
            # `missing` only when the deepest part of the path that exists can be
            # entered: a directory that cannot be entered (or searched, so what is
            # below it cannot be seen) is not known to be gone, and is retried.
            'cd -P -- "$a" 2>/dev/null || { d="$a"; '
            # Walk up to the work root, no further: were the root to disappear
            # meanwhile, an empty `$d` would never leave the loop.
            'while [ -n "$d" ] && [ "$d" != "$r" ] && ! test -e "$d" && ! test -L "$d"; '
            "do d=${d%/*}; done; "
            'if [ -n "$d" ] && [ "$d" != "$a" ] && (cd -P -- "$d") 2>/dev/null; '
            "then echo 'nest-input missing'; else echo 'nest-input noenter'; fi; exit 0; }; "
            '[ "$(pwd -P)" = "$a" ] || { echo \'nest-input mismatch path\'; exit 0; }; '
            "if test -L input.pkl; then echo 'nest-input mismatch link'; "
            "elif test -f input.pkl; then rm -f -- input.pkl && echo 'nest-input deleted'; "
            "elif test -e input.pkl; then echo 'nest-input mismatch not-a-file'; "
            "else echo 'nest-input missing'; fi"
        )
        try:
            output = self._ssh_bounded(command, 256)
        except InfrastructureError as exc:
            exc.job_id = job_id
            raise
        answer = self._INPUT_ANSWER.fullmatch(output)
        if answer is None:
            raise InfrastructureError(
                "The login node answered something other than an input deletion", job_id=job_id
            )
        result = answer.group(1).decode()
        if result == "noroot":
            raise InfrastructureError(
                "The work directory could not be resolved on the login node", job_id=job_id
            )
        if result == "noenter":
            # It exists but cannot be entered now: not known to be gone, so retried.
            raise InfrastructureError(
                "The attempt directory could not be entered on the login node", job_id=job_id
            )
        return result

    @operation(logger, "Slurm disk_usage")
    def disk_usage(self) -> int:
        """
        How full the fullest of the Platform's work file systems is
        (`worker_workdir` and `work_root`), in percent as `df -P` reports it.

        Raises:
            `ValueError`: If neither directory is configured, or the answer is malformed.
            [`errors.InfrastructureError`]: If `df` fails.
        """
        paths = sorted(
            {p for p in (self.config.worker_workdir, self.config.work_root) if p is not None}
        )
        if not paths:
            raise ValueError("No work directory is configured")
        self._require_session(Operation.PREPARE)
        output = self._ssh_bounded(
            f"df -P -k -- {' '.join(shlex.quote(p) for p in paths)} | tail -n +2 | "
            "awk '{print $5}'",
            1024,
        )
        used = [int(v[:-1]) for v in output.decode().split() if re.fullmatch(r"[0-9]{1,3}%", v)]
        if len(used) != len(paths) or any(v > 100 for v in used):
            raise ValueError("Malformed disk usage")
        return max(used)

    def environment_ready(
        self, env_dir: str, *, architecture: str | None = None, timeout: float | None = None
    ) -> bool:
        """
        Checks the readiness marker and Python path for the current runtime.

        Args:
            env_dir (`str`): Staged environment directory under
                `worker_workdir/environments`, named with its 64-character hash.
            architecture (`str`, *optional*): The compute nodes' CPU architecture;
                see [`backends.slurm.SlurmBackend.runtime_id`].
            timeout (`float`, *optional*): Seconds for all of it, instead of
                `ssh_timeout` for each command.

        Returns:
            `bool`: Whether `.ready` holds `RUNTIME_READY_MARK` and
                `.venv/bin/python` is a file or symlink under the environment's
                current runtime directory. A symlink can resolve only inside the
                container. A runtime built before the mark is rebuilt, or checked
                and marked, by `scripts/environment-smoke.sbatch`.

        Raises:
            `ValueError`: If `worker_workdir` is missing or the directory or ID is invalid.
            [`errors.InfrastructureError`]: If a remote runtime or readiness command fails.
            [`errors.SSHTimeoutError`]: If an SSH command exceeds `ssh_timeout`.
        """
        if not self.config.worker_workdir:
            raise ValueError("worker_workdir is not configured")

        env_id = Path(env_dir).name

        if not re.fullmatch(r"[0-9a-f]{64}", env_id):
            raise ValueError("Invalid environment ID")

        expected_dir = Path(self.config.worker_workdir) / "environments" / env_id

        if Path(env_dir) != expected_dir:
            raise ValueError("Invalid environment directory")

        deadline = None if timeout is None else time.monotonic() + timeout
        runtime_id = self.runtime_id(architecture, **_seconds(timeout))
        runtime_dir = f"{env_dir}/runtimes/{runtime_id}"
        ready = f"{runtime_dir}/.ready"
        python = f"{runtime_dir}/.venv/bin/python"

        # Under ENV_LINK_MODE=copy a runtime with hardlinked files is not ready: the
        # build job gives it its own copies first.
        private = ""
        if self.config.shape.env_link_mode == "copy":
            private = f" && ! grep -qxF {shlex.quote(RUNTIME_SHARED_MARK)} {shlex.quote(ready)}"

        command = (
            f"if grep -qxF {shlex.quote(RUNTIME_READY_MARK)} {shlex.quote(ready)} && "
            f"( test -L {shlex.quote(python)} || "
            f"test -f {shlex.quote(python)} ){private}; then "
            "printf ready; "
            "else printf missing; fi"
        )

        left = None if deadline is None else max(0.1, deadline - time.monotonic())
        ready = self._run_remote(command, **_seconds(left)) == "ready"
        logger.debug(
            "Runtime readiness environment_id=%s runtime_id=%s ready=%s",
            env_id,
            runtime_id,
            ready,
        )
        return ready

    def prepare_environment(self, project_dir: str, gpu: int = 0, *, cpu: int = 0) -> str:
        """
        Stages a local project's dependency files and prepares its cached runtime.

        Args:
            project_dir (`str`): Local directory containing `pyproject.toml` and `uv.lock`.
            gpu (`int`, *optional*, defaults to `0`): GPUs per node for a required
                build job. `0` uses the Platform's `ENV_BUILD_GPUS`.
            cpu (`int`, *optional*, defaults to `0`): CPUs per task for a required
                build job; `0` uses the Platform's `ENV_BUILD_CPUS`.

        Returns:
            `str`: Remote environment directory after its runtime is ready.

        Raises:
            `OSError`: If either local environment file cannot be read.
            `ValueError`: If configuration or environment files are invalid, a
                required build receives a negative resource count, or a Platform
                without GPUs is asked for GPUs.
            [`errors.InfrastructureError`]: If staging, building, or readiness
                verification fails, including the timeout subclasses.
        """
        environment_build_allocation(self.config.shape, gpu, cpu)
        project = Path(project_dir)

        return self.prepare_environment_bytes(
            pyproject_toml=(project / "pyproject.toml").read_bytes(),
            uv_lock=(project / "uv.lock").read_bytes(),
            gpu=gpu,
            cpu=cpu,
        )

    @operation(logger, "Slurm prepare_environment_bytes")
    def prepare_environment_bytes(
        self,
        *,
        pyproject_toml: bytes,
        uv_lock: bytes,
        gpu: int = 0,
        cpu: int = 0,
        progress: BuildProgress | None = None,
        account: str | None = None,
        partition: str | None = None,
        architecture: str | None = None,
        log_in_attempt: tuple[str, int] | None = None,
        wheel_store: tuple[str, str] | None = None,
    ) -> str:
        """
        Stages dependency files and reuses or builds their runtime environment.

        Skips submission when the current runtime is ready. Otherwise, submits a
        build, waits with [`backends.slurm.SlurmBackend.wait_environment`], and checks
        readiness again before returning.

        Args:
            pyproject_toml (`bytes`): Contents of the project's `pyproject.toml`.
            uv_lock (`bytes`): Contents of the project's `uv.lock`.
            gpu (`int`, *optional*, defaults to `0`): GPUs per node for a required
                build job. `0` uses the Platform's `ENV_BUILD_GPUS`.
            cpu (`int`, *optional*, defaults to `0`): CPUs per task for a required
                build job; `0` uses the Platform's `ENV_BUILD_CPUS`.
            account, partition (`str`, *optional*): Passed to
                [`backends.slurm.SlurmBackend.build_environment`].
            progress ([`backends.slurm.BuildProgress`], *optional*): Told when a
                build job may exist and when it has finished, so a caller can tell a
                build that may still be running from one that is over, and each
                [`backends.slurm.BuildEvent`] (cache hit, submitted, running,
                succeeded or failed).
            architecture (`str`, *optional*): The CPU architecture of the compute
                nodes the build and the worker run on, whose runtime is checked
                (see [`backends.slurm.SlurmBackend.runtime_id`]). Unset uses the
                login node's.
            log_in_attempt (`tuple[str, int]`, *optional*): Passed to
                [`backends.slurm.SlurmBackend.build_environment`]: the attempt whose
                own directory gets the build's log.
            wheel_store (`tuple[str, str]`, *optional*): Passed to
                [`backends.slurm.SlurmBackend.build_environment`]. A failed build's
                error then also has the job's `exit_code`.

        Returns:
            `str`: Remote environment directory after its runtime is ready.

        Raises:
            `ValueError`: If configuration or files are invalid, a required build
                receives a negative resource count, or a Platform without GPUs is
                asked for GPUs.
            [`errors.InfrastructureError`]: If staging or building fails, or a
                completed build does not leave a ready runtime. Timeouts raise the
                [`errors.NestTimeoutError`] subclasses.
        """
        environment_build_allocation(self.config.shape, gpu, cpu, partition)
        env_dir = self.stage_environment_bytes(
            pyproject_toml=pyproject_toml,
            uv_lock=uv_lock,
        )

        if self.environment_ready(env_dir, architecture=architecture):
            logger.info("Runtime cache hit environment_id=%s", Path(env_dir).name)
            if progress is not None:
                progress.cache_hit(Path(env_dir).name)
            return env_dir

        logger.info("Runtime cache miss environment_id=%s", Path(env_dir).name)
        if progress is not None:
            progress.submitting(Path(env_dir).name)
        job_id = self.build_environment(
            env_dir,
            gpu=gpu,
            cpu=cpu,
            account=account,
            partition=partition,
            log_in_attempt=log_in_attempt,
            wheel_store=wheel_store,
        )
        if progress is not None:
            progress.submitted(job_id)
        build_partition = self.config.shape.env_build_partition
        logger.info(
            "Environment build submitted job_id=%s environment_id=%s partition=%s",
            job_id,
            Path(env_dir).name,
            build_partition or partition or self.config.partition,
        )
        try:
            self.wait_environment(
                job_id, on_started=progress.running if progress is not None else None
            )
        except SlurmJobError as exc:
            # Slurm reported a final failure state; any other error leaves the
            # build's outcome unknown, so nothing more is reported.
            exc.log_tail = self.build_log_tail(
                job_id,
                account=account,
                in_attempt=log_in_attempt,
                store=wheel_store[0] if wheel_store is not None else None,
            )
            # Any other end says nothing about the packages or the store.
            if wheel_store is not None and exc.slurm_state == "FAILED":
                exc.exit_code = self._build_exit(job_id)
            self._attribute_build_failure(exc, job_id)
            self._attribute_offline_build(exc, job_id)
            if progress is not None:
                progress.failed(str(exc), exc.log_tail)
            raise
        if progress is not None:
            progress.finished()

        if not self.environment_ready(env_dir, architecture=architecture):
            message = BUILD_NOT_READY
            if architecture is None:
                message += (
                    "; the runtime is named after the login node's CPU architecture, so if "
                    "the compute nodes have another, describe the Platform's architecture "
                    "in its GPU type inventory (GPU_TYPES)"
                )
            if build_partition:
                message += (
                    f"; the build ran on ENV_BUILD_PARTITION {build_partition!r}, whose nodes "
                    "must have the same CPU architecture, work directory and image as the "
                    "login and worker nodes"
                )
            message += (
                "; a Platform's Nest checkout older than this Controller also causes this "
                f"(its build script must write {RUNTIME_READY_MARK!r} to .ready): update "
                "each Platform's checkout before the Controller"
            )
            if progress is not None:
                progress.failed(message)
            raise InfrastructureError(message, job_id=job_id)

        if progress is not None:
            progress.succeeded()
        return env_dir
