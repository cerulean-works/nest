"""
The GPU-hour showback routes (#456), with the CPU-hours beside them (#460),
served by the auth listener. Read-only.

| Method | Route | Who | Answers |
| --- | --- | --- | --- |
| `GET` | `/api/usage?from&to` | Any signed-in User | Their own GPU-hours, in total and per Project they belong to, with each Project's total |
| `GET` | `/api/projects/<id>/usage?from&to` | Any member | The Project's total and the caller's own; `members` only for its Owners and Admins and support access (browser) |
| `GET` | `/api/projects/<id>/usage?from&to&format=csv` | Owners, Admins, support access (browser) | Each member's GPU-hours by Platform and GPU type, as CSV |
| `GET` | `/api/admin/usage?from&to` | Active `platform_admin` (browser) | Every Project's and User's total and each User x Project pair, with what each leaves out |
| `GET` | `/api/admin/usage?from&to&format=csv` | Active `platform_admin` (browser) | Every User x Project x Platform x GPU type, as CSV |

`from` and `to` are dates (midnight UTC) or ISO 8601 times with an offset; `to` is
exclusive and defaults to now, `from` to 30 days before it, and the range is at
most 731 days. Each attempt's allocation is clipped to the range (see
[`db.gpu_usage`]).

Every figure is an object with `gpu_hours` (rounded to 0.001), `gpu_seconds`,
`attempts`, `uncounted` (`running`, `pending`, `unavailable`, `incomplete`,
`total`: attempts the figure cannot count yet) and `breakdown` (the same by
Platform and GPU type; an attempt with GPUs of several types is split by type, and
counted once in `attempts`); then `cpu_hours`, `cpu_seconds`, `cpu_attempts`,
`cpu_uncounted` (the same four reasons, for the CPU-hours) and `cpu_breakdown` (by
Platform only). Both CSVs carry the CPU figures and the attempts left out too (see
`CSV_COLUMNS`), and every answer is read from one snapshot. A key the caller may
not see is absent, never zero: a Member's answer has no `members`. Refusals: `404 not_found` for a non-member of
the Project (a platform administrator without a role in it included: they use
`/api/admin/usage`), `403 forbidden` with `reason` `role` for a Member's CSV,
`browser_only` or `platform_admin_required`, and `400 invalid_request`.
"""

from __future__ import annotations

import csv
import io
import unicodedata
from datetime import datetime
from http import HTTPStatus
from typing import TYPE_CHECKING
from uuid import UUID

from ..authz.policy import Action, Decision, Principal
from ..authz.service import AccessDeniedError
from ..authz.usage import (
    AdminUsage,
    Figures,
    MemberUsage,
    OwnUsage,
    ProjectUsage,
    UsageService,
    _summed,
    parse_range,
)
from ..config import USAGE_API_PATH
from ..db.gpu_usage import GpuUsage, Uncounted

if TYPE_CHECKING:
    from .web import _Handler

__all__ = ["admin_usage_api", "own_usage_api", "project_usage_api"]

CSV_COLUMNS = (
    "from",
    "to",
    "project_id",
    "project",
    "owner_kind",
    "user_id",
    "name",
    "email",
    "platform",
    "gpu_type",
    "gpu_hours",
    "gpu_seconds",
    "attempts",
    "uncounted_running",
    "uncounted_pending",
    "uncounted_unavailable",
    "uncounted_incomplete",
    "cpu_hours",
    "cpu_seconds",
    "cpu_attempts",
    "cpu_uncounted_running",
    "cpu_uncounted_pending",
    "cpu_uncounted_unavailable",
    "cpu_uncounted_incomplete",
)
"""The columns of both CSV exports. `owner_kind` is `user`, `former` (members who
have left, together; Project export only) or `service` (CI identities). A row with
a Platform and GPU type holds GPU-hours. Each owner with CPU-hours or with attempts
left out also has one row without a Platform and GPU type: it holds the attempts left out of the GPU-hours
(`uncounted_*`), the owner's CPU-hours (`cpu_*`) and the attempts left out of
them (`cpu_uncounted_*`), so a range with only unsettled work does not export an
empty file."""

# Characters a spreadsheet may read as the start of a formula, ASCII and full-width
# or small forms, after any leading whitespace or invisible formatting.
_FORMULA = frozenset("=+-@\uff1d\uff0b\uff0d\uff20\ufe66\ufe62\ufe63\ufe6b\u2212")


def _uuid(value: str) -> UUID | None:
    try:
        return UUID(value) if len(value) == 36 else None
    except ValueError:
        return None


def _hours(seconds: int) -> float:
    return round(seconds / 3600, 3)


def _platform(platform_id: UUID | None, platforms: dict[UUID, tuple[str, str]]):
    if platform_id is None:
        return None
    slug, name = platforms.get(platform_id, (str(platform_id), str(platform_id)))
    return {"id": str(platform_id), "slug": slug, "name": name}


def uncounted_json(left_out: Uncounted) -> dict[str, int]:
    return {
        "running": left_out.running,
        "pending": left_out.pending,
        "unavailable": left_out.unavailable,
        "incomplete": left_out.incomplete,
        "total": left_out.total,
    }


def figures_json(figures: Figures, platforms: dict[UUID, tuple[str, str]]) -> dict[str, object]:
    return {
        "gpu_hours": _hours(figures.gpu_seconds),
        "gpu_seconds": figures.gpu_seconds,
        "attempts": figures.attempts,
        "uncounted": uncounted_json(figures.uncounted),
        "breakdown": [
            {
                "platform": _platform(row.platform_id, platforms),
                "gpu_type": row.gpu_type,
                "gpu_hours": _hours(row.gpu_seconds),
                "gpu_seconds": row.gpu_seconds,
                "attempts": row.attempts,
            }
            for row in figures.breakdown
        ],
        "cpu_hours": _hours(figures.cpu_seconds),
        "cpu_seconds": figures.cpu_seconds,
        "cpu_attempts": figures.cpu_attempts,
        "cpu_uncounted": uncounted_json(figures.cpu_uncounted),
        "cpu_breakdown": [
            {
                "platform": _platform(row.platform_id, platforms),
                "cpu_hours": _hours(row.cpu_seconds),
                "cpu_seconds": row.cpu_seconds,
                "attempts": row.attempts,
            }
            for row in figures.cpu_breakdown
        ],
    }


def _range(start: datetime, end: datetime) -> dict[str, str]:
    return {"from": start.isoformat(), "to": end.isoformat()}


def own_usage_json(usage: OwnUsage) -> dict[str, object]:
    platforms = usage.platforms
    return {
        **_range(usage.start, usage.end),
        "own": figures_json(usage.own, platforms),
        "elsewhere": figures_json(usage.elsewhere, platforms),
        "projects": [
            {
                "id": str(p.project_id),
                "name": p.name,
                "role": p.role,
                "own": figures_json(p.own, platforms),
                "total": figures_json(p.total, platforms),
            }
            for p in usage.projects
        ],
    }


def member_json(member: MemberUsage, platforms: dict[UUID, tuple[str, str]]) -> dict[str, object]:
    return {
        "kind": member.kind,
        "user_id": str(member.user_id) if member.user_id else None,
        "display_name": member.display_name,
        "email": member.email,
        "role": member.role,
        **figures_json(member.figures, platforms),
    }


def project_usage_json(usage: ProjectUsage) -> dict[str, object]:
    platforms = usage.platforms
    answer: dict[str, object] = {
        **_range(usage.start, usage.end),
        "project": {"id": str(usage.project_id), "name": usage.name},
        "role": usage.role,
        "support": usage.support,
        "total": figures_json(usage.total, platforms),
        "own": figures_json(usage.own, platforms),
    }
    if usage.members is not None:
        answer["members"] = [member_json(m, platforms) for m in usage.members]
    return answer


def admin_usage_json(usage: AdminUsage) -> dict[str, object]:
    platforms = usage.platforms
    return {
        **_range(usage.start, usage.end),
        "total": figures_json(usage.total, platforms),
        "projects": [
            {
                "id": str(pid),
                "name": usage.project_names.get(pid, ("", False))[0],
                "deleted": usage.project_names.get(pid, ("", False))[1],
                **figures_json(figures, platforms),
            }
            for pid, figures in usage.projects
        ],
        "users": [
            {
                "id": str(uid),
                "display_name": usage.user_names.get(uid, (None, None))[0],
                "email": usage.user_names.get(uid, (None, None))[1],
                **figures_json(figures, platforms),
            }
            for uid, figures in usage.users
        ],
        "pairs": [
            {
                "user_id": str(user_id) if user_id else None,
                "service_principal_id": str(principal_id) if principal_id else None,
                "project_id": str(project_id),
                "gpu_hours": _hours(sum(r.gpu_seconds for r in rows)),
                "gpu_seconds": sum(r.gpu_seconds for r in rows),
                "attempts": sum(r.primary_attempts for r in rows),
                "uncounted": uncounted_json(left_out),
                "cpu_hours": _hours(cpu_seconds),
                "cpu_seconds": cpu_seconds,
                "cpu_attempts": cpu_attempts,
                "cpu_uncounted": uncounted_json(cpu_left),
            }
            for (user_id, principal_id, project_id), rows, left_out in _admin_pairs(usage)
            # The CPU-hours are left out by owner and Project. Service principals
            # have no User, so the principal is part of the key, as in the CSV.
            for cpu_key in [(user_id, principal_id, project_id)]
            for cpu_rows in [
                [
                    r
                    for r in usage.cpu_pairs
                    if (r.user_id, r.service_principal_id, r.project_id) == cpu_key
                ]
            ]
            for cpu_seconds, cpu_attempts in [
                (sum(r.cpu_seconds for r in cpu_rows), sum(r.attempts for r in cpu_rows))
            ]
            for cpu_left in [
                _summed(
                    u
                    for u in usage.cpu_left_out
                    if (u.user_id, u.service_principal_id, u.project_id) == cpu_key
                )
            ]
        ],
    }


def _cell(value: object) -> object:
    """
    A spreadsheet never reads a name as a formula: control characters are removed,
    and a cell whose first visible character could start one is quoted with `'`.
    """
    if not isinstance(value, str):
        return value
    text = "".join(ch for ch in value if unicodedata.category(ch) != "Cc")
    lead = next((ch for ch in text if not ch.isspace() and unicodedata.category(ch) != "Cf"), "")
    if lead in _FORMULA or value[:1] in ("\t", "\r", "\n"):
        return "'" + text
    return text


def _csv(rows: list[list[object]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        writer.writerow([_cell(v) for v in row])
    return out.getvalue()


def _owner_rows(
    owner: list[object],
    figures: Figures,
    platforms: dict[UUID, tuple[str, str]],
) -> list[list[object]]:
    """One owner's rows: GPU-hours by Platform and GPU type, then one row without a
    Platform and GPU type, when the owner has any of those. That row holds what is
    left out of the GPU-hours, the CPU-hours and what is left out of them."""
    blank: list[object] = [""] * 8
    rows: list[list[object]] = [
        [
            *owner,
            platforms.get(part.platform_id, ("", ""))[0] if part.platform_id else "",
            part.gpu_type or "",
            _hours(part.gpu_seconds),
            part.gpu_seconds,
            part.attempts,
            *blank,
        ]
        for part in figures.breakdown
    ]
    left_out, cpu_left_out = figures.uncounted, figures.cpu_uncounted
    if left_out.total or figures.cpu_seconds or figures.cpu_attempts or cpu_left_out.total:
        rows.append(
            [
                *owner,
                "",
                "",
                "",
                "",
                "",
                left_out.running,
                left_out.pending,
                left_out.unavailable,
                left_out.incomplete,
                _hours(figures.cpu_seconds),
                figures.cpu_seconds,
                figures.cpu_attempts,
                cpu_left_out.running,
                cpu_left_out.pending,
                cpu_left_out.unavailable,
                cpu_left_out.incomplete,
            ]
        )
    return rows


def project_usage_csv(usage: ProjectUsage) -> str:
    rows: list[list[object]] = []
    for member in usage.members or []:
        owner: list[object] = [
            usage.start.isoformat(),
            usage.end.isoformat(),
            str(usage.project_id),
            usage.name,
            member.kind,
            str(member.user_id) if member.user_id else "",
            member.display_name or "",
            member.email or "",
        ]
        rows += _owner_rows(owner, member.figures, usage.platforms)
    return _csv(rows)


def _admin_pairs(
    usage: AdminUsage,
) -> list[tuple[tuple[UUID | None, UUID | None, UUID | None], list[GpuUsage], Uncounted]]:
    """Each User (or service principal) x Project with GPU-hours or CPU-hours, or
    attempts left out of either, most GPU-hours first."""
    rows = _group(usage.pairs)
    left_out = {(u.user_id, u.service_principal_id, u.project_id): u for u in usage.left_out}
    # The CPU-hours know pairs the GPU-hours do not: a run with no GPU.
    keys = (
        set(rows)
        | set(left_out)
        | {(r.user_id, r.service_principal_id, r.project_id) for r in usage.cpu_pairs}
        | {(u.user_id, u.service_principal_id, u.project_id) for u in usage.cpu_left_out}
    )
    pairs = [(key, rows.get(key, []), left_out.get(key, Uncounted())) for key in keys]
    pairs.sort(
        key=lambda p: (-sum(r.gpu_seconds for r in p[1]), str(p[0][2]), str(p[0][0] or p[0][1]))
    )
    return pairs


def _group(
    rows: list[GpuUsage],
) -> dict[tuple[UUID | None, UUID | None, UUID | None], list[GpuUsage]]:
    grouped: dict[tuple[UUID | None, UUID | None, UUID | None], list[GpuUsage]] = {}
    for row in rows:
        grouped.setdefault((row.user_id, row.service_principal_id, row.project_id), []).append(row)
    return grouped


def admin_usage_csv(usage: AdminUsage) -> str:
    rows: list[list[object]] = []
    for (user_id, principal_id, project_id), parts, left_out in _admin_pairs(usage):
        name, email = usage.user_names.get(user_id, (None, None)) if user_id else (None, None)
        owner: list[object] = [
            usage.start.isoformat(),
            usage.end.isoformat(),
            str(project_id) if project_id else "",
            usage.project_names.get(project_id, ("", False))[0] if project_id else "",
            "user" if user_id else "service",
            str(user_id or principal_id or ""),
            name or "",
            email or "",
        ]
        cpu = [
            r
            for r in usage.cpu_pairs
            if (r.user_id, r.service_principal_id, r.project_id)
            == (user_id, principal_id, project_id)
        ]
        # The CPU-hours are left out by owner and Project. Service principals have
        # no User, so the principal is part of the key here as on the GPU side.
        cpu_left = _summed(
            u
            for u in usage.cpu_left_out
            if (u.user_id, u.service_principal_id, u.project_id)
            == (user_id, principal_id, project_id)
        )
        rows += _owner_rows(
            owner,
            Figures(
                sum(r.gpu_seconds for r in parts),
                sum(r.primary_attempts for r in parts),
                list(parts),
                left_out,
                sum(r.cpu_seconds for r in cpu),
                sum(r.attempts for r in cpu),
                cpu_uncounted=cpu_left,
            ),
            usage.platforms,
        )
    return _csv(rows)


def _format(handler: _Handler) -> str | None:
    value = handler._query_value("format") or "json"
    if value not in ("json", "csv"):
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request"})
        return None
    return value


def _send_csv(handler: _Handler, text: str, name: str, start: datetime, end: datetime) -> None:
    filename = f"nest-usage-{name}-{start.date().isoformat()}-{end.date().isoformat()}.csv"
    handler._send(
        HTTPStatus.OK,
        text,
        {"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
        content_type="text/csv; charset=utf-8",
    )


def own_usage_api(handler: _Handler, method: str, path: str, who: Principal) -> None:
    """`GET /api/usage`: the caller's own GPU-hours."""
    if path.rstrip("/") != USAGE_API_PATH:
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        return
    if not handler._route(method, ("GET",)):
        return
    start, end = parse_range(handler._query_value("from"), handler._query_value("to"))
    service: UsageService = handler.app.usage
    handler._json(HTTPStatus.OK, own_usage_json(service.own_usage(who, start, end)))


def project_usage_api(handler: _Handler, method: str, parts: list[str], who: Principal) -> None:
    """`GET /api/projects/<id>/usage`: one Project's GPU-hours."""
    pid = _uuid(parts[0])
    if pid is None or len(parts) != 2:
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        return
    if not handler._route(method, ("GET",)):
        return
    export = _format(handler)
    if export is None:
        return
    start, end = parse_range(handler._query_value("from"), handler._query_value("to"))
    service: UsageService = handler.app.usage
    usage = service.project_usage(who, pid, start, end, export=export)
    if export == "json":
        handler._json(HTTPStatus.OK, project_usage_json(usage))
        return
    if usage.members is None:
        event = str(Action.USAGE_MEMBERS_READ)
        reason = "browser_only" if who.session_kind != "browser" else "role"
        service.authorizer.denied(who, event, pid, reason, {"format": "csv"})
        raise AccessDeniedError(event, Decision(False, reason))
    _send_csv(handler, project_usage_csv(usage), str(pid), start, end)


def admin_usage_api(handler: _Handler, who: Principal) -> None:
    """`GET /api/admin/usage`: everything, for platform administrators."""
    export = _format(handler)
    if export is None:
        return
    start, end = parse_range(handler._query_value("from"), handler._query_value("to"))
    service: UsageService = handler.app.usage
    usage = service.admin_usage(who, start, end, export=export)
    if export == "json":
        handler._json(HTTPStatus.OK, admin_usage_json(usage))
    else:
        _send_csv(handler, admin_usage_csv(usage), "all", start, end)
