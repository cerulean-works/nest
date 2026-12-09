"""Batch email invitations and invitee suggestions.

`InvitationService.invite_many` issues many invitations at once, each exactly as a
single one; `InvitationService.suggest` offers people to invite while a manager
types, never beyond the people who already share a live Project with them (a
`platform_admin` may find anyone). The service tests run against a real
PostgreSQL; their HTTP routes are tested in `test_invitations.py`
(`InvitationHTTPTests`).
"""

import logging
from functools import partial

from admin_fixture import owned_project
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
        refusals = [e for e in self.audit("invitation.create") if e[1] == "denied"]
        self.assertEqual([e[4] for e in refusals], ["rate_limited", "rate_limited"])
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


class SuggestionTests(_InvitationBase):
    def setUp(self):
        super().setUp()
        self.pid, self.users = self.team()
        self.owner = browser(self.users["owner"])

    def person(self, name: str | None, email: str):
        return self.identities.create_user(display_name=name, email=email).id

    def project_with(self, owner, *members, name="other"):
        project = owned_project(self.service, owner, name)
        for member in members:
            self.service.add_member(browser(owner), project.id, member, "viewer")
        return project.id

    def found(self, principal, query, project=None):
        return [s.email for s in self.invitations.suggest(principal, project or self.pid, query)]

    def test_a_manager_finds_only_people_who_share_a_live_project(self):
        colleague = self.person("Grace Colleague", "grace@example.org")
        stranger = self.person("Grace Stranger", "grace.stranger@example.org")
        gone = self.person("Grace Gone", "grace.gone@example.org")
        # The owner shares "other" with the colleague (and the deleted User).
        shared = self.project_with(self.users["owner"], colleague, gone, name="other")
        # The stranger is in a Project the owner is not in.
        self.project_with(self.users["outsider"], stranger, name="elsewhere")
        self.conn.execute(
            "UPDATE users SET status = 'deleted', disabled_at = now(), deleted_at = now() "
            "WHERE id = %s",
            (gone,),
        )
        self.assertEqual(self.found(self.owner, "grace"), ["grace@example.org"])
        self.assertEqual(self.found(self.owner, "COLLEAGUE"), ["grace@example.org"])
        # Outside the caller's scope, an exact address and a partial one find nothing,
        # with the same answer as an address nobody has.
        for query in ("grace.stranger@example.org", "stranger", "nobody@example.org"):
            with self.subTest(query=query):
                self.assertEqual(self.found(self.owner, query), [])
        # A deleted Project no longer counts as shared.
        self.conn.execute(
            "UPDATE projects SET deleted_at = now(), deleted_by_user_id = %s WHERE id = %s",
            (self.users["owner"], shared),
        )
        self.assertEqual(self.found(self.owner, "grace"), [])

    def test_an_address_shared_by_two_users_is_offered_once(self):
        first = self.person("Grace", "grace@example.org")
        second = self.person(None, " Grace@Example.org ")
        self.project_with(self.users["owner"], first, second)
        found = self.invitations.suggest(self.owner, self.pid, "grace")
        self.assertEqual(
            [(s.display_name, s.email) for s in found], [("Grace", "grace@example.org")]
        )

    def test_members_of_the_project_are_not_offered(self):
        colleague = self.person("Lin Colleague", "lin@example.org")
        self.project_with(self.users["owner"], colleague, self.users["member"])
        self.assertEqual(self.found(self.owner, "lin"), ["lin@example.org"])
        self.service.add_member(self.owner, self.pid, colleague, "viewer")
        self.assertEqual(self.found(self.owner, "lin"), [])

    def test_platform_admin_may_find_anyone(self):
        stranger = self.person("Hedy Stranger", "hedy@example.org")
        self.project_with(self.users["outsider"], stranger, name="elsewhere")
        self.assertEqual(self.found(self.owner, "hedy"), [])
        self.conn.execute(
            "INSERT INTO platform_role_assignments (user_id, role) VALUES (%s, 'platform_admin')",
            (self.users["owner"],),
        )
        self.assertEqual(self.found(self.owner, "hedy"), ["hedy@example.org"])
        # Even a platform_admin must manage this Project to be offered anyone for it.
        self.conn.execute(
            "INSERT INTO platform_role_assignments (user_id, role) VALUES (%s, 'platform_admin')",
            (self.users["viewer"],),
        )
        self.denied(lambda: self.found(browser(self.users["viewer"]), "hedy"), "role")

    def test_only_managers_ask_and_queries_are_bounded(self):
        for role in ("member", "viewer", "outsider"):
            with self.subTest(role=role):
                self.denied(
                    lambda role=role: self.found(browser(self.users[role]), "grace"),
                    "not_a_member" if role == "outsider" else "role",
                )
        token = cli(self.users["owner"], "projects:read", "jobs:run")
        self.denied(lambda: self.found(token, "grace"), "browser_only")
        for query in ("", "ab", " a b ", "x" * 201):
            with self.subTest(query=query[:5]), self.assertRaises(ValueError):
                self.found(self.owner, query)
        self.assertEqual(len(self.found(self.owner, "a_%")), 0)

    def test_at_most_ten_and_rate_limited(self):
        people = [self.person(f"Ann {i:02}", f"ann{i:02}@example.org") for i in range(12)]
        # The Admin shares that Project too, so they may be offered the same people.
        self.project_with(self.users["owner"], self.users["admin"], *people)
        found = self.found(self.owner, "ann")
        self.assertEqual(found, [f"ann{i:02}@example.org" for i in range(10)])
        limited = InvitationService(
            self.db, self.service, link_base_url="https://nest.test", suggestions_per_minute=1
        )
        with (
            self.assertLogs("nest", logging.WARNING),
            self.assertRaises(InvitationRateLimitError) as caught,
        ):
            for _ in range(10):
                limited.suggest(self.owner, self.pid, "ann")
        self.assertEqual(caught.exception.scope, "suggestions")
        # Another User has their own allowance.
        self.assertEqual(len(limited.suggest(browser(self.users["admin"]), self.pid, "ann")), 10)

    def test_suggestions_never_log_or_audit_addresses(self):
        colleague = self.person("Private Person", "private.person@example.org")
        self.project_with(self.users["owner"], colleague)
        with self.assertLogs("nest", logging.DEBUG) as logs:
            self.found(self.owner, "private.person")
            self.denied(lambda: self.found(browser(self.users["member"]), "private.person"))
        dumped = "\n".join(str(r) for r in self.conn.execute("SELECT * FROM security_audit_events"))
        for text in ("\n".join(logs.output), dumped):
            self.assertNotIn("private.person", text)
