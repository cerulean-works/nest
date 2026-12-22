"""The Console's *CI access* routes and pages (G02e), over HTTP and in Chromium.

A Project's Owners and Admins request CI access for a GitHub repository; only a
platform administrator approves, rejects or revokes it; approval yields a
workflow with this deployment's values and never a token; revocation applies to
the next request; and the routes keep the listener's same-origin, cookie and
role rules, with no Project ID from the client as authority. The browser tests
are skipped without Playwright unless `NEST_TEST_BROWSER_REQUIRED=1`, like
`test_console`; all need PostgreSQL.
"""

import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta

from test_authz import browser, owned_project
from test_ci_access import AUDIENCE, FakeLookup, body
from test_console import EVIL, OPS, _BrowserBase, _ConsoleBase

from nest.authz.ci_access import CIAccessService, CIAccessSettings
from nest.db import PlatformStore, ServicePrincipalStore


class _CIBase(_ConsoleBase):
    """The listener's CI access service, with GitHub's answers faked and Nano registered."""

    enabled = True

    def setUp(self):
        super().setUp()
        self.platforms = PlatformStore(self.db)
        self.nano = self.platforms.create_platform("nano", "Nano", **OPS)
        self.lookup = FakeLookup()
        self.principals = ServicePrincipalStore(self.db)
        self.ci = CIAccessService(
            self.db,
            self.service,
            settings=CIAccessSettings(AUDIENCE if self.enabled else None, self.enabled),
            lookup=self.lookup,
        )
        assert self.http.server is not None
        self.http.server.ci_access = self.ci


def exchange(principals: ServicePrincipalStore, principal_id) -> bytes:
    """A service session for an approved principal, as the token exchange issues it."""
    policy = principals.policies(principal_id)[0]
    token_hash = hashlib.sha256(secrets.token_bytes(16)).digest()
    principals.exchange(
        principal_id,
        policy.id,
        issuer="https://token.actions.githubusercontent.com",
        jti=secrets.token_hex(8),
        token_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        token_hash=token_hash,
        ttl_seconds=600,
        provenance={"ref": "refs/heads/main", "run_id": "42", "event_name": "push"},
    )
    return token_hash


class CIAccessHTTPTests(_CIBase):
    def setUp(self):
        super().setUp()
        self.pid, self.users = self.team()
        self.platforms.grant_project("nano", self.pid, **OPS)
        self.root = self.user("root")
        self.identities.grant_platform_role(self.root, **OPS)
        self.tokens = {role: self.token(user) for role, user in self.users.items()}
        self.tokens["root"] = self.token(self.root)
        self.path = f"/api/projects/{self.pid}/ci-access"

    def ask(self, role="owner", **change):
        return self.call(
            "POST",
            f"{self.path}/requests",
            self.tokens[role],
            body(platform=str(self.nano.id), **change),
        )

    def count(self, table: str) -> int:
        row = self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()
        assert row is not None
        return row[0]

    def test_only_owners_and_admins_and_only_platform_admins_decide(self):
        # A nonmember learns nothing; Viewers and Members are refused.
        self.assertEqual(
            self.call("GET", self.path, self.tokens["outsider"]), (404, {"error": "not_found"})
        )
        self.assertEqual(self.ask("outsider"), (404, {"error": "not_found"}))
        for role in ("viewer", "member"):
            denied = (403, {"error": "forbidden", "reason": "not_project_admin"})
            self.assertEqual(self.call("GET", self.path, self.tokens[role]), denied, role)
            self.assertEqual(self.ask(role), denied, role)
            self.assertEqual(
                self.call("POST", f"{self.path}/lookup", self.tokens[role], {"repository": "a/b"}),
                denied,
            )
        # Owners and Admins request; a pending request grants nothing.
        status, view = self.call("GET", self.path, self.tokens["admin"])
        self.assertEqual((status, view["enabled"], view["role"]), (200, True, "admin"))
        self.assertEqual(
            sorted(view["capabilities"]), ["project.read", "run.cancel", "run.read", "run.submit"]
        )
        self.assertEqual([p["slug"] for p in view["platforms"]], ["nano"])
        status, made = self.ask("admin")
        self.assertEqual((status, made["status"], made["effective"]), (201, "pending", False))
        self.assertEqual(self.count("service_principals"), 0)
        rid = made["id"]
        # Only a platform administrator approves: Project managers are refused.
        for role in ("owner", "admin", "member"):
            for action in ("approve", "reject", "revoke"):
                self.assertEqual(
                    self.call(
                        "POST", f"/api/admin/ci-access/{rid}/{action}", self.tokens[role],
                        {"reason": "self"},
                    ),
                    (403, {"error": "forbidden", "reason": "platform_admin_required"}),
                )  # fmt: skip
            self.assertEqual(
                self.call("GET", "/api/admin/ci-access", self.tokens[role])[0], 403, role
            )
        # The approver needs a reason, for the audit log.
        self.assertEqual(
            self.call("POST", f"/api/admin/ci-access/{rid}/approve", self.tokens["root"])[0], 400
        )
        status, queue = self.call("GET", "/api/admin/ci-access", self.tokens["root"])
        self.assertEqual([r["id"] for r in queue["requests"]], [rid])
        self.assertEqual(queue["requests"][0]["platform_name"], "Nano")
        self.assertEqual(self.count("service_principals"), 0)

    def test_request_approve_workflow_and_revoke_on_the_next_request(self):
        status, made = self.ask()
        self.assertEqual(status, 201)
        rid = made["id"]
        detail = f"{self.path}/requests/{rid}"
        status, before = self.call("GET", detail, self.tokens["owner"])
        self.assertEqual((status, before["workflow"]), (200, None))

        status, approved = self.call(
            "POST", f"/api/admin/ci-access/{rid}/approve", self.tokens["root"],
            {"reason": "Reviewed the workflow"},
        )  # fmt: skip
        self.assertEqual(
            (status, approved["status"], approved["effective"]), (200, "approved", True)
        )
        principal = approved["service_principal"]["id"]

        status, after = self.call("GET", detail, self.tokens["owner"])
        self.assertEqual(status, 200)
        workflow = after["workflow"]
        self.assertEqual(workflow["path"], ".github/workflows/nest.yml")
        for value in (AUDIENCE, principal, str(self.pid), "id-token: write"):
            self.assertIn(value, workflow["yaml"])
        # Never a token, header or secret: not in the workflow, not anywhere in the answer.
        text = json.dumps(after)
        for word in ("token_hash", "Bearer", "client_secret", "Authorization", "NEST_TOKEN"):
            self.assertNotIn(word, text)
        self.assertNotIn("secrets.", workflow["yaml"])

        token = exchange(self.principals, principal)
        self.assertIsNotNone(self.principals.authenticate(token))
        status, after = self.call("GET", detail, self.tokens["owner"])
        self.assertEqual([e["run_id"] for e in after["exchanges"]], ["42"])
        self.assertNotIn(token.hex(), json.dumps(after))

        # Turned off on this deployment: still approved, but not presented as active.
        self.ci.settings = CIAccessSettings(None, False)
        status, off = self.call("GET", detail, self.tokens["owner"])
        self.assertEqual(
            (off["request"]["effective"], off["request"]["inactive_reason"], off["workflow"]),
            (False, "not_enabled", None),
        )
        self.ci.settings = CIAccessSettings(AUDIENCE, True)
        # A reason that isn't text is a bad request, not a server error.
        self.assertEqual(
            self.call("POST", f"{detail}/revoke", self.tokens["admin"], {"reason": 1}),
            (400, {"error": "invalid_ci_request", "message": "reason must be a string"}),
        )
        status, revoked = self.call(
            "POST", f"{detail}/revoke", self.tokens["admin"], {"reason": "rotating"}
        )
        self.assertEqual((status, revoked["status"], revoked["effective"]), (200, "revoked", False))
        # The very next request with the session it had is refused.
        self.assertIsNone(self.principals.authenticate(token))
        self.assertEqual(
            self.call("POST", f"{detail}/revoke", self.tokens["admin"], {})[1]["error"],
            "request_state",
        )
        events = self.conn.execute(
            "SELECT event, actor_user_id FROM security_audit_events "
            "WHERE event LIKE 'ci_access.%%' AND outcome = 'succeeded' ORDER BY id"
        ).fetchall()
        self.assertEqual(
            events,
            [
                ("ci_access.requested", self.users["owner"]),
                ("ci_access.approved", self.root),
                ("ci_access.revoked", self.users["admin"]),
            ],
        )

    def test_a_forged_or_cross_project_id_finds_nothing(self):
        _, made = self.ask()
        rid = made["id"]
        other, theirs = self.team()
        their = self.token(theirs["owner"])
        # Another Project's Owner, with this Project's request on their own route: not found.
        mine_there = f"/api/projects/{other}/ci-access/requests/{rid}"
        self.assertEqual(self.call("GET", mine_there, their), (404, {"error": "not_found"}))
        for action in ("withdraw", "revoke"):
            self.assertEqual(
                self.call("POST", f"{mine_there}/{action}", their), (404, {"error": "not_found"})
            )
        # On this Project's route they aren't a member at all.
        self.assertEqual(
            self.call("GET", f"{self.path}/requests/{rid}", their), (404, {"error": "not_found"})
        )
        # A Project ID in the body is not authority: the route's Project is the one used.
        status, made = self.call(
            "POST", f"/api/projects/{other}/ci-access/requests", their,
            {**body(capabilities=["project.read"]), "project_id": str(self.pid)},
        )  # fmt: skip
        self.assertEqual((status, made["project_id"]), (201, str(other)))
        # A Platform granted to another Project is refused.
        status, refused = self.call(
            "POST", f"/api/projects/{other}/ci-access/requests", their,
            body(platform=str(self.nano.id)),
        )  # fmt: skip
        self.assertEqual(status, 409, refused)
        self.assertEqual(
            self.conn.execute(
                "SELECT project_id FROM ci_access_requests ORDER BY created_at"
            ).fetchall(),
            [(self.pid,), (other,)],
        )

    def test_cross_site_and_ended_sessions_are_refused(self):
        owner = self.tokens["owner"]
        sent = body(platform=str(self.nano.id))
        for origin in (EVIL, None):
            self.assertEqual(
                self.call("POST", f"{self.path}/requests", owner, sent, origin=origin),
                (403, {"error": "cross_origin"}),
            )
        status, _, _ = self.request(
            "POST",
            f"{self.path}/requests",
            cookie=owner,
            headers={"Origin": self.base, "Content-Type": "text/plain"},
            raw=json.dumps(sent).encode(),
        )
        self.assertEqual(status, 415)
        self.assertEqual(self.count("ci_access_requests"), 0)
        _, made = self.ask()
        self.assertEqual(
            self.call(
                "POST", f"/api/admin/ci-access/{made['id']}/approve", self.tokens["root"],
                {"reason": "x"}, origin=EVIL,
            ),
            (403, {"error": "cross_origin"}),
        )  # fmt: skip
        self.assertEqual(self.count("service_principals"), 0)
        # An ended session is refused at once, reads and changes alike.
        self.identities.revoke_user_sessions(self.users["owner"])
        self.assertEqual(self.call("GET", self.path, owner), (401, {"error": "unauthenticated"}))
        self.assertEqual(self.ask(), (401, {"error": "unauthenticated"}))
        # A CLI token in the cookie is not a browser session.
        cli = self.token(self.users["admin"], kind="cli", scope="projects:read")
        self.assertEqual(self.call("GET", self.path, cli)[0], 401)

    def test_values_are_checked_on_the_server(self):
        cases = {
            "repository": ("example-org", "repository must be owner/name"),
            "ref": ("main", "refs: 'main' is not an exact value Nest accepts"),
            "events": (["pull_request"], None),
        }
        for field, (value, message) in cases.items():
            status, refused = self.ask(**{field: value})
            self.assertEqual((status, refused["error"]), (400, "invalid_ci_request"), field)
            if message:
                self.assertEqual(refused["message"], message)
        status, refused = self.ask(repository=5)
        self.assertEqual((status, refused), (400, {"error": "invalid_request"}))
        # GitHub disagrees with the IDs: refused, never overridden.
        status, refused = self.ask(repository_id="999")
        self.assertEqual((status, refused["error"]), (409, "github_id_mismatch"))
        # Without GitHub, pasted IDs are needed, and the command to find them is given.
        self.lookup.answer = None
        status, refused = self.ask(repository_id="", repository_owner_id="")
        self.assertEqual(
            (status, refused["error"], refused["command"]),
            (409, "github_ids_required", "gh api repos/example-org/pipeline --jq '.id, .owner.id'"),
        )
        self.assertEqual(self.count("ci_access_requests"), 0)


class SessionLimitHTTPTests(_CIBase):
    """Owners and Admins set a principal's `max_active_sessions` (#235)."""

    def setUp(self):
        super().setUp()
        self.pid, self.users = self.team()
        self.tokens = {role: self.token(user) for role, user in self.users.items()}
        self.path = f"/api/projects/{self.pid}/ci-access"
        self.principal = self.principals.create_principal("nest-ci", **OPS)
        self.principals.grant(self.principal.id, self.pid, ["project.read"], **OPS)

    def set_limit(self, value, role="admin", *, principal=None, path=None, **extra):
        return self.call(
            "POST",
            f"{path or self.path}/principals/{principal or self.principal.id}/limits",
            self.tokens[role],
            {"max_active_sessions": value, **extra},
        )

    def limit(self) -> int:
        row = self.conn.execute(
            "SELECT max_active_sessions FROM service_principals WHERE id = %s",
            (self.principal.id,),
        ).fetchone()
        assert row is not None
        return row[0]

    def changes(self) -> list:
        return self.conn.execute(
            "SELECT actor_user_id, actor_operator, note, "
            "details ->> 'old_max_active_sessions', details ->> 'max_active_sessions' "
            "FROM security_audit_events WHERE event = 'service_principal.limits_changed' "
            "ORDER BY id"
        ).fetchall()

    def test_owners_and_admins_read_and_set_it_with_an_audit_record(self):
        status, view = self.call("GET", self.path, self.tokens["owner"])
        self.assertEqual((status, view["session_limit_max"]), (200, 20))
        self.assertEqual(
            view["service_principals"],
            [
                {
                    "id": str(self.principal.id),
                    "name": "nest-ci",
                    "description": None,
                    "repository": None,
                    "max_active_sessions": 4,
                    "shared": False,
                }
            ],
        )
        status, changed = self.set_limit(8, reason="overlapping runs")
        self.assertEqual((status, changed["max_active_sessions"]), (200, 8))
        self.assertEqual(self.set_limit(1, "owner")[0], 200)
        # The same value again is accepted and records nothing.
        self.assertEqual(self.set_limit(1, "owner")[0], 200)
        admin, owner = self.users["admin"], self.users["owner"]
        self.assertEqual(
            self.changes(),
            [
                (admin, f"console:{admin}", "overlapping runs", "4", "8"),
                (owner, f"console:{owner}", None, "8", "1"),
            ],
        )

    def test_nobody_else_can_read_or_set_it(self):
        for role in ("viewer", "member"):
            self.assertEqual(
                self.set_limit(8, role),
                (403, {"error": "forbidden", "reason": "not_project_admin"}),
            )
            # A refused caller learns nothing about the bounds either.
            self.assertEqual(self.set_limit(1000, role)[0], 403)
        self.assertEqual(self.set_limit(8, "outsider"), (404, {"error": "not_found"}))
        self.assertEqual((self.limit(), self.changes()), (4, []))

    def test_only_this_projects_own_principals(self):
        rival = self.user("rival")
        other = owned_project(self.service, rival, "other").id
        self.tokens["theirs"] = self.token(rival)
        not_found = (404, {"error": "not_found"})
        # Another Project's manager, naming this principal under their own Project.
        theirs = f"/api/projects/{other}/ci-access"
        self.assertEqual(self.set_limit(8, "theirs", path=theirs), not_found)
        self.assertEqual(self.set_limit(8, "theirs"), not_found)
        self.assertEqual(self.set_limit(8, principal="nest-ci"), not_found)
        self.assertEqual(self.set_limit(8, principal=other), not_found)
        # A principal the operator also granted another Project is only theirs to change.
        grant = self.principals.grant(self.principal.id, other, ["project.read"], **OPS)
        status, view = self.call("GET", self.path, self.tokens["admin"])
        self.assertTrue(view["service_principals"][0]["shared"])
        status, answer = self.set_limit(8)
        self.assertEqual((status, answer["error"]), (409, "service_principal_rule"))
        self.assertEqual((self.limit(), self.changes()), (4, []))
        self.principals.revoke_grant(grant.id, **OPS)
        self.assertEqual(self.set_limit(8)[0], 200)
        # Revoked: no longer listed, and its limit can't change.
        self.principals.revoke_principal(self.principal.id, **OPS)
        self.assertEqual(self.set_limit(2), not_found)
        self.assertEqual(
            self.call("GET", self.path, self.tokens["admin"])[1]["service_principals"], []
        )

    def test_bounds_are_checked_on_the_server(self):
        for value in (0, 21, 101, -1, "8", 8.0, True, None):
            status, answer = self.set_limit(value)
            self.assertEqual((status, answer["error"]), (400, "invalid_ci_request"), value)
        self.ci.settings = CIAccessSettings(AUDIENCE, True, session_limit_max=6)
        self.assertEqual(self.set_limit(7)[0], 400)
        self.assertEqual(self.set_limit(6)[0], 200)
        # Set higher by the operator: it can stay or come down, never go up.
        self.principals.set_limits(self.principal.id, max_active_sessions=50, **OPS)
        self.assertEqual(self.set_limit(51)[0], 400)
        self.assertEqual(self.set_limit(50)[0], 200)
        self.assertEqual(self.set_limit(30)[0], 200)
        self.assertEqual(self.limit(), 30)


class CIAccessDisabledHTTPTests(_CIBase):
    enabled = False

    def test_nothing_can_become_effective(self):
        pid, users = self.team()
        owner = self.token(users["owner"])
        path = f"/api/projects/{pid}/ci-access"
        status, view = self.call("GET", path, owner)
        self.assertEqual(
            (status, view["enabled"], view["missing"]),
            (200, False, ["workload_exchange", "service_execution"]),
        )
        self.assertEqual(
            self.call("POST", f"{path}/requests", owner, body(capabilities=["project.read"])),
            (
                409,
                {
                    "error": "ci_access_disabled",
                    "missing": ["workload_exchange", "service_execution"],
                },
            ),
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM ci_access_requests").fetchone(), (0,)
        )


class CIAccessBrowserTests(_BrowserBase, _CIBase):
    def manager(self, role: str):
        """Signs in and joins a Project, with Nano granted, in `role`."""
        me = self.sign_in()
        pid, users = self.team()
        self.service.add_member(browser(users["owner"]), pid, me, role)
        self.platforms.grant_project("nano", pid, **OPS)
        return me, pid, users

    def fill_request(self, pid):
        self.go(f"/projects/{pid}/ci-access", "CI access")
        pages = self.nav.get_by_role("group", name="Project pages")
        self.assertEqual(
            pages.get_by_role("link", name="CI access").get_attribute("aria-current"), "page"
        )
        self.page.get_by_role("button", name="Request access").click()
        dialog = self.dialog()
        dialog.get_by_label("Repository", exact=True).fill("example-org/pipeline")
        dialog.get_by_role("button", name="Look up IDs").click()
        dialog.get_by_text("GitHub’s numeric IDs for example-org/pipeline").wait_for()
        self.assertEqual(dialog.get_by_label("Repository ID").input_value(), "100000001")
        self.assertEqual(dialog.get_by_label("Owner ID").input_value(), "200000001")
        dialog.get_by_role("button", name="Request CI access").click()
        self.note("CI access requested.")

    def as_platform_admin(self, me):
        self.identities.grant_platform_role(me, **OPS)
        self.page.reload()
        self.nav.get_by_role("link", name="CI access").last.click()
        self.page.get_by_role("heading", name="CI access", level=1).wait_for()

    def test_request_approve_and_copy_the_workflow_then_revoke(self):
        me, pid, _ = self.manager("admin")
        self.fill_request(pid)
        table = self.page.get_by_role("table", name="CI access requests")
        self.assertIn("Waiting for approval", table.inner_text())
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM service_principals").fetchone(), (0,)
        )

        # The same person is also a platform administrator here: the queue approves.
        self.as_platform_admin(me)
        self.page.get_by_role(
            "button", name="Review and approve CI access for example-org/pipeline"
        ).click()
        dialog = self.dialog()
        self.assertIn("100000001", dialog.inner_text())
        self.assertIn("Nano", dialog.inner_text())
        dialog.get_by_label("Reason", exact=True).fill("Reviewed the workflow file")
        dialog.get_by_role("button", name="Approve", exact=True).click()
        self.note("CI access approved for example-org/pipeline.")
        principal = self.conn.execute("SELECT id FROM service_principals").fetchone()[0]

        self.go(f"/projects/{pid}/ci-access", "CI access")
        self.page.get_by_role("link", name="example-org/pipeline").click()
        self.page.get_by_role("heading", name="example-org/pipeline", level=1).wait_for()
        yaml = self.page.get_by_role("region", name="Workflow").locator("pre").inner_text()
        for value in (AUDIENCE, str(principal), str(pid), "id-token: write"):
            self.assertIn(value, yaml)
        self.page.get_by_role("button", name="Copy: GitHub Actions workflow").wait_for()

        token = exchange(self.principals, principal)
        self.page.reload()
        # The run column's cell exactly: a substring match on "42" also hits the
        # sign-in time whenever it falls in minute 42.
        self.page.get_by_role("table", name="Recent sign-ins").get_by_role(
            "cell", name="42", exact=True
        ).wait_for()

        # A sign-in GitHub's token said less about: not recorded, never a blank cell.
        def unrecorded(route):
            response = route.fetch()
            body = response.json()
            body["exchanges"] = [
                {**e, "run_id": None, "run_attempt": None, "event_name": None}
                for e in body["exchanges"]
            ]
            route.fulfill(response=response, json=body)

        self.page.route("**/ci-access/requests/*", unrecorded)
        self.page.reload()
        sign_ins = self.page.get_by_role("table", name="Recent sign-ins")
        sign_ins.get_by_role("cell", name="—", exact=True).first.wait_for()
        self.assertEqual(sign_ins.get_by_role("cell", name="—", exact=True).count(), 2)
        self.page.unroute("**/ci-access/requests/*")
        self.page.get_by_role("button", name="Revoke", exact=True).click()
        dialog = self.dialog()
        dialog.get_by_label("Reason", exact=True).fill("rotating")
        dialog.get_by_role("button", name="Revoke access").click()
        self.note("CI access revoked.")
        self.assertIsNone(self.principals.authenticate(token))
        self.page.get_by_text("Revoked").first.wait_for()
        self.assert_clean()

    def test_an_admin_raises_the_session_limit(self):
        _, pid, _ = self.manager("admin")
        principal = self.principals.create_principal("nest-ci", **OPS)
        self.principals.grant(principal.id, pid, ["project.read"], **OPS)
        self.go(f"/projects/{pid}/ci-access", "CI access")
        self.page.get_by_role("button", name="Actions for nest-ci").click()
        self.page.get_by_role("menuitem", name="Change session limit").click()
        dialog = self.dialog()
        field = dialog.get_by_label("Sessions at once")
        save = dialog.get_by_role("button", name="Save limit")
        self.assertEqual(field.input_value(), "4")
        field.fill("21")
        self.assertTrue(save.is_disabled())
        field.fill("9")
        save.click()
        self.note("Session limit changed.")
        table = self.page.get_by_role("table", name="Service principals")
        table.get_by_role("cell", name="9", exact=True).wait_for()
        self.assertEqual(
            self.conn.execute("SELECT max_active_sessions FROM service_principals").fetchone(), (9,)
        )
        self.assert_clean()

    def test_a_platform_administrator_rejects(self):
        me, pid, _ = self.manager("admin")
        self.fill_request(pid)
        self.as_platform_admin(me)
        self.page.get_by_role("button", name="Reject CI access for example-org/pipeline").click()
        dialog = self.dialog()
        dialog.get_by_role("button", name="Reject", exact=True).click()
        dialog.get_by_text("Say why").wait_for()
        dialog.get_by_label("Reason", exact=True).fill("wrong repository")
        dialog.get_by_role("button", name="Reject", exact=True).click()
        self.note("Request rejected.")
        self.page.get_by_text("No requests are waiting").wait_for()
        self.assertEqual(
            self.conn.execute("SELECT status, decision_reason FROM ci_access_requests").fetchall(),
            [("rejected", "wrong repository")],
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM service_principals").fetchone(), (0,)
        )
        self.go(f"/projects/{pid}/ci-access", "CI access")
        self.assertIn(
            "Rejected", self.page.get_by_role("table", name="CI access requests").inner_text()
        )
        self.assert_clean()

    def test_members_are_denied_and_cannot_bypass_it(self):
        _, pid, _ = self.manager("member")
        pages = self.nav.get_by_role("group", name="Project pages")
        self.go(f"/projects/{pid}/ci-access", "CI access")
        self.page.get_by_text("Only the Project’s Owner and Admins can see this.").wait_for()
        self.assertEqual(pages.get_by_role("link", name="CI access").count(), 0)
        answer = self.page.evaluate(
            """async ([pid, body]) => {
                const r = await fetch(`/api/projects/${pid}/ci-access/requests`, {
                    method: 'POST', credentials: 'same-origin',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(body)});
                return [r.status, await r.json()];
            }""",
            [str(pid), body(capabilities=["project.read"])],
        )
        self.assertEqual(answer, [403, {"error": "forbidden", "reason": "not_project_admin"}])
        # Not a platform administrator: the queue is not theirs either.
        self.go("/admin/ci-access", "Administration not available")
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM ci_access_requests").fetchone(), (0,)
        )
        self.assert_clean()

    def test_an_ended_session_returns_to_sign_in(self):
        me, pid, _ = self.manager("admin")
        self.go(f"/projects/{pid}/ci-access", "CI access")
        self.page.get_by_role("button", name="Request access").click()
        self.dialog().get_by_label("Repository", exact=True).fill("example-org/pipeline")
        self.identities.revoke_user_sessions(me)
        self.dialog().get_by_role("button", name="Request CI access").click()
        self.page.get_by_role("heading", name="Sign in to Nest").wait_for()
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM ci_access_requests").fetchone(), (0,)
        )
