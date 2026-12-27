"""Who sees which packages keep a working environment from being built again (#435).

Real gRPC calls against PostgreSQL and `FakeHpc`. For status reads, the result of the
background check is written by hand. For whole calls the check runs, with a stand-in for
the wheel selection; `test_environment_checks.py` tests the check itself.
"""

import contextlib
import dataclasses
import json
import shutil
import threading
import time
from unittest import mock

import grpc
from test_console_executions import _ConsoleExecutionsBase
from test_detached import _DetachedBase
from test_package_runs import _StoreBase
from test_registry_admission import browser
from test_service_execution import OPS, _ServiceBase

from nest.admission import RegistryAdmission
from nest.authz import ExecutionAccess
from nest.backends.slurm import SlurmBackend
from nest.db.connection import DatabaseError
from nest.db.packages import PackageRegistry
from nest.detached import execution_status, withhold_output
from nest.environment_checks import EnvironmentChecks
from nest.package_runs import PackageRuns
from nest.package_status import read_notice
from nest.proto import execution_pb2
from nest.wheel_selection import Refusal, UnsupportedPackagesError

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


class ConsoleTests(_ConsoleExecutionsBase, _NoticeBase):
    def test_the_console_answers_as_the_status_read_does(self):
        execution_id = self.checked()
        notice = {"environment_id": ENV, "packages": 2}
        for user, names in (
            (self.owner, NAMES),
            (self.admin, NAMES),
            (self.member, NAMES),
            (self.viewer, None),
        ):
            with self.subTest(names=names):
                answer = self.ok("GET", self.path(execution_id), user)
                [attempt] = answer["attempts"]
                self.assertEqual(attempt["rebuild_notice"], {**notice, "names": names})
                self.assertEqual(answer["permissions"]["read_output"], names is not None)
                self.assertEqual("canary" in json.dumps(answer), names is not None)
                self.assertNotIn("canary", json.dumps(self.ok("GET", self.path(), user)))
        self.projects.change_role(browser(self.owner), self.project, self.member, "viewer")
        answer = self.ok("GET", self.path(execution_id), self.member)
        self.assertEqual(answer["attempts"][0]["rebuild_notice"], {**notice, "names": None})

    def test_a_platform_without_a_store_reads_nothing(self):
        execution_id = self.checked()
        self.store(None)
        with mock.patch.object(PackageRegistry, "__init__", side_effect=AssertionError):
            answer = self.ok("GET", self.path(execution_id), self.owner)
            [row] = self.ok("GET", self.path(), self.owner)["executions"]
        self.assertIsNone(answer["attempts"][0]["rebuild_notice"])
        self.assertIsNone(row["package_download"])


class ServiceTests(_ServiceBase, _NoticeBase):
    def test_a_service_principal_sees_the_names_of_its_own_runs_only(self):
        mine, theirs = self.checked(self.svc), None
        self.assertNotice(self.get(mine, self.svc), True)
        theirs = self.checked()
        refused = self.refused(lambda: self.get(theirs, self.svc))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)


class CallTests(_StoreBase):
    """Whole calls on a Platform with a wheel store, and the check that they lead to."""

    __test__ = True

    def setUp(self):
        super().setUp()
        self.background.answer = UnsupportedPackagesError(REFUSALS)

    def known(self) -> str:
        """An environment that is ready and was found not to be rebuildable. Its ID."""
        self.assertEqual(self.value(self.blocking()), 42)
        self.assertEqual(self.value(self.blocking()), 42)
        found = "SELECT environment_id FROM environment_selections WHERE result = 'refused'"
        [row] = self.until(lambda: self.sql(found))
        return row["environment_id"]

    def links(self) -> int:
        return len(self.sql("SELECT 1 FROM attempt_environment_selections"))

    def assertNames(self, call, names, environment_id) -> None:
        self.assertEqual(self.value(call), 42)
        self.assertEqual(
            read_notice(call.trailing_metadata()),
            execution_pb2.RebuildNotice(environment_id=environment_id, packages=2, names=names),
        )
        self.assertEqual("canary" in str(call.trailing_metadata()), bool(names))

    @contextlib.contextmanager
    def running(self):
        """A blocking call whose job waits, linked to its environment's result. The job
        runs at the end."""
        before = self.links()
        self.hpc.hold_jobs("PENDING")
        call = self.blocking()
        self.until(lambda: self.links() > before)
        yield call
        (self.hpc.state / "hold-state").unlink()
        self.hpc.release_job(self.workers()[-1]["job_id"])

    def test_a_blocking_call_returns_the_notice_of_a_known_environment(self):
        environment_id = self.known()
        self.assertNames(self.blocking(), NAMES, environment_id)
        # The check ran once, and never as a selection that a run waits for.
        self.assertEqual([c[2:] for c in self.background.calls], [("x86_64", "background")])
        self.assertEqual(len(self.selector.calls), 1)
        self.free()

    def test_a_detached_run_shows_it_too(self):
        environment_id = self.known()
        execution_id = self.detached()
        self.ended(execution_id)
        self.until(lambda: self.links() == 2)
        notice = self.get(execution_id).rebuild_notice
        self.assertEqual((notice.environment_id, list(notice.names)), (environment_id, NAMES))

    def test_a_run_of_another_project_learns_nothing_about_who_was_first(self):
        environment_id = self.known()
        first = self.attempts()[0]["execution_id"]
        call = self.blocking(token=self.token_outsider, project=self.other)
        self.assertNames(call, NAMES, environment_id)
        [mine] = {a["execution_id"] for a in self.attempts()} - {
            r["execution_id"]
            for r in self.sql(
                "SELECT execution_id FROM executions WHERE project_id = %s", self.project
            )
        }
        console, who, project = self.console(self.token_outsider, self.other)
        detail = console.detail(who, project, mine)
        self.assertIn("canary", str(detail))
        for answer in (call.trailing_metadata(), detail):
            for secret in (first, self.project, self.member, self.store_path):
                self.assertNotIn(str(secret), str(answer))

    def test_an_environment_without_a_refusal_has_no_notice(self):
        self.background.answer = ()
        self.value(self.blocking())
        self.value(self.blocking())
        self.until(lambda: self.sql("SELECT 1 FROM environment_selections WHERE result <> ''"))
        with mock.patch.object(ExecutionAccess, "reads_output", side_effect=AssertionError):
            call = self.blocking()
            self.assertEqual(self.value(call), 42)
        self.assertIsNone(read_notice(call.trailing_metadata()))

    def test_the_right_to_see_names_is_that_of_the_end_of_the_call(self):
        environment_id = self.known()
        with self.running() as call:
            self.projects.change_role(browser(self.owner), self.project, self.member, "viewer")
        self.assertNames(call, [], environment_id)

    def test_a_caller_removed_during_the_call_gets_the_result_and_the_number(self):
        environment_id = self.known()
        with self.running() as call:
            self.projects.remove_member(browser(self.owner), self.project, self.member)
        self.assertNames(call, [], environment_id)

    def test_a_session_without_the_scope_never_gets_that_far(self):
        # Names follow `jobs:run`, which the call itself needs.
        call = self.failure(self.blocking(token=self.token(self.member, scope="projects:read")))
        self.assertEqual(call.code(), grpc.StatusCode.PERMISSION_DENIED)

    def test_a_read_that_hangs_or_fails_costs_the_notice_and_not_the_result(self):
        self.known()
        hang = threading.Event()
        self.addCleanup(hang.set)

        def hangs(*args, **kwargs):
            hang.wait(60)
            raise DatabaseError("late")

        for owner, name, effect in (
            (PackageRegistry, "selections", hangs),
            (PackageRegistry, "selections", DatabaseError("away")),
            (ExecutionAccess, "reads_output", DatabaseError("away")),
        ):
            with self.subTest(name=name, effect=effect):
                with mock.patch.object(owner, name, side_effect=effect) as read:
                    with self.running() as call:
                        read.assert_not_called()
                    started = time.monotonic()
                    self.assertEqual(self.value(call), 42)
                    self.assertLess(time.monotonic() - started, 10)
                    read.assert_called()
                self.assertIsNone(read_notice(call.trailing_metadata()))
                self.assertEqual(self.attempts()[-1]["status"], "succeeded")

    def test_a_run_whose_environment_was_not_ready_is_not_offered(self):
        with mock.patch.object(EnvironmentChecks, "offer") as offer:
            # It builds, has none, or waits.
            self.value(self.blocking())
            self.value(self.blocking(self.request(environment=False)))
            with self.ready(None, True):
                self.value(self.blocking())
            # It looked ready, but for another architecture.
            with (
                mock.patch.object(PackageRuns, "_expected_architecture", return_value="aarch64"),
                mock.patch.object(
                    self.runs.preparations, "_ready", side_effect=lambda key, _: key.architecture
                ),
            ):
                self.value(self.blocking(self.request(b"version = 1\nrevision = 2\n")))
            offer.assert_not_called()

    def test_only_a_submitted_run_is_offered_and_once(self):
        self.value(self.blocking())
        with mock.patch.object(EnvironmentChecks, "offer") as offer:
            # Not again for a repeated call.
            self.value(self.blocking(x_nest_idempotency_key="one"))
            self.ended(self.detached(key="two"))
            self.failure(self.blocking(x_nest_idempotency_key="one"))
            self.stub.SubmitExecution(
                self.request(), metadata=self.metadata(x_nest_idempotency_key="two")
            )
            ids = [a["id"] for a in self.attempts()][-2:]
            self.assertEqual([c.args[0] for c in offer.call_args_list], ids)
            offer.reset_mock()
            # Not one that Slurm refused, or whose environment is gone.
            with mock.patch.object(SlurmBackend, "submit_payload", side_effect=ValueError("no")):
                self.failure(self.blocking())
                self.ended(self.detached(), "FAILED")
            with self.ready(True):
                shutil.rmtree(self.hpc.base / "environments")
                self.failure(self.blocking())
                self.ended(self.detached(), "FAILED")
            offer.assert_not_called()

    def test_a_run_that_could_not_be_recorded_is_not_offered(self):
        self.value(self.blocking())
        with (
            mock.patch.object(EnvironmentChecks, "offer") as offer,
            mock.patch.object(RegistryAdmission, "submitted", return_value=False),
        ):
            self.failure(self.blocking())
            self.detached()
            self.until(lambda: len(self.workers()) == 3)
            self.free_threads()
        offer.assert_not_called()

    def free_threads(self) -> None:
        self.until(lambda: self.runs._active == 0 and not self.runs._runs)
        self.idle()

    def test_a_run_cancelled_after_its_submission_is_still_checked(self):
        self.value(self.blocking())
        self.hpc.hold_jobs("PENDING")
        execution_id = self.detached()
        self.until(lambda: len(self.workers()) == 2)
        self.cancel(execution_id)
        self.until(
            lambda: self.sql("SELECT 1 FROM environment_selections WHERE result = 'refused'")
        )
        self.assertEqual(self.links(), 1)

    def test_a_check_that_hangs_delays_no_run_and_no_stop(self):
        hang, started = threading.Event(), threading.Event()
        self.addCleanup(hang.set)

        def hangs(*args, **kwargs):
            started.set()
            hang.wait(60)
            return ()

        self.value(self.blocking())
        with mock.patch.object(self.background, "select", side_effect=hangs):
            self.value(self.blocking())
            self.assertTrue(started.wait(10))
            call = self.blocking()
            self.assertEqual(self.value(call), 42)
            self.ended(self.detached())
            self.assertIsNone(read_notice(call.trailing_metadata()))
            self.free()
            before = time.monotonic()
            self.runs.close()
            self.assertFalse(self.runs.join(0.2))
            self.assertLess(time.monotonic() - before, 5)
            hang.set()
            self.assertTrue(self.runs.join(10))
