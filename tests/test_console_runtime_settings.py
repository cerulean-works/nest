"""The Console's *Runtime settings* page (#428 batch 1), in Chromium.

A platform administrator imports the deployment's `console` section into the
database, edits the four `console.*` settings with optimistic concurrency, sees
validation errors and conflicts in a dialog that lets them correct and retry,
sees an invalid stored version as invalid and repairs it, and sees what is
ignored while the database owns the section. A non-admin sees no settings and
cannot bypass the refusal; the page and dialogs read in Traditional Chinese.
Skipped without Playwright unless `NEST_TEST_BROWSER_REQUIRED=1`, like
`test_console`.
"""

from __future__ import annotations

import json
import re
import time
from typing import ClassVar

from fake_oidc import Account
from postgres_fixture import connect
from test_authz import browser
from test_console import OPS, _BrowserBase
from test_console_languages_pages import DATA, TEXT, english
from test_runtime_settings import signed_in

from nest import config_file
from nest.auth.console import LOCALE_COOKIE
from nest.authz import AdminService
from nest.settings_monitor import SettingsMonitor


class _RuntimeSettingsBrowserBase(_BrowserBase):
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

    def sign_in_admin(self) -> str:
        me = self.sign_in()
        self.identities.grant_platform_role(me, **OPS)
        self.page.reload()
        self.page.wait_for_load_state("networkidle")
        return me

    def open_settings(self) -> None:
        self.go("/admin/settings", "Runtime settings")
        self.page.wait_for_load_state("networkidle")

    def table(self):
        return self.page.get_by_role("table", name="Console connection")

    def row(self, key: str) -> list[str]:
        row = self.table().get_by_role("row").filter(has_text=key)
        return [text.strip() for text in row.get_by_role("cell").all_inner_texts()]

    def picked(self, select) -> str | None:
        """The chosen option, opening one select at a time and waiting for it to close."""
        select.click()
        chosen = self.page.locator('[role="option"][aria-selected="true"]:visible')
        chosen.first.wait_for()
        value = chosen.first.get_attribute("data-value")
        self.page.keyboard.press("Escape")
        self.page.locator('[data-slot="select-content"]:visible').wait_for(state="hidden")
        return value

    def connect(self) -> tuple[int, dict]:
        status, body = self.page.evaluate(
            """async () => {
                const response = await fetch('/api/connect');
                return [response.status, await response.json()];
            }"""
        )
        return status, body

    def expire_hint(self) -> None:
        """Keep the session, but put the readable expiry hint in the past."""
        [hint] = [c for c in self.context.cookies() if c["name"] == "nest_access_exp"]
        self.context.clear_cookies(name="nest_access_exp")
        self.context.add_cookies(
            [
                {
                    "name": "nest_access_exp",
                    "value": str(int(hint["value"]) - 3600),
                    "url": self.base,
                }
            ]
        )


class RuntimeSettingsBrowserTests(_RuntimeSettingsBrowserBase):
    def test_import_edit_validation_conflict_and_drift(self):
        me = self.sign_in_admin()
        self.open_settings()
        self.table().wait_for()
        self.assertEqual(
            self.row("console.controller_address"),
            [
                "console.controller_address",
                "env.nest.example.ts.net:50051",
                "Environment",
            ],
        )
        self.assertEqual(
            self.row("console.hosted_profile"),
            ["console.hosted_profile", "off", "Environment"],
        )

        # Importing asks for a reason: it moves the section from env/file to the database.
        import_button = self.page.get_by_role("button", name="Import settings", exact=True)
        import_button.click()
        dialog = self.dialog()
        text = dialog.inner_text()
        self.assertIn("Import the Console connection settings?", text)
        self.assertIn("copies the Console connection values set in the environment or file", text)
        self.assertIn("Built-in defaults aren’t copied.", text)
        self.assertIn("every earlier Controller release refuses to start on this database", text)
        self.assertIn("restoring a backup taken before the import", text)
        self.assertIn("so take a backup first", text)
        dialog.get_by_role("button", name="Import settings", exact=True).click()
        dialog.get_by_text("Say why: the reason goes into the security audit log.").wait_for()
        dialog.get_by_label("Reason", exact=True).fill("Adopt env settings")
        dialog.get_by_role("button", name="Import settings", exact=True).click()
        dialog.wait_for(state="detached")
        self.note("Console connection settings imported as version 1.")
        self.page.get_by_role("columnheader", name="Stored v1").wait_for()
        self.assertEqual(
            self.row("console.controller_address"),
            [
                "console.controller_address",
                "env.nest.example.ts.net:50051",
                "Database",
                "env.nest.example.ts.net:50051",
            ],
        )
        self.assertEqual(
            self.row("console.controller_tls"),
            ["console.controller_tls", "true", "Database", "true"],
        )
        self.assertEqual(import_button.count(), 0)
        edit_button = self.page.get_by_role("button", name="Edit settings", exact=True)
        edit_button.wait_for()

        versions = self.conn.execute(
            "SELECT version, schema_version, document, reason FROM config_versions "
            "WHERE scope = 'deployment' AND section = 'console' ORDER BY version"
        ).fetchall()
        self.assertEqual(
            versions,
            [
                (
                    1,
                    1,
                    {
                        "controller_address": "env.nest.example.ts.net:50051",
                        "controller_tls": True,
                        "hosted_profile": "off",
                        "install_ref": "main",
                    },
                    "Adopt env settings",
                )
            ],
        )
        imported = self.conn.execute(
            "SELECT event, outcome, actor_user_id, resource_id, note, details "
            "FROM security_audit_events WHERE event = 'settings.imported'"
        ).fetchone()
        self.assertEqual(
            imported[:5],
            ("settings.imported", "succeeded", me, "deployment:console", "Adopt env settings"),
        )
        self.assertEqual(imported[5]["version"], 1)
        self.assertEqual(imported[5]["new_controller_address"], "env.nest.example.ts.net:50051")

        # Editing fills the four stored fields; the reason is optional on an edit.
        edit_button.click()
        dialog = self.dialog()
        text = dialog.inner_text()
        self.assertIn("Edit the Console connection settings", text)
        self.assertIn("Version 1 is stored. Saving writes version 2,", text)
        address = dialog.get_by_label("Controller address", exact=True)
        self.assertEqual(address.input_value(), "env.nest.example.ts.net:50051")
        self.assertEqual(self.picked(dialog.get_by_label("Controller TLS", exact=True)), "true")
        self.assertEqual(self.picked(dialog.get_by_label("Hosted profile", exact=True)), "off")
        ref = dialog.get_by_label("Install ref", exact=True)
        self.assertEqual(ref.input_value(), "main")
        address.fill("editor.example.org:50051")
        ref.fill("")
        dialog.get_by_role("button", name="Save settings", exact=True).click()
        dialog.wait_for(state="detached")
        self.note("Console connection settings saved as version 2.")
        self.page.get_by_role("columnheader", name="Stored v2").wait_for()
        self.assertEqual(
            self.row("console.controller_address"),
            [
                "console.controller_address",
                "editor.example.org:50051",
                "Database",
                "editor.example.org:50051",
            ],
        )
        self.assertEqual(
            self.row("console.install_ref"),
            ["console.install_ref", "Not set", "—", "Not set"],
        )
        drift = self.page.get_by_text("Environment or file values differ from stored")
        drift.wait_for()
        self.assertIn("console.controller_address, console.install_ref", drift.inner_text())

        # The stored version is in force on the next request, without a restart.
        status, body = self.connect()
        self.assertEqual(status, 200, body)
        profile = next(p for p in body["profiles"] if p["id"] == "direct-tls")
        self.assertIn(
            ["NEST_CONTROLLER_ADDRESS", "editor.example.org:50051"],
            profile["settings"],
        )
        version_rows = self.conn.execute(
            "SELECT version, document, reason FROM config_versions "
            "WHERE scope = 'deployment' AND section = 'console' ORDER BY version"
        ).fetchall()
        self.assertEqual(
            version_rows[-1],
            (
                2,
                {
                    "controller_address": "editor.example.org:50051",
                    "controller_tls": True,
                    "hosted_profile": "off",
                },
                None,
            ),
        )
        changed = self.conn.execute(
            "SELECT details, note FROM security_audit_events "
            "WHERE event = 'settings.changed' AND details->>'version' = '2'"
        ).fetchone()
        self.assertEqual(changed[1], None)
        self.assertEqual(changed[0]["old_controller_address"], "env.nest.example.ts.net:50051")
        self.assertEqual(changed[0]["new_controller_address"], "editor.example.org:50051")
        self.assertEqual(changed[0]["old_install_ref"], "main")
        self.assertNotIn("new_install_ref", changed[0])

        # The server's validation refusal is shown value-free in the dialog; nothing is written.
        edit_button.click()
        dialog = self.dialog()
        address = dialog.get_by_label("Controller address", exact=True)
        address.fill("bad")
        dialog.get_by_role("button", name="Save settings", exact=True).click()
        refusal = dialog.get_by_text("These settings were refused:")
        refusal.wait_for()
        self.assertIn(
            "console.controller_address must be the Controller's host:port", refusal.inner_text()
        )
        self.assertNotIn("'bad'", refusal.inner_text())
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM config_versions WHERE scope = 'deployment' "
                "AND section = 'console'"
            ).fetchone()[0],
            2,
        )
        denied = self.conn.execute(
            "SELECT reason, outcome FROM security_audit_events "
            "WHERE event = 'admin.settings.update' AND outcome = 'denied' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(denied, ("invalid_settings", "denied"))

        # Another administrator writes version 3 while this dialog still has version 2.
        address.fill("conflict.example.org:50051")
        other = self.user("other admin")
        self.identities.grant_platform_role(other, **OPS)
        AdminService(self.db).update_settings(
            browser(other),
            bootstrap=self.monitor.resolution.environ,
            document={
                "controller_address": "other.example.org:50051",
                "controller_tls": True,
                "hosted_profile": "off",
                "install_ref": "main",
            },
            expected_version=2,
            reason="other admin edit",
        )
        self.monitor.refresh()
        dialog.get_by_role("button", name="Save settings", exact=True).click()
        conflict = dialog.get_by_text(
            "Someone changed these settings after you opened the page; they are now at version 3."
        )
        conflict.wait_for()
        self.assertIn(
            "The page has read the current version: check the values, then try again.",
            conflict.inner_text(),
        )
        self.assertEqual(address.input_value(), "conflict.example.org:50051")
        self.assertIn("Version 3 is stored. Saving writes version 4,", dialog.inner_text())

        # Saving again uses the version the page read after the conflict.
        dialog.get_by_role("button", name="Save settings", exact=True).click()
        dialog.wait_for(state="detached")
        self.note("Console connection settings saved as version 4.")
        self.page.get_by_role("columnheader", name="Stored v4").wait_for()
        self.assertEqual(
            self.row("console.controller_address"),
            [
                "console.controller_address",
                "conflict.example.org:50051",
                "Database",
                "conflict.example.org:50051",
            ],
        )
        self.assertEqual(
            [
                row[0]
                for row in self.conn.execute(
                    "SELECT reason FROM security_audit_events WHERE event = "
                    "'admin.settings.update' AND outcome = 'denied' ORDER BY id"
                ).fetchall()
            ],
            ["invalid_settings", "version_conflict"],
        )
        self.assertEqual(
            [
                tuple(row)
                for row in self.conn.execute(
                    "SELECT details->>'version', actor_user_id, note FROM security_audit_events "
                    "WHERE event = 'settings.changed' ORDER BY id"
                ).fetchall()
            ],
            [("2", me, None), ("3", other, "other admin edit"), ("4", me, None)],
        )
        self.assert_clean()

    def test_invalid_stored_version_is_shown_and_can_be_repaired(self):
        self.sign_in_admin()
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
        self.monitor.refresh()
        self.open_settings()
        notice = self.page.get_by_text("Version 2 doesn’t load:")
        notice.wait_for()
        self.assertIn("console.install_ref", notice.inner_text())
        self.assertIn("names a release newer than this Controller", notice.inner_text())
        main = self.page.locator("#main").inner_text()
        self.assertNotIn("v999.0.0", main)
        self.assertNotIn("stored.example.ts.net", main)
        self.assertNotIn("env.nest.example.ts.net", main)
        self.assertEqual(
            self.row("console.controller_address"),
            ["console.controller_address", "Invalid stored setting", "Database"],
        )
        self.assertEqual(
            self.page.get_by_role("columnheader", name=re.compile("Stored v2")).count(), 0
        )
        status, body = self.connect()
        self.assertEqual((status, body.get("error")), (503, "config_invalid"))
        self.assertEqual(body["section"], "console")
        self.assertNotIn("profiles", body)
        self.assertNotIn("v999.0.0", json.dumps(body))

        # Editing starts empty because no field of the invalid version can be trusted, and
        # shows the same problem; a valid version 3 repairs the section.
        self.page.get_by_role("button", name="Edit settings", exact=True).click()
        dialog = self.dialog()
        text = dialog.inner_text()
        self.assertIn("Version 2 doesn’t load:", text)
        self.assertIn("console.install_ref", text)
        address = dialog.get_by_label("Controller address", exact=True)
        self.assertEqual(address.input_value(), "")
        self.assertEqual(self.picked(dialog.get_by_label("Controller TLS", exact=True)), "unset")
        self.assertEqual(self.picked(dialog.get_by_label("Hosted profile", exact=True)), "unset")
        self.assertEqual(dialog.get_by_label("Install ref", exact=True).input_value(), "")
        address.fill("repaired.example.org:50051")
        self.pick(dialog.get_by_label("Controller TLS", exact=True), "true")
        dialog.get_by_label("Install ref", exact=True).fill("main")
        dialog.get_by_label("Reason", exact=True).fill("repair invalid version")
        dialog.get_by_role("button", name="Save settings", exact=True).click()
        dialog.wait_for(state="detached")
        self.note("Console connection settings saved as version 3.")
        self.page.get_by_role("columnheader", name="Stored v3").wait_for()
        self.assertEqual(self.page.get_by_text("doesn’t load:").count(), 0)
        self.assertEqual(
            self.row("console.controller_address"),
            [
                "console.controller_address",
                "repaired.example.org:50051",
                "Database",
                "repaired.example.org:50051",
            ],
        )
        status, body = self.connect()
        self.assertEqual(status, 200, body)
        profile = next(p for p in body["profiles"] if p["id"] == "direct-tls")
        self.assertIn(
            ["NEST_CONTROLLER_ADDRESS", "repaired.example.org:50051"],
            profile["settings"],
        )
        versions = self.conn.execute(
            "SELECT version, document, reason FROM config_versions "
            "WHERE scope = 'deployment' AND section = 'console' ORDER BY version"
        ).fetchall()
        self.assertEqual([row[0] for row in versions], [1, 2, 3])
        self.assertEqual(
            versions[-1],
            (
                3,
                {
                    "controller_address": "repaired.example.org:50051",
                    "controller_tls": True,
                    "install_ref": "main",
                },
                "repair invalid version",
            ),
        )
        self.assert_clean()

    def test_malformed_settings_answers_show_errors_and_never_success(self):
        self.sign_in_admin()
        # A 200 whose stored version has the wrong type is not rendered as a version.
        malformed = {
            "database": True,
            "sections": [
                {
                    "scope": "deployment",
                    "section": "console",
                    "title": "Console connection",
                    "schema_version": 1,
                    "owner": "bootstrap",
                    "applied": True,
                    "stored": "1",
                    "valid": True,
                    "problems": [],
                    "fields": [],
                }
            ],
            "replicas": [],
        }
        self.page.route(
            "**/api/admin/settings",
            lambda route: route.fulfill(
                status=200, content_type="application/json", json=malformed
            ),
        )
        self.go("/admin/settings", "Runtime settings")
        notice = self.page.get_by_text("Nest sent a settings answer this Console can’t read.")
        notice.wait_for()
        main = self.page.locator("#main").inner_text()
        self.assertIn("Nest sent a settings answer this Console can’t read.", main)
        self.assertNotIn("Stored vundefined", main)
        self.assertEqual(
            self.page.get_by_role("button", name="Edit settings", exact=True).count(), 0
        )
        self.assertEqual(
            self.page.get_by_role("button", name="Import settings", exact=True).count(), 0
        )
        self.page.unroute("**/api/admin/settings")
        self.page.get_by_role("button", name="Try again", exact=True).click()
        self.table().wait_for()
        self.row("console.controller_address")

        # A 200 that isn't JSON after a save shows an error, never success, and reads the
        # current version again before enabling another attempt.
        gets: list[str] = []

        def count_get(route):
            gets.append(route.request.method)
            route.continue_()

        self.page.route("**/api/admin/settings", count_get)
        self.page.route(
            "**/api/admin/settings/import",
            lambda route: route.fulfill(
                status=200, content_type="text/html", body="<html>ok</html>"
            ),
        )
        self.page.get_by_role("button", name="Import settings", exact=True).click()
        dialog = self.dialog()
        dialog.get_by_label("Reason", exact=True).fill("adopt env settings")
        before = len(gets)
        dialog.get_by_role("button", name="Import settings", exact=True).click()
        error = dialog.get_by_text(
            "Nest sent a settings answer this Console can’t read. The page has read the current "
            "version: check the values, then try again."
        )
        error.wait_for()
        self.assertGreater(len(gets), before)
        self.assertEqual(
            self.page.locator("[data-sonner-toaster]").get_by_text("imported as version").count(), 0
        )
        self.assertEqual(self.conn.execute("SELECT count(*) FROM config_versions").fetchone()[0], 0)
        submit = dialog.get_by_role("button", name="Import settings", exact=True)
        self.assertTrue(submit.is_enabled())

        # With the real route back, the retry imports version 1.
        self.page.unroute("**/api/admin/settings/import")
        self.page.unroute("**/api/admin/settings")
        submit.click()
        dialog.wait_for(state="detached")
        self.note("Console connection settings imported as version 1.")
        self.page.get_by_role("columnheader", name="Stored v1").wait_for()
        self.assert_clean()

    def test_settings_read_times_out_and_try_again_recovers(self):
        self.sign_in_admin()
        held = []
        self.page.route("**/api/admin/settings", lambda route: held.append(route))
        # The route load waits for the 10-second client limit before rendering the error.
        self.page.goto(f"{self.base}/console#/admin/settings")
        error = self.page.get_by_text("Nest didn’t answer the settings read in time. Try again.")
        error.wait_for(timeout=15_000)
        self.page.get_by_role("heading", name="Runtime settings", level=1).wait_for()
        self.assertEqual(
            self.page.get_by_role("button", name="Edit settings", exact=True).count(), 0
        )
        self.page.unroute("**/api/admin/settings")
        self.page.get_by_role("button", name="Try again", exact=True).click()
        self.table().wait_for()
        self.row("console.controller_address")
        self.assert_clean()

    def test_a_hung_auth_probe_is_best_effort_and_settings_load_within_ten_seconds(self):
        self.sign_in_admin()
        self.context.clear_cookies(name="nest_access_exp")
        probes: list[str] = []
        held = []

        def session(route):
            if route.request.method != "GET":
                route.continue_()
                return
            probes.append(route.request.method)
            held.append(route)

        self.page.route("**/auth/session", session)
        self.page.get_by_role("navigation", name="Main").get_by_role(
            "link", name="Runtime settings"
        ).click()
        self.table().wait_for(timeout=10_000)
        self.row("console.controller_address")
        self.assertGreaterEqual(len(probes), 1)
        self.page.unroute("**/auth/session")
        self.assert_clean()

    def test_a_hung_auth_refresh_is_not_repeated_by_a_timed_out_caller(self):
        self.sign_in_admin()
        self.expire_hint()
        refreshes: list[str] = []
        held = []

        def refresh(route):
            refreshes.append(route.request.method)
            if len(refreshes) == 1:
                held.append(route)
            else:
                route.continue_()

        self.page.route("**/auth/session/refresh", refresh)
        self.page.get_by_role("navigation", name="Main").get_by_role(
            "link", name="Runtime settings"
        ).click()
        error = self.page.get_by_text("Nest didn’t answer the settings read in time. Try again.")
        error.wait_for(timeout=15_000)
        self.page.wait_for_timeout(1000)
        self.assertEqual(refreshes, ["POST"])
        self.page.unroute("**/auth/session/refresh")
        self.assert_clean()

    def test_a_slow_answer_on_another_page_is_still_shown(self):
        self.sign_in_admin()

        def slow_usage(route):
            time.sleep(10.5)
            route.continue_()

        self.page.route("**/api/usage", slow_usage)
        self.page.goto(f"{self.base}/console#/usage")
        self.page.get_by_role("heading", name="GPU usage", level=1).wait_for(timeout=15_000)
        self.page.get_by_role("group", name="Your GPU-hours").wait_for(timeout=15_000)
        self.page.unroute("**/api/usage")
        self.assert_clean()

    def test_settings_save_times_out_and_reads_the_version_before_retry(self):
        self.sign_in_admin()
        self.open_settings()
        self.table().wait_for()
        gets: list[str] = []

        def count_get(route):
            gets.append(route.request.method)
            route.continue_()

        self.page.route("**/api/admin/settings", count_get)
        held = []
        self.page.route("**/api/admin/settings/import", lambda route: held.append(route))
        self.page.get_by_role("button", name="Import settings", exact=True).click()
        dialog = self.dialog()
        dialog.get_by_label("Reason", exact=True).fill("adopt env settings")
        before = len(gets)
        dialog.get_by_role("button", name="Import settings", exact=True).click()
        error = dialog.get_by_text(
            "Nest didn’t answer the settings save in time. The page has read the current "
            "version: check the values, then try again."
        )
        error.wait_for(timeout=15_000)
        self.assertGreater(len(gets), before)
        self.assertEqual(
            self.page.locator("[data-sonner-toaster]").get_by_text("imported as version").count(), 0
        )
        self.assertEqual(self.conn.execute("SELECT count(*) FROM config_versions").fetchone()[0], 0)
        submit = dialog.get_by_role("button", name="Import settings", exact=True)
        self.assertTrue(submit.is_enabled())

        self.page.unroute("**/api/admin/settings/import")
        self.page.unroute("**/api/admin/settings")
        submit.click()
        dialog.wait_for(state="detached")
        self.note("Console connection settings imported as version 1.")
        self.page.get_by_role("columnheader", name="Stored v1").wait_for()
        self.assert_clean()

    def test_a_non_admin_cannot_see_or_change_settings(self):
        self.sign_in()
        self.go("/admin/settings", "Administration not available")
        self.page.wait_for_load_state("networkidle")
        self.assertEqual(
            self.page.get_by_role("button", name="Import settings", exact=True).count(), 0
        )
        self.assertEqual(self.page.get_by_role("table", name="Console connection").count(), 0)
        for path, body in (
            ("/api/admin/settings", None),
            ("/api/admin/settings/import", {"reason": "sneak"}),
            ("/api/admin/settings/console", {"document": {}, "expected_version": 1}),
        ):
            with self.subTest(path=path):
                answer = self.page.evaluate(
                    """async ([path, body]) => {
                        const response = await fetch(path, body === null ? {} : {
                            method: 'POST', credentials: 'same-origin',
                            headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify(body)});
                        return [response.status, await response.json()];
                    }""",
                    [path, body],
                )
                self.assertEqual(
                    answer, [403, {"error": "forbidden", "reason": "platform_admin_required"}]
                )
        self.assertEqual(self.conn.execute("SELECT count(*) FROM config_versions").fetchone()[0], 0)
        self.assert_clean()


class RuntimeSettingsChineseBrowserTests(_RuntimeSettingsBrowserBase):
    def assert_chinese(self, context: str) -> None:
        self.assertEqual(self.page.evaluate("document.documentElement.lang"), "zh-TW")
        text = self.page.evaluate(TEXT)
        shown = text
        for phrase in DATA:
            shown = re.sub(rf"(?<![A-Za-z]){re.escape(phrase)}(?![A-Za-z])", " ", shown)
        left = english(shown)
        where = [text[max(0, text.find(w) - 30) : text.find(w) + 30] for w in left]
        self.assertEqual(left, [], f"{context} shows English: {where}")

    def test_the_runtime_settings_page_and_dialogs_read_in_chinese(self):
        me = self.sign_in(account=Account(name="平台管理員", email="admin@example.org"))
        self.identities.grant_platform_role(me, **OPS)
        self.context.add_cookies([{"name": LOCALE_COOKIE, "value": "zh-TW", "url": self.base}])
        self.page.goto(f"{self.base}/console#/admin/settings")
        self.page.get_by_role("heading", name="執行環境設定", level=1).wait_for()
        import_button = self.page.get_by_role("button", name="匯入設定", exact=True)
        import_button.wait_for()
        self.page.wait_for_load_state("networkidle")
        self.assert_chinese("page")

        import_button.click()
        dialog = self.dialog()
        dialog.get_by_text("要匯入主控台連線設定嗎？").wait_for()
        text = dialog.inner_text()
        self.assertIn("所有較早版本都會拒絕在此資料庫啟動", text)
        self.assertIn("只能還原匯入前建立的備份", text)
        self.assertIn("請先備份", text)
        self.assert_chinese("import dialog")
        dialog.get_by_label("原因", exact=True).fill("採用環境設定")
        dialog.get_by_role("button", name="匯入設定", exact=True).click()
        dialog.wait_for(state="detached")
        self.note("已將主控台連線設定匯入為版本 1。")
        self.page.get_by_role("columnheader", name="已儲存 v1").wait_for()
        self.assert_chinese("stored page")

        self.page.get_by_role("button", name="編輯設定", exact=True).click()
        dialog = self.dialog()
        dialog.get_by_text("編輯主控台連線設定").wait_for()
        text = dialog.inner_text()
        self.assertIn("Tailnet 名稱", text)
        self.assertIn("：main，", text)
        self.assert_chinese("edit dialog")
        dialog.get_by_role("button", name="取消", exact=True).click()
        dialog.wait_for(state="detached")

        # A stored value that differs from env shows the ignored-values notice in Chinese too.
        AdminService(self.db).update_settings(
            browser(me),
            bootstrap=self.monitor.resolution.environ,
            document={
                "controller_address": "edited.example.org:50051",
                "controller_tls": True,
                "hosted_profile": "off",
                "install_ref": "main",
            },
            expected_version=1,
            reason="更新設定",
        )
        self.monitor.refresh()
        self.page.reload()
        notice = self.page.get_by_text("環境變數或檔案的值與已儲存的值不同")
        notice.wait_for()
        self.assertIn("console.controller_address", notice.inner_text())
        self.assert_chinese("drift page")
        self.assert_clean()
