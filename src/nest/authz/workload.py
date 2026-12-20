"""
Authorization of service principals (B09, D10).

A service principal authenticates with a service session (see
[`auth.WorkloadExchange`]); [`authz.ServiceAccess`] decides what it may do. The rules
are deliberately separate from the human Project matrix ([`authz.decide`]):

- A service principal is never a Project member and has no role. Every action
  needs an explicit, operator-made grant ([`db.ServiceGrant`]) in force now: on a
  live Project, and for a Platform capability, on an active Platform still granted
  to that Project. Nothing is cached, so a revoked grant, principal, trust policy
  or session is refused from the next request.
- Execution (D10) is narrow, and off unless the operator sets
  `NEST_SERVICE_EXECUTION=enabled` (grants recorded under B09 confer nothing
  before that). With `run.submit` on a Project and the Controller's
  served Platform, a principal may submit registry-backed executions (`Execute`,
  `SubmitExecution`) to that Project, run only as the Controller's Mode A identity
  (`controller_owned`) with the Project's mapped Slurm account: never Mode B,
  `user_owned`, another account or anyone else's identity. `run.read` lets it read
  the state and result of executions it submitted itself (`GetExecution`,
  `GetExecutionResult`), and `run.cancel` lets it cancel them
  (`CancelExecution`); see [`authz.ServiceAccess.authorize_run`], the one check
  every per-execution operation uses. Batch scripts (`SubmitJob`), raw Slurm job
  operations (`GetJobStatus`, `CancelJob`), the legacy path and the local
  executor stay refused with `noninteractive_auth_unavailable`, whatever was
  granted.
- Human sessions are unaffected: a service token is never accepted as a browser
  or CLI session, and a User's token is never accepted as a service session.

Every refusal, every allowed submission and cancellation, and every allowed
Project read is recorded in the security audit log with `session_id` set to the
service session and the principal in `details`; `actor_user_id` stays empty,
because no User acted.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from .._logging import get_logger
from ..audit import AuditLog
from ..db.connection import Database
from ..db.identity import hash_token
from ..db.service_principals import (
    ServiceGrant,
    ServicePrincipalStore,
    ServiceSession,
)

logger = get_logger("nest.authz.workload")

__all__ = [
    "HPC_AUTHORITY_REASON",
    "SERVICE_EXECUTION_RPCS",
    "SERVICE_TOKEN_PREFIX",
    "ServiceAccess",
    "ServiceCaller",
    "ServiceDeniedError",
    "actor_fields",
    "is_service_token",
]

SERVICE_EXECUTION_RPCS = frozenset(
    {
        "Execute",
        "SubmitExecution",
        "GetExecution",
        "GetExecutionResult",
        "GetExecutionLog",
        "CancelExecution",
        "ListEligibleProjects",
        "ListExecutions",
        "GetCapabilities",
        "GetProjectLimits",
    }
)
"""The gRPC methods a service principal may call at all (D10); each still needs
its grant, except `GetCapabilities`, which reveals only the Controller's request
features and which the SDK probes before sending `time` or `nodes`. Every other
method (the distributed RPCs included) refuses a service session with
[`authz.HPC_AUTHORITY_REASON`]."""

SERVICE_TOKEN_PREFIX = "nest_svc_"
"""Every service session token starts with this, so it is never mistaken for, or
looked up as, a browser or CLI session token."""

HPC_AUTHORITY_REASON = "noninteractive_auth_unavailable"
"""Why an HPC-bound call outside [`authz.SERVICE_EXECUTION_RPCS`] (or one the
Controller serves only off the Execution Registry) is refused for a service
principal: nothing gives it that authority, and Nest never substitutes a person's."""


def is_service_token(token: str) -> bool:
    """Whether a bearer token is a service session token by its form."""
    return token.startswith(SERVICE_TOKEN_PREFIX)


class ServiceDeniedError(Exception):
    """
    A service principal was refused. Nothing was done.

    Attributes:
        action (`str`): The refused action.
        reason (`str`): `not_found`, `provider_denied` or
            [`authz.HPC_AUTHORITY_REASON`].
        visible (`bool`): Whether the caller may learn the object exists: false
            only for `not_found`.
    """

    def __init__(self, action: str, reason: str):
        self.action = action
        self.reason = reason
        self.visible = reason != "not_found"
        super().__init__(f"Service principal not allowed to {action}: {reason}")


@dataclass(frozen=True)
class ServiceCaller:
    """
    An authenticated service principal acting through one service session.

    Attributes:
        service_principal_id (`UUID`): The principal.
        session_id (`UUID`): The service session, recorded in the audit log.
        expires_at (`datetime`): When the session stops being accepted.
        provenance (`Mapping[str, Any]`): The workload token's non-secret claims.
    """

    service_principal_id: UUID
    session_id: UUID
    expires_at: datetime
    provenance: Mapping[str, Any] = field(default_factory=dict)

    principal_type = "service"

    @classmethod
    def from_session(cls, session: ServiceSession) -> ServiceCaller:
        return cls(session.service_principal_id, session.id, session.expires_at, session.provenance)

    def audit_details(self) -> dict[str, object]:
        """What an audit record says about the caller: no claim beyond these."""
        return {
            "principal_type": "service",
            "service_principal_id": str(self.service_principal_id),
            "repository_id": self.provenance.get("repository_id"),
            "run_id": self.provenance.get("run_id"),
        }


def actor_fields(actor: Any) -> dict[str, Any]:
    """
    The audit actor of a User [`authz.Principal`] or a [`authz.ServiceCaller`]:
    `actor_user_id`, `session_id` and the `details` that name it. A service
    principal never fills `actor_user_id`, which only ever names a User.
    """
    if isinstance(actor, ServiceCaller):
        return {
            "actor_user_id": None,
            "session_id": actor.session_id,
            "details": actor.audit_details(),
        }
    return {"actor_user_id": actor.user_id, "session_id": actor.session_id, "details": {}}


class ServiceAccess:
    """
    Authenticates service tokens and authorizes service principals.

    Args:
        database ([`db.Database`]): Open database.
        audit ([`audit.AuditLog`], *optional*): Defaults to one on `database`.
    """

    def __init__(self, database: Database, audit: AuditLog | None = None):
        self.store = ServicePrincipalStore(database)
        self.audit = audit or AuditLog(database)

    def authenticate(self, token: str) -> ServiceCaller | None:
        """The caller of a service token accepted now, or `None`."""
        if not is_service_token(token) or len(token) > 512:
            return None
        session = self.store.authenticate(hash_token(token))
        return ServiceCaller.from_session(session) if session else None

    def record(
        self,
        caller: ServiceCaller,
        action: str,
        outcome: str,
        *,
        project_id: UUID | None = None,
        reason: str | None = None,
        details: Mapping[str, object] | None = None,
        required: bool = False,
        resource: tuple[str, str] | None = None,
    ) -> None:
        """
        Records a decision about `caller` in the security audit log. The resource
        is the principal itself unless `resource` names another, such as
        `("execution", execution_id)`.
        """
        self.audit.record(
            action,
            outcome,
            session_id=caller.session_id,
            project_id=project_id,
            resource_type=resource[0] if resource else "service_principal",
            resource_id=resource[1] if resource else str(caller.service_principal_id),
            reason=reason,
            details={**caller.audit_details(), **(details or {})},
            required=required,
        )

    def require(
        self,
        caller: ServiceCaller,
        capability: str,
        project_id: UUID,
        *,
        platform_id: UUID | None = None,
        details: Mapping[str, object] | None = None,
        resource: tuple[str, str] | None = None,
    ) -> None:
        """
        Checks one capability now. A refusal is recorded and answered as not found,
        so a principal cannot probe for Projects it was not granted.

        Raises:
            [`authz.ServiceDeniedError`]: `not_found` if refused.
        """
        if not self.store.has_capability(
            caller.service_principal_id, project_id, capability, platform_id=platform_id
        ):
            extra: dict[str, object] = {"platform_id": str(platform_id)} if platform_id else {}
            self.record(
                caller,
                capability,
                "denied",
                project_id=project_id,
                reason="capability",
                details={**extra, **(details or {})},
                resource=resource,
            )
            raise ServiceDeniedError(capability, "not_found")

    def authorize_submit(
        self,
        caller: ServiceCaller,
        project_id: UUID,
        platform_id: UUID | None,
        *,
        execution_id: str | None = None,
        details: Mapping[str, object] | None = None,
        provider_permits: Callable[[], bool] = lambda: False,
    ) -> None:
        """
        Checks `run.submit` on `project_id` and the served Platform now, then the
        Controller's Provider policy (`provider_permits`, which refuses by
        default), and records the allowed submission before anything runs; it is
        refused if that record cannot be written. A Controller that serves no
        Platform refuses. Registry admission checks the grant again in the
        transaction that records the attempt.

        Raises:
            [`authz.ServiceDeniedError`]: `not_found` without the grant,
                `provider_denied` when the Provider does not accept the Project.
            [`errors.DatabaseUnavailableError`]: If the record cannot be written.
        """
        resource = ("execution", execution_id) if execution_id else None
        if platform_id is None:
            self.record(
                caller,
                "run.submit",
                "denied",
                project_id=project_id,
                reason="platform_not_authorized",
                details=details,
                resource=resource,
            )
            raise ServiceDeniedError("run.submit", "not_found")
        self.require(
            caller,
            "run.submit",
            project_id,
            platform_id=platform_id,
            details=details,
            resource=resource,
        )
        if not provider_permits():
            self.record(
                caller,
                "run.submit",
                "denied",
                project_id=project_id,
                reason="provider_denied",
                details={"platform_id": str(platform_id), **(details or {})},
                resource=resource,
            )
            raise ServiceDeniedError("run.submit", "provider_denied")
        self.record(
            caller,
            "run.submit",
            "succeeded",
            project_id=project_id,
            details={"platform_id": str(platform_id), **(details or {})},
            required=True,
            resource=resource,
        )

    def authorize_run(
        self,
        caller: ServiceCaller,
        action: str,
        record: Mapping[str, Any] | None,
        platform_id: UUID | None,
        resource: tuple[str, str],
        *,
        provider_permits: Callable[[UUID], bool] = lambda project_id: False,
        audited: Mapping[str, object] | None = None,
    ) -> UUID:
        """
        Checks `run.read` or `run.cancel` on one recorded execution: the one check
        for every per-execution operation of a service principal (status, result,
        logs, exit code, cancellation).

        The execution must have been submitted by this principal (a principal
        never reads or cancels a User's Run, or another principal's), its latest
        attempt must be on the served Platform, and a grant in force must give
        `action` on its Project and that Platform. Every refusal is recorded and
        answered as not found, so a principal learns nothing about executions it
        may not see. A cancellation also needs the Controller's Provider to
        permit `run.cancel` for the Project (`provider_permits`, which refuses by
        default), as a User's does; an allowed one is recorded, and refused if its
        record cannot be written.

        Args:
            record (`Mapping`, *optional*): The execution's owner record, as
                [`db.ExecutionRegistry.execution_owner`] gives it.
            platform_id (`UUID`, *optional*): The Controller's served Platform.
            resource (`tuple[str, str]`): What the audit record names, such as
                `("execution", execution_id)`.
            audited (`Mapping[str, object]`, *optional*): Also record an allowed
                read (`run.read`, `succeeded`, with these details, such as
                `{"read": "logs"}`), and refuse it if the record cannot be written;
                as [`authz.ExecutionAccess.authorize_execution`] does for a User.

        Returns:
            `UUID`: The execution's Project.

        Raises:
            [`authz.ServiceDeniedError`]: `not_found` if refused.
            [`errors.DatabaseUnavailableError`]: If a cancellation's or an audited
                read's record cannot be written.
        """
        if action not in ("run.read", "run.cancel"):
            raise ValueError(f"Not a per-execution capability: {action!r}")
        project_id = record.get("project_id") if record else None
        reason = None
        if record is None or project_id is None:
            reason = "not_found"
        elif record.get("submitted_by_service_principal_id") != caller.service_principal_id:
            reason = "not_owner"
        elif platform_id is None or record.get("platform_id") not in (None, platform_id):
            # Another Platform's job: this Controller would act on the wrong Slurm
            # namespace. Refused like an ineligible Platform.
            reason = "platform_not_authorized"
        if reason is not None:
            details: dict[str, object] = {}
            if record is not None and record.get("platform_id") is not None:
                details["job_platform_id"] = str(record["platform_id"])
            self.record(
                caller,
                action,
                "denied",
                project_id=project_id,
                reason=reason,
                details=details,
                resource=resource,
            )
            raise ServiceDeniedError(action, "not_found")
        assert project_id is not None
        self.require(caller, action, project_id, platform_id=platform_id, resource=resource)
        if action == "run.cancel":
            if not provider_permits(project_id):
                self.record(
                    caller,
                    action,
                    "denied",
                    project_id=project_id,
                    reason="provider_denied",
                    resource=resource,
                )
                raise ServiceDeniedError(action, "provider_denied")
            self.record(
                caller,
                action,
                "succeeded",
                project_id=project_id,
                details={"platform_id": str(platform_id)},
                required=True,
                resource=resource,
            )
        elif audited is not None:
            self.record(
                caller,
                action,
                "succeeded",
                project_id=project_id,
                details={"platform_id": str(platform_id), **audited},
                required=True,
                resource=resource,
            )
        return project_id

    def refuse_hpc(
        self,
        caller: ServiceCaller,
        action: str,
        *,
        project_id: UUID | None = None,
        details: Mapping[str, object] | None = None,
    ) -> None:
        """
        Refuses an HPC-bound action, recorded with [`authz.HPC_AUTHORITY_REASON`].
        Always raises.

        Raises:
            [`authz.ServiceDeniedError`]: Always.
        """
        self.record(
            caller,
            action,
            "denied",
            project_id=project_id,
            reason=HPC_AUTHORITY_REASON,
            details=details,
        )
        logger.warning(
            "Service principal refused HPC authority service_principal_id=%s action=%s",
            caller.service_principal_id,
            action,
        )
        raise ServiceDeniedError(action, HPC_AUTHORITY_REASON)

    def grants(self, caller: ServiceCaller) -> list[ServiceGrant]:
        """The caller's grants in force now."""
        return self.store.effective_grants(caller.service_principal_id)
