"""Personal API tokens and the Usage API (#457), through the real auth listener.

The same executions as `test_console_usage.py` (submitted through the real gRPC
service to `FakeHpc`, their Slurm accounting collected by the real collector,
against a real PostgreSQL) are read with personal API tokens. A token never
reads more than its owner may at that call: each test changes the owner's roles,
the token's allowlist or its lifetime, and asks again. Tokens are managed with
browser sessions, as the Console does.
"""

import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

import grpc
from test_console_usage import _UsageBase
from test_registry_admission import browser

from nest.auth import INSECURE_SESSION_COOKIE
from nest.auth.api_tokens_api import RateLimiter
from nest.proto import execution_pb2

TOKENS = "/api/account/api-tokens"
USAGE = "/api/v1/usage"
USAGE_READ = "usage.read"
IDENTITY = "users.read_identity"
ADMIN = "admin.usage.read"


class _TokenBase(_UsageBase):
    def call(self, method, path, *, user=None, bearer=None, body=None, headers=None):
        """One request as a browser session (`user`), a bearer token, or neither."""
        sent = dict(headers or {})
        if user is not None:
            sent["Cookie"] = f"{INSECURE_SESSION_COOKIE}={self.cookie(user)}"
        if bearer is not None:
            sent["Authorization"] = f"Bearer {bearer}"
        data = None
        if method == "POST":
            data = json.dumps(body or {}).encode()
            sent["Content-Type"] = "application/json"
            if user is not None:
                sent.setdefault("Origin", self.base)
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=sent)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
                return response.status, response.headers, json.loads(raw or b"{}")
        except urllib.error.HTTPError as exc:
            with exc:
                raw = exc.read()
                try:
                    answer = json.loads(raw or b"{}")
                except ValueError:
                    answer = {"raw": raw.decode(errors="replace")}
                return exc.code, exc.headers, answer

    def create(
        self,
        user,
        *,
        scopes=(USAGE_READ,),
        projects=None,
        all_projects=False,
        days=30,
        expect=201,
    ) -> dict:
        body: dict = {"name": "canopy", "scopes": list(scopes), "expires_in_days": days}
        if all_projects:
            body["all_projects"] = True
        else:
            body["project_ids"] = [str(p) for p in (projects or [self.project])]
        status, _, answer = self.call("POST", TOKENS, user=user, body=body)
        self.assertEqual(status, expect, answer)
        return answer

    def value(self, user, **kw) -> str:
        return self.create(user, **kw)["value"]

    def read(self, value, **query) -> tuple[int, dict]:
        path = USAGE + ("?" + urllib.parse.urlencode(query, doseq=True) if query else "")
        status, _, answer = self.call("GET", path, bearer=value)
        return status, answer

    def rows(self, value, **query) -> list[dict]:
        status, answer = self.read(value, **query)
        self.assertEqual(status, 200, answer)
        return answer["rows"]

    def by_user(self, rows) -> dict:
        return {
            (r["owner_kind"], r["user_id"]): (r["gpu_hours"], r["attempts_pending"]) for r in rows
        }

    def token_row(self, value) -> dict:
        token_id = value[len("nest_pat_") :][:32]
        [row] = self.sql("SELECT * FROM api_tokens WHERE id = %s::uuid", token_id)
        return row


class ManagementTests(_TokenBase):
    def test_a_token_is_shown_once_and_stored_only_as_a_salted_hash(self):
        created = self.create(self.member)
        value = created["value"]
        self.assertTrue(value.startswith("nest_pat_"))
        self.assertEqual(created["scopes"], [USAGE_READ])
        self.assertEqual(created["project_ids"], [str(self.project)])
        secret = value[-20:]
        status, _, listed = self.call("GET", TOKENS, user=self.member)
        self.assertEqual(status, 200)
        [token] = listed["tokens"]
        self.assertNotIn("value", token)
        self.assertNotIn(secret, json.dumps(listed))
        row = self.token_row(value)
        self.assertEqual(len(bytes(row["secret_hash"])), 32)
        for table in ("api_tokens", "security_audit_events"):
            dump = json.dumps(self.sql(f"SELECT * FROM {table}"), default=str)
            self.assertNotIn(secret, dump)
        # A User sees only their own.
        _, _, others = self.call("GET", TOKENS, user=self.owner)
        self.assertEqual(others["tokens"], [])

    def test_scopes_an_explicit_project_choice_and_a_bounded_expiry_are_required(self):
        for body in (
            {"name": "x", "scopes": [USAGE_READ], "expires_in_days": 30},  # no Projects chosen
            {"name": "x", "scopes": [IDENTITY], "all_projects": True, "expires_in_days": 30},
            {"name": "x", "scopes": ["runs.submit"], "all_projects": True, "expires_in_days": 30},
            {"name": "x", "scopes": [USAGE_READ], "all_projects": True},
            {"name": "x", "scopes": [USAGE_READ], "all_projects": True, "expires_in_days": 366},
            {"name": "", "scopes": [USAGE_READ], "all_projects": True, "expires_in_days": 1},
            {
                "name": "x",
                "scopes": [USAGE_READ],
                "all_projects": True,
                "project_ids": [str(self.project)],
                "expires_in_days": 1,
            },
        ):
            with self.subTest(body=body):
                status, _, answer = self.call("POST", TOKENS, user=self.member, body=body)
                self.assertEqual((status, answer), (400, {"error": "invalid_request"}))
        self.assertEqual(self.sql("SELECT count(*) AS n FROM api_tokens")[0]["n"], 0)

    def test_a_project_the_creator_may_not_read_is_answered_not_found(self):
        for project in (self.other, uuid4()):
            with self.subTest(project=project):
                answer = self.create(self.member, projects=[project], expect=404)
                self.assertEqual(answer, {"error": "not_found"})

    def test_a_non_admin_cannot_create_an_admin_level_token(self):
        answer = self.create(self.owner, scopes=(USAGE_READ, ADMIN), all_projects=True, expect=403)
        self.assertEqual(answer, {"error": "forbidden", "reason": "platform_admin_required"})
        [denied] = self.sql(
            "SELECT outcome, reason, actor_user_id FROM security_audit_events "
            "WHERE event = 'api_token.create'"
        )
        self.assertEqual(
            (denied["outcome"], denied["reason"], denied["actor_user_id"]),
            ("denied", "platform_admin_required", self.owner),
        )
        # A platform administrator may, for at most 90 days, and it is audited and sealed.
        self.create(self.root, scopes=(USAGE_READ, ADMIN), all_projects=True, days=91, expect=400)
        token = self.create(self.root, scopes=(USAGE_READ, ADMIN), all_projects=True, days=90)
        [granted] = self.sql(
            "SELECT details, resource_id, chain_seq FROM security_audit_events "
            "WHERE event = 'api_token.create' AND outcome = 'succeeded'"
        )
        self.assertEqual(granted["resource_id"], token["id"])
        self.assertTrue(granted["details"]["admin"])
        self.assertIsNotNone(granted["chain_seq"])

    def test_a_token_cannot_sign_in_or_manage_tokens(self):
        value = self.value(self.owner)
        refused = {"error": "forbidden", "reason": "api_token"}
        for method, path in (
            ("GET", TOKENS),
            ("POST", TOKENS),
            ("GET", "/api/projects"),
            ("GET", "/api/usage"),
            ("GET", "/api/admin/api-tokens"),
            ("GET", f"/api/projects/{self.project}/usage"),
        ):
            with self.subTest(method=method, path=path):
                status, _, answer = self.call(
                    method, path, bearer=value, body={"name": "x", "all_projects": True}
                )
                self.assertEqual((status, answer), (403, refused))
        # Neither a browser nor a CLI session is opened with it.
        for path in ("/auth/session", "/auth/cli/session"):
            with self.subTest(path=path):
                status, _, answer = self.call("GET", path, bearer=value)
                self.assertEqual(status, 401, answer)
        # Nor does the gRPC Controller accept it.
        error = self.refused(
            lambda: self.stub.ListEligibleProjects(
                execution_pb2.ListEligibleProjectsRequest(),
                timeout=30,
                metadata=[("authorization", f"Bearer {value}")],
            )
        )
        self.assertEqual(error.code(), grpc.StatusCode.UNAUTHENTICATED)
        # A CLI session cannot create one either: tokens are managed in the Console.
        status, _, answer = self.call(
            "POST",
            TOKENS,
            bearer=self.token(self.owner),
            body={
                "name": "x",
                "scopes": [USAGE_READ],
                "all_projects": True,
                "expires_in_days": 1,
            },
        )
        self.assertEqual((status, answer), (403, {"error": "forbidden", "reason": "browser_only"}))
        self.assertEqual(self.sql("SELECT count(*) AS n FROM api_tokens")[0]["n"], 1)

    def test_rotation_replaces_the_value_at_once_or_after_an_overlap(self):
        old = self.create(self.owner)
        status, _, new = self.call(
            "POST",
            f"{TOKENS}/{old['id']}/rotate",
            user=self.owner,
            body={"expires_in_days": 30},
        )
        self.assertEqual(status, 201, new)
        self.assertEqual(new["rotated_from"], old["id"])
        self.assertEqual(self.read(old["value"])[0], 401)
        self.assertEqual(self.read(new["value"])[0], 200)
        status, _, newer = self.call(
            "POST",
            f"{TOKENS}/{new['id']}/rotate",
            user=self.owner,
            body={"expires_in_days": 30, "overlap_hours": 1},
        )
        self.assertEqual(status, 201, newer)
        self.assertEqual(self.read(new["value"])[0], 200)
        self.assertEqual(self.read(newer["value"])[0], 200)
        # Only its owner rotates it.
        status, _, answer = self.call(
            "POST", f"{TOKENS}/{newer['id']}/rotate", user=self.member, body={"expires_in_days": 1}
        )
        self.assertEqual((status, answer), (404, {"error": "not_found"}))

    def test_the_owner_revokes_and_administrators_list_and_revoke_anyones(self):
        mine = self.create(self.member)
        status, _, answer = self.call("POST", f"{TOKENS}/{mine['id']}/revoke", user=self.owner)
        self.assertEqual((status, answer), (404, {"error": "not_found"}))
        self.assertEqual(self.read(mine["value"])[0], 200)
        status, _, answer = self.call("POST", f"{TOKENS}/{mine['id']}/revoke", user=self.member)
        self.assertEqual((status, answer), (200, {"revoked": True}))
        self.assertEqual(self.read(mine["value"])[0], 401)

        theirs = self.create(self.admin)
        status, _, answer = self.call("GET", "/api/admin/api-tokens", user=self.member)
        self.assertEqual(
            (status, answer), (403, {"error": "forbidden", "reason": "platform_admin_required"})
        )
        status, _, listed = self.call(
            "GET", f"/api/admin/api-tokens?user_id={self.admin}", user=self.root
        )
        self.assertEqual(status, 200, listed)
        [token] = listed["tokens"]
        self.assertEqual((token["id"], token["owner"]["display_name"]), (theirs["id"], "admin"))
        self.assertNotIn("value", token)
        self.assertNotIn(theirs["value"][-20:], json.dumps(listed))
        status, _, answer = self.call(
            "POST", f"/api/admin/api-tokens/{theirs['id']}/revoke", user=self.root, body={}
        )
        self.assertEqual((status, answer), (400, {"error": "invalid_request"}))
        status, _, answer = self.call(
            "POST",
            f"/api/admin/api-tokens/{theirs['id']}/revoke",
            user=self.root,
            body={"reason": "rotating after an incident"},
        )
        self.assertEqual((status, answer), (200, {"revoked": True}))
        self.assertEqual(self.read(theirs["value"])[0], 401)
        events = self.sql(
            "SELECT event, outcome, actor_user_id, target_user_id, resource_id "
            "FROM security_audit_events WHERE event LIKE 'api_token.%%' AND outcome = 'succeeded' "
            "ORDER BY id"
        )
        self.assertEqual(
            [(e["event"], e["actor_user_id"], e["target_user_id"]) for e in events],
            [
                ("api_token.create", self.member, self.member),
                ("api_token.revoke", self.member, self.member),
                ("api_token.create", self.admin, self.admin),
                ("api_token.list", self.root, self.admin),
                ("api_token.revoke", self.root, self.admin),
            ],
        )

    def test_disabling_deleting_or_signing_a_user_out_everywhere_revokes_their_tokens(self):
        member, admin, viewer = (self.value(u) for u in (self.member, self.admin, self.viewer))
        for value in (member, admin, viewer):
            self.assertEqual(self.read(value)[0], 200)
        self.identities.set_user_status(self.member, "disabled")
        self.identities.revoke_user_sessions(self.admin, reason="admin_revoked")
        self.identities.delete_user(self.viewer)
        for value, reason in (
            (member, "user_disabled"),
            (admin, "sessions_revoked"),
            (viewer, "user_deleted"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(self.read(value), (401, {"error": "unauthenticated"}))
                self.assertEqual(self.token_row(value)["revoked_reason"], reason)
        # Enabling the User again does not bring a revoked token back.
        self.identities.set_user_status(self.member, "active")
        self.assertEqual(self.read(member)[0], 401)


class UsageTests(_TokenBase):
    def setUp(self):
        super().setUp()
        self.scenario()

    def test_refusals_never_say_why(self):
        expired = self.value(self.owner)
        self.sql(
            "UPDATE api_tokens SET created_at = now() - interval '2 days', "
            "expires_at = now() - interval '1 day' WHERE id = %s",
            self.token_row(expired)["id"],
        )
        revoked = self.create(self.owner)
        self.call("POST", f"{TOKENS}/{revoked['id']}/revoke", user=self.owner)
        live = self.value(self.owner)
        wrong = live[:-6] + ("A" if live[-6] != "A" else "B") + live[-5:]
        unknown = f"nest_pat_{uuid4().hex}_{secrets.token_urlsafe(32)}"
        for name, value in (
            ("none", None),
            ("malformed", "nest_pat_short"),
            ("wrong secret", wrong),
            ("unknown id", unknown),
            ("expired", expired),
            ("revoked", revoked["value"]),
        ):
            with self.subTest(name=name):
                status, headers, answer = self.call("GET", USAGE, bearer=value)
                self.assertEqual((status, answer), (401, {"error": "unauthenticated"}))
                self.assertEqual(headers["WWW-Authenticate"], 'Bearer realm="nest"')
        self.assertEqual(self.read(live)[0], 200)

    def test_group_by_matches_the_showback(self):
        value = self.value(self.owner, all_projects=True)
        [total] = self.rows(value)
        self.assertEqual(
            (total["gpu_hours"], total["attempts_counted"], total["attempts_pending"]),
            (14.0, 2, 1),
        )
        # The Project's own view of the same figures (#456).
        _, members, _ = self.usage(self.owner)
        showback = {
            m["user_id"]: (m["gpu_hours"], m["uncounted"]["pending"]) for m in members["members"]
        }
        rows = self.rows(value, group_by="user,project")
        self.assertEqual({r["project_id"] for r in rows}, {str(self.project)})
        self.assertEqual(
            {r["user_id"]: (r["gpu_hours"], r["attempts_pending"]) for r in rows}, showback
        )
        types = {
            (r["gpu_type"], r["gpu_hours"], r["attempts_pending"])
            for r in self.rows(value, group_by="gpu_type")
        }
        # Attempts not yet recorded have no GPU type yet: their own row, never `unknown`.
        self.assertEqual(types, {(None, 0.0, 1), ("a100", 6.0, 0), ("h100", 8.0, 0)})
        [platform] = self.rows(value, group_by="platform")
        self.assertEqual((platform["platform"]["slug"], platform["gpu_hours"]), ("nano", 14.0))
        days = self.rows(value, group_by="day,project")
        self.assertAlmostEqual(sum(r["gpu_hours"] for r in days), 14.0)
        self.assertTrue(all(r["period"] for r in days))
        [h100] = self.rows(value, gpu_type="h100")
        self.assertEqual(h100["gpu_hours"], 8.0)
        [nano] = self.rows(value, platform="nano", group_by="project")
        self.assertEqual(nano["gpu_hours"], 14.0)
        [none] = self.rows(value, platform="elsewhere")
        self.assertEqual(none["gpu_hours"], 0.0)

    def test_rows_carry_the_cpu_hours_beside_the_gpu_hours(self):
        value = self.value(self.owner, all_projects=True)
        # CPUs allocated x time: the member 8 x 3 h and 1 x 2 h, the owner 32 x 1 h.
        [total] = self.rows(value)
        self.assertEqual(
            (
                total["cpu_hours"],
                total["cpu_seconds"],
                total["cpu_attempts"],
                total["cpu_attempts_pending"],
                total["gpu_hours"],
            ),
            (58.0, 208800, 3, 1, 14.0),
        )
        self.assertEqual(
            {
                (r["user_id"], r["cpu_hours"], r["cpu_attempts"], r["gpu_hours"])
                for r in self.rows(value, group_by="user,project")
            },
            {
                (str(self.owner), 32.0, 1, 8.0),
                (str(self.member), 26.0, 2, 6.0),
            },
        )
        [platform] = self.rows(value, group_by="platform")
        self.assertEqual((platform["platform"]["slug"], platform["cpu_hours"]), ("nano", 58.0))
        days = self.rows(value, group_by="day")
        self.assertEqual(sum(r["cpu_seconds"] for r in days), 208800)
        for r in days:
            self.assertEqual(r["cpu_hours"], round(r["cpu_seconds"] / 3600, 3))
        [nano] = self.rows(value, platform="nano")
        self.assertEqual((nano["cpu_hours"], nano["cpu_attempts_pending"]), (58.0, 1))
        # The CPU-hours are never grouped or filtered by GPU type: no figure there,
        # not zero, which would read as a real count.
        for query in ({"group_by": "gpu_type"}, {"gpu_type": "h100"}):
            with self.subTest(query=query):
                rows = self.rows(value, **query)
                self.assertTrue(rows)
                for row in rows:
                    self.assertIsNone(row["cpu_hours"])
                    self.assertIsNone(row["cpu_seconds"])
                    self.assertIsNone(row["cpu_attempts"])
                    self.assertIsNone(row["cpu_attempts_pending"])

    def test_pages_follow_a_stable_cursor(self):
        value = self.value(self.owner, all_projects=True)
        everything = self.rows(value, group_by="user,gpu_type", limit=1000)
        self.assertEqual(len(everything), 3)
        pages, cursor = [], None
        while True:
            query = {"group_by": "user,gpu_type", "limit": 1}
            if cursor:
                query["cursor"] = cursor
            status, answer = self.read(value, **query)
            self.assertEqual(status, 200, answer)
            pages += answer["rows"]
            cursor = answer["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(pages, everything)
        status, answer = self.read(
            value,
            group_by="user",
            cursor=self.read(value, group_by="user,gpu_type", limit=1)[1]["next_cursor"],
        )
        self.assertEqual((status, answer), (400, {"error": "invalid_request"}))

    def test_a_member_token_reads_totals_and_only_its_owners_rows(self):
        value = self.value(self.member)
        [total] = self.rows(value, group_by="project")
        self.assertEqual(total["gpu_hours"], 14.0)
        status, answer = self.read(value, group_by="user")
        self.assertEqual(status, 200)
        self.assertEqual(self.by_user(answer["rows"]), {("user", str(self.member)): (6.0, 1)})
        self.assertNotIn(str(self.owner), json.dumps(answer))
        # Asking for another member's figures finds none.
        self.assertEqual(self.rows(value, user_id=str(self.owner)), [])
        self.assertEqual(self.rows(self.value(self.viewer), group_by="user"), [])

    def test_a_project_outside_the_allowlist_is_not_found_whether_or_not_it_exists(self):
        # The owner also belongs to Project beta, but the token names alpha only.
        self.projects.add_member(browser(self.outsider), self.other, self.owner, "admin")
        value = self.value(self.owner)
        missing = self.read(value, project_id=str(uuid4()))
        self.assertEqual(missing, (404, {"error": "not_found"}))
        self.assertEqual(self.read(value, project_id=str(self.other)), missing)
        self.assertEqual(
            {r["project_id"] for r in self.rows(value, group_by="project")}, {str(self.project)}
        )
        denied = self.sql(
            "SELECT reason, actor_user_id FROM security_audit_events "
            "WHERE event = 'api.usage.read' AND outcome = 'denied'"
        )
        self.assertEqual(
            [(d["reason"], d["actor_user_id"]) for d in denied], [("not_found", self.owner)] * 2
        )
        # A token for beta only cannot read alpha, though its owner can.
        beta = self.value(self.owner, projects=[self.other])
        self.assertEqual(self.read(beta, project_id=str(self.project)), missing)
        [total] = self.rows(beta)
        self.assertEqual(total["gpu_hours"], 0.0)

    def test_the_owner_removed_from_a_project_loses_it_on_the_next_call(self):
        value = self.value(self.member)
        self.assertEqual(self.read(value, project_id=str(self.project))[0], 200)
        self.projects.remove_member(browser(self.owner), self.project, self.member)
        self.assertEqual(
            self.read(value, project_id=str(self.project)), (404, {"error": "not_found"})
        )
        [total] = self.rows(value)
        self.assertEqual((total["gpu_hours"], total["attempts_pending"]), (0.0, 0))
        # Those who left count together, without their id, as in the Project's view.
        owner = self.value(self.owner)
        self.assertEqual(
            self.by_user(self.rows(owner, group_by="user")),
            {("user", str(self.owner)): (8.0, 0), ("former", None): (6.0, 1)},
        )

    def test_a_user_filter_never_singles_out_someone_who_left(self):
        owner = self.value(self.owner)
        unknown = str(uuid4())
        self.assertEqual(
            self.by_user(self.rows(owner, group_by="user", user_id=str(self.member))),
            {("user", str(self.member)): (6.0, 1)},
        )
        self.projects.remove_member(browser(self.owner), self.project, self.member)
        self.projects.remove_member(browser(self.owner), self.project, self.admin)
        for grouping in ({}, {"group_by": "user"}):
            with self.subTest(**grouping):
                expected = self.rows(owner, user_id=unknown, **grouping)
                for left in (self.member, self.admin):
                    self.assertEqual(self.rows(owner, user_id=str(left), **grouping), expected)
                self.assertEqual(
                    self.rows(owner, user_id=[str(self.member), str(self.admin)], **grouping),
                    expected,
                )
        # Unfiltered, they still count together, as in the Project's view.
        self.assertEqual(
            self.by_user(self.rows(owner, group_by="user")),
            {("user", str(self.owner)): (8.0, 0), ("former", None): (6.0, 1)},
        )

    def test_a_lowered_role_narrows_the_per_member_rows_on_the_next_call(self):
        value = self.value(self.admin)
        self.assertEqual(
            set(self.by_user(self.rows(value, group_by="user"))),
            {("user", str(self.owner)), ("user", str(self.member))},
        )
        self.projects.change_role(browser(self.owner), self.project, self.admin, "member")
        self.assertEqual(self.rows(value, group_by="user"), [])
        [total] = self.rows(value)
        self.assertEqual(total["gpu_hours"], 14.0)

    def test_an_admin_token_reads_every_project_only_while_its_owner_is_an_admin(self):
        admin = self.value(self.root, scopes=(USAGE_READ, ADMIN), all_projects=True, days=90)
        plain = self.value(self.root, all_projects=True)
        rows = self.rows(admin, group_by="user,project")
        self.assertEqual(
            {(r["user_id"], r["gpu_hours"]) for r in rows},
            {(str(self.owner), 8.0), (str(self.member), 6.0)},
        )
        # Without the scope, a role-less administrator reads nothing.
        self.assertEqual(self.rows(plain, group_by="user,project"), [])
        other = self.identities.create_user(display_name="other admin").id
        self.identities.grant_platform_role(other, "platform_admin")
        self.identities.revoke_platform_role(self.root, revoked_by_user_id=other, reason="test")
        self.assertEqual(self.rows(admin, group_by="user,project"), [])
        [call] = self.sql(
            "SELECT details FROM security_audit_events WHERE event = 'api.usage.read' "
            "AND outcome = 'succeeded' ORDER BY id LIMIT 1"
        )
        self.assertTrue(call["details"]["admin"])

    def test_emails_follow_the_scope_and_what_the_owner_may_see(self):
        owner = self.value(self.owner, scopes=(USAGE_READ, IDENTITY))
        rows = self.rows(owner, group_by="user,project")
        self.assertEqual(
            {r["user_id"]: r["email"] for r in rows},
            {str(self.owner): "owner@example.org", str(self.member): "member@example.org"},
        )
        self.assertEqual({r["display_name"] for r in rows}, {"owner", "member"})
        # The same query without the scope returns none.
        status, answer = self.read(self.value(self.owner), group_by="user,project")
        self.assertEqual(status, 200)
        self.assertNotIn("@example.org", json.dumps(answer))
        self.assertTrue(all("email" not in r for r in answer["rows"]))
        # Members of a Project outside the allowlist: none.
        self.projects.add_member(browser(self.outsider), self.other, self.owner, "admin")
        beta = self.value(self.owner, scopes=(USAGE_READ, IDENTITY), projects=[self.other])
        status, answer = self.read(beta, group_by="user")
        self.assertEqual(status, 200)
        self.assertNotIn("member@example.org", json.dumps(answer))
        # A Member's token: only the Member's own.
        member = self.value(self.member, scopes=(USAGE_READ, IDENTITY))
        status, answer = self.read(member, group_by="user,project")
        self.assertEqual([r["email"] for r in answer["rows"]], ["member@example.org"])
        self.assertNotIn("owner@example.org", json.dumps(answer))
        audited = self.sql(
            "SELECT details FROM security_audit_events WHERE event = 'api.usage.read' "
            "AND outcome = 'succeeded' ORDER BY id"
        )
        self.assertEqual([a["details"]["identity"] for a in audited], [True, False, False, True])
        self.assertNotIn("@example.org", json.dumps(audited))

    def test_calls_are_audited_by_shape_and_the_token_never_logged(self):
        with self.assertLogs("nest", level="DEBUG") as logs:
            created = self.create(self.owner, scopes=(USAGE_READ, IDENTITY))
            self.rows(created["value"], group_by="user", project_id=str(self.project))
            self.read(created["value"] + "x")
        secret = created["value"][len("nest_pat_") + 33 :]
        self.assertTrue(logs.output)
        for line in logs.output:
            self.assertNotIn(secret, line)
            self.assertNotIn("@example.org", line)
        [call] = self.sql(
            "SELECT actor_user_id, resource_type, resource_id, details FROM security_audit_events "
            "WHERE event = 'api.usage.read'"
        )
        self.assertEqual(
            (call["actor_user_id"], call["resource_type"], call["resource_id"]),
            (self.owner, "api_token", created["id"]),
        )
        details = call["details"]
        self.assertEqual(
            (details["via"], details["group_by"], details["project_filter"], details["identity"]),
            ("token", "user", 1, True),
        )
        # The query's shape, never a figure.
        self.assertFalse({"gpu_hours", "gpu_seconds", "rows_data"} & set(details))
        dump = json.dumps(self.sql("SELECT * FROM security_audit_events"), default=str)
        self.assertNotIn(secret, dump)

    def test_only_servers_call_it_and_only_with_a_token(self):
        value = self.value(self.owner)
        for header in ({"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"}):
            with self.subTest(header=header):
                status, headers, answer = self.call("GET", USAGE, bearer=value, headers=header)
                self.assertEqual(
                    (status, answer), (403, {"error": "forbidden", "reason": "cross_origin"})
                )
                self.assertIsNone(headers.get("Access-Control-Allow-Origin"))
        status, headers, _ = self.call("GET", USAGE, bearer=value)
        self.assertEqual(status, 200)
        self.assertIsNone(headers.get("Access-Control-Allow-Origin"))
        self.assertEqual(headers["Cache-Control"], "no-store")
        # A session is not a token here.
        status, _, answer = self.call("GET", USAGE, user=self.owner)
        self.assertEqual((status, answer), (403, {"error": "forbidden", "reason": "token_only"}))
        status, _, answer = self.call("GET", USAGE, bearer=self.token(self.owner))
        self.assertEqual((status, answer), (403, {"error": "forbidden", "reason": "token_only"}))
        status, _, _ = self.call("POST", USAGE, bearer=value)
        self.assertEqual(status, 405)

    def test_refused_calls_of_a_valid_token_are_audited_without_the_query(self):
        assert self.http.server is not None
        self.http.server.api_token_limiter = RateLimiter(limit=3, window=60)
        created = self.create(self.owner)
        value = created["value"]
        self.assertEqual(self.call("POST", USAGE, bearer=value)[0], 405)
        self.assertEqual(self.read(value, bogus="secret-canary")[0], 400)
        self.assertEqual(self.call("GET", "/api/v1/other", bearer=value)[0], 403)
        self.assertEqual(self.read(value)[0], 429)
        denied = self.sql(
            "SELECT reason, actor_user_id, resource_id, details FROM security_audit_events "
            "WHERE event = 'api.usage.read' AND outcome = 'denied' ORDER BY id"
        )
        self.assertEqual(
            [d["reason"] for d in denied],
            ["method_not_allowed", "invalid_request", "api_token", "rate_limited"],
        )
        for d in denied:
            self.assertEqual((d["actor_user_id"], d["resource_id"]), (self.owner, created["id"]))
            self.assertEqual(d["details"]["via"], "token")
        self.assertNotIn("secret-canary", json.dumps(denied, default=str))

    def test_each_token_is_rate_limited(self):
        assert self.http.server is not None
        self.http.server.api_token_limiter = RateLimiter(limit=2, window=60)
        value = self.value(self.owner)
        for _ in range(2):
            self.assertEqual(self.read(value)[0], 200)
        status, headers, answer = self.call("GET", USAGE, bearer=value)
        self.assertEqual(status, 429)
        self.assertEqual(answer["error"], "rate_limited")
        self.assertGreaterEqual(int(headers["Retry-After"]), 1)
        # Another token keeps its own allowance.
        self.assertEqual(self.read(self.value(self.member))[0], 200)

    def test_a_wrong_secret_does_not_use_up_the_tokens_allowance(self):
        assert self.http.server is not None
        self.http.server.api_token_limiter = RateLimiter(limit=2, window=60)
        value = self.value(self.owner)
        forged = value[:-1] + ("A" if value[-1] != "A" else "B")
        for _ in range(5):
            self.assertEqual(self.call("GET", USAGE, bearer=forged)[0], 401)
        self.assertEqual(self.read(value)[0], 200)

    def test_failed_checks_are_limited_by_address_and_valid_tokens_still_pass(self):
        assert self.http.server is not None
        self.http.server.api_token_failures = RateLimiter(limit=3, window=60)
        value = self.value(self.owner)
        bogus = "nest_pat_" + "0" * 32 + "_" + "a" * 43
        for _ in range(3):
            self.assertEqual(self.call("GET", USAGE, bearer=bogus)[0], 401)
        status, headers, answer = self.call("GET", USAGE, bearer=bogus)
        self.assertEqual((status, answer["error"]), (429, "rate_limited"))
        self.assertGreaterEqual(int(headers["Retry-After"]), 1)
        # A valid token from the same address is still answered.
        self.assertEqual(self.read(value)[0], 200)


class ConsoleLanguageTests(_TokenBase):
    def test_a_token_cannot_read_or_set_the_console_language(self):
        # #466: `/api/account/locale` is the Console's own (browser sessions only).
        value = self.value(self.member)
        for method, body in (("GET", None), ("POST", {"locale": "en"})):
            status, _, answer = self.call(method, "/api/account/locale", bearer=value, body=body)
            self.assertEqual(
                (status, answer), (403, {"error": "forbidden", "reason": "api_token"}), method
            )
        self.assertEqual(
            self.sql("SELECT locale FROM users WHERE id = %s", self.member)[0]["locale"], None
        )
