"""Registry-backed Controller submissions (C01 Part 2).

Every test serves the real gRPC `ExecutionService`, with session authentication and
`RegistryAdmission`, in process against a real PostgreSQL (`NEST_TEST_DATABASE_URL`,
see `postgres_fixture`) and the `FakeHpc` login node, whose `ssh` and `sbatch` shims
record every command. `ControllerProcessTests` start the real Controller process
with `NEST_EXECUTION_REGISTRY=required` instead.

The central assertion: an execution and its `submitting` attempt are committed,
as seen from another connection, before `sbatch` runs; and whenever admission or
the database fails, `sbatch` never runs at all.
"""

import dataclasses
import json
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
import unittest
import uuid
from concurrent import futures
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any, ClassVar, cast
from unittest import mock

import cloudpickle
import grpc
import psycopg
from admin_fixture import owned_project
from fake_hpc import FakeHpc
from postgres_fixture import PostgresTestCase, connect
from psycopg.rows import dict_row

from nest import interconnect
from nest.admission import (
    ControllerIdentitySource,
    RecoverySweeper,
    RegistryAdmission,
    SubmissionRequest,
    TrustedHPCIdentity,
)
from nest.audit import AuditLog
from nest.authz import AllowedProjects, ExecutionAccess, HPCIdentity, Principal, ProjectService
from nest.backends.slurm import SlurmBackend, SlurmConfig
from nest.config import (
    ConfigError,
    JobShapePolicy,
    LoginNode,
    PlatformProfile,
    load_controller_config,
    load_database_config,
)
from nest.controller import ExecutionService, build_admission
from nest.db import (
    Database,
    DatabaseError,
    ExecutionRegistry,
    ExecutionRegistryError,
    HPCPrincipal,
    IdentityStore,
    JobStore,
    PlatformStore,
    SessionStore,
    SlurmAccountStore,
    hash_token,
    sync_platforms,
)
from nest.db.cli import main as nest_db
from nest.outcome import SCRIPT_PROTOCOL
from nest.proto import execution_pb2, execution_pb2_grpc
from nest.submission_reconcile import SubmissionReconciler

OPS: dict[str, Any] = {"operator": "ops-test", "reason": "registry admission tests"}
PIN = "SHA256:abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"


def browser(user_id: uuid.UUID) -> Principal:
    return Principal(user_id, "browser")


class _Base(PostgresTestCase):
    """A served Mode A Platform `nano`, granted to Project `alpha` with account `proj`."""

    ssh_timeout = 60.0

    def setUp(self):
        super().setUp()
        self.url = self.migrated_database()
        self.db = self.open_database()
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        self.hpc = FakeHpc(root)
        settings = self.hpc.controller_settings()
        patcher = mock.patch.dict(
            os.environ, {k: v for k, v in settings.items() if k.startswith(("PATH", "FAKE_"))}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.identities = IdentityStore(self.db)
        self.sessions = SessionStore(self.db)
        self.audit = AuditLog(self.db)
        projects = ProjectService(self.db)
        self.projects = projects
        self.owner, self.member, self.outsider = (
            self.identities.create_user(display_name=n).id for n in ("owner", "member", "out")
        )
        self.project = owned_project(projects, self.owner, "alpha").id
        projects.add_member(browser(self.owner), self.project, self.member, "member")
        self.other = owned_project(projects, self.outsider, "beta").id

        self.profile = PlatformProfile(
            id="nano",
            ssh_mode="A",
            login_nodes=(LoginNode(FakeHpc.host),),
            account="legacy-acct",
            partition="dev",
            time="00:05:00",
            workdir=str(self.hpc.base),
            ssh_user="nestop",
        )
        sync_platforms(self.db, {"nano": self.profile}, "nano")
        self.platforms = PlatformStore(self.db)
        self.platform_id = self.platforms.sync_environment({"nano": self.profile})["nano"]
        for project in (self.project, self.other):
            self.platforms.grant_project(self.platform_id, project, **OPS)
        self.accounts = SlurmAccountStore(self.db)
        self.accounts.register_account(self.platform_id, "proj", **OPS)
        self.accounts.register_account(self.platform_id, "spare", **OPS)
        self.accounts.link_project(
            self.project, self.platform_id, "proj", modes=["A"], default=True, **OPS
        )
        self.accounts.link_project(self.project, self.platform_id, "spare", modes=["A"], **OPS)
        self.accounts.link_project(
            self.other, self.platform_id, "proj", modes=["A"], default=True, **OPS
        )

        self.backend = SlurmBackend(
            SlurmConfig(
                ssh_host=FakeHpc.host,
                account="legacy-acct",
                partition="dev",
                time="00:05:00",
                work_root=f"{self.hpc.base}/jobs",
                worker_workdir=str(self.hpc.base),
                ssh_user="nestop",
                allowed_hosts=(FakeHpc.host,),
                ssh_timeout=self.ssh_timeout,
                result_timeout=60,
                poll_interval=0.1,
            )
        )
        self.jobs = JobStore(self.db, "nano", platform_id=self.platform_id)
        self.access = ExecutionAccess(
            self.db,
            AllowedProjects([str(self.project), str(self.other)]),
            provider_id="nano",
            platform_id=self.platform_id,
            audit=self.audit,
        )
        self.admission = RegistryAdmission(
            self.db, self.backend, self.profile, self.platform_id, audit=self.audit
        )
        self.registry = ExecutionRegistry(self.db)
        self.stub = self.serve(self.admission)
        self.token_member = self.token(self.member)
        self.token_outsider = self.token(self.outsider)

    def open_database(self) -> Database:
        db = Database(
            load_database_config(
                {"NEST_DATABASE_URL": self.url, "NEST_DATABASE_POOL_MAX_SIZE": "8"}
            )
        )
        db.open()
        self.addCleanup(db.close)
        return db

    def serve(self, admission, backend=None):
        service = ExecutionService(
            backend or self.backend,
            executor="slurm",
            jobs=self.jobs,
            access=self.access,
            admission=admission,
        )
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=8))
        execution_pb2_grpc.add_ExecutionServiceServicer_to_server(service, server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        self.addCleanup(server.stop, None)
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        self.addCleanup(channel.close)
        self.channel = channel
        return execution_pb2_grpc.ExecutionServiceStub(channel)

    def token(self, user_id, scope="jobs:run"):
        session = self.identities.create_session(
            user_id,
            kind="cli",
            token_hash=hash_token(secrets.token_urlsafe()),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scope=scope,
        )
        access = secrets.token_urlsafe(32)
        self.sessions.issue_access_token(session.id, token_hash=hash_token(access), ttl_seconds=600)
        return access

    def metadata(self, token=None, project=None, **extra):
        metadata = [
            ("authorization", f"Bearer {token or self.token_member}"),
            ("x-nest-project-id", str(project or self.project)),
        ]
        metadata.extend((k.replace("_", "-"), v) for k, v in extra.items())
        return metadata

    def batch_dir(self) -> str:
        workdir = self.hpc.base.parent / "batch"
        workdir.mkdir(exist_ok=True)
        (workdir / "hello.sbatch").write_text("#!/bin/bash\necho hello > hello.out\n")
        return str(workdir)

    def submit(self, stub=None, token=None, project=None, account="", partition="", **extra):
        return (stub or self.stub).SubmitJob(
            execution_pb2.SubmitJobRequest(
                workdir=self.batch_dir(),
                script="hello.sbatch",
                account=account,
                partition=partition,
                script_args=["a b"],
            ),
            timeout=60,
            metadata=self.metadata(token, project, **extra),
        )

    def execute(self, func=lambda: 42, token=None, project=None, **extra):
        response = self.stub.Execute(
            execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((func, (), {}))),
            timeout=60,
            metadata=self.metadata(token, project, **extra),
        )
        return cloudpickle.loads(response.result)

    def refused(self, call) -> grpc.Call:
        """The status of a refused call: its code, details and trailing metadata."""
        with self.assertRaises(grpc.RpcError) as caught:
            call()
        return cast(grpc.Call, caught.exception)

    def sql(self, query, *params):
        with connect(self.url) as conn, conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(query, params)
            return cursor.fetchall() if cursor.description else []

    def attempts(self):
        return self.sql("SELECT * FROM execution_attempts ORDER BY id")

    def sbatch_calls(self):
        return self.hpc.calls("sbatch")

    def assert_nothing_sent(self):
        """No SSH command, let alone sbatch, reached the cluster."""
        self.assertEqual(self.hpc.calls("ssh"), [])
        self.assertEqual(self.sbatch_calls(), [])

    def spy_on_sbatch(self):
        """Records, at each sbatch, the attempts another connection sees committed."""
        seen = []
        original = SlurmBackend.submit

        def spy(backend, *args, **kwargs):
            seen.append(
                self.sql(
                    "SELECT a.status, a.slurm_job_id, e.status AS execution_status, "
                    "e.execution_id FROM execution_attempts a JOIN executions e "
                    "USING (execution_id) ORDER BY a.id"
                )
            )
            return original(backend, *args, **kwargs)

        patcher = mock.patch.object(SlurmBackend, "submit", autospec=True, side_effect=spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen


class SubmissionPathTests(_Base):
    def test_execute_sends_its_execution_id_before_it_waits(self):
        release = threading.Event()
        original = SlurmBackend.wait_result

        def held(backend, *args, **kwargs):
            release.wait(30)
            return original(backend, *args, **kwargs)

        # Read as the SDK reads it: unary-stream receives the initial metadata on
        # its own, where a unary-unary client gets it only with the reply.
        execute = self.channel.unary_stream(
            "/nest.ExecutionService/Execute",
            request_serializer=execution_pb2.ExecuteRequest.SerializeToString,
            response_deserializer=execution_pb2.ExecuteResponse.FromString,
        )
        with mock.patch.object(SlurmBackend, "wait_result", autospec=True, side_effect=held):
            call = execute(
                execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((lambda: 42, (), {}))),
                timeout=60,
                metadata=self.metadata(),
            )
            header = dict(call.initial_metadata() or ())
            # The ID arrived while the Controller still waits for the job.
            self.assertFalse(call.done())
            release.set()
            [response] = list(call)
        self.assertEqual(cloudpickle.loads(response.result), 42)
        [execution] = self.sql("SELECT execution_id FROM executions")
        self.assertEqual(header["nest-execution-id"], str(execution["execution_id"]))
        trailer = dict(call.trailing_metadata() or ())
        self.assertEqual(trailer["nest-execution-id"], header["nest-execution-id"])

    def client_gone_during_admission(self):
        """
        Executes with a client whose deadline passes while admission still runs
        (no patched `_still_wanted`: the context is really cancelled), and returns
        the attempt once the Controller settled it.
        """
        original = self.admission.admit

        def slow_admit(*args, **kwargs):
            admission = original(*args, **kwargs)
            time.sleep(1.0)
            return admission

        with mock.patch.object(self.admission, "admit", side_effect=slow_admit):
            error = self.refused(
                lambda: self.stub.Execute(
                    execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((lambda: 42, (), {}))),
                    timeout=0.3,
                    metadata=self.metadata(),
                )
            )
            self.assertEqual(error.code(), grpc.StatusCode.DEADLINE_EXCEEDED)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                attempts = self.attempts()
                if attempts and attempts[0]["status"] != "submitting":
                    break
                time.sleep(0.1)
        [attempt] = self.attempts()
        return attempt

    def assert_settled_client_gone(self, attempt):
        self.assertEqual((attempt["status"], attempt["error_kind"]), ("failed", "client_gone"))
        self.assertEqual(
            self.sql(
                "SELECT r.attempt_id FROM execution_reservations r JOIN execution_attempts a "
                "ON a.id = r.attempt_id WHERE a.status IN ('submitting', 'submitted', "
                "'running', 'unknown')"
            ),
            [],
        )
        self.assert_nothing_sent()

    def test_client_gone_during_admission_settles_the_attempt(self):
        self.assert_settled_client_gone(self.client_gone_during_admission())

    def test_client_gone_as_the_execution_id_is_sent_settles_the_attempt(self):
        # The client goes away after the check and before the header: sending
        # it raises, and the attempt is settled all the same.
        with mock.patch("nest.controller._still_wanted", return_value=True):
            attempt = self.client_gone_during_admission()
        self.assert_settled_client_gone(attempt)

    def test_execute_commits_its_attempt_before_sbatch(self):
        seen = self.spy_on_sbatch()
        self.assertEqual(self.execute(), 42)
        [worker] = self.sbatch_calls()
        [[committed]] = seen
        self.assertEqual(
            (committed["status"], committed["slurm_job_id"], committed["execution_status"]),
            ("submitting", None, "active"),
        )
        # The worker runs in the directory of the registered execution ID.
        self.assertEqual(worker["args"][0], committed["execution_id"])
        self.assertIn("--account=proj", worker["flags"])
        self.assertNotIn("--account=legacy-acct", worker["flags"])
        [attempt] = self.registry.attempts(committed["execution_id"], project_id=self.project)
        self.assertEqual(
            (attempt.status, attempt.slurm_job_id, attempt.slurm_state),
            ("succeeded", worker["job_id"], "COMPLETED"),
        )
        # Its own artifact directory, by the worker protocol pinned before sbatch.
        self.assertEqual(attempt.worker_protocol, SCRIPT_PROTOCOL)
        self.assertEqual(
            attempt.output_ref,
            f"{self.hpc.base}/jobs/{committed['execution_id']}/attempts/1/output.pkl",
        )
        self.assertEqual(
            (attempt.endpoint.host, attempt.endpoint.mode, attempt.endpoint.platform_id),
            (FakeHpc.host, "A", self.platform_id),
        )
        self.assertEqual(attempt.principal, HPCPrincipal(unix_user="nestop"))
        self.assertEqual(
            (attempt.slurm_account, attempt.slurm_account_origin), ("proj", "project_default")
        )
        self.assertRegex(attempt.source_digest or "", r"^sha256:[0-9a-f]{64}$")
        options = attempt.options
        self.assertEqual(
            (options["account"].origin, options["account"].default_source),
            ("default", "project"),
        )
        self.assertEqual(options["platform"].value, str(self.platform_id))
        self.assertEqual(options["platform"].default_source, "catalog")  # only eligible
        self.assertEqual((options["partition"].value, options["time"].value), ("dev", "00:05:00"))
        execution = self.registry.get(committed["execution_id"], project_id=self.project)
        assert execution is not None
        self.assertEqual((execution.owner_user_id, execution.status), (self.member, "succeeded"))
        # The registry is the only lifecycle authority: nothing is written to jobs.
        self.assertEqual(self.sql("SELECT * FROM jobs"), [])

    def test_submit_job_commits_its_attempt_before_sbatch_and_records_provenance(self):
        seen = self.spy_on_sbatch()
        response = self.submit(account="spare", partition="long")
        [call] = self.sbatch_calls()
        [[committed]] = seen
        self.assertEqual((committed["status"], committed["slurm_job_id"]), ("submitting", None))
        self.assertEqual(response.job_id, call["job_id"])
        self.assertIn("--account=spare", call["flags"])
        self.assertIn("--partition=long", call["flags"])
        self.assertEqual(call["args"], ["a b"])
        [attempt] = self.registry.attempts(committed["execution_id"], project_id=self.project)
        self.assertEqual((attempt.status, attempt.slurm_account_origin), ("submitted", "explicit"))
        partition = attempt.options["partition"]
        self.assertEqual(
            (partition.value, partition.origin, partition.default_value), ("long", "request", "dev")
        )
        self.assertEqual(attempt.options["script_args"].value, ["a b"])
        # A status query moves the attempt along, scoped by the attempt's Platform.
        state = self.stub.GetJobStatus(
            execution_pb2.JobStatusRequest(job_id=response.job_id),
            timeout=30,
            metadata=self.metadata(),
        ).state
        self.assertEqual(state, "COMPLETED")
        [attempt] = self.registry.attempts(committed["execution_id"], project_id=self.project)
        self.assertEqual((attempt.status, attempt.slurm_state), ("succeeded", "COMPLETED"))

    def test_client_cannot_assert_an_hpc_identity_or_entitlement(self):
        self.submit(x_nest_unix_user="root", x_nest_hpc_binding="forged", x_nest_entitled="*")
        [attempt] = self.attempts()
        self.assertEqual((attempt["unix_user"], attempt["hpc_binding_id"]), ("nestop", None))

    def test_snapshot_survives_later_policy_and_configuration_changes(self):
        self.submit()
        [before] = self.attempts()
        self.accounts.unlink_project(self.project, self.platform_id, "proj", **OPS)
        self.platforms.revoke_project(self.platform_id, self.project, **OPS)
        [after] = self.attempts()
        for column in ("slurm_account", "slurm_account_origin", "login_node_host", "unix_user"):
            self.assertEqual(after[column], before[column])


class ApplicationOutcomeTests(_Base):
    """
    A function that raises completes in Slurm (`COMPLETED`), but its attempt is
    `failed` with `remote_application_error`, decided from the worker's plain-JSON
    outcome record in the attempt's own artifact directory, never by unpickling the
    result (issue #73).
    """

    @property
    def train(self):
        """A function cloudpickle sends by value, since it is defined here."""

        def train():
            raise RuntimeError("CUDA error: device-side assert triggered")

        return train

    def flaky(self):
        """Raises until `self.flag` exists, then returns "ok"; the same payload each time."""
        flag = str(self.hpc.base.parent / "second-try")

        def flaky():
            if not os.path.exists(flag):
                raise RuntimeError("first try fails")
            return "ok"

        return flaky

    @property
    def flag(self) -> Path:
        return self.hpc.base.parent / "second-try"

    def attempt_dir(self, execution_id: str, attempt: int = 1) -> Path:
        return self.hpc.base / "jobs" / execution_id / "attempts" / str(attempt)

    def outcome_file(self, execution_id: str, attempt: int = 1) -> Path:
        return self.attempt_dir(execution_id, attempt) / "outcome.json"

    def assert_application_failure(self, attempt, error_type="builtins.RuntimeError"):
        self.assertEqual(
            (attempt["status"], attempt["slurm_state"], attempt["error_kind"]),
            ("failed", "COMPLETED", "remote_application_error"),
        )
        self.assertIn(error_type, attempt["error_message"])
        # The exception message and traceback are the caller's, not the registry's.
        self.assertNotIn("device-side", attempt["error_message"])
        self.assertIsNotNone(attempt["finished_at"])

    def record_nothing_on_completion(self):
        """The Execute RPC records nothing itself, as when a status query wins the race."""
        patcher = mock.patch.object(RegistryAdmission, "completed", autospec=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def status(self, job_id):
        return self.stub.GetJobStatus(
            execution_pb2.JobStatusRequest(job_id=job_id), timeout=30, metadata=self.metadata()
        ).state

    def deploy_legacy_worker(self):
        """A worker script from before the outcome record: it declares no protocol."""
        script = self.hpc.base / "project" / "scripts" / "worker.sbatch"
        lines = script.read_text().splitlines(keepends=True)
        script.write_text("".join(line for line in lines if "nest-worker-protocol" not in line))

    # The contract --------------------------------------------------------------

    def test_application_error_fails_the_attempt_and_delivers_the_traceback(self):
        record = self.execute(self.train)
        # Delivered to the client unchanged.
        self.assertIs(record["__nest_remote_error_v1__"], True)
        self.assertEqual(record["type"], "builtins.RuntimeError")
        self.assertEqual(record["message"], "CUDA error: device-side assert triggered")
        self.assertIn("in train", record["traceback"])
        [worker] = self.sbatch_calls()
        self.assertEqual(self.hpc.job_state(worker["job_id"]), "COMPLETED")
        [attempt] = self.attempts()
        self.assert_application_failure(attempt)
        self.assertEqual(
            (attempt["slurm_job_id"], attempt["worker_protocol"]),
            (worker["job_id"], SCRIPT_PROTOCOL),
        )
        # Its own artifact directory, passed to the worker as the attempt number.
        self.assertEqual(worker["args"][6], "1")
        directory = self.attempt_dir(attempt["execution_id"])
        self.assertEqual(attempt["output_ref"], f"{directory}/output.pkl")
        # The record the Controller read is plain JSON with only the type.
        self.assertEqual(
            json.loads(self.outcome_file(attempt["execution_id"]).read_text()),
            {"nest_outcome": 1, "status": "raised", "error_type": "builtins.RuntimeError"},
        )
        # Terminal, so it carries when it finished, as its attempt does (#323).
        [execution] = self.sql("SELECT status, finished_at FROM executions")
        self.assertEqual(
            (execution["status"], execution["finished_at"]), ("failed", attempt["finished_at"])
        )
        # A later status query or sweep does not overwrite the application outcome.
        self.assertEqual(self.status(worker["job_id"]), "COMPLETED")
        self.admission.settle(timedelta(0))
        self.assertEqual(self.attempts(), [attempt])

    def test_a_repeated_settlement_is_a_quiet_no_op(self):
        """
        The Execute RPC and a status sweep may both settle one outcome (#323): the
        second write changes nothing and logs no error.
        """
        original = RegistryAdmission.completed

        def twice(*args, **kwargs):
            original(*args, **kwargs)
            original(*args, **kwargs)

        for func, status in ((self.train, "failed"), (lambda: 42, "succeeded")):
            with (
                self.subTest(status=status),
                mock.patch.object(RegistryAdmission, "completed", autospec=True, side_effect=twice),
                self.assertLogs("nest.admission", level="DEBUG") as logs,
            ):
                self.execute(func)
                attempt = self.attempts()[-1]
                self.assertEqual(attempt["status"], status)
                [execution] = self.sql(
                    "SELECT status, finished_at FROM executions WHERE execution_id = %s",
                    attempt["execution_id"],
                )
                self.assertEqual(
                    (execution["status"], execution["finished_at"]),
                    (status, attempt["finished_at"]),
                )
            self.assertEqual([r for r in logs.records if r.levelno >= logging.ERROR], [])
            self.assertEqual(
                len([r for r in logs.records if "already settled" in r.getMessage()]), 1
            )

    def test_a_conflicting_settlement_is_still_an_error(self):
        original = RegistryAdmission.completed
        registry = self.registry

        def cancelled_first(service, admission, *args, **kwargs):
            registry.finish_attempt(admission.attempt.id, "cancelled", slurm_state="CANCELLED")
            original(service, admission, *args, **kwargs)

        with (
            mock.patch.object(
                RegistryAdmission, "completed", autospec=True, side_effect=cancelled_first
            ),
            self.assertLogs("nest.admission", level="ERROR") as logs,
        ):
            self.execute()
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "cancelled")
        self.assertIn("cannot move from cancelled to succeeded", logs.output[0])

    def test_returning_function_succeeds(self):
        self.assertEqual(self.execute(), 42)
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["slurm_state"], attempt["error_kind"]),
            ("succeeded", "COMPLETED", None),
        )
        self.assertEqual(
            json.loads(self.outcome_file(attempt["execution_id"]).read_text()),
            {"nest_outcome": 1, "status": "returned"},
        )
        # Published atomically: no partial file is left beside the result. A
        # single-process call records its skipped interconnect preflight, and the
        # worker's Slurm log is written there too (#431).
        names = {p.name for p in self.attempt_dir(attempt["execution_id"]).iterdir()}
        self.assertEqual(
            names - {".nest-bootstrap"},
            {
                "input.pkl",
                "outcome.json",
                "output.pkl",
                "interconnect.json",
                "user.out",
                f"worker-{attempt['slurm_job_id']}.out",
            },
        )

    def test_application_failure_may_be_retried_under_the_same_key(self):
        first = self.execute(self.flaky(), x_nest_idempotency_key="train-1")
        self.assertEqual(first["message"], "first try fails")
        self.flag.touch()
        self.assertEqual(self.execute(self.flaky(), x_nest_idempotency_key="train-1"), "ok")
        failed, retried = self.attempts()
        self.assert_application_failure(failed)
        self.assertEqual(retried["execution_id"], failed["execution_id"])
        self.assertEqual(
            (retried["attempt_number"], retried["status"], retried["error_kind"]),
            (2, "succeeded", None),
        )
        # Each attempt keeps its own artifacts and reference.
        execution_id = failed["execution_id"]
        self.assertEqual(failed["output_ref"], f"{self.attempt_dir(execution_id, 1)}/output.pkl")
        self.assertEqual(retried["output_ref"], f"{self.attempt_dir(execution_id, 2)}/output.pkl")
        self.assertEqual(
            json.loads(self.outcome_file(execution_id, 1).read_text())["status"], "raised"
        )
        self.assertEqual(
            json.loads(self.outcome_file(execution_id, 2).read_text())["status"], "returned"
        )
        [execution] = self.sql("SELECT status FROM executions")
        self.assertEqual(execution["status"], "succeeded")
        self.assertEqual(len(self.sbatch_calls()), 2)

    # Retry isolation -----------------------------------------------------------

    def run_retry_while_first_rpc_is_paused(
        self, pause_in: str, *, refused_ok: bool = False, before_retry=None
    ):
        """
        Pauses attempt A's Execute in `pause_in` (`wait_result`, before its download,
        or `read_outcome`, after it), settles A through GetJobStatus as another
        replica would, runs retry B with the same key to completion, then resumes A.
        """
        paused, resume = threading.Event(), threading.Event()
        original = getattr(SlurmBackend, pause_in)
        calls = []

        def pause(backend, *args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                paused.set()
                resume.wait(30)
            return original(backend, *args, **kwargs)

        results: dict[str, Any] = {}

        def first():
            results["a"] = self.execute(self.flaky(), x_nest_idempotency_key="race")

        with mock.patch.object(SlurmBackend, pause_in, autospec=True, side_effect=pause):
            thread = threading.Thread(target=first)
            thread.start()
            self.assertTrue(paused.wait(30))
            [a] = self.attempts()
            self.assertEqual(self.status(a["slurm_job_id"]), "COMPLETED")
            [a] = self.attempts()
            self.assert_application_failure(a)
            self.flag.touch()
            if before_retry is not None:
                before_retry()
            retry_error = None
            try:
                results["b"] = self.execute(self.flaky(), x_nest_idempotency_key="race")
            except grpc.RpcError as exc:
                if not refused_ok:
                    raise
                retry_error = cast(grpc.Call, exc)
            finally:
                resume.set()
                thread.join(60)
        return results, retry_error

    def assert_isolated(self, results):
        # A's client gets A's traceback, never B's result; B gets its own.
        self.assertEqual(results["a"]["message"], "first try fails")
        self.assertEqual(results["b"], "ok")
        a, b = self.attempts()
        self.assert_application_failure(a)
        self.assertEqual(
            (b["attempt_number"], b["status"], b["error_kind"]), (2, "succeeded", None)
        )
        self.assertNotEqual(a["output_ref"], b["output_ref"])
        execution_id = a["execution_id"]
        self.assertEqual(
            json.loads(self.outcome_file(execution_id, 1).read_text())["status"], "raised"
        )
        self.assertEqual(
            cloudpickle.loads((self.attempt_dir(execution_id, 1) / "output.pkl").read_bytes())[
                "message"
            ],
            "first try fails",
        )
        self.assertEqual(
            cloudpickle.loads((self.attempt_dir(execution_id, 2) / "output.pkl").read_bytes()), "ok"
        )

    def test_retry_never_touches_an_attempt_paused_before_its_download(self):
        self.assert_isolated(self.run_retry_while_first_rpc_is_paused("wait_result")[0])

    def test_retry_never_touches_an_attempt_paused_before_its_outcome_read(self):
        self.assert_isolated(self.run_retry_while_first_rpc_is_paused("read_outcome")[0])

    # Missing, late and unreadable records ----------------------------------------

    def remove_outcome_after_the_job(self):
        """The job completes, but its outcome record is not visible to the login node."""
        original = SlurmBackend.wait_result
        hidden: list[Path] = []

        def hide(backend, job_id, job_dir, *args, **kwargs):
            result = original(backend, job_id, job_dir, *args, **kwargs)
            record = Path(job_dir) / "outcome.json"
            hidden.append(record.with_name("outcome.hidden"))
            record.rename(hidden[-1])
            return result

        patcher = mock.patch.object(SlurmBackend, "wait_result", autospec=True, side_effect=hide)
        patcher.start()
        self.addCleanup(patcher.stop)
        return hidden

    def test_missing_outcome_record_is_never_a_success(self):
        self.remove_outcome_after_the_job()
        # The caller still gets the result.
        self.assertEqual(self.execute(), 42)
        [attempt] = self.attempts()
        # Live (so it keeps any reservation), marked pending.
        self.assertEqual(
            (attempt["status"], attempt["slurm_state"], attempt["error_kind"]),
            ("submitted", "COMPLETED", "remote_outcome_pending"),
        )
        # A status query never fails or succeeds it; a sweep waits a full threshold.
        self.assertEqual(self.status(attempt["slurm_job_id"]), "COMPLETED")
        self.admission.settle(timedelta(hours=1))
        self.assertEqual(self.attempts()[0]["status"], "submitted")
        self.admission.settle(timedelta(0))
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["slurm_state"], attempt["error_kind"]),
            ("failed", "COMPLETED", "remote_outcome_missing"),
        )

    def test_a_late_outcome_record_settles_the_attempt(self):
        records = self.remove_outcome_after_the_job()
        self.execute(self.train)
        [attempt] = self.attempts()
        self.assertEqual(attempt["error_kind"], "remote_outcome_pending")
        # The shared filesystem catches up before the sweep decides.
        records[-1].rename(records[-1].with_name("outcome.json"))
        self.admission.settle(timedelta(0))
        [attempt] = self.attempts()
        self.assert_application_failure(attempt)

    def test_unreadable_outcome_leaves_the_attempt_live_for_settling(self):
        self.hpc.drop_ssh("nest-outcome")
        record = self.execute(self.train)
        self.assertEqual(record["message"], "CUDA error: device-side assert triggered")
        [attempt] = self.attempts()
        # Never recorded as succeeded; the reservation is kept until it is known.
        self.assertEqual((attempt["status"], attempt["error_kind"]), ("submitted", None))
        # The sweep cannot read it either: still live.
        self.admission.settle(timedelta(0))
        self.assertEqual(self.attempts()[0]["status"], "submitted")
        (self.hpc.state / "ssh-fault.json").unlink()
        self.admission.settle(timedelta(0))
        [attempt] = self.attempts()
        self.assert_application_failure(attempt)

    def test_an_outcome_path_that_is_not_a_regular_file_fails_the_attempt(self):
        self.record_nothing_on_completion()
        self.execute()
        [attempt] = self.attempts()
        record = self.outcome_file(attempt["execution_id"])
        record.unlink()
        record.mkdir()
        self.admission.settle(timedelta(0))
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["slurm_state"], attempt["error_kind"]),
            ("failed", "COMPLETED", "remote_outcome_unreadable"),
        )

    def test_status_query_settles_a_completed_application_failure_as_failed(self):
        self.record_nothing_on_completion()
        self.execute(self.train)
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "submitted")
        self.assertEqual(self.status(attempt["slurm_job_id"]), "COMPLETED")
        [attempt] = self.attempts()
        self.assert_application_failure(attempt)

    def test_invalid_outcome_record_fails_the_attempt(self):
        self.record_nothing_on_completion()
        self.execute()
        [attempt] = self.attempts()
        self.outcome_file(attempt["execution_id"]).write_bytes(
            b'{"nest_outcome": "sk-live-SECRET-SENTINEL", "status": "returned"}'
        )
        self.admission.settle(timedelta(0))
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["slurm_state"], attempt["error_kind"]),
            ("failed", "COMPLETED", "remote_outcome_invalid"),
        )
        self.assertNotIn("SECRET-SENTINEL", attempt["error_message"])

    # Legacy workers ------------------------------------------------------------

    def test_legacy_worker_is_refused_before_anything_is_staged(self):
        self.deploy_legacy_worker()
        error = self.refused(self.execute)
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(
            dict(error.trailing_metadata())["nest-error-kind"], "worker_protocol_unsupported"
        )
        self.assertIn("NEST_LEGACY_WORKERS=allow", error.details())
        self.assertEqual(self.sbatch_calls(), [])
        self.assertFalse(any("input.pkl" in " ".join(c["argv"]) for c in self.hpc.calls("ssh")))
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["error_kind"], attempt["worker_protocol"]),
            ("failed", "worker_protocol_unsupported", None),
        )

    def test_allowed_legacy_worker_is_an_unverified_success_in_the_shared_directory(self):
        admission = RegistryAdmission(
            self.db,
            self.backend,
            self.profile,
            self.platform_id,
            audit=self.audit,
            legacy_workers="allow",
        )
        self.admission = admission
        self.stub = self.serve(admission)
        self.deploy_legacy_worker()
        self.record_nothing_on_completion()
        self.execute()
        [worker] = self.sbatch_calls()
        self.assertEqual(worker["args"][6], "")  # no attempt directory
        [attempt] = self.attempts()
        self.assertEqual(attempt["worker_protocol"], 1)
        shared = self.hpc.base / "jobs" / attempt["execution_id"]
        # A worker that predates the record writes none.
        (shared / "outcome.json").unlink()
        admission.settle(timedelta(0))
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["error_kind"], attempt["worker_protocol"]),
            ("succeeded", None, 1),
        )
        self.assertEqual(attempt["output_ref"], f"{shared}/output.pkl")

    def allow_legacy_workers(self) -> RegistryAdmission:
        admission = RegistryAdmission(
            self.db,
            self.backend,
            self.profile,
            self.platform_id,
            audit=self.audit,
            legacy_workers="allow",
        )
        self.admission = admission
        self.stub = self.serve(admission)
        return admission

    def deploy_current_worker(self):
        shutil.copyfile(
            Path(__file__).resolve().parent.parent / "scripts" / "worker.sbatch",
            self.hpc.base / "project" / "scripts" / "worker.sbatch",
        )

    def test_legacy_retry_in_the_shared_directory_needs_a_new_key(self):
        # A mixed rollout: a legacy script runs the current worker, which still
        # writes an outcome record in the shared directory.
        self.allow_legacy_workers()
        self.deploy_legacy_worker()
        first = self.execute(self.flaky(), x_nest_idempotency_key="legacy")
        self.assertEqual(first["message"], "first try fails")
        self.flag.touch()
        error = self.refused(lambda: self.execute(self.flaky(), x_nest_idempotency_key="legacy"))
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(
            dict(error.trailing_metadata())["nest-error-kind"], "retry_needs_isolated_worker"
        )
        self.assertEqual(len(self.sbatch_calls()), 1)
        failed, refused = self.attempts()
        self.assert_application_failure(failed)
        self.assertEqual(failed["worker_protocol"], 1)
        self.assertEqual(
            (refused["status"], refused["error_kind"], refused["worker_protocol"]),
            ("failed", "retry_needs_isolated_worker", None),
        )
        # The first attempt's result in the shared directory is untouched.
        shared = self.hpc.base / "jobs" / failed["execution_id"]
        self.assertEqual(
            cloudpickle.loads((shared / "output.pkl").read_bytes())["message"], "first try fails"
        )
        # A new key is a new execution, in its own directory.
        self.assertEqual(self.execute(self.flaky(), x_nest_idempotency_key="legacy-2"), "ok")

    def test_a_retry_after_an_unpinned_attempt_needs_an_isolated_worker(self):
        # An attempt recorded before migration 0021 has no worker_protocol: it
        # used the shared directory.
        self.allow_legacy_workers()
        self.deploy_legacy_worker()
        self.execute(self.flaky(), x_nest_idempotency_key="old")
        self.sql(
            "ALTER TABLE execution_attempts DISABLE TRIGGER execution_attempts_worker_protocol"
        )
        self.sql("UPDATE execution_attempts SET worker_protocol = NULL")
        self.sql("ALTER TABLE execution_attempts ENABLE TRIGGER execution_attempts_worker_protocol")
        error = self.refused(lambda: self.execute(self.flaky(), x_nest_idempotency_key="old"))
        self.assertEqual(
            dict(error.trailing_metadata())["nest-error-kind"], "retry_needs_isolated_worker"
        )
        # An updated worker isolates the retry, so it may run.
        self.deploy_current_worker()
        self.flag.touch()
        self.assertEqual(self.execute(self.flaky(), x_nest_idempotency_key="old"), "ok")

    def test_legacy_attempt_paused_before_its_download_keeps_its_own_result(self):
        self.legacy_attempt_paused_keeps_its_own_result("wait_result")

    def test_legacy_attempt_paused_before_its_outcome_read_keeps_its_own_result(self):
        self.legacy_attempt_paused_keeps_its_own_result("read_outcome")

    def legacy_attempt_paused_keeps_its_own_result(self, pause_in):
        self.allow_legacy_workers()
        self.deploy_legacy_worker()
        results, retry_error = self.run_retry_while_first_rpc_is_paused(pause_in, refused_ok=True)
        # The legacy retry was refused before staging; A's client got A's traceback.
        self.assertEqual(results["a"]["message"], "first try fails")
        assert retry_error is not None
        self.assertEqual(
            dict(retry_error.trailing_metadata())["nest-error-kind"], "retry_needs_isolated_worker"
        )
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_cross_version_retry_during_a_paused_download_is_isolated(self):
        self.cross_version_retry_never_touches_the_legacy_attempt("wait_result")

    def test_cross_version_retry_during_a_paused_outcome_read_is_isolated(self):
        self.cross_version_retry_never_touches_the_legacy_attempt("read_outcome")

    def cross_version_retry_never_touches_the_legacy_attempt(self, pause_in):
        # A ran on a legacy script in the shared directory; the Platform is
        # updated, and B runs isolated in attempts/2 while A is still being read.
        self.allow_legacy_workers()
        self.deploy_legacy_worker()
        results, _ = self.run_retry_while_first_rpc_is_paused(
            pause_in, before_retry=self.deploy_current_worker
        )
        self.assertEqual(results["a"]["message"], "first try fails")
        self.assertEqual(results["b"], "ok")
        a, b = self.attempts()
        self.assertEqual((a["worker_protocol"], b["worker_protocol"]), (1, SCRIPT_PROTOCOL))
        self.assert_application_failure(a)
        self.assertEqual((b["status"], b["error_kind"]), ("succeeded", None))
        shared = self.hpc.base / "jobs" / a["execution_id"]
        self.assertEqual(a["output_ref"], f"{shared}/output.pkl")
        self.assertEqual(b["output_ref"], f"{self.attempt_dir(a['execution_id'], 2)}/output.pkl")
        self.assertEqual(
            cloudpickle.loads((shared / "output.pkl").read_bytes())["message"], "first try fails"
        )

    def hidden_completed_attempt(self):
        """A completed attempt nobody has settled, whose record is not visible yet."""
        self.record_nothing_on_completion()
        records = self.remove_outcome_after_the_job()
        self.execute(self.train)
        [attempt] = self.attempts()
        self.assertEqual((attempt["status"], attempt["error_kind"]), ("submitted", None))
        self.sql("UPDATE execution_attempts SET updated_at = now() - interval '2 hours'")
        return attempt, records[-1]

    def observe_during_the_sweeps_status_query(self, concurrent):
        """Runs `concurrent` once, inside the sweep's Slurm status request."""
        original = SlurmBackend.status
        ran = []

        def status(backend, job_id):
            if not ran:
                ran.append(True)
                concurrent()
            return original(backend, job_id)

        return mock.patch.object(SlurmBackend, "status", autospec=True, side_effect=status)

    def assert_still_pending(self):
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["slurm_state"], attempt["error_kind"]),
            ("submitted", "COMPLETED", "remote_outcome_pending"),
        )

    def test_a_concurrent_status_query_restarts_the_missing_outcome_wait(self):
        attempt, hidden = self.hidden_completed_attempt()
        other = RegistryAdmission(
            self.open_database(), self.backend, self.profile, self.platform_id
        )
        record = {"attempt_id": attempt["id"], "status": "submitted"}
        with self.observe_during_the_sweeps_status_query(
            lambda: other.observe(record, "COMPLETED")
        ):
            # Selected as idle for 2 hours, but marked pending during its query.
            self.admission.settle(timedelta(hours=1))
        self.assert_still_pending()
        self.admission.settle(timedelta(hours=1))
        self.assert_still_pending()
        # The record appears within the wait: settled normally, never failed.
        hidden.rename(hidden.with_name("outcome.json"))
        self.admission.settle(timedelta(0))
        self.assert_application_failure(self.attempts()[0])

    def test_two_replicas_sweeping_wait_the_full_grace(self):
        attempt, _ = self.hidden_completed_attempt()
        replica = RegistryAdmission(
            self.open_database(), self.backend, self.profile, self.platform_id
        )
        with self.observe_during_the_sweeps_status_query(
            lambda: replica.settle(timedelta(hours=1))
        ):
            self.admission.settle(timedelta(hours=1))
        self.assert_still_pending()
        # After the full wait, either replica fails it.
        self.sql("UPDATE execution_attempts SET updated_at = now() - interval '2 hours'")
        replica.settle(timedelta(hours=1))
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["error_kind"]), ("failed", "remote_outcome_missing")
        )

    def test_failing_a_missing_outcome_is_a_locked_compare_and_set(self):
        attempt, _ = self.hidden_completed_attempt()
        # Not pending: refused.
        with self.assertRaises(ExecutionRegistryError):
            self.registry.finish_attempt(
                attempt["id"],
                "failed",
                error_kind="remote_outcome_missing",
                pending_for=timedelta(0),
            )
        self.assertTrue(self.registry.note_outcome_pending(attempt["id"], "pending"))
        # Pending, but not for the whole wait: refused.
        with self.assertRaises(ExecutionRegistryError):
            self.registry.finish_attempt(
                attempt["id"],
                "failed",
                error_kind="remote_outcome_missing",
                pending_for=timedelta(hours=1),
            )
        self.assert_still_pending()

    def test_worker_protocol_is_pinned_once_before_submission(self):
        self.record_nothing_on_completion()
        self.execute()
        [attempt] = self.attempts()
        with self.assertRaises(ExecutionRegistryError):
            self.registry.record_worker_protocol(attempt["id"], 1)
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.sql(
                "UPDATE execution_attempts SET worker_protocol = 1 WHERE id = %s", attempt["id"]
            )
        self.assertEqual(self.attempts()[0]["worker_protocol"], SCRIPT_PROTOCOL)

    # Other kinds and paths -------------------------------------------------------

    def test_batch_jobs_complete_without_reading_an_outcome(self):
        response = self.submit()
        self.assertEqual(self.status(response.job_id), "COMPLETED")
        [attempt] = self.attempts()
        self.assertEqual((attempt["status"], attempt["error_kind"]), ("succeeded", None))
        self.assertFalse(
            any("nest-outcome" in " ".join(call["argv"]) for call in self.hpc.calls("ssh"))
        )

    def test_legacy_jobs_record_an_application_failure(self):
        stub = self.serve(None)
        response = stub.Execute(
            execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((self.train, (), {}))),
            timeout=60,
            metadata=self.metadata(),
        )
        record = cloudpickle.loads(response.result)
        self.assertEqual(record["type"], "builtins.RuntimeError")
        [job] = self.sql("SELECT status, error_kind, error_message FROM jobs")
        self.assertEqual((job["status"], job["error_kind"]), ("failed", "remote_application_error"))
        self.assertNotIn("device-side", job["error_message"])

    def test_legacy_jobs_mark_an_unreadable_outcome_unknown(self):
        self.hpc.drop_ssh("nest-outcome")
        stub = self.serve(None)
        response = stub.Execute(
            execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((self.train, (), {}))),
            timeout=60,
            metadata=self.metadata(),
        )
        self.assertEqual(cloudpickle.loads(response.result)["type"], "builtins.RuntimeError")
        [job] = self.sql("SELECT status, error_kind FROM jobs")
        self.assertEqual(
            (job["status"], job["error_kind"]), ("unknown", "remote_outcome_unreadable")
        )


class DatabaseFailureTests(_Base):
    def test_failed_registration_or_attempt_commit_submits_nothing(self):
        failure = DatabaseError("Cannot register an execution: connection lost")
        for method in ("register", "begin_attempt"):
            for call in (self.submit, self.execute):
                with (
                    self.subTest(method=method, rpc=call.__name__),
                    mock.patch.object(ExecutionRegistry, method, side_effect=failure),
                ):
                    error = self.refused(call)
                    self.assertEqual(error.code(), grpc.StatusCode.UNAVAILABLE)
                    metadata = dict(error.trailing_metadata())
                    self.assertEqual(metadata["nest-error-kind"], "database_unavailable")
        self.assert_nothing_sent()
        self.assertEqual(self.attempts(), [])

    def test_unavailable_database_submits_nothing(self):
        self.db.close()
        for call in (self.submit, self.execute):
            with self.subTest(rpc=call.__name__):
                self.assertEqual(self.refused(call).code(), grpc.StatusCode.UNAVAILABLE)
        self.assert_nothing_sent()

    def lose_job_id_records(self):
        """Makes every attempt to record a Slurm job ID fail, without retry delays."""
        failure = DatabaseError("Cannot mark an execution attempt submitted")
        for patcher in (
            mock.patch.object(ExecutionRegistry, "record_submission", side_effect=failure),
            mock.patch.object(RegistryAdmission, "RECORD_RETRY_DELAYS", (0.0, 0.0)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return failure

    def test_unrecorded_job_id_is_never_acknowledged_as_success(self):
        self.lose_job_id_records()
        for call in (self.submit, self.execute):
            with self.subTest(rpc=call.__name__):
                before = len(self.sbatch_calls())
                error = self.refused(call)
                self.assertEqual(error.code(), grpc.StatusCode.UNKNOWN)
                metadata = dict(error.trailing_metadata())
                self.assertEqual(metadata["nest-error-kind"], "submission_unknown")
                [job] = self.sbatch_calls()[before:]  # submitted once, never resubmitted
                # The job is recoverable from the answer itself.
                self.assertEqual(metadata["nest-job-id"], str(job["job_id"]))
                self.assertIn("nest-execution-id", metadata)
                self.assertIn(f"--slurm-job-id {job['job_id']}", error.details())
        # Execute did not wait for, or return, a result it could not record.
        self.assertEqual([c for c in self.hpc.calls("ssh") if "output.pkl" in str(c)], [])
        self.assertEqual({a["status"] for a in self.attempts()}, {"submitting"})

    def test_recovery_records_a_job_id_the_controller_received(self):
        self.lose_job_id_records()
        error = self.refused(self.submit)
        job_id = int(dict(error.trailing_metadata())["nest-job-id"])
        # While the database stays down, recovery keeps the job ID for later.
        self.admission.recover(timedelta(hours=1))
        self.assertEqual(self.attempts()[0]["status"], "submitting")
        mock.patch.stopall()
        # Even after the attempt was marked unknown, the kept job ID is recorded.
        self.sql("UPDATE execution_attempts SET updated_at = now() - interval '1 day'")
        self.registry.mark_interrupted(timedelta(hours=1))
        self.admission.recover(timedelta(hours=1))
        [attempt] = self.attempts()
        self.assertEqual((attempt["status"], attempt["slurm_job_id"]), ("submitted", job_id))
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_restart_before_recording_leaves_an_unknown_attempt_to_reconcile(self):
        self.lose_job_id_records()
        error = self.refused(lambda: self.submit(x_nest_idempotency_key="k"))
        mock.patch.stopall()
        self.sql("UPDATE execution_attempts SET updated_at = now() - interval '1 day'")
        # A new Controller has no memory of the job ID: the attempt becomes unknown.
        restarted = RegistryAdmission(self.db, self.backend, self.profile, self.platform_id)
        [interrupted] = restarted.recover(timedelta(hours=1))
        self.assertEqual(
            (interrupted.status, interrupted.error_kind), ("unknown", "controller_interrupted")
        )
        retry = self.refused(lambda: self.submit(x_nest_idempotency_key="k"))
        self.assertEqual(retry.code(), grpc.StatusCode.ABORTED)
        # The job ID the client was given is the operator's evidence.
        job_id = dict(error.trailing_metadata())["nest-job-id"]
        self.registry.reconcile(
            interrupted.id, evidence="job ID in the UNKNOWN answer", slurm_job_id=int(job_id)
        )
        self.assertEqual(self.submit(x_nest_idempotency_key="k").job_id, int(job_id))
        self.assertEqual(len(self.sbatch_calls()), 1)


class UnknownOutcomeTests(_Base):
    ssh_timeout = 1.0

    def setUp(self):
        super().setUp()
        self.enterContext(self.hpc.timeout_from_hung_command())

    def test_lost_sbatch_acknowledgement_is_unknown_and_never_resubmitted(self):
        self.hpc.hang_ssh("sbatch --parsable", after=True)
        error = self.refused(lambda: self.submit(x_nest_idempotency_key="run-1"))
        self.assertEqual(error.code(), grpc.StatusCode.UNKNOWN)
        metadata = dict(error.trailing_metadata())
        self.assertEqual(metadata["nest-error-kind"], "submission_unknown")
        execution_id = metadata["nest-execution-id"]
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["slurm_job_id"], attempt["error_kind"]),
            ("unknown", None, "submission_unknown"),
        )
        self.assertEqual(self.hpc.wait_for_hung_command(), 0)
        self.assertEqual(len(self.hpc.sbatch_ssh_attempts()), 1)
        [job] = self.sbatch_calls()  # sbatch ran remotely; its job ID never arrived
        (self.hpc.state / "ssh-fault.json").unlink()
        # A retry with the same key is refused until the outcome is reconciled.
        retry = self.refused(lambda: self.submit(x_nest_idempotency_key="run-1"))
        self.assertEqual(retry.code(), grpc.StatusCode.ABORTED)
        self.assertIn("unknown", retry.details())
        self.assertEqual(len(self.sbatch_calls()), 1)

        # An operator finds the job and reconciles with that evidence.
        code, _, err = self.nest_db(
            "execution", "reconcile", str(attempt["id"]), "--slurm-job-id", str(job["job_id"])
        )
        self.assertEqual(code, 0, err)
        [attempt] = self.attempts()
        self.assertEqual((attempt["status"], attempt["slurm_job_id"]), ("submitted", job["job_id"]))
        [event] = self.audit.events(event="execution.reconciled")
        self.assertEqual(event.details["evidence"], "sacct shows the job")
        self.assertEqual(event.project_id, self.project)
        # Now the same key returns the reconciled job, still without a new sbatch.
        replay = self.submit(x_nest_idempotency_key="run-1")
        self.assertEqual(replay.job_id, job["job_id"])
        self.assertEqual(len(self.sbatch_calls()), 1)
        self.assertEqual(
            self.sql("SELECT count(*) AS n FROM executions WHERE execution_id = %s", execution_id),
            [{"n": 1}],
        )

    def test_reconciled_not_submitted_allows_a_retry(self):
        self.hpc.hang_ssh("sbatch --parsable", after=False)
        self.refused(lambda: self.submit(x_nest_idempotency_key="run-2"))
        self.assertEqual(len(self.hpc.sbatch_ssh_attempts()), 1)
        self.assertEqual(self.sbatch_calls(), [])
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "unknown")
        (self.hpc.state / "ssh-fault.json").unlink()
        # A state Nest still knows is never overwritten by reconciliation.
        code, _, _ = self.nest_db(
            "execution", "reconcile", str(attempt["id"] + 1000), "--not-submitted"
        )
        self.assertEqual(code, 1)
        code, _, err = self.nest_db("execution", "reconcile", str(attempt["id"]), "--not-submitted")
        self.assertEqual(code, 0, err)
        code, out, _ = self.nest_db("execution", "list")
        self.assertEqual((code, out), (0, ""))
        normal = SlurmBackend(dataclasses.replace(self.backend.config, ssh_timeout=60.0))
        normal_admission = RegistryAdmission(
            self.db, normal, self.profile, self.platform_id, audit=self.audit
        )
        response = self.submit(
            stub=self.serve(normal_admission, normal), x_nest_idempotency_key="run-2"
        )
        first, second = self.attempts()
        self.assertEqual(
            (first["status"], first["error_kind"]), ("failed", "reconciled_not_submitted")
        )
        self.assertEqual(
            (second["attempt_number"], second["status"], second["slurm_job_id"]),
            (2, "submitted", response.job_id),
        )
        self.assertEqual(len(self.hpc.sbatch_ssh_attempts()), 2)
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_lost_worker_acknowledgement_in_execute_is_unknown(self):
        self.hpc.hang_ssh("sbatch --parsable", after=True)
        error = self.refused(self.execute)
        self.assertEqual(error.code(), grpc.StatusCode.UNKNOWN)
        [attempt] = self.attempts()
        self.assertEqual((attempt["status"], attempt["slurm_job_id"]), ("unknown", None))
        self.assertEqual(self.hpc.wait_for_hung_command(), 0)
        self.assertEqual(len(self.hpc.sbatch_ssh_attempts()), 1)
        self.assertEqual(len(self.sbatch_calls()), 1)

    def nest_db(self, *args):
        argv = list(args)
        if argv[:2] == ["execution", "reconcile"]:
            argv += ["--operator", "ops", "--reason", "sacct shows the job"]
        out, err = StringIO(), StringIO()
        with (
            mock.patch.dict(os.environ, {"NEST_DATABASE_URL": self.url}),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = nest_db(argv)
        return code, out.getvalue(), err.getvalue()


class AutomaticReconciliationTests(_Base):
    """`submission_unknown` attempts settled from `sacct` evidence (#314)."""

    ssh_timeout = 1.0

    def setUp(self):
        super().setUp()
        self.enterContext(self.hpc.timeout_from_hung_command())
        # sacct gets the usual timeout; only sbatch is made to hang.
        self.search = SlurmBackend(dataclasses.replace(self.backend.config, ssh_timeout=60.0))

    def reconciler(self, now=None):
        return SubmissionReconciler(
            self.registry,
            self.search,
            self.audit,
            self.platform_id,
            clock=(lambda: now) if now is not None else (lambda: datetime.now(UTC)),
        )

    def lost_acknowledgement(self, call=None):
        """A call whose sbatch ran on the cluster but whose job ID never came back."""
        self.hpc.hang_ssh("sbatch --parsable", after=True)
        self.refused(call or (lambda: self.submit(x_nest_idempotency_key="run-1")))
        self.hpc.wait_for_hung_command()
        (self.hpc.state / "ssh-fault.json").unlink()
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["error_kind"]), ("unknown", "submission_unknown")
        )
        return attempt

    def reconciled_events(self):
        return self.audit.events(event="execution.reconciled")

    def test_the_one_tagged_job_is_recorded_and_audited(self):
        attempt = self.lost_acknowledgement()
        [job] = self.sbatch_calls()
        [execution] = self.sql("SELECT execution_id FROM executions")
        tag = f"nest-attempt:{execution['execution_id']}:1"
        self.assertIn(f"--comment={tag}", job["flags"])
        [settled] = self.reconciler().run()
        self.assertEqual((settled.status, settled.slurm_job_id), ("submitted", job["job_id"]))
        [row] = self.attempts()
        self.assertEqual((row["status"], row["slurm_job_id"]), ("submitted", job["job_id"]))
        self.assertIn(f"sacct job {job['job_id']}", row["error_message"])
        [event] = self.reconciled_events()
        self.assertEqual((event.interface, event.project_id), ("controller", self.project))
        self.assertEqual(event.resource_id, str(attempt["id"]))
        self.assertEqual(event.details["via"], "automatic")
        self.assertEqual(event.details["matched_by"], "comment")
        # Idempotent: nothing more to do, and the replay returns the job unsubmitted.
        self.assertEqual(self.reconciler().run(), [])
        self.assertEqual(len(self.reconciled_events()), 1)
        self.assertEqual(self.submit(x_nest_idempotency_key="run-1").job_id, job["job_id"])
        self.assertEqual(len(self.sbatch_calls()), 1)
        searches = [c for c in self.hpc.calls("sacct") if "--user=nestop" in c["argv"]]
        self.assertTrue(searches and all("-X" in c["argv"] for c in searches))

    def test_an_id_only_in_the_worker_arguments_is_found(self):
        attempt = self.lost_acknowledgement(self.execute)
        [job] = self.sbatch_calls()
        # As a Controller before #314 submitted it: no --comment, ids in the arguments.
        self.hpc.hide_accounting(job["job_id"])
        legacy = " ".join(
            ["sbatch", "--parsable", "--account=proj", "--partition=dev", job["script"]]
            + [arg for arg in job["args"] if arg]
        )
        submitted = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
        self.hpc.add_accounting_record(job["job_id"] + 50, legacy, submitted=submitted)
        [settled] = self.reconciler().run()
        self.assertEqual(settled.slurm_job_id, job["job_id"] + 50)
        [event] = self.reconciled_events()
        self.assertEqual(event.details["matched_by"], "arguments")
        self.assertEqual(event.resource_id, str(attempt["id"]))

    def test_no_job_is_never_recorded_not_submitted(self):
        self.hpc.hang_ssh("sbatch --parsable", after=False)
        self.refused(self.execute)
        (self.hpc.state / "ssh-fault.json").unlink()
        self.assertEqual(self.sbatch_calls(), [])
        [attempt] = self.attempts()
        self.assertEqual(attempt["error_kind"], "submission_unknown")
        started = attempt["sbatch_started_at"]
        # Even with a later unrelated job recorded and a day gone by, absence is no
        # proof: the attempt stays unknown, its retry refused, until an operator acts.
        later = (started + timedelta(minutes=30)).astimezone(UTC)
        self.hpc.add_accounting_record(
            9000, "sbatch --parsable other.sbatch", submitted=later.strftime("%Y-%m-%dT%H:%M:%S")
        )
        self.assertEqual(self.reconciler(started + timedelta(days=1)).run(), [])
        [row] = self.attempts()
        self.assertEqual((row["status"], row["error_kind"]), ("unknown", "submission_unknown"))
        self.assertEqual(self.reconciled_events(), [])

    def test_a_job_that_reaches_accounting_late_is_found_later(self):
        self.lost_acknowledgement()
        [job] = self.sbatch_calls()
        # slurmdbd has not recorded it yet: nothing is decided.
        self.hpc.hide_accounting(job["job_id"])
        self.assertEqual(self.reconciler().run(), [])
        self.assertEqual(self.attempts()[0]["status"], "unknown")
        self.hpc.hide_accounting(job["job_id"], hidden=False)
        [settled] = self.reconciler().run()
        self.assertEqual(settled.slurm_job_id, job["job_id"])

    def test_batch_arguments_never_reach_the_audit_or_the_attempt(self):
        canary = "nest-canary-batch-argument-7f3a"
        self.hpc.hang_ssh("sbatch --parsable", after=True)
        self.refused(
            lambda: self.stub.SubmitJob(
                execution_pb2.SubmitJobRequest(
                    workdir=self.batch_dir(), script="hello.sbatch", script_args=[canary]
                ),
                timeout=60,
                metadata=self.metadata(x_nest_idempotency_key="secret"),
            )
        )
        self.hpc.wait_for_hung_command()
        (self.hpc.state / "ssh-fault.json").unlink()
        [settled] = self.reconciler().run()
        self.assertEqual(settled.status, "submitted")
        [event] = self.reconciled_events()
        self.assertNotIn(canary, json.dumps(event.details))
        self.assertFalse({"submit_line", "job_comment"} & event.details.keys())
        self.assertNotIn(canary, self.attempts()[0]["error_message"])

    def test_several_matching_jobs_leave_the_attempt_unknown(self):
        attempt = self.lost_acknowledgement()
        [job] = self.sbatch_calls()
        tag = next(f[10:] for f in job["flags"] if f.startswith("--comment="))
        submitted = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
        self.hpc.add_accounting_record(
            job["job_id"] + 1,
            f"sbatch --parsable --account=proj --comment={tag} {job['script']}",
            submitted=submitted,
        )
        with self.assertLogs("nest.submission_reconcile", "WARNING") as logs:
            self.assertEqual(self.reconciler().run(), [])
        self.assertIn("reason=multiple_matches", logs.output[0])
        [row] = self.attempts()
        self.assertEqual((row["id"], row["status"]), (attempt["id"], "unknown"))
        self.assertEqual(self.reconciled_events(), [])

    def test_sacct_unavailable_leaves_the_attempt_unknown(self):
        self.lost_acknowledgement()
        self.hpc.fail_sacct_search()
        with self.assertLogs("nest.submission_reconcile", "WARNING") as logs:
            self.assertEqual(self.reconciler().run(), [])
        self.assertIn("reason=sacct_unavailable", logs.output[0])
        self.assertEqual(self.attempts()[0]["status"], "unknown")
        self.assertEqual(self.reconciled_events(), [])

    def test_an_operator_reconciliation_first_wins(self):
        attempt = self.lost_acknowledgement()
        reconciler = self.reconciler()
        original = self.registry.reconcile

        def operator_first(attempt_id, **kwargs):
            original(attempt_id, evidence="operator", not_submitted=True)
            return original(attempt_id, **kwargs)

        with mock.patch.object(self.registry, "reconcile", side_effect=operator_first):
            self.assertEqual(reconciler.run(), [])
        [row] = self.attempts()
        self.assertEqual(
            (row["id"], row["error_kind"]), (attempt["id"], "reconciled_not_submitted")
        )
        self.assertEqual(self.reconciled_events(), [])

    def test_the_recovery_sweep_runs_the_reconciler(self):
        self.lost_acknowledgement()
        RecoverySweeper(
            self.admission, timedelta(hours=1), 300, reconciler=self.reconciler()
        ).sweep()
        self.assertEqual(self.attempts()[0]["status"], "submitted")


class ConcurrencyAndRecoveryTests(_Base):
    def test_duplicate_requests_submit_once(self):
        first = self.submit(x_nest_idempotency_key="dup")
        again = self.submit(x_nest_idempotency_key="dup")
        self.assertEqual(again.job_id, first.job_id)
        self.assertEqual(len(self.sbatch_calls()), 1)
        # The same key for a different request is refused, not merged.
        conflict = self.refused(lambda: self.submit(x_nest_idempotency_key="dup", account="spare"))
        self.assertEqual(conflict.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("idempotency_conflict", conflict.details())
        # Another User's identical key is another execution.
        self.submit(token=self.token_outsider, project=self.other, x_nest_idempotency_key="dup")
        self.assertEqual(len(self.sbatch_calls()), 2)

    def test_concurrent_attempts_submit_once(self):
        release = threading.Event()
        original = SlurmBackend.submit

        def slow(backend, *args, **kwargs):
            release.wait(10)
            return original(backend, *args, **kwargs)

        outcomes = []

        def call():
            try:
                outcomes.append(self.submit(x_nest_idempotency_key="race").job_id)
            except grpc.RpcError as exc:
                outcomes.append(exc.code())  # ty: ignore[missing-attribute]

        with mock.patch.object(SlurmBackend, "submit", autospec=True, side_effect=slow):
            threads = [threading.Thread(target=call) for _ in range(4)]
            for thread in threads:
                thread.start()
            deadline = time.monotonic() + 10
            while len(outcomes) < 3 and time.monotonic() < deadline:
                time.sleep(0.05)
            release.set()
            for thread in threads:
                thread.join(20)
        self.assertEqual(len(self.sbatch_calls()), 1)
        job_ids = [o for o in outcomes if isinstance(o, int)]
        self.assertEqual(set(job_ids), {self.sbatch_calls()[0]["job_id"]})
        self.assertTrue(all(o == grpc.StatusCode.ABORTED for o in outcomes if o not in job_ids))
        self.assertEqual(len(self.attempts()), 1)

    def test_restart_marks_interrupted_attempts_unknown(self):
        # A Controller that stops after committing the attempt, before sbatch.
        principal = Principal(self.member, "cli", frozenset({"jobs:run"}))
        request = SubmissionRequest("batch", workdir="/w", script="s", idempotency_key="crash")
        admitted = self.admission.admit(
            principal, self.project, request, execution_id=uuid.uuid4().hex
        )
        self.assertEqual(admitted.attempt.status, "submitting")
        # "Restart": a new pool and admission see only what was committed.
        restarted = self.open_database()
        admission = RegistryAdmission(restarted, self.backend, self.profile, self.platform_id)
        [live] = ExecutionRegistry(restarted).live_attempts(self.platform_id)
        self.assertEqual(live.status, "submitting")
        # Too recent to rule out another Controller's submission in progress: untouched.
        RecoverySweeper(admission, timedelta(hours=1), interval=3600).start().stop()
        self.assertEqual(self.attempts()[0]["status"], "submitting")
        # It had reached its sbatch fence, so sbatch may have run.
        self.assertTrue(self.registry.pass_sbatch_fence(admitted.attempt.id))
        self.sql("UPDATE execution_attempts SET updated_at = now() - interval '2 hours'")
        RecoverySweeper(admission, timedelta(hours=1), interval=3600).start().stop()
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["error_kind"]), ("unknown", "controller_interrupted")
        )
        # The same request is never resubmitted blindly.
        retry = self.refused(
            lambda: self.stub.SubmitJob(
                execution_pb2.SubmitJobRequest(workdir="/w", script="s"),
                timeout=30,
                metadata=self.metadata(x_nest_idempotency_key="crash"),
            )
        )
        self.assertEqual(retry.code(), grpc.StatusCode.ABORTED)
        self.assertEqual(self.sbatch_calls(), [])

    def test_the_sweep_settles_abandoned_admissions_and_audits_each_once(self):
        # Registered, then admission stopped before any attempt (#349).
        stale, _ = self.registry.register(
            self.project, self.member, "batch", {}, idempotency_key="gone"
        )
        fresh, _ = self.registry.register(self.project, self.member, "batch", {})
        self.sql(
            "UPDATE executions SET updated_at = now() - interval '25 hours' "
            "WHERE execution_id = %s",
            stale.execution_id,
        )
        sweeper = RecoverySweeper(
            self.admission, timedelta(hours=1), interval=3600, abandon_after=timedelta(hours=24)
        )
        sweeper.sweep()
        sweeper.sweep()
        rows = {
            row["execution_id"]: row
            for row in self.sql(
                "SELECT execution_id, status, error_kind, finished_at FROM executions"
            )
        }
        settled = rows[stale.execution_id]
        self.assertEqual(
            (settled["status"], settled["error_kind"]), ("failed", "admission_abandoned")
        )
        self.assertIsNotNone(settled["finished_at"])
        self.assertEqual(
            (rows[fresh.execution_id]["status"], rows[fresh.execution_id]["error_kind"]),
            ("pending", None),
        )
        [event] = self.audit.events(event="execution.settled")
        self.assertEqual(
            (event.outcome, event.reason, event.resource_type, event.resource_id),
            ("succeeded", "admission_abandoned", "execution", stale.execution_id),
        )
        self.assertEqual(event.project_id, self.project)
        self.assertEqual(event.details["grace_seconds"], 86400)
        self.assertEqual(self.sbatch_calls(), [])
        # Without abandon_after, the sweep leaves pending executions alone.
        self.sql(
            "UPDATE executions SET updated_at = now() - interval '25 hours' "
            "WHERE execution_id = %s",
            fresh.execution_id,
        )
        RecoverySweeper(self.admission, timedelta(hours=1), interval=3600).sweep()
        [row] = self.sql(
            "SELECT status FROM executions WHERE execution_id = %s", fresh.execution_id
        )
        self.assertEqual(row["status"], "pending")


class AuthorizationTests(_Base):
    def test_missing_or_revoked_grants_and_accounts_submit_nothing(self):
        beta = self.platforms.create_platform("beta", "Beta", **OPS)
        self.platforms.add_login_node(beta.id, "login.beta", transport_modes=["A"], **OPS)
        self.platforms.grant_project(beta.id, self.project, **OPS)
        cases = [
            ("unknown platform", {"x_nest_platform": "nope"}, grpc.StatusCode.NOT_FOUND, None),
            (
                "other platform",
                {"x_nest_platform": "beta"},
                grpc.StatusCode.FAILED_PRECONDITION,
                "platform_not_served",
            ),
            ("ambiguous", {}, grpc.StatusCode.FAILED_PRECONDITION, "ambiguous"),
            (
                "unlinked account",
                {"x_nest_platform": "nano", "account": "nobody"},
                grpc.StatusCode.PERMISSION_DENIED,
                "not_permitted",
            ),
        ]
        for name, extra, code, reason in cases:
            with self.subTest(name):
                error = self.refused(lambda e=extra: self.submit(**e))
                self.assertEqual(error.code(), code)
                if reason:
                    self.assertIn(reason, error.details())
        # A disabled Project default Platform is refused, never replaced.
        self.projects_default(beta.id)
        self.platforms.set_status(beta.id, "disabled", **OPS)
        error = self.refused(self.submit)
        self.assertIn("default_unavailable", error.details())
        self.projects_default(None)
        self.accounts.update_account(self.platform_id, "spare", status="disabled", **OPS)
        error = self.refused(lambda: self.submit(account="spare"))
        self.assertIn("account_disabled", error.details())
        self.accounts.unlink_project(self.project, self.platform_id, "proj", **OPS)
        error = self.refused(self.submit)
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("no_account", error.details())
        self.platforms.revoke_project(self.platform_id, self.project, **OPS)
        error = self.refused(self.execute)
        self.assertIn("none_authorized", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.attempts(), [])
        self.assertEqual(self.sql("SELECT * FROM executions"), [])
        reasons = {e.reason for e in self.audit.events(event="execution.admit", limit=100)}
        self.assertLessEqual({"platform_not_served", "ambiguous", "none_authorized"}, reasons)

    def projects_default(self, platform_id):
        from nest.authz import PlatformCatalog

        PlatformCatalog(self.db).set_project_default(browser(self.owner), self.project, platform_id)

    def test_job_operations_are_scoped_to_project_and_platform(self):
        mine = self.submit().job_id
        theirs = self.submit(token=self.token_outsider, project=self.other).job_id
        for job in (theirs, 99999):
            for rpc in ("GetJobStatus", "CancelJob"):
                with self.subTest(job=job, rpc=rpc):
                    request = (
                        execution_pb2.JobStatusRequest(job_id=job)
                        if rpc == "GetJobStatus"
                        else execution_pb2.CancelJobRequest(job_id=job)
                    )
                    error = self.refused(
                        lambda r=rpc, q=request: getattr(self.stub, r)(
                            q, timeout=10, metadata=self.metadata()
                        )
                    )
                    self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)
        self.assertEqual(self.hpc.calls("scancel"), [])
        # An attempt on another Platform with the same Slurm job ID is another job.
        self.assertIsNone(ExecutionRegistry(self.db).job_owner(uuid.uuid4(), mine))
        # A legacy jobs row reusing my job ID for another Project is older: the
        # registry attempt, the newer record, decides.
        with connect(self.url) as conn:
            conn.execute(
                "INSERT INTO jobs (execution_id, provider_id, kind, status, slurm_job_id, "
                "project_id, submitted_by_user_id, created_at) VALUES "
                "(%s, 'nano', 'batch', 'submitted', %s, %s, %s, now() - interval '1 day')",
                (uuid.uuid4().hex, mine, self.other, self.outsider),
            )
        state = self.stub.GetJobStatus(
            execution_pb2.JobStatusRequest(job_id=mine), timeout=10, metadata=self.metadata()
        ).state
        self.assertEqual(state, "COMPLETED")
        self.stub.CancelJob(
            execution_pb2.CancelJobRequest(job_id=mine), timeout=10, metadata=self.metadata()
        )
        self.assertEqual([c["job_id"] for c in self.hpc.calls("scancel")], [str(mine)])
        [cancel] = [
            e for e in self.audit.events(event="run.cancel", limit=100) if e.outcome == "succeeded"
        ]
        self.assertEqual(cancel.project_id, self.project)


class ModeBBoundaryTests(_Base):
    """Mode B has no verified per-User binding or transport yet: it fails closed."""

    def setUp(self):
        super().setUp()
        self.profile_b = PlatformProfile(
            id="nanob",
            ssh_mode="B",
            login_nodes=(LoginNode(FakeHpc.host, 22),),
            account="legacy-acct",
            workdir=str(self.hpc.base),
            ssh_user="nestop",
        )
        mirrored = self.platforms.sync_environment({"nano": self.profile, "nanob": self.profile_b})
        self.platform_b = mirrored["nanob"]
        self.platforms.grant_project(self.platform_b, self.project, **OPS)
        self.accounts.register_account(self.platform_b, "bacct", **OPS)
        self.accounts.link_project(self.project, self.platform_b, "bacct", modes=["B"], **OPS)
        self.backend_b = SlurmBackend(
            SlurmConfig(
                ssh_host=FakeHpc.host,
                ssh_port=22,
                account="legacy-acct",
                work_root=f"{self.hpc.base}/jobs",
                worker_workdir=str(self.hpc.base),
                ssh_mode="B",
                ssh_user="nestop",
                identity_file="/nonexistent/controller-key",
                known_hosts_file="/nonexistent/known_hosts",
                allowed_hosts=(FakeHpc.host,),
            )
        )

    def stub_b(self, identities=None):
        admission = RegistryAdmission(
            self.db,
            self.backend_b,
            self.profile_b,
            self.platform_b,
            identities=identities,
            audit=self.audit,
        )
        return self.serve(admission, self.backend_b)

    def mode_b_submit(self, stub, **extra):
        return self.submit(stub=stub, x_nest_platform="nanob", **extra)

    def test_without_a_verified_binding_mode_b_is_refused(self):
        error = self.refused(lambda: self.mode_b_submit(self.stub_b()))
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("hpc_binding_unavailable", error.details())
        self.assert_nothing_sent()

    def test_the_controller_identity_is_never_a_mode_b_fallback(self):
        class ControllerAsModeB:
            def resolve(self, principal, platform, mode):
                return TrustedHPCIdentity(
                    HPCIdentity.controller(platform.id), HPCPrincipal("nestop")
                )

        error = self.refused(lambda: self.mode_b_submit(self.stub_b(ControllerAsModeB())))
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("identity_not_allowed", error.details())
        self.assert_nothing_sent()

    def test_a_verified_binding_still_has_no_controller_credential_transport(self):
        member = self.member

        class VerifiedBinding:
            def resolve(self, principal, platform, mode):
                return TrustedHPCIdentity(
                    HPCIdentity.user(platform.id, member, verified_default_account="bacct"),
                    HPCPrincipal("alice", 1001, binding_id="b-1", binding_version=1),
                )

        self.accounts.unlink_project(self.project, self.platform_b, "bacct", **OPS)
        self.accounts.set_native_default(self.project, self.platform_b, True, **OPS)
        stub = self.stub_b(VerifiedBinding())
        error = self.refused(lambda: self.mode_b_submit(stub))
        self.assertIn("mode_b_transport_unavailable", error.details())
        # Resolved to the User's native default, never to a Controller account.
        resolved = [
            e
            for e in self.audit.events(event="slurm_account.resolve", limit=10)
            if e.outcome == "denied"
        ]
        self.assertEqual(resolved, [])
        # A binding bound to another User is refused before any account is chosen.
        outsider = self.outsider

        class StolenBinding(VerifiedBinding):
            def resolve(self, principal, platform, mode):
                return TrustedHPCIdentity(
                    HPCIdentity.user(platform.id, outsider), HPCPrincipal("mallory")
                )

        error = self.refused(lambda: self.mode_b_submit(self.stub_b(StolenBinding())))
        self.assertIn("identity_not_allowed", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.attempts(), [])


class ControllerProcessTests(PostgresTestCase):
    """The real Controller process with NEST_EXECUTION_REGISTRY=required."""

    def test_controller_admits_both_rpcs_through_the_registry_and_recovers(self):
        from test_controller import controller_at_free_port

        url = self.migrated_database()
        db = Database(load_database_config({"NEST_DATABASE_URL": url}))
        db.open()
        self.addCleanup(db.close)
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        hpc = FakeHpc(root)
        identities = IdentityStore(db)
        user = identities.create_user(display_name="member").id
        project = owned_project(ProjectService(db), user, "alpha").id
        session = identities.create_session(
            user,
            kind="cli",
            token_hash=hash_token(secrets.token_urlsafe()),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scope="jobs:run",
        )
        token = secrets.token_urlsafe(32)
        SessionStore(db).issue_access_token(
            session.id, token_hash=hash_token(token), ttl_seconds=600
        )
        # The operator provisions the environment Platform's grant and account
        # explicitly; nothing is inferred from the environment.
        profile = PlatformProfile(
            "default",
            "A",
            (LoginNode(FakeHpc.host),),
            "test-account",
            workdir=str(hpc.base),
            ssh_user="nestop",
        )
        platform_id = PlatformStore(db).sync_environment({"default": profile})["default"]
        PlatformStore(db).grant_project(platform_id, project, **OPS)
        accounts = SlurmAccountStore(db)
        accounts.register_account(platform_id, "proj", **OPS)
        accounts.link_project(project, platform_id, "proj", modes=["A"], default=True, **OPS)
        # An attempt a stopped Controller left without a Slurm job ID.
        sync_platforms(db, {"default": profile}, "default")
        backend = SlurmBackend(SlurmConfig(ssh_host=FakeHpc.host, account="test-account"))
        stale = RegistryAdmission(db, backend, profile, platform_id).admit(
            Principal(user, "cli", frozenset({"jobs:run"})),
            project,
            SubmissionRequest("batch", workdir="/w", script="s"),
            execution_id=uuid.uuid4().hex,
        )
        # It had passed its sbatch fence, so a job may exist.
        self.assertTrue(ExecutionRegistry(db).pass_sbatch_fence(stale.attempt.id))
        with connect(url) as conn:
            conn.execute("UPDATE execution_attempts SET updated_at = now() - interval '1 day'")

        workdir = root / "batch"
        workdir.mkdir()
        (workdir / "hello.sbatch").write_text("#!/bin/bash\necho hello\n")
        metadata = [("authorization", f"Bearer {token}"), ("x-nest-project-id", str(project))]
        settings = {
            **hpc.controller_settings(),
            "NEST_DATABASE_URL": url,
            "NEST_SLURM_SSH_USER": "nestop",
            "NEST_PROVIDER_ALLOWED_PROJECTS": "*",
            "NEST_POLL_INTERVAL": "0.2",
        }
        with controller_at_free_port(**settings) as (_, stub, _address):
            payload = cloudpickle.dumps((lambda value: value * 2, (21,), {}))
            response = stub.Execute(
                execution_pb2.ExecuteRequest(payload=payload), timeout=60, metadata=metadata
            )
            self.assertEqual(cloudpickle.loads(response.result), 42)
            batch = stub.SubmitJob(
                execution_pb2.SubmitJobRequest(workdir=str(workdir), script="hello.sbatch"),
                timeout=60,
                metadata=metadata,
            )
        registry = ExecutionRegistry(db)
        recovered = registry.get_attempt(stale.attempt.id)
        assert recovered is not None
        self.assertEqual(
            (recovered.status, recovered.error_kind), ("unknown", "controller_interrupted")
        )
        executions = registry.list_for_project(project)
        self.assertEqual(len(executions), 3)
        submitted = [
            registry.attempts(e.execution_id, project_id=project)[0]
            for e in executions
            if e.execution_id != stale.execution_id
        ]
        self.assertEqual(
            sorted((a.status, a.slurm_account, a.principal.unix_user) for a in submitted),
            [("submitted", "proj", "nestop"), ("succeeded", "proj", "nestop")],
        )
        self.assertIn(batch.job_id, {a.slurm_job_id for a in submitted})
        self.assertTrue(all("--account=proj" in c["flags"] for c in hpc.calls("sbatch")))
        with connect(url) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM jobs").fetchone(), (0,))
            [started] = conn.execute(
                "SELECT details->>'execution_registry' FROM security_audit_events "
                "WHERE event = 'controller.started'"
            ).fetchall()
        self.assertEqual(started, ("required",))


class ControllerIdentityTests(unittest.TestCase):
    def test_mode_a_identity_comes_from_the_profile_only(self):
        profile = PlatformProfile("p", "A", (LoginNode("h"),), "acct", ssh_user="op")
        platform = mock.Mock(id=uuid.uuid4(), slug="p")
        trusted = ControllerIdentitySource(profile).resolve(
            Principal(uuid.uuid4(), "cli"), platform, "A"
        )
        self.assertEqual(trusted.identity.kind, "controller")
        self.assertEqual(trusted.principal, HPCPrincipal("op"))


class ConfigurationTests(unittest.TestCase):
    BASE: ClassVar[dict[str, str]] = {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "login",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_WORKDIR": "/w",
        "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
        "NEST_CONTROLLER_BIND": "127.0.0.1:50051",
    }

    def load(self, **settings):
        return load_controller_config({**self.BASE, **settings})

    def problems(self, **settings) -> str:
        with self.assertRaises(ConfigError) as caught:
            self.load(**settings)
        return str(caught.exception)

    def test_session_authentication_requires_the_registry_by_default(self):
        config = self.load(NEST_SLURM_SSH_USER="op")
        self.assertEqual((config.auth, config.execution_registry), ("session", "required"))
        self.assertEqual(config.summary()["execution_registry"], "required")
        self.assertIn("needs the operator's UNIX user", self.problems())

    def test_legacy_is_explicit_and_mode_a_only(self):
        config = self.load(NEST_EXECUTION_REGISTRY="legacy")
        self.assertEqual(config.execution_registry, "legacy")
        self.assertIsNone(build_admission(config, mock.Mock(), mock.Mock(), mock.Mock()))
        problems = self.problems(
            NEST_EXECUTION_REGISTRY="legacy",
            NEST_SLURM_SSH_MODE="B",
            NEST_SLURM_SSH_USER="op",
            NEST_SSH_KNOWN_HOSTS_DATA="login ssh-ed25519 AAAA",
            NEST_SSH_PRIVATE_KEY="-----BEGIN OPENSSH " + "PRIVATE KEY-----\nx\n",
        )
        self.assertIn("Mode B never falls back", problems)

    def test_without_session_authentication_only_legacy_exists(self):
        config = self.load(NEST_CONTROLLER_AUTH="none")
        self.assertEqual(config.execution_registry, "legacy")
        problems = self.problems(NEST_CONTROLLER_AUTH="none", NEST_EXECUTION_REGISTRY="required")
        self.assertIn("needs NEST_CONTROLLER_AUTH=session", problems)
        self.assertIn("must be one of", self.problems(NEST_EXECUTION_REGISTRY="sometimes"))


class InterconnectPersistenceTests(_Base):
    """The Controller stores each final attempt's interconnect preflight report once."""

    def configure(self, *, preflight="warn"):
        shape = JobShapePolicy(
            memory_per_gpu_mb=1024,
            interconnect_preflight=preflight,
        )
        self.backend = SlurmBackend(
            dataclasses.replace(self.backend.config, shape=shape, platform_id="nano")
        )
        self.admission = RegistryAdmission(
            self.db, self.backend, self.profile, self.platform_id, audit=self.audit
        )
        self.stub = self.serve(self.admission)

    def call(self, func=lambda: 42, *, rpc="Execute", **fields):
        request = execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((func, (), {})), **fields)
        response = getattr(self.stub, rpc)(request, timeout=60, metadata=self.metadata())
        return cloudpickle.loads(response.result)

    def attempt_dir(self, attempt) -> Path:
        return (
            self.hpc.base
            / "jobs"
            / attempt["execution_id"]
            / "attempts"
            / str(attempt["attempt_number"])
        )

    def assert_recorded(self, attempt, status, node_count, reason_code=None):
        self.assertEqual(attempt["interconnect_status"], status)
        self.assertEqual(attempt["interconnect_node_count"], node_count)
        self.assertIsNotNone(attempt["interconnect_recorded_at"])
        if reason_code is not None:
            self.assertEqual(
                attempt["interconnect_reason"], interconnect.REASON_PHRASES[reason_code]
            )
        report = attempt["interconnect_report"]
        self.assertIsInstance(report, dict)
        self.assertEqual(report["status"], status)
        self.assertEqual(report["node_count"], node_count)
        self.assertIn(report["reason"], interconnect.REASON_PHRASES.values())
        self.assertIn(report["reason_code"], interconnect.REASON_STATUS)
        if reason_code is not None:
            self.assertEqual(report["reason_code"], reason_code)
        return report

    def test_single_process_gpu_attempt_stores_its_report(self):
        self.configure()
        self.assertEqual(self.call(gpu=1), 42)
        [attempt] = self.attempts()
        self.assertEqual((attempt["status"], attempt["error_kind"]), ("succeeded", None))
        report = self.assert_recorded(attempt, "PASS", 1, "all_passed")
        self.assertEqual(report["mode"], "warn")
        self.assertEqual(report["platform_id"], "nano")
        self.assertEqual(report["slurm_job_id"], str(attempt["slurm_job_id"]))
        self.assertEqual(report["nodes"][0]["node"], 0)
        self.assertEqual(report["nodes"][0]["gpu"]["visible"], ["0"])
        self.assertEqual(report["nodes"][0]["gpu"]["expected"], 1)
        self.assertEqual(report["nodes"][0]["gpu"]["count"], 1)
        self.assertEqual(report["nodes"][0]["gpu"]["models"], ["NVIDIA H100 80GB HBM3"])
        worker = self.sbatch_calls()[-1]
        self.assertEqual(worker["args"][7:], ["", "warn", "60", "nano"])
        self.assertTrue((self.attempt_dir(attempt) / "interconnect.json").is_file())

    def test_cpu_only_attempt_stores_a_skipped_report(self):
        self.configure()
        self.assertEqual(self.call(), 42)
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "succeeded")
        report = self.assert_recorded(attempt, "SKIPPED", 0, "skipped_cpu_only")
        self.assertEqual(report["nodes"], [])
        self.assertEqual(report["reason"], "CPU-only call")

    def test_single_node_distributed_gpu_attempt_stores_one_node_report(self):
        self.configure()
        self.hpc.gpu_diagnostics(gpu_count=2)
        result = self.call(lambda: 42, rpc="ExecuteDistributed", gpu=2, nodes=1)
        self.assertEqual(result, 42)
        [attempt] = self.attempts()
        report = self.assert_recorded(attempt, "PASS", 1, "all_passed")
        self.assertEqual(report["nodes"][0]["gpu"]["visible"], ["0", "1"])
        self.assertEqual(report["nodes"][0]["gpu"]["count"], 2)
        worker = self.sbatch_calls()[-1]
        self.assertEqual(worker["args"][7:], ["distributed", "warn", "60", "nano"])

    def test_multi_node_gpu_attempt_stores_both_nodes(self):
        self.configure()
        self.hpc.gpu_diagnostics(gpu_count=2)
        self.hpc.fabric(
            {
                "mlx5_0": ("4: ACTIVE", "InfiniBand"),
                "mlx5_1": ("4: ACTIVE", "Ethernet"),
                "mlx5_3": ("4: ACTIVE", "InfiniBand"),
            },
            verbs=["mlx5_0", "mlx5_1", "mlx5_3"],
        )
        result = self.call(lambda: 42, rpc="ExecuteDistributed", gpu=2, nodes=2)
        self.assertEqual(result, 42)
        [attempt] = self.attempts()
        report = self.assert_recorded(attempt, "PASS", 2, "all_passed")
        self.assertEqual([node["node"] for node in report["nodes"]], [0, 1])
        self.assertEqual(
            [node["status"] for node in report["nodes"]],
            ["PASS", "PASS"],
        )
        self.assertTrue(all(node["checks"]["fabric"] == "PASS" for node in report["nodes"]))
        self.assertEqual(report["reason"], interconnect.REASON_PHRASES["all_passed"])
        self.assertEqual(report["reason_code"], "all_passed")
        self.assertTrue(
            all(
                node["reason"] == interconnect.REASON_PHRASES["all_passed"]
                and node["reason_code"] == "all_passed"
                for node in report["nodes"]
            )
        )

    def test_fail_mode_refusal_stores_the_report_and_starts_no_function(self):
        self.configure(preflight="fail")
        self.hpc.gpu_diagnostics(ecc_uncorrected=1)
        marker = self.hpc.base.parent / "function-started"

        def guarded():
            from pathlib import Path

            Path(str(marker)).write_text("yes")
            return 42

        result = self.call(guarded, gpu=1)
        self.assertEqual(result["type"], "nest.interconnect.InterconnectPreflightError")
        self.assertFalse(marker.exists())
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["slurm_state"], attempt["error_kind"]),
            ("failed", "COMPLETED", "remote_application_error"),
        )
        report = self.assert_recorded(attempt, "WARN", 1, "ecc_uncorrected")
        self.assertEqual(report["mode"], "fail")
        self.assertEqual(report["nodes"][0]["ecc"]["uncorrected"], 1)
        self.assertEqual(report["nodes"][0]["checks"]["ecc"], "WARN")
        worker = self.sbatch_calls()[-1]
        self.assertEqual(worker["args"][7:], ["", "fail", "60", "nano"])
        output = self.hpc.job_output(worker["job_id"])
        self.assertIn("no function was started", output)
        self.assertEqual(self.hpc.job_state(worker["job_id"]), "COMPLETED")

    def test_failed_application_attempt_stores_its_report(self):
        self.configure()

        def failing():
            raise RuntimeError("application failure")

        result = self.call(failing, gpu=1)
        self.assertEqual(result["type"], "builtins.RuntimeError")
        [attempt] = self.attempts()
        self.assertEqual(
            (attempt["status"], attempt["error_kind"]),
            ("failed", "remote_application_error"),
        )
        self.assert_recorded(attempt, "PASS", 1, "all_passed")

    def test_a_missing_report_leaves_the_attempt_unset_and_is_never_backfilled(self):
        self.configure()
        with mock.patch.object(SlurmBackend, "read_interconnect", return_value=None):
            self.assertEqual(self.call(gpu=1), 42)
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "succeeded")
        self.assertIsNone(attempt["interconnect_report"])
        self.assertIsNone(attempt["interconnect_status"])
        self.assertIsNone(attempt["interconnect_reason"])
        self.assertIsNone(attempt["interconnect_node_count"])
        self.assertIsNone(attempt["interconnect_recorded_at"])
        # The worker did write a report in this fake; a settled attempt with none
        # recorded is still never backfilled by a later query or sweep.
        state = self.stub.GetJobStatus(
            execution_pb2.JobStatusRequest(job_id=attempt["slurm_job_id"]),
            timeout=30,
            metadata=self.metadata(),
        ).state
        self.assertEqual(state, "COMPLETED")
        self.admission.settle(timedelta(0))
        [later] = self.attempts()
        self.assertIsNone(later["interconnect_report"])

    def test_an_unreadable_report_is_best_effort_and_leaves_the_attempt_unset(self):
        self.configure()
        with (
            mock.patch.object(
                SlurmBackend,
                "read_interconnect",
                side_effect=interconnect.InterconnectUnreadableError("not readable"),
            ),
            self.assertLogs("nest.admission", level="WARNING") as logs,
        ):
            self.assertEqual(self.call(gpu=1), 42)
        self.assertTrue(any("not recorded" in line for line in logs.output))
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "succeeded")
        self.assertIsNone(attempt["interconnect_report"])

    def test_a_malformed_report_is_best_effort_and_leaves_the_attempt_unset(self):
        self.configure()
        original = SlurmBackend.wait_result

        def corrupt(backend, job_id, job_dir, *args, **kwargs):
            result = original(backend, job_id, job_dir, *args, **kwargs)
            (Path(job_dir) / "interconnect.json").write_bytes(b"{not json")
            return result

        with (
            mock.patch.object(SlurmBackend, "wait_result", autospec=True, side_effect=corrupt),
            self.assertLogs("nest.admission", level="WARNING") as logs,
        ):
            self.assertEqual(self.call(gpu=1), 42)
        self.assertTrue(any("not recorded" in line for line in logs.output))
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "succeeded")
        self.assertIsNone(attempt["interconnect_report"])

    def test_a_deeply_nested_report_is_best_effort_and_changes_nothing_else(self):
        self.configure()
        nested = b'{"a":' * 10000 + b"1" + b"}" * 10000
        with (
            mock.patch.object(SlurmBackend, "read_interconnect", return_value=nested),
            self.assertLogs("nest.admission", level="WARNING") as logs,
        ):
            self.assertEqual(self.call(gpu=1), 42)
        self.assertTrue(
            any("error=InvalidInterconnectReport" in line for line in logs.output),
            logs.output,
        )
        self.assertFalse(any("nested" in line or "depth" in line for line in logs.output))
        [attempt] = self.attempts()
        self.assertEqual((attempt["status"], attempt["error_kind"]), ("succeeded", None))
        self.assertIsNone(attempt["interconnect_report"])
        self.assertIsNone(attempt["interconnect_status"])

        def get_execution():
            return self.stub.GetExecution(
                execution_pb2.ExecutionRef(execution_id=attempt["execution_id"]),
                timeout=30,
                metadata=self.metadata(),
            )

        status = get_execution()
        self.assertEqual(status.state, "SUCCEEDED")
        self.assertEqual(status.interconnect.status, "")
        self.admission.settle(timedelta(0))
        settled = get_execution()
        self.assertEqual(settled.state, "SUCCEEDED")
        self.assertEqual(settled.interconnect.status, "")
        self.assertEqual(self.attempts(), [attempt])

    def test_a_deeply_nested_report_leaves_settlement_and_get_execution_unchanged(self):
        self.configure()
        patcher = mock.patch.object(RegistryAdmission, "completed", autospec=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        nested = b'{"a":' * 10000 + b"1" + b"}" * 10000
        with (
            mock.patch.object(SlurmBackend, "read_interconnect", return_value=nested),
            self.assertLogs("nest.admission", level="WARNING") as logs,
        ):
            self.assertEqual(self.call(gpu=1), 42)
            [pending] = self.attempts()
            self.assertEqual(pending["status"], "submitted")
            self.admission.settle(timedelta(0))
        self.assertTrue(
            any("error=InvalidInterconnectReport" in line for line in logs.output),
            logs.output,
        )
        [attempt] = self.attempts()
        self.assertEqual((attempt["status"], attempt["error_kind"]), ("succeeded", None))
        self.assertIsNone(attempt["interconnect_report"])
        status = self.stub.GetExecution(
            execution_pb2.ExecutionRef(execution_id=attempt["execution_id"]),
            timeout=30,
            metadata=self.metadata(),
        )
        self.assertEqual((status.state, status.interconnect.status), ("SUCCEEDED", ""))

    def test_a_collection_exception_is_logged_by_type_only_and_changes_nothing(self):
        self.configure()
        with (
            mock.patch.object(
                ExecutionRegistry,
                "record_interconnect",
                side_effect=RuntimeError("CANARY-MESSAGE /secret/path"),
            ),
            self.assertLogs("nest.admission", level="WARNING") as logs,
        ):
            self.assertEqual(self.call(gpu=1), 42)
        joined = "\n".join(logs.output)
        self.assertIn("error=RuntimeError", joined)
        self.assertNotIn("CANARY", joined)
        self.assertNotIn("/secret/path", joined)
        [attempt] = self.attempts()
        self.assertEqual((attempt["status"], attempt["error_kind"]), ("succeeded", None))
        self.assertIsNone(attempt["interconnect_report"])
        status = self.stub.GetExecution(
            execution_pb2.ExecutionRef(execution_id=attempt["execution_id"]),
            timeout=30,
            metadata=self.metadata(),
        )
        self.assertEqual((status.state, status.interconnect.status), ("SUCCEEDED", ""))

    def _two_pending_attempts(self) -> tuple[dict[str, Any], dict[str, Any]]:
        patcher = mock.patch.object(RegistryAdmission, "completed", autospec=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(self.call(gpu=1), 42)
        self.assertEqual(self.call(gpu=1), 42)
        first, second = self.attempts()
        self.assertEqual([first["status"], second["status"]], ["submitted", "submitted"])
        return first, second

    def _assert_settle_batch(self, first: dict[str, Any], second: dict[str, Any]) -> None:
        attempts = self.attempts()
        self.assertEqual(
            [(attempt["status"], attempt["error_kind"]) for attempt in attempts],
            [("succeeded", None), ("succeeded", None)],
        )
        by_execution = {attempt["execution_id"]: attempt for attempt in attempts}
        failed_collection = by_execution[first["execution_id"]]
        self.assertIsNone(failed_collection["interconnect_report"])
        self.assertIsNone(failed_collection["interconnect_status"])
        collected = by_execution[second["execution_id"]]
        self.assertEqual(collected["interconnect_status"], "PASS")
        self.assertEqual(collected["interconnect_report"]["status"], "PASS")
        states = {}
        for attempt in (first, second):
            status = self.stub.GetExecution(
                execution_pb2.ExecutionRef(execution_id=attempt["execution_id"]),
                timeout=30,
                metadata=self.metadata(),
            )
            states[attempt["execution_id"]] = (status.state, status.interconnect.status)
        self.assertEqual(
            states,
            {
                first["execution_id"]: ("SUCCEEDED", ""),
                second["execution_id"]: ("SUCCEEDED", "PASS"),
            },
        )

    def test_a_deeply_nested_report_does_not_stop_the_rest_of_the_settle_batch(self):
        self.configure()
        first, second = self._two_pending_attempts()
        nested = b'{"a":' * 10000 + b"1" + b"}" * 10000
        original = SlurmBackend.read_interconnect

        def read(backend, job_dir):
            if first["execution_id"] in str(job_dir):
                return nested
            return original(backend, job_dir)

        with (
            mock.patch.object(SlurmBackend, "read_interconnect", autospec=True, side_effect=read),
            self.assertLogs("nest.admission", level="WARNING") as logs,
        ):
            self.assertEqual(self.admission.settle(timedelta(0)), 2)
        joined = "\n".join(logs.output)
        self.assertIn("error=InvalidInterconnectReport", joined)
        self.assertNotIn("nested", joined)
        self.assertNotIn("depth", joined)
        self._assert_settle_batch(first, second)

    def test_an_unexpected_collection_error_does_not_stop_the_rest_of_the_settle_batch(self):
        self.configure()
        first, second = self._two_pending_attempts()
        original = ExecutionRegistry.record_interconnect

        def record(registry, attempt_id, raw):
            if attempt_id == first["id"]:
                raise RuntimeError("CANARY-MESSAGE /secret/path")
            return original(registry, attempt_id, raw)

        with (
            mock.patch.object(
                ExecutionRegistry, "record_interconnect", autospec=True, side_effect=record
            ),
            self.assertLogs("nest.admission", level="WARNING") as logs,
        ):
            self.assertEqual(self.admission.settle(timedelta(0)), 2)
        joined = "\n".join(logs.output)
        self.assertIn("error=RuntimeError", joined)
        self.assertNotIn("CANARY", joined)
        self.assertNotIn("/secret/path", joined)
        self._assert_settle_batch(first, second)

    def test_a_tampered_report_never_stores_hostnames_nccl_values_or_image_paths(self):
        self.configure()
        original = SlurmBackend.wait_result

        def tamper(backend, job_id, job_dir, *args, **kwargs):
            result = original(backend, job_id, job_dir, *args, **kwargs)
            path = Path(job_dir) / "interconnect.json"
            report = json.loads(path.read_text())
            report.update(
                image="/CANARY-IMAGE/secret/image.sif",
                mode="/CANARY-MODE",
                platform_id="NCCL_DEBUG=CANARY",
                slurm_job_id="nvidia-smi: CANARY",
                image_sha256="/CANARY-SHA",
                started_at="NCCL_DEBUG=CANARY",
                finished_at="nvidia-smi: CANARY",
                recorded_at="/CANARY-TIME",
                reason="/CANARY-REASON",
                reason_code="/CANARY-CODE",
            )
            node = report["nodes"][0]
            node.update(
                hostname="CANARY-HOST",
                interfaces=["CANARY-IFACE"],
                started_at="NCCL_DEBUG=CANARY",
                finished_at="nvidia-smi: CANARY",
                devices=["/CANARY-DEVICE"],
                hcas=[
                    {
                        "name": "NCCL_DEBUG=CANARY",
                        "ports": [
                            {
                                "port": "/CANARY-PORT",
                                "state": "nvidia-smi: CANARY",
                                "link_layer": "NCCL_DEBUG=CANARY",
                                "rate": "/CANARY-RATE",
                            }
                        ],
                    }
                ],
                nccl_env={"NCCL_DEBUG": "CANARY-NCCL-VALUE", "/CANARY-NCCL": "x"},
                reason="/CANARY-NODE-REASON",
                reason_code="/CANARY-NODE-CODE",
            )
            node["nvlink"]["topology"] = ["CANARY-TOPOLOGY"]
            node["verbs"]["devices"] = ["nvidia-smi: CANARY"]
            node["gpu"].update(
                visible=["/CANARY-VISIBLE"],
                driver="NCCL_DEBUG=CANARY",
                cuda="/CANARY-CUDA",
                models=["/CANARY-MODEL", "NVIDIA H100 80GB HBM3"],
                names=["NCCL_DEBUG=CANARY"],
            )
            node["libraries"] = {
                "libnccl.so.2": {"loaded": True, "version": "/CANARY-VERSION"},
                "libibverbs.so.1": {
                    "loaded": True,
                    "providers": ["NCCL_DEBUG=CANARY"],
                },
                "/CANARY-LIBRARY": {"loaded": True},
            }
            node["checks"]["/CANARY-CHECK"] = "PASS"
            path.write_text(json.dumps(report))
            return result

        with mock.patch.object(SlurmBackend, "wait_result", autospec=True, side_effect=tamper):
            self.assertEqual(self.call(gpu=1), 42)
        [attempt] = self.attempts()
        report = self.assert_recorded(attempt, "PASS", 1, "all_passed")
        self.assertEqual(report["nodes"][0]["nccl_env"], ["NCCL_DEBUG"])
        self.assertEqual(report["nodes"][0]["gpu"]["models"][-1], "NVIDIA H100 80GB HBM3")
        self.assertGreater(report["dropped_values"], 0)
        stored_text = json.dumps(attempt["interconnect_report"])
        self.assertEqual(attempt["interconnect_status"], "PASS")
        serialized_attempt = json.dumps(attempt, default=str)
        status = self.stub.GetExecution(
            execution_pb2.ExecutionRef(execution_id=attempt["execution_id"]),
            timeout=30,
            metadata=self.metadata(),
        )
        serialized_status = status.SerializeToString().decode("utf-8", "ignore")
        for canary in ("CANARY", "hostname", "interfaces", "topology"):
            self.assertNotIn(canary, stored_text)
            self.assertNotIn(canary, serialized_attempt)
            self.assertNotIn(canary, serialized_status)
        self.assertEqual(status.interconnect.reason_code, "all_passed")
        self.assertEqual(list(status.interconnect.nodes[0].nccl_env), ["NCCL_DEBUG"])

    def test_a_tampered_report_is_revalidated_before_storage(self):
        self.configure()
        original = SlurmBackend.wait_result

        def tamper(backend, job_id, job_dir, *args, **kwargs):
            result = original(backend, job_id, job_dir, *args, **kwargs)
            path = Path(job_dir) / "interconnect.json"
            report = json.loads(path.read_text())
            report["reason"] = "SECRET-SENTINEL top level"
            report["nodes"][0]["reason"] = "SECRET-SENTINEL node"
            report["secret"] = "SECRET-SENTINEL extra"
            path.write_text(json.dumps(report))
            return result

        with mock.patch.object(SlurmBackend, "wait_result", autospec=True, side_effect=tamper):
            self.assertEqual(self.call(gpu=1), 42)
        [attempt] = self.attempts()
        report = self.assert_recorded(attempt, "PASS", 1, "all_passed")
        self.assertEqual(report["reason"], interconnect.REASON_PHRASES["all_passed"])
        self.assertEqual(report["reason_code"], "all_passed")
        self.assertEqual(report["nodes"][0]["reason"], interconnect.REASON_PHRASES["all_passed"])
        self.assertEqual(report["nodes"][0]["reason_code"], "all_passed")
        self.assertNotIn("SECRET-SENTINEL", json.dumps(attempt, default=str))


if __name__ == "__main__":
    unittest.main()
