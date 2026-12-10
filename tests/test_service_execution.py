"""Authorized headless CI-to-Slurm execution by a service principal (D10).

A service session comes from the real B09 exchange of a token minted by
`fake_github_oidc.FakeGitHubOIDC` (nothing contacts GitHub). Executions run through a
real Controller with registry admission against the `FakeHpc` login node, whose
shims record every SSH and Slurm command, on the disposable PostgreSQL named by
`NEST_TEST_DATABASE_URL`. No real Slurm job runs.
"""

import threading
import time
import uuid
from typing import Any
from unittest import mock

import cloudpickle
import grpc
import psycopg
from fake_github_oidc import (
    AUDIENCE,
    OWNER_ID,
    REF,
    REPOSITORY,
    REPOSITORY_ID,
    WORKFLOW,
    FakeGitHubOIDC,
)
from test_detached import _Limited

from nest.auth import WorkloadExchange, WorkloadTokenVerifier
from nest.authz import HPC_AUTHORITY_REASON, AllowedProjects, ExecutionAccess
from nest.client import ControllerFeatures, required_features
from nest.config import AdmissionLimits, LoginNode, PlatformProfile, WorkloadIdentityConfig
from nest.db import ServicePrincipalStore
from nest.db import executions as executions_module
from nest.errors import ERROR_KIND_METADATA
from nest.proto import execution_pb2

OPS: dict[str, Any] = {"operator": "ops-ci", "reason": "D10 service execution tests"}
RUN = ["platform.read", "run.read", "run.submit", "run.cancel"]


class _ServiceBase(_Limited):
    """Project `alpha` on Platform `nano` (Mode A, mapped account `proj`), with a
    service principal `nest-ci` that holds every `run.*` capability there."""

    limits = AdmissionLimits(active_per_user=1, environment_builds=2)

    def setUp(self):
        self.issuer = FakeGitHubOIDC()
        self.addCleanup(self.issuer.close)
        super().setUp()
        self.principals = ServicePrincipalStore(self.db)
        self.principal = self.principals.create_principal(
            "nest-ci", max_active_sessions=20, max_exchanges_per_hour=200, **OPS
        )
        self.policy = self.principals.add_trust_policy(
            self.principal.id,
            audience=AUDIENCE,
            repository=REPOSITORY,
            repository_id=REPOSITORY_ID,
            repository_owner_id=OWNER_ID,
            refs=[REF],
            workflows=[WORKFLOW],
            **OPS,
        )
        self.grant = self.principals.grant(
            self.principal.id, self.project, RUN, platform_id=self.platform_id, **OPS
        )
        issued = self.issue()
        self.svc, self.svc_session = issued.token, issued.session.id

    def serve(self, admission, backend=None):
        # The Controller accepts service sessions only with the exchange enabled,
        # and honours run.* grants only with the operator's opt-in.
        self.access = ExecutionAccess(
            self.db,
            AllowedProjects([str(self.project), str(self.other)]),
            provider_id="nano",
            platform_id=self.platform_id,
            audit=self.audit,
            workload=True,
            service_execution=True,
        )
        return super().serve(admission, backend)

    def issue(self, ttl: float = 600.0):
        verifier = WorkloadTokenVerifier(AUDIENCE, jwks_url=self.issuer.jwks_url, timeout=5)
        exchange = WorkloadExchange(
            WorkloadIdentityConfig(AUDIENCE, ttl), self.db, verifier=verifier, audit=self.audit
        )
        return exchange.exchange(self.issuer.mint(), str(self.principal.id))

    def run_ci(self, func=lambda: 42, token=None, project=None, **extra):
        return self.execute(func, token=token or self.svc, project=project, **extra)

    def submit_ci(self, key=None, token=None, **extra):
        """`SubmitExecution` as the service principal (not `SubmitJob`, as in `_Base`)."""
        return self.submit_detached(key, token=token or self.svc, **extra)

    def kind(self, error: grpc.Call) -> str | None:
        return dict(error.trailing_metadata() or ()).get(ERROR_KIND_METADATA)

    def audit_rows(self, event: str):
        return self.sql(
            "SELECT outcome, reason, actor_user_id, session_id, project_id, details "
            "FROM security_audit_events WHERE event = %s ORDER BY id",
            event,
        )

    def audit_text(self) -> str:
        return "\n".join(
            r["t"] for r in self.sql("SELECT to_jsonb(e)::text AS t FROM security_audit_events e")
        )

    def assert_service_actor(self, row):
        self.assertIsNone(row["actor_user_id"])
        self.assertEqual(row["session_id"], self.svc_session)
        self.assertEqual(row["details"]["principal_type"], "service")
        self.assertEqual(row["details"]["service_principal_id"], str(self.principal.id))


class ServiceSubmissionTests(_ServiceBase):
    def test_execute_runs_in_mode_a_with_the_projects_mapped_account(self):
        self.assertEqual(self.run_ci(), 42)
        self.assertEqual(len(self.sbatch_calls()), 1)
        [execution] = self.sql("SELECT * FROM executions")
        self.assertIsNone(execution["owner_user_id"])
        self.assertEqual(execution["owner_service_principal_id"], self.principal.id)
        [attempt] = self.attempts()
        self.assertEqual(
            (
                attempt["execution_authority"],
                attempt["hpc_binding_id"],
                attempt["transport_mode"],
                attempt["unix_user"],
                attempt["slurm_account"],
                attempt["slurm_account_origin"],
            ),
            ("controller_owned", None, "A", "nestop", "proj", "project_default"),
        )
        [submit] = [r for r in self.audit_rows("run.submit") if r["outcome"] == "succeeded"]
        self.assert_service_actor(submit)
        self.assertEqual(submit["project_id"], self.project)
        [admit] = self.audit_rows("execution.admit")
        self.assertEqual(admit["outcome"], "succeeded")
        self.assert_service_actor(admit)
        self.assertNotIn(self.svc, self.audit_text())

    def test_submit_read_result_and_cancel_its_own_execution(self):
        self.hpc.hold_jobs("RUNNING")
        status = self.submit_ci()
        self.idle()
        self.assertEqual(self.get(status.execution_id, token=self.svc).state, "RUNNING")
        cancelled = self.cancel(status.execution_id, token=self.svc)
        self.assertEqual((cancelled.outcome, cancelled.signalled), ("CANCEL_REQUESTED", True))
        [attempt] = self.attempts()
        self.assertIsNone(attempt["cancel_requested_by"])
        self.assertEqual(attempt["cancel_requested_by_service_principal_id"], self.principal.id)
        done = self.get(status.execution_id, token=self.svc)
        self.assertEqual(done.state, "CANCELLED")
        [cancel] = [r for r in self.audit_rows("execution.cancel") if r["outcome"] == "succeeded"]
        self.assert_service_actor(cancel)
        # Allowed reads are not audited (as for Users); a refused one is, as the principal.
        self.refused(lambda: self.get(uuid.uuid4().hex, token=self.svc))
        [denied] = [r for r in self.audit_rows("run.read") if r["outcome"] == "denied"]
        self.assert_service_actor(denied)

    def test_a_finished_result_is_returned_to_the_principal(self):
        status = self.submit_ci()
        self.idle()
        # A status read observes the finished job, as for a member.
        self.assertEqual(self.get(status.execution_id, token=self.svc).state, "SUCCEEDED")
        result = self.result(status.execution_id, token=self.svc)
        self.assertEqual(cloudpickle.loads(result.result), 42)

    def test_the_same_key_answers_the_same_execution_for_that_principal_only(self):
        first = self.submit_ci(key="ci-run-1")
        self.idle()
        again = self.submit_ci(key="ci-run-1")
        self.assertEqual(again.execution_id, first.execution_id)
        self.assertEqual(len(self.sbatch_calls()), 1)
        # The same key from a User is a different execution (different owner).
        member = self.submit_detached("ci-run-1")
        self.idle()
        self.assertNotEqual(member.execution_id, first.execution_id)

    def test_the_sdk_sends_a_walltime_after_probing_capabilities(self):
        """The SDK asks GetCapabilities before any call with `time` (as `nest.client`
        and detached submission do); a service session gets the answer, so a CI
        Execution with a walltime runs, blocking and detached, in Mode A."""
        metadata = self.metadata(self.svc)
        for rpc in ("Execute", "SubmitExecution"):
            with self.subTest(rpc):
                request = execution_pb2.ExecuteRequest(
                    payload=cloudpickle.dumps((lambda: 42, (), {})), time="00:05:00"
                )
                features = required_features(request)
                self.assertEqual(features, ("walltime",))
                ControllerFeatures("controller").require(self.stub, features, metadata=metadata)
                if rpc == "Execute":
                    reply = self.stub.Execute(request, timeout=60, metadata=metadata)
                    self.assertEqual(cloudpickle.loads(reply.result), 42)
                else:
                    self.stub.SubmitExecution(
                        request,
                        timeout=30,
                        metadata=[*metadata, ("x-nest-idempotency-key", "ci-walltime")],
                    )
                    self.idle()
        self.assertEqual(len(self.attempts()), 2)
        self.assertEqual(
            self.sql(
                "SELECT count(*) AS n FROM security_audit_events WHERE reason = %s",
                HPC_AUTHORITY_REASON,
            ),
            [{"n": 0}],
        )

    def test_eligible_projects_are_only_the_granted_ones(self):
        response = self.stub.ListEligibleProjects(
            execution_pb2.ListEligibleProjectsRequest(),
            timeout=30,
            metadata=self.metadata(self.svc),
        )
        self.assertTrue(response.projects_required)
        self.assertEqual(
            [(p.id, p.role) for p in response.projects], [(str(self.project), "service")]
        )
        self.principals.revoke_grant(self.grant.id, **OPS)
        response = self.stub.ListEligibleProjects(
            execution_pb2.ListEligibleProjectsRequest(),
            timeout=30,
            metadata=self.metadata(self.svc),
        )
        self.assertEqual(list(response.projects), [])

    def test_limits_count_per_principal_apart_from_users(self):
        self.hpc.hold_jobs("RUNNING")
        self.submit_ci()
        self.idle()
        refused = self.refused(self.submit_ci)
        self.assertEqual(refused.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)
        self.assertIn("active_per_user", refused.details())
        # A member's own counter is untouched by the principal's Run.
        self.submit_detached()
        self.idle()
        owners = self.sql(
            "SELECT owner_user_id, owner_service_principal_id FROM execution_reservations "
            "ORDER BY attempt_id"
        )
        self.assertEqual(
            [(r["owner_user_id"], r["owner_service_principal_id"]) for r in owners],
            [(None, self.principal.id), (self.member, None)],
        )


class ServiceRefusalTests(_ServiceBase):
    def refused_submit(self, **kwargs) -> grpc.Call:
        error = self.refused(lambda: self.run_ci(**kwargs))
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        return error

    def test_no_grant(self):
        self.principals.revoke_grant(self.grant.id, **OPS)
        self.assertEqual(self.refused_submit().code(), grpc.StatusCode.NOT_FOUND)

    def test_a_grant_without_run_submit(self):
        self.principals.revoke_grant(self.grant.id, **OPS)
        self.principals.grant(
            self.principal.id,
            self.project,
            ["platform.read", "run.read", "run.cancel"],
            platform_id=self.platform_id,
            **OPS,
        )
        self.assertEqual(self.refused_submit().code(), grpc.StatusCode.NOT_FOUND)

    def test_wrong_project_and_forged_project_ids(self):
        for project in (self.other, uuid.uuid4()):
            with self.subTest(project=project):
                error = self.refused_submit(project=project)
                self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)
        bad = self.refused(lambda: self.run_ci(project="not-a-uuid"))
        self.assertIn(bad.code(), (grpc.StatusCode.INVALID_ARGUMENT, grpc.StatusCode.NOT_FOUND))

    def test_wrong_platform(self):
        # A grant for another Platform gives nothing on this one.
        other = PlatformProfile("other-hpc", "A", (LoginNode("login.other"),), "acct")
        other_id = self.platforms.sync_environment({"nano": self.profile, "other-hpc": other})[
            "other-hpc"
        ]
        self.platforms.grant_project(other_id, self.project, **OPS)
        self.principals.revoke_grant(self.grant.id, **OPS)
        self.principals.grant(self.principal.id, self.project, RUN, platform_id=other_id, **OPS)
        self.assertEqual(self.refused_submit().code(), grpc.StatusCode.NOT_FOUND)
        # Naming another Platform in the call never moves the Run there.
        self.principals.grant(
            self.principal.id, self.project, RUN, platform_id=self.platform_id, **OPS
        )
        error = self.refused_submit(x_nest_platform="other-hpc")
        self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)

    def test_platform_withdrawn_from_the_project(self):
        self.platforms.revoke_project(self.platform_id, self.project, **OPS)
        self.assertEqual(self.refused_submit().code(), grpc.StatusCode.NOT_FOUND)

    def test_expired_token(self):
        issued = self.issue(ttl=1)
        time.sleep(1.5)
        error = self.refused_submit(token=issued.token)
        self.assertEqual(error.code(), grpc.StatusCode.UNAUTHENTICATED)

    def test_deactivated_principal_and_revoked_session(self):
        spare = self.issue()
        self.principals.revoke_session(spare.session.id, reason="logout")
        error = self.refused_submit(token=spare.token)
        self.assertEqual(error.code(), grpc.StatusCode.UNAUTHENTICATED)
        self.principals.revoke_principal(self.principal.id, **OPS)
        self.assertEqual(self.refused_submit().code(), grpc.StatusCode.UNAUTHENTICATED)

    def test_user_owned_authority_is_refused_never_downgraded(self):
        error = self.refused_submit(x_nest_execution_authority="user_owned")
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("authority_not_permitted", error.details())

    def test_submit_job_and_raw_job_rpcs_stay_refused(self):
        calls = {
            "SubmitJob": lambda: self.stub.SubmitJob(
                execution_pb2.SubmitJobRequest(script="#!/bin/bash\ntrue\n"),
                timeout=30,
                metadata=self.metadata(self.svc),
            ),
            "GetJobStatus": lambda: self.stub.GetJobStatus(
                execution_pb2.JobStatusRequest(job_id=1),
                timeout=30,
                metadata=self.metadata(self.svc),
            ),
            "CancelJob": lambda: self.stub.CancelJob(
                execution_pb2.CancelJobRequest(job_id=1),
                timeout=30,
                metadata=self.metadata(self.svc),
            ),
        }
        for rpc, call in calls.items():
            with self.subTest(rpc):
                error = self.refused(call)
                self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
                self.assertEqual(self.kind(error), "noninteractive_auth_unavailable")
        self.assert_nothing_sent()

    def test_revoked_between_authorization_and_the_attempt(self):
        original = executions_module._check_submitter

        def revoke_first(*args, **kwargs):
            self.principals.revoke_grant(self.grant.id, **OPS)
            return original(*args, **kwargs)

        with mock.patch.object(executions_module, "_check_submitter", revoke_first):
            error = self.refused(lambda: self.run_ci())
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("submitter_not_authorized", error.details())
        self.assertEqual(self.attempts(), [])
        self.assert_nothing_sent()

    def test_concurrent_revocation_waits_for_the_admitted_attempt(self):
        checked, release = threading.Event(), threading.Event()
        original = executions_module._check_submitter

        def paused(*args, **kwargs):
            original(*args, **kwargs)
            checked.set()  # its locks are held until the attempt commits
            release.wait(30)

        results: list[object] = []
        with mock.patch.object(executions_module, "_check_submitter", paused):
            submitter = threading.Thread(target=lambda: results.append(self.submit_ci()))
            submitter.start()
            self.assertTrue(checked.wait(30))
            revoker = threading.Thread(
                target=lambda: self.principals.revoke_grant(self.grant.id, **OPS)
            )
            revoker.start()
            revoker.join(1.0)
            self.assertTrue(revoker.is_alive(), "the revocation must wait for the attempt")
            release.set()
            submitter.join(30)
            revoker.join(30)
        self.assertEqual(len(results), 1)
        self.idle()
        before = len(self.attempts())
        error = self.refused(lambda: self.submit_ci())
        self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)
        self.assertEqual(len(self.attempts()), before)

    def test_the_database_refuses_an_ungranted_service_attempt(self):
        # Even with the Python recheck skipped, the schema refuses the attempt.
        def skipped(*args, **kwargs):
            self.principals.revoke_grant(self.grant.id, **OPS)

        with mock.patch.object(executions_module, "_check_submitter", skipped):
            error = self.refused(lambda: self.run_ci())
        self.assertNotEqual(error.code(), grpc.StatusCode.OK)
        self.assertEqual(self.attempts(), [])
        self.assert_nothing_sent()

    def test_an_execution_has_exactly_one_owner(self):
        for user, principal in ((self.member, self.principal.id), (None, None)):
            with self.subTest(user=user, principal=principal):
                with self.assertRaises(psycopg.errors.CheckViolation) as caught:
                    self.sql(
                        "INSERT INTO executions (execution_id, project_id, owner_user_id, "
                        "owner_service_principal_id, kind, request_digest, requested_options) "
                        "VALUES (%s, %s, %s, %s, 'execution', sha256('x'), '{}')",
                        uuid.uuid4().hex,
                        self.project,
                        user,
                        principal,
                    )
                self.assertEqual(caught.exception.diag.constraint_name, "executions_one_owner")


class ServiceReadTests(_ServiceBase):
    def test_reads_and_cancels_are_scoped_to_its_own_executions(self):
        self.hpc.hold_jobs("RUNNING")
        mine = self.submit_ci()
        theirs = self.submit_detached()
        self.idle()
        # A User's execution is invisible to the principal.
        for call in (self.get, self.result, self.cancel):
            with self.subTest(rpc=call.__name__):
                error = self.refused(lambda call=call: call(theirs.execution_id, token=self.svc))
                self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)
        # Without run.read and run.cancel, its own execution is refused too.
        self.principals.revoke_grant(self.grant.id, **OPS)
        self.principals.grant(
            self.principal.id, self.project, ["run.submit"], platform_id=self.platform_id, **OPS
        )
        for call in (self.get, self.result, self.cancel):
            with self.subTest(rpc=call.__name__, grant="run.submit only"):
                error = self.refused(lambda call=call: call(mine.execution_id, token=self.svc))
                self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)
        self.assertEqual(self.hpc.calls("scancel"), [])

    def log(self, execution_id, token=None):
        return self.stub.GetExecutionLog(
            execution_pb2.ExecutionLogRequest(execution_id=execution_id),
            timeout=30,
            metadata=self.metadata(token or self.svc),
        )

    def log_reads(self, outcome: str):
        return [r for r in self.audit_rows("run.read") if r["outcome"] == outcome]

    def test_it_reads_its_own_executions_log_and_each_read_is_audited(self):
        def say():
            print("ci-log-line", flush=True)
            return 42

        status = self.submit_ci(func=say)
        self.idle()
        answer = self.log(status.execution_id)
        self.assertTrue(answer.exists)
        self.assertIn(b"ci-log-line", answer.data)
        # Recorded as the principal, like a User's log read (`read: output`).
        [read] = self.log_reads("succeeded")
        self.assert_service_actor(read)
        self.assertEqual(read["project_id"], self.project)
        self.assertEqual(read["details"]["read"], "output")
        self.assertNotIn(self.svc, self.audit_text())
        # The whole worker log is for Platform administrators, which it never is.
        error = self.refused(
            lambda: self.stub.GetExecutionLog(
                execution_pb2.ExecutionLogRequest(
                    execution_id=status.execution_id, stream="worker"
                ),
                timeout=30,
                metadata=self.metadata(self.svc),
            )
        )
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("platform_admin_required", error.details())
        self.assertEqual(len(self.log_reads("succeeded")), 1)

    def test_a_log_it_may_not_read_is_not_found_and_audited(self):
        mine = self.submit_ci()
        theirs = self.submit_detached()
        self.idle()
        # A User's execution: refused as not found, recorded as the principal.
        error = self.refused(lambda: self.log(theirs.execution_id))
        self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)
        # Its own, without run.read: refused too.
        self.principals.revoke_grant(self.grant.id, **OPS)
        self.principals.grant(
            self.principal.id, self.project, ["run.submit"], platform_id=self.platform_id, **OPS
        )
        error = self.refused(lambda: self.log(mine.execution_id))
        self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)
        denied = self.log_reads("denied")
        self.assertEqual(len(denied), 2)
        for row in denied:
            self.assert_service_actor(row)
        self.assertEqual(denied[0]["reason"], "not_owner")
        self.assertEqual(self.log_reads("succeeded"), [])
        self.assertNotIn(self.svc, self.audit_text())

    def test_without_the_opt_in_its_log_reads_refuse(self):
        status = self.submit_ci()
        self.idle()
        self.access.service_execution = False
        error = self.refused(lambda: self.log(status.execution_id))
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(self.kind(error), HPC_AUTHORITY_REASON)
        self.assertEqual(self.log_reads("succeeded"), [])

    def test_reading_never_falls_back_to_another_principal(self):
        mine = self.submit_ci()
        self.idle()
        other = self.principals.create_principal("other-ci", **OPS)
        self.principals.add_trust_policy(
            other.id,
            audience=AUDIENCE,
            repository=REPOSITORY,
            repository_id=REPOSITORY_ID,
            repository_owner_id=OWNER_ID,
            refs=[REF],
            workflows=[WORKFLOW],
            **OPS,
        )
        self.principals.grant(other.id, self.project, RUN, platform_id=self.platform_id, **OPS)
        verifier = WorkloadTokenVerifier(AUDIENCE, jwks_url=self.issuer.jwks_url, timeout=5)
        token = (
            WorkloadExchange(
                WorkloadIdentityConfig(AUDIENCE, 600.0),
                self.db,
                verifier=verifier,
                audit=self.audit,
            )
            .exchange(self.issuer.mint(), str(other.id))
            .token
        )
        error = self.refused(lambda: self.get(mine.execution_id, token=token))
        self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)

    def test_a_project_owner_may_read_but_never_cancel_a_ci_run(self):
        self.hpc.hold_jobs("RUNNING")
        status = self.submit_ci()
        self.idle()
        owner = self.token(self.owner)
        self.assertEqual(self.get(status.execution_id, token=owner).state, "RUNNING")
        error = self.refused(lambda: self.cancel(status.execution_id, token=owner))
        self.assertIn(error.code(), (grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.NOT_FOUND))
        # A member who did not submit it sees nothing.
        error = self.refused(lambda: self.cancel(status.execution_id, token=self.token_member))
        self.assertIn(error.code(), (grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.NOT_FOUND))
        self.assertEqual(self.hpc.calls("scancel"), [])
