"""
Who may see which GPU-hours (#456) and CPU-hours (#460), read-only showback over
[`db.gpu_usage`]. Every figure carries both: the CPU-hours beside the GPU-hours,
on the same rows and in the same snapshot.

| Caller | Sees |
| --- | --- |
| Any signed-in User | Their own GPU-hours, in total and in each Project they belong to now, and each of those Projects' total, with no other member's figure |
| A Project's Owner or Admin (browser) | The Project's total and each member's GPU-hours, and its CSV export |
| A `platform_admin` holding live support access to the Project (browser) | What its Owner and Admins see, recorded in the audit log |
| An active `platform_admin` (browser), through the management API | Every Project's and every User's total and each User × Project pair, and the CSV export, recorded in the audit log |

Everything is decided here, on the server, from the caller's role read in the
same transaction as the figures: a Member's answer never holds another member's
figure (the field is left out, never zero). A platform administrator with no role
in a Project is not a member of it: its Project routes answer them not found
(#430), and they read its figures through the management API instead. Names and
email addresses appear only where the members listing already shows them (#447):
to the Project's Owner and Admins and to support access, for current members, and
to platform administrators in the management API.

Each read by a platform administrator, through support access or the management
API, is recorded in the security audit log (`project.usage.read` with
`support: true`, `admin.usage.read`), with its range and format and nothing
personal; a refusal is recorded like every other.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg

from ..db import gpu_usage
from ..db._transaction import as_uuid
from ..db.connection import Database
from ..db.gpu_usage import CpuUsage, GpuUsage, Uncounted, UsageFilter
from ..db.projects import LIVE_MEMBERSHIP
from .policy import Action, Decision, Principal, decide, session_allows
from .service import AccessDeniedError, Authorizer, ProjectService, is_platform_admin

__all__ = [
    "DEFAULT_RANGE",
    "AdminUsage",
    "Figures",
    "MemberUsage",
    "OwnUsage",
    "ProjectUsage",
    "UsageService",
    "parse_range",
]

DEFAULT_RANGE = timedelta(days=30)
"""The range a read names no start for: the 30 days before its end."""

ADMIN_READ_EVENT = "admin.usage.read"
PROJECT_READ_EVENT = str(Action.USAGE_READ)

_BREAKDOWN = ("platform", "gpu_type")


def parse_range(
    start: str | None, end: str | None, *, now: datetime | None = None
) -> tuple[datetime, datetime]:
    """
    Reads a range from the API's `from` and `to`: each a date (`2026-12-01`,
    midnight UTC) or an ISO 8601 time with an offset. `to` is exclusive and
    defaults to now; `from` defaults to [`authz.usage.DEFAULT_RANGE`] before it.

    Raises:
        `ValueError`: If either is malformed, or the range is empty or too long.
    """

    def parse(value: str, name: str) -> datetime:
        try:
            if len(value) == 10:
                return gpu_usage.utc_day(date.fromisoformat(value))
            parsed = datetime.fromisoformat(value)
        except ValueError:
            raise ValueError(f"{name} must be a date or a time with an offset") from None
        if parsed.tzinfo is None:
            raise ValueError(f"{name} must be a date or a time with an offset")
        return parsed.astimezone(UTC)

    stop = parse(end, "to") if end else (now or datetime.now(UTC))
    begin = parse(start, "from") if start else stop - DEFAULT_RANGE
    # Checked by the filter too; here, so a bad range is refused before authorization reads.
    UsageFilter(begin, stop)
    return begin, stop


@dataclass(frozen=True)
class Figures:
    """
    GPU-hours of one scope (a Project, a User, the caller) over the range.

    Attributes:
        gpu_seconds (`int`): GPU-seconds counted.
        attempts (`int`): Attempts counted.
        breakdown (`list[db.gpu_usage.GpuUsage]`): The same by Platform and GPU
            type, most first; empty where not computed.
        uncounted ([`db.gpu_usage.Uncounted`]): Attempts left out of the GPU-hours,
            and why.
        cpu_seconds, cpu_attempts (`int`), cpu_hours (`float`): The CPU-hours
            (`alloc_cpus` times the allocation's time) and the attempts that
            added time to them, with or without GPUs.
        cpu_breakdown (`list[db.gpu_usage.CpuUsage`]): The same by Platform, most
            first; empty where not computed. Never by GPU type.
        cpu_uncounted ([`db.gpu_usage.Uncounted`]): Attempts left out of the
            CPU-hours, and why.
    """

    gpu_seconds: int = 0
    attempts: int = 0
    breakdown: list[GpuUsage] = field(default_factory=list)
    uncounted: Uncounted = field(default_factory=Uncounted)
    cpu_seconds: int = 0
    cpu_attempts: int = 0
    cpu_breakdown: list[CpuUsage] = field(default_factory=list)
    cpu_uncounted: Uncounted = field(default_factory=Uncounted)

    @property
    def cpu_hours(self) -> float:
        """CPU-hours."""
        return self.cpu_seconds / 3600


@dataclass(frozen=True)
class MemberUsage:
    """
    One row of a Project's per-member figures.

    Attributes:
        kind (`str`): `user` (a current member), `former` (everyone who has left,
            together) or `service` (CI service identities, together).
        user_id (`UUID`, *optional*): The member, for `user`.
        display_name, email (`str`, *optional*): As the members listing shows them.
        role (`str`, *optional*): Their role now, for `user`.
        figures ([`authz.Figures`]): Their GPU-hours, by Platform and GPU type.
    """

    kind: str
    figures: Figures
    user_id: UUID | None = None
    display_name: str | None = None
    email: str | None = None
    role: str | None = None


@dataclass(frozen=True)
class ProjectTotals:
    """One of the caller's Projects in their own view: their share and its total."""

    project_id: UUID
    name: str
    role: str
    own: Figures
    total: Figures


@dataclass(frozen=True)
class OwnUsage:
    """
    The caller's own GPU-hours.

    Attributes:
        own ([`authz.Figures`]): In every Project, including ones they have left.
        projects (`list[ProjectTotals]`): Each Project they belong to now.
        elsewhere ([`authz.Figures`]): Their GPU-hours in Projects they no longer
            belong to (or that were deleted), together.
        platforms (`dict[UUID, tuple[str, str]]`): Slug and name of each Platform named.
    """

    start: datetime
    end: datetime
    own: Figures
    projects: list[ProjectTotals]
    elsewhere: Figures
    platforms: dict[UUID, tuple[str, str]]


@dataclass(frozen=True)
class ProjectUsage:
    """
    One Project's GPU-hours, as the caller may see them.

    Attributes:
        role (`str`): The caller's role.
        total ([`authz.Figures`]): The Project's.
        own ([`authz.Figures`]): The caller's own in it.
        members (`list[MemberUsage] | None`): Each member's, most first; `None`
            unless the caller may see them.
        support (`bool`): Whether the caller reads them through support access.
    """

    start: datetime
    end: datetime
    project_id: UUID
    name: str
    role: str
    total: Figures
    own: Figures
    members: list[MemberUsage] | None
    platforms: dict[UUID, tuple[str, str]]
    support: bool = False


@dataclass(frozen=True)
class AdminUsage:
    """
    Everything, for platform administrators.

    Attributes:
        total ([`authz.Figures`]): Every Project's together.
        projects (`list[tuple[UUID, Figures]]`): Each Project's total, most first.
        users (`list[tuple[UUID, Figures]]`): Each User's total, most first.
        pairs (`list[db.gpu_usage.GpuUsage]`): GPU-hours by User (or service
            principal), Project, Platform and GPU type.
        left_out (`list[db.gpu_usage.Uncounted]`): Attempts left out, by User (or
            service principal) and Project.
        project_names (`dict[UUID, tuple[str, bool]]`): Name and whether deleted.
        user_names (`dict[UUID, tuple[str | None, str | None]]`): Name and email.
        cpu_pairs (`list[db.gpu_usage.CpuUsage`]): CPU-hours by User (or service
            principal), Project and Platform.
        cpu_left_out (`list[db.gpu_usage.Uncounted`]): Attempts left out of the
            CPU-hours, by User (or service principal) and Project.
    """

    start: datetime
    end: datetime
    total: Figures
    projects: list[tuple[UUID, Figures]]
    users: list[tuple[UUID, Figures]]
    pairs: list[GpuUsage]
    left_out: list[Uncounted]
    project_names: dict[UUID, tuple[str, bool]]
    user_names: dict[UUID, tuple[str | None, str | None]]
    platforms: dict[UUID, tuple[str, str]]
    cpu_pairs: list[CpuUsage] = field(default_factory=list)
    cpu_left_out: list[Uncounted] = field(default_factory=list)


def _figures(
    rows: Iterable[GpuUsage],
    uncounted: Uncounted | None = None,
    cpu_rows: Iterable[CpuUsage] = (),
    cpu_uncounted: Uncounted | None = None,
) -> Figures:
    """Totals and the Platform x GPU type breakdown of rows that hold both keys,
    and the CPU-hours with their breakdown by Platform."""
    seconds: dict[tuple[UUID | None, str | None], int] = defaultdict(int)
    attempts: dict[tuple[UUID | None, str | None], int] = defaultdict(int)
    primary: dict[tuple[UUID | None, str | None], int] = defaultdict(int)
    for row in rows:
        key = (row.platform_id, row.gpu_type)
        seconds[key] += row.gpu_seconds
        # Each type an attempt used counts it; the total counts it once.
        attempts[key] += row.attempts
        primary[key] += row.primary_attempts
    breakdown = sorted(
        (
            GpuUsage(
                seconds[k],
                attempts[k],
                platform_id=k[0],
                gpu_type=k[1],
                primary_attempts=primary[k],
            )
            for k in seconds
        ),
        key=lambda u: (-u.gpu_seconds, str(u.platform_id), u.gpu_type or ""),
    )
    # Rows may also be grouped by owner or Project: the breakdown is by Platform only.
    by_platform: dict[UUID | None, list[CpuUsage]] = defaultdict(list)
    for row in cpu_rows:
        by_platform[row.platform_id].append(row)
    return Figures(
        sum(seconds.values()),
        sum(primary.values()),
        breakdown,
        uncounted or Uncounted(),
        sum(r.cpu_seconds for parts in by_platform.values() for r in parts),
        sum(r.attempts for parts in by_platform.values() for r in parts),
        sorted(
            (
                CpuUsage(
                    sum(r.cpu_seconds for r in parts),
                    sum(r.attempts for r in parts),
                    platform_id=platform_id,
                )
                for platform_id, parts in by_platform.items()
            ),
            key=lambda u: (-u.cpu_seconds, str(u.platform_id)),
        ),
        cpu_uncounted or Uncounted(),
    )


def _read(
    cursor: Any, usage_filter: UsageFilter, group_by: Sequence[str]
) -> tuple[list[GpuUsage], list[Uncounted], list[CpuUsage], list[Uncounted]]:
    """Both figures of a scope, grouped the same way, read in the caller's
    snapshot: GPU-hours, what they leave out, CPU-hours and what they leave out.
    The CPU-hours are not grouped by GPU type."""
    keys = tuple(g for g in group_by if g != "gpu_type")
    return (
        gpu_usage.gpu_usage(cursor, usage_filter, group_by),
        gpu_usage.uncounted(cursor, usage_filter, keys),
        gpu_usage.cpu_usage(cursor, usage_filter, keys),
        gpu_usage.cpu_uncounted(cursor, usage_filter, keys),
    )


def _summed(parts: Iterable[Uncounted]) -> Uncounted:
    """Several groups' left-out attempts together."""
    running = pending = unavailable = incomplete = 0
    for u in parts:
        running += u.running
        pending += u.pending
        unavailable += u.unavailable
        incomplete += u.incomplete
    return Uncounted(running, pending, unavailable, incomplete)


def _by[K, T](rows: Iterable[T], key: Callable[[T], K]) -> dict[K, list[T]]:
    grouped: dict[K, list[T]] = defaultdict(list)
    for row in rows:
        grouped[key(row)].append(row)
    return grouped


def _platforms(cursor: Any, rows: Iterable[GpuUsage | CpuUsage]) -> dict[UUID, tuple[str, str]]:
    ids = list({row.platform_id for row in rows if row.platform_id is not None})
    if not ids:
        return {}
    return {
        row["id"]: (row["slug"], row["display_name"] or row["slug"])
        for row in cursor.execute(
            "SELECT id, slug, display_name FROM hpc_platforms WHERE id = ANY(%s)", (ids,)
        ).fetchall()
    }


class UsageService:
    """
    GPU-hour showback, each read authorized for its caller. See the module
    documentation.

    Args:
        database ([`db.Database`]): Open database.
        projects ([`authz.ProjectService`], *optional*): For its authorizer and
            audit log; defaults to one on `database`.
    """

    def __init__(self, database: Database, projects: ProjectService | None = None):
        self.database = database
        self.projects = projects or ProjectService(database)
        self.authorizer: Authorizer = self.projects.authorizer
        self.audit = self.authorizer.audit

    # The caller's own --------------------------------------------------------------

    def own_usage(self, principal: Principal, start: datetime, end: datetime) -> OwnUsage:
        """
        The caller's own GPU-hours, and the total of each Project they belong to.
        Any signed-in User, through a browser or a CLI session with `projects:read`
        or `jobs:run`.

        Raises:
            [`authz.AccessDeniedError`]: If a CLI session lacks those scopes.
        """
        allowed = session_allows(principal, Action.USAGE_READ)
        if not allowed:
            self.authorizer.denied(principal, "usage.read", None, allowed.reason)
            raise AccessDeniedError("usage.read", allowed)

        def read(cursor: Any) -> OwnUsage:
            memberships = cursor.execute(
                "SELECT m.project_id, m.role, p.name FROM project_memberships m "
                "JOIN projects p ON p.id = m.project_id AND p.deleted_at IS NULL "
                "JOIN users u ON u.id = m.user_id AND u.status = 'active' "
                # Support access is left out: it reads a Project's figures only through
                # the Project's page, where each read is audited.
                "WHERE m.user_id = %s AND m.support_expires_at IS NULL "
                "ORDER BY p.name, p.id",
                (principal.user_id,),
            ).fetchall()
            readable = [m for m in memberships if decide(principal, m["role"], Action.USAGE_READ)]
            mine = UsageFilter(start, end, user_ids=[principal.user_id])
            own_rows, own_left, own_cpu, own_cpu_left = _read(
                cursor, mine, ("project", *_BREAKDOWN)
            )
            own_by_project = _by(own_rows, lambda r: r.project_id)
            own_cpu_by_project = _by(own_cpu, lambda r: r.project_id)
            own_uncounted = {u.project_id: u for u in own_left}
            own_cpu_uncounted = {u.project_id: u for u in own_cpu_left}
            own_left_out = _summed(own_left)
            own_cpu_left_out = _summed(own_cpu_left)
            ids = [m["project_id"] for m in readable]
            theirs = UsageFilter(start, end, project_ids=ids)
            project_rows_all, project_left, project_cpu, project_cpu_left = _read(
                cursor, theirs, ("project", *_BREAKDOWN)
            )
            project_rows = _by(project_rows_all, lambda r: r.project_id)
            project_cpu_rows = _by(project_cpu, lambda r: r.project_id)
            project_uncounted = {u.project_id: u for u in project_left}
            project_cpu_uncounted = {u.project_id: u for u in project_cpu_left}
            platforms = _platforms(cursor, [*own_rows, *project_rows_all, *own_cpu, *project_cpu])
            projects = [
                ProjectTotals(
                    m["project_id"],
                    m["name"],
                    m["role"],
                    _figures(
                        own_by_project.get(m["project_id"], []),
                        own_uncounted.get(m["project_id"]),
                        own_cpu_by_project.get(m["project_id"], []),
                        own_cpu_uncounted.get(m["project_id"]),
                    ),
                    _figures(
                        project_rows.get(m["project_id"], []),
                        project_uncounted.get(m["project_id"]),
                        project_cpu_rows.get(m["project_id"], []),
                        project_cpu_uncounted.get(m["project_id"]),
                    ),
                )
                for m in readable
            ]
            listed = set(ids)
            elsewhere = _figures(
                (r for r in own_rows if r.project_id not in listed),
                _summed(u for pid, u in own_uncounted.items() if pid not in listed),
                (r for r in own_cpu if r.project_id not in listed),
                _summed(u for pid, u in own_cpu_uncounted.items() if pid not in listed),
            )
            return OwnUsage(
                start,
                end,
                _figures(own_rows, own_left_out, own_cpu, own_cpu_left_out),
                projects,
                elsewhere,
                platforms,
            )

        return gpu_usage.read_snapshot(self.database, "read one's GPU usage", read)

    # One Project --------------------------------------------------------------------

    @staticmethod
    def _support(cursor: Any, principal: Principal, pid: UUID) -> bool:
        """Whether the caller is a platform administrator holding live support access."""
        return (
            principal.session_kind == "browser"
            and cursor.execute(
                "SELECT 1 FROM project_memberships m WHERE m.project_id = %s AND m.user_id = %s "
                f"AND {LIVE_MEMBERSHIP} AND m.support_expires_at IS NOT NULL",
                (pid, principal.user_id),
            ).fetchone()
            is not None
            and is_platform_admin(cursor, principal.user_id)
        )

    def project_usage(
        self,
        principal: Principal,
        project_id: UUID | str,
        start: datetime,
        end: datetime,
        *,
        export: str = "json",
    ) -> ProjectUsage:
        """
        One Project's GPU-hours: its total and the caller's own to every member;
        each member's too to its Owners and Admins and to support access, through
        a browser session. `export` (`json` or `csv`) is recorded with a support read.

        Raises:
            [`authz.AccessDeniedError`]: If the caller is not a member (answered as
                not found, a role-less platform administrator included) or the
                session lacks a `projects:read` or `jobs:run` scope.
        """
        pid = as_uuid(project_id, "project_id")

        def read(cursor: Any) -> tuple[Decision, bool, ProjectUsage | None]:
            role = Authorizer.role_in(cursor, pid, principal.user_id)
            decision = decide(principal, role, Action.USAGE_READ)
            if not decision:
                return decision, False, None
            assert role is not None
            support = self._support(cursor, principal, pid)
            managers = bool(decide(principal, role, Action.USAGE_MEMBERS_READ)) or support
            usage = self._project(cursor, principal, pid, role, start, end, managers)
            return decision, support, usage

        decision, support, usage = gpu_usage.read_snapshot(
            self.database, "read a Project's GPU usage", read
        )
        if usage is None:
            self.authorizer.denied(principal, PROJECT_READ_EVENT, pid, decision.reason)
            raise AccessDeniedError(PROJECT_READ_EVENT, decision)
        if support:
            self.audit.record(
                PROJECT_READ_EVENT,
                "succeeded",
                actor_user_id=principal.user_id,
                session_id=principal.session_id,
                project_id=pid,
                details={
                    "session_kind": principal.session_kind,
                    "support": True,
                    "format": export,
                    "from": start.isoformat(),
                    "to": end.isoformat(),
                },
            )
            return replace(usage, support=True)
        return usage

    def _project(
        self,
        cursor: Any,
        principal: Principal,
        pid: UUID,
        role: str,
        start: datetime,
        end: datetime,
        managers: bool,
    ) -> ProjectUsage:
        name = cursor.execute("SELECT name FROM projects WHERE id = %s", (pid,)).fetchone()["name"]
        scope = UsageFilter(start, end, project_ids=[pid])
        rows, left_out, cpu_rows, cpu_left_out = _read(cursor, scope, ("user", *_BREAKDOWN))
        total_left_out = _summed(left_out)
        mine = [r for r in rows if r.user_id == principal.user_id]
        own_left_out = next((u for u in left_out if u.user_id == principal.user_id), None)
        members: list[MemberUsage] | None = None
        if managers:
            members = self._members(cursor, pid, rows, left_out, cpu_rows, cpu_left_out)
        return ProjectUsage(
            start,
            end,
            pid,
            name,
            role,
            _figures(rows, total_left_out, cpu_rows, _summed(cpu_left_out)),
            _figures(
                mine,
                own_left_out,
                [r for r in cpu_rows if r.user_id == principal.user_id],
                next((u for u in cpu_left_out if u.user_id == principal.user_id), None),
            ),
            members,
            _platforms(cursor, [*rows, *cpu_rows]),
        )

    @staticmethod
    def _members(
        cursor: Any,
        pid: UUID,
        rows: list[GpuUsage],
        left_out: list[Uncounted],
        cpu_rows: list[CpuUsage],
        cpu_left_out: list[Uncounted],
    ) -> list[MemberUsage]:
        """Each current member's figures; those who left and CI identities each together."""
        current = {
            row["user_id"]: row
            for row in cursor.execute(
                "SELECT m.user_id, m.role, u.display_name, u.email FROM project_memberships m "
                f"JOIN users u ON u.id = m.user_id WHERE m.project_id = %s AND {LIVE_MEMBERSHIP}",
                (pid,),
            ).fetchall()
        }

        def kind(user_id: UUID | None) -> tuple[str, UUID | None]:
            if user_id is None:
                return "service", None
            return ("user", user_id) if user_id in current else ("former", None)

        grouped = _by(rows, lambda r: kind(r.user_id))
        uncounted: dict[tuple[str, UUID | None], list[Uncounted]] = defaultdict(list)
        for u in left_out:
            uncounted[kind(u.user_id)].append(u)
        cpu_grouped = _by(cpu_rows, lambda r: kind(r.user_id))
        cpu_uncounted: dict[tuple[str, UUID | None], list[Uncounted]] = defaultdict(list)
        for u in cpu_left_out:
            cpu_uncounted[kind(u.user_id)].append(u)
        keys = set(grouped) | set(uncounted) | set(cpu_grouped) | set(cpu_uncounted)
        members = []
        for key in keys:
            parts = uncounted.get(key, [])
            figures = _figures(
                grouped.get(key, []),
                _summed(parts),
                cpu_grouped.get(key, []),
                _summed(cpu_uncounted.get(key, [])),
            )
            member = current.get(key[1]) if key[1] is not None else None
            members.append(
                MemberUsage(
                    key[0],
                    figures,
                    key[1],
                    member["display_name"] if member else None,
                    member["email"] if member else None,
                    member["role"] if member else None,
                )
            )
        members.sort(key=lambda m: (-m.figures.gpu_seconds, m.kind, m.display_name or ""))
        return members

    # Platform administrators ------------------------------------------------------

    def _platform_admin[T](
        self,
        principal: Principal,
        details: dict[str, object],
        read: Callable[[psycopg.Cursor[dict[str, Any]]], T],
    ) -> T:
        """`read`, in one snapshot, once the caller is an active `platform_admin`
        through a browser session; otherwise the refusal is recorded."""
        if principal.session_kind != "browser":
            self.authorizer.denied(principal, ADMIN_READ_EVENT, None, "browser_only", details)
            raise AccessDeniedError(ADMIN_READ_EVENT, Decision(False, "browser_only"))

        def checked(cursor: psycopg.Cursor[dict[str, Any]]) -> list[T]:
            if not is_platform_admin(cursor, principal.user_id):
                return []
            return [read(cursor)]

        answer = gpu_usage.read_snapshot(self.database, "read every Project's GPU usage", checked)
        if not answer:
            self.authorizer.denied(
                principal, ADMIN_READ_EVENT, None, "platform_admin_required", details
            )
            raise AccessDeniedError(ADMIN_READ_EVENT, Decision(False, "platform_admin_required"))
        return answer[0]

    def admin_usage(
        self, principal: Principal, start: datetime, end: datetime, *, export: str = "json"
    ) -> AdminUsage:
        """
        Every Project's and User's GPU-hours, for an active `platform_admin`
        through a browser session; recorded in the audit log.

        Raises:
            [`authz.AccessDeniedError`]: `browser_only` or `platform_admin_required`.
        """
        details: dict[str, object] = {
            "session_kind": principal.session_kind,
            "format": export,
            "from": start.isoformat(),
            "to": end.isoformat(),
        }

        def read(cursor: Any):
            scope = UsageFilter(start, end)
            pairs, left_out, cpu_pairs, cpu_left_out = _read(
                cursor, scope, ("user", "project", *_BREAKDOWN)
            )
            project_ids = list(
                (
                    {r.project_id for r in pairs}
                    | {u.project_id for u in left_out}
                    | {r.project_id for r in cpu_pairs}
                    | {u.project_id for u in cpu_left_out}
                )
                - {None}
            )
            user_ids = list(
                (
                    {r.user_id for r in pairs}
                    | {u.user_id for u in left_out}
                    | {r.user_id for r in cpu_pairs}
                    | {u.user_id for u in cpu_left_out}
                )
                - {None}
            )
            project_names = {
                row["id"]: (row["name"], row["deleted_at"] is not None)
                for row in cursor.execute(
                    "SELECT id, name, deleted_at FROM projects WHERE id = ANY(%s)", (project_ids,)
                ).fetchall()
            }
            user_names = {
                row["id"]: (row["display_name"], row["email"])
                for row in cursor.execute(
                    "SELECT id, display_name, email FROM users WHERE id = ANY(%s)", (user_ids,)
                ).fetchall()
            }
            platforms = _platforms(cursor, [*pairs, *cpu_pairs])
            return pairs, left_out, cpu_pairs, cpu_left_out, project_names, user_names, platforms

        pairs, left_out, cpu_pairs, cpu_left_out, project_names, user_names, platforms = (
            self._platform_admin(principal, details, read)
        )
        self.audit.record(
            ADMIN_READ_EVENT,
            "succeeded",
            actor_user_id=principal.user_id,
            session_id=principal.session_id,
            details=details,
        )

        def ranked(key: Any) -> list[tuple[UUID, Figures]]:
            rows = _by(pairs, key)
            parts = _by(left_out, key)
            cpu_rows = _by(cpu_pairs, key)
            cpu_parts = _by(cpu_left_out, key)
            figures = [
                (
                    k,
                    _figures(
                        rows.get(k, []),
                        _summed(parts.get(k, [])),
                        cpu_rows.get(k, []),
                        _summed(cpu_parts.get(k, [])),
                    ),
                )
                for k in set(rows) | set(parts) | set(cpu_rows) | set(cpu_parts)
                if k is not None
            ]
            return sorted(figures, key=lambda f: (-f[1].gpu_seconds, str(f[0])))

        return AdminUsage(
            start,
            end,
            _figures(pairs, _summed(left_out), cpu_pairs, _summed(cpu_left_out)),
            ranked(lambda r: r.project_id),
            ranked(lambda r: r.user_id),
            pairs,
            left_out,
            project_names,
            user_names,
            platforms,
            cpu_pairs,
            cpu_left_out,
        )
