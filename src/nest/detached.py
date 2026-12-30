"""
Detached executions (C03) and their lifecycle view (C04).

`SubmitExecution` admits a call through the Execution Registry exactly as
`Execute` does (authentication, `run.submit`, Platform and account resolution,
admission limits and the atomic reservation, all committed before anything
irreversible), answers with the execution's stable ID as soon as that is durable,
and hands the staging and `sbatch` to a [`detached.DetachedRunner`] thread that no
longer depends on the client. The runner stops before any `sbatch` whose durable
fence the registry refuses (a cancellation, or restart recovery), so an accepted
execution is submitted at most once, and never after it was cancelled.

[`detached.execution_status`] turns an execution and its latest attempt into the
state a client sees, from the per-attempt evidence only:

| Attempt | State | Acknowledgement |
| --- | --- | --- |
| none yet, or `submitting` | `PREPARING` | `ACCEPTED` |
| none, admission abandoned | `FAILED` (`admission_abandoned`) | `ACCEPTED` |
| `submitted` | `QUEUED` | `CONFIRMED` |
| `running` | `RUNNING` | `CONFIRMED` |
| `succeeded` | `SUCCEEDED` | `CONFIRMED` |
| `failed` | `FAILED` | `CONFIRMED` with a job, else `ACCEPTED` |
| `cancelled` | `CANCELLED` | `CONFIRMED` with a job, else `ACCEPTED` |
| `unknown` | `UNKNOWN` | `UNKNOWN` without a job, else `CONFIRMED` |

A state is never inferred from missing evidence: a scheduler that cannot be asked
leaves the recorded state, reported with `evidence` `unavailable`.

`ListExecutions` and `GetExecution` add, for a `PREPARING` execution, the stage
its attempt's durable records show ([`detached.preparation_stage`]); nothing else
is guessed:

| `submitting` attempt | Stage |
| --- | --- |
| a call's worker protocol pinned | `staging` |
| `sbatch` fence armed (no `sbatch` issued), waiting for its packages | `downloading_packages` |
| `sbatch` fence armed otherwise | `preparing` |
| a call's fence passed, no worker protocol pinned | `environment_build` |
| a batch job's fence passed | `submitting` |
| no fence recorded (before migration 0023) | none |
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from concurrent import futures
from datetime import datetime
from typing import TYPE_CHECKING, Any

from . import interconnect
from ._logging import get_logger
from .admission import REMOTE_APPLICATION_ERROR
from .backends.slurm import (
    FINAL_JOB_STATES,
    member_build_log,
    operator_side_build_failure,
    operator_side_build_message,
    parse_exit_code,
)
from .db.accounting import AccountingQueue, AttemptAccounting
from .db.executions import (
    ADMISSION_ABANDONED,
    FINAL_ATTEMPT_STATUSES,
    Attempt,
    EnvironmentBuild,
    Execution,
    ListedExecution,
    SlurmObservation,
)
from .error_texts import build_reason, stored_text
from .errors import InfrastructureError
from .outcome import RAISED, RETURNED, WORKER_PROTOCOL
from .package_status import active_downloads, download_message
from .proto import execution_pb2

if TYPE_CHECKING:
    from .admission import RegistryAdmission
    from .db.packages import PackageDownload

logger = get_logger("nest.detached")

__all__ = [
    "ACKNOWLEDGEMENTS",
    "EVIDENCE",
    "STAGES",
    "STATES",
    "DetachedRunner",
    "attempt_statuses",
    "execution_status",
    "execution_summary",
    "observed_status",
    "preparation_stage",
    "remote_outcome",
    "withhold_output",
]

STATES = ("PREPARING", "QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN")
"""Execution states a client sees."""

TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})

ACKNOWLEDGEMENTS = ("ACCEPTED", "CONFIRMED", "UNKNOWN")
"""How far a submission is acknowledged: by Nest, by Slurm, or unknown."""

EVIDENCE = ("current", "recorded", "unavailable", "user_session_required", "other_platform")
"""Where a state comes from (see `ExecutionStatus.evidence` in the proto)."""

_STATE_OF_ATTEMPT = {
    "submitting": "PREPARING",
    "submitted": "QUEUED",
    "running": "RUNNING",
    "succeeded": "SUCCEEDED",
    "failed": "FAILED",
    "cancelled": "CANCELLED",
    "unknown": "UNKNOWN",
}

_ADMISSION_ABANDONED_MESSAGE = (
    "Admission never completed, so nothing was submitted; the execution was settled "
    "after its grace period (NEST_ADMISSION_ABANDON_AFTER)"
)


STAGES = ("preparing", "downloading_packages", "environment_build", "staging", "submitting")
"""Where a `PREPARING` execution is (see [`detached.preparation_stage`])."""


def attempt_statuses(states: Iterable[str]) -> list[str]:
    """
    The attempt statuses an execution's latest attempt has when a client sees it
    in one of `states`, for filtering a listing in the registry.

    Raises:
        `ValueError`: If a state is not one of [`detached.STATES`].
    """
    wanted = set(states)
    unknown = wanted - set(STATES)
    if unknown:
        raise ValueError(f"Unknown execution states: {', '.join(sorted(unknown))}")
    return [status for status, state in _STATE_OF_ATTEMPT.items() if state in wanted]


def preparation_stage(kind: str, attempt: Attempt, download: PackageDownload | None = None) -> str:
    """
    Where a `submitting` attempt is, from its durable records only; `""` for an
    attempt in any other status, or one recorded without an `sbatch` fence, of
    which nothing is known. The worker protocol is pinned once the environment is
    ready and before the call is staged, and the fence is passed before the
    environment build's `sbatch` (only when a build runs) and before the job's own.

    Args:
        kind (`str`): The execution's kind, `execution` or `batch`.
        attempt ([`db.executions.Attempt`]): Its latest attempt.
        download ([`db.packages.PackageDownload`], *optional*): The download the attempt
            waits for now ([`package_status.active_downloads`]). While another run builds
            the shared environment there is none, and the stage is `preparing`: it says
            nothing about that run (#435).
    """
    if attempt.status != "submitting":
        return ""
    if kind == "execution" and attempt.worker_protocol is not None:
        return "staging"
    if attempt.sbatch_fence == "armed":
        return "preparing" if download is None else "downloading_packages"
    if attempt.sbatch_fence == "passed":
        return "environment_build" if kind == "execution" else "submitting"
    return ""


def withhold_output(status: execution_pb2.ExecutionStatus) -> execution_pb2.ExecutionStatus:
    """
    Clears what of `status` is the run's output rather than its metadata (#338),
    for a caller with `run.read` but not `artifact.read_sensitive`: the free-form
    `error_message` and a build's `failure_reason` and `log_tail`, which can carry
    what the function, its environment or the scheduler wrote, and the package names of
    a `rebuild_notice`, which come from the run's `uv.lock` (#435). The state, its
    `error_kind`, times, resources and accounting stay.
    """
    status.ClearField("error_message")
    if status.HasField("rebuild_notice"):
        status.rebuild_notice.ClearField("names")
    if status.HasField("environment_build"):
        status.environment_build.ClearField("failure_reason")
        status.environment_build.ClearField("log_tail")
    return status


def withhold_operator_detail(
    status: execution_pb2.ExecutionStatus,
) -> execution_pb2.ExecutionStatus:
    """
    `status` as a caller who is not a Platform administrator sees it (#427). A build
    failure the Controller attributed to the operator
    ([`backends.slurm.operator_side_build_failure`]) loses its `log_tail`, and its
    `failure_reason` and the status's `error_message` become
    [`backends.slurm.operator_side_build_message`]. Any other failed build keeps its
    `log_tail` without the lines meant for operators ([`backends.slurm.member_build_log`]),
    so a failing `uv sync` still shows the caller its output.
    """
    if operator_side_build_failure(status.error_message):
        status.error_message = operator_side_build_message(status.execution_id)
    if not status.HasField("environment_build"):
        return status
    build = status.environment_build
    if operator_side_build_failure(build.failure_reason):
        build.failure_reason = operator_side_build_message(status.execution_id)
        build.ClearField("log_tail")
    else:
        build.log_tail = member_build_log(build.log_tail) or ""
    return status


def _nobody() -> bool:
    return False


def caller_texts(
    status: execution_pb2.ExecutionStatus,
    attempt: Attempt,
    execution_kind: str,
    operator: Callable[[], bool] = _nobody,
) -> execution_pb2.ExecutionStatus:
    """
    `status`, which has the recorded texts of `attempt` and its build, with the texts its
    caller sees. Every reader of an attempt goes through here: `GetExecution`,
    `ListExecutions`, `CancelExecution`, the reply to a submission and the Console.

    The error message is that of its kind ([`error_texts.stored_text`]), and what is meant
    for operators in a build goes ([`detached.withhold_operator_detail`], #427). Where that
    changes something, `operator` is asked whether the caller is a Platform administrator
    who may read the run's output. Only they keep the recorded texts, on the run's page in
    the Console and in `GetExecution`.
    """
    shown = execution_pb2.ExecutionStatus()
    shown.CopyFrom(status)
    if not operator_side_build_failure(status.error_message):
        shown.error_message = stored_text(attempt, execution_kind)
    if shown.HasField("environment_build"):
        shown.environment_build.failure_reason = (
            build_reason(shown.environment_build.failure_reason) or ""
        )
    withhold_operator_detail(shown)
    return status if shown != status and operator() else shown


def execution_summary(
    listed: ListedExecution,
    *,
    owners_visible: bool,
    output: bool,
    download: PackageDownload | None = None,
) -> execution_pb2.ExecutionSummary:
    """
    One `ListExecutions` row: the recorded state (no Slurm query and no exit
    code), its stage, owner, kind and requested shape.

    Args:
        listed ([`db.ListedExecution`]): The execution and its latest attempt.
        owners_visible (`bool`): Whether the caller may see who owns it: a User
            whose session may also list the Project's members (`member.list`), or a
            service principal, which lists only its own. Otherwise every owner
            field is empty. A User owner is named only while still a member and not
            deleted ([`db.ListedExecution`]).
        output (`bool`): Whether the caller may read this run's output;
            otherwise its status is shown without it ([`detached.withhold_output`]).
        download ([`db.packages.PackageDownload`], *optional*): As for
            [`detached.execution_status`].

    `matched_attempt` ([`db.ListedExecution`]) is the attempt that matched a
    searched job ID; 0 in a listing that searched none.
    """
    execution, attempt = listed.execution, listed.attempt
    options = execution.requested_options
    member = execution.owner_user_id if owners_visible and listed.owner_member else None
    status = execution_status(execution, attempt, "recorded", download=download)
    kind = "user" if execution.owner_user_id is not None else "service"
    return execution_pb2.ExecutionSummary(
        status=status if output else withhold_output(status),
        stage=status.stage,
        owner_kind=kind if owners_visible else "",
        owner_user_id=str(member or ""),
        owner_name=(listed.owner_name or "") if member is not None else "",
        kind=execution.kind,
        gpu=options.get("gpu", 0),
        nodes=options.get("nodes", 0),
        matched_attempt=listed.matched_attempt,
    )


def _timestamp(value: datetime | None) -> str:
    return value.isoformat() if value is not None else ""


def remote_outcome(attempt: Attempt | None) -> str:
    """
    `returned` or `raised` as the attempt's records show the worker's outcome
    record, or `""` when they do not: not final yet, failed outside the function,
    or a success of a legacy worker (protocol 1 or unpinned), which wrote no record.
    """
    if attempt is None:
        return ""
    if attempt.status == "failed" and attempt.error_kind == REMOTE_APPLICATION_ERROR:
        return RAISED
    if (
        attempt.status == "succeeded"
        and attempt.worker_protocol is not None
        and attempt.worker_protocol >= WORKER_PROTOCOL
    ):
        return RETURNED
    return ""


def execution_status(
    execution: Execution,
    attempt: Attempt | None,
    evidence: str,
    exit_code: tuple[int, int] | None = None,
    accounting: AttemptAccounting | None = None,
    build: EnvironmentBuild | None = None,
    observation: SlurmObservation | None = None,
    download: PackageDownload | None = None,
    operator: Callable[[], bool] = _nobody,
) -> execution_pb2.ExecutionStatus:
    """
    The client's view of an execution and its latest attempt. See the module table.
    It never has a `rebuild_notice`, which depends on who asks
    ([`package_status.rebuild_notice`]).

    Args:
        execution ([`db.executions.Execution`]): The execution.
        attempt ([`db.executions.Attempt`] or `None`): Its latest attempt.
        evidence (`str`): One of [`detached.EVIDENCE`].
        exit_code (`tuple[int, int]`, *optional*): The job's `(exit status,
            signal)` as Slurm accounting reported it for the final attempt (see
            [`backends.slurm.parse_exit_code`]); `None` leaves it unknown.
        accounting ([`db.accounting.AttemptAccounting`], *optional*): The latest
            attempt's stored Slurm accounting; its account and HPC user are never
            part of the reply.
        build ([`db.executions.EnvironmentBuild`], *optional*): The latest
            attempt's environment build, when one is recorded.
        observation ([`db.SlurmObservation`], *optional*): What Slurm last
            reported about the latest attempt's allocation; its account name is never
            part of the reply, only whether it matches.
        download ([`db.packages.PackageDownload`], *optional*): The package download the
            latest attempt waits for now ([`package_status.active_downloads`]).
        operator (`Callable[[], bool]`, *optional*): Whether the caller keeps the recorded
            error texts ([`detached.caller_texts`]). Unset, nobody does.
    """
    if evidence not in EVIDENCE:
        raise ValueError(f"Unknown evidence {evidence!r}")
    if attempt is None:
        abandoned = execution.status == "failed" and execution.error_kind == ADMISSION_ABANDONED
        state = (
            "CANCELLED"
            if execution.status == "cancelled"
            else "FAILED"
            if abandoned
            else "PREPARING"
        )
        return execution_pb2.ExecutionStatus(
            execution_id=execution.execution_id,
            state=state,
            acknowledgement="ACCEPTED",
            error_kind=ADMISSION_ABANDONED if abandoned else "",
            error_message=_ADMISSION_ABANDONED_MESSAGE if abandoned else "",
            evidence=evidence,
            terminal=state in TERMINAL_STATES,
            created_at=_timestamp(execution.created_at),
            updated_at=_timestamp(execution.updated_at),
        )
    state = _STATE_OF_ATTEMPT[attempt.status]
    if attempt.slurm_job_id is not None:
        acknowledgement = "CONFIRMED"
    elif attempt.status == "unknown":
        acknowledgement = "UNKNOWN"
    else:
        acknowledgement = "ACCEPTED"
    stage = preparation_stage(execution.kind, attempt, download)
    status = execution_pb2.ExecutionStatus(
        execution_id=execution.execution_id,
        state=state,
        acknowledgement=acknowledgement,
        attempt=attempt.attempt_number,
        slurm_job_id=attempt.slurm_job_id or 0,
        slurm_state=attempt.slurm_state or "",
        platform=attempt.endpoint.platform_slug,
        error_kind=attempt.error_kind or "",
        error_message=attempt.error_message or "",
        cancel_requested=attempt.cancel_requested_at is not None,
        evidence=evidence,
        terminal=attempt.status in FINAL_ATTEMPT_STATUSES,
        created_at=_timestamp(execution.created_at),
        updated_at=_timestamp(attempt.updated_at),
        exit_code_known=exit_code is not None,
        exit_code=exit_code[0] if exit_code is not None else 0,
        exit_signal=exit_code[1] if exit_code is not None else 0,
        outcome=remote_outcome(attempt),
        python_version=attempt.call.python_version or "",
        function=(
            execution_pb2.FunctionName(
                module=attempt.call.function_module, qualname=attempt.call.function_name
            )
            if attempt.call.function_name is not None
            else None
        ),
        runtime_digest=attempt.runtime_digest or "",
        accounting=accounting_message(accounting) if accounting is not None else None,
        stage=stage,
        environment_build=environment_build_message(build) if build is not None else None,
        observed_gpu_type=(accounting.observed_gpu_type or "") if accounting is not None else "",
        observed_slurm=(
            observed_slurm_message(attempt, observation)
            if observation is not None and observation.attempt_id == attempt.id
            else None
        ),
        placement=placement_message(attempt),
        interconnect=interconnect_message(attempt),
        package_download=(
            download_message(download)
            if download is not None and stage == "downloading_packages"
            else None
        ),
    )
    return caller_texts(status, attempt, execution.kind, operator)


def _optional_int(target: Any, name: str, value: Any) -> None:
    if type(value) is int:
        setattr(target, name, value)


def interconnect_message(attempt: Attempt) -> execution_pb2.ExecutionInterconnect | None:
    """
    An attempt's validated interconnect preflight report (migration 0056), as
    `ExecutionStatus.interconnect`; `None` when the attempt has none or its stored
    record is malformed.
    """
    raw_report = attempt.interconnect
    if not isinstance(raw_report, dict):
        return None
    try:
        # A stored report with a malformed structural value stays out of APIs and
        # the wire, as before; text values are sanitized by normalize_stored_report.
        raw_nodes = raw_report.get("nodes")
        if isinstance(raw_nodes, list):
            for raw_node in raw_nodes:
                if (
                    isinstance(raw_node, dict)
                    and "node" in raw_node
                    and (
                        type(raw_node["node"]) is not int
                        or not 0 <= raw_node["node"] < interconnect.MAX_NODES
                    )
                ):
                    raise ValueError("malformed node number")
        raw_node_count = raw_report.get("node_count")
        if raw_node_count is not None and type(raw_node_count) is not int:
            raise ValueError("malformed node_count")
        report = interconnect.normalize_stored_report(raw_report)
        nodes = []
        for node in report.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            gpu_in = node.get("gpu") if isinstance(node.get("gpu"), dict) else {}
            gpu = execution_pb2.ExecutionInterconnectGpu(
                driver=str(gpu_in.get("driver") or ""),
                cuda=str(gpu_in.get("cuda") or ""),
                visible=[str(v) for v in gpu_in.get("visible") or []],
                models=[str(v) for v in gpu_in.get("models") or []],
                names=[str(v) for v in gpu_in.get("names") or []],
            )
            _optional_int(gpu, "requested", gpu_in.get("requested"))
            _optional_int(gpu, "expected", gpu_in.get("expected"))
            _optional_int(gpu, "count", gpu_in.get("count"))
            ecc_in = node.get("ecc") if isinstance(node.get("ecc"), dict) else {}
            ecc = execution_pb2.ExecutionInterconnectEcc(readable=ecc_in.get("readable") is True)
            if ecc.readable:
                _optional_int(ecc, "uncorrected", ecc_in.get("uncorrected"))
                _optional_int(ecc, "corrected", ecc_in.get("corrected"))
            xid_in = node.get("xid") if isinstance(node.get("xid"), dict) else {}
            xid = execution_pb2.ExecutionInterconnectXid(
                readable=xid_in.get("readable") is True,
                codes=[code for code in xid_in.get("codes") or [] if type(code) is int]
                if xid_in.get("readable") is True
                else [],
            )
            if xid.readable:
                _optional_int(xid, "errors", xid_in.get("errors"))
            nvlink_in = node.get("nvlink") if isinstance(node.get("nvlink"), dict) else {}
            nvlink = execution_pb2.ExecutionInterconnectNvlink(
                readable=nvlink_in.get("readable") is True,
            )
            if nvlink.readable:
                _optional_int(nvlink, "links", nvlink_in.get("links"))
                _optional_int(nvlink, "active", nvlink_in.get("active"))
            peermem_in = node.get("peermem") if isinstance(node.get("peermem"), dict) else {}
            peermem = execution_pb2.ExecutionInterconnectPeermem(
                readable=peermem_in.get("readable") is True
            )
            if peermem.readable and isinstance(peermem_in.get("loaded"), bool):
                peermem.loaded = peermem_in["loaded"]
            env_in = node.get("nccl_env")
            if isinstance(env_in, Mapping):
                nccl_env = sorted(str(name) for name in env_in)
            elif isinstance(env_in, list):
                nccl_env = [str(name) for name in env_in if isinstance(name, str)]
            else:
                nccl_env = []
            node_message = execution_pb2.ExecutionInterconnectNode(
                node=int(node.get("node") or 0),
                status=str(node.get("status") or ""),
                reason=str(node.get("reason") or ""),
                reason_code=str(node.get("reason_code") or ""),
                started_at=str(node.get("started_at") or ""),
                finished_at=str(node.get("finished_at") or ""),
                devices=[str(v) for v in node.get("devices") or []],
                hcas=[
                    execution_pb2.ExecutionInterconnectHca(
                        name=str(hca.get("name") or ""),
                        ports=[
                            execution_pb2.ExecutionInterconnectPort(
                                port=str(port.get("port") or ""),
                                state=str(port.get("state") or ""),
                                link_layer=str(port.get("link_layer") or ""),
                                rate=str(port.get("rate") or ""),
                            )
                            for port in hca.get("ports") or []
                            if isinstance(port, dict)
                        ],
                    )
                    for hca in node.get("hcas") or []
                    if isinstance(hca, dict)
                ],
                verbs_loaded=(
                    isinstance(node.get("verbs"), dict) and node["verbs"].get("loaded") is True
                ),
                verbs_devices=[
                    str(v)
                    for v in (
                        node["verbs"].get("devices") or []
                        if isinstance(node.get("verbs"), dict)
                        else []
                    )
                ],
                gpu=gpu,
                ecc=ecc,
                xid=xid,
                nvlink=nvlink,
                peermem=peermem,
                checks={
                    str(k): str(v)
                    for k, v in (
                        node.get("checks").items() if isinstance(node.get("checks"), dict) else ()
                    )
                    if isinstance(v, str)
                },
                nccl_env=nccl_env,
                libraries=[
                    execution_pb2.ExecutionInterconnectLibrary(
                        name=str(name),
                        loaded=isinstance(entry, dict) and entry.get("loaded") is True,
                        version=str(entry.get("version") or "") if isinstance(entry, dict) else "",
                        providers=[
                            str(p)
                            for p in (
                                entry.get("providers") or [] if isinstance(entry, dict) else []
                            )
                        ],
                    )
                    for name, entry in (
                        node.get("libraries").items()
                        if isinstance(node.get("libraries"), dict)
                        else ()
                    )
                ],
            )
            _optional_int(node_message, "node_gpus", node.get("node_gpus"))
            nodes.append(node_message)
        message = execution_pb2.ExecutionInterconnect(
            status=str(report.get("status") or ""),
            reason=str(report.get("reason") or ""),
            reason_code=str(report.get("reason_code") or ""),
            mode=str(report.get("mode") or ""),
            node_count=int(report.get("node_count") or 0),
            recorded_at=str(report.get("recorded_at") or ""),
            started_at=str(report.get("started_at") or ""),
            finished_at=str(report.get("finished_at") or ""),
            platform_id=str(report.get("platform_id") or ""),
            slurm_job_id=str(report.get("slurm_job_id") or ""),
            image_sha256=str(report.get("image_sha256") or ""),
            nodes=nodes,
            dropped_values=int(report.get("dropped_values") or 0),
        )
        return message
    except AttributeError, KeyError, TypeError, ValueError:
        logger.warning("Malformed interconnect report attempt_id=%s", attempt.id)
        return None


_HIDDEN_EXCLUSIONS = frozenset({"not_allowlisted", "not_entitled"})
"""Exclusions never shown to the caller: they would name partitions the operator did
not approve or the Project may not use."""


def placement_message(attempt: Attempt) -> execution_pb2.PartitionPlacement | None:
    """
    The automatic placement an attempt recorded (`partition_placement`, see
    [`partition_discovery.PlacementDecision.record`]), as
    `ExecutionStatus.placement`; `None` for fixed placement or a malformed record.
    """
    option = attempt.options.get("partition_placement")
    record = option.value if option is not None else None
    if not isinstance(record, dict):
        return None
    try:
        observation = record.get("observation") or {}
        inventory = record.get("inventory") or {}
        return execution_pb2.PartitionPlacement(
            mode=str(record.get("mode") or ""),
            candidates=[str(p) for p in record.get("candidates") or ()],
            submitted_partitions=[str(p) for p in record.get("submitted_partitions") or ()],
            gpu_type=str(record.get("gpu_type") or ""),
            gpu_type_origin=str(record.get("gpu_type_origin") or ""),
            observation_source=str(observation.get("source") or ""),
            observed_at=str(observation.get("observed_at") or ""),
            inventory_version=int(inventory.get("version") or 0),
            exclusions=[
                execution_pb2.PlacementExclusion(
                    partition=str(e["partition"]), reason=str(e["reason"])
                )
                for e in record.get("exclusions") or ()
                if isinstance(e, dict) and e.get("reason") not in _HIDDEN_EXCLUSIONS
            ],
        )
    except AttributeError, KeyError, TypeError, ValueError:
        logger.warning("Malformed placement record attempt_id=%s", attempt.id)
        return None


def observed_slurm_message(
    attempt: Attempt, observation: SlurmObservation
) -> execution_pb2.ObservedSlurm:
    """
    What Slurm reported about an attempt's allocation, compared with what was
    submitted: the recorded partition, QoS (`sbatch.qos`, else none asked for) and
    account. A value Slurm did not report is never a mismatch. The account is
    compared, never named.
    """
    mismatches = []
    partition = attempt.options.get("partition")
    if (
        observation.partition is not None
        and partition is not None
        and observation.partition not in str(partition.value).split(",")
    ):
        mismatches.append("partition")
    qos = attempt.options.get("sbatch.qos")
    if observation.qos is not None and qos is not None and observation.qos != qos.value:
        mismatches.append("qos")
    account_matches = None
    if observation.account is not None and attempt.slurm_account is not None:
        account_matches = observation.account.lower() == attempt.slurm_account.lower()
        if not account_matches:
            mismatches.append("account")
    return execution_pb2.ObservedSlurm(
        source=observation.source,
        observed_at=_timestamp(observation.observed_at),
        partition=observation.partition or "",
        qos=observation.qos or "",
        node_list=observation.node_list or "",
        account_matches=account_matches,
        mismatches=mismatches,
    )


def environment_build_message(build: EnvironmentBuild) -> execution_pb2.EnvironmentBuild:
    """An attempt's recorded environment build, as `ExecutionStatus.environment_build`."""
    return execution_pb2.EnvironmentBuild(
        source=build.source,
        state=build.state,
        slurm_job_id=build.slurm_job_id or 0,
        environment_id=build.environment_id,
        queued_at=_timestamp(build.queued_at),
        started_at=_timestamp(build.started_at),
        finished_at=_timestamp(build.finished_at),
        failure_reason=build.failure_reason or "",
        log_tail=build.log_tail or "",
    )


def accounting_message(accounting: AttemptAccounting) -> execution_pb2.AttemptAccounting:
    """
    The `GetExecution` view of stored accounting: what Slurm reported about the
    job's time and resources. The raw record, which names the Slurm account and
    the HPC user, is never included.
    """
    return execution_pb2.AttemptAccounting(
        status=accounting.status,
        slurm_state=accounting.slurm_state or "",
        exit_code=accounting.exit_code or "",
        submit_time=_timestamp(accounting.submit_time),
        start_time=_timestamp(accounting.start_time),
        end_time=_timestamp(accounting.end_time),
        queue_wait_seconds=accounting.queue_wait_seconds,
        elapsed_seconds=accounting.elapsed_seconds,
        alloc_tres=accounting.alloc_tres or "",
        alloc_cpus=accounting.alloc_cpus,
        alloc_memory_mb=accounting.alloc_memory_mb,
        alloc_gpus=accounting.alloc_gpus,
        gpu_type=accounting.gpu_type or "",
        node_list=accounting.node_list or "",
        total_cpu_seconds=accounting.total_cpu_seconds,
        max_rss_bytes=accounting.max_rss_bytes,
    )


def stored_accounting(
    admission: RegistryAdmission, attempt: Attempt | None
) -> AttemptAccounting | None:
    """An attempt's stored Slurm accounting, or `None` when it was never queued."""
    if attempt is None or attempt.slurm_job_id is None:
        return None
    return AccountingQueue(admission.registry.database).get(attempt.id)


def latest_attempt(admission: RegistryAdmission, record: Mapping[str, Any]):
    """
    The execution of an authorized `record` ([`db.ExecutionRegistry.execution_owner`])
    and its latest attempt (or `None`), read within the record's Project.
    """
    project_id = record["project_id"]
    execution_id = record["execution_id"]
    execution = admission.registry.get(execution_id, project_id=project_id)
    attempts = admission.registry.attempts(execution_id, project_id=project_id)
    return execution, (attempts[-1] if attempts else None)


def observed_status(
    admission: RegistryAdmission,
    record: Mapping[str, Any],
    *,
    exit_code: bool = True,
    operator: Callable[[], bool] = _nobody,
) -> execution_pb2.ExecutionStatus:
    """
    An authorized execution's state, refreshed from Slurm through the Controller's
    own channel when its latest attempt has a live job the Controller may operate:
    what `GetExecution` answers, and the Console's execution page shows.

    Missing evidence never settles anything: a failed query, or a job Slurm no
    longer reports, leaves the recorded state with `evidence` `unavailable`. With
    `exit_code`, a final job's exit code is read from accounting too.

    Args:
        admission ([`admission.RegistryAdmission`]): The Controller's admission.
        record (`Mapping`): The execution's record, already authorized.
        exit_code (`bool`, *optional*): Also read a final job's exit code.
        operator (`Callable[[], bool]`, *optional*): As for [`detached.execution_status`].

    Raises:
        [`errors.DatabaseUnavailableError`]: If the registry cannot be read.
    """
    execution, attempt = latest_attempt(admission, record)
    evidence = "recorded"
    if (
        attempt is not None
        and attempt.status in ("submitted", "running")
        and attempt.slurm_job_id is not None
    ):
        refusal = admission.operable(attempt)
        if refusal is not None:
            evidence = refusal
        else:
            try:
                info = admission.backend.job_info(attempt.slurm_job_id)
            except InfrastructureError as exc:
                logger.warning(
                    "Execution status not refreshed execution_id=%s job_id=%s kind=%s",
                    attempt.execution_id,
                    attempt.slurm_job_id,
                    exc.kind,
                )
                evidence = "unavailable"
            else:
                state = info.state
                # The same squeue answer: where Slurm put the job, as it says.
                admission.observe_allocation(attempt.id, info)
                base = state.split()[0] if state else ""
                # A job Slurm no longer reports is not evidence of anything.
                evidence = "unavailable" if base in ("", "UNKNOWN") else "current"
                admission.observe(
                    {
                        "attempt_id": attempt.id,
                        "execution_id": attempt.execution_id,
                        "kind": execution.kind if execution else None,
                        "status": attempt.status,
                    },
                    state,
                )
                execution, attempt = latest_attempt(admission, record)
    elif attempt is not None and attempt.status == "unknown":
        evidence = admission.operable(attempt) or "recorded"
    assert execution is not None
    accounting = stored_accounting(admission, attempt)
    downloads = active_downloads(
        admission, [attempt] if attempt is not None else [], project_id=record["project_id"]
    )
    return execution_status(
        execution,
        attempt,
        evidence,
        final_exit_code(admission, attempt, accounting) if exit_code else None,
        accounting,
        admission.registry.environment_build(attempt.id) if attempt is not None else None,
        admission.registry.slurm_observation(attempt.id) if attempt is not None else None,
        downloads.get(attempt.id) if attempt is not None else None,
        operator,
    )


def final_exit_code(
    admission: RegistryAdmission,
    attempt: Attempt | None,
    accounting: AttemptAccounting | None = None,
) -> tuple[int, int] | None:
    """
    A final attempt's `(exit status, signal)` from Slurm accounting; `None` when it
    is not final, has no job, may not be operated here, or accounting does not
    report a final state with a well-formed `ExitCode`. Never fails the status it
    is part of.

    Only for an attempt the Controller may operate. A queued attempt (#263) is
    answered from the collector's stored record alone, and is unknown while that
    is pending or unavailable, so status polls never add `sacct` calls. Only an
    attempt that ended before the queue existed is asked now, through the
    Controller's own channel.
    """
    if (
        attempt is None
        or attempt.status not in ("succeeded", "failed", "cancelled")
        or attempt.slurm_job_id is None
    ):
        return None
    # The same boundary as a query: the stored record exists only for attempts the
    # Controller may operate, and is read only for them.
    if admission.operable(attempt) is not None:
        return None
    if accounting is not None:
        # Queued: only the collector asks Slurm, in its bounded batches. While the
        # record is pending, or after it is unavailable, the exit code is unknown;
        # polling never adds a query of its own.
        return parse_exit_code(accounting.exit_code) if accounting.status == "recorded" else None
    # Never queued: an attempt that ended before migration 0031. Asked now, as
    # before #263, within the caller's per-User RPC budget.
    try:
        record = admission.backend.accounting(attempt.slurm_job_id)
    except InfrastructureError as exc:
        logger.warning(
            "Exit code not read execution_id=%s job_id=%s kind=%s",
            attempt.execution_id,
            attempt.slurm_job_id,
            exc.kind,
        )
        return None
    if record is None or record.state.split()[0] not in FINAL_JOB_STATES:
        return None
    return parse_exit_code(record.exit_code)


class DetachedRunner:
    """
    Runs the staging and `sbatch` of accepted detached executions on its own
    threads, at most `capacity` at once (the Controller uses
    `controller.DETACHED_PREPARATIONS`; there is no environment variable).

    A slot is taken with [`detached.DetachedRunner.reserve`] before admission, so
    an execution is accepted only when a thread is free to prepare it right away:
    nothing waits in a queue, where restart recovery could mistake it for an
    interrupted one. A full runner refuses the submission before anything is
    registered.

    Threads are daemons: a Controller that stops leaves an accepted execution
    `submitting`, and restart recovery settles it from its durable fence (a known
    failure when no `sbatch` was issued, `unknown` otherwise). It is never
    resubmitted.
    """

    def __init__(self, capacity: int):
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self.capacity = capacity
        self._slots = threading.BoundedSemaphore(capacity)
        self._pool = futures.ThreadPoolExecutor(
            max_workers=capacity, thread_name_prefix="nest-detached"
        )
        self._lock = threading.Lock()
        self._running: set[futures.Future] = set()

    def reserve(self) -> bool:
        """Takes a slot without waiting; `False` when every slot is busy."""
        return self._slots.acquire(blocking=False)

    def release(self) -> None:
        """Returns a slot taken by [`detached.DetachedRunner.reserve`] that was not run."""
        self._slots.release()

    def run(self, task: Callable[[], None]) -> None:
        """
        Runs `task` on a runner thread with the slot already reserved, releasing the
        slot when it ends. A `task` must record its own outcome; an exception it
        raises is logged and never escapes.

        Raises:
            `RuntimeError`: If the runner is shut down; the slot is then still the
                caller's to release.
        """
        future = self._pool.submit(self._call, task)
        with self._lock:
            self._running.add(future)
        future.add_done_callback(self._done)

    def _call(self, task: Callable[[], None]) -> None:
        try:
            task()
        except BaseException:
            logger.exception("Detached preparation failed unexpectedly")
        finally:
            self._slots.release()

    def _done(self, future: futures.Future) -> None:
        with self._lock:
            self._running.discard(future)

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Waits until no task runs; for orderly shutdown and tests."""
        with self._lock:
            pending = set(self._running)
        _, not_done = futures.wait(pending, timeout=timeout)
        return not not_done

    def shutdown(self, wait: bool = False) -> None:
        self._pool.shutdown(wait=wait, cancel_futures=False)
