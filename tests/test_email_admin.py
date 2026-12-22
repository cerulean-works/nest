"""Test email from the privileged management API and the Console (A07, G03, #140).

The API tests drive `/api/admin/email` on a real auth listener and PostgreSQL. The
messages go out through the real outbox, delivery worker and SMTP transport to
the in-process fake SMTP server in `fake_smtp`, with real TLS checked against a
test CA. Nothing contacts a real mail provider. The browser tests drive the
Console's Platform › Email page in Chromium.
"""

import re
import secrets
import threading
import time
import uuid
from typing import Any, ClassVar

from admin_fixture import owned_project
from fake_smtp import FakeSMTPServer
from test_console import HOME, OPS, _BrowserBase, _ConsoleBase
from test_email import CERTS, PASSWORD, email_config

from nest.authz.email_test import TEST_EMAIL_LIMITS, TestEmailLimits
from nest.db import EmailOutbox
from nest.db.identity import UserDeletedError
from nest.mail import EmailService, OutboxWorker, SMTPEmailSender

OUTSIDER = "no-account.tester@example.net"
"""An address that belongs to no Nest User."""

TESTS = "/api/admin/email/tests"


class _EmailBase(_ConsoleBase):
    """The listener with email enabled: the real outbox and SMTP sender, worker run by hand."""

    email_enabled = True
    smtp_overrides: ClassVar[dict[str, str]] = {}

    def email_service(self) -> Any:
        if not self.email_enabled:
            return None
        self.smtp = FakeSMTPServer(CERTS, username="nest@example.com", password=PASSWORD)
        self.smtp.__enter__()
        self.addCleanup(self.smtp.__exit__, None, None, None)
        config = email_config(
            NEST_SMTP_PORT=str(self.smtp.port), NEST_SMTP_TIMEOUT="5", **self.smtp_overrides
        )
        self.outbox = EmailOutbox(
            self.db, "example.com", max_attempts=3, retry_delay=0.01, retry_max_delay=0.05
        )
        # Started by hand (`deliver`), so each test decides when delivery happens.
        self.worker = OutboxWorker(self.outbox, SMTPEmailSender(config), poll_interval=60)
        return EmailService(config, self.outbox, self.worker)

    def setUp(self):
        super().setUp()
        self.admin = self.identities.create_user(
            display_name="Ada Admin", email="ada@example.org"
        ).id
        self.identities.grant_platform_role(self.admin, **OPS)
        self.cookie = self.token(self.admin)

    def send(self, recipient: str = OUTSIDER, request_id: str | None = None, cookie=None):
        return self.call(
            "POST",
            TESTS,
            cookie or self.cookie,
            {"recipient": recipient, "request_id": request_id or str(uuid.uuid4())},
        )

    def set_limits(self, **limits: int) -> None:
        server = self.http.server
        assert server is not None
        server.email_tests.limits = TestEmailLimits(**limits)

    def deliver(self) -> dict[str, int]:
        self.conn.execute("UPDATE email_outbox SET next_attempt_at = now()")
        return self.worker.deliver_once()

    def rows(self) -> list[tuple]:
        return self.conn.execute(
            "SELECT message_key, kind, status FROM email_outbox ORDER BY id"
        ).fetchall()

    def business_state(self) -> tuple:
        """Everything a test message must never change."""
        return tuple(
            self.conn.execute(
                f"SELECT count(*), md5(string_agg(t::text, ',')) FROM {table} t"
            ).fetchone()
            for table in (
                "users",
                "projects",
                "project_memberships",
                "project_email_invitations",
                "platform_role_assignments",
                "user_sessions",
            )
        )


class EmailTestAPITests(_EmailBase):
    def test_settings_name_nothing_secret(self):
        status, answer = self.call("GET", "/api/admin/email", self.cookie)
        self.assertEqual(status, 200)
        self.assertEqual(
            {k: answer[k] for k in ("enabled", "provider", "sender", "tls_mode")},
            {"enabled": True, "provider": "smtp", "sender": "nest@example.com",
             "tls_mode": "starttls"},
        )  # fmt: skip
        self.assertTrue(answer["authenticated"])
        self.assertTrue(answer["custom_ca"])
        self.assertEqual(answer["public_url"], "https://nest.example.com")
        self.assertEqual(answer["limits"]["per_admin_per_hour"], 5)
        text = repr(answer)
        for secret in (PASSWORD, "localhost", str(self.smtp.port), CERTS.ca):
            self.assertNotIn(secret, text)

    def test_a_test_message_reaches_smtp_for_an_address_with_no_account(self):
        before = self.business_state()
        status, queued = self.send(OUTSIDER)
        self.assertEqual(status, 201, queued)
        self.assertEqual((queued["status"], queued["attempts"]), ("pending", 0))
        self.assertEqual(queued["recipient_hint"], "n•••@example.net")
        self.assertEqual(queued["requested_by"]["id"], str(self.admin))
        self.assertNotIn(OUTSIDER, repr(queued))
        self.assertEqual(self.deliver()["sent"], 1)
        [message] = self.smtp.messages
        self.assertEqual(message.recipients, [OUTSIDER])
        self.assertEqual(message.mail_from, "nest@example.com")
        self.assertTrue(message.tls)
        self.assertEqual(message.authenticated_as, "nest@example.com")
        self.assertIn("Subject: Nest test email (nest.example.com)", message.data)
        self.assertIn("Deployment: https://nest.example.com", message.data)
        self.assertIn(f"Reference: {queued['request_id']}", message.data)
        self.assertNotIn("/invitations", message.data)
        self.assertNotIn("token", message.data.lower())
        status, after = self.call("GET", f"{TESTS}/{queued['id']}", self.cookie)
        self.assertEqual((status, after["status"], after["attempts"]), (200, "sent", 1))
        self.assertIsNotNone(after["sent_at"])
        # The stored body goes once sent, as for every outbox message.
        self.assertEqual(
            self.conn.execute(
                "SELECT body_text FROM email_outbox WHERE id = %s", (queued["id"],)
            ).fetchone(),
            (None,),
        )
        self.assertEqual(self.business_state(), before)
        [audit] = self.conn.execute(
            "SELECT outcome, actor_user_id, resource_type, resource_id, details::text "
            "FROM security_audit_events WHERE event = 'admin.email.test'"
        ).fetchall()
        self.assertEqual(audit[:4], ("succeeded", self.admin, "email_test", str(queued["id"])))
        self.assertNotIn(OUTSIDER, audit[4])
        self.assertNotIn("example.net", audit[4])

    def test_a_retried_request_queues_nothing_more_and_a_new_one_sends_again(self):
        request = str(uuid.uuid4())
        status, first = self.send(OUTSIDER, request)
        self.assertEqual(status, 201)
        status, again = self.send(OUTSIDER, request)
        self.assertEqual((status, again["id"], again["replayed"]), (200, first["id"], True))
        # The same key for another address is a client bug, not a send.
        status, answer = self.send("someone.else@example.net", request)
        self.assertEqual((status, answer), (409, {"error": "request_id_reused"}))
        self.assertEqual(
            self.conn.execute(
                "SELECT outcome, reason, actor_user_id FROM security_audit_events "
                "WHERE event = 'admin.email.test' AND outcome = 'denied'"
            ).fetchall(),
            [("denied", "request_id_reused", self.admin)],
        )
        status, second = self.send(OUTSIDER)
        self.assertEqual(status, 201)
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(self.deliver()["sent"], 2)
        self.assertEqual([m.recipients for m in self.smtp.messages], [[OUTSIDER], [OUTSIDER]])
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM security_audit_events WHERE event = 'admin.email.test' "
                "AND outcome = 'succeeded'"
            ).fetchone(),
            (2,),
        )
        status, history = self.call("GET", TESTS, self.cookie)
        self.assertEqual([t["id"] for t in history["tests"]], [second["id"], first["id"]])

    def test_another_admins_request_id_is_a_different_message(self):
        other = self.identities.create_user(display_name="Bo").id
        self.identities.grant_platform_role(other, **OPS)
        request = str(uuid.uuid4())
        _, mine = self.send(OUTSIDER, request)
        status, theirs = self.send(OUTSIDER, request, cookie=self.token(other))
        self.assertEqual(status, 201)
        self.assertNotEqual(mine["id"], theirs["id"])
        self.assertEqual(theirs["requested_by"], {"id": str(other), "name": "Bo"})

    def test_only_active_platform_admins_with_a_browser_session(self):
        owner = self.user("owner")
        project = owned_project(self.service, owner, "lab").id
        project_admin = self.user("project admin")
        self.service.add_member(_browser(owner), project, project_admin, "admin")
        plain = self.user("plain")
        disabled = self.user("disabled admin")
        self.identities.grant_platform_role(disabled, **OPS)
        disabled_cookie = self.token(disabled)
        self.identities.set_user_status(disabled, "disabled")
        revoked = self.user("revoked admin")
        self.identities.grant_platform_role(revoked, **OPS)
        revoked_cookie = self.token(revoked)
        self.identities.revoke_platform_role(revoked, **OPS)
        cases = {
            "ordinary user": (self.token(plain), 403),
            "Project Owner": (self.token(owner), 403),
            "Project Admin": (self.token(project_admin), 403),
            "revoked admin": (revoked_cookie, 403),
            # Disabling a User ends their sessions.
            "disabled admin": (disabled_cookie, 401),
        }
        for name, (cookie, expected) in cases.items():
            for method, path in (("GET", "/api/admin/email"), ("GET", TESTS), ("POST", TESTS)):
                with self.subTest(name, method=method, path=path):
                    body = {"recipient": OUTSIDER, "request_id": str(uuid.uuid4())}
                    status, answer = self.call(method, path, cookie, body)
                    self.assertEqual(status, expected, answer)
                    if expected == 403:
                        self.assertEqual(answer["reason"], "platform_admin_required")
        cli = self.token(self.admin, kind="cli", scope="projects:read")
        for bearer, expected in ((cli, 403), ("nest_svc_" + secrets.token_urlsafe(32), 401)):
            with self.subTest(bearer=bearer[:9]):
                status, _, text = self.request(
                    "POST",
                    TESTS,
                    headers={"Authorization": f"Bearer {bearer}"},
                    body={"recipient": OUTSIDER, "request_id": str(uuid.uuid4())},
                )
                self.assertEqual(status, expected, text)
        self.assertEqual(self.rows(), [])
        denied = self.conn.execute(
            "SELECT count(*) FROM security_audit_events WHERE event = 'admin.email.test' "
            "AND outcome = 'denied'"
        ).fetchone()[0]
        self.assertGreaterEqual(denied, 4)

    def test_a_deleted_admin_is_refused_and_their_queued_message_still_delivers(self):
        other = self.identities.create_user(display_name="Bo Gone").id
        self.identities.grant_platform_role(other, **OPS)
        other_cookie = self.token(other)
        _, queued = self.send(cookie=other_cookie)
        self.identities.delete_user(other)
        before = self.business_state()
        # Deletion revokes every session, and a deleted User gets no new one.
        status, _ = self.send(cookie=other_cookie)
        self.assertEqual(status, 401)
        with self.assertRaises(UserDeletedError):
            self.token(other)
        # A message already queued is the deployment's: it is delivered and still listed.
        self.assertEqual(self.deliver()["sent"], 1)
        status, history = self.call("GET", TESTS, self.cookie)
        [shown] = history["tests"]
        self.assertEqual((shown["id"], shown["status"]), (queued["id"], "sent"))
        self.assertEqual(shown["requested_by"], {"id": str(other), "name": "Bo Gone"})
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.business_state(), before)

    def test_an_expired_or_revoked_session_is_refused(self):
        self.conn.execute(
            "UPDATE session_access_tokens "
            "SET created_at = now() - interval '2 min', expires_at = now() - interval '1 min'"
        )
        status, _ = self.send()
        self.assertEqual(status, 401)
        cookie = self.token(self.admin)
        sessions = self.conn.execute("SELECT id FROM user_sessions").fetchall()
        for (sid,) in sessions:
            self.identities.revoke_session(sid)
        status, _ = self.send(cookie=cookie)
        self.assertEqual(status, 401)
        self.assertEqual(self.rows(), [])

    def test_cross_site_and_non_json_requests_queue_nothing(self):
        body = {"recipient": OUTSIDER, "request_id": str(uuid.uuid4())}
        status, answer = self.call("POST", TESTS, self.cookie, body, origin="https://evil.example")
        self.assertEqual((status, answer["error"]), (403, "cross_origin"))
        status, answer = self.call("POST", TESTS, self.cookie, body, origin=None)
        self.assertEqual((status, answer["error"]), (403, "cross_origin"))
        status, _, _ = self.request(
            "POST",
            TESTS,
            cookie=self.cookie,
            headers={"Origin": self.base, "Content-Type": "text/plain"},
            raw=b'{"recipient": "x@example.org"}',
        )
        self.assertEqual(status, 415)
        self.assertEqual(self.rows(), [])

    def test_only_one_valid_address_and_no_content_is_accepted(self):
        bad = [
            "not-an-address",
            "a@localhost",
            "one@example.org, two@example.org",
            "one@example.org;two@example.org",
            "x@example.org\r\nBcc: victim@example.org",
            "x@example.org\nSubject: hi",
            "Ada <ada@example.org>",
            "a" * 320 + "@example.org",
            "",
            ["one@example.org", "two@example.org"],
            None,
            42,
        ]
        for recipient in bad:
            with self.subTest(recipient=recipient):
                status, answer = self.call(
                    "POST",
                    TESTS,
                    self.cookie,
                    {"recipient": recipient, "request_id": str(uuid.uuid4())},
                )
                self.assertEqual((status, answer), (400, {"error": "invalid_request"}))
        for extra in ("subject", "body", "body_text", "from", "sender", "cc", "bcc", "headers",
                      "smtp_host", "recipients"):  # fmt: skip
            with self.subTest(extra=extra):
                status, _ = self.call(
                    "POST",
                    TESTS,
                    self.cookie,
                    {"recipient": OUTSIDER, "request_id": str(uuid.uuid4()), extra: "x"},
                )
                self.assertEqual(status, 400)
        for request_id in (None, "", "1", "not-a-uuid", 7):
            with self.subTest(request_id=request_id):
                status, _ = self.call(
                    "POST", TESTS, self.cookie, {"recipient": OUTSIDER, "request_id": request_id}
                )
                self.assertEqual(status, 400)
        self.assertEqual(self.rows(), [])

    def test_content_fields_are_refused_only_after_authorization(self):
        probe = {"recipient": OUTSIDER, "request_id": str(uuid.uuid4()), "subject": "x"}
        status, answer = self.call("POST", TESTS, self.token(self.user("plain")), probe)
        self.assertEqual((status, answer["reason"]), (403, "platform_admin_required"))
        status, _, _ = self.request(
            "POST",
            TESTS,
            headers={"Authorization": f"Bearer {self.token(self.admin, kind='cli')}"},
            body=probe,
        )
        self.assertEqual(status, 403)
        self.assertEqual(
            self.conn.execute(
                "SELECT reason FROM security_audit_events WHERE event = 'admin.email.test' "
                "ORDER BY id"
            ).fetchall(),
            [("platform_admin_required",), ("browser_only",)],
        )
        status, answer = self.call("POST", TESTS, self.cookie, probe)
        self.assertEqual((status, answer), (400, {"error": "invalid_request"}))
        self.assertEqual(self.rows(), [])

    def test_limits_per_admin_and_per_deployment(self):
        for _ in range(TEST_EMAIL_LIMITS.per_admin_per_hour):
            self.assertEqual(self.send()[0], 201)
            self.deliver()
        status, _, text = self.request(
            "POST",
            TESTS,
            cookie=self.cookie,
            headers={"Origin": self.base, "Sec-Fetch-Site": "same-origin"},
            body={"recipient": OUTSIDER, "request_id": str(uuid.uuid4())},
        )
        self.assertEqual(status, 429, text)
        self.assertIn('"limit": "admin"', text)
        # A retry of an admitted request is still answered: it queues nothing new.
        first = self.conn.execute(
            "SELECT split_part(message_key, ':', 3) FROM email_outbox ORDER BY id LIMIT 1"
        ).fetchone()[0]
        self.assertEqual(self.send(OUTSIDER, first)[0], 200)
        other = self.identities.create_user(display_name="Bo").id
        self.identities.grant_platform_role(other, **OPS)
        other_cookie = self.token(other)
        self.set_limits(per_deployment_per_hour=6)
        self.assertEqual(self.send(cookie=other_cookie)[0], 201)
        status, answer = self.send(cookie=other_cookie)
        self.assertEqual((status, answer["limit"]), (429, "deployment"))
        self.assertGreater(answer["retry_after"], 3000)
        self.assertEqual(len(self.rows()), 6)
        audited = self.conn.execute(
            "SELECT reason, details->>'limit' FROM security_audit_events "
            "WHERE event = 'admin.email.test' AND outcome = 'denied' ORDER BY id"
        ).fetchall()
        self.assertEqual(audited, [("rate_limited", "admin"), ("rate_limited", "deployment")])

    def test_unsent_test_messages_are_bounded_so_invitations_keep_flowing(self):
        self.set_limits(unsent=2)
        self.assertEqual(self.send()[0], 201)
        self.assertEqual(self.send()[0], 201)
        status, answer = self.send()
        self.assertEqual((status, answer["limit"]), (429, "unsent"))
        self.outbox.enqueue(
            message_key="invitation:1:send:1",
            kind="project_invitation",
            recipient="invitee@example.org",
            subject="Invitation",
            body_text="https://nest.example.com/invitations/accept#token=x\n",
            subject_ref="invitation:1",
        )
        self.assertEqual(self.deliver()["sent"], 3)
        self.assertEqual(self.send()[0], 201)

    def test_concurrent_requests_respect_the_limit_and_the_key(self):
        results: list[int] = []
        lock = threading.Lock()

        def go(request_id: str | None = None):
            status, _ = self.send(OUTSIDER, request_id)
            with lock:
                results.append(status)

        threads = [threading.Thread(target=go) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        limit = TEST_EMAIL_LIMITS.per_admin_per_hour
        self.assertEqual(sorted(results), [201] * limit + [429] * (12 - limit))
        self.conn.execute("DELETE FROM email_outbox")
        results.clear()
        same = str(uuid.uuid4())
        threads = [threading.Thread(target=go, args=(same,)) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), [200] * 7 + [201])
        self.assertEqual(len(self.rows()), 1)

    def test_other_outbox_messages_are_never_shown(self):
        invitation = self.outbox.enqueue(
            message_key="invitation:9:send:1",
            kind="project_invitation",
            recipient="invitee@example.org",
            subject="Invitation",
            body_text="https://nest.example.com/invitations/accept#token=secret-token\n",
            subject_ref="invitation:9",
        )
        # A row that claims the test kind but has no test key is not a test message either.
        forged = self.outbox.enqueue(
            message_key="forged:1",
            kind="test_email",
            recipient="invitee@example.org",
            subject="x",
            body_text="x\n",
        )
        for row in (invitation, forged):
            status, answer = self.call("GET", f"{TESTS}/{row.id}", self.cookie)
            self.assertEqual((status, answer), (404, {"error": "not_found"}))
        status, history = self.call("GET", TESTS, self.cookie)
        self.assertEqual((status, history), (200, {"tests": []}))
        for path in (f"{TESTS}/abc", f"{TESTS}/-1", f"{TESTS}/{'9' * 30}", f"{TESTS}/1/x"):
            status, _ = self.call("GET", path, self.cookie)
            self.assertEqual(status, 404, path)


class EmailTestRetentionTests(_EmailBase):
    """Finished test messages are deleted after the retention; their keys stay used."""

    def age(self, message_id: int, days: int) -> None:
        self.conn.execute(
            "UPDATE email_outbox SET created_at = created_at - make_interval(days => %s) "
            "WHERE id = %s",
            (days, message_id),
        )

    def test_finished_test_messages_are_deleted_and_never_sent_again(self):
        request = str(uuid.uuid4())
        _, old = self.send(OUTSIDER, request)
        _, failed = self.send("will-bounce@example.net")
        self.smtp.fail("RCPT", 250, 550)
        self.assertEqual(self.deliver(), {"sent": 1, "retrying": 0, "failed": 1, "superseded": 0})
        _, recent = self.send("recent@example.net")
        self.deliver()
        _, waiting = self.send("waiting@example.net")
        invitation = self.outbox.enqueue(
            message_key="invitation:1:send:1",
            kind="project_invitation",
            recipient="invitee@example.org",
            subject="Invitation",
            body_text="https://nest.example.com/invitations/accept#token=x\n",
            subject_ref="invitation:1",
        )
        for row in (old["id"], failed["id"], waiting["id"], invitation.id):
            self.age(row, 31)
        self.age(recent["id"], 29)
        self.assertEqual(self.worker.purge_expired(), 2)
        kept = {r[0] for r in self.conn.execute("SELECT id FROM email_outbox").fetchall()}
        # Unsent messages wait for their outcome; invitations and recent tests stay.
        self.assertEqual(kept, {recent["id"], waiting["id"], invitation.id})
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM email_outbox WHERE recipient IN (%s, %s)",
                (OUTSIDER, "will-bounce@example.net"),
            ).fetchone(),
            (0,),
        )
        # The audit record keeps the key used: a late retry sends nothing.
        sent_before = len(self.smtp.messages)
        status, answer = self.send(OUTSIDER, request)
        self.assertEqual((status, answer), (409, {"error": "request_id_reused"}))
        self.assertNotIn(OUTSIDER, self.conn.execute(
            "SELECT string_agg(details::text, ' ') FROM security_audit_events"
        ).fetchone()[0])  # fmt: skip
        self.deliver()
        # Only what was still waiting: the unsent test message and the invitation.
        self.assertEqual(
            sorted(m.recipients[0] for m in self.smtp.messages[sent_before:]),
            ["invitee@example.org", "waiting@example.net"],
        )
        # Another administrator's identical request ID is a different send.
        other = self.identities.create_user(display_name="Bo").id
        self.identities.grant_platform_role(other, **OPS)
        self.assertEqual(self.send(OUTSIDER, request, cookie=self.token(other))[0], 201)
        # `waiting` has finished since, and is past the retention; the invitation stays.
        self.assertEqual(self.worker.purge_expired(), 1)
        self.assertIsNotNone(self.outbox.status("invitation:1:send:1"))

    def test_the_worker_applies_retention_on_its_own(self):
        _, old = self.send()
        self.deliver()
        self.age(old["id"], 31)
        worker = OutboxWorker(self.outbox, self.worker.sender, poll_interval=0.05)
        worker.start()
        self.addCleanup(worker.stop, 5)
        for _ in range(100):
            if self.rows() == []:
                break
            time.sleep(0.05)
        self.assertEqual(self.rows(), [])


class EmailTestDeliveryTests(_EmailBase):
    """Failures of the real transport, recorded and shown without anything private."""

    def outcome(self, queued) -> dict:
        status, answer = self.call("GET", f"{TESTS}/{queued['id']}", self.cookie)
        self.assertEqual(status, 200)
        text = repr(answer)
        for private in (OUTSIDER, PASSWORD):
            self.assertNotIn(private, text)
        return answer

    def test_a_permanent_rejection_fails_at_once(self):
        self.smtp.fail("RCPT", 550)
        _, queued = self.send()
        self.assertEqual(self.deliver()["failed"], 1)
        answer = self.outcome(queued)
        self.assertEqual(
            (answer["status"], answer["attempts"], answer["last_error"], answer["last_error_kind"]),
            ("failed", 1, "SMTPRecipientsRefused code=550", "permanent"),
        )

    def test_a_transient_failure_is_retried_until_accepted(self):
        self.smtp.fail("MAIL", 451)
        _, queued = self.send()
        self.assertEqual(self.deliver()["retrying"], 1)
        answer = self.outcome(queued)
        self.assertEqual((answer["status"], answer["attempts"]), ("pending", 1))
        self.assertEqual(answer["last_error"], "SMTPSenderRefused code=451")
        self.assertEqual(self.deliver()["sent"], 1)
        answer = self.outcome(queued)
        self.assertEqual((answer["status"], answer["attempts"]), ("sent", 2))
        self.assertIsNone(answer["last_error"])

    def test_wrong_credentials_are_reported_by_code(self):
        self.smtp.state.password = "another-password"
        _, queued = self.send()
        for _ in range(3):
            self.deliver()
        answer = self.outcome(queued)
        self.assertEqual((answer["status"], answer["attempts"]), ("failed", 3))
        self.assertEqual(answer["last_error"], "SMTPAuthenticationError code=535")
        self.assertEqual(self.smtp.messages, [])


class EmailTestUntrustedCertificateTests(_EmailBase):
    smtp_overrides: ClassVar[dict[str, str]] = {"NEST_SMTP_CA_FILE": CERTS.other_ca}

    def test_an_unverified_certificate_is_never_used(self):
        _, queued = self.send()
        self.deliver()
        status, answer = self.call("GET", f"{TESTS}/{queued['id']}", self.cookie)
        self.assertEqual((status, answer["status"]), (200, "pending"))
        self.assertTrue(answer["last_error"].startswith("SSLCertVerificationError"))
        self.assertEqual(self.smtp.messages, [])
        self.assertNotIn("AUTH", " ".join(self.smtp.state.commands))


class EmailTestInvitationRegressionTests(_EmailBase):
    def test_invitation_email_is_unaffected(self):
        owner = self.user("owner")
        project = owned_project(self.service, owner, "lab").id
        _, queued = self.send()
        status, issued = self.call(
            "POST",
            f"/api/projects/{project}/invitations",
            self.token(owner),
            {"email": "invitee@example.org", "role": "member", "send_email": True},
        )
        self.assertEqual((status, issued["emailed"]), (201, True), issued)
        self.assertEqual(self.deliver()["sent"], 2)
        subjects = sorted(
            re.findall(r"^Subject: ([^\r\n]*)", m.data, re.MULTILINE)[0] for m in self.smtp.messages
        )
        self.assertEqual(
            subjects, ["Invitation to join lab on Nest", "Nest test email (nest.example.com)"]
        )
        self.assertEqual(
            self.conn.execute("SELECT status FROM project_email_invitations").fetchall(),
            [("pending",)],
        )
        # Test messages never show up in an invitation's delivery state, or the reverse.
        status, history = self.call("GET", TESTS, self.cookie)
        self.assertEqual([t["id"] for t in history["tests"]], [queued["id"]])
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM security_audit_events WHERE event LIKE 'invitation.email%%'"
            ).fetchone(),
            (1,),
        )


class EmailDisabledAPITests(_EmailBase):
    email_enabled = False

    def test_disabled_delivery_says_so_and_never_queues(self):
        status, answer = self.call("GET", "/api/admin/email", self.cookie)
        self.assertEqual((status, answer["enabled"], answer["sender"]), (200, False, None))
        status, answer = self.send()
        self.assertEqual((status, answer), (409, {"error": "email_disabled"}))
        self.assertEqual(self.rows(), [])
        self.assertEqual(
            self.conn.execute(
                "SELECT reason FROM security_audit_events WHERE event = 'admin.email.test'"
            ).fetchall(),
            [("email_disabled",)],
        )
        # A non-admin learns nothing, not even that email is off.
        status, answer = self.send(cookie=self.token(self.user("plain")))
        self.assertEqual((status, answer["reason"]), (403, "platform_admin_required"))


def _browser(user_id):
    from test_authz import browser

    return browser(user_id)


class _EmailBrowserBase(_EmailBase, _BrowserBase):
    def open_email(self):
        me = self.sign_in()
        self.identities.grant_platform_role(me, **OPS)
        self.page.reload()
        self.page.get_by_role("heading", name=HOME, level=1).wait_for()
        self.nav.get_by_role("link", name="Email").click()
        self.page.get_by_role("heading", name="Email", level=1).wait_for()
        return me


class EmailTestBrowserTests(_EmailBrowserBase):
    def test_admin_sends_repeat_test_messages_and_watches_them_arrive(self):
        self.open_email()
        page = self.page
        page.get_by_text("Email delivery is on").wait_for()
        page.get_by_text("nest@example.com").first.wait_for()
        recipient = page.get_by_label("Recipient")
        # The admin's own verified address is offered first.
        self.assertEqual(recipient.input_value(), self.fake.account.email)
        recipient.fill(OUTSIDER)
        page.get_by_role("button", name="Send test email").click()
        self.note(f"Test email queued for {OUTSIDER}.")
        table = page.get_by_role("table", name="Recent test emails")
        table.get_by_text("Queued").first.wait_for()
        self.deliver()
        table.get_by_text("Accepted by SMTP").first.wait_for(timeout=15_000)
        # The Status column says what Accepted by SMTP doesn't prove (its header's hint).
        status = table.get_by_role("columnheader", name="Status")
        self.assertIn(
            "doesn’t prove it reached the inbox", status.get_attribute("aria-description") or ""
        )
        # The same address again, on purpose: a second message.
        page.get_by_role("button", name="Send test email").click()
        # The first notice can still be showing: wait for the second message itself.
        page.wait_for_function(
            "() => document.querySelectorAll('[role=table] [data-keyrow]').length === 2"
        )
        self.deliver()
        page.wait_for_function(
            "() => document.querySelectorAll('[role=table] [data-keyrow]').length === 2"
            " && [...document.querySelectorAll('[role=table] [data-keyrow]')]"
            ".every(r => r.textContent.includes('Accepted by SMTP'))",
            timeout=15_000,
        )
        self.assertEqual([m.recipients for m in self.smtp.messages], [[OUTSIDER], [OUTSIDER]])
        self.assertEqual(self.posted.count(TESTS), 2)
        self.assert_clean()

    def test_typing_replaces_the_offered_address_and_narrow_history_names_the_recipient(self):
        self.open_email()
        page = self.page
        recipient = page.get_by_label("Recipient")
        self.assertEqual(recipient.input_value(), self.fake.account.email)
        # A click into the field selects the offered address: typing replaces it.
        recipient.click()
        page.keyboard.type(OUTSIDER)
        self.assertEqual(recipient.input_value(), OUTSIDER)
        # Once edited, a click places the caret as usual.
        recipient.click()
        page.keyboard.press("End")
        page.keyboard.type("x")
        self.assertEqual(recipient.input_value(), OUTSIDER + "x")
        recipient.fill(OUTSIDER)
        page.get_by_role("button", name="Send test email").click()
        self.note(f"Test email queued for {OUTSIDER}.")
        table = page.get_by_role("table", name="Recent test emails")
        table.get_by_text("Queued").first.wait_for()
        # At a side-pane width the To column is hidden; the row still names the recipient.
        page.set_viewport_size({"width": 400, "height": 800})
        header = table.get_by_role("columnheader", name="To")
        header.wait_for(state="hidden")
        self.assertTrue(table.get_by_text("to n•••@example.net").is_visible())
        page.set_viewport_size({"width": 1280, "height": 800})
        header.wait_for()
        self.assertFalse(table.get_by_text("to n•••@example.net").is_visible())
        self.assert_clean()

    def test_a_refocus_check_keeps_the_page_unless_the_session_ended(self):
        me = self.open_email()
        page = self.page
        recipient = page.get_by_label("Recipient")
        recipient.fill("draft@example.org")
        # The shell read that follows every navigation has finished: only the refocus check
        # meets the outage below.
        page.wait_for_load_state("networkidle")
        visible = "document.dispatchEvent(new Event('visibilitychange'))"
        # Back to the tab while Nest can't be reached (a laptop waking): the page and the draft
        # stay, with no "Nest is unavailable".
        self.context.set_offline(True)
        page.evaluate(visible)
        page.wait_for_timeout(500)
        # Said once, without taking the page away.
        page.locator("[data-sonner-toast]").get_by_text("Nest couldn’t be reached").wait_for()
        self.context.set_offline(False)
        self.assertEqual(page.get_by_text("Nest is unavailable").count(), 0)
        page.get_by_role("heading", name="Email", level=1).wait_for()
        self.assertEqual(recipient.input_value(), "draft@example.org")
        # The session ended elsewhere: the next refocus drops to the sign-in view.
        self.identities.revoke_user_sessions(me)
        page.evaluate(visible)
        page.get_by_role("heading", name="Sign in to Nest").wait_for()
        self.assertEqual(page.get_by_role("button", name=re.compile("^Account: ")).count(), 0)

    def test_failures_and_refusals_are_explained(self):
        self.open_email()
        page = self.page
        recipient = page.get_by_label("Recipient")
        recipient.fill("not an address")
        page.get_by_role("button", name="Send test email").click()
        page.get_by_text("Enter one email address").wait_for()
        self.assertEqual(self.rows(), [])
        self.smtp.fail("RCPT", 550)
        recipient.fill(OUTSIDER)
        page.get_by_role("button", name="Send test email").click()
        self.note(f"Test email queued for {OUTSIDER}.")
        self.deliver()
        table = page.get_by_role("table", name="Recent test emails")
        table.get_by_text("Failed").first.wait_for(timeout=15_000)
        table.get_by_text("SMTPRecipientsRefused code=550").wait_for()
        self.set_limits(per_admin_per_hour=1)
        page.get_by_role("button", name="Send test email").click()
        page.get_by_text("You have sent the most test emails allowed", exact=False).wait_for()
        self.assertEqual(len(self.rows()), 1)
        self.assert_clean()

    def test_a_lost_answer_is_retried_as_the_same_send_unless_the_address_changes(self):
        self.open_email()
        page = self.page
        recipient = page.get_by_label("Recipient")

        drops = []

        def drop_answer(route):
            # The server queues the message; the browser never hears back.
            if route.request.method != "POST" or not drops:
                route.continue_()
                return
            drops.pop()
            route.fetch()
            route.abort()

        page.route("**/api/admin/email/tests", drop_answer)

        drops.append(1)
        recipient.fill(OUTSIDER)
        recipient.press("Enter")
        page.get_by_text("Nest couldn’t be reached").wait_for()
        self.assertEqual(len(self.rows()), 1)
        # The same address again: the same send, answered without a second message.
        recipient.press("Enter")
        self.note(f"Test email queued for {OUTSIDER}.")
        self.assertEqual(len(self.rows()), 1)
        drops.append(1)
        recipient.press("Enter")
        page.get_by_text("Nest couldn’t be reached").wait_for()
        self.assertEqual(len(self.rows()), 2)
        # Another address after a lost answer is a new send, not a conflict.
        recipient.fill("second.address@example.net")
        recipient.press("Enter")
        self.note("Test email queued for second.address@example.net.")
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM security_audit_events WHERE reason = 'request_id_reused'"
            ).fetchone(),
            (0,),
        )
        # The two answers dropped on purpose are the only failed loads.
        aborted = "Failed to load resource: net::ERR_FAILED"
        self.assertEqual(self.problems.count(aborted), 2)
        self.problems = [p for p in self.problems if p != aborted]
        self.assert_clean()


class EmailDisabledBrowserTests(_EmailBrowserBase):
    email_enabled = False

    def test_disabled_delivery_shows_operator_guidance(self):
        self.open_email()
        self.page.get_by_text("Email delivery is off").wait_for()
        # The settings by name are on the hint, for the operator.
        self.page.get_by_text("The operator turns it on.").hover()
        self.page.get_by_text("NEST_EMAIL_ENABLED", exact=False).first.wait_for()
        self.assertEqual(self.page.get_by_role("button", name="Send test email").count(), 0)
        self.assertNotIn(TESTS, self.posted)
        self.assert_clean()
