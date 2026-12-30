"""
What the database keeps about packages for Platforms whose compute nodes have no
network (migration 0053, #435): each waiting run's download, the wheels of each lock,
wheels to check before their next use, and whether a ready environment could be built
again.

Controller-internal. Reads that can show a package name go through one execution of
one Project, which the caller has already authorized. Every time is the database's own
clock, so Controllers agree.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, LiteralString
from uuid import UUID

from ..wheel_selection import Refusal
from ._transaction import as_uuid, transaction
from .executions import FINAL_ATTEMPT_STATUSES

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from .connection import Database

__all__ = [
    "DownloadProgress",
    "EnvironmentSelection",
    "PackageDownload",
    "PackageRegistry",
    "StoreUse",
]

_ACTIVE_PHASES = ("waiting", "downloading", "checking")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REASON = re.compile(r"[a-z][a-z_]{0,63}")
_ARCHITECTURE = re.compile(r"[a-z0-9_]{1,32}")
_MAX_INTEGER = 2**31 - 1
_MAX_BIGINT = 2**63 - 1

_DOWNLOAD = (
    "d.attempt_id, d.environment_id, d.phase, d.list_sha256, d.files, d.files_done, "
    "d.bytes, d.bytes_done, d.reason, d.created_at, d.updated_at, d.finished_at"
)

COMMIT_TIME = timedelta(minutes=1)
"""How long the transaction that ends a run may take, from its start until others see it."""

SELECTION_RETRY = timedelta(hours=24)
"""When a check that gave no answer is due again."""

# The attempts among %(attempts)s that still wait: `submitting`, no `sbatch` begun and
# nobody asked to cancel. Locks their rows, in one order, so a cancellation or a
# recovery either came first and the attempt isn't here, or waits until this commits.
_WAITING = (
    "waiting AS MATERIALIZED (SELECT id, platform_id FROM execution_attempts "
    "WHERE id = ANY(%(attempts)s::bigint[]) AND status = 'submitting' "
    "AND sbatch_fence = 'armed' AND cancel_requested_at IS NULL "
    "ORDER BY id FOR NO KEY UPDATE)"
)


def _hash(value: str, name: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ValueError(f"{name} must be 64 lowercase hex digits")
    return value


@dataclass(frozen=True)
class DownloadProgress:
    """How far a download is: `phase` (`waiting`, `downloading` or `checking`) and what
    is in the store or on its way."""

    phase: str
    files_done: int = 0
    bytes_done: int = 0

    def __post_init__(self) -> None:
        # One statement updates every waiting run, so a bad value must fail here.
        if self.phase not in _ACTIVE_PHASES:
            raise ValueError("Unknown download phase")
        if not 0 <= self.files_done <= _MAX_INTEGER or not 0 <= self.bytes_done <= _MAX_BIGINT:
            raise ValueError("Download progress is out of range")


@dataclass(frozen=True)
class PackageDownload:
    """
    One attempt's package download, as recorded.

    Attributes:
        phase (`str`): `waiting`, `downloading`, `checking`, `ready` or `failed`. An
            attempt that ended otherwise keeps the last one.
        list_sha256 (`str | None`), files (`int | None`): Set once the wheels are chosen.
        bytes (`int | None`): `None` also when the lock doesn't give every size.
        reason (`str | None`): A fixed code, for `failed`.
    """

    attempt_id: int
    environment_id: str
    phase: str
    list_sha256: str | None
    files: int | None
    files_done: int
    bytes: int | None
    bytes_done: int
    reason: str | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None


@dataclass(frozen=True)
class EnvironmentSelection:
    """Whether an environment could be built again: `result` is `unknown`, `supported`
    or `refused`, and `refusals` names every package that prevents it."""

    environment_id: str
    result: str
    refusals: tuple[Refusal, ...]


@dataclass(frozen=True)
class StoreUse:
    """
    Whether a file of the store is in use.

    Attributes:
        protected (`bool`): An attempt that isn't final has it in its wheel list. Taken
            from the attempt's status, never from the download's `finished_at`: a run
            still needs its wheels after the download, and the row of one that was
            cancelled may stay open.
        idle (`timedelta`): Since the last sign of a run that listed it, by the
            database's clock. For a finished run that is about when it ended.
    """

    protected: bool
    idle: timedelta


@dataclass(frozen=True)
class EnvironmentUse:
    """
    Where an environment was used on a Platform, and what is known about building it again.

    Attributes:
        partitions (`frozenset[str | None]`): Of every attempt, as it was admitted (a
            comma-separated list for an automatic placement). `None`: not recorded.
        results (`Mapping[str, str]`): `unknown`, `supported` or `refused` by architecture,
            under the policy that was asked about.
        tried (`Mapping[str, datetime]`): When the check of an `unknown` one was last
            started, by architecture.
        waits (`frozenset[str]`): The architectures whose check isn't due again yet.
    """

    partitions: frozenset[str | None]
    results: Mapping[str, str]
    tried: Mapping[str, datetime]
    waits: frozenset[str]


class PackageRegistry:
    """
    Records and reads for package downloads.

    Args:
        database ([`db.Database`]): The Controller's database.
    """

    def __init__(self, database: Database):
        self.database = database

    # Waiting runs ----------------------------------------------------------------

    def keep_waiting(self, waiting: Mapping[int, DownloadProgress | None]) -> frozenset[int]:
        """
        Updates every waiting attempt in one statement, so that recovery
        ([`db.ExecutionRegistry.mark_interrupted`]) leaves it alone, and records its
        progress unless that is `None`.

        This is also the check before an attempt takes a slot, a lead, a step or a
        thread: only those returned may.

        Returns:
            `frozenset[int]`: The attempts that still wait. Any other one was
                cancelled, settled, or has an `sbatch` behind it.
        """
        if not waiting:
            return frozenset()
        known = [(attempt, progress) for attempt, progress in waiting.items() if progress]
        with transaction(self.database, None, "update waiting attempts") as cursor:
            rows = cursor.execute(
                f"WITH {_WAITING}, "
                "progress AS (SELECT * FROM unnest(%(known)s::bigint[], %(phases)s::text[], "
                "%(files)s::integer[], %(bytes)s::bigint[]) AS p (id, phase, files, bytes)), "
                # Clamped, never refused: a wrong number must not stop the other runs.
                "recorded AS (UPDATE attempt_package_downloads d SET "
                "phase = CASE WHEN d.list_sha256 IS NULL THEN 'waiting' ELSE p.phase END, "
                "files_done = LEAST(p.files, COALESCE(d.files, 0)), "
                "bytes_done = CASE WHEN d.list_sha256 IS NULL THEN 0 "
                "ELSE LEAST(p.bytes, d.bytes) END, updated_at = now() "
                "FROM waiting w JOIN progress p ON p.id = w.id "
                "WHERE d.attempt_id = w.id AND d.finished_at IS NULL) "
                "UPDATE execution_attempts a SET updated_at = now() "
                "FROM waiting w WHERE a.id = w.id RETURNING a.id",
                {
                    "attempts": list(waiting),
                    "known": [attempt for attempt, _ in known],
                    "phases": [progress.phase for _, progress in known],
                    "files": [progress.files_done for _, progress in known],
                    "bytes": [progress.bytes_done for _, progress in known],
                },
            ).fetchall()
        return frozenset(row["id"] for row in rows)

    def join_download(self, attempt_id: int, environment_id: str) -> bool:
        """Records, once, that a waiting attempt needs packages. `False` if it no longer
        waits or already has a record."""
        with transaction(self.database, None, "record a package download") as cursor:
            row = cursor.execute(
                f"WITH {_WAITING} INSERT INTO attempt_package_downloads "
                "(attempt_id, platform_id, environment_id) "
                "SELECT id, platform_id, %(environment)s FROM waiting "
                "ON CONFLICT (attempt_id) DO NOTHING RETURNING attempt_id",
                {
                    "attempts": [attempt_id],
                    "environment": _hash(environment_id, "environment_id"),
                },
            ).fetchone()
        return row is not None

    def list_wheels(
        self,
        attempts: Collection[int],
        *,
        platform_id: UUID | str,
        list_sha256: str,
        wheels: Iterable[str],
        total_bytes: int | None,
    ) -> frozenset[int]:
        """
        Records the chosen wheels, before the first byte is downloaded: from then on
        cleanup keeps them while one of these attempts is unfinished.

        Args:
            wheels (`Iterable[str]`): The wheels' SHA-256 hashes.
            total_bytes (`int | None`): `None` if the lock doesn't give every size.

        Returns:
            `frozenset[int]`: The attempts that wait and now have this list. If it is
                empty, nothing may be downloaded.

        Raises:
            `ValueError`: If the same list hash is recorded with other wheels.
        """
        platform = as_uuid(platform_id, "platform_id")
        _hash(list_sha256, "list_sha256")
        hashes = sorted({_hash(wheel, "A wheel's hash") for wheel in wheels})
        if total_bytes is not None and not 0 <= total_bytes <= _MAX_BIGINT:
            raise ValueError("total_bytes is out of range")
        with transaction(self.database, None, "record a wheel list") as cursor:
            cursor.execute(
                "INSERT INTO wheel_lists (platform_id, list_sha256, wheels) "
                "VALUES (%s, %s, %s) ON CONFLICT (platform_id, list_sha256) DO NOTHING",
                (platform, list_sha256, hashes),
            )
            same = cursor.execute(
                "SELECT wheels = %s::text[] AS same FROM wheel_lists "
                "WHERE platform_id = %s AND list_sha256 = %s",
                (hashes, platform, list_sha256),
            ).fetchone()
            if same is None or not same["same"]:
                raise ValueError("This list hash is recorded with other wheels")
            rows = cursor.execute(
                f"WITH {_WAITING} UPDATE attempt_package_downloads d SET "
                "list_sha256 = %(list)s, files = %(files)s, bytes = %(bytes)s, "
                "updated_at = now() FROM waiting w "
                "WHERE d.attempt_id = w.id AND d.platform_id = %(platform)s "
                "AND d.finished_at IS NULL "
                "AND (d.list_sha256 IS NULL OR d.list_sha256 = %(list)s) "
                "RETURNING d.attempt_id",
                {
                    "attempts": list(attempts),
                    "platform": platform,
                    "list": list_sha256,
                    "files": len(hashes),
                    "bytes": total_bytes,
                },
            ).fetchall()
        return frozenset(row["attempt_id"] for row in rows)

    def finish_downloads(
        self, attempts: Collection[int], *, reason: str | None = None
    ) -> frozenset[int]:
        """
        Makes the downloads of waiting attempts final: `ready`, or `failed` with the
        fixed code `reason`. A failed run records this before its attempt fails.

        Returns:
            `frozenset[int]`: The attempts whose download this call finished.
        """
        if reason is not None and not _REASON.fullmatch(reason):
            raise ValueError("reason must be a fixed code")
        with transaction(self.database, None, "finish package downloads") as cursor:
            rows = cursor.execute(
                f"WITH {_WAITING} UPDATE attempt_package_downloads d SET "
                "phase = CASE WHEN %(reason)s::text IS NULL THEN 'ready' ELSE 'failed' END, "
                "reason = %(reason)s, "
                "files_done = CASE WHEN %(reason)s::text IS NULL THEN files ELSE files_done END, "
                "bytes_done = CASE WHEN %(reason)s::text IS NULL "
                "THEN COALESCE(bytes, bytes_done) ELSE bytes_done END, "
                "finished_at = now(), updated_at = now() FROM waiting w "
                "WHERE d.attempt_id = w.id AND d.finished_at IS NULL "
                "AND (%(reason)s::text IS NOT NULL OR d.list_sha256 IS NOT NULL) "
                "RETURNING d.attempt_id",
                {"attempts": list(attempts), "reason": reason},
            ).fetchall()
        return frozenset(row["attempt_id"] for row in rows)

    def downloads(self, execution_id: str, *, project_id: UUID | str) -> dict[int, PackageDownload]:
        """The execution's downloads by attempt ID; `{}` outside `project_id`."""
        with transaction(self.database, None, "read package downloads") as cursor:
            rows = cursor.execute(
                f"SELECT {_DOWNLOAD} FROM attempt_package_downloads d "
                "JOIN execution_attempts a ON a.id = d.attempt_id "
                "JOIN executions e ON e.execution_id = a.execution_id "
                "WHERE a.execution_id = %s AND e.project_id = %s",
                (execution_id, as_uuid(project_id, "project_id")),
            ).fetchall()
        return {row["attempt_id"]: PackageDownload(**row) for row in rows}

    def active_downloads(
        self, attempts: Collection[int], *, project_id: UUID | str
    ) -> dict[int, PackageDownload]:
        """
        The downloads that `attempts` of `project_id` wait for now, by attempt ID. The row
        of an attempt that was cancelled, interrupted or went on isn't among them, though
        it may still be open.
        """
        if not attempts:
            return {}
        with transaction(self.database, None, "read active package downloads") as cursor:
            rows = cursor.execute(
                f"SELECT {_DOWNLOAD} FROM attempt_package_downloads d "
                "JOIN execution_attempts a ON a.id = d.attempt_id "
                "JOIN executions e ON e.execution_id = a.execution_id "
                "WHERE d.attempt_id = ANY(%s::bigint[]) AND e.project_id = %s "
                "AND a.status = 'submitting' AND a.sbatch_fence = 'armed' "
                "AND d.phase = ANY(%s)",
                (list(attempts), as_uuid(project_id, "project_id"), list(_ACTIVE_PHASES)),
            ).fetchall()
        return {row["attempt_id"]: PackageDownload(**row) for row in rows}

    # Wheels to check before use ---------------------------------------------------

    def mark_list(self, platform_id: UUID | str, list_sha256: str) -> int:
        """
        Marks every wheel of a list "check before use", each with a new number, also
        one that is marked already.

        Returns:
            `int`: How many were marked.

        Raises:
            `LookupError`: If the list isn't recorded, so nothing was marked.
        """
        key = (as_uuid(platform_id, "platform_id"), _hash(list_sha256, "list_sha256"))
        with transaction(self.database, None, "mark wheels for a check") as cursor:
            known = cursor.execute(
                "SELECT 1 FROM wheel_lists WHERE platform_id = %s AND list_sha256 = %s", key
            ).fetchone()
            if known is None:
                raise LookupError("The wheel list is not recorded")
            return cursor.execute(
                "INSERT INTO wheel_checks (platform_id, sha256) "
                "SELECT platform_id, unnest(wheels) AS sha256 FROM wheel_lists "
                "WHERE platform_id = %s AND list_sha256 = %s ORDER BY sha256 "
                "ON CONFLICT (platform_id, sha256) DO UPDATE SET mark = DEFAULT, "
                "marked_at = now()",
                key,
            ).rowcount

    def marks(self, platform_id: UUID | str, wheels: Iterable[str]) -> dict[str, int]:
        """The marked ones among `wheels`, each with its mark's number. Read it before
        the check starts, for [`db.packages.PackageRegistry.clear_mark`]."""
        with transaction(self.database, None, "read marked wheels") as cursor:
            rows = cursor.execute(
                "SELECT sha256, mark FROM wheel_checks WHERE platform_id = %s AND sha256 = ANY(%s)",
                (
                    as_uuid(platform_id, "platform_id"),
                    [_hash(wheel, "A wheel's hash") for wheel in wheels],
                ),
            ).fetchall()
        return {row["sha256"]: row["mark"] for row in rows}

    def clear_mark(self, platform_id: UUID | str, wheel: str, mark: int) -> bool:
        """Removes a wheel's mark after a check, only if it still has the number noted
        before that check. `False` means it was marked again, or is already cleared."""
        with transaction(self.database, None, "clear a wheel's mark") as cursor:
            return (
                cursor.execute(
                    "DELETE FROM wheel_checks WHERE platform_id = %s AND sha256 = %s AND mark = %s",
                    (
                        as_uuid(platform_id, "platform_id"),
                        _hash(wheel, "A wheel's hash"),
                        mark,
                    ),
                ).rowcount
                == 1
            )

    # Which files of the store are in use --------------------------------------------

    def wheel_use(self, platform_id: UUID | str, wheels: Iterable[str]) -> dict[str, StoreUse]:
        """
        How the wheels with these hashes are used on a Platform. One that isn't in the
        answer was never listed there: the cleanup leaves it alone.

        Every call reads what is committed when it starts. A run commits its list before
        it looks into the store, so a cleanup that calls this **after** it set a wheel
        aside sees every run that may have found the wheel.
        """
        return self._use("unnest(l.wheels)", "l.wheels && %(asked)s::text[]", platform_id, wheels)

    def list_use(self, platform_id: UUID | str, lists: Iterable[str]) -> dict[str, StoreUse]:
        """The same for the lists with these hashes."""
        return self._use(
            "(VALUES (l.list_sha256))", "l.list_sha256 = ANY(%(asked)s)", platform_id, lists
        )

    def ended_since(self, platform_id: UUID | str, seconds: float) -> bool:
        """Whether a run that downloaded packages for a Platform has ended in the last
        `seconds`. What only that run needed is unused since then.

        It looks back [`db.packages.COMMIT_TIME`] further: `updated_at` is when the last
        transaction began, and nobody could see it before it was committed. So a run can
        count that ended earlier, which costs the caller only another look.
        """
        with transaction(self.database, None, "read whether a run has ended") as cursor:
            row = cursor.execute(
                "SELECT 1 FROM execution_attempts a "
                "JOIN attempt_package_downloads d ON d.attempt_id = a.id "
                "WHERE d.platform_id = %s AND a.status = ANY(%s) "
                "AND a.updated_at >= now() - %s LIMIT 1",
                (
                    as_uuid(platform_id, "platform_id"),
                    list(FINAL_ATTEMPT_STATUSES),
                    timedelta(seconds=seconds) + COMMIT_TIME,
                ),
            ).fetchone()
        return row is not None

    def build_jobs(self, platform_id: UUID | str, jobs: Iterable[int]) -> dict[int, datetime]:
        """
        When these build jobs of a Platform were submitted, by the database's clock: each
        time was stored before `sbatch` ran.

        Left out: a job that isn't in the records, which are written best effort, and an ID
        that several builds have had. Nobody can say then whose directory it is.
        """
        asked = sorted(set(jobs))
        if not asked:
            return {}
        with transaction(self.database, None, "read the build jobs") as cursor:
            rows = cursor.execute(
                "SELECT b.slurm_job_id, min(b.queued_at) AS queued_at "
                "FROM attempt_environment_builds b "
                "JOIN execution_attempts a ON a.id = b.attempt_id "
                "WHERE a.platform_id = %s AND b.slurm_job_id = ANY(%s) "
                "GROUP BY b.slurm_job_id HAVING count(*) = 1",
                (as_uuid(platform_id, "platform_id"), asked),
            ).fetchall()
        return {row["slurm_job_id"]: row["queued_at"] for row in rows}

    def _use(
        self,
        items: LiteralString,
        having: LiteralString,
        platform_id: UUID | str,
        hashes: Iterable[str],
    ) -> dict[str, StoreUse]:
        asked = sorted({_hash(value, "A file's hash") for value in hashes})
        if not asked:
            return {}
        with transaction(self.database, None, "read which packages are in use") as cursor:
            rows = cursor.execute(
                "WITH lists AS MATERIALIZED (SELECT l.list_sha256, l.created_at, l.wheels "
                f"FROM wheel_lists l WHERE l.platform_id = %(platform)s AND {having}), "
                "runs AS (SELECT d.list_sha256, "
                "bool_or(a.status <> ALL(%(final)s)) AS protected, "
                "max(GREATEST(d.updated_at, a.updated_at)) AS used_at "
                "FROM attempt_package_downloads d "
                "JOIN execution_attempts a ON a.id = d.attempt_id "
                "WHERE d.platform_id = %(platform)s "
                "AND d.list_sha256 IN (SELECT list_sha256 FROM lists) GROUP BY d.list_sha256) "
                "SELECT i.sha256, COALESCE(bool_or(r.protected), false) AS protected, "
                "now() - max(GREATEST(l.created_at, r.used_at)) AS idle "
                f"FROM lists l CROSS JOIN LATERAL {items} AS i (sha256) "
                "LEFT JOIN runs r ON r.list_sha256 = l.list_sha256 "
                "WHERE i.sha256 = ANY(%(asked)s) GROUP BY i.sha256",
                {
                    "platform": as_uuid(platform_id, "platform_id"),
                    "asked": asked,
                    "final": list(FINAL_ATTEMPT_STATUSES),
                },
            ).fetchall()
        return {row["sha256"]: StoreUse(row["protected"], row["idle"]) for row in rows}

    # Whether a ready environment could be built again -------------------------------

    def link_selection(
        self, attempt_id: int, environment_id: str, *, architecture: str, policy: str
    ) -> int | None:
        """
        Links an attempt, once, to the result for its environment on its Platform,
        which starts as `unknown`.

        Returns:
            `int | None`: The result's ID if its check is due, for
                [`db.packages.PackageRegistry.claim_selection`]; otherwise `None`.
        """
        if not _ARCHITECTURE.fullmatch(architecture):
            raise ValueError("Invalid architecture")
        values = {
            "attempt": attempt_id,
            "environment": _hash(environment_id, "environment_id"),
            "architecture": architecture,
            "policy": _hash(policy, "policy"),
            "retry": SELECTION_RETRY,
        }
        with transaction(self.database, None, "record an environment's check") as cursor:
            cursor.execute(
                "INSERT INTO environment_selections "
                "(platform_id, environment_id, architecture, policy) "
                "SELECT platform_id, %(environment)s, %(architecture)s, %(policy)s "
                "FROM execution_attempts WHERE id = %(attempt)s "
                "ON CONFLICT (platform_id, environment_id, architecture, policy) DO NOTHING",
                values,
            )
            row = cursor.execute(
                "SELECT s.id, s.result = 'unknown' AND (s.tried_at IS NULL "
                "OR s.tried_at < now() - %(retry)s) AS due "
                "FROM environment_selections s "
                "JOIN execution_attempts a ON a.platform_id = s.platform_id "
                "WHERE a.id = %(attempt)s AND s.environment_id = %(environment)s "
                "AND s.architecture = %(architecture)s AND s.policy = %(policy)s",
                values,
            ).fetchone()
            if row is None:
                return None
            cursor.execute(
                "INSERT INTO attempt_environment_selections (attempt_id, selection_id) "
                "VALUES (%s, %s) ON CONFLICT (attempt_id) DO NOTHING",
                (attempt_id, row["id"]),
            )
        return row["id"] if row["due"] else None

    def propose_selection(
        self, platform_id: UUID | str, environment_id: str, *, architecture: str, policy: str
    ) -> int | None:
        """As [`db.packages.PackageRegistry.link_selection`], but for no attempt."""
        if not _ARCHITECTURE.fullmatch(architecture):
            raise ValueError("Invalid architecture")
        values = {
            "platform": as_uuid(platform_id, "platform_id"),
            "environment": _hash(environment_id, "environment_id"),
            "architecture": architecture,
            "policy": _hash(policy, "policy"),
            "retry": SELECTION_RETRY,
        }
        with transaction(self.database, None, "record an environment's check") as cursor:
            cursor.execute(
                "INSERT INTO environment_selections "
                "(platform_id, environment_id, architecture, policy) "
                "VALUES (%(platform)s, %(environment)s, %(architecture)s, %(policy)s) "
                "ON CONFLICT (platform_id, environment_id, architecture, policy) DO NOTHING",
                values,
            )
            row = cursor.execute(
                "SELECT id FROM environment_selections WHERE platform_id = %(platform)s "
                "AND environment_id = %(environment)s AND architecture = %(architecture)s "
                "AND policy = %(policy)s AND result = 'unknown' "
                "AND (tried_at IS NULL OR tried_at < now() - %(retry)s)",
                values,
            ).fetchone()
        return None if row is None else row["id"]

    def environment_uses(
        self, platform_id: UUID | str, environment_ids: Iterable[str], *, policy: str
    ) -> dict[str, EnvironmentUse]:
        """Where each of these environments was used, and the results of its checks under
        `policy`. One that no attempt on this Platform asked for isn't in the answer."""
        ids = sorted({_hash(e, "environment_id") for e in environment_ids})
        values = {
            "platform": as_uuid(platform_id, "platform_id"),
            "ids": ids,
            "digests": ["sha256:" + e for e in ids],
            "policy": _hash(policy, "policy"),
            "retry": SELECTION_RETRY,
        }
        with transaction(self.database, None, "read environments' checks") as cursor:
            used = cursor.execute(
                "SELECT e.requested_options ->> 'environment_digest' AS digest, "
                "array_agg(DISTINCT CASE WHEN jsonb_typeof(o.value) = 'string' "
                "THEN o.value #>> '{}' END) AS partitions "
                "FROM executions e JOIN execution_attempts a USING (execution_id) "
                "LEFT JOIN execution_attempt_options o "
                "ON o.attempt_id = a.id AND o.name = 'partition' "
                "WHERE a.platform_id = %(platform)s "
                "AND e.requested_options ->> 'environment_digest' = ANY(%(digests)s) GROUP BY 1",
                values,
            ).fetchall()
            checks = cursor.execute(
                "SELECT environment_id, architecture, result, tried_at, "
                "result = 'unknown' AND tried_at >= now() - %(retry)s AS waits "
                "FROM environment_selections WHERE platform_id = %(platform)s "
                "AND policy = %(policy)s AND environment_id = ANY(%(ids)s)",
                values,
            ).fetchall()
        found = {}
        for row in used:
            env = row["digest"].removeprefix("sha256:")
            own = {c["architecture"]: c for c in checks if c["environment_id"] == env}
            found[env] = EnvironmentUse(
                frozenset(row["partitions"]),
                {machine: check["result"] for machine, check in own.items()},
                {m: c["tried_at"] for m, c in own.items() if c["tried_at"] is not None},
                frozenset(m for m, c in own.items() if c["waits"]),
            )
        return found

    def claim_selection(self, selection_id: int) -> bool:
        """Takes a check that is due, right before it runs: `True` for one caller only,
        in any Controller. If it gives no answer, it is due again after a day."""
        with transaction(self.database, None, "start an environment's check") as cursor:
            row = cursor.execute(
                "UPDATE environment_selections SET tried_at = now() "
                "WHERE id = %s AND result = 'unknown' "
                "AND (tried_at IS NULL OR tried_at < now() - %s) RETURNING id",
                (selection_id, SELECTION_RETRY),
            ).fetchone()
        return row is not None

    def decide_selection(self, selection_id: int, refusals: Collection[Refusal]) -> bool:
        """Fills in a check's result, once: `refused` with every package in `refusals`,
        or `supported` if there is none. A check without an answer records nothing."""
        names = json.dumps([asdict(refusal) for refusal in refusals]) if refusals else None
        with transaction(self.database, None, "record an environment's check result") as cursor:
            row = cursor.execute(
                "UPDATE environment_selections SET result = %s, refusals = %s::jsonb, "
                "decided_at = now() WHERE id = %s AND result = 'unknown' RETURNING id",
                ("refused" if refusals else "supported", names, selection_id),
            ).fetchone()
        return row is not None

    def selections(
        self, execution_id: str, *, project_id: UUID | str
    ) -> dict[int, EnvironmentSelection]:
        """The results linked to the execution's attempts, by attempt ID; `{}` outside
        `project_id`. The only way to read package names."""
        with transaction(self.database, None, "read environment checks") as cursor:
            rows = cursor.execute(
                "SELECT l.attempt_id, s.environment_id, s.result, s.refusals "
                "FROM attempt_environment_selections l "
                "JOIN environment_selections s ON s.id = l.selection_id "
                "JOIN execution_attempts a ON a.id = l.attempt_id "
                "JOIN executions e ON e.execution_id = a.execution_id "
                "WHERE a.execution_id = %s AND e.project_id = %s",
                (execution_id, as_uuid(project_id, "project_id")),
            ).fetchall()
        return {
            row["attempt_id"]: EnvironmentSelection(
                row["environment_id"],
                row["result"],
                tuple(Refusal(**refusal) for refusal in row["refusals"] or ()),
            )
            for row in rows
        }
