"""Last sign-in and last activity in the Console, in Chromium (#385).

A platform admin sees each user's last sign-in in Users, sorts by it, and opens a
user to see their sign-ins per identity, when they were last active, their live
sessions (revoked ones left out) and a link to their sign-ins in the audit log. A
Project's Owner sees the date each member was last active on Members; a member of
another Project sees no such column. Against the real server and database, not
mocked answers. Skipped without Playwright unless `NEST_TEST_BROWSER_REQUIRED=1`.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from test_console import _AdminBrowserBase

from nest.db import ProjectStore, hash_token

GOOGLE = "https://accounts.google.com"


class ConsoleUserActivityTests(_AdminBrowserBase):
    def setUp(self):
        super().setUp()
        self.bob = self.identities.create_user(
            display_name="Bob Builder", email="bob@example.org"
        ).id
        self.never = self.identities.create_user(
            display_name="Nora Never", email="nora@example.org"
        ).id
        self.identities.link_identity(self.bob, issuer=GOOGLE, subject="bob-google")
        self.identities.link_identity(self.bob, issuer="https://login.example.org", subject="b2")
        live = self.session(self.bob, "cli")
        gone = self.session(self.bob, "browser")
        self.identities.revoke_session(gone)
        self.live = live

    def session(self, user_id, kind: str):
        return self.identities.create_session(
            user_id,
            kind=kind,
            token_hash=hash_token(uuid4().hex),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scope="projects:read" if kind == "cli" else None,
        ).id

    def users_table(self):
        return self.page.get_by_role("table", name="Users")

    def test_platform_admin_sees_sign_ins_activity_and_live_sessions(self):
        self.admin_signs_in()
        self.nav.get_by_role("link", name="Users").click()
        self.page.get_by_role("heading", name="Users", level=1).wait_for()
        table = self.users_table()
        table.get_by_role("columnheader", name="Last sign-in").wait_for()
        bob = table.get_by_role("row").filter(has_text="Bob Builder")
        nora = table.get_by_role("row").filter(has_text="Nora Never")
        self.assertIn("Never", nora.inner_text())
        self.assertNotIn("Never", bob.inner_text())

        # Latest sign-in first (the admin, who just signed in), never-signed-in last.
        self.page.get_by_role("button", name="Display").click()
        self.page.get_by_role("radiogroup", name="Sort users by").get_by_role(
            "radio", name="Last sign-in"
        ).click()
        rows = table.get_by_role("row").filter(has=self.page.get_by_role("link"))
        # The admin joined last, so they come first only once the sort applies.
        rows.first.filter(has_text=str(self.fake.account.name)).wait_for()
        names = [r.inner_text() for r in rows.all()]
        self.assertIn("Bob Builder", names[1])
        self.assertTrue(all("Never" in n for n in names[2:]), names)

        rows.filter(has_text="Bob Builder").get_by_role("link").first.click()
        self.page.get_by_role("heading", name="Bob Builder", level=1).wait_for()
        self.assertNotEqual(self.page.get_by_test_id("last-sign-in").inner_text(), "Never")
        self.assertNotEqual(self.page.get_by_test_id("last-active").inner_text(), "Never")
        identities = self.page.get_by_role("table", name="Sign-in identities")
        self.assertEqual(identities.get_by_role("row").filter(has_text="https://").count(), 2)
        sessions = self.page.get_by_role("table", name="Active sessions")
        # The revoked Console session is left out; the live CLI one is listed.
        live = sessions.get_by_role("row").filter(has_text="CLI")
        self.assertEqual(live.count(), 1)
        self.assertEqual(sessions.get_by_role("row").filter(has_text="Console").count(), 0)
        shown = identities.inner_text() + sessions.inner_text()
        for secret in ("bob-google", "b2", str(self.live)):
            self.assertNotIn(secret, shown)
        href = self.page.get_by_test_id("sign-in-audit").get_attribute("href") or ""
        self.assertIn("/api/admin/audit?event=session.created", href)
        self.assertIn(f"target_user_id={self.bob}", href)

        # Someone who never signed in.
        self.page.go_back()
        table.get_by_role("row").filter(has_text="Nora Never").get_by_role("link").first.click()
        self.page.get_by_role("heading", name="Nora Never", level=1).wait_for()
        self.assertEqual(self.page.get_by_test_id("last-sign-in").inner_text(), "Never")
        self.page.get_by_text("Never signed in").wait_for()
        self.page.get_by_text("No active sessions").wait_for()
        self.assert_clean()

    def test_project_owner_sees_dates_and_a_member_sees_none(self):
        me = self.sign_in()
        store = ProjectStore(self.db)
        mine = store.create_project("lab", created_by_user_id=me, owner_user_id=me).id
        store.add_member(mine, self.bob, "member")
        store.add_member(mine, self.never, "viewer")
        theirs = store.create_project("theirs", created_by_user_id=self.bob, owner_user_id=self.bob)
        store.add_member(theirs.id, me, "member")
        (seen,) = self.conn.execute(
            "SELECT to_char(max(last_login_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD') "
            "FROM user_identities WHERE user_id = %s",
            (self.bob,),
        ).fetchone()

        self.go(f"/projects/{mine}", "Members")
        table = self.page.get_by_role("table", name="Project members")
        table.get_by_role("columnheader", name="Last active").wait_for()
        expected = self.page.evaluate(
            "d => new Date(d + 'T00:00:00Z').toLocaleDateString(undefined,"
            " {day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC'})",
            seen,
        )
        self.assertIn(
            expected, table.get_by_role("row").filter(has_text="Bob Builder").inner_text()
        )
        self.assertIn("Never", table.get_by_role("row").filter(has_text="Nora Never").inner_text())

        # As a member of Bob's Project: no activity column at all.
        self.go(f"/projects/{theirs.id}", "Members")
        table = self.page.get_by_role("table", name="Project members")
        table.get_by_role("columnheader", name="Role").wait_for()
        self.assertEqual(table.get_by_role("columnheader", name="Last active").count(), 0)
        self.assert_clean()
