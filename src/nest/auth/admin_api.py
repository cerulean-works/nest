"""
The privileged management API under `/api/admin` (G03), served by the auth listener.

Every route is authorized by [`authz.AdminService`]: a browser session of an
active `platform_admin`, checked in the database on every request. Changes are
JSON `POST`s that pass the listener's same-origin (CSRF) check, and each names a
`reason` for the audit log. Listings are paged with `limit` (1 to 200, default 50)
and the `after` cursor the previous page returned as `next_after`. No token,
session, identity subject, host, port, host key or HPC credential is returned.

| Method | Route | Does |
| --- | --- | --- |
| `GET` | `/api/admin/users?limit&after&email&q&deleted&sort` | User directory (`deleted=true`: deleted Users only; `sort=last_sign_in`: latest sign-in first) |
| `GET` | `/api/admin/users/<user-id>` | One User, deleted ones included, with their sign-ins, last activity and live sessions |
| `GET` | `/api/admin/users/<user-id>/projects` | Their live Projects and roles |
| `POST` | `/api/admin/users/<user-id>/platform-admin/grant`, `/revoke` | Another User's `platform_admin` role |
| `GET` | `/api/admin/users/<user-id>/role-events?limit` | Their platform role history (platform audit log) |
| `GET` | `/api/admin/users/<user-id>/deletion-impact` | What deleting them would affect, and what blocks it now |
| `POST` | `/api/admin/users/<user-id>/delete` | Delete another User (final; nothing is erased) |
| `GET` | `/api/admin/projects?limit&after&include_deleted&q` | Every Project |
| `POST` | `/api/admin/projects` | Create a Project with an explicit Owner |
| `GET` | `/api/admin/projects/<id>/access` | Its members, Platform grants, account links and Provider approvals |
| `POST` | `/api/admin/projects/<id>/support` | Join it yourself as time-limited support access: `{"reason", "role" ("viewer"), "expires_in_hours" (24, at most 168), "elevated"}` |
| `POST` | `/api/admin/projects/<id>/platforms/grant`, `/revoke` | Platform grant |
| `POST` | `/api/admin/projects/<id>/accounts/link`, `/unlink` | Slurm account link |
| `GET` | `/api/admin/platforms` | The Platform catalog |
| `GET` | `/api/admin/platforms/<platform>/accounts` | A Platform's Slurm accounts |
| `GET` | `/api/admin/platforms/<platform>/storage` | A Platform's run storage health |
| `GET` | `/api/admin/platforms/<platform>/interconnect?limit` | Recent interconnect preflight results on the Platform, newest first (`limit` 1 to 100, default 50) |
| `GET` | `/api/admin/limits` | Every Platform's limit ceilings and the Projects with limits of their own |
| `POST` | `/api/admin/platforms/<platform>/ceilings` | Set or clear a ceiling: `{"limit", "value" (null clears), "expected_version", "reason"}` |
| `GET` | `/api/admin/projects/<id>/limits` | A Project's usage limits, ceilings and current use |
| `POST` | `/api/admin/projects/<id>/limits` | Override or clear a Project's limit: `{"platform", "limit", "value" (null clears), "expected_version", "reason"}` |
| `GET` | `/api/admin/provider-approvals?provider&project_id&status&limit&after` | Provider approvals |
| `POST` | `/api/admin/provider-approvals/approve`, `/revoke` | Provider approval |
| `GET` | `/api/admin/provider-policy` | Where this Controller takes Provider approvals from |
| `GET` | `/api/admin/settings` | Runtime settings: each deployment section's effective values and sources, stored versions, problems and the replicas' drift reports |
| `POST` | `/api/admin/settings/import` | Import the deployment `console` section from env and file as version 1: `{"reason", "scope"? ("deployment"), "section"? ("console")}` |
| `POST` | `/api/admin/settings/console` | Write version n+1 of the deployment `console` section: `{"document", "expected_version", "reason"?}` |
| `GET` | `/api/admin/email` | Whether email delivery is on, its non-secret settings and the test limits |
| `GET` | `/api/admin/email/tests` | Recent test messages, newest first |
| `POST` | `/api/admin/email/tests` | Queue the fixed test message: `{"recipient", "request_id"}` |
| `GET` | `/api/admin/email/tests/<id>` | One test message's delivery state |
| `GET` | `/api/admin/usage?from&to&format` | GPU-hours of every Project, User and User x Project pair; `format=csv` exports them (see [`auth.usage_api`]) |
| `GET` | `/api/admin/ci-access?status&limit` | CI access requests (G02e), pending by default |
| `GET` | `/api/admin/ci-access/<id>` | One CI access request |
| `POST` | `/api/admin/ci-access/<id>/approve`, `/reject`, `/revoke` | Decide or revoke it (see [`auth.ci_access_api`]) |
| `GET` | `/api/admin/audit?limit&before&event&project_id&actor_user_id&target_user_id&changes` | Security audit log |

`/api/admin/platforms/<platform>/interconnect?limit=N` answers
`{"results": [...]}` newest first, with each recorded attempt's `attempt_id`,
`execution_id`, `project_id`, `project_name`, `attempt`, `status`,
`reason_code` (closed reason code such as `all_passed`, or `null`), `node_count`
and `recorded_at` (ISO 8601, when the Controller collected the report).
`reason_code` has the same meaning and constant-phrase fallback as the execution
API's `reason_code` field; the Console localizes it by code. A missing Platform
answers `404`; a `limit` outside 1 to 100 answers `400`. `attempt_id` is the
attempt's numeric registry ID as a decimal string (the `execution_attempts`
identity is a `bigint`, not a UUID), so it is never a UUID. The report is written
inside the job's own container and can be changed by the job's code: treat it as
a troubleshooting hint, not evidence.

Every Provider approval answer carries `policy`: the serving Controller's
`source` (`database`, `environment` or `unknown`), its `provider`, and
`approvals_effective`, which is `false` unless recorded approvals decide here.
Recorded revocations refuse new submissions in either mode.

Granting or revoking `platform_admin` takes `{"reason": "..."}` and answers
`{"changed": bool, "user": {...}}`, the User as stored after the change; `changed`
is `false` for a duplicate request, which writes and audits nothing. Refusals:
`403 forbidden` with `reason` `self_role_change` (one's own role: use the operator
CLI), `404 user_not_found`, `409 user_not_active` (granting to a disabled User) and
`409 last_platform_admin` (no other active administrator would remain).

Deleting a User takes `{"reason": "..."}` and answers `{"changed": bool,
"revoked_sessions": int, "revoked_invitations": int, "user": {...}}`; `changed` is
`false` when they were already deleted. It revokes the pending invitations and live
invite links they issued. Refusals: `403 forbidden` with `reason` `self_deletion`,
`404 user_not_found`, `409 last_platform_admin`, and `409 deletion_blocked` with
`reason` `project_owner` (transfer each live Project in `ids` first),
`last_project_admin` (no other active Owner or Admin in each live Project in `ids`)
or `last_org_admin` (no other active `org_admin` in each Organization in `ids`). The
deletion impact answers the User, `owned_projects`, `sole_admin_projects`,
`sole_org_admin` and `sole_org_admin_organizations`, counts of
`project_memberships`, `organization_memberships`, `active_executions`,
`active_sessions`, `pending_invitations` (revoked by the deletion) and
`hpc_bindings`, and `blockers`.

Joining as support answers `201` with `{"membership": {...}, "notified": int}`: the
caller's new membership (`role`, `support_expires_at`) and how many of the Project's
Owner and Admins were emailed. `member` and `admin` need `"elevated": true`.
Refusals: `403 forbidden` with `reason` `browser_only`, `platform_admin_required` or
`owner_by_transfer_only` (all recorded in the security audit log), `404 not_found`
(no such live Project), `409 already_member` and `400 invalid_request`.

Every User answer carries `last_sign_in_at`, their latest sign-in through any
identity (`null`: never). The single-User read adds `identities` (`issuer`,
`created_at`, `last_login_at`; never the subject), `last_active_at` (the latest of
their sign-ins and session use, only as precise as the last session refresh) and
`active_sessions` (`kind`, `created_at`, `last_used_at`, `expires_at` of each
session neither revoked nor expired; no ID, token or hash). Their sign-ins are the
audit log's `session.created` events with them as `target_user_id`.

`changes=true` on the audit log returns changes only: events whose name ends in
`.list`, `.read`, `.policy` or `.preview` (reads) are left out before `limit`
applies ([`audit.READ_EVENT_PATTERN`]).

Runtime settings writes are authorized for active `platform_admin`s through a
browser session in the same transaction as the write (other callers are refused
with `403 forbidden`, `reason` `browser_only` or `platform_admin_required`), and
every write is recorded in `security_audit_events` as `settings.imported` or
`settings.changed` with the scope, section, version and changed field values
(old and new, passed through [`audit.redact_details`]); refused writes, including
a cross-origin `cross_origin` refusal of the two settings routes, are
`admin.settings.import` / `admin.settings.update` with outcome `denied`, and a
cross-origin refusal records no request values. Importing the deployment
`console` section fences every earlier Controller release: every earlier release
refuses to start on this database, and going back then means restoring a backup
taken before the import, so take a backup first.
Import requires a non-blank `reason` of 1 to 1000 characters; the edit's reason
is optional and recorded when given. Import answers `200` with the updated view
plus `changed: true` and `version`; refusals: `409 version_conflict` with
`current_version` when a version is already stored, `400 invalid_settings` with
`problems` (value-free field names) when the env/file bootstrap is invalid, and
`400 invalid_request`. An edit takes a current-version `document` for the
`console` section and `expected_version`; answers `200` with the updated view
plus `changed: true` and `version`; refusals: `409 version_conflict` with
`current_version` (someone else wrote first; reload and retry),
`409 not_imported`, `400 invalid_settings` with `problems`, and
`400 invalid_request`.

`q` finds without an ID: Users whose name or address contains it (at least two
characters), Projects whose name contains it or whose ID starts with it, ignoring
case. Each Project in the listing and the access readback also carries its `owner`
(`id`, `display_name`, `email`), `member_count` and `readiness`: `evaluated`, and
`missing`, what it still needs before its members may run work on this Controller
(`provider`, `platform`, `account`), decided by the Controller's own checks
([`authz.ExecutionAccess.project_readiness`]). `evaluated` is `false`, with nothing
missing, where this listener has no execution access to ask or the Controller
serves no Platform.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from uuid import UUID

from .._logging import get_logger
from ..audit import SecurityAuditEvent
from ..authz import (
    DeletionImpact,
    DirectoryUser,
    Page,
    Principal,
    ProjectAccess,
    ProjectMember,
    ProjectSummary,
    ProviderPolicy,
    UserActivity,
    UserMembership,
)
from ..authz.email_test import (
    EmailDisabledError,
    EmailTestConflictError,
    EmailTestLimitError,
    TestEmail,
    settings_json,
)
from ..authz.limits import AdminLimitsView, ProjectLimitsView
from ..config import ADMIN_API_PATH
from ..db.accounts import ProjectAccountLink, SlurmAccount
from ..db.approvals import ProviderApproval
from ..db.bootstrap import AuditEvent
from ..db.connection import DatabaseError
from ..db.limits import LIMIT_NAMES, PlatformCeiling, ProjectLimit, UsageTotals, max_value
from ..db.platforms import Platform
from ..db.projects import SUPPORT_MAX_DURATION, Project
from ..db.scratch import StorageSummary
from ..runtime_settings import (
    SettingsNotStoredError,
    SettingsValidationError,
    SettingsVersionConflictError,
)
from .api_tokens_api import ADMIN_TOKEN_ROUTES, admin_api_tokens
from .ci_access_api import ADMIN_CI_ROUTES, admin_ci_access_api
from .usage_api import admin_usage_api

if TYPE_CHECKING:
    from .web import _Handler

__all__ = ["ADMIN_ROUTES", "admin_api"]

logger = get_logger("nest.auth.admin_api")

ADMIN_ROUTES: dict[tuple[str, ...], tuple[str, ...]] = {
    **ADMIN_TOKEN_ROUTES,
    ("users",): ("GET",),
    ("users", "{id}"): ("GET",),
    ("users", "{id}", "projects"): ("GET",),
    ("users", "{id}", "platform-admin", "grant"): ("POST",),
    ("users", "{id}", "platform-admin", "revoke"): ("POST",),
    ("users", "{id}", "role-events"): ("GET",),
    ("users", "{id}", "deletion-impact"): ("GET",),
    ("users", "{id}", "delete"): ("POST",),
    ("projects",): ("GET", "POST"),
    ("projects", "{id}", "access"): ("GET",),
    ("projects", "{id}", "support"): ("POST",),
    ("projects", "{id}", "platforms", "grant"): ("POST",),
    ("projects", "{id}", "platforms", "revoke"): ("POST",),
    ("projects", "{id}", "accounts", "link"): ("POST",),
    ("projects", "{id}", "accounts", "unlink"): ("POST",),
    ("projects", "{id}", "limits"): ("GET", "POST"),
    ("platforms",): ("GET",),
    ("platforms", "{ref}", "accounts"): ("GET",),
    ("platforms", "{ref}", "storage"): ("GET",),
    ("platforms", "{ref}", "interconnect"): ("GET",),
    ("platforms", "{ref}", "ceilings"): ("POST",),
    ("limits",): ("GET",),
    ("provider-approvals",): ("GET",),
    ("provider-approvals", "approve"): ("POST",),
    ("provider-approvals", "revoke"): ("POST",),
    ("provider-policy",): ("GET",),
    ("settings",): ("GET",),
    ("settings", "import"): ("POST",),
    ("settings", "console"): ("POST",),
    ("audit",): ("GET",),
    ("usage",): ("GET",),
    ("email",): ("GET",),
    ("email", "tests"): ("GET", "POST"),
    ("email", "tests", "{n}"): ("GET",),
    **ADMIN_CI_ROUTES,
}
"""Routes under `ADMIN_API_PATH` and their methods."""


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _id(value: UUID | None) -> str | None:
    return str(value) if value else None


def _text(body: dict, name: str) -> str:
    value = body.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _optional_text(body: dict, name: str) -> str | None:
    value = body.get(name)
    if value is not None and not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    return value or None


def _uuid(value: str | None, name: str) -> UUID | None:
    if value is None:
        return None
    try:
        return UUID(value)
    except ValueError:
        raise ValueError(f"{name} is not a valid UUID") from None


def user_json(user: DirectoryUser) -> dict[str, object]:
    return {
        "id": str(user.id),
        "display_name": user.display_name,
        "email": user.email,
        "status": user.status,
        "created_at": _iso(user.created_at),
        "disabled_at": _iso(user.disabled_at),
        "deleted_at": _iso(user.deleted_at),
        "platform_roles": list(user.platform_roles),
        "last_sign_in_at": _iso(user.last_sign_in_at),
    }


def activity_json(activity: UserActivity) -> dict[str, object]:
    """A User's sign-ins, last activity and live sessions: no subject, session ID or secret."""
    return {
        "identities": [
            {
                "issuer": i.issuer,
                "created_at": _iso(i.created_at),
                "last_login_at": _iso(i.last_login_at),
            }
            for i in activity.identities
        ],
        "last_active_at": _iso(activity.last_active_at),
        "active_sessions": [
            {
                "kind": s.kind,
                "created_at": _iso(s.created_at),
                "last_used_at": _iso(s.last_used_at),
                "expires_at": _iso(s.expires_at),
            }
            for s in activity.active_sessions
        ],
    }


def impact_json(impact: DeletionImpact) -> dict[str, object]:
    return {
        "user": user_json(impact.user),
        "owned_projects": [{"id": str(p.id), "name": p.name} for p in impact.owned_projects],
        "sole_org_admin": [str(o) for o in impact.sole_org_admin],
        "project_memberships": impact.project_memberships,
        "organization_memberships": impact.organization_memberships,
        "active_executions": impact.active_executions,
        "active_sessions": impact.active_sessions,
        "pending_invitations": impact.pending_invitations,
        "hpc_bindings": impact.hpc_bindings,
        "blockers": list(impact.blockers),
        "sole_admin_projects": [
            {"id": str(p.id), "name": p.name} for p in impact.sole_admin_projects
        ],
        "sole_org_admin_organizations": [
            {"id": str(o), "name": name}
            for o, name in zip(impact.sole_org_admin, impact.sole_org_admin_names, strict=True)
        ],
    }


def project_json(project: Project) -> dict[str, object]:
    return {
        "id": str(project.id),
        "name": project.name,
        "organization_id": _id(project.organization_id),
        "owner_user_id": str(project.owner_user_id),
        "created_by_user_id": str(project.created_by_user_id),
        "created_at": _iso(project.created_at),
        "deleted_at": _iso(project.deleted_at),
    }


def summary_json(summary: ProjectSummary | None) -> dict[str, object]:
    """The stage 2 fields of a listed Project: its Owner and member count."""
    if summary is None:
        return {"owner": None, "member_count": 0}
    owner = summary.owner
    return {
        "owner": (
            {"id": str(owner.id), "display_name": owner.display_name, "email": owner.email}
            if owner
            else None
        ),
        "member_count": summary.member_count,
    }


def readiness_json(missing: tuple[str, ...] | None) -> dict[str, object]:
    """`readiness`: what the Project still needs here, or not evaluated (`None`)."""
    if missing is None:
        return {"evaluated": False, "missing": []}
    return {"evaluated": True, "missing": list(missing)}


def member_json(member: ProjectMember) -> dict[str, object]:
    return {
        "user_id": str(member.user_id),
        "display_name": member.display_name,
        "email": member.email,
        "role": member.role,
        "created_at": _iso(member.created_at),
        "support_expires_at": _iso(member.support_expires_at),
    }


def membership_json(membership: UserMembership) -> dict[str, object]:
    return {
        "project": project_json(membership.project),
        "role": membership.role,
        "created_at": _iso(membership.created_at),
    }


def platform_json(platform: Platform) -> dict[str, object]:
    return {
        "id": str(platform.id),
        "slug": platform.slug,
        "display_name": platform.display_name,
        "operator_name": platform.operator_name,
        "scheduler": platform.scheduler,
        "source": platform.source,
        "status": platform.status,
        "is_default": platform.is_default,
        "gpu": platform.gpu,
    }


def account_json(account: SlurmAccount) -> dict[str, object]:
    return {
        "id": account.id,
        "platform_id": str(account.platform_id),
        "account_name": account.account_name,
        "kind": account.kind,
        "status": account.status,
        "is_mode_a_default": account.is_mode_a_default,
    }


def link_json(link: ProjectAccountLink) -> dict[str, object]:
    return {
        "project_id": str(link.project_id),
        "platform_id": str(link.platform_id),
        "account": account_json(link.account),
        "modes": list(link.modes),
        "is_default": link.is_default,
    }


def approval_json(approval: ProviderApproval) -> dict[str, object]:
    return {
        "provider": approval.provider,
        "project_id": str(approval.project_id),
        "status": approval.status,
        "created_at": _iso(approval.created_at),
        "updated_at": _iso(approval.updated_at),
    }


def audit_json(event: SecurityAuditEvent) -> dict[str, object]:
    return {
        "id": event.id,
        "occurred_at": _iso(event.occurred_at),
        "event": event.event,
        "outcome": event.outcome,
        "interface": event.interface,
        "actor_user_id": _id(event.actor_user_id),
        "actor_operator": event.actor_operator,
        "database_role": event.database_role,
        "project_id": _id(event.project_id),
        "target_user_id": _id(event.target_user_id),
        "resource_type": event.resource_type,
        "resource_id": event.resource_id,
        "reason": event.reason,
        "note": event.note,
        "details": event.details,
    }


def role_event_json(event: AuditEvent) -> dict[str, object]:
    return {
        "id": event.id,
        "occurred_at": _iso(event.occurred_at),
        "event": event.event,
        "role": event.role,
        "target_user_id": _id(event.target_user_id),
        "actor_user_id": _id(event.actor_user_id),
        "actor_operator": event.actor_operator,
        "database_role": event.database_role,
        "reason": event.reason,
    }


def policy_json(policy: ProviderPolicy | None) -> dict[str, object]:
    if policy is None:
        return {"source": "unknown", "provider": None, "approvals_effective": False}
    return {
        "source": policy.source,
        "provider": policy.provider,
        "approvals_effective": policy.approvals_effective,
    }


def access_json(access: ProjectAccess) -> dict[str, object]:
    return {
        "project": project_json(access.project),
        "platforms": [platform_json(p) for p in access.platforms],
        "accounts": [link_json(link) for link in access.accounts],
        "provider_approvals": [approval_json(a) for a in access.approvals],
        "members": [member_json(m) for m in access.members],
    }


def _usage_json(usage: UsageTotals) -> dict[str, int]:
    return {"active": usage.active, "cpu": usage.cpu, "gpu": usage.gpu}


def project_limit_json(limit: ProjectLimit, names: dict[UUID, str]) -> dict[str, object]:
    by = limit.updated_by_user_id
    return {
        "platform_id": _id(limit.platform_id),
        "limit": limit.name,
        "value": limit.value,
        "version": limit.version,
        # Set by a platform administrator's override: read-only for the Project.
        "locked": limit.locked,
        "updated_by": {"id": str(by), "display_name": names.get(by)} if by else None,
        "updated_at": _iso(limit.updated_at),
    }


def storage_json(summary: StorageSummary) -> dict[str, object]:
    """A Platform's run storage health (#431 Phase 2): counts and the disk level."""
    disk = summary.disk
    return {
        "archive": summary.archive,
        "sweep": summary.sweep,
        "input_deletion": summary.input_deletion,
        "disk": None
        if disk is None
        else {
            "level": disk.level,
            "used_percent": disk.used_percent,
            "checked_at": disk.checked_at.isoformat(),
        },
    }


def ceiling_json(ceiling: PlatformCeiling) -> dict[str, object]:
    return {
        "platform_id": str(ceiling.platform_id),
        "limit": ceiling.name,
        "value": ceiling.value,
        "version": ceiling.version,
        "updated_at": _iso(ceiling.updated_at),
    }


def limits_view_json(view: ProjectLimitsView) -> dict[str, object]:
    """A Project's *Usage limits* answer (F02c), the same for members and administrators."""
    return {
        "project_id": str(view.project_id),
        "role": view.role,
        "can_edit": view.can_edit,
        "limit_names": list(LIMIT_NAMES),
        "max_values": {name: max_value(name) for name in LIMIT_NAMES},
        "admission_policy": view.policy,
        "platforms": [
            {
                "id": str(p.id),
                "slug": p.slug,
                "display_name": p.display_name,
                "granted": p.granted,
            }
            for p in view.platforms
        ],
        "limits": [project_limit_json(limit, view.names) for limit in view.limits],
        "ceilings": [ceiling_json(c) for c in view.ceilings],
        "deployment": view.deployment,
        "usage": {
            "total": _usage_json(view.usage),
            "platforms": {str(k): _usage_json(v) for k, v in view.usage_by_platform.items()},
        },
    }


def admin_limits_json(view: AdminLimitsView) -> dict[str, object]:
    return {
        "limit_names": list(LIMIT_NAMES),
        "max_values": {name: max_value(name) for name in LIMIT_NAMES},
        "admission_policy": view.policy,
        "platforms": [platform_json(p) for p in view.platforms],
        "ceilings": [ceiling_json(c) for c in view.ceilings],
        "deployment": view.deployment,
        "projects": [
            {
                "id": str(row["project_id"]),
                "name": row["name"],
                "limits": int(row["limits"]),
                "updated_at": _iso(row["updated_at"]),
            }
            for row in view.projects
        ],
    }


def _limit_change(body: dict) -> tuple[str, object, int]:
    """`limit`, `value` (null clears) and `expected_version` of an administrator's change."""
    if "value" not in body:
        raise TypeError("value must be given, or null to clear")
    expected = body.get("expected_version")
    if isinstance(expected, bool) or not isinstance(expected, int):
        raise TypeError("expected_version must be the version read, 0 when none was set")
    return _text(body, "limit"), body["value"], expected


def _readiness(handler: _Handler, who: Principal, project_id: UUID) -> tuple[str, ...] | None:
    """The Controller's own answer, `None` where this listener can't ask it."""
    access = handler.app.eligibility
    return access.project_readiness(who, project_id) if access is not None else None


def _readiness_page(
    handler: _Handler, who: Principal, project_ids: list[UUID]
) -> dict[UUID, tuple[str, ...]] | None:
    """[`_readiness`] for a page of Projects, in a fixed number of queries."""
    access = handler.app.eligibility
    return access.projects_readiness(who, project_ids) if access is not None else None


def _page[T](page: Page[T], key: str, render: Callable[[T], dict[str, Any]]) -> dict[str, object]:
    return {key: [render(item) for item in page.items], "next_after": page.next_after}


def admin_api(handler: _Handler, method: str, path: str, who: Principal, body: dict) -> None:
    """Runs one `/api/admin` route. Authorization happens in [`authz.AdminService`]."""
    rest = path[len(ADMIN_API_PATH) :].strip("/")
    parts = rest.split("/") if rest else []
    shape: list[str] = []
    for i, part in enumerate(parts):
        if i == 1 and parts[0] in ("users", "projects", "ci-access", "api-tokens"):
            if _uuid_or_none(part) is None:
                handler._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            shape.append("{id}")
        elif i == 1 and parts[0] == "platforms":
            shape.append("{ref}")
        elif i == 2 and parts[0] == "email":
            if not (part.isascii() and part.isdigit() and len(part) <= 18):
                handler._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            shape.append("{n}")
        else:
            shape.append(part)
    if not handler._route(method, ADMIN_ROUTES.get(tuple(shape))):
        return
    service = handler.app.admin
    query = handler._query_value
    route = tuple(shape)
    if route[0] == "email":
        _email_api(handler, method, route, parts, who, body)
        return
    if route[0] == "ci-access":
        admin_ci_access_api(handler, method, route, parts, who, body)
        return
    if route == ("usage",):
        admin_usage_api(handler, who)
        return
    if route[0] == "api-tokens":
        admin_api_tokens(handler, method, route, parts, who, body)
        return
    limit = int(query("limit") or 50)
    if route == ("users",):
        page = service.list_users(
            who,
            limit=limit,
            after=query("after"),
            email=query("email"),
            search=query("q"),
            deleted=_flag(query("deleted"), "deleted"),
            sort=query("sort") or "joined",
        )
        handler._json(HTTPStatus.OK, _page(page, "users", user_json))
    elif route == ("users", "{id}"):
        user = service.get_user(who, parts[1])
        activity = service.user_activity(who, parts[1])
        handler._json(HTTPStatus.OK, {**user_json(user), **activity_json(activity)})
    elif route == ("users", "{id}", "projects"):
        memberships = service.user_memberships(who, parts[1])
        # Each Project as the listing shows it: Owner, members and readiness, batched.
        listed = [m.project for m in memberships]
        summaries = service.project_summaries(who, listed) if listed else {}
        ready = _readiness_page(handler, who, [p.id for p in listed])
        handler._json(
            HTTPStatus.OK,
            {
                "memberships": [
                    {
                        **membership_json(m),
                        "project": {
                            **project_json(m.project),
                            **summary_json(summaries.get(m.project.id)),
                            "readiness": readiness_json(
                                None if ready is None else ready[m.project.id]
                            ),
                        },
                    }
                    for m in memberships
                ]
            },
        )
    elif route[:3] == ("users", "{id}", "platform-admin"):
        change = (
            service.grant_platform_admin if route[3] == "grant" else service.revoke_platform_admin
        )
        result = change(who, parts[1], reason=_optional_text(body, "reason"))
        handler._json(HTTPStatus.OK, {"changed": result.changed, "user": user_json(result.user)})
    elif route == ("users", "{id}", "deletion-impact"):
        handler._json(HTTPStatus.OK, impact_json(service.deletion_impact(who, parts[1])))
    elif route == ("users", "{id}", "delete"):
        deletion = service.delete_user(who, parts[1], reason=_optional_text(body, "reason"))
        handler._json(
            HTTPStatus.OK,
            {
                "changed": deletion.changed,
                "revoked_sessions": deletion.revoked_sessions,
                "revoked_invitations": deletion.revoked_invitations,
                "user": user_json(deletion.user),
            },
        )
    elif route == ("users", "{id}", "role-events"):
        events = service.platform_role_history(who, parts[1], limit=limit)
        handler._json(HTTPStatus.OK, {"events": [role_event_json(e) for e in events]})
    elif route == ("projects",) and method == "GET":
        page = service.list_projects(
            who,
            limit=limit,
            after=query("after"),
            include_deleted=query("include_deleted") == "true",
            search=query("q"),
        )
        summaries = service.project_summaries(who, page.items) if page.items else {}
        ready = _readiness_page(handler, who, [p.id for p in page.items])
        handler._json(
            HTTPStatus.OK,
            {
                "projects": [
                    {
                        **project_json(p),
                        **summary_json(summaries.get(p.id)),
                        "readiness": readiness_json(None if ready is None else ready[p.id]),
                    }
                    for p in page.items
                ],
                "next_after": page.next_after,
            },
        )
    elif route == ("projects",):
        project = service.create_project(
            who,
            _text(body, "name"),
            owner_user_id=_optional_text(body, "owner_user_id"),
            organization_id=_optional_text(body, "organization_id"),
            reason=_optional_text(body, "reason"),
        )
        handler._json(HTTPStatus.CREATED, project_json(project))
    elif route == ("projects", "{id}", "access"):
        found = service.project_access(who, parts[1])
        access = {
            **access_json(found),
            "readiness": readiness_json(_readiness(handler, who, found.project.id)),
        }
        handler._json(HTTPStatus.OK, {**access, "policy": policy_json(service.policy)})
    elif route == ("projects", "{id}", "support"):
        hours = body.get("expires_in_hours", 24)
        if isinstance(hours, bool) or not isinstance(hours, int):
            raise TypeError("expires_in_hours must be a whole number of hours")
        # Checked before the conversion, which would overflow on a huge integer.
        if not 1 <= hours <= SUPPORT_MAX_DURATION // timedelta(hours=1):
            raise ValueError("expires_in_hours must be 1 to 168")
        role = body.get("role", "viewer")
        if not isinstance(role, str):
            raise TypeError("role must be a string")
        elevated = body.get("elevated", False)
        if not isinstance(elevated, bool):
            raise TypeError("elevated must be true or false")
        joined = service.join_as_support(
            who,
            parts[1],
            reason=_optional_text(body, "reason"),
            role=role,
            duration=timedelta(hours=hours),
            elevated=elevated,
        )
        m = joined.membership
        handler._json(
            HTTPStatus.CREATED,
            {
                "membership": {
                    "project_id": str(m.project_id),
                    "user_id": str(m.user_id),
                    "role": m.role,
                    "created_at": _iso(m.created_at),
                    "support_expires_at": _iso(m.support_expires_at),
                },
                "notified": joined.notified,
            },
        )
    elif route[:3] == ("projects", "{id}", "platforms"):
        change = service.grant_platform if route[3] == "grant" else service.revoke_platform
        changed = change(
            who, parts[1], _text(body, "platform"), reason=_optional_text(body, "reason")
        )
        handler._json(HTTPStatus.OK, {"changed": changed})
    elif route == ("projects", "{id}", "accounts", "link"):
        modes = body.get("modes")
        if not isinstance(modes, list) or not all(isinstance(m, str) for m in modes):
            raise TypeError('modes must be a list such as ["A"]')
        default = body.get("default", False)
        if not isinstance(default, bool):
            raise TypeError("default must be true or false")
        link = service.link_account(
            who,
            parts[1],
            _text(body, "platform"),
            _text(body, "account"),
            modes=modes,
            default=default,
            reason=_optional_text(body, "reason"),
        )
        handler._json(HTTPStatus.OK, link_json(link))
    elif route == ("projects", "{id}", "accounts", "unlink"):
        service.unlink_account(
            who,
            parts[1],
            _text(body, "platform"),
            _text(body, "account"),
            reason=_optional_text(body, "reason"),
        )
        handler._json(HTTPStatus.OK, {"changed": True})
    elif route == ("limits",):
        handler._json(HTTPStatus.OK, admin_limits_json(handler.app.limits.admin_view(who)))
    elif route == ("projects", "{id}", "limits") and method == "GET":
        view = handler.app.limits.admin_project_view(who, parts[1])
        handler._json(HTTPStatus.OK, limits_view_json(view))
    elif route == ("projects", "{id}", "limits"):
        if "platform" not in body:
            raise TypeError("platform must be given: a Platform ID or slug, or null for all")
        platform = body["platform"]
        if platform is not None and not isinstance(platform, str):
            raise TypeError("platform must be a string or null")
        name, value, expected = _limit_change(body)
        change = handler.app.limits.override_project_limit(
            who,
            parts[1],
            platform,
            name,
            value,
            expected_version=expected,
            reason=_optional_text(body, "reason"),
        )
        view = handler.app.limits.admin_project_view(who, parts[1])
        handler._json(HTTPStatus.OK, {"changed": change.changed, **limits_view_json(view)})
    elif route == ("platforms", "{ref}", "ceilings"):
        name, value, expected = _limit_change(body)
        change = handler.app.limits.set_ceiling(
            who,
            parts[1],
            name,
            value,
            expected_version=expected,
            reason=_optional_text(body, "reason"),
        )
        answer = admin_limits_json(handler.app.limits.admin_view(who))
        handler._json(HTTPStatus.OK, {"changed": change.changed, **answer})
    elif route == ("platforms",):
        platforms = service.list_platforms(who)
        handler._json(HTTPStatus.OK, {"platforms": [platform_json(p) for p in platforms]})
    elif route == ("platforms", "{ref}", "storage"):
        handler._json(HTTPStatus.OK, storage_json(service.platform_storage(who, parts[1])))
    elif route == ("platforms", "{ref}", "interconnect"):
        results = service.platform_interconnect(who, parts[1], limit=limit)
        handler._json(
            HTTPStatus.OK,
            {
                "results": [
                    {
                        "attempt_id": str(result.attempt_id),
                        "execution_id": result.execution_id,
                        "project_id": str(result.project_id),
                        "project_name": result.project_name,
                        "attempt": result.attempt,
                        "status": result.status,
                        "reason_code": result.reason_code,
                        "node_count": result.node_count,
                        "recorded_at": _iso(result.recorded_at),
                    }
                    for result in results
                ]
            },
        )
    elif route == ("platforms", "{ref}", "accounts"):
        accounts = service.list_accounts(who, parts[1])
        handler._json(HTTPStatus.OK, {"accounts": [account_json(a) for a in accounts]})
    elif route == ("provider-approvals",):
        after = None
        raw = query("after")
        if raw is not None:
            provider, _, project = raw.partition(":")
            pid = _uuid(project, "after")
            assert pid is not None
            after = (provider, pid)
        page = service.list_approvals(
            who,
            provider=query("provider"),
            project_id=_uuid(query("project_id"), "project_id"),
            status=query("status"),
            limit=limit,
            after=after,
        )
        answer = _page(page, "provider_approvals", approval_json)
        handler._json(HTTPStatus.OK, {**answer, "policy": policy_json(service.policy)})
    elif route[0] == "provider-approvals":
        change = service.approve if route[1] == "approve" else service.revoke_approval
        changed = change(
            who,
            _text(body, "provider"),
            _text(body, "project_id"),
            reason=_optional_text(body, "reason"),
        )
        handler._json(HTTPStatus.OK, {"changed": changed, "policy": policy_json(service.policy)})
    elif route == ("provider-policy",):
        handler._json(HTTPStatus.OK, policy_json(service.provider_policy(who)))
    elif route == ("settings",):
        service.read_runtime_settings(who)
        monitor = handler.app.runtime_settings
        handler._json(
            HTTPStatus.OK,
            monitor.view()
            if monitor is not None
            else {"database": False, "sections": [], "replicas": []},
        )
    elif route == ("settings", "import"):
        monitor = handler.app.runtime_settings
        if monitor is None:
            service.read_runtime_settings(who)
            handler._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "runtime_settings_unavailable"})
            return
        try:
            result = service.import_settings(
                who,
                bootstrap=monitor.resolution.environ,
                reason=body.get("reason"),
                scope=body.get("scope", "deployment"),
                section=body.get("section", "console"),
            )
        except SettingsVersionConflictError as exc:
            handler._json(
                HTTPStatus.CONFLICT,
                {
                    "error": "version_conflict",
                    "current_version": exc.current_version,
                    "message": str(exc),
                },
            )
            return
        except SettingsValidationError as exc:
            handler._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "error": "invalid_settings",
                    "problems": list(exc.problems),
                    "message": str(exc),
                },
            )
            return
        _refresh_runtime_settings(monitor)
        handler._json(
            HTTPStatus.OK,
            {
                **monitor.view(),
                "changed": True,
                "scope": result.scope,
                "section": result.section,
                "version": result.version,
            },
        )
    elif route == ("settings", "console"):
        monitor = handler.app.runtime_settings
        if monitor is None:
            service.read_runtime_settings(who)
            handler._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "runtime_settings_unavailable"})
            return
        try:
            result = service.update_settings(
                who,
                bootstrap=monitor.resolution.environ,
                document=body.get("document"),
                expected_version=body.get("expected_version"),
                reason=body.get("reason"),
                scope="deployment",
                section="console",
            )
        except SettingsNotStoredError as exc:
            handler._json(
                HTTPStatus.CONFLICT,
                {"error": "not_imported", "message": str(exc)},
            )
            return
        except SettingsVersionConflictError as exc:
            handler._json(
                HTTPStatus.CONFLICT,
                {
                    "error": "version_conflict",
                    "current_version": exc.current_version,
                    "message": str(exc),
                },
            )
            return
        except SettingsValidationError as exc:
            handler._json(
                HTTPStatus.BAD_REQUEST,
                {
                    "error": "invalid_settings",
                    "problems": list(exc.problems),
                    "message": str(exc),
                },
            )
            return
        _refresh_runtime_settings(monitor)
        handler._json(
            HTTPStatus.OK,
            {
                **monitor.view(),
                "changed": True,
                "scope": result.scope,
                "section": result.section,
                "version": result.version,
            },
        )
    else:
        before = query("before")
        page = service.audit_events(
            who,
            limit=limit,
            before_id=int(before) if before is not None else None,
            event=query("event"),
            project_id=_uuid(query("project_id"), "project_id"),
            actor_user_id=_uuid(query("actor_user_id"), "actor_user_id"),
            target_user_id=_uuid(query("target_user_id"), "target_user_id"),
            changes=_flag(query("changes"), "changes"),
        )
        handler._json(HTTPStatus.OK, _page(page, "events", audit_json))


def test_email_json(message: TestEmail) -> dict[str, object]:
    return {
        "id": message.id,
        "request_id": str(message.request_id),
        "requested_by": {"id": str(message.requested_by), "name": message.requested_by_name},
        "recipient_hint": message.recipient_hint,
        "status": message.status,
        "attempts": message.attempts,
        "max_attempts": message.max_attempts,
        "last_error": message.last_error,
        "last_error_kind": message.last_error_kind,
        "created_at": _iso(message.created_at),
        "updated_at": _iso(message.updated_at),
        "next_attempt_at": _iso(message.next_attempt_at),
        "sent_at": _iso(message.sent_at),
    }


def _email_api(
    handler: _Handler, method: str, route: tuple[str, ...], parts: list[str], who, body: dict
) -> None:
    """`/api/admin/email`: settings, and test messages (see [`authz.EmailTestService`])."""
    service = handler.app.email_tests
    if route == ("email",):
        answer = settings_json(service.settings(who), service.limits)
        handler._json(HTTPStatus.OK, answer)
    elif route == ("email", "tests") and method == "GET":
        tests = service.history(who)
        handler._json(HTTPStatus.OK, {"tests": [test_email_json(t) for t in tests]})
    elif route == ("email", "tests"):
        try:
            # Only these two fields: no subject, body, sender, headers or second address.
            # The service refuses any other after authorization, so probes are audited.
            message = service.send(
                who,
                body.get("recipient"),
                body.get("request_id"),
                other_fields=set(body) - {"recipient", "request_id"},
            )
        except EmailDisabledError:
            handler._json(HTTPStatus.CONFLICT, {"error": "email_disabled"})
            return
        except EmailTestConflictError:
            handler._json(HTTPStatus.CONFLICT, {"error": "request_id_reused"})
            return
        except EmailTestLimitError as exc:
            handler._json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": "rate_limited", "limit": exc.scope, "retry_after": exc.retry_after},
                headers={"Retry-After": str(exc.retry_after)},
            )
            return
        status = HTTPStatus.OK if message.replayed else HTTPStatus.CREATED
        handler._json(status, {**test_email_json(message), "replayed": message.replayed})
    else:
        try:
            message = service.get(who, int(parts[2]))
        except LookupError:
            handler._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        handler._json(HTTPStatus.OK, test_email_json(message))


def _refresh_runtime_settings(monitor) -> None:
    """Applies a committed write on this replica now, not only on its next check."""
    try:
        monitor.refresh()
    except DatabaseError as exc:
        logger.warning(
            "Runtime settings refresh after a write failed; the next check will retry: %s", exc
        )


def _flag(value: str | None, name: str) -> bool:
    """A `true`/`false` query value; absent is false."""
    if value is None or value == "false":
        return False
    if value == "true":
        return True
    raise ValueError(f"{name} must be true or false")


def _uuid_or_none(value: str) -> UUID | None:
    try:
        return UUID(value)
    except ValueError:
        return None
