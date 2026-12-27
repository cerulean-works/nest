"""
The Console's CI access routes (G02e), served by the auth listener.

Project routes, for the Project's Owners and Admins through a browser session
(anyone else: `403 not_project_admin`, or `404` for a non-member):

| Method | Route | Does |
| --- | --- | --- |
| `GET` | `/api/projects/<id>/ci-access` | The deployment's state, the Project's requests, Platforms and service principals |
| `POST` | `/api/projects/<id>/ci-access/lookup` | GitHub's numeric IDs for `{"repository"}`, and the `gh api` command |
| `POST` | `/api/projects/<id>/ci-access/requests` | Request CI access (pending: grants nothing) |
| `GET` | `/api/projects/<id>/ci-access/requests/<rid>` | One request; once approved, its workflow, exchanges and Executions |
| `POST` | `/api/projects/<id>/ci-access/requests/<rid>/withdraw` | Withdraw a pending request |
| `POST` | `/api/projects/<id>/ci-access/requests/<rid>/revoke` | Revoke an approved one and its service principal |
| `POST` | `/api/projects/<id>/ci-access/principals/<spid>/limits` | Set `{"max_active_sessions", "reason"?}` of a principal acting only in this Project |

Platform administration routes under `/api/admin`, for active `platform_admin`s:

| Method | Route | Does |
| --- | --- | --- |
| `GET` | `/api/admin/ci-access?status&limit` | Requests across Projects (`status` defaults to `pending`; `all` for every one) |
| `GET` | `/api/admin/ci-access/<rid>` | One request |
| `POST` | `/api/admin/ci-access/<rid>/approve`, `/reject`, `/revoke` | Decide or revoke it: `{"reason"}` |

A request ID is looked up only within the Project of the route, after the
caller's role there is checked, so a forged Project ID or another Project's
request is `404`. Refusals: `409 ci_access_disabled` (with `missing`),
`409 github_ids_required` (with `command`), `409 github_id_mismatch`,
`409 request_state` (with `status`), `409 ci_access_rule` and
`409 service_principal_rule` (with `message`), `400 invalid_ci_request` (with the
validation `message`). No token, header or secret is ever returned.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from uuid import UUID

from ..authz.ci_access import (
    CIAccessDisabledError,
    CIAccessService,
    GitHubIdMismatchError,
    GitHubIdsRequiredError,
)
from ..db.ci_access import (
    CI_REQUEST_STATUSES,
    GH_COMMAND,
    REQUEST_TTL_DAYS,
    REQUESTABLE_CAPABILITIES,
    CIAccessError,
    CIAccessNotFoundError,
    CIAccessRequest,
    CIAccessStateError,
)
from ..db.service_principals import (
    TRUSTED_EVENTS,
    ProjectPrincipal,
    ServicePrincipalError,
    ServicePrincipalNotFoundError,
)
from .ci_access import ci_workflow

if TYPE_CHECKING:
    from ..authz import Principal
    from .web import _Handler

__all__ = ["admin_ci_access_api", "project_ci_access_api"]

_PROJECT_ROUTES: dict[tuple[str, ...], tuple[str, ...]] = {
    ("ci-access",): ("GET",),
    ("ci-access", "lookup"): ("POST",),
    ("ci-access", "requests"): ("POST",),
    ("ci-access", "requests", "{rid}"): ("GET",),
    ("ci-access", "requests", "{rid}", "withdraw"): ("POST",),
    ("ci-access", "requests", "{rid}", "revoke"): ("POST",),
    ("ci-access", "principals", "{rid}", "limits"): ("POST",),
}

ADMIN_CI_ROUTES: dict[tuple[str, ...], tuple[str, ...]] = {
    ("ci-access",): ("GET",),
    ("ci-access", "{id}"): ("GET",),
    ("ci-access", "{id}", "approve"): ("POST",),
    ("ci-access", "{id}", "reject"): ("POST",),
    ("ci-access", "{id}", "revoke"): ("POST",),
}
"""The CI access routes of the privileged management API, under `ADMIN_API_PATH`."""


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _id(value: UUID | None) -> str | None:
    return str(value) if value else None


def _uuid(value: str) -> UUID | None:
    try:
        return UUID(value)
    except ValueError:
        return None


def _person(user_id: UUID | None, names: dict[UUID, str]) -> dict[str, object] | None:
    if user_id is None:
        return None
    return {"id": str(user_id), "name": names.get(user_id)}


def request_json(
    request: CIAccessRequest,
    *,
    access: str | None,
    enabled: bool,
    names: dict[UUID, str],
    project_name: str | None = None,
    platform_name: str | None = None,
) -> dict[str, object]:
    """
    One request. `effective` is whether GitHub Actions can use it now: it is
    approved, its principal, trust policy and grant are all active (`access`, see
    `CIAccessService._access`), and this deployment has CI access enabled. For an
    approved request that isn't, `inactive_reason` says why: `principal_revoked`,
    `policy_revoked`, `grant_revoked` or `not_enabled`.
    """
    approved = request.status == "approved"
    effective = approved and access == "active" and enabled
    inactive = None
    if approved and access == "active" and not enabled:
        inactive = "not_enabled"
    elif approved and access is not None and access != "active":
        inactive = access
    answer: dict[str, object] = {
        "id": str(request.id),
        "project_id": str(request.project_id),
        "repository": request.repository,
        "repository_id": request.repository_id,
        "repository_owner_id": request.repository_owner_id,
        "ref": request.ref,
        "workflow": request.workflow,
        "events": list(request.event_names),
        "capabilities": list(request.capabilities),
        "platform_id": _id(request.platform_id),
        "note": request.note,
        "status": request.status,
        "effective": effective,
        "inactive_reason": inactive,
        "requested_by": _person(request.requested_by_user_id, names),
        "created_at": _iso(request.created_at),
        "expires_at": _iso(request.expires_at),
        "decided_by": _person(request.decided_by_user_id, names),
        "decided_at": _iso(request.decided_at),
        "decision_reason": request.decision_reason,
        "service_principal_id": _id(request.service_principal_id),
        "trust_policy_id": _id(request.trust_policy_id),
        "grant_id": request.grant_id,
        "revoked_by": _person(request.revoked_by_user_id, names),
        "revoked_at": _iso(request.revoked_at),
        "revoke_reason": request.revoke_reason,
    }
    if project_name is not None:
        answer["project_name"] = project_name
    if platform_name is not None:
        answer["platform_name"] = platform_name
    return answer


def _principal_json(held: ProjectPrincipal) -> dict[str, object]:
    return {
        "id": str(held.principal.id),
        "name": held.principal.name,
        "description": held.principal.description,
        "repository": held.repository,
        "max_active_sessions": held.principal.max_active_sessions,
        "shared": held.shared,
    }


def _exchange_json(row: dict[str, Any]) -> dict[str, object]:
    return {
        "id": str(row["id"]),
        "created_at": _iso(row["created_at"]),
        "expires_at": _iso(row["expires_at"]),
        "revoked_at": _iso(row["revoked_at"]),
        "revoked_reason": row["revoked_reason"],
        "ref": row["ref"],
        "sha": row["sha"],
        "event_name": row["event_name"],
        "run_id": row["run_id"],
        "run_attempt": row["run_attempt"],
    }


def _execution_json(row: dict[str, Any]) -> dict[str, object]:
    return {
        "execution_id": row["execution_id"],
        "kind": row["kind"],
        "status": row["status"],
        "created_at": _iso(row["created_at"]),
        "finished_at": _iso(row["finished_at"]),
    }


def _refused(handler: _Handler, run) -> None:
    """Runs a route, answering the CI access refusals; others go to the listener."""
    try:
        run()
    except CIAccessDisabledError as exc:
        handler._json(HTTPStatus.CONFLICT, {"error": "ci_access_disabled", "missing": exc.missing})
    except GitHubIdsRequiredError as exc:
        handler._json(
            HTTPStatus.CONFLICT,
            {"error": "github_ids_required", "command": exc.command, "message": str(exc)},
        )
    except GitHubIdMismatchError as exc:
        handler._json(HTTPStatus.CONFLICT, {"error": "github_id_mismatch", "message": str(exc)})
    except CIAccessNotFoundError, ServicePrincipalNotFoundError:
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
    except CIAccessStateError as exc:
        handler._json(
            HTTPStatus.CONFLICT,
            {"error": "request_state", "status": exc.status, "message": str(exc)},
        )
    except CIAccessError as exc:
        handler._json(HTTPStatus.CONFLICT, {"error": "ci_access_rule", "message": str(exc)})
    except ServicePrincipalError as exc:
        handler._json(HTTPStatus.CONFLICT, {"error": "service_principal_rule", "message": str(exc)})
    except ValueError as exc:
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_ci_request", "message": str(exc)})


def _reason(body: dict) -> str | None:
    value = body.get("reason")
    if value is not None and not isinstance(value, str):
        raise ValueError("reason must be a string")
    return value or None


def project_ci_access_api(
    handler: _Handler, method: str, parts: list[str], who: Principal, body: dict
) -> None:
    """Runs one `/api/projects/<id>/ci-access` route; [`authz.CIAccessService`] authorizes."""
    pid = _uuid(parts[0])
    shape = tuple("{rid}" if i == 2 else part for i, part in enumerate(parts[1:]))
    rid = _uuid(parts[3]) if len(parts) > 3 else None
    allowed = _PROJECT_ROUTES.get(shape)
    if pid is None or (len(parts) > 3 and rid is None):
        allowed = None
    if not handler._route(method, allowed):
        return
    assert pid is not None
    service: CIAccessService = handler.app.ci_access

    def run() -> None:
        if shape == ("ci-access",):
            view = service.project_view(who, pid)
            settings = view.settings
            handler._json(
                HTTPStatus.OK,
                {
                    "project_id": str(pid),
                    "role": view.role,
                    "enabled": settings.enabled,
                    "missing": settings.missing,
                    "audience": settings.audience,
                    "lookup_available": service.lookup_service is not None,
                    "events": list(TRUSTED_EVENTS),
                    "capabilities": list(REQUESTABLE_CAPABILITIES),
                    "platforms": [
                        {"id": str(p["id"]), "slug": p["slug"], "display_name": p["display_name"]}
                        for p in view.platforms
                    ],
                    "request_ttl_days": REQUEST_TTL_DAYS,
                    "gh_command": GH_COMMAND,
                    "requests": [
                        request_json(
                            r,
                            access=view.access.get(r.id),
                            enabled=settings.enabled,
                            names=view.names,
                        )
                        for r in view.requests
                    ],
                    "service_principals": [_principal_json(p) for p in view.principals],
                    "session_limit_max": settings.session_limit_max,
                },
            )
        elif shape == ("ci-access", "lookup"):
            found, command = service.lookup(who, pid, body.get("repository"))
            handler._json(
                HTTPStatus.OK,
                {
                    "available": found is not None,
                    "command": command,
                    "repository": found.full_name if found else None,
                    "repository_id": found.repository_id if found else None,
                    "repository_owner_id": found.repository_owner_id if found else None,
                },
            )
        elif shape == ("ci-access", "requests"):
            created = service.request(who, pid, body)
            handler._json(
                HTTPStatus.CREATED,
                request_json(created, access=None, enabled=service.settings.enabled, names={}),
            )
        elif shape == ("ci-access", "requests", "{rid}"):
            assert rid is not None
            found, status, exchanges, executions = service.detail(who, pid, rid)
            answer = request_json(found, access=status, enabled=service.settings.enabled, names={})
            workflow = None
            audience = service.settings.audience
            if answer["effective"] and audience and found.service_principal_id:
                effective = getattr(handler.app, "effective_connect", None)
                connect, problems = (
                    effective() if effective is not None else (handler.app.connect, [])
                )
                if connect is not None and not problems:
                    workflow = ci_workflow(
                        connect=connect,
                        origin=handler.app.origin,
                        audience=audience,
                        principal_id=found.service_principal_id,
                        project_id=found.project_id,
                        request_id=found.id,
                        ref=found.ref,
                        workflow=found.workflow,
                        events=found.event_names,
                    )
            handler._json(
                HTTPStatus.OK,
                {
                    "request": answer,
                    "enabled": service.settings.enabled,
                    "missing": service.settings.missing,
                    "workflow": workflow,
                    "exchanges": [_exchange_json(e) for e in exchanges],
                    "executions": [_execution_json(e) for e in executions],
                },
            )
        elif shape == ("ci-access", "principals", "{rid}", "limits"):
            assert rid is not None
            held = service.set_session_limit(
                who, pid, rid, body.get("max_active_sessions"), _reason(body)
            )
            handler._json(HTTPStatus.OK, _principal_json(held))
        elif shape[-1] == "withdraw":
            assert rid is not None
            changed = service.withdraw(who, pid, rid)
            handler._json(
                HTTPStatus.OK,
                request_json(changed, access=None, enabled=service.settings.enabled, names={}),
            )
        else:
            assert rid is not None
            changed = service.revoke(who, pid, rid, _reason(body))
            handler._json(
                HTTPStatus.OK,
                request_json(
                    changed, access="grant_revoked", enabled=service.settings.enabled, names={}
                ),
            )

    _refused(handler, run)


def admin_ci_access_api(
    handler: _Handler, method: str, route: tuple[str, ...], parts: list[str], who, body: dict
) -> None:
    """Runs one `/api/admin/ci-access` route; [`authz.CIAccessService`] authorizes."""
    service: CIAccessService = handler.app.ci_access

    def run() -> None:
        if route == ("ci-access",):
            status = handler._query_value("status") or "pending"
            if status != "all" and status not in CI_REQUEST_STATUSES:
                raise ValueError(f"status must be all or one of {', '.join(CI_REQUEST_STATUSES)}")
            limit = int(handler._query_value("limit") or 50)
            requests, projects, names, principals, platforms = service.admin_list(
                who, status=None if status == "all" else status, limit=limit
            )
            handler._json(
                HTTPStatus.OK,
                {
                    "enabled": service.settings.enabled,
                    "missing": service.settings.missing,
                    "requests": [
                        request_json(
                            r,
                            access=principals.get(r.id),
                            enabled=service.settings.enabled,
                            names=names,
                            project_name=projects.get(r.project_id, ""),
                            platform_name=platforms.get(r.platform_id) if r.platform_id else None,
                        )
                        for r in requests
                    ],
                },
            )
            return
        rid = parts[1]
        if route == ("ci-access", "{id}"):
            found = service.admin_get(who, rid)
            handler._json(
                HTTPStatus.OK,
                request_json(found, access=None, enabled=service.settings.enabled, names={}),
            )
        elif route[2] == "approve":
            approval = service.approve(who, rid, body.get("reason"))
            handler._json(
                HTTPStatus.OK,
                {
                    **request_json(
                        approval.request,
                        access="active",
                        enabled=service.settings.enabled,
                        names={},
                    ),
                    "service_principal": {"id": str(approval.principal.id)},
                },
            )
        elif route[2] == "reject":
            changed = service.reject(who, rid, body.get("reason"))
            handler._json(
                HTTPStatus.OK,
                request_json(changed, access=None, enabled=service.settings.enabled, names={}),
            )
        else:
            changed = service.admin_revoke(who, rid, body.get("reason"))
            handler._json(
                HTTPStatus.OK,
                request_json(
                    changed, access="principal_revoked", enabled=service.settings.enabled, names={}
                ),
            )

    _refused(handler, run)
