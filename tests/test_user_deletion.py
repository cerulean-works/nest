"""Deleting a User through Nest: the Web Console's user offboarding (#139).

- `DeletionServiceTests`: `authz.AdminService.delete_user` and `deletion_impact`
  against a real PostgreSQL: who may delete, the conservative policy (no self
  deletion, never the last active administrator, never a required Owner or the
  last active org_admin), what is revoked, what is kept, audit attribution,
  finality (0024) and the directory.
- `DeletionConcurrencyTests`: a deletion racing role changes (#137), an ownership
  transfer and a session refresh, serialized deterministically.
- `DeletionHTTPTests`: `/api/admin/users/<id>/deletion-impact` and `/delete` over
  real HTTP: authentication, CLI and service tokens, CSRF, validation, and the
  deleted User's sessions refused at once.
"""

import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest import mock

import psycopg
import test_privileged_api
from admin_fixture import owned_project
from postgres_fixture import connect
from test_privileged_api import OPS, _Base, browser

from nest.authz import (
    LastPlatformAdminError,
    OrganizationRuleError,
    OrganizationService,
    Principal,
    UserDeletionBlockedError,
)
from nest.authz.admin import ROLE_CHANGE_LOCK, AdminService
from nest.authz.policy import Action
from nest.db import (
    DatabaseError,
    InvitationStore,
    InvitationUnavailableError,
    SessionRefreshError,
    SessionStore,
    UserDeletedError,
    UserNotActiveError,
    UserNotFoundError,
    audit_events,
    hash_token,
)

# Rows deleting a User must never create, change or remove.
KEPT_TABLES = (
    "users",
    "user_identities",
    "projects",
    "project_memberships",
    "organization_memberships",
    "project_email_invitations",
    "project_invite_links",
    "hpc_platform_project_grants",
    "project_platform_accounts",
    "provider_project_approvals",
    "hpc_account_bindings",
    "service_principals",
    "service_principal_grants",
    "executions",
    "execution_attempts",
    "security_audit_events",
)


class _DeletionBase(_Base):
    def session(self, user_id: uuid.UUID, kind: str = "browser") -> uuid.UUID:
        return self.identities.create_session(
            user_id,
            kind=kind,
            token_hash=hash_token(uuid.uuid4().hex),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scope="jobs:run" if kind == "cli" else None,
        ).id

    def status(self, user_id: uuid.UUID) -> str:
        user = self.identities.get_user(user_id)
        assert user is not None
        return user.status

    def live_sessions(self, user_id: uuid.UUID) -> int:
        return self.sql(
            "SELECT count(*) FROM user_sessions WHERE user_id = %s AND revoked_at IS NULL",
            user_id,
        )[0][0]

    def counts(self, *tables: str) -> dict[str, int]:
        return {t: self.sql(f"SELECT count(*) FROM {t}")[0][0] for t in tables}

    def delete(self, target: uuid.UUID, actor: uuid.UUID | None = None, reason="offboarded"):
        return self.admin_service.delete_user(browser(actor or self.root), target, reason=reason)

    def invite(self, pid: uuid.UUID, issuer: uuid.UUID, email: str, ttl: float = 3600):
        return InvitationStore(self.db).create_email_invitation(
            pid,
            email,
            "member",
            invited_by_user_id=issuer,
            token_hash=hash_token(uuid.uuid4().hex),
            ttl_seconds=ttl,
        )

    def link(self, pid: uuid.UUID, creator: uuid.UUID, max_uses: int = 5):
        return InvitationStore(self.db).create_invite_link(
            pid,
            "viewer",
            created_by_user_id=creator,
            token_hash=hash_token(uuid.uuid4().hex),
            ttl_seconds=3600,
            max_uses=max_uses,
        )


class DeletionServiceTests(_DeletionBase):
    def test_admin_deletes_a_user_revoking_access_and_keeping_history(self):
        owner = self.user("owner")
        bob = self.admin("bob")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "admin")
        self.session(bob)
        self.session(bob, "cli")
        kept = self.counts(*KEPT_TABLES[1:-1])

        impact = self.admin_service.deletion_impact(browser(self.root), bob)
        self.assertEqual(impact.blockers, ())
        self.assertEqual((impact.project_memberships, impact.active_sessions), (1, 2))
        self.assertEqual(impact.owned_projects, ())

        deleted = self.delete(bob, reason="  left the lab  ")
        self.assertTrue(deleted.changed)
        self.assertEqual(deleted.revoked_sessions, 2)
        self.assertEqual(deleted.user.status, "deleted")
        self.assertIsNotNone(deleted.user.deleted_at)
        self.assertIsNotNone(deleted.user.disabled_at)
        # Their platform role ends; every session is revoked with its tokens.
        self.assertEqual(deleted.user.platform_roles, ())
        self.assertEqual(self.identities.platform_roles(bob), set())
        self.assertEqual(self.live_sessions(bob), 0)
        self.assertEqual(
            self.sql("SELECT DISTINCT revoked_reason FROM user_sessions WHERE user_id = %s", bob),
            [("user_deleted",)],
        )
        self.assertEqual(
            self.sql(
                "SELECT count(*) FROM session_access_tokens t JOIN user_sessions s "
                "ON s.id = t.session_id WHERE s.user_id = %s",
                bob,
            ),
            [(0,)],
        )
        # Nothing else is removed: memberships stay for history, granting nothing.
        self.assertEqual(self.counts(*KEPT_TABLES[1:-1]), kept)
        self.assertEqual(self.store.role_of(pid, bob), "admin")
        self.assertEqual(
            self.projects.authorizer.check(browser(bob), Action.PROJECT_READ, pid).allowed,
            False,
        )
        self.denied(lambda: self.admin_service.list_users(browser(bob)), "platform_admin_required")
        self.assertEqual(
            [m.user_id for m in self.projects.members(browser(owner), pid)].count(bob), 1
        )
        # Audit: the deletion and the ended role, with the browser actor and the reason.
        [event] = [
            e for e in self.audit.events(target_user_id=bob, limit=50) if e.event == "user.deleted"
        ]
        self.assertEqual(
            (event.actor_user_id, event.actor_operator, event.note, event.outcome),
            (self.root, None, "left the lab", "succeeded"),
        )
        [revoked] = [
            e
            for e in audit_events(self.db, target_user_id=bob)
            if e.event == "platform_role_revoked"
        ]
        self.assertEqual((revoked.actor_user_id, revoked.reason), (self.root, "left the lab"))
        self.assertTrue(self.audit.verify().intact)

    def test_impact_counts_every_session_the_deletion_revokes(self):
        # An idle session past its refresh expiry is still unrevoked: the deletion revokes
        # it and records session.revoked, so the preview counts it too.
        bob = self.user("bob")
        self.session(bob)
        idle = self.session(bob)
        self.sql(
            "UPDATE user_sessions SET created_at = now() - interval '2 days', "
            "expires_at = now() - interval '1 day' WHERE id = %s",
            idle,
        )
        ended = self.session(bob)
        self.identities.revoke_session(ended, reason="logout")

        impact = self.admin_service.deletion_impact(browser(self.root), bob)
        self.assertEqual(impact.active_sessions, 2)
        deleted = self.delete(bob)
        self.assertEqual(deleted.revoked_sessions, 2)
        recorded = [
            e
            for e in self.audit.events(target_user_id=bob, limit=50)
            if e.event == "session.revoked" and e.reason == "user_deleted"
        ]
        self.assertEqual(len(recorded), impact.active_sessions)

    def test_directory_hides_deleted_users_and_lists_them_as_history(self):
        bob = self.user("bob")
        carol = self.user("carol")
        self.delete(bob)
        listed = {u.id for u in self.admin_service.list_users(browser(self.root)).items}
        self.assertNotIn(bob, listed)
        self.assertIn(carol, listed)
        found = self.admin_service.list_users(browser(self.root), search="bob").items
        self.assertEqual(found, [])
        by_email = self.admin_service.list_users(browser(self.root), email="bob@example.com")
        self.assertEqual(by_email.items, [])
        history = self.admin_service.list_users(browser(self.root), deleted=True).items
        self.assertEqual([u.id for u in history], [bob])
        # Still readable on their own page.
        self.assertEqual(self.admin_service.get_user(browser(self.root), bob).status, "deleted")

    def test_repeated_deletion_changes_and_audits_nothing(self):
        bob = self.user("bob")
        self.delete(bob)
        before = self.counts("security_audit_events", "platform_audit_events")
        again = self.delete(bob, reason="again")
        self.assertFalse(again.changed)
        self.assertEqual(again.revoked_sessions, 0)
        self.assertEqual(again.user.status, "deleted")
        self.assertEqual(self.counts("security_audit_events", "platform_audit_events"), before)

    def test_disabled_users_can_be_deleted_keeping_when_they_were_disabled(self):
        bob = self.user("bob")
        disabled = self.identities.set_user_status(bob, "disabled")
        deleted = self.delete(bob)
        self.assertTrue(deleted.changed)
        self.assertEqual(deleted.user.disabled_at, disabled.disabled_at)

    def test_only_an_active_platform_admin_through_a_browser_may_delete(self):
        target = self.user("target")
        alice = self.user("alice")
        owner = self.user("owner")
        project_admin = self.user("padmin")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, project_admin, "admin")
        disabled = self.admin("disabled")
        self.identities.set_user_status(disabled, "disabled")
        revoked = self.admin("revoked")
        self.identities.revoke_platform_role(revoked, **OPS)
        gone = self.admin("gone")
        self.delete(gone)
        service = self.admin_service
        for name, who, reason in (
            ("ordinary user", browser(alice), "platform_admin_required"),
            ("Project Owner", browser(owner), "platform_admin_required"),
            ("Project Admin", browser(project_admin), "platform_admin_required"),
            ("disabled administrator", browser(disabled), "platform_admin_required"),
            ("revoked administrator", browser(revoked), "platform_admin_required"),
            ("deleted administrator", browser(gone), "platform_admin_required"),
            ("administrator's CLI session", Principal(self.root, "cli"), "browser_only"),
            (
                "administrator's scoped CLI session",
                Principal(self.root, "cli", frozenset({"projects:read", "jobs:run"})),
                "browser_only",
            ),
        ):
            with self.subTest(name):
                self.denied(lambda w=who: service.delete_user(w, target, reason=None), reason)
                self.denied(lambda w=who: service.delete_user(w, target, reason="r"), reason)
                self.denied(lambda w=who: service.deletion_impact(w, target), reason)
        self.assertEqual(self.status(target), "active")
        refusals = [
            e
            for e in self.audit.events(limit=200)
            if e.event == "admin.user.delete" and e.outcome == "denied"
        ]
        self.assertEqual(
            {e.actor_user_id for e in refusals},
            {alice, owner, project_admin, disabled, revoked, gone, self.root},
        )
        self.assertEqual({e.details.get("target") for e in refusals}, {str(target)})

    def test_self_deletion_is_refused(self):
        other = self.admin("other")
        self.denied(lambda: self.delete(self.root), "self_deletion")
        self.denied(lambda: self.delete(other, actor=other), "self_deletion")
        self.denied(
            lambda: self.admin_service.delete_user(browser(other), str(other).upper(), reason="r"),
            "self_deletion",
        )
        self.assertEqual(self.status(self.root), "active")
        self.assertEqual(self.status(other), "active")
        impact = self.admin_service.deletion_impact(browser(self.root), self.root)
        self.assertIn("self_deletion", impact.blockers)

    def test_invalid_targets_and_reasons(self):
        bob = self.user("bob")
        root = browser(self.root)
        with self.assertRaises(UserNotFoundError):
            self.admin_service.delete_user(root, uuid.uuid4(), reason="r")
        with self.assertRaises(LookupError):
            self.admin_service.deletion_impact(root, uuid.uuid4())
        for bad in ("not-a-uuid", ""):
            with self.subTest(user_id=bad), self.assertRaises(ValueError):
                self.admin_service.delete_user(root, bad, reason="r")
        for reason in (None, "", "   ", "x" * 1001):
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                self.admin_service.delete_user(root, bob, reason=reason)
        self.assertEqual(self.status(bob), "active")

    def test_a_required_owner_must_transfer_ownership_first(self):
        bob = self.user("bob")
        carol = self.user("carol")
        lab = owned_project(self.projects, bob, "lab").id
        old = owned_project(self.projects, bob, "old").id
        self.projects.delete_project(browser(bob), old)
        self.projects.add_member(browser(bob), lab, carol, "admin")
        impact = self.admin_service.deletion_impact(browser(self.root), bob)
        self.assertEqual([p.id for p in impact.owned_projects], [lab])
        self.assertEqual(impact.blockers, ("project_owner",))
        with self.assertRaises(UserDeletionBlockedError) as caught:
            self.delete(bob)
        self.assertEqual((caught.exception.reason, caught.exception.ids), ("project_owner", (lab,)))
        self.assertEqual(self.status(bob), "active")
        self.assertEqual(self.store.role_of(lab, bob), "owner")
        # After an explicit transfer, deletion proceeds; a deleted Project's Owner row
        # blocks nothing. Neither Project is deleted or transferred by the deletion.
        self.projects.transfer_ownership(browser(bob), lab, carol)
        self.assertTrue(self.delete(bob).changed)
        self.assertEqual(self.store.role_of(lab, carol), "owner")
        self.assertIsNotNone(self.store.get_project(lab))

    def test_deletion_revokes_the_invitations_they_sent(self):
        owner = self.user("owner")
        bob = self.user("bob")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "admin")
        sent = self.invite(pid, bob, "new@example.com")
        link = self.link(pid, bob)
        spent = self.link(pid, bob, max_uses=1)
        self.sql("UPDATE project_invite_links SET use_count = 1 WHERE id = %s", spent.id)
        stale = self.invite(pid, bob, "stale@example.com")
        self.sql(
            "UPDATE project_email_invitations SET created_at = now() - interval '2 minutes', "
            "expires_at = now() - interval '1 minute' WHERE id = %s",
            stale.id,
        )
        others = (self.invite(pid, owner, "other@example.com"), self.link(pid, owner))

        impact = self.admin_service.deletion_impact(browser(self.root), bob)
        self.assertEqual(impact.pending_invitations, 2)
        deleted = self.delete(bob, reason="left the lab")
        self.assertEqual(deleted.revoked_invitations, 2)
        self.assertEqual(
            self.sql(
                "SELECT status, revoked_by_user_id FROM project_email_invitations WHERE id = %s",
                sent.id,
            ),
            [("revoked", self.root)],
        )
        self.assertEqual(
            self.sql("SELECT revoked_by_user_id FROM project_invite_links WHERE id = %s", link.id),
            [(self.root,)],
        )
        # Spent, expired and other issuers' invitations are left as they are.
        self.assertEqual(
            self.sql("SELECT revoked_at FROM project_invite_links WHERE id = %s", spent.id),
            [(None,)],
        )
        self.assertEqual(
            self.sql("SELECT status FROM project_email_invitations WHERE id = %s", stale.id),
            [("pending",)],
        )
        self.assertEqual(
            self.sql("SELECT status FROM project_email_invitations WHERE id = %s", others[0].id),
            [("pending",)],
        )
        self.assertEqual(
            self.sql("SELECT revoked_at FROM project_invite_links WHERE id = %s", others[1].id),
            [(None,)],
        )
        # Each revocation is audited with the administrator as actor and the reason.
        revoked = sorted(
            (e.event, e.resource_id, e.actor_user_id, e.note)
            for e in self.audit.events(project_id=pid, limit=100)
            if e.event in ("invitation.revoked", "invite_link.revoked")
        )
        self.assertEqual(
            revoked,
            [
                ("invitation.revoked", str(sent.id), self.root, "left the lab"),
                ("invite_link.revoked", str(link.id), self.root, "left the lab"),
            ],
        )
        # A repeated deletion revokes nothing more.
        self.assertEqual(self.delete(bob).revoked_invitations, 0)

    def test_the_last_active_project_admin_must_hand_over_first(self):
        owner = self.user("owner")
        bob = self.user("bob")
        carol = self.user("carol")
        lab = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), lab, bob, "admin")
        self.projects.add_member(browser(owner), lab, carol, "member")
        # With an active Owner, an Admin is never the last one.
        self.assertEqual(self.admin_service.deletion_impact(browser(self.root), bob).blockers, ())
        self.identities.set_user_status(owner, "disabled")
        impact = self.admin_service.deletion_impact(browser(self.root), bob)
        self.assertEqual(impact.blockers, ("last_project_admin",))
        self.assertEqual([p.id for p in impact.sole_admin_projects], [lab])
        with self.assertRaises(UserDeletionBlockedError) as caught:
            self.delete(bob)
        self.assertEqual(
            (caught.exception.reason, caught.exception.ids), ("last_project_admin", (lab,))
        )
        self.assertEqual(self.status(bob), "active")
        # Another active Admin lets the deletion proceed; the delete transfers nothing.
        self.projects.change_role(browser(bob), lab, carol, "admin")
        self.assertEqual(self.admin_service.deletion_impact(browser(self.root), bob).blockers, ())
        self.assertTrue(self.delete(bob).changed)
        self.assertEqual(self.store.role_of(lab, carol), "admin")
        self.assertEqual(self.store.role_of(lab, owner), "owner")

    def test_the_impact_names_the_organizations_that_block(self):
        bob = self.user("bob")
        orgs = OrganizationService(self.db, self.projects.authorizer)
        org = orgs.create_organization(browser(bob), "Physics")
        impact = self.admin_service.deletion_impact(browser(self.root), bob)
        self.assertEqual(impact.blockers, ("last_org_admin",))
        self.assertEqual(
            (impact.sole_org_admin, impact.sole_org_admin_names), ((org.id,), ("Physics",))
        )

    def test_personal_data_can_be_erased_by_the_operator_after_deletion(self):
        """The manual erase in "Erase a deleted user's personal data" works, and the
        erased User's identity still refuses sign-in without creating an account."""
        bob = self.user("bob")
        self.identities.link_identity(
            bob,
            issuer="https://accounts.google.com",
            subject="bob-sub",
            email="bob@example.com",
            email_verified=True,
        )
        erase = (
            (
                "UPDATE users SET display_name = NULL, email = NULL, updated_at = now() "
                "WHERE id = %(u)s AND status = 'deleted'"
            ),
            (
                "UPDATE user_identities SET email = NULL, email_verified = false "
                "WHERE user_id = %(u)s "
                "AND EXISTS (SELECT 1 FROM users WHERE id = %(u)s AND status = 'deleted')"
            ),
        )

        def run_erase():
            with connect(self.url) as conn, conn.transaction():
                for statement in erase:
                    conn.execute(statement, {"u": bob})

        run_erase()
        # Nothing is erased while the User is not deleted.
        self.assertEqual(
            self.sql("SELECT display_name, email FROM users WHERE id = %s", bob),
            [("bob", "bob@example.com")],
        )
        self.delete(bob)
        run_erase()
        self.assertEqual(
            self.sql("SELECT display_name, email, status FROM users WHERE id = %s", bob),
            [(None, None, "deleted")],
        )
        self.assertEqual(
            self.sql("SELECT email, email_verified FROM user_identities WHERE user_id = %s", bob),
            [(None, False)],
        )
        users = self.counts("users")
        user, _, created = self.identities.sign_in(
            issuer="https://accounts.google.com",
            subject="bob-sub",
            email="bob@example.com",
            email_verified=True,
        )
        self.assertEqual((user.id, created, self.counts("users")), (bob, False, users))
        with self.assertRaises(UserDeletedError):
            self.session(bob)

    def test_the_last_active_org_admin_is_never_removed(self):
        bob = self.user("bob")
        carol = self.user("carol")
        orgs = OrganizationService(self.db, self.projects.authorizer)
        org = orgs.create_organization(browser(bob), "Physics")
        orgs.add_member(browser(bob), org.id, carol, "org_admin")
        self.identities.set_user_status(carol, "disabled")
        # A disabled co-admin does not count.
        with self.assertRaises(UserDeletionBlockedError) as caught:
            self.delete(bob)
        self.assertEqual(
            (caught.exception.reason, caught.exception.ids), ("last_org_admin", (org.id,))
        )
        self.identities.set_user_status(carol, "active")
        self.assertTrue(self.delete(bob).changed)

    def test_the_remaining_admin_cannot_step_down_after_a_deletion(self):
        """The deleted admin's kept org_admin row never counts as an admin that remains."""
        bob = self.user("bob")
        carol = self.user("carol")
        dave = self.user("dave")
        orgs = OrganizationService(self.db, self.projects.authorizer)
        org = orgs.create_organization(browser(bob), "Physics")
        orgs.add_member(browser(bob), org.id, carol, "org_admin")
        orgs.add_member(browser(carol), org.id, dave, "member")
        self.delete(bob)
        for name, step_down in (
            ("demote", lambda: orgs.change_role(browser(carol), org.id, carol, "member")),
            ("leave", lambda: orgs.remove_member(browser(carol), org.id, carol)),
        ):
            with self.subTest(name), self.assertRaises(OrganizationRuleError) as caught:
                step_down()
            self.assertEqual(caught.exception.reason, "last_org_admin")
        # The deleted admin's row can still be cleaned up, and a new admin added.
        orgs.change_role(browser(carol), org.id, bob, "member")
        orgs.remove_member(browser(carol), org.id, bob)
        orgs.change_role(browser(carol), org.id, dave, "org_admin")
        orgs.change_role(browser(carol), org.id, carol, "member")
        self.assertEqual(
            self.sql(
                "SELECT user_id FROM organization_memberships "
                "WHERE organization_id = %s AND role = 'org_admin'",
                org.id,
            ),
            [(dave,)],
        )

    def test_the_last_active_administrator_is_never_removed(self):
        """The caller is always another active administrator, so this holds by
        construction; the explicit check is exercised by pretending the caller passed."""
        alice = self.user("alice")
        with (
            mock.patch("nest.authz.admin.is_platform_admin", return_value=True),
            self.assertRaises(LastPlatformAdminError),
        ):
            self.delete(self.root, actor=alice)
        self.assertEqual(self.status(self.root), "active")
        self.assertEqual(self.identities.platform_roles(self.root), {"platform_admin"})

    def test_deletion_is_final_and_fences_new_memberships(self):
        bob = self.user("bob")
        owner = self.user("owner")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "member")
        self.delete(bob)
        for status in ("active", "disabled"):
            with self.subTest(status), self.assertRaises(UserDeletedError):
                self.identities.set_user_status(bob, status)
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.sql(
                "UPDATE users SET status = 'active', disabled_at = NULL, deleted_at = NULL "
                "WHERE id = %s",
                bob,
            )
        with self.assertRaises(UserDeletedError):
            self.session(bob)
        with self.assertRaises(UserNotActiveError):
            self.admin_service.grant_platform_admin(browser(self.root), bob, reason="r")
        # A deleted member cannot become the Owner, nor be added anywhere.
        with self.assertRaises(UserDeletedError):
            self.store.transfer_ownership(pid, actor_user_id=owner, new_owner_user_id=bob)
        other = owned_project(self.projects, owner, "other").id
        with self.assertRaises(UserDeletedError):
            self.store.add_member(other, bob, "member")
        with self.assertRaises(UserDeletedError):
            self.store.create_project("theirs", created_by_user_id=owner, owner_user_id=bob)
        # The database refuses it too, whatever the caller checks.
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.sql(
                "INSERT INTO project_memberships (project_id, user_id, role) "
                "VALUES (%s, %s, 'member')",
                other,
                bob,
            )
        # A deleted member can still be demoted or removed by the Project.
        self.store.set_role(pid, bob, "viewer")
        self.store.remove_member(pid, bob)

    def test_nothing_crosses_into_other_users_or_projects(self):
        bob = self.user("bob")
        carol = self.user("carol")
        lab = owned_project(self.projects, carol, "lab").id
        self.session(carol)
        self.delete(bob)
        self.assertEqual(self.status(carol), "active")
        self.assertEqual(self.live_sessions(carol), 1)
        self.assertEqual(self.store.role_of(lab, carol), "owner")
        self.assertEqual(self.identities.platform_roles(self.root), {"platform_admin"})


class DeletionConcurrencyTests(_DeletionBase):
    def hold_lock(self) -> psycopg.Connection:
        conn = connect(self.url)
        self.addCleanup(conn.close)
        conn.execute("SELECT pg_advisory_lock(%s)", (ROLE_CHANGE_LOCK,))
        return conn

    def wait_for(self, query: str, count: int):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.sql(query)[0][0] >= count:
                return
            time.sleep(0.01)
        self.fail(f"expected {count} waiters: {query}")

    def wait_for_lock_waiters(self, count: int):
        self.wait_for(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()",
            count,
        )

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

    def test_admins_deleting_each_other_concurrently_leave_one(self):
        other = self.admin("other")
        held = self.hold_lock()
        first, a = self.in_background(lambda: self.delete(other))
        second, b = self.in_background(lambda: self.delete(self.root, actor=other))
        self.wait_for_lock_waiters(2)
        held.execute("SELECT pg_advisory_unlock(%s)", (ROLE_CHANGE_LOCK,))
        first.join(30)
        second.join(30)
        outcomes = [a, b]
        succeeded = [o for o in outcomes if "result" in o]
        refused = [o for o in outcomes if "error" in o]
        self.assertEqual((len(succeeded), len(refused)), (1, 1))
        self.assertEqual(getattr(refused[0]["error"], "reason", None), "platform_admin_required")
        active = self.sql(
            "SELECT count(*) FROM platform_role_assignments r JOIN users u ON u.id = r.user_id "
            "WHERE u.status = 'active'"
        )[0][0]
        self.assertEqual(active, 1)

    def test_deletion_and_a_concurrent_role_change_serialize(self):
        """A grant to the target waiting behind the deletion is refused; a revocation of
        the actor committed first makes the deletion refused."""
        bob = self.user("bob")
        held = self.hold_lock()
        deletion, d = self.in_background(lambda: self.delete(bob))
        self.wait_for_lock_waiters(1)
        grant, g = self.in_background(
            lambda: self.admin_service.grant_platform_admin(browser(self.root), bob, reason="r")
        )
        self.wait_for_lock_waiters(2)
        held.execute("SELECT pg_advisory_unlock(%s)", (ROLE_CHANGE_LOCK,))
        deletion.join(30)
        grant.join(30)
        # Lock order is not FIFO-guaranteed: either the deletion ran first and the
        # grant was refused, or the grant ran first and the deletion ended it.
        self.assertIn("result", d)
        self.assertEqual(self.status(bob), "deleted")
        self.assertEqual(self.identities.platform_roles(bob), set())
        if "error" in g:
            self.assertIsInstance(g["error"], UserNotActiveError)

        carol = self.user("carol")
        other = self.admin("other")
        held = self.hold_lock()
        revoke, r = self.in_background(
            lambda: self.admin_service.revoke_platform_admin(browser(self.root), other, reason="r")
        )
        self.wait_for_lock_waiters(1)
        later, late = self.in_background(lambda: self.delete(carol, actor=other))
        self.wait_for_lock_waiters(2)
        held.execute("SELECT pg_advisory_unlock(%s)", (ROLE_CHANGE_LOCK,))
        revoke.join(30)
        later.join(30)
        self.assertIn("result", r)
        if "error" in late:
            self.assertEqual(getattr(late["error"], "reason", None), "platform_admin_required")
            self.assertEqual(self.status(carol), "active")
        else:
            self.assertEqual(self.status(carol), "deleted")

    def test_ownership_transfer_racing_a_deletion_never_leaves_a_deleted_owner(self):
        owner = self.user("owner")
        bob = self.user("bob")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "admin")
        # The transfer holds the Project lock and has promoted bob, uncommitted.
        transfer = connect(self.url)
        self.addCleanup(transfer.close)
        transfer.autocommit = False
        transfer.execute(
            "UPDATE project_memberships SET role = 'admin' WHERE project_id = %s AND user_id = %s",
            (pid, owner),
        )
        transfer.execute(
            "UPDATE project_memberships SET role = 'owner' WHERE project_id = %s AND user_id = %s",
            (pid, bob),
        )
        # The 0024 trigger share-locked bob's row, so the deletion waits for the commit.
        deletion, d = self.in_background(lambda: self.delete(bob))
        self.wait_for_lock_waiters(1)
        self.assertTrue(deletion.is_alive())
        transfer.commit()
        deletion.join(30)
        self.assertIsInstance(d.get("error"), UserDeletionBlockedError)
        self.assertEqual(self.status(bob), "active")
        self.assertEqual(self.store.role_of(pid, bob), "owner")

    def test_an_admin_stepping_down_while_a_co_admin_is_deleted_is_refused(self):
        bob = self.user("bob")
        carol = self.user("carol")
        orgs = OrganizationService(self.db, self.projects.authorizer)
        org = orgs.create_organization(browser(bob), "Physics")
        orgs.add_member(browser(bob), org.id, carol, "org_admin")
        # A deletion of bob in progress: his row is locked and marked, uncommitted.
        holder = connect(self.url)
        self.addCleanup(holder.close)
        holder.autocommit = False
        holder.execute("SELECT 1 FROM users WHERE id = %s FOR UPDATE", (bob,))
        holder.execute(
            "UPDATE users SET status = 'deleted', disabled_at = now(), deleted_at = now() "
            "WHERE id = %s",
            (bob,),
        )
        step_down, s = self.in_background(
            lambda: orgs.change_role(browser(carol), org.id, carol, "member")
        )
        self.wait_for_lock_waiters(1)
        self.assertTrue(step_down.is_alive())
        holder.commit()
        step_down.join(30)
        self.assertIsInstance(s.get("error"), OrganizationRuleError)
        self.assertEqual(getattr(s["error"], "reason", None), "last_org_admin")
        self.assertEqual(
            self.sql(
                "SELECT role FROM organization_memberships "
                "WHERE organization_id = %s AND user_id = %s",
                org.id,
                carol,
            ),
            [("org_admin",)],
        )

    def test_a_deletion_waiting_behind_a_co_admins_step_down_is_refused(self):
        """The opposite order, through the real service: a co-admin's
        `OrganizationService.change_role` is paused just after `_admins()` took its locks
        when the deletion starts. The deletion waits for it, then sees no other active
        admin. This fails if `_admins()` stops share-locking the Users it counts."""
        bob = self.user("bob")
        carol = self.user("carol")
        orgs = OrganizationService(self.db, self.projects.authorizer)
        org = orgs.create_organization(browser(bob), "Physics")
        orgs.add_member(browser(bob), org.id, carol, "org_admin")
        counted, release = threading.Event(), threading.Event()
        original = OrganizationService._admins

        def paused(cursor, oid):
            admins = original(cursor, oid)
            counted.set()  # its locks are held until change_role commits
            release.wait(30)
            return admins

        with mock.patch.object(OrganizationService, "_admins", staticmethod(paused)):
            demotion, m = self.in_background(
                lambda: orgs.change_role(browser(carol), org.id, carol, "member")
            )
            self.assertTrue(counted.wait(30))
            deletion, d = self.in_background(lambda: self.delete(bob))
            self.wait_for_lock_waiters(1)
            self.assertTrue(deletion.is_alive())
            release.set()
            demotion.join(30)
            deletion.join(30)
        self.assertNotIn("error", m)
        error = d.get("error")
        self.assertIsInstance(error, UserDeletionBlockedError)
        self.assertEqual(getattr(error, "reason", None), "last_org_admin")
        self.assertEqual(self.status(bob), "active")

    def test_transfer_waiting_behind_a_deletion_is_refused(self):
        owner = self.user("owner")
        bob = self.user("bob")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "admin")
        # Hold bob's row as the deletion does, then let a transfer try.
        holder = connect(self.url)
        self.addCleanup(holder.close)
        holder.autocommit = False
        holder.execute("SELECT 1 FROM users WHERE id = %s FOR UPDATE", (bob,))
        transfer, t = self.in_background(
            lambda: self.store.transfer_ownership(pid, actor_user_id=owner, new_owner_user_id=bob)
        )
        self.wait_for_lock_waiters(1)
        holder.execute(
            "UPDATE users SET status = 'deleted', disabled_at = now(), deleted_at = now() "
            "WHERE id = %s",
            (bob,),
        )
        holder.commit()
        transfer.join(30)
        # Its plain status read saw an active User; the 0024 trigger, waiting for the
        # deletion's lock, refused the promotion.
        self.assertIsInstance(t.get("error"), DatabaseError)
        self.assertIn("memberships_not_deleted_user", str(t.get("error")))
        self.assertEqual(self.store.role_of(pid, owner), "owner")

    def test_an_invitation_issued_during_a_deletion_is_refused(self):
        owner = self.user("owner")
        bob = self.user("bob")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "admin")
        holder = connect(self.url)
        self.addCleanup(holder.close)
        holder.autocommit = False
        holder.execute("SELECT 1 FROM users WHERE id = %s FOR UPDATE", (bob,))
        email, e = self.in_background(lambda: self.invite(pid, bob, "late@example.com"))
        link, k = self.in_background(lambda: self.link(pid, bob))
        self.wait_for_lock_waiters(2)
        self.assertTrue(email.is_alive() and link.is_alive())
        holder.execute(
            "UPDATE users SET status = 'deleted', disabled_at = now(), deleted_at = now() "
            "WHERE id = %s",
            (bob,),
        )
        holder.commit()
        email.join(30)
        link.join(30)
        # Both waited behind the deletion's row lock, then found the issuer deleted.
        for outcome in (e, k):
            error = outcome.get("error")
            self.assertIsInstance(error, InvitationUnavailableError)
            self.assertEqual(getattr(error, "reason", None), "issuer_not_authorized")
        self.assertEqual(
            self.sql(
                "SELECT (SELECT count(*) FROM project_email_invitations "
                "WHERE invited_by_user_id = %s) + (SELECT count(*) FROM project_invite_links "
                "WHERE created_by_user_id = %s)",
                bob,
                bob,
            ),
            [(0,)],
        )

    def test_a_deletion_waits_for_an_invitation_in_flight_and_revokes_it(self):
        owner = self.user("owner")
        bob = self.user("bob")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "admin")
        issuing = connect(self.url)
        self.addCleanup(issuing.close)
        issuing.autocommit = False
        invitations = InvitationStore(self.db)
        invitations.create_email_invitation(
            pid,
            "early@example.com",
            "member",
            invited_by_user_id=bob,
            token_hash=hash_token(uuid.uuid4().hex),
            ttl_seconds=3600,
            conn=issuing,
        )
        deletion, d = self.in_background(lambda: self.delete(bob))
        self.wait_for_lock_waiters(1)
        self.assertTrue(deletion.is_alive())
        issuing.commit()
        deletion.join(30)
        self.assertNotIn("error", d)
        self.assertEqual(getattr(d["result"], "revoked_invitations", None), 1)
        self.assertEqual(
            self.sql(
                "SELECT status FROM project_email_invitations WHERE invited_by_user_id = %s", bob
            ),
            [("revoked",)],
        )

    def redemption_racing_a_deletion(self, redeem_by_email: bool):
        """A redemption locks the invitation or link, then `_join` needs a key-share
        lock on the issuer's row. The deletion locks the issuer's invitations before
        their row, so it waits for the redemption instead of deadlocking."""
        owner = self.user("owner")
        bob = self.user("bob")
        carol = self.user("carol")
        self.identities.link_identity(
            carol,
            issuer="https://accounts.google.com",
            subject="carol-sub",
            email="carol@example.com",
            email_verified=True,
        )
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "admin")
        store = InvitationStore(self.db)
        if redeem_by_email:
            invitation = self.invite(pid, bob, "carol@example.com")
            redeem = lambda: store.accept_email_invitation(carol, invitation_id=invitation.id)
        else:
            token = hash_token(uuid.uuid4().hex)
            store.create_invite_link(
                pid,
                "viewer",
                created_by_user_id=bob,
                token_hash=token,
                ttl_seconds=3600,
                max_uses=5,
            )
            redeem = lambda: store.redeem_invite_link(carol, token_hash=token)
        reached, go = threading.Event(), threading.Event()
        original = InvitationStore._join

        def paused(*args, **kwargs):
            reached.set()  # the invitation or link is locked until this commits
            go.wait(30)
            return original(*args, **kwargs)

        with mock.patch.object(InvitationStore, "_join", staticmethod(paused)):
            redemption, r = self.in_background(redeem)
            self.assertTrue(reached.wait(30))
            deletion, d = self.in_background(lambda: self.delete(bob))
            self.wait_for_lock_waiters(1)
            self.assertTrue(deletion.is_alive())
            go.set()
            redemption.join(30)
            deletion.join(30)
        self.assertNotIn("error", r)
        self.assertNotIn("error", d)
        self.assertEqual(self.store.role_of(pid, carol), "member" if redeem_by_email else "viewer")
        self.assertEqual(self.status(bob), "deleted")
        return d["result"]

    def test_an_invite_link_redemption_in_flight_and_a_deletion_both_finish(self):
        # The link still has uses left, so the deletion revokes it after the redemption.
        self.assertEqual(self.redemption_racing_a_deletion(False).revoked_invitations, 1)

    def test_a_former_admins_link_redeemed_in_flight_and_a_deletion_both_finish(self):
        """An invite link issued by someone who is no longer an Admin there: the
        deletion doesn't lock that Project, but it still locks the link by issuer.
        The redemption, holding the link, refuses it without ever locking the
        issuer's row, so the deletion waits for it, then revokes the link."""
        owner = self.user("owner")
        bob = self.user("bob")
        carol = self.user("carol")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "admin")
        store = InvitationStore(self.db)
        token = hash_token(uuid.uuid4().hex)
        link = store.create_invite_link(
            pid, "viewer", created_by_user_id=bob, token_hash=token, ttl_seconds=3600, max_uses=5
        )
        self.projects.change_role(browser(owner), pid, bob, "member")
        reached, go = threading.Event(), threading.Event()
        original = InvitationStore._issuer_may_invite

        def paused(*args, **kwargs):
            reached.set()  # the link is locked until this transaction ends
            go.wait(30)
            return original(*args, **kwargs)

        with mock.patch.object(InvitationStore, "_issuer_may_invite", staticmethod(paused)):
            redemption, r = self.in_background(
                lambda: store.redeem_invite_link(carol, token_hash=token)
            )
            self.assertTrue(reached.wait(30))
            deletion, d = self.in_background(lambda: self.delete(bob))
            self.wait_for_lock_waiters(1)
            self.assertTrue(deletion.is_alive())
            go.set()
            redemption.join(30)
            deletion.join(30)
        error = r.get("error")
        self.assertIsInstance(error, InvitationUnavailableError)
        self.assertEqual(getattr(error, "reason", None), "issuer_not_authorized")
        self.assertNotIn("error", d)
        self.assertEqual(getattr(d["result"], "revoked_invitations", None), 1)
        self.assertIsNotNone(
            self.sql("SELECT revoked_at FROM project_invite_links WHERE id = %s", link.id)[0][0]
        )

    def test_a_deadlocked_deletion_is_retried_from_the_start(self):
        bob = self.user("bob")
        original = AdminService._lock_issued_invitations
        calls = []

        def deadlock_once(cursor, uid):
            calls.append(uid)
            if len(calls) == 1:
                raise psycopg.errors.DeadlockDetected()
            return original(cursor, uid)

        with mock.patch.object(
            AdminService, "_lock_issued_invitations", staticmethod(deadlock_once)
        ):
            self.assertTrue(self.delete(bob).changed)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.status(bob), "deleted")

    def test_a_deletion_that_keeps_deadlocking_gives_up_and_changes_nothing(self):
        bob = self.user("bob")
        self.session(bob)
        calls = []

        def always(cursor, uid):
            calls.append(uid)
            raise psycopg.errors.DeadlockDetected()

        with (
            mock.patch.object(AdminService, "_lock_issued_invitations", staticmethod(always)),
            self.assertRaises(DatabaseError) as caught,
        ):
            self.delete(bob)
        self.assertEqual(caught.exception.sqlstate, "40P01")
        self.assertEqual(len(calls), 3)
        self.assertEqual((self.status(bob), self.live_sessions(bob)), ("active", 1))
        # Any other database error is not retried.
        calls.clear()
        with (
            mock.patch.object(
                AdminService,
                "_lock_issued_invitations",
                staticmethod(lambda c, u: calls.append(u) or c.execute("SELECT 1/0")),
            ),
            self.assertRaises(DatabaseError),
        ):
            self.delete(bob)
        self.assertEqual(len(calls), 1)

    def test_an_email_acceptance_in_flight_and_a_deletion_both_finish(self):
        # The invitation was accepted first, so there is nothing left to revoke.
        self.assertEqual(self.redemption_racing_a_deletion(True).revoked_invitations, 0)

    def test_a_demotion_in_flight_makes_the_deletion_wait_then_refuse(self):
        """A co-Admin's demotion holds the Project lock. The deletion locks the Project
        before it checks last_project_admin, so it waits and then sees the demotion,
        instead of deleting the last active Admin. This fails without the lock."""
        owner = self.user("owner")
        bob = self.user("bob")
        carol = self.user("carol")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "admin")
        self.projects.add_member(browser(owner), pid, carol, "admin")
        self.identities.set_user_status(owner, "disabled")
        # The demotion as ProjectStore.set_role makes it, uncommitted.
        demotion = connect(self.url)
        self.addCleanup(demotion.close)
        demotion.autocommit = False
        demotion.execute("SELECT 1 FROM projects WHERE id = %s FOR NO KEY UPDATE", (pid,))
        demotion.execute(
            "UPDATE project_memberships SET role = 'member' WHERE project_id = %s AND user_id = %s",
            (pid, carol),
        )
        deletion, d = self.in_background(lambda: self.delete(bob))
        self.wait_for_lock_waiters(1)
        self.assertTrue(deletion.is_alive())
        demotion.commit()
        deletion.join(30)
        error = d.get("error")
        self.assertIsInstance(error, UserDeletionBlockedError)
        self.assertEqual(
            (getattr(error, "reason", None), getattr(error, "ids", None)),
            ("last_project_admin", (pid,)),
        )
        self.assertEqual(self.status(bob), "active")

    def test_a_project_joined_after_the_first_project_lock_is_still_checked_under_lock(self):
        """Bob joins a Project as Admin after the deletion's first Project lock, then
        the remaining Admin is demoted. The deletion locks Bob's Projects again after
        his User row, so it waits for the demotion and refuses, instead of passing on
        a stale snapshot. This fails without the second lock."""
        owner = self.user("owner")
        bob = self.user("bob")
        carol = self.user("carol")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, carol, "admin")
        self.identities.set_user_status(owner, "disabled")
        locked, go = threading.Event(), threading.Event()
        original = AdminService._lock_issued_invitations

        def paused(cursor, uid):
            locked.set()  # the first Project lock is taken; bob belonged to none then
            go.wait(30)
            return original(cursor, uid)

        with mock.patch.object(AdminService, "_lock_issued_invitations", staticmethod(paused)):
            deletion, d = self.in_background(lambda: self.delete(bob))
            self.assertTrue(locked.wait(30))
            self.projects.add_member(browser(carol), pid, bob, "admin")
            # Carol's demotion as ProjectStore.set_role makes it, uncommitted.
            demotion = connect(self.url)
            self.addCleanup(demotion.close)
            demotion.autocommit = False
            demotion.execute("SELECT 1 FROM projects WHERE id = %s FOR NO KEY UPDATE", (pid,))
            demotion.execute(
                "UPDATE project_memberships SET role = 'member' "
                "WHERE project_id = %s AND user_id = %s",
                (pid, carol),
            )
            go.set()
            self.wait_for_lock_waiters(1)
            self.assertTrue(deletion.is_alive())
            demotion.commit()
            deletion.join(30)
        error = d.get("error")
        self.assertIsInstance(error, UserDeletionBlockedError)
        self.assertEqual(getattr(error, "reason", None), "last_project_admin")
        self.assertEqual(self.status(bob), "active")

    def test_a_promotion_in_flight_makes_the_deletion_wait_then_refuse(self):
        """Bob, a member, is being promoted to the only active Admin (the Owner is
        disabled). Promoting locks the Project but not Bob's row, so the deletion
        must lock every Project Bob belongs to, not only those he manages: it waits
        for the promotion and refuses, instead of leaving the Project with a deleted
        sole Admin. This fails when only managed Projects are locked."""
        owner = self.user("owner")
        bob = self.user("bob")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "member")
        self.identities.set_user_status(owner, "disabled")
        # The promotion as ProjectStore.set_role makes it, uncommitted.
        promotion = connect(self.url)
        self.addCleanup(promotion.close)
        promotion.autocommit = False
        promotion.execute("SELECT 1 FROM projects WHERE id = %s FOR NO KEY UPDATE", (pid,))
        promotion.execute(
            "UPDATE project_memberships SET role = 'admin' WHERE project_id = %s AND user_id = %s",
            (pid, bob),
        )
        deletion, d = self.in_background(lambda: self.delete(bob))
        self.wait_for_lock_waiters(1)
        self.assertTrue(deletion.is_alive())
        promotion.commit()
        deletion.join(30)
        error = d.get("error")
        self.assertIsInstance(error, UserDeletionBlockedError)
        self.assertEqual(
            (getattr(error, "reason", None), getattr(error, "ids", None)),
            ("last_project_admin", (pid,)),
        )
        self.assertEqual(self.status(bob), "active")

    def test_an_invitation_issued_while_the_deletion_holds_its_locks_is_refused(self):
        """The deletion locks the Projects they manage before their invitations, so a
        new invitation can't be created, and redeemed, between that pre-lock and the
        User lock: it waits for the deletion and is refused."""
        owner = self.user("owner")
        bob = self.user("bob")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "admin")
        locked, go = threading.Event(), threading.Event()
        original = AdminService._lock_issued_invitations

        def paused(cursor, uid):
            locked.set()  # the Projects are locked; the invitations and User are not yet
            go.wait(30)
            return original(cursor, uid)

        with mock.patch.object(AdminService, "_lock_issued_invitations", staticmethod(paused)):
            deletion, d = self.in_background(lambda: self.delete(bob))
            self.assertTrue(locked.wait(30))
            issue, i = self.in_background(lambda: self.invite(pid, bob, "late@example.com"))
            self.wait_for_lock_waiters(1)
            self.assertTrue(issue.is_alive())
            go.set()
            deletion.join(30)
            issue.join(30)
        self.assertNotIn("error", d)
        error = i.get("error")
        self.assertIsInstance(error, InvitationUnavailableError)
        self.assertEqual(getattr(error, "reason", None), "issuer_not_authorized")
        self.assertEqual(
            self.sql(
                "SELECT count(*) FROM project_email_invitations WHERE invited_by_user_id = %s",
                bob,
            ),
            [(0,)],
        )

    def test_a_refresh_after_the_deletion_is_refused(self):
        bob = self.user("bob")
        sessions = SessionStore(self.db)
        token = uuid.uuid4().hex
        self.identities.create_session(
            bob,
            kind="browser",
            token_hash=hash_token(token),
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
            family_expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        self.delete(bob)
        with self.assertRaises(SessionRefreshError) as caught:
            sessions.rotate(
                hash_token(token),
                new_refresh_hash=hash_token(uuid.uuid4().hex),
                new_access_hash=hash_token(uuid.uuid4().hex),
                refresh_ttl=600,
                access_ttl=60,
            )
        self.assertIn(caught.exception.reason, ("revoked", "user_disabled"))
        self.assertEqual(self.live_sessions(bob), 0)


class DeletionHTTPTests(test_privileged_api.AdminHTTPTests, _DeletionBase):
    def path(self, user_id, action: str = "delete") -> str:
        return f"/api/admin/users/{user_id}/{action}"

    def test_admin_views_impact_and_deletes_over_http(self):
        bob = self.user("bob")
        owner = self.user("owner")
        pid = owned_project(self.projects, owner, "lab").id
        self.projects.add_member(browser(owner), pid, bob, "member")
        b = self.token(bob)
        self.assertEqual(self.call("GET", "/api/projects", cookie=b)[0], 200)
        r = self.token(self.root)
        status, impact = self.call("GET", self.path(bob, "deletion-impact"), cookie=r)
        self.assertEqual(status, 200, impact)
        self.assertEqual(impact["user"]["id"], str(bob))
        self.assertEqual(impact["blockers"], [])
        self.assertEqual(impact["project_memberships"], 1)
        self.assertEqual(impact["active_sessions"], 1)
        self.assertEqual(impact["owned_projects"], [])
        self.assertEqual(impact["sole_admin_projects"], [])
        self.assertEqual(impact["sole_org_admin_organizations"], [])
        self.assertEqual(impact["pending_invitations"], 0)

        status, answer = self.call("POST", self.path(bob), cookie=r, body={"reason": "left"})
        self.assertEqual(status, 200, answer)
        self.assertEqual(
            (
                answer["changed"],
                answer["revoked_sessions"],
                answer["revoked_invitations"],
                answer["user"]["status"],
            ),
            (True, 1, 0, "deleted"),
        )
        self.assertIsNotNone(answer["user"]["deleted_at"])
        # The deleted User's own session is refused at its next request.
        self.assertEqual(self.call("GET", "/api/projects", cookie=b)[0], 401)
        # Directory: gone from the default listing, present in the deleted view.
        status, listing = self.call("GET", "/api/admin/users?q=bob", cookie=r)
        self.assertEqual(listing["users"], [])
        status, history = self.call("GET", "/api/admin/users?deleted=true", cookie=r)
        self.assertEqual([u["id"] for u in history["users"]], [str(bob)])
        self.assertEqual(self.call("GET", "/api/admin/users?deleted=maybe", cookie=r)[0], 400)
        status, again = self.call("POST", self.path(bob), cookie=r, body={"reason": "again"})
        self.assertEqual((status, again["changed"]), (200, False))
        status, audit = self.call(
            "GET", f"/api/admin/audit?target_user_id={bob}&changes=true", cookie=r
        )
        self.assertIn("user.deleted", [e["event"] for e in audit["events"]])

    def test_refusals_change_nothing(self):
        bob = self.user("bob")
        alice = self.user("alice")
        owner = self.user("owner")
        lab = owned_project(self.projects, owner, "lab").id
        r = self.token(self.root)
        a = self.token(alice)
        cli = self.token(self.root, kind="cli", scope="projects:read jobs:run")
        for name, kwargs, expected in (
            ("unauthenticated", {}, (401, None)),
            ("ordinary user", {"cookie": a}, (403, "platform_admin_required")),
            ("CLI bearer", {"bearer": cli}, (403, "browser_only")),
            ("cross-origin", {"cookie": r, "origin": False}, (403, None)),
        ):
            with self.subTest(name):
                status, body = self.call("POST", self.path(bob), body={"reason": "r"}, **kwargs)
                self.assertEqual(status, expected[0], body)
                if expected[1]:
                    self.assertEqual(body.get("reason"), expected[1])
        self.assertEqual(
            self.call("POST", self.path(self.root), cookie=r, body={"reason": "r"}),
            (403, {"error": "forbidden", "reason": "self_deletion"}),
        )
        self.assertEqual(
            self.call("POST", self.path(uuid.uuid4()), cookie=r, body={"reason": "r"}),
            (404, {"error": "user_not_found"}),
        )
        self.assertEqual(
            self.call("POST", self.path(owner), cookie=r, body={"reason": "r"}),
            (409, {"error": "deletion_blocked", "reason": "project_owner", "ids": [str(lab)]}),
        )
        self.projects.add_member(browser(owner), lab, alice, "admin")
        self.identities.set_user_status(owner, "disabled")
        status, impact = self.call("GET", self.path(alice, "deletion-impact"), cookie=r)
        self.assertEqual(
            (impact["blockers"], impact["sole_admin_projects"]),
            (["last_project_admin"], [{"id": str(lab), "name": "lab"}]),
        )
        self.assertEqual(
            self.call("POST", self.path(alice), cookie=r, body={"reason": "r"}),
            (409, {"error": "deletion_blocked", "reason": "last_project_admin", "ids": [str(lab)]}),
        )
        self.identities.set_user_status(owner, "active")
        for body in ({}, {"reason": ""}, {"reason": "   "}, {"reason": 5}):
            with self.subTest(body=body):
                self.assertEqual(self.call("POST", self.path(bob), cookie=r, body=body)[0], 400)
        self.assertEqual(self.call("GET", self.path(bob), cookie=r)[0], 405)
        self.assertEqual(self.call("POST", self.path(bob, "deletion-impact"), cookie=r)[0], 405)
        self.assertEqual(self.call("POST", "/api/admin/users/not-a-uuid/delete", cookie=r)[0], 404)
        for user in (bob, alice, owner):
            self.assertEqual(self.status(user), "active")
