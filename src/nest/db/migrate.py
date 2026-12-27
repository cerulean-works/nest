"""
Versioned SQL migrations for the Nest control-plane schema.

Nest has one ordered migration chain for its whole PostgreSQL schema. Each file in
`nest/db/migrations` is named `NNNN_description.sql`, numbered from `0001` without
gaps, and applied once, in order, in its own transaction. The `schema_migrations`
table records each applied version with its name and the SHA-256 checksum of its
file. An applied migration that was edited or renamed, or a database newer than the
code, is detected.

Only `nest-db upgrade` applies migrations; the Controller only verifies them.

The `controller_requirements` table is the forward guard: it lists features the
database needs from every Controller that serves it. Verification also fails while
it names a requirement this build does not support (see [`db.SUPPORTED_REQUIREMENTS`]).
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

import psycopg

from .._logging import get_logger
from .connection import DatabaseError

logger = get_logger("nest.db.migrate")

MIGRATION_LOCK_ID = 0x4E455354_4D494752
"""`pg_advisory_lock` key held while migrations run ("NESTMIGR")."""

_FILENAME = re.compile(r"(\d{4})_([a-z0-9_]+)\.sql")

GUARD_MIGRATION = "controller_requirements"
"""Name of the migration that creates `controller_requirements`."""

_REQUIREMENT = re.compile(r"[a-z][a-z0-9_]{0,62}")

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     integer PRIMARY KEY,
    name        text NOT NULL,
    checksum    text NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now(),
    duration_ms integer NOT NULL
)
"""


SUPPORTED_REQUIREMENTS: frozenset[str] = frozenset(
    {"config_db_settings", "config_schema_console_v1"}
)
"""
Requirements in `controller_requirements` this build supports. A database listing
any other one is refused. The release that adds a feature needing a requirement
adds its name here in the same change as the code that writes the row.
"""


class MigrationError(DatabaseError):
    """A migration could not be applied, or the applied history is inconsistent."""


@dataclass(frozen=True)
class Migration:
    """
    One versioned schema change.

    Attributes:
        version (`int`): Position in the chain, starting at 1.
        name (`str`): Description from the file name.
        sql (`str`): SQL statements. Must not contain transaction control.
        checksum (`str`): SHA-256 of the file's bytes.
    """

    version: int
    name: str
    sql: str
    checksum: str

    @property
    def label(self) -> str:
        return f"{self.version:04d}_{self.name}"


@dataclass(frozen=True)
class AppliedMigration:
    version: int
    name: str
    checksum: str


@dataclass
class SchemaStatus:
    """
    Comparison between the code's migrations and a database's history.

    Attributes:
        migrations (`list[Migration]`): Every migration in the code.
        applied (`dict[int, AppliedMigration]`): Rows of `schema_migrations`.
        initialized (`bool`): Whether `schema_migrations` exists.
        requirements (`dict[str, str | None]`): Rows of `controller_requirements`,
            each requirement with the Nest version that wrote it, if recorded.
        supported (`frozenset[str]`): Requirements this code supports.
        guard_problems (`list[str]`): Why `controller_requirements` could not be
            read although its migration is applied: missing, unreadable or
            holding a malformed row. Any of these refuses the database.
    """

    migrations: list[Migration]
    applied: dict[int, AppliedMigration] = field(default_factory=dict)
    initialized: bool = True
    requirements: dict[str, str | None] = field(default_factory=dict)
    supported: frozenset[str] = SUPPORTED_REQUIREMENTS
    guard_problems: list[str] = field(default_factory=list)

    @property
    def unsupported(self) -> list[str]:
        """Requirements the database lists that this code does not support."""
        return sorted(r for r in self.requirements if r not in self.supported)

    @property
    def pending(self) -> list[Migration]:
        """Migrations not yet applied."""
        return [m for m in self.migrations if m.version not in self.applied]

    @property
    def modified(self) -> list[Migration]:
        """Applied migrations whose file no longer matches the recorded checksum."""
        return [
            m
            for m in self.migrations
            if m.version in self.applied and self.applied[m.version].checksum != m.checksum
        ]

    @property
    def renamed(self) -> list[Migration]:
        """Applied migrations whose file name no longer matches the recorded name."""
        return [
            m
            for m in self.migrations
            if m.version in self.applied and self.applied[m.version].name != m.name
        ]

    @property
    def unknown(self) -> list[AppliedMigration]:
        """Applied versions this code does not have (the database is newer)."""
        known = {m.version for m in self.migrations}
        return [a for v, a in sorted(self.applied.items()) if v not in known]

    @property
    def current_version(self) -> int:
        return max(self.applied, default=0)

    @property
    def target_version(self) -> int:
        return max((m.version for m in self.migrations), default=0)

    @property
    def history_problems(self) -> list[str]:
        """
        Problems `nest-db upgrade` cannot fix: applied migrations that were edited or
        renamed, and versions this code does not have. Upgrade refuses to run while
        any exist; pending migrations are not included.
        """
        problems = [
            f"Migration {self.applied[m.version].version:04d}_{self.applied[m.version].name} "
            f"was renamed to {m.label} after it was applied; restore the original file "
            "name, and add a new migration for any change"
            for m in self.renamed
        ]
        problems += [
            f"Migration {m.label} was changed after it was applied (checksum mismatch); "
            "restore the original file and add a new migration instead"
            for m in self.modified
        ]
        problems += [
            f"The database has migration {a.version:04d}_{a.name}, which this Nest version "
            "does not have; upgrade Nest or restore a matching backup"
            for a in self.unknown
        ]
        return problems

    @property
    def problems(self) -> list[str]:
        """Actionable descriptions of everything that makes the schema unusable."""
        if not self.initialized:
            return ["The database has no Nest schema; run `nest-db upgrade`"]
        problems = list(self.guard_problems)
        problems += [self._unsupported_problem(r) for r in self.unsupported]
        problems += self.history_problems
        if self.pending:
            problems.append(
                f"The schema is at version {self.current_version} but this Nest needs "
                f"{self.target_version}; run `nest-db upgrade` (pending: "
                + ", ".join(m.label for m in self.pending)
                + ")"
            )
        return problems

    @property
    def ok(self) -> bool:
        return not self.problems

    def _unsupported_problem(self, requirement: str) -> str:
        version = self.requirements[requirement]
        written = f" (written by Nest {version})" if version else ""
        return (
            f"The database requires `{requirement}`{written}, which this Nest version does "
            "not support; deploy a Nest version that supports it"
            + (f" ({version} or later)" if version else "")
            + ". Rolling back below it is not supported while it is listed: see "
            '"Controller requirements" in the database docs'
        )


def load_migrations(directory: Path | None = None) -> list[Migration]:
    """
    Reads and validates the migration files.

    Args:
        directory (`Path`, *optional*): Directory of `NNNN_name.sql` files. Defaults
            to the migrations packaged with Nest.

    Returns:
        `list[Migration]`: Migrations ordered by version.

    Raises:
        [`db.MigrationError`]: If a file is misnamed or versions are not `1..N`.
    """
    root = directory if directory is not None else resources.files(__package__) / "migrations"
    migrations = []
    for entry in root.iterdir():
        if not entry.name.endswith(".sql"):
            continue
        match = _FILENAME.fullmatch(entry.name)
        if not match:
            raise MigrationError(
                f"Migration file {entry.name!r} must be named NNNN_lowercase_name.sql"
            )
        data = entry.read_bytes()
        migrations.append(
            Migration(
                version=int(match[1]),
                name=match[2],
                sql=data.decode("utf-8"),
                checksum=hashlib.sha256(data).hexdigest(),
            )
        )
    migrations.sort(key=lambda m: m.version)
    versions = [m.version for m in migrations]
    if versions != list(range(1, len(versions) + 1)):
        raise MigrationError(
            f"Migration versions must run from 0001 without gaps or duplicates, got {versions}"
        )
    return migrations


def _applied(conn: psycopg.Connection) -> tuple[bool, dict[int, AppliedMigration]]:
    exists = conn.execute("SELECT to_regclass('schema_migrations') IS NOT NULL").fetchone()
    if not exists or not exists[0]:
        return False, {}
    rows = conn.execute("SELECT version, name, checksum FROM schema_migrations").fetchall()
    return True, {row[0]: AppliedMigration(*row) for row in rows}


_RESTORE = "; restore the database from a backup taken with this release or later"


def _requirements(
    conn: psycopg.Connection, migrations: list[Migration], applied: dict[int, AppliedMigration]
) -> tuple[dict[str, str | None], list[str]]:
    """
    Reads `controller_requirements`, failing closed.

    The table may only be absent while its migration is not applied (an older
    schema, or this code predates it). Once applied, a missing table, a failed read
    or a malformed row is a problem, never an empty guard.
    """
    guard = next((m for m in migrations if m.name == GUARD_MIGRATION), None)
    exists = conn.execute("SELECT to_regclass('controller_requirements') IS NOT NULL").fetchone()
    if not exists or not exists[0]:
        if guard is None or guard.version not in applied:
            return {}, []
        return {}, [
            f"`controller_requirements` is missing although migration {guard.label} is "
            "applied, so this Controller cannot tell which features the database needs" + _RESTORE
        ]
    try:
        with conn.transaction():
            rows = conn.execute(
                "SELECT requirement, added_by_version FROM controller_requirements"
            ).fetchall()
    except psycopg.Error as exc:
        detail = " ".join(str(exc).split())
        return {}, [f"`controller_requirements` cannot be read ({detail})" + _RESTORE]
    requirements: dict[str, str | None] = {}
    malformed = 0
    for requirement, version in rows:
        if (
            not isinstance(requirement, str)
            or not _REQUIREMENT.fullmatch(requirement)
            or not (version is None or isinstance(version, str))
        ):
            malformed += 1
            continue
        requirements[requirement] = version
    if malformed:
        return requirements, [
            f"`controller_requirements` holds {malformed} malformed row(s), so this "
            "Controller cannot tell which features the database needs" + _RESTORE
        ]
    return requirements, []


def schema_status(
    conn: psycopg.Connection,
    migrations: list[Migration] | None = None,
    *,
    supported: frozenset[str] | None = None,
):
    """
    Reads the applied history and the forward guard, and compares them with the
    code. Changes nothing.

    Args:
        conn (`psycopg.Connection`): Open connection.
        migrations (`list[Migration]`, *optional*): Defaults to [`db.load_migrations`].
        supported (`frozenset[str]`, *optional*): Requirements the code supports.
            Defaults to [`db.SUPPORTED_REQUIREMENTS`].

    Returns:
        [`db.SchemaStatus`]: The comparison.
    """
    migrations = load_migrations() if migrations is None else migrations
    initialized, applied = _applied(conn)
    requirements, guard_problems = (
        _requirements(conn, migrations, applied) if initialized else ({}, [])
    )
    if not conn.autocommit:
        conn.rollback()
    supported = SUPPORTED_REQUIREMENTS if supported is None else supported
    return SchemaStatus(migrations, applied, initialized, requirements, supported, guard_problems)


def _lock(conn: psycopg.Connection, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        row = conn.execute("SELECT pg_try_advisory_lock(%s)", (MIGRATION_LOCK_ID,)).fetchone()
        if row and row[0]:
            return
        if time.monotonic() >= deadline:
            raise MigrationError(
                f"Another migration holds the lock after {timeout:g} seconds; wait for it to "
                "finish, or check pg_locks for a stuck session"
            )
        time.sleep(0.2)


def upgrade(
    conn: psycopg.Connection,
    migrations: list[Migration] | None = None,
    *,
    lock_timeout: float = 60.0,
) -> list[Migration]:
    """
    Applies pending migrations in order, each in its own transaction.

    Holds a PostgreSQL advisory lock for the whole run, so concurrent upgrades
    wait instead of racing. Before applying anything, refuses to continue when an
    applied migration was modified or the database has versions this code lacks.
    A failing migration is rolled back completely and stops the run; migrations
    applied before it stay applied.

    Args:
        conn (`psycopg.Connection`): Connection in autocommit mode.
        migrations (`list[Migration]`, *optional*): Defaults to [`db.load_migrations`].
        lock_timeout (`float`, *optional*, defaults to 60): Seconds to wait for the lock.

    Returns:
        `list[Migration]`: The migrations applied by this call.

    Raises:
        [`db.MigrationError`]: If the history is inconsistent or a migration fails.
    """
    if not conn.autocommit:
        raise ValueError("upgrade() needs an autocommit connection")
    migrations = load_migrations() if migrations is None else migrations
    _lock(conn, lock_timeout)
    try:
        conn.execute(_CREATE_TABLE)
        status = schema_status(conn, migrations)
        if status.history_problems:
            # Pending migrations are what upgrade fixes; everything else blocks it.
            raise MigrationError("; ".join(status.history_problems))
        applied = []
        for migration in status.pending:
            started = time.monotonic()
            logger.info("Applying migration %s", migration.label)
            try:
                with conn.transaction():
                    conn.execute(migration.sql.encode())
                    conn.execute(
                        "INSERT INTO schema_migrations (version, name, checksum, duration_ms) "
                        "VALUES (%s, %s, %s, %s)",
                        (
                            migration.version,
                            migration.name,
                            migration.checksum,
                            round((time.monotonic() - started) * 1000),
                        ),
                    )
            except psycopg.Error as exc:
                detail = " ".join(str(exc).split())
                raise MigrationError(
                    f"Migration {migration.label} failed and was rolled back: {detail}"
                ) from None
            applied.append(migration)
        return applied
    finally:
        if not conn.closed:
            conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_ID,))


def verify(
    conn: psycopg.Connection,
    migrations: list[Migration] | None = None,
    *,
    supported: frozenset[str] | None = None,
) -> None:
    """
    Checks that every migration is applied with its recorded version, name and
    checksum, that the database has no version this code lacks, and that
    `controller_requirements` names no requirement this code does not support.

    Raises:
        [`db.MigrationError`]: Listing each problem and how to fix it.
    """
    status = schema_status(conn, migrations, supported=supported)
    if not status.ok:
        raise MigrationError("; ".join(status.problems))
