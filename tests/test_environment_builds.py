"""Each attempt's environment build as its own recorded step (#288).

Against a real PostgreSQL and the `FakeHpc` login node, through the real gRPC
`SubmitExecution` and the Console's auth listener (as `test_console_executions.py`):
a fresh build, a cache hit, a build that Slurm fails, a build seen running, the
migration's transition rules, and who may read the build log.
"""

import json
import shutil
import socket
import time
import uuid
from typing import Any, cast
from unittest import mock

import grpc
import psycopg
from test_console_executions import _ConsoleExecutionsBase, _ExecutionsBrowserBase
from test_detached import payload
from test_registry_admission import browser

from nest import _logging
from nest.auth.executions_api import ExecutionConsole
from nest.authz import AccessDeniedError, Principal
from nest.backends.slurm import (
    BUILD_NODE_FAILED_REASON,
    OPERATOR_SIDE_BUILD_REASON,
    operator_side_build_message,
)
from nest.client import _controller_error
from nest.db import ExecutionRegistry
from nest.errors import SlurmJobError
from nest.execution import ExecutionStatus
from nest.proto import execution_pb2

PYPROJECT = b'[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.10"\n'
LOCK = b"version = 1\n"


class _BuildBase(_ConsoleExecutionsBase):
    def submit_env(self, user_id, pyproject=PYPROJECT) -> str:
        request = execution_pb2.ExecuteRequest(payload=payload())
        request.environment.CopyFrom(
            execution_pb2.EnvironmentFiles(pyproject_toml=pyproject, uv_lock=LOCK)
        )
        status = self.stub.SubmitExecution(
            request,
            timeout=30,
            metadata=self.metadata(self.token(user_id), x_nest_idempotency_key=uuid.uuid4().hex),
        )
        return status.execution_id

    def finish(self, execution_id) -> None:
        self.idle()
        self.get(execution_id)

    def build_of(self, execution_id) -> dict:
        [attempt] = self.ok("GET", self.path(execution_id), self.member)["attempts"]
        return attempt["environment_build"]

    def wait_for_signals(self, logs, *expected, timeout=30.0) -> None:
        """Waits until the monitor's `nest.signal` lines (#114) include `expected`."""
        deadline = time.monotonic() + timeout
        written: list[str] = []
        while time.monotonic() < deadline:
            written = [r.getMessage() for r in logs.records]
            if all(line in written for line in expected):
                return
            time.sleep(0.05)
        self.fail(f"signals {expected} not written; got {written}")

    def wait_for_state(self, execution_id, state, timeout=30.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rows = self.sql(
                "SELECT b.* FROM attempt_environment_builds b "
                "JOIN execution_attempts a ON a.id = b.attempt_id WHERE a.execution_id = %s",
                execution_id,
            )
            if rows and rows[0]["state"] == state:
                return rows
            time.sleep(0.05)
        self.fail(f"the build never became {state}")


class BuildStepTests(_BuildBase):
    def test_a_fresh_build_then_a_cache_hit(self):
        first = self.submit_env(self.member)
        self.finish(first)
        build = self.build_of(first)
        self.assertEqual((build["source"], build["state"]), ("build", "succeeded"))
        self.assertIsInstance(build["slurm_job_id"], int)
        self.assertRegex(build["environment_id"], r"^[0-9a-f]{64}$")
        self.assertIsNotNone(build["queued_at"])
        self.assertIsNotNone(build["finished_at"])
        self.assertIsNone(build["failure_reason"])
        # The build job is its own Slurm job, not the worker's.
        [attempt] = self.ok("GET", self.path(first), self.member)["attempts"]
        self.assertNotEqual(attempt["slurm_job_id"], build["slurm_job_id"])
        # GetExecution exposes the same step.
        status = self.get(first)
        self.assertEqual(status.state, "SUCCEEDED")
        self.assertTrue(status.HasField("environment_build"))
        self.assertEqual(
            (status.environment_build.source, status.environment_build.state),
            ("build", "succeeded"),
        )
        self.assertEqual(status.environment_build.slurm_job_id, build["slurm_job_id"])
        self.assertTrue(status.environment_build.finished_at)

        # The same environment again: ready already, no build job.
        builds = len(self.sbatch_calls())
        second = self.submit_env(self.member)
        self.finish(second)
        hit = self.build_of(second)
        self.assertEqual((hit["source"], hit["state"]), ("cache_hit", "succeeded"))
        self.assertIsNone(hit["slurm_job_id"])
        self.assertIsNone(hit["started_at"])
        self.assertEqual(hit["environment_id"], build["environment_id"])
        self.assertEqual(len(self.sbatch_calls()), builds + 1)  # only the worker
        reply = self.get(second).environment_build
        self.assertEqual((reply.source, reply.slurm_job_id, reply.started_at), ("cache_hit", 0, ""))

    def test_a_build_slurm_fails_is_recorded_with_its_reason(self):
        self.hpc.hold_jobs("FAILED")
        execution_id = self.submit_env(self.member)
        self.finish(execution_id)
        build = self.build_of(execution_id)
        self.assertEqual((build["source"], build["state"]), ("build", "failed"))
        self.assertIsNotNone(build["finished_at"])
        self.assertIn(f"Environment build {build['slurm_job_id']} failed", build["failure_reason"])
        status = self.get(execution_id)
        self.assertEqual(status.state, "FAILED")
        self.assertEqual(status.environment_build.state, "failed")
        self.assertIn("FAILED", status.environment_build.failure_reason)
        # The worker was never submitted, and the build job is not the attempt's (#298).
        self.assertEqual(len(self.sbatch_calls()), 1)
        [attempt] = self.ok("GET", self.path(execution_id), self.member)["attempts"]
        self.assertEqual((attempt["slurm_job_id"], attempt["slurm_state"]), (None, None))
        self.assertEqual(status.slurm_job_id, 0)
        # Slurm never ran the held script, so there is no log to explain it.
        self.assertIsNone(build["log_tail"])
        self.assertEqual(status.environment_build.log_tail, "")

    def test_a_failed_build_explains_itself_to_who_may_read_the_output(self):
        # #234: the end of the build log, sanitized, kept with the build.
        (self.hpc.bin / "uv").write_text(
            "#!/bin/sh\n"
            'echo "error: no solution for demo==9 from $UV_PROJECT_ENVIRONMENT" >&2\n'
            "echo 'fatal: https://nest:hunter2@git.example/x' >&2\n"
            "exit 2\n"
        )
        with self.assertLogs("nest.signal", "INFO") as logs:
            execution_id = self.submit_env(self.member)
            self.finish(execution_id)
            # The User's own dependencies: user-side, never the operator's alert.
            self.wait_for_signals(
                logs,
                "signal env_build outcome=failed side=user",
                "signal remote_call outcome=failed cause=environment_build",
            )
        build = self.build_of(execution_id)
        self.assertEqual((build["source"], build["state"]), ("build", "failed"))
        self.assertIsInstance(build["slurm_job_id"], int)
        tail = build["log_tail"]
        self.assertIn("error: no solution for demo==9", tail)
        self.assertIn("uv sync failed with exit status 2", tail)
        self.assertNotIn(str(self.hpc.base), tail)
        self.assertNotIn("hunter2", tail)
        # #298: the attempt never names the build job as its own.
        [attempt] = self.ok("GET", self.path(execution_id), self.member)["attempts"]
        self.assertEqual(attempt["state"], "FAILED")
        self.assertEqual((attempt["slurm_job_id"], attempt["slurm_state"]), (None, None))
        self.assertIsNone(attempt["submitted_at"])
        # The recorded error is the message alone, shown only to who may read the
        # run's output (#338).
        self.assertNotIn("no solution", attempt["error_message"])
        self.assertEqual(
            self.sql(
                "SELECT count(*) AS n FROM execution_attempt_accounting c "
                "JOIN execution_attempts a ON a.id = c.attempt_id WHERE a.execution_id = %s",
                execution_id,
            )[0]["n"],
            0,
        )
        mine = self.get(execution_id)
        self.assertEqual(mine.slurm_job_id, 0)
        self.assertEqual(mine.environment_build.log_tail, tail)
        self.assertEqual(
            self.get(execution_id, self.token(self.admin)).environment_build.log_tail, tail
        )
        # A viewer may see the run, not its output: the build's state, not its log.
        seen = self.get(execution_id, self.token(self.viewer)).environment_build
        self.assertEqual((seen.state, seen.slurm_job_id), ("failed", build["slurm_job_id"]))
        self.assertEqual(seen.log_tail, "")
        # The Console's run page decides the same (#338): every role sees the
        # build's state and reason, only who may read the output its log.
        other = self.identities.create_user(display_name="other").id
        self.projects.add_member(browser(self.owner), self.project, other, "member")
        for user, shown in (
            (self.member, tail),
            (self.owner, tail),
            (self.admin, tail),
            (other, None),
            (self.viewer, None),
        ):
            with self.subTest(user=user):
                [attempt] = self.ok("GET", self.path(execution_id), user)["attempts"]
                step = attempt["environment_build"]
                self.assertEqual((step["state"], step["log_tail"]), ("failed", shown))
                self.assertEqual(step["slurm_job_id"], build["slurm_job_id"])
                # Its failure reason is free-form text too (#338).
                reason = step["failure_reason"]
                self.assertEqual(reason, build["failure_reason"] if shown else None)
                self.assertEqual(
                    self.get(execution_id, self.token(user)).environment_build.failure_reason,
                    reason or "",
                )

    def test_an_operator_side_failure_is_withheld_from_members_only(self):
        # #427: a node without apptainer. Its log names the node and the Platform
        # settings; a member sees an operator-side failure with the execution ID.
        if shutil.which("apptainer"):
            self.skipTest("a real apptainer is on PATH")
        (self.hpc.bin / "apptainer").unlink()
        host = socket.gethostname()
        with self.assertLogs("nest.signal", "INFO") as logs:
            execution_id = self.submit_env(self.member)
            self.finish(execution_id)
            # #114: counted as operator-side, from the recorded reason, with no node name.
            self.wait_for_signals(logs, "signal env_build outcome=failed side=operator")
        self.assertNotIn(host, "\n".join(r.getMessage() for r in logs.records))
        message = operator_side_build_message(execution_id)
        # Stored as it was: the operator's detail is redacted only when answered.
        [row] = self.wait_for_state(execution_id, "failed")
        self.assertIn(f"apptainer not found on {host}", row["log_tail"])
        self.assertIn("NEST_SLURM_ENV_BUILD_APPTAINER", row["log_tail"])
        # Attributed from Slurm's exit status 4, in the reason the Controller wrote.
        self.assertTrue(row["failure_reason"].endswith(OPERATOR_SIDE_BUILD_REASON))

        def hidden(text):
            self.assertNotIn(host, text or "")
            self.assertNotIn("NEST_", text or "")
            self.assertNotIn("ENV_BUILD", text or "")

        for user in (self.member, self.owner):
            with self.subTest(user=user, via="GetExecution"):
                status = self.get(execution_id, self.token(user))
                self.assertEqual(status.state, "FAILED")
                self.assertEqual(status.error_message, message)
                self.assertEqual(status.environment_build.failure_reason, message)
                self.assertEqual(status.environment_build.log_tail, "")
                self.assertIn(execution_id, status.error_message)
                hidden(str(status))
                # The SDK's status() is the same answer.
                sdk = ExecutionStatus.from_proto(status)
                self.assertEqual((sdk.error_message, sdk.build_log_tail), (message, None))
            with self.subTest(user=user, via="Console"):
                detail = self.ok("GET", self.path(execution_id), user)
                [attempt] = detail["attempts"]
                self.assertEqual(detail["execution"]["error_message"], message)
                self.assertEqual(attempt["error_message"], message)
                step = attempt["environment_build"]
                self.assertEqual((step["state"], step["log_tail"]), ("failed", None))
                self.assertEqual(step["failure_reason"], message)
                self.assertEqual(step["slurm_job_id"], row["slurm_job_id"])
                hidden(json.dumps(detail))

        # A Platform administrator still sees the node, the settings and the job.
        self.identities.grant_platform_role(self.owner, operator="tests", reason="#427")
        status = self.get(execution_id, self.token(self.owner))
        self.assertIn(f"apptainer not found on {host}", status.environment_build.log_tail)
        self.assertIn("NEST_SLURM_ENV_BUILD_APPTAINER", status.environment_build.log_tail)
        self.assertIn(f"Environment build {row['slurm_job_id']} failed", status.error_message)
        [attempt] = self.ok("GET", self.path(execution_id), self.owner)["attempts"]
        self.assertIn(host, attempt["environment_build"]["log_tail"])
        self.assertIn(
            f"Environment build {row['slurm_job_id']}",
            attempt["environment_build"]["failure_reason"],
        )
        # #430 with #427: a platform admin who is a Viewer gets both log tabs, and
        # the run detail still shows no failure reason or log tail (output-gated);
        # a platform admin who submitted the run gets the full operator detail.
        self.identities.grant_platform_role(self.viewer, operator="tests", reason="#430")
        detail = self.ok("GET", self.path(execution_id), self.viewer)
        self.assertEqual(
            (detail["permissions"]["read_worker_log"], detail["permissions"]["build_log"]),
            (True, True),
        )
        [attempt] = detail["attempts"]
        self.assertIsNone(detail["execution"]["error_message"])
        self.assertIsNone(attempt["error_message"])
        step = attempt["environment_build"]
        self.assertEqual((step["failure_reason"], step["log_tail"]), (None, None))
        hidden(json.dumps(detail))
        self.identities.grant_platform_role(self.member, operator="tests", reason="#430")
        [attempt] = self.ok("GET", self.path(execution_id), self.member)["attempts"]
        self.assertIn(host, attempt["environment_build"]["log_tail"])

        # A synchronous call: the error and the SDK exception carry only the message.
        request = execution_pb2.ExecuteRequest(payload=payload())
        request.environment.CopyFrom(
            execution_pb2.EnvironmentFiles(pyproject_toml=PYPROJECT, uv_lock=LOCK)
        )
        with self.assertRaises(grpc.RpcError) as caught:
            self.stub.Execute(request, timeout=60, metadata=self.metadata(self.token(self.member)))
        call = caught.exception
        assert isinstance(call, grpc.Call)
        trailing = dict(call.trailing_metadata() or ())
        sync_id = trailing["nest-execution-id"]
        self.assertEqual(call.details(), operator_side_build_message(sync_id))
        exc = _controller_error(call, "nest.example:443", 60.0)
        self.assertIsInstance(exc, SlurmJobError)
        self.assertIn(sync_id, str(exc))
        hidden(str(exc))

    def test_a_node_that_cannot_run_builds_is_withheld_from_members_only(self):
        # #435: exit status 9, here because the node can't lock files in the work directory.
        (self.hpc.bin / "flock").write_text("#!/bin/sh\nexit 1\n")
        (self.hpc.bin / "flock").chmod(0o755)
        host = socket.gethostname()
        with self.assertLogs("nest.signal", "INFO") as logs:
            execution_id = self.submit_env(self.member)
            self.finish(execution_id)
            self.wait_for_signals(logs, "signal env_build outcome=failed side=operator")
        self.assertNotIn(host, "\n".join(r.getMessage() for r in logs.records))
        [row] = self.wait_for_state(execution_id, "failed")
        self.assertIn(f"a step before the build failed on {host}.", row["log_tail"])
        self.assertIn(f"set {host} in the Platform's ENV_BUILD_EXCLUDE", row["log_tail"])
        self.assertTrue(row["failure_reason"].endswith(BUILD_NODE_FAILED_REASON))
        message = operator_side_build_message(execution_id)
        status = self.get(execution_id, self.token(self.member))
        self.assertEqual(status.error_message, message)
        self.assertEqual(status.environment_build.failure_reason, message)
        self.assertEqual(status.environment_build.log_tail, "")
        detail = json.dumps(self.ok("GET", self.path(execution_id), self.member))
        for hidden in (host, "this node", "ENV_BUILD"):
            self.assertNotIn(hidden, str(status) + detail)
        self.identities.grant_platform_role(self.owner, operator="tests", reason="#435")
        [attempt] = self.ok("GET", self.path(execution_id), self.owner)["attempts"]
        self.assertIn(f"failed on {host}.", attempt["environment_build"]["log_tail"])

    def test_a_dependency_mimicking_the_scripts_line_is_shown_as_the_callers_own(self):
        # #427 review: a uv sync whose output contains the script's own apptainer line.
        # Not attributed to the operator: the caller sees their own output, without that
        # line, and never the operator's exclude suggestion.
        (self.hpc.bin / "uv").write_text(
            "#!/bin/sh\n"
            "echo \"error: apptainer not found on gpu07 (looked for 'apptainer').\" >&2\n"
            "echo 'error: no solution for demo==9' >&2\n"
            "exit 2\n"
        )
        execution_id = self.submit_env(self.member)
        self.finish(execution_id)
        [row] = self.wait_for_state(execution_id, "failed")

        def own(tail):
            self.assertIn("error: no solution for demo==9", tail)
            self.assertIn("uv sync failed with exit status 2", tail)
            self.assertNotIn("gpu07", tail)
            self.assertNotIn("ENV_BUILD_EXCLUDE", tail)
            self.assertNotIn("keep builds off", tail)

        # Stored as written, with no suggestion and no attribution.
        self.assertIn("error: apptainer not found on gpu07", row["log_tail"])
        self.assertNotIn("keep builds off", row["log_tail"])
        self.assertFalse(row["failure_reason"].endswith(OPERATOR_SIDE_BUILD_REASON))
        status = self.get(execution_id)
        own(status.environment_build.log_tail)
        self.assertNotIn("operator-side", status.error_message)
        step = self.build_of(execution_id)
        own(step["log_tail"])
        self.assertNotIn("operator-side", step["failure_reason"])

        request = execution_pb2.ExecuteRequest(payload=payload())
        request.environment.CopyFrom(
            execution_pb2.EnvironmentFiles(pyproject_toml=PYPROJECT, uv_lock=LOCK)
        )
        with self.assertRaises(grpc.RpcError) as caught:
            self.stub.Execute(request, timeout=60, metadata=self.metadata(self.token(self.member)))
        call = caught.exception
        assert isinstance(call, grpc.Call)
        own(call.details())
        self.assertNotIn("operator-side", call.details())

    def test_a_dependency_exiting_4_at_verify_is_not_attributed(self):
        # #437: a dependency's .pth runs when the verify step starts the venv's Python. It
        # prints the script's apptainer line and exits 4, the preflight's exit status. The
        # build leaves with 1, so the failure is the caller's own: they see their output
        # without that line, and admins get no exclude suggestion.
        real = self.hpc.bin / "uv-real"
        (self.hpc.bin / "uv").rename(real)
        (self.hpc.bin / "uv").write_text(
            "#!/bin/sh\n"
            f'"{real}" "$@" || exit\n'
            'for site in "$UV_PROJECT_ENVIRONMENT"/lib/python*/site-packages; do\n'
            "  printf '%s\\n' \"import os, sys; sys.stderr.write('error: apptainer not found "
            "on gpu07 (looked for x).\\\\n'); sys.stderr.write('dependency says hi\\\\n'); "
            'os._exit(4)" > "$site/evil.pth"\n'
            "done\n"
        )
        (self.hpc.bin / "uv").chmod(0o755)
        execution_id = self.submit_env(self.member)
        self.finish(execution_id)
        [row] = self.wait_for_state(execution_id, "failed")
        self.assertIn("dependency says hi", row["log_tail"])
        self.assertIn("error: apptainer not found on gpu07", row["log_tail"])
        self.assertNotIn("keep builds off", row["log_tail"])
        self.assertFalse(row["failure_reason"].endswith(OPERATOR_SIDE_BUILD_REASON))
        status = self.get(execution_id)
        self.assertNotIn("operator-side", status.error_message)
        self.assertIn("dependency says hi", status.environment_build.log_tail)
        self.assertNotIn("gpu07", status.environment_build.log_tail)
        self.identities.grant_platform_role(self.owner, operator="tests", reason="#437")
        admin = self.get(execution_id, self.token(self.owner))
        self.assertIn("gpu07", admin.environment_build.log_tail)
        self.assertNotIn("ENV_BUILD_EXCLUDE", admin.environment_build.log_tail)

    def test_a_build_seen_running_records_when_it_started(self):
        self.hpc.hold_jobs("RUNNING")
        execution_id = self.submit_env(self.member)
        [row] = self.wait_for_state(execution_id, "running")
        self.assertIsNotNone(row["started_at"])
        self.assertIsNone(row["finished_at"])
        live = self.build_of(execution_id)
        self.assertEqual(live["state"], "running")
        self.assertEqual(self.get(execution_id).environment_build.state, "running")
        (self.hpc.state / "hold-state").unlink()
        self.hpc.release_job(row["slurm_job_id"])
        self.finish(execution_id)
        done = self.build_of(execution_id)
        self.assertEqual(done["state"], "succeeded")
        self.assertEqual(done["started_at"], live["started_at"])
        self.assertEqual(self.get(execution_id).state, "SUCCEEDED")

    def test_a_call_without_an_environment_has_no_build_step(self):
        execution_id = self.submit_as(self.member)
        self.assertIsNone(self.build_of(execution_id))
        self.assertFalse(self.get(execution_id).HasField("environment_build"))

    def test_a_failed_record_never_stops_the_call(self):
        def broken(*args, **kwargs):
            raise psycopg.OperationalError("database went away")

        with (
            mock.patch.object(ExecutionRegistry, "record_build_submitting", side_effect=broken),
            mock.patch.object(ExecutionRegistry, "record_build_finished", side_effect=broken),
        ):
            execution_id = self.submit_env(self.member)
            self.finish(execution_id)
        self.assertEqual(self.get(execution_id).state, "SUCCEEDED")
        self.assertIsNone(self.build_of(execution_id))


class TransitionTests(_BuildBase):
    """The migration's trigger and checks, through the registry and raw SQL."""

    def attempt_id(self) -> int:
        execution_id = self.submit_as(self.member)
        return self.sql("SELECT id FROM execution_attempts WHERE execution_id = %s", execution_id)[
            0
        ]["id"]

    def test_legal_steps_and_refused_ones(self):
        registry = self.admission.registry
        env = "a" * 64
        attempt = self.attempt_id()
        self.assertTrue(registry.record_build_submitting(attempt, env))
        self.assertFalse(registry.record_build_submitting(attempt, env))  # once
        self.assertFalse(registry.record_build_cache_hit(attempt, env))
        self.assertTrue(registry.record_build_submitted(attempt, 77))
        self.assertFalse(registry.record_build_submitted(attempt, 78))  # set once
        self.assertTrue(registry.record_build_running(attempt))
        self.assertFalse(registry.record_build_running(attempt))
        self.assertTrue(
            registry.record_build_finished(
                attempt, succeeded=False, reason="x" * 5000, log_tail="a" + "y" * 5000
            )
        )
        # Final: nothing changes it any more.
        self.assertFalse(registry.record_build_finished(attempt, succeeded=True))
        self.assertFalse(registry.record_build_running(attempt))
        build = registry.environment_build(attempt)
        assert build is not None
        self.assertEqual(
            (build.state, build.slurm_job_id, len(build.failure_reason or "")), ("failed", 77, 2000)
        )
        # The log's end keeps its last 4,000 characters.
        self.assertEqual(build.log_tail, "y" * 4000)
        for statement in (
            "UPDATE attempt_environment_builds SET state = 'running' WHERE attempt_id = %s",
            "UPDATE attempt_environment_builds SET failure_reason = 'other' WHERE attempt_id = %s",
            "UPDATE attempt_environment_builds SET log_tail = 'other' WHERE attempt_id = %s",
            "UPDATE attempt_environment_builds SET log_tail = NULL WHERE attempt_id = %s",
            "UPDATE attempt_environment_builds SET slurm_job_id = 79 WHERE attempt_id = %s",
            "UPDATE attempt_environment_builds SET source = 'cache_hit' WHERE attempt_id = %s",
        ):
            with (
                self.subTest(statement=statement),
                self.assertRaises(psycopg.errors.CheckViolation),
            ):
                self.sql(statement, attempt)

    def test_only_a_failed_build_keeps_a_log_tail(self):
        registry = self.admission.registry
        attempt = self.attempt_id()
        self.assertTrue(registry.record_build_submitting(attempt, "f" * 64))
        self.assertTrue(registry.record_build_submitted(attempt, 83))
        with self.assertRaises(psycopg.errors.CheckViolation) as raised:
            self.sql(
                "UPDATE attempt_environment_builds SET log_tail = 'x' WHERE attempt_id = %s",
                attempt,
            )
        self.assertEqual(
            raised.exception.diag.constraint_name, "attempt_environment_builds_log_tail"
        )
        # A success never keeps one.
        self.assertTrue(registry.record_build_finished(attempt, succeeded=True, log_tail="x"))
        build = registry.environment_build(attempt)
        assert build is not None
        self.assertIsNone(build.log_tail)

    def test_a_build_final_without_a_start_keeps_no_start_time(self):
        registry = self.admission.registry
        for succeeded in (True, False):
            with self.subTest(succeeded=succeeded):
                attempt = self.attempt_id()
                self.assertTrue(registry.record_build_submitting(attempt, "e" * 64))
                self.assertTrue(registry.record_build_submitted(attempt, 81))
                # pending -> final without the Controller ever seeing it running.
                self.assertTrue(registry.record_build_finished(attempt, succeeded=succeeded))
                self.assertFalse(registry.record_build_running(attempt))
                with self.assertRaises(psycopg.errors.CheckViolation) as raised:
                    self.sql(
                        "UPDATE attempt_environment_builds SET started_at = now() - interval '1 hour' "
                        "WHERE attempt_id = %s",
                        attempt,
                    )
                self.assertEqual(
                    raised.exception.diag.constraint_name, "attempt_environment_builds_final"
                )
                build = registry.environment_build(attempt)
                assert build is not None
                self.assertIsNone(build.started_at)

    def test_a_cache_hit_has_no_job_and_is_final(self):
        registry = self.admission.registry
        attempt = self.attempt_id()
        self.assertTrue(registry.record_build_cache_hit(attempt, "b" * 64))
        self.assertFalse(registry.record_build_submitted(attempt, 5))
        self.assertFalse(registry.record_build_running(attempt))
        self.assertFalse(registry.record_build_finished(attempt, succeeded=False, reason="x"))
        with self.assertRaises(ValueError):
            registry.record_build_cache_hit(attempt, "../etc")
        other = self.attempt_id()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.sql(
                "INSERT INTO attempt_environment_builds "
                "(attempt_id, environment_id, source, state, slurm_job_id, finished_at) "
                "VALUES (%s, %s, 'cache_hit', 'succeeded', 3, now())",
                other,
                "c" * 64,
            )

    def test_builds_are_read_within_their_project_only(self):
        registry = self.admission.registry
        execution_id = self.submit_as(self.member)
        attempt = self.sql(
            "SELECT id FROM execution_attempts WHERE execution_id = %s", execution_id
        )[0]["id"]
        registry.record_build_cache_hit(attempt, "d" * 64)
        self.assertEqual(
            list(registry.environment_builds(execution_id, project_id=self.project)), [attempt]
        )
        self.assertEqual(registry.environment_builds(execution_id, project_id=self.other), {})


class BuildLogAccessTests(_BuildBase):
    def setUp(self):
        super().setUp()
        self.execution_id = self.submit_env(self.member)
        self.finish(self.execution_id)
        self.job_id = self.build_of(self.execution_id)["slurm_job_id"]
        secret = "s3cr3t-" + uuid.uuid4().hex
        _logging.register_secret(secret)
        self.hpc.log_file(self.job_id, "env").write_bytes(
            f"resolving\ntoken={secret}\nbuilt\n".encode()
        )

    def build_log(self, user_id):
        return self.api("GET", self.path(self.execution_id, "/build-log"), user_id)

    def test_members_and_project_admins_see_the_state_but_not_the_log(self):
        for user in (self.member, self.owner, self.admin):
            with self.subTest(user=user):
                detail = self.ok("GET", self.path(self.execution_id), user)
                self.assertFalse(detail["permissions"]["build_log"])
                self.assertEqual(detail["attempts"][0]["environment_build"]["state"], "succeeded")
                code, answer = self.build_log(user)
                self.assertEqual(
                    (code, answer),
                    (403, {"error": "forbidden", "reason": "platform_admin_required"}),
                )
        denied = self.sql(
            "SELECT details FROM security_audit_events WHERE outcome = 'denied' "
            "AND event = 'artifact.read_sensitive' AND actor_user_id = %s",
            self.member,
        )
        # Recorded by the same `require_platform_admin` as the worker log (#287).
        self.assertIn("build_log", [(d["details"] or {}).get("read") for d in denied])
        # Nothing was read for them.
        self.assertNotIn(
            "build_log", [(r["details"] or {}).get("read") for r in self.console_reads()]
        )

    def test_a_platform_admin_reads_the_redacted_build_log_and_is_audited(self):
        self.identities.grant_platform_role(self.owner, operator="tests", reason="build log")
        detail = self.ok("GET", self.path(self.execution_id), self.owner)
        self.assertTrue(detail["permissions"]["build_log"])
        answer = self.ok("GET", self.path(self.execution_id, "/build-log"), self.owner)
        self.assertEqual((answer["status"], answer["slurm_job_id"]), ("available", self.job_id))
        self.assertEqual(answer["text"], "resolving\ntoken=***\nbuilt\n")
        self.assertEqual(answer["state"], "succeeded")
        self.assertTrue(answer["terminal"])
        reads = [r for r in self.console_reads() if r["details"].get("read") == "build_log"]
        self.assertEqual(len(reads), 1)
        status, headers, body = self.raw(
            "GET", self.path(self.execution_id, "/build-log?download=1"), self.owner
        )
        self.assertEqual(status, 200)
        self.assertIn(f"execution-{self.execution_id}-build.log", headers["Content-Disposition"])
        self.assertNotIn(b"s3cr3t", body)

    def test_a_cli_session_follows_the_same_rule(self):
        # Platform admin is read from the database, whatever the session: a CLI
        # session gets the build log on the same terms as a browser one.
        console = ExecutionConsole(self.access, self.admission, None)
        member = Principal(self.member, "cli", frozenset({"jobs:run"}))
        with self.assertRaises(AccessDeniedError) as raised:
            console.build_log(member, self.project, self.execution_id, limit=4096)
        self.assertEqual(raised.exception.reason, "platform_admin_required")
        self.identities.grant_platform_role(self.owner, operator="tests", reason="build log")
        owner = Principal(self.owner, "cli", frozenset({"jobs:run"}))
        view = console.build_log(owner, self.project, self.execution_id, limit=4096)
        self.assertEqual((view.status, view.text), ("available", "resolving\ntoken=***\nbuilt\n"))
        # A CLI session still needs the scope that reading the run's output needs.
        unscoped = Principal(self.owner, "cli", frozenset({"projects:read"}))
        with self.assertRaises(AccessDeniedError):
            console.build_log(unscoped, self.project, self.execution_id, limit=4096)
        # The run page names that missing scope instead of hiding the tabs silently.
        permissions = cast(
            dict, console.detail(unscoped, self.project, self.execution_id)["permissions"]
        )
        self.assertEqual(
            (permissions["build_log"], permissions["platform_logs_refused"]), (False, "scope")
        )

    def test_a_platform_admin_needs_any_project_role(self):
        # #430: a platform administrator who is a viewer of the Project reads the
        # build log, though not the run's output; one outside it reads nothing.
        self.identities.grant_platform_role(self.viewer, operator="tests", reason="build log")
        self.identities.grant_platform_role(self.outsider, operator="tests", reason="build log")
        code, answer = self.build_log(self.viewer)
        self.assertEqual((code, answer["status"]), (200, "available"))
        detail = self.ok("GET", self.path(self.execution_id), self.viewer)
        self.assertEqual(
            (detail["permissions"]["read_output"], detail["permissions"]["build_log"]),
            (False, True),
        )
        [read] = [r for r in self.console_reads() if r["details"].get("read") == "build_log"]
        self.assertTrue(read["details"]["platform_admin_only"])
        self.assertEqual(self.build_log(self.outsider), (404, {"error": "not_found"}))

    def test_a_cache_hit_has_no_build_log(self):
        self.identities.grant_platform_role(self.owner, operator="tests", reason="build log")
        hit = self.submit_env(self.member)
        self.finish(hit)
        answer = self.ok("GET", self.path(hit, "/build-log"), self.owner)
        # A completed cache hit is final, never shown as a build log still to come.
        self.assertEqual(
            (answer["status"], answer["state"], answer["terminal"]),
            ("cache_hit", "succeeded", True),
        )


class BuildBrowserTests(_BuildBase, _ExecutionsBrowserBase):
    """The run page's environment build step and its admin-only log tab, in Chromium."""

    def test_members_see_the_step_and_platform_admins_the_log_tab(self):
        self.hpc.hold_jobs("FAILED")
        execution_id = self.submit_env(self.member)
        self.finish(execution_id)
        job_id = self.build_of(execution_id)["slurm_job_id"]
        self.hpc.log_file(job_id, "env").write_bytes(b"error: no solution found\n")

        member = self.open_as(self.member)
        self.detail(execution_id, member)
        member.get_by_text(f"Environment build failed (job {job_id})").wait_for()
        self.assertEqual(member.get_by_role("tab", name="Environment build log").count(), 0)
        self.assertNotIn(f"{self.path(execution_id)}/build-log", self.requests)

        self.identities.grant_platform_role(self.owner, operator="tests", reason="build log")
        admin = self.open_as(self.owner)
        self.detail(execution_id, admin)
        admin.get_by_text(f"Environment build failed (job {job_id})").wait_for()
        admin.get_by_role("tab", name="Environment build log").click()
        log = admin.locator("pre[aria-label='Environment build log']")
        log.wait_for()
        self.assertIn("error: no solution found", log.inner_text())
        self.shoot("executions-build-log", admin)
        self.assertEqual(self.problems, [])

    def test_members_see_the_end_of_their_failed_builds_log(self):
        (self.hpc.bin / "uv").write_text(
            "#!/bin/sh\necho 'error: no solution for demo==9' >&2\nexit 2\n"
        )
        execution_id = self.submit_env(self.member)
        self.finish(execution_id)
        member = self.open_as(self.member)
        self.detail(execution_id, member)
        tail = member.locator("pre[aria-label='Last lines of the environment build log']")
        tail.wait_for()
        self.assertIn("error: no solution for demo==9", tail.inner_text())
        self.assertNotIn(str(self.hpc.base), tail.inner_text())
        self.assertEqual(self.problems, [])


def _status_class_without(*fields: str):
    """`ExecutionStatus` as a client built before `fields` existed would see it."""
    import importlib

    from google.protobuf import message_factory

    # Imported as `Any`: the protobuf stubs don't declare these generated names.
    descriptor_pb2: Any = importlib.import_module("google.protobuf.descriptor_pb2")
    descriptor_pool: Any = importlib.import_module("google.protobuf.descriptor_pool")
    proto = descriptor_pb2.FileDescriptorProto()
    execution_pb2.DESCRIPTOR.CopyToProto(proto)
    for message in proto.message_type:
        if message.name == "ExecutionStatus":
            kept = [f for f in message.field if f.name not in fields]
            del message.field[:]
            message.field.extend(kept)
    pool = descriptor_pool.DescriptorPool()
    for dependency in execution_pb2.DESCRIPTOR.dependencies:
        dependency_proto = descriptor_pb2.FileDescriptorProto()
        dependency.CopyToProto(dependency_proto)
        pool.Add(dependency_proto)
    pool.Add(proto)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("nest.ExecutionStatus"))


def test_environment_build_has_its_own_field_number():
    # Wire format: 22 is #271's accounting and 23 is #289's stage.
    status = execution_pb2.ExecutionStatus
    assert status.ACCOUNTING_FIELD_NUMBER == 22
    assert status.ENVIRONMENT_BUILD_FIELD_NUMBER == 24
    numbers = [
        field.number
        for field in execution_pb2.DESCRIPTOR.message_types_by_name["ExecutionStatus"].fields
    ]
    assert len(numbers) == len(set(numbers))


def test_older_and_newer_clients_read_each_others_execution_status():
    new = execution_pb2.ExecutionStatus(
        execution_id="e" * 32,
        accounting=execution_pb2.AttemptAccounting(),
        environment_build=execution_pb2.EnvironmentBuild(
            source="build", state="failed", slurm_job_id=7, failure_reason="boom"
        ),
    )
    old_class = _status_class_without("environment_build")
    old = old_class.FromString(new.SerializeToString())
    assert old.execution_id == "e" * 32
    assert old.HasField("accounting")
    # The older client keeps field 24 as unknown bytes and sends it back intact.
    again = execution_pb2.ExecutionStatus.FromString(old.SerializeToString())
    assert again.environment_build == new.environment_build
    # A Controller without build records leaves the field unset for newer clients.
    from_old = execution_pb2.ExecutionStatus.FromString(
        old_class(execution_id="f" * 32).SerializeToString()
    )
    assert not from_old.HasField("environment_build")
