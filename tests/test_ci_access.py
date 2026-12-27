"""CI access self-service (G02e): validation parity with `nest-db service-principal`,
who may request, approve, reject, withdraw and revoke, and what each change writes.

The database tests need PostgreSQL (`NEST_TEST_DATABASE_URL`), like `test_authz`.
"""

import argparse
import contextlib
import hashlib
import io
import json
import secrets
import threading
import unittest
import urllib.error
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

import psycopg
from local_server import REDIRECTS, LocalServer
from test_authz import _Base, browser, cli

from nest.auth.ci_access import GitHubRepositoryLookup, ci_workflow
from nest.authz.ci_access import (
    CIAccessDisabledError,
    CIAccessService,
    CIAccessSettings,
    GitHubIdMismatchError,
    GitHubIdsRequiredError,
)
from nest.config import HOSTED_AUTH_URL, ConsoleConnectConfig
from nest.db import PlatformStore, ServicePrincipalStore, service_cli
from nest.db._transaction import audit_context, transaction
from nest.db.ci_access import (
    CIAccessError,
    CIAccessNotFoundError,
    CIAccessStateError,
    RepositoryIds,
    gh_command,
    principal_name,
    validate_request,
)
from nest.db.service_principals import validate_trust_policy

AUDIENCE = "https://nest.example/workload"
OPS: dict[str, Any] = {"operator": "ci-tests", "reason": "CI access tests"}
REPO = RepositoryIds("example-org/pipeline", "100000001", "200000001")

VALID: dict[str, Any] = {
    "audience": AUDIENCE,
    "repository": "example-org/pipeline",
    "repository_id": "100000001",
    "repository_owner_id": "200000001",
    "ref": "refs/heads/main",
    "workflow": ".github/workflows/nest.yml",
    "events": ["push"],
}

# Each case changes the valid request; the CLI and the Console must agree on all.
CASES: dict[str, dict] = {
    "valid": {},
    "tag ref": {"ref": "refs/tags/v1.0.0"},
    "several events": {"events": ["push", "workflow_dispatch", "schedule", "release"]},
    "wildcard ref": {"ref": "refs/heads/*"},
    "pattern ref": {"ref": "refs/heads/release-[0-9]"},
    "pull request ref": {"ref": "refs/pull/1/merge"},
    "bare branch": {"ref": "main"},
    "workflow outside .github/workflows": {"workflow": "ci.yml"},
    "workflow traversal": {"workflow": ".github/workflows/../x.yml"},
    "workflow of another repository": {"workflow": "other/repo/.github/workflows/x.yml"},
    "workflow wildcard": {"workflow": ".github/workflows/*.yml"},
    "repository without owner": {"repository": "pipeline"},
    "repository with a path": {"repository": "example-org/pipeline/x"},
    "repository wildcard": {"repository": "example-org/*"},
    "non-numeric repository ID": {"repository_id": "abc"},
    "empty repository ID": {"repository_id": ""},
    "negative owner ID": {"repository_owner_id": "-1"},
    "fork-triggerable event": {"events": ["pull_request_target"]},
    "workflow_run": {"events": ["workflow_run"]},
    "issue_comment": {"events": ["push", "issue_comment"]},
    "audience with a space": {"audience": "my audience"},
}


def _cli_trust(values: dict) -> tuple[int, str]:
    """`nest-db service-principal trust` with these values: exit code and stderr."""
    args = argparse.Namespace(
        action="trust",
        principal="nest-ci",
        audience=values["audience"],
        repository=values["repository"],
        repository_id=values["repository_id"],
        repository_owner_id=values["repository_owner_id"],
        ref=[values["ref"]],
        workflow=[values["workflow"]],
        environment=[],
        event=values["events"],
        operator="ops",
        reason="parity",
    )
    stderr = io.StringIO()
    # A database that is never reached: validation comes first.
    with (
        contextlib.redirect_stderr(stderr),
        mock.patch.object(
            ServicePrincipalStore, "_lock_principal", side_effect=AssertionError("reached the DB")
        ),
    ):
        try:
            code = service_cli.run(mock.MagicMock(), args)
        except AssertionError:
            code = 0
    return code, stderr.getvalue().strip()


def _console(values: dict, capabilities=("project.read",), platform=None) -> str | None:
    try:
        validate_request(
            audience=values["audience"],
            repository=values["repository"],
            repository_id=values["repository_id"],
            repository_owner_id=values["repository_owner_id"],
            ref=values["ref"],
            workflow=values["workflow"],
            event_names=values["events"],
            capabilities=list(capabilities),
            platform_id=platform,
        )
    except ValueError as exc:
        return str(exc)
    return None


class ValidationParityTests(unittest.TestCase):
    """The Console refuses exactly what `nest-db service-principal trust` refuses."""

    def test_every_rule_matches_the_cli(self):
        for name, change in CASES.items():
            values = {**VALID, **change}
            with self.subTest(case=name):
                code, cli_error = _cli_trust(values)
                console_error = _console(values)
                if code == 0:
                    self.assertIsNone(console_error, name)
                else:
                    self.assertEqual(code, 2)
                    self.assertEqual(console_error, cli_error)
        # The valid ones really are the accepted ones, and the rest are refused.
        refused = {n for n, c in CASES.items() if _console({**VALID, **c})}
        self.assertEqual(
            set(CASES) - refused, {"valid", "tag ref", "several events"}, sorted(refused)
        )

    def test_the_approval_uses_the_cli_validator(self):
        # The same function, with the request's one ref and workflow and no environment.
        spec = validate_trust_policy(
            audience=AUDIENCE,
            repository=VALID["repository"],
            repository_id=VALID["repository_id"],
            repository_owner_id=VALID["repository_owner_id"],
            refs=[VALID["ref"]],
            workflows=[VALID["workflow"]],
            event_names=VALID["events"],
        )
        self.assertEqual(spec.environments, ())
        self.assertEqual((spec.refs, spec.workflows), (("refs/heads/main",), (VALID["workflow"],)))

    def test_capabilities(self):
        cli_grant = argparse.Namespace(
            action="grant",
            principal="nest-ci",
            project_id=str(uuid.uuid4()),
            platform=None,
            capabilities="run.submit",
            operator="ops",
            reason="parity",
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(service_cli.run(mock.MagicMock(), cli_grant), 2)
        # run.* without a Platform: the CLI's own message.
        self.assertEqual(_console(VALID, ("run.submit",)), stderr.getvalue().strip())
        self.assertIsNone(_console(VALID, ("run.submit", "run.read"), uuid.uuid4()))
        self.assertIsNone(_console(VALID, ("project.read",)))
        # The Console asks only for these four: never platform.read or an unknown one.
        for capability in ("platform.read", "admin", "run.*"):
            with self.subTest(capability=capability):
                self.assertIn(
                    "can't be requested", _console(VALID, (capability,), uuid.uuid4()) or ""
                )
        self.assertIn("at least one capability", _console(VALID, ()) or "")
        # The CLI defaults to push when no --event is given; the Console has no default
        # (its form preselects push), and both refuse an empty list.
        self.assertEqual(
            _console({**VALID, "events": []}), "event_names must name at least one event"
        )
        with self.assertRaises(TypeError):
            validate_request(**{**_kwargs(VALID), "event_names": "push"})  # ty: ignore[invalid-argument-type]


def _kwargs(values: dict) -> dict[str, Any]:
    return {
        "audience": values["audience"],
        "repository": values["repository"],
        "repository_id": values["repository_id"],
        "repository_owner_id": values["repository_owner_id"],
        "ref": values["ref"],
        "workflow": values["workflow"],
        "event_names": values["events"],
        "capabilities": ["project.read"],
        "platform_id": None,
    }


class FakeLookup:
    """GitHub's answers, without the network."""

    def __init__(self, answer: RepositoryIds | None = REPO):
        self.answer = answer
        self.asked: list[str] = []

    def lookup(self, repository: str) -> RepositoryIds | None:
        self.asked.append(repository)
        return self.answer


def body(**change) -> dict:
    return {
        "repository": "example-org/pipeline",
        "repository_id": "100000001",
        "repository_owner_id": "200000001",
        "ref": "refs/heads/main",
        "workflow": ".github/workflows/nest.yml",
        "events": ["push"],
        "capabilities": ["run.submit", "run.read", "project.read"],
        **change,
    }


class CIAccessServiceTests(_Base):
    def setUp(self):
        super().setUp()
        self.pid, self.users = self.team()
        self.platforms = PlatformStore(self.db)
        self.nano = self.platforms.create_platform("nano", "Nano", **OPS)
        self.platforms.grant_project("nano", self.pid, **OPS)
        self.root = self.user("root")
        self.identities.grant_platform_role(self.root, **OPS)
        self.lookup = FakeLookup()
        self.ci = CIAccessService(
            self.db,
            self.service,
            settings=CIAccessSettings(AUDIENCE, True),
            lookup=self.lookup,
        )
        self.principals = ServicePrincipalStore(self.db)

    def ask(self, role="owner", **change):
        return self.ci.request(
            browser(self.users[role]), self.pid, body(platform=str(self.nano.id), **change)
        )

    def count(self, table: str) -> int:
        row = self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()
        assert row is not None
        return row[0]

    def audit(self, prefix: str) -> list[tuple]:
        return self.conn.execute(
            "SELECT event, outcome, actor_user_id, actor_operator, project_id, reason, note "
            "FROM security_audit_events WHERE event LIKE %s ORDER BY id",
            (prefix + "%",),
        ).fetchall()

    def test_owner_and_admin_manage_and_nobody_else_does(self):
        for role in ("owner", "admin"):
            with self.subTest(role=role):
                view = self.ci.project_view(browser(self.users[role]), self.pid)
                self.assertEqual(view.role, role)
                self.assertEqual(self.ask(role).status, "pending")
        for role in ("member", "viewer"):
            with self.subTest(role=role):
                who = browser(self.users[role])
                self.denied(lambda w=who: self.ci.project_view(w, self.pid), "not_project_admin")
                self.denied(lambda r=role: self.ask(r), "not_project_admin")
                self.denied(lambda w=who: self.ci.lookup(w, self.pid, "a/b"), "not_project_admin")
        # A non-member, a platform administrator included, sees no Project at all.
        for who in (browser(self.users["outsider"]), browser(self.root)):
            denied = self.denied(lambda w=who: self.ci.project_view(w, self.pid), "not_a_member")
            self.assertFalse(denied.visible)
        # A CLI session, whatever its scopes, cannot: browser sessions only.
        owner_cli = cli(self.users["owner"], "projects:read", "jobs:run")
        self.denied(lambda: self.ci.project_view(owner_cli, self.pid), "browser_only")
        self.denied(
            lambda: self.ci.request(owner_cli, self.pid, body(platform=str(self.nano.id))),
            "browser_only",
        )
        refused = [e for e in self.audit("ci_access.") if e[1] == "denied"]
        self.assertTrue(refused)
        self.assertEqual(self.count("service_principals"), 0)

    def test_a_pending_request_grants_nothing(self):
        request = self.ask()
        self.assertEqual(request.status, "pending")
        self.assertIsNone(request.service_principal_id)
        for table in ("service_principals", "workload_trust_policies", "service_principal_grants"):
            self.assertEqual(self.count(table), 0, table)
        event = self.audit("ci_access.requested")
        self.assertEqual(len(event), 1)
        self.assertEqual(event[0][2], self.users["owner"])
        self.assertEqual(event[0][4], self.pid)

    def test_approval_creates_exactly_what_the_cli_creates(self):
        request = self.ask()
        approval = self.ci.approve(browser(self.root), request.id, "pipeline reviewed")
        self.assertEqual(approval.request.status, "approved")
        self.assertEqual(approval.principal.name, principal_name(request.id))
        # The same three objects through `nest-db service-principal create/trust/grant`.
        twin = self.principals.create_principal("cli-twin", **OPS)
        policy = self.principals.add_trust_policy(
            twin.id,
            audience=AUDIENCE,
            repository="example-org/pipeline",
            repository_id="100000001",
            repository_owner_id="200000001",
            refs=["refs/heads/main"],
            workflows=[".github/workflows/nest.yml"],
            event_names=["push"],
            **OPS,
        )
        grant = self.principals.grant(
            twin.id,
            self.pid,
            ["run.submit", "run.read", "project.read"],
            platform_id=self.nano.id,
            **OPS,
        )

        def same(obj, *skip):
            return {
                k: v
                for k, v in vars(obj).items()
                if k not in {"id", "service_principal_id", "created_at", *skip}
            }

        self.assertEqual(same(approval.policy), same(policy))
        self.assertEqual(same(approval.grant), same(grant))
        self.assertEqual(
            same(approval.principal, "name", "description"), same(twin, "name", "description")
        )
        self.assertTrue(
            self.principals.has_capability(
                approval.principal.id, self.pid, "run.submit", platform_id=self.nano.id
            )
        )
        # Audited: who asked, who approved and why, and each object, as the operator.
        approved = self.audit("ci_access.approved")
        self.assertEqual(len(approved), 1)
        self.assertEqual(approved[0][2], self.root)
        self.assertEqual(approved[0][6], "pipeline reviewed")
        created = self.conn.execute(
            "SELECT event, actor_user_id, actor_operator, note FROM security_audit_events "
            "WHERE details ->> 'service_principal_id' = %s AND event LIKE '%%.created' "
            "ORDER BY id",
            (str(approval.principal.id),),
        ).fetchall()
        self.assertEqual(
            [c[0] for c in created],
            ["service_principal.created", "workload_policy.created", "service_grant.created"],
        )
        for row in created:
            self.assertEqual(row[1:], (self.root, f"console:{self.root}", "pipeline reviewed"))
        details = self.conn.execute(
            "SELECT details FROM security_audit_events WHERE event = 'ci_access.approved'"
        ).fetchone()
        assert details is not None
        self.assertEqual(details[0]["requested_by_user_id"], str(self.users["owner"]))
        self.assertEqual(details[0]["service_principal_id"], str(approval.principal.id))
        self.assertEqual(details[0]["grant_id"], approval.grant.id)

    def test_only_a_platform_administrator_approves_or_rejects(self):
        request = self.ask()
        for who in (browser(self.users["owner"]), browser(self.users["admin"])):
            self.denied(
                lambda w=who: self.ci.approve(w, request.id, "self"), "platform_admin_required"
            )
            self.denied(
                lambda w=who: self.ci.reject(w, request.id, "self"), "platform_admin_required"
            )
            self.denied(lambda w=who: self.ci.admin_list(w), "platform_admin_required")
        self.denied(
            lambda: self.ci.approve(cli(self.root, "projects:read"), request.id, "x"),
            "browser_only",
        )
        with self.assertRaises(ValueError):
            self.ci.approve(browser(self.root), request.id, "  ")
        self.assertEqual(self.count("service_principals"), 0)
        listed, projects, names, _, _ = self.ci.admin_list(browser(self.root))
        self.assertEqual([r.id for r in listed], [request.id])
        self.assertEqual(projects[self.pid], "shared")
        self.assertEqual(names[self.users["owner"]], "owner")

    def test_nothing_becomes_effective_while_the_deployment_is_off(self):
        request = self.ask()
        for settings in (
            CIAccessSettings(None, False),
            CIAccessSettings(AUDIENCE, False),
            CIAccessSettings(None, True),
        ):
            with self.subTest(settings=settings):
                self.ci.settings = settings
                with self.assertRaises(CIAccessDisabledError) as caught:
                    self.ask()
                self.assertEqual(caught.exception.missing, settings.missing)
                with self.assertRaises(CIAccessDisabledError):
                    self.ci.approve(browser(self.root), request.id, "go")
                # The tab still reads, and says so.
                self.assertFalse(
                    self.ci.project_view(browser(self.users["owner"]), self.pid).settings.enabled
                )
        self.assertEqual(self.count("service_principals"), 0)
        # Taking access away still works.
        self.assertEqual(
            self.ci.withdraw(browser(self.users["owner"]), self.pid, request.id).status,
            "withdrawn",
        )

    def test_reject_and_withdraw_are_final(self):
        first, second = self.ask(), self.ask("admin")
        rejected = self.ci.reject(browser(self.root), first.id, "wrong repository")
        self.assertEqual(
            (rejected.status, rejected.decision_reason), ("rejected", "wrong repository")
        )
        with self.assertRaises(CIAccessStateError) as caught:
            self.ci.approve(browser(self.root), first.id, "changed my mind")
        self.assertEqual(caught.exception.status, "rejected")
        withdrawn = self.ci.withdraw(browser(self.users["owner"]), self.pid, second.id)
        self.assertEqual(withdrawn.status, "withdrawn")
        with self.assertRaises(CIAccessStateError):
            self.ci.approve(browser(self.root), second.id, "too late")
        with self.assertRaises(CIAccessStateError):
            self.ci.withdraw(browser(self.users["owner"]), self.pid, first.id)
        self.assertEqual(self.count("service_principals"), 0)
        self.assertEqual(
            [e[0] for e in self.audit("ci_access.") if e[1] == "succeeded"],
            ["ci_access.requested", "ci_access.requested", "ci_access.rejected",
             "ci_access.withdrawn"],
        )  # fmt: skip

    def exchange(self, principal_id) -> bytes:
        """A service session for the approved principal, as the token exchange issues it."""
        policy = self.principals.policies(principal_id)[0]
        token_hash = hashlib.sha256(secrets.token_bytes(16)).digest()
        self.principals.exchange(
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

    def test_revoke_applies_from_the_next_request(self):
        for revoker in ("admin", "root"):
            with self.subTest(revoker=revoker):
                request = self.ask()
                approval = self.ci.approve(browser(self.root), request.id, "ok")
                token = self.exchange(approval.principal.id)
                self.assertIsNotNone(self.principals.authenticate(token))
                _, status, exchanges, executions = self.ci.detail(
                    browser(self.users["owner"]), self.pid, request.id
                )
                self.assertEqual(status, "active")
                self.assertEqual([e["run_id"] for e in exchanges], ["42"])
                self.assertEqual(executions, [])
                if revoker == "admin":
                    revoked = self.ci.revoke(browser(self.users["admin"]), self.pid, request.id)
                else:
                    revoked = self.ci.admin_revoke(browser(self.root), request.id, "leaked log")
                self.assertEqual(revoked.status, "revoked")
                # The live session, the policy and the grant all stop at once.
                self.assertIsNone(self.principals.authenticate(token))
                self.assertFalse(
                    self.principals.has_capability(
                        approval.principal.id, self.pid, "run.submit", platform_id=self.nano.id
                    )
                )
                principal = self.principals.get_principal(approval.principal.id)
                self.assertEqual(principal.status if principal else None, "revoked")
                with self.assertRaises(CIAccessStateError):
                    self.ci.revoke(browser(self.users["owner"]), self.pid, request.id)
        events = self.audit("ci_access.revoked")
        self.assertEqual([e[2] for e in events], [self.users["admin"], self.root])
        self.assertEqual(events[1][6], "leaked log")
        # Members can't revoke, and nobody revokes a pending request.
        pending = self.ask()
        self.denied(
            lambda: self.ci.revoke(browser(self.users["member"]), self.pid, pending.id),
            "not_project_admin",
        )
        with self.assertRaises(CIAccessStateError):
            self.ci.admin_revoke(browser(self.root), pending.id, "x")

    def other_project_grant(self, principal_id) -> tuple[uuid.UUID, int]:
        """A second Project, and a grant on it to the same principal, as an operator adds one."""
        other, _ = self.team()
        added = self.principals.grant(
            principal_id, other, ["project.read"], operator="ops", reason="shared pipeline"
        )
        return other, added.id

    def grant_status(self, grant_id) -> str:
        row = self.conn.execute(
            "SELECT status FROM service_principal_grants WHERE id = %s", (grant_id,)
        ).fetchone()
        assert row is not None
        return row[0]

    def test_a_project_manager_revokes_only_its_own_projects_access(self):
        request = self.ask()
        approval = self.ci.approve(browser(self.root), request.id, "ok")
        principal = approval.principal.id
        other, other_grant = self.other_project_grant(principal)
        token = self.exchange(principal)
        self.ci.revoke(browser(self.users["owner"]), self.pid, request.id, "rotating")
        # This Project's grant ends; the principal, its session and the other grant stay.
        self.assertEqual(self.grant_status(approval.grant.id), "revoked")
        self.assertEqual(self.grant_status(other_grant), "active")
        found = self.principals.get_principal(principal)
        self.assertEqual(found.status if found else None, "active")
        self.assertIsNotNone(self.principals.authenticate(token))
        self.assertFalse(self.principals.has_capability(principal, self.pid, "project.read"))
        self.assertTrue(self.principals.has_capability(principal, other, "project.read"))
        _, access, _, _ = self.ci.detail(browser(self.users["owner"]), self.pid, request.id)
        self.assertEqual(access, "grant_revoked")
        # A platform administrator's revocation is global: another request's principal,
        # with a grant elsewhere too, ends everywhere.
        second = self.ask(ref="refs/heads/release")
        approved = self.ci.approve(browser(self.root), second.id, "ok")
        _, elsewhere = self.other_project_grant(approved.principal.id)
        self.ci.admin_revoke(browser(self.root), second.id, "compromised")
        self.assertEqual(self.grant_status(elsewhere), "revoked")
        found = self.principals.get_principal(approved.principal.id)
        self.assertEqual(found.status if found else None, "revoked")

    def test_a_grant_added_during_a_project_revocation_is_kept(self):
        request = self.ask()
        approval = self.ci.approve(browser(self.root), request.id, "ok")
        principal = approval.principal.id
        other, _ = self.team()
        locked, release = threading.Event(), threading.Event()
        added: dict[str, object] = {}

        def operator_grant():
            # The CLI's grant: lock the principal, insert, and hold the transaction open.
            with transaction(self.db, None, "grant in a test") as cursor:
                found = self.principals._lock_principal(cursor, principal)
                with audit_context(cursor, operator="ops", reason="racing grant"):
                    added["grant"] = self.principals.insert_grant(
                        cursor, found, other, None, ["project.read"]
                    )
                locked.set()
                release.wait(10)

        writer = threading.Thread(target=operator_grant)
        writer.start()
        self.assertTrue(locked.wait(10))
        outcome: dict[str, object] = {}

        def revoke():
            outcome["request"] = self.ci.revoke(
                browser(self.users["owner"]), self.pid, request.id, "rotating"
            )

        revoker = threading.Thread(target=revoke)
        revoker.start()
        revoker.join(0.5)
        # The revocation waits on the principal's lock rather than reading past the grant.
        self.assertTrue(revoker.is_alive())
        release.set()
        writer.join(10)
        revoker.join(10)
        self.assertFalse(revoker.is_alive())
        self.assertEqual(getattr(outcome["request"], "status", None), "revoked")
        # It saw the new grant, so the principal and that grant are kept.
        found = self.principals.get_principal(principal)
        self.assertEqual(found.status if found else None, "active")
        self.assertEqual(self.grant_status(getattr(added["grant"], "id", 0)), "active")
        self.assertEqual(self.grant_status(approval.grant.id), "revoked")

    def test_racing_decisions_serialize(self):
        def race(*calls) -> list[object]:
            barrier = threading.Barrier(len(calls))
            results: list[object] = [None] * len(calls)

            def run(i, call):
                barrier.wait(10)
                try:
                    results[i] = call()
                except Exception as exc:  # noqa: BLE001 - the loser's refusal is the result
                    results[i] = exc

            threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
            return results

        root = browser(self.root)
        request = self.ask()
        results = race(
            lambda: self.ci.approve(root, request.id, "first"),
            lambda: self.ci.approve(root, request.id, "second"),
        )
        self.assertEqual(sum(isinstance(r, CIAccessStateError) for r in results), 1, results)
        self.assertEqual(self.count("service_principals"), 1)
        # Approving while the Project withdraws: one wins, and nothing half-done is left.
        request = self.ask(ref="refs/heads/release")
        results = race(
            lambda: self.ci.approve(root, request.id, "ok"),
            lambda: self.ci.withdraw(browser(self.users["owner"]), self.pid, request.id),
        )
        self.assertEqual(sum(isinstance(r, CIAccessStateError) for r in results), 1, results)
        status = self.ci.admin_get(root, request.id).status
        self.assertIn(status, ("approved", "withdrawn"))
        self.assertEqual(self.count("service_principals"), 2 if status == "approved" else 1)

    def test_access_follows_the_policy_and_grant(self):
        owner = browser(self.users["owner"])
        for revoke, state in (("policy", "policy_revoked"), ("grant", "grant_revoked")):
            with self.subTest(revoke=revoke):
                request = self.ask(ref=f"refs/heads/{revoke}")
                approval = self.ci.approve(browser(self.root), request.id, "ok")
                self.assertEqual(self.ci.detail(owner, self.pid, request.id)[1], "active")
                if revoke == "policy":
                    self.principals.revoke_policy(approval.policy.id, operator="ops", reason="x")
                else:
                    self.principals.revoke_grant(approval.grant.id, operator="ops", reason="x")
                self.assertEqual(self.ci.detail(owner, self.pid, request.id)[1], state)
                view = self.ci.project_view(owner, self.pid)
                self.assertEqual(view.access[request.id], state)

    def test_a_forged_project_id_finds_nothing(self):
        request = self.ask()
        other, theirs = self.team()
        manager = browser(theirs["owner"])
        # Their own Project, with this Project's request ID: not found there.
        for call in (
            lambda: self.ci.detail(manager, other, request.id),
            lambda: self.ci.withdraw(manager, other, request.id),
            lambda: self.ci.revoke(manager, other, request.id),
        ):
            with self.assertRaises(CIAccessNotFoundError):
                call()
        # This Project's ID: they aren't members, so it doesn't exist for them.
        self.denied(lambda: self.ci.detail(manager, self.pid, request.id), "not_a_member")
        self.denied(lambda: self.ci.withdraw(manager, self.pid, request.id), "not_a_member")
        self.assertEqual(self.ci.project_view(manager, other).requests, [])
        # A request for their Project can't name this Project's Platform.
        with self.assertRaises(CIAccessError):
            self.ci.request(manager, other, body(platform=str(self.nano.id)))
        self.assertEqual(self.ci.admin_get(browser(self.root), request.id).status, "pending")

    def test_pending_requests_expire(self):
        request = self.ask()
        self.conn.execute(
            "ALTER TABLE ci_access_requests DISABLE TRIGGER ci_access_requests_immutable"
        )
        self.conn.execute(
            "UPDATE ci_access_requests SET created_at = now() - interval '15 days', "
            "expires_at = now() - interval '1 day' WHERE id = %s",
            (request.id,),
        )
        self.conn.execute(
            "ALTER TABLE ci_access_requests ENABLE TRIGGER ci_access_requests_immutable"
        )
        with self.assertRaises(CIAccessStateError) as caught:
            self.ci.approve(browser(self.root), request.id, "late")
        self.assertEqual(caught.exception.status, "expired")
        view = self.ci.project_view(browser(self.users["owner"]), self.pid)
        self.assertEqual([r.status for r in view.requests], ["expired"])
        self.assertEqual(self.audit("ci_access.expired")[0][2], None)

    def test_github_ids_are_looked_up_and_never_overridden(self):
        owner = browser(self.users["owner"])
        filled = self.ci.request(
            owner,
            self.pid,
            body(repository_id="", repository_owner_id="", capabilities=["project.read"]),
        )
        self.assertEqual(
            (filled.repository_id, filled.repository_owner_id), ("100000001", "200000001")
        )
        # GitHub's canonical name replaces a different case only.
        cased = self.ci.request(
            owner, self.pid, body(repository="Example-Org/Pipeline", capabilities=["project.read"])
        )
        self.assertEqual(cased.repository, "example-org/pipeline")
        with self.assertRaises(GitHubIdMismatchError):
            self.ci.request(
                owner, self.pid, body(repository_id="999", capabilities=["project.read"])
            )
        with self.assertRaises(GitHubIdMismatchError):
            self.ci.request(
                owner, self.pid, body(repository_owner_id="999", capabilities=["project.read"])
            )
        self.lookup.answer = RepositoryIds("someone-else/pipeline", "100000001", "200000001")
        with self.assertRaises(GitHubIdMismatchError):
            self.ci.request(owner, self.pid, body(capabilities=["project.read"]))
        # GitHub can't say: pasted IDs are accepted, none at all are refused with the command.
        self.lookup.answer = None
        pasted = self.ci.request(
            owner,
            self.pid,
            body(repository_id="7", repository_owner_id="8", capabilities=["project.read"]),
        )
        self.assertEqual((pasted.repository_id, pasted.repository_owner_id), ("7", "8"))
        with self.assertRaises(GitHubIdsRequiredError) as caught:
            self.ci.request(owner, self.pid, body(repository_id="", capabilities=["project.read"]))
        self.assertEqual(
            caught.exception.command,
            "gh api repos/example-org/pipeline --jq '.id, .owner.id'",
        )
        found, command = self.ci.lookup(owner, self.pid, "example-org/pipeline")
        self.assertIsNone(found)
        self.assertEqual(command, gh_command("example-org/pipeline"))
        with self.assertRaises(ValueError):
            self.ci.lookup(owner, self.pid, "x; rm -rf /")  # never reaches GitHub or a shell
        self.assertNotIn("x; rm -rf /", self.lookup.asked)  # fmt: skip

    def test_platform_rules(self):
        owner = browser(self.users["owner"])
        with self.assertRaises(ValueError):  # run.* needs a Platform
            self.ci.request(owner, self.pid, body())
        other = self.platforms.create_platform("f1", "F1", **OPS)
        with self.assertRaises(CIAccessError):  # not granted to the Project
            self.ci.request(owner, self.pid, body(platform=str(other.id)))
        # Withdrawn from the Project after the request: the approval is refused, all of it.
        request = self.ask()
        self.platforms.revoke_project("nano", self.pid, **OPS)
        with self.assertRaises(Exception) as caught:
            self.ci.approve(browser(self.root), request.id, "ok")
        self.assertIn("not granted", str(caught.exception))
        self.assertEqual(self.count("service_principals"), 0)
        self.assertEqual(self.ci.admin_get(browser(self.root), request.id).status, "pending")

    def test_the_schema_keeps_decisions_final(self):
        request = self.ask()
        self.ci.reject(browser(self.root), request.id, "no")
        for sql in (
            "UPDATE ci_access_requests SET status = 'pending', decided_at = NULL",
            "UPDATE ci_access_requests SET decision_reason = 'other'",
            "UPDATE ci_access_requests SET repository = 'a/b'",
            "DELETE FROM ci_access_requests",
        ):
            with (
                self.subTest(sql=sql),
                self.assertRaises(psycopg.Error),
                self.conn.transaction(),
            ):
                self.conn.execute(sql)


class GitHubLookupTests(unittest.TestCase):
    def answer(self, payload: dict | bytes):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        response = mock.MagicMock()
        response.read.side_effect = lambda n=-1: raw[:n] if n >= 0 else raw
        response.__enter__.return_value = response
        return response

    def test_it_is_cached_bounded_and_rate_limited(self):
        lookup = GitHubRepositoryLookup(per_minute=2, max_entries=2)
        found = {"full_name": "a/b", "id": 1, "owner": {"id": 2}}
        with mock.patch("urllib.request.urlopen", return_value=self.answer(found)) as opened:
            self.assertEqual(lookup.lookup("a/b"), RepositoryIds("a/b", "1", "2"))
            self.assertEqual(lookup.lookup("A/B"), RepositoryIds("a/b", "1", "2"))  # cached
            self.assertEqual(opened.call_count, 1)
            (request,) = opened.call_args.args
            self.assertEqual(request.full_url, "https://api.github.com/repos/a/b")
            self.assertIsNone(request.get_header("Authorization"))
            self.assertEqual(opened.call_args.kwargs["timeout"], 3.0)
            lookup.lookup("c/d")
            self.assertIsNone(lookup.lookup("e/f"))  # third call in a minute: not made
            self.assertEqual(opened.call_count, 2)
        self.assertEqual(len(lookup._cache), 2)

    def test_failures_are_unavailable(self):
        lookup = GitHubRepositoryLookup(per_minute=100)
        error = urllib.error.HTTPError("u", 403, "rate limited", {}, io.BytesIO(b"{}"))  # ty: ignore[invalid-argument-type]
        with mock.patch("urllib.request.urlopen", side_effect=error):
            self.assertIsNone(lookup.lookup("a/private"))
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            self.assertIsNone(lookup.lookup("a/down"))
        for i, payload in enumerate(
            (
                b"not json",
                {"full_name": "a/b", "id": "x", "owner": {"id": 2}},
                {"full_name": "a/b; rm", "id": 1, "owner": {"id": 2}},
                {"id": 1},
                b"{" + b" " * (300 * 1024) + b"}",
            )
        ):
            with (
                self.subTest(i=i),
                mock.patch("urllib.request.urlopen", return_value=self.answer(payload)),
            ):
                self.assertIsNone(lookup.lookup(f"a/bad{i}"))
        with self.assertRaises(ValueError):
            lookup.lookup("../../etc")

    def test_a_renamed_repository_is_found_through_a_redirect(self):
        found = {"full_name": "a/new", "id": 1, "owner": {"id": 2}}
        for status in REDIRECTS:
            with self.subTest(status=status):
                renamed = LocalServer(self, 200, found)
                github = LocalServer(self, status, location=renamed.url + "/repositories/1")
                with mock.patch("nest.auth.ci_access.GITHUB_API", github.url + "/repos/"):
                    ids = GitHubRepositoryLookup().lookup("a/old")
                self.assertEqual(ids, RepositoryIds("a/new", "1", "2"))
                self.assertEqual((github.requests, renamed.requests), (["GET"], ["GET"]))


class WorkflowTests(unittest.TestCase):
    PRINCIPAL = uuid.UUID("00000000-0000-0000-0000-000000000001")
    PROJECT = uuid.UUID("11111111-1111-1111-1111-111111111111")

    def build(self, connect, origin="https://main.nest.example", **change):
        values = {
            "connect": connect,
            "origin": origin,
            "audience": AUDIENCE,
            "principal_id": self.PRINCIPAL,
            "project_id": self.PROJECT,
            "request_id": uuid.UUID(int=7),
            "ref": "refs/heads/main",
            "workflow": ".github/workflows/nest.yml",
            "events": ("push", "workflow_dispatch"),
            **change,
        }
        return ci_workflow(**values)

    def test_a_published_gateway(self):
        made = self.build(ConsoleConnectConfig("grpc.main.nest.example:443", True))
        self.assertEqual(made["gateway"], "published")
        text = made["yaml"]
        for line in (
            'on:\n  push:\n    branches: ["main"]\n  workflow_dispatch:\n',
            "  id-token: write\n",
            '      NEST_AUTH_URL: "https://main.nest.example"\n',
            '      NEST_CONTROLLER_ADDRESS: "grpc.main.nest.example:443"\n',
            '      NEST_CONTROLLER_TLS: "true"\n',
            f'      NEST_SERVICE_PRINCIPAL_ID: "{self.PRINCIPAL}"\n',
            f'      NEST_WORKLOAD_AUDIENCE: "{AUDIENCE}"\n',
            f'      NEST_PROJECT_ID: "{self.PROJECT}"\n',
        ):
            self.assertIn(line, text)
        self.assertNotIn("TOKEN", text)
        self.assertNotIn("secrets.", text)
        self.assertTrue(text.startswith("# Save as .github/workflows/nest.yml"))

    def test_the_hosted_profile_private_and_unpublished_gateways(self):
        hosted = self.build(ConsoleConnectConfig(), origin=HOSTED_AUTH_URL)
        self.assertEqual(hosted["gateway"], "hosted")
        self.assertIn('NEST_PROFILE: "hosted"', hosted["yaml"])
        self.assertNotIn("NEST_CONTROLLER_ADDRESS", hosted["yaml"])
        private = self.build(ConsoleConnectConfig("nest.tailnet:50051", False))
        self.assertEqual(private["gateway"], "private")
        self.assertIn('NEST_CONTROLLER_TLS: "false"', private["yaml"])
        unpublished = self.build(ConsoleConnectConfig())
        self.assertEqual(unpublished["gateway"], "unpublished")
        self.assertIn("# NEST_CONTROLLER_ADDRESS: ask your Nest operator", unpublished["yaml"])

    def test_triggers_and_quoting(self):
        made = self.build(
            ConsoleConnectConfig("grpc.main.nest.example:443", True),
            ref="refs/tags/v1",
            events=("push", "schedule", "release"),
            audience='aud"ience',
        )
        text = made["yaml"]
        self.assertIn('    tags: ["v1"]\n', text)
        self.assertIn("  schedule:\n", text)
        self.assertIn("  release:\n    types: [published]\n", text)
        self.assertIn('NEST_WORKLOAD_AUDIENCE: "aud\\"ience"', text)


if __name__ == "__main__":
    unittest.main()
