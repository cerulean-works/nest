"""Runtime settings implementation item 3 (#428): importing the deployment
`console` section from env/file as version 1, editing the four display fields with
optimistic concurrency, auditing `settings.imported` / `settings.changed`, and the
hot-reload / fail-closed path through the Console HTTP API.

PostgreSQL tests run against the server named by `NEST_TEST_DATABASE_URL` (see
`postgres_fixture`).
"""

from __future__ import annotations

import json
import threading
import time
import unittest
import uuid
from collections.abc import Callable
from typing import Any, ClassVar, cast
from unittest import mock

from postgres_fixture import PostgresTestCase, connect
from test_authz import _Base
from test_console import EVIL, OPS, _ConsoleBase
from test_runtime_settings import CANARY, FakeStore, monitor_with, signed_in, stored

import nest
from nest import config_file
from nest.audit import AuditLog
from nest.auth.console import connection_profiles, missing_profile
from nest.authz import AccessDeniedError, AdminService, Principal
from nest.authz.admin import SettingsChange
from nest.config import HOSTED_AUTH_URL, load_database_config
from nest.db import Database, DatabaseError
from nest.db.config_versions import ConfigVersionStore
from nest.db.config_versions import append_version as real_append_version
from nest.db.config_versions import current_version as real_current_version
from nest.runtime_settings import (
    CONSOLE,
    LIMITS,
    SettingsNotStoredError,
    SettingsValidationError,
    SettingsVersionConflictError,
    check_document,
    console_connect,
    document_from_bootstrap,
    evaluate,
    validate,
)
from nest.settings_monitor import SettingsMonitor


class BootstrapDocumentTests(unittest.TestCase):
    """Version 1 is made only of explicitly set runtime fields, canonicalised and
    validated with the startup loader."""

    def test_only_explicit_non_empty_runtime_fields_are_imported(self):
        self.assertEqual(document_from_bootstrap(CONSOLE, signed_in()), ({}, []))
        env = signed_in(
            NEST_CONSOLE_CONTROLLER_ADDRESS=" ",
            NEST_CONSOLE_CONTROLLER_TLS="",
            NEST_CONSOLE_HOSTED_PROFILE="  ",
            NEST_CONSOLE_INSTALL_REF="",
            NEST_CONSOLE_LANGUAGES="en",
            NEST_CONSOLE_LOGIN_NODES="login.example.org",
            NEST_CONSOLE_SSH_USER="operator",
            NEST_LOG_LEVEL="debug",
        )
        self.assertEqual(document_from_bootstrap(CONSOLE, env), ({}, []))

    def test_values_are_canonicalised_including_booleans_and_choices(self):
        env = signed_in(
            NEST_CONSOLE_CONTROLLER_ADDRESS="  nest.example.ts.net:50051 ",
            NEST_CONSOLE_CONTROLLER_TLS="TRUE",
            NEST_CONSOLE_HOSTED_PROFILE="PILOT",
            NEST_CONSOLE_INSTALL_REF=" main ",
        )
        document, problems = document_from_bootstrap(CONSOLE, env)
        self.assertEqual(problems, [])
        self.assertEqual(
            document,
            {
                "controller_address": "nest.example.ts.net:50051",
                "controller_tls": True,
                "hosted_profile": "pilot",
                "install_ref": "main",
            },
        )
        for true in ("1", "true", "Yes", "on"):
            with self.subTest(true=true):
                doc, problems = document_from_bootstrap(
                    CONSOLE, signed_in(NEST_CONSOLE_CONTROLLER_TLS=true)
                )
                self.assertEqual((doc, problems), ({"controller_tls": True}, []))
        for false in ("0", "false", "No", "off"):
            with self.subTest(false=false):
                doc, problems = document_from_bootstrap(
                    CONSOLE, signed_in(NEST_CONSOLE_CONTROLLER_TLS=false)
                )
                self.assertEqual((doc, problems), ({"controller_tls": False}, []))

    def test_file_values_are_imported_too_and_env_overrides_them(self):
        resolution = config_file.resolve(
            {
                **signed_in(),
                "NEST_CONFIG_TOML": (
                    "[console]\n"
                    "controller_address = 'file.example.ts.net:50051'\n"
                    "controller_tls = true\n"
                    "install_ref = 'main'\n"
                    "languages = ['en']\n"
                ),
                "NEST_CONSOLE_CONTROLLER_ADDRESS": " env.example.ts.net:50051 ",
            }
        )
        self.assertEqual(
            resolution.from_file["NEST_CONSOLE_CONTROLLER_TLS"], "console.controller_tls"
        )
        document, problems = document_from_bootstrap(CONSOLE, resolution.environ)
        self.assertEqual(problems, [])
        self.assertEqual(
            document,
            {
                "controller_address": "env.example.ts.net:50051",
                "controller_tls": True,
                "install_ref": "main",
            },
        )

    def test_an_unparseable_value_is_refused_by_name_without_echoing_it(self):
        document, problems = document_from_bootstrap(
            CONSOLE, signed_in(NEST_CONSOLE_CONTROLLER_TLS=CANARY)
        )
        self.assertEqual(document, {})
        self.assertEqual(problems, ["console.controller_tls must be true or false"])
        self.assertNotIn(CANARY, " ".join(problems))
        _, problems = document_from_bootstrap(LIMITS, {"NEST_LIMIT_ACTIVE_PER_USER": CANARY})
        self.assertEqual(problems, ["limits.active_per_user must be a whole number"])
        self.assertNotIn(CANARY, " ".join(problems))

    def test_validation_names_the_field_even_when_env_also_holds_the_bad_value(self):
        # Regression: the section's own env variables must not be part of the
        # "bootstrap alone" baseline that filters unrelated startup problems.
        problems = validate(
            CONSOLE,
            {"controller_address": "bad"},
            signed_in(NEST_CONSOLE_CONTROLLER_ADDRESS="bad"),
        )
        self.assertTrue(any("console.controller_address" in p for p in problems), problems)
        self.assertNotIn("bad", " ".join(problems))

    def test_validation_refuses_leading_or_trailing_whitespace_and_control_characters(self):
        cases = [
            ("install_ref", "main "),
            ("install_ref", " main"),
            ("install_ref", "main\n"),
            ("controller_address", "evil.example.org:443\r"),
            ("controller_address", " evil.example.org:443"),
            ("hosted_profile", "pilot\n"),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=repr(value)):
                problems = check_document(CONSOLE, {key: value})
                self.assertEqual(
                    problems,
                    [
                        (
                            f"console.{key} must not have leading or trailing whitespace or "
                            "control characters"
                        )
                    ],
                )
                self.assertNotIn("evil.example.org", " ".join(problems))
                state = evaluate(CONSOLE, stored("console", {key: value}), signed_in())
                self.assertIsNone(state.document)
                self.assertEqual(list(state.problems), problems)

    def test_validation_refuses_allowlisted_fields_secrets_paths_and_startup_settings(self):
        cases = {
            "login_nodes": {"login_nodes": [CANARY]},
            "secret": {"auth": {"google": {"client_secret": CANARY}}},
            "file": {"tls_key_file": CANARY},
            "unknown": {"colour": CANARY},
        }
        for name, document in cases.items():
            with self.subTest(name):
                problems = validate(CONSOLE, document, signed_in())
                self.assertTrue(problems)
                for problem in problems:
                    self.assertNotIn(CANARY, problem)
                self.assertEqual(problems, check_document(CONSOLE, document))
                state = evaluate(CONSOLE, stored("console", document), signed_in())
                self.assertIsNone(state.document)

    def test_install_ref_must_not_name_a_release_newer_than_this_controller(self):
        problems = validate(CONSOLE, {"install_ref": "v999.0.0"}, signed_in())
        [problem] = problems
        self.assertIn("console.install_ref", problem)
        self.assertIn(f"version {nest.__version__}", problem)
        self.assertNotIn("v999.0.0", problem)
        for allowed in (f"v{nest.__version__}", "v0.0.1", "main"):
            with self.subTest(allowed=allowed):
                self.assertEqual(validate(CONSOLE, {"install_ref": allowed}, signed_in()), [])
        problems = validate(CONSOLE, {"install_ref": CANARY}, signed_in())
        self.assertTrue(problems)
        for problem in problems:
            self.assertIn("console.install_ref", problem)
            self.assertNotIn(CANARY, problem)

    def test_a_stored_install_ref_ahead_of_the_controller_is_refused_on_load(self):
        state = evaluate(CONSOLE, stored("console", {"install_ref": "v999.0.0"}), signed_in())
        self.assertIsNone(state.document)
        [problem] = state.problems
        self.assertIn("console.install_ref", problem)
        self.assertIn(nest.__version__, problem)
        self.assertNotIn("v999.0.0", problem)

    def test_hosted_settings_are_refused_when_they_do_not_bind_to_the_origin(self):
        address = f"{CANARY}.example.org:50051"
        hosted = signed_in(origin=HOSTED_AUTH_URL)
        problems = validate(
            CONSOLE,
            {"controller_address": address, "controller_tls": False},
            hosted,
        )
        self.assertTrue(problems)
        for problem in problems:
            self.assertIn("console.controller_address", problem)
            self.assertNotIn(CANARY, problem)
            self.assertNotIn(address, problem)
        problems = validate(CONSOLE, {"hosted_profile": "pilot"}, signed_in())
        [problem] = problems
        self.assertIn("console.hosted_profile=pilot", problem)

    def test_pilot_is_display_only_and_never_approves_a_user(self):
        env = signed_in(origin=HOSTED_AUTH_URL)
        state = evaluate(CONSOLE, stored("console", {"hosted_profile": "pilot"}), env)
        self.assertEqual(state.problems, ())
        connect, problems = console_connect(state, env, f"{HOSTED_AUTH_URL}/auth/google/callback")
        self.assertEqual(problems, [])
        assert connect is not None
        self.assertEqual(connect.hosted_profile, "pilot")
        self.assertEqual(connection_profiles(connect, HOSTED_AUTH_URL, pilot_approved=False), [])
        missing = missing_profile(connect, HOSTED_AUTH_URL, pilot_approved=False)
        self.assertIsNotNone(missing)
        assert missing is not None
        self.assertEqual(missing["reason"], "pilot_not_approved")
        # Only the operator's pilot approval adds the hosted profile, never this value.
        profiles = connection_profiles(connect, HOSTED_AUTH_URL, pilot_approved=True)
        self.assertEqual([p["id"] for p in profiles], ["hosted"])

    def test_the_monitor_fails_closed_on_invalid_and_unapplicable_stored_versions(self):
        store = FakeStore([stored("console", {"install_ref": "v999.0.0"})])
        monitor = monitor_with(store, signed_in())
        with self.assertLogs("nest.settings", "ERROR"):
            monitor.refresh()
        connect, problems = monitor.effective_console(signed_in()["NEST_GOOGLE_REDIRECT_URL"])
        self.assertIsNone(connect)
        self.assertTrue(any("console.install_ref" in p for p in problems))
        self.assertNotIn("v999.0.0", " ".join(problems))
        section = next(s for s in monitor.view()["sections"] if s["section"] == "console")
        self.assertTrue(section["applied"])
        self.assertFalse(section["valid"])
        self.assertEqual(section["stored"]["version"], 1)
        self.assertTrue(all(f["stored"] is None for f in section["fields"]))

        newer = FakeStore([stored("console", {}, schema_version=2)])
        monitor = monitor_with(newer, signed_in())
        with self.assertLogs("nest.settings", "ERROR"):
            monitor.refresh()
        connect, problems = monitor.effective_console(signed_in()["NEST_GOOGLE_REDIRECT_URL"])
        self.assertIsNone(connect)
        self.assertTrue(any("schema v2" in p for p in problems))
        section = next(s for s in monitor.view()["sections"] if s["section"] == "console")
        self.assertFalse(section["applied"])


class _SettingsServiceBase(_Base):
    def setUp(self):
        super().setUp()
        self.audit = AuditLog(self.db)
        self.projects = self.service
        self.admin = AdminService(self.db, self.projects, self.audit)
        self.admin_id = self.user("admin")
        self.identities.grant_platform_role(self.admin_id, **OPS)
        self.principal = Principal(self.admin_id, "browser", session_id=uuid.uuid4())
        self.other_id = self.user("other")
        self.other = Principal(self.other_id, "browser")

    def import_console(
        self, *, bootstrap=None, reason="adopt env", section="console", scope="deployment"
    ):
        return self.admin.import_settings(
            self.principal,
            bootstrap=signed_in() if bootstrap is None else bootstrap,
            reason=reason,
            scope=scope,
            section=section,
        )

    def update_console(
        self,
        document,
        expected_version=1,
        *,
        bootstrap=None,
        reason=None,
        section="console",
        scope="deployment",
        principal=None,
    ):
        return self.admin.update_settings(
            self.principal if principal is None else principal,
            bootstrap=signed_in() if bootstrap is None else bootstrap,
            document=document,
            expected_version=expected_version,
            reason=reason,
            scope=scope,
            section=section,
        )

    def make_admin(self, name: str = "second admin") -> Principal:
        user_id = self.user(name)
        self.identities.grant_platform_role(user_id, **OPS)
        return Principal(user_id, "browser", session_id=uuid.uuid4())

    def run_overlapping(
        self,
        first_call: Callable[[], object],
        second_call: Callable[[], object],
    ) -> tuple[dict[str, object], dict[str, BaseException], bool]:
        """Runs two writes with a pause between the first's read and its write, so a missing
        section lock lets the second read the same version while the first transaction is open."""
        results: dict[str, object] = {}
        errors: dict[str, BaseException] = {}
        first_read = threading.Event()
        second_read = threading.Event()
        release = threading.Event()
        overlap = {"seen": False}

        def hooked(cursor, *, scope, section, platform_id=None):
            value = real_current_version(
                cursor, scope=scope, section=section, platform_id=platform_id
            )
            if threading.current_thread().name == "first-settings-writer":
                first_read.set()
                if not release.wait(15):
                    raise RuntimeError("the first settings writer was not released")
            elif first_read.is_set() and not release.is_set():
                overlap["seen"] = True
                second_read.set()
            return value

        def run(name: str, call: Callable[[], object]) -> None:
            try:
                results[name] = call()
            except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
                errors[name] = exc

        def advisory_waiter() -> bool:
            try:
                with connect(self.url) as conn:
                    row = conn.execute(
                        "SELECT count(*) FROM pg_locks WHERE NOT granted AND locktype = 'advisory' "
                        "AND pid <> pg_backend_pid() AND database = (SELECT oid FROM pg_database "
                        "WHERE datname = current_database())"
                    ).fetchone()
                return bool(row and row[0])
            except Exception:  # noqa: BLE001 - polling only
                return False

        first_thread = threading.Thread(
            target=run, args=("first", first_call), name="first-settings-writer"
        )
        second_thread = threading.Thread(
            target=run, args=("second", second_call), name="second-settings-writer"
        )
        started_second = False
        with mock.patch("nest.authz.admin.current_version", side_effect=hooked):
            first_thread.start()
            try:
                if not first_read.wait(10):
                    raise AssertionError("the first writer never reached current_version")
                second_thread.start()
                started_second = True
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if second_read.is_set() or not second_thread.is_alive() or advisory_waiter():
                        break
                    time.sleep(0.02)
            finally:
                release.set()
                if started_second:
                    second_thread.join(timeout=30)
                first_thread.join(timeout=30)
        if started_second:
            self.assertFalse(second_thread.is_alive(), "the second writer did not finish")
        self.assertFalse(first_thread.is_alive(), "the first writer did not finish")
        return results, errors, overlap["seen"]

    def rows(self, section="console"):
        with self.conn.cursor() as cursor:
            return cursor.execute(
                "SELECT version, schema_version, document, actor, reason FROM config_versions "
                "WHERE scope = 'deployment' AND section = %s ORDER BY version",
                (section,),
            ).fetchall()

    def requirements(self) -> set[str]:
        with self.conn.cursor() as cursor:
            return {
                r[0]
                for r in cursor.execute(
                    "SELECT requirement FROM controller_requirements"
                ).fetchall()
            }

    def event(self, event: str):
        events = self.audit.events(event=event, limit=100)
        return events[0]

    def insert_invalid(self, document, version=1):
        with connect(self.url) as conn:
            conn.execute(
                "INSERT INTO config_versions (scope, section, version, schema_version, document, "
                "actor) VALUES ('deployment', 'console', %s, 1, %s, 'tests')",
                (version, json.dumps(document)),
            )


class ImportSettingsTests(_SettingsServiceBase):
    def test_import_writes_version_one_audit_and_requirements(self):
        bootstrap = signed_in(
            NEST_CONSOLE_CONTROLLER_ADDRESS="nest.example.ts.net:50051",
            NEST_CONSOLE_CONTROLLER_TLS="TRUE",
            NEST_CONSOLE_HOSTED_PROFILE="off",
            NEST_CONSOLE_LANGUAGES="en",
            NEST_LOG_LEVEL="debug",
        )
        result = self.import_console(bootstrap=bootstrap, reason="  adopt env  ")
        self.assertEqual(
            result,
            SettingsChange(
                "deployment",
                "console",
                1,
                1,
                ("controller_address", "controller_tls", "hosted_profile"),
            ),
        )
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        version, schema_version, document, actor, reason = rows[0]
        self.assertEqual(
            (version, schema_version, actor, reason),
            (1, 1, str(self.admin_id), "adopt env"),
        )
        self.assertEqual(
            document,
            {
                "controller_address": "nest.example.ts.net:50051",
                "controller_tls": True,
                "hosted_profile": "off",
            },
        )
        self.assertNotIn("install_ref", document)
        self.assertEqual(self.requirements(), {"config_db_settings", "config_schema_console_v1"})

        audit = self.event("settings.imported")
        self.assertEqual(
            (audit.actor_user_id, audit.session_id, audit.outcome),
            (self.admin_id, self.principal.session_id, "succeeded"),
        )
        self.assertEqual(
            (audit.resource_type, audit.resource_id, audit.note),
            ("runtime_settings", "deployment:console", "adopt env"),
        )
        self.assertEqual(
            audit.details,
            {
                "scope": "deployment",
                "section": "console",
                "version": 1,
                "schema_version": 1,
                "new_controller_address": "nest.example.ts.net:50051",
                "new_controller_tls": True,
                "new_hosted_profile": "off",
            },
        )

    def test_import_ignores_secrets_startup_only_fields_and_unknown_values(self):
        bootstrap = signed_in(
            NEST_GOOGLE_CLIENT_SECRET="not-in-any-row-or-audit",
            NEST_CONSOLE_SSH_USER="operator",
            NEST_CONSOLE_LOGIN_NODES="login.example.org",
            NEST_CONSOLE_LOGIN_NODES_FILE="/tmp/key",
        )
        result = self.import_console(bootstrap=bootstrap)
        self.assertEqual(result.changed_fields, ())
        [row] = self.rows()
        self.assertEqual(row[2], {})
        audit = self.event("settings.imported")
        serialized = json.dumps(audit.details, default=str)
        self.assertNotIn("not-in-any-row-or-audit", serialized)
        self.assertNotIn("ssh_user", serialized)
        self.assertNotIn("login_nodes", serialized)

    def test_import_audit_redacts_a_long_opaque_address(self):
        result = self.import_console(
            bootstrap=signed_in(
                NEST_CONSOLE_CONTROLLER_ADDRESS="nest-controller-release.tail8e5ba1.ts.net:50051",
                NEST_CONSOLE_CONTROLLER_TLS="true",
            )
        )
        self.assertEqual(result.version, 1)
        [row] = self.rows()
        self.assertEqual(
            row[2]["controller_address"], "nest-controller-release.tail8e5ba1.ts.net:50051"
        )
        audit = self.event("settings.imported")
        self.assertEqual(audit.details["new_controller_address"], "***")
        self.assertEqual(audit.details["new_controller_tls"], True)
        self.assertNotIn(
            "nest-controller-release.tail8e5ba1.ts.net:50051",
            json.dumps(audit.details, default=str),
        )

    def test_import_requires_a_reason(self):
        for reason in (None, "", "   ", "x" * 1001, 123, ["why"]):
            with self.subTest(reason=reason):
                with self.assertRaises(ValueError):
                    self.import_console(reason=cast(Any, reason))
                self.assertEqual(self.rows(), [])
                audit = self.event("admin.settings.import")
                self.assertEqual(audit.outcome, "denied")
                self.assertEqual(audit.reason, "invalid_reason")
                self.assertEqual(audit.actor_user_id, self.admin_id)
                self.assertEqual(audit.details["session_kind"], "browser")

    def test_import_refuses_invalid_bootstrap_values_value_free(self):
        cases = [
            (
                "unparseable",
                signed_in(NEST_CONSOLE_CONTROLLER_TLS=CANARY),
                ["console.controller_tls must be true or false"],
            ),
            (
                "ahead",
                signed_in(NEST_CONSOLE_INSTALL_REF="v999.0.0"),
                None,
            ),
            (
                "hosted-binding",
                signed_in(
                    origin=HOSTED_AUTH_URL,
                    NEST_CONSOLE_CONTROLLER_ADDRESS=f"{CANARY}.example.org:50051",
                    NEST_CONSOLE_CONTROLLER_TLS="false",
                ),
                None,
            ),
        ]
        for name, bootstrap, expected in cases:
            with self.subTest(name):
                with self.assertRaises(SettingsValidationError) as raised:
                    self.import_console(bootstrap=bootstrap)
                problems = raised.exception.problems
                self.assertTrue(problems)
                self.assertNotIn(CANARY, " ".join(problems))
                self.assertNotIn(CANARY, str(raised.exception))
                if expected is not None:
                    self.assertEqual(problems, expected)
                if name == "ahead":
                    self.assertTrue(any("console.install_ref" in p for p in problems))
                    self.assertNotIn("v999.0.0", " ".join(problems))
                if name == "hosted-binding":
                    self.assertTrue(any("console.controller_address" in p for p in problems))
                self.assertEqual(self.rows(), [])
                audit = self.event("admin.settings.import")
                self.assertEqual(
                    (audit.outcome, audit.reason),
                    ("denied", "invalid_settings"),
                )
                self.assertNotIn(CANARY, json.dumps(audit.details, default=str))

    def test_import_is_platform_admin_browser_only(self):
        with self.assertRaises(AccessDeniedError) as raised:
            self.admin.import_settings(self.other, bootstrap=signed_in(), reason="adopt env")
        self.assertEqual(raised.exception.reason, "platform_admin_required")
        cli = Principal(self.admin_id, "cli", frozenset({"projects:read"}))
        with self.assertRaises(AccessDeniedError) as raised:
            self.admin.import_settings(cli, bootstrap=signed_in(), reason="adopt env")
        self.assertEqual(raised.exception.reason, "browser_only")
        self.assertEqual(self.rows(), [])
        denied = self.audit.events(event="admin.settings.import", limit=10)
        self.assertEqual([e.reason for e in denied], ["browser_only", "platform_admin_required"])
        self.assertTrue(all(e.outcome == "denied" for e in denied))

    def test_import_conflicts_once_a_version_is_stored(self):
        self.import_console(bootstrap=signed_in(NEST_CONSOLE_INSTALL_REF="main"))
        with self.assertRaises(SettingsVersionConflictError) as raised:
            self.import_console(bootstrap=signed_in(), reason="again")
        self.assertEqual(raised.exception.current_version, 1)
        self.assertEqual(len(self.rows()), 1)
        audit = self.event("admin.settings.import")
        self.assertEqual(
            (audit.outcome, audit.reason, audit.details["current_version"]),
            ("denied", "version_conflict", 1),
        )

    def test_import_is_limited_to_the_deployment_console_section(self):
        for scope, section in (
            ("platform", "platform"),
            ("deployment", "limits"),
            ("other", "console"),
        ):
            with self.subTest(scope=scope, section=section):
                with self.assertRaises(ValueError):
                    self.import_console(scope=scope, section=section)
                self.assertEqual(self.rows(), [])
                audit = self.event("admin.settings.import")
                self.assertEqual(
                    (audit.outcome, audit.reason),
                    ("denied", "invalid_request"),
                )


class UpdateSettingsTests(_SettingsServiceBase):
    def test_update_before_import_is_refused_and_audited(self):
        with self.assertRaises(SettingsNotStoredError):
            self.update_console({}, expected_version=0, reason="change")
        self.assertEqual(self.rows(), [])
        audit = self.event("admin.settings.update")
        self.assertEqual((audit.outcome, audit.reason), ("denied", "not_imported"))
        self.assertEqual(audit.details["scope"], "deployment")
        self.assertEqual(audit.details["section"], "console")

    def test_update_writes_next_version_changed_fields_and_audit(self):
        self.import_console(
            bootstrap=signed_in(
                NEST_CONSOLE_CONTROLLER_ADDRESS="nest.example.ts.net:50051",
                NEST_CONSOLE_CONTROLLER_TLS="true",
                NEST_CONSOLE_HOSTED_PROFILE="off",
            )
        )
        result = self.update_console(
            {
                "controller_address": "nest2.example.ts.net:50051",
                "controller_tls": True,
                "hosted_profile": "off",
                "install_ref": "main",
            },
            expected_version=1,
            reason="  change address  ",
        )
        self.assertEqual(
            result,
            SettingsChange("deployment", "console", 2, 1, ("controller_address", "install_ref")),
        )
        rows = self.rows()
        self.assertEqual([r[0] for r in rows], [1, 2])
        self.assertEqual(rows[0][2]["controller_address"], "nest.example.ts.net:50051")
        self.assertEqual(rows[1][2]["install_ref"], "main")
        self.assertEqual((rows[1][3], rows[1][4]), (str(self.admin_id), "change address"))
        audit = self.event("settings.changed")
        self.assertEqual(
            (audit.actor_user_id, audit.outcome, audit.resource_id, audit.note),
            (self.admin_id, "succeeded", "deployment:console", "change address"),
        )
        self.assertEqual(audit.details["version"], 2)
        self.assertEqual(audit.details["schema_version"], 1)
        self.assertEqual(audit.details["old_controller_address"], "nest.example.ts.net:50051")
        self.assertEqual(audit.details["new_controller_address"], "nest2.example.ts.net:50051")
        self.assertEqual(audit.details["new_install_ref"], "main")
        self.assertNotIn("old_install_ref", audit.details)
        self.assertNotIn("old_controller_tls", audit.details)
        self.assertNotIn("new_controller_tls", audit.details)
        self.assertNotIn("old_hosted_profile", audit.details)

    def test_update_records_removed_fields_and_a_blank_reason_as_none(self):
        self.import_console(
            bootstrap=signed_in(
                NEST_CONSOLE_CONTROLLER_ADDRESS="nest.example.ts.net:50051",
                NEST_CONSOLE_CONTROLLER_TLS="true",
            )
        )
        result = self.update_console({}, expected_version=1, reason=None)
        self.assertEqual(result.changed_fields, ("controller_address", "controller_tls"))
        [latest] = self.rows()[1:]
        self.assertIsNone(latest[4])
        audit = self.event("settings.changed")
        self.assertIsNone(audit.note)
        self.assertEqual(audit.details["old_controller_address"], "nest.example.ts.net:50051")
        self.assertEqual(audit.details["old_controller_tls"], True)
        self.assertNotIn("new_controller_address", audit.details)
        self.assertNotIn("new_controller_tls", audit.details)

        result = self.update_console({"install_ref": "main"}, expected_version=2, reason="   ")
        self.assertEqual(result.changed_fields, ("install_ref",))
        [latest] = self.rows()[2:]
        self.assertIsNone(latest[4])
        self.assertIsNone(self.event("settings.changed").note)

    def test_update_rejects_stale_and_malformed_expected_versions(self):
        self.import_console()
        self.update_console({"install_ref": "main"}, expected_version=1)
        with self.assertRaises(SettingsVersionConflictError) as raised:
            self.update_console({"install_ref": "main"}, expected_version=1)
        self.assertEqual(raised.exception.current_version, 2)
        self.assertEqual(len(self.rows()), 2)
        audit = self.event("admin.settings.update")
        self.assertEqual(
            (audit.outcome, audit.reason, audit.details["current_version"]),
            ("denied", "version_conflict", 2),
        )

        for expected in (True, "2", -1, None, 1.5):
            with self.subTest(expected=expected):
                with self.assertRaises(ValueError):
                    self.update_console({}, expected_version=cast(Any, expected))
                self.assertEqual(len(self.rows()), 2)
                audit = self.event("admin.settings.update")
                self.assertEqual(
                    (audit.outcome, audit.reason),
                    ("denied", "invalid_request"),
                )

    def test_update_with_expected_zero_conflicts_with_a_stored_version(self):
        self.import_console()
        with self.assertRaises(SettingsVersionConflictError) as raised:
            self.update_console({}, expected_version=0)
        self.assertEqual(raised.exception.current_version, 1)
        audit = self.event("admin.settings.update")
        self.assertEqual(audit.reason, "version_conflict")

    def test_update_refuses_a_non_string_or_too_long_reason(self):
        self.import_console()
        for reason in (123, ["why"], "x" * 1001):
            with self.subTest(reason=reason):
                with self.assertRaises(ValueError):
                    self.update_console({}, expected_version=1, reason=cast(Any, reason))
                self.assertEqual(len(self.rows()), 1)
                audit = self.event("admin.settings.update")
                self.assertEqual(
                    (audit.outcome, audit.reason),
                    ("denied", "invalid_reason"),
                )

    def test_update_refuses_invalid_documents_value_free(self):
        self.import_console()
        cases: list[tuple[str, object, dict[str, str], str]] = [
            ("startup-only", {"login_nodes": [CANARY]}, signed_in(), "startup-only"),
            (
                "secret",
                {"auth": {"google": {"client_secret": CANARY}}},
                signed_in(),
                "is a secret",
            ),
            ("file", {"tls_key_file": CANARY}, signed_in(), "is a file path"),
            ("unknown", {"colour": CANARY}, signed_in(), "is not a field"),
            ("type", {"controller_tls": "yes"}, signed_in(), "must be a boolean"),
            ("not-table", [], signed_in(), "must be a table"),
            (
                "install-ref-ahead",
                {"install_ref": "v999.0.0"},
                signed_in(),
                "console.install_ref",
            ),
            (
                "hosted-binding",
                {
                    "controller_address": f"{CANARY}.example.org:50051",
                    "controller_tls": False,
                },
                signed_in(origin=HOSTED_AUTH_URL),
                "console.controller_address",
            ),
            (
                "pilot-off-origin",
                {"hosted_profile": "pilot"},
                signed_in(),
                "console.hosted_profile=pilot",
            ),
        ]
        for name, document, bootstrap, expected in cases:
            with self.subTest(name):
                with self.assertRaises(SettingsValidationError) as raised:
                    self.update_console(document, expected_version=1, bootstrap=bootstrap)
                problems = raised.exception.problems
                self.assertTrue(any(expected in p for p in problems), problems)
                self.assertNotIn(CANARY, " ".join(problems))
                self.assertNotIn(CANARY, str(raised.exception))
                if name == "install-ref-ahead":
                    self.assertNotIn("v999.0.0", " ".join(problems))
                self.assertEqual(len(self.rows()), 1)
                audit = self.event("admin.settings.update")
                self.assertEqual(
                    (audit.outcome, audit.reason),
                    ("denied", "invalid_settings"),
                )
                self.assertNotIn(CANARY, json.dumps(audit.details, default=str))

    def test_update_audit_redacts_long_opaque_addresses(self):
        self.import_console()
        self.update_console(
            {
                "controller_address": "nest-controller-release.tail8e5ba1.ts.net:50051",
                "controller_tls": True,
            },
            expected_version=1,
            reason="rotate",
        )
        audit = self.event("settings.changed")
        self.assertEqual(audit.details["new_controller_address"], "***")
        self.assertEqual(audit.details["new_controller_tls"], True)
        self.assertNotIn(
            "nest-controller-release.tail8e5ba1.ts.net:50051",
            json.dumps(audit.details, default=str),
        )
        [row] = self.rows()[1:]
        self.assertEqual(
            row[2]["controller_address"],
            "nest-controller-release.tail8e5ba1.ts.net:50051",
        )

    def test_update_can_repair_an_invalid_stored_version(self):
        self.insert_invalid({"install_ref": "v999.0.0"})
        result = self.update_console(
            {"controller_address": "repaired.example.ts.net:50051", "controller_tls": True},
            expected_version=1,
            reason="repair",
        )
        self.assertEqual(result.version, 2)
        audit = self.event("settings.changed")
        self.assertEqual(audit.details["old_install_ref"], "v999.0.0")
        self.assertEqual(audit.details["new_controller_address"], "repaired.example.ts.net:50051")

    def test_update_is_platform_admin_browser_only_and_console_only(self):
        self.import_console()
        with self.assertRaises(AccessDeniedError) as raised:
            self.update_console({}, expected_version=1, principal=self.other)
        self.assertEqual(raised.exception.reason, "platform_admin_required")
        cli = Principal(self.admin_id, "cli")
        with self.assertRaises(AccessDeniedError) as raised:
            self.update_console({}, expected_version=1, principal=cli)
        self.assertEqual(raised.exception.reason, "browser_only")
        for scope, section in (("platform", "platform"), ("deployment", "limits")):
            with (
                self.subTest(scope=scope, section=section),
                self.assertRaises(ValueError),
            ):
                self.update_console({}, expected_version=1, scope=scope, section=section)
        self.assertEqual(len(self.rows()), 1)

    def test_concurrent_updates_are_serialized_and_one_conflicts(self):
        self.import_console()
        first = self.principal
        second = self.make_admin("other admin")
        results, errors, overlap = self.run_overlapping(
            lambda: self.update_console(
                {"install_ref": "main"}, expected_version=1, principal=first, reason="first"
            ),
            lambda: self.update_console(
                {"hosted_profile": "off"}, expected_version=1, principal=second, reason="second"
            ),
        )
        self.assertFalse(
            overlap,
            "the second writer read version 1 before the first transaction committed: "
            "lock_section did not serialize the writers",
        )
        self.assertEqual(set(errors), {"second"}, errors)
        self.assertEqual(set(results), {"first"}, errors)
        winner = cast(SettingsChange, results["first"])
        self.assertEqual(winner.version, 2)
        conflict = errors["second"]
        self.assertIsInstance(conflict, SettingsVersionConflictError)
        self.assertEqual(cast(SettingsVersionConflictError, conflict).current_version, 2)
        self.assertEqual([r[0] for r in self.rows()], [1, 2])
        changed = self.audit.events(event="settings.changed", limit=10)
        self.assertEqual(
            [(e.outcome, e.actor_user_id, e.details["version"]) for e in changed],
            [("succeeded", first.user_id, 2)],
        )
        denied = self.audit.events(event="admin.settings.update", limit=10)
        self.assertEqual(
            [
                (e.outcome, e.reason, e.actor_user_id, e.session_id, e.details["current_version"])
                for e in denied
            ],
            [("denied", "version_conflict", second.user_id, second.session_id, 2)],
        )

    def test_concurrent_imports_are_serialized_and_one_conflicts(self):
        first = self.principal
        second = self.make_admin("other importer")
        results, errors, overlap = self.run_overlapping(
            lambda: self.admin.import_settings(first, bootstrap=signed_in(), reason="first import"),
            lambda: self.admin.import_settings(
                second, bootstrap=signed_in(), reason="second import"
            ),
        )
        self.assertFalse(
            overlap,
            "the second importer read the empty section before the first transaction committed: "
            "lock_section did not serialize the writers",
        )
        self.assertEqual(set(errors), {"second"}, errors)
        self.assertEqual(set(results), {"first"}, errors)
        winner = cast(SettingsChange, results["first"])
        self.assertEqual(winner.version, 1)
        conflict = errors["second"]
        self.assertIsInstance(conflict, SettingsVersionConflictError)
        self.assertEqual(cast(SettingsVersionConflictError, conflict).current_version, 1)
        self.assertEqual([r[0] for r in self.rows()], [1])
        imported = self.audit.events(event="settings.imported", limit=10)
        self.assertEqual(
            [(e.outcome, e.actor_user_id, e.details["version"]) for e in imported],
            [("succeeded", first.user_id, 1)],
        )
        denied = self.audit.events(event="admin.settings.import", limit=10)
        self.assertEqual(
            [
                (e.outcome, e.reason, e.actor_user_id, e.session_id, e.details["current_version"])
                for e in denied
            ],
            [("denied", "version_conflict", second.user_id, second.session_id, 1)],
        )

    def test_unique_violation_race_maps_to_version_conflict_and_is_audited(self):
        self.import_console()

        def competing_append(cursor, **kwargs):
            with connect(self.url) as conn:
                conn.execute(
                    "INSERT INTO config_versions (scope, section, version, schema_version, "
                    "document, actor) VALUES ('deployment', 'console', 2, 1, %s, 'winner')",
                    (json.dumps({}),),
                )
            error = DatabaseError(
                "Cannot change the runtime settings in tests: UniqueViolation "
                "sqlstate=23505 constraint=config_versions_deployment_version"
            )
            error.sqlstate = "23505"
            error.constraint = "config_versions_deployment_version"
            raise error

        with (
            mock.patch("nest.authz.admin.append_version", side_effect=competing_append),
            self.assertRaises(SettingsVersionConflictError) as raised,
        ):
            self.update_console({"install_ref": "main"}, expected_version=1)
        self.assertEqual(raised.exception.current_version, 2)
        self.assertEqual([r[0] for r in self.rows()], [1, 2])
        audit = self.event("admin.settings.update")
        self.assertEqual(
            (audit.outcome, audit.reason, audit.details["current_version"]),
            ("denied", "version_conflict", 2),
        )

    def test_sequence_violation_race_maps_to_version_conflict_and_is_audited(self):
        self.import_console()
        inserted = {"done": False}

        def racing_append(cursor, **kwargs):
            if not inserted["done"]:
                inserted["done"] = True
                with connect(self.url) as conn:
                    conn.execute(
                        "INSERT INTO config_versions (scope, section, version, schema_version, "
                        "document, actor) VALUES ('deployment', 'console', 2, 1, %s, 'winner')",
                        (json.dumps({}),),
                    )
            return real_append_version(cursor, **kwargs)

        with (
            mock.patch("nest.authz.admin.append_version", side_effect=racing_append),
            self.assertRaises(SettingsVersionConflictError) as raised,
        ):
            self.update_console({"hosted_profile": "off"}, expected_version=1)
        self.assertEqual(raised.exception.current_version, 2)
        self.assertEqual([r[0] for r in self.rows()], [1, 2])
        audit = self.event("admin.settings.update")
        self.assertEqual(
            (audit.outcome, audit.reason, audit.details["current_version"]),
            ("denied", "version_conflict", 2),
        )


class ConsoleSettingsHTTPTests(_ConsoleBase):
    """The `console` section through `/api/admin/settings*` and `/api/connect`, with
    env values in the monitor's bootstrap that differ from the stored document."""

    console_env: ClassVar[dict[str, str]] = {
        "NEST_CONSOLE_CONTROLLER_ADDRESS": "env.nest.example.ts.net:50051",
        "NEST_CONSOLE_CONTROLLER_TLS": "true",
        "NEST_CONSOLE_HOSTED_PROFILE": "off",
        "NEST_CONSOLE_INSTALL_REF": "main",
    }

    def setUp(self):
        super().setUp()
        server = self.http.server
        assert server is not None
        self.monitor = SettingsMonitor(
            config_file.resolve(signed_in(origin=self.base, **self.console_env)), self.db
        )
        self.monitor.refresh()
        self.addCleanup(self.monitor.stop)
        server.runtime_settings = self.monitor
        self.admin_id = self.user("admin")
        self.identities.grant_platform_role(self.admin_id, **OPS)
        self.plain_id = self.user("plain")
        self.admin_cookie = self.token(self.admin_id)
        self.plain_cookie = self.token(self.plain_id)

    def connect(self, cookie=None):
        return self.call("GET", "/api/connect", cookie or self.plain_cookie)

    def settings(self):
        return self.call("GET", "/api/admin/settings", self.admin_cookie)

    def console_section(self, body: dict[str, Any]) -> dict[str, Any]:
        return next(s for s in body["sections"] if s["section"] == "console")

    def field(self, section: dict[str, Any], key: str) -> dict[str, Any]:
        return next(f for f in section["fields"] if f["key"] == key)

    def test_import_then_edit_changes_connect_without_restart(self):
        status, view = self.settings()
        self.assertEqual(status, 200, view)
        self.assertTrue(view["database"])
        section = self.console_section(view)
        self.assertEqual(section["owner"], "bootstrap")
        self.assertIsNone(section["stored"])
        self.assertEqual(section["problems"], [])
        self.assertEqual(self.field(section, "console.controller_address")["source"], "env")

        # Before import, env is in force and editing is refused as not imported yet.
        status, connect = self.connect()
        self.assertEqual(status, 200, connect)
        self.assertEqual(connect["profiles"][0]["id"], "direct-tls")
        self.assertIn(
            ["NEST_CONTROLLER_ADDRESS", "env.nest.example.ts.net:50051"],
            connect["profiles"][0]["settings"],
        )
        status, answer = self.call(
            "POST",
            "/api/admin/settings/console",
            self.admin_cookie,
            {"document": {}, "expected_version": 0},
        )
        self.assertEqual((status, answer.get("error")), (409, "not_imported"))

        # Platform admin, browser session and same origin are required.
        status, answer = self.call(
            "POST",
            "/api/admin/settings/import",
            self.plain_cookie,
            {"reason": "adopt"},
        )
        self.assertEqual(
            (status, answer), (403, {"error": "forbidden", "reason": "platform_admin_required"})
        )
        cli = self.token(self.admin_id, kind="cli")
        status, _, text = self.request(
            "POST",
            "/api/admin/settings/import",
            headers={
                "Authorization": f"Bearer {cli}",
                "Content-Type": "application/json",
            },
            body={"reason": "adopt"},
        )
        self.assertEqual((status, json.loads(text)["reason"]), (403, "browser_only"))
        status, answer = self.call(
            "POST",
            "/api/admin/settings/import",
            self.admin_cookie,
            {"reason": "adopt"},
            origin=EVIL,
        )
        self.assertEqual((status, answer), (403, {"error": "cross_origin"}))
        self.assertEqual(self.rows(), [])

        # Import requires a reason.
        status, answer = self.call("POST", "/api/admin/settings/import", self.admin_cookie, {})
        self.assertEqual((status, answer), (400, {"error": "invalid_request"}))
        self.assertEqual(self.rows(), [])

        status, imported = self.call(
            "POST",
            "/api/admin/settings/import",
            self.admin_cookie,
            {"reason": "  adopt deployment  "},
        )
        self.assertEqual(status, 200, imported)
        self.assertTrue(imported["changed"])
        self.assertEqual(
            (imported["scope"], imported["section"], imported["version"]),
            ("deployment", "console", 1),
        )
        section = self.console_section(imported)
        self.assertEqual(section["owner"], "database")
        self.assertEqual(section["stored"]["version"], 1)
        self.assertEqual(section["stored"]["reason"], "adopt deployment")
        self.assertTrue(section["applied"])
        self.assertTrue(section["valid"])
        self.assertEqual(section["problems"], [])
        address = self.field(section, "console.controller_address")
        self.assertEqual(
            (address["source"], address["value"], address["stored"]),
            ("database", "env.nest.example.ts.net:50051", "env.nest.example.ts.net:50051"),
        )
        self.assertFalse(address["drifted"])

        # Stored values, not env, drive /api/connect immediately after the write.
        status, edited = self.call(
            "POST",
            "/api/admin/settings/console",
            self.admin_cookie,
            {
                "document": {
                    "controller_address": "stored.example.ts.net:50051",
                    "controller_tls": False,
                    "hosted_profile": "off",
                    "install_ref": "main",
                },
                "expected_version": 1,
                "reason": "move to private network",
            },
        )
        self.assertEqual(status, 200, edited)
        self.assertEqual(edited["version"], 2)
        section = self.console_section(edited)
        self.assertEqual(section["stored"]["version"], 2)
        self.assertEqual(section["stored"]["reason"], "move to private network")
        self.assertEqual(section["stored"]["actor"], str(self.admin_id))
        self.assertEqual(
            (
                self.field(section, "console.controller_address")["value"],
                self.field(section, "console.controller_address")["drifted"],
            ),
            ("stored.example.ts.net:50051", True),
        )
        status, connect = self.connect()
        self.assertEqual(status, 200, connect)
        self.assertEqual(connect["profiles"][0]["id"], "private")
        self.assertIn(
            ["NEST_CONTROLLER_ADDRESS", "stored.example.ts.net:50051"],
            connect["profiles"][0]["settings"],
        )
        self.assertEqual(
            [
                pair
                for pair in connect["profiles"][0]["settings"]
                if pair[0] == "NEST_CONTROLLER_TLS"
            ],
            [["NEST_CONTROLLER_TLS", "false"]],
        )

        # An empty document makes the section default-owned: env is ignored and drift
        # is warned about, never used as a fallback.
        with self.assertLogs("nest.settings", "WARNING") as logs:
            status, cleared = self.call(
                "POST",
                "/api/admin/settings/console",
                self.admin_cookie,
                {"document": {}, "expected_version": 2},
            )
        self.assertEqual(status, 200, cleared)
        self.assertEqual(cleared["version"], 3)
        self.assertIn("database owns console (v3)", "\n".join(logs.output))
        self.assertIn("console.controller_address", "\n".join(logs.output))
        self.assertNotIn("env.nest.example.ts.net", "\n".join(logs.output))
        section = self.console_section(cleared)
        for key in (
            "console.controller_address",
            "console.controller_tls",
            "console.hosted_profile",
            "console.install_ref",
        ):
            field = self.field(section, key)
            self.assertEqual(
                (field["source"], field["value"], field["stored"]), ("default", None, None)
            )
            self.assertTrue(field["drifted"])
        status, connect = self.connect()
        self.assertEqual(status, 200, connect)
        self.assertEqual(connect["profiles"], [])
        self.assertEqual(connect["missing_profile"]["reason"], "unpublished")

        # Validation errors are value-free and audited; stale writes conflict.
        status, answer = self.call(
            "POST",
            "/api/admin/settings/console",
            self.admin_cookie,
            {"document": {"install_ref": "v999.0.0"}, "expected_version": 3},
        )
        self.assertEqual(status, 400, answer)
        self.assertEqual(answer["error"], "invalid_settings")
        self.assertTrue(any("console.install_ref" in p for p in answer["problems"]))
        self.assertNotIn("v999.0.0", json.dumps(answer))
        status, answer = self.call(
            "POST",
            "/api/admin/settings/console",
            self.admin_cookie,
            {"document": {}, "expected_version": 2},
        )
        self.assertEqual(
            (status, answer["error"], answer["current_version"]),
            (409, "version_conflict", 3),
        )
        status, answer = self.call("POST", "/api/admin/settings/console", self.admin_cookie, {})
        self.assertEqual((status, answer), (400, {"error": "invalid_request"}))
        status, answer = self.call(
            "POST",
            "/api/admin/settings/import",
            self.admin_cookie,
            {"reason": "again"},
        )
        self.assertEqual(
            (status, answer["error"], answer["current_version"]),
            (409, "version_conflict", 3),
        )
        self.assertEqual(len(self.rows()), 3)

        imported_event = self.audit_event("settings.imported")
        self.assertEqual(imported_event["note"], "adopt deployment")
        self.assertEqual(imported_event["details"]["version"], 1)
        changed = self.audit_events("settings.changed")
        self.assertEqual([e["details"]["version"] for e in changed], [3, 2])
        self.assertEqual(
            changed[0]["details"].get("old_controller_address"),
            "stored.example.ts.net:50051",
        )
        denied = self.audit_events("admin.settings.update")
        self.assertIn("version_conflict", {e["reason"] for e in denied})

    def test_invalid_stored_version_fails_closed_and_can_be_repaired(self):
        # Store a valid version first, then an invalid one directly, as a manual edit
        # would; the monitor reloads it.
        with connect(self.url) as conn:
            conn.execute(
                "INSERT INTO config_versions (scope, section, version, schema_version, document, "
                "actor) VALUES ('deployment', 'console', 1, 1, %s, 'tests')",
                (
                    json.dumps(
                        {
                            "controller_address": "stored.example.ts.net:50051",
                            "controller_tls": True,
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO config_versions (scope, section, version, schema_version, document, "
                "actor) VALUES ('deployment', 'console', 2, 1, %s, 'tests')",
                (json.dumps({"install_ref": "v999.0.0"}),),
            )
        with self.assertLogs("nest.settings", "ERROR"):
            self.monitor.refresh()

        status, connect_body = self.connect()
        self.assertEqual(status, 503, connect_body)
        self.assertEqual(connect_body["error"], "config_invalid")
        self.assertEqual(connect_body["section"], "console")
        self.assertTrue(any("console.install_ref" in p for p in connect_body["problems"]))
        self.assertNotIn("v999.0.0", json.dumps(connect_body))
        self.assertNotIn("stored.example.ts.net", json.dumps(connect_body))
        self.assertNotIn("profiles", connect_body)
        self.assertNotIn("install", connect_body)

        status, view = self.settings()
        self.assertEqual(status, 200)
        section = self.console_section(view)
        self.assertEqual(section["stored"]["version"], 2)
        self.assertTrue(section["applied"])
        self.assertFalse(section["valid"])
        self.assertTrue(any("console.install_ref" in p for p in section["problems"]))
        self.assertNotIn("v999.0.0", json.dumps(section))
        for field in section["fields"]:
            self.assertEqual(
                (field["source"], field["value"], field["stored"]), ("database", None, None)
            )

        # A stale expected version still conflicts; a new valid version repairs it.
        status, answer = self.call(
            "POST",
            "/api/admin/settings/console",
            self.admin_cookie,
            {"document": {}, "expected_version": 1},
        )
        self.assertEqual(
            (status, answer["error"], answer["current_version"]),
            (409, "version_conflict", 2),
        )
        status, repaired = self.call(
            "POST",
            "/api/admin/settings/console",
            self.admin_cookie,
            {
                "document": {
                    "controller_address": "repaired.example.ts.net:50051",
                    "controller_tls": True,
                    "install_ref": "main",
                },
                "expected_version": 2,
                "reason": "repair",
            },
        )
        self.assertEqual(status, 200, repaired)
        self.assertEqual(repaired["version"], 3)
        self.assertTrue(self.console_section(repaired)["valid"])
        status, connect_body = self.connect()
        self.assertEqual(status, 200, connect_body)
        self.assertEqual(connect_body["profiles"][0]["id"], "direct-tls")
        self.assertIn(
            ["NEST_CONTROLLER_ADDRESS", "repaired.example.ts.net:50051"],
            connect_body["profiles"][0]["settings"],
        )
        status, answer = self.call(
            "POST",
            "/api/admin/settings/console",
            self.admin_cookie,
            {"document": {}, "expected_version": 2},
        )
        self.assertEqual((status, answer["current_version"]), (409, 3))

    def test_cross_origin_settings_writes_are_audited_without_request_values(self):
        canary = "cross-origin-request-value-7f3a"
        for path, body, event in (
            (
                "/api/admin/settings/import",
                {"reason": canary},
                "admin.settings.import",
            ),
            (
                "/api/admin/settings/console",
                {
                    "document": {"install_ref": "main"},
                    "expected_version": 1,
                    "reason": canary,
                },
                "admin.settings.update",
            ),
        ):
            for origin in (EVIL, None):
                with self.subTest(path=path, origin=origin):
                    status, answer = self.call("POST", path, self.admin_cookie, body, origin=origin)
                    self.assertEqual((status, answer), (403, {"error": "cross_origin"}))
                    self.assertEqual(self.rows(), [])
                    events = self.audit_events(event)
                    self.assertTrue(events, event)
                    latest = events[0]
                    self.assertEqual(latest["outcome"], "denied")
                    self.assertEqual(latest["reason"], "cross_origin")
                    self.assertEqual(latest["actor_user_id"], self.admin_id)
                    self.assertIsNotNone(latest["session_id"])
                    self.assertEqual(latest["details"].get("session_kind"), "browser")
                    self.assertEqual(latest["details"].get("scope"), "deployment")
                    self.assertEqual(latest["details"].get("section"), "console")
                    serialized = json.dumps(latest, default=str)
                    self.assertNotIn(canary, serialized)
                    self.assertNotIn("install_ref", serialized)

    def test_connect_is_unavailable_until_the_first_stored_read_succeeds(self):
        stored_address = "stored-before-read.example.ts.net:50051"
        with connect(self.url) as conn:
            conn.execute(
                "INSERT INTO config_versions (scope, section, version, schema_version, document, "
                "actor) VALUES ('deployment', 'console', 1, 1, %s, 'tests')",
                (
                    json.dumps(
                        {
                            "controller_address": stored_address,
                            "controller_tls": True,
                            "hosted_profile": "off",
                            "install_ref": "main",
                        }
                    ),
                ),
            )
        monitor = SettingsMonitor(
            config_file.resolve(signed_in(origin=self.base, **self.console_env)),
            self.db,
            interval=3600,
            check_interval=3600,
        )
        self.addCleanup(monitor.stop)

        class FailingOnceStore(ConfigVersionStore):
            def __init__(self, database: Database):
                super().__init__(database)
                self.fail = True

            def current(self):
                if self.fail:
                    self.fail = False
                    raise DatabaseError("Cannot read the stored settings: down")
                return super().current()

        monitor.store = FailingOnceStore(self.db)
        with self.assertLogs("nest.settings", "WARNING"):
            monitor.start()
        self.assertTrue(monitor.unavailable)
        server = self.http.server
        assert server is not None
        server.runtime_settings = monitor

        connect_config, problems = server.effective_connect()
        self.assertIsNone(connect_config)
        self.assertTrue(problems)
        status, answer = self.connect()
        self.assertEqual(status, 503, answer)
        self.assertEqual(answer["error"], "config_unavailable")
        self.assertEqual(answer["section"], "console")
        self.assertNotIn("profiles", answer)
        self.assertNotIn("install", answer)
        self.assertNotIn(self.console_env["NEST_CONSOLE_CONTROLLER_ADDRESS"], json.dumps(answer))

        # Recovery happens on a refresh before any periodic poll (3600 seconds).
        monitor.refresh()
        self.assertFalse(monitor.unavailable)
        status, answer = self.connect()
        self.assertEqual(status, 200, answer)
        profile = next(p for p in answer["profiles"] if p["id"] == "direct-tls")
        self.assertIn(["NEST_CONTROLLER_ADDRESS", stored_address], profile["settings"])
        self.assertNotIn(
            self.console_env["NEST_CONSOLE_CONTROLLER_ADDRESS"], json.dumps(profile["settings"])
        )

    def rows(self):
        with self.conn.cursor() as cursor:
            return cursor.execute(
                "SELECT version, schema_version, document, actor, reason FROM config_versions "
                "WHERE scope = 'deployment' AND section = 'console' ORDER BY version"
            ).fetchall()

    def audit_events(self, event):
        with self.conn.cursor() as cursor:
            rows = cursor.execute(
                "SELECT event, outcome, actor_user_id, session_id, resource_type, resource_id, "
                "reason, note, details FROM security_audit_events WHERE event = %s ORDER BY id DESC",
                (event,),
            ).fetchall()
        keys = (
            "event",
            "outcome",
            "actor_user_id",
            "session_id",
            "resource_type",
            "resource_id",
            "reason",
            "note",
            "details",
        )
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def audit_event(self, event):
        rows = self.audit_events(event)
        self.assertTrue(rows)
        return rows[0]

    def test_non_admin_cannot_read_the_settings_view(self):
        status, answer = self.call("GET", "/api/admin/settings", self.plain_cookie)
        self.assertEqual(
            (status, answer),
            (403, {"error": "forbidden", "reason": "platform_admin_required"}),
        )


class HotReloadTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.url = self.migrated_database()
        self.db = Database(
            load_database_config(
                {"NEST_DATABASE_URL": self.url, "NEST_DATABASE_POOL_MAX_SIZE": "4"}
            )
        )
        self.db.open()
        self.addCleanup(self.db.close)

    def insert(self, document, version):
        with connect(self.url) as conn:
            conn.execute(
                "INSERT INTO config_versions (scope, section, version, schema_version, document, "
                "actor) VALUES ('deployment', 'console', %s, 1, %s, 'tests')",
                (version, json.dumps(document)),
            )

    def wait_for(self, predicate, message, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail(message)

    def listening(self):
        with connect(self.url) as conn:
            row = conn.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                "AND state = 'idle' AND query ILIKE '%LISTEN nest_config_changed%'"
            ).fetchone()
        return bool(row and row[0])

    def test_listening_ignores_its_own_query_and_unfinished_listens(self):
        self.assertFalse(self.listening())
        with connect(self.url) as conn:
            conn.execute("BEGIN")
            conn.execute("LISTEN nest_config_changed")
            self.assertFalse(self.listening())
            conn.execute("COMMIT")
            conn.execute("LISTEN nest_config_changed")
            self.wait_for(self.listening, "the finished LISTEN was not seen")

    def test_a_replica_applies_a_change_notified_by_postgresql_without_restart(self):
        env = signed_in(
            NEST_CONSOLE_CONTROLLER_ADDRESS="env.example.ts.net:50051",
            NEST_CONSOLE_CONTROLLER_TLS="true",
        )
        monitor = SettingsMonitor(
            config_file.resolve(env),
            self.db,
            interval=3600,
            check_interval=3600,
        )
        monitor.start()
        self.addCleanup(monitor.stop)
        self.wait_for(self.listening, "the settings listener did not subscribe")
        redirect = env["NEST_GOOGLE_REDIRECT_URL"]

        self.insert(
            {
                "controller_address": "notified.example.ts.net:50051",
                "controller_tls": True,
            },
            1,
        )
        self.wait_for(
            lambda: (s := monitor.states["console"].stored) is not None and s.version == 1,
            "monitor did not reload version 1 on notification",
        )
        connect_config, problems = monitor.effective_console(redirect)
        self.assertEqual(problems, [])
        assert connect_config is not None
        self.assertEqual(
            (connect_config.controller_address, connect_config.controller_tls),
            ("notified.example.ts.net:50051", True),
        )

        # An invalid version is applied as invalid (fail closed), never as version 1.
        self.insert({"install_ref": "v999.0.0"}, 2)
        self.wait_for(
            lambda: (s := monitor.states["console"].stored) is not None and s.version == 2,
            "monitor did not reload version 2 on notification",
        )
        connect_config, problems = monitor.effective_console(redirect)
        self.assertIsNone(connect_config)
        self.assertTrue(any("console.install_ref" in p for p in problems))
        self.assertNotIn("v999.0.0", " ".join(problems))

        # A later valid version recovers.
        self.insert({}, 3)
        self.wait_for(
            lambda: (s := monitor.states["console"].stored) is not None and s.version == 3,
            "monitor did not reload version 3 on notification",
        )
        connect_config, problems = monitor.effective_console(redirect)
        self.assertEqual(problems, [])
        assert connect_config is not None
        self.assertIsNone(connect_config.controller_address)

    def test_a_missed_notification_converges_on_the_periodic_check(self):
        store = FakeStore([stored("console", {}, version=1)])
        monitor = SettingsMonitor(
            config_file.resolve(signed_in()), check_interval=0.05, interval=3600
        )
        monitor.store = cast(Any, store)
        monitor.start()
        self.addCleanup(monitor.stop)
        initial = monitor.states["console"].stored
        assert initial is not None
        self.assertEqual(initial.version, 1)
        store.rows = [stored("console", {"install_ref": "main"}, version=2)]
        self.wait_for(
            lambda: (s := monitor.states["console"].stored) is not None and s.version == 2,
            "monitor did not reload on its periodic check",
        )


if __name__ == "__main__":
    unittest.main()
