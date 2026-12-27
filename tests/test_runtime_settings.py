"""Runtime settings in the database, item 1 (#428): the shared `config_versions` table,
the deployment sections' schemas, `config show --database`, the read-only Console
view and the replica drift heartbeat.

Covers the design's acceptance tests that apply to this item: allowlist, old
documents, invalid stored config, database down and the forward guard. This release
writes no settings version; tests that need one insert it in SQL, as a manual edit
would.

PostgreSQL tests run against the server named by `NEST_TEST_DATABASE_URL` (see
`postgres_fixture`).
"""

import io
import json
import socket
import subprocess
import sys
import threading
import time
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from typing import Any, cast
from unittest import mock

import psycopg
from postgres_fixture import PostgresTestCase, connect
from test_console import OPS, _ConsoleBase
from test_controller import controller_environment

from nest import config_file, controller_cli
from nest.config import (
    DEFAULT_LIMIT_ENVIRONMENT_BUILDS,
    HOSTED_AUTH_URL,
    load_controller_config,
)
from nest.db import SUPPORTED_REQUIREMENTS, Database, DatabaseError, MigrationError, upgrade
from nest.db.config_versions import ConfigVersionStore, DriftReport
from nest.runtime_settings import (
    CONSOLE,
    LIMITS,
    SECTIONS,
    UNLIMITED,
    RuntimeField,
    SchemaVersion,
    SectionSchema,
    StoredVersion,
    applies,
    bootstrap_digest,
    check_document,
    drifted_fields,
    effective_rows,
    evaluate,
    field_views,
    to_environ,
)
from nest.settings_monitor import SettingsMonitor

CANARY = "canary-value-7f3a"
"""A value that must never appear in a problem message."""

LOCAL = {"NEST_EXECUTOR": "local"}

LIMITS_DOCUMENT = {
    "active_per_user": 4,
    "active_per_project": 8,
    "active_per_platform": 16,
    "cpu_per_request": UNLIMITED,
    "gpu_per_request": 2,
    "nodes_per_request": UNLIMITED,
    "cpu_per_project": UNLIMITED,
    "gpu_per_project": UNLIMITED,
    "walltime": "04:00:00",
    "memory_per_node": UNLIMITED,
    "submissions_per_minute": 10,
    "environment_builds": 1,
    "batch_scripts": "refuse",
}


def signed_in(origin: str = "https://nest.example.org", **extra: str) -> dict[str, str]:
    """A bootstrap with Google sign-in, which the `console.*` settings need."""
    return {
        "NEST_EXECUTOR": "local",
        "NEST_DATABASE_URL": "postgresql://nest@127.0.0.1:1/nest",
        "NEST_GOOGLE_CLIENT_ID": "1234-abc.apps.googleusercontent.com",
        "NEST_GOOGLE_CLIENT_SECRET": "test-secret",
        "NEST_GOOGLE_REDIRECT_URL": f"{origin}/auth/google/callback",
        **extra,
    }


def stored(section: str, document, *, version: int = 1, schema_version: int = 1):
    return StoredVersion("deployment", section, version, schema_version, document, "tests")


class AllowlistTests(unittest.TestCase):
    """Startup-only, unknown, secret and file-path fields are refused by name."""

    def refused(self, schema: SectionSchema, document: dict) -> list[str]:
        problems = check_document(schema, document)
        self.assertTrue(problems)
        for problem in problems:
            self.assertNotIn(CANARY, problem)
        # Load refuses the same document the same way.
        state = evaluate(schema, stored(schema.section, document), LOCAL)
        self.assertIsNone(state.document)
        self.assertEqual(list(state.problems), problems)
        return problems

    def test_startup_only_fields_are_refused_top_level_and_nested(self):
        cases = {
            "console.login_nodes is a startup-only": {"login_nodes": [CANARY]},
            "console.ssh_user is a startup-only": {"ssh_user": CANARY},
            "console.grpc.allowed_peers is a startup-only": {"grpc": {"allowed_peers": CANARY}},
            "console.partition_settings.gpu.max_gpus is a startup-only": {
                "partition_settings": {"gpu": {"max_gpus": CANARY}}
            },
        }
        for expected, document in cases.items():
            with self.subTest(expected):
                [problem] = self.refused(CONSOLE, document)
                self.assertIn(expected, problem)

    def test_admission_policy_stays_startup_only(self):
        problems = self.refused(LIMITS, {**LIMITS_DOCUMENT, "admission_policy": "slurm"})
        self.assertEqual(
            problems,
            [
                (
                    "limits.admission_policy is a startup-only setting; it stays in the "
                    "environment or nest.toml"
                )
            ],
        )

    def test_unknown_fields_are_refused(self):
        [problem] = self.refused(CONSOLE, {"colour": CANARY})
        self.assertEqual(problem, "console.colour is not a field of the console document")

    def test_secrets_are_refused(self):
        for document in (
            {"auth": {"google": {"client_secret": CANARY}}},
            {"NEST_SMTP_PASSWORD": CANARY},
            {"NEST_DATABASE_URL": CANARY},
        ):
            with self.subTest(document=list(document)):
                [problem] = self.refused(CONSOLE, document)
                self.assertIn("is a secret", problem)

    def test_file_paths_are_refused(self):
        for document in ({"tls_key_file": CANARY}, {"NEST_GPU_TYPES_FILE": CANARY}):
            with self.subTest(document=list(document)):
                [problem] = self.refused(CONSOLE, document)
                self.assertIn("is a file path", problem)

    def test_wrong_types_name_the_field_without_the_value(self):
        problems = self.refused(CONSOLE, {"controller_tls": CANARY, "install_ref": 3})
        self.assertEqual(
            problems,
            [
                "console.controller_tls must be a boolean, got string",
                "console.install_ref must be a string, got integer",
            ],
        )

    def test_empty_and_nested_tables_are_refused_by_name(self):
        problems = self.refused(
            CONSOLE, {"unknown": {}, "controller_tls": {}, "NEST_DATABASE_URL": {}}
        )
        self.assertEqual(
            problems,
            [
                "console.unknown is not a field of the console document",
                "console.controller_tls must be a boolean, got table",
                (
                    "console.NEST_DATABASE_URL is a secret; secrets stay in the environment or a "
                    "*_FILE"
                ),
            ],
        )
        for document, expected in (
            (
                {"install_ref": {"nested": CANARY}},
                "console.install_ref must be a string, got table",
            ),
            ({"install_ref": [CANARY]}, "console.install_ref must be a string, got array"),
            ({"controller_address": None}, "console.controller_address must be a string, got null"),
            ({"grpc": {"allowed_peers": {}}}, "console.grpc.allowed_peers is a startup-only"),
            ({"colour": {"a": {}}}, "console.colour.a is not a field of the console document"),
        ):
            with self.subTest(document=document):
                [problem] = self.refused(CONSOLE, document)
                self.assertTrue(problem.startswith(expected), problem)

    def test_exact_scalar_types_and_choices(self):
        for document, expected in (
            ({"controller_tls": 1}, "console.controller_tls must be a boolean, got integer"),
            ({"hosted_profile": CANARY}, "console.hosted_profile must be one of off, pilot"),
        ):
            with self.subTest(document=document):
                self.assertEqual(self.refused(CONSOLE, document), [expected])
        problems = self.refused(LIMITS, {**LIMITS_DOCUMENT, "active_per_user": 1.5})
        self.assertEqual(problems, ["limits.active_per_user must be an integer, got float"])

    def test_a_document_must_be_a_table(self):
        state = evaluate(CONSOLE, stored("console", [CANARY]), LOCAL)
        self.assertEqual(state.problems, ("console must be a table, got array",))

    def test_every_allowed_field_is_a_nest_toml_key_that_is_not_a_secret(self):
        for schema in SECTIONS.values():
            for spec in schema.fields:
                entry = config_file.BY_KEY[schema.key(spec.name)]
                self.assertEqual(entry.env, spec.env)
                self.assertFalse(entry.secret)
                self.assertFalse(spec.env.endswith("_FILE"))


class SafetyFieldTests(unittest.TestCase):
    def test_a_missing_limit_is_refused(self):
        document = dict(LIMITS_DOCUMENT)
        del document["gpu_per_request"]
        state = evaluate(LIMITS, stored("limits", document), LOCAL)
        self.assertIsNone(state.document)
        [problem] = state.problems
        self.assertIn("limits.gpu_per_request is a safety field and must be set", problem)

    def test_unlimited_is_explicit_and_only_where_unset_means_no_cap(self):
        self.assertEqual(to_environ(LIMITS, LIMITS_DOCUMENT)["NEST_LIMIT_CPU_PER_REQUEST"], "")
        for name, expected in (
            ("walltime", "limits.walltime has no unlimited value; set an explicit bound"),
            ("active_per_user", "limits.active_per_user must be an integer, got string"),
        ):
            with self.subTest(name):
                problems = check_document(LIMITS, {**LIMITS_DOCUMENT, name: UNLIMITED})
                self.assertEqual(problems, [expected])

    def test_a_complete_document_loads(self):
        state = evaluate(LIMITS, stored("limits", LIMITS_DOCUMENT), LOCAL)
        self.assertEqual(state.problems, ())
        self.assertEqual(state.document, LIMITS_DOCUMENT)


# A schema with two versions, as a later release will have: v2 adds a plain field
# (built-in default) and a safety field (which the upgrade sets explicitly).
_V1 = SchemaVersion(
    1,
    (
        RuntimeField("controller_address", "NEST_CONSOLE_CONTROLLER_ADDRESS"),
        RuntimeField("controller_tls", "NEST_CONSOLE_CONTROLLER_TLS", "boolean"),
        RuntimeField("hosted_profile", "NEST_CONSOLE_HOSTED_PROFILE"),
    ),
)


def _to_v2(document):
    document["builds"] = DEFAULT_LIMIT_ENVIRONMENT_BUILDS
    return document


_V2 = SchemaVersion(
    2,
    (
        *_V1.fields,
        RuntimeField("install_ref", "NEST_CONSOLE_INSTALL_REF"),
        RuntimeField("builds", "NEST_LIMIT_ENVIRONMENT_BUILDS", "integer", safety=True),
    ),
    upgrade=_to_v2,
)
TWO_VERSIONS = SectionSchema("console", "deployment", (_V1, _V2))


class OldDocumentTests(unittest.TestCase):
    def test_a_v1_document_loads_with_the_same_effective_values(self):
        document = {"hosted_profile": "off"}
        before = json.dumps(document)
        state = evaluate(TWO_VERSIONS, stored("console", document), signed_in())
        self.assertEqual(state.problems, ())
        assert state.document is not None
        self.assertEqual(state.document["hosted_profile"], "off")
        # The stored row is never rewritten.
        self.assertEqual(json.dumps(document), before)
        self.assertEqual(state.stored and state.stored.schema_version, 1)

    def test_a_safety_field_added_later_keeps_the_previous_value(self):
        state = evaluate(TWO_VERSIONS, stored("console", {}), signed_in())
        assert state.document is not None
        self.assertEqual(state.document["builds"], DEFAULT_LIMIT_ENVIRONMENT_BUILDS)

    def test_a_new_field_reports_source_default(self):
        state = evaluate(TWO_VERSIONS, stored("console", {"hosted_profile": "off"}), signed_in())
        resolution = config_file.resolve(signed_in(NEST_CONSOLE_INSTALL_REF="v0.1.0"))
        views = {v["key"]: v for v in field_views(state, resolution, applied=True)}
        self.assertEqual(views["console.install_ref"]["source"], "default")
        self.assertIsNone(views["console.install_ref"]["value"])
        self.assertTrue(views["console.install_ref"]["drifted"])
        self.assertEqual(views["console.hosted_profile"]["source"], "database")

    def test_a_document_newer_than_the_controller_is_refused(self):
        state = evaluate(CONSOLE, stored("console", {}, schema_version=2), LOCAL)
        self.assertIsNone(state.document)
        self.assertEqual(
            state.problems,
            (
                (
                    "console is stored with schema v2, newer than this Controller's v1; deploy a "
                    "release that knows it"
                ),
            ),
        )

    def test_every_version_after_the_first_needs_an_upgrade(self):
        with self.assertRaisesRegex(ValueError, "needs an upgrade function"):
            SectionSchema("console", "deployment", (_V1, SchemaVersion(2, _V1.fields)))


class InvalidStoredConfigTests(unittest.TestCase):
    def test_an_invalid_value_is_named_and_no_value_is_used(self):
        state = evaluate(LIMITS, stored("limits", {**LIMITS_DOCUMENT, "walltime": "x"}), LOCAL)
        self.assertIsNone(state.document)
        [problem] = state.problems
        self.assertEqual(
            problem, "limits.walltime must be a bounded Slurm time such as 04:00:00 or 1-00:00:00"
        )

    def test_an_invalid_stored_value_is_never_echoed(self):
        for value in (CANARY, f"v{CANARY}-" + "x" * 200):
            with self.subTest(length=len(value)):
                document = {"install_ref": value}
                state = evaluate(CONSOLE, stored("console", document), signed_in())
                self.assertIsNone(state.document)
                [problem] = state.problems
                self.assertIn("console.install_ref", problem)
                self.assertNotIn(CANARY, problem)
                self.assertNotIn(CANARY[:6], problem)

                store = FakeStore([stored("console", document)])
                monitor = monitor_with(store, signed_in())
                with self.assertLogs("nest.settings", "ERROR") as logs:
                    monitor.refresh()
                self.assertNotIn(CANARY, "\n".join(logs.output))
                self.assertIn("console.install_ref", "\n".join(logs.output))
                self.assertNotIn(CANARY, json.dumps(monitor.view()))

                out, err = io.StringIO(), io.StringIO()
                with (
                    mock.patch.dict("os.environ", signed_in(), clear=True),
                    mock.patch.object(controller_cli, "_stored", return_value={"console": state}),
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    code = controller_cli.main(
                        ["config", "show", "--database", "--file", "/dev/null"]
                    )
                self.assertEqual(code, 2)
                self.assertIn("invalid stored setting: console.install_ref", err.getvalue())
                self.assertNotIn(CANARY, out.getvalue() + err.getvalue())

    def test_a_valid_choice_may_be_named(self):
        state = evaluate(CONSOLE, stored("console", {"hosted_profile": "pilot"}), signed_in())
        [problem] = state.problems
        self.assertIn("console.hosted_profile=pilot", problem)

    def test_an_env_change_invalidates_a_stored_console_value(self):
        document = {"hosted_profile": "pilot"}
        hosted = evaluate(CONSOLE, stored("console", document), signed_in(HOSTED_AUTH_URL))
        self.assertEqual(hosted.problems, ())
        moved = evaluate(CONSOLE, stored("console", document), signed_in())
        self.assertIsNone(moved.document)
        [problem] = moved.problems
        self.assertIn("console.hosted_profile=pilot offers the Cerulean-hosted profile", problem)

    def test_problems_of_the_bootstrap_alone_are_not_the_documents(self):
        bootstrap = {**LOCAL, "NEST_CONTROLLER_ALLOW_PLAINTEXT": "maybe"}
        state = evaluate(LIMITS, stored("limits", LIMITS_DOCUMENT), bootstrap)
        self.assertEqual(state.problems, ())

    def test_the_monitor_never_falls_back_to_an_earlier_version(self):
        store = FakeStore([stored("limits", LIMITS_DOCUMENT, version=1)])
        monitor = monitor_with(store)
        monitor.refresh()
        self.assertTrue(monitor.states["limits"].valid)
        store.rows = [stored("limits", {**LIMITS_DOCUMENT, "walltime": "x"}, version=2)]
        with self.assertLogs("nest.settings", "ERROR") as logs:
            monitor.refresh()
        state = monitor.states["limits"]
        self.assertIsNone(state.document)
        self.assertEqual(state.stored and state.stored.version, 2)
        self.assertIn("Stored settings limits v2 are invalid", logs.output[0])
        [section] = [s for s in monitor.view()["sections"] if s["section"] == "limits"]
        self.assertFalse(section["valid"])
        self.assertTrue(all(f["stored"] is None for f in section["fields"]))
        # This release can't apply a stored version: what it has in force stays its env.
        self.assertFalse(section["applied"])

    def test_config_show_names_an_invalid_stored_field_and_exits_2(self):
        invalid = evaluate(LIMITS, stored("limits", {**LIMITS_DOCUMENT, "walltime": "x"}), LOCAL)
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict("os.environ", LOCAL, clear=True),
            mock.patch.object(controller_cli, "_stored", return_value={"limits": invalid}),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = controller_cli.main(["config", "show", "--database", "--file", "/dev/null"])
        self.assertEqual(code, 2)
        self.assertIn("database v1 (invalid)", out.getvalue())
        self.assertIn("invalid stored setting: limits.walltime", err.getvalue())


class EffectiveValueTests(unittest.TestCase):
    def test_config_show_reports_source_database_with_the_version(self):
        state = evaluate(LIMITS, stored("limits", LIMITS_DOCUMENT, version=3), LOCAL)
        resolution = config_file.resolve({**LOCAL, "NEST_LIMIT_ACTIVE_PER_USER": "8"})
        rows = {r["key"]: r for r in effective_rows(resolution, {"limits": state})}
        self.assertEqual(rows["limits.active_per_user"]["source"], "database v3")
        self.assertEqual(rows["limits.active_per_user"]["value"], "4")
        self.assertEqual(rows["limits.cpu_per_request"]["value"], UNLIMITED)
        self.assertEqual(rows["controller.executor"]["source"], "env")

    def test_without_stored_sections_the_rows_are_unchanged(self):
        resolution = config_file.resolve({**LOCAL, "NEST_LIMIT_ACTIVE_PER_USER": "8"})
        self.assertEqual(
            effective_rows(resolution, {}, include_unset=True),
            config_file.effective(resolution, include_unset=True),
        )

    def test_console_view_shows_bootstrap_sources_for_a_section_never_stored(self):
        resolution = config_file.resolve({**LOCAL, "NEST_LIMIT_WALLTIME": "02:00:00"})
        views = {
            v["key"]: v
            for v in field_views(evaluate(LIMITS, None, LOCAL), resolution, applied=False)
        }
        self.assertEqual(
            views["limits.walltime"],
            {
                "key": "limits.walltime",
                "env": "NEST_LIMIT_WALLTIME",
                "source": "env",
                "value": "02:00:00",
                "stored": None,
                "safety": True,
                "drifted": False,
            },
        )
        self.assertEqual(views["limits.active_per_user"]["source"], "default")


class InForceTests(unittest.TestCase):
    def test_a_stored_version_this_release_cannot_apply_leaves_env_in_force(self):
        state = evaluate(LIMITS, stored("limits", LIMITS_DOCUMENT, version=2), LOCAL)
        self.assertFalse(applies(state, SUPPORTED_REQUIREMENTS))
        self.assertTrue(
            applies(state, frozenset({"config_db_settings", "config_schema_limits_v1"}))
        )
        resolution = config_file.resolve({**LOCAL, "NEST_LIMIT_ACTIVE_PER_USER": "8"})
        views = {v["key"]: v for v in field_views(state, resolution, applied=False)}
        self.assertEqual(
            (views["limits.active_per_user"]["source"], views["limits.active_per_user"]["value"]),
            ("env", "8"),
        )
        self.assertEqual(views["limits.active_per_user"]["stored"], 4)
        self.assertTrue(views["limits.active_per_user"]["drifted"])


class DriftTests(unittest.TestCase):
    def test_drift_names_fields_that_differ_and_never_values(self):
        state = evaluate(LIMITS, stored("limits", LIMITS_DOCUMENT), LOCAL)
        bootstrap = {**to_environ(LIMITS, LIMITS_DOCUMENT), "NEST_LIMIT_ACTIVE_PER_USER": "5"}
        self.assertEqual(drifted_fields(state, bootstrap), ["limits.active_per_user"])

    def test_set_in_the_document_but_unset_in_env_is_drift(self):
        state = evaluate(LIMITS, stored("limits", LIMITS_DOCUMENT), LOCAL)
        drift = drifted_fields(state, LOCAL)
        self.assertIn("limits.walltime", drift)
        # `unlimited` matches an unset variable.
        self.assertNotIn("limits.cpu_per_request", drift)

    def test_a_section_not_stored_has_no_drift(self):
        self.assertEqual(drifted_fields(evaluate(LIMITS, None, LOCAL), LOCAL), [])

    def test_the_digest_covers_only_the_sections_runtime_fields(self):
        base = bootstrap_digest(LIMITS, LOCAL)
        self.assertRegex(base, "^[0-9a-f]{64}$")
        self.assertEqual(base, bootstrap_digest(LIMITS, {**LOCAL, "NEST_LOG_LEVEL": "debug"}))
        self.assertNotEqual(
            base, bootstrap_digest(LIMITS, {**LOCAL, "NEST_LIMIT_WALLTIME": "1:00"})
        )
        self.assertEqual(
            bootstrap_digest(CONSOLE, {"NEST_CONSOLE_CONTROLLER_TLS": "TRUE"}),
            bootstrap_digest(CONSOLE, {"NEST_CONSOLE_CONTROLLER_TLS": "true"}),
        )


class FakeStore:
    def __init__(self, rows):
        self.rows = rows
        self.beats: list[list[DriftReport]] = []
        self.fail = False

    def current(self):
        if self.fail:
            raise DatabaseError("Cannot read the stored settings: down")
        return list(self.rows)

    def heartbeat(self, replica_id, *, started_at, lease_seconds, nest_version, reports):
        self.beats.append(reports)

    def replicas(self):
        return []


def monitor_with(store: FakeStore, environ=LOCAL) -> SettingsMonitor:
    monitor = SettingsMonitor(config_file.resolve(dict(environ)))
    monitor.store = cast(Any, store)
    return monitor


class MonitorTests(unittest.TestCase):
    def test_heartbeat_reports_every_section(self):
        store = FakeStore([stored("limits", LIMITS_DOCUMENT, version=2)])
        monitor = monitor_with(store)
        monitor.beat()
        reports = {r.section: r for r in store.beats[-1]}
        self.assertEqual(set(reports), set(SECTIONS))
        self.assertEqual(
            (reports["limits"].document_version, reports["limits"].schema_version), (2, 1)
        )
        self.assertIn("limits.walltime", reports["limits"].drifted_fields)
        self.assertIsNone(reports["console"].document_version)
        self.assertEqual(reports["console"].drifted_fields, ())

    def test_a_database_outage_keeps_the_last_state_and_marks_it_stale(self):
        store = FakeStore([stored("limits", LIMITS_DOCUMENT)])
        monitor = monitor_with(store)
        monitor.refresh()
        store.fail = True
        with self.assertRaises(DatabaseError):
            monitor.refresh()
        self.assertTrue(monitor.states["limits"].valid)
        view = monitor.view()
        self.assertTrue(view["stale"])
        self.assertNotIn("down", json.dumps(view))

    def test_start_survives_an_invalid_stored_section(self):
        store = FakeStore([stored("console", {"ssh_user": CANARY})])
        monitor = monitor_with(store)
        with self.assertLogs("nest.settings", "ERROR"):
            monitor.start()
        self.addCleanup(monitor.stop)
        [section] = [s for s in monitor.view()["sections"] if s["section"] == "console"]
        self.assertEqual(section["owner"], "database")
        self.assertNotIn(CANARY, json.dumps(section))

    def test_a_version_is_loaded_once(self):
        store = FakeStore([stored("limits", LIMITS_DOCUMENT)])
        monitor = monitor_with(store)
        with mock.patch("nest.settings_monitor.evaluate", wraps=evaluate) as spy:
            monitor.refresh()
            monitor.refresh()
        self.assertEqual(spy.call_count, 1)

    def test_a_row_edited_in_place_is_validated_again(self):
        store = FakeStore([stored("limits", LIMITS_DOCUMENT, version=1)])
        monitor = monitor_with(store)
        monitor.refresh()
        self.assertTrue(monitor.states["limits"].valid)
        # Same version, different content: as if the immutability trigger was bypassed.
        store.rows = [stored("limits", {**LIMITS_DOCUMENT, "walltime": "x"}, version=1)]
        with self.assertLogs("nest.settings", "ERROR"):
            monitor.refresh()
        self.assertFalse(monitor.states["limits"].valid)
        self.assertNotEqual(
            stored("limits", LIMITS_DOCUMENT).digest,
            stored("limits", {**LIMITS_DOCUMENT, "walltime": "x"}).digest,
        )

    def test_without_a_database_env_and_file_own_everything(self):
        monitor = SettingsMonitor(config_file.resolve(dict(LOCAL)))
        monitor.start()
        view = monitor.view()
        self.assertFalse(view["database"])
        self.assertEqual({s["owner"] for s in view["sections"]}, {"bootstrap"})

    def test_before_the_first_stored_read_env_never_falls_back(self):
        store = FakeStore(
            [
                stored(
                    "console",
                    {
                        "controller_address": "stored.example.ts.net:50051",
                        "controller_tls": True,
                    },
                    version=1,
                )
            ]
        )
        env = signed_in(
            NEST_CONSOLE_CONTROLLER_ADDRESS="env.example.ts.net:50051",
            NEST_CONSOLE_CONTROLLER_TLS="true",
        )
        monitor = monitor_with(store, env)
        self.assertTrue(monitor.unavailable)
        connect, problems = monitor.effective_console(env["NEST_GOOGLE_REDIRECT_URL"])
        self.assertIsNone(connect)
        self.assertTrue(problems)
        self.assertNotIn("env.example.ts.net", " ".join(problems))
        monitor.refresh()
        self.assertFalse(monitor.unavailable)
        connect, problems = monitor.effective_console(env["NEST_GOOGLE_REDIRECT_URL"])
        self.assertEqual(problems, [])
        assert connect is not None
        self.assertEqual(connect.controller_address, "stored.example.ts.net:50051")

    def test_first_read_failure_keeps_the_monitor_unavailable_until_recovery(self):
        store = FakeStore([stored("console", {"install_ref": "main"}, version=1)])
        env = signed_in(NEST_CONSOLE_CONTROLLER_ADDRESS="env.example.ts.net:50051")
        monitor = monitor_with(store, env)
        store.fail = True
        with self.assertRaises(DatabaseError):
            monitor.refresh()
        self.assertTrue(monitor.unavailable)
        connect, problems = monitor.effective_console(env["NEST_GOOGLE_REDIRECT_URL"])
        self.assertIsNone(connect)
        self.assertTrue(problems)
        store.fail = False
        monitor.refresh()
        self.assertFalse(monitor.unavailable)
        connect, problems = monitor.effective_console(env["NEST_GOOGLE_REDIRECT_URL"])
        self.assertEqual(problems, [])
        self.assertIsNotNone(connect)


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class DatabaseDownTests(unittest.TestCase):
    def test_controller_does_not_serve_or_fall_back_to_env(self):
        result = subprocess.run(
            [sys.executable, "-m", "nest.controller"],
            env=controller_environment(
                NEST_CONTROLLER_BIND="127.0.0.1:0",
                NEST_DATABASE_URL=f"postgresql://nest@127.0.0.1:{_closed_port()}/nest",
                NEST_DATABASE_CONNECT_TIMEOUT="2",
                NEST_LIMIT_ACTIVE_PER_USER="3",
            ),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertNotIn("Controller listening", result.stderr)


class GuardTests(PostgresTestCase):
    """Storing a version registers the forward guard, whoever writes it."""

    def setUp(self):
        super().setUp()
        self.url = self.database()
        with connect(self.url) as conn:
            upgrade(conn)

    def insert(self, conn, section="console", document=None, *, version=1, schema_version=1):
        conn.execute(
            "INSERT INTO config_versions (scope, section, version, schema_version, document, "
            "actor) VALUES ('deployment', %s, %s, %s, %s, 'tests')",
            (section, version, schema_version, json.dumps(document or {})),
        )

    def requirements(self, conn) -> set[str]:
        return {r for (r,) in conn.execute("SELECT requirement FROM controller_requirements")}

    def test_this_release_supports_the_console_settings_requirements(self):
        self.assertIn("config_db_settings", SUPPORTED_REQUIREMENTS)
        self.assertIn("config_schema_console_v1", SUPPORTED_REQUIREMENTS)
        self.assertNotIn("config_schema_limits_v1", SUPPORTED_REQUIREMENTS)

    def test_a_stored_version_registers_the_requirements_and_fences_unsupported_ones(self):
        from nest.controller import open_database

        config = load_controller_config({"NEST_DATABASE_URL": self.url, "NEST_EXECUTOR": "local"})
        with connect(self.url) as conn:
            self.assertEqual(self.requirements(conn), set())
            self.insert(conn)
            self.assertEqual(
                self.requirements(conn), {"config_db_settings", "config_schema_console_v1"}
            )
        # The console schema v1 is supported now, so this release starts on it.
        database = open_database(config)
        assert database is not None
        database.close()
        # A schema requirement this release does not know still fences startup.
        with connect(self.url) as conn:
            self.insert(conn, "console", {}, version=2, schema_version=2)
            self.assertEqual(
                self.requirements(conn),
                {
                    "config_db_settings",
                    "config_schema_console_v1",
                    "config_schema_console_v2",
                },
            )
        with self.assertRaises(MigrationError) as raised:
            open_database(config)
        message = str(raised.exception)
        self.assertIn("`config_schema_console_v2`", message)
        self.assertNotIn("`config_db_settings`", message)

    def test_the_entries_stay_while_a_version_is_stored(self):
        with connect(self.url) as conn:
            self.insert(conn)
            for statement in (
                "DELETE FROM controller_requirements WHERE requirement = 'config_db_settings'",
                (
                    "DELETE FROM controller_requirements "
                    "WHERE requirement = 'config_schema_console_v1'"
                ),
                (
                    "UPDATE controller_requirements SET requirement = 'other' "
                    "WHERE requirement = 'config_db_settings'"
                ),
                (
                    "UPDATE controller_requirements SET requirement = 'other' "
                    "WHERE requirement = 'config_schema_console_v1'"
                ),
                "UPDATE controller_requirements SET requirement = requirement || '_x'",
                "TRUNCATE controller_requirements",
                "TRUNCATE controller_requirements CASCADE",
            ):
                with self.subTest(statement), self.assertRaises(psycopg.Error):
                    conn.execute(statement)
            self.assertEqual(
                self.requirements(conn), {"config_db_settings", "config_schema_console_v1"}
            )
            # Other requirements stay editable.
            conn.execute("INSERT INTO controller_requirements (requirement) VALUES ('other')")
            conn.execute(
                "UPDATE controller_requirements SET requirement = 'renamed' "
                "WHERE requirement = 'other'"
            )
            conn.execute("DELETE FROM controller_requirements WHERE requirement = 'renamed'")
            self.assertEqual(
                self.requirements(conn), {"config_db_settings", "config_schema_console_v1"}
            )

    def test_writers_cannot_name_the_requirements(self):
        with connect(self.url) as conn, self.assertRaises(psycopg.Error):
            conn.execute(
                "INSERT INTO config_versions (scope, section, version, schema_version, "
                "document, actor, db_requirement) "
                "VALUES ('deployment', 'console', 1, 1, '{}', 'tests', 'other')"
            )

    def _race(self, first, second) -> BaseException | None:
        """Run `first` in an open transaction, then `second` concurrently; commit `first`."""
        failure: list[BaseException] = []
        with connect(self.url) as holder, connect(self.url) as other:
            holder.execute("SET lock_timeout = '20s'")
            other.execute("SET lock_timeout = '20s'")
            with holder.transaction():
                first(holder)

                def run() -> None:
                    try:
                        with other.transaction():
                            second(other)
                    except psycopg.Error as error:
                        failure.append(error)

                thread = threading.Thread(target=run)
                thread.start()
                # The second transaction must be waiting on the first one's locks.
                deadline = time.monotonic() + 20
                with connect(self.url) as watcher:
                    while time.monotonic() < deadline:
                        (waiting,) = watcher.execute(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                        ).fetchone() or (0,)
                        if waiting:
                            break
                        time.sleep(0.05)
                    self.assertTrue(waiting, "the concurrent transaction did not wait")
            thread.join(30)
            self.assertFalse(thread.is_alive())
        return failure[0] if failure else None

    def assert_guarded(self) -> None:
        with connect(self.url) as conn:
            (stored,) = conn.execute("SELECT count(*) FROM config_versions").fetchone() or (0,)
            if stored:
                self.assertLessEqual(
                    {"config_db_settings", "config_schema_console_v1"}, self.requirements(conn)
                )

    def register(self) -> None:
        """Record the entries without a version, as a crashed or earlier writer might."""
        with connect(self.url) as conn:
            conn.execute(
                "INSERT INTO controller_requirements (requirement) "
                "VALUES ('config_db_settings'), ('config_schema_console_v1')"
            )

    def test_a_removal_waits_for_a_concurrent_first_insert(self):
        self.register()
        failure = self._race(
            self.insert,
            lambda conn: conn.execute(
                "DELETE FROM controller_requirements WHERE requirement = 'config_db_settings'"
            ),
        )
        self.assertIsInstance(failure, psycopg.errors.ForeignKeyViolation)
        self.assert_guarded()

    def test_an_insert_waits_for_a_concurrent_removal(self):
        self.register()
        self._race(
            lambda conn: conn.execute(
                "DELETE FROM controller_requirements WHERE requirement = 'config_db_settings'"
            ),
            self.insert,
        )
        # Whether the insert re-registered the entry or was refused, no version is
        # ever stored without its guard.
        self.assert_guarded()

    def test_versions_are_immutable_and_sequential(self):
        with connect(self.url) as conn:
            self.insert(conn)
            for statement in (
                "UPDATE config_versions SET document = '{}'",
                "DELETE FROM config_versions",
                "TRUNCATE config_versions",
            ):
                with (
                    self.subTest(statement),
                    self.assertRaises(psycopg.errors.IntegrityConstraintViolation),
                ):
                    conn.execute(statement)
            for version in (1, 3):
                with (
                    self.subTest(version=version),
                    self.assertRaises(psycopg.errors.IntegrityConstraintViolation),
                ):
                    self.insert(conn, version=version)
            self.insert(conn, version=2)
            # Each section has its own sequence.
            self.insert(conn, "limits", LIMITS_DOCUMENT)

    def test_scope_section_and_platform_must_agree(self):
        with connect(self.url) as conn:
            for section, platform in (("platform", None), ("other", None)):
                with self.subTest(section), self.assertRaises(psycopg.errors.CheckViolation):
                    conn.execute(
                        "INSERT INTO config_versions (scope, section, platform_id, version, "
                        "schema_version, document, actor) VALUES ('deployment', %s, %s, 1, 1, "
                        "'{}', 'tests')",
                        (section, platform),
                    )

    def test_an_insert_notifies_every_replica(self):
        with connect(self.url) as listener, connect(self.url) as writer:
            listener.execute("LISTEN nest_config_changed")
            self.insert(writer, "limits", LIMITS_DOCUMENT)
            [notice] = list(listener.notifies(timeout=5, stop_after=1))
        self.assertEqual(
            json.loads(notice.payload),
            {"scope": "deployment", "section": "limits", "platform_id": None, "version": 1},
        )


class StoreTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.url = self.database()
        with connect(self.url) as conn:
            upgrade(conn)
        config = load_controller_config({"NEST_DATABASE_URL": self.url}).database
        assert config is not None
        self.db = Database(config)
        self.db.open()
        self.addCleanup(self.db.close)
        self.store = ConfigVersionStore(self.db)

    def insert(self, section, document, version):
        with connect(self.url) as conn:
            conn.execute(
                "INSERT INTO config_versions (scope, section, version, schema_version, document, "
                "actor, reason) VALUES ('deployment', %s, %s, 1, %s, 'tests', 'why')",
                (section, version, json.dumps(document)),
            )

    def test_current_reads_the_latest_version_of_each_section(self):
        self.assertEqual(self.store.current(), [])
        self.insert("limits", LIMITS_DOCUMENT, 1)
        self.insert("limits", {**LIMITS_DOCUMENT, "walltime": "x"}, 2)
        self.insert("console", {}, 1)
        current = {v.section: v for v in self.store.current()}
        self.assertEqual(current["limits"].version, 2)
        self.assertEqual(cast(dict, current["limits"].document)["walltime"], "x")
        self.assertEqual((current["limits"].actor, current["limits"].reason), ("tests", "why"))
        self.assertEqual(current["console"].version, 1)

    def test_monitor_heartbeat_records_the_lease_and_reports(self):
        self.insert("limits", {**LIMITS_DOCUMENT, "walltime": "x"}, 1)
        monitor = SettingsMonitor(config_file.resolve(dict(LOCAL)), self.db, nest_version="9.9")
        with self.assertLogs("nest.settings", "ERROR"):
            monitor.beat()
        monitor.beat()
        [replica] = self.store.replicas()
        self.assertEqual(replica.replica_id, monitor.replica_id)
        self.assertTrue(replica.live)
        self.assertEqual(replica.nest_version, "9.9")
        reports = {r.section: r for r in replica.reports}
        self.assertEqual(set(reports), set(SECTIONS))
        self.assertEqual(reports["limits"].document_version, 1)
        self.assertEqual(
            set(reports["limits"].drifted_fields), {LIMITS.key(f.name) for f in LIMITS.fields}
        )
        view = monitor.view()
        [shown] = view["replicas"]
        self.assertTrue(shown["this"])
        [limits] = [s for s in view["sections"] if s["section"] == "limits"]
        self.assertFalse(limits["valid"])
        self.assertEqual(limits["stored"]["version"], 1)

    def test_long_expired_replicas_are_removed(self):
        old = uuid.uuid4()
        with connect(self.url) as conn:
            conn.execute(
                "INSERT INTO controller_replicas VALUES (%s, now() - interval '30 days', "
                "now() - interval '30 days', now() - interval '29 days', NULL)",
                (old,),
            )
        SettingsMonitor(config_file.resolve(dict(LOCAL)), self.db).beat()
        self.assertNotIn(old, [r.replica_id for r in self.store.replicas()])

    def test_config_show_database_reads_stored_versions(self):
        self.insert("limits", {**LIMITS_DOCUMENT, "walltime": "x"}, 1)
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict("os.environ", {**LOCAL, "NEST_DATABASE_URL": self.url}, clear=True),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = controller_cli.main(["config", "show", "--database", "--file", "/dev/null"])
        self.assertEqual(code, 2, err.getvalue())
        self.assertIn("database v1 (invalid)", out.getvalue())
        self.assertIn("invalid stored setting: limits.walltime", err.getvalue())
        self.assertIn("`config_schema_limits_v1`", err.getvalue())
        self.assertIn("would refuse to start", err.getvalue())


class ConsoleViewTests(_ConsoleBase):
    """`GET /api/admin/settings` on a real auth listener."""

    def setUp(self):
        super().setUp()
        admin = self.identities.create_user(display_name="Ada Admin", email="ada@example.org").id
        self.identities.grant_platform_role(admin, **OPS)
        self.cookie = self.token(admin)
        self.member = self.token(self.identities.create_user(display_name="Bob").id)
        server = self.http.server
        assert server is not None
        self.monitor = SettingsMonitor(
            config_file.resolve({**LOCAL, "NEST_LIMIT_WALLTIME": "02:00:00"}), self.db
        )
        server.runtime_settings = self.monitor

    def test_platform_admins_read_effective_values_and_sources(self):
        self.monitor.beat()
        status, answer = self.call("GET", "/api/admin/settings", self.cookie)
        self.assertEqual(status, 200, answer)
        self.assertTrue(answer["database"])
        sections = {s["section"]: s for s in answer["sections"]}
        self.assertEqual(set(sections), {"console", "limits"})
        self.assertEqual(sections["limits"]["owner"], "bootstrap")
        walltime = next(f for f in sections["limits"]["fields"] if f["key"] == "limits.walltime")
        self.assertEqual((walltime["source"], walltime["value"]), ("env", "02:00:00"))
        [replica] = answer["replicas"]
        self.assertTrue(replica["this"] and replica["live"])

    def test_others_are_refused_and_nothing_can_be_written(self):
        status, answer = self.call("GET", "/api/admin/settings", self.member)
        self.assertEqual(status, 403, answer)
        self.assertEqual(answer["reason"], "platform_admin_required")
        status, _ = self.call("POST", "/api/admin/settings", self.cookie, {})
        self.assertEqual(status, 405)


if __name__ == "__main__":
    unittest.main()
