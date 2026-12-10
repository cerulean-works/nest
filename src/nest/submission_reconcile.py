"""
Automatic reconciliation of `submission_unknown` attempts from Slurm accounting.

An attempt is `unknown` with error kind `submission_unknown` when its `sbatch` may
have run but no Slurm job ID came back (the SSH call timed out or dropped). Nest
never resubmits it. [`submission_reconcile.SubmissionReconciler`] settles such an
attempt from cluster evidence, read-only (one bounded `sacct` search per attempt;
nothing is submitted, changed or cancelled on the cluster):

- **Exactly one job matches** an identifier only Nest puts on the submission: it
  is recorded as the attempt's Slurm job ([`db.ExecutionRegistry.reconcile`] with
  `slurm_job_id`), and the usual status observation settles it from there.
- **No job mentions the execution** after a grace period past the attempt's
  `sbatch_started_at`, and accounting provably covers that period: the attempt is
  recorded not submitted ([`db.ExecutionRegistry.reconcile`] with
  `not_submitted`), so the execution may be retried.
- **Anything else** (several candidates, a job that mentions the execution but is
  not a strict match, `sacct` unavailable, coverage not proven, grace not over)
  leaves the attempt `unknown` and logs why. An operator can always settle it
  with `nest-db execution reconcile`, which stays the override.

A strict match is a job of the attempt's UNIX user and Slurm account, submitted
inside the search window, whose `SubmitLine` (the `sbatch` command line, which a
batch script cannot write) carries either

- the option `--comment=nest-attempt:<execution ID>:<attempt number>` (see
  [`backends.slurm.submission_tag`]), which Controllers put on every attempt's
  `sbatch` from #314 on, or
- for a worker execution submitted earlier: the worker script `worker.sbatch`
  followed by the execution ID, and, for a worker of protocol 2 or later, the
  attempt number in its place among the worker's arguments.

A job already recorded for another attempt is never a candidate. Any other job
whose accounting line contains the execution ID counts against both outcomes, so
a parsing miss can never turn a real job into "not submitted". A batch attempt
(`SubmitJob`) is only ever matched positively: an older batch submission carries
no Nest identifier, so its absence proves nothing.

Every change goes through the registry's `unknown`-only transition under a row
lock, so a concurrent operator reconciliation or another Controller replica wins
or loses cleanly; only the change that happened is audited (`execution.reconciled`
with `via: automatic`), and the evidence is also kept as the attempt's
`error_message`.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from ._logging import get_logger
from .audit import AuditLog
from .backends.slurm import SlurmSubmissionRecord, submission_tag
from .config import DEFAULT_SUBMISSION_RECONCILE_GRACE, MIN_SUBMISSION_RECONCILE_GRACE
from .db.connection import DatabaseError
from .db.executions import Attempt, ExecutionRegistry, ExecutionRegistryError
from .errors import InfrastructureError
from .outcome import WORKER_PROTOCOL

if TYPE_CHECKING:
    from .backends.slurm import SlurmBackend

__all__ = [
    "DEFAULT_GRACE",
    "MIN_GRACE",
    "Decision",
    "SubmissionReconciler",
    "decide",
]

logger = get_logger(__name__)

DEFAULT_GRACE = timedelta(seconds=DEFAULT_SUBMISSION_RECONCILE_GRACE)
"""How long after `sbatch_started_at` no matching job may mean "not submitted"."""
MIN_GRACE = timedelta(seconds=MIN_SUBMISSION_RECONCILE_GRACE)
"""The shortest grace configuration accepts (`NEST_SUBMISSION_RECONCILE_GRACE`)."""
CLOCK_SKEW = timedelta(minutes=5)
"""Allowed difference between the database's and the cluster's clocks."""
MAX_WINDOW = timedelta(hours=6)
"""The longest window searched after `sbatch_started_at`."""

_WORKER_SCRIPT = "worker.sbatch"
_ENVIRONMENT_ID = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Decision:
    """
    What the Slurm evidence shows about one `unknown` attempt.

    Attributes:
        outcome (`str`): `submitted` (one job matched), `not_submitted`, or
            `unknown` (left as it is).
        reason (`str`): Why, as a short code such as `single_match`,
            `multiple_matches` or `coverage_unproven`.
        job ([`backends.slurm.SlurmSubmissionRecord`], *optional*): The matched
            job, for `submitted`.
        matched_by (`str`, *optional*): `comment` or `arguments`, for `submitted`.
        candidates (`tuple[int, ...]`): Job IDs that matched or mentioned the
            execution, for the log.
        start, end (`datetime`, *optional*): The search window.
        covered_through (`datetime`, *optional*): The latest `Submit` time seen,
            which proves accounting had recorded jobs up to then.
    """

    outcome: str
    reason: str
    job: SlurmSubmissionRecord | None = None
    matched_by: str | None = None
    candidates: tuple[int, ...] = ()
    start: datetime | None = None
    end: datetime | None = None
    covered_through: datetime | None = None


def search_window(attempt: Attempt, now: datetime) -> tuple[datetime, datetime] | None:
    """The `sacct` window for an attempt, or `None` before its `sbatch` started."""
    started = attempt.sbatch_started_at
    if started is None:
        return None
    start = started - CLOCK_SKEW
    end = min(now, started + MAX_WINDOW)
    return (start, end) if start < end else None


def _split_submit_line(line: str) -> tuple[list[str], str, list[str]] | None:
    """`(options, script, arguments)` of an `sbatch` command line, or `None`."""
    words = line.split()
    if not words or words[0].rsplit("/", 1)[-1] != "sbatch":
        return None
    index = 1
    while index < len(words) and words[index].startswith("-"):
        index += 1
    if index >= len(words):
        return None
    return words[1:index], words[index], words[index + 1 :]


def _worker_arguments_match(attempt: Attempt, arguments: list[str]) -> bool:
    """Whether a worker's arguments name this attempt (see `submit_payload`)."""
    if not arguments or arguments[0] != attempt.execution_id:
        return False
    if attempt.worker_protocol is None or attempt.worker_protocol < WORKER_PROTOCOL:
        # Its attempts share one directory and the worker gets no attempt number.
        return True
    # Execution ID, [environment ID], workdir, request ID, log level, GPUs, attempt.
    # Empty words vanish from SubmitLine, so only the environment ID may be absent.
    index = 2 if len(arguments) > 1 and _ENVIRONMENT_ID.fullmatch(arguments[1]) else 1
    position = index + 4
    return len(arguments) > position and arguments[position] == str(attempt.attempt_number)


def request_id(attempt: Attempt, record: SlurmSubmissionRecord) -> str | None:
    """The request ID among a legacy worker submission's arguments, for the audit."""
    parts = _split_submit_line(record.submit_line or "")
    if parts is None or parts[1].rsplit("/", 1)[-1] != _WORKER_SCRIPT:
        return None
    arguments = parts[2]
    if not arguments or arguments[0] != attempt.execution_id:
        return None
    index = 2 if len(arguments) > 1 and _ENVIRONMENT_ID.fullmatch(arguments[1]) else 1
    return arguments[index + 1] if len(arguments) > index + 1 else None


def strict_match(attempt: Attempt, kind: str, record: SlurmSubmissionRecord) -> str | None:
    """
    How `record` is the job of `attempt`'s `sbatch`: `comment`, `arguments`, or
    `None` when it is not a strict match. The window is checked by `decide`.
    """
    if record.user != attempt.principal.unix_user:
        return None
    if attempt.slurm_account is not None and record.account != attempt.slurm_account:
        return None
    parts = _split_submit_line(record.submit_line or "")
    if parts is None:
        return None
    options, script, arguments = parts
    tag = submission_tag(attempt.execution_id, attempt.attempt_number)
    if f"--comment={tag}" in options:
        return "comment"
    if (
        kind == "execution"
        and script.rsplit("/", 1)[-1] == _WORKER_SCRIPT
        and _worker_arguments_match(attempt, arguments)
    ):
        return "arguments"
    return None


def decide(
    attempt: Attempt,
    kind: str,
    records: Iterable[SlurmSubmissionRecord],
    *,
    now: datetime,
    grace: timedelta,
    owned: Iterable[int] = (),
) -> Decision:
    """
    Decides an `unknown` attempt's outcome from one `sacct` search.

    Args:
        attempt ([`db.executions.Attempt`]): The attempt, `unknown` with error kind
            `submission_unknown`.
        kind (`str`): Its execution's kind, `execution` or `batch`.
        records: What [`backends.slurm.SlurmBackend.submission_records`] returned
            for the attempt's UNIX user over [`submission_reconcile.search_window`].
        now (`datetime`): The current time.
        grace (`timedelta`): How long after `sbatch_started_at` a missing job may
            mean the `sbatch` never reached Slurm.
        owned: Job IDs among `records` already recorded for another attempt.

    Returns:
        [`submission_reconcile.Decision`]
    """
    window = search_window(attempt, now)
    if window is None:
        return Decision("unknown", "no_sbatch_started_at")
    start, end = window
    every = list(records)
    taken = set(owned)
    records = [record for record in every if record.job_id not in taken]
    strict = []
    for record in records:
        submitted = record.submit_time
        if submitted is None or not start <= submitted <= end:
            continue
        how = strict_match(attempt, kind, record)
        if how is not None:
            strict.append((record, how))
    # Any other mention of the execution ID: a job a strict match missed.
    mentions = [record for record in records if attempt.execution_id in record.raw]
    candidates = tuple(
        sorted({record.job_id for record in mentions} | {r.job_id for r, _ in strict})
    )
    seen = [r.submit_time for r in every if r.submit_time is not None and r.submit_time <= end]
    covered = max(seen) if seen else None
    base = Decision(
        "unknown", "", candidates=candidates, start=start, end=end, covered_through=covered
    )
    if len(strict) == 1 and {r.job_id for r in mentions} <= {strict[0][0].job_id}:
        record, how = strict[0]
        return replace(base, outcome="submitted", reason="single_match", job=record, matched_by=how)
    if len(strict) > 1:
        return replace(base, reason="multiple_matches")
    if candidates:
        return replace(base, reason="unconfirmed_mention")
    if kind != "execution":
        # An older batch submission carries no Nest identifier at all.
        return replace(base, reason="batch_without_match")
    assert attempt.sbatch_started_at is not None
    deadline = attempt.sbatch_started_at + grace
    if now < deadline + CLOCK_SKEW:
        return replace(base, reason="grace_pending")
    if any(record.submit_line is None for record in every):
        # Accounting that does not keep every command line cannot show a mention.
        return replace(base, reason="submit_line_missing")
    # Slurm sends job records to accounting in order: a later job recorded
    # proves that every job submitted before the deadline is recorded too.
    if covered is None or covered < deadline + CLOCK_SKEW:
        return replace(base, reason="coverage_unproven")
    return replace(base, outcome="not_submitted", reason="no_match")


def _stamp(value: datetime | None) -> str | None:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if value else None


class SubmissionReconciler:
    """
    Settles the served Platform's `submission_unknown` attempts from Slurm
    accounting; see the module documentation. Run by
    [`admission.RecoverySweeper`] after each recovery sweep.

    Args:
        registry ([`db.ExecutionRegistry`]): The Execution Registry.
        backend ([`backends.slurm.SlurmBackend`]): The served Platform's backend,
            used only for [`backends.slurm.SlurmBackend.submission_records`].
        audit ([`audit.AuditLog`]): Where reconciliations are recorded.
        platform_id (`UUID`): The served Platform; only its attempts are touched.
        grace (`timedelta`, *optional*): See [`submission_reconcile.decide`].
        batch (`int`, *optional*): Most attempts queried per run, oldest first.
        retry_after (`float`, *optional*): Seconds before an attempt left
            `unknown` is queried again, so an unsettled one costs at most one
            `sacct` call per interval.
    """

    def __init__(
        self,
        registry: ExecutionRegistry,
        backend: SlurmBackend,
        audit: AuditLog,
        platform_id: UUID,
        *,
        grace: timedelta = DEFAULT_GRACE,
        batch: int = 5,
        retry_after: float = 600.0,
        clock=lambda: datetime.now(UTC),
    ):
        if grace <= timedelta(0) or batch < 1 or retry_after < 0:
            raise ValueError("grace, batch and retry_after must be positive")
        self.registry = registry
        self.backend = backend
        self.audit = audit
        self.platform_id = platform_id
        self.grace = grace
        self.batch = batch
        self.retry_after = retry_after
        self.clock = clock
        # Monotonic time before which an attempt is not queried again.
        self._not_before: dict[int, float] = {}

    def run(self) -> list[Attempt]:
        """
        Queries up to `batch` due attempts and reconciles those the evidence
        settles. Never raises for a Slurm or registry failure of one attempt; a
        database failure listing the attempts propagates.

        Returns:
            `list[Attempt]`: The attempts reconciled, as they now are.
        """
        pending = [
            attempt
            for attempt in self.registry.live_attempts(self.platform_id)
            if attempt.status == "unknown" and attempt.error_kind == "submission_unknown"
        ]
        live = {attempt.id for attempt in pending}
        self._not_before = {k: v for k, v in self._not_before.items() if k in live}
        due = [a for a in pending if self._not_before.get(a.id, 0.0) <= time.monotonic()]
        reconciled = []
        for attempt in due[: self.batch]:
            settled = self._reconcile(attempt)
            if settled is not None:
                reconciled.append(settled)
                self._not_before.pop(attempt.id, None)
            else:
                self._not_before[attempt.id] = time.monotonic() + self.retry_after
        return reconciled

    def _reconcile(self, attempt: Attempt) -> Attempt | None:
        now = self.clock()
        window = search_window(attempt, now)
        user = attempt.principal.unix_user
        if window is None:
            self._left(attempt, Decision("unknown", "no_sbatch_started_at"))
            return None
        kind = self.registry.kind_of(attempt.execution_id) or "execution"
        try:
            records = self.backend.submission_records(user, *window)
        except (InfrastructureError, ValueError) as exc:
            kind_of_error = exc.kind if isinstance(exc, InfrastructureError) else "invalid"
            self._left(attempt, Decision("unknown", f"sacct_unavailable:{kind_of_error}"))
            return None
        owned = []
        for record in records:
            if attempt.execution_id not in record.raw:
                continue
            owner = self.registry.job_owner(self.platform_id, record.job_id)
            if owner is not None and owner["attempt_id"] != attempt.id:
                owned.append(record.job_id)
        decision = decide(attempt, kind, records, now=now, grace=self.grace, owned=owned)
        if decision.outcome == "unknown":
            self._left(attempt, decision)
            return None
        return self._record(attempt, decision)

    def _left(self, attempt: Attempt, decision: Decision) -> None:
        logger.warning(
            "Unknown submission left for an operator attempt_id=%s execution_id=%s reason=%s "
            "candidates=%s window=%s..%s",
            attempt.id,
            attempt.execution_id,
            decision.reason,
            ",".join(map(str, decision.candidates)) or "-",
            _stamp(decision.start) or "-",
            _stamp(decision.end) or "-",
        )

    def _record(self, attempt: Attempt, decision: Decision) -> Attempt | None:
        window = f"{_stamp(decision.start)}..{_stamp(decision.end)}"
        user = attempt.principal.unix_user
        job = decision.job
        if job is not None:
            evidence = (
                f"automatic: sacct job {job.job_id} of {user} submitted "
                f"{_stamp(job.submit_time)} matches by {decision.matched_by} (window {window})"
            )
        else:
            evidence = (
                f"automatic: no sacct job of {user} mentions the execution in {window}; "
                f"accounting covers through {_stamp(decision.covered_through)}"
            )
        try:
            settled = self.registry.reconcile(
                attempt.id,
                evidence=evidence,
                slurm_job_id=job.job_id if job is not None else None,
                not_submitted=job is None,
            )
        except ExecutionRegistryError as exc:
            # Reconciled by an operator or another replica meanwhile: that stands.
            logger.info("Unknown submission already settled attempt_id=%s: %s", attempt.id, exc)
            return None
        except DatabaseError as exc:
            logger.error("Unknown submission not reconciled attempt_id=%s: %s", attempt.id, exc)
            return None
        details: dict[str, object] = {
            "via": "automatic",
            "evidence": evidence,
            "execution_id": attempt.execution_id,
            "attempt_number": attempt.attempt_number,
            "platform_id": str(attempt.platform_id),
            "outcome": settled.status,
            "slurm_job_id": settled.slurm_job_id,
            "decision": decision.reason,
            "window_start": _stamp(decision.start),
            "window_end": _stamp(decision.end),
            "sacct_user": user,
            "covered_through": _stamp(decision.covered_through),
        }
        if job is not None:
            details.update(
                matched_by=decision.matched_by,
                job_submit=_stamp(job.submit_time),
                job_state=job.state,
                job_account=job.account,
                job_user=job.user,
                job_comment=job.comment,
                job_request_id=request_id(attempt, job),
                submit_line=job.submit_line,
            )
        try:
            project_id = self.registry.project_of(attempt.execution_id)
        except DatabaseError:
            project_id = None
        self.audit.record(
            "execution.reconciled",
            "succeeded",
            project_id=project_id,
            resource_type="execution_attempt",
            resource_id=str(attempt.id),
            interface="controller",
            reason="sacct_match" if job is not None else "sacct_no_match",
            details=details,
        )
        logger.warning(
            "Unknown submission reconciled automatically attempt_id=%s execution_id=%s "
            "outcome=%s job_id=%s",
            attempt.id,
            attempt.execution_id,
            settled.status,
            settled.slurm_job_id,
        )
        return settled
