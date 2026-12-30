"""Managing platform administrators in the Console, in Chromium (#137).

A platform admin finds a person by name, sees their service role, grants and
removes `platform_admin` with a confirmation and a reason, and sees the result
and its audit evidence. Cancellation, a missing reason, a refused change (the
person disabled meanwhile, the admin's own role removed meanwhile), one's own
page and a disabled person's page are exercised against the real server and
database, not mocked answers. Skipped without Playwright unless
`NEST_TEST_BROWSER_REQUIRED=1`.
"""

import os
import re

from test_console import OPS, _AdminBrowserBase, _evidence


class ConsoleRoleManagementTests(_AdminBrowserBase):
    def setUp(self):
        super().setUp()
        self.bob = self.identities.create_user(
            display_name="Bob Builder", email="bob@example.org"
        ).id

    def roles(self, user_id) -> list[str]:
        return [
            r[0]
            for r in self.conn.execute(
                "SELECT role FROM platform_role_assignments WHERE user_id = %s", (user_id,)
            ).fetchall()
        ]

    def role_events(self, user_id) -> list[tuple]:
        return self.conn.execute(
            "SELECT event, actor_user_id, actor_operator, reason FROM platform_audit_events "
            "WHERE target_user_id = %s ORDER BY id",
            (user_id,),
        ).fetchall()

    def open_person(self, search: str, name: str):
        """Finds a person in Users by searching, as an admin would: no ID is typed."""
        self.nav.get_by_role("link", name="Users").click()
        self.page.get_by_role("heading", name="Users", level=1).wait_for()
        self.page.get_by_label("Find a person").fill(search)
        found = self.page.get_by_role("table", name=f"Users matching {search}")
        found.get_by_role("link", name=name).click()
        self.page.get_by_role("heading", name=name, level=1).wait_for()

    def service_role(self) -> str:
        return self.page.get_by_test_id("service-role").inner_text().strip()

    def history(self) -> list[str]:
        table = self.page.get_by_role("table", name="Service role history")
        return [r.inner_text() for r in table.locator("[data-keyrow]").all()]

    def test_admin_grants_and_removes_another_admin_with_confirmation(self):
        me = self.admin_signs_in()
        self.open_person("builder", "Bob Builder")
        self.assertEqual(self.service_role(), "None (a regular user)")
        self.page.get_by_text("No service role changes recorded").wait_for()

        # Cancelling changes nothing.
        self.page.get_by_role("button", name="Make administrator").click()
        text = self.dismiss()
        self.assertIn("Make platform administrator?", text)
        self.assertIn("What it doesn’t change", text)
        self.assertIn("Compute access", text)
        self.assertIn("Their Projects and their role in each", text)
        self.assertEqual(self.roles(self.bob), [])

        # A reason is required: the dialog stays open and nothing is posted.
        self.page.get_by_role("button", name="Make administrator").click()
        dialog = self.dialog()
        reason = dialog.get_by_label("Reason", exact=True)
        self.assertEqual(reason.input_value(), "")
        posted = len(self.posted)
        dialog.get_by_role("button", name="Make administrator", exact=True).click()
        dialog.get_by_text("Say why: the reason goes into the security audit log.").wait_for()
        self.assertEqual(len(self.posted), posted)
        self.assertEqual(self.roles(self.bob), [])

        reason.fill("second on-call administrator")
        dialog.get_by_role("button", name="Make administrator", exact=True).click()
        dialog.wait_for(state="detached")
        self.note("Bob Builder is now a platform administrator.")
        self.page.get_by_test_id("service-role").get_by_text("Platform administrator").wait_for()
        self.assertEqual(self.roles(self.bob), ["platform_admin"])
        self.assertEqual(
            self.role_events(self.bob),
            [("platform_role_granted", me, None, "second on-call administrator")],
        )
        [row] = self.history()
        self.assertIn("Made platform administrator", row)
        self.assertIn("second on-call administrator", row)
        self.assertIn("Test Researcher", row)
        self.page.get_by_role("button", name="Remove administrator").wait_for()
        self.assertEqual(self.page.get_by_role("button", name="Make administrator").count(), 0)
        self.page.screenshot(
            path=os.path.join(_evidence(), "console-roles-granted.png"), full_page=True
        )

        # The directory shows it too.
        self.nav.get_by_role("link", name="Users").click()
        self.page.get_by_label("Find a person").fill("builder")
        row = (
            self.page.get_by_role("table", name="Users matching builder")
            .get_by_role("row")
            .filter(has=self.page.get_by_role("link", name="Bob Builder"))
        )
        row.get_by_text("Platform admin").wait_for()
        row.get_by_role("link", name="Bob Builder").click()
        self.page.get_by_role("heading", name="Bob Builder", level=1).wait_for()

        # Remove it again.
        self.page.get_by_role("button", name="Remove administrator").click()
        dialog = self.dialog()
        self.assertIn("They stay signed in.", dialog.inner_text())
        dialog.get_by_label("Reason", exact=True).fill("rotation ended")
        dialog.get_by_role("button", name="Remove administrator", exact=True).click()
        dialog.wait_for(state="detached")
        self.note("Bob Builder is no longer a platform administrator.")
        self.page.get_by_test_id("service-role").get_by_text("None (a regular user)").wait_for()
        self.assertEqual(self.roles(self.bob), [])
        self.assertEqual(
            [e[0] for e in self.role_events(self.bob)],
            ["platform_role_granted", "platform_role_revoked"],
        )
        self.assertEqual(self.role_events(self.bob)[-1][1:], (me, None, "rotation ended"))
        self.assertEqual(len(self.history()), 2)
        # Recent activity reads the security audit log, which names the change too.
        activity = self.page.get_by_role("table", name="Recent activity")
        activity.get_by_text("Platform administrator role removed").wait_for()
        # No Project role or compute was touched.
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM project_memberships WHERE user_id = %s", (self.bob,)
            ).fetchone(),
            (0,),
        )
        self.assert_clean()

    def test_refused_changes_show_why_and_change_nothing(self):
        me = self.admin_signs_in()
        self.open_person("builder", "Bob Builder")
        # Bob is disabled while the dialog is open: the server refuses, the dialog says why.
        self.page.get_by_role("button", name="Make administrator").click()
        dialog = self.dialog()
        self.page.wait_for_load_state("networkidle")
        self.identities.set_user_status(self.bob, "disabled")
        dialog.get_by_label("Reason", exact=True).fill("cover")
        dialog.get_by_role("button", name="Make administrator", exact=True).click()
        dialog.get_by_text(
            "This person is disabled or deleted. Only active users can become platform administrators."
        ).wait_for()
        self.dismiss()
        self.assertEqual(self.roles(self.bob), [])
        # Read again, the page no longer offers it.
        self.page.reload()
        self.page.get_by_role("heading", name="Bob Builder", level=1).wait_for()
        self.page.get_by_text("Disabled users can’t be made platform administrators.").wait_for()
        self.assertEqual(self.page.get_by_role("button", name="Make administrator").count(), 0)

        # One's own page offers no change, and the server refuses one sent around the Console.
        self.open_person("researcher", "Test Researcher")
        self.page.get_by_test_id("service-role-note").get_by_text("This is you.").wait_for()
        self.assertEqual(
            self.page.get_by_role("button", name=re.compile("administrator$")).count(), 0
        )
        answer = self.page.evaluate(
            """async (id) => {
                const r = await fetch(`/api/admin/users/${id}/platform-admin/revoke`, {
                    method: 'POST', credentials: 'same-origin',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({reason: 'bypass'})});
                return [r.status, await r.json()];
            }""",
            str(me),
        )
        self.assertEqual(answer, [403, {"error": "forbidden", "reason": "self_role_change"}])
        self.assertEqual(self.roles(me), ["platform_admin"])
        self.assert_clean()

    def test_an_admin_whose_role_is_removed_meanwhile_is_refused(self):
        me = self.admin_signs_in()
        carol = self.identities.create_user(
            display_name="Carol Admin", email="carol@example.org"
        ).id
        self.identities.grant_platform_role(carol, **OPS)
        self.open_person("builder", "Bob Builder")
        self.page.get_by_role("button", name="Make administrator").click()
        dialog = self.dialog()
        dialog.get_by_label("Reason", exact=True).fill("late change")
        grant = f"/api/admin/users/{self.bob}/platform-admin/grant"
        revoked: list[str] = []

        def revoke_when_posted(route):
            if route.request.method == "POST":
                # Another administrator removes this admin's role as the dialog posts its
                # change, before the server sees it, so the server refuses the change.
                self.identities.revoke_platform_role(
                    me, revoked_by_user_id=carol, reason="rotation"
                )
                revoked.append(route.request.url)
            route.continue_()

        self.page.route(f"**{grant}", revoke_when_posted)
        with self.page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith(grant)
        ) as response:
            dialog.get_by_role("button", name="Make administrator", exact=True).click()
        self.page.unroute(f"**{grant}")
        self.assertEqual(len(revoked), 1)
        self.assertEqual(response.value.status, 403)
        self.assertEqual(
            response.value.json(), {"error": "forbidden", "reason": "platform_admin_required"}
        )
        self.page.get_by_role("heading", name="Administration not available", level=1).wait_for()
        self.assertEqual(self.nav.get_by_role("link", name="Users").count(), 0)
        self.assertEqual(self.roles(self.bob), [])
        self.assert_clean()

    def test_mobile_layout(self):
        self.admin_signs_in()
        self.identities.grant_platform_role(self.bob, **OPS)
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.goto(f"{self.base}/console#/admin/users/{self.bob}")
        self.page.get_by_role("heading", name="Bob Builder", level=1).wait_for()
        self.page.get_by_role("button", name="Remove administrator").click()
        dialog = self.dialog()
        # After its opening animation, so the evidence shows the dialog as people see it.
        self.page.evaluate(
            "Promise.all(document.getAnimations().map((a) => a.finished.catch(() => null)))"
        )
        dialog.get_by_text("What it doesn’t change").wait_for()
        self.page.screenshot(path=os.path.join(_evidence(), "console-roles-mobile-dialog.png"))
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 390, "no sideways scroll"
        )
        self.dismiss()
        self.page.screenshot(
            path=os.path.join(_evidence(), "console-roles-mobile.png"), full_page=True
        )
        self.assertEqual(self.roles(self.bob), ["platform_admin"])
        self.assert_clean()
