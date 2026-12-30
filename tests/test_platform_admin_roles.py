"""Managing `platform_admin` through Nest: the Web Console's role management (#137).

- `RoleServiceTests`: `authz.AdminService.grant_platform_admin` and
  `revoke_platform_admin` against a real PostgreSQL: who may change roles, the
  conservative policy (no self changes, no disabled or missing grantee, never the
  last active administrator), duplicates, audit attribution, and that a role
  grants nothing else.
- `RoleConcurrencyTests`: concurrent opposite revocations and an actor revoked
  while their change waits, serialized deterministically on the role-change lock.
- `RoleHTTPTests`: the `/api/admin/users/<id>/platform-admin/...` and
  `/role-events` routes over real HTTP: authentication, expired, revoked and
  disabled sessions, CLI and service tokens, CSRF, validation, and a stale
  administrator session losing privileged access at its next request.
"""

import io
import os
import threading
import time
import uuid
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from unittest import mock

import psycopg
from admin_fixture import owned_project
from postgres_fixture import connect
from test_privileged_api import OPS, AdminHTTPTests, _Base, browser

from nest.authz import LastPlatformAdminError, Principal
from nest.authz.admin import ROLE_CHANGE_LOCK
from nest.authz.policy import Action
from nest.db import UserNotActiveError, UserNotFoundError, audit_events, bootstrap_state
from nest.db.cli import main as nest_db

# Rows a platform role must never create or change: Project roles, Platform grants,
# Slurm accounts and links, Provider approvals, HPC authority and service principals.
COMPUTE_TABLES = (
    "project_memberships",
    "organization_memberships",
    "hpc_platform_project_grants",
    "project_platform_accounts",
    "provider_project_approvals",
    "hpc_account_bindings",
    "service_principal_grants",
    "user_sessions",
)


class _RoleBase(_Base):
    def roles(self, user_id: uuid.UUID) -> set[str]:
        return self.identities.platform_roles(user_id)

    def role_events(self, user_id: uuid.UUID):
        return list(reversed(audit_events(self.db, target_user_id=user_id)))

    def snapshot(self) -> dict[str, int]:
        return {t: self.sql(f"SELECT count(*) FROM {t}")[0][0] for t in COMPUTE_TABLES}

    def assignments(self) -> list[tuple]:
        return self.sql(
            "SELECT user_id, role FROM platform_role_assignments ORDER BY user_id, role"
        )


class RoleServiceTests(_RoleBase):
    def test_admin_grants_and_revokes_another_users_role_with_audit_attribution(self):
        bob = self.user("bob")
        pid = owned_project(self.projects, self.user("owner"), "lab").id
        sessions = self.sql("SELECT count(*) FROM user_sessions")
        before = self.snapshot()
        service = self.admin_service

        granted = service.grant_platform_admin(browser(self.root), bob, reason="  on call  ")
        self.assertTrue(granted.changed)
        self.assertEqual(granted.user.id, bob)
        self.assertEqual(granted.user.platform_roles, ("platform_admin",))
        self.assertEqual(self.roles(bob), {"platform_admin"})
        # Effective at the next check, with no new sign-in.
        self.assertIn(bob, {u.id for u in service.list_users(browser(bob)).items})

        revoked = service.revoke_platform_admin(browser(self.root), bob, reason="rotation ended")
        self.assertTrue(revoked.changed)
        self.assertEqual(revoked.user.platform_roles, ())
        self.assertEqual(self.roles(bob), set())
        self.denied(lambda: service.list_users(browser(bob)), "platform_admin_required")

        # The platform audit log: the browser actor, never a self-declared operator name.
        events = self.role_events(bob)
        self.assertEqual(
            [(e.event, e.role, e.actor_user_id, e.actor_operator, e.reason) for e in events],
            [
                ("platform_role_granted", "platform_admin", self.root, None, "on call"),
                ("platform_role_revoked", "platform_admin", self.root, None, "rotation ended"),
            ],
        )
        self.assertTrue(all(e.database_role for e in events))
        # The same changes in the hash-chained security audit log, for the User's activity.
        security = [
            (e.event, e.outcome, e.actor_user_id, e.target_user_id, e.note)
            for e in reversed(self.audit.events(target_user_id=bob, limit=50))
            if e.event.startswith("admin.platform_role.")
        ]
        self.assertEqual(
            security,
            [
                ("admin.platform_role.grant", "succeeded", self.root, bob, "on call"),
                ("admin.platform_role.revoke", "succeeded", self.root, bob, "rotation ended"),
            ],
        )
        self.assertTrue(self.audit.verify().intact)
        # Nothing else changed: no Project role, compute grant, account or session.
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), sessions)
        self.assertIsNone(self.store.role_of(pid, bob))
        # The history readback, newest first.
        history = service.platform_role_history(browser(self.root), bob)
        self.assertEqual(
            [e.event for e in history], ["platform_role_revoked", "platform_role_granted"]
        )

    def test_a_granted_administrator_gets_no_project_role_or_compute(self):
        bob = self.user("bob")
        nano = self.platform()
        pid = owned_project(self.projects, self.user("owner"), "lab").id
        self.platforms.grant_project(nano.id, pid, **OPS)
        before = self.snapshot()
        self.admin_service.grant_platform_admin(browser(self.root), bob, reason="r")
        self.assertEqual(self.snapshot(), before)
        authorizer = self.projects.authorizer
        self.assertEqual(
            authorizer.check(browser(bob), Action.PROJECT_READ, pid).reason, "not_a_member"
        )
        self.assertIsNone(self.approvals.get("nano", pid))
        self.assertEqual(self.platforms.granted_projects(nano.id), [pid])

    def test_duplicate_requests_change_and_audit_nothing(self):
        bob = self.admin("bob")
        carol = self.user("carol")
        events = self.sql("SELECT count(*) FROM platform_audit_events")
        same = self.admin_service.grant_platform_admin(browser(self.root), bob, reason="again")
        self.assertFalse(same.changed)
        self.assertEqual(same.user.platform_roles, ("platform_admin",))
        none = self.admin_service.revoke_platform_admin(browser(self.root), carol, reason="again")
        self.assertFalse(none.changed)
        self.assertEqual(self.sql("SELECT count(*) FROM platform_audit_events"), events)
        self.assertFalse(
            [e for e in self.audit.events(limit=100) if e.event.startswith("admin.platform_role.")]
        )

    def test_only_an_active_platform_admin_through_a_browser_may_change_roles(self):
        target = self.user("target")
        other_admin = self.admin("other")
        alice = self.user("alice")
        owner = self.user("owner")
        project_admin = self.user("padmin")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, project_admin, "admin")
        disabled = self.admin("disabled")
        self.identities.set_user_status(disabled, "disabled")
        revoked = self.admin("revoked")
        self.identities.revoke_platform_role(revoked, **OPS)
        before = self.assignments()
        service = self.admin_service
        for name, who, reason in (
            ("ordinary user", browser(alice), "platform_admin_required"),
            ("Project Owner", browser(owner), "platform_admin_required"),
            ("Project Admin", browser(project_admin), "platform_admin_required"),
            ("disabled administrator", browser(disabled), "platform_admin_required"),
            ("revoked administrator", browser(revoked), "platform_admin_required"),
            ("administrator's CLI session", Principal(self.root, "cli"), "browser_only"),
            (
                "administrator's scoped CLI session",
                Principal(self.root, "cli", frozenset({"projects:read", "jobs:run"})),
                "browser_only",
            ),
        ):
            for change, subject in (
                (service.grant_platform_admin, target),
                (service.revoke_platform_admin, other_admin),
            ):
                with self.subTest(name, change=change.__name__):
                    # No reason given: authorization is decided first, as elsewhere.
                    self.denied(lambda c=change, w=who, s=subject: c(w, s, reason=None), reason)
                    self.denied(lambda c=change, w=who, s=subject: c(w, s, reason="r"), reason)
        self.assertEqual(self.assignments(), before)
        refusals = [
            e
            for e in self.audit.events(limit=200)
            if e.event.startswith("admin.platform_role.") and e.outcome == "denied"
        ]
        self.assertEqual(
            {e.actor_user_id for e in refusals},
            {alice, owner, project_admin, disabled, revoked, self.root},
        )
        self.assertEqual({e.details.get("role") for e in refusals}, {"platform_admin"})

    def test_self_changes_are_refused_and_left_to_the_operator(self):
        other = self.admin("other")
        before = self.assignments()
        for change in (
            self.admin_service.grant_platform_admin,
            self.admin_service.revoke_platform_admin,
        ):
            with self.subTest(change.__name__):
                self.denied(
                    lambda c=change: c(browser(self.root), self.root, reason="r"),
                    "self_role_change",
                )
                # Also by a string ID in another spelling.
                self.denied(
                    lambda c=change: c(browser(other), str(other).upper(), reason="r"),
                    "self_role_change",
                )
        self.assertEqual(self.assignments(), before)
        denied = [e for e in self.audit.events(limit=50) if e.reason == "self_role_change"]
        self.assertEqual(len(denied), 4)

    def test_invalid_targets_and_reasons(self):
        bob = self.user("bob")
        disabled = self.user("disabled")
        self.identities.set_user_status(disabled, "disabled")
        dormant = self.admin("dormant")
        self.identities.set_user_status(dormant, "disabled")
        root = browser(self.root)
        service = self.admin_service
        before = self.assignments()
        with self.assertRaises(UserNotFoundError):
            service.grant_platform_admin(root, uuid.uuid4(), reason="r")
        with self.assertRaises(UserNotFoundError):
            service.revoke_platform_admin(root, uuid.uuid4(), reason="r")
        with self.assertRaises(UserNotActiveError):
            service.grant_platform_admin(root, disabled, reason="r")
        for bad in ("not-a-uuid", ""):
            with self.subTest(user_id=bad), self.assertRaises(ValueError):
                service.grant_platform_admin(root, bad, reason="r")
        for reason in (None, "", "   ", "x" * 1001):
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                service.grant_platform_admin(root, bob, reason=reason)
        self.assertEqual(self.assignments(), before)
        # A disabled User's dormant assignment can be cleaned up; it was not effective.
        self.assertTrue(service.revoke_platform_admin(root, dormant, reason="offboarded").changed)
        self.assertEqual(
            self.sql("SELECT count(*) FROM platform_role_assignments WHERE user_id = %s", dormant),
            [(0,)],
        )

    def test_the_last_active_administrator_is_never_removed(self):
        """The caller is always another active administrator, so this holds by
        construction; the explicit check is exercised by pretending the caller passed."""
        alice = self.user("alice")
        with (
            mock.patch("nest.authz.admin.is_platform_admin", return_value=True),
            self.assertRaises(LastPlatformAdminError),
        ):
            self.admin_service.revoke_platform_admin(browser(alice), self.root, reason="r")
        self.assertEqual(self.roles(self.root), {"platform_admin"})
        # A disabled administrator does not count as one that remains.
        dormant = self.admin("dormant")
        self.identities.set_user_status(dormant, "disabled")
        with (
            mock.patch("nest.authz.admin.is_platform_admin", return_value=True),
            self.assertRaises(LastPlatformAdminError),
        ):
            self.admin_service.revoke_platform_admin(browser(alice), self.root, reason="r")
        self.assertEqual(self.roles(self.root), {"platform_admin"})

    def test_bootstrap_and_cli_recovery_are_unchanged(self):
        state = bootstrap_state(self.db)
        bob = self.user("bob")
        self.admin_service.grant_platform_admin(browser(self.root), bob, reason="r")
        self.admin_service.revoke_platform_admin(browser(bob), self.root, reason="r")
        # Revoking never reopens the bootstrap.
        self.assertEqual(bootstrap_state(self.db), state)
        # The operator CLI still recovers, including what the web refuses.
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, {"NEST_DATABASE_URL": self.url}),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = nest_db(
                [
                    "admin",
                    "grant",
                    "--user-id",
                    str(self.root),
                    "--operator",
                    "ops",
                    "--reason",
                    "recovery",
                ]
            )
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(self.roles(self.root), {"platform_admin"})
        last = self.role_events(self.root)[-1]
        self.assertEqual(
            (last.event, last.actor_operator, last.actor_user_id),
            ("platform_role_granted", "ops", None),
        )


class RoleConcurrencyTests(_RoleBase):
    def hold_lock(self) -> psycopg.Connection:
        conn = connect(self.url)
        self.addCleanup(conn.close)
        conn.execute("SELECT pg_advisory_lock(%s)", (ROLE_CHANGE_LOCK,))
        return conn

    def wait_for_waiters(self, count: int):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            waiting = self.sql(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
                "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
            )[0][0]
            if waiting >= count:
                return
            time.sleep(0.01)
        self.fail(f"expected {count} role changes waiting on the role-change lock")

    def in_background(self, call):
        outcome: dict[str, object] = {}

        def run():
            try:
                outcome["result"] = call()
            except Exception as exc:  # noqa: BLE001 - reported to the test
                outcome["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 30)
        return thread, outcome

    def test_concurrent_opposite_revocations_leave_one_administrator(self):
        other = self.admin("other")
        service = self.admin_service
        for _ in range(3):
            # Fresh state each round: both are administrators.
            for user in (self.root, other):
                self.identities.grant_platform_role(user, **OPS)
            lock = self.hold_lock()
            a = self.in_background(
                lambda: service.revoke_platform_admin(browser(self.root), other, reason="a")
            )
            b = self.in_background(
                lambda: service.revoke_platform_admin(browser(other), self.root, reason="b")
            )
            self.wait_for_waiters(2)
            lock.execute("SELECT pg_advisory_unlock(%s)", (ROLE_CHANGE_LOCK,))
            for thread, _ in (a, b):
                thread.join(30)
                self.assertFalse(thread.is_alive())
            outcomes = [o for _, o in (a, b)]
            succeeded = [o for o in outcomes if "result" in o]
            refused = [o["error"] for o in outcomes if "error" in o]
            self.assertEqual(len(succeeded), 1, outcomes)
            self.assertEqual(len(refused), 1, outcomes)
            self.assertEqual(getattr(refused[0], "reason", None), "platform_admin_required")
            remaining = [u for u in (self.root, other) if self.roles(u) == {"platform_admin"}]
            self.assertEqual(len(remaining), 1)

    def test_an_actor_revoked_while_waiting_is_refused(self):
        bob = self.admin("bob")
        carol = self.admin("carol")
        lock = self.hold_lock()
        thread, outcome = self.in_background(
            lambda: self.admin_service.revoke_platform_admin(browser(bob), carol, reason="r")
        )
        self.wait_for_waiters(1)
        # The operator removes bob's role meanwhile; bob's change must not go through.
        self.identities.revoke_platform_role(bob, **OPS)
        lock.execute("SELECT pg_advisory_unlock(%s)", (ROLE_CHANGE_LOCK,))
        thread.join(30)
        self.assertEqual(getattr(outcome.get("error"), "reason", None), "platform_admin_required")
        self.assertEqual(self.roles(carol), {"platform_admin"})

    def test_an_actor_disabled_while_waiting_is_refused(self):
        bob = self.admin("bob")
        target = self.user("target")
        lock = self.hold_lock()
        thread, outcome = self.in_background(
            lambda: self.admin_service.grant_platform_admin(browser(bob), target, reason="r")
        )
        self.wait_for_waiters(1)
        self.identities.set_user_status(bob, "disabled")
        lock.execute("SELECT pg_advisory_unlock(%s)", (ROLE_CHANGE_LOCK,))
        thread.join(30)
        self.assertEqual(getattr(outcome.get("error"), "reason", None), "platform_admin_required")
        self.assertEqual(self.roles(target), set())

    def test_concurrent_grant_and_target_disable_never_grants_a_disabled_user(self):
        target = self.user("target")
        lock = self.hold_lock()
        thread, outcome = self.in_background(
            lambda: self.admin_service.grant_platform_admin(browser(self.root), target, reason="r")
        )
        self.wait_for_waiters(1)
        self.identities.set_user_status(target, "disabled")
        lock.execute("SELECT pg_advisory_unlock(%s)", (ROLE_CHANGE_LOCK,))
        thread.join(30)
        self.assertIsInstance(outcome.get("error"), UserNotActiveError)
        self.assertEqual(
            self.sql("SELECT count(*) FROM platform_role_assignments WHERE user_id = %s", target),
            [(0,)],
        )


class RoleHTTPTests(AdminHTTPTests, _RoleBase):
    def grant_path(self, user_id, action: str = "grant") -> str:
        return f"/api/admin/users/{user_id}/platform-admin/{action}"

    def test_admin_grants_and_revokes_over_http_with_readback(self):
        bob = self.user("bob")
        r = self.token(self.root)
        status, answer = self.call(
            "POST", self.grant_path(bob), cookie=r, body={"reason": "incident lead"}
        )
        self.assertEqual(status, 200, answer)
        self.assertTrue(answer["changed"])
        self.assertEqual(answer["user"]["platform_roles"], ["platform_admin"])
        self.assertEqual(answer["user"]["id"], str(bob))
        # Duplicate: no change.
        status, again = self.call(
            "POST", self.grant_path(bob), cookie=r, body={"reason": "incident lead"}
        )
        self.assertEqual((status, again["changed"]), (200, False))
        status, user = self.call("GET", f"/api/admin/users/{bob}", cookie=r)
        self.assertEqual(user["platform_roles"], ["platform_admin"])
        status, history = self.call("GET", f"/api/admin/users/{bob}/role-events", cookie=r)
        self.assertEqual(status, 200)
        [event] = history["events"]
        self.assertEqual(
            {
                k: event[k]
                for k in (
                    "event",
                    "role",
                    "target_user_id",
                    "actor_user_id",
                    "actor_operator",
                    "reason",
                )
            },
            {
                "event": "platform_role_granted",
                "role": "platform_admin",
                "target_user_id": str(bob),
                "actor_user_id": str(self.root),
                "actor_operator": None,
                "reason": "incident lead",
            },
        )
        status, answer = self.call(
            "POST", self.grant_path(bob, "revoke"), cookie=r, body={"reason": "done"}
        )
        self.assertEqual(
            (status, answer["changed"], answer["user"]["platform_roles"]), (200, True, [])
        )
        status, audit = self.call(
            "GET", f"/api/admin/audit?target_user_id={bob}&changes=true", cookie=r
        )
        self.assertEqual(
            [e["event"] for e in audit["events"] if e["event"].startswith("admin.platform_role")],
            ["admin.platform_role.revoke", "admin.platform_role.grant"],
        )

    def test_stale_admin_session_loses_privileged_access_at_its_next_request(self):
        bob = self.admin("bob")
        b = self.token(bob)
        self.assertEqual(self.call("GET", "/api/admin/users?limit=1", cookie=b)[0], 200)
        r = self.token(self.root)
        status, _ = self.call(
            "POST", self.grant_path(bob, "revoke"), cookie=r, body={"reason": "r"}
        )
        self.assertEqual(status, 200)
        # Same session, no new sign-in: refused at once, and nothing else is ended.
        self.assertEqual(
            self.call("GET", "/api/admin/users?limit=1", cookie=b),
            (403, {"error": "forbidden", "reason": "platform_admin_required"}),
        )
        status, _ = self.call(
            "POST", self.grant_path(self.root, "revoke"), cookie=b, body={"reason": "r"}
        )
        self.assertEqual(status, 403)
        self.assertEqual(self.call("GET", "/api/projects", cookie=b)[0], 200)
        # And granted again: privileged at the next request, same session.
        self.call("POST", self.grant_path(bob), cookie=r, body={"reason": "back"})
        self.assertEqual(self.call("GET", "/api/admin/users?limit=1", cookie=b)[0], 200)

    def test_refusals_change_nothing(self):
        bob = self.user("bob")
        other = self.admin("other")
        disabled = self.user("disabled")
        self.identities.set_user_status(disabled, "disabled")
        alice = self.user("alice")
        owner = self.user("owner")
        owned_project(self.projects, owner, "lab")
        r = self.token(self.root)
        expired_admin = self.admin("expired")
        expired = self.token(expired_admin)
        now = datetime.now(UTC)
        self.sql(
            "UPDATE user_sessions SET created_at = %s, expires_at = %s WHERE user_id = %s",
            now - timedelta(hours=2),
            now - timedelta(minutes=1),
            expired_admin,
        )
        self.sql(
            "DELETE FROM session_access_tokens WHERE session_id IN (SELECT id FROM user_sessions WHERE user_id = %s)",
            expired_admin,
        )
        revoked_admin = self.admin("revokedsession")
        revoked = self.token(revoked_admin)
        self.identities.revoke_user_sessions(revoked_admin)
        disabled_admin = self.admin("disabledadmin")
        disabled_token = self.token(disabled_admin)
        self.identities.set_user_status(disabled_admin, "disabled")
        cli = self.token(self.root, kind="cli", scope="projects:read jobs:run")
        before = self.assignments()
        cases = [
            ("unauthenticated", {}, self.grant_path(bob), {"reason": "r"}, 401, "unauthenticated"),
            (
                "ordinary user",
                {"cookie": self.token(alice)},
                self.grant_path(bob),
                {"reason": "r"},
                403,
                "platform_admin_required",
            ),
            (
                "Project Owner",
                {"cookie": self.token(owner)},
                self.grant_path(bob),
                {"reason": "r"},
                403,
                "platform_admin_required",
            ),
            (
                "expired session",
                {"cookie": expired},
                self.grant_path(bob),
                {"reason": "r"},
                401,
                "unauthenticated",
            ),
            (
                "revoked session",
                {"cookie": revoked},
                self.grant_path(bob),
                {"reason": "r"},
                401,
                "unauthenticated",
            ),
            (
                "disabled administrator",
                {"cookie": disabled_token},
                self.grant_path(bob),
                {"reason": "r"},
                401,
                "unauthenticated",
            ),
            (
                "administrator CLI token",
                {"bearer": cli},
                self.grant_path(bob),
                {"reason": "r"},
                403,
                "browser_only",
            ),
            (
                "service token",
                {"bearer": "nest_svc_" + "x" * 40},
                self.grant_path(bob),
                {"reason": "r"},
                401,
                "unauthenticated",
            ),
            (
                "cross-origin",
                {"cookie": r, "origin": False},
                self.grant_path(bob),
                {"reason": "r"},
                403,
                None,
            ),
            (
                "self grant",
                {"cookie": r},
                self.grant_path(self.root),
                {"reason": "r"},
                403,
                "self_role_change",
            ),
            (
                "self revoke",
                {"cookie": r},
                self.grant_path(self.root, "revoke"),
                {"reason": "r"},
                403,
                "self_role_change",
            ),
            ("missing reason", {"cookie": r}, self.grant_path(bob), {}, 400, "invalid_request"),
            (
                "blank reason",
                {"cookie": r},
                self.grant_path(bob),
                {"reason": "  "},
                400,
                "invalid_request",
            ),
            (
                "reason not text",
                {"cookie": r},
                self.grant_path(bob),
                {"reason": 5},
                400,
                "invalid_request",
            ),
            (
                "unknown User",
                {"cookie": r},
                self.grant_path(uuid.uuid4()),
                {"reason": "r"},
                404,
                "user_not_found",
            ),
            (
                "disabled User",
                {"cookie": r},
                self.grant_path(disabled),
                {"reason": "r"},
                409,
                "user_not_active",
            ),
            (
                "not a UUID",
                {"cookie": r},
                "/api/admin/users/nope/platform-admin/grant",
                {"reason": "r"},
                404,
                "not_found",
            ),
            (
                "unknown role",
                {"cookie": r},
                f"/api/admin/users/{bob}/org-admin/grant",
                {"reason": "r"},
                404,
                None,
            ),
            (
                "unknown action",
                {"cookie": r},
                self.grant_path(bob, "toggle"),
                {"reason": "r"},
                404,
                None,
            ),
        ]
        for name, auth, path, body, status, error in cases:
            with self.subTest(name):
                got, answer = self.call("POST", path, body=body, **auth)
                self.assertEqual(got, status, answer)
                if error in (
                    "unauthenticated",
                    "invalid_request",
                    "user_not_found",
                    "user_not_active",
                    "not_found",
                ):
                    self.assertEqual(answer.get("error"), error)
                elif error is not None:
                    self.assertEqual(answer.get("reason"), error)
        # GET is not a change, and the change routes take only POST.
        self.assertEqual(self.call("GET", self.grant_path(bob), cookie=r)[0], 405)
        self.assertEqual(self.assignments(), before)
        self.assertIn(other, {row[0] for row in before})

    def test_role_events_require_an_administrator(self):
        bob = self.user("bob")
        status, answer = self.call(
            "GET", f"/api/admin/users/{bob}/role-events", cookie=self.token(bob)
        )
        self.assertEqual((status, answer.get("reason")), (403, "platform_admin_required"))
        status, answer = self.call(
            "GET", f"/api/admin/users/{uuid.uuid4()}/role-events", cookie=self.token(self.root)
        )
        self.assertEqual(status, 404)
