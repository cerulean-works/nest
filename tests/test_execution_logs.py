"""Execution exit codes and bounded logs by ID (a C05/C06 subset, for CI).

Served like `test_detached.py`: the real gRPC `ExecutionService` with session
authentication, `RegistryAdmission` and a `DetachedRunner`, against a real
PostgreSQL and the `FakeHpc` login node. `FakeHpc` records each worker job's real
exit status for `sacct`, and its output file where the worker script's
`#SBATCH --output` names it, so a log is read back exactly as Slurm left it. The
real worker writes the function's own output to `user.out` (#287).
"""

import dataclasses
import os
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import cloudpickle
import grpc
from test_detached import _DetachedBase, payload
from test_registry_admission import OPS, browser

from nest import outcome
from nest.accounting import AccountingCollector
from nest.admission import RegistryAdmission
from nest.backends.slurm import SlurmBackend, parse_exit_code
from nest.config import JobShapePolicy
from nest.db.accounting import AccountingQueue
from nest.db.identity import hash_token
from nest.proto import execution_pb2


def say(text):
    def func():
        print(text, flush=True)
        return 42

    return func


def chatty():
    """Writes to stdout and stderr in turn (a closure, so it is pickled by value)."""

    def func():
        import os
        import sys

        print("out 1")
        print("err 1", file=sys.stderr)
        print("out 2")
        os.write(2, b"err 2 from the file descriptor\n")
        return 42

    return func


class _LogBase(_DetachedBase):
    def log(self, execution_id, token=None, offset=None, limit=0, stream="", rank=None):
        request = execution_pb2.ExecutionLogRequest(
            execution_id=execution_id, limit=limit, stream=stream
        )
        if offset is not None:
            request.offset = offset
        if rank is not None:
            request.rank = rank
        return self.stub.GetExecutionLog(request, timeout=30, metadata=self.metadata(token))

    def worker_log(self, execution_id, **kw):
        return self.log(execution_id, stream="worker", **kw)

    def make_admin(self, user_id=None):
        """Makes the submitter (or `user_id`) an active `platform_admin`."""
        self.identities.grant_platform_role(user_id or self.member, "platform_admin")

    def output_path(self, execution_id, attempt=1, rank=None) -> Path:
        directory = Path(self.backend.attempt_dir(execution_id, attempt))
        if rank is not None:
            directory = directory / "ranks" / str(rank)
        return directory / "user.out"

    def reads(self):
        return [c for c in self.hpc.calls("ssh") if "nest-log" in c["argv"][-1]]

    def finished(self, func=lambda: 42):
        status = self.submit_detached(func=func)
        self.idle()
        return status.execution_id, self.get(status.execution_id)

    def collect(self) -> int:
        """Runs one Slurm accounting batch, as the Controller's collector does (#263)."""
        return AccountingCollector(
            AccountingQueue(self.db),
            self.admission.backend,
            self.admission.platform_id,
            interval=0.001,
            batch=100,
            deadline=86400,
        ).collect()

    def held_job(self, state="RUNNING"):
        """An execution whose job Slurm holds in `state`."""
        self.hpc.hold_jobs(state)
        status = self.submit_detached()
        self.idle()
        seen = self.get(status.execution_id)
        self.assertNotEqual(seen.slurm_job_id, 0)
        return status.execution_id, seen.slurm_job_id

    def log_path(self, job_id) -> Path:
        return self.hpc.log_file(job_id)

    def audited_reads(self, outcome="succeeded"):
        return self.sql(
            "SELECT event, outcome, resource_id, details FROM security_audit_events "
            "WHERE event = 'run.read' AND outcome = %s ORDER BY id",
            outcome,
        )


class ExitCodeTests(_LogBase):
    def test_a_successful_call_reports_exit_zero_and_returned(self):
        execution_id, done = self.finished()
        # Known once the collector stored Slurm's record; never asked per poll.
        self.assertFalse(done.exit_code_known)
        self.collect()
        done = self.get(execution_id)
        self.assertEqual(done.state, "SUCCEEDED")
        self.assertTrue(done.exit_code_known)
        self.assertEqual((done.exit_code, done.exit_signal, done.outcome), (0, 0, "returned"))

    def test_an_application_error_exits_zero_and_raised(self):
        def boom():
            raise ValueError("bad input")

        execution_id, _ = self.finished(boom)
        self.collect()
        done = self.get(execution_id)
        self.assertEqual((done.state, done.error_kind), ("FAILED", "remote_application_error"))
        # The worker records the exception and completes; the outcome tells it apart.
        self.assertTrue(done.exit_code_known)
        self.assertEqual((done.exit_code, done.exit_signal, done.outcome), (0, 0, "raised"))

    def test_killed_timed_out_and_failed_jobs_report_slurms_exit_code(self):
        cases = {
            "killed": ("CANCELLED", "0:9", "CANCELLED", (0, 9)),
            "timeout": ("TIMEOUT", "0:15", "FAILED", (0, 15)),
            "failed": ("FAILED", "2:0", "FAILED", (2, 0)),
        }
        for name, (slurm_state, exit_code, state, expected) in cases.items():
            with self.subTest(name):
                execution_id, job_id = self.held_job()
                running = self.get(execution_id)
                self.assertEqual(running.state, "RUNNING")
                # Not final: no exit code is reported, however Slurm fills the field.
                self.assertFalse(running.exit_code_known)
                self.hpc.set_job_state(job_id, slurm_state)
                self.hpc.set_exit_code(job_id, exit_code)
                self.assertFalse(self.get(execution_id).exit_code_known)
                self.collect()
                done = self.get(execution_id)
                self.assertEqual(done.state, state)
                self.assertTrue(done.exit_code_known)
                self.assertEqual((done.exit_code, done.exit_signal), expected)
                self.assertEqual(done.outcome, "")

    def test_an_exit_code_is_never_guessed(self):
        execution_id, _ = self.finished()
        # Accounting unreachable: the status is still answered, without an exit code.
        self.hpc.drop_ssh("sacct")
        self.collect()
        seen = self.get(execution_id)
        self.assertEqual(seen.state, "SUCCEEDED")
        self.assertFalse(seen.exit_code_known)
        self.assertEqual((seen.exit_code, seen.exit_signal), (0, 0))

    def test_a_malformed_exit_code_is_unknown(self):
        execution_id, job_id = self.held_job()
        self.hpc.set_job_state(job_id, "FAILED")
        self.hpc.set_exit_code(job_id, "garbage")
        self.get(execution_id)
        self.collect()
        seen = self.get(execution_id)
        self.assertEqual(seen.state, "FAILED")
        self.assertFalse(seen.exit_code_known)

    def test_parse_exit_code(self):
        self.assertEqual(parse_exit_code("0:0"), (0, 0))
        self.assertEqual(parse_exit_code(" 137:0\n"), (137, 0))
        self.assertEqual(parse_exit_code("0:9"), (0, 9))
        for value in (None, "", "1", "1:", ":1", "-1:0", "256:0", "0:256", "1:0:0", "a:b"):
            with self.subTest(value=value):
                self.assertIsNone(parse_exit_code(value))


class LogTests(_LogBase):
    def test_the_output_holds_the_functions_stdout_and_stderr_in_order(self):
        execution_id, done = self.finished(chatty())
        log = self.log(execution_id)
        self.assertTrue(log.exists)
        self.assertEqual((log.stream, log.slurm_job_id), ("output", done.slurm_job_id))
        self.assertEqual((log.state, log.terminal), ("SUCCEEDED", True))
        self.assertEqual(log.data, b"out 1\nerr 1\nout 2\nerr 2 from the file descriptor\n")
        self.assertEqual(log.data, self.output_path(execution_id).read_bytes())
        # None of it is in the worker log, and none of the worker's lines are here.
        worker = self.log_path(done.slurm_job_id).read_bytes()
        self.assertIn(b"Worker finished successfully", worker)
        for line in (b"out 1", b"err 1", b"err 2 from the file descriptor"):
            self.assertNotIn(line, worker)
        self.assertNotIn(b"Worker", log.data)

    def test_a_raising_functions_traceback_is_in_its_output(self):
        def boom():
            print("before the error")
            raise ValueError("bad input 9c1e")

        execution_id, done = self.finished(boom)
        self.assertEqual(done.error_kind, "remote_application_error")
        data = self.log(execution_id).data
        self.assertTrue(data.startswith(b"before the error\n"))
        self.assertIn(b"Traceback (most recent call last)", data)
        self.assertIn(b"ValueError: bad input 9c1e", data)

    def test_the_worker_log_is_returned_as_written_to_a_platform_admin(self):
        execution_id, done = self.finished(say("hello from the job"))
        self.make_admin()
        log = self.worker_log(execution_id)
        self.assertTrue(log.exists)
        self.assertEqual((log.stream, log.slurm_job_id), ("worker", done.slurm_job_id))
        self.assertEqual((log.state, log.terminal), ("SUCCEEDED", True))
        written = self.log_path(done.slurm_job_id).read_bytes()
        self.assertIn(b"Worker finished successfully", written)
        self.assertNotIn(b"hello from the job", written)
        self.assertEqual(log.data, written)
        self.assertEqual((log.offset, log.next_offset, log.size), (0, len(written), len(written)))

    def test_reads_are_bounded_and_resume_at_a_cursor(self):
        execution_id, done = self.finished()
        content = bytes(range(256)) * 1024 * 9  # 2.25 MiB, not text
        self.output_path(execution_id).write_bytes(content)
        size = len(content)
        tail = self.log(execution_id)
        self.assertEqual(len(tail.data), 64 * 1024)
        self.assertEqual(tail.data, content[-64 * 1024 :])
        self.assertEqual((tail.offset, tail.next_offset, tail.size), (size - 65536, size, size))
        part = self.log(execution_id, offset=5, limit=10)
        self.assertEqual(part.data, content[5:15])
        self.assertEqual((part.offset, part.next_offset), (5, 15))
        cap = self.log(execution_id, offset=0, limit=SlurmBackend.MAX_LOG_BYTES)
        self.assertEqual(cap.data, content[: SlurmBackend.MAX_LOG_BYTES])
        past = self.log(execution_id, offset=size + 100)
        self.assertTrue(past.exists)
        self.assertEqual((past.data, past.size), (b"", size))
        # The worker log is bounded the same way.
        self.hpc.write_log(done.slurm_job_id, content)
        self.make_admin()
        self.assertEqual(self.worker_log(execution_id, offset=5, limit=10).data, content[5:15])
        for request, message in (
            ({"limit": SlurmBackend.MAX_LOG_BYTES + 1}, "limit"),
            ({"limit": -1}, "limit"),
            ({"offset": -1}, "offset"),
            ({"stream": "user.out"}, "stream"),
            ({"stream": "worker", "rank": 0}, "rank"),
            ({"rank": -1}, "rank"),
            ({"rank": 1}, "distributed"),
        ):
            with self.subTest(request=request):
                refused = self.refused(lambda r=request: self.log(execution_id, **r))
                self.assertEqual(refused.code(), grpc.StatusCode.INVALID_ARGUMENT)
                self.assertIn(message, refused.details())

    def test_a_running_output_is_followed_until_the_execution_is_final(self):
        execution_id, job_id = self.held_job()
        empty = self.log(execution_id)
        self.assertFalse(empty.exists)  # No output file yet: nothing is guessed.
        self.assertEqual((empty.state, empty.terminal), ("RUNNING", False))
        path = self.output_path(execution_id)
        path.write_bytes(b"epoch 1\n")
        first = self.log(execution_id, offset=0)
        self.assertEqual((first.data, first.next_offset, first.terminal), (b"epoch 1\n", 8, False))
        with path.open("ab") as out:
            out.write(b"epoch 2\n")
        second = self.log(execution_id, offset=first.next_offset)
        self.assertEqual((second.data, second.offset, second.next_offset), (b"epoch 2\n", 8, 16))
        self.hpc.set_job_state(job_id, "CANCELLED")
        self.assertEqual(self.get(execution_id).state, "CANCELLED")
        last = self.log(execution_id, offset=second.next_offset)
        self.assertEqual((last.data, last.terminal, last.size), (b"", True, 16))

    def test_no_slurm_job_yet_means_no_log(self):
        gate = self.gate(SlurmBackend, "submit")
        status = self.submit_detached()
        self.assertTrue(gate.reached.wait(30))
        log = self.log(status.execution_id)
        self.assertEqual((log.exists, log.slurm_job_id, log.state), (False, 0, "PREPARING"))
        gate.release.set()
        self.idle()

    def test_a_missing_log_is_reported_as_missing(self):
        execution_id, done = self.finished()
        self.output_path(execution_id).unlink()
        log = self.log(execution_id)
        self.assertFalse(log.exists)
        self.assertEqual((log.data, log.state), (b"", "SUCCEEDED"))
        self.log_path(done.slurm_job_id).unlink()
        self.make_admin()
        self.assertFalse(self.worker_log(execution_id).exists)

    def test_a_symbolic_link_is_never_followed(self):
        execution_id, done = self.finished()
        self.make_admin()
        secret = self.hpc.base.parent / "controller-secret"
        secret.write_bytes(b"canary-7f3a: not a log")
        for path, read in (
            (self.output_path(execution_id), self.log),
            (self.log_path(done.slurm_job_id), self.worker_log),
        ):
            with self.subTest(path=path.name):
                path.unlink()
                path.symlink_to(secret)
                log = read(execution_id)
                self.assertFalse(log.exists)
                self.assertNotIn(b"canary-7f3a", log.data)
                # A directory in its place is not a log either.
                path.unlink()
                path.mkdir()
                self.assertFalse(read(execution_id).exists)

    def test_the_paths_come_from_the_registry_only(self):
        execution_id, done = self.finished()
        self.make_admin()
        self.log(execution_id, offset=3, limit=7)
        self.worker_log(execution_id, offset=3, limit=7)
        output, worker = [call["argv"][-1] for call in self.reads()]
        self.assertIn(f"cd -P -- {self.backend.config.work_root} ", output)
        self.assertIn(f'p="$r/{execution_id}/attempts/1/user.out"', output)
        # The worker log is in the attempt's own directory too (#431), never one
        # named by its Slurm job ID alone.
        self.assertIn(f"cd -P -- {self.backend.config.work_root} ", worker)
        self.assertIn(f'p="$r/{execution_id}/attempts/1/worker-{done.slurm_job_id}.out"', worker)
        for command in (output, worker):
            self.assertIn("head -c 7", command)
        # The request can only name an execution ID, and only a well-formed one.
        refused = self.refused(lambda: self.log("../../etc/passwd"))
        self.assertEqual(refused.code(), grpc.StatusCode.INVALID_ARGUMENT)

    def test_a_symbolic_link_above_the_output_is_never_followed(self):
        # Review of #297: the user's job can write its attempt and rank directories.
        execution_id, _ = self.finished(say("real output"))
        secret = self.hpc.base.parent / "elsewhere"
        secret.mkdir()
        (secret / "user.out").write_bytes(b"canary-51b0: not this run's output\n")
        attempts = Path(self.backend.attempt_dir(execution_id, 1)).parent
        real = attempts / "1"
        real.rename(attempts / "moved")
        real.symlink_to(secret)
        log = self.log(execution_id)
        self.assertFalse(log.exists)
        self.assertNotIn(b"canary-51b0", log.data)
        # Back in place, the same read answers again.
        real.unlink()
        (attempts / "moved").rename(real)
        self.assertEqual(self.log(execution_id).data, b"real output\n")

    def test_a_rank_out_of_range_is_invalid_and_nothing_is_read(self):
        execution_id, _ = self.finished()
        for rank in (1_000_000, 2**31 - 1):
            with self.subTest(rank=rank):
                refused = self.refused(lambda r=rank: self.log(execution_id, rank=r))
                self.assertEqual(refused.code(), grpc.StatusCode.INVALID_ARGUMENT)
                self.assertIn("999999", refused.details())
        self.assertEqual(self.reads(), [])
        self.assertEqual(self.audited_reads(), [])

    def test_a_run_from_before_separate_output_is_only_in_the_worker_log(self):
        # A Platform whose worker script still declares protocol 4.
        self.hpc.use_legacy_checkout()
        script = self.hpc.base / "project" / "scripts" / "worker.sbatch"
        script.write_text(
            script.read_text().replace(
                f"# nest-worker-protocol: {outcome.SCRIPT_PROTOCOL}", "# nest-worker-protocol: 4"
            )
        )
        execution_id, done = self.finished(say("old run output"))
        self.assertEqual(self.attempts()[0]["worker_protocol"], 4)
        # As a protocol 4 worker left it: everything in the job log.
        self.hpc.write_log(done.slurm_job_id, b"Worker started\nold run output\n")
        refused = self.refused(lambda: self.log(execution_id))
        self.assertEqual(refused.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("output_not_separated", refused.details())
        self.assertEqual(self.reads(), [])
        self.make_admin()
        self.assertIn(b"old run output", self.worker_log(execution_id).data)
        # It holds the output, so a platform admin who is a viewer may not read it (#430).
        viewer = self.identities.create_user(display_name="viewer").id
        self.projects.add_member(browser(self.owner), self.project, viewer, "viewer")
        self.make_admin(viewer)
        refused = self.refused(lambda: self.worker_log(execution_id, token=self.token(viewer)))
        self.assertEqual(refused.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("role", refused.details())
        self.assertNotIn("platform_admin_required", refused.details())

    def test_a_protocol_6_worker_log_needs_the_outputs_permission(self):
        # #430 review: protocol 6 (v0.1.0b1) separates output but logged a raised
        # exception's message, so its worker log stays behind the output's rule.
        self.hpc.use_legacy_checkout()
        script = self.hpc.base / "project" / "scripts" / "worker.sbatch"
        script.write_text(
            script.read_text().replace(
                f"# nest-worker-protocol: {outcome.SCRIPT_PROTOCOL}", "# nest-worker-protocol: 6"
            )
        )
        execution_id, done = self.finished(say("fine"))
        self.assertEqual(self.attempts()[0]["worker_protocol"], 6)
        # As a protocol 6 worker left a raised exception in the job log.
        self.hpc.write_log(
            done.slurm_job_id,
            b"Worker started\nTraceback (most recent call last):\nValueError: PRIVATE-6c0d\n",
        )
        viewer = self.identities.create_user(display_name="viewer").id
        self.projects.add_member(browser(self.owner), self.project, viewer, "viewer")
        self.make_admin(viewer)
        refused = self.refused(lambda: self.worker_log(execution_id, token=self.token(viewer)))
        self.assertEqual(refused.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("role", refused.details())
        # A platform admin who may read the output reads it.
        self.make_admin()
        self.assertIn(b"PRIVATE-6c0d", self.worker_log(execution_id).data)

    def test_a_raising_function_leaves_no_message_in_the_worker_log(self):
        def fails():
            raise ValueError("secret-ish detail 9b2e")

        execution_id, _ = self.finished(fails)
        viewer = self.identities.create_user(display_name="viewer").id
        self.projects.add_member(browser(self.owner), self.project, viewer, "viewer")
        self.make_admin(viewer)
        # A platform admin who is a viewer reads the worker log (#430): the failure's
        # type is there, its message and traceback only in the output and the result.
        worker = self.worker_log(execution_id, token=self.token(viewer)).data
        self.assertIn(b"error_type=builtins.ValueError", worker)
        self.assertNotIn(b"secret-ish detail 9b2e", worker)
        self.assertIn(b"secret-ish detail 9b2e", self.log(execution_id).data)

    def test_a_distributed_call_has_one_output_per_rank(self):
        def rank():
            import os

            print(f"rank {os.environ['RANK']} of {os.environ['WORLD_SIZE']}", flush=True)
            return os.environ["RANK"]

        self.backend = SlurmBackend(
            dataclasses.replace(self.backend.config, shape=JobShapePolicy(memory_per_gpu_mb=1024))
        )
        self.stub = self.serve(
            RegistryAdmission(
                self.db, self.backend, self.profile, self.platform_id, audit=self.audit
            )
        )
        # A distributed call goes only through SubmitDistributed (#171).
        status = self.stub.SubmitDistributed(
            execution_pb2.ExecuteRequest(payload=payload(rank), gpu=1, nodes=2),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
        )
        self.idle()
        log = self.log(status.execution_id)
        self.assertEqual(log.state, "SUCCEEDED")
        self.assertEqual(log.data, b"rank 0 of 2\n")
        self.assertEqual(self.log(status.execution_id, rank=1).data, b"rank 1 of 2\n")
        # A rank directory swapped for a link to another rank's is not followed.
        ranks = Path(self.backend.attempt_dir(status.execution_id, 1)) / "ranks"
        (ranks / "1").rename(ranks / "1.real")
        (ranks / "1").symlink_to(ranks / "0")
        self.assertFalse(self.log(status.execution_id, rank=1).exists)
        self.assertEqual(self.log(status.execution_id, rank=999_999).exists, False)
        self.assertFalse(self.log(status.execution_id, rank=7).exists)
        self.make_admin()
        worker = self.worker_log(status.execution_id).data
        self.assertNotIn(b"rank 0 of 2", worker)
        self.assertIn(b"Ranks finished", worker)


class BackendPathTests(_LogBase):
    def test_an_unusual_workdir_is_quoted_and_arguments_validated(self):
        workdir = self.hpc.base.parent / "work dir $(touch pwned) 'q'"
        workdir.mkdir()
        (workdir / "worker-77.out").write_bytes(b"0123456789")
        backend = SlurmBackend(
            dataclasses.replace(self.backend.config, worker_workdir=str(workdir))
        )
        window = backend.read_log_window(77, offset=2, limit=3)
        assert window is not None
        self.assertEqual((window.data, window.offset, window.next_offset), (b"234", 2, 5))
        tail = backend.read_log_window(77, limit=4)
        assert tail is not None
        self.assertEqual((tail.data, tail.offset, tail.size), (b"6789", 6, 10))
        self.assertIsNone(backend.read_log_window(78))
        # The configured root may itself be reached through a link (operator configuration).
        linked = self.hpc.base.parent / "linked-workdir"
        linked.symlink_to(workdir)
        through = SlurmBackend(dataclasses.replace(self.backend.config, worker_workdir=str(linked)))
        window = through.read_log_window(77, offset=0, limit=4)
        assert window is not None
        self.assertEqual(window.data, b"0123")
        self.assertFalse((Path.cwd() / "pwned").exists())
        self.assertEqual(list(self.hpc.base.parent.rglob("pwned")), [])
        cases: list[dict[str, Any]] = [
            {"job_id": 0},
            {"job_id": True},
            {"job_id": "77; rm -rf /"},
            {"job_id": 77, "offset": -1},
            {"job_id": 77, "limit": 0},
            {"job_id": 77, "limit": SlurmBackend.MAX_LOG_BYTES + 1},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                backend.read_log_window(**kwargs)


class BuildLogTailTests(_LogBase):
    """The end of a failed build's log returned to the caller (#234) is read symlink-safely."""

    def test_only_a_regular_build_log_is_read(self):
        secret = self.hpc.base.parent / "service-user-secret"
        secret.write_bytes(b"canary-91c2: id_ed25519\n")
        log = self.hpc.base / "env-4242.out"
        log.write_bytes(b"error: no solution for demo\n")
        self.assertEqual(self.backend.build_log_tail(4242), "error: no solution for demo")
        log.unlink()
        log.symlink_to(secret)
        self.assertIsNone(self.backend.build_log_tail(4242))
        log.unlink()
        os.mkfifo(log)
        self.assertIsNone(self.backend.build_log_tail(4242))
        log.unlink()
        log.mkdir()
        self.assertIsNone(self.backend.build_log_tail(4242))
        self.assertIsNone(self.backend.build_log_tail(4243))


class BatchJobLogTests(_LogBase):
    def test_a_batch_job_has_no_worker_log(self):
        _, call = self.stub.SubmitJob.with_call(
            execution_pb2.SubmitJobRequest(workdir=self.batch_dir(), script="hello.sbatch"),
            timeout=60,
            metadata=self.metadata(),
        )
        execution_id = dict(call.trailing_metadata())["nest-execution-id"]
        refused = self.refused(lambda: self.log(execution_id))
        self.assertEqual(refused.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("execution_no_log", refused.details())
        # A refused read is not recorded as a read that succeeded.
        self.assertEqual(self.audited_reads(), [])


class LogAuthorizationTests(_LogBase):
    def session_token(self, user_id):
        session = self.identities.create_session(
            user_id,
            kind="cli",
            token_hash=hash_token(secrets.token_urlsafe()),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scope="jobs:run",
        )
        access = secrets.token_urlsafe(32)
        self.sessions.issue_access_token(session.id, token_hash=hash_token(access), ttl_seconds=600)
        return session.id, access

    def test_logs_are_read_like_the_execution_and_every_read_is_audited(self):
        execution_id, _ = self.finished(say("visible to readers"))
        nonmember = self.identities.create_user(display_name="nonmember").id
        cases = {
            "other Project": self.token_outsider,
            "nonmember": self.token(nonmember),
        }
        for name, token in cases.items():
            with self.subTest(name):
                for call in (self.get, self.log):
                    refused = self.refused(lambda c=call, t=token: c(execution_id, token=t))
                    self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        self.assertEqual(self.audited_reads(), [])
        self.assertEqual(len(self.audited_reads("denied")), 4)
        self.assertEqual(self.reads(), [])
        # The Project owner may read another member's log; each read is recorded.
        owner_log = self.log(execution_id, token=self.token(self.owner))
        self.assertIn(b"visible to readers", owner_log.data)
        self.log(execution_id, offset=0, limit=10)
        reads = self.audited_reads()
        self.assertEqual(
            [(r["outcome"], r["resource_id"]) for r in reads],
            [
                ("succeeded", execution_id),
                ("succeeded", execution_id),
            ],
        )
        self.assertEqual(reads[1]["details"]["read"], "output")
        self.assertEqual((reads[1]["details"]["offset"], reads[1]["details"]["limit"]), (0, 10))
        self.assertNotIn("visible to readers", str(reads))

    def test_results_and_logs_are_read_only_by_managers_and_the_owner(self):
        execution_id, _ = self.finished(say("member-only output"))
        self.assertEqual(self.get(execution_id).state, "SUCCEEDED")
        other = self.identities.create_user(display_name="other").id
        self.projects.add_member(browser(self.owner), self.project, other, "member")
        viewer = self.identities.create_user(display_name="viewer").id
        self.projects.add_member(browser(self.owner), self.project, viewer, "viewer")
        refused_cases = {
            "another member": self.token(other),
            "viewer": self.token(viewer),
            "viewer without jobs:run": self.token(viewer, scope="projects:read"),
            "the owner without jobs:run": self.token(self.member, scope="projects:read"),
        }
        for name, token in refused_cases.items():
            with self.subTest(name):
                # The execution itself stays readable: only its output is withheld.
                self.assertEqual(self.get(execution_id, token=token).state, "SUCCEEDED")
                for call in (self.result, self.log):
                    refused = self.refused(lambda c=call, t=token: c(execution_id, token=t))
                    self.assertEqual(refused.code(), grpc.StatusCode.PERMISSION_DENIED)
                    self.assertIn("artifact.read_sensitive", refused.details())
        self.assertEqual(self.reads(), [])
        self.assertEqual(self.audited_reads(), [])
        denied = self.sql(
            "SELECT count(*) AS n FROM security_audit_events "
            "WHERE event = 'artifact.read_sensitive' AND outcome = 'denied'"
        )
        self.assertEqual(denied[0]["n"], 2 * len(refused_cases))
        for token in (self.token_member, self.token(self.owner)):
            self.assertEqual(cloudpickle.loads(self.result(execution_id, token=token).result), 42)
            self.assertIn(b"member-only output", self.log(execution_id, token=token).data)

    def test_the_worker_log_is_for_platform_admins_with_any_project_role(self):
        execution_id, _ = self.finished(say("worker log authz"))
        # The submitter and the Project owner read the output, not the worker log.
        for token in (self.token_member, self.token(self.owner)):
            refused = self.refused(lambda t=token: self.worker_log(execution_id, token=t))
            self.assertEqual(refused.code(), grpc.StatusCode.PERMISSION_DENIED)
            self.assertIn("platform_admin_required", refused.details())
        self.assertEqual(self.reads(), [])
        self.assertEqual(self.audited_reads(), [])
        denied = self.sql(
            "SELECT details FROM security_audit_events WHERE event = 'artifact.read_sensitive' "
            "AND outcome = 'denied' ORDER BY id"
        )
        self.assertEqual(
            [(d["details"]["read"], d["details"]["execution_id"]) for d in denied],
            [("worker_log", execution_id)] * 2,
        )
        # A platform_admin outside the Project is still refused as not found.
        outsider = self.identities.create_user(display_name="root").id
        self.make_admin(outsider)
        refused = self.refused(lambda: self.worker_log(execution_id, token=self.token(outsider)))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        # A platform_admin who may read the output reads it, and the read is recorded.
        self.make_admin()
        self.assertTrue(self.worker_log(execution_id).exists)
        [read] = self.audited_reads()
        self.assertEqual(read["details"]["read"], "worker_log")
        self.assertFalse(read["details"]["platform_admin_only"])
        # Revoking the role refuses the next read.
        self.identities.revoke_platform_role(self.member, "platform_admin")
        refused = self.refused(lambda: self.worker_log(execution_id))
        self.assertEqual(refused.code(), grpc.StatusCode.PERMISSION_DENIED)

    def test_a_platform_admin_viewer_reads_the_worker_log_but_not_the_output(self):
        execution_id, _ = self.finished(say("worker log negatives"))
        # #430: a platform_admin who is a viewer reads the worker log, audited as
        # allowed by the platform role alone, and still not the run's output.
        viewer = self.identities.create_user(display_name="viewer").id
        self.projects.add_member(browser(self.owner), self.project, viewer, "viewer")
        self.make_admin(viewer)
        self.assertTrue(self.worker_log(execution_id, token=self.token(viewer)).exists)
        [read] = self.audited_reads()
        self.assertEqual(
            (read["details"]["read"], read["details"]["platform_admin_only"]), ("worker_log", True)
        )
        refused = self.refused(lambda: self.log(execution_id, token=self.token(viewer)))
        self.assertEqual(refused.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertNotIn("platform_admin_required", refused.details())
        # A platform_admin's revoked session is refused before anything is read.
        self.make_admin()
        session_id, token = self.session_token(self.member)
        self.assertTrue(self.worker_log(execution_id, token=token).exists)
        self.identities.revoke_session(session_id)
        refused = self.refused(lambda: self.worker_log(execution_id, token=token))
        self.assertEqual(refused.code(), grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(len(self.reads()), 2)

    def test_revoked_access_is_refused_from_the_next_read(self):
        execution_id, _ = self.finished()
        session_id, token = self.session_token(self.member)
        self.assertTrue(self.log(execution_id, token=token).exists)
        self.identities.revoke_session(session_id)
        refused = self.refused(lambda: self.log(execution_id, token=token))
        self.assertEqual(refused.code(), grpc.StatusCode.UNAUTHENTICATED)
        # A member removed from the Project loses access to the executions they ran.
        self.projects.remove_member(browser(self.owner), self.project, self.member)
        refused = self.refused(lambda: self.log(execution_id))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        # Revoking the Platform's grant refuses even the Project owner.
        owner = self.token(self.owner)
        self.assertTrue(self.log(execution_id, token=owner).exists)
        self.platforms.revoke_project(self.platform_id, self.project, **OPS)
        refused = self.refused(lambda: self.log(execution_id, token=owner))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        self.assertEqual(len(self.reads()), 2)
