"""
Who may see and change Project usage limits and Platform ceilings (F02c).

[`authz.LimitService`] is the one server-side enforcement point for the limits
admission reads from [`db.limits`]:

- every member of a Project may read its limits, the ceilings of its Platforms
  and what its live attempts hold now (`project.limits.read`);
- its Owners and Admins, through a browser session, may set and clear the
  Project's own limits, up to each Platform's ceiling (`project.limits.update`);
- an active `platform_admin`, through a browser session, may set and clear the
  per-Platform ceilings and override or clear any Project's limits, naming a
  reason for the audit log. That is platform administration, not Project
  membership: it grants no Project role.

Each change reads the caller's current role (or platform role) and writes in one
transaction, with the Project row locked as for every Project change, so a
demotion, removal or revocation that commits first refuses it. Changes use
optimistic concurrency: the caller names the version it read (`0` for none), and
a stale one is refused as `version_conflict`. Successful changes are audited by
the 0025 triggers (`project.limits.updated`, `project.limits.cleared`,
`platform.limit_ceiling.updated`, `platform.limit_ceiling.cleared`); refusals are
recorded here under the same event names with outcome `denied` and a reason
(`not_project_admin`, `platform_admin_required`, `above_platform_ceiling`,
`version_conflict`, `invalid_limit`, `platform_not_authorized`, ...).
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import psycopg

from .._logging import get_logger
from ..config import COMPUTE_QUOTAS, MAX_LIMIT, AdmissionLimits
from ..db import limits as store
from ..db._transaction import as_uuid, audit_context, transaction
from ..db.connection import Database
from ..db.limits import (
    LIMIT_NAMES,
    LimitError,
    PlatformCeiling,
    ProjectLimit,
    UsageTotals,
)
from ..db.platforms import Platform, PlatformNotFoundError, PlatformStore
from ..db.projects import ProjectNotFoundError
from .policy import Action, Decision, Principal, decide
from .service import (
    AccessDeniedError,
    Authorizer,
    ProjectService,
    is_platform_admin,
    require_reason,
)

logger = get_logger("nest.authz.limits")

__all__ = ["AdminLimitsView", "LimitChange", "LimitService", "ProjectLimitsView"]

_PROJECT_UPDATED = "project.limits.updated"
_PROJECT_CLEARED = "project.limits.cleared"
_CEILING_UPDATED = "platform.limit_ceiling.updated"
_CEILING_CLEARED = "platform.limit_ceiling.cleared"


@dataclass(frozen=True)
class LimitPlatform:
    """A Platform a limit may name: its ID, slug, name and whether it is granted now."""

    id: UUID
    slug: str
    display_name: str
    granted: bool


@dataclass(frozen=True)
class ProjectLimitsView:
    """
    What the Console's *Usage limits* page shows for one Project.

    Attributes:
        project_id (`UUID`): The Project.
        role (`str | None`): The caller's role; `None` for a platform administrator
            reading it through the management API.
        can_edit (`bool`): Whether the caller may change the limits now.
        platforms (`list[LimitPlatform]`): Its granted Platforms, and any other
            Platform one of its stored limits names.
        limits (`list[ProjectLimit]`): The stored Project limits.
        ceilings (`list[PlatformCeiling]`): The ceilings of those Platforms.
        deployment (`dict[str, int | None]`): The deployment's `NEST_LIMIT_*` value
            of each limit, `None` where it sets no cap (left at the maximum, or a
            compute quota under `NEST_ADMISSION_POLICY=slurm`).
        policy (`str | None`): `NEST_ADMISSION_POLICY`, when known here.
        usage (`UsageTotals`): What its live attempts hold now, in total.
        usage_by_platform (`dict[UUID, UsageTotals]`): The same by Platform.
        names (`dict[UUID, str]`): Display names of who last changed a limit,
            only for those who are members of the Project now.
    """

    project_id: UUID
    role: str | None
    can_edit: bool
    platforms: list[LimitPlatform]
    limits: list[ProjectLimit]
    ceilings: list[PlatformCeiling]
    deployment: dict[str, int | None]
    policy: str | None
    usage: UsageTotals
    usage_by_platform: dict[UUID, UsageTotals]
    names: dict[UUID, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AdminLimitsView:
    """
    The platform administrators' view: every Platform's ceilings, and the
    Projects that set limits of their own.
    """

    platforms: list[Platform]
    ceilings: list[PlatformCeiling]
    projects: list[dict[str, Any]]
    deployment: dict[str, int | None]
    policy: str | None


@dataclass(frozen=True)
class LimitChange:
    """
    The result of a change.

    Attributes:
        changed (`bool`): Whether anything was written (and audited).
        limit (`ProjectLimit | PlatformCeiling | None`): The stored limit after
            the change; `None` once cleared.
    """

    changed: bool
    limit: ProjectLimit | PlatformCeiling | None


def _deployment(limits: AdmissionLimits | None) -> dict[str, int | None]:
    """The deployment's value of each limit, `None` where it sets no cap."""
    if limits is None:
        return dict.fromkeys(LIMIT_NAMES)
    bounds = limits.bounds()
    shown: dict[str, int | None] = {}
    for name in LIMIT_NAMES:
        value = bounds[name]
        unenforced = not limits.compute_quotas and name in COMPUTE_QUOTAS
        shown[name] = None if unenforced or value >= MAX_LIMIT else value
    return shown


class LimitService:
    """
    Project usage limits and Platform ceilings, each authorized for its caller.
    See the module documentation.

    Args:
        database ([`db.Database`]): Open database.
        projects ([`authz.ProjectService`], *optional*): For its authorizer and
            the Project lock; defaults to one on `database`.
        deployment ([`config.AdmissionLimits`], *optional*): The deployment's
            limits, shown as context and used nowhere else here: admission reads
            its own.
    """

    def __init__(
        self,
        database: Database,
        projects: ProjectService | None = None,
        *,
        deployment: AdmissionLimits | None = None,
    ):
        self.database = database
        self.projects = projects or ProjectService(database)
        self.authorizer: Authorizer = self.projects.authorizer
        self.deployment = deployment
        self.platforms = PlatformStore(database)

    # Authorization -------------------------------------------------------------

    def _denied(
        self,
        principal: Principal,
        event: str,
        reason: str,
        project_id: UUID | None,
        details: dict[str, object],
    ) -> None:
        self.authorizer.denied(principal, event, project_id, reason, details)

    @staticmethod
    def _session_settings(cursor: Any, principal: Principal, *, override: bool) -> None:
        """Names the session (and an administrator's override) for the 0025 audit triggers."""
        cursor.execute(
            "SELECT set_config('nest.audit_session_id', %s, true), "
            "set_config('nest.audit_limit_override', %s, true)",
            (str(principal.session_id) if principal.session_id else "", "true" if override else ""),
        )

    @contextmanager
    def _project_manager(
        self, principal: Principal, pid: UUID, event: str, details: dict[str, object]
    ) -> Generator[psycopg.Cursor[dict[str, Any]]]:
        """
        Runs the block in one transaction only if the caller may change the
        Project's limits now: a browser session of an Owner or Admin of the live
        Project, read with the Project row locked.
        """
        refused: Decision | None = None
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "change a Project's usage limits") as cursor,
        ):
            cursor.execute(
                "SELECT 1 FROM projects WHERE id = %s AND deleted_at IS NULL FOR NO KEY UPDATE",
                (pid,),
            )
            role = Authorizer.role_in(cursor, pid, principal.user_id)
            decision = decide(principal, role, Action.LIMITS_UPDATE)
            if decision:
                with audit_context(cursor, actor_user_id=principal.user_id):
                    self._session_settings(cursor, principal, override=False)
                    yield cursor
            else:
                refused = (
                    Decision(False, "not_project_admin") if decision.reason == "role" else decision
                )
        if refused is not None:
            self._denied(principal, event, refused.reason, pid, details)
            raise AccessDeniedError(event, refused)

    @contextmanager
    def _platform_admin(
        self,
        principal: Principal,
        event: str,
        *,
        project_id: UUID | None = None,
        details: dict[str, object] | None = None,
        reason: str | None = None,
        override: bool = False,
    ) -> Generator[psycopg.Cursor[dict[str, Any]]]:
        """
        Runs the block in one transaction only if the caller is an active
        `platform_admin` through a browser session, checked in that transaction.
        A change (`reason` given) is recorded with that reason.
        """
        details = details or {}
        if principal.session_kind != "browser":
            self._denied(principal, event, "browser_only", project_id, details)
            raise AccessDeniedError(event, Decision(False, "browser_only"))
        allowed = False
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "manage usage limits") as cursor,
        ):
            if is_platform_admin(cursor, principal.user_id):
                allowed = True
                if reason is None:
                    yield cursor
                else:
                    why = require_reason(reason)
                    with audit_context(cursor, actor_user_id=principal.user_id, reason=why):
                        self._session_settings(cursor, principal, override=override)
                        yield cursor
        if not allowed:
            self._denied(principal, event, "platform_admin_required", project_id, details)
            raise AccessDeniedError(event, Decision(False, "platform_admin_required"))

    # Reads ---------------------------------------------------------------------

    def _platforms(self, cursor: Any, pid: UUID) -> list[LimitPlatform]:
        rows = cursor.execute(
            "SELECT p.id, p.slug, p.display_name, "
            "EXISTS (SELECT 1 FROM hpc_platform_project_grants g "
            "        WHERE g.platform_id = p.id AND g.project_id = %(pid)s) "
            "AND p.status = 'active' AS granted "
            "FROM hpc_platforms p WHERE "
            "EXISTS (SELECT 1 FROM hpc_platform_project_grants g "
            "        WHERE g.platform_id = p.id AND g.project_id = %(pid)s) "
            "OR EXISTS (SELECT 1 FROM project_usage_limits l "
            "           WHERE l.platform_id = p.id AND l.project_id = %(pid)s) "
            "ORDER BY p.slug",
            {"pid": pid},
        ).fetchall()
        return [
            LimitPlatform(
                row["id"], row["slug"], row["display_name"] or row["slug"], row["granted"]
            )
            for row in rows
        ]

    def _view(self, cursor: Any, pid: UUID, role: str | None, can_edit: bool) -> ProjectLimitsView:
        platforms = self._platforms(cursor, pid)
        limits = store.project_limits(cursor, pid)
        ceilings = store.ceilings(cursor, [p.id for p in platforms])
        total, by_platform = store.project_usage(cursor, pid)
        updaters = list({limit.updated_by_user_id for limit in limits} - {None})
        names = {
            row["id"]: row["display_name"]
            for row in cursor.execute(
                "SELECT u.id, u.display_name FROM users u JOIN project_memberships m "
                "ON m.user_id = u.id AND m.project_id = %s WHERE u.id = ANY(%s) "
                "AND u.display_name IS NOT NULL AND (m.support_expires_at IS NULL "
                "OR m.support_expires_at > now())",
                (pid, updaters),
            ).fetchall()
        }
        return ProjectLimitsView(
            pid,
            role,
            can_edit,
            platforms,
            limits,
            ceilings,
            _deployment(self.deployment),
            self.deployment.policy if self.deployment else None,
            total,
            by_platform,
            names,
        )

    def project_view(self, principal: Principal, project_id: UUID | str) -> ProjectLimitsView:
        """
        The Project's limits, its Platforms' ceilings and its current use. Any
        member may read them.

        Raises:
            [`authz.AccessDeniedError`]: If the caller is not a member (invisible)
                or the session lacks a `projects:read` or `jobs:run` scope.
        """
        pid = as_uuid(project_id, "project_id")
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "read a Project's usage limits") as cursor,
        ):
            role = Authorizer.role_in(cursor, pid, principal.user_id)
            decision = decide(principal, role, Action.LIMITS_READ)
            if decision:
                can_edit = bool(decide(principal, role, Action.LIMITS_UPDATE))
                return self._view(cursor, pid, role, can_edit)
        self._denied(principal, str(Action.LIMITS_READ), decision.reason, pid, {})
        raise AccessDeniedError(str(Action.LIMITS_READ), decision)

    def admin_project_view(self, principal: Principal, project_id: UUID | str) -> ProjectLimitsView:
        """
        A Project's limits for a platform administrator, who need not be a member.

        Raises:
            [`authz.AccessDeniedError`]: If the caller is not an active `platform_admin`.
            [`db.ProjectNotFoundError`]: If there is no such live Project.
        """
        pid = as_uuid(project_id, "project_id")
        with self._platform_admin(principal, "admin.limits.read", project_id=pid) as cursor:
            live = cursor.execute(
                "SELECT 1 FROM projects WHERE id = %s AND deleted_at IS NULL", (pid,)
            ).fetchone()
            if live is None:
                raise ProjectNotFoundError("No such Project")
            return self._view(cursor, pid, None, True)

    def admin_view(self, principal: Principal) -> AdminLimitsView:
        """Every Platform's ceilings and the Projects with limits of their own."""
        with self._platform_admin(principal, "admin.limits.read") as cursor:
            ceilings = store.ceilings(cursor)
            projects = store.overridden_projects(cursor)
        return AdminLimitsView(
            self.platforms.list_platforms(),
            ceilings,
            projects,
            _deployment(self.deployment),
            self.deployment.policy if self.deployment else None,
        )

    # Project changes -----------------------------------------------------------

    @staticmethod
    def _limit_platform(
        cursor: Any, pid: UUID, reference: str | None, *, clearing: bool
    ) -> UUID | None:
        """
        The Platform a limit names: `None` for all of them; otherwise an active
        Platform granted to the Project, or, to clear, one a stored limit names.
        """
        if reference is None:
            return None
        ref = reference.strip()
        row = cursor.execute(
            "SELECT p.id FROM hpc_platforms p WHERE (p.id::text = %(ref)s OR p.slug = %(ref)s) AND "
            "((p.status = 'active' AND EXISTS (SELECT 1 FROM hpc_platform_project_grants g "
            "  WHERE g.platform_id = p.id AND g.project_id = %(pid)s)) "
            " OR (%(clearing)s AND EXISTS (SELECT 1 FROM project_usage_limits l "
            "  WHERE l.platform_id = p.id AND l.project_id = %(pid)s)))",
            {"ref": ref, "pid": pid, "clearing": clearing},
        ).fetchone()
        return row["id"] if row else None

    def _change_project(
        self,
        principal: Principal,
        project_id: UUID | str,
        platform: str | None,
        name: str,
        value: object,
        *,
        expected_version: object,
        admin_reason: str | None = None,
    ) -> LimitChange:
        pid = as_uuid(project_id, "project_id")
        clearing = value is None
        event = _PROJECT_CLEARED if clearing else _PROJECT_UPDATED
        details: dict[str, object] = {"platform": platform, "limit": name}
        if not clearing:
            details["new_value"] = value if isinstance(value, int) else None
        refusal: tuple[str, Exception] | None = None
        result: LimitChange | None = None
        scope = (
            self._platform_admin(
                principal,
                event,
                project_id=pid,
                details=details,
                reason=admin_reason,
                override=True,
            )
            if admin_reason is not None
            else self._project_manager(principal, pid, event, details)
        )
        with scope as cursor:
            if (
                admin_reason is not None
                and cursor.execute(
                    "SELECT 1 FROM projects WHERE id = %s AND deleted_at IS NULL FOR NO KEY UPDATE",
                    (pid,),
                ).fetchone()
                is None
            ):
                raise ProjectNotFoundError("No such Project")
            platform_id = self._limit_platform(cursor, pid, platform, clearing=clearing)
            if platform is not None and platform_id is None:
                refusal = ("platform_not_authorized", PlatformNotFoundError("No such Platform"))
            else:
                try:
                    # An override locks what it sets: only another override may
                    # change or clear it afterwards.
                    override = admin_reason is not None
                    if clearing:
                        cleared = store.clear_project_limit(
                            cursor,
                            pid,
                            platform_id,
                            name,
                            expected_version=expected_version,
                            override=override,
                        )
                        result = LimitChange(cleared is not None, None)
                    else:
                        stored, changed = store.set_project_limit(
                            cursor,
                            pid,
                            platform_id,
                            name,
                            value,
                            expected_version=expected_version,
                            actor_user_id=principal.user_id,
                            override=override,
                        )
                        result = LimitChange(changed, stored)
                except LimitError as exc:
                    refusal = (exc.reason, exc)
        if refusal is not None:
            reason, exc = refusal
            self._denied(principal, event, reason, pid, details)
            raise exc
        assert result is not None
        logger.info(
            "Project limit %s project_id=%s platform=%s limit=%s changed=%s user_id=%s override=%s",
            "cleared" if clearing else "set",
            pid,
            platform,
            name,
            result.changed,
            principal.user_id,
            admin_reason is not None,
        )
        return result

    def set_project_limit(
        self,
        principal: Principal,
        project_id: UUID | str,
        platform: str | None,
        name: str,
        value: object,
        *,
        expected_version: object,
    ) -> LimitChange:
        """
        Sets one of the Project's limits, for every Platform (`platform=None`) or
        one of its granted Platforms (ID or slug), up to that Platform's ceiling.
        Project Owners and Admins only, from a browser session.

        Raises:
            [`authz.AccessDeniedError`]: `not_project_admin` for another role,
                `browser_only` for a CLI session, invisible for a non-member.
            [`db.PlatformNotFoundError`]: If `platform` is not one of the Project's
                granted Platforms, whether or not it exists.
            [`db.limits.LimitError`]: `invalid_limit`, `version_conflict`,
                `above_platform_ceiling`, or `locked_by_platform_override` for a
                value a platform administrator set as an override;
                `invalid_limit` for a `None` value (clearing is
                [`clear_project_limit`]).
        """
        if value is None:
            raise LimitError("value must be a whole number")
        return self._change_project(
            principal, project_id, platform, name, value, expected_version=expected_version
        )

    def clear_project_limit(
        self,
        principal: Principal,
        project_id: UUID | str,
        platform: str | None,
        name: str,
        *,
        expected_version: object,
    ) -> LimitChange:
        """Clears one of the Project's limits; see [`authz.LimitService.set_project_limit`]."""
        return self._change_project(
            principal, project_id, platform, name, None, expected_version=expected_version
        )

    def override_project_limit(
        self,
        principal: Principal,
        project_id: UUID | str,
        platform: str | None,
        name: str,
        value: object,
        *,
        expected_version: object,
        reason: str | None,
    ) -> LimitChange:
        """
        A platform administrator sets (`value`) or clears (`None`) a Project's
        limit, for example during an incident, naming a `reason` for the audit
        log. Recorded like the Project's own changes, with `override: true`.

        A value set this way is **locked**: the Project's Owners and Admins can
        no longer raise, lower or clear it (`locked_by_platform_override`), until
        a platform administrator clears it here, or sets it again.

        Raises:
            [`authz.AccessDeniedError`]: `platform_admin_required` or `browser_only`.
            `ValueError`: If `reason` is missing or blank.
            Everything [`authz.LimitService.set_project_limit`] raises otherwise.
        """
        return self._change_project(
            principal,
            project_id,
            platform,
            name,
            value,
            expected_version=expected_version,
            # Checked once the caller is authorized, so a refused caller learns nothing more.
            admin_reason=reason or "",
        )

    # Ceilings ------------------------------------------------------------------

    def set_ceiling(
        self,
        principal: Principal,
        platform: str,
        name: str,
        value: object,
        *,
        expected_version: object,
        reason: str | None,
    ) -> LimitChange:
        """
        Sets (`value`) or clears (`None`) a Platform's ceiling for one limit.
        Platform administrators only, from a browser session, with a `reason`.
        Lowering it below a Project's value leaves that value stored; admission
        enforces the ceiling. Live attempts keep their reservations either way.

        Raises:
            [`authz.AccessDeniedError`]: `platform_admin_required` or `browser_only`.
            [`db.PlatformNotFoundError`]: If there is no such Platform.
            [`db.limits.LimitError`]: `invalid_limit` or `version_conflict`.
            `ValueError`: If `reason` is missing or blank.
        """
        clearing = value is None
        event = _CEILING_CLEARED if clearing else _CEILING_UPDATED
        details: dict[str, object] = {"platform": platform, "limit": name}
        refusal: tuple[str, Exception] | None = None
        result: LimitChange | None = None
        with self._platform_admin(principal, event, details=details, reason=reason or "") as cursor:
            row = cursor.execute(
                "SELECT id FROM hpc_platforms WHERE id::text = %s OR slug = %s",
                (platform.strip(), platform.strip()),
            ).fetchone()
            if row is None:
                refusal = ("platform_not_found", PlatformNotFoundError("No such Platform"))
            else:
                try:
                    if clearing:
                        cleared = store.clear_ceiling(
                            cursor, row["id"], name, expected_version=expected_version
                        )
                        result = LimitChange(cleared is not None, None)
                    else:
                        stored, changed = store.set_ceiling(
                            cursor,
                            row["id"],
                            name,
                            value,
                            expected_version=expected_version,
                            actor_user_id=principal.user_id,
                        )
                        result = LimitChange(changed, stored)
                except LimitError as exc:
                    refusal = (exc.reason, exc)
        if refusal is not None:
            self._denied(principal, event, refusal[0], None, details)
            raise refusal[1]
        assert result is not None
        logger.info(
            "Platform limit ceiling %s platform=%s limit=%s changed=%s user_id=%s",
            "cleared" if clearing else "set",
            platform,
            name,
            result.changed,
            principal.user_id,
        )
        return result
