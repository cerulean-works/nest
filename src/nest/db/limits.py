"""
Project usage limits and Platform limit ceilings (F02c).

A Project's Owners and Admins may bound their own Project's use of Nest-managed
compute (`project_usage_limits`, migration 0025), for every Platform together or
for one Platform; platform administrators may set per-Platform ceilings
(`platform_limit_ceilings`), the most any Project's limit can be there. Both are
optional: no row means no Nest limit from that source.

Admission (F02a) reads them with [`db.limits.effective_limits`] inside the
transaction that records the attempt, share-locking the rows it reads, and
enforces the smallest of the Project's value, the Platform's ceiling and the
deployment's `NEST_LIMIT_*` setting. Changing a limit never touches a reservation:
live attempts keep what they hold, and only new admissions see the new value.

The writes here take the caller's cursor: authorization belongs to
[`authz.LimitService`], which runs them in the transaction that checked the
caller's role. Each write is audited by the 0025 triggers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from ..config import COMPUTE_QUOTAS, MAX_LIMIT, AdmissionLimits

__all__ = [
    "LIMIT_NAMES",
    "AboveCeilingError",
    "EffectiveLimit",
    "LimitError",
    "LimitVersionConflictError",
    "PlatformCeiling",
    "ProjectLimit",
    "UsageTotals",
    "clear_ceiling",
    "clear_project_limit",
    "effective_limits",
    "max_value",
    "set_ceiling",
    "set_project_limit",
]

PER_REQUEST_LIMITS = ("cpu_per_request", "gpu_per_request", "nodes_per_request", "walltime_seconds")
"""Limits on one request: checked against what the attempt itself reserves."""

PER_PROJECT_LIMITS = ("cpu_per_project", "gpu_per_project", "active_per_project")
"""Limits on what a Project's live attempts hold together."""

LIMIT_NAMES = PER_REQUEST_LIMITS + PER_PROJECT_LIMITS
"""Every limit a Project or a Platform ceiling may set (the 0025 check constraint)."""

MAX_WALLTIME_SECONDS = MAX_LIMIT * 100
"""Largest walltime limit, in seconds, like `NEST_LIMIT_WALLTIME`."""

SOURCES = ("project", "platform_ceiling", "deployment")
"""Where an effective limit comes from, most specific first: on a tie it is named
after the earlier one."""


def max_value(name: str) -> int:
    """The largest value limit `name` may be set to."""
    return MAX_WALLTIME_SECONDS if name == "walltime_seconds" else MAX_LIMIT


class LimitError(ValueError):
    """A limit change was refused. Nothing was changed.

    Attributes:
        reason (`str`): Machine-readable reason, for the API and the audit log.
    """

    reason = "invalid_limit"


class LimitVersionConflictError(LimitError):
    """
    The limit changed since the caller read it (optimistic concurrency).

    Attributes:
        current_version (`int`): The version now stored; `0` when there is none.
    """

    reason = "version_conflict"

    def __init__(self, current_version: int):
        self.current_version = current_version
        super().__init__(
            "The limit was changed by someone else since you read it "
            f"(it is now at version {current_version}); reload and try again"
        )


class AboveCeilingError(LimitError):
    """
    The value is above the Platform's ceiling for that limit.

    Attributes:
        ceiling (`int`): The ceiling.
    """

    reason = "above_platform_ceiling"

    def __init__(self, ceiling: int):
        self.ceiling = ceiling
        super().__init__(f"The value is above this Platform's ceiling of {ceiling}")


class LimitLockedError(LimitError):
    """
    A platform administrator set this limit as an override: the Project's Owners
    and Admins may not raise, lower or clear it. Only another override may.

    Attributes:
        current_version (`int`): The version now stored.
    """

    reason = "locked_by_platform_override"

    def __init__(self, current_version: int):
        self.current_version = current_version
        super().__init__(
            "A platform administrator set this limit; only a platform administrator "
            "can change or clear it"
        )


@dataclass(frozen=True)
class ProjectLimit:
    """
    One stored Project limit.

    Attributes:
        project_id (`UUID`): The Project.
        platform_id (`UUID | None`): The Platform it applies to; `None` for the
            Project's use of every Platform together.
        name (`str`): One of [`db.limits.LIMIT_NAMES`].
        value (`int`): The bound.
        version (`int`): Optimistic-concurrency version; `1` when first set.
        updated_by_user_id (`UUID | None`): Who set the current value.
        updated_at (`datetime`): When.
        locked (`bool`): Set by a platform administrator's override; the
            Project's Owners and Admins may not change or clear it.
    """

    project_id: UUID
    platform_id: UUID | None
    name: str
    value: int
    version: int
    updated_by_user_id: UUID | None
    updated_at: datetime
    locked: bool = False


@dataclass(frozen=True)
class PlatformCeiling:
    """
    One stored Platform ceiling: the most any Project's limit can be there, and
    itself a limit on every Project's use of the Platform.
    """

    platform_id: UUID
    name: str
    value: int
    version: int
    updated_by_user_id: UUID | None
    updated_at: datetime


@dataclass(frozen=True)
class EffectiveLimit:
    """
    A limit admission enforces, and why.

    Attributes:
        name (`str`): The limit.
        value (`int`): The bound.
        source (`str`): `project`, `platform_ceiling` or `deployment`.
        scope (`str`): What it counts. `request` for a per-request limit;
            `project` for a Project's live attempts on every Platform; `platform`
            for its live attempts on the attempt's Platform only.
    """

    name: str
    value: int
    source: str
    scope: str

    def summary(self) -> dict[str, object]:
        return {"limit": self.name, "value": self.value, "source": self.source, "scope": self.scope}


@dataclass(frozen=True)
class UsageTotals:
    """What live attempts hold: count, CPUs and GPUs."""

    active: int = 0
    cpu: int = 0
    gpu: int = 0


def _check_value(name: str, value: object) -> int:
    if name not in LIMIT_NAMES:
        raise LimitError(f"Unknown limit {name!r}; one of {', '.join(LIMIT_NAMES)}")
    if isinstance(value, bool) or not isinstance(value, int):
        raise LimitError("value must be a whole number")
    if not 1 <= value <= max_value(name):
        raise LimitError(f"{name} must be between 1 and {max_value(name)}")
    return value


def _check_version(expected: object) -> int:
    if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
        raise LimitError("expected_version must be the version you read (0 when there was none)")
    return expected


def _project_limit(row: dict[str, Any]) -> ProjectLimit:
    return ProjectLimit(
        row["project_id"],
        row["platform_id"],
        row["limit_name"],
        int(row["value"]),
        row["version"],
        row["updated_by_user_id"],
        row["updated_at"],
        bool(row["locked"]),
    )


def _ceiling(row: dict[str, Any]) -> PlatformCeiling:
    return PlatformCeiling(
        row["platform_id"],
        row["limit_name"],
        int(row["value"]),
        row["version"],
        row["updated_by_user_id"],
        row["updated_at"],
    )


_PROJECT_COLUMNS = (
    "project_id, platform_id, limit_name, value, version, updated_by_user_id, updated_at, locked"
)
_CEILING_COLUMNS = "platform_id, limit_name, value, version, updated_by_user_id, updated_at"


def project_limits(cursor: Any, project_id: UUID) -> list[ProjectLimit]:
    """Every stored limit of the Project, Project-wide ones first."""
    rows = cursor.execute(
        f"SELECT {_PROJECT_COLUMNS} FROM project_usage_limits WHERE project_id = %s "
        "ORDER BY platform_id NULLS FIRST, limit_name",
        (project_id,),
    ).fetchall()
    return [_project_limit(row) for row in rows]


def overridden_projects(cursor: Any) -> list[dict[str, Any]]:
    """Every Project that has a stored limit, with how many, for platform administrators."""
    return cursor.execute(
        "SELECT l.project_id, p.name, count(*) AS limits, max(l.updated_at) AS updated_at "
        "FROM project_usage_limits l JOIN projects p ON p.id = l.project_id "
        "WHERE p.deleted_at IS NULL GROUP BY l.project_id, p.name ORDER BY p.name, l.project_id"
    ).fetchall()


def ceilings(cursor: Any, platform_ids: list[UUID] | None = None) -> list[PlatformCeiling]:
    """The stored ceilings, of `platform_ids` only when given."""
    rows = cursor.execute(
        f"SELECT {_CEILING_COLUMNS} FROM platform_limit_ceilings "
        "WHERE %(all)s OR platform_id = ANY(%(ids)s) ORDER BY platform_id, limit_name",
        {"all": platform_ids is None, "ids": list(platform_ids or [])},
    ).fetchall()
    return [_ceiling(row) for row in rows]


def project_usage(cursor: Any, project_id: UUID) -> tuple[UsageTotals, dict[UUID, UsageTotals]]:
    """
    What the Project's live attempts hold now, in total and by Platform, from
    their reservations (the same counts admission uses).
    """
    rows = cursor.execute(
        "SELECT r.platform_id, count(*) AS active, COALESCE(sum(r.cpu), 0) AS cpu, "
        "COALESCE(sum(r.gpu), 0) AS gpu FROM execution_reservations r "
        "JOIN execution_attempts a ON a.id = r.attempt_id "
        "WHERE r.project_id = %s "
        "AND a.status IN ('submitting', 'submitted', 'running', 'unknown') "
        "GROUP BY r.platform_id",
        (project_id,),
    ).fetchall()
    by_platform = {
        row["platform_id"]: UsageTotals(int(row["active"]), int(row["cpu"]), int(row["gpu"]))
        for row in rows
    }
    total = UsageTotals(
        sum(u.active for u in by_platform.values()),
        sum(u.cpu for u in by_platform.values()),
        sum(u.gpu for u in by_platform.values()),
    )
    return total, by_platform


def _lock_key(cursor: Any, *parts: object) -> None:
    """Serializes writers of one limit key, so creating it twice is a version conflict."""
    cursor.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        ("nest.limits:" + ":".join("all" if p is None else str(p) for p in parts),),
    )


def set_project_limit(
    cursor: Any,
    project_id: UUID,
    platform_id: UUID | None,
    name: str,
    value: object,
    *,
    expected_version: object,
    actor_user_id: UUID,
    check_ceiling: bool = True,
    override: bool = False,
) -> tuple[ProjectLimit, bool]:
    """
    Sets one of the Project's limits, if it is still at `expected_version` (`0`:
    not set). A Platform-specific value may not exceed that Platform's ceiling.

    A platform administrator's `override` stores the value locked: afterwards
    only another override may change or clear it. The caller marks the
    transaction as an override (`nest.audit_limit_override`), which the
    database requires for that too.

    Returns:
        `(limit, changed)`: The stored limit, and whether anything was written
            (setting the value it already has writes and audits nothing).

    Raises:
        [`db.limits.LimitError`]: If the name or value is invalid.
        [`db.limits.LimitLockedError`]: If an override locked it and this is none.
        [`db.limits.LimitVersionConflictError`]: If it changed meanwhile.
        [`db.limits.AboveCeilingError`]: If the value is above the ceiling.
    """
    value = _check_value(name, value)
    expected = _check_version(expected_version)
    row = _locked_row(cursor, project_id, platform_id, name, override=override)
    current = row["version"] if row else 0
    if current != expected:
        raise LimitVersionConflictError(current)
    if check_ceiling and platform_id is not None:
        ceiling = cursor.execute(
            "SELECT value FROM platform_limit_ceilings WHERE platform_id = %s "
            "AND limit_name = %s FOR SHARE",
            (platform_id, name),
        ).fetchone()
        if ceiling is not None and value > ceiling["value"]:
            raise AboveCeilingError(int(ceiling["value"]))
    if row is not None and int(row["value"]) == value and bool(row["locked"]) == override:
        return _project_limit(row), False
    if row is None:
        row = cursor.execute(
            "INSERT INTO project_usage_limits "
            "(project_id, platform_id, limit_name, value, updated_by_user_id, locked) "
            f"VALUES (%s, %s, %s, %s, %s, %s) RETURNING {_PROJECT_COLUMNS}",
            (project_id, platform_id, name, value, actor_user_id, override),
        ).fetchone()
    else:
        row = cursor.execute(
            "UPDATE project_usage_limits SET value = %s, updated_by_user_id = %s, locked = %s "
            "WHERE project_id = %s AND platform_id IS NOT DISTINCT FROM %s AND limit_name = %s "
            f"RETURNING {_PROJECT_COLUMNS}",
            (value, actor_user_id, override, project_id, platform_id, name),
        ).fetchone()
    return _project_limit(row), True


def _locked_row(
    cursor: Any, project_id: UUID, platform_id: UUID | None, name: str, *, override: bool
) -> dict[str, Any] | None:
    """
    The stored row of one limit key, locked for this transaction's write, after
    refusing a write that is no override to a limit an override locked.
    """
    _lock_key(cursor, "project", project_id, platform_id, name)
    row = cursor.execute(
        f"SELECT {_PROJECT_COLUMNS} FROM project_usage_limits WHERE project_id = %s "
        "AND platform_id IS NOT DISTINCT FROM %s AND limit_name = %s FOR UPDATE",
        (project_id, platform_id, name),
    ).fetchone()
    if row is not None and row["locked"] and not override:
        raise LimitLockedError(row["version"])
    return row


def clear_project_limit(
    cursor: Any,
    project_id: UUID,
    platform_id: UUID | None,
    name: str,
    *,
    expected_version: object,
    override: bool = False,
) -> ProjectLimit | None:
    """
    Clears one of the Project's limits, if it is still at `expected_version`.
    A limit an override locked is cleared only by another `override`.

    Returns:
        The limit that was cleared, or `None` when none was set (and `0` expected).

    Raises:
        [`db.limits.LimitError`]: If the name is unknown.
        [`db.limits.LimitLockedError`]: If an override locked it and this is none.
        [`db.limits.LimitVersionConflictError`]: If it changed meanwhile.
    """
    if name not in LIMIT_NAMES:
        raise LimitError(f"Unknown limit {name!r}")
    expected = _check_version(expected_version)
    _locked_row(cursor, project_id, platform_id, name, override=override)
    row = cursor.execute(
        f"DELETE FROM project_usage_limits WHERE project_id = %s "
        "AND platform_id IS NOT DISTINCT FROM %s AND limit_name = %s AND version = %s "
        f"RETURNING {_PROJECT_COLUMNS}",
        (project_id, platform_id, name, expected),
    ).fetchone()
    if row is not None:
        return _project_limit(row)
    current = cursor.execute(
        "SELECT version FROM project_usage_limits WHERE project_id = %s "
        "AND platform_id IS NOT DISTINCT FROM %s AND limit_name = %s",
        (project_id, platform_id, name),
    ).fetchone()
    if current is not None or expected != 0:
        raise LimitVersionConflictError(current["version"] if current else 0)
    return None


def set_ceiling(
    cursor: Any,
    platform_id: UUID,
    name: str,
    value: object,
    *,
    expected_version: object,
    actor_user_id: UUID,
) -> tuple[PlatformCeiling, bool]:
    """
    Sets a Platform's ceiling for one limit, if it is still at `expected_version`.
    Project values above it stay stored, but admission enforces the ceiling.

    Raises:
        [`db.limits.LimitError`], [`db.limits.LimitVersionConflictError`].
    """
    value = _check_value(name, value)
    expected = _check_version(expected_version)
    _lock_key(cursor, "ceiling", platform_id, name)
    row = cursor.execute(
        f"SELECT {_CEILING_COLUMNS} FROM platform_limit_ceilings "
        "WHERE platform_id = %s AND limit_name = %s FOR UPDATE",
        (platform_id, name),
    ).fetchone()
    current = row["version"] if row else 0
    if current != expected:
        raise LimitVersionConflictError(current)
    if row is not None and int(row["value"]) == value:
        return _ceiling(row), False
    if row is None:
        row = cursor.execute(
            "INSERT INTO platform_limit_ceilings "
            "(platform_id, limit_name, value, updated_by_user_id) "
            f"VALUES (%s, %s, %s, %s) RETURNING {_CEILING_COLUMNS}",
            (platform_id, name, value, actor_user_id),
        ).fetchone()
    else:
        row = cursor.execute(
            "UPDATE platform_limit_ceilings SET value = %s, updated_by_user_id = %s "
            f"WHERE platform_id = %s AND limit_name = %s RETURNING {_CEILING_COLUMNS}",
            (value, actor_user_id, platform_id, name),
        ).fetchone()
    return _ceiling(row), True


def clear_ceiling(
    cursor: Any, platform_id: UUID, name: str, *, expected_version: object
) -> PlatformCeiling | None:
    """Clears a Platform's ceiling for one limit; see [`db.limits.clear_project_limit`]."""
    if name not in LIMIT_NAMES:
        raise LimitError(f"Unknown limit {name!r}")
    expected = _check_version(expected_version)
    _lock_key(cursor, "ceiling", platform_id, name)
    row = cursor.execute(
        "DELETE FROM platform_limit_ceilings WHERE platform_id = %s AND limit_name = %s "
        f"AND version = %s RETURNING {_CEILING_COLUMNS}",
        (platform_id, name, expected),
    ).fetchone()
    if row is not None:
        return _ceiling(row)
    current = cursor.execute(
        "SELECT version FROM platform_limit_ceilings WHERE platform_id = %s AND limit_name = %s",
        (platform_id, name),
    ).fetchone()
    if current is not None or expected != 0:
        raise LimitVersionConflictError(current["version"] if current else 0)
    return None


def _smallest(candidates: list[tuple[int, str]]) -> tuple[int, str] | None:
    """The smallest value; on a tie, the most specific source (see `SOURCES`)."""
    if not candidates:
        return None
    return min(candidates, key=lambda c: (c[0], SOURCES.index(c[1])))


def effective_limits(
    cursor: Any, project_id: UUID, platform_id: UUID, deployment: AdmissionLimits
) -> list[EffectiveLimit]:
    """
    The limits admission enforces for one attempt of `project_id` on
    `platform_id`, read in the admission transaction.

    The Project's rows (Project-wide and for this Platform) and this Platform's
    ceilings are share-locked until the transaction ends, so a concurrent change
    of a limit waits for the admission or is seen by it, never half of each.

    For each limit, the smallest of the Project's values, the Platform's ceiling
    and the deployment's setting applies. A per-Project limit is checked per
    scope: the Project-wide value and the deployment count the Project's live
    attempts on every Platform; a Platform-specific value and the ceiling count
    only those on this Platform. Under `NEST_ADMISSION_POLICY=slurm` the
    deployment's compute quotas are left to Slurm, but limits stored here are
    still enforced: a Project or a platform administrator set them on purpose.
    """
    project_rows = cursor.execute(
        "SELECT platform_id, limit_name, value FROM project_usage_limits "
        "WHERE project_id = %s AND (platform_id IS NULL OR platform_id = %s) "
        "ORDER BY id FOR SHARE",
        (project_id, platform_id),
    ).fetchall()
    ceiling_rows = cursor.execute(
        "SELECT limit_name, value FROM platform_limit_ceilings WHERE platform_id = %s "
        "ORDER BY limit_name FOR SHARE",
        (platform_id,),
    ).fetchall()
    stored: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for row in project_rows:
        scope = "project" if row["platform_id"] is None else "platform"
        stored.setdefault((row["limit_name"], scope), []).append((int(row["value"]), "project"))
    for row in ceiling_rows:
        stored.setdefault((row["limit_name"], "platform"), []).append(
            (int(row["value"]), "platform_ceiling")
        )
    bounds = deployment.bounds()
    effective: list[EffectiveLimit] = []
    for name in LIMIT_NAMES:
        enforced_here = deployment.compute_quotas or name not in COMPUTE_QUOTAS
        configured = [(bounds[name], "deployment")] if enforced_here else []
        if name in PER_REQUEST_LIMITS:
            chosen = _smallest(
                stored.get((name, "project"), []) + stored.get((name, "platform"), []) + configured
            )
            if chosen is not None:
                effective.append(EffectiveLimit(name, chosen[0], chosen[1], "request"))
            continue
        for scope, extra in (("project", configured), ("platform", [])):
            chosen = _smallest(stored.get((name, scope), []) + extra)
            if chosen is not None:
                effective.append(EffectiveLimit(name, chosen[0], chosen[1], scope))
    return effective
