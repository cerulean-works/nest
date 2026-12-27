"""
The Controller's view of its runtime settings and its replica heartbeat (#428 item 1).

[`settings_monitor.SettingsMonitor`] loads the current stored version of each
deployment section (see [`runtime_settings`]) at startup, again whenever
PostgreSQL notifies `nest_config_changed` (emitted by migration 0046 in the
writer's transaction, so every replica sees a change commit) and on a short
periodic check so renders converge even if a notification is missed. It renews
this replica's lease in `controller_replicas` every `interval` seconds and records,
per section, the version it compared against, the digest of its own env and file
values and the names of the fields that differ (`config_drift_reports`). A later
release's *release* step checks those reports; the Console's *Runtime settings*
page shows them and edits them.

A stored version that does not load is reported with its problems and no values;
it never falls back to an earlier version. When the database cannot be read, the
last loaded state is kept and marked stale.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import psycopg

from . import config_file
from ._logging import get_logger
from .config import ConsoleConnectConfig
from .db import SUPPORTED_REQUIREMENTS
from .db.config_versions import ConfigVersionStore, DriftReport, ReplicaState
from .db.connection import Database, DatabaseError
from .runtime_settings import (
    DEPLOYMENT,
    SECTIONS,
    SectionState,
    StoredVersion,
    applies,
    bootstrap_digest,
    console_connect,
    drifted_fields,
    evaluate,
    field_views,
)

logger = get_logger("nest.settings")

HEARTBEAT_INTERVAL = 30.0
"""Seconds between two heartbeats of one replica."""

LEASE_SECONDS = 90.0
"""How long one heartbeat keeps a replica's lease: three missed heartbeats end it."""

NOTIFY_CHANNEL = "nest_config_changed"
"""The PostgreSQL channel the 0046 insert trigger notifies after a settings write."""

CHECK_INTERVAL = 5.0
"""Seconds between periodic checks for a changed version when no notification arrives."""

COLD_START_PROBLEM = "the stored console settings have not been loaded yet"
"""Why `/api/connect` fails closed until the first stored read succeeds."""


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


class SettingsMonitor:
    """
    Loads the stored settings and renews this replica's heartbeat.

    Args:
        resolution ([`config_file.Resolution`]): This replica's env and file values.
        database ([`db.Database`], *optional*): Without it, env and file own every
            section and there is no heartbeat.
        interval (`float`): Seconds between heartbeats.
        lease (`float`): Seconds one heartbeat keeps the lease.
        nest_version (`str`, *optional*): Recorded with the lease.
        check_interval (`float`): Seconds between periodic settings checks, so a
            missed notification still converges within seconds.
    """

    def __init__(
        self,
        resolution: config_file.Resolution,
        database: Database | None = None,
        *,
        interval: float = HEARTBEAT_INTERVAL,
        lease: float = LEASE_SECONDS,
        nest_version: str | None = None,
        check_interval: float = CHECK_INTERVAL,
    ):
        self.resolution = resolution
        self.database = database
        self.store = ConfigVersionStore(database) if database is not None else None
        self.interval = interval
        self.lease = lease
        self.check_interval = check_interval
        self.nest_version = nest_version
        self.replica_id: UUID = uuid4()
        self.started_at = datetime.now(UTC)
        self._lock = threading.Lock()
        self._states: dict[str, SectionState] = {n: SectionState(s) for n, s in SECTIONS.items()}
        self._loaded_at: datetime | None = None
        self._error: str | None = None
        self._unsupported: list[str] = []
        self._cache: dict[tuple[str, int, str], SectionState] = {}
        self._logged: dict[str, tuple] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="nest-settings", daemon=True)
        self._listener: threading.Thread | None = None

    # Loading ------------------------------------------------------------------

    def _evaluate(self, stored: StoredVersion | None, name: str) -> SectionState:
        schema = SECTIONS[name]
        if stored is None:
            return SectionState(schema)
        key = (name, stored.version, stored.digest)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        state = evaluate(schema, stored, self.resolution.environ)
        self._cache = {k: v for k, v in self._cache.items() if k[0] != name}
        self._cache[key] = state
        return state

    def refresh(self) -> Mapping[str, SectionState]:
        """
        Reads and loads the current version of every section.

        Raises:
            [`db.DatabaseError`]: If the database cannot be read; the last loaded
                state is kept and reported as stale.
        """
        if self.store is None:
            return self.states
        try:
            stored = self.store.current()
        except DatabaseError as exc:
            with self._lock:
                self._error = str(exc)
            raise
        current = {v.section: v for v in stored if v.scope == DEPLOYMENT and v.section in SECTIONS}
        other = sorted(
            f"{v.scope}:{v.section}"
            for v in stored
            if not (v.scope == DEPLOYMENT and v.section in SECTIONS)
        )
        states = {name: self._evaluate(current.get(name), name) for name in SECTIONS}
        with self._lock:
            self._states = states
            self._loaded_at = datetime.now(UTC)
            self._error = None
            self._unsupported = other
        self._log(states)
        return states

    def _log(self, states: Mapping[str, SectionState]) -> None:
        for name, state in states.items():
            drift = drifted_fields(state, self.resolution.environ)
            seen = (
                state.stored.version if state.stored else None,
                state.problems,
                tuple(drift),
            )
            if self._logged.get(name) == seen:
                continue
            self._logged[name] = seen
            if state.stored is None:
                continue
            if state.problems:
                logger.error(
                    "Stored settings %s v%d are invalid; no value of the section is used: %s",
                    name,
                    state.stored.version,
                    "; ".join(state.problems),
                )
            elif drift:
                logger.warning(
                    "Configuration warning: the database owns %s (v%d); env and file values "
                    "are ignored for: %s",
                    name,
                    state.stored.version,
                    ", ".join(drift),
                )

    @property
    def states(self) -> Mapping[str, SectionState]:
        with self._lock:
            return dict(self._states)

    @property
    def loaded(self) -> bool:
        """Whether the first read of the stored settings succeeded."""
        with self._lock:
            return self._loaded_at is not None

    @property
    def unavailable(self) -> bool:
        """Whether the database owns the console settings but has not been read yet."""
        return self.store is not None and not self.loaded

    def reports(self) -> list[DriftReport]:
        """This replica's drift report for every section."""
        environ = self.resolution.environ
        return [
            DriftReport(
                scope=state.schema.scope,
                section=name,
                document_version=state.stored.version if state.stored else None,
                schema_version=state.stored.schema_version if state.stored else None,
                bootstrap_digest=bootstrap_digest(state.schema, environ),
                drifted_fields=tuple(drifted_fields(state, environ)),
            )
            for name, state in self.states.items()
        ]

    # Heartbeat ----------------------------------------------------------------

    def beat(self) -> None:
        """Loads the settings, then renews the lease with fresh drift reports."""
        if self.store is None:
            return
        self.refresh()
        self.store.heartbeat(
            self.replica_id,
            started_at=self.started_at,
            lease_seconds=self.lease,
            nest_version=self.nest_version,
            reports=self.reports(),
        )

    def _notify(self) -> None:
        """Listens for `nest_config_changed` and refreshes on every notification."""
        while not self._stop.is_set():
            conn = None
            try:
                assert self.database is not None
                conn = self.database.connect()
                conn.execute(f"LISTEN {NOTIFY_CHANNEL}")
                while not self._stop.is_set():
                    notified = False
                    for _ in conn.notifies(timeout=0.5, stop_after=1):
                        notified = True
                    if not notified:
                        continue
                    try:
                        self.refresh()
                    except DatabaseError as exc:
                        logger.warning(
                            "Settings reload after a change notification failed; keeping the "
                            "last loaded state: %s",
                            exc,
                        )
            except DatabaseError as exc:
                logger.warning("Settings change listener unavailable; retrying: %s", exc)
                if self._stop.wait(1.0):
                    break
            except Exception:
                logger.exception("Settings change listener failed; retrying")
                if self._stop.wait(1.0):
                    break
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except psycopg.Error:
                        logger.debug("Closing the settings listener connection failed")

    def _run(self) -> None:
        tick = min(self.interval, self.check_interval)
        next_beat = time.monotonic() + self.interval
        while not self._stop.wait(tick):
            try:
                now = time.monotonic()
                if now >= next_beat:
                    self.beat()
                    next_beat = now + self.interval
                else:
                    self.refresh()
            except DatabaseError as exc:
                logger.warning("Settings check failed; keeping the last loaded state: %s", exc)
            except Exception:
                logger.exception("Settings heartbeat failed")

    def start(self) -> SettingsMonitor:
        """Runs one heartbeat now, then refreshes on NOTIFY and a periodic check."""
        if self.store is None:
            return self
        try:
            self.beat()
        except DatabaseError as exc:
            logger.warning("Settings heartbeat failed: %s", exc)
        self._thread.start()
        if self.database is not None:
            self._listener = threading.Thread(
                target=self._notify, name="nest-settings-notify", daemon=True
            )
            self._listener.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        for thread in (self._thread, self._listener):
            if thread is not None and thread.is_alive():
                thread.join(timeout=5)

    # Effective connection settings ---------------------------------------------

    def effective_console(
        self, redirect_url: str | None = None
    ) -> tuple[ConsoleConnectConfig | None, list[str]]:
        """
        The stored `console` connection settings when its version applies here, or
        `(None, [])` while env and file own the section. A stored version that is
        invalid or that this Controller cannot apply returns `(None, problems)` so
        the caller fails closed, never falling back to env, file or an earlier
        version. With a database configured but never read successfully, the stored
        section is unknown rather than absent, so this also fails closed.
        """
        if self.unavailable:
            return None, [COLD_START_PROBLEM]
        state = self.states.get("console")
        if state is None or state.stored is None:
            return None, []
        if not applies(state, SUPPORTED_REQUIREMENTS):
            return None, list(state.problems) or [
                "console is stored but cannot be applied by this Controller"
            ]
        return console_connect(state, self.resolution.environ, redirect_url)

    # Console ------------------------------------------------------------------

    def replicas(self) -> list[ReplicaState]:
        return self.store.replicas() if self.store is not None else []

    def view(self) -> dict[str, Any]:
        """The Console's read-only *Runtime settings* answer."""
        with self._lock:
            states = dict(self._states)
            loaded_at, error, other = self._loaded_at, self._error, list(self._unsupported)
        replicas: list[ReplicaState] = []
        replica_error = None
        if self.store is not None:
            try:
                replicas = self.store.replicas()
            except DatabaseError as exc:
                replica_error = str(exc)
        sections = []
        for name, state in states.items():
            stored = state.stored
            applied = applies(state, SUPPORTED_REQUIREMENTS)
            sections.append(
                {
                    "scope": state.schema.scope,
                    "section": name,
                    "title": state.schema.title,
                    "schema_version": state.schema.current.version,
                    "owner": state.owner,
                    "applied": applied,
                    "stored": None
                    if stored is None
                    else {
                        "version": stored.version,
                        "schema_version": stored.schema_version,
                        "actor": stored.actor,
                        "reason": stored.reason,
                        "created_at": _iso(stored.created_at),
                    },
                    "valid": state.valid,
                    "problems": list(state.problems),
                    "fields": field_views(state, self.resolution, applied=applied),
                }
            )
        return {
            "database": self.store is not None,
            "configuration_file": self.resolution.describe(),
            "loaded_at": _iso(loaded_at),
            "stale": error is not None,
            "unsupported_sections": other,
            "replica_id": str(self.replica_id),
            "sections": sections,
            "replicas_error": "unavailable" if replica_error else None,
            "replicas": [
                {
                    "replica_id": str(r.replica_id),
                    "this": r.replica_id == self.replica_id,
                    "started_at": _iso(r.started_at),
                    "heartbeat_at": _iso(r.heartbeat_at),
                    "lease_expires_at": _iso(r.lease_expires_at),
                    "live": r.live,
                    "nest_version": r.nest_version,
                    "reports": [
                        {
                            "section": d.section,
                            "document_version": d.document_version,
                            "schema_version": d.schema_version,
                            "bootstrap_digest": d.bootstrap_digest,
                            "drifted_fields": list(d.drifted_fields),
                            "reported_at": _iso(d.reported_at),
                        }
                        for d in r.reports
                    ],
                }
                for r in replicas
            ],
        }
