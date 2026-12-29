"""
Authentication and authorization for the gRPC execution service.

[`authz.ExecutionAccess`] is the Controller's one check for every execution RPC. It
authenticates the caller by a Nest CLI session's access token, then applies the
same [`authz.Authorizer`] the Projects API uses, so a Run is submitted, read or
cancelled only by someone the Project policy and the Provider allow:

| RPC | Action | Project |
| --- | --- | --- |
| `Execute`, `ExecuteDistributed`, `SubmitJob` | `run.submit` | `x-nest-project-id` metadata |
| `GetJobStatus` | `run.read` | the job's recorded Project |
| `CancelJob` | `run.cancel` (own Runs only) | the job's recorded Project |
| `ListEligibleProjects` | `run.submit`, evaluated without recording | each of the caller's Projects |
| `SubmitExecution`, `SubmitDistributed` | `run.submit` | `x-nest-project-id` metadata |
| `GetExecution`, `GetExecutionResult` | `run.read` | the execution's recorded Project |
| `GetExecutionLog` | `run.read`, each allowed read recorded | the execution's recorded Project |
| `CancelExecution` | `run.cancel` (own Runs only) | the execution's recorded Project |
| `ListExecutions` | `run.read` | `x-nest-project-id` metadata |
| `ListPartitions` | `run.read` | `x-nest-project-id` metadata |
| `ListGpuTypes` | `run.read` | `x-nest-project-id` metadata |
| `GetProjectLimits` | `run.read` | `x-nest-project-id` metadata |
| `GetCapabilities` | A session only: it lists the Controller's request features and served Platform | None |

Every operation that reaches the HPC Platform (a Slurm submission on the
Controller's legacy path, a status query, a cancellation) also needs the
Controller's served Platform to be eligible for the Project now, checked by
[`authz.PlatformCatalog.authorize_platform_action`] after the Project check: an
active Platform granted to the live Project. A revoked grant or a disabled
Platform is refused from the next call on, and answered as not found.

A job with no recorded Project, or one in a Project the caller cannot see, is
answered as not found. Submissions and cancellations, allowed or refused, and
every other refusal are recorded in the security audit log (see [`audit.AuditLog`]).

A service principal's token (B09, see [`authz.ServiceAccess`]) is recognized and
authorized by its grants instead of a role (D10):

| RPC | Grant | Scope |
| --- | --- | --- |
| `Execute` (registry path), `SubmitExecution` | `run.submit` | `x-nest-project-id` and the served Platform |
| `GetExecution`, `GetExecutionResult` | `run.read` | executions it submitted, on the served Platform |
| `GetExecutionLog` | `run.read`, each allowed read recorded | executions it submitted, on the served Platform |
| `CancelExecution` | `run.cancel` | executions it submitted, on the served Platform |
| `ListExecutions` | `run.read` | executions it submitted in `x-nest-project-id`, on the served Platform |
| `ListEligibleProjects` | `run.submit` | its granted Projects, evaluated without recording |
| `GetProjectLimits` | `run.read` | `x-nest-project-id` and the served Platform; the Project's totals, every owner's attempts included |
| `GetCapabilities` | None: the session alone | None |

Every other RPC (`SubmitJob`, `GetJobStatus`, `CancelJob`, `ExecuteDistributed`,
`SubmitDistributed`, `ListPartitions`, `ListGpuTypes`, and `Execute` off the Execution Registry) refuses a service session with `PERMISSION_DENIED` and
`nest-error-kind: noninteractive_auth_unavailable`, recorded in the audit log,
whatever it was granted.

A Nest session is not an HPC credential: the Controller still submits every job
with its own configured Provider credentials, and Slurm and UNIX permissions on
the cluster are unchanged by anything here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from .._logging import get_logger
from ..audit import AuditLog
from ..config import ALL_PROJECTS
from ..db._transaction import transaction
from ..db.accounts import SlurmAccountStore
from ..db.api_tokens import is_api_token
from ..db.approvals import ProviderApprovalStore
from ..db.connection import Database
from ..db.hpc_access import HPCAccessStore
from ..db.identity import hash_token
from ..db.projects import LIVE_MEMBERSHIP
from ..db.sessions import SessionStore
from ..errors import AUTHORIZATION_METADATA, PROJECT_METADATA
from .accounts import AccountResolutionError, HPCIdentity, resolve_account
from .hpc_access import AuthorityRefusedError
from .platforms import PlatformCatalog
from .policy import Action, Decision, Principal, Target, decide, session_allows
from .service import AccessDeniedError, Authorizer, ProviderAuthority, is_platform_admin
from .workload import ServiceAccess, ServiceCaller, ServiceDeniedError, is_service_token

logger = get_logger("nest.authz.execution")

__all__ = [
    "AUTHORIZATION_METADATA",
    "ELIGIBILITY_REASONS",
    "MAX_ELIGIBLE_PROJECTS",
    "PROJECT_METADATA",
    "AllowedProjects",
    "DatabaseProviderApprovals",
    "EligibleProject",
    "ExecutionAccess",
    "JobAccess",
    "ProjectEligibility",
    "ProjectRequiredError",
    "ServicePrincipalCall",
    "UnauthenticatedError",
]


class UnauthenticatedError(Exception):
    """
    The call carried no accepted Nest session. The message never contains a token.

    Attributes:
        reason (`str`): `missing_token`, `malformed_token` or `invalid_token`.
    """

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"Authentication required: {reason}")


class ServicePrincipalCall(Exception):
    """
    The call was authenticated as a service principal, not a User.

    Attributes:
        caller ([`authz.ServiceCaller`]): Who called.
    """

    def __init__(self, caller: ServiceCaller):
        self.caller = caller
        super().__init__("The caller is a service principal")


SERVICE_RPC_ACTIONS = {
    "Execute": "run.submit",
    "SubmitJob": "run.submit",
    "GetJobStatus": "run.read",
    "CancelJob": "run.cancel",
    "ListEligibleProjects": "run.submit",
    "SubmitExecution": "run.submit",
    "GetExecution": "run.read",
    "GetExecutionResult": "run.read",
    "GetExecutionLog": "run.read",
    "CancelExecution": "run.cancel",
    "ExecuteDistributed": "run.submit",
    "SubmitDistributed": "run.submit",
    "GetCapabilities": "run.read",
    "ListExecutions": "run.read",
    "ListPartitions": "run.read",
    "ListGpuTypes": "run.read",
    "GetProjectLimits": "run.read",
    "CreateFileSet": Action.FILE_SET_CREATE,
    "GetFileSet": Action.FILE_SET_SEE,
    "PutFileSetPage": Action.FILE_SET_PAGE_PUT,
    "GetFileSetUploadLinks": Action.FILE_SET_PAGE_PUT,
    "GetFileSetMissingFiles": Action.FILE_SET_PAGE_PUT,
    "SealFileSet": Action.FILE_SET_SEAL,
    "ListFileSets": Action.FILE_SET_SEE,
    "GetFileSetPages": Action.FILE_SET_READ,
    "GetFileSetFiles": Action.FILE_SET_READ,
    "GetFileSetDownloadLinks": Action.FILE_SET_READ,
    "SetFileSetKept": Action.FILE_SET_KEEP,
    "GetProjectFileDays": Action.PROJECT_READ,
    "DeleteFileSet": Action.FILE_SET_DELETE,
}
"""The audit event recorded when a service principal calls each RPC.

Each row is the action the call asks for, so a service principal refused and
a User refused get the same event. `GetFileSet` asks to see a file set
(`file_set.see`); the right to read a file set only decides whether its label
is shown."""


class ProjectRequiredError(ValueError):
    """A submission named no Project, or not a valid Project ID."""


class AllowedProjects:
    """
    The Controller's [`authz.ProviderAuthority`] with `NEST_PROVIDER_APPROVALS=environment`:
    its Provider accepts Runs from the Projects the operator listed in
    `NEST_PROVIDER_ALLOWED_PROJECTS`.

    Every job still runs as the Controller's single configured HPC account, so the
    approval is the operator's, per Project. No Project role grants it.

    With `revocations`, a revocation recorded in the database
    ([`db.ProviderApprovalStore.revoke`]) refuses new submissions even for a listed
    Project, checked at every submission. The database never approves anything in
    this mode, so a stale or restored list can never regrant revoked access, and
    if the database cannot answer the submission is refused. Cancelling one's own
    Run only needs the list.

    Args:
        projects (`Iterable[str]`): Project IDs, or `"*"` for every Project.
        revocations ([`db.ProviderApprovalStore`], *optional*): Where recorded
            revocations are read. The Controller always passes one.
    """

    def __init__(self, projects: Iterable[str], revocations: ProviderApprovalStore | None = None):
        items = set(projects)
        self.everyone = ALL_PROJECTS in items
        self.projects = frozenset(UUID(p) for p in items if p != ALL_PROJECTS)
        self.revocations = revocations

    def permits(
        self, principal: Principal, project_id: UUID, action: Action, provider: str | None
    ) -> bool:
        if not (self.everyone or project_id in self.projects):
            return False
        if action == Action.RUN_SUBMIT and self.revocations is not None:
            return not self.revocations.is_revoked(provider, project_id)
        return True

    def permitted(
        self, project_ids: Iterable[UUID], action: Action, provider: str | None
    ) -> set[UUID]:
        """[`authz.AllowedProjects.permits`] for several Projects, in one query."""
        listed = [p for p in project_ids if self.everyone or p in self.projects]
        if action == Action.RUN_SUBMIT and self.revocations is not None:
            revoked = self.revocations.revoked_projects(provider, listed)
            return {p for p in listed if p not in revoked}
        return set(listed)


class DatabaseProviderApprovals:
    """
    The Controller's [`authz.ProviderAuthority`] with `NEST_PROVIDER_APPROVALS=database`:
    its Provider accepts Runs from the Projects approved for it in PostgreSQL
    (`provider_project_approvals`, see [`db.ProviderApprovalStore`]).

    Every check reads the database now; nothing is cached, so a grant or a
    revocation applies from the next submission on every Controller replica
    sharing the database, with no restart. When the database cannot answer, the
    check raises [`db.DatabaseError`] and the caller refuses (fail closed): it is
    never treated as approved.

    `run.submit` needs a current approval. `run.cancel` needs only that the
    Project has an approval record, current or revoked, for this Provider: a
    revocation stops new submissions but still lets a member cancel their own
    existing Run. Everything else `run.cancel` needs is unchanged (the member's
    role, being the Run's submitter, the job recorded for the Project on the
    served Platform, and that Platform still granted), and a Project never
    approved cannot cancel anything.

    Args:
        database ([`db.Database`]): Open database.
    """

    def __init__(self, database: Database):
        self.store = ProviderApprovalStore(database)

    def permits(
        self, principal: Principal, project_id: UUID, action: Action, provider: str | None
    ) -> bool:
        if action == Action.RUN_CANCEL:
            return self.store.has_record(provider, project_id)
        return self.store.is_approved(provider, project_id)

    def permitted(
        self, project_ids: Iterable[UUID], action: Action, provider: str | None
    ) -> set[UUID]:
        """[`authz.DatabaseProviderApprovals.permits`] for `run.submit`, in one query."""
        pids = list(project_ids)
        if action == Action.RUN_CANCEL:
            return {p for p in pids if self.store.has_record(provider, p)}
        return self.store.approved_projects(provider, pids)


MAX_ELIGIBLE_PROJECTS = 200
"""Most Projects [`authz.ExecutionAccess.eligible_projects`] returns in one answer."""


@dataclass(frozen=True)
class EligibleProject:
    """
    A Project the caller may submit to on this Controller now.

    Attributes:
        id (`UUID`): The Project.
        name (`str`): Its display name (not unique).
        role (`str`): The caller's role in it.
    """

    id: UUID
    name: str
    role: str


ELIGIBILITY_REASONS = ("controller", "role", "provider", "platform", "account")
"""Why a Project is not eligible on this Controller, in the order they are checked:
the Controller serves no Platform, the caller's role may not submit, the Provider
does not permit the Project, the served Platform is not granted to it, or a
submission naming no Slurm account would get none."""


@dataclass(frozen=True)
class ProjectEligibility:
    """
    One of the caller's Projects and whether this Controller would accept a
    submission from it now (G02c), for the Management Console.

    Attributes:
        id (`UUID`): The Project.
        name (`str`): Its display name (not unique).
        role (`str`): The caller's role in it.
        reasons (`tuple[str, ...]`): Every unmet requirement, from
            [`authz.ELIGIBILITY_REASONS`]; empty when eligible. Never an account name.
    """

    id: UUID
    name: str
    role: str
    reasons: tuple[str, ...] = ()

    @property
    def eligible(self) -> bool:
        """Whether nothing is missing."""
        return not self.reasons


@dataclass(frozen=True)
class JobAccess:
    """
    An authorized job operation.

    Attributes:
        principal ([`authz.Principal`]): The caller.
        project_id (`UUID`): The job's Project.
        record (`dict`): The job's record.
    """

    principal: Principal
    project_id: UUID
    record: Mapping[str, Any]


def _metadata(metadata: Iterable[tuple[str, str | bytes]], key: str) -> list[str]:
    return [
        value.decode(errors="replace") if isinstance(value, bytes) else value
        for name, value in metadata
        if name.lower() == key
    ]


class ExecutionAccess:
    """
    Authenticates and authorizes execution RPCs.

    Args:
        database ([`db.Database`]): Open database with sessions and Projects.
        providers ([`authz.ProviderAuthority`]): Provider policy for Run actions.
        provider_id (`str`, *optional*): The Provider the Controller submits to,
            recorded with each decision.
        platform_id (`UUID`, *optional*): The catalog ID of the HPC Platform the
            Controller submits to (see [`controller.environment_platform_id`]).
            Without one, every Platform-bound operation is refused.
        audit ([`audit.AuditLog`], *optional*): Defaults to one on `database`.
        workload (`bool`): Whether CI workload identity is enabled
            (`NEST_WORKLOAD_OIDC_AUDIENCE`). Without it, every service token is
            refused as unauthenticated, as though it never existed.
        service_execution (`bool`): Whether service principals' `run.*` grants
            are honoured (`NEST_SERVICE_EXECUTION=enabled`, D10). Without it, every
            RPC refuses an authenticated service session with
            `noninteractive_auth_unavailable`, whatever was granted.
    """

    def __init__(
        self,
        database: Database,
        providers: ProviderAuthority,
        *,
        provider_id: str | None = None,
        platform_id: UUID | None = None,
        audit: AuditLog | None = None,
        workload: bool = False,
        service_execution: bool = False,
    ):
        self.service_execution = workload and service_execution
        self.database = database
        self.audit = audit or AuditLog(database)
        self.authorizer = Authorizer(database, providers, self.audit)
        self.platforms = PlatformCatalog(database, self.audit)
        self.accounts = SlurmAccountStore(database)
        self.authority = HPCAccessStore(database)
        self.platform_id = platform_id
        self.sessions = SessionStore(database)
        self.services = ServiceAccess(database, self.audit) if workload else None
        self.provider_id = provider_id
        self._log_only = AuditLog(None)

    def is_platform_admin(self, principal: Principal) -> bool:
        """
        Whether `principal` is an active `platform_admin` now, read from the database.
        For choosing how much of an answer to show, so a `False` is not recorded.

        Raises:
            [`errors.DatabaseUnavailableError`]: If the role cannot be read.
        """
        with transaction(self.database, None, "read the platform_admin role") as cursor:
            return is_platform_admin(cursor, principal.user_id)

    def authorize_platform_log(
        self,
        principal: Principal,
        record: Mapping[str, Any] | None,
        execution_id: str,
        *,
        read: str,
        audited: Mapping[str, object] | None = None,
        holds_output: bool = False,
    ) -> JobAccess:
        """
        Checks a read reserved for Platform administrators: an execution's whole
        worker job log (#287) or its environment build log (#288).

        The caller must be allowed to open the execution (`run.read`, as
        [`authz.ExecutionAccess.authorize_execution`]: a non-member, including a
        platform administrator outside the Project, is refused as not found; a
        platform administrator joins with support access first), have a session
        that may read sensitive artifacts, and be an active `platform_admin` now,
        read from the database. Their Project role does not matter otherwise
        (#430): a Viewer or a Member who did not submit the run reads these logs
        too, though not the run's output. A missing role is
        `platform_admin_required`, recorded as a refused `artifact.read_sensitive`
        with `read`.

        Args:
            read (`str`): `worker_log` or `build_log`, recorded with a refusal.
            audited (`Mapping[str, object]`, *optional*): Also record the allowed
                read (`run.read`, `succeeded`, with these details), and refuse it
                if the record cannot be written. The record says whether the
                caller's Project role would also have allowed the run's output
                (`platform_admin_only` is `true` when only the platform role
                allowed this read).
            holds_output (`bool`, *optional*): The log may hold the run's output
                or error text: the worker log of an attempt whose worker predates
                [`outcome.SAFE_WORKER_LOG_PROTOCOL`]. Then the caller also needs
                `artifact.read_sensitive`, as for the output itself (`role`
                otherwise, recorded with `read`).

        Raises:
            [`authz.AccessDeniedError`]: Not found, the session's reason,
                `platform_admin_required`, or `role` for a log that holds the
                output.
            [`errors.DatabaseUnavailableError`]: If the role cannot be read, or a
                required record cannot be written.
        """
        ident = {"execution_id": execution_id}
        access = self._authorize_run(
            principal, Action.RUN_READ, record, ("execution", execution_id), ident
        )
        project_id = access.project_id
        details: dict[str, object] = {"provider": self.provider_id, **ident, "read": read}
        session = session_allows(principal, Action.ARTIFACT_READ_SENSITIVE)
        if not session:
            self.authorizer.denied(
                principal, str(Action.ARTIFACT_READ_SENSITIVE), project_id, session.reason, details
            )
            raise AccessDeniedError(Action.ARTIFACT_READ_SENSITIVE, session)
        with transaction(self.database, None, "read the platform_admin role") as cursor:
            allowed = is_platform_admin(cursor, principal.user_id)
        if not allowed:
            decision = Decision(False, "platform_admin_required")
            self.authorizer.denied(
                principal,
                str(Action.ARTIFACT_READ_SENSITIVE),
                project_id,
                decision.reason,
                details,
            )
            raise AccessDeniedError(Action.ARTIFACT_READ_SENSITIVE, decision)
        by_role = self.reads_output(principal, access.record)
        if holds_output and not by_role:
            decision = Decision(False, "role")
            self.authorizer.denied(
                principal,
                str(Action.ARTIFACT_READ_SENSITIVE),
                project_id,
                decision.reason,
                {**details, "holds_output": True},
            )
            raise AccessDeniedError(Action.ARTIFACT_READ_SENSITIVE, decision)
        if audited is not None:
            self._record(
                Action.RUN_READ,
                "succeeded",
                principal,
                project_id,
                resource=("execution", execution_id),
                details={
                    **ident,
                    **audited,
                    "platform_admin_only": not by_role,
                },
                required=True,
            )
        return access

    def require_legacy_authority(
        self, principal: Principal, project_id: UUID, *, execution_id: str
    ) -> None:
        """
        Checks that the stored execution authority policies (D01) of `project_id`
        on the served Platform still permit `controller_owned`, the only authority
        the legacy path (`NEST_EXECUTION_REGISTRY=legacy`) runs a Slurm job under.
        A Platform or Project policy that denies it is never bypassed by switching
        a Controller to the legacy path.

        Raises:
            [`authz.AuthorityRefusedError`]: `authority_not_permitted`, with the
                refusal recorded in the security audit log.
        """
        if self.platform_id is None:
            return
        policy = self.authority.effective_policy(project_id, self.platform_id)
        if "controller_owned" in policy.authorities:
            return
        self.audit.record(
            "execution.authority",
            "denied",
            actor_user_id=principal.user_id,
            session_id=principal.session_id,
            project_id=project_id,
            resource_type="execution",
            resource_id=execution_id,
            reason="authority_not_permitted",
            details={
                "path": "legacy",
                "authority": "controller_owned",
                "platform_id": str(self.platform_id),
                "platform_authority_policy_version": policy.platform_version,
                "project_authority_policy_version": policy.project_version,
            },
        )
        raise AuthorityRefusedError(
            "authority_not_permitted",
            "The execution authority policy of this Project on the Platform does not permit "
            "controller_owned, the only authority the legacy path runs jobs under; nothing "
            "was submitted",
            "controller_owned",
        )

    def authenticate(self, metadata: Iterable[tuple[str, str | bytes]], rpc: str) -> Principal:
        """
        The caller of a CLI session presented as `authorization: Bearer <token>`.

        A browser session's token is never accepted here, as a CLI token is never
        accepted as a browser cookie. A service session's token is never returned
        as a [`authz.Principal`]: it raises [`authz.ServicePrincipalCall`], which
        the caller must refuse with [`authz.ExecutionAccess.refuse_service`].

        Raises:
            [`authz.UnauthenticatedError`]: If no accepted session was presented.
            [`authz.ServicePrincipalCall`]: If an accepted service session was.
        """
        values = _metadata(metadata, AUTHORIZATION_METADATA)
        reason = None
        token = ""
        if not values:
            reason = "missing_token"
        elif len(values) > 1:
            reason = "malformed_token"
        else:
            scheme, _, token = values[0].partition(" ")
            token = token.strip()
            if scheme.lower() != "bearer" or not token or len(token) > 512:
                reason = "malformed_token"
        if reason is None and is_api_token(token):
            # A personal API token reads the Usage API over HTTP only (#457).
            reason = "api_token"
        if reason is None and is_service_token(token):
            caller = self.services.authenticate(token) if self.services else None
            if caller is not None:
                raise ServicePrincipalCall(caller)
            reason = "invalid_token"
        if reason is None:
            grant = self.sessions.authenticate(hash_token(token), kind="cli")
            if grant is not None:
                return Principal.from_session(grant.session)
            reason = "invalid_token"
        # Not written to the database: unauthenticated callers cannot fill it.
        self._log_only.record("auth.failed", "denied", reason=reason, details={"rpc": rpc})
        raise UnauthenticatedError(reason)

    def refuse_service(
        self, caller: ServiceCaller, rpc: str, metadata: Iterable[tuple[str, str | bytes]]
    ) -> None:
        """
        Refuses an execution RPC that service principals may not call at all
        (outside [`authz.SERVICE_EXECUTION_RPCS`], or served off the Execution
        Registry), recorded in the audit log. Always raises: nothing in the call
        (Project, Platform, mode or any other metadata) changes that.

        Raises:
            [`authz.ServiceDeniedError`]: Always, with `noninteractive_auth_unavailable`.
        """
        assert self.services is not None, "only an authenticated service caller is refused"
        try:
            project_id: UUID | None = self.project_of(metadata)
        except ProjectRequiredError:
            project_id = None
        self.services.refuse_hpc(
            caller,
            SERVICE_RPC_ACTIONS.get(rpc, "run.read"),
            project_id=project_id,
            details={"rpc": rpc, "provider": self.provider_id},
        )

    def _require_services(self) -> ServiceAccess:
        assert self.services is not None, "only an authenticated service caller is authorized"
        return self.services

    def _provider_permitted(self, project_id: UUID, action: Action) -> bool:
        """
        Whether the Controller's Provider policy accepts `action` from the Project,
        for a service principal: the batched form of
        [`authz.ProviderAuthority.permits`], which reads no User. A Provider policy
        without one refuses every service principal (deny by default).
        """
        batch = getattr(self.authorizer.providers, "permitted", None)
        if not callable(batch):
            return False
        return project_id in batch([project_id], action, self.provider_id)

    def authorize_service_submit(
        self,
        caller: ServiceCaller,
        project_id: UUID,
        *,
        execution_id: str,
        details: Mapping[str, object] | None = None,
    ) -> None:
        """
        Checks a service principal's `run.submit` on `project_id` and the served
        Platform, then the Provider policy, and records the allowed submission
        (D10). Registry admission re-checks the grant when it records the attempt.

        Raises:
            [`authz.ServiceDeniedError`]: `not_found` or `provider_denied`.
            [`errors.DatabaseUnavailableError`]: If the record cannot be written.
        """
        self._require_services().authorize_submit(
            caller,
            project_id,
            self.platform_id,
            execution_id=execution_id,
            details={"provider": self.provider_id, **(details or {})},
            provider_permits=lambda: self._provider_permitted(project_id, Action.RUN_SUBMIT),
        )

    def authorize_service_run(
        self,
        caller: ServiceCaller,
        action: Action,
        record: Mapping[str, Any] | None,
        execution_id: str,
        *,
        audited: Mapping[str, object] | None = None,
    ) -> UUID:
        """
        Checks a service principal's `run.read` or `run.cancel` on an execution it
        submitted (see [`authz.ServiceAccess.authorize_run`]). Returns its Project.
        `audited` also records an allowed read, as in
        [`authz.ExecutionAccess.authorize_execution`].

        Raises:
            [`authz.ServiceDeniedError`]: `not_found` or `provider_denied`.
        """
        return self._require_services().authorize_run(
            caller,
            str(action),
            record,
            self.platform_id,
            ("execution", execution_id),
            provider_permits=lambda pid: self._provider_permitted(pid, Action.RUN_CANCEL),
            audited=audited,
        )

    def service_eligible_projects(self, caller: ServiceCaller) -> list[EligibleProject]:
        """
        The Projects a service principal could submit to on this Controller now
        (E07, D10): those where a grant in force gives it `run.submit` on the
        served Platform, the Provider permits the Project, and a Mode A submission
        naming no account resolves the Project's mapped Slurm account. Only
        Projects it holds such a grant on are ever listed; reads only, records
        nothing, names no account. Advice: every submission is authorized again.

        Returns:
            `list[EligibleProject]`: At most [`authz.MAX_ELIGIBLE_PROJECTS`], role
                `service`, in grant order.
        """
        platform_id = self.platform_id
        if platform_id is None:
            return []
        services = self._require_services()
        pids = list(
            dict.fromkeys(
                g.project_id
                for g in services.grants(caller)
                if g.platform_id == platform_id and "run.submit" in g.capabilities
            )
        )
        if not pids:
            return []
        batch = getattr(self.authorizer.providers, "permitted", None)
        permitted = batch(pids, Action.RUN_SUBMIT, self.provider_id) if callable(batch) else set()
        mappings = self.accounts.mappings(pids, platform_id)
        identity = HPCIdentity.controller(platform_id)
        eligible: list[EligibleProject] = []
        for pid in pids:
            if pid not in permitted:
                continue
            try:
                resolve_account(mappings[pid], mode="A", identity=identity)
            except AccountResolutionError:
                continue
            project = self.platforms.projects.store.get_project(pid)
            if project is None:
                continue
            eligible.append(EligibleProject(pid, project.name, "service"))
            if len(eligible) >= MAX_ELIGIBLE_PROJECTS:
                break
        return eligible

    @staticmethod
    def project_of(metadata: Iterable[tuple[str, str | bytes]]) -> UUID:
        """
        The Project named by `x-nest-project-id`.

        Raises:
            [`authz.ProjectRequiredError`]: If none or more than one is named, or
                it is not a UUID.
        """
        values = _metadata(metadata, PROJECT_METADATA)
        if len(values) != 1:
            raise ProjectRequiredError(
                "Name the Project to run in with NEST_PROJECT_ID (x-nest-project-id metadata)"
            )
        try:
            return UUID(values[0].strip())
        except ValueError:
            raise ProjectRequiredError("NEST_PROJECT_ID is not a valid Project ID") from None

    def _record(
        self,
        action: Action,
        outcome: str,
        principal: Principal,
        project_id: UUID | None,
        *,
        resource: tuple[str, str] | None = None,
        reason: str | None = None,
        details: Mapping[str, object] | None = None,
        required: bool = False,
    ) -> None:
        self.audit.record(
            str(action),
            outcome,
            actor_user_id=principal.user_id,
            session_id=principal.session_id,
            project_id=project_id,
            resource_type=resource[0] if resource else None,
            resource_id=resource[1] if resource else None,
            reason=reason,
            details={"provider": self.provider_id, **(details or {})},
            required=required,
        )

    def authorize_submit(
        self,
        principal: Principal,
        project_id: UUID,
        *,
        execution_id: str | None = None,
        details: Mapping[str, object] | None = None,
        platform_bound: bool = False,
    ) -> None:
        """
        Checks `run.submit` and records the decision. An allowed submission is
        recorded before it runs, and refused if its record cannot be written.

        With `platform_bound`, for a submission this Controller sends to its
        Platform itself, the served Platform must also be eligible for the Project
        (see [`authz.PlatformCatalog.authorize_platform_action`]). Registry-backed
        admission selects and checks the Platform itself, so it leaves this off.

        Raises:
            [`authz.AccessDeniedError`]: If the policy, the Platform policy or the
                Provider refuses it.
            [`errors.DatabaseUnavailableError`]: If the audit record cannot be written.
        """
        decision = self.authorizer.check(
            principal,
            Action.RUN_SUBMIT,
            project_id,
            Target(provider=self.provider_id),
            details={"provider": self.provider_id, **(details or {})},
        )
        resource = ("job", execution_id) if execution_id else None
        if not decision:
            # Authorizer.check has recorded the refusal.
            raise AccessDeniedError(Action.RUN_SUBMIT, decision)
        if platform_bound:
            self._require_platform(
                principal, Action.RUN_SUBMIT, project_id, details, self.platform_id
            )
            details = {**(details or {}), "platform_id": str(self.platform_id)}
        self._record(
            Action.RUN_SUBMIT,
            "succeeded",
            principal,
            project_id,
            resource=resource,
            details=details,
            required=True,
        )

    def eligible_projects(self, principal: Principal) -> list[EligibleProject]:
        """
        The caller's Projects that this Controller would accept a submission from
        now (E07), for the SDK's Project selection.

        A Project is eligible when the caller's current role allows `run.submit`,
        the Provider permits it, the served Platform is active and granted to the
        Project, and the default Mode A submission could charge a Slurm account:
        [`authz.resolve_account`] with no account named, exactly as registry
        admission resolves it, so a Project that would be refused `no_account` is
        not offered. That check reads the Project's account mapping only: no SSH,
        no audit record, and no account name in the answer. Each is read now; nothing is cached, and nothing is recorded
        per Project, so listing does not fill the audit log with refusals. The
        list is advice only: every submission is authorized again from scratch
        ([`authz.ExecutionAccess.authorize_submit`] and registry admission), so a
        Project revoked after it was listed is refused and nothing runs.

        Returns:
            `list[EligibleProject]`: At most [`authz.MAX_ELIGIBLE_PROJECTS`], in the
                order the Projects were created.

        Raises:
            [`authz.AccessDeniedError`]: If the session may not read Projects.
            [`db.DatabaseError`]: If the database cannot answer (fail closed).
        """
        eligible: list[EligibleProject] = []
        if self.platform_id is None:
            return eligible
        for project, role in self.platforms.projects.list_projects(principal):
            if self._unmet(principal, project.id, role, first_only=True):
                continue
            eligible.append(EligibleProject(project.id, project.name, role))
            if len(eligible) >= MAX_ELIGIBLE_PROJECTS:
                break
        return eligible

    def project_eligibility(self, principal: Principal) -> list[ProjectEligibility]:
        """
        Every one of the caller's Projects, each with what it still needs to be
        eligible here (G02c): the same checks as
        [`authz.ExecutionAccess.eligible_projects`], all of them reported, so the
        Console can say what to ask for. Reads only, records nothing, and names no
        Slurm account. Advice, exactly like the listing: every submission is
        authorized again from scratch.

        Returns:
            `list[ProjectEligibility]`: At most [`authz.MAX_ELIGIBLE_PROJECTS`], in
                the order the Projects were created.

        Raises:
            [`authz.AccessDeniedError`]: If the session may not read Projects.
            [`db.DatabaseError`]: If the database cannot answer (fail closed).
        """
        answer: list[ProjectEligibility] = []
        for project, role in self.platforms.projects.list_projects(principal):
            reasons = self._unmet(principal, project.id, role, first_only=False)
            answer.append(ProjectEligibility(project.id, project.name, role, reasons))
            if len(answer) >= MAX_ELIGIBLE_PROJECTS:
                break
        return answer

    def _unmet(
        self, principal: Principal, project_id: UUID, role: str, *, first_only: bool
    ) -> tuple[str, ...]:
        """The [`authz.ELIGIBILITY_REASONS`] a Project fails, or only the first."""
        if self.platform_id is None:
            return ("controller",)
        unmet: list[str] = []
        checks = (
            ("role", lambda: bool(decide(principal, role, Action.RUN_SUBMIT))),
            ("provider", lambda: self._provider_permits(principal, project_id)),
            (
                "platform",
                lambda: any(
                    p.id == self.platform_id
                    for p in self.platforms.store.project_platforms(principal.user_id, project_id)[
                        0
                    ]
                ),
            ),
            ("account", lambda: self._default_account_resolves(project_id)),
        )
        for reason, check in checks:
            if not check():
                unmet.append(reason)
                if first_only:
                    break
        return tuple(unmet)

    def project_readiness(self, principal: Principal, project_id: UUID) -> tuple[str, ...] | None:
        """
        What a Project still needs before its members may run work here, whoever
        its members are: the Project-level checks of
        [`authz.ExecutionAccess.project_eligibility`] (`provider`, `platform`,
        `account`), for platform administration. The Provider decides with the
        Controller's own policy (database approvals or the environment allow-list,
        with recorded revocations) exactly as at submission; the Platform check is
        the served Platform active and granted to the live Project, without the
        member check a caller's eligibility adds. Reads only and records nothing.

        One Project is a batch of one ([`authz.ExecutionAccess.projects_readiness`]),
        so a listing and a Project's own page always agree.

        Args:
            principal ([`authz.Principal`]): The administrator asking. No Provider
                policy of Nest's own reads it; it is passed for the protocol's sake.
            project_id (`UUID`): The Project.

        Returns:
            `tuple[str, ...] | None`: The unmet requirements, empty when it is
                ready; `None` when this Controller serves no Platform, so nothing
                can be evaluated.
        """
        found = self.projects_readiness(principal, [project_id])
        return None if found is None else found[project_id]

    def projects_readiness(
        self, principal: Principal, project_ids: Iterable[UUID]
    ) -> dict[UUID, tuple[str, ...]] | None:
        """
        [`authz.ExecutionAccess.project_readiness`] for a page of Projects, in a
        fixed number of queries whatever their number: the Provider policy's
        batched answer where it has one (Nest's own both do; another
        [`authz.ProviderAuthority`] is asked per Project), the served Platform's
        grants in one query, and every account mapping in one read, each then
        resolved exactly as a submission would be.

        Returns:
            `dict[UUID, tuple[str, ...]] | None`: Each Project's unmet requirements,
                in the order `provider`, `platform`, `account`; `None` when this
                Controller serves no Platform.
        """
        platform_id = self.platform_id
        if platform_id is None:
            return None
        pids = list(dict.fromkeys(project_ids))
        if not pids:
            return {}
        providers = self.authorizer.providers
        batch = getattr(providers, "permitted", None)
        permitted = (
            batch(pids, Action.RUN_SUBMIT, self.provider_id)
            if callable(batch)
            else {p for p in pids if self._provider_permits(principal, p)}
        )
        served = self.platforms.store.served_projects(platform_id, pids)
        mappings = self.accounts.mappings(pids, platform_id)
        identity = HPCIdentity.controller(platform_id)
        answers: dict[UUID, tuple[str, ...]] = {}
        for pid in pids:
            unmet: list[str] = []
            if pid not in permitted:
                unmet.append("provider")
            if pid not in served:
                unmet.append("platform")
            try:
                resolve_account(mappings[pid], mode="A", identity=identity)
            except AccountResolutionError:
                unmet.append("account")
            answers[pid] = tuple(unmet)
        return answers

    def _provider_permits(self, principal: Principal, project_id: UUID) -> bool:
        return self.authorizer.providers.permits(
            principal, project_id, Action.RUN_SUBMIT, self.provider_id
        )

    def _default_account_resolves(self, project_id: UUID) -> bool:
        """Whether a Mode A submission naming no account would get one (E07)."""
        assert self.platform_id is not None
        try:
            resolve_account(
                self.accounts.mapping(project_id, self.platform_id),
                mode="A",
                identity=HPCIdentity.controller(self.platform_id),
            )
        except AccountResolutionError:
            return False
        return True

    def _require_platform(
        self,
        principal: Principal,
        action: Action,
        project_id: UUID,
        details: Mapping[str, object] | None,
        platform_id: UUID | None,
    ) -> None:
        self.platforms.authorize_platform_action(
            principal,
            action,
            project_id,
            platform_id,
            details={"provider": self.provider_id, **(details or {})},
        )

    def authorize_job(
        self,
        principal: Principal,
        action: Action,
        record: Mapping[str, Any] | None,
        slurm_job_id: int,
    ) -> JobAccess:
        """
        Checks `run.read` or `run.cancel` on a recorded job.

        A cancellation is recorded, allowed or not, and refused if its record
        cannot be written. A job with no record or no Project is refused as
        `not_a_member`, so its existence is not revealed. Both operations reach
        the HPC Platform, so the job's Platform must be the served one and still
        eligible for the job's Project (`platform_not_authorized` otherwise, also
        answered as not found).

        Raises:
            [`authz.AccessDeniedError`]: If refused.
            [`errors.DatabaseUnavailableError`]: If a cancellation's record cannot
                be written.
        """
        return self._authorize_run(
            principal,
            action,
            record,
            ("slurm_job", str(slurm_job_id)),
            {"slurm_job_id": slurm_job_id},
        )

    def authorize_execution(
        self,
        principal: Principal,
        action: Action,
        record: Mapping[str, Any] | None,
        execution_id: str,
        *,
        audited: Mapping[str, object] | None = None,
        output: bool = False,
    ) -> JobAccess:
        """
        Checks `run.read` or `run.cancel` on an execution by its Nest execution ID
        (C03), exactly as [`authz.ExecutionAccess.authorize_job`] does for a Slurm
        job: same roles, submitter rule, audit and Platform eligibility, with the
        record of [`db.ExecutionRegistry.execution_owner`]. An execution the caller
        may not see is refused as not found.

        This is the one check for every execution-scoped RPC (status, result, log
        and cancellation); a new kind of caller (such as a CI service principal
        with `run.read`) belongs here, not in an RPC handler.

        Args:
            audited (`Mapping[str, object]`, *optional*): Also record an allowed
                read in the audit log (`run.read`, `succeeded`, with these details,
                such as `{"read": "logs"}`), and refuse it if the record cannot be
                written. Refusals are always recorded.
            output (`bool`, *optional*): The read returns the execution's output (its
                result or log), a sensitive artifact: `artifact.read_sensitive` is
                also needed, so an Owner or Admin reads every execution's, a member
                only their own, and a viewer none. A refusal is `PERMISSION_DENIED`,
                since the caller may still see the execution.

        Raises:
            [`authz.AccessDeniedError`]: If refused.
            [`errors.DatabaseUnavailableError`]: If a required record cannot be
                written.
        """
        return self._authorize_run(
            principal,
            action,
            record,
            ("execution", execution_id),
            {"execution_id": execution_id},
            audited=audited,
            output=output,
        )

    def reads_output(self, principal: Principal, record: Mapping[str, Any]) -> bool:
        """
        Whether a caller already allowed `run.read` on an execution
        ([`authz.ExecutionAccess.authorize_execution`]) may also read its output
        (`artifact.read_sensitive`: an Owner or Admin every execution's, a member
        only their own, a viewer none), decided from their current role. For
        withholding a sensitive part of an answer the caller may otherwise see, so
        a `False` is not recorded as a refusal.
        """
        project_id = record.get("project_id")
        if project_id is None:
            return False
        target = Target(
            run_submitted_by=record.get("submitted_by_user_id"), provider=self.provider_id
        )
        with transaction(self.authorizer.database, None, "read a Project role") as cursor:
            role = self.authorizer.role_in(cursor, project_id, principal.user_id)
        return bool(decide(principal, role, Action.ARTIFACT_READ_SENSITIVE, target))

    def output_reader(
        self, principal: Principal, project_id: UUID
    ) -> Callable[[UUID | None], bool]:
        """
        Whether `principal` may read the output of a run of `project_id` submitted
        by a given User, decided from their current role read once now, as
        [`authz.ExecutionAccess.reads_output`] decides it run by run: for
        withholding the sensitive parts of a listing (#338).
        """
        with transaction(self.authorizer.database, None, "read a Project role") as cursor:
            role = self.authorizer.role_in(cursor, project_id, principal.user_id)

        def reads(submitted_by: UUID | None) -> bool:
            target = Target(run_submitted_by=submitted_by, provider=self.provider_id)
            return bool(decide(principal, role, Action.ARTIFACT_READ_SENSITIVE, target))

        return reads

    def authorize_list(self, principal: Principal, project_id: UUID, *, read: str = "list") -> None:
        """
        Checks `run.read` on a Project for listing its executions on the served
        Platform (`ListExecutions`): the same role, scope and Platform eligibility
        as reading any one of them with [`authz.ExecutionAccess.authorize_execution`],
        so the list holds exactly the executions the caller could read one by one.
        `ListPartitions` uses the same check with `read` `partitions`,
        `ListGpuTypes` with `gpu_types` and `GetProjectLimits` with `limits`.
        Refusals are
        recorded, with `read`; an allowed listing is not, as a single read is not.

        Raises:
            [`authz.AccessDeniedError`]: If refused.
        """
        decision = self.authorizer.check(
            principal,
            Action.RUN_READ,
            project_id,
            Target(provider=self.provider_id),
            details={"provider": self.provider_id, "read": read},
        )
        if not decision:
            raise AccessDeniedError(Action.RUN_READ, decision)
        self._require_platform(
            principal, Action.RUN_READ, project_id, {"read": read}, self.platform_id
        )

    def listable_projects(self, principal: Principal) -> list[EligibleProject]:
        """
        The caller's Projects whose runs [`authz.ExecutionAccess.authorize_list`]
        would let them list on the served Platform now, for looking one run up
        across all of them (#491).

        A Project is included exactly when `authorize_list` allows `run.read` on
        it: the caller's current role allows it and their session is one that may
        (`decide`), and the served Platform is active and granted to the live
        Project ([`db.PlatformStore.served_projects`]). `run.read` is not a
        [`authz.PROVIDER_ACTIONS`] member, so no Provider check applies to it.
        Nothing is recorded, as a refusal of one Project would say which Projects
        the caller asked about; like `eligible_projects`, this reads only. The
        answer is read once for one request, like the listing's own check.

        Returns:
            `list[EligibleProject]`: In the order the Projects were created; empty
            when this Controller serves no Platform.

        Raises:
            [`db.DatabaseError`]: If the database cannot answer (fail closed).
        """
        if self.platform_id is None or not session_allows(principal, Action.RUN_READ):
            return []
        target = Target(provider=self.provider_id)
        projects: list[EligibleProject] = []
        with transaction(self.database, None, "list the Projects whose runs may be listed") as cur:
            rows = cur.execute(
                "SELECT p.id, p.name, m.role FROM project_memberships m "
                "JOIN projects p ON p.id = m.project_id AND p.deleted_at IS NULL "
                "JOIN users u ON u.id = m.user_id AND u.status = 'active' "
                f"WHERE m.user_id = %s AND {LIVE_MEMBERSHIP} "
                # The served Platform, active and granted to the Project: what
                # authorize_platform_action requires of it.
                "AND EXISTS (SELECT 1 FROM hpc_platform_project_grants g "
                "JOIN hpc_platforms h ON h.id = g.platform_id AND h.status = 'active' "
                "WHERE g.platform_id = %s AND g.project_id = p.id) "
                "ORDER BY p.created_at, p.id",
                (principal.user_id, self.platform_id),
            ).fetchall()
        for row in rows:
            if decide(principal, row["role"], Action.RUN_READ, target):
                projects.append(EligibleProject(row["id"], row["name"], row["role"]))
        return projects

    def authorize_service_list(
        self, caller: ServiceCaller, project_id: UUID, *, read: str = "list"
    ) -> None:
        """
        Checks a service principal's `run.read` grant on a Project and the served
        Platform for `ListExecutions`, which then lists only the executions it
        submitted, as [`authz.ExecutionAccess.authorize_service_run`] allows it to
        read them one by one. `GetProjectLimits` uses the same check with `read`
        `limits`.

        Raises:
            [`authz.ServiceDeniedError`]: `not_found` without the grant or a
                served Platform.
        """
        services = self._require_services()
        if self.platform_id is None:
            services.record(
                caller,
                "run.read",
                "denied",
                project_id=project_id,
                reason="platform_not_authorized",
                details={"read": read},
            )
            raise ServiceDeniedError("run.read", "not_found")
        services.require(
            caller, "run.read", project_id, platform_id=self.platform_id, details={"read": read}
        )

    def _authorize_run(
        self,
        principal: Principal,
        action: Action,
        record: Mapping[str, Any] | None,
        resource: tuple[str, str],
        ident: Mapping[str, object],
        *,
        audited: Mapping[str, object] | None = None,
        output: bool = False,
    ) -> JobAccess:
        project_id = record.get("project_id") if record else None
        if record is None or project_id is None:
            decision = Decision(False, "not_a_member")
            self.authorizer.denied(
                principal,
                str(action),
                None,
                decision.reason,
                {"provider": self.provider_id, **ident},
            )
            raise AccessDeniedError(action, decision)
        target = Target(
            run_submitted_by=record.get("submitted_by_user_id"), provider=self.provider_id
        )
        decision = self.authorizer.check(
            principal,
            action,
            project_id,
            target,
            details={"provider": self.provider_id, **ident},
        )
        if not decision:
            raise AccessDeniedError(action, decision)
        if output:
            decision = self.authorizer.check(
                principal,
                Action.ARTIFACT_READ_SENSITIVE,
                project_id,
                target,
                details={"provider": self.provider_id, **ident},
            )
            if not decision:
                raise AccessDeniedError(Action.ARTIFACT_READ_SENSITIVE, decision)
        recorded = record.get("platform_id")
        check: dict[str, object] = dict(ident)
        platform = self.platform_id
        if recorded is not None and recorded != self.platform_id:
            # A job of another Platform: this Controller would act on the wrong
            # Slurm namespace. Refused like an ineligible Platform.
            platform = None
            check["job_platform_id"] = str(recorded)
        self._require_platform(principal, action, project_id, check, platform)
        if action == Action.RUN_CANCEL:
            self._record(
                action,
                "succeeded",
                principal,
                project_id,
                resource=resource,
                details={"execution_id": record.get("execution_id")},
                required=True,
            )
        elif audited is not None:
            self._record(
                action,
                "succeeded",
                principal,
                project_id,
                resource=resource,
                details={**ident, **audited},
                required=True,
            )
        return JobAccess(principal, project_id, record)
