"""Runs on a Platform with a wheel store (#435): checks before admission, the wait, the
shared download and build, and every way a wait ends.

Real gRPC calls against PostgreSQL and `FakeHpc`, with the real login-node and build
scripts. Three things are stand-ins: the wheel selection, `curl`, and uv in the image,
which installs nothing.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import os
import shutil
import signal
import threading
import time
from collections.abc import Callable
from concurrent import futures
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, cast
from unittest import mock

import cloudpickle
import grpc
import pytest
from test_detached import _DetachedBase
from test_registry_admission import OPS
from test_service_execution import _ServiceBase
from test_submission_golden import LOCK, PAYLOAD, PYPROJECT
from test_wheel_store import DATA, SYSTEM, _hold, _wheel

from nest import controller, wheel_store
from nest.admission import AdmissionRefusedError, RegistryAdmission, SubmissionFencedError
from nest.auth.executions_api import ExecutionConsole
from nest.backends.slurm import (
    ENVIRONMENT_USE_MARK,
    SlurmBackend,
    SlurmConfig,
    environment_id,
)
from nest.backends.transport import CommandResult
from nest.config import AUTO_PARTITION, AdmissionLimits
from nest.controller import ExecutionService, build_packages, build_scratch
from nest.db.connection import DatabaseError
from nest.db.packages import EnvironmentUse, PackageRegistry
from nest.db.scratch import ScratchIndex
from nest.detached import DetachedRunner
from nest.environment_checks import Review
from nest.errors import SlurmJobError, SSHError, SubmissionUnknownError
from nest.gpu_types import PartitionCapability, PlatformCapabilities
from nest.package_errors import PackageError
from nest.package_runs import EnvironmentGoneError, PackageRun, PackageRuns, preparation_key
from nest.proto import execution_pb2, execution_pb2_grpc
from nest.scratch import Rebuildable, ScratchMaintainer
from nest.shared_preparation import (
    Key,
    Member,
    MemberDropped,
    Preparations,
    Times,
    WaitingFull,
)
from nest.wheel_selection import Refusal, SelectionError, UnsupportedPackagesError
from nest.wheel_store import WheelStore

WHEEL = _wheel()
UV = """#!/bin/bash
if [[ "$1" == venv ]]; then exec "$FAKE_HPC_PYTHON" -m venv --without-pip "$2"; fi
if [[ "$1" == pip ]]; then exit 0; fi
exec {original} "$@"
"""


_ACTIVE = PackageRegistry.active_downloads


class Selector:
    """Stands in for the wheel selection."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.answer: Any = (WHEEL,)

    def select(self, pyproject_toml, uv_lock, machine, *, user, wanted=lambda: True):
        self.calls.append((pyproject_toml, uv_lock, machine, user))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def policy(self) -> str:
        return "d" * 64


class _StoreBase(_DetachedBase):
    """The Platform `nano` without a compute network, with a wheel store."""

    __test__ = False
    capacity = 8
    ssh_timeout = 60.0
    limits: ClassVar[AdmissionLimits] = AdmissionLimits(active_per_user=8, environment_builds=1)
    times: ClassVar[Times] = Times(download=60, slot=60, build=60)
    downloads = 4
    blocking_seconds: ClassVar[float | None] = None

    def serve(self, admission, backend=None):
        root = self.hpc.base.parent
        (root / "fs").mkdir(exist_ok=True)
        (root / "tools").mkdir(exist_ok=True)
        (root / "wheel").write_bytes(DATA)
        # Copies the wheel once `gate` exists, counts its calls and records its PID.
        self.curl_log, self.curl_gate = root / "curl.log", root / "gate"
        self.curl_gate.touch()
        self.curl, self.curl_pids = root / "tools" / "curl", root / "curl-pids"
        curl = self.curl
        curl.write_text(
            '#!/bin/bash\nwhile [[ "$1" != --output ]]; do shift; done\n'
            f"echo $$ >> {self.curl_pids}\necho x >> {self.curl_log}\n{_hold(self.curl_gate)}\n"
            f'cat {root}/wheel > "$2"; printf 200\n'
        )
        curl.chmod(0o755)
        uv = self.hpc.bin / "uv"
        if not (self.hpc.bin / "uv-original").exists():
            uv.rename(self.hpc.bin / "uv-original")
            uv.write_text(UV.format(original=self.hpc.bin / "uv-original"))
            uv.chmod(0o755)

        self.store_path = str(root / "fs/store")
        self.profile = dataclasses.replace(
            self.profile, compute_network="none", wheel_store=self.store_path
        )
        self.backend = SlurmBackend(
            dataclasses.replace(self.backend.config, compute_network="none")
        )
        self.admission = RegistryAdmission(
            self.db,
            self.backend,
            self.profile,
            self.platform_id,
            audit=self.audit,
            limits=self.limits,
        )
        self.selector, self.background = Selector(), Selector()
        self.store = WheelStore(
            self.backend.transport,
            self.store_path,
            str(self.hpc.base),
            self.platform_id,
            tools=f"{curl.parent}:{SYSTEM}",
        )
        stub = self.serve_runs()
        self.runs.start()
        return stub

    def serve_runs(self):
        self.runner = DetachedRunner(self.capacity)
        self.addCleanup(self.runner.shutdown, False)
        self.runs = PackageRuns(
            self.admission,
            self.store,
            cast(Any, self.selector),
            background=cast(Any, self.background),
            downloads=self.downloads,
            times=self.times,
            runner=self.runner,
            blocking_seconds=self.blocking_seconds,
        )
        self.addCleanup(self.runs.close)
        self.addCleanup(self.end_downloads)
        self.service = ExecutionService(
            self.backend,
            executor="slurm",
            jobs=self.jobs,
            access=self.access,
            admission=self.admission,
            detached=self.runner,
            packages=self.runs,
        )
        self.threads = futures.ThreadPoolExecutor(max_workers=16)
        self.addCleanup(self.threads.shutdown, False)
        server = grpc.server(self.threads)
        execution_pb2_grpc.add_ExecutionServiceServicer_to_server(self.service, server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        self.addCleanup(server.stop, None)
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        self.addCleanup(channel.close)
        return execution_pb2_grpc.ExecutionServiceStub(channel)

    # Calls --------------------------------------------------------------------

    def request(self, lock: bytes = LOCK, environment: bool = True, **fields):
        request = execution_pb2.ExecuteRequest(payload=PAYLOAD, **fields)
        if environment:
            request.environment.pyproject_toml = PYPROJECT
            request.environment.uv_lock = lock
        return request

    def blocking(self, request=None, token=None, project=None, timeout=60, **extra):
        """A blocking call that goes on in the background."""
        return self.stub.Execute.future(
            request or self.request(),
            timeout=timeout,
            metadata=self.metadata(token, project, **extra),
        )

    def detached(self, request=None, token=None, project=None, key=None) -> str:
        reply = self.stub.SubmitExecution(
            request or self.request(),
            timeout=30,
            metadata=self.metadata(
                token, project, x_nest_idempotency_key=key or f"key-{time.monotonic_ns()}"
            ),
        )
        self.assertEqual(reply.state, "PREPARING")
        return reply.execution_id

    def failure(self, call) -> grpc.Call:
        """The status of a blocking call that ends with an error."""
        with self.assertRaises(grpc.RpcError):
            call.result(60)
        return cast(grpc.Call, call)

    def console(self, token=None, project=None) -> tuple[ExecutionConsole, Any, Any]:
        """The Console's view of the runs, with the caller and Project to ask it for."""
        who = self.access.authenticate(self.metadata(token, project), "Console")
        return ExecutionConsole(self.access, self.admission), who, project or self.project

    def value(self, call):
        return cloudpickle.loads(call.result(60).result)

    # Waiting for something ------------------------------------------------------

    def until(self, what: Callable[[], Any], seconds: float = 30):
        deadline = time.monotonic() + seconds
        while not (found := what()):
            self.assertLess(time.monotonic(), deadline, "never happened")
            time.sleep(0.02)
        return found

    def ended(self, execution_id: str, state: str = "SUCCEEDED", token=None):
        return self.until(
            lambda: (s := self.get(execution_id, token)).terminal and s, 60
        ) and self.assertStatus(execution_id, state, token)

    def assertStatus(self, execution_id, state, token=None):
        status = self.get(execution_id, token)
        self.assertEqual(status.state, state, status)
        return status

    def ready(self, *answers: bool | None):
        """The checks of the shared preparations answer this, the last one from then on."""
        left = list(answers)
        return mock.patch.object(
            self.runs.preparations,
            "_ready",
            side_effect=lambda key, timeout: left.pop(0) if len(left) > 1 else left[0],
        )

    def hold_download(self) -> None:
        self.curl_gate.unlink()

    def end_downloads(self) -> None:
        """Before the test's folder goes, or a `curl` that waits would miss the gate."""
        self.curl_gate.touch()
        self.until(lambda: not self.waiting_curls())

    def waiting_curls(self) -> list[str]:
        """The PIDs that the fake `curl` recorded and that are still that program."""
        left = []
        for pid in self.curl_pids.read_text().split() if self.curl_pids.exists() else ():
            with contextlib.suppress(OSError):
                if str(self.curl).encode() in Path(f"/proc/{pid}/cmdline").read_bytes():
                    left.append(pid)
        return left

    def downloading(self) -> None:
        self.until(self.curl_log.exists)

    def curls(self) -> int:
        return len(self.curl_log.read_text().split()) if self.curl_log.exists() else 0

    def store_steps(self) -> list[str]:
        """The steps that the store's script runs from now on."""
        steps: list[str] = []
        step = WheelStore._step

        def note(store, op, *args, **kwargs):
            steps.append(op)
            return step(store, op, *args, **kwargs)

        patcher = mock.patch.object(WheelStore, "_step", autospec=True, side_effect=note)
        patcher.start()
        self.addCleanup(patcher.stop)
        return steps

    def waiting(self, count: int) -> None:
        """Until so many admitted runs wait."""
        self.until(lambda: len(self.runs._runs) == count)

    def builds(self) -> list[dict]:
        return [c for c in self.sbatch_calls() if c["script"].endswith("environment-smoke.sbatch")]

    def workers(self) -> list[dict]:
        return [c for c in self.sbatch_calls() if c not in self.builds()]

    def free(self) -> None:
        """Every slot, thread and place in memory is given back."""
        self.idle()
        shared = self.runs.preparations
        self.until(lambda: not self.runs._runs and shared._slots.held() == 0)
        self.until(lambda: not shared._groups and not shared._ended and shared._bytes == 0)
        self.assertEqual((self.runs._entries, self.runs._active), ([], 0))
        self.admission.environment_slot().release()
        for _ in range(self.capacity):
            self.assertTrue(self.runner.reserve())
        for _ in range(self.capacity):
            self.runner.release()
        self.assertEqual(self.held(), [])


class RunTests(_StoreBase):
    __test__ = True

    def test_a_blocking_call_downloads_builds_and_runs_and_the_next_finds_it_ready(self):
        self.assertEqual(self.value(self.blocking()), 42)
        [build] = self.builds()
        listing = hashlib.sha256(f"{WHEEL.sha256}  {WHEEL.filename}\n".encode()).hexdigest()
        self.assertEqual(build["args"][-2:], [self.store_path, listing])
        self.assertEqual(self.selector.calls, [(PYPROJECT, LOCK, "x86_64", mock.ANY)])
        self.assertEqual(self.curls(), 1)
        self.free()
        self.assertEqual(self.value(self.blocking()), 42)
        self.assertEqual((len(self.builds()), len(self.workers())), (1, 2))
        self.assertEqual((len(self.selector.calls), self.curls()), (1, 1))
        [first, second] = self.attempts()
        self.assertEqual((first["status"], second["status"]), ("succeeded", "succeeded"))
        rows = self.sql("SELECT * FROM attempt_package_downloads")
        self.assertEqual([(r["attempt_id"], r["reason"]) for r in rows], [(first["id"], None)])
        self.free()

    def test_a_full_store_makes_room_for_a_run(self):
        self.store.prepare([])
        old = Path(self.store_path, "wheels", "a" * 64)
        old.write_bytes(bytes(1_000_000))
        self.sql(
            "INSERT INTO wheel_lists (platform_id, list_sha256, wheels, created_at) "
            "VALUES (%s, %s, %s, now() - interval '2 days')",
            self.platform_id,
            "1" * 64,
            ["a" * 64],
        )
        used = self.store.prepare([WHEEL]).used
        assert used is not None
        self.runs.cleaner.space.limit = used
        with mock.patch.object(wheel_store, "MARKER_AGE", timedelta(0)):
            self.assertEqual(self.value(self.blocking()), 42)
        self.assertFalse(old.exists())
        jobs = self.runs.cleaner.jobs
        assert jobs is not None
        self.assertIs(jobs._slurm, self.backend)
        self.assertEqual(jobs._platform_id, self.platform_id)
        self.free()
        self.runs.close()
        self.until(lambda: "nest-store-cleanup" not in [t.name for t in threading.enumerate()])

    def test_detached_runs_share_everything_and_wait_without_a_thread(self):
        self.hold_download()
        ids = [self.detached() for _ in range(3)]
        self.downloading()
        self.waiting(3)
        # Not one of the preparation threads is taken, nor the build slot.
        for _ in range(self.capacity):
            self.assertTrue(self.runner.reserve())
        for _ in range(self.capacity):
            self.runner.release()
        self.admission.environment_slot().release()
        self.assertEqual(self.sbatch_calls(), [])
        self.curl_gate.touch()
        for execution_id in ids:
            self.ended(execution_id)
        self.assertEqual((len(self.builds()), len(self.workers())), (1, 3))
        self.assertEqual((len(self.selector.calls), self.curls()), (1, 1))
        # Ready now: no download, no build and no selection.
        self.ended(self.detached())
        self.assertEqual((len(self.builds()), len(self.selector.calls)), (1, 1))
        self.free()

    def test_a_blocking_and_a_detached_run_share_a_download(self):
        self.hold_download()
        call = self.blocking()
        self.downloading()
        execution_id = self.detached()
        self.waiting(2)
        self.curl_gate.touch()
        self.assertEqual(self.value(call), 42)
        self.ended(execution_id)
        self.assertEqual((len(self.builds()), self.curls()), (1, 1))
        self.free()

    def test_a_call_without_an_environment_is_untouched(self):
        with mock.patch.object(PackageRuns, "run", side_effect=AssertionError):
            self.assertEqual(self.value(self.blocking(self.request(environment=False))), 42)
            self.ended(self.detached(self.request(environment=False)))
        self.assertEqual(self.selector.calls, [])
        self.free()

    def test_the_files_reach_join_the_key_and_the_build_byte_for_byte(self):
        join, seen = Preparations.join, []

        def spy(shared, key, files, principal, **rest):
            seen.append((key, files))
            return join(shared, key, files, principal, **rest)

        with mock.patch.object(Preparations, "join", autospec=True, side_effect=spy):
            for lock in (LOCK, LOCK.replace(b"\n", b"\r\n")):
                self.assertEqual(self.value(self.blocking(self.request(lock))), 42)
        (unix, first), (windows, second) = seen
        self.assertEqual(first, (PYPROJECT, LOCK))
        self.assertEqual(second, (PYPROJECT, LOCK.replace(b"\n", b"\r\n")))
        self.assertNotEqual(unix, windows)
        for key, files in seen:
            self.assertEqual(key, preparation_key(files, key.architecture))
            staged = self.hpc.base / "environments" / key.environment_id
            self.assertEqual((staged / "uv.lock").read_bytes(), files[1])

    def test_files_that_do_not_belong_to_the_key_are_a_plain_internal_error(self):
        self.hold_download()
        self.detached()
        self.downloading()
        with mock.patch("nest.package_runs.environment_id", return_value="f" * 64):
            first = self.detached(self.request(b"version = 1\nrevision = 1\n"))
            self.waiting(2)
            other = self.request(b"version = 1\nrevision = 2\n")
            for call in (
                self.failure(self.blocking(other)),
                self.refused(lambda: self.detached(other)),
            ):
                self.assertEqual(call.code(), grpc.StatusCode.INTERNAL)
                self.assertEqual(
                    call.details(), "The environment's files and its key don't belong together"
                )
        self.assertEqual(len(self.attempts()), 2)
        self.cancel(first)


class RefusalTests(_StoreBase):
    __test__ = True
    downloads = 1

    def both(self, request=None, **extra) -> list[grpc.Call]:
        return [
            self.failure(self.blocking(request, **extra)),
            self.refused(lambda: self.detached(request, **extra)),
        ]

    def kind(self, call: grpc.Call) -> str | None:
        return dict(call.trailing_metadata() or ()).get("nest-error-kind")

    def nothing_admitted(self) -> None:
        self.assertEqual(self.sql("SELECT * FROM executions"), [])
        self.assertEqual(self.sbatch_calls(), [])

    def test_an_unauthorized_call_never_joins_or_runs_a_command(self):
        with mock.patch.object(Preparations, "join", side_effect=AssertionError):
            for extra, code in (
                ({"token": "wrong"}, grpc.StatusCode.UNAUTHENTICATED),
                ({"project": self.other}, grpc.StatusCode.NOT_FOUND),
            ):
                for call in self.both(**extra):
                    self.assertEqual(call.code(), code)
        self.assert_nothing_sent()
        self.nothing_admitted()

    def test_unsupported_packages_are_refused_before_admission(self):
        self.selector.answer = UnsupportedPackagesError([Refusal("torch", "2.0", "git")])
        for call in self.both():
            self.assertEqual(call.code(), grpc.StatusCode.FAILED_PRECONDITION)
            self.assertEqual(self.kind(call), "unsupported_packages")
            self.assertIn("torch 2.0 comes from Git", call.details())
        self.nothing_admitted()
        self.free()

    def test_a_check_without_an_answer_admits_and_refuses_later_with_the_same_words(self):
        self.selector.answer = UnsupportedPackagesError([Refusal("torch", "2.0", "git")])
        early, _ = self.both()
        ready = SlurmBackend.environment_ready

        def unanswered(backend, env_dir, *, architecture=None, timeout=None):
            if timeout is not None:
                raise TimeoutError
            return ready(backend, env_dir, architecture=architecture)

        with (
            mock.patch.object(
                SlurmBackend, "environment_ready", autospec=True, side_effect=unanswered
            ),
            mock.patch.object(Times, "update", 0.1),
        ):
            late = self.failure(self.blocking())
            execution_id = self.detached()
            status = self.ended(execution_id, "FAILED")
        self.assertEqual((late.code(), late.details()), (early.code(), early.details()))
        self.assertEqual(self.kind(late), "unsupported_packages")
        self.assertEqual(
            (status.error_kind, status.error_message), (self.kind(late), late.details())
        )
        self.assertEqual([a["status"] for a in self.attempts()], ["failed", "failed"])
        self.free()

    def test_without_a_free_slot_a_new_download_is_refused_but_joining_is_not(self):
        self.hold_download()
        first = self.detached()
        self.downloading()
        for call in self.both(self.request(b"version = 1\nrevision = 2\n")):
            self.assertEqual(call.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)
            self.assertEqual(self.kind(call), "limit_package_downloads")
            self.assertIn("You already have 1 package download running", call.details())
        second = self.detached()
        self.curl_gate.touch()
        self.ended(first)
        self.ended(second)
        self.free()

    def test_a_repeated_key_is_answered_before_anything_else(self):
        self.assertEqual(self.value(self.blocking(x_nest_idempotency_key="one")), 42)
        execution_id = self.detached(key="two")
        self.ended(execution_id)
        with mock.patch.object(Preparations, "join", side_effect=AssertionError):
            again = self.failure(self.blocking(x_nest_idempotency_key="one"))
            self.assertEqual(again.code(), grpc.StatusCode.ALREADY_EXISTS)
            reply = self.stub.SubmitExecution(
                self.request(), metadata=self.metadata(x_nest_idempotency_key="two")
            )
            self.assertEqual(reply.execution_id, execution_id)

    def test_memory_for_waiting_runs_is_limited_before_and_after_admission(self):
        self.runs.preparations._max_bytes = 10
        for call in self.both():
            self.assertEqual(self.kind(call), "limit_waiting_runs")
        self.nothing_admitted()
        # The architecture is known only now, and the memory is gone meanwhile.
        with mock.patch("nest.package_runs.PackageRun.check"):
            for call in self.both():
                self.assertEqual(self.kind(call), "limit_waiting_runs")
        self.assertEqual([a["status"] for a in self.attempts()], ["failed", "failed"])
        self.runs.preparations._max_bytes = 1 << 30
        self.free()


class _SameAnswer(_StoreBase):
    """A call may use the login node before its admission only by the admission's rules, so
    a refused one is answered as on a Platform without a wheel store (ruling 8120282913)."""

    __test__ = False

    def answers(self, keys=("new-1", "new-2"), known=False, **extra) -> list[tuple]:
        """What a blocking and a detached call are told, and what is recorded of each. The
        execution ID counts only for a key that is `known`: another call has a new one."""
        found = []
        for rpc, key in zip((self.stub.Execute, self.stub.SubmitExecution), keys, strict=True):
            [last] = self.sql("SELECT coalesce(max(id), 0) AS id FROM security_audit_events")
            metadata = self.metadata(
                extra.get("token"),
                **{k: v for k, v in extra.items() if k != "token"},
                x_nest_idempotency_key=key,
            )
            try:
                reply = rpc(self.request(), timeout=60, metadata=metadata)
                told: tuple = (reply.execution_id, reply.state)
            except grpc.RpcError as error:
                call = cast(grpc.Call, error)
                trailers = dict(call.trailing_metadata() or ())
                if not known:
                    trailers.pop("nest-execution-id", None)
                told = (call.code(), call.details(), trailers)
            rows = self.sql(
                "SELECT event, outcome, reason, actor_user_id, session_id, project_id, "
                "resource_type, details FROM security_audit_events WHERE id > %s ORDER BY id",
                last["id"],
            )
            for row in rows:
                row["details"].pop("execution_id", None)
            found.append((told, rows))
        return found

    def refused_the_same(self, code: grpc.StatusCode, reason: str, **extra) -> None:
        """Both calls are refused for `reason`, before anything of the wheel store runs."""
        ssh = len(self.hpc.calls("ssh"))
        with mock.patch.object(self.service, "packages", None):
            before = self.answers(**extra)
        never = AssertionError("a refused call must not get here")
        with (
            mock.patch.object(Preparations, "join", side_effect=never) as join,
            mock.patch.object(self.runs, "_may_start", side_effect=never) as start,
            mock.patch.object(PackageRun, "check", side_effect=never) as check,
            mock.patch.object(self.service, "_has_attempt", side_effect=never) as look,
        ):
            now = self.answers(**extra)
        self.assertEqual(now, before)
        for told, rows in now:
            self.assertEqual(told[0], code)
            if reason == "platform_not_found":
                self.assertIn("Platform not found", told[1])
            else:
                self.assertIn(f"[{reason}]", told[1])
            refusals = [r for r in rows if r["event"] == "execution.admit"]
            self.assertEqual([(r["outcome"], r["reason"]) for r in refusals], [("denied", reason)])
        self.assertFalse(join.called or start.called or check.called or look.called)
        self.assertEqual((len(self.hpc.calls("ssh")), self.selector.calls), (ssh, []))
        self.assertEqual((self.runs.preparations._groups, self.curls()), ({}, 0))
        self.free()


class AuthorizationTests(_SameAnswer):
    __test__ = True

    def test_an_authority_that_is_not_permitted(self):
        self.refused_the_same(
            grpc.StatusCode.PERMISSION_DENIED,
            "authority_not_permitted",
            x_nest_execution_authority="user_owned",
        )

    def test_an_unknown_platform_and_one_that_is_not_served(self):
        self.refused_the_same(
            grpc.StatusCode.NOT_FOUND, "platform_not_found", x_nest_platform="nope"
        )
        beta = self.platforms.create_platform("beta", "Beta", **OPS)
        self.platforms.add_login_node(beta.id, "login.beta", transport_modes=["A"], **OPS)
        self.platforms.grant_project(beta.id, self.project, **OPS)
        self.refused_the_same(
            grpc.StatusCode.FAILED_PRECONDITION, "platform_not_served", x_nest_platform="beta"
        )

    def test_a_project_without_a_grant(self):
        self.platforms.revoke_project(self.platform_id, self.project, **OPS)
        self.refused_the_same(grpc.StatusCode.FAILED_PRECONDITION, "none_authorized")

    def test_a_project_without_an_account(self):
        for account in ("proj", "spare"):
            self.accounts.unlink_project(self.project, self.platform_id, account, **OPS)
        self.refused_the_same(grpc.StatusCode.PERMISSION_DENIED, "no_account")

    def test_a_login_node_that_this_controller_does_not_reach(self):
        config = dataclasses.replace(
            self.backend.config, ssh_host="elsewhere", allowed_hosts=("elsewhere",)
        )
        self.admission.backend = SlurmBackend(config)
        self.refused_the_same(grpc.StatusCode.FAILED_PRECONDITION, "endpoint_not_served")

    def test_an_identity_that_is_not_the_controllers(self):
        source = self.admission.identities

        class Bound:
            def resolve(self, *args):
                trusted = source.resolve(*args)
                principal = dataclasses.replace(trusted.principal, binding_id="b-1")
                return dataclasses.replace(trusted, principal=principal)

        self.admission.identities = cast(Any, Bound())
        self.refused_the_same(grpc.StatusCode.PERMISSION_DENIED, "identity_not_allowed")

    def test_a_repeat_is_answered_as_without_a_store(self):
        self.assertEqual(self.value(self.blocking(x_nest_idempotency_key="one")), 42)
        execution_id = self.detached(key="two")
        self.ended(execution_id)
        with mock.patch.object(self.service, "packages", None):
            before = self.answers(keys=("one", "two"), known=True)
        with mock.patch.object(Preparations, "join", side_effect=AssertionError):
            self.assertEqual(self.answers(keys=("one", "two"), known=True), before)
        self.assertEqual(before[0][0][0], grpc.StatusCode.ALREADY_EXISTS)
        self.assertEqual(before[1][0], (execution_id, "SUCCEEDED"))
        # Without the permission `Execute` refuses every key. `SubmitExecution` looks up the
        # caller's own runs first, so a known key still gets its run, with or without a store.
        self.platforms.revoke_project(self.platform_id, self.project, **OPS)
        attempts, ssh = self.attempts(), len(self.hpc.calls("ssh"))
        for keys in (("one", "two"), ("three", "four")):
            with mock.patch.object(self.service, "packages", None):
                before = self.answers(keys=keys)
            with mock.patch.object(Preparations, "join", side_effect=AssertionError):
                now = self.answers(keys=keys)
            self.assertEqual(now, before, keys)
            blocking, detached = (told for told, _ in now)
            refused = [blocking]
            if keys == ("one", "two"):
                self.assertEqual(detached, (execution_id, "SUCCEEDED"))
            else:
                refused.append(detached)
            for told in refused:
                self.assertEqual(told[0], grpc.StatusCode.FAILED_PRECONDITION)
                self.assertIn("[none_authorized]", told[1])
        # No repeat started an attempt or reached the login node.
        self.assertEqual((self.attempts(), len(self.hpc.calls("ssh"))), (attempts, ssh))
        self.free()

    def test_a_permission_that_is_withdrawn_during_the_check_is_refused(self):
        check = PackageRun.check
        shared = self.runs.preparations
        for call in (self.blocking, self.detached):
            with self.subTest(call=call.__name__):
                [last] = self.sql("SELECT coalesce(max(id), 0) AS id FROM security_audit_events")
                joined = []

                def withdraw(run, submission, joined=joined):
                    check(run, submission)
                    joined.append(len(shared._groups))
                    self.platforms.revoke_project(self.platform_id, self.project, **OPS)

                with (
                    mock.patch.object(PackageRun, "check", autospec=True, side_effect=withdraw),
                    self.assertRaises(grpc.RpcError) as raised,
                ):
                    cast(Any, call()).result(30)
                error = cast(grpc.Call, raised.exception)
                self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
                self.assertIn("[none_authorized]", error.details())
                self.assertEqual(joined, [1])
                self.assertEqual((shared._groups, shared._slots.held(), shared._bytes), ({}, 0, 0))
                rows = self.sql(
                    "SELECT outcome, reason FROM security_audit_events "
                    "WHERE id > %s AND event = 'execution.admit'",
                    last["id"],
                )
                self.assertEqual(rows, [{"outcome": "denied", "reason": "none_authorized"}])
                self.platforms.grant_project(self.platform_id, self.project, **OPS)
                self.accounts.link_project(
                    self.project, self.platform_id, "proj", modes=["A"], default=True, **OPS
                )
        self.assertEqual((self.curls(), self.sbatch_calls()), (0, []))
        self.assertEqual(self.sql("SELECT * FROM executions"), [])
        self.free()

    def test_the_rules_run_once_for_a_call_without_a_store_and_again_with_one(self):
        decide = RegistryAdmission._authorize
        with mock.patch.object(
            RegistryAdmission, "_authorize", autospec=True, side_effect=decide
        ) as rules:
            for environment, count in ((False, 1), (True, 2)):
                for call in (self.blocking, self.detached):
                    with self.subTest(environment=environment, call=call.__name__):
                        rules.reset_mock()
                        done = call(self.request(environment=environment))
                        if isinstance(done, str):
                            self.ended(done)
                        else:
                            self.assertEqual(self.value(done), 42)
                        self.assertEqual(rules.call_count, count)
        # A permitted call is recorded once, by its admission.
        rows = self.sql(
            "SELECT outcome, count(*) AS n FROM security_audit_events "
            "WHERE event = 'execution.admit' GROUP BY outcome"
        )
        self.assertEqual(rows, [{"outcome": "succeeded", "n": 4}])

    def test_a_controller_that_cannot_read_lockfiles_refuses_before_admission(self):
        self.selector.answer = SelectionError("unavailable")
        for call in (self.blocking, self.detached):
            with self.assertRaises(grpc.RpcError) as raised:
                cast(Any, call()).result(30)
            error = cast(grpc.Call, raised.exception)
            self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
            self.assertEqual(
                dict(error.trailing_metadata() or ())["nest-error-kind"], "unsupported_packages"
            )
            self.assertIn(
                "This Controller can't read lockfiles. Ask your operator.", error.details()
            )
        self.assertEqual(self.sql("SELECT * FROM executions"), [])
        self.assertEqual((self.curls(), self.sbatch_calls()), (0, []))
        self.free()


class ServiceAuthorizationTests(_ServiceBase, _SameAnswer):
    __test__ = True
    limits = AdmissionLimits(active_per_user=8, environment_builds=1)

    def test_a_service_principal_on_mode_b(self):
        self.admission.profile = dataclasses.replace(self.admission.profile, ssh_mode="B")
        self.refused_the_same(
            grpc.StatusCode.PERMISSION_DENIED, "service_mode_unsupported", token=self.svc
        )


class StartsTests(_StoreBase):
    __test__ = True
    limits = AdmissionLimits(active_per_user=8, environment_builds=1, submissions_per_minute=2)

    def test_refused_calls_cannot_start_more_checks_than_the_limit_and_joining_is_free(self):
        self.selector.answer = UnsupportedPackagesError([Refusal("torch", "2.0", "git")])
        for _ in range(2):
            self.failure(self.blocking())
        asked = len(self.hpc.calls("ssh"))
        call = self.failure(self.blocking())
        self.assertEqual(call.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)
        self.assertIn("[limit_submissions_per_minute]", call.details())
        self.assertEqual(len(self.hpc.calls("ssh")), asked)
        # Another user isn't concerned, and joining theirs is no start.
        self.selector.answer = (WHEEL,)
        self.hold_download()
        theirs = self.detached(token=self.token(self.owner))
        self.downloading()
        mine = self.detached()
        self.curl_gate.touch()
        self.ended(theirs, token=self.token(self.owner))
        self.ended(mine)


class AdmissionTests(_StoreBase):
    """Between the check and the admission (ruling 8113371457)."""

    __test__ = True

    def test_nothing_is_downloaded_until_a_run_is_admitted(self):
        steps = self.store_steps()
        gate = self.gate(RegistryAdmission, "admit")
        calls = [self.blocking(), self.blocking()]
        shared = self.runs.preparations
        self.until(lambda: gate.reached.is_set() and shared._slots.held() == 1)
        self.until(lambda: sum(len(g.members) for g in shared._groups.values()) == 2)
        for _ in range(5):
            shared.tick()
            time.sleep(0.3)
        self.assertEqual((self.curls(), steps), (0, []))
        # Both waited too long for their admission and must join again.
        shared._times = dataclasses.replace(shared._times, admission=0.0)
        shared.tick()
        self.assertFalse(shared._groups)
        self.assertEqual(shared._slots.held(), 0)
        shared._times = self.times
        gate.release.set()
        self.assertEqual([self.value(call) for call in calls], [42, 42])
        self.assertEqual((self.curls(), len(self.builds())), (1, 1))
        self.assertIn("fetch", steps)
        self.free()

    def test_a_call_refused_at_admission_leaves_at_once(self):
        shared = self.runs.preparations
        refused = AdmissionRefusedError("limit_active_per_user", "Too many runs")
        with mock.patch.object(RegistryAdmission, "admit", side_effect=refused):
            for call in (self.blocking, self.detached):
                with self.assertRaises(grpc.RpcError) as raised:
                    cast(Any, call()).result(30)
                self.assertIn("[limit_active_per_user]", cast(Any, raised.exception).details())
                # Nothing is waited for: neither the timer nor the 60 seconds.
                self.assertEqual((shared._groups, shared._slots.held(), shared._bytes), ({}, 0, 0))
        self.assertEqual((self.curls(), self.attempts()), (0, []))
        # With another run waiting, only the refused one leaves.
        self.hold_download()
        waits = self.detached()
        self.downloading()
        with mock.patch.object(RegistryAdmission, "admit", side_effect=refused):
            self.failure(self.blocking())
        [group] = shared._groups.values()
        self.assertEqual((len(group.members), shared._slots.held()), (1, 1))
        self.curl_gate.touch()
        self.ended(waits)
        # With a ready environment it gives back its thread.
        with (
            mock.patch.object(RegistryAdmission, "admit", side_effect=refused),
            self.assertRaises(grpc.RpcError),
        ):
            self.detached()
        self.free()


class EndTests(_StoreBase):
    """The ways a wait ends early."""

    __test__ = True

    def test_a_cancel_ends_the_wait_at_once_and_only_that_one(self):
        self.hold_download()
        blocking = self.blocking()
        self.downloading()
        [attempt] = self.attempts()
        gone, stays = self.detached(), self.detached()
        self.waiting(3)
        for execution_id in (attempt["execution_id"], gone):
            self.assertEqual(self.cancel(execution_id).outcome, "CANCELLED")
        call = self.failure(blocking)
        self.assertEqual(call.code(), grpc.StatusCode.CANCELLED)
        self.assertEqual(
            dict(call.trailing_metadata() or ())["nest-error-kind"], "execution_cancelled"
        )
        self.waiting(1)
        self.assertEqual(len(self.held()), 1)
        self.curl_gate.touch()
        self.ended(stays)
        self.assertStatus(gone, "CANCELLED")
        self.assertEqual((len(self.builds()), len(self.workers()), self.curls()), (1, 1, 1))
        self.free()

    def test_a_client_that_goes_away_leaves(self):
        self.hold_download()
        call = self.blocking()
        self.downloading()
        call.cancel()
        self.until(lambda: self.attempts()[0]["status"] == "failed")
        self.curl_gate.touch()
        self.free()
        self.assertEqual(self.sbatch_calls(), [])

    def stop_the_clock(self) -> Callable[[float], None]:
        """A blocking call's time goes on only when the test says so."""
        now = [0.0]
        self.runs.clock = lambda: now[0]
        self.runs.blocking_seconds = 60.0
        return lambda seconds: now.__setitem__(0, now[0] + seconds)

    def test_a_blocking_calls_own_time_ends_before_a_download(self):
        go_on = self.stop_the_clock()
        with self.ready(None):
            call = self.blocking()
            self.waiting(1)
            go_on(61)
            failed = self.failure(call)
        self.assertEqual(failed.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)
        self.assertEqual(
            failed.details(),
            "This call waited 1 minute for its packages. Run it again later, or submit it "
            "detached.",
        )
        self.assertEqual((self.curls(), self.sbatch_calls()), (0, []))
        self.free()

    def test_a_blocking_calls_own_time_ends_only_its_wait(self):
        go_on = self.stop_the_clock()
        self.hold_download()
        call = self.blocking()
        self.downloading()
        execution_id = self.detached()
        go_on(61)
        failed = self.failure(call)
        self.assertEqual(failed.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)
        self.assertEqual(
            failed.details(),
            "This call waited 1 minute for its packages. The downloaded files are kept: run it "
            "again to continue, or submit it detached.",
        )
        self.assertEqual(len(self.held()), 1)
        self.curl_gate.touch()
        self.ended(execution_id)
        self.assertEqual(self.curls(), 1)
        self.free()

    def test_a_blocking_calls_time_counts_from_its_start(self):
        """Not from the end of the check before admission."""
        go_on = self.stop_the_clock()
        check = Preparations._check

        def slow(shared, member, timeout):
            go_on(61)
            return check(shared, member, timeout)

        self.hold_download()
        with mock.patch.object(Preparations, "_check", autospec=True, side_effect=slow):
            failed = self.failure(self.blocking())
        self.assertEqual(failed.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)

    def test_a_controller_that_stops_submits_nothing_and_recovery_settles(self):
        self.hold_download()
        call = self.blocking()
        self.downloading()
        execution_id = self.detached()
        self.waiting(2)
        started = time.monotonic()
        self.runs.close()
        failed = self.failure(call)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(failed.code(), grpc.StatusCode.UNAVAILABLE)
        self.assertEqual(failed.details(), "The Controller is stopping; nothing was submitted")
        refused = self.failure(self.blocking())
        self.assertEqual(refused.code(), grpc.StatusCode.UNAVAILABLE)
        self.assertEqual([a["status"] for a in self.attempts()], ["submitting"] * 2)
        self.admission.recover(timedelta(microseconds=1))
        self.assertEqual([a["status"] for a in self.attempts()], ["failed"] * 2)
        self.assertEqual(self.get(execution_id).error_kind, "interrupted_before_sbatch")
        self.assertEqual((self.sbatch_calls(), self.held()), ([], []))

    def test_a_wait_ends_for_a_stop_or_a_cancel_while_the_database_is_unsure(self):
        """Neither waits for the last look at the database before the run goes on."""
        with mock.patch.object(Preparations, "_confirm", return_value=None) as unsure:
            for reason in ("cancel", "stop"):
                call = self.blocking()
                before = unsure.call_count
                self.until(lambda b=before: unsure.call_count > b)
                started = time.monotonic()
                if reason == "cancel":
                    self.cancel(self.attempts()[0]["execution_id"])
                    code = grpc.StatusCode.CANCELLED
                else:
                    self.runs.close()
                    code = grpc.StatusCode.UNAVAILABLE
                self.assertEqual(self.failure(call).code(), code)
                self.assertLess(time.monotonic() - started, 5)

    def test_a_failed_download_fails_every_run_with_the_same_words(self):
        with mock.patch.object(WheelStore, "prepare", side_effect=OSError("canary /secret")):
            call = self.blocking()
            execution_id = self.detached()
            failed = self.failure(call)
            status = self.ended(execution_id, "FAILED")
        self.assertEqual(status.error_kind, "package_download_failed")
        self.assertEqual(status.error_message, failed.details())
        self.assertNotIn("canary", failed.details())
        self.free()

    def test_an_open_download_row_of_an_ended_attempt_is_harmless(self):
        """Recovery leaves it open: readers go by the attempt."""
        finish = "nest.db.packages.PackageRegistry.finish_downloads"
        with mock.patch(finish, side_effect=DatabaseError("away")):
            self.hold_download()
            cancelled = self.detached()
            self.detached()
            self.downloading()
            self.until(lambda: len(self.sql("SELECT 1 FROM attempt_package_downloads")) == 2)
            self.cancel(cancelled)
            self.until(lambda: self.get(cancelled).terminal)
            self.runs.close()
        self.admission.recover(timedelta(microseconds=1))
        rows = self.sql(
            "SELECT a.status, d.finished_at FROM attempt_package_downloads d "
            "JOIN execution_attempts a ON a.id = d.attempt_id ORDER BY a.id"
        )
        self.assertEqual(
            [(r["status"], r["finished_at"]) for r in rows], [("cancelled", None), ("failed", None)]
        )
        self.assertEqual(self.held(), [])

    def test_a_run_whose_download_row_stays_open_runs_as_usual(self):
        """The database fails while the row of a run that joined during the build should
        end, and the build ends before it is tried again."""
        self.hpc.hold_jobs("PENDING")
        first = self.detached()
        [build] = self.until(self.builds)
        finish = "nest.db.packages.PackageRegistry.finish_downloads"
        with mock.patch(finish, side_effect=DatabaseError("away")) as tried:
            late = self.detached()
            self.until(lambda: tried.called)
            (self.hpc.state / "hold-state").unlink()
            self.hpc.release_job(build["job_id"])
            self.ended(late)
        [row] = self.sql(
            "SELECT d.finished_at FROM attempt_package_downloads d "
            "JOIN execution_attempts a ON a.id = d.attempt_id WHERE a.execution_id = %s",
            late,
        )
        self.assertIsNone(row["finished_at"])
        self.ended(first)
        self.free()


class BuildTests(_StoreBase):
    """The build slot, the threads, and what a build's end means for the others."""

    __test__ = True

    def until_building(self) -> None:
        """Until a run has been told to build. Without a build slot it can't start."""
        self.until(lambda: self.runs._entries)

    def test_a_builder_without_a_build_slot_holds_up_nobody(self):
        self.assertEqual(self.value(self.blocking()), 42)  # So one environment is ready.
        taken = self.admission.environment_slot()
        builder = self.detached(self.request(b"version = 1\nrevision = 2\n"))
        self.until_building()
        self.assertEqual(self.runs._active, 0)
        self.assertTrue(all(self.runner.reserve() for _ in range(self.capacity)))
        for _ in range(self.capacity):
            self.runner.release()
        # A run that becomes ready after it is started before it.
        with self.ready(None, True):
            other = self.detached()
            self.ended(other)
        self.assertStatus(builder, "PREPARING")
        self.assertEqual(len(self.builds()), 1)
        taken.release()
        self.ended(builder)
        self.free()

    def test_a_cancelled_builder_never_takes_the_build_slot_and_the_next_builds(self):
        taken = self.admission.environment_slot()
        first = self.detached()
        self.until_building()
        second = self.detached()
        call = self.blocking(self.request(b"version = 1\nrevision = 2\n"))
        self.until(lambda: self.curls() and len(self.attempts()) == 3)
        third = self.attempts()[2]["execution_id"]
        # Elsewhere: this Controller learns it from the database only.
        with mock.patch.object(PackageRuns, "cancelled"):
            for execution_id in (first, third):
                self.assertEqual(self.cancel(execution_id).outcome, "CANCELLED")
        slots: list[Any] = []
        with mock.patch.object(
            RegistryAdmission,
            "environment_slot",
            autospec=True,
            side_effect=lambda a, real=RegistryAdmission.environment_slot: (
                slots.append(real(a)) or slots[-1]
            ),
        ):
            taken.release()
            self.assertEqual(self.failure(call).code(), grpc.StatusCode.CANCELLED)
            self.ended(second)
        self.assertEqual((len(self.builds()), len(self.workers())), (1, 1))
        self.assertStatus(first, "CANCELLED")
        self.free()

    def test_a_builder_waits_for_a_build_slot_for_a_limited_time(self):
        taken = self.admission.environment_slot()
        call = self.blocking()
        self.until(lambda: any(r._since for r in self.runs._runs.values()))
        execution_id = self.detached(self.request(b"version = 1\nrevision = 2\n"))
        self.until_building()
        self.runs.times = Times(build=0.5)
        failed = self.failure(call)
        status = self.ended(execution_id, "FAILED")
        self.assertEqual(failed.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)
        self.assertIn("busy building other environments", failed.details())
        self.assertEqual(
            (status.error_kind, status.error_message),
            ("package_download_timeout", failed.details()),
        )
        taken.release()
        self.free()

    def test_runs_that_waited_leave_half_of_the_threads_to_others(self):
        gate = self.gate(SlurmBackend, "submit_payload")
        self.hold_download()
        waited = [self.detached() for _ in range(6)]
        self.waiting(6)
        self.curl_gate.touch()
        self.until(lambda: self.runs._active == 4)
        time.sleep(1.5)
        self.assertEqual(self.runs._active, 4)
        other = [self.detached(self.request(environment=False)) for _ in range(2)]
        gate.release.set()
        for execution_id in waited + other:
            self.ended(execution_id)
        self.assertEqual(len(self.builds()), 1)
        self.free()

    def test_runs_that_wait_for_a_thread_are_still_updated(self):
        """Recovery would settle them otherwise."""
        gate = self.gate(SlurmBackend, "submit_payload")
        self.hold_download()
        ids = [self.detached() for _ in range(6)]
        self.waiting(6)
        self.curl_gate.touch()
        self.until(lambda: self.runs._active == 4 and len(self.runs._entries) == 2)
        waiting = [cast(Any, e.run._admission).attempt.id for e in self.runs._entries]
        old = "UPDATE execution_attempts SET updated_at = now() - interval '1 hour' WHERE id = %s"
        for attempt in waiting:
            self.sql(old, attempt)
        self.runs.preparations.tick()
        self.admission.recover(timedelta(minutes=5))
        # One that is cancelled ends now, not once a thread is free.
        [entry, _] = self.runs._entries
        cancelled = cast(Any, entry.run._admission).execution_id
        self.assertEqual(self.cancel(cancelled).outcome, "CANCELLED")
        self.until(lambda: entry not in self.runs._entries)
        self.assertEqual(self.runs._active, 4)
        gate.release.set()
        for execution_id in ids:
            self.ended(execution_id, "CANCELLED" if execution_id == cancelled else "SUCCEEDED")
        self.free()

    def fail_builds(self, state: str, exit_code: tuple[int, int] | None):
        """Every build job ends like this, as Slurm reports it."""
        self.failing: list[Any] = []

        def fail(backend, job_id, **kwargs):
            error = SlurmJobError(f"Environment build {job_id} failed: {state}", job_id=job_id)
            error.slurm_state = state
            raise error

        for name, effect in (("wait_environment", fail), ("_build_exit", lambda *a: exit_code)):
            patcher = mock.patch.object(SlurmBackend, name, autospec=True, side_effect=effect)
            patcher.start()
            self.failing.append(patcher)
            self.addCleanup(patcher.stop)

    def marks(self) -> int:
        return len(self.sql("SELECT 1 FROM wheel_checks"))

    def two_projects(self) -> tuple[Any, str]:
        """A blocking run that builds, and a detached one of another Project that waits."""
        self.hold_download()
        call = self.blocking()
        self.downloading()
        other = self.detached(token=self.token_outsider, project=self.other)
        self.waiting(2)
        self.curl_gate.touch()
        return call, other

    def ended_there(self, execution_id: str, state: str):
        def look():
            status = self.stub.GetExecution(
                execution_pb2.ExecutionRef(execution_id=execution_id),
                metadata=self.metadata(self.token_outsider, self.other),
            )
            return status.terminal and status

        status = self.until(look, 60)
        self.assertEqual(status.state, state, status)
        return status

    def test_a_detached_run_whose_build_fails_gives_everything_back(self):
        self.fail_builds("FAILED", (1, 0))
        status = self.ended(self.detached(), "FAILED")
        self.assertEqual(status.error_kind, "slurm_job_failed")
        self.free()

    def test_a_damaged_wheel_fails_all_and_the_next_run_checks_it_again(self):
        self.fail_builds("FAILED", (6, 0))
        mark, told = PackageRuns._mark, []

        def marking(runs, list_sha256):
            # Another run could use the store as soon as it knows.
            [group] = runs.preparations._groups.values()
            told.extend(m._outcome for m in group.waiting())
            mark(runs, list_sha256)

        with mock.patch.object(PackageRuns, "_mark", autospec=True, side_effect=marking):
            call, other = self.two_projects()
            failed = self.failure(call)
        self.assertEqual(told, [None])
        self.assertEqual(
            failed.details(),
            "A stored package was damaged. Run it again: Nest checks and replaces it.",
        )
        status = self.ended_there(other, "FAILED")
        self.assertEqual(
            (status.error_kind, status.error_message),
            (
                "package_download_failed",
                "Building the shared environment failed. Run it again.",
            ),
        )
        self.assertEqual((len(self.builds()), self.marks()), (1, 1))
        for patcher in self.failing:
            patcher.stop()
        self.free()
        # The job ran in truth. One that failed leaves no environment.
        shutil.rmtree(self.hpc.base / "environments")
        verify = WheelStore.verify
        with mock.patch.object(WheelStore, "verify", autospec=True, side_effect=verify) as checks:
            self.assertEqual(self.value(self.blocking()), 42)
        self.assertEqual((checks.call_count, self.marks()), (1, 0))

    def test_a_build_that_was_cancelled_is_that_runs_own_failure(self):
        real = SlurmBackend.wait_environment
        ended: list[int] = []
        built = threading.Event()

        def cancelled_once(backend, job_id, **kwargs):
            if ended:
                finished = real(backend, job_id, **kwargs)
                built.set()
                return finished
            ended.append(job_id)
            error = SlurmJobError(f"Environment build {job_id} failed: CANCELLED", job_id=job_id)
            error.slurm_state = "CANCELLED by 1000"
            raise error

        def ready_once_built(backend, env_dir, *, architecture=None, timeout=None):
            return built.is_set()

        with (
            mock.patch.object(
                SlurmBackend, "wait_environment", autospec=True, side_effect=cancelled_once
            ),
            mock.patch.object(
                SlurmBackend, "environment_ready", autospec=True, side_effect=ready_once_built
            ),
        ):
            call, other = self.two_projects()
            self.assertEqual(self.failure(call).code(), grpc.StatusCode.INTERNAL)
            self.ended_there(other, "SUCCEEDED")
        self.assertEqual((len(self.builds()), self.marks()), (2, 0))

    def unknown_build(self, install: str) -> tuple[int, int, str]:
        """
        The first Project's build job runs and holds the lock, but the answer to its
        `sbatch` was lost, and the second Project's job waits for that lock.

        Args:
            install (`str`): Shell that the first job runs instead of an install, once
                `self.install_gate` exists.

        Returns:
            `tuple`: The two build jobs, and the second Project's run.
        """
        root = self.hpc.base.parent
        self.installs, self.install_gate = root / "installs", root / "install-gate"
        self.addCleanup(self.install_gate.touch)
        uv = self.hpc.bin / "uv"
        uv.write_text(
            '#!/bin/bash\nif [[ "$1" == pip ]]; then\n'
            f"echo x >> {self.installs}\n"
            f"(( $(wc -l < {self.installs}) == 1 )) || exit 0\n"
            f"{_hold(self.install_gate)}\n"
            f"{install}\nfi\n" + uv.read_text().split("\n", 1)[1]
        )
        submit, holds, calls = SlurmBackend.build_environment, threading.Event(), []

        def in_turn(backend, *args, **kwargs):
            calls.append(args)
            if len(calls) > 1:
                self.assertTrue(holds.wait(30))
            return submit(backend, *args, **kwargs)

        patcher = mock.patch.object(
            SlurmBackend, "build_environment", autospec=True, side_effect=in_turn
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.hpc.hold_jobs("RUNNING")
        self.hpc.drop_ssh("environment-smoke.sbatch")
        call, other = self.two_projects()
        self.failure(call)
        for name in ("hold-state", "ssh-fault.json"):
            (self.hpc.state / name).unlink()
        [build] = self.builds()
        first = threading.Thread(target=self.hpc.release_job, args=(build["job_id"],))
        first.start()
        self.addCleanup(first.join)
        self.until(self.installs.exists)
        [self.runtime] = self.hpc.base.glob("environments/*/runtimes/*")
        self.assertFalse(self.waits_for_the_lock())
        holds.set()
        self.until(self.waits_for_the_lock)
        [_, second] = self.builds()
        # It has the job's own output only at its end, so this reads the shim's.
        self.assertNotIn("Environment cache", self.output(second["job_id"]))
        self.assertFalse((self.runtime / ".ready").exists())
        return build["job_id"], second["job_id"], other

    def waits_for_the_lock(self) -> bool:
        """
        Whether a job's `flock` sleeps on the runtime's lock.

        `/proc/locks` can't tell in a container: there it leaves out a lock whose taker
        has exited, as `flock -x 9` does at once, and everyone who waits for it.
        """
        lock = (self.runtime / ".build.lock").stat()
        for process in Path("/proc").glob("[0-9]*"):
            try:
                command = (process / "cmdline").read_text().split("\0")
                if str(self.hpc.bin / "flock") not in command:
                    continue
                state = (process / "stat").read_text().rsplit(")", 1)[1].split()[0]
                if state == "S" and os.path.samestat((process / "fd" / "9").stat(), lock):
                    return True
            except OSError:  # It ended meanwhile.
                continue
        return False

    def output(self, job_id: int) -> str:
        return (self.hpc.state / f"job-{job_id}.out").read_text()

    def assert_unknown_and_held(self) -> None:
        """The first Project's attempt."""
        [attempt] = [a for a in self.attempts() if a["status"] != "succeeded"]
        self.assertEqual(
            (attempt["status"], attempt["error_kind"]), ("unknown", "environment_build_unknown")
        )
        self.assertEqual(len(self.held()), 1)

    def test_a_build_with_an_unknown_outcome_is_not_repeated_by_the_next_project(self):
        first, second, other = self.unknown_build(install="exit 0")
        venv = (self.runtime / ".venv").stat()
        self.install_gate.touch()
        self.ended_there(other, "SUCCEEDED")
        self.assertIn("Environment cache miss", self.output(first))
        self.assertIn("Environment cache hit", self.output(second))
        # Nothing was installed again: it is the first job's own directory.
        self.assertEqual(self.installs.read_text(), "x\n")
        self.assertEqual((self.runtime / ".venv").stat().st_ino, venv.st_ino)
        self.assertEqual(len(self.builds()), 2)
        self.assert_unknown_and_held()

    def test_a_build_with_an_unknown_outcome_that_fails_is_built_by_the_next_project(self):
        first, second, other = self.unknown_build(install="exit 1")
        self.install_gate.touch()
        self.ended_there(other, "SUCCEEDED")
        self.assertIn("installing the wheels failed", self.output(first))
        self.assertIn("Environment ready", self.output(second))
        self.assertEqual(self.installs.read_text(), "x\nx\n")
        self.assertEqual(len(self.builds()), 2)
        self.assert_unknown_and_held()

    def test_a_build_on_a_node_that_cannot_run_it_is_that_runs_own_failure(self):
        """Or where the store can't be used: another node may do it, so the run of another
        Project that waits builds."""
        real = SlurmBackend.wait_environment
        for status in ((9, 0), (7, 0)):
            with self.subTest(status):
                ended: list[int] = []

                def failed_once(backend, job_id, ended=ended, **kwargs):
                    if ended:
                        return real(backend, job_id, **kwargs)
                    # The job ran in truth, so its end is awaited first.
                    real(backend, job_id, **kwargs)
                    shutil.rmtree(self.hpc.base / "environments")
                    ended.append(job_id)
                    error = SlurmJobError(f"Environment build {job_id} failed", job_id=job_id)
                    error.slurm_state = "FAILED"
                    raise error

                before = len(self.builds())
                with (
                    mock.patch.object(
                        SlurmBackend, "wait_environment", autospec=True, side_effect=failed_once
                    ),
                    mock.patch.object(SlurmBackend, "_build_exit", return_value=status),
                ):
                    call, other = self.two_projects()
                    self.failure(call)
                    self.ended_there(other, "SUCCEEDED")
                self.assertEqual((len(self.builds()) - before, self.marks()), (2, 0))
                shutil.rmtree(self.hpc.base / "environments")
                shutil.rmtree(self.store_path)
                self.curl_log.unlink()

    def test_a_build_that_could_not_be_submitted_is_that_runs_own_failure(self):
        """Its cause may be that run's own, such as its account, so another Project's run
        builds. Also when nobody knows whether Slurm has the job."""
        submit = SlurmBackend.build_environment
        for error in (SSHError("no route"), SubmissionUnknownError("lost")):
            with self.subTest(type(error).__name__):
                calls = []

                def once(backend, *args, calls=calls, error=error, **kwargs):
                    calls.append(args)
                    if len(calls) == 1:
                        raise error
                    return submit(backend, *args, **kwargs)

                with mock.patch.object(
                    SlurmBackend, "build_environment", autospec=True, side_effect=once
                ):
                    call, other = self.two_projects()
                    self.failure(call)
                    self.ended_there(other, "SUCCEEDED")
                self.assertEqual(len(calls), 2)
                self.assertEqual(self.marks(), 0)
                shutil.rmtree(self.hpc.base / "environments")
                shutil.rmtree(self.store_path)
                self.curl_log.unlink()

    def test_a_waiting_run_shows_the_download_on_every_surface_but_not_its_leader(self):
        self.hold_download()
        call = self.blocking()
        self.downloading()
        other = self.detached(token=self.token_outsider, project=self.other)
        self.waiting(2)
        metadata = self.metadata(self.token_outsider, self.other)

        def status():
            return self.stub.GetExecution(
                execution_pb2.ExecutionRef(execution_id=other), metadata=metadata
            )

        shown = self.until(lambda: (s := status()).package_download.phase == "downloading" and s)
        size = WHEEL.size
        self.assertEqual(
            (shown.state, shown.stage, shown.package_download),
            (
                "PREPARING",
                "downloading_packages",
                execution_pb2.PackageDownload(
                    phase="downloading", files=1, files_done=0, bytes=size, bytes_done=0
                ),
            ),
        )
        console, who, project = self.console(self.token_outsider, self.other)
        with mock.patch.object(
            PackageRegistry, "active_downloads", autospec=True, side_effect=_ACTIVE
        ) as reads:
            listed = self.stub.ListExecutions(
                execution_pb2.ListExecutionsRequest(), metadata=metadata
            )
            rows = cast(Any, console.list(who, project))
            self.assertEqual(reads.call_count, 2)
        [summary] = listed.executions
        self.assertEqual(summary.status.stage, shown.stage)
        self.assertEqual(summary.status.package_download, shown.package_download)
        detail = cast(Any, console.detail(who, project, other))
        progress = {
            "phase": "downloading",
            "files": 1,
            "files_done": 0,
            "bytes": size,
            "bytes_done": 0,
        }
        for row in (*rows["executions"], detail["execution"], *detail["attempts"]):
            self.assertEqual(
                (row["stage"], row["package_download"]), ("downloading_packages", progress)
            )
        leader = self.attempts()[0]
        [execution] = self.sql(
            "SELECT * FROM executions WHERE execution_id = %s", leader["execution_id"]
        )
        for answer in (shown, listed, rows, detail):
            for secret in (
                execution["project_id"],
                execution["owner_user_id"],
                leader["execution_id"],
                self.store_path,
            ):
                self.assertNotIn(str(secret), str(answer))
        self.curl_gate.touch()
        self.assertEqual(self.value(call), 42)
        done = self.ended_there(other, "SUCCEEDED")
        self.assertFalse(done.HasField("package_download"))
        [row] = cast(Any, console.list(who, project)["executions"])
        self.assertEqual((row["stage"], row["package_download"]), ("", None))

    def test_another_projects_run_learns_nothing_about_the_leader(self):
        self.fail_builds("FAILED", (1, 0))
        call, other = self.two_projects()
        self.failure(call)
        self.ended_there(other, "FAILED")
        mine, theirs = self.attempts()
        [execution] = self.sql(
            "SELECT * FROM executions WHERE execution_id = %s", mine["execution_id"]
        )
        secrets = {
            str(execution["project_id"]),
            str(execution["owner_user_id"]),
            mine["execution_id"],
            str(self.store_path),
            "Environment build",
        }
        answers = [str(self.ended_there(other, "FAILED")), str(theirs)]
        for row in self.sql(
            "SELECT * FROM security_audit_events WHERE project_id = %s", self.other
        ):
            answers.append(str(row))
        for table in ("attempt_package_downloads", "attempt_environment_builds"):
            for row in self.sql(f"SELECT * FROM {table} WHERE attempt_id = %s", theirs["id"]):
                answers.append(str(row))
        for answer in answers:
            for secret in secrets:
                self.assertNotIn(secret, answer)

    def test_a_ready_environment_that_is_gone_is_never_built_without_a_list(self):
        self.assertEqual(self.value(self.blocking()), 42)
        workers = len(self.workers())
        with self.ready(True):
            shutil.rmtree(self.hpc.base / "environments")
            call = self.failure(self.blocking())
            execution_id = self.detached()
            self.ended(execution_id, "FAILED")
        self.assertIn("Nest couldn't prepare the packages", call.details())
        self.assertEqual((len(self.builds()), len(self.workers())), (1, workers))
        self.free()

    def seen_ready(self, *answers: bool | None):
        """The first check sees an environment that is gone right after, or gets `answers`.
        The later ones ask the login node."""
        left = list(answers or (True,))

        def ready(key, timeout):
            return left.pop(0) if left else self.runs._ready(key, timeout)

        return mock.patch.object(self.runs.preparations, "_ready", side_effect=ready)

    def test_a_blocking_run_whose_environment_is_gone_waits_again_and_builds(self):
        with self.seen_ready() as asked:
            self.assertEqual(self.value(self.blocking()), 42)
        self.assertEqual(asked.call_count, 2)
        self.assertEqual((len(self.builds()), len(self.workers()), self.curls()), (1, 1, 1))
        [row] = self.sql("SELECT phase FROM attempt_package_downloads")
        self.assertEqual(row["phase"], "ready")
        # It built the environment itself, so nothing is left to find out.
        self.assertEqual(self.background.calls, [])
        self.free()

    def test_a_detached_run_whose_environment_is_gone_waits_again_without_a_thread(self):
        self.hold_download()
        with self.seen_ready():
            execution_id = self.detached()
            self.downloading()
        self.waiting(1)
        self.until(lambda: self.runner._slots._value == self.capacity)
        self.assertEqual((self.runs._active, self.sbatch_calls()), (0, []))
        # It is still one run for the limits.
        held = self.held()
        self.assertEqual(len(held), 1, held)
        self.assertEqual(self.get(execution_id).stage, "downloading_packages")
        self.curl_gate.touch()
        self.ended(execution_id)
        self.assertEqual((len(self.builds()), len(self.workers())), (1, 1))
        self.assertEqual(len(self.attempts()), 1)
        self.free()

    def test_a_run_that_waits_again_can_be_cancelled(self):
        self.hold_download()
        with self.seen_ready():
            execution_id = self.detached()
            self.downloading()
        self.waiting(1)
        self.cancel(execution_id)
        self.assertEqual(self.get(execution_id).state, "CANCELLED")
        self.waiting(0)
        self.curl_gate.touch()
        self.assertEqual(self.sbatch_calls(), [])
        self.free()

    def test_a_detached_run_that_cannot_wait_again_fails(self):
        join, tries = Preparations.join, []

        def full(shared, *args, **rest):
            tries.append(rest)
            if len(tries) > 1:
                raise WaitingFull
            return join(shared, *args, **rest)

        with (
            self.seen_ready(),
            mock.patch.object(Preparations, "join", autospec=True, side_effect=full),
        ):
            self.ended(self.detached(), "FAILED")
        self.assertEqual([t["fresh"] for t in tries], [False, True])
        self.assertEqual(self.sbatch_calls(), [])
        self.free()

    def test_a_detached_run_that_fails_while_it_joins_again_leaves_nothing(self):
        """Whether it ran at once or after its wait, and whatever fails after the join."""
        join, admitted, enqueue = Preparations.join, Member.admitted, PackageRuns.enqueue
        self.runs.preparations._times = dataclasses.replace(self.times, update=0.1)
        for answers, waits in (((True,), False), ((None, True), True)):
            for step in ("admitted", "enqueue"):
                again, failed = [], []

                def joins(shared, *args, again=again, **rest):
                    member = join(shared, *args, **rest)
                    if rest["fresh"]:
                        again.append(member)
                    return member

                def admits(member, *args, again=again, failed=failed, step=step):
                    if again and step == "admitted":
                        failed.append(member)
                        raise MemberDropped
                    admitted(member, *args)

                def enqueues(runs, run, *args, again=again, failed=failed):
                    if again:
                        failed.append(run)
                        raise RuntimeError("no memory")
                    enqueue(runs, run, *args)

                with (
                    self.subTest(waits=waits, step=step),
                    self.seen_ready(*answers),
                    mock.patch.object(Preparations, "join", autospec=True, side_effect=joins),
                    mock.patch.object(Member, "admitted", autospec=True, side_effect=admits),
                    mock.patch.object(PackageRuns, "enqueue", autospec=True, side_effect=enqueues),
                ):
                    self.ended(self.detached(), "FAILED")
                    self.assertEqual(len(again), 1)
                    self.assertEqual(len(failed), 2 if step == "admitted" else 1)
                    self.waiting(0)
                    self.free()
        self.assertEqual(self.sbatch_calls(), [])

    def test_a_detached_run_that_waited_for_a_late_answer_waits_again(self):
        """Its environment was seen before its admission, but the answer came after it."""
        self.runs.preparations._times = dataclasses.replace(self.times, update=0.1)
        with self.seen_ready(None, True):
            self.ended(self.detached())
        self.assertEqual((len(self.builds()), len(self.workers())), (1, 1))
        self.free()

    def test_a_run_that_waits_again_has_its_whole_time_for_a_build(self):
        self.runs.preparations._times = dataclasses.replace(self.times, update=0.1)
        before_build, seen = PackageRun.before_build, []

        def late(run):
            try:
                before_build(run)
            except EnvironmentGoneError:
                seen.append(run._since)
                run._since -= self.times.build + 1  # It has waited for that long already.
                raise

        with (
            self.seen_ready(None, True),
            mock.patch.object(PackageRun, "before_build", autospec=True, side_effect=late),
        ):
            self.ended(self.detached())
        self.assertTrue(len(seen) == 1 and seen[0], seen)
        self.assertEqual((len(self.builds()), len(self.workers())), (1, 1))
        self.free()

    def test_a_run_whose_download_is_recorded_never_waits_again(self):
        run = PackageRun(self.runs, (PYPROJECT, LOCK), "somebody", 1)
        run._member = cast(Any, SimpleNamespace(recorded=True, wheels=lambda: (), leave=int))
        with self.assertRaises(PackageError):
            run.before_build()

    def test_the_database_that_is_away_when_the_wait_is_over_delays_the_run_only(self):
        self.hold_download()
        call = self.blocking()
        execution_id = self.detached()
        self.waiting(2)
        confirm, away = Preparations._confirm, [None] * 4

        def unsure(shared, member):
            return away.pop() if away else confirm(shared, member)

        with mock.patch.object(Preparations, "_confirm", autospec=True, side_effect=unsure):
            self.curl_gate.touch()
            self.assertEqual(self.value(call), 42)
            self.ended(execution_id)
        self.assertEqual(away, [])
        self.free()

    def test_a_run_that_nobody_could_update_for_long_submits_nothing(self):
        with mock.patch.object(Preparations, "_confirm", return_value=False):
            call = self.failure(self.blocking())
            execution_id = self.detached()
            status = self.ended(execution_id, "FAILED")
        self.assertIn("Nest's database didn't answer", call.details())
        self.assertEqual(status.error_message, call.details())
        self.assertEqual(self.sbatch_calls(), [])
        self.free()

    def test_a_cancel_during_the_build_lets_the_build_serve_the_others(self):
        self.hpc.hold_jobs("PENDING")
        self.hold_download()
        first = self.detached()
        self.downloading()
        second = self.detached()
        self.waiting(2)
        self.curl_gate.touch()
        [build] = self.until(self.builds)
        self.until(
            lambda: self.sql(
                "SELECT 1 FROM attempt_environment_builds WHERE slurm_job_id IS NOT NULL"
            )
        )
        self.assertEqual(self.cancel(first).outcome, "CANCEL_REQUESTED")
        (self.hpc.state / "hold-state").unlink()
        self.hpc.release_job(build["job_id"])
        self.ended(second)
        self.ended(first, "CANCELLED")
        self.assertEqual((len(self.builds()), len(self.workers())), (1, 1))
        self.free()


class EnvironmentGcTests(_StoreBase):
    """Environment GC on a Platform with a package store."""

    __test__ = True

    def setUp(self):
        super().setUp()
        backend = self.admission.backend
        backend.config = dataclasses.replace(backend.config, environment_marks=True)
        self.gc = ScratchMaintainer(
            ScratchIndex(self.db),
            backend,
            self.platform_id,
            interval=60,
            batch=50,
            env_gc_days=30,
            reviewer=self.runs,
        )
        self.assertEqual(self.value(self.blocking()), 42)
        self.free()
        self.env = environment_id(PYPROJECT, LOCK)
        self.directory = self.hpc.base / "environments" / self.env
        then = time.time() - 40 * 86400
        os.utime(self.directory / ENVIRONMENT_USE_MARK, (then, then))
        self.sql("UPDATE executions SET updated_at = now() - interval '40 days'")
        self.inventory(PartitionCapability("dev", "x86_64"))

    def inventory(self, *partitions: PartitionCapability) -> None:
        """What the operator says about the Platform from now on; nothing for none."""
        found = PlatformCapabilities("nano", 1, datetime.now(UTC), partitions)
        self.admission.profile = dataclasses.replace(
            self.admission.profile, gpu_types=found if partitions else None
        )

    def checked(self) -> list[tuple[str, str]]:
        checks = self.runs.checks
        self.until(lambda: not (checks._reviews or checks._reviewing or checks._waiting))
        rows = self.sql("SELECT architecture, result FROM environment_selections ORDER BY id")
        return [(row["architecture"], row["result"]) for row in rows]

    def test_an_unknown_environment_is_checked_first_and_removed_by_a_later_pass(self):
        self.assertEqual(self.gc.collect_environments(), 0)
        self.assertEqual(self.checked(), [("x86_64", "supported")])
        self.assertEqual(self.background.calls, [(PYPROJECT, LOCK, "x86_64", "background")])
        self.assertTrue(self.directory.is_dir())
        self.assertEqual(self.gc.collect_environments(), 1)
        self.assertFalse(self.directory.exists())
        # The next run builds it again.
        self.assertEqual(self.value(self.blocking()), 42)
        self.assertEqual(len(self.builds()), 2)
        self.free()

    def test_an_environment_that_cannot_be_built_again_stays(self):
        self.background.answer = UnsupportedPackagesError((Refusal("demo", "1.0", "no_wheel"),))
        for _ in range(3):
            self.assertEqual(self.gc.collect_environments(), 0)
            self.assertEqual(self.checked(), [("x86_64", "refused")])
        self.assertEqual(len(self.background.calls), 1)
        self.assertTrue(self.directory.is_dir())

    def test_an_answer_of_another_policy_is_none(self):
        self.gc.collect_environments()
        self.assertEqual(self.checked(), [("x86_64", "supported")])
        with mock.patch.object(self.background, "policy", return_value="e" * 64):
            self.assertEqual(self.gc.collect_environments(), 0)
            self.assertEqual(len(self.checked()), 2)

    def test_nothing_is_removed_while_uv_does_not_answer(self):
        self.gc.collect_environments()
        self.checked()
        error = SelectionError("unavailable")
        with mock.patch.object(self.background, "policy", side_effect=error):
            self.assertIsNone(self.runs.rebuildable([self.env]))
            self.assertEqual(self.gc.collect_environments(), 0)
        self.assertTrue(self.directory.is_dir())
        self.assertEqual(self.gc.collect_environments(), 1)

    def test_files_that_were_changed_say_nothing(self):
        (self.directory / "uv.lock").write_bytes(b"version = 2\n")
        self.assertEqual(self.gc.collect_environments(), 0)
        self.assertEqual(self.checked(), [("x86_64", "unknown")])
        self.assertEqual(self.background.calls, [])

    def test_a_partition_that_is_unknown_by_now_keeps_the_environment(self):
        self.gc.collect_environments()
        self.checked()
        with mock.patch.object(self.runs, "_used_architecture", return_value=None):
            self.assertEqual(self.gc.collect_environments(), 0)
        self.assertEqual(self.gc.collect_environments(), 1)

    def test_without_an_inventory_every_environment_stays_and_none_is_checked(self):
        """Although the login node would name an architecture that has a result."""
        self.gc.collect_environments()
        self.assertEqual(self.checked(), [("x86_64", "supported")])
        self.inventory()
        self.assertEqual(self.runs._architecture(""), "x86_64")
        self.assertEqual(self.runs.rebuildable([self.env]), Rebuildable())
        self.assertEqual(self.gc.collect_environments(), 0)
        self.sql("DELETE FROM attempt_environment_selections")
        self.sql("DELETE FROM environment_selections")
        self.assertEqual(self.gc.collect_environments(), 0)
        self.assertEqual(self.checked(), [])
        self.assertEqual(len(self.background.calls), 1)
        self.assertTrue(self.directory.is_dir())

    def test_an_environment_that_the_store_could_not_hold_stays_until_it_could(self):
        """Also when the operator raises the limit only after the check."""
        size = WHEEL.size
        assert size is not None
        other = _wheel(b"2" * size, "other-1.0-py3-none-any.whl")
        space = self.runs.cleaner.space
        for wheels, too_low, enough in (
            ((WHEEL,), (size - 1, size), (size, size)),
            ((WHEEL, other), (size, 2 * size - 1), (size, 2 * size)),
            ((dataclasses.replace(WHEEL, size=None),), (size, size), None),
        ):
            with self.subTest(wheels=len(wheels), size=wheels[0].size):
                self.sql("DELETE FROM environment_selections")
                self.background.answer = wheels
                self.store.max_wheel_bytes, space.limit = too_low
                for _ in range(2):
                    self.assertEqual(self.gc.collect_environments(), 0)
                    self.assertEqual(self.checked(), [("x86_64", "unknown")])
                if enough is None:
                    self.background.answer = (WHEEL,)
                else:
                    self.store.max_wheel_bytes, space.limit = enough
                self.sql("UPDATE environment_selections SET tried_at = now() - interval '25 hours'")
                self.assertEqual(self.gc.collect_environments(), 0)
                self.assertEqual(self.checked(), [("x86_64", "supported")])
        self.assertEqual(len(self.background.calls), 6)
        self.assertEqual(self.gc.collect_environments(), 1)


@pytest.mark.parametrize(
    ("uses", "expected"),
    [
        ({"gpu": "supported"}, "supported"),
        ({"gpu": "supported", "arm": "supported"}, "supported"),
        ({"gpu": "supported", "arm": "refused"}, "refused"),
        ({"gpu": "unknown", "arm": "refused"}, "refused"),
        ({"gpu": "supported", "arm": None}, [("arm", None)]),
        ({"gpu": "supported", "arm": "unknown"}, [("arm", "then")]),
        ({"gpu": "supported", "arm": "waits"}, []),
        ({"gpu": None, "arm": None}, [("arm", None), ("gpu", None)]),
        ({"gpu": "supported", "gone": "supported"}, []),
        ({"gpu": None, "gone": None}, []),
        ({"gone": None}, []),
        ({"gpu": "refused", "gone": None}, "refused"),
        ({"gpu": "supported", None: None}, []),
        ({"gpu": "supported", "arm,gpu": None}, []),
    ],
)
def test_which_environments_could_be_built_again(uses, expected):
    """By every partition that one was used on."""
    machines = {"gpu": "x86_64", "arm": "aarch64"}

    def architecture(partition):
        if "," in partition:
            raise ValueError("two architectures")
        return machines.get(partition)

    results, tried, waits = {}, {}, set()
    for partition, result in uses.items():
        machine = machines.get(partition)
        if machine is None or result is None:
            continue
        results[machine] = "unknown" if result == "waits" else result
        if results[machine] == "unknown":
            tried[machine] = "then"
        if result == "waits":
            waits.add(machine)
    use = EnvironmentUse(frozenset(uses), results, tried, frozenset(waits))
    runs = PackageRuns.__new__(PackageRuns)
    asked: list = []
    runs.admission = cast(
        Any,
        SimpleNamespace(
            platform_id="platform",
            profile=SimpleNamespace(gpu_types=object()),
            cache_architecture=architecture,
        ),
    )
    runs.checks = cast(Any, SimpleNamespace(policy=lambda: "d" * 64))
    runs._registry = cast(
        Any,
        SimpleNamespace(
            environment_uses=lambda *args, **rest: asked.append((args, rest)) or {"env": use}
        ),
    )
    found = runs.rebuildable(["env", "never used here"])
    assert found is not None
    assert asked == [(("platform", ["env", "never used here"]), {"policy": "d" * 64})]
    assert found.supported == ({"env"} if expected == "supported" else set())
    assert found.refused == ({"env"} if expected == "refused" else set())
    left = {} if isinstance(expected, str) else dict(expected)
    assert found.unchecked == {("env", machines[p]): when for p, when in left.items()}


def test_without_an_inventory_no_result_counts():
    """Neither that of the login node's architecture nor a refusal for another one."""
    use = EnvironmentUse(
        frozenset({"gpu", "arm"}), {"x86_64": "supported", "aarch64": "refused"}, {}, frozenset()
    )
    runs = PackageRuns.__new__(PackageRuns)
    admission = RegistryAdmission.__new__(RegistryAdmission)
    admission.platform_id = cast(Any, "platform")
    admission.profile = cast(
        Any, SimpleNamespace(gpu_types=None, shape=SimpleNamespace(env_build_partition=None))
    )
    runs.admission, runs._login_architecture = admission, "x86_64"
    runs.checks = cast(Any, SimpleNamespace(policy=lambda: "d" * 64))
    runs._registry = cast(Any, SimpleNamespace(environment_uses=lambda *args, **rest: {"env": use}))
    assert runs.rebuildable(["env"]) == Rebuildable()
    machines = (PartitionCapability("gpu", "x86_64"), PartitionCapability("arm", "aarch64"))
    admission.profile.gpu_types = PlatformCapabilities("nano", 1, datetime.now(UTC), machines)
    assert runs.rebuildable(["env"]) == Rebuildable(refused={"env"})


def test_an_environment_that_was_never_checked_is_first_then_the_oldest_try():
    runs = PackageRuns.__new__(PackageRuns)
    seen: list = []
    runs.admission = cast(
        Any, SimpleNamespace(platform_id="p", backend=SimpleNamespace(environment_files=len))
    )
    runs.checks = cast(Any, SimpleNamespace(review=lambda *args: seen.append(args)))
    day = datetime(2026, 1, 2, tzinfo=UTC)
    unchecked = {
        ("a", "x86_64"): day,
        ("b", "x86_64"): None,
        ("c", "x86_64"): day - timedelta(days=1),
        ("a", "aarch64"): None,
    }
    runs.review(unchecked)
    order = [("a", "aarch64"), ("b", "x86_64"), ("c", "x86_64"), ("a", "x86_64")]
    assert seen == [("p", [Review(*environment) for environment in order], len)]


class ArchitectureTests(_StoreBase):
    __test__ = True

    def test_a_run_whose_architecture_admission_corrects_joins_again(self):
        keys: list[str] = []
        join = Preparations.join

        def spy(shared, key, *args, **kwargs):
            keys.append(key.architecture)
            return join(shared, key, *args, **kwargs)

        with (
            mock.patch.object(Preparations, "join", autospec=True, side_effect=spy),
            mock.patch.object(PackageRuns, "_expected_architecture", return_value="aarch64"),
            # Only the call before admission counts as a start.
            mock.patch.object(PackageRuns, "_may_start", side_effect=[True, True]) as starts,
            self.ready(False),
        ):
            self.assertEqual(self.value(self.blocking()), 42)
            self.assertEqual(keys, ["aarch64", ""])
            # Ready on the wrong architecture means nothing.
            self.runs.preparations._ready = lambda key, timeout: key.architecture != ""
            self.ended(self.detached(self.request(b"version = 1\nrevision = 2\n")))
        self.assertEqual((keys, starts.call_count), (["aarch64", ""] * 2, 2))
        self.free()


# Without a cluster --------------------------------------------------------------------------


def test_the_key_depends_on_both_files_and_the_architecture_only():
    files = (PYPROJECT, LOCK)
    key = preparation_key(files, "x86_64")
    assert key == preparation_key((bytes(PYPROJECT), bytes(LOCK)), "x86_64")
    others = [
        preparation_key((PYPROJECT + b"\n", LOCK), "x86_64"),
        preparation_key((PYPROJECT, LOCK + b"\n"), "x86_64"),
        preparation_key((PYPROJECT, LOCK.replace(b"\n", b"\r\n")), "x86_64"),
        preparation_key((LOCK, PYPROJECT), "x86_64"),
        preparation_key(files, "aarch64"),
        preparation_key(files, ""),
    ]
    assert len({key, *others}) == 7
    assert key == Key(hashlib.sha256(_framed(*files)).hexdigest(), "x86_64")


def _framed(pyproject: bytes, lock: bytes) -> bytes:
    parts = ((b"pyproject.toml", pyproject), (b"uv.lock", lock))
    return b"".join(n + b"\0" + len(c).to_bytes(8, "big") + c for n, c in parts)


class KeyTests(_StoreBase):
    __test__ = True

    def test_who_runs_it_and_where_never_change_the_key(self):
        """Another user, Project, account or partition of one architecture shares it."""
        self.hold_download()
        self.detached()
        self.downloading()
        self.detached(token=self.token_outsider, project=self.other)
        request = self.request(gpu=0, cpu=2, job_name="other", time="00:01:00")
        self.stub.SubmitExecution(
            request,
            metadata=self.metadata(x_nest_idempotency_key="k", x_nest_execution_authority=""),
        )
        self.waiting(3)
        [group] = self.runs.preparations._groups.values()
        self.assertEqual(len(group.members), 3)
        self.assertEqual(len({m._principal for m in group.members}), 2)
        self.assertEqual(group.key, preparation_key((PYPROJECT, LOCK), ""))


@pytest.mark.parametrize(
    ("status", "asked", "stopped"),
    [
        ("submitting", None, False),
        ("submitting", datetime.now(UTC), True),
        ("cancelled", None, True),
        ("failed", None, True),
    ],
)
def test_why_a_run_that_waited_may_not_go_on(status, asked, stopped):
    admission = cast(Any, object.__new__(RegistryAdmission))
    admission.registry = mock.Mock()
    row = admission.registry.get_attempt.return_value
    row.status, row.cancel_requested_at = status, asked
    found = admission.stopped(mock.Mock(), "its packages were ready")
    assert isinstance(found, SubmissionFencedError) if stopped else found is None


def test_where_the_expected_architecture_comes_from():
    runs = cast(Any, object.__new__(PackageRuns))
    runs.admission = admission = mock.Mock()
    admission.profile.partition = "default"
    admission.profile.shape.cpu_partition = "cpus"
    admission.profile.gpu_types.architecture = "aarch64"
    admission.cache_architecture.side_effect = {"default": "x86_64", "cpus": None}.get

    def expected(partition, gpu):
        return runs._expected_architecture(mock.Mock(partition=partition, gpu=gpu))

    assert expected(None, 1) == "x86_64"
    assert expected(None, 0) == ""  # The CPU partition isn't described: the login node's.
    assert expected("default", 0) == "x86_64"
    assert expected(AUTO_PARTITION, 1) == "aarch64"
    admission.profile.gpu_types = None
    assert expected(AUTO_PARTITION, 1) == ""
    admission.cache_architecture.side_effect = ValueError("two architectures")
    assert expected(None, 1) == ""  # Admission says so.


def test_the_login_nodes_architecture_is_asked_for_once_and_checked():
    backend = SlurmBackend(SlurmConfig(ssh_host="h", account="a", partition="p"))
    runs = cast(Any, object.__new__(PackageRuns))
    runs.admission, runs._selector = mock.Mock(backend=backend), Selector()
    runs._login_architecture = None
    with mock.patch.object(backend, "_run_remote", side_effect=["riscv64", "aarch64"]) as asked:
        with pytest.raises(ValueError, match="Unknown CPU architecture"):
            runs._select((b"", b""), "", "alice")
        for _ in range(2):
            runs._select((b"", b""), "", "alice")
        runs._select((b"", b""), "x86_64", "alice")
    assert asked.call_count == 2
    assert [c[2] for c in runs._selector.calls] == ["aarch64", "aarch64", "x86_64"]


def test_the_check_before_admission_has_one_limit_for_both_commands():
    backend = SlurmBackend(
        SlurmConfig(ssh_host="h", account="a", partition="p", worker_workdir="/work")
    )
    limits: list[Any] = []

    def run(command, input=None, *, timeout=None):
        limits.append(timeout)
        time.sleep(0.3)
        return CommandResult(0, b"ready", b"")

    with mock.patch.object(backend.transport, "run", side_effect=run):
        assert backend.environment_ready("/work/environments/" + "a" * 64, timeout=1.0)
    assert limits[0] == 1.0 and 0.1 <= limits[1] <= 0.7
    with (
        mock.patch.object(backend.transport, "run", return_value=CommandResult(255, b"", b"x")),
        pytest.raises(SSHError),
    ):
        backend.environment_ready("/work/environments/" + "a" * 64, timeout=1.0)


def test_nothing_is_built_for_another_platform():
    config = mock.Mock(package_downloads=3, package_download_timeout=100, environment_timeout=50)
    assert build_packages(config, None, None) is None
    admission = mock.Mock()
    admission.profile.wheel_store = None
    assert build_packages(config, admission, None) is None
    admission.profile.wheel_store = "/data/store"
    admission.backend.config.worker_workdir = "/work"
    admission.limits.submissions_per_minute = 5
    runs = build_packages(config, admission, None)
    assert runs is not None
    shared = runs.preparations
    assert (runs.store_path, shared._slots.total) == ("/data/store", 3)
    assert (runs.times.download, runs.times.build) == (100, 100)
    # No other limit is ever reached after this one.
    assert runs.blocking_seconds == 200
    assert [runs._may_start("a") for _ in range(6)] == [True] * 5 + [False]


@pytest.mark.parametrize("packages", [None, mock.sentinel.packages])
def test_environment_gc_asks_the_packages_of_its_platform(packages):
    config = mock.Mock(input_delete_at_terminal=False, env_gc_days=30, disk_check=False)
    config.scratch_interval = 60
    maintainer = build_scratch(config, mock.Mock(), mock.Mock(), packages)
    assert maintainer is not None and maintainer.reviewer is packages


def test_main_starts_the_packages_and_closes_them_before_the_server(monkeypatch):
    """Calls that wait for packages then end within the server's grace period."""
    made = mock.Mock()
    made.server.add_insecure_port.return_value = 50051
    handlers: dict[int, Any] = {}
    made.server.wait_for_termination.side_effect = lambda: handlers[signal.SIGTERM](15, None)
    build = mock.Mock(return_value=made.packages)
    monkeypatch.setattr(controller, "build_packages", build)
    monkeypatch.setattr(controller, "build_scratch", made.scratch)
    made.scratch.return_value = None
    monkeypatch.setattr(controller, "build_server", lambda config, guard: made.server)
    monkeypatch.setattr(controller, "ExecutionService", made.service)
    monkeypatch.setattr(controller.signal, "signal", handlers.__setitem__)
    environ = {"NEST_CONTROLLER_BIND": "127.0.0.1:0", "PATH": SYSTEM}
    with mock.patch.dict("os.environ", environ, clear=True):
        controller.main()
    build.assert_called_once()
    assert made.service.call_args.kwargs["packages"] is made.packages
    assert made.scratch.call_args.args[3] is made.packages
    order = [str(c) for c in made.mock_calls if c[0] in _ORDER]
    assert order == [
        "call.packages.start()",
        "call.server.start()",
        "call.packages.close()",
        "call.server.stop(grace=10)",
        "call.packages.close()",
        "call.server.stop(grace=0)",
        "call.packages.join(2)",
    ]


_ORDER = ("packages.start", "packages.close", "packages.join", "server.start", "server.stop")
