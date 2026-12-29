"""Project usage limits managed by Project admins, and Platform ceilings (F02c).

Against a real PostgreSQL (`NEST_TEST_DATABASE_URL`, see `postgres_fixture`):

- who may read and change a Project's limits, refused server-side for every
  other role, another Project's admin, forged Platform IDs, CLI sessions and
  callers whose role was lowered or removed (`LimitService`, the Projects API and
  the privileged management API);
- optimistic concurrency, ceilings and the audit records of every change and
  refusal;
- migration 0025 on a database upgraded from 0024, with its constraints;
- admission: the effective limit is the smallest of the Project's value, the
  Platform's ceiling and the deployment's, recorded with its source; lowering a
  limit leaves live attempts alone; `NEST_ADMISSION_POLICY=slurm` still enforces
  limits stored in the database; concurrent replicas never oversubscribe a
  Project limit; and a limit being changed is waited for, never half-seen.
"""

import json
import secrets
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from typing import cast

import grpc
import psycopg
from fake_oidc import CLIENT_ID, CLIENT_SECRET, FakeGoogle
from postgres_fixture import PostgresTestCase, connect
from test_admission_limits import LIMITS, _LimitsBase
from test_google_auth import start_on_free_port
from test_platforms import OPS, browser, cli
from test_platforms import _Base as _PlatformBase

from nest.auth import GoogleSignIn, start_auth_service
from nest.auth.web import INSECURE_SESSION_COOKIE
from nest.authz import (
    AccessDeniedError,
    Action,
    LimitChange,
    LimitService,
    Principal,
    ProjectService,
    decide,
)
from nest.config import AdmissionLimits, load_controller_config
from nest.db import PlatformNotFoundError, SessionStore, hash_token, load_migrations, upgrade
from nest.db._transaction import transaction
from nest.db.limits import (
    LIMIT_NAMES,
    AboveCeilingError,
    LimitError,
    LimitLockedError,
    LimitVersionConflictError,
    ProjectLimit,
    effective_limits,
)
from nest.db.projects import ProjectNotFoundError

ROLES = ("owner", "admin", "member", "viewer")


def stored(change: LimitChange) -> ProjectLimit:
    """The Project limit a change left stored."""
    assert isinstance(change.limit, ProjectLimit)
    return change.limit


class PolicyTests(unittest.TestCase):
    def test_every_member_reads_and_only_managers_change(self):
        user = uuid.uuid4()
        for role in ROLES:
            with self.subTest(role=role):
                self.assertTrue(decide(browser(user), role, Action.LIMITS_READ))
                self.assertEqual(
                    bool(decide(browser(user), role, Action.LIMITS_UPDATE)),
                    role in ("owner", "admin"),
                )
        self.assertEqual(decide(browser(user), None, Action.LIMITS_READ).reason, "not_a_member")
        # A CLI session may read with a read scope, and never change them.
        reader = cli(user, "projects:read")
        self.assertTrue(decide(reader, "member", Action.LIMITS_READ))
        self.assertEqual(decide(cli(user), "member", Action.LIMITS_READ).reason, "scope")
        self.assertEqual(
            decide(cli(user, "projects:read", "jobs:run"), "owner", Action.LIMITS_UPDATE).reason,
            "browser_only",
        )


class _ServiceBase(_PlatformBase):
    def setUp(self):
        super().setUp()
        self.nano4, self.f1 = self.nchc()
        self.hpc3 = self.store.create_platform("hpc3", "HPC 3", **OPS)
        self.alice, self.bob, self.carol, self.dave, self.erin, self.root = (
            self.user(n) for n in ("alice", "bob", "carol", "dave", "erin", "root")
        )
        self.lab = self.project(self.alice, "lab")
        self.other = self.project(self.erin, "other")
        self.projects.add_member(self.lab, self.bob, "member")
        self.projects.add_member(self.lab, self.carol, "viewer")
        self.projects.add_member(self.lab, self.dave, "admin")
        for slug in ("nano4", "f1"):
            self.store.grant_project(slug, self.lab, **OPS)
        self.store.grant_project("hpc3", self.other, **OPS)
        self.identities.grant_platform_role(self.root, "platform_admin", **OPS)
        self.service = ProjectService(self.db)
        self.limits = LimitService(self.db, self.service, deployment=LIMITS)

    def events(self, prefix: str) -> list[tuple]:
        return self.conn.execute(
            "SELECT event, outcome, actor_user_id, session_id, project_id, reason, details, note "
            "FROM security_audit_events WHERE event LIKE %s ORDER BY id",
            (prefix + "%",),
        ).fetchall()

    def denied(self, call, reason: str):
        with self.assertRaises(AccessDeniedError) as caught:
            call()
        self.assertEqual(caught.exception.reason, reason)
        return caught.exception


class ServiceTests(_ServiceBase):
    def test_owner_and_admin_set_change_and_clear(self):
        session = uuid.uuid4()
        alice = Principal(self.alice, "browser", session_id=session)
        change = self.limits.set_project_limit(alice, self.lab, None, "gpu_per_project", 8,
                                               expected_version=0)  # fmt: skip
        self.assertTrue(change.changed)
        self.assertEqual((stored(change).value, stored(change).version), (8, 1))
        # The same value again writes and audits nothing.
        again = self.limits.set_project_limit(
            alice, self.lab, None, "gpu_per_project", 8, expected_version=1
        )
        self.assertFalse(again.changed)
        dave = browser(self.dave)
        changed = self.limits.set_project_limit(
            dave, self.lab, "nano4", "gpu_per_project", 4, expected_version=0
        )
        self.assertEqual(stored(changed).platform_id, self.nano4.id)
        lowered = self.limits.set_project_limit(
            dave, self.lab, None, "gpu_per_project", 6, expected_version=1
        )
        self.assertEqual(stored(lowered).version, 2)
        cleared = self.limits.clear_project_limit(
            alice, self.lab, str(self.nano4.id), "gpu_per_project", expected_version=1
        )
        self.assertTrue(cleared.changed)
        view = self.limits.project_view(browser(self.carol), self.lab)
        self.assertEqual([(lim.platform_id, lim.value) for lim in view.limits], [(None, 6)])
        self.assertFalse(view.can_edit)
        self.assertTrue(self.limits.project_view(dave, self.lab).can_edit)
        self.assertEqual([p.slug for p in view.platforms], ["f1", "nano4"])
        self.assertEqual(view.deployment["gpu_per_project"], 3)

        events = self.events("project.limits.")
        self.assertEqual(
            [(e[0], e[1], e[2]) for e in events],
            [
                ("project.limits.updated", "succeeded", self.alice),
                ("project.limits.updated", "succeeded", self.dave),
                ("project.limits.updated", "succeeded", self.dave),
                ("project.limits.cleared", "succeeded", self.alice),
            ],
        )
        first, _, third, last = events
        self.assertEqual(first[3], session)
        self.assertEqual(first[4], self.lab)
        self.assertEqual(first[6], {"limit": "gpu_per_project", "new_value": 8, "version": 1})
        self.assertEqual(
            third[6], {"limit": "gpu_per_project", "old_value": 8, "new_value": 6, "version": 2}
        )
        self.assertEqual(
            last[6],
            {
                "limit": "gpu_per_project",
                "platform_id": str(self.nano4.id),
                "old_value": 4,
                "version": 1,
            },
        )

    def test_other_roles_and_other_projects_are_refused(self):
        for who, reason in (
            (browser(self.bob), "not_project_admin"),
            (browser(self.carol), "not_project_admin"),
            (browser(self.erin), "not_a_member"),  # Owner of another Project
            (browser(self.root), "not_a_member"),  # A platform admin is no Project member
            (cli(self.alice, "projects:read", "jobs:run"), "browser_only"),
        ):
            with self.subTest(who=who):
                error = self.denied(
                    lambda who=who: self.limits.set_project_limit(
                        who, self.lab, None, "gpu_per_project", 1, expected_version=0
                    ),
                    reason,
                )
                self.assertEqual(error.visible, reason != "not_a_member")
        # A non-member cannot even read them; a forged Project ID is not found alike.
        self.denied(lambda: self.limits.project_view(browser(self.erin), self.lab), "not_a_member")
        self.denied(
            lambda: self.limits.project_view(browser(self.alice), uuid.uuid4()), "not_a_member"
        )
        self.assertEqual(self.conn.execute("SELECT count(*) FROM project_usage_limits").fetchone(),
                         (0,))  # fmt: skip
        denials = [e for e in self.events("project.limits.") if e[1] == "denied"]
        self.assertEqual(
            [(e[0], e[5]) for e in denials],
            [("project.limits.updated", "not_project_admin"),
             ("project.limits.updated", "not_project_admin"),
             ("project.limits.updated", "not_a_member"),
             ("project.limits.updated", "not_a_member"),
             ("project.limits.updated", "browser_only"),
             ("project.limits.read", "not_a_member"),
             ("project.limits.read", "not_a_member")],
        )  # fmt: skip

    def test_forged_and_ungranted_platforms_are_not_found(self):
        alice = browser(self.alice)
        for ref in ("hpc3", str(self.hpc3.id), str(uuid.uuid4()), "nonexistent"):
            with self.subTest(ref=ref), self.assertRaises(PlatformNotFoundError):
                self.limits.set_project_limit(
                    alice, self.lab, ref, "gpu_per_project", 1, expected_version=0
                )
        [denial, *_] = [e for e in self.events("project.limits.") if e[1] == "denied"]
        self.assertEqual(denial[5], "platform_not_authorized")

    def test_demoted_removed_and_disabled_admins_cannot_write(self):
        dave = browser(self.dave)
        self.limits.set_project_limit(dave, self.lab, None, "cpu_per_project", 10,
                                      expected_version=0)  # fmt: skip
        self.service.change_role(browser(self.alice), self.lab, self.dave, "member")
        self.denied(
            lambda: self.limits.set_project_limit(
                dave, self.lab, None, "cpu_per_project", 99, expected_version=1
            ),
            "not_project_admin",
        )
        self.service.remove_member(browser(self.alice), self.lab, self.dave)
        self.denied(
            lambda: self.limits.clear_project_limit(
                dave, self.lab, None, "cpu_per_project", expected_version=1
            ),
            "not_a_member",
        )
        self.identities.set_user_status(self.alice, "disabled")
        self.denied(
            lambda: self.limits.set_project_limit(
                browser(self.alice), self.lab, None, "cpu_per_project", 1, expected_version=1
            ),
            "not_a_member",
        )
        self.assertEqual(
            self.conn.execute("SELECT value, version FROM project_usage_limits").fetchall(),
            [(10, 1)],
        )

    def test_optimistic_concurrency_and_validation(self):
        alice, dave = browser(self.alice), browser(self.dave)
        self.limits.set_project_limit(alice, self.lab, None, "active_per_project", 5,
                                      expected_version=0)  # fmt: skip
        # Dave read the page before Alice's change: his write is refused, not lost.
        with self.assertRaises(LimitVersionConflictError) as caught:
            self.limits.set_project_limit(
                dave, self.lab, None, "active_per_project", 9, expected_version=0
            )
        self.assertEqual(caught.exception.current_version, 1)
        with self.assertRaises(LimitVersionConflictError):
            self.limits.clear_project_limit(dave, self.lab, None, "active_per_project",
                                            expected_version=2)  # fmt: skip
        for name, value in (
            ("gpu_per_project", 0),
            ("gpu_per_project", -1),
            ("gpu_per_project", 1_000_001),
            ("gpu_per_project", True),
            ("gpu_per_project", "4"),
            ("walltime_seconds", 100_000_001),
            ("gpu_hours_per_period", 1),
            ("active_per_project", None),  # Setting never clears.
        ):
            with self.subTest(name=name, value=value), self.assertRaises(LimitError):
                self.limits.set_project_limit(alice, self.lab, None, name, value,
                                              expected_version=0)  # fmt: skip
        self.assertEqual(
            self.conn.execute("SELECT limit_name, value FROM project_usage_limits").fetchall(),
            [("active_per_project", 5)],
        )
        # Clearing a limit that is not set, expecting none, changes nothing.
        self.assertFalse(
            self.limits.clear_project_limit(
                alice, self.lab, None, "gpu_per_request", expected_version=0
            ).changed
        )
        reasons = [e[5] for e in self.events("project.limits.") if e[1] == "denied"]
        self.assertEqual(reasons[:2], ["version_conflict", "version_conflict"])
        self.assertEqual(set(reasons[2:]), {"invalid_limit"})

    def test_concurrent_creation_is_one_write_and_one_conflict(self):
        principals = [browser(self.alice), browser(self.dave)] * 3
        barrier = threading.Barrier(len(principals))
        outcomes: list[str] = []

        def write(who, value):
            barrier.wait()
            try:
                self.limits.set_project_limit(who, self.lab, "f1", "gpu_per_request", value,
                                              expected_version=0)  # fmt: skip
                outcomes.append("ok")
            except LimitVersionConflictError:
                outcomes.append("conflict")

        threads = [
            threading.Thread(target=write, args=(who, i + 1)) for i, who in enumerate(principals)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(outcomes), ["conflict"] * 5 + ["ok"])
        self.assertEqual(
            self.conn.execute("SELECT count(*), max(version) FROM project_usage_limits").fetchone(),
            (1, 1),
        )

    def test_ceilings_are_platform_administration(self):
        root = browser(self.root)
        for who, reason in (
            (browser(self.alice), "platform_admin_required"),
            (cli(self.root, "projects:read"), "browser_only"),
        ):
            with self.subTest(who=who):
                self.denied(
                    lambda who=who: self.limits.set_ceiling(
                        who, "nano4", "gpu_per_project", 4, expected_version=0, reason="cap"
                    ),
                    reason,
                )
        self.denied(lambda: self.limits.admin_view(browser(self.alice)), "platform_admin_required")
        with self.assertRaises(ValueError):
            self.limits.set_ceiling(root, "nano4", "gpu_per_project", 4, expected_version=0,
                                    reason=" ")  # fmt: skip
        with self.assertRaises(PlatformNotFoundError):
            self.limits.set_ceiling(root, "nowhere", "gpu_per_project", 4, expected_version=0,
                                    reason="cap")  # fmt: skip
        self.limits.set_ceiling(root, "nano4", "gpu_per_project", 4, expected_version=0,
                                reason="share Nano4 fairly")  # fmt: skip
        alice = browser(self.alice)
        with self.assertRaises(AboveCeilingError) as caught:
            self.limits.set_project_limit(alice, self.lab, "nano4", "gpu_per_project", 5,
                                          expected_version=0)  # fmt: skip
        self.assertEqual(caught.exception.ceiling, 4)
        # Project-wide values are not refused: the ceiling still applies on nano4.
        self.limits.set_project_limit(alice, self.lab, None, "gpu_per_project", 5,
                                      expected_version=0)  # fmt: skip
        self.limits.set_project_limit(alice, self.lab, "nano4", "gpu_per_project", 4,
                                      expected_version=0)  # fmt: skip
        view = self.limits.admin_view(root)
        self.assertEqual([(c.name, c.value) for c in view.ceilings], [("gpu_per_project", 4)])
        self.assertEqual([p["name"] for p in view.projects], ["lab"])
        # Lowering the ceiling below a Project's value leaves the value stored.
        self.limits.set_ceiling(root, str(self.nano4.id), "gpu_per_project", 2,
                                expected_version=1, reason="incident")  # fmt: skip
        self.assertEqual(
            sorted(self.conn.execute("SELECT value FROM project_usage_limits").fetchall()),
            [(4,), (5,)],
        )
        self.limits.set_ceiling(root, "nano4", "gpu_per_project", None, expected_version=2,
                                reason="over")  # fmt: skip
        events = self.events("platform.limit_ceiling.")
        self.assertEqual(
            [(e[0], e[1], e[5]) for e in events],
            [
                ("platform.limit_ceiling.updated", "denied", "platform_admin_required"),
                ("platform.limit_ceiling.updated", "denied", "browser_only"),
                ("platform.limit_ceiling.updated", "denied", "platform_not_found"),
                ("platform.limit_ceiling.updated", "succeeded", None),
                ("platform.limit_ceiling.updated", "succeeded", None),
                ("platform.limit_ceiling.cleared", "succeeded", None),
            ],
        )
        self.assertEqual(events[4][6]["old_value"], 4)
        self.assertEqual(events[4][6]["new_value"], 2)
        self.assertEqual(events[4][7], "incident")
        self.assertEqual(events[4][2], self.root)
        denials = [e for e in self.events("project.limits.") if e[1] == "denied"]
        self.assertEqual([e[5] for e in denials], ["above_platform_ceiling"])

    def test_platform_admin_overrides_and_clears_a_project_limit(self):
        root = browser(self.root)
        self.limits.set_project_limit(browser(self.alice), self.lab, None, "gpu_per_project",
                                      64, expected_version=0)  # fmt: skip
        self.denied(
            lambda: self.limits.override_project_limit(
                browser(self.dave), self.lab, None, "gpu_per_project", 1,
                expected_version=1, reason="incident",
            ),
            "platform_admin_required",
        )  # fmt: skip
        with self.assertRaises(ValueError):
            self.limits.override_project_limit(
                root, self.lab, None, "gpu_per_project", 1, expected_version=1, reason=None
            )
        self.limits.override_project_limit(
            root, self.lab, None, "gpu_per_project", 2, expected_version=1, reason="incident 7"
        )
        with self.assertRaises(PlatformNotFoundError):
            self.limits.override_project_limit(
                root, self.lab, "hpc3", "gpu_per_project", 1, expected_version=0, reason="x"
            )
        view = self.limits.admin_project_view(root, self.lab)
        self.assertEqual([lim.value for lim in view.limits], [2])
        self.assertIsNone(view.role)
        self.limits.override_project_limit(
            root, self.lab, None, "gpu_per_project", None, expected_version=2, reason="over"
        )
        events = [e for e in self.events("project.limits.") if e[1] == "succeeded"]
        self.assertEqual(
            [(e[0], e[2], e[6].get("override"), e[6].get("locked"), e[7]) for e in events],
            [
                ("project.limits.updated", self.alice, None, None, None),
                ("project.limits.updated", self.root, True, True, "incident 7"),
                ("project.limits.cleared", self.root, True, None, "over"),
            ],
        )
        with self.assertRaises(ProjectNotFoundError):
            self.limits.admin_project_view(root, uuid.uuid4())

    def test_an_override_is_locked_until_a_platform_admin_clears_it(self):
        root, alice, dave = browser(self.root), browser(self.alice), browser(self.dave)
        self.limits.set_project_limit(alice, self.lab, "nano4", "gpu_per_project", 8,
                                      expected_version=0)  # fmt: skip
        override = self.limits.override_project_limit(
            root, self.lab, "nano4", "gpu_per_project", 4, expected_version=1, reason="incident"
        )
        self.assertTrue(stored(override).locked)
        self.assertEqual(stored(override).version, 2)
        # The Project's Owners and Admins can neither raise, lower nor clear it,
        # even with the current version: the platform administrator's value stays.
        for who, call in (
            (alice, lambda w: self.limits.set_project_limit(
                w, self.lab, "nano4", "gpu_per_project", 16, expected_version=2)),
            (dave, lambda w: self.limits.set_project_limit(
                w, self.lab, "nano4", "gpu_per_project", 1, expected_version=2)),
            (alice, lambda w: self.limits.set_project_limit(
                w, self.lab, "nano4", "gpu_per_project", 4, expected_version=2)),
            (dave, lambda w: self.limits.clear_project_limit(
                w, self.lab, str(self.nano4.id), "gpu_per_project", expected_version=2)),
        ):  # fmt: skip
            with self.subTest(who=who), self.assertRaises(LimitLockedError) as caught:
                call(who)
            self.assertEqual(caught.exception.reason, "locked_by_platform_override")
            self.assertEqual(caught.exception.current_version, 2)
        [limit] = self.limits.project_view(alice, self.lab).limits
        self.assertEqual((limit.value, limit.version, limit.locked), (4, 2, True))
        # Other keys stay the Project's own.
        self.limits.set_project_limit(dave, self.lab, None, "gpu_per_project", 6,
                                      expected_version=0)  # fmt: skip
        denials = [e for e in self.events("project.limits.") if e[1] == "denied"]
        self.assertEqual(
            [(e[0], e[2], e[5]) for e in denials],
            [("project.limits.updated", self.alice, "locked_by_platform_override"),
             ("project.limits.updated", self.dave, "locked_by_platform_override"),
             ("project.limits.updated", self.alice, "locked_by_platform_override"),
             ("project.limits.cleared", self.dave, "locked_by_platform_override")],
        )  # fmt: skip
        # A platform administrator may change it again, and it stays locked.
        lowered = self.limits.override_project_limit(
            root, self.lab, "nano4", "gpu_per_project", 2, expected_version=2, reason="worse"
        )
        self.assertEqual((stored(lowered).value, stored(lowered).locked), (2, True))
        # Once a platform administrator clears it, the Project's admins edit again.
        self.limits.override_project_limit(
            root,
            self.lab,
            str(self.nano4.id),
            "gpu_per_project",
            None,
            expected_version=3,
            reason="over",
        )
        again = self.limits.set_project_limit(
            dave, self.lab, "nano4", "gpu_per_project", 8, expected_version=0
        )
        self.assertEqual((stored(again).value, stored(again).locked), (8, False))
        self.limits.set_project_limit(alice, self.lab, "nano4", "gpu_per_project", 3,
                                      expected_version=1)  # fmt: skip
        self.limits.clear_project_limit(alice, self.lab, str(self.nano4.id), "gpu_per_project",
                                        expected_version=2)  # fmt: skip
        # Overriding an unlocked value with the same number still locks it.
        self.limits.set_project_limit(alice, self.lab, "f1", "cpu_per_project", 5,
                                      expected_version=0)  # fmt: skip
        same = self.limits.override_project_limit(
            root, self.lab, "f1", "cpu_per_project", 5, expected_version=1, reason="hold"
        )
        self.assertTrue(same.changed)
        self.assertEqual((stored(same).version, stored(same).locked), (2, True))

    def test_audit_details_hold_no_secret(self):
        token = secrets.token_urlsafe(32)
        alice = Principal(self.alice, "browser", session_id=uuid.uuid4())
        self.limits.set_project_limit(alice, self.lab, None, "gpu_per_request", 2,
                                      expected_version=0)  # fmt: skip
        dumped = json.dumps([list(map(str, e)) for e in self.events("project.limits.")])
        self.assertNotIn(token, dumped)
        self.assertNotIn("@", dumped)


class SchemaTests(_ServiceBase):
    def test_constraints_and_version_trigger(self):
        insert = (
            "INSERT INTO project_usage_limits (project_id, platform_id, limit_name, value) "
            "VALUES (%s, %s, %s, %s)"
        )
        for platform, name, value in (
            (None, "gpu_per_project", 0),
            (None, "gpu_per_project", 1_000_001),
            (None, "walltime_seconds", 100_000_001),
            (None, "gpu_hours_per_period", 1),
        ):
            with (
                self.subTest(name=name, value=value),
                self.assertRaises(psycopg.errors.CheckViolation),
            ):
                self.conn.execute(insert, (self.lab, platform, name, value))
        self.conn.execute(insert, (self.lab, None, "walltime_seconds", 100_000_000))
        self.conn.execute(insert, (self.lab, None, "gpu_per_project", 3))
        # One Project-wide value per limit: a NULL Platform is not a second key.
        with self.assertRaises(psycopg.errors.UniqueViolation):
            self.conn.execute(insert, (self.lab, None, "gpu_per_project", 4))
        self.conn.execute(insert, (self.lab, self.nano4.id, "gpu_per_project", 4))
        self.conn.execute("UPDATE project_usage_limits SET value = 5, version = 1 "
                          "WHERE limit_name = 'gpu_per_project' AND platform_id IS NULL")  # fmt: skip
        self.assertEqual(
            self.conn.execute(
                "SELECT value, version FROM project_usage_limits "
                "WHERE limit_name = 'gpu_per_project' AND platform_id IS NULL"
            ).fetchone(),
            (5, 2),
        )
        with self.assertRaises(psycopg.errors.IntegrityConstraintViolation):
            self.conn.execute("UPDATE project_usage_limits SET project_id = %s", (self.other,))
        with self.assertRaises(psycopg.Error):
            self.conn.execute("TRUNCATE project_usage_limits")
        # Direct writes are audited too (a writer that names no actor records none).
        self.assertEqual(
            [e[0] for e in self.events("project.limits.")],
            ["project.limits.updated"] * 4,
        )

    def test_a_locked_limit_needs_an_override_whoever_writes_it(self):
        conn = self.conn
        frank = self.user("frank")
        insert = (
            "INSERT INTO project_usage_limits "
            "(project_id, platform_id, limit_name, value, locked, updated_by_user_id) "
            "VALUES (%s, NULL, 'gpu_per_project', 4, %s, %s)"
        )
        # Only a transaction marked as an override may lock a limit.
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            conn.execute(insert, (self.lab, True, frank))
        with conn.transaction():
            conn.execute("SELECT set_config('nest.audit_limit_override', 'true', true)")
            conn.execute(insert, (self.lab, True, frank))
        for statement in (
            "UPDATE project_usage_limits SET value = 9",
            "UPDATE project_usage_limits SET locked = false",
            "DELETE FROM project_usage_limits",
        ):
            with (
                self.subTest(statement=statement),
                self.assertRaises(psycopg.errors.InsufficientPrivilege),
            ):
                conn.execute(statement)
        self.assertEqual(
            conn.execute("SELECT value, locked FROM project_usage_limits").fetchall(),
            [(4, True)],
        )
        # Foreign-key actions are no limit change: removing the User who set it
        # forgets who did, and the locked value stays.
        conn.execute("DELETE FROM users WHERE id = %s", (frank,))
        self.assertEqual(
            conn.execute(
                "SELECT value, locked, updated_by_user_id FROM project_usage_limits"
            ).fetchall(),
            [(4, True, None)],
        )


class MigrationTests(PostgresTestCase):
    def test_upgrade_from_0024_keeps_data_and_restarts(self):
        url = self.database()
        migrations = load_migrations()
        labels = [m.label for m in migrations]
        head = labels.index("0025_project_usage_limits")
        with connect(url) as conn:
            applied = [m.label for m in upgrade(conn, migrations[:head])]
            self.assertEqual(applied[-1], "0024_user_deletion")
            conn.execute("INSERT INTO users (display_name) VALUES ('keeper') RETURNING id")
            self.assertIsNone(
                conn.execute("SELECT to_regclass('project_usage_limits')").fetchone()[0]
            )
        with connect(url) as conn:
            self.assertEqual([m.label for m in upgrade(conn, migrations)], labels[head:])
            self.assertEqual(
                conn.execute("SELECT count(*) FROM users WHERE display_name = 'keeper'").fetchone(),
                (1,),
            )
            for table in ("project_usage_limits", "platform_limit_ceilings"):
                self.assertIsNotNone(conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0])
        # A restart applies nothing more.
        with connect(url) as conn:
            self.assertEqual(upgrade(conn, migrations), [])


class HTTPTests(_ServiceBase):
    def setUp(self):
        super().setUp()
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
                config, self.db, sign_in=sign_in, admission_limits=AdmissionLimits(policy="slurm")
            )

        port, self.http = start_on_free_port(start)
        self.base = f"http://127.0.0.1:{port}"
        self.addCleanup(self.http.stop)
        self.sessions = SessionStore(self.db)

    def token(self, user_id, kind="browser", scope=None) -> str:
        session = self.identities.create_session(
            user_id,
            kind=kind,
            token_hash=hash_token(secrets.token_urlsafe()),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scope=scope,
        )
        access = secrets.token_urlsafe()
        self.sessions.issue_access_token(session.id, token_hash=hash_token(access), ttl_seconds=600)
        return access

    def call(self, method, path, *, cookie=None, bearer=None, body=None):
        headers = {}
        if cookie:
            headers["Cookie"] = f"{INSECURE_SESSION_COOKIE}={cookie}"
            if method == "POST":
                headers.update({"Origin": self.base, "Sec-Fetch-Site": "same-origin"})
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        data = None
        if method == "POST":
            data = json.dumps(body if body is not None else {}).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers=headers)  # fmt: skip
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read() or b"{}")

    def test_project_limits_over_http(self):
        alice, bob, erin = self.token(self.alice), self.token(self.bob), self.token(self.erin)
        path = f"/api/projects/{self.lab}/limits"
        status, view = self.call("GET", path, cookie=bob)
        self.assertEqual(status, 200)
        self.assertEqual((view["role"], view["can_edit"], view["limits"]), ("member", False, []))
        self.assertEqual(view["limit_names"], list(LIMIT_NAMES))
        self.assertEqual(view["admission_policy"], "slurm")
        # Under the slurm policy the deployment's compute quotas are not Nest caps.
        self.assertEqual(set(view["deployment"].values()), {None})
        self.assertEqual(view["usage"], {"total": {"active": 0, "cpu": 0, "gpu": 0},
                                         "platforms": {}})  # fmt: skip
        body = {"platform": "nano4", "limit": "gpu_per_project", "value": 4, "expected_version": 0}
        status, answer = self.call("POST", path, cookie=alice, body=body)
        self.assertEqual((status, answer["changed"]), (200, True))
        [stored] = answer["limits"]
        self.assertEqual(
            (stored["platform_id"], stored["value"], stored["version"]),
            (str(self.nano4.id), 4, 1),
        )
        self.assertEqual(stored["updated_by"], {"id": str(self.alice), "display_name": "alice"})
        # A stale version, a member, a CLI session and a non-member are refused.
        self.assertEqual(self.call("POST", path, cookie=alice, body=body)[1]["error"],
                         "version_conflict")  # fmt: skip
        self.assertEqual(
            self.call("POST", path, cookie=bob, body={**body, "expected_version": 1}),
            (403, {"error": "forbidden", "reason": "not_project_admin"}),
        )
        cli_token = self.token(self.alice, "cli", "projects:read jobs:run")
        self.assertEqual(self.call("GET", path, bearer=cli_token)[0], 200)
        self.assertEqual(
            self.call("POST", path, bearer=cli_token, body={**body, "expected_version": 1})[0], 403
        )
        self.assertEqual(self.call("GET", path, cookie=erin), (404, {"error": "not_found"}))
        self.assertEqual(
            self.call("POST", path, cookie=erin, body={**body, "expected_version": 1}),
            (404, {"error": "not_found"}),
        )
        forged = f"/api/projects/{uuid.uuid4()}/limits"
        self.assertEqual(self.call("GET", forged, cookie=alice), (404, {"error": "not_found"}))
        self.assertEqual(
            self.call("POST", path, cookie=alice, body={**body, "platform": "hpc3"}),
            (404, {"error": "not_found"}),
        )
        status, answer = self.call("POST", path, cookie=alice, body={**body, "value": 0,
                                                                     "expected_version": 1})  # fmt: skip
        self.assertEqual((status, answer["error"]), (400, "invalid_limit"))
        without_value = {k: v for k, v in body.items() if k != "value"}
        for broken in ({}, {"platform": None}, {**body, "expected_version": "1"},
                       {**body, "platform": 3},
                       # Setting never clears: a missing or null value is refused.
                       {**without_value, "expected_version": 1},
                       {**body, "value": None, "expected_version": 1}):  # fmt: skip
            self.assertEqual(self.call("POST", path, cookie=alice, body=broken)[0], 400)
        self.assertEqual(
            self.conn.execute("SELECT value, version FROM project_usage_limits").fetchall(),
            [(4, 1)],
        )
        status, answer = self.call(
            "POST", path + "/clear", cookie=alice,
            body={"platform": str(self.nano4.id), "limit": "gpu_per_project", "expected_version": 1},
        )  # fmt: skip
        self.assertEqual((status, answer["changed"], answer["limits"]), (200, True, []))
        self.assertEqual(self.call("DELETE", path, cookie=alice)[0], 405)
        self.assertEqual(self.call("GET", path + "/other", cookie=alice)[0], 404)

    def test_admin_limits_over_http(self):
        root, alice = self.token(self.root), self.token(self.alice)
        status, view = self.call("GET", "/api/admin/limits", cookie=root)
        self.assertEqual((status, view["ceilings"], view["projects"]), (200, [], []))
        self.assertEqual(self.call("GET", "/api/admin/limits", cookie=alice)[0], 403)
        ceiling = {"limit": "gpu_per_project", "value": 4, "expected_version": 0}
        self.assertEqual(
            self.call("POST", "/api/admin/platforms/nano4/ceilings", cookie=root, body=ceiling)[0],
            400,  # No reason.
        )
        status, view = self.call("POST", "/api/admin/platforms/nano4/ceilings", cookie=root,
                                 body={**ceiling, "reason": "fair share"})  # fmt: skip
        self.assertEqual((status, view["changed"], view["ceilings"][0]["value"]), (200, True, 4))
        self.assertEqual(
            self.call("POST", "/api/admin/platforms/nano4/ceilings", cookie=alice,
                      body={**ceiling, "expected_version": 1, "reason": "x"})[0],
            403,
        )  # fmt: skip
        # Alice now cannot go above it.
        status, answer = self.call(
            "POST", f"/api/projects/{self.lab}/limits", cookie=alice,
            body={"platform": "nano4", "limit": "gpu_per_project", "value": 5,
                  "expected_version": 0},
        )  # fmt: skip
        self.assertEqual((status, answer["error"], answer["ceiling"]),
                         (409, "above_platform_ceiling", 4))  # fmt: skip
        path = f"/api/admin/projects/{self.lab}/limits"
        status, answer = self.call(
            "POST", path, cookie=root,
            body={"platform": None, "limit": "active_per_project", "value": 1,
                  "expected_version": 0, "reason": "incident"},
        )  # fmt: skip
        self.assertEqual((status, answer["changed"], answer["role"]), (200, True, None))
        status, view = self.call("GET", path, cookie=root)
        self.assertEqual([lim["limit"] for lim in view["limits"]], ["active_per_project"])
        # A platform administrator's name is not shown to the Project's members.
        status, member_view = self.call("GET", f"/api/projects/{self.lab}/limits", cookie=alice)
        self.assertEqual(member_view["limits"][0]["updated_by"],
                         {"id": str(self.root), "display_name": None})  # fmt: skip
        self.assertTrue(member_view["limits"][0]["locked"])
        # The override is locked: calling the Project API directly is refused too.
        own = f"/api/projects/{self.lab}/limits"
        key = {"platform": None, "limit": "active_per_project", "expected_version": 1}
        for route, body in ((own, {**key, "value": 50}), (own, {**key, "value": 1}),
                            (own + "/clear", key)):  # fmt: skip
            status, answer = self.call("POST", route, cookie=alice, body=body)
            self.assertEqual(
                (status, answer["error"], answer["current_version"]),
                (409, "locked_by_platform_override", 1),
            )
        self.assertEqual(
            self.conn.execute("SELECT value, locked FROM project_usage_limits").fetchall(),
            [(1, True)],
        )
        self.assertEqual(self.call("GET", path, cookie=alice)[0], 403)
        self.assertEqual(
            self.call("GET", f"/api/admin/projects/{uuid.uuid4()}/limits", cookie=root)[0], 404
        )


class AdmissionTests(_LimitsBase):
    """The effective limits in the F02a admission transaction."""

    def set_limit(self, name, value, *, platform=None, ceiling=False):
        with transaction(self.db, None, "test limit") as cursor:
            if ceiling:
                cursor.execute(
                    "INSERT INTO platform_limit_ceilings (platform_id, limit_name, value) "
                    "VALUES (%s, %s, %s) ON CONFLICT (platform_id, limit_name) "
                    "DO UPDATE SET value = EXCLUDED.value",
                    (self.platform_id, name, value),
                )
            else:
                cursor.execute(
                    "DELETE FROM project_usage_limits WHERE project_id = %s "
                    "AND platform_id IS NOT DISTINCT FROM %s AND limit_name = %s",
                    (self.project, platform, name),
                )
                cursor.execute(
                    "INSERT INTO project_usage_limits (project_id, platform_id, limit_name, value) "
                    "VALUES (%s, %s, %s, %s)",
                    (self.project, platform, name, value),
                )

    def effective(self, limits=LIMITS):
        with transaction(self.db, None, "test effective") as cursor:
            return {
                (e.name, e.scope): (e.value, e.source)
                for e in effective_limits(cursor, self.project, self.platform_id, limits)
            }

    def test_precedence_is_the_smallest_with_its_source(self):
        # LIMITS: gpu_per_request=2, gpu_per_project=3, walltime 3600.
        self.assertEqual(self.effective()[("gpu_per_request", "request")], (2, "deployment"))
        self.set_limit("gpu_per_request", 1)
        self.assertEqual(self.effective()[("gpu_per_request", "request")], (1, "project"))
        self.set_limit("gpu_per_request", 2)  # A tie names the Project.
        self.assertEqual(self.effective()[("gpu_per_request", "request")], (2, "project"))
        self.set_limit("gpu_per_request", 1, ceiling=True)
        self.assertEqual(self.effective()[("gpu_per_request", "request")], (1, "platform_ceiling"))
        self.set_limit("gpu_per_project", 2, platform=self.platform_id)
        self.set_limit("gpu_per_project", 5)
        effective = self.effective()
        self.assertEqual(effective[("gpu_per_project", "project")], (3, "deployment"))
        self.assertEqual(effective[("gpu_per_project", "platform")], (2, "project"))
        # Under the slurm policy the deployment's compute quotas drop out.
        slurm = self.effective(dataclass_replace(LIMITS, policy="slurm"))
        self.assertEqual(slurm[("gpu_per_project", "project")], (5, "project"))
        self.assertNotIn(("cpu_per_project", "project"), slurm)

    def test_a_project_limit_refuses_with_its_source_and_is_recorded(self):
        self.hpc.hold_jobs("RUNNING")
        self.set_limit("gpu_per_project", 1)
        self.batch(gpu=1)
        sent = len(self.sbatch_calls())
        error = self.refused(lambda: self.batch(token=self.token_owner, gpu=1))
        self.assertEqual(error.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)
        self.assertIn("limit_gpu_per_project", error.details())
        self.assertIn("the Project's own limit of 1", error.details())
        self.assertEqual(len(self.sbatch_calls()), sent)
        [denied] = self.denials()
        self.assertEqual(denied.details["limit_source"], "project")
        self.assertEqual(denied.details["limit_scope"], "project")
        [held] = self.held()
        self.assertIn(
            {"limit": "gpu_per_project", "value": 1, "source": "project", "scope": "project"},
            held["limits"]["effective"],
        )
        # A per-request Project limit refuses before anything is sent, as FAILED_PRECONDITION.
        self.set_limit("cpu_per_request", 2)
        error = self.refused(lambda: self.batch(token=self.token_owner, cpu=3))
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("limit_cpu_per_request", error.details())
        self.assertEqual(self.denials()[0].details["limit_source"], "project")

    def test_lowering_keeps_live_attempts_and_raising_admits_again(self):
        self.hpc.hold_jobs("RUNNING")
        self.set_limit("gpu_per_project", 3)
        self.batch(gpu=1)
        self.batch(token=self.token_owner, gpu=1)
        self.set_limit("gpu_per_project", 1)
        # Nothing was cancelled or released: both attempts still hold their GPUs.
        self.assertEqual([r["gpu"] for r in self.held()], [1, 1])
        self.assertEqual(self.hpc.calls("scancel"), [])
        error = self.refused(lambda: self.batch(token=self.token_owner, gpu=1))
        self.assertIn("limit_gpu_per_project", error.details())
        self.set_limit("gpu_per_project", 3)
        self.batch(token=self.token_owner, gpu=1)
        self.assertEqual(len(self.held()), 3)

    def test_slurm_policy_still_enforces_database_limits(self):
        self.admission = self.limited_admission(
            limits=AdmissionLimits(policy="slurm", gpu_per_request=1, active_per_user=1)
        )
        self.stub = self.serve(self.admission)
        self.hpc.hold_jobs("RUNNING")
        # The deployment's gpu_per_request=1 and active_per_user=1 are Slurm's to decide here.
        self.batch(gpu=2)
        self.batch(gpu=2)
        self.set_limit("gpu_per_request", 2)
        error = self.refused(lambda: self.batch(gpu=3))
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("limit_gpu_per_request", error.details())
        self.set_limit("active_per_project", 2, ceiling=True)
        error = self.refused(lambda: self.batch(gpu=1))
        self.assertIn("limit_active_per_project", error.details())
        self.assertEqual(self.denials()[0].details["limit_source"], "platform_ceiling")
        self.assertEqual(self.held()[0]["limits"]["policy"], "slurm")

    def test_two_replicas_never_oversubscribe_a_project_limit(self):
        roomy = AdmissionLimits(
            active_per_user=50, active_per_project=50, active_per_platform=50,
            gpu_per_request=4, gpu_per_project=100, cpu_per_project=1000,
            walltime_seconds=3600, submissions_per_minute=100,
        )  # fmt: skip
        self.admission = self.limited_admission(limits=roomy)
        replica = self.limited_admission(db=self.open_database(), limits=roomy)
        stubs = [self.serve(self.admission), self.serve(replica)]
        self.hpc.hold_jobs("RUNNING")
        self.set_limit("gpu_per_project", 3)
        tokens = [self.token(self.member) for _ in range(8)]
        barrier = threading.Barrier(len(tokens))
        outcomes: list[object] = [None] * len(tokens)

        def submit(index):
            barrier.wait()
            try:
                outcomes[index] = self.batch(stub=stubs[index % 2], token=tokens[index],
                                             gpu=1).job_id  # fmt: skip
            except grpc.RpcError as exc:
                outcomes[index] = cast(grpc.Call, exc).code()

        threads = [threading.Thread(target=submit, args=(i,)) for i in range(len(tokens))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        admitted = [o for o in outcomes if isinstance(o, int)]
        self.assertEqual(len(admitted), 3)
        self.assertEqual(outcomes.count(grpc.StatusCode.RESOURCE_EXHAUSTED), len(tokens) - 3)
        self.assertEqual(sum(r["gpu"] for r in self.held()), 3)

    def test_a_limit_being_changed_is_waited_for(self):
        self.hpc.hold_jobs("RUNNING")
        self.set_limit("gpu_per_project", 3)
        self.batch(gpu=1)
        writer = psycopg.connect(self.url)
        self.addCleanup(writer.close)
        writer.execute(
            "UPDATE project_usage_limits SET value = 1 WHERE project_id = %s", (self.project,)
        )  # Uncommitted: the row is locked.
        outcome: list[object] = []

        def submit():
            try:
                outcome.append(self.batch(token=self.token_owner, gpu=1).job_id)
            except grpc.RpcError as exc:
                outcome.append(cast(grpc.Call, exc).details())

        thread = threading.Thread(target=submit)
        thread.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            waiting = self.sql(
                "SELECT count(*) AS n FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                "AND pid <> pg_backend_pid() AND query LIKE %s",
                "%project_usage_limits%FOR SHARE%",
            )[0]["n"]
            if waiting:
                break
            time.sleep(0.05)
        self.assertTrue(waiting, "admission did not wait for the limit being changed")
        self.assertEqual(outcome, [])
        writer.commit()
        thread.join(timeout=60)
        [result] = outcome
        self.assertIsInstance(result, str)
        self.assertIn("limit_gpu_per_project", cast(str, result))


def dataclass_replace(limits: AdmissionLimits, **changes) -> AdmissionLimits:
    import dataclasses

    return dataclasses.replace(limits, **changes)


if __name__ == "__main__":
    unittest.main()
