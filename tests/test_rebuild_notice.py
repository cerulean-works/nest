"""Who sees which packages keep a working environment from being built again (#435).

Real gRPC calls against PostgreSQL and `FakeHpc`. The result of the background check is
written by hand; `test_environment_checks.py` tests the check itself.
"""

import dataclasses
import json
from unittest import mock

import grpc
from test_detached import _DetachedBase
from test_registry_admission import browser
from test_service_execution import OPS, _ServiceBase

from nest.db.packages import PackageRegistry
from nest.detached import execution_status, withhold_output
from nest.proto import execution_pb2
from nest.wheel_selection import Refusal

ENV = "e" * 64
NAMES = ["demo-canary", "inner-canary"]
REFUSALS = tuple(Refusal(name, "1.0", "no_wheel") for name in NAMES)


class _NoticeBase(_DetachedBase):
    def store(self, path: str | None = "/store") -> None:
        self.admission.profile = dataclasses.replace(
            self.admission.profile, compute_network="none", wheel_store=path
        )

    def refuse(self, execution_id: str, refusals=REFUSALS) -> None:
        """The check of the run's latest attempt ended with `refusals`."""
        packages = PackageRegistry(self.db)
        [attempt] = self.sql(
            "SELECT id FROM execution_attempts WHERE execution_id = %s", execution_id
        )
        found = packages.link_selection(attempt["id"], ENV, architecture="x86_64", policy="d" * 64)
        if found is not None and refusals is not None:
            packages.decide_selection(found, refusals)

    def checked(self, token=None) -> str:
        """A run of the member (or `token`) with a refused environment."""
        execution_id = self.submit_detached(token=token).execution_id
        self.idle()
        self.refuse(execution_id)
        self.store()
        return execution_id

    def assertNotice(self, status, names: bool) -> None:
        self.assertEqual(
            status.rebuild_notice,
            execution_pb2.RebuildNotice(
                environment_id=ENV, packages=2, names=NAMES if names else ()
            ),
        )
        self.assertEqual("canary" in str(status), names)


class CallerTests(_NoticeBase):
    def test_only_who_may_read_the_output_sees_the_names(self):
        execution_id = self.checked()
        members = {}
        for role in ("admin", "member", "viewer"):
            members[role] = self.identities.create_user(display_name=role).id
            self.projects.add_member(browser(self.owner), self.project, members[role], role)
        callers = {
            "submitter": (self.token_member, True),
            "owner": (self.token(self.owner), True),
            "admin": (self.token(members["admin"]), True),
            "another member": (self.token(members["member"]), False),
            "viewer": (self.token(members["viewer"]), False),
            # The session's scope counts too, whatever the role.
            "submitter without jobs:run": (self.token(self.member, scope="projects:read"), False),
            "owner without jobs:run": (self.token(self.owner, scope="projects:read"), False),
        }
        denied = "SELECT count(*) AS n FROM security_audit_events WHERE outcome = 'denied'"
        [before] = self.sql(denied)
        for who, (token, names) in callers.items():
            with self.subTest(who):
                self.assertNotice(self.get(execution_id, token), names)
        # Left out of an answer the caller may see: not a refusal, as for error text.
        self.assertEqual(self.sql(denied), [before])

    def test_the_names_are_never_read_for_who_may_not_see_them(self):
        # Without the second barrier, which clears them (`withhold_output`).
        execution_id = self.checked()
        with mock.patch("nest.controller.withhold_output", side_effect=lambda status: status):
            self.assertNotice(
                self.get(execution_id, self.token(self.owner, scope="projects:read")), False
            )

    def test_a_platform_admin_outside_the_project_finds_nothing(self):
        execution_id = self.checked()
        admin = self.identities.create_user(display_name="operator").id
        self.identities.grant_platform_role(admin, "platform_admin", **OPS)
        refused = self.refused(lambda: self.get(execution_id, self.token(admin)))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        self.assertNotIn("canary", str(refused.details()) + str(refused.trailing_metadata()))
        # The platform role adds nothing to a Project role that may not read the output.
        self.projects.add_member(browser(self.owner), self.project, admin, "viewer")
        self.assertNotice(self.get(execution_id, self.token(admin)), False)

    def test_a_right_that_was_taken_away_counts_at_once(self):
        execution_id = self.checked()
        self.assertNotice(self.get(execution_id), True)
        self.projects.change_role(browser(self.owner), self.project, self.member, "viewer")
        self.assertNotice(self.get(execution_id), False)

    def test_a_repeated_submission_answers_like_a_status_read(self):
        first = self.submit_detached(key="again")
        self.idle()
        self.refuse(first.execution_id)
        self.assertFalse(first.HasField("rebuild_notice"))
        self.store()
        self.assertNotice(self.submit_detached(key="again"), True)

    def test_listings_and_cancellations_have_no_notice(self):
        execution_id = self.checked()
        listed = self.stub.ListExecutions(
            execution_pb2.ListExecutionsRequest(), metadata=self.metadata()
        )
        self.assertEqual(len(listed.executions), 1)
        for answer in (listed.executions[0].status, self.cancel(execution_id).execution):
            self.assertFalse(answer.HasField("rebuild_notice"))
            self.assertNotIn("canary", str(answer))

    def test_no_notice_without_a_refusal_or_a_store(self):
        execution_id = self.submit_detached().execution_id
        self.idle()
        self.store()
        self.assertFalse(self.get(execution_id).HasField("rebuild_notice"))
        self.refuse(execution_id, None)  # The check gave no answer yet.
        self.assertFalse(self.get(execution_id).HasField("rebuild_notice"))
        other = self.checked()
        self.store(None)
        self.assertFalse(self.get(other).HasField("rebuild_notice"))

    def test_a_status_has_no_names_until_someone_decides(self):
        execution_id = self.checked()
        execution = self.registry.get(execution_id, project_id=self.project)
        [attempt] = self.registry.attempts(execution_id, project_id=self.project)
        assert execution is not None
        status = execution_status(execution, attempt, "recorded")
        self.assertFalse(status.HasField("rebuild_notice"))
        withhold_output(status)
        self.assertFalse(status.HasField("rebuild_notice"))
        # The second barrier, for a status that has names already.
        status.rebuild_notice.CopyFrom(
            execution_pb2.RebuildNotice(environment_id=ENV, packages=2, names=NAMES)
        )
        self.assertNotice(withhold_output(status), False)

    def test_names_reach_neither_the_log_nor_the_audit(self):
        with self.assertLogs("nest", "DEBUG") as logs:
            self.assertNotice(self.get(self.checked()), True)
        events = self.sql("SELECT to_jsonb(e)::text AS t FROM security_audit_events e")
        self.assertNotIn("canary", "\n".join(logs.output) + json.dumps(events))


class ServiceTests(_ServiceBase, _NoticeBase):
    def test_a_service_principal_sees_the_names_of_its_own_runs_only(self):
        mine, theirs = self.checked(self.svc), None
        self.assertNotice(self.get(mine, self.svc), True)
        theirs = self.checked()
        refused = self.refused(lambda: self.get(theirs, self.svc))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
