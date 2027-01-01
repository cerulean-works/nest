"""
The Console's Executions routes (G01/G02b), served by the auth listener.

| Method | Route | Does |
| --- | --- | --- |
| `GET` | `/api/projects/<id>/executions` | A page of the Project's executions on this Controller's Platform |
| `GET` | `/api/projects/<id>/executions/<eid>` | One execution: its state, attempts (with their stored Slurm accounting), identity digests and what the caller may do |
| `GET` | `/api/projects/<id>/executions/<eid>/logs` | The end of its function's output (`?stream=output`, the default) or, for a Platform administrator, its whole worker job log (`?stream=worker`), redacted (`?download=1`: as a text file) |
| `GET` | `/api/projects/<id>/executions/<eid>/build-log` | The end of its latest attempt's environment build log, redacted, for platform administrators only (`?download=1` too) |
| `POST` | `/api/projects/<id>/executions/<eid>/cancel` | Cancels it, as `CancelExecution` does |
| `GET` | `/api/executions/lookup?q=...` | At most 10 runs, newest first, that the query finds by Slurm job ID or Execution ID in every Project the caller may list (#491) |

They use the Controller's own execution checks on the same records (see
[`authz.ExecutionAccess`]), never a second rule set, with one rule for reading
another member's run on every surface (#338): every role with `run.read` sees
every run's metadata (state, timeline, resources, Slurm accounting, function
name), as the `ListExecutions` and `GetExecution` RPCs show it, and only who may
read its output (`artifact.read_sensitive`: its submitter, an Owner or an Admin)
reads its output, its result, or its free-form text: the run's and its attempts'
`error_message`, a build's `failure_reason` and `log_tail`, and the package `names` of an
attempt's `rebuild_notice` (`null` otherwise; `error_kind` stays, as does the number of
packages).

- The listing needs `run.read` in the Project and the served Platform's grant,
  as `ListExecutions`; `mine=1` narrows it to the caller's own runs. A member of
  a Project the served Platform is not granted to gets an empty page with
  `reason` `platform_not_granted`. Rows come from the registry only; nothing is
  asked of Slurm.
- The listing takes the run search of `ListExecutions` (#491, #609, see
  [`execution_search`]): `q` (a free-text query), `job_id`, `name`, `partition`
  and `submitter` (a User ID), plus `gpu_type` (the latest attempt's recorded
  resolved logical GPU type, else the execution's requested one for older
  records, as the row's `resources.gpu_type` shows it; never measured hardware
  or a partition name) and `environment_digest` (the latest attempt's exact
  canonical `sha256:` digest, as the execution detail shows it). Each is
  combined with the others, with `state`, with the time bounds and with `mine=1`
  by AND, on the server before paging; a run with no recorded value matches no
  value. Each row also says which attempt's job ID matched (`matched_attempt`,
  0 when none) beside the latest one (`attempt`). An invalid filter is `400
  invalid_request` with a fixed message: a searched value is never echoed back
  or logged, and reaches the database only as a bound parameter. A session that
  may not list the members may name only itself in `submitter` (`403
  forbidden`), once the Project is authorized. Page tokens follow
  `ListExecutions` too: one made with a search filter is honored only by a
  listing with the same filters (and the same `mine`), one made without by any
  listing without them.
- The lookup searches, by Slurm job ID or Execution ID only, the Projects the
  caller could list runs in: decided by the server from the caller's current
  memberships, role, session and the served Platform's grants
  ([`authz.ExecutionAccess.listable_projects`]), never by the request. A run of
  any other Project is as absent as one that does not exist, and a Project left
  out is not recorded in the audit log. A match names its Project, its ID, its
  state, its function, when it was created and which attempts matched and is
  latest: no owner, error text, account, options or resources.
- One execution needs `run.read` on it, as `GetExecution`; `permissions` says
  what the caller may do with it. Its state is refreshed
  from Slurm as `GetExecution` does ([`detached.observed_status`]). An execution
  of another Project, or one in a Project the caller is not in, is `404`: the
  record's Project must be the route's, so no ID leaks across Projects.
- Its logs are sensitive artifacts, as for `GetExecutionLog`. There are two
  (#287): `output`, what the function wrote to stdout and stderr (`user.out`,
  rank 0 of a distributed call unless `?rank=` says otherwise), which an Owner
  or Admin reads for any execution, a member only for their own, and a viewer
  never (`403 forbidden`, `role`); and `worker`, the whole worker job log with
  the platform's own lines, which needs an active `platform_admin` with any
  role in the Project, whether or not they may read the output (#430; `403
  forbidden`, `platform_admin_required` otherwise; a non-member is `404`). An attempt whose worker predates
  [`outcome.USER_OUTPUT_PROTOCOL`] has no separate output (`not_separated`).
  Both paths are fixed by the backend; nothing in the request becomes part of
  one. Every allowed read is recorded in the audit log (`run.read`, `read:
  output` or `read: worker_log`, `source: cluster`) before anything is read.
  With a run archive (#392), a finished run's missing log is read from its
  archived copy, else its excerpt, recorded again with that `source` first;
  the answer's `source` says which (`503 archive_unavailable` when the archive
  cannot be read now). The bytes are decoded as UTF-8 with
  replacement and every secret the Controller registered for masking is
  replaced with `***` (see [`_logging.register_secret`]); the Console renders
  them as text, never markup. While the job is live, a last line without its
  newline is held back until it is complete. At most [`auth.executions_api.LOG_VIEW_BYTES`] are
  answered from the log's end (`truncated` says when more came before), and a
  download at most [`backends.slurm.SlurmBackend.MAX_LOG_BYTES`].
- Each attempt shows its environment build step (#288): a cache hit, or the
  build job's state and times to everyone who may open the run (its failure
  reason and `log_tail` only to who may read the output).
  The build log itself (`<worker_workdir>/env-<job_id>.out`, the same fixed
  path, redaction and windowing as the worker log) is read only by an active
  `platform_admin` (browser or CLI session, read from the database per request)
  who may open the run, through the same
  [`authz.ExecutionAccess.authorize_platform_log`] as the worker log; a refusal is
  `403 forbidden` (`platform_admin_required`) and recorded, and every allowed
  read is audited (`run.read`, `read: build_log`, with `platform_admin_only`
  when the caller's Project role would not open the output) before anything is
  read.
- On a Platform with a wheel store (#435), a run and its attempts that wait for packages
  have the stage `downloading_packages` and their progress in `package_download` (`null`
  otherwise), and an attempt whose environment can't be built again has a
  `rebuild_notice` with the number of `packages`.
- A run a service principal submitted names its submitter by the approved CI
  access request that created the principal: its repository, workflow file and
  ref; one an operator created (`nest-db service-principal`), by its name. The
  request's ID (for the Console's link), the GitHub run and commit the run
  came from, and who requested and approved the access go only to a caller who
  may see the Project's CI access (an Owner's or Admin's browser session); no
  principal, trust policy or grant ID is returned.
- A result is never read, downloaded or unpickled here: the page says whether
  one exists, and the SDK fetches it.
- Cancellation is `run.cancel` on the caller's own execution, recorded in the
  audit log, with `CancelExecution`'s outcomes. It needs a JSON `POST` from
  Nest's own origin, like every Console change.

Refusals: `404 not_found`, `403 forbidden` (with `reason`), `400 invalid_request`
(with `message`), `409 executions_unavailable` (this Controller keeps no
Execution Registry), `429 rate_limited` (with `Retry-After`: the routes that reach the HPC system
share the caller's `NEST_GRPC_RATE_LIMIT_PER_USER` budget with the RPCs),
`409 execution_no_log` (a batch job's output is wherever its
script writes), `409 other_platform` / `user_session_required` (this Controller
cannot read that attempt), `503 hpc_unreachable` (the login node could not be
asked now; nothing is guessed) and `503 unavailable` (the database).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from uuid import UUID

from .._logging import get_logger, redact
from ..admission import REMOTE_APPLICATION_ERROR
from ..archive import ArchiveError
from ..authz import (
    AccessDeniedError,
    Action,
    Authorizer,
    Target,
    decide,
    session_allows,
)
from ..authz.service import is_platform_admin
from ..backends.slurm import (
    LogWindow,
    SlurmBackend,
    member_build_log,
    operator_side_build_failure,
    operator_side_build_message,
)
from ..compute_network import failure_hint
from ..db._transaction import transaction
from ..db.accounting import AccountingQueue, AttemptAccounting
from ..db.executions import (
    Attempt,
    EnvironmentBuild,
    Execution,
    ListedExecution,
    ListingTimeoutError,
)
from ..db.platforms import PlatformStore
from ..detached import (
    STATES,
    TERMINAL_STATES,
    attempt_statuses,
    execution_status,
    latest_attempt,
    observed_status,
    preparation_stage,
    withhold_operator_detail,
)
from ..errors import DatabaseUnavailableError, InfrastructureError
from ..execution_search import (
    PageTokenFiltersError,
    Position,
    Search,
    filters_digest,
    page_position,
    parse_query,
)
from ..execution_search import page_token as search_page_token
from ..outcome import MAX_RANK, safe_worker_log, separates_output
from ..package_status import active_downloads, read_selections, rebuild_notice

if TYPE_CHECKING:
    from ..admission import RegistryAdmission
    from ..authz import ExecutionAccess, Principal
    from ..db.packages import EnvironmentSelection, PackageDownload
    from ..rpc_guard import TokenBuckets
    from .web import _Handler

__all__ = ["LOG_VIEW_BYTES", "ExecutionConsole", "project_executions_api"]

logger = get_logger("nest.auth.executions")

LIST_LIMIT = 50
"""Executions a listing answers when `limit` is not given."""

MAX_LIST_LIMIT = 200
"""Most executions one listing answers, as `ListExecutions`."""

LOG_VIEW_BYTES = 256 * 1024
"""Most bytes of a log's end the Console shows; the download gives up to 1 MiB."""

LOOKUP_LIMIT = 10
"""Most runs one lookup (`/api/executions/lookup`) answers."""

LOOKUP_PATH = "/api/executions/lookup"
"""The route that finds a run by Slurm job ID or Execution ID in every Project the caller may list."""

LOG_STREAMS = ("output", "worker")
"""The logs of an execution: the function's own output, and the whole worker job log (#287)."""

_EXECUTION_ID = re.compile(r"[0-9a-f]{32}")

_ROUTES: dict[tuple[str, ...], tuple[str, ...]] = {
    ("executions",): ("GET",),
    ("executions", "{eid}"): ("GET",),
    ("executions", "{eid}", "logs"): ("GET",),
    ("executions", "{eid}", "build-log"): ("GET",),
    ("executions", "{eid}", "cancel"): ("POST",),
}

# Resolved options shown with an execution. Anything else an attempt records
# (its Slurm account, HPC identity, work directory or script) stays out of the
# browser.
_RESOURCES = ("cpu", "gpu", "gpu_type", "nodes", "partition", "time", "memory", "job_name")


class RateLimitedError(Exception):
    """The caller made too many calls that reach the HPC system; `retry_after` seconds until one is free."""

    def __init__(self, retry_after: float):
        self.retry_after = retry_after
        super().__init__("rate limited")


class ExecutionsUnavailableError(Exception):
    """This Controller keeps no Execution Registry, so it has no executions to show."""


@dataclass(frozen=True)
class LogView:
    """
    What the Console shows of a log.

    Attributes:
        status (`str`): `available`, `not_started` (no Slurm job yet),
            `cache_hit` (build log only: the environment was ready, so no build
            job ran), `not_yet_written` (the file does not exist yet), `missing` (it ended
            and its file does not exist: never written, or removed since) or,
            for the `output` stream, `not_separated` (an attempt whose worker
            predates [`outcome.USER_OUTPUT_PROTOCOL`]: its output is only in the
            worker log).
        text (`str`): The redacted text shown.
        offset (`int`): Where the text starts in the log.
        size (`int`): The log's size when it was read.
        state (`str`), terminal (`bool`): The execution's state, refreshed first.
        stream (`str`): `output` (the function's stdout and stderr), `worker`
            (the whole worker job log) or `build` (an environment build's log).
        rank (`int`, *optional*): The rank whose output this is, for a
            distributed call.
        source (`str`, *optional*): Where the text came from: `cluster` (the
            file on the HPC system) or, when that file is missing and the
            Controller keeps a run archive (#392), `archive` or `excerpt`.
            `None` when nothing was read.
    """

    status: str
    text: str = ""
    offset: int = 0
    size: int = 0
    state: str = ""
    terminal: bool = False
    slurm_job_id: int | None = None
    stream: str = "output"
    rank: int | None = None
    source: str | None = None

    @property
    def truncated(self) -> bool:
        return self.offset > 0


class LogRefusedError(Exception):
    """The log cannot be read through this Controller: `reason` says why."""

    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


class ExecutionConsole:
    """
    The Console's view of the Execution Registry, for the auth listener.

    Args:
        access ([`authz.ExecutionAccess`]): The Controller's execution access
            check: every route is decided by it.
        admission ([`admission.RegistryAdmission`] or `None`): The Controller's
            admission; `None` where no Execution Registry is kept.
        limiter ([`rpc_guard.TokenBuckets`], *optional*): The per-User rate limit
            of the routes that reach the HPC system (one run, its log, its
            cancellation). The Controller passes its `RpcGuard`'s own User buckets
            (`NEST_GRPC_RATE_LIMIT_PER_USER`), so these routes and the equivalent
            RPCs share one budget per User. `None` limits nothing (tests).
    """

    def __init__(
        self,
        access: ExecutionAccess,
        admission: RegistryAdmission | None,
        limiter: TokenBuckets | None = None,
    ):
        self.access = access
        self.admission = admission
        self.limiter = limiter

    def _limit(self, who: Principal) -> None:
        """Takes one of the caller's tokens before anything reaches the HPC system."""
        if self.limiter is None:
            return
        retry = self.limiter.allow(str(who.user_id))
        if retry is not None:
            logger.warning("Console execution route rate-limited scope=user")
            raise RateLimitedError(retry)

    def _admission(self) -> RegistryAdmission:
        if self.admission is None or self.access.platform_id is None:
            raise ExecutionsUnavailableError
        return self.admission

    # Reads --------------------------------------------------------------------

    def list(
        self,
        who: Principal,
        project_id: UUID,
        *,
        limit: int = LIST_LIMIT,
        states: tuple[str, ...] = (),
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        page: str | None = None,
        mine: bool = False,
        search: Search | None = None,
    ) -> dict[str, object]:
        """
        A page of the Project's executions on the served Platform, newest first.

        As `ListExecutions` (#338): every role with `run.read` lists every run of
        the Project, and `mine=1` narrows it to the caller's own. Rows are run
        metadata only; opening a run's output still needs `artifact.read_sensitive`.

        The run search (#491, #609, see [`execution_search`]) narrows the page by
        `search`, combined with the states, the time bounds and `mine` by AND,
        before the page is cut. `Search.gpu_type` and `Search.environment_digest`
        read the latest attempt's recorded values (as the row's resources and the
        execution detail show them); a run with none recorded matches no value,
        and neither is inferred from measured hardware or a partition. A row
        whose job ID was searched reports the attempt that matched in
        `matched_attempt`. A session that may not list the members may name only
        the caller in `search.owner_user_id` (`submitter`), decided once the
        Project is authorized. A page token made with a search filter is honored
        only with the very same filters and the same `mine`; one made without is
        honored by a listing without any, whatever the states or time bounds.

        A Project the served Platform is not granted to (or no longer active for)
        has nothing here to list: a member gets an empty page with `reason`
        `platform_not_granted`, not a refusal. A non-member is refused as not
        found before the Platform is looked at.

        Args:
            search ([`execution_search.Search`], *optional*): The validated
                search filters; `None` or an empty one lists everything.

        Raises:
            [`authz.AccessDeniedError`]: Without `run.read`, or for a `submitter`
                the session may not name.
            `ValueError`: For an invalid filter or page token.
        """
        admission = self._admission()
        if not 1 <= limit <= MAX_LIST_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIST_LIMIT}")
        statuses = attempt_statuses(states)
        search = search or Search()
        searched = bool(search)
        # As ListExecutions: only a listing with a search filter binds its page
        # tokens to its filters (and here to `mine`, which it also narrows by).
        digest = (
            filters_digest(
                states=statuses,
                created_after=created_after,
                created_before=created_before,
                search=search,
                owner=who.user_id if mine else None,
            )
            if searched
            else filters_digest()
        )
        try:
            position = page_position(page, digest, legacy=not searched) if page else None
        except PageTokenFiltersError:
            raise ValueError(
                "page_token must be one a listing returned for the same filters"
            ) from None
        except ValueError:
            raise ValueError("page_token must be one a listing returned") from None
        older_than = (position.created_at, position.execution_id) if position is not None else None
        try:
            self.access.authorize_list(who, project_id)
        except AccessDeniedError as exc:
            # `run.read` passed, so the caller is a member: say why nothing is listed.
            if exc.reason != "platform_not_authorized":
                raise
            return {
                "platform": admission.profile.id,
                "executions": [],
                "next_page_token": None,
                "reason": "platform_not_granted",
            }
        # The Project is authorized, so the caller is a member. As the owner
        # fields are, who a submitter is may be searched only by a session that
        # may list the members; others may search their own runs alone.
        submitter = search.owner_user_id
        if submitter is not None and submitter != who.user_id:
            members = session_allows(who, Action.MEMBER_LIST)
            if not members:
                raise AccessDeniedError(Action.MEMBER_LIST, members)
        role = self._role(who, project_id)
        platform_id = self.access.platform_id
        assert platform_id is not None
        listed = admission.registry.list_latest(
            project_id,
            platform_id=platform_id,
            limit=limit + 1,
            statuses=statuses,
            created_after=created_after,
            created_before=created_before,
            older_than=older_than,
            older_rank=position.rank if position is not None else 0,
            owner_user_id=who.user_id if mine else None,
            search=search,
        )
        truncated = len(listed) > limit
        owners = bool(session_allows(who, Action.MEMBER_LIST))
        ci_access = bool(decide(who, role, Action.CI_ACCESS_MANAGE))
        services = (
            self._services([row.execution for row in listed[:limit]], ci_access=ci_access)
            if owners
            else {}
        )
        downloads = active_downloads(
            admission, [row.attempt for row in listed[:limit]], project_id=project_id
        )
        rows = [
            _row(
                row.execution,
                row.attempt,
                downloads.get(row.attempt.id),
                owner=_owner(
                    row.execution,
                    row.owner_member,
                    row.owner_name,
                    owners,
                    services.get(row.execution.owner_service_principal_id),
                ),
                mine=row.execution.owner_user_id == who.user_id,
                matched_attempt=row.matched_attempt,
            )
            for row in listed[:limit]
        ]
        last = listed[limit - 1] if truncated else None
        return {
            "platform": admission.profile.id,
            "executions": rows,
            "next_page_token": (
                search_page_token(
                    Position(last.rank, last.execution.created_at, last.execution.execution_id),
                    digest,
                )
                if last is not None
                else None
            ),
            "reason": None,
        }

    def lookup(self, who: Principal, query: str = "") -> dict[str, object]:
        """
        The runs of at most [`LOOKUP_LIMIT`] of the caller's Projects, newest first,
        that `query` finds by Slurm job ID or Execution ID (#491, the Console's
        lookup across Projects).

        Which Projects are searched is decided here, never by the request: exactly
        those the caller could list with [`auth.executions_api.ExecutionConsole.list`]
        ([`authz.ExecutionAccess.listable_projects`]), read now and recorded
        nowhere, so a Project left out leaves no audit record. A run of any other
        Project is never returned, so it looks exactly like a run that does not
        exist. Each match shows only where a run is and what it is (see
        [`auth.executions_api._match`]), never who owns it or anything it wrote.

        A query with nothing ID-shaped finds nothing; nothing is asked of the
        database for it.

        Raises:
            `ValueError`: The query is too long or holds a NUL character.
            [`db.executions.ListingTimeoutError`]: The search read past its limit.
        """
        admission = self._admission()
        terms = parse_query(query, names=False)
        if terms is None:
            return {"matches": []}
        projects = self.access.listable_projects(who)
        if not projects:
            return {"matches": []}
        platform_id = self.access.platform_id
        assert platform_id is not None
        found = admission.registry.find_runs(
            [project.id for project in projects],
            platform_id=platform_id,
            search=Search(query=terms),
            limit=LOOKUP_LIMIT,
        )
        names = {project.id: project.name for project in projects}
        return {
            "matches": [
                _match(row, names[row.execution.project_id])
                for row in found[:LOOKUP_LIMIT]
                if row.execution.project_id in names
            ]
        }

    def _record(self, who: Principal, project_id: UUID, execution_id: str, action: Action, **kw):
        """
        The execution's record once `action` on it is allowed. Another Project's
        execution is refused as not found, exactly as an unknown one.
        """
        record = self._lookup(project_id, execution_id)
        self.access.authorize_execution(who, action, record, execution_id, **kw)
        assert record is not None
        return record

    def _lookup(self, project_id: UUID, execution_id: str):
        """The execution's record, or `None` when it is unknown or another Project's."""
        record = self._admission().registry.execution_owner(execution_id)
        if record is not None and record.get("project_id") != project_id:
            return None
        return record

    def _log_record(
        self,
        who: Principal,
        project_id: UUID,
        execution_id: str,
        stream: str,
        audited: dict[str, object] | None = None,
        *,
        holds_output: bool = False,
    ):
        """
        The execution's record once reading `stream` is allowed: `output` needs
        `artifact.read_sensitive` (its submitter, an Owner or an Admin; `403`
        `role` otherwise); `worker` and `build` need an active `platform_admin`
        with any Project role (`403 platform_admin_required` otherwise, #430),
        and the output's own permission too when `holds_output` (the worker log
        of an attempt from before [`outcome.SAFE_WORKER_LOG_PROTOCOL`]; `403
        role` otherwise).
        """
        if stream == "output":
            return self._record(
                who, project_id, execution_id, Action.RUN_READ, audited=audited, output=True
            )
        record = self._lookup(project_id, execution_id)
        self.access.authorize_platform_log(
            who,
            record,
            execution_id,
            read="worker_log" if stream == "worker" else "build_log",
            audited=audited,
            holds_output=holds_output,
        )
        assert record is not None
        return record

    def detail(self, who: Principal, project_id: UUID, execution_id: str) -> dict[str, object]:
        """
        One execution: its state refreshed from Slurm as `GetExecution` does, every
        attempt's recorded evidence, and what the caller may do with it.

        Needs `run.read`, as `GetExecution` (#338): every role sees any run's
        metadata (state, timeline, resources, Slurm accounting, function name).
        What is the run's output stays with `artifact.read_sensitive` (its
        submitter and the Project's Owners and Admins): its free-form
        `error_message`s and a build's `failure_reason` and `log_tail` are `None`
        otherwise, as `GetExecution` withholds them, and `permissions.read_output`
        says whether its log may be opened.

        Each attempt's `interconnect` is its validated, bounded interconnect
        preflight report (status, constant reason phrase and reason code, and
        per-node details keyed by node number, with `NCCL_*` variable names only),
        or `None` when the attempt has none (an older worker or attempt, or a call
        not checked). It never includes node hostnames, runtime image paths,
        network interface names, NVLink topology lines or `NCCL_*` values. It is
        metadata, never user code or log content, so `run.read` sees it whatever
        the output permission.

        Raises:
            [`authz.AccessDeniedError`]: Not found.
        """
        admission = self._admission()
        self._limit(who)
        record = self._record(who, project_id, execution_id, Action.RUN_READ)
        status = observed_status(admission, record)
        execution = admission.registry.get(execution_id, project_id=project_id)
        attempts = admission.registry.attempts(execution_id, project_id=project_id)
        builds = admission.registry.environment_builds(execution_id, project_id=project_id)
        assert execution is not None
        latest = attempts[-1] if attempts else None
        accounting = AccountingQueue(admission.registry.database).for_execution(execution_id)
        role = self._role(who, project_id)
        target = Target(run_submitted_by=execution.owner_user_id, provider=self.access.provider_id)
        # What the page offers. Each route decides again, from the role read then.
        read_output = bool(decide(who, role, Action.ARTIFACT_READ_SENSITIVE, target))
        # Offered, not granted: the log routes check the role again. The worker
        # and build logs are for platform administrators with any Project role
        # (#430), whether or not they may read the run's output; members see the
        # build's state and, with the output, its failure reason.
        session = session_allows(who, Action.ARTIFACT_READ_SENSITIVE)
        platform_admin = self._platform_admin(who)
        # How much build detail the page shows is a separate matter (#427): a
        # Platform administrator who may also read the output sees the operator's.
        operator = read_output and platform_admin
        if read_output and not operator:
            # An operator-side build failure's node and settings are not the member's (#427).
            withhold_operator_detail(status)
        read_worker_log = bool(session) and platform_admin
        # Why the page leaves the worker and build log tabs out, named as the
        # routes would refuse them, so it can say so instead of hiding them.
        platform_logs_refused = (
            None
            if read_worker_log
            else (session.reason if not session else "platform_admin_required")
        )
        build_log = read_worker_log and execution.kind == "execution"
        if read_worker_log and not read_output and _holds_output(latest):
            # Its worker log may hold its output or error text (#430): the build
            # log stays offered.
            read_worker_log, platform_logs_refused = False, "role"
        cancel = bool(decide(who, role, Action.RUN_CANCEL, target)) and not status.terminal
        owners = bool(session_allows(who, Action.MEMBER_LIST))
        name = self._owner_name(execution) if owners else None
        services = (
            self._services(
                [execution], ci_access=bool(decide(who, role, Action.CI_ACCESS_MANAGE)), detail=True
            )
            if owners
            else {}
        )
        downloads = active_downloads(admission, attempts, project_id=project_id)
        selections = read_selections(admission, execution_id, project_id=project_id)
        row = _row(
            execution,
            latest,
            downloads.get(latest.id) if latest is not None else None,
            owner=_owner(
                execution,
                name is not None,
                name,
                owners,
                services.get(execution.owner_service_principal_id),
            ),
            mine=execution.owner_user_id == who.user_id,
        )
        compute_network = self._compute_network(admission, latest)
        # From the attempt's recorded failure, never its log (#435); a hint names the
        # exception type, which is output.
        hint = (
            failure_hint(compute_network, latest.error_kind, latest.error_message)
            if latest is not None and read_output and status.terminal
            else None
        )
        # As GetExecutionResult decides it; the result itself is never read here.
        has_result = latest is not None and (
            latest.status == "succeeded"
            or (latest.status == "failed" and latest.error_kind == REMOTE_APPLICATION_ERROR)
        )
        row.update(
            {
                "state": status.state,
                "acknowledgement": status.acknowledgement,
                "evidence": status.evidence,
                "terminal": status.terminal,
                "slurm_state": status.slurm_state or None,
                # Free-form text is output (#338): the state and error_kind are not.
                "error_message": (status.error_message or None) if read_output else None,
                "exit_code": status.exit_code if status.exit_code_known else None,
                "exit_signal": status.exit_signal if status.exit_code_known else None,
                "outcome": status.outcome or None,
                "updated_at": status.updated_at or None,
                "failure_hint": hint,
            }
        )
        return {
            "execution": row,
            "compute_network": compute_network,
            "attempts": [
                _attempt(
                    execution,
                    a,
                    accounting.get(a.attempt_number),
                    builds.get(a.id),
                    downloads.get(a.id),
                    selections.get(a.id),
                    output=read_output,
                    operator=operator,
                )
                for a in attempts
            ],
            "permissions": {
                "read_output": read_output,
                "read_worker_log": read_worker_log,
                "cancel": cancel,
                "build_log": build_log,
                "platform_logs_refused": platform_logs_refused,
            },
            "output": {
                "log": "available" if execution.kind == "execution" else "batch",
                # Whether the latest attempt keeps the function's output apart (#287).
                "separated": latest is not None and separates_output(latest.worker_protocol),
                "distributed": bool(execution.requested_options.get("nodes")),
                "result": (
                    "available"
                    if has_result and execution.kind == "execution"
                    else ("pending" if not status.terminal else "none")
                ),
            },
        }

    @staticmethod
    def _compute_network(admission, latest: Attempt | None) -> str:
        """
        Whether the compute nodes of the run's Platform reach the network (#435): the
        latest attempt's Platform as recorded, else this Controller's own.
        """
        if latest is not None:
            platform = PlatformStore(admission.registry.database).get_platform(latest.platform_id)
            if platform is not None:
                return platform.compute_network
        return admission.profile.compute_network

    def log(
        self,
        who: Principal,
        project_id: UUID,
        execution_id: str,
        *,
        limit: int,
        stream: str = "output",
        rank: int | None = None,
    ) -> LogView:
        """
        The end of one of the execution's logs, at most `limit` bytes, redacted.

        - `output`: what the function wrote to stdout and stderr (#287), for anyone
          who may read the run's output. A distributed call's rank 0, or `rank`.
          An attempt whose worker predates [`outcome.USER_OUTPUT_PROTOCOL`] has no
          separate output: `not_separated`.
        - `worker`: the whole worker job log (`worker-<job>.out`), which also holds
          the platform's own lines. For an active `platform_admin` with any role
          in the Project (#430); anyone else is `403` `platform_admin_required`.

        Raises:
            [`authz.AccessDeniedError`]: Not found, or `403` for a caller who may
                see the execution but not this log.
            LogRefusedError: A batch job, or an attempt this Controller cannot read.
            [`errors.InfrastructureError`]: The login node could not be asked.
            `ValueError`: An unknown `stream`, or a `rank` for the worker log.
        """
        if stream not in LOG_STREAMS:
            raise ValueError(f"stream must be one of {', '.join(LOG_STREAMS)}")
        if rank is not None and (stream != "output" or not 0 <= rank <= MAX_RANK):
            raise ValueError("rank applies to the output of a distributed call only")
        admission = self._admission()
        self._limit(who)
        record = self._log_record(who, project_id, execution_id, stream)
        execution, attempt = latest_attempt(admission, record)
        assert execution is not None
        if execution.kind != "execution":
            raise LogRefusedError(
                "execution_no_log", "A batch job's output is wherever its own script writes it."
            )
        self._refuse_inoperable(admission, attempt)
        distributed = bool(execution.requested_options.get("nodes"))
        if stream == "output" and distributed:
            rank = rank or 0
        elif rank is not None:
            raise ValueError("rank applies to the output of a distributed call only")
        # The worker log of an attempt from before the safe worker log may hold
        # the function's output or error text, so it also needs the output's
        # permission (#430).
        holds_output = stream == "worker" and _holds_output(attempt)
        # Recorded before anything is read, and refused when it cannot be.
        # Authorizing again also covers access revoked meanwhile.
        audited: dict[str, object] = {
            "read": "worker_log" if stream == "worker" else "output",
            "offset": None,
            "limit": limit,
            "via": "console",
            "source": "cluster",
        }
        if rank is not None:
            audited["rank"] = rank
        record = self._log_record(
            who, project_id, execution_id, stream, audited, holds_output=holds_output
        )
        state = observed_status(admission, record, exit_code=False)
        _, attempt = latest_attempt(admission, record)
        self._refuse_inoperable(admission, attempt)
        if stream == "worker" and not holds_output and _holds_output(attempt):
            # It got its Slurm job meanwhile.
            self._log_record(who, project_id, execution_id, stream, holds_output=True)
        job_id = attempt.slurm_job_id if attempt is not None else None

        def shown(
            status: str, text: str = "", offset: int = 0, size: int = 0, source: str | None = None
        ) -> LogView:
            return LogView(
                status,
                text,
                offset,
                size,
                state=state.state,
                terminal=state.terminal,
                slurm_job_id=job_id,
                stream=stream,
                rank=rank,
                source=source,
            )

        if job_id is None or attempt is None:
            return shown("not_started")
        if stream == "worker":
            window = admission.backend.read_log_window(
                job_id, limit=limit, in_attempt=attempt.worker_log_owner
            )
        elif not separates_output(attempt.worker_protocol):
            return shown("not_separated")
        else:
            window = admission.backend.read_output_window(
                execution_id, attempt.attempt_number, rank=rank, job_id=job_id, limit=limit
            )
        source = "cluster"
        if window is None and state.terminal and admission.archive is not None:
            # The cluster file is missing: its archived copy, else its excerpt,
            # read after the same checks and recorded before it is read.
            found = admission.archive.source(attempt.id, stream, rank)
            if found is not None:
                source = found
                self._log_record(
                    who,
                    project_id,
                    execution_id,
                    stream,
                    {**audited, "source": source},
                    holds_output=_holds_output(attempt),
                )
                window = _archived_window(admission, attempt.id, stream, rank, source, limit)
        if window is None:
            return shown("missing" if state.terminal else "not_yet_written")
        data = window.data
        if window.offset > 0:
            # Shown from the first whole line, so no part of a line (or of a secret
            # registered line by line) starts the text.
            cut = data.find(b"\n")
            skipped = cut + 1 if cut >= 0 else len(data)
            data = data[skipped:]
            offset = window.offset + skipped
        else:
            offset = 0
        if not state.terminal and data and not data.endswith(b"\n"):
            # A live job may be mid-write: its last line (perhaps part of a secret)
            # waits for the next read.
            cut = data.rfind(b"\n")
            data = data[: cut + 1] if cut >= 0 else b""
        text = redact(data.decode("utf-8", errors="replace"))
        return shown("available", text, offset, window.size, source)

    def build_log(
        self, who: Principal, project_id: UUID, execution_id: str, *, limit: int
    ) -> LogView:
        """
        The end of the latest attempt's environment build log (`env-<job>.out`), at
        most `limit` bytes, redacted: for platform administrators only (#288).

        The caller needs to open the run (any Project role), a session that may
        read sensitive artifacts, and to be an active `platform_admin` (browser
        or CLI session), read from the database now
        ([`authz.ExecutionAccess.authorize_platform_log`], #430).
        Every allowed read is audited (`run.read`, `read: build_log`) before
        anything is read; a refusal is recorded too.

        Raises:
            [`authz.AccessDeniedError`]: Not found, or `403 platform_admin_required`.
            LogRefusedError: A batch job, or an attempt this Controller cannot read.
            [`errors.InfrastructureError`]: The login node could not be asked.
        """
        admission = self._admission()
        self._limit(who)
        self._log_record(who, project_id, execution_id, "build")
        audited: dict[str, object] = {
            "read": "build_log",
            "offset": None,
            "limit": limit,
            "via": "console",
            "source": "cluster",
        }
        record = self._log_record(who, project_id, execution_id, "build", audited)
        execution, attempt = latest_attempt(admission, record)
        assert execution is not None
        if execution.kind != "execution":
            raise LogRefusedError(
                "execution_no_log", "A batch job's output is wherever its own script writes it."
            )
        build = admission.registry.environment_build(attempt.id) if attempt is not None else None
        if build is not None and build.source == "cache_hit":
            # Final: the environment was ready, so no build job ever ran.
            return LogView("cache_hit", state=build.state, terminal=True, stream="build")
        job_id = build.slurm_job_id if build is not None else None
        if build is None or job_id is None:
            # No build job (yet): it can still come only while the run has not ended.
            ended = execution.status.upper() in TERMINAL_STATES
            return LogView(
                "not_started", state=build.state if build else "", terminal=ended, stream="build"
            )
        refusal = admission.operable(attempt) if attempt is not None else None
        if refusal is not None:
            raise LogRefusedError(
                refusal, "This Controller cannot read this execution's log through its own channel."
            )
        assert attempt is not None

        def fallback() -> str | None:
            # The cluster file of a finished build is missing: its archived copy,
            # else its excerpt, read through this attempt after the same checks
            # and recorded before it is read.
            if admission.archive is None:
                return None
            found = admission.archive.source(attempt.id, "build", None)
            if found is not None:
                self._log_record(
                    who, project_id, execution_id, "build", {**audited, "source": found}
                )
            return found

        return _build_log_view(
            admission,
            job_id,
            limit=limit,
            state=build.state,
            live=not build.final,
            attempt_id=attempt.id,
            fallback=fallback,
            in_attempt=attempt.build_log_owner,
        )

    @staticmethod
    def _refuse_inoperable(admission: RegistryAdmission, attempt: Attempt | None) -> None:
        if attempt is None or attempt.slurm_job_id is None:
            return
        refusal = admission.operable(attempt)
        if refusal is not None:
            raise LogRefusedError(
                refusal, "This Controller cannot read this execution's log through its own channel."
            )

    # Changes ------------------------------------------------------------------

    def cancel(self, who: Principal, project_id: UUID, execution_id: str) -> dict[str, object]:
        """
        Cancels the caller's own execution, exactly as `CancelExecution`.

        Raises:
            [`authz.AccessDeniedError`]: Not found, or `403 not_own_run` / `role`.
        """
        admission = self._admission()
        self._limit(who)
        self._record(who, project_id, execution_id, Action.RUN_CANCEL)
        result, signalled = admission.cancel(who, project_id, execution_id)
        outcome = {
            "cancelled": "CANCELLED",
            "requested": "CANCEL_REQUESTED",
            "already_requested": "CANCEL_REQUESTED",
        }.get(result.outcome, "ALREADY_FINAL")
        evidence = "recorded"
        if result.attempt is not None and result.outcome in ("requested", "already_requested"):
            evidence = admission.operable(result.attempt) or "recorded"
        status = execution_status(result.execution, result.attempt, evidence)
        return {
            "outcome": outcome,
            "signalled": signalled,
            "state": status.state,
            "terminal": status.terminal,
        }

    # Helpers ------------------------------------------------------------------

    def _role(self, who: Principal, project_id: UUID) -> str | None:
        with transaction(self.access.authorizer.database, None, "read a Project role") as cursor:
            return Authorizer.role_in(cursor, project_id, who.user_id)

    def _platform_admin(self, who: Principal) -> bool:
        with transaction(self.access.authorizer.database, None, "read a platform role") as cursor:
            return is_platform_admin(cursor, who.user_id)

    def _owner_name(self, execution: Execution) -> str | None:
        """The owner's display name while they are a member and not deleted."""
        if execution.owner_user_id is None:
            return None
        with transaction(self.access.authorizer.database, None, "read an owner") as cursor:
            row = cursor.execute(
                "SELECT coalesce(u.display_name, '') AS name FROM users u "
                "JOIN project_memberships m ON m.user_id = u.id "
                "WHERE u.id = %s AND m.project_id = %s AND u.status <> 'deleted' "
                "AND (m.support_expires_at IS NULL OR m.support_expires_at > now())",
                (execution.owner_user_id, execution.project_id),
            ).fetchone()
        return row["name"] if row else None

    def _services(
        self, executions: Sequence[Execution], *, ci_access: bool, detail: bool = False
    ) -> dict[UUID, dict[str, object]]:
        """
        How each service-principal owner among `executions` is shown, by principal ID.

        A principal an approved CI access request created (in the execution's
        Project) is shown as that request's repository, workflow and ref. Anyone
        else is shown by the name an operator gave it. The request's ID and, on
        `detail`, the GitHub run and commit the run was submitted from and who
        requested and approved the access (named while they are members of the
        Project) are only for a caller who may see the Project's CI access
        (`ci_access`, browser sessions of Owners and Admins). No principal, trust
        policy or grant ID is ever returned.
        """
        owned = [e for e in executions if e.owner_service_principal_id is not None]
        if not owned:
            return {}
        ids = list({e.owner_service_principal_id for e in owned})
        project_id = owned[0].project_id
        with transaction(self.access.authorizer.database, None, "read CI submitters") as cursor:
            rows = cursor.execute(
                "SELECT p.id, p.name, r.id AS request_id, r.repository, r.workflow, r.ref, "
                "r.requested_by_user_id, r.decided_by_user_id "
                "FROM service_principals p "
                "LEFT JOIN ci_access_requests r "
                "ON r.service_principal_id = p.id AND r.project_id = %s "
                "WHERE p.id = ANY(%s)",
                (project_id, ids),
            ).fetchall()
            names: dict[UUID, str] = {}
            run: dict[str, Any] | None = None
            if detail and ci_access:
                people = {
                    u
                    for r in rows
                    for u in (r["requested_by_user_id"], r["decided_by_user_id"])
                    if u is not None
                }
                if people:
                    names = {
                        n["id"]: n["name"]
                        for n in cursor.execute(
                            "SELECT u.id, u.display_name AS name FROM users u "
                            "JOIN project_memberships m ON m.user_id = u.id "
                            "WHERE u.id = ANY(%s) AND m.project_id = %s "
                            "AND u.status <> 'deleted' AND u.display_name IS NOT NULL "
                            "AND (m.support_expires_at IS NULL "
                            "OR m.support_expires_at > now())",
                            (list(people), project_id),
                        ).fetchall()
                    }
                if ci_access and any(r["request_id"] for r in rows):
                    run = _ci_run(cursor, owned[0])
        shown: dict[UUID, dict[str, object]] = {}
        for row in rows:
            if row["request_id"] is None:
                shown[row["id"]] = {"name": row["name"], "ci": None}
                continue
            ci: dict[str, object] = {
                "repository": row["repository"],
                "workflow": row["workflow"].removeprefix(".github/workflows/"),
                "ref": row["ref"],
                "request_id": str(row["request_id"]) if ci_access else None,
            }
            if detail:
                ci["requested_by"] = names.get(row["requested_by_user_id"]) if ci_access else None
                ci["approved_by"] = names.get(row["decided_by_user_id"]) if ci_access else None
                ci["run_id"] = run["run_id"] if run else None
                ci["sha"] = run["sha"] if run else None
            shown[row["id"]] = {"name": None, "ci": ci}
        return shown


def _ci_run(cursor: Any, execution: Execution) -> dict[str, Any] | None:
    """
    The GitHub run and commit a service-owned execution was submitted from: the
    provenance of the service session its admission was recorded through.
    Bounded by time, so only a few audit events are read.
    """
    return cursor.execute(
        "SELECT s.provenance ->> 'run_id' AS run_id, s.provenance ->> 'sha' AS sha "
        "FROM security_audit_events e "
        "JOIN service_sessions s ON s.id = e.session_id AND s.service_principal_id = %s "
        "WHERE e.event = 'execution.admit' AND e.outcome = 'succeeded' "
        "AND e.resource_type = 'execution' AND e.resource_id = %s AND e.project_id = %s "
        "AND e.occurred_at >= %s AND e.occurred_at < %s + interval '1 hour' "
        "ORDER BY e.occurred_at, e.id LIMIT 1",
        (
            execution.owner_service_principal_id,
            execution.execution_id,
            execution.project_id,
            execution.created_at - timedelta(minutes=1),
            execution.created_at,
        ),
    ).fetchone()


def _holds_output(attempt: Attempt | None) -> bool:
    """Whether an attempt's worker log may hold the function's output or error
    text: it has a Slurm job and its worker predates
    [`outcome.SAFE_WORKER_LOG_PROTOCOL`] (or is unknown)."""
    return (
        attempt is not None
        and attempt.slurm_job_id is not None
        and not safe_worker_log(attempt.worker_protocol)
    )


def _archived_window(
    admission: RegistryAdmission,
    attempt_id: int,
    stream: str,
    rank: int | None,
    source: str,
    limit: int,
) -> LogWindow | None:
    """The end of an archived log (`source` `archive`) or of its excerpt."""
    archive = admission.archive
    assert archive is not None
    read = archive.log_window if source == "archive" else archive.excerpt_window
    return read(attempt_id, stream, rank, offset=None, limit=limit)


def _build_log_view(
    admission: RegistryAdmission,
    job_id: int,
    *,
    limit: int,
    state: str,
    live: bool,
    attempt_id: int | None = None,
    fallback: Callable[[], str | None] | None = None,
    in_attempt: tuple[str, int] | None = None,
) -> LogView:
    """
    The redacted end of an environment build's log as the Console shows it (#288):
    from its first whole line, and while `live`, without a last line still being
    written. A finished build's missing file is read from the run archive, when
    `fallback` (after recording the read) names a source for it. `in_attempt` is
    the attempt whose own directory holds the log, as the build was submitted.
    """
    window = admission.backend.read_log_window(
        job_id, limit=limit, job="environment", in_attempt=in_attempt
    )
    source = "cluster"
    if window is None and not live and fallback is not None and attempt_id is not None:
        found = fallback()
        if found is not None:
            source = found
            window = _archived_window(admission, attempt_id, "build", None, source, limit)
    if window is None:
        return LogView(
            "not_yet_written" if live else "missing",
            state=state,
            terminal=not live,
            slurm_job_id=job_id,
            stream="build",
        )
    data = window.data
    if window.offset > 0:
        # Shown from the first whole line, so no part of a line (or of a secret
        # registered line by line) starts the text.
        cut = data.find(b"\n")
        skipped = cut + 1 if cut >= 0 else len(data)
        data = data[skipped:]
        offset = window.offset + skipped
    else:
        offset = 0
    if live and data and not data.endswith(b"\n"):
        # A live job may be mid-write: its last line (perhaps part of a secret)
        # waits for the next read.
        cut = data.rfind(b"\n")
        data = data[: cut + 1] if cut >= 0 else b""
    text = redact(data.decode("utf-8", errors="replace"))
    return LogView(
        "available",
        text,
        offset,
        window.size,
        state=state,
        terminal=not live,
        slurm_job_id=job_id,
        stream="build",
        source=source,
    )


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _owner(
    execution: Execution,
    member: bool,
    name: str | None,
    visible: bool,
    service: dict[str, object] | None = None,
) -> dict[str, object] | None:
    """
    Who owns it, as `ListExecutions` shows it: a User only while still a member;
    a service principal as its CI access (`ci`) or its operator-given name.
    """
    if not visible:
        return None
    if execution.owner_user_id is None:
        service = service or {}
        return {
            "kind": "service",
            "user_id": None,
            "name": service.get("name"),
            "ci": service.get("ci"),
        }
    if not member:
        return {"kind": "user", "user_id": None, "name": None}
    return {"kind": "user", "user_id": str(execution.owner_user_id), "name": name or None}


def _resources(execution: Execution, attempt: Attempt | None) -> dict[str, object]:
    """The job's shape: as the latest attempt resolved it, else as requested."""
    resolved = attempt.options if attempt is not None else {}
    requested = execution.requested_options
    shown: dict[str, object] = {}
    for name in _RESOURCES:
        option = resolved.get(name)
        value = option.value if option is not None else requested.get(name)
        if value not in (None, ""):
            shown[name] = value
    return shown


def _row(
    execution: Execution,
    attempt: Attempt | None,
    download: PackageDownload | None = None,
    *,
    owner: dict | None,
    mine: bool,
    matched_attempt: int = 0,
) -> dict[str, Any]:
    status = execution_status(execution, attempt, "recorded")
    finished = attempt.finished_at if attempt is not None else execution.finished_at
    return {
        "execution_id": execution.execution_id,
        "kind": execution.kind,
        "detached": bool(execution.requested_options.get("detached")),
        "state": status.state,
        "stage": (
            preparation_stage(execution.kind, attempt, download) if attempt is not None else ""
        ),
        "package_download": _download(download),
        "terminal": status.terminal,
        "attempt": status.attempt or None,
        "slurm_job_id": status.slurm_job_id or None,
        "error_kind": status.error_kind or None,
        "cancel_requested": status.cancel_requested,
        "created_at": _iso(execution.created_at),
        "submitted_at": _iso(attempt.submitted_at if attempt is not None else None),
        "finished_at": _iso(finished),
        "resources": _resources(execution, attempt),
        "function": _function(attempt),
        "python_version": attempt.call.python_version if attempt is not None else None,
        "owner": owner,
        "mine": mine,
        # The attempt whose job ID was searched (0: none); `attempt` is the latest.
        "matched_attempt": matched_attempt,
    }


def _match(row: ListedExecution, project_name: str) -> dict[str, object]:
    """
    A run a lookup found: where it is and what it is, as a listing shows it, and
    nothing else. No owner, error text, Slurm account, options or resources.
    """
    return {
        "project_id": str(row.execution.project_id),
        "project_name": project_name,
        "execution_id": row.execution.execution_id,
        "state": execution_status(row.execution, row.attempt, "recorded").state,
        "function": _function(row.attempt),
        "created_at": _iso(row.execution.created_at),
        "attempt": row.attempt.attempt_number,
        "matched_attempt": row.matched_attempt,
    }


def _attempt(
    execution: Execution,
    attempt: Attempt,
    accounting: AttemptAccounting | None = None,
    build: EnvironmentBuild | None = None,
    download: PackageDownload | None = None,
    selection: EnvironmentSelection | None = None,
    *,
    output: bool = False,
    operator: bool = False,
) -> dict[str, object]:
    status = execution_status(execution, attempt, "recorded")
    # A member sees a build failure attributed to the operator as such, and any other build
    # log without the lines meant for operators; a Platform administrator sees it all (#427).
    member = output and not operator
    hidden = member and operator_side_build_failure(attempt.error_message)
    message = operator_side_build_message(execution.execution_id) if hidden else None
    return {
        "attempt": attempt.attempt_number,
        "state": status.state,
        "stage": preparation_stage(execution.kind, attempt, download),
        "package_download": _download(download),
        "slurm_job_id": attempt.slurm_job_id,
        "slurm_state": attempt.slurm_state,
        "error_kind": attempt.error_kind,
        "error_message": (message or attempt.error_message) if output else None,
        "created_at": _iso(attempt.created_at),
        "sbatch_started_at": _iso(attempt.sbatch_started_at),
        "worker_sbatch_at": _iso(attempt.worker_sbatch_at),
        "submitted_at": _iso(attempt.submitted_at),
        "finished_at": _iso(attempt.finished_at),
        "cancel_requested_at": _iso(attempt.cancel_requested_at),
        "cancel_signalled_at": _iso(attempt.cancel_signalled_at),
        "nodes": list(attempt.nodes),
        "environment_digest": attempt.environment_digest,
        "runtime_digest": attempt.runtime_digest,
        "source_digest": attempt.source_digest,
        "worker_protocol": attempt.worker_protocol,
        "function": _function(attempt),
        "python_version": attempt.call.python_version,
        "resources": _resources(execution, attempt),
        "accounting": _accounting(accounting),
        "environment_build": _build(
            build, output=output, member=member, execution_id=execution.execution_id
        ),
        # Validated metadata (constant reason phrases/codes, node numbers, NCCL
        # variable names only), visible under `run.read`; no user code, log content,
        # hostnames, image paths, interface names, topology lines or NCCL values.
        "interconnect": attempt.interconnect,
        "rebuild_notice": _notice(selection, output=output),
    }


def _download(download: PackageDownload | None) -> dict[str, object] | None:
    """How far the packages of a waiting attempt are; `None` for any other."""
    if download is None:
        return None
    return {
        "phase": download.phase,
        "files": download.files,
        "files_done": download.files_done,
        "bytes": download.bytes,
        "bytes_done": download.bytes_done,
    }


def _notice(selection: EnvironmentSelection | None, *, output: bool) -> dict[str, object] | None:
    """That an attempt's environment can't be built again; `None` without a notice. The
    `names` are part of the run's output: `None` unless `output`."""
    notice = rebuild_notice(selection, names=output)
    if notice is None:
        return None
    return {
        "environment_id": notice.environment_id,
        "packages": notice.packages,
        "names": list(notice.names) if output else None,
    }


def _build(
    build: EnvironmentBuild | None, *, output: bool, member: bool = False, execution_id: str = ""
) -> dict[str, object] | None:
    """
    An attempt's environment build step; `None` when none is recorded. Its
    `failure_reason` and `log_tail` are part of the run's output (#234, #338), so
    they are `None` unless `output` (the caller may read the output). For a `member`
    (who is not a Platform administrator, #427), a failure attributed to the operator is
    [`backends.slurm.operator_side_build_message`] without a log tail, and any other log
    tail loses its lines meant for operators.
    """
    if build is None:
        return None
    reason, tail = (build.failure_reason, build.log_tail) if output else (None, None)
    if member and operator_side_build_failure(reason):
        reason, tail = operator_side_build_message(execution_id), None
    elif member:
        tail = member_build_log(tail)
    return {
        "source": build.source,
        "state": build.state,
        "slurm_job_id": build.slurm_job_id,
        "environment_id": build.environment_id,
        "queued_at": _iso(build.queued_at),
        "started_at": _iso(build.started_at),
        "finished_at": _iso(build.finished_at),
        "failure_reason": reason,
        "log_tail": tail,
    }


def _accounting(accounting: AttemptAccounting | None) -> dict[str, object] | None:
    """
    An attempt's stored Slurm accounting (#263), or `None` when it was never
    queued. Its raw record, which names the Slurm account and the HPC user, never
    reaches the browser, whatever the caller's role.
    """
    if accounting is None:
        return None
    return {
        "status": accounting.status,
        "slurm_state": accounting.slurm_state,
        "exit_code": accounting.exit_code,
        "submit_time": _iso(accounting.submit_time),
        "start_time": _iso(accounting.start_time),
        "end_time": _iso(accounting.end_time),
        "queue_wait_seconds": accounting.queue_wait_seconds,
        "elapsed_seconds": accounting.elapsed_seconds,
        "alloc_tres": accounting.alloc_tres,
        "alloc_cpus": accounting.alloc_cpus,
        "alloc_memory_mb": accounting.alloc_memory_mb,
        "alloc_gpus": accounting.alloc_gpus,
        "gpu_type": accounting.gpu_type,
        "node_list": accounting.node_list,
        "total_cpu_seconds": accounting.total_cpu_seconds,
        "max_rss_bytes": accounting.max_rss_bytes,
        # The logical type gpu_type maps to in the operator's inventory (#192).
        "observed_gpu_type": accounting.observed_gpu_type,
        "observed_inventory_version": accounting.observed_inventory_version,
    }


def _function(attempt: Attempt | None) -> dict[str, str] | None:
    """The called function's name as the attempt recorded it, or `None` (not recorded)."""
    if attempt is None or attempt.call.function_name is None:
        return None
    return {"module": attempt.call.function_module or "", "qualname": attempt.call.function_name}


def _bound(value: str | None, name: str) -> datetime | None:
    if not value:
        return None
    try:
        bound = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{name} must be an ISO 8601 time with a UTC offset") from None
    if bound.tzinfo is None:
        raise ValueError(f"{name} must carry a UTC offset")
    return bound


def _states(handler: _Handler) -> tuple[str, ...]:
    raw = handler._query_value("state") or ""
    states = tuple(s for s in raw.split(",") if s)
    if any(s not in STATES for s in states):
        raise ValueError(f"state must be among {', '.join(STATES)}")
    return states


def project_executions_api(handler: _Handler, method: str, parts: list[str], who: Principal):
    """Routes `/api/projects/<id>/executions[/<eid>[/logs|/cancel]]`."""
    try:
        pid = UUID(parts[0])
    except ValueError:
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        return
    eid = parts[2] if len(parts) > 2 else None
    if eid is not None and not _EXECUTION_ID.fullmatch(eid):
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        return
    shape = tuple("{eid}" if i == 2 else part for i, part in enumerate(parts[1:], 1))
    if not handler._route(method, _ROUTES.get(shape)):
        return
    service = handler.app.executions
    with _refusals(handler, eid):
        if service is None:
            raise ExecutionsUnavailableError
        if shape == ("executions",):
            _list(handler, service, who, pid)
        elif shape == ("executions", "{eid}"):
            assert eid is not None
            handler._json(HTTPStatus.OK, service.detail(who, pid, eid))
        elif shape == ("executions", "{eid}", "logs"):
            assert eid is not None
            _log(handler, service, who, pid, eid)
        elif shape == ("executions", "{eid}", "build-log"):
            assert eid is not None
            _log(handler, service, who, pid, eid, build=True)
        else:
            assert eid is not None
            handler._json(HTTPStatus.OK, service.cancel(who, pid, eid))


def execution_lookup_api(handler: _Handler, method: str, path: str, who: Principal):
    """Routes `GET /api/executions/lookup?q=...`: a run by job ID or Execution ID."""
    if not handler._route(method, ("GET",) if path == LOOKUP_PATH else None):
        return
    service = handler.app.executions
    if service is None:
        handler._json(HTTPStatus.CONFLICT, {"error": "executions_unavailable"})
        return
    try:
        answer = service.lookup(who, handler._query_value("q") or "")
    except ValueError as exc:
        # Fixed messages: the query is never echoed back or logged.
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
        return
    except ExecutionsUnavailableError:
        handler._json(HTTPStatus.CONFLICT, {"error": "executions_unavailable"})
        return
    except ListingTimeoutError:
        handler._json(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {
                "error": "listing_timeout",
                "message": "The search read too much history. In the Project's Executions, "
                "search again with a start time.",
            },
        )
        return
    except DatabaseUnavailableError:
        handler._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "unavailable"})
        return
    handler._json(HTTPStatus.OK, answer)


@contextmanager
def _refusals(handler: _Handler, eid: str | None):
    """Answers the refusals of the Executions routes in their JSON error format."""
    try:
        yield
    except RateLimitedError as exc:
        retry = max(1, round(exc.retry_after))
        handler._json(
            HTTPStatus.TOO_MANY_REQUESTS,
            {"error": "rate_limited", "limit": "user", "retry_after": retry},
            headers={"Retry-After": str(retry)},
        )
    except ExecutionsUnavailableError:
        handler._json(HTTPStatus.CONFLICT, {"error": "executions_unavailable"})
    except LogRefusedError as exc:
        handler._json(HTTPStatus.CONFLICT, {"error": exc.reason, "message": str(exc)})
    except ListingTimeoutError:
        handler._json(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {"error": "listing_timeout", "message": "Narrow the listing with a start time."},
        )
    except DatabaseUnavailableError:
        handler._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "unavailable"})
    except ArchiveError as exc:
        logger.error("Run archive not read execution_id=%s: %s", eid, exc)
        handler._json(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {"error": "archive_unavailable", "message": "The run archive could not be read now."},
        )
    except InfrastructureError as exc:
        logger.warning("Execution log not read execution_id=%s kind=%s", eid, exc.kind)
        handler._json(
            HTTPStatus.SERVICE_UNAVAILABLE,
            {
                "error": "hpc_unreachable",
                "message": "The HPC login node could not be reached; nothing was read.",
            },
        )


def _list(handler: _Handler, service: ExecutionConsole, who: Principal, pid: UUID) -> None:
    raw_limit = handler._query_value("limit")
    try:
        limit = int(raw_limit) if raw_limit else LIST_LIMIT
        states = _states(handler)
        after = _bound(handler._query_value("created_after"), "created_after")
        before = _bound(handler._query_value("created_before"), "created_before")
        page = handler._query_value("page_token") or None
        if not 1 <= limit <= MAX_LIST_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIST_LIMIT}")
        search = _search(handler)
    except ValueError as exc:
        # Fixed messages: a caller's value is never echoed back or logged.
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
        return
    try:
        answer = service.list(
            who,
            pid,
            limit=limit,
            states=states,
            created_after=after,
            created_before=before,
            page=page,
            mine=handler._query_value("mine") in ("1", "true"),
            search=search,
        )
    except ValueError as exc:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
        return
    handler._json(HTTPStatus.OK, answer)


def _search(handler: _Handler) -> Search:
    """
    The search filters of a listing request (`q`, `job_id`, `name`, `partition`,
    `submitter`, `gpu_type`, `environment_digest`), validated. A `job_id` must be
    an integer in decimal; `gpu_type` and `environment_digest` must be exact
    recorded values (`Search.build` refuses the rest).

    Raises:
        ValueError: For an invalid filter, with a fixed message.
    """
    raw_job = handler._query_value("job_id")
    if raw_job is not None and not (len(raw_job) <= 19 and raw_job.isascii() and raw_job.isdigit()):
        raise ValueError("job_id must be a positive integer")
    return Search.build(
        query=handler._query_value("q") or "",
        slurm_job_id=int(raw_job) if raw_job else None,
        name=handler._query_value("name") or "",
        partition=handler._query_value("partition") or "",
        owner_user_id=handler._query_value("submitter") or None,
        gpu_type=handler._query_value("gpu_type") or "",
        environment_digest=handler._query_value("environment_digest") or "",
    )


def _log(
    handler: _Handler,
    service: ExecutionConsole,
    who: Principal,
    pid: UUID,
    eid: str,
    *,
    build: bool = False,
) -> None:
    download = handler._query_value("download") in ("1", "true")
    limit = SlurmBackend.MAX_LOG_BYTES if download else LOG_VIEW_BYTES
    if build:
        view = service.build_log(who, pid, eid, limit=limit)
        stream = "build"
    else:
        stream = handler._query_value("stream") or "output"
        raw_rank = handler._query_value("rank")
        try:
            if stream not in LOG_STREAMS:
                raise ValueError(f"stream must be one of {', '.join(LOG_STREAMS)}")
            rank = None
            if raw_rank:
                if not raw_rank.isascii() or not raw_rank.isdigit() or len(raw_rank) > 7:
                    raise ValueError(f"rank must be an integer from 0 to {MAX_RANK}")
                rank = int(raw_rank)
                if rank > MAX_RANK:
                    raise ValueError(f"rank must be an integer from 0 to {MAX_RANK}")
            view = service.log(who, pid, eid, limit=limit, stream=stream, rank=rank)
        except ValueError as exc:
            handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
            return
    if download:
        if view.status != "available":
            handler._json(HTTPStatus.NOT_FOUND, {"error": "log_unavailable", "status": view.status})
            return
        head = (
            f"[Nest: the first {view.offset} bytes of this log are not included]\n"
            if view.truncated
            else ""
        )
        handler._send(
            HTTPStatus.OK,
            head + view.text,
            {"Content-Disposition": f'attachment; filename="execution-{eid}-{stream}.log"'},
            content_type="text/plain; charset=utf-8",
        )
        return
    handler._json(
        HTTPStatus.OK,
        {
            "status": view.status,
            "text": view.text,
            "offset": view.offset,
            "size": view.size,
            "truncated": view.truncated,
            "limit": limit,
            "state": view.state,
            "terminal": view.terminal,
            "slurm_job_id": view.slurm_job_id,
            "stream": view.stream,
            "rank": view.rank,
            "source": view.source,
        },
    )
