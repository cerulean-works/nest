"""
Stored settings versions and the replica heartbeat (migration 0046, #428 item 1).

[`db.config_versions.ConfigVersionStore`] reads the current version of each
section in `config_versions` and records each Controller replica's lease and drift
reports. It never writes a settings version: import and editing come with later
releases, and the 0046 triggers register their forward-guard requirements.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from ..runtime_settings import StoredVersion
from ._transaction import transaction
from .connection import Database

__all__ = ["ConfigVersionStore", "DriftReport", "ReplicaState"]

REPLICA_RETENTION_DAYS = 7
"""Replicas whose lease expired this long ago are removed, with their reports."""


@dataclass(frozen=True)
class DriftReport:
    """
    One replica's comparison of its env and file values with a section.

    Attributes:
        scope (`str`), section (`str`), platform_id (`UUID | None`): The section.
        document_version (`int | None`), schema_version (`int | None`): The stored
            version compared against, `None` while the section is not stored.
        bootstrap_digest (`str`): See [`runtime_settings.bootstrap_digest`].
        drifted_fields (`tuple[str, ...]`): Field keys that differ; never values.
        reported_at (`datetime | None`): When the replica reported it.
    """

    scope: str
    section: str
    document_version: int | None
    schema_version: int | None
    bootstrap_digest: str
    drifted_fields: tuple[str, ...] = ()
    platform_id: UUID | None = None
    reported_at: datetime | None = None


@dataclass(frozen=True)
class ReplicaState:
    """A Controller replica's lease and its latest reports."""

    replica_id: UUID
    started_at: datetime
    heartbeat_at: datetime
    lease_expires_at: datetime
    live: bool
    nest_version: str | None
    reports: tuple[DriftReport, ...] = field(default_factory=tuple)


class ConfigVersionStore:
    """Reads `config_versions`; writes only the replica heartbeat."""

    def __init__(self, database: Database):
        self.database = database

    def current(self) -> list[StoredVersion]:
        """The latest version of every stored section."""
        with transaction(self.database, None, "read the stored settings") as cursor:
            cursor.execute(
                "SELECT DISTINCT ON (scope, section, platform_id) scope, section, platform_id, "
                "version, schema_version, document, actor, reason, created_at "
                "FROM config_versions ORDER BY scope, section, platform_id, version DESC"
            )
            rows = cursor.fetchall()
        return [
            StoredVersion(
                scope=row["scope"],
                section=row["section"],
                version=row["version"],
                schema_version=row["schema_version"],
                document=row["document"],
                actor=row["actor"],
                reason=row["reason"],
                created_at=row["created_at"],
                platform_id=row["platform_id"],
            )
            for row in rows
        ]

    def heartbeat(
        self,
        replica_id: UUID,
        *,
        started_at: datetime,
        lease_seconds: float,
        nest_version: str | None,
        reports: list[DriftReport],
    ) -> None:
        """
        Renews this replica's lease and replaces its drift reports, in one
        transaction, and removes replicas whose lease expired long ago.
        """
        with transaction(self.database, None, "record the replica heartbeat") as cursor:
            cursor.execute(
                "INSERT INTO controller_replicas (replica_id, started_at, heartbeat_at, "
                "lease_expires_at, nest_version) "
                "VALUES (%s, %s, now(), now() + make_interval(secs => %s), %s) "
                "ON CONFLICT (replica_id) DO UPDATE SET heartbeat_at = now(), "
                "lease_expires_at = EXCLUDED.lease_expires_at, "
                "nest_version = EXCLUDED.nest_version",
                (replica_id, started_at, lease_seconds, nest_version),
            )
            cursor.execute("DELETE FROM config_drift_reports WHERE replica_id = %s", (replica_id,))
            for report in reports:
                cursor.execute(
                    "INSERT INTO config_drift_reports (replica_id, scope, section, platform_id, "
                    "document_version, schema_version, bootstrap_digest, drifted_fields, "
                    "reported_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())",
                    (
                        replica_id,
                        report.scope,
                        report.section,
                        report.platform_id,
                        report.document_version,
                        report.schema_version,
                        report.bootstrap_digest,
                        list(report.drifted_fields),
                    ),
                )
            cursor.execute(
                "DELETE FROM controller_replicas "
                "WHERE lease_expires_at < now() - make_interval(days => %s)",
                (REPLICA_RETENTION_DAYS,),
            )

    def replicas(self) -> list[ReplicaState]:
        """Every recorded replica, live ones first, with its reports."""
        with transaction(self.database, None, "read the replica heartbeats") as cursor:
            cursor.execute(
                "SELECT replica_id, started_at, heartbeat_at, lease_expires_at, nest_version, "
                "lease_expires_at > now() AS live FROM controller_replicas "
                "ORDER BY lease_expires_at > now() DESC, started_at DESC"
            )
            replicas = cursor.fetchall()
            cursor.execute(
                "SELECT replica_id, scope, section, platform_id, document_version, "
                "schema_version, bootstrap_digest, drifted_fields, reported_at "
                "FROM config_drift_reports ORDER BY scope, section, platform_id"
            )
            reports: dict[UUID, list[DriftReport]] = {}
            for row in cursor.fetchall():
                reports.setdefault(row["replica_id"], []).append(
                    DriftReport(
                        scope=row["scope"],
                        section=row["section"],
                        platform_id=row["platform_id"],
                        document_version=row["document_version"],
                        schema_version=row["schema_version"],
                        bootstrap_digest=row["bootstrap_digest"],
                        drifted_fields=tuple(row["drifted_fields"]),
                        reported_at=row["reported_at"],
                    )
                )
        return [
            ReplicaState(
                replica_id=row["replica_id"],
                started_at=row["started_at"],
                heartbeat_at=row["heartbeat_at"],
                lease_expires_at=row["lease_expires_at"],
                live=row["live"],
                nest_version=row["nest_version"],
                reports=tuple(reports.get(row["replica_id"], ())),
            )
            for row in replicas
        ]
