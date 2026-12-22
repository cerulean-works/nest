"""The Console's *Limits* pages (F02c), in Chromium.

A Project's Owners and Admins set, change and clear its limits, a stale page's
change is refused and read again rather than lost, a Platform's ceiling bounds
what the page accepts, other roles see the page read-only and cannot bypass it,
and platform administrators set ceilings with a reason. Skipped without
Playwright unless `NEST_TEST_BROWSER_REQUIRED=1`, like `test_console`.
"""

from test_authz import browser
from test_console import OPS, _BrowserBase

from nest.authz import LimitService
from nest.db import PlatformStore


class UsageLimitsBrowserTests(_BrowserBase):
    def setUp(self):
        super().setUp()
        self.platforms = PlatformStore(self.db)
        self.nano = self.platforms.create_platform("nano", "Nano", **OPS)
        self.limits = LimitService(self.db, self.service)

    def stored(self, pid) -> list[tuple]:
        return self.conn.execute(
            "SELECT platform_id, limit_name, value, version FROM project_usage_limits "
            "WHERE project_id = %s ORDER BY limit_name",
            (pid,),
        ).fetchall()

    def table(self, name: str):
        return self.page.get_by_role("table", name=name)

    def row(self, table: str, limit: str) -> list[str]:
        """The cells' text of one limit's row in a scope's table."""
        row = self.table(table).get_by_role("row").filter(has_text=limit)
        return [text.strip() for text in row.get_by_role("cell").all_inner_texts()]

    def test_an_admin_sets_changes_and_clears_and_a_stale_change_is_refused(self):
        me = self.sign_in()
        pid, users = self.team()
        self.service.add_member(browser(users["owner"]), pid, me, "admin")
        self.platforms.grant_project("nano", pid, **OPS)
        self.go(f"/projects/{pid}/limits", "Limits")
        pages = self.nav.get_by_role("group", name="Project pages")
        self.assertEqual(
            pages.get_by_role("link", name="Limits").get_attribute("aria-current"), "page"
        )
        self.page.get_by_text("Nest refuses new work that would go over these limits.").wait_for()
        everywhere = self.table("Limits: All platforms")
        # Nothing is set and no Nest limit applies: no Applies column, every value None.
        self.assertEqual(everywhere.get_by_role("columnheader", name="Applies").count(), 0)
        self.assertEqual(self.row("Limits: All platforms", "GPUs in use")[1], "None")

        self.page.get_by_role("button", name="Set gpus in use on All Platforms").click()
        dialog = self.dialog()
        dialog.get_by_label("GPUs in use", exact=True).fill("4")
        dialog.get_by_role("button", name="Save limit").click()
        self.note("GPUs in use on All Platforms set to 4.")
        self.assertEqual(self.stored(pid), [(None, "gpu_per_project", 4, 1)])

        # The Owner changes it elsewhere while this page still shows version 1.
        self.limits.set_project_limit(
            browser(users["owner"]), pid, None, "gpu_per_project", 6, expected_version=1
        )
        self.page.get_by_role("button", name="Set gpus in use on All Platforms").click()
        dialog = self.dialog()
        dialog.get_by_label("GPUs in use", exact=True).fill("5")
        dialog.get_by_role("button", name="Save limit").click()
        dialog.get_by_text("Someone changed this limit after you opened the page").wait_for()
        self.assertEqual(self.stored(pid), [(None, "gpu_per_project", 6, 2)])
        # The page has read the current version: saving again is a deliberate change.
        dialog.get_by_role("button", name="Save limit").click()
        self.note("GPUs in use on All Platforms set to 5.")
        self.assertEqual(self.stored(pid), [(None, "gpu_per_project", 5, 3)])

        # A Platform's value can't go above its ceiling: the page says so before sending.
        root = self.user("root")
        self.identities.grant_platform_role(root, **OPS)
        self.limits.set_ceiling(
            browser(root), "nano", "gpu_per_request", 2, expected_version=0, reason="fair share"
        )
        self.page.reload()
        self.table("Limits: Nano").wait_for()
        # Columns: limit, Project's limit, applies, Platform ceiling, in use, changed, actions.
        self.assertEqual(
            self.row("Limits: Nano", "GPUs per job")[1:4],
            ["None", "2\nPlatform ceiling", "2"],
        )
        self.page.get_by_role("button", name="Set gpus per job on Nano").click()
        dialog = self.dialog()
        field = dialog.get_by_label("GPUs per job", exact=True)
        field.fill("3")
        dialog.get_by_text("This Platform’s ceiling is 2.").wait_for()
        self.assertTrue(dialog.get_by_role("button", name="Save limit").is_disabled())
        field.fill("1")
        dialog.get_by_role("button", name="Save limit").click()
        self.note("GPUs per job on Nano set to 1.")
        # Below the ceiling, the Project's value applies and the ceiling is still shown.
        self.assertEqual(
            self.row("Limits: Nano", "GPUs per job")[1:4],
            ["1", "1\nThis project", "2"],
        )

        self.page.get_by_role("button", name="Clear gpus in use on All Platforms").click()
        self.confirm("Clear limit")
        self.note("limit on All Platforms was cleared.")
        self.assertEqual(self.stored(pid), [(self.nano.id, "gpu_per_request", 1, 1)])
        events = self.conn.execute(
            "SELECT event, actor_user_id FROM security_audit_events "
            "WHERE event LIKE 'project.limits.%%' AND outcome = 'succeeded' ORDER BY id"
        ).fetchall()
        self.assertEqual(
            [e[0] for e in events],
            ["project.limits.updated"] * 4 + ["project.limits.cleared"],
        )
        self.assertEqual({e[1] for e in events}, {me, users["owner"]})
        self.assert_clean()

    def test_other_roles_read_only_and_cannot_bypass_it(self):
        me = self.sign_in()
        pid, users = self.team()
        self.service.add_member(browser(users["owner"]), pid, me, "member")
        self.limits.set_project_limit(
            browser(users["owner"]), pid, None, "active_per_project", 3, expected_version=0
        )
        self.go(f"/projects/{pid}/limits", "Limits")
        self.page.get_by_text("Only the Project’s Owner and Admins can change them.").wait_for()
        self.assertIn("Jobs in flight", self.table("Limits: All platforms").inner_text())
        for name in ("Set", "Change", "Clear"):
            self.assertEqual(self.page.get_by_role("button", name=name, exact=True).count(), 0)
        # The request the hidden button would send, made from the page itself.
        answer = self.page.evaluate(
            """async (pid) => {
                const r = await fetch(`/api/projects/${pid}/limits`, {
                    method: 'POST', credentials: 'same-origin',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({platform: null, limit: 'active_per_project',
                                          value: 99, expected_version: 1})});
                return [r.status, await r.json()];
            }""",
            str(pid),
        )
        self.assertEqual(answer, [403, {"error": "forbidden", "reason": "not_project_admin"}])
        self.assertEqual(
            self.conn.execute("SELECT value FROM project_usage_limits").fetchall(), [(3,)]
        )
        # Removed from the Project: the page is no longer available.
        self.service.remove_member(browser(users["owner"]), pid, me)
        self.page.reload()
        self.page.get_by_role("heading", name="Project not available", level=1).wait_for()
        self.assert_clean()

    def test_a_platform_administrators_override_is_read_only_for_admins(self):
        me = self.sign_in()
        pid, users = self.team()
        self.service.add_member(browser(users["owner"]), pid, me, "admin")
        self.limits.set_project_limit(
            browser(users["owner"]), pid, None, "active_per_project", 30, expected_version=0
        )
        root = self.user("root")
        self.identities.grant_platform_role(root, **OPS)
        self.limits.override_project_limit(
            browser(root), pid, None, "active_per_project", 3, expected_version=1,
            reason="incident",
        )  # fmt: skip
        self.go(f"/projects/{pid}/limits", "Limits")
        table = "Limits: All platforms"
        self.table(table).wait_for()
        self.assertEqual(self.row(table, "Jobs in flight")[1], "3\nSet by a platform administrator")
        for name in ("Set", "Clear"):
            self.assertEqual(
                self.page.get_by_role(
                    "button", name=f"{name} jobs in flight on All Platforms"
                ).count(),
                0,
            )
        # The Project's other limits stay theirs to change.
        self.assertEqual(
            self.page.get_by_role("button", name="Set gpus in use on All Platforms").count(), 1
        )
        # The request a hidden button would send, made from the page itself.
        answer = self.page.evaluate(
            """async (pid) => {
                const r = await fetch(`/api/projects/${pid}/limits/clear`, {
                    method: 'POST', credentials: 'same-origin',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({platform: null, limit: 'active_per_project',
                                          expected_version: 2})});
                return [r.status, (await r.json()).error];
            }""",
            str(pid),
        )
        self.assertEqual(answer, [409, "locked_by_platform_override"])
        self.assertEqual(
            self.conn.execute("SELECT value, locked FROM project_usage_limits").fetchall(),
            [(3, True)],
        )
        self.assert_clean()

    def test_platform_admins_set_ceilings_with_a_reason(self):
        me = self.sign_in()
        self.go("/admin/limits", "Administration not available")
        self.identities.grant_platform_role(me, **OPS)
        self.page.reload()
        self.nav.get_by_role("link", name="Limits", exact=True).last.click()
        self.page.get_by_role("heading", name="Limits", level=1).wait_for()
        self.page.get_by_role("button", name="Set the ceiling of gpus per job on Nano").click()
        dialog = self.dialog()
        dialog.get_by_label("Ceiling", exact=True).fill("2")
        dialog.get_by_role("button", name="Save ceiling").click()
        dialog.get_by_text("Say why").wait_for()
        dialog.get_by_label("Reason", exact=True).fill("fair share of Nano")
        dialog.get_by_role("button", name="Save ceiling").click()
        self.note("Nano: ceiling of gpus per job set to 2.")
        self.assertEqual(
            self.conn.execute(
                "SELECT limit_name, value FROM platform_limit_ceilings WHERE platform_id = %s",
                (self.nano.id,),
            ).fetchall(),
            [("gpu_per_request", 2)],
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT actor_user_id, note FROM security_audit_events "
                "WHERE event = 'platform.limit_ceiling.updated' AND outcome = 'succeeded'"
            ).fetchall(),
            [(me, "fair share of Nano")],
        )
        self.assert_clean()
