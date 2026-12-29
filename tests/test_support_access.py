"""Audited, time-limited support access: a platform administrator joins a Project (#335).

Against a real PostgreSQL, through [`authz.AdminService.join_as_support`] and over
real HTTP (`POST /api/admin/projects/<id>/support`):

- only an active `platform_admin` through a browser session; CLI and service
  sessions, other Users and `owner` are refused, and each refusal is audited;
- the reason is required and kept in the platform, Project and security audit logs;
- `viewer` and 24 hours by default, at most seven days; `member` and `admin` need
  the separate `elevated` choice;
- the Project's Owner and Admins are emailed, in the grant's transaction;
- an expired grant confers nothing at once, and the periodic sweep removes it with
  an audit entry; Owners and Admins can remove it, and the administrator can leave;
- it never becomes the Owner and never counts as the Admin who would remain.
"""

import secrets
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest import mock

import psycopg
from admin_fixture import owned_project
from postgres_fixture import connect
from psycopg.rows import dict_row
from test_admin_lookup import _HTTP
from test_email import email_config
from test_privileged_api import _Base, browser

from nest.admission import RecoverySweeper
from nest.authz import AdminService, Principal
from nest.db import (
    DatabaseError,
    EmailOutbox,
    OwnerRuleError,
    SupportAccessExistsError,
)
from nest.db.executions import Submitter, SubmitterNotAuthorizedError, _check_submitter
from nest.db.invitations import InvitationStore, InvitationUnavailableError
from nest.mail import SUPPORT_ACCESS_KIND, EmailService, render_support_access


class _Support(_Base):
    def setUp(self):
        super().setUp()
        self.owner = self.user("owner")
        self.manager = self.user("manager")
        self.runner = self.user("runner")
        self.project = owned_project(self.projects, self.owner, "Telescope").id
        self.store.add_member(self.project, self.manager, "admin")
        self.store.add_member(self.project, self.runner, "member")
        self.helper = self.admin("helper")

    def join(self, **kwargs):
        kwargs.setdefault("reason", "Investigate the failed run 42")
        return self.admin_service.join_as_support(browser(self.helper), self.project, **kwargs)

    def expire_now(self, user: uuid.UUID) -> None:
        """Moves a support grant's expiry into the past, which Nest itself never does."""
        self.sql(
            "ALTER TABLE project_memberships DISABLE TRIGGER project_memberships_support_rules"
        )
        try:
            self.sql(
                "UPDATE project_memberships SET support_expires_at = now() - interval '1 second' "
                "WHERE project_id = %s AND user_id = %s",
                self.project,
                user,
            )
        finally:
            self.sql(
                "ALTER TABLE project_memberships ENABLE TRIGGER project_memberships_support_rules"
            )

    def platform_events(self, event: str):
        return self.sql(
            "SELECT target_user_id, actor_user_id, reason, details FROM platform_audit_events "
            "WHERE event = %s ORDER BY id",
            event,
        )


class JoinTests(_Support):
    def test_defaults_to_viewer_for_24_hours(self):
        before = datetime.now(UTC)
        joined = self.join()
        m = joined.membership
        self.assertEqual((m.role, m.user_id, m.support), ("viewer", self.helper, True))
        assert m.support_expires_at is not None
        self.assertAlmostEqual((m.support_expires_at - before).total_seconds(), 24 * 3600, delta=60)
        self.assertEqual(joined.notified, 0)  # email delivery disabled
        self.assertEqual(self.store.role_of(self.project, self.helper), "viewer")
        listed = {x.user_id: x for x in self.store.members(self.project)}
        self.assertEqual(listed[self.helper].support_expires_at, m.support_expires_at)
        access = self.admin_service.project_access(browser(self.root), self.project)
        shown = {x.user_id: x for x in access.members}
        self.assertEqual(shown[self.helper].support_expires_at, m.support_expires_at)
        self.assertIsNone(shown[self.owner].support_expires_at)

    def test_the_reason_is_kept_in_every_audit_log(self):
        m = self.join(reason="  Investigate the failed run 42  ").membership
        project = self.store.audit_history(self.project, limit=1)[0]
        self.assertEqual(
            (project.event, project.target_user_id, project.new_role, project.actor_user_id),
            ("member_added", self.helper, "viewer", self.helper),
        )
        self.assertEqual(project.reason, "Investigate the failed run 42")
        self.assertEqual(project.support_expires_at, m.support_expires_at)
        [(target, actor, reason, details)] = self.platform_events("support_access_granted")
        self.assertEqual((target, actor, reason), (self.helper, self.helper, project.reason))
        self.assertEqual((details["project_id"], details["role"]), (str(self.project), "viewer"))
        self.assertIn("expires_at", details)
        security = self.audit.events(event="project.support_access.granted")
        self.assertEqual(len(security), 1)
        self.assertEqual(security[0].project_id, self.project)
        self.assertEqual(security[0].note, project.reason)
        self.assertTrue(self.audit.verify().intact)

    def test_a_reason_is_required(self):
        for reason in (None, "", "   ", "x" * 1001):
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                self.join(reason=reason)
        self.assertIsNone(self.store.role_of(self.project, self.helper))

    def test_member_and_admin_need_the_explicit_choice(self):
        for role in ("member", "admin"):
            with self.subTest(role=role), self.assertRaises(ValueError):
                self.join(role=role)
        self.assertIsNone(self.store.role_of(self.project, self.helper))
        m = self.join(role="admin", elevated=True).membership
        self.assertEqual(m.role, "admin")
        [(_, _, _, details)] = self.platform_events("support_access_granted")
        self.assertEqual(details["role"], "admin")

    def test_expiry_is_more_than_zero_and_at_most_seven_days(self):
        for duration in (timedelta(0), timedelta(seconds=-1), timedelta(days=7, seconds=1)):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                self.join(duration=duration)
        m = self.join(duration=timedelta(days=7)).membership
        assert m.support_expires_at is not None
        self.assertLessEqual(m.support_expires_at - m.created_at, timedelta(days=7))

    def test_the_database_refuses_a_longer_expiry_from_any_writer(self):
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.sql(
                "INSERT INTO project_memberships (project_id, user_id, role, "
                "support_expires_at, support_reason) VALUES (%s, %s, 'viewer', "
                "now() + interval '8 days', 'x')",
                self.project,
                self.helper,
            )

    def test_an_existing_member_cannot_join_as_support(self):
        self.store.add_member(self.project, self.helper, "viewer")
        with self.assertRaises(SupportAccessExistsError):
            self.join()
        self.join_again_refused()

    def join_again_refused(self):
        self.assertEqual(self.platform_events("support_access_granted"), [])


class RefusalTests(_Support):
    def test_a_user_who_is_not_a_platform_admin_is_refused(self):
        for who in (self.owner, self.manager, self.runner):
            with self.subTest(who=who):
                self.denied(
                    lambda who=who: self.admin_service.join_as_support(
                        browser(who), self.project, reason="help"
                    ),
                    "platform_admin_required",
                )

    def test_cli_and_service_sessions_are_refused(self):
        for kind in ("cli", "service"):
            with self.subTest(kind=kind):
                caller = Principal(self.helper, kind, frozenset({"projects:read", "jobs:run"}))
                self.denied(
                    lambda caller=caller: self.admin_service.join_as_support(
                        caller, self.project, reason="help"
                    ),
                    "browser_only",
                )
        self.assertIsNone(self.store.role_of(self.project, self.helper))

    def test_the_owner_role_is_refused_and_audited(self):
        self.denied(lambda: self.join(role="owner", elevated=True), "owner_by_transfer_only")
        self.assertIsNone(self.store.role_of(self.project, self.helper))
        [refusal] = self.audit.events(event="admin.support_access.grant")
        self.assertEqual((refusal.outcome, refusal.reason), ("denied", "owner_by_transfer_only"))

    def test_refusals_are_recorded(self):
        self.denied(
            lambda: self.admin_service.join_as_support(
                Principal(self.helper, "cli"), self.project, reason="help"
            ),
            "browser_only",
        )
        self.denied(
            lambda: self.admin_service.join_as_support(
                browser(self.runner), self.project, reason="x"
            ),
            "platform_admin_required",
        )
        reasons = [e.reason or "" for e in self.audit.events(event="admin.support_access.grant")]
        self.assertEqual(sorted(reasons), ["browser_only", "platform_admin_required"])

    def test_a_deleted_project_is_not_found(self):
        from nest.db import ProjectNotFoundError

        self.projects.delete_project(browser(self.owner), self.project)
        with self.assertRaises(ProjectNotFoundError):
            self.join()


class NotificationTests(_Support):
    def setUp(self):
        super().setUp()
        self.outbox = EmailOutbox(self.db, "example.com", max_attempts=2)
        self.admin_service = AdminService(
            self.db, self.projects, self.audit, email=EmailService(email_config(), self.outbox)
        )

    def test_the_owner_and_admins_are_emailed(self):
        joined = self.join(role="member", elevated=True)
        self.assertEqual(joined.notified, 2)
        rows = self.sql(
            "SELECT recipient, kind, subject, body_text FROM email_outbox ORDER BY recipient"
        )
        self.assertEqual(
            [(r[0], r[1]) for r in rows],
            [
                ("manager@example.com", SUPPORT_ACCESS_KIND),
                ("owner@example.com", SUPPORT_ACCESS_KIND),
            ],
        )
        body = rows[0][3]
        self.assertIn("Telescope", rows[0][2])
        self.assertIn("helper, a platform administrator", body)
        self.assertIn("Member role", body)
        self.assertIn("Reason: Investigate the failed run 42", body)
        self.assertIn(f"https://nest.example.com/console/#/projects/{self.project}\n", body)

    def test_nothing_is_sent_when_the_grant_is_refused(self):
        with self.assertRaises(ValueError):
            self.join(role="admin")
        self.assertEqual(self.sql("SELECT count(*) FROM email_outbox"), [(0,)])

    def test_a_support_admin_is_not_notified_of_another(self):
        self.join(role="admin", elevated=True)
        other = self.admin("other")
        joined = self.admin_service.join_as_support(browser(other), self.project, reason="also")
        self.assertEqual(joined.notified, 2)


class RenderTests(_Base):
    def test_values_cannot_add_lines(self):
        rendered = render_support_access(
            email_config(),
            project_id=str(uuid.uuid4()),
            project_name="Evil\r\nBcc: x@example.org",
            administrator_name="Admin\nName",
            role="Viewer",
            expires=datetime(2026, 12, 12, 3, 0, tzinfo=UTC),
            reason="line one\nline two",
        )
        self.assertNotIn("\n", rendered.subject)
        self.assertIn("Reason: line one line two\n", rendered.body_text)
        self.assertIn("Admin Name, a platform administrator", rendered.body_text)


class ExpiryTests(_Support):
    def test_an_expired_grant_confers_nothing_before_the_sweep(self):
        self.join(role="member", elevated=True)
        self.expire_now(self.helper)
        self.assertIsNone(self.store.role_of(self.project, self.helper))
        self.assertNotIn(self.helper, [m.user_id for m in self.store.members(self.project)])
        self.assertEqual(self.store.projects_for_user(self.helper), [])
        self.denied(
            lambda: self.projects.members(browser(self.helper), self.project), "not_a_member"
        )

    def test_an_expired_grant_unlocks_no_platform_submission_or_listing(self):
        # Every read path checks the expiry itself; nothing waits for the sweep.
        platform = self.platforms.create_platform("nano", "Nano", operator="t", reason="t")
        self.platforms.grant_project(platform.id, self.project, operator="t", reason="t")
        self.join(role="member", elevated=True)
        self.assertEqual(
            [p.id for p in self.platforms.authorized_platforms(self.helper)], [platform.id]
        )
        submitter = Submitter(self.helper)
        with connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cursor:
            _check_submitter(cursor, submitter, self.project)  # allowed while it lasts
        self.expire_now(self.helper)
        self.assertEqual(self.platforms.authorized_platforms(self.helper), [])
        self.assertEqual(self.platforms.project_platforms(self.helper, self.project)[0], [])
        with (
            connect(self.url) as conn,
            conn.cursor(row_factory=dict_row) as cursor,
            self.assertRaises(SubmitterNotAuthorizedError),
        ):
            _check_submitter(cursor, submitter, self.project)
        access = self.admin_service.project_access(browser(self.root), self.project)
        self.assertNotIn(self.helper, [m.user_id for m in access.members])
        self.assertEqual(self.store.user_memberships(self.helper), [])
        self.assertFalse(
            self.projects.authorizer.check(browser(self.helper), "project.read", self.project)
        )
        # The row is still there until the sweep runs.
        self.assertEqual(
            self.sql(
                "SELECT count(*) FROM project_memberships WHERE project_id = %s AND user_id = %s",
                self.project,
                self.helper,
            ),
            [(1,)],
        )

    def test_the_sweep_removes_expired_grants_with_an_audit_entry(self):
        self.join()
        other = self.admin("other")
        self.admin_service.join_as_support(browser(other), self.project, reason="still needed")
        self.expire_now(self.helper)
        self.assertEqual(self.store.expire_support_access(), 1)
        self.assertEqual(self.store.expire_support_access(), 0)
        self.assertEqual(self.store.role_of(self.project, other), "viewer")
        self.assertEqual(
            self.sql(
                "SELECT count(*) FROM project_memberships WHERE project_id = %s AND user_id = %s",
                self.project,
                self.helper,
            ),
            [(0,)],
        )
        removed = self.store.audit_history(self.project, limit=1)[0]
        self.assertEqual(
            (removed.event, removed.target_user_id, removed.reason),
            ("member_removed", self.helper, "Support access expired"),
        )
        self.assertIsNotNone(removed.support_expires_at)
        [(target, actor, reason, details)] = self.platform_events("support_access_ended")
        self.assertEqual((target, actor, reason), (self.helper, None, "Support access expired"))
        self.assertEqual(details["ended"], "expired")
        [ended] = self.audit.events(event="project.support_access.ended")
        self.assertEqual(ended.reason, "expired")

    def test_the_recovery_sweeper_runs_the_expiry(self):
        admission = mock.Mock()
        expire = mock.Mock(side_effect=DatabaseError("down"))
        sweeper = RecoverySweeper(
            admission, timedelta(minutes=5), interval=300, expire_support_access=expire
        )
        sweeper.sweep()
        expire.assert_called_once_with()
        admission.recover.assert_called_once()  # an expiry failure stops nothing else

    def test_owners_and_admins_remove_it_and_the_administrator_can_leave(self):
        self.join()
        self.projects.remove_member(browser(self.manager), self.project, self.helper)
        self.assertIsNone(self.store.role_of(self.project, self.helper))
        self.join(reason="back again")
        self.projects.remove_member(browser(self.helper), self.project, self.helper)
        ended = [d["ended"] for *_, d in self.platform_events("support_access_ended")]
        self.assertEqual(ended, ["removed", "left"])

    def test_ordinary_memberships_write_no_support_events(self):
        newcomer = self.user("newcomer")
        self.store.add_member(self.project, newcomer, "viewer")
        self.store.set_role(self.project, newcomer, "member")
        self.store.remove_member(self.project, newcomer)
        self.assertEqual(
            self.sql("SELECT count(*) FROM platform_audit_events WHERE event LIKE 'support%%'"),
            [(0,)],
        )

    def test_role_changes_are_audited_and_the_expiry_is_fixed(self):
        self.join()
        self.projects.change_role(browser(self.owner), self.project, self.helper, "member")
        [(_, actor, _, details)] = self.platform_events("support_access_role_changed")
        self.assertEqual(
            (actor, details["old_role"], details["role"]), (self.owner, "viewer", "member")
        )
        with self.assertRaises(psycopg.errors.IntegrityConstraintViolation):
            self.sql(
                "UPDATE project_memberships SET support_expires_at = now() + interval '1 day' "
                "WHERE project_id = %s AND user_id = %s",
                self.project,
                self.helper,
            )


class ExpiredIssuerTests(_Support):
    """Invitations and links issued by support access stop working when it expires."""

    def setUp(self):
        super().setUp()
        self.inv = InvitationStore(self.db)
        self.join(role="admin", elevated=True)
        self.invitee = self.user("invitee")
        self.identities.link_identity(
            self.invitee,
            issuer="https://accounts.google.com",
            subject=secrets.token_hex(8),
            email="invitee@example.com",
            email_verified=True,
        )

    def test_an_expired_issuers_email_invitation_cannot_be_accepted(self):
        invitation = self.inv.create_email_invitation(
            self.project,
            "invitee@example.com",
            "member",
            invited_by_user_id=self.helper,
            token_hash=secrets.token_bytes(32),
            ttl_seconds=3600,
        )
        self.assertEqual(len(self.inv.pending_for_user(self.invitee)), 1)
        self.expire_now(self.helper)
        self.assertEqual(self.inv.pending_for_user(self.invitee), [])
        with self.assertRaises(InvitationUnavailableError) as caught:
            self.inv.accept_email_invitation(self.invitee, invitation_id=invitation.id)
        self.assertEqual(caught.exception.reason, "issuer_not_authorized")
        self.assertIsNone(self.store.role_of(self.project, self.invitee))

    def test_an_expired_issuers_invite_link_cannot_be_redeemed(self):
        token = secrets.token_bytes(32)
        self.inv.create_invite_link(
            self.project,
            "member",
            created_by_user_id=self.helper,
            token_hash=token,
            ttl_seconds=3600,
            max_uses=5,
        )
        self.expire_now(self.helper)
        with self.assertRaises(InvitationUnavailableError) as caught:
            self.inv.redeem_invite_link(self.invitee, token_hash=token)
        self.assertEqual(caught.exception.reason, "issuer_not_authorized")
        self.assertIsNone(self.store.role_of(self.project, self.invitee))


class EndedGrantInvitationTests(_Support):
    """What a support admin issued is revoked when the grant ends and never revives."""

    def setUp(self):
        super().setUp()
        self.inv = InvitationStore(self.db)
        self.join(role="admin", elevated=True)
        self.invitee = self.user("invitee")
        self.identities.link_identity(
            self.invitee,
            issuer="https://accounts.google.com",
            subject=secrets.token_hex(8),
            email="invitee@example.com",
            email_verified=True,
        )
        self.invitation = self.inv.create_email_invitation(
            self.project,
            "invitee@example.com",
            "member",
            invited_by_user_id=self.helper,
            token_hash=secrets.token_bytes(32),
            ttl_seconds=3600,
        )
        self.link_token = secrets.token_bytes(32)
        self.inv.create_invite_link(
            self.project,
            "member",
            created_by_user_id=self.helper,
            token_hash=self.link_token,
            ttl_seconds=3600,
            max_uses=5,
        )
        # An ordinary Admin's invitation is untouched by the support grant ending.
        self.ordinary_token = secrets.token_bytes(32)
        self.inv.create_invite_link(
            self.project,
            "viewer",
            created_by_user_id=self.manager,
            token_hash=self.ordinary_token,
            ttl_seconds=3600,
            max_uses=5,
        )

    def assert_revoked(self):
        self.assertEqual(self.inv.pending_for_user(self.invitee), [])
        self.assertEqual(self.inv.redeem_for_new_user(self.invitee), [])
        with self.assertRaises(InvitationUnavailableError) as caught:
            self.inv.accept_email_invitation(self.invitee, invitation_id=self.invitation.id)
        self.assertEqual(caught.exception.reason, "revoked")
        with self.assertRaises(InvitationUnavailableError) as caught:
            self.inv.redeem_invite_link(self.invitee, token_hash=self.link_token)
        self.assertEqual(caught.exception.reason, "revoked")
        self.assertIsNone(self.store.role_of(self.project, self.invitee))
        [(by,)] = self.sql(
            "SELECT revoked_by_user_id FROM project_email_invitations WHERE id = %s",
            self.invitation.id,
        )
        self.assertEqual(by, self.helper)
        events = [
            e
            for (e,) in self.sql(
                "SELECT event FROM security_audit_events WHERE project_id = %s "
                "AND event IN ('invitation.revoked', 'invite_link.revoked') ORDER BY id",
                self.project,
            )
        ]
        self.assertEqual(sorted(events), ["invitation.revoked", "invite_link.revoked"])
        self.inv.redeem_invite_link(self.invitee, token_hash=self.ordinary_token)
        self.assertEqual(self.store.role_of(self.project, self.invitee), "viewer")

    def test_expiry_then_joining_again_before_the_sweep(self):
        self.expire_now(self.helper)
        self.join(role="admin", elevated=True, reason="again")
        self.assert_revoked()

    def test_expiry_swept_then_joining_again(self):
        self.expire_now(self.helper)
        self.assertEqual(self.store.expire_support_access(), 1)
        self.join(role="admin", elevated=True, reason="again")
        self.assert_revoked()

    def test_platform_role_revoked_then_granted_again(self):
        self.admin_service.revoke_platform_admin(browser(self.root), self.helper, reason="r")
        self.admin_service.grant_platform_admin(browser(self.root), self.helper, reason="g")
        self.join(role="admin", elevated=True, reason="again")
        self.assert_revoked()

    def test_leaving_then_an_ordinary_admin_membership(self):
        self.projects.remove_member(browser(self.helper), self.project, self.helper)
        self.store.add_member(self.project, self.helper, "admin")
        self.assert_revoked()

    def test_removal_then_joining_again(self):
        self.projects.remove_member(browser(self.manager), self.project, self.helper)
        self.join(role="admin", elevated=True, reason="again")
        self.assert_revoked()

    def test_a_role_below_admin_then_admin_again(self):
        self.projects.change_role(browser(self.manager), self.project, self.helper, "viewer")
        self.projects.change_role(browser(self.manager), self.project, self.helper, "admin")
        self.assert_revoked()

    def test_an_active_grant_keeps_its_invitations(self):
        [pending] = self.inv.pending_for_user(self.invitee)
        self.assertEqual(pending.id, self.invitation.id)
        self.inv.redeem_invite_link(self.invitee, token_hash=self.link_token)
        self.assertEqual(self.store.role_of(self.project, self.invitee), "member")


class ConcurrentIssuanceTests(_Support):
    """Issuing an invitation and ending the grant serialize on the membership row.

    The grant ends through plain SQL on `platform_role_assignments` (the operator
    path), whose trigger cascades to the support membership without the Project
    lock. Each test holds one side's transaction open, waits until the other side
    is blocked on a lock, and only then commits.
    """

    def setUp(self):
        super().setUp()
        self.inv = InvitationStore(self.db)
        self.join(role="admin", elevated=True)
        self.invitee = self.user("invitee")
        self.identities.link_identity(
            self.invitee,
            issuer="https://accounts.google.com",
            subject=secrets.token_hex(8),
            email="invitee@example.com",
            email_verified=True,
        )

    def wait_until_blocked(self) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            [(waiting,)] = self.sql(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
            )
            if waiting:
                return
            time.sleep(0.02)
        self.fail("the other transaction never waited for the lock")

    def issue(self, kind: str, conn=None):
        if kind == "email":
            return self.inv.create_email_invitation(
                self.project,
                "invitee@example.com",
                "member",
                invited_by_user_id=self.helper,
                token_hash=secrets.token_bytes(32),
                ttl_seconds=3600,
                conn=conn,
            )
        return self.inv.create_invite_link(
            self.project,
            "member",
            created_by_user_id=self.helper,
            token_hash=secrets.token_bytes(32),
            ttl_seconds=3600,
            max_uses=5,
            conn=conn,
        )

    def revoke_by_sql(self, conn) -> None:
        conn.execute(
            "DELETE FROM platform_role_assignments WHERE user_id = %s AND role = 'platform_admin'",
            (self.helper,),
        )

    def regrant_and_rejoin(self) -> None:
        self.admin_service.grant_platform_admin(browser(self.root), self.helper, reason="back")
        self.join(role="admin", elevated=True, reason="again")

    def pending(self) -> tuple[int, int]:
        [(emails,)] = self.sql(
            "SELECT count(*) FROM project_email_invitations WHERE project_id = %s "
            "AND invited_by_user_id = %s AND status = 'pending'",
            self.project,
            self.helper,
        )
        [(links,)] = self.sql(
            "SELECT count(*) FROM project_invite_links WHERE project_id = %s "
            "AND created_by_user_id = %s AND revoked_at IS NULL",
            self.project,
            self.helper,
        )
        return emails, links

    def issuance_first(self, kind: str) -> None:
        errors: list[BaseException] = []
        with connect(self.url) as issuing, connect(self.url) as revoking:
            issuing.autocommit = False
            self.issue(kind, conn=issuing)

            def revoke():
                try:
                    with revoking.transaction():
                        self.revoke_by_sql(revoking)
                except BaseException as exc:  # noqa: BLE001 - surfaced below
                    errors.append(exc)

            thread = threading.Thread(target=revoke)
            thread.start()
            self.wait_until_blocked()
            issuing.commit()
            thread.join(30)
        self.assertEqual(errors, [])
        self.assertIsNone(self.store.role_of(self.project, self.helper))
        self.assertEqual(self.pending(), (0, 0))
        self.regrant_and_rejoin()
        self.assertEqual(self.pending(), (0, 0))
        self.assertEqual(self.inv.pending_for_user(self.invitee), [])

    def revocation_first(self, kind: str) -> None:
        outcome: list[object] = []
        with connect(self.url) as revoking:
            revoking.autocommit = False
            self.revoke_by_sql(revoking)

            def issue():
                try:
                    outcome.append(self.issue(kind))
                except InvitationUnavailableError as exc:
                    outcome.append(exc.reason)

            thread = threading.Thread(target=issue)
            thread.start()
            self.wait_until_blocked()
            revoking.commit()
            thread.join(30)
        self.assertEqual(outcome, ["issuer_not_authorized"])
        self.assertEqual(self.pending(), (0, 0))
        self.regrant_and_rejoin()
        self.assertEqual(self.pending(), (0, 0))

    def test_an_email_invitation_first_is_revoked_by_the_waiting_revocation(self):
        self.issuance_first("email")

    def test_an_invite_link_first_is_revoked_by_the_waiting_revocation(self):
        self.issuance_first("link")

    def test_a_revocation_first_refuses_the_waiting_email_invitation(self):
        self.revocation_first("email")

    def test_a_revocation_first_refuses_the_waiting_invite_link(self):
        self.revocation_first("link")


class StaleRowTests(_Support):
    """An expired grant the sweep has not removed never stands in for a membership."""

    def test_the_administrator_can_join_again_before_the_sweep(self):
        self.join()
        self.expire_now(self.helper)
        m = self.join(reason="again").membership
        self.assertEqual(self.store.role_of(self.project, self.helper), m.role)
        ended = [d["ended"] for *_, d in self.platform_events("support_access_ended")]
        self.assertEqual(ended, ["expired"])

    def test_an_ordinary_invitation_or_add_replaces_an_expired_grant(self):
        self.join()
        self.expire_now(self.helper)
        m = self.store.add_member(self.project, self.helper, "member")
        self.assertFalse(m.support)
        self.assertEqual(self.store.role_of(self.project, self.helper), "member")
        # The caller's audit settings are kept for its own change.
        added = self.store.audit_history(self.project, limit=2)
        self.assertEqual(
            [(e.event, e.reason) for e in added],
            [("member_added", None), ("member_removed", "Support access expired")],
        )

    def test_an_invitation_acceptance_is_not_a_no_op_on_an_expired_grant(self):
        inv = InvitationStore(self.db)
        self.identities.link_identity(
            self.helper,
            issuer="https://accounts.google.com",
            subject=secrets.token_hex(8),
            email="helper@example.com",
            email_verified=True,
        )
        self.join()
        self.expire_now(self.helper)
        invitation = inv.create_email_invitation(
            self.project,
            "helper@example.com",
            "member",
            invited_by_user_id=self.owner,
            token_hash=secrets.token_bytes(32),
            ttl_seconds=3600,
        )
        accepted = inv.accept_email_invitation(self.helper, invitation_id=invitation.id)
        self.assertEqual(accepted.membership.role, "member")
        self.assertFalse(accepted.already_member)
        self.assertEqual(self.store.role_of(self.project, self.helper), "member")

    def test_an_expired_grant_is_no_member_to_change_and_is_not_counted(self):
        self.join()
        self.expire_now(self.helper)
        self.denied(
            lambda: self.projects.change_role(
                browser(self.owner), self.project, self.helper, "admin"
            ),
            "member_not_found",
        )
        project = self.store.get_project(self.project)
        assert project is not None
        summary = self.admin_service.project_summaries(browser(self.root), [project])
        self.assertEqual(summary[self.project].member_count, 3)  # owner, manager, runner


class RevocationTests(_Support):
    def test_revoking_platform_admin_ends_support_access(self):
        self.join(role="member", elevated=True)
        self.admin_service.revoke_platform_admin(
            browser(self.root), self.helper, reason="left the team"
        )
        self.assertIsNone(self.store.role_of(self.project, self.helper))
        [(target, actor, reason, details)] = self.platform_events("support_access_ended")
        self.assertEqual((target, actor, reason), (self.helper, self.root, "left the team"))
        self.assertEqual(details["ended"], "platform_role_revoked")

    def test_the_sweeper_without_a_registry_only_expires_support_access(self):
        expire = mock.Mock(return_value=0)
        sweeper = RecoverySweeper(
            None, timedelta(minutes=5), interval=300, expire_support_access=expire
        )
        sweeper.sweep()
        expire.assert_called_once_with()


class OwnerRuleTests(_Support):
    def test_support_access_never_becomes_the_owner(self):
        self.join(role="admin", elevated=True)
        with self.assertRaises(OwnerRuleError):
            self.projects.transfer_ownership(browser(self.owner), self.project, self.helper)
        project = self.store.get_project(self.project)
        assert project is not None
        self.assertEqual(project.owner_user_id, self.owner)

    def test_a_support_admin_is_not_the_admin_who_would_remain(self):
        self.join(role="admin", elevated=True)
        # The Owner is no longer active, so the real Admin is the last who manages it.
        self.identities.set_user_status(self.owner, "disabled")
        impact = self.admin_service.deletion_impact(browser(self.root), self.manager)
        self.assertIn("last_project_admin", impact.blockers)
        self.assertEqual([p.id for p in impact.sole_admin_projects], [self.project])
        # And the support Admin's own access never blocks deleting them.
        impact = self.admin_service.deletion_impact(browser(self.root), self.helper)
        self.assertNotIn("last_project_admin", impact.blockers)


class SupportHTTPTests(_HTTP):
    def setUp(self):
        super().setUp()
        self.serve(None)
        self.owner = self.user("owner")
        self.project = owned_project(self.projects, self.owner, "Telescope").id
        self.helper = self.admin("helper")
        self.path = f"/api/admin/projects/{self.project}/support"

    def test_join_as_support_over_http(self):
        status, answer = self.call(
            "POST", self.path, cookie=self.token(self.helper), body={"reason": "Run 42 failed"}
        )
        self.assertEqual(status, 201, answer)
        self.assertEqual(answer["membership"]["role"], "viewer")
        self.assertIsNotNone(answer["membership"]["support_expires_at"])
        self.assertEqual(answer["notified"], 0)
        # The Owner sees it in the member list and the reason in the Activity.
        status, members = self.call(
            "GET", f"/api/projects/{self.project}/members", cookie=self.token(self.owner)
        )
        self.assertEqual(status, 200, members)
        listed = {m["user_id"]: m for m in members["members"]}
        self.assertEqual(
            listed[str(self.helper)]["support_expires_at"],
            answer["membership"]["support_expires_at"],
        )
        self.assertIsNone(listed[str(self.owner)]["support_expires_at"])
        status, history = self.call(
            "GET", f"/api/projects/{self.project}/audit", cookie=self.token(self.owner)
        )
        self.assertEqual(status, 200, history)
        self.assertEqual(history["events"][0]["reason"], "Run 42 failed")
        self.assertIsNotNone(history["events"][0]["support_expires_at"])
        # Joining again is a conflict.
        status, answer = self.call(
            "POST", self.path, cookie=self.token(self.helper), body={"reason": "again"}
        )
        self.assertEqual((status, answer), (409, {"error": "already_member"}))

    def test_refusals_over_http(self):
        cli = self.token(self.helper, "cli", "projects:read jobs:run")
        cases = [
            ({"cookie": self.token(self.owner)}, {"reason": "x"}, "platform_admin_required"),
            ({"bearer": cli}, {"reason": "x"}, "browser_only"),
            (
                {"cookie": self.token(self.helper)},
                {"reason": "x", "role": "owner"},
                "owner_by_transfer_only",
            ),
        ]
        for auth, body, reason in cases:
            with self.subTest(reason=reason):
                status, answer = self.call("POST", self.path, body=body, **auth)
                self.assertEqual((status, answer), (403, {"error": "forbidden", "reason": reason}))
        for body in (
            {},
            {"reason": "x", "role": "admin"},
            {"reason": "x", "expires_in_hours": 169},
            {"reason": "x", "expires_in_hours": 0},
            {"reason": "x", "expires_in_hours": 10**30},
            {"reason": "x", "expires_in_hours": "24"},
            {"reason": "x", "elevated": "yes"},
        ):
            with self.subTest(body=body):
                status, answer = self.call(
                    "POST", self.path, cookie=self.token(self.helper), body=body
                )
                self.assertEqual((status, answer), (400, {"error": "invalid_request"}))
        self.assertIsNone(self.store.role_of(self.project, self.helper))

    def test_elevated_role_and_expiry_over_http(self):
        status, answer = self.call(
            "POST",
            self.path,
            cookie=self.token(self.helper),
            body={"reason": "x", "role": "member", "elevated": True, "expires_in_hours": 168},
        )
        self.assertEqual(status, 201, answer)
        self.assertEqual(answer["membership"]["role"], "member")
        expires = datetime.fromisoformat(answer["membership"]["support_expires_at"])
        self.assertAlmostEqual((expires - datetime.now(UTC)).total_seconds(), 168 * 3600, delta=120)
