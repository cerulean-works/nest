"""Batch email invitations.

`InvitationService.invite_many` issues many invitations at once, each exactly as a
single one, under a per-inviter hourly limit. The service tests run against a real
PostgreSQL; the HTTP route is tested in `test_invitations.py`
(`InvitationHTTPTests`).
"""

from functools import partial

from test_authz import browser, cli
from test_invitations import _InvitationBase, token_of

from nest.audit import AuditLog
from nest.authz import (
    MAX_BATCH,
    BatchTooLargeError,
    InvitationRateLimitError,
    InvitationService,
    split_addresses,
)
from nest.db import hash_token


class SplitAddressesTests(_InvitationBase):
    def test_separators_case_and_repeats(self):
        self.assertEqual(
            split_addresses(" A@x.org, b@x.org;c@x.org\n\nd@x.org\tA@X.ORG  b@x.org "),
            ["A@x.org", "b@x.org", "c@x.org", "d@x.org"],
        )
        self.assertEqual(
            split_addresses(["a@x.org b@x.org", "B@x.org", ""]), ["a@x.org", "b@x.org"]
        )
        # Invalid entries are kept (trimmed), once, for the caller to report.
        self.assertEqual(split_addresses("nope, NOPE, a@x.org"), ["nope", "a@x.org"])
        self.assertEqual(split_addresses(" ,; \n"), [])
        with self.assertRaises(TypeError):
            split_addresses([1])  # ty: ignore[invalid-argument-type]


class BatchInvitationTests(_InvitationBase):
    def test_each_address_gets_its_own_outcome(self):
        pid, users = self.team()
        owner = browser(users["owner"])
        pending = self.invitations.invite(owner, pid, "pending@example.org", "viewer")
        member = self.signed_up("member.addr@example.org", name="joined")
        self.service.add_member(owner, pid, member, "viewer")
        outcomes = self.invitations.invite_many(
            owner,
            pid,
            [
                " Ada@Example.org, bo@example.org;BO@example.org\nnot-an-address",
                "pending@example.org member.addr@example.org",
            ],
            "member",
        )
        self.assertEqual(
            [(o.email, o.status) for o in outcomes],
            [
                ("ada@example.org", "created"),
                ("bo@example.org", "created"),
                ("not-an-address", "invalid"),
                ("pending@example.org", "already_invited"),
                ("member.addr@example.org", "already_member"),
            ],
        )
        self.assertEqual(outcomes[3].invitation_id, pending.invitation.id)
        created = [o.issued for o in outcomes if o.issued is not None]
        self.assertEqual(len(created), 2)
        for issued in created:
            self.assertEqual(
                (issued.invitation.role, issued.invitation.status), ("member", "pending")
            )
            self.assertFalse(issued.emailed)
            self.assertEqual(self.inv.token_kind(hash_token(token_of(issued.link))), "email")
        # Partial success: the refusals changed nothing, the two new invitations stand.
        listed = self.invitations.invitations(owner, pid)
        self.assertEqual(
            sorted(i.email for i in listed),
            ["ada@example.org", "bo@example.org", "pending@example.org"],
        )
        # Each invitation is audited on its own, exactly as a single one.
        created_events = [e for e in self.audit("invitation.created")]
        self.assertEqual(
            sorted(e[3] for e in created_events),
            sorted(str(i) for i in (pending.invitation.id, *(c.invitation.id for c in created))),
        )
        self.assertTrue(AuditLog(self.db).verify().intact)

    def test_batch_is_authorized_like_a_single_invitation(self):
        pid, users = self.team()
        for role in ("member", "viewer", "outsider"):
            with self.subTest(role=role):
                self.denied(
                    partial(
                        self.invitations.invite_many,
                        browser(users[role]),
                        pid,
                        ["a@example.org"],
                        "viewer",
                    ),
                    "not_a_member" if role == "outsider" else "role",
                )
        owner = browser(users["owner"])
        self.denied(
            lambda: self.invitations.invite_many(owner, pid, ["a@example.org"], "owner"),
            "owner_by_transfer_only",
        )
        token = cli(users["owner"], "projects:read", "jobs:run")
        self.denied(lambda: self.invitations.invite_many(token, pid, ["a@example.org"], "viewer"))
        self.assertEqual(self.count("SELECT count(*) FROM project_email_invitations"), 0)

    def test_batch_size_and_empty_batches(self):
        pid, users = self.team()
        owner = browser(users["owner"])
        too_many = [f"user{i}@example.org" for i in range(MAX_BATCH + 1)]
        with self.assertRaises(BatchTooLargeError) as caught:
            self.invitations.invite_many(owner, pid, too_many, "viewer")
        self.assertEqual(caught.exception.count, MAX_BATCH + 1)
        with self.assertRaises(ValueError):
            self.invitations.invite_many(owner, pid, " , ;", "viewer")
        # Repeats count once: 51 entries naming 50 addresses are one full batch.
        exactly = [*too_many[:MAX_BATCH], too_many[0].upper()]
        outcomes = self.invitations.invite_many(owner, pid, exactly, "viewer")
        self.assertEqual(len(outcomes), MAX_BATCH)
        self.assertEqual({o.status for o in outcomes}, {"created"})
        # Only invalid addresses: nothing is issued, each is reported.
        self.assertEqual(
            [o.status for o in self.invitations.invite_many(owner, pid, "x, y", "viewer")],
            ["invalid", "invalid"],
        )
        # ...but only to a manager: anyone else is refused before seeing outcomes.
        self.denied(
            lambda: self.invitations.invite_many(browser(users["member"]), pid, "x", "viewer"),
            "role",
        )
        self.denied(
            lambda: self.invitations.invite_many(browser(users["outsider"]), pid, "x", "viewer"),
            "not_a_member",
        )

    def test_hourly_limit_counts_every_address(self):
        pid, users = self.team()
        limited = InvitationService(
            self.db, self.service, link_base_url="https://nest.test", invitations_per_hour=3
        )
        owner = browser(users["owner"])
        outcomes = limited.invite_many(
            owner, pid, [f"u{i}@example.org" for i in range(5)], "viewer"
        )
        self.assertEqual(
            [o.status for o in outcomes],
            ["created", "created", "created", "rate_limited", "rate_limited"],
        )
        retry = outcomes[3].retry_after
        assert retry is not None
        self.assertTrue(1 <= retry <= 3600, retry)
        # The single route shares the allowance, in every Project of the inviter.
        with self.assertRaises(InvitationRateLimitError) as caught:
            limited.invite(owner, pid, "single@example.org", "viewer")
        self.assertEqual(caught.exception.scope, "invitations")
        self.assertEqual(
            self.count(
                "SELECT count(*) FROM project_email_invitations WHERE invited_by_user_id = %s",
                users["owner"],
            ),
            3,
        )
        # One refusal audited per refused address: two from the batch, one single.
        refusals = [e for e in self.audit("invitation.create") if e[1] == "denied"]
        self.assertEqual([e[4] for e in refusals], ["rate_limited"] * 3)
        for event in refusals:
            self.assertNotIn("@", str(event))
        # Another inviter has their own allowance; an hour later the owner has theirs back.
        admin = browser(users["admin"])
        self.assertEqual(
            limited.invite(admin, pid, "by.admin@example.org", "viewer").invitation.status,
            "pending",
        )
        self.conn.execute(
            "UPDATE project_email_invitations SET created_at = now() - interval '61 minutes' "
            "WHERE invited_by_user_id = %s",
            (users["owner"],),
        )
        self.assertEqual(
            limited.invite(owner, pid, "later@example.org", "viewer").invitation.status, "pending"
        )

    def test_resends_share_the_hourly_allowance(self):
        pid, users = self.team()
        limited = InvitationService(
            self.db, self.service, link_base_url="https://nest.test", invitations_per_hour=3
        )
        owner, admin = browser(users["owner"]), browser(users["admin"])
        first = limited.invite(owner, pid, "first@example.org", "viewer")
        invitation = first.invitation.id
        # A resend counts against whoever resends it, not against the first inviter.
        limited.resend(admin, pid, invitation)
        for _ in range(2):
            last = limited.resend(owner, pid, invitation)
        for refused in (
            lambda: limited.resend(owner, pid, invitation),
            lambda: limited.invite(owner, pid, "second@example.org", "viewer"),
        ):
            with self.assertRaises(InvitationRateLimitError) as caught:
                refused()
            self.assertTrue(1 <= caught.exception.retry_after <= 3600)
        # The refused resend changed nothing: the previous link is still the live one.
        self.assertEqual(
            self.count(
                "SELECT count(*) FROM project_email_invitations WHERE id = %s AND token_hash = %s",
                invitation,
                hash_token(token_of(last.link)),
            ),
            1,
        )
        [event] = [e for e in self.audit("invitation.resend") if e[1] == "denied"]
        self.assertEqual(event[4], "rate_limited")
        self.assertIn(f'"resource_id": "{invitation}"', event[5])
        self.assertNotIn("@", str(event))
        # The admin's own allowance is separate; an hour later the owner has theirs back.
        limited.resend(admin, pid, invitation)
        for table in ("project_email_invitations", "project_invitation_resends"):
            self.conn.execute(f"UPDATE {table} SET created_at = now() - interval '61 minutes'")
        self.assertTrue(limited.resend(owner, pid, invitation).link)
