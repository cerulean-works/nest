"""Deleting a user from the Console, in Chromium (#139).

A platform admin finds a person by name, reviews what deleting them affects,
cancels with nothing changed, then confirms with a reason and the person's address.
The person disappears from the directory and the people picker, stays readable in
the Deleted view with their history, and their sessions end. A required Owner, the
admin's own page and the mobile layout are exercised against the real server and
database, not mocked answers. Skipped without Playwright unless
`NEST_TEST_BROWSER_REQUIRED=1`.
"""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from test_console import _AdminBrowserBase, _evidence

from nest.db import InvitationStore, ProjectStore, hash_token


class ConsoleUserDeletionTests(_AdminBrowserBase):
    def setUp(self):
        super().setUp()
        self.bob = self.identities.create_user(
            display_name="Bob Builder", email="bob@example.org"
        ).id
        store = ProjectStore(self.db)
        self.lab = store.create_project(
            "lab", created_by_user_id=self.owner, owner_user_id=self.owner
        ).id
        store.add_member(self.lab, self.bob, "member")
        self.identities.create_session(
            self.bob,
            kind="browser",
            token_hash=hash_token(uuid4().hex),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )

    def status(self, user_id) -> str:
        row = self.conn.execute("SELECT status FROM users WHERE id = %s", (user_id,)).fetchone()
        assert row is not None
        return row[0]

    def live_sessions(self, user_id) -> int:
        row = self.conn.execute(
            "SELECT count(*) FROM user_sessions WHERE user_id = %s AND revoked_at IS NULL",
            (user_id,),
        ).fetchone()
        assert row is not None
        return row[0]

    def open_person(self, search: str, name: str):
        """Finds a person in Users by searching, as an admin would: no ID is typed."""
        self.nav.get_by_role("link", name="Users").click()
        self.page.get_by_role("heading", name="Users", level=1).wait_for()
        self.page.get_by_label("Search people").fill(search)
        found = self.page.get_by_role("table", name=f"Users matching {search}")
        found.get_by_role("link", name=name).click()
        self.page.get_by_role("heading", name=name, level=1).wait_for()

    def open_delete(self):
        self.page.get_by_role("button", name="Delete user…").click()
        dialog = self.dialog()
        dialog.get_by_test_id("delete-impact").wait_for()
        return dialog

    def test_admin_reviews_impact_cancels_then_deletes_with_a_reason(self):
        # An invite link Bob created as the lab's Admin is revoked by the deletion.
        ProjectStore(self.db).set_role(self.lab, self.bob, "admin")
        link = InvitationStore(self.db).create_invite_link(
            self.lab,
            "viewer",
            created_by_user_id=self.bob,
            token_hash=hash_token(uuid4().hex),
            ttl_seconds=3600,
            max_uses=3,
        )
        me = self.admin_signs_in()
        self.open_person("builder", "Bob Builder")

        # The impact first; cancelling changes nothing.
        dialog = self.open_delete()
        text = dialog.inner_text()
        self.assertIn("Delete Bob Builder?", text)
        self.assertIn("1 session to revoke", text)
        self.assertIn("1 project", text)
        self.assertIn("none is in flight now, and none would be cancelled", text)
        self.assertIn("No project is deleted or given a new Owner.", text)
        self.assertIn("live invite links, are revoked (1 invitation)", text)
        self.dismiss()
        self.assertEqual(self.status(self.bob), "active")
        self.assertEqual(self.live_sessions(self.bob), 1)

        # Both the reason and the typed address are needed; nothing is posted before.
        dialog = self.open_delete()
        submit = dialog.get_by_role("button", name="Delete user", exact=True)
        posted = len(self.posted)
        self.assertTrue(submit.is_disabled())
        dialog.get_by_label("Type bob@example.org to confirm").fill("bob@example.com")
        self.assertTrue(submit.is_disabled())
        dialog.get_by_label("Type bob@example.org to confirm").fill("BOB@example.org")
        self.assertTrue(submit.is_enabled())
        submit.click()
        dialog.get_by_text("Say why: the reason is recorded.").wait_for()
        self.assertEqual(len(self.posted), posted)
        dialog.get_by_label("Reason", exact=True).fill("left the lab")
        submit.click()
        dialog.wait_for(state="detached")
        self.note("Bob Builder was deleted.")
        self.page.get_by_test_id("deleted-notice").wait_for()
        self.assertEqual(self.page.get_by_role("button", name="Delete user…").count(), 0)
        self.assertEqual(self.page.get_by_role("button", name="Make administrator").count(), 0)
        self.assertEqual(self.status(self.bob), "deleted")
        self.assertEqual(self.live_sessions(self.bob), 0)
        # History is kept and shown: their Project, and the deletion in the audit log.
        self.page.get_by_role("table", name="Their projects").get_by_text("lab").wait_for()
        self.page.get_by_role("table", name="Recent activity").get_by_text(
            "User deleted"
        ).wait_for()
        row = self.conn.execute(
            "SELECT actor_user_id, note FROM security_audit_events "
            "WHERE event = 'user.deleted' AND target_user_id = %s",
            (self.bob,),
        ).fetchone()
        self.assertEqual(row, (me, "left the lab"))
        revoked = self.conn.execute(
            "SELECT revoked_by_user_id FROM project_invite_links WHERE id = %s", (link.id,)
        ).fetchone()
        self.assertEqual(revoked, (me,))
        self.page.screenshot(
            path=os.path.join(_evidence(), "console-user-deleted.png"), full_page=True
        )

        # Gone from the directory and the people picker; listed in the Deleted view.
        self.nav.get_by_role("link", name="Users").click()
        self.page.get_by_label("Search people").fill("builder")
        self.page.get_by_text("Nobody matches “builder”").wait_for()
        self.page.get_by_role("navigation", name="Views").get_by_role(
            "link", name="Deleted"
        ).click()
        deleted = self.page.get_by_role("table", name="Deleted users matching builder")
        deleted.get_by_role("link", name="Bob Builder").wait_for()
        deleted.get_by_text("Deleted").wait_for()
        self.nav.get_by_role("link", name="All projects").click()
        # The page header's action: since #146 the sidebar has a link of the same name.
        self.header().get_by_role("link", name="New project").click()
        self.page.get_by_role("heading", name="New project", level=1).wait_for()
        self.page.get_by_role("button", name="Owner").click()
        self.page.get_by_placeholder("Search by name or email…").fill("builder")
        self.page.get_by_text("Nobody matching “builder” has signed in to Nest yet.").wait_for()
        self.assert_clean()

    def test_a_required_owner_and_ones_own_page_cannot_be_deleted(self):
        # They are also the only active Admin of a Project whose Owner is disabled,
        # and the only org admin of an Organization.
        absent = self.identities.create_user(display_name="Absent Owner").id
        store = ProjectStore(self.db)
        annex = store.create_project("annex", created_by_user_id=absent, owner_user_id=absent).id
        store.add_member(annex, self.owner, "admin")
        self.identities.set_user_status(absent, "disabled")
        self.identities.create_organization("Physics", created_by_user_id=self.owner)
        me = self.admin_signs_in()
        self.open_person("future", "future owner")
        dialog = self.open_delete()
        blockers = dialog.get_by_test_id("delete-blockers").inner_text()
        self.assertIn("Only its current Owner can transfer it", blockers)
        self.assertIn("Owned: lab", blockers)
        self.assertIn("only active Owner or Admin of a project", blockers)
        self.assertIn("Only Admin of: annex", blockers)
        self.assertIn("only active admin of an organization", blockers)
        self.assertIn("Only org admin of: Physics", blockers)
        self.assertIn("Transfer these roles first, then delete.", blockers)
        self.assertEqual(dialog.get_by_label("Type owner@example.org to confirm").count(), 0)
        self.assertTrue(dialog.get_by_role("button", name="Delete user", exact=True).is_disabled())
        self.dismiss()
        self.assertEqual(self.status(self.owner), "active")

        # One's own page offers no deletion, and the server refuses one sent around it.
        self.open_person("researcher", "Test Researcher")
        self.page.get_by_test_id("delete-note").get_by_text("This is you.").wait_for()
        self.assertEqual(self.page.get_by_role("button", name="Delete user…").count(), 0)
        answer = self.page.evaluate(
            """async (id) => {
                const r = await fetch(`/api/admin/users/${id}/delete`, {
                    method: 'POST', credentials: 'same-origin',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({reason: 'bypass'})});
                return [r.status, await r.json()];
            }""",
            str(me),
        )
        self.assertEqual(answer, [403, {"error": "forbidden", "reason": "self_deletion"}])
        self.assertEqual(self.status(me), "active")
        self.assert_clean()

    def test_mobile_layout(self):
        self.admin_signs_in()
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.goto(f"{self.base}/console#/admin/users/{self.bob}")
        self.page.get_by_role("heading", name="Bob Builder", level=1).wait_for()
        dialog = self.open_delete()
        self.page.evaluate(
            "Promise.all(document.getAnimations().map((a) => a.finished.catch(() => null)))"
        )
        dialog.get_by_text("What is kept").wait_for()
        self.page.screenshot(path=os.path.join(_evidence(), "console-delete-mobile-dialog.png"))
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"), 390, "no sideways scroll"
        )
        self.dismiss()
        self.assertEqual(self.status(self.bob), "active")
        self.assert_clean()
