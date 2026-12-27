"""
GPU-hours from recorded Slurm accounting (#456): the one computation every view uses.

An attempt's GPU-hours are its allocated GPUs (`alloc_gpus`, read from the recorded
`AllocTRES`: `gres/gpu`, or the sum of its typed entries) times the time its Slurm
allocation ran (`end_time - start_time`), attributed to the execution's owner (a
User, or a service principal for CI) and its Project.

**GPU type.** GPUs count under the logical type the inventory mapped their typed
GRES to when Slurm's record was collected (`observed_gpu_type`, and for each type of
an allocation of several, `observed_gpu_types`), else the typed GRES Slurm named; a
type named with zero GPUs gets none. An allocation of several
types is split by each type's count: `gres/gpu:h100=1,gres/gpu:a100=1` for an hour
is one H100-hour and one A100-hour. GPUs Slurm named no type for, or whose split
the record does not tell, count under `unknown`, never under another type, so the
GPU types of a range add up to its total. Only attempts with a
`recorded` accounting row (migration 0031) that has a start, an end and an
`AllocTRES` count; attempts that allocated no GPU count nothing.

**Time range.** Each attempt's allocation is clipped to the range `[start, end)`:
an attempt that ran from 23:00 to 01:00 adds one hour to a range ending at
midnight and one to the range that starts there. Grouping by `day` or `month`
clips the same way to each UTC calendar period, so the periods of a range add up
to the range's total. An attempt counts once in `attempts` for every group it
adds time to.

**What is not counted** ([`db.gpu_usage.uncounted`]), so a total is never
silently understated:

- `running`: attempts still live (submitted, running, or `unknown` with a Slurm
  job), without an accounting row yet;
- `pending`: final attempts whose accounting the collector has not settled yet;
- `unavailable`: final attempts Slurm never gave a final record for;
- `incomplete`: recorded rows without a start, an end or an `AllocTRES`, with an
  end before the start, or with GPUs in a form Nest does not read.

Each is counted in every range its possible allocation overlaps: from its
submission to when Nest saw it end, or still open while it is live. So an attempt
that ran across two months and is still `pending` is flagged in both, rather than
missing from the first. They may include attempts that used no GPU:
until Slurm reports the allocation, nothing says. Attempts that ended before
migration 0031, and attempts the Controller may not query with its own
credentials (a user-owned HPC identity), have no accounting row and appear
nowhere: Nest counts only the jobs it submitted and may account for.

**CPU-hours** ([`db.gpu_usage.cpu_usage`], #460), next to the GPU-hours and on the
same rows: the CPUs Slurm allocated (`alloc_cpus`, the `cpu=` of `AllocTRES`)
times the same time, for every recorded attempt that has a CPU count and a
start and an end, with or without GPUs. They say what was allocated, not the
CPU time the job used (`TotalCPU`). They are grouped by Platform, never by GPU
type: the CPUs of an allocation of several GPU types cannot be split between
them. A Platform with no GPU has CPU-hours and no GPU-hours.

What the CPU-hours leave out ([`db.gpu_usage.cpu_uncounted`]) is counted like
`uncounted`, except for `incomplete`: a recorded row without a `cpu=` count is
incomplete for the CPU-hours while its GPU-hours may well be counted, and a
row with GPUs in a form Nest does not read is the other way round.

The functions take the caller's cursor: who may see which figures is decided by
[`authz.UsageService`], not here. They read only; nothing is stored.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, LiteralString
from uuid import UUID

import psycopg
from psycopg import sql

from .._logging import get_logger
from ._transaction import transaction
from .connection import Database, DatabaseError

logger = get_logger("nest.db.gpu_usage")

__all__ = [
    "GROUPS",
    "MAX_RANGE",
    "UNKNOWN_GPU_TYPE",
    "CpuUsage",
    "GpuUsage",
    "Uncounted",
    "UsageFilter",
    "cpu_uncounted",
    "cpu_usage",
    "gpu_usage",
    "read_snapshot",
    "snapshot",
    "uncounted",
]

GROUPS = ("user", "project", "platform", "gpu_type", "day", "month")
"""What [`db.gpu_usage.gpu_usage`] can group by, in any combination (at most one
of `day` and `month`)."""

CPU_GROUPS = ("user", "project", "platform", "day", "month")
"""What [`db.gpu_usage.cpu_usage`] can group by, in any combination (at most one
of `day` and `month`): the groups of [`db.gpu_usage.GROUPS`] without `gpu_type`."""

UNCOUNTED_GROUPS = ("user", "project", "platform", "day", "month")
"""What [`db.gpu_usage.uncounted`] can group by: an attempt not yet recorded has
no allocated GPU type. By `day` or `month` it counts in every period its possible
allocation overlaps within the range."""

MAX_RANGE = timedelta(days=731)
"""The longest range a query may name."""

_STEPS: dict[str, LiteralString] = {"day": "interval '1 day'", "month": "interval '1 month'"}

_COLUMNS: dict[str, tuple[LiteralString, ...]] = {
    "user": ("user_id", "service_principal_id"),
    "project": ("project_id",),
    "platform": ("platform_id",),
    "gpu_type": ("gpu_type",),
    "day": ("period",),
    "month": ("period",),
}

UNKNOWN_GPU_TYPE = "unknown"
"""The GPU type of GPUs Slurm allocated without a type, or whose split between
several types its record does not tell."""

_TYPED_GPU: LiteralString = "'gres/gpu:([A-Za-z0-9_.-]+)=([0-9]+)'"

# How many GPUs of each type an attempt allocated: each type with a positive typed
# count, under the logical type the inventory mapped it to (`observed_gpu_type` for
# one type, `observed_gpu_types` for each of several, 0051), else Slurm's name.
# GPUs no typed entry accounts for, or all of them when the typed entries add up to
# more than the total, are `unknown`; a type named with zero GPUs gets none. Two
# GRES names the inventory maps to one type count together under it.
_PARTS: LiteralString = (
    "CROSS JOIN LATERAL (SELECT count(DISTINCT m[1]) AS types, "
    "COALESCE(sum(m[2]::numeric), 0) AS gpus FROM regexp_matches(acc.alloc_tres, "
    + _TYPED_GPU
    + ", 'g') AS m WHERE m[2]::numeric > 0) typed "
    "CROSS JOIN LATERAL ("
    "SELECT CASE WHEN typed.types = 1 THEN COALESCE(acc.observed_gpu_type, "
    "acc.observed_gpu_types ->> m[1], m[1]) "
    "ELSE COALESCE(acc.observed_gpu_types ->> m[1], m[1]) END AS gpu_type, "
    "sum(m[2]::numeric) AS gpus "
    "FROM regexp_matches(acc.alloc_tres, "
    + _TYPED_GPU
    + ", 'g') AS m WHERE m[2]::numeric > 0 AND typed.gpus <= acc.alloc_gpus GROUP BY m[1] "
    "UNION ALL SELECT 'unknown', CASE WHEN typed.gpus > acc.alloc_gpus THEN acc.alloc_gpus "
    "ELSE acc.alloc_gpus - typed.gpus END WHERE typed.gpus <> acc.alloc_gpus) part "
)

# Recorded attempts that allocated GPUs and whose allocation overlaps the range: one
# row per GPU type, the first (by type) marked to count the attempt once.
_COUNTED: LiteralString = (
    "SELECT e.project_id, e.owner_user_id AS user_id, "
    "e.owner_service_principal_id AS service_principal_id, acc.platform_id, "
    "part.gpu_type, acc.attempt_id, part.gpus, "
    "row_number() OVER (PARTITION BY acc.attempt_id ORDER BY part.gpu_type) = 1 AS is_first, "
    "GREATEST(acc.start_time, %(start)s) AS s, LEAST(acc.end_time, %(end)s) AS f "
    "FROM execution_attempt_accounting acc "
    "JOIN execution_attempts t ON t.id = acc.attempt_id "
    "JOIN executions e ON e.execution_id = t.execution_id "
    + _PARTS
    + "WHERE acc.status = 'recorded' AND acc.alloc_tres IS NOT NULL "
    "AND acc.alloc_gpus > 0 AND acc.start_time IS NOT NULL AND acc.end_time IS NOT NULL "
    "AND acc.start_time < %(end)s AND acc.end_time > %(start)s AND part.gpus > 0"
)

# Recorded, but nothing to count from: no start, end or AllocTRES, an end before the
# start (clock skew), or GPUs in a form `parse_tres` does not read.
_INCOMPLETE: LiteralString = (
    "(acc.alloc_tres IS NULL OR acc.start_time IS NULL OR acc.end_time IS NULL "
    "OR acc.end_time < acc.start_time "
    "OR (acc.alloc_gpus IS NULL AND acc.alloc_tres LIKE '%%gres/gpu%%'))"
)

# Attempts the GPU-hours cannot count, each with the span its allocation may
# overlap: from submission to when Nest saw it end, or open while live. Three
# branches, each served by an index (0014 `execution_attempts_live`, 0051
# `execution_attempt_accounting_unsettled` and `_incomplete`), so a read does not
# scan every attempt ever run.
_OWNER: LiteralString = (
    "e.project_id, e.owner_user_id AS user_id, "
    "e.owner_service_principal_id AS service_principal_id, t.platform_id, "
)
# The branches every left-out count shares: live attempts without a row yet, and
# rows not settled. `UNION ALL` joins them to the `incomplete` branch of one figure.
_UNSETTLED: LiteralString = (
    "SELECT " + _OWNER + "'running' AS kind, COALESCE(t.submitted_at, t.created_at) AS since, "
    "COALESCE(t.finished_at, 'infinity'::timestamptz) AS until "
    "FROM execution_attempts t "
    "JOIN executions e ON e.execution_id = t.execution_id "
    "WHERE t.status IN ('submitted', 'running', 'unknown') AND t.slurm_job_id IS NOT NULL "
    "AND NOT EXISTS (SELECT 1 FROM execution_attempt_accounting acc "
    "WHERE acc.attempt_id = t.id) "
    "UNION ALL "
    "SELECT " + _OWNER + "acc.status AS kind, COALESCE(t.submitted_at, t.created_at), "
    "COALESCE(t.finished_at, acc.enqueued_at, 'infinity'::timestamptz) "
    "FROM execution_attempt_accounting acc "
    "JOIN execution_attempts t ON t.id = acc.attempt_id "
    "JOIN executions e ON e.execution_id = t.execution_id "
    "WHERE acc.status IN ('pending', 'unavailable') "
    "UNION ALL "
)

_INCOMPLETE_SELECT: LiteralString = (
    "SELECT " + _OWNER + "'incomplete', COALESCE(t.submitted_at, t.created_at), "
    "COALESCE(t.finished_at, acc.enqueued_at, 'infinity'::timestamptz) "
    "FROM execution_attempt_accounting acc "
    "JOIN execution_attempts t ON t.id = acc.attempt_id "
    "JOIN executions e ON e.execution_id = t.execution_id "
    "WHERE acc.status = 'recorded' AND "
)

# The predicate of the index `execution_attempt_accounting_incomplete` (0051).
_UNCOUNTED: LiteralString = _UNSETTLED + _INCOMPLETE_SELECT + _INCOMPLETE

# Recorded rows the CPU-hours cannot count. This predicate is not the one of that
# index, so the planner reads the recorded rows for it, once per figure.
_CPU_INCOMPLETE: LiteralString = (
    "(acc.alloc_cpus IS NULL OR acc.start_time IS NULL OR acc.end_time IS NULL "
    "OR acc.end_time < acc.start_time)"
)
_CPU_UNCOUNTED: LiteralString = _UNSETTLED + _INCOMPLETE_SELECT + _CPU_INCOMPLETE

# Every recorded attempt that allocated CPUs and whose allocation overlaps the range:
# one row, with or without GPUs. Served by 0051
# `execution_attempt_accounting_recorded_span`.
_CPU_COUNTED: LiteralString = (
    "SELECT e.project_id, e.owner_user_id AS user_id, "
    "e.owner_service_principal_id AS service_principal_id, acc.platform_id, "
    "acc.attempt_id, acc.alloc_cpus AS cpus, "
    "GREATEST(acc.start_time, %(start)s) AS s, LEAST(acc.end_time, %(end)s) AS f "
    "FROM execution_attempt_accounting acc "
    "JOIN execution_attempts t ON t.id = acc.attempt_id "
    "JOIN executions e ON e.execution_id = t.execution_id "
    "WHERE acc.status = 'recorded' AND acc.alloc_cpus IS NOT NULL "
    "AND acc.start_time IS NOT NULL AND acc.end_time IS NOT NULL "
    "AND acc.start_time < %(end)s AND acc.end_time > %(start)s "
    "AND acc.end_time > acc.start_time"
)


@dataclass(frozen=True)
class UsageFilter:
    """
    Which attempts a query covers. `None` leaves a dimension unfiltered; an empty
    collection matches nothing.

    Attributes:
        start (`datetime`): Start of the range, inclusive; timezone-aware.
        end (`datetime`): End of the range, exclusive; after `start`, at most
            [`db.gpu_usage.MAX_RANGE`] later.
        project_ids (`Collection[UUID]`, *optional*): Only these Projects.
        user_ids (`Collection[UUID]`, *optional*): Only executions these Users own
            (leaves out service principals' executions).
        platform_ids (`Collection[UUID]`, *optional*): Only these Platforms.
        gpu_types (`Collection[str]`, *optional*): Only these GPU types (the logical
            type the inventory mapped, else the typed GRES Slurm named, else
            [`db.gpu_usage.UNKNOWN_GPU_TYPE`]); the GPUs of other types an attempt
            allocated are left out of the figures. Ignored by
            [`db.gpu_usage.uncounted`].
    """

    start: datetime
    end: datetime
    project_ids: Collection[UUID] | None = None
    user_ids: Collection[UUID] | None = None
    platform_ids: Collection[UUID] | None = None
    gpu_types: Collection[str] | None = None

    def __post_init__(self):
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("the range needs timezone-aware times")
        if self.end <= self.start:
            raise ValueError("the range must end after it starts")
        if self.end - self.start > MAX_RANGE:
            raise ValueError(f"the range must be at most {MAX_RANGE.days} days")

    def _where(
        self, project: str, user: str, platform: str
    ) -> tuple[sql.Composable, dict[str, object]]:
        """The filter's conditions on the query's columns, and their parameters."""
        conditions: list[sql.Composable] = []
        params: dict[str, object] = {"start": self.start, "end": self.end}
        for name, column, values in (
            ("project_ids", project, self.project_ids),
            ("user_ids", user, self.user_ids),
            ("platform_ids", platform, self.platform_ids),
        ):
            if values is not None:
                conditions.append(
                    sql.SQL(" AND {} = ANY({})").format(_column(column), sql.Placeholder(name))
                )
                params[name] = list(values)
        return sql.Composed(conditions), params


def _column(dotted: str) -> sql.Composable:
    return sql.Identifier(*dotted.split("."))


@dataclass(frozen=True)
class GpuUsage:
    """
    One group's GPU usage. Only the attributes of the query's `group_by` are set.

    Attributes:
        gpu_seconds (`int`): GPU-seconds, rounded to the second.
        attempts (`int`): Attempts that added time to the group.
        user_id (`UUID`, *optional*): The owning User (`user`).
        service_principal_id (`UUID`, *optional*): The owning service principal,
            when no User owns the execution (`user`).
        project_id (`UUID`, *optional*): `project`.
        platform_id (`UUID`, *optional*): `platform`.
        gpu_type (`str`, *optional*): `gpu_type`; [`db.gpu_usage.UNKNOWN_GPU_TYPE`]
            when Slurm named no type or its record does not tell the split.
        period (`date`, *optional*): First day of the UTC day or month (`day`,
            `month`).
        primary_attempts (`int`): The attempts counted only under their first GPU
            type, so that adding them up across `gpu_type` groups counts an attempt
            with GPUs of several types once.
    """

    gpu_seconds: int
    attempts: int
    user_id: UUID | None = None
    service_principal_id: UUID | None = None
    project_id: UUID | None = None
    platform_id: UUID | None = None
    gpu_type: str | None = None
    period: date | None = None
    primary_attempts: int = 0

    @property
    def gpu_hours(self) -> float:
        """GPU-hours."""
        return self.gpu_seconds / 3600


@dataclass(frozen=True)
class CpuUsage:
    """
    One group's CPU usage (see the module documentation). Only the attributes of
    the query's `group_by` are set.

    Attributes:
        cpu_seconds (`int`): CPU-seconds, rounded to the second.
        attempts (`int`): Attempts that added time to the group.
        user_id (`UUID`, *optional*): The owning User (`user`).
        service_principal_id (`UUID`, *optional*): The owning service principal,
            when no User owns the execution (`user`).
        project_id (`UUID`, *optional*): `project`.
        platform_id (`UUID`, *optional*): `platform`.
        period (`date`, *optional*): First day of the UTC day or month (`day`,
            `month`).
    """

    cpu_seconds: int
    attempts: int
    user_id: UUID | None = None
    service_principal_id: UUID | None = None
    project_id: UUID | None = None
    platform_id: UUID | None = None
    period: date | None = None

    @property
    def cpu_hours(self) -> float:
        """CPU-hours."""
        return self.cpu_seconds / 3600


@dataclass(frozen=True)
class Uncounted:
    """
    How many attempts one group's GPU-hours leave out, and why (see the module
    documentation). Only the attributes of the query's `group_by` are set.
    """

    running: int = 0
    pending: int = 0
    unavailable: int = 0
    incomplete: int = 0
    user_id: UUID | None = None
    service_principal_id: UUID | None = None
    project_id: UUID | None = None
    platform_id: UUID | None = None
    period: date | None = None

    @property
    def total(self) -> int:
        """Every attempt left out."""
        return self.running + self.pending + self.unavailable + self.incomplete


def _group_columns(group_by: Sequence[str], allowed: Sequence[str]) -> list[LiteralString]:
    unknown = [g for g in group_by if g not in allowed]
    if unknown:
        raise ValueError(f"cannot group by {', '.join(unknown)}; use {', '.join(allowed)}")
    if "day" in group_by and "month" in group_by:
        raise ValueError("group by day or by month, not both")
    columns: list[LiteralString] = []
    for group in group_by:
        for column in _COLUMNS[group]:
            if column not in columns:
                columns.append(column)
    return columns


def _utc(cursor: Any) -> None:
    """Calendar periods are UTC days and months, whatever the session's time zone."""
    cursor.execute("SELECT set_config('TimeZone', 'UTC', true)")


def _timed(
    cursor: Any,
    columns: list[LiteralString],
    counted: LiteralString,
    value: LiteralString,
    measures: LiteralString,
    where: sql.Composable,
    params: dict[str, object],
    unit: LiteralString | None,
) -> list[dict[str, Any]]:
    """The rows of one figure over time: `counted` gives each attempt a span `s`
    to `f` and a `value` on each side of what is summed; clipped to each period."""
    if unit is None:
        spans = sql.SQL("SELECT c.*, NULL::date AS period, c.s AS ps, c.f AS pf FROM counted c")
    else:
        _utc(cursor)
        spans = sql.SQL(
            "SELECT c.*, p.period::date AS period, GREATEST(c.s, p.period) AS ps, "
            "LEAST(c.f, p.period + {step}) AS pf FROM counted c "
            "CROSS JOIN LATERAL generate_series(date_trunc({unit}, c.s), c.f, {step}) "
            "AS p(period)"
        ).format(unit=sql.Literal(unit), step=sql.SQL(_STEPS[unit]))
    keys = sql.SQL(", ").join(sql.Identifier(c) for c in columns)
    query = sql.SQL(
        "WITH counted AS ({counted}{where}), spans AS ({spans}) "
        "SELECT {select}{measures} FROM spans WHERE pf > ps "
        "{group}ORDER BY seconds DESC{order}"
    ).format(
        counted=sql.SQL(counted),
        where=where,
        spans=spans,
        select=keys + sql.SQL(", ") if columns else sql.SQL(""),
        measures=sql.SQL(
            "COALESCE(round(sum({value} * extract(epoch FROM pf - ps))), 0)::bigint "
            "AS seconds, count(DISTINCT attempt_id) AS attempts{extra}"
        ).format(value=sql.SQL(value), extra=sql.SQL(measures)),
        group=sql.SQL("GROUP BY {} ").format(keys) if columns else sql.SQL(""),
        order=sql.SQL(", ") + keys if columns else sql.SQL(""),
    )
    return cursor.execute(query, params).fetchall()


def _unit(group_by: Sequence[str]) -> LiteralString | None:
    return "day" if "day" in group_by else "month" if "month" in group_by else None


def gpu_usage(
    cursor: Any, usage_filter: UsageFilter, group_by: Sequence[str] = ()
) -> list[GpuUsage]:
    """
    GPU-hours of the filtered attempts, grouped by any of [`db.gpu_usage.GROUPS`].

    Without `group_by` the answer is one row, the total (zero when nothing ran).
    Grouped, a group that used no GPU time has no row. Rows come most GPU-seconds
    first.

    Raises:
        `ValueError`: If `group_by` names an unknown group, or both `day` and `month`.
    """
    columns = _group_columns(group_by, GROUPS)
    where, params = usage_filter._where("e.project_id", "e.owner_user_id", "acc.platform_id")
    if usage_filter.gpu_types is not None:
        where = where + sql.SQL(" AND part.gpu_type = ANY(%(gpu_types)s)")
        params["gpu_types"] = list(usage_filter.gpu_types)
    rows = _timed(
        cursor,
        columns,
        _COUNTED,
        "gpus",
        # Each type an attempt used counts it; the total counts it once.
        ", count(DISTINCT attempt_id) FILTER (WHERE is_first) AS primary_attempts",
        where,
        params,
        _unit(group_by),
    )
    return [
        GpuUsage(
            int(row["seconds"]),
            int(row["attempts"]),
            **{c: row[c] for c in columns},
            primary_attempts=int(row["primary_attempts"]),
        )
        for row in rows
    ]


def cpu_usage(
    cursor: Any, usage_filter: UsageFilter, group_by: Sequence[str] = ()
) -> list[CpuUsage]:
    """
    CPU-hours of the filtered attempts, grouped by any of [`db.gpu_usage.CPU_GROUPS`]:
    every recorded attempt that allocated CPUs, with or without GPUs. Without
    `group_by` the answer is one row, the total (zero when nothing ran). Grouped,
    a group that used no CPU time has no row. Rows come most CPU-seconds first.

    Raises:
        `ValueError`: If `group_by` names another group, or both `day` and `month`.
    """
    columns = _group_columns(group_by, CPU_GROUPS)
    where, params = usage_filter._where("e.project_id", "e.owner_user_id", "acc.platform_id")
    rows = _timed(cursor, columns, _CPU_COUNTED, "cpus", "", where, params, _unit(group_by))
    return [
        CpuUsage(int(row["seconds"]), int(row["attempts"]), **{c: row[c] for c in columns})
        for row in rows
    ]


def _uncounted(
    cursor: Any,
    usage_filter: UsageFilter,
    columns: list[LiteralString],
    branches: LiteralString,
    unit: LiteralString | None,
) -> list[Uncounted]:
    where, params = usage_filter._where("x.project_id", "x.user_id", "x.platform_id")
    if unit is None:
        spans = sql.SQL("SELECT x.*, NULL::date AS period FROM uncounted x")
    else:
        _utc(cursor)
        # Each period of the range the attempt's possible allocation overlaps.
        spans = sql.SQL(
            "SELECT x.*, p.period::date AS period FROM uncounted x "
            "CROSS JOIN LATERAL generate_series(date_trunc({unit}, GREATEST(x.since, "
            "%(start)s)), LEAST(x.until, %(end)s), {step}) AS p(period) "
            "WHERE p.period < LEAST(x.until, %(end)s)"
        ).format(unit=sql.Literal(unit), step=sql.SQL(_STEPS[unit]))
    keys = sql.SQL(", ").join(sql.Identifier(c) for c in columns)
    query = sql.SQL(
        "WITH uncounted AS (SELECT * FROM ({branches}) x "
        "WHERE x.since < %(end)s AND x.until > %(start)s{where}), spans AS ({spans}) "
        "SELECT {select}count(*) FILTER (WHERE kind = 'running') AS running, "
        "count(*) FILTER (WHERE kind = 'pending') AS pending, "
        "count(*) FILTER (WHERE kind = 'unavailable') AS unavailable, "
        "count(*) FILTER (WHERE kind = 'incomplete') AS incomplete "
        "FROM spans {group}"
    ).format(
        branches=sql.SQL(branches),
        where=where,
        spans=spans,
        select=keys + sql.SQL(", ") if columns else sql.SQL(""),
        group=sql.SQL("GROUP BY {} ORDER BY {}").format(keys, keys) if columns else sql.SQL(""),
    )
    rows = cursor.execute(query, params).fetchall()
    return [
        Uncounted(
            int(row["running"]),
            int(row["pending"]),
            int(row["unavailable"]),
            int(row["incomplete"]),
            **{c: row[c] for c in columns},
        )
        for row in rows
    ]


def uncounted(
    cursor: Any, usage_filter: UsageFilter, group_by: Sequence[str] = ()
) -> list[Uncounted]:
    """
    How many of the filtered attempts [`db.gpu_usage.gpu_usage`] cannot count yet,
    grouped by any of [`db.gpu_usage.UNCOUNTED_GROUPS`]. Without `group_by` the
    answer is one row; grouped, only groups with something left out have one.

    Raises:
        `ValueError`: If `group_by` names another group, or both `day` and `month`.
    """
    return _uncounted(
        cursor,
        usage_filter,
        _group_columns(group_by, UNCOUNTED_GROUPS),
        _UNCOUNTED,
        _unit(group_by),
    )


def cpu_uncounted(
    cursor: Any, usage_filter: UsageFilter, group_by: Sequence[str] = ()
) -> list[Uncounted]:
    """
    How many of the filtered attempts [`db.gpu_usage.cpu_usage`] cannot count yet:
    [`db.gpu_usage.uncounted`] with `incomplete` read for the CPU-hours (see the
    module documentation). Without `group_by` the answer is one row; grouped, only
    groups with something left out have one.

    Raises:
        `ValueError`: If `group_by` names another group, or both `day` and `month`.
    """
    return _uncounted(
        cursor,
        usage_filter,
        _group_columns(group_by, UNCOUNTED_GROUPS),
        _CPU_UNCOUNTED,
        _unit(group_by),
    )


def snapshot(cursor: Any) -> None:
    """
    Makes the rest of the caller's transaction read one snapshot (`REPEATABLE READ`),
    so an attempt the collector settles between two reads is counted
    exactly once: by [`db.gpu_usage.gpu_usage`] or by [`db.gpu_usage.uncounted`].
    Call it first in the transaction, before any other statement. (Not read only:
    the authorization reads in the same transaction share-lock the rows they read.)
    """
    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")


SNAPSHOT_ATTEMPTS = 3
"""How many times [`db.gpu_usage.read_snapshot`] runs a read that a concurrent
change made fail to serialize."""

_RETRYABLE = frozenset({"40001", "40P01"})
"""`serialization_failure` and `deadlock_detected`: the read changed nothing, so
running it again in a new snapshot is safe."""


def read_snapshot[T](
    database: Database,
    what: str,
    read: Callable[[psycopg.Cursor[dict[str, Any]]], T],
    *,
    attempts: int = SNAPSHOT_ATTEMPTS,
) -> T:
    """
    Runs `read` in one transaction that reads one snapshot ([`db.gpu_usage.snapshot`]),
    and runs it again in a fresh one, at most `attempts` times in all, when a
    concurrent change makes it fail to serialize (such as a role change while the
    authorization read share-locks it). `read` must change nothing.

    Raises:
        [`db.DatabaseError`]: The last failure, or any other.
    """
    for attempt in range(1, attempts + 1):
        try:
            with database.connection() as conn, transaction(database, conn, what) as cursor:
                snapshot(cursor)
                return read(cursor)
        except DatabaseError as exc:
            if getattr(exc, "sqlstate", None) not in _RETRYABLE or attempt >= attempts:
                raise
            logger.info("GPU usage read retried sqlstate=%s attempt=%s", exc.sqlstate, attempt)
    raise AssertionError("unreachable")


def utc_day(value: date) -> datetime:
    """Midnight UTC at the start of `value`."""
    return datetime(value.year, value.month, value.day, tzinfo=UTC)
