"""The Controller forward guard: `controller_requirements` (#431 Phase 2b).

A database lists the features it needs from every Controller that serves it. A
Controller whose build does not support one refuses to start, naming it, so a
rollback cannot silently ignore what a newer release stored. This release supports
the requirements of the shared settings table and the deployment `console` schema,
writes none itself (settings writes do).

PostgreSQL tests run against the server named by `NEST_TEST_DATABASE_URL` (see
`postgres_fixture`).
"""

import subprocess
import sys
import unittest
from unittest import mock

import psycopg
from postgres_fixture import PostgresTestCase, connect
from test_controller import controller_environment, running_controller

from nest.config import load_controller_config
from nest.db import (
    SUPPORTED_REQUIREMENTS,
    MigrationError,
    SchemaStatus,
    load_migrations,
    schema_status,
    upgrade,
    verify,
)

GUARD = "0044_controller_requirements"


def guard_index() -> int:
    return [m.label for m in load_migrations()].index(GUARD)


class StatusTests(unittest.TestCase):
    """The comparison itself; needs no server."""

    def status(self, requirements, supported=frozenset()) -> SchemaStatus:
        chain = load_migrations()
        applied = {m.version: _applied(m) for m in chain}
        return SchemaStatus(chain, applied, True, requirements, supported)

    def test_this_release_supports_the_console_settings_requirements(self):
        self.assertEqual(
            SUPPORTED_REQUIREMENTS,
            frozenset({"config_db_settings", "config_schema_console_v1"}),
        )

    def test_no_requirement_is_ok(self):
        self.assertTrue(self.status({}).ok)

    def test_a_supported_requirement_is_ok(self):
        status = self.status({"platform_config_db": None}, frozenset({"platform_config_db"}))
        self.assertEqual(status.unsupported, [])
        self.assertTrue(status.ok)

    def test_an_unknown_requirement_is_named_with_what_to_do(self):
        status = self.status(
            {"transport_agent": "0.3.0", "platform_config_db": None},
            frozenset({"platform_config_db"}),
        )
        self.assertEqual(status.unsupported, ["transport_agent"])
        self.assertFalse(status.ok)
        [problem] = status.problems
        self.assertIn("requires `transport_agent` (written by Nest 0.3.0)", problem)
        self.assertIn("deploy a Nest version that supports it (0.3.0 or later)", problem)
        self.assertIn('"Controller requirements"', problem)

    def test_without_a_version_the_message_names_only_the_requirement(self):
        [problem] = self.status({"config_db_settings": None}).problems
        self.assertIn("requires `config_db_settings`, which", problem)
        self.assertNotIn("or later", problem)

    def test_unknown_requirements_do_not_block_upgrade(self):
        # Upgrading to a release that supports the requirement is the fix.
        self.assertEqual(self.status({"transport_agent": None}).history_problems, [])


def _applied(migration):
    from nest.db.migrate import AppliedMigration

    return AppliedMigration(migration.version, migration.name, migration.checksum)


class GuardTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.url = self.database()
        with connect(self.url) as conn:
            upgrade(conn)

    def require(self, requirement: str, version: str | None = None) -> None:
        with connect(self.url) as conn:
            conn.execute(
                "INSERT INTO controller_requirements (requirement, added_by_version) "
                "VALUES (%s, %s)",
                (requirement, version),
            )

    def open(self):
        from nest.controller import open_database

        database = open_database(
            load_controller_config({"NEST_DATABASE_URL": self.url, "NEST_EXECUTOR": "local"})
        )
        assert database is not None
        database.close()

    def run_controller(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "nest.controller"],
            env=controller_environment(
                NEST_CONTROLLER_BIND="127.0.0.1:0", NEST_DATABASE_URL=self.url
            ),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_a_fresh_install_has_an_empty_guard(self):
        with connect(self.url) as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM controller_requirements").fetchone(), (0,)
            )
            verify(conn)
            self.assertEqual(schema_status(conn).requirements, {})

    def test_an_empty_guard_starts_the_controller(self):
        with running_controller(NEST_DATABASE_URL=self.url) as (process, _):
            self.assertIsNone(process.poll())

    def test_a_supported_requirement_starts_the_controller(self):
        self.require("platform_config_db", "0.2.0")
        with mock.patch(
            "nest.db.migrate.SUPPORTED_REQUIREMENTS", frozenset({"platform_config_db"})
        ):
            self.open()
            with connect(self.url) as conn:
                verify(conn)

    def test_an_unknown_requirement_refuses_startup(self):
        self.require("config_schema_limits_v1", "0.2.0")
        with self.assertRaises(MigrationError) as raised:
            self.open()
        self.assertIn(
            "requires `config_schema_limits_v1` (written by Nest 0.2.0)", str(raised.exception)
        )

        result = self.run_controller()
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("requires `config_schema_limits_v1` (written by Nest 0.2.0)", result.stderr)
        self.assertIn("deploy a Nest version that supports it (0.2.0 or later)", result.stderr)
        self.assertNotIn("Controller listening", result.stderr)
        with connect(self.url) as conn:
            # The refused start wrote nothing.
            self.assertEqual(
                conn.execute("SELECT requirement FROM controller_requirements").fetchall(),
                [("config_schema_limits_v1",)],
            )

    def test_one_unknown_among_supported_requirements_is_still_refused(self):
        self.require("platform_config_db")
        self.require("transport_agent")
        with connect(self.url) as conn, self.assertRaises(MigrationError) as raised:
            verify(conn, supported=frozenset({"platform_config_db"}))
        self.assertIn("`transport_agent`", str(raised.exception))
        self.assertNotIn("`platform_config_db`", str(raised.exception))

    def test_removing_the_requirement_allows_the_older_controller_again(self):
        # Design, Rollback: remove the requirement (Phase 3 adds `nest-db` for it),
        # then roll back to a Controller that does not support it.
        self.require("transport_agent")
        with self.assertRaises(MigrationError):
            self.open()
        with connect(self.url) as conn:
            conn.execute(
                "DELETE FROM controller_requirements WHERE requirement = 'transport_agent'"
            )
        self.open()

    def test_a_controller_below_the_guard_refuses_the_guarded_database(self):
        # A Controller that predates the table cannot read it; it still refuses the
        # newer schema, as for every migration (see "Controller requirements").
        older = load_migrations()[: guard_index()]
        with connect(self.url) as conn, self.assertRaises(MigrationError) as raised:
            verify(conn, older)
        self.assertIn(f"has migration {GUARD}", str(raised.exception))

    def test_nest_db_reports_requirements_and_upgrade_still_runs(self):
        self.require("platform_config_db")
        self.require("transport_agent", "0.3.0")
        env = controller_environment(NEST_DATABASE_URL=self.url)
        status = subprocess.run(
            [sys.executable, "-m", "nest.db.cli", "status"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(status.returncode, 1, status.stderr)
        self.assertIn("UNKNOWN  requirement platform_config_db", status.stdout)
        self.assertIn("UNKNOWN  requirement transport_agent", status.stdout)
        self.assertIn("requires `transport_agent` (written by Nest 0.3.0)", status.stderr)
        upgraded = subprocess.run(
            [sys.executable, "-m", "nest.db.cli", "upgrade"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(upgraded.returncode, 0, upgraded.stderr)

    def assert_refused(self, message: str) -> None:
        """Verification, the Controller and `nest-db status` all refuse with `message`."""
        with connect(self.url) as conn, self.assertRaises(MigrationError) as raised:
            verify(conn)
        self.assertIn(message, str(raised.exception))
        result = self.run_controller()
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn(message, result.stderr)
        self.assertNotIn("Controller listening", result.stderr)
        status = subprocess.run(
            [sys.executable, "-m", "nest.db.cli", "status"],
            env=controller_environment(NEST_DATABASE_URL=self.url),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(status.returncode, 1, status.stderr)
        self.assertIn(message, status.stderr)

    def test_a_missing_guard_table_refuses_startup(self):
        # Dropping the table to unblock a rollback must not turn the guard off. CASCADE
        # also drops the config_versions foreign keys (0046), as an operator would.
        with connect(self.url) as conn:
            conn.execute("DROP TABLE controller_requirements CASCADE")
        self.assert_refused(
            f"`controller_requirements` is missing although migration {GUARD} is applied"
        )

    def test_an_unreadable_guard_table_refuses_startup(self):
        with connect(self.url) as conn:
            conn.execute("ALTER TABLE controller_requirements DROP COLUMN added_by_version")
        self.assert_refused("`controller_requirements` cannot be read")

    def test_malformed_requirement_rows_refuse_startup(self):
        with connect(self.url) as conn:
            conn.execute(
                "ALTER TABLE controller_requirements "
                "DROP CONSTRAINT controller_requirements_pkey CASCADE, "
                "DROP CONSTRAINT controller_requirements_requirement_check, "
                "ALTER COLUMN requirement DROP NOT NULL"
            )
            conn.execute(
                "INSERT INTO controller_requirements (requirement) "
                "VALUES (NULL), ('Not A Name'), ('platform_config_db')"
            )
        self.assert_refused("`controller_requirements` holds 2 malformed row(s)")

    def test_requirement_names_are_constrained(self):
        for bad in ("", "Transport", "1st", "has space", "x" * 64):
            with (
                self.subTest(name=bad),
                connect(self.url) as conn,
                self.assertRaises(psycopg.errors.CheckViolation),
            ):
                conn.execute(
                    "INSERT INTO controller_requirements (requirement) VALUES (%s)", (bad,)
                )


class UpgradeTests(PostgresTestCase):
    def test_the_guard_migration_is_additive(self):
        url = self.database()
        chain = load_migrations()
        at = guard_index()
        with connect(url) as conn:
            upgrade(conn, chain[:at])
            conn.execute("SELECT set_config('nest.audit_operator', 'psql-ops', false)")
            conn.execute("INSERT INTO hpc_platforms (slug, display_name) VALUES ('old', 'Old')")
            self.assertEqual([m.label for m in upgrade(conn, chain[: at + 1])], [GUARD])
            self.assertEqual(conn.execute("SELECT slug FROM hpc_platforms").fetchall(), [("old",)])
            self.assertEqual(
                conn.execute("SELECT count(*) FROM controller_requirements").fetchone(), (0,)
            )
        # Before the guard migration is applied, the missing table is no problem:
        # only the pending migration is reported, and the older chain is current.
        with connect(self.database()) as conn:
            upgrade(conn, chain[:at])
            pending = schema_status(conn, chain[: at + 1])
            self.assertEqual((pending.requirements, pending.guard_problems), ({}, []))
            self.assertEqual([m.label for m in pending.pending], [GUARD])
            verify(conn, chain[:at])


if __name__ == "__main__":
    unittest.main()
