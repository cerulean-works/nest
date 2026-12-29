"""Finding people and Projects without IDs, and Project readiness (Console stage 2).

The additive `/api/admin` reads and the add-member-by-email change the redesigned
Console needs (prompt 002), against a real PostgreSQL and over real HTTP:

- `GET /api/admin/users?q=`: partial, case-insensitive name or address search,
  wildcards matched literally, at least two characters.
- `GET /api/admin/users/<id>/projects`: a User's live Projects and roles.
- `GET /api/admin/audit?target_user_id=`.
- `GET /api/admin/projects?q=`, with `owner`, `member_count` and `readiness`.
- `GET /api/admin/projects/<id>/access`, with `members` and `readiness`.
- `POST /api/projects/<id>/members` with `email` instead of `user_id`.

Readiness is the Controller's own decision ([`authz.ExecutionAccess.project_readiness`]),
so it is checked with database approvals and with the environment allow-list.
"""

import re
import uuid
from unittest import mock

import psycopg
from admin_fixture import owned_project
from fake_oidc import CLIENT_ID, CLIENT_SECRET, FakeGoogle
from test_google_auth import start_on_free_port
from test_privileged_api import OPS, AdminHTTPTests, _Base, browser

from nest.audit import READ_EVENT_PATTERN
from nest.auth import GoogleSignIn, start_auth_service
from nest.authz import (
    EMAIL_LOOKUP_EVENT,
    AllowedProjects,
    DatabaseProviderApprovals,
    ExecutionAccess,
    ProviderPolicy,
)
from nest.config import load_controller_config
from nest.db import ProjectStore, SessionStore


class _HTTP(_Base):
    """`AdminHTTPTests`' listener, optionally with the Controller's execution access."""

    token = AdminHTTPTests.token
    call = AdminHTTPTests.call

    def serve(self, eligibility: ExecutionAccess | None) -> None:
        self.fake = FakeGoogle()
        self.addCleanup(self.fake.close)

        def start(port: int):
            base = f"http://127.0.0.1:{port}"
            config = load_controller_config(
                {
                    "NEST_DATABASE_URL": self.url,
                    "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
                    "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
                    "NEST_GOOGLE_REDIRECT_URL": f"{base}/auth/google/callback",
                    "NEST_AUTH_HTTP_BIND": f"127.0.0.1:{port}",
                }
            ).google
            assert config is not None
            sign_in = GoogleSignIn(config, self.db, endpoints=self.fake.endpoints, timeout=5)
            return start_auth_service(
                config,
                self.db,
                sign_in=sign_in,
                provider_policy=ProviderPolicy("database", "nano"),
                eligibility=eligibility,
            )

        port, self.http = start_on_free_port(start)
        self.base = f"http://127.0.0.1:{port}"
        self.addCleanup(self.http.stop)
        self.sessions = SessionStore(self.db)
        self.tokens: list[str] = []

    def get(self, path: str, user: uuid.UUID | None = None):
        return self.call("GET", path, cookie=self.token(user or self.root))


class UserSearchTests(_HTTP):
    def setUp(self):
        super().setUp()
        self.serve(None)
        self.ada = self.identities.create_user(
            display_name="Ada Lovelace", email="ada@Example.org"
        ).id
        self.alan = self.identities.create_user(
            display_name="Alan Turing", email="alan@example.org"
        ).id
        self.odd = self.identities.create_user(display_name="100% sure_x", email=None).id

    def names(self, q: str) -> list[str]:
        status, page = self.get(f"/api/admin/users?q={q}")
        self.assertEqual(status, 200, page)
        return [u["display_name"] for u in page["users"]]

    def test_finds_by_part_of_a_name_or_address_ignoring_case(self):
        self.assertEqual(self.names("LOVE"), ["Ada Lovelace"])
        self.assertEqual(self.names("example.ORG"), ["Ada Lovelace", "Alan Turing"])
        self.assertEqual(self.names("al"), ["Alan Turing"])  # "Alan", not "Ada Lovelace"
        self.assertEqual(self.names("a%20l"), ["Ada Lovelace"])
        self.assertEqual(self.names("nobody"), [])

    def test_wildcards_match_only_themselves(self):
        self.assertEqual(self.names("0%25%20s"), ["100% sure_x"])  # "0% s"
        self.assertEqual(self.names("e_x"), ["100% sure_x"])
        self.assertEqual(self.names("%25%25"), [])  # "%%" is not "anything"
        self.assertEqual(self.names("a_a"), [])  # "_" is not "any character"

    def test_pages_with_a_stable_cursor(self):
        status, first = self.get("/api/admin/users?q=example.org&limit=1")
        self.assertEqual((status, [u["id"] for u in first["users"]]), (200, [str(self.ada)]))
        after = first["next_after"]
        status, more = self.get(f"/api/admin/users?q=example.org&limit=1&after={after}")
        self.assertEqual([u["id"] for u in more["users"]], [str(self.alan)])
        self.assertIsNone(more["next_after"])

    def test_too_short_a_search_is_refused(self):
        for q in ("a", "%20a%20", "%20", "%20%20"):
            with self.subTest(q=q):
                status, answer = self.get(f"/api/admin/users?q={q}")
                self.assertEqual((status, answer), (400, {"error": "invalid_request"}))

    def test_exact_email_filter_still_works(self):
        _, page = self.get("/api/admin/users?email=ADA@example.org")
        self.assertEqual([u["id"] for u in page["users"]], [str(self.ada)])

    def test_only_platform_admins_search(self):
        status, answer = self.get("/api/admin/users?q=ada", user=self.ada)
        self.assertEqual(
            (status, answer),
            (403, {"error": "forbidden", "reason": "platform_admin_required"}),
        )


class UserProjectsTests(_HTTP):
    def setUp(self):
        super().setUp()
        self.serve(None)

    def test_lists_live_projects_with_roles(self):
        owner, guest = self.user("owner"), self.user("guest")
        lab = owned_project(self.projects, owner, "lab")
        gone = owned_project(self.projects, owner, "gone")
        self.projects.add_member(browser(owner), lab.id, guest, "viewer")
        self.projects.add_member(browser(owner), gone.id, guest, "member")
        self.store.delete_project(gone.id, actor_user_id=owner)
        status, answer = self.get(f"/api/admin/users/{guest}/projects")
        self.assertEqual(status, 200, answer)
        self.assertEqual(
            [(m["project"]["id"], m["project"]["name"], m["role"]) for m in answer["memberships"]],
            [(str(lab.id), "lab", "viewer")],
        )
        self.assertIsNotNone(answer["memberships"][0]["created_at"])
        status, answer = self.get(f"/api/admin/users/{owner}/projects")
        self.assertEqual([m["role"] for m in answer["memberships"]], ["owner"])
        # Each Project as the listing shows it (no execution access here: unevaluated).
        project = answer["memberships"][0]["project"]
        self.assertEqual(project["owner"]["id"], str(owner))
        self.assertEqual(project["member_count"], 2)
        self.assertEqual(project["readiness"], {"evaluated": False, "missing": []})

    def test_reads_each_project_with_its_membership_oldest_first(self):
        owner, guest = self.user("owner"), self.user("guest")
        first = owned_project(self.projects, owner, "first")
        second = owned_project(self.projects, owner, "second")
        self.projects.add_member(browser(owner), second.id, guest, "member")
        self.projects.add_member(browser(owner), first.id, guest, "viewer")
        # One joined query: no Project is read again on its own.
        with mock.patch.object(ProjectStore, "get_project", side_effect=AssertionError):
            status, answer = self.get(f"/api/admin/users/{guest}/projects")
        self.assertEqual(status, 200, answer)
        self.assertEqual(
            [(m["project"]["name"], m["role"]) for m in answer["memberships"]],
            [("second", "member"), ("first", "viewer")],
        )
        self.assertEqual(answer["memberships"][0]["project"]["owner_user_id"], str(owner))

    def test_unknown_user_and_non_admins(self):
        status, answer = self.get(f"/api/admin/users/{uuid.uuid4()}/projects")
        self.assertEqual((status, answer), (404, {"error": "user_not_found"}))
        status, answer = self.get("/api/admin/users/not-a-uuid/projects")
        self.assertEqual((status, answer), (404, {"error": "not_found"}))
        someone = self.user("someone")
        status, answer = self.get(f"/api/admin/users/{someone}/projects", user=someone)
        self.assertEqual(answer.get("reason"), "platform_admin_required")
        self.assertEqual(status, 403)


class AuditTargetTests(_HTTP):
    def setUp(self):
        super().setUp()
        self.serve(None)

    def test_filters_by_the_user_concerned(self):
        joined, other = self.user("joined"), self.user("other")
        for user in (joined, other):  # a new session names its User as the target
            self.token(user)
        status, page = self.get(f"/api/admin/audit?target_user_id={joined}&limit=50")
        self.assertEqual(status, 200, page)
        self.assertTrue(page["events"])
        self.assertEqual({e["target_user_id"] for e in page["events"]}, {str(joined)})
        status, _ = self.get("/api/admin/audit?target_user_id=nope")
        self.assertEqual(status, 400)


class AuditChangesTests(_HTTP):
    def setUp(self):
        super().setUp()
        self.serve(None)

    def test_changes_leave_reads_out_before_the_limit(self):
        owner, outsider = self.user("owner"), self.user("outsider")
        # Sessions first, so no session.created is newer than what follows. A refused
        # read is audited (as `admin.user.list`): those are the reads to leave out.
        cookie, refused = self.token(self.root), self.token(outsider)

        def get(path):
            return self.call("GET", path, cookie=cookie)

        status, made = self.call(
            "POST",
            "/api/admin/projects",
            cookie=cookie,
            body={"name": "lab", "owner_user_id": str(owner), "reason": "setup"},
        )
        self.assertEqual(status, 201, made)
        for _ in range(3):  # reads newer than the change
            status, _ = self.call("GET", "/api/admin/users?limit=1", cookie=refused)
            self.assertEqual(status, 403)
        reads = re.compile(READ_EVENT_PATTERN)
        status, everything = get("/api/admin/audit?limit=200")
        self.assertEqual(status, 200, everything)
        self.assertRegex(everything["events"][0]["event"], reads)
        newest_change = next(e for e in everything["events"] if not reads.search(e["event"]))
        status, page = get("/api/admin/audit?changes=true&limit=1")
        self.assertEqual(status, 200, page)
        self.assertEqual([e["id"] for e in page["events"]], [newest_change["id"]])
        status, page = get("/api/admin/audit?changes=true&limit=200")
        self.assertTrue(page["events"])
        self.assertFalse([e for e in page["events"] if reads.search(e["event"])])
        # `false` is the default; anything else is refused.
        status, page = get("/api/admin/audit?changes=false&limit=1")
        self.assertEqual(status, 200, page)
        self.assertRegex(page["events"][0]["event"], reads)
        self.assertEqual(get("/api/admin/audit?changes=yes")[0], 400)


class ProjectListTests(_HTTP):
    """Project search, Owner and member count; readiness not evaluated (no execution access)."""

    def setUp(self):
        super().setUp()
        self.serve(None)

    def test_search_owner_member_count_and_unevaluated_readiness(self):
        owner = self.identities.create_user(display_name="Grace", email="grace@example.org").id
        chem = owned_project(self.projects, owner, "Chemistry 100%")
        bio = owned_project(self.projects, owner, "Biology")
        self.projects.add_member(browser(owner), chem.id, self.user("m"), "member")
        status, page = self.get("/api/admin/projects?q=CHEM")
        self.assertEqual(status, 200, page)
        [item] = page["projects"]
        self.assertEqual(item["id"], str(chem.id))
        self.assertEqual(
            item["owner"], {"id": str(owner), "display_name": "Grace", "email": "grace@example.org"}
        )
        self.assertEqual(item["member_count"], 2)
        self.assertEqual(item["readiness"], {"evaluated": False, "missing": []})
        # The existing fields are unchanged.
        for name in ("name", "organization_id", "owner_user_id", "created_at", "deleted_at"):
            self.assertIn(name, item)
        # An ID prefix, wildcards literal.
        status, page = self.get(f"/api/admin/projects?q={str(bio.id)[:8]}")
        self.assertEqual([p["id"] for p in page["projects"]], [str(bio.id)])
        status, page = self.get("/api/admin/projects?q=100%25")
        self.assertEqual([p["id"] for p in page["projects"]], [str(chem.id)])
        status, page = self.get("/api/admin/projects?q=%25")
        self.assertEqual([p["id"] for p in page["projects"]], [str(chem.id)])

    def test_a_search_of_only_spaces_is_refused(self):
        owned_project(self.projects, self.user("owner"), "lab")
        for q in ("%20", "%20%20"):
            with self.subTest(q=q):
                status, answer = self.get(f"/api/admin/projects?q={q}")
                self.assertEqual((status, answer), (400, {"error": "invalid_request"}))

    def test_access_lists_members_owner_first(self):
        owner, admin, viewer = self.user("owner"), self.user("admin"), self.user("viewer")
        lab = owned_project(self.projects, owner, "lab")
        self.projects.add_member(browser(owner), lab.id, viewer, "viewer")
        self.projects.add_member(browser(owner), lab.id, admin, "admin")
        status, access = self.get(f"/api/admin/projects/{lab.id}/access")
        self.assertEqual(status, 200, access)
        self.assertEqual(
            [(m["user_id"], m["role"], m["email"]) for m in access["members"]],
            [
                (str(owner), "owner", "owner@example.com"),
                (str(viewer), "viewer", "viewer@example.com"),
                (str(admin), "admin", "admin@example.com"),
            ],
        )
        self.assertEqual(access["readiness"], {"evaluated": False, "missing": []})

    def test_non_admins_are_refused(self):
        someone = self.user("someone")
        for path in (
            "/api/admin/projects?q=lab",
            "/api/admin/projects?q=%20",
            f"/api/admin/projects/{uuid.uuid4()}/access",
        ):
            with self.subTest(path=path):
                status, answer = self.get(path, user=someone)
                self.assertEqual((status, answer.get("reason")), (403, "platform_admin_required"))


class ReadinessTests(_HTTP):
    """Readiness from the Controller's own checks, Provider approvals in the database."""

    providers = "database"

    def setUp(self):
        super().setUp()
        self.nano = self.platform("nano")
        self.accounts.register_account(self.nano.id, "chem", **OPS)
        providers = (
            DatabaseProviderApprovals(self.db)
            if self.providers == "database"
            else AllowedProjects(["*"], revocations=self.approvals)
        )
        self.serve(
            ExecutionAccess(
                self.db, providers, provider_id="nano", platform_id=self.nano.id, audit=self.audit
            )
        )
        self.owner = self.user("owner")
        self.lab = owned_project(self.projects, self.owner, "lab").id

    def readiness(self) -> dict:
        status, page = self.get("/api/admin/projects?q=lab")
        self.assertEqual(status, 200, page)
        status, access = self.get(f"/api/admin/projects/{self.lab}/access")
        self.assertEqual(status, 200, access)
        self.assertEqual(page["projects"][0]["readiness"], access["readiness"])
        # A user's page shows the same for each of their Projects.
        status, mine = self.get(f"/api/admin/users/{self.owner}/projects")
        self.assertEqual(status, 200, mine)
        self.assertEqual(mine["memberships"][0]["project"]["readiness"], access["readiness"])
        return access["readiness"]

    def approve(self):
        self.approvals.approve("nano", self.lab, **OPS)

    def grant(self):
        self.platforms.grant_project(self.nano.id, self.lab, **OPS)

    def link(self):
        self.accounts.link_project(self.lab, self.nano.id, "chem", modes=["A"], default=True, **OPS)

    def test_each_requirement_in_turn(self):
        self.assertEqual(
            self.readiness(),
            {"evaluated": True, "missing": ["provider", "platform", "account"]},
        )
        self.approve()
        self.assertEqual(self.readiness()["missing"], ["platform", "account"])
        self.grant()
        self.assertEqual(self.readiness()["missing"], ["account"])
        self.link()
        self.assertEqual(self.readiness(), {"evaluated": True, "missing": []})

    def test_a_disabled_platform_or_revocation_is_missing_again(self):
        self.approve()
        self.grant()
        self.link()
        self.approvals.revoke("nano", self.lab, **OPS)
        self.assertEqual(self.readiness()["missing"], ["provider"])

    def test_the_administrator_needs_no_membership(self):
        # Readiness is the Project's, not the asking administrator's: the root
        # administrator is no member, and the Project still reads ready.
        self.approve()
        self.grant()
        self.link()
        self.assertIsNone(self.store.role_of(self.lab, self.root))
        self.assertEqual(self.readiness()["missing"], [])


class EnvironmentReadinessTests(ReadinessTests):
    """The same, with `NEST_PROVIDER_APPROVALS=environment` listing every Project."""

    providers = "environment"

    def test_each_requirement_in_turn(self):
        # The allow-list approves; recorded approvals change nothing.
        self.assertEqual(self.readiness()["missing"], ["platform", "account"])
        self.grant()
        self.link()
        self.assertEqual(self.readiness()["missing"], [])

    def test_a_disabled_platform_or_revocation_is_missing_again(self):
        self.grant()
        self.link()
        # A recorded revocation refuses even a listed Project.
        self.approvals.approve("nano", self.lab, **OPS)
        self.approvals.revoke("nano", self.lab, **OPS)
        self.assertEqual(self.readiness()["missing"], ["provider"])


class NoPlatformReadinessTests(_HTTP):
    def test_a_controller_serving_no_platform_evaluates_nothing(self):
        self.serve(ExecutionAccess(self.db, DatabaseProviderApprovals(self.db), provider_id="nano"))
        lab = owned_project(self.projects, self.user("owner"), "lab").id
        status, access = self.get(f"/api/admin/projects/{lab}/access")
        self.assertEqual((status, access["readiness"]), (200, {"evaluated": False, "missing": []}))


class MemberByEmailTests(_HTTP):
    def setUp(self):
        super().setUp()
        self.serve(None)
        self.owner = self.user("owner")
        self.lab = owned_project(self.projects, self.owner, "lab").id
        self.ada = self.identities.create_user(display_name="Ada", email="Ada@Example.org").id

    def add(self, body: dict, user: uuid.UUID | None = None):
        cookie = self.token(user or self.owner)
        return self.call("POST", f"/api/projects/{self.lab}/members", cookie=cookie, body=body)

    def test_adds_the_active_user_with_that_address(self):
        status, member = self.add({"email": " ada@example.ORG ", "role": "member"})
        self.assertEqual(
            (status, member["user_id"], member["role"]), (201, str(self.ada), "member")
        )
        self.assertEqual(self.store.role_of(self.lab, self.ada), "member")
        status, answer = self.add({"email": "ada@example.org", "role": "viewer"})
        self.assertEqual((status, answer), (409, {"error": "already_member"}))

    def test_an_unknown_disabled_or_shared_address_suggests_an_invitation(self):
        nobody = {"error": "no_account_for_email"}
        self.assertEqual(self.add({"email": "new@example.org", "role": "member"}), (404, nobody))
        gone = self.identities.create_user(display_name="Gone", email="gone@example.org").id
        self.sql("UPDATE users SET status = 'disabled', disabled_at = now() WHERE id = %s", gone)
        self.assertEqual(self.add({"email": "gone@example.org", "role": "member"}), (404, nobody))
        for _ in range(2):
            self.identities.create_user(display_name="Twin", email="twin@example.org")
        self.assertEqual(self.add({"email": "twin@example.org", "role": "member"}), (404, nobody))

    def test_a_failed_lookup_is_audited_without_the_address(self):
        self.assertEqual(self.add({"email": "probe@example.net", "role": "viewer"})[0], 404)
        rows = self.sql(
            "SELECT event, outcome, reason, actor_user_id, project_id, details::text AS details "
            "FROM security_audit_events WHERE event = %s",
            EMAIL_LOOKUP_EVENT,
        )
        self.assertEqual(len(rows), 1)
        ((_, outcome, reason, actor, project, details),) = rows
        self.assertEqual(
            (outcome, reason, actor, project),
            ("failed", "no_account_for_email", self.owner, self.lab),
        )
        self.assertIn('"new_role": "viewer"', details)
        # No trace of the address anywhere in the audit log.
        everything = self.sql("SELECT row_to_json(e)::text AS r FROM security_audit_events e")
        self.assertFalse(any("probe" in r or "example.net" in r for (r,) in everything))
        # A found address and a refused caller record no such event.
        self.add({"email": "ada@example.org", "role": "member"})
        viewer = self.user("viewer")
        self.add({"email": "probe@example.net", "role": "member"}, user=viewer)
        count = self.sql(
            "SELECT count(*) AS n FROM security_audit_events WHERE event = %s", EMAIL_LOOKUP_EVENT
        )
        self.assertEqual(count[0][0], 1)

    def test_exactly_one_of_user_id_and_email(self):
        bad = {"error": "invalid_request"}
        self.assertEqual(self.add({"role": "member"}), (400, bad))
        both = {"user_id": str(self.ada), "email": "ada@example.org", "role": "member"}
        self.assertEqual(self.add(both), (400, bad))
        self.assertEqual(self.add({"email": "not an address", "role": "member"}), (400, bad))
        # By ID as before.
        status, member = self.add({"user_id": str(self.ada), "role": "viewer"})
        self.assertEqual((status, member["role"]), (201, "viewer"))

    def test_only_owners_and_admins_and_before_any_lookup(self):
        viewer = self.user("viewer")
        self.projects.add_member(browser(self.owner), self.lab, viewer, "viewer")
        # A viewer is refused whether or not the address has an account, so the
        # answer reveals nothing to them.
        for email in ("ada@example.org", "new@example.org"):
            with self.subTest(email=email):
                status, answer = self.add({"email": email, "role": "member"}, user=viewer)
                self.assertEqual((status, answer.get("reason")), (403, "role"))
        outsider = self.user("outsider")
        status, answer = self.add({"email": "ada@example.org", "role": "member"}, user=outsider)
        self.assertEqual((status, answer), (404, {"error": "not_found"}))
        self.assertIsNone(self.store.role_of(self.lab, self.ada))
        # The Owner role is never given this way either.
        status, answer = self.add({"email": "ada@example.org", "role": "owner"})
        self.assertEqual(status, 403)


class BatchedReadinessTests(_Base):
    """
    A page of Projects is judged in a fixed number of queries, with exactly the
    answer each Project gets alone and the one the Controller gives its members.
    """

    def access(self, providers: str) -> ExecutionAccess:
        authority = (
            DatabaseProviderApprovals(self.db)
            if providers == "database"
            else AllowedProjects([str(self.listed), str(self.revoked)], revocations=self.approvals)
        )
        return ExecutionAccess(
            self.db, authority, provider_id="nano", platform_id=self.nano.id, audit=self.audit
        )

    def setUp(self):
        super().setUp()
        self.nano = self.platform("nano")
        self.other = self.platform("f1")
        self.accounts.register_account(self.nano.id, "chem", **OPS)
        self.accounts.register_account(self.other.id, "chem", **OPS)
        self.owner = self.user("owner")
        made = {
            name: owned_project(self.projects, self.owner, name).id
            for name in ("ready", "no_provider", "no_platform", "no_account", "elsewhere")
        }
        self.ids = list(made.values())

        def approve(pid):
            self.approvals.approve("nano", pid, **OPS)

        def grant(pid):
            self.platforms.grant_project(self.nano.id, pid, **OPS)

        def link(pid, platform=self.nano.id):
            self.accounts.link_project(pid, platform, "chem", modes=["A"], default=True, **OPS)

        for name, pid in made.items():
            if name != "no_provider":
                approve(pid)
            if name not in ("no_platform", "elsewhere"):
                grant(pid)
            if name not in ("no_account", "no_platform", "elsewhere"):
                link(pid)
        # Its default account is on another Platform: nothing resolves on this one.
        self.platforms.grant_project(self.other.id, made["elsewhere"], **OPS)
        link(made["elsewhere"], self.other.id)
        # Environment mode: one listed, one listed but revoked, the rest unlisted.
        self.listed, self.revoked = made["ready"], made["no_account"]
        self.approvals.revoke("nano", self.revoked, **OPS)
        self.made = made

    def check(self, providers: str, expected: dict[str, tuple[str, ...]]):
        access = self.access(providers)
        batch = access.projects_readiness(browser(self.root), self.ids)
        assert batch is not None
        self.assertEqual({n: batch[pid] for n, pid in self.made.items()}, expected)
        # Each alone: a batch of one.
        for pid in self.ids:
            self.assertEqual(access.project_readiness(browser(self.root), pid), batch[pid])
        # And the Controller's own eligibility for the Owner (who may submit), by
        # its separate per-Project path, less the role it adds.
        mine = {e.id: e.reasons for e in access.project_eligibility(browser(self.owner))}
        for pid in self.ids:
            self.assertEqual(tuple(r for r in mine[pid] if r != "role"), batch[pid])

    def test_database_approvals(self):
        self.check(
            "database",
            {
                "ready": (),
                "no_provider": ("provider",),
                "no_platform": ("platform", "account"),
                # Approved, then the revocation above (environment mode's case).
                "no_account": ("provider", "account"),
                "elsewhere": ("platform", "account"),
            },
        )

    def test_environment_allow_list_and_recorded_revocation(self):
        self.check(
            "environment",
            {
                "ready": (),
                "no_provider": ("provider",),
                "no_platform": ("provider", "platform", "account"),
                "no_account": ("provider", "account"),
                "elsewhere": ("provider", "platform", "account"),
            },
        )

    def test_queries_do_not_grow_with_the_page(self):
        statements = 0
        original = psycopg.Cursor.execute

        def counting(cursor, *args, **kwargs):
            nonlocal statements
            statements += 1
            return original(cursor, *args, **kwargs)

        def count(run) -> int:
            nonlocal statements
            statements = 0
            with mock.patch.object(psycopg.Cursor, "execute", counting):
                run()
            return statements

        who = browser(self.root)
        for providers in ("database", "environment"):
            access = self.access(providers)
            few = count(lambda a=access: a.projects_readiness(who, self.ids[:2]))
            all_ = count(lambda a=access: a.projects_readiness(who, self.ids))
            alone = count(lambda a=access: [a.project_readiness(who, p) for p in self.ids])
            self.assertEqual(few, all_, providers)
            self.assertGreater(alone, all_, providers)
