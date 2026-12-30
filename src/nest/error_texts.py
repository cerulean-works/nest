"""
The text of a failure as a caller sees it.

The text depends on the failure's kind, which Nest sets itself. A kind whose message Nest
writes from facts the caller may have keeps that message ([`error_texts.OWN_TEXT`]). Any
other kind, also one this module doesn't know, gets a fixed text with an ID, and the full
message is in the Controller log under the same ID. The status, kind, job ID and execution
ID of a failure don't depend on this module.

Execution attempts keep the full message in the database, because Nest reads it (see
[`compute_network.failure_hint`]). Its text is chosen when an attempt is read
([`error_texts.stored_text`]).

What a text says about a submission is only what is certain:

| Known | Text |
| --- | --- |
| No `sbatch` ran | Nothing was submitted. |
| Only the environment build's `sbatch` may have run | The run was not submitted. |
| The run's Slurm job | Slurm job N was submitted: check it before you run the call again. |
| Anything else | nothing |

"Try again later" is only said where another run can't start a second job.
"""

from __future__ import annotations

import enum
import re
from typing import TYPE_CHECKING

from .errors import InfrastructureError, RemoteCommandError

if TYPE_CHECKING:
    from .db.executions import Attempt

__all__ = [
    "BEFORE_SBATCH",
    "BUILD_NOT_READY",
    "CANCEL_FAILED",
    "CONTAINER_TEXT",
    "OWN_TEXT",
    "Submitted",
    "build_reason",
    "build_unknown_text",
    "call_text",
    "internal_text",
    "stored_text",
    "submitted",
]

OWN_TEXT = frozenset(
    {
        "admission_abandoned",
        "cancelled_before_sbatch",
        "client_gone",
        "execution_timeout",
        "gpu_type_incompatible_runtime",
        "interrupted_before_sbatch",
        "job_blocked",
        "limit_package_downloads",
        "limit_waiting_runs",
        "package_download_failed",
        "package_download_timeout",
        "package_store_busy",
        "package_store_full",
        "package_store_unusable",
        "queue_timeout",
        "remote_application_error",
        "remote_outcome_invalid",
        "remote_outcome_missing",
        "remote_outcome_pending",
        "remote_outcome_unreadable",
        "result_too_large",
        "retry_needs_isolated_worker",
        "slurm_job_failed",
        "unsupported_packages",
        "worker_protocol_unsupported",
    }
)
"""The kinds whose message is written by Nest, or is the run's own output."""

BUILD_NOT_READY = "Environment build completed but cache is not ready"
"""How the message of a build starts whose result the Platform can't use."""

_BUILD_NOT_READY_TEXT = (
    "The environment build finished, but this Platform could not use its result. Ask your operator."
)
CANCEL_FAILED = "Cancelling it failed, so it may still be queued"
"""How [`backends.slurm.SlurmBackend._blocked`] ends when `scancel` failed. A recorded
message may go on after it; that part isn't shown."""

BEFORE_SBATCH = "sbatch was not reached. "
"""How the message of a failed command starts that was to run `sbatch` and ended before it
([`backends.slurm.SlurmBackend.submit`]). The command's own output only comes after it."""

_CONTAINER_PROGRAM = "The Platform runs containers with "
"""How a recorded message starts that names the container program. The text below is shown."""

CONTAINER_TEXT = (
    "The Platform runs its own container program (CONTAINER_EXECUTABLE), but the deployed "
    "worker script always runs apptainer; update the Platform's Nest checkout. Nothing was "
    "staged or submitted"
)
_BUILD_JOB = re.compile(r"environment build job (?P<job>[0-9]{1,19}) may still be running")

_LATER = "Try again later."
_OPERATOR = "Ask your operator."

_FIXED = {
    "ssh_error": ("Nest could not connect to the Platform's login node.", _LATER),
    "ssh_timeout": ("The Platform's login node did not answer in time.", _LATER),
    "remote_command_error": ("A command on the Platform's login node failed.", _OPERATOR),
    "worker_bundle_unavailable": (
        "Nest's worker files on this Platform could not be used.",
        _OPERATOR,
    ),
    "session_unavailable": (
        (
            "This needs an active SSH session of your own to the Platform, and there is none. "
            "Nest does not use the Controller's SSH instead. To reconnect, log in from an "
            "interactive terminal, where you can answer the HPC password and MFA prompts."
        ),
        "",
    ),
    "slurm_submission_refused": ("The submission failed.", _OPERATOR),
    "infrastructure_error": ("Nest could not complete a step on the Platform.", _OPERATOR),
    "database_unavailable": ("Nest's database did not answer.", _LATER),
}
_WAIT_ENDED = {
    "execution_timeout": ("The Slurm job did not finish in time.", ""),
    "job_blocked": ("The Slurm job did not start, and Nest stopped waiting for it.", ""),
    "queue_timeout": ("The Slurm job did not start in time.", ""),
    "slurm_job_failed": ("The Slurm job failed.", ""),
}
"""The kinds a wait for a job ends with, and what is shown for a recorded message without
the form [`backends.slurm.is_wait_message`] knows."""

_INTERNAL = (
    "Nest could not complete the request because of an internal error.",
    _OPERATOR,
)
_SUBMISSION_UNKNOWN = (
    "Nest could not confirm whether Slurm accepted the job, and does not submit it again. "
    "Ask your operator to check the queue before you run the call again."
)
REFUSALS = frozenset(
    {
        "Access denied to requested reservation",
        "Access/permission denied",
        "Batch script contains DOS line breaks (\\r\\n)",
        "CPU count specification invalid",
        "Duplicate generic resource (gres) specification",
        "Invalid --mem specification",
        "Invalid --time specification",
        "Invalid GRES specification (with and without type identification)",
        "Invalid Trackable RESource (TRES) specification",
        "Invalid account or account/partition combination specified",
        "Invalid feature specification",
        "Invalid generic resource (gres) specification",
        "Invalid license specification",
        "Invalid or unknown association",
        "Invalid partition name specified",
        "Invalid qos specification",
        "Invalid time specified",
        "Invalid wckey specification",
        "Job dependency problem",
        "Job size specification needs to be provided",
        "Job violates accounting/QOS policy (job submit limit, user's size and/or time limits)",
        "Memory required by task is not available",
        "More processors requested than permitted",
        "Multiple partition job request not supported when a partition is set in the association",
        "No partition specified or system default partition",
        "Node count specification invalid",
        "Partition in DOWN state",
        "Pathname of a file, directory or other parameter too long",
        "Requested GRES option unsupported by configured SelectType plugin",
        "Requested account has breached requested QOS usage threshold",
        "Requested node configuration is not available",
        "Requested nodes not in this partition",
        "Requested partition configuration not available now",
        "Requested reservation is invalid",
        "Requested time limit is invalid (missing or exceeds some limit)",
        "Required node not available (down, drained or reserved)",
        "Required partition not available (inactive or drain)",
        "System submissions disabled",
        "Task count specification invalid",
        "User's group not permitted to use this partition",
        "AssocGrpCpuLimit",
        "AssocGrpGRES",
        "AssocGrpMemLimit",
        "AssocGrpNodeLimit",
        "AssocGrpSubmitJobsLimit",
        "AssocGrpWallLimit",
        "AssocMaxCpuMinutesPerJobLimit",
        "AssocMaxCpuPerJobLimit",
        "AssocMaxCpuPerNode",
        "AssocMaxGRESMinutesPerJob",
        "AssocMaxGRESPerJob",
        "AssocMaxGRESPerNode",
        "AssocMaxMemMinutesPerJob",
        "AssocMaxMemPerJob",
        "AssocMaxMemPerNode",
        "AssocMaxNodeMinutesPerJob",
        "AssocMaxNodePerJobLimit",
        "AssocMaxSubmitJobLimit",
        "AssocMaxWallDurationPerJobLimit",
        "MaxCpuPerAccount",
        "MaxGRESPerAccount",
        "MaxMemoryPerAccount",
        "MaxNodePerAccount",
        "MaxSubmitJobsPerAccount",
        "QOSGrpCpuLimit",
        "QOSGrpGRES",
        "QOSGrpMemLimit",
        "QOSGrpNodeLimit",
        "QOSGrpSubmitJobsLimit",
        "QOSGrpWallLimit",
        "QOSMaxCpuMinutesPerJobLimit",
        "QOSMaxCpuPerJobLimit",
        "QOSMaxCpuPerNode",
        "QOSMaxCpuPerUserLimit",
        "QOSMaxGRESMinutesPerJob",
        "QOSMaxGRESPerJob",
        "QOSMaxGRESPerNode",
        "QOSMaxGRESPerUser",
        "QOSMaxMemoryMinutesPerJob",
        "QOSMaxMemoryPerJob",
        "QOSMaxMemoryPerNode",
        "QOSMaxMemoryPerUser",
        "QOSMaxNodeMinutesPerJob",
        "QOSMaxNodePerJobLimit",
        "QOSMaxNodePerUserLimit",
        "QOSMaxSubmitJobPerUserLimit",
        "QOSMaxWallDurationPerJobLimit",
        "QOSMinCpuNotSatisfied",
        "QOSMinGRES",
        "QOSMinMemory",
        "QOSMinNode",
    }
)
"""The sentences and limit names a refused job is explained with, as Slurm 24.05.4 has them:
`slurm_errno.c`, `slurm_opt.c`, `sbatch.c` and `job_state_reason.c`. A line of `sbatch` that
isn't exactly one of these is only in the Controller log."""

_NO_ANSWER = frozenset(
    {
        "Message receive failure",
        "Slurm backup controller in standby mode",
        "Socket timed out on send/recv operation",
        "Unable to contact slurm controller (connect failure)",
        "Unable to contact slurm controller (receive failure)",
        "Unable to contact slurm controller (shutdown failure)",
        "Unexpected message received",
        "Zero Bytes were transmitted or received",
    }
)
"""Those after which Slurm may still have the job."""

_NO_ANSWER_TEXT = (
    "Slurm did not answer in time and may have accepted the job. Ask your operator to check "
    "the queue before you run the call again."
)
_SBATCH_LINE = re.compile(
    r"sbatch: error: (?:Batch job submission failed: )?(?P<sentence>[^\r\n]*?)[ \t\r]*"
)

_DIRECTORY = re.compile(r"(?:\S*sh(?:\[[0-9]+\])?: (?:(?:line )?[0-9]+: )?cd: |zsh:cd:[0-9]+: ).*")
"""The login shell's line for a directory it can't enter: bash, dash, ksh and zsh."""

_SCRIPT_FAULTS = (
    (re.compile(r"sbatch: error: Unable to open file .*"), "could not be opened"),
    (
        re.compile(r"sbatch: error: Batch script (?:is empty|contains only whitespace)!"),
        "is empty",
    ),
    (
        re.compile(r"sbatch: error: This does not look like a batch script\..*"),
        "must start with a line such as #!/bin/sh",
    ),
    (
        re.compile(r"sbatch: (?:unrecognized option|invalid option|option|ambiguous option)\b.*"),
        "has an option that sbatch does not accept; check its #SBATCH lines",
    ),
)
"""Lines `sbatch` ends with before it asks Slurm for a job, and what they say about the
script (Slurm 24.05.4, `sbatch.c` and `opt.c`; the option lines are the C library's)."""

_FROM_SBATCH = frozenset({"remote_command_error", "slurm_submission_refused"})
"""Kinds whose message may be the output of a failed `sbatch`."""

_BEFORE_SUBMISSION = frozenset({"database_unavailable", "worker_bundle_unavailable"})
"""Kinds an attempt only fails with before its own `sbatch`."""


class Submitted(enum.Enum):
    """What is certain about a run's `sbatch` when it has no Slurm job on record."""

    NOTHING = "Nothing was submitted."
    BUILD_ONLY = "The run was not submitted."
    UNCERTAIN = ""


def submitted(attempt: Attempt, execution_kind: str) -> Submitted:
    """
    What `attempt`'s own records show about its `sbatch`.

    An environment build passes the same fence as the worker. Only the time of the worker's
    own `sbatch` (0041) tells them apart, so an attempt that may lack it is
    uncertain once its worker protocol is pinned, the step before staging.

    Args:
        attempt ([`db.executions.Attempt`]): The attempt, as currently recorded.
        execution_kind (`str`): `execution` or `batch`; a batch job has no build.
    """
    if attempt.slurm_job_id is not None:
        return Submitted.UNCERTAIN
    if attempt.sbatch_fence == "armed":
        return Submitted.NOTHING
    if (
        execution_kind == "execution"
        and attempt.sbatch_fence == "passed"
        and attempt.worker_sbatch_at is None
        and (attempt.build_log_in_attempt or attempt.worker_protocol is None)
    ):
        return Submitted.BUILD_ONLY
    return Submitted.UNCERTAIN


def _said(message: str) -> list[str]:
    """What `sbatch` printed as errors, without its own name."""
    return [
        match["sentence"]
        for line in message.splitlines()
        if (match := _SBATCH_LINE.fullmatch(line)) is not None
    ]


def _script_fault(message: str) -> str | None:
    """What is wrong with the caller's batch script, or `None`."""
    lines = [line.rstrip() for line in message.splitlines()]
    for pattern, fault in _SCRIPT_FAULTS:
        if any(map(pattern.fullmatch, lines)):
            return f"The batch script {fault}. {Submitted.BUILD_ONLY.value}"
    return None


def _refusal(message: str, *, batch: bool) -> str | None:
    """
    What a failed `sbatch` is explained with, or `None` when `message` isn't from one.
    Every part of the text is a constant of this module. That the run was not submitted is
    only said after a sentence Slurm refuses a job with, or a fault `sbatch` finds before it
    asks Slurm. `batch` is set for a caller's own script.
    """
    found = _said(message)
    if _NO_ANSWER.intersection(found):
        return _NO_ANSWER_TEXT
    known = [sentence for sentence in dict.fromkeys(found) if sentence in REFUSALS]
    if known:
        return f"Slurm refused the job: {'; '.join(known)}. {Submitted.BUILD_ONLY.value}"
    fault = _script_fault(message) if batch else None
    if fault is None and found:
        return f"The submission failed. {_OPERATOR}"
    return fault


def _directory_fault(message: str, state: Submitted) -> str | None:
    """The text for a batch job whose directory can't be entered, or `None`. A login script
    can print the same line, so it only counts when `sbatch` was not reached."""
    if not message.startswith(BEFORE_SBATCH):
        return None
    if not any(_DIRECTORY.fullmatch(line.rstrip()) for line in message.splitlines()):
        return None
    return f"The batch job's directory could not be opened. {state.value}".rstrip()


def _fixed(
    kind: str,
    *,
    state: Submitted | None,
    job_id: int | None,
    message: str,
    batch: bool = False,
) -> str:
    """The fixed text of `kind` without its ID. `state` is `None` for a call that submits
    nothing, such as a status query. `batch` is set for a caller's own batch script."""
    if kind == "submission_unknown":
        return _SUBMISSION_UNKNOWN
    if kind == "infrastructure_error" and message.startswith(BUILD_NOT_READY):
        return _BUILD_NOT_READY_TEXT
    if kind in _FROM_SBATCH and state is not None and job_id is None:
        refusal = _refusal(message, batch=batch)
        if refusal is None and batch:
            refusal = _directory_fault(message, state)
        if refusal is not None:
            return refusal
    cause, advice = _FIXED.get(kind) or _WAIT_ENDED.get(kind, _INTERNAL)
    if job_id is not None:
        check = f"Slurm job {job_id} was submitted: check it before you run the call again."
        return " ".join(filter(None, (cause, "" if advice == _LATER else advice, check)))
    if state is Submitted.UNCERTAIN and kind in _BEFORE_SUBMISSION:
        state = Submitted.BUILD_ONLY
    if state is Submitted.UNCERTAIN and advice == _LATER:
        advice = _OPERATOR
    return " ".join(filter(None, (cause, state.value if state is not None else "", advice)))


def _wait_message(kind: str, message: str) -> bool:
    """[`backends.slurm.is_wait_message`]; that module imports this one."""
    from .backends.slurm import is_wait_message

    return is_wait_message(kind, message)


def _own(kind: str, message: str) -> str:
    """A message Nest wrote, without the parts that aren't Nest's."""
    if kind == "job_blocked":
        head, found, _ = message.partition(CANCEL_FAILED)
        return f"{head}{found}." if found else message
    if kind == "worker_protocol_unsupported" and message.startswith(_CONTAINER_PROGRAM):
        return CONTAINER_TEXT
    return message


def build_unknown_text(build_job_id: int | None) -> str:
    """What a caller is told about an environment build that may still be running."""
    job = f" (Slurm job {build_job_id})" if build_job_id else ""
    return (
        f"The environment build{job} may still be running, so the run was not submitted. "
        "Your operator has to confirm that the build has ended."
    )


def call_text(
    exc: BaseException,
    request_id: str,
    *,
    state: Submitted | None = None,
    job_id: int | None = None,
    batch: bool = False,
) -> str:
    """
    The text of `exc` in the answer to a call.

    Args:
        exc (`BaseException`): What the call failed with.
        request_id (`str`): The call's request ID, which its log lines have.
        state ([`error_texts.Submitted`], *optional*): What is certain about the run of a
            call that submits one. Unset for any other call.
        job_id (`int`, *optional*): The run's own Slurm job, never its build's.
        batch (`bool`, *optional*, defaults to `False`): Whether the call submits the
            caller's own batch script.
    """
    kind = exc.kind if isinstance(exc, InfrastructureError) else "internal"
    message = str(exc)
    # A database error of a call is written by Nest. A stored one gets the fixed text.
    if kind in OWN_TEXT or kind == "database_unavailable":
        return _own(kind, message)
    if state is Submitted.UNCERTAIN and isinstance(exc, RemoteCommandError) and exc.before_sbatch:
        state = Submitted.NOTHING if batch else Submitted.BUILD_ONLY
    text = _fixed(kind, state=state, job_id=job_id, message=message, batch=batch)
    return f"{text} Request ID: {request_id}."


def internal_text(
    request_id: str, *, state: Submitted | None = None, job_id: int | None = None
) -> str:
    """The text for a failure that has no kind."""
    text = _fixed("internal", state=state, job_id=job_id, message="")
    return f"{text} Request ID: {request_id}."


def stored_text(attempt: Attempt, execution_kind: str) -> str:
    """The text of `attempt`'s recorded failure; `""` when it has no message."""
    message, kind = attempt.error_message, attempt.error_kind or ""
    if not message:
        return ""
    if (
        attempt.slurm_job_id is not None
        and attempt.status in ("submitted", "running")
        and kind not in OWN_TEXT
    ):
        # Only a reconciliation leaves a live attempt with a message: its evidence. The
        # kind is that of the failure before it. An `unknown` attempt may have the job of
        # its build here.
        text = (
            "The submission was unconfirmed at first; the run was matched to Slurm job "
            f"{attempt.slurm_job_id}."
        )
    elif kind in OWN_TEXT and (kind not in _WAIT_ENDED or _wait_message(kind, _own(kind, message))):
        return _own(kind, message)
    elif kind == "reconciled_not_submitted":
        text = "An operator confirmed that the job was never submitted."
    elif kind == "environment_build_unknown":
        found = _BUILD_JOB.match(message)
        text = build_unknown_text(int(found["job"]) if found else None)
    else:
        text = _fixed(
            kind,
            state=submitted(attempt, execution_kind),
            job_id=attempt.slurm_job_id,
            message=message,
            batch=execution_kind == "batch",
        )
    return f"{text} Execution ID: {attempt.execution_id}."


def build_reason(reason: str | None) -> str | None:
    """A failed environment build's recorded reason, without the Platform's settings."""
    if reason is not None and reason.startswith(BUILD_NOT_READY):
        return _BUILD_NOT_READY_TEXT
    if reason and not _wait_message("slurm_job_failed", reason):
        return "The environment build failed."
    return reason
