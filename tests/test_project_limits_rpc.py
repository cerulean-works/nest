"""Reading a Project's limits and live use from a session (`GetProjectLimits`, #233).

The Controller tests serve the real `ExecutionService` with session authentication
and `RegistryAdmission` against a real PostgreSQL and the `FakeHpc` login node, so
what the RPC reports is checked against what admission refuses. The SDK and CLI
tests use a small gRPC Controller and need no database.
"""

import json
import os
import tempfile
import uuid
from concurrent import futures
from dataclasses import replace
from unittest import mock

import grpc
import pytest
from test_admission_limits import LIMITS, _LimitsBase
from test_registry_admission import _Base, browser
from test_service_execution import OPS, _ServiceBase

import nest
from nest import cli
from nest.authz import LimitService
from nest.db.limits import MAX_WALLTIME_SECONDS
from nest.errors import UnsupportedFeatureError
from nest.proto import execution_pb2, execution_pb2_grpc


def entries(reply):
    return {
        (e.name, e.scope): (e.limit, e.source, e.in_use if e.HasField("in_use") else None)
        for e in reply.limits
    }


def totals(usage):
    return (usage.active_runs, usage.cpus, usage.gpus)


class _Reader(_Base):
    def read(self, token=None, project=None):
        return self.stub.GetProjectLimits(
            execution_pb2.GetProjectLimitsRequest(),
            timeout=30,
            metadata=self.metadata(token, project),
        )

    def sums(self):
        """The live reservations: how many, and their CPUs and GPUs."""
        [row] = self.sql(
            "SELECT count(*) AS n, COALESCE(sum(r.cpu), 0) AS cpu, COALESCE(sum(r.gpu), 0) AS gpu "
            "FROM execution_reservations r JOIN execution_attempts a ON a.id = r.attempt_id "
            "WHERE a.status IN ('submitting', 'submitted', 'running', 'unknown')"
        )
        return (row["n"], int(row["cpu"]), int(row["gpu"]))


class ProjectLimitsRpcTests(_Reader, _LimitsBase):
    def test_reports_the_enforced_limits_and_what_live_attempts_hold(self):
        self.hpc.hold_jobs("RUNNING")
        reply = self.read()
        self.assertEqual((reply.platform, reply.admission_policy), ("nano", "bounded"))
        self.assertEqual(totals(reply.usage), (0, 0, 0))
        self.assertEqual(
            entries(reply),
            {
                ("active_per_user", "caller"): (2, "deployment", 0),
                ("active_per_project", "project"): (3, "deployment", 0),
                ("cpu_per_project", "project"): (12, "deployment", 0),
                ("gpu_per_project", "project"): (3, "deployment", 0),
                ("cpu_per_request", "request"): (16, "deployment", None),
                ("gpu_per_request", "request"): (2, "deployment", None),
                ("walltime_seconds", "request"): (3600, "deployment", None),
            },
        )
        # active_per_platform counts other Projects' Runs, so it is never reported.
        self.assertNotIn("active_per_platform", {e.name for e in reply.limits})

        job = self.batch(gpu=2, cpu=3)
        self.batch(token=self.token_owner, gpu=1, cpu=1)
        reply = self.read()
        self.assertEqual(totals(reply.usage), self.sums())
        self.assertEqual(reply.platform_usage, reply.usage)
        found = entries(reply)
        self.assertEqual(found[("gpu_per_project", "project")], (3, "deployment", 3))
        self.assertEqual(found[("active_per_project", "project")], (3, "deployment", 2))
        # Only the caller's own Run counts against the per-User limit.
        self.assertEqual(found[("active_per_user", "caller")], (2, "deployment", 1))
        # What is reported full is what admission refuses.
        error = self.refused(lambda: self.batch(gpu=1))
        self.assertIn("limit_gpu_per_project", error.details())

        self.finish(job.job_id)
        self.stub.GetJobStatus(
            execution_pb2.JobStatusRequest(job_id=job.job_id),
            timeout=30,
            metadata=self.metadata(),
        )
        self.assertEqual(entries(self.read())[("gpu_per_project", "project")], (3, "deployment", 1))

    def test_project_values_and_platform_ceilings_apply_in_their_scopes(self):
        service = LimitService(self.db)
        service.set_project_limit(
            browser(self.owner), self.project, None, "gpu_per_project", 2, expected_version=0
        )
        self.sql(
            "INSERT INTO platform_limit_ceilings (platform_id, limit_name, value, "
            "updated_by_user_id) VALUES (%s, 'gpu_per_project', 1, %s) RETURNING 1",
            self.platform_id,
            self.owner,
        )
        found = entries(self.read())
        self.assertEqual(found[("gpu_per_project", "project")], (2, "project", 0))
        self.assertEqual(found[("gpu_per_project", "platform")], (1, "platform_ceiling", 0))

    def test_another_projects_runs_and_limits_stay_its_own(self):
        self.hpc.hold_jobs("RUNNING")
        self.batch(gpu=1, cpu=2)
        reply = self.read(token=self.token_outsider, project=self.other)
        self.assertEqual(totals(reply.usage), (0, 0, 0))
        self.assertNotIn("proj", str(reply).split())
        error = self.refused(lambda: self.read(token=self.token_outsider))
        self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)

    def test_a_viewer_with_a_read_only_session_may_read(self):
        viewer = self.identities.create_user(display_name="viewer").id
        self.projects.add_member(browser(self.owner), self.project, viewer, "viewer")
        self.assertEqual(
            self.read(token=self.token(viewer, scope="projects:read")).platform, "nano"
        )

    def test_a_project_is_required(self):
        error = self.refused(
            lambda: self.stub.GetProjectLimits(
                execution_pb2.GetProjectLimitsRequest(),
                timeout=30,
                metadata=[("authorization", f"Bearer {self.token_member}")],
            )
        )
        self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)

    def test_the_largest_walltime_bound_is_still_reported_and_enforced(self):
        longest = replace(LIMITS, walltime_seconds=MAX_WALLTIME_SECONDS)
        self.stub = self.serve(self.limited_admission(limits=longest))
        self.assertEqual(
            entries(self.read())[("walltime_seconds", "request")],
            (MAX_WALLTIME_SECONDS, "deployment", None),
        )
        for time, reason in (
            ("UNLIMITED", "limit_walltime_unbounded"),
            ("2000-00:00:00", "limit_walltime"),
        ):
            error = self.refused(lambda time=time: self.batch(time=time))
            self.assertIn(f"[{reason}]", error.details())

    def test_a_stored_walltime_ceiling_applies_where_slurm_decides_the_rest(self):
        self.stub = self.serve(self.limited_admission(limits=replace(LIMITS, policy="slurm")))
        self.sql(
            "INSERT INTO platform_limit_ceilings (platform_id, limit_name, value, "
            "updated_by_user_id) VALUES (%s, 'walltime_seconds', 60, %s) RETURNING 1",
            self.platform_id,
            self.owner,
        )
        self.assertEqual(
            entries(self.read()),
            {("walltime_seconds", "request"): (60, "platform_ceiling", None)},
        )
        error = self.refused(lambda: self.batch(time="00:02:00"))
        self.assertIn("[limit_walltime]", error.details())

    def test_a_deployment_left_to_slurm_reports_no_compute_quota(self):
        self.stub = self.serve(self.limited_admission(limits=replace(LIMITS, policy="slurm")))
        reply = self.read()
        self.assertEqual(reply.admission_policy, "slurm")
        self.assertEqual(entries(reply), {})
        self.assertEqual(totals(reply.usage), (0, 0, 0))


class ServiceProjectLimitsTests(_Reader, _ServiceBase):
    def test_a_service_principal_reads_the_projects_totals_and_its_own_count(self):
        self.hpc.hold_jobs("RUNNING")
        self.submit_detached()
        self.idle()
        reply = self.read(token=self.svc)
        self.assertEqual(totals(reply.usage), self.sums())
        self.assertEqual(entries(reply)[("active_per_user", "caller")], (1, "deployment", 0))
        self.submit_ci()
        self.idle()
        reply = self.read(token=self.svc)
        self.assertEqual(totals(reply.usage), self.sums())
        self.assertEqual(entries(reply)[("active_per_user", "caller")], (1, "deployment", 1))

    def test_without_run_read_the_project_is_not_found(self):
        refused = self.refused(lambda: self.read(token=self.svc, project=self.other))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        self.principals.revoke_grant(self.grant.id, **OPS)
        self.principals.grant(
            self.principal.id, self.project, ["run.submit"], platform_id=self.platform_id, **OPS
        )
        refused = self.refused(lambda: self.read(token=self.svc))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)


REPLY = execution_pb2.GetProjectLimitsResponse(
    platform="nano4",
    admission_policy="bounded",
    limits=[
        execution_pb2.ProjectLimit(
            name="gpu_per_project", limit=8, scope="project", source="project", in_use=8
        ),
        execution_pb2.ProjectLimit(
            name="gpu_per_project", limit=6, scope="platform", source="platform_ceiling", in_use=2
        ),
        execution_pb2.ProjectLimit(
            name="gpu_per_request", limit=4, scope="request", source="deployment"
        ),
    ],
    usage=execution_pb2.ResourceUsage(active_runs=2, cpus=16, gpus=8),
    platform_usage=execution_pb2.ResourceUsage(active_runs=1, cpus=4, gpus=2),
)


class _Controller(execution_pb2_grpc.ExecutionServiceServicer):
    def __init__(self):
        self.asked = []

    def GetProjectLimits(self, request, context):
        self.asked.append(dict(context.invocation_metadata())["x-nest-project-id"])
        return REPLY


def _serve(servicer):
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    execution_pb2_grpc.add_ExecutionServiceServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    environ = {k: v for k, v in os.environ.items() if not k.startswith("NEST_")}
    with tempfile.TemporaryDirectory() as home:
        environ.update(
            HOME=home,
            XDG_CONFIG_HOME=home,
            NEST_CONTROLLER_ADDRESS=f"127.0.0.1:{port}",
            NEST_PROJECT_ID=str(uuid.uuid4()),
        )
        with mock.patch.dict(os.environ, environ, clear=True):
            yield servicer
    server.stop(None)


@pytest.fixture
def controller():
    yield from _serve(_Controller())


@pytest.fixture
def older_controller():
    yield from _serve(execution_pb2_grpc.ExecutionServiceServicer())


def test_the_sdk_reports_what_is_left(controller):
    view = nest.project_limits()
    assert controller.asked == [os.environ["NEST_PROJECT_ID"]]
    assert view.platform == "nano4"
    assert view.usage == nest.usage.ResourceUsage(active_runs=2, cpus=16, gpus=8)
    # The tighter of the Project-wide and the Platform bound.
    assert view.remaining("gpu_per_project") == 0
    assert view.remaining("gpu_per_request") == 4
    assert view.remaining("cpu_per_project") is None
    other = str(uuid.uuid4())
    nest.project_limits(project_id=other)
    assert controller.asked[-1] == other


def test_the_cli_prints_them(controller, capsys):
    assert cli.main(["limits"]) == 0
    out = capsys.readouterr().out
    assert "nano4: the Project's live Runs hold 8 GPUs and 16 CPUs in 2 active Runs" in out
    assert "8 of 8 in use, 0 left  [project]" in out
    assert "GPUs on this Platform" in out
    assert "at most 4  [deployment]" in out
    assert cli.main(["limits", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["usage"] == {"active_runs": 2, "cpus": 16, "gpus": 8}
    assert payload["limits"][2] == {
        "name": "gpu_per_request",
        "limit": 4,
        "scope": "request",
        "source": "deployment",
        "in_use": None,
    }


def test_an_older_controller_is_named_as_such(older_controller, capsys):
    with pytest.raises(UnsupportedFeatureError):
        nest.project_limits()
    assert cli.main(["limits"]) == 1
    assert "predates GetProjectLimits" in capsys.readouterr().err
