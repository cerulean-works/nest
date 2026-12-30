"""Scratch maintenance (#431 Phase 2, PR C): input.pkl deletion at terminal,
environment and runtime GC, and disk and failure reporting.

The login node's half runs in a real shell against a temporary directory; the
database's half runs against PostgreSQL and the `FakeHpc` login node (skipped
without `NEST_TEST_DATABASE_URL`, required in CI).
"""

import dataclasses
import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, cast
from unittest import mock

from test_detached import payload
from test_execution_logs import _LogBase

from nest.audit import AuditLog
from nest.backends import slurm
from nest.backends.slurm import (
    ENVIRONMENT_USE_MARK,
    GC_RUNTIME_LINES_PER_ENVIRONMENT,
    MAX_GC_CHUNK,
    EnvironmentCollection,
    SlurmBackend,
    environment_id,
)
from nest.backends.transport import SlurmTransport, _OpenSSHTransport
from nest.config import ConfigError, load_controller_config
from nest.db.connection import DatabaseError
from nest.db.scratch import InputJob, ScratchIndex
from nest.errors import (
    InfrastructureError,
    RemoteCommandError,
    ResultTooLargeError,
    SSHTimeoutError,
)
from nest.gpu_types import ARCHITECTURES
from nest.proto import execution_pb2
from nest.scratch import (
    ENV_GC_PER_PASS,
    DiskThresholds,
    Rebuildable,
    ScratchMaintainer,
    disk_level,
)

EXECUTION = "0" * 31 + "1"
PYPROJECT = b'[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.10"\n'
LOCK = b"version = 1\n"


def old(path: Path, days: int = 40) -> None:
    """Moves a file's access and modification times back by `days`."""
    then = time.time() - days * 86400
    os.utime(path, (then, then))


class _Shell(unittest.TestCase):
    """A backend whose login node is a real shell in a temporary directory."""

    def make_backend(
        self,
        ssh_timeout: float = 60.0,
        env: dict | None = None,
        prelude: str = "",
        timeout: float | None = None,
    ) -> SlurmBackend:
        """
        `prelude` is shell that runs before each command, as the login node's
        shell would provide it: a test uses it to make the work root disappear
        after it was resolved. `timeout` fails a command that runs longer.
        """
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workdir = self.root / "nest"
        (self.workdir / "jobs").mkdir(parents=True)
        (self.workdir / "images").mkdir()
        self.image = self.workdir / "images" / "uv-python314.sif"
        self.image.write_bytes(b"image")
        backend = object.__new__(SlurmBackend)
        backend.config = SimpleNamespace(  # ty: ignore[invalid-assignment]
            worker_workdir=str(self.workdir),
            work_root=str(self.workdir / "jobs"),
            ssh_timeout=ssh_timeout,
            environment_marks=True,
        )
        run_env = {**os.environ, **(env or {})}

        def run(command, input=None):
            done = subprocess.run(
                ["sh", "-c", prelude + command],
                input=input,
                capture_output=True,
                env=run_env,
                check=False,
                timeout=timeout,
            )
            if done.returncode:
                # As the SSH transport: what it printed travels with the error.
                error = InfrastructureError(f"remote command failed: {done.stderr!r}")
                error.partial_output = done.stdout
                raise error
            return done.stdout

        def run_bounded(command, limit):
            # As the SSH transport answers: what arrived, cut where the limit
            # was crossed, travels with the error.
            output = run(command)
            if len(output) > limit:
                error = ResultTooLargeError(f"larger than {limit} bytes")
                error.partial_output = output[: limit + 1]
                raise error
            return output

        backend._ssh = run
        backend._ssh_bounded = run_bounded
        backend._require_session = lambda operation, job_id=None: None
        return backend


class DeleteInputTests(_Shell):
    """The login node's half of input.pkl deletion."""

    def setUp(self):
        self.backend = self.make_backend()
        self.attempt = self.workdir / "jobs" / EXECUTION / "attempts" / "1"
        self.attempt.mkdir(parents=True)
        for name in ("input.pkl", "output.pkl", "user.out", "source.tar.gz"):
            (self.attempt / name).write_bytes(name.encode())

    def others(self) -> set[str]:
        return {p.name for p in self.attempt.iterdir()} - {"input.pkl"}

    def test_only_input_pkl_is_deleted(self):
        before = self.others()
        self.assertEqual(self.backend.delete_input(EXECUTION, 1), "deleted")
        self.assertFalse((self.attempt / "input.pkl").exists())
        self.assertEqual(self.others(), before)
        self.assertEqual((self.attempt / "output.pkl").read_bytes(), b"output.pkl")
        # Once gone, it stays a no-op.
        self.assertEqual(self.backend.delete_input(EXECUTION, 1), "missing")

    def test_another_attempts_input_is_never_touched(self):
        second = self.attempt.parent / "2"
        second.mkdir()
        (second / "input.pkl").write_bytes(b"live")
        self.assertEqual(self.backend.delete_input(EXECUTION, 1), "deleted")
        self.assertEqual((second / "input.pkl").read_bytes(), b"live")

    def test_a_missing_directory_is_missing(self):
        self.assertEqual(self.backend.delete_input(EXECUTION, 3), "missing")

    def test_a_symbolic_link_is_neither_followed_nor_removed(self):
        target = self.root / "elsewhere"
        target.write_bytes(b"keep")
        (self.attempt / "input.pkl").unlink()
        (self.attempt / "input.pkl").symlink_to(target)
        self.assertEqual(self.backend.delete_input(EXECUTION, 1), "mismatch link")
        self.assertTrue((self.attempt / "input.pkl").is_symlink())
        self.assertEqual(target.read_bytes(), b"keep")

    def test_a_directory_with_the_name_is_kept(self):
        (self.attempt / "input.pkl").unlink()
        (self.attempt / "input.pkl").mkdir()
        self.assertEqual(self.backend.delete_input(EXECUTION, 1), "mismatch not-a-file")
        self.assertTrue((self.attempt / "input.pkl").is_dir())

    def test_a_work_root_that_vanished_before_the_walk_up_is_an_error_not_a_hang(self):
        # The walk up from a missing attempt directory stops at the first
        # directory that exists, so it can only run past the work root and down
        # to nothing when the root was a directory directly below `/` (a mount
        # point such as `/scratch`) and is gone by then: nothing of its path is
        # left. The root was resolved; `pwd` now answers a path of that shape.
        vanished = f"/nest-gone-{uuid.uuid4().hex}/jobs"
        self.backend = self.make_backend(prelude=f"pwd() {{ echo {vanished}; }}\n", timeout=10)
        for attempt in (1, 9):
            with self.assertRaises(InfrastructureError):
                self.backend.delete_input(EXECUTION, attempt)
        self.assertEqual((self.attempt / "input.pkl").read_bytes(), b"input.pkl")

    def test_an_attempt_directory_reached_through_a_link_is_refused(self):
        real = self.root / "real"
        shutil.move(str(self.attempt), real)
        self.attempt.symlink_to(real)
        self.assertEqual(self.backend.delete_input(EXECUTION, 1), "mismatch path")
        self.assertTrue((real / "input.pkl").exists())

    @unittest.skipIf(os.geteuid() == 0, "root enters any directory")
    def test_an_attempt_directory_that_cannot_be_entered_is_an_error_not_missing(self):
        self.attempt.chmod(0)
        self.addCleanup(self.attempt.chmod, 0o755)
        with self.assertRaises(InfrastructureError):
            self.backend.delete_input(EXECUTION, 1)
        self.attempt.chmod(0o755)
        self.assertTrue((self.attempt / "input.pkl").exists())

    @unittest.skipIf(os.geteuid() == 0, "root enters any directory")
    def test_an_unsearchable_parent_is_an_error_not_missing(self):
        parent = self.attempt.parent
        parent.chmod(0o600)
        self.addCleanup(parent.chmod, 0o755)
        with self.assertRaises(InfrastructureError):
            self.backend.delete_input(EXECUTION, 1)
        with self.assertRaises(InfrastructureError):
            self.backend.delete_input(EXECUTION, 7)
        parent.chmod(0o755)
        self.assertTrue((self.attempt / "input.pkl").exists())

    def test_ids_are_validated_before_anything_runs(self):
        for execution, attempt in (("../x", 1), (EXECUTION, 0), (EXECUTION, "1")):
            with self.assertRaises(ValueError):
                self.backend.delete_input(execution, cast(int, attempt))

    def test_an_unresolvable_work_root_is_an_error_not_missing(self):
        self.backend.config.work_root = str(self.root / "gone")  # ty: ignore[invalid-assignment]
        with self.assertRaises(InfrastructureError):
            self.backend.delete_input(EXECUTION, 1)


class EnvironmentGcShellTests(_Shell):
    """The login node's half of environment and runtime GC."""

    def setUp(self):
        # Tests cannot move a change time back, so a shim `find` reads `-cmin`
        # as `-mmin` and the image's age is set with its modification time.
        shim = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, shim, True)
        real = shutil.which("find")
        (shim / "find").write_text(
            "#!/bin/sh\n"
            'for a; do shift; [ "$a" = -cmin ] && a=-mmin; set -- "$@" "$a"; done\n'
            f'exec {real} "$@"\n'
        )
        (shim / "find").chmod(0o755)
        self.find_shim = shim
        self.backend = self.make_backend(
            ssh_timeout=2, env={"PATH": f"{shim}:{os.environ['PATH']}"}
        )
        self.envs = self.workdir / "environments"
        self.envs.mkdir()

    def environment(self, name: str, *, marked=True, aged=True, runtimes=()) -> Path:
        env_id = hashlib.sha256(name.encode()).hexdigest()
        directory = self.envs / env_id
        (directory / "runtimes").mkdir(parents=True)
        (directory / "pyproject.toml").write_bytes(b"p")
        for rid in runtimes:
            (directory / "runtimes" / rid / ".venv").mkdir(parents=True)
        if marked:
            (directory / ENVIRONMENT_USE_MARK).touch()
            if aged:
                old(directory / ENVIRONMENT_USE_MARK)
        return directory

    def current_runtimes(self) -> set[str]:
        image = hashlib.sha256(self.image.read_bytes()).hexdigest()
        return {hashlib.sha256(f"{image}:{a}".encode()).hexdigest() for a in ARCHITECTURES}

    def collect(self, expired=(), idle=(), days=30):
        return self.backend.collect_environments(
            expired=[d.name for d in expired],
            idle=sorted({d.name for d in (*expired, *idle)}),
            days=days,
        )

    def wait_deleted(self) -> None:
        deadline = time.monotonic() + 10
        trash = self.envs / ".gc-trash"
        while time.monotonic() < deadline and any(trash.iterdir()):
            time.sleep(0.05)

    def test_an_expired_marked_environment_is_removed(self):
        env = self.environment("a")
        result = self.collect(expired=[env], idle=[env])
        self.assertEqual(result.removed, [env.name])
        self.assertFalse(env.exists())
        self.wait_deleted()
        self.assertEqual(list((self.envs / ".gc-trash").iterdir()), [])

    def test_an_unmarked_or_recently_used_environment_is_kept(self):
        unmarked = self.environment("u", marked=False)
        recent = self.environment("r", aged=False)
        result = self.collect(expired=[unmarked, recent])
        self.assertEqual(result.removed, [])
        self.assertEqual(result.kept, {unmarked.name: "unmarked", recent.name: "recent"})
        self.assertTrue(unmarked.exists() and recent.exists())

    def test_an_environment_not_named_is_never_touched(self):
        named, other = self.environment("a"), self.environment("b")
        self.collect(expired=[named], idle=[named])
        self.assertTrue(other.exists())

    def test_a_marker_that_is_a_link_does_not_count(self):
        env = self.environment("l", marked=False)
        target = self.root / "old-file"
        target.touch()
        old(target)
        (env / ENVIRONMENT_USE_MARK).symlink_to(target)
        self.assertEqual(self.collect(expired=[env]).kept, {env.name: "unmarked"})
        self.assertTrue(env.exists())

    def test_a_cache_hit_holding_the_lock_wins_and_nothing_is_removed(self):
        env = self.environment("a")
        holder = subprocess.Popen(
            ["sh", "-c", f"exec 9>>{self.envs}/.gc.lock; flock -s 9; echo held; sleep 5"],
            stdout=subprocess.PIPE,
        )
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        assert holder.stdout is not None
        self.assertEqual(holder.stdout.readline(), b"held\n")
        with self.assertRaises(InfrastructureError):
            self.collect(expired=[env], idle=[env])
        self.assertTrue(env.exists())

    def test_a_cache_hit_renews_the_mark_so_a_later_pass_keeps_it(self):
        env_id = environment_id(PYPROJECT, LOCK)
        directory = self.envs / env_id
        directory.mkdir()
        (directory / "pyproject.toml").write_bytes(PYPROJECT)
        (directory / "uv.lock").write_bytes(LOCK)
        (directory / ENVIRONMENT_USE_MARK).touch()
        old(directory / ENVIRONMENT_USE_MARK)
        self.assertEqual(
            self.backend.stage_environment_bytes(pyproject_toml=PYPROJECT, uv_lock=LOCK),
            str(directory),
        )
        self.assertLess(time.time() - (directory / ENVIRONMENT_USE_MARK).stat().st_mtime, 60)
        result = self.collect(expired=[directory], idle=[directory])
        self.assertEqual((result.removed, result.kept), ([], {env_id: "recent"}))
        self.assertTrue(directory.exists())

    def test_without_gc_a_cache_hit_only_reads(self):
        self.backend.config.environment_marks = False  # ty: ignore[invalid-assignment]
        directory = self.envs / environment_id(PYPROJECT, LOCK)
        directory.mkdir()
        (directory / "pyproject.toml").write_bytes(PYPROJECT)
        (directory / "uv.lock").write_bytes(LOCK)
        self.envs.chmod(0o555)
        directory.chmod(0o555)
        self.addCleanup(self.envs.chmod, 0o755)
        self.addCleanup(directory.chmod, 0o755)
        self.assertEqual(
            self.backend.stage_environment_bytes(pyproject_toml=PYPROJECT, uv_lock=LOCK),
            str(directory),
        )
        self.assertFalse((directory / ENVIRONMENT_USE_MARK).exists())
        self.assertFalse((self.envs / ".gc.lock").exists())

    def test_a_full_chunk_fits_one_command(self):
        envs = [self.environment(f"e{i}") for i in range(MAX_GC_CHUNK)]
        result = self.collect(expired=envs, idle=envs)
        self.assertEqual(len(result.removed), MAX_GC_CHUNK)

    def test_a_cache_miss_marks_the_environment_it_staged(self):
        staged = self.backend.stage_environment_bytes(pyproject_toml=PYPROJECT, uv_lock=LOCK)
        self.assertTrue((Path(staged) / ENVIRONMENT_USE_MARK).is_file())

    def test_stale_runtimes_are_removed_and_current_ones_kept(self):
        old(self.image)
        current = sorted(self.current_runtimes())
        stale = "f" * 64
        env = self.environment("a", runtimes=(*current, stale))
        result = self.collect(idle=[env])
        self.assertEqual(result.runtimes, [(env.name, stale)])
        self.assertEqual(sorted(p.name for p in (env / "runtimes").iterdir()), current)

    def test_runtimes_of_an_environment_used_since_the_database_snapshot_are_kept(self):
        # The database said idle, but a Controller (this one or another sharing the
        # directory) staged a run since: its mark is fresh, or it has none.
        old(self.image)
        recent = self.environment("recent", aged=False, runtimes=("f" * 64,))
        unmarked = self.environment("unmarked", marked=False, runtimes=("f" * 64,))
        self.assertEqual(self.collect(idle=[recent, unmarked]).runtimes, [])
        for env in (recent, unmarked):
            self.assertTrue((env / "runtimes" / ("f" * 64)).exists())

    def test_no_runtime_is_removed_when_the_image_changes_before_the_lock(self):
        old(self.image)
        backend = self.backend
        backend.config.ssh_timeout = 20  # ty: ignore[invalid-assignment]
        lock = self.envs / ".gc.lock"
        holder = subprocess.Popen(
            # One process holds the lock: `sleep` replaces the shell.
            ["sh", "-c", f"exec 9>>{lock}; flock -s 9; echo held; exec sleep 30"],
            stdout=subprocess.PIPE,
        )
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        assert holder.stdout is not None
        self.assertEqual(holder.stdout.readline(), b"held\n")
        # The new image's runtime, which a run of the new image needs.
        self.image.write_bytes(b"the next image")
        new_image = sorted(self.current_runtimes())
        self.image.write_bytes(b"the current image")
        old(self.image)
        env = self.environment("a", runtimes=new_image)
        result: list = []
        gc = threading.Thread(
            target=lambda: result.append(
                backend.collect_environments(expired=[], idle=[env.name], days=30)
            )
        )
        gc.start()
        # Once the pass has hashed the image it opens the lock and waits on it.
        deadline = time.monotonic() + 10
        while self.lock_openers(lock) < 2:
            self.assertLess(time.monotonic(), deadline, "the pass never reached the lock")
            time.sleep(0.01)
        self.image.write_bytes(b"the next image")
        old(self.image)
        holder.kill()
        gc.join(20)
        [collection] = result
        self.assertTrue(collection.image_unreadable)
        self.assertEqual(collection.runtimes, [])
        self.assertEqual(sorted(p.name for p in (env / "runtimes").iterdir()), new_image)

    @staticmethod
    def lock_openers(lock: Path) -> int:
        count = 0
        for fd in Path("/proc").glob("[0-9]*/fd/*"):
            try:
                count += os.readlink(fd) == str(lock)
            except OSError:
                pass
        return count

    def test_no_runtime_is_removed_when_the_image_was_replaced_recently(self):
        env = self.environment("a", aged=False, runtimes=("f" * 64,))
        result = self.collect(idle=[env])
        self.assertTrue(result.image_unreadable)
        self.assertEqual(result.runtimes, [])
        self.assertTrue((env / "runtimes" / ("f" * 64)).exists())

    def test_no_runtime_is_removed_without_a_readable_image(self):
        self.image.unlink()
        env = self.environment("a", aged=False, runtimes=("f" * 64,))
        self.assertTrue(self.collect(idle=[env]).image_unreadable)
        self.assertTrue((env / "runtimes" / ("f" * 64)).exists())

    def test_runtimes_of_an_environment_not_idle_are_kept(self):
        old(self.image)
        busy = self.environment("busy", runtimes=("f" * 64,))
        self.collect(idle=[])
        self.assertTrue((busy / "runtimes" / ("f" * 64)).exists())

    def maintainer(self, index, audit):
        return ScratchMaintainer(
            index, self.backend, uuid.uuid4(), interval=60, batch=10, env_gc_days=30, audit=audit
        )

    @staticmethod
    def lost_after(real, error_type, up_to: bytes):
        """
        A login node whose answer is lost inside the first line that holds
        `up_to`: the error carries what arrived before the cut, as the SSH
        transport's does. A command whose answer does not hold `up_to` (the
        listing, or a later pass) gets its answer unchanged. Nothing is
        signalled; the command runs to its end.
        """

        def run(command, limit):
            output = real(command, limit)
            if up_to not in output:
                return output
            # 12 bytes before the end of the ID in `up_to`: that line is not whole.
            cut = output.index(up_to) + len(up_to) - 12
            error = error_type("The login node stopped answering")
            error.partial_output = output[:cut]
            raise error

        return run

    def test_many_stale_runtimes_in_one_answer_are_all_recorded(self):
        # Ten environments with five stale runtimes each: one answer of 50
        # runtime lines, all recorded.
        old(self.image)
        envs = [
            self.environment(f"e{i}", runtimes=tuple(f"{j:063x}f" for j in range(5)))
            for i in range(10)
        ]
        names = [d.name for d in envs]
        audit = mock.Mock()
        maintainer = self.maintainer(_FakeIndex(idle=names), audit)
        with self.assertLogs("nest.signal", logging.INFO) as logs:
            self.assertEqual(maintainer.collect_environments(), 50)
        audit.record.assert_called_once_with(
            "environment.collected",
            "succeeded",
            resource_type="platform",
            resource_id=mock.ANY,
            details={"environments": 0, "runtimes": 50},
        )
        self.assertEqual(
            [r.getMessage() for r in logs.records],
            ["signal env_gc outcome=runtime_removed"] * 50,
        )

    def test_more_stale_runtimes_than_one_pass_removes_need_more_passes(self):
        # 40 stale runtimes: three passes remove 16, 16 and 8. The rest stay
        # where they are until their own pass, and each removal is audited once.
        old(self.image)
        stale = [f"{j:063x}f" for j in range(40)]
        env = self.environment("a", runtimes=tuple(stale))
        audit = mock.Mock()
        maintainer = self.maintainer(_FakeIndex(idle=[env.name]), audit)
        removed = []
        for left in (24, 8, 0):
            with self.assertLogs("nest.signal", logging.INFO) as logs:
                removed.append(maintainer.collect_environments())
            self.assertEqual(
                [r.getMessage() for r in logs.records],
                ["signal env_gc outcome=runtime_removed"] * removed[-1],
            )
            self.assertEqual(len(list((env / "runtimes").iterdir())), left)
        self.assertEqual(removed, [16, 16, 8])
        self.assertEqual(
            [call.kwargs["details"] for call in audit.record.call_args_list],
            [{"environments": 0, "runtimes": n} for n in (16, 16, 8)],
        )

    def test_many_stale_runtimes_in_several_environments_stay_under_the_limit(self):
        # Three environments with 40 stale runtimes each: one command removes
        # 16 of each, and its answer stays under what the Controller reads.
        old(self.image)
        envs = [
            self.environment(f"e{i}", runtimes=tuple(f"{j:063x}f" for j in range(40)))
            for i in range(3)
        ]
        real = self.backend._ssh_bounded
        sizes = []

        def sized(command, limit):
            output = real(command, limit)
            sizes.append((len(output), limit))
            return output

        self.backend._ssh_bounded = sized
        result = self.collect(idle=envs)
        self.backend._ssh_bounded = real
        self.assertEqual(len(result.runtimes), 48)
        self.assertEqual([len(list((env / "runtimes").iterdir())) for env in envs], [24] * 3)
        for size, limit in sizes:
            self.assertLess(size, limit)

    def test_the_runtimes_of_the_current_image_are_not_counted_towards_the_limit(self):
        # 20 stale runtimes beside the current ones: the pass removes 16 stale
        # ones. The current ones are neither counted nor removed.
        old(self.image)
        current = sorted(self.current_runtimes())
        stale = [f"{j:063x}f" for j in range(20)]
        env = self.environment("a", runtimes=(*current, *stale))
        result = self.collect(idle=[env])
        removed = {rid for _, rid in result.runtimes}
        self.assertEqual(len(removed), 16)
        self.assertTrue(removed <= set(stale))
        self.assertEqual(
            sorted(p.name for p in (env / "runtimes").iterdir()),
            sorted(set(current) | (set(stale) - removed)),
        )

    def test_a_line_that_cannot_be_written_ends_the_command(self):
        # The line of a removed runtime cannot be written (the answer goes to
        # /dev/full), while the shell can go on. The removal is counted before
        # its line is written, and the command ends with a failure when the
        # line fails: one runtime is moved, not one more. The shell harness
        # reports a command that ends with a non-zero status as a failure.
        if not os.path.exists("/dev/full"):
            self.skipTest("/dev/full is not available")
        # A backend of its own, in a tree it makes: the environment is built
        # there afterwards.
        self.backend = self.make_backend(
            prelude="exec > /dev/full\n", env={"PATH": f"{self.find_shim}:{os.environ['PATH']}"}
        )
        self.envs = self.workdir / "environments"
        self.envs.mkdir()
        old(self.image)
        env = self.environment("a", runtimes=tuple(f"{j:063x}f" for j in range(40)))
        with self.assertRaisesRegex(InfrastructureError, "remote command failed"):
            self.collect(idle=[env])
        self.assertEqual(len(list((env / "runtimes").iterdir())), 39)
        # The same for removed environments: the one whose line fails is the
        # last removed, and the next one stays.
        first, second = self.environment("b"), self.environment("c")
        with self.assertRaisesRegex(InfrastructureError, "remote command failed"):
            self.collect(expired=[first, second])
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())

    def test_only_the_lines_that_arrived_whole_are_read_from_a_failed_answer(self):
        # The answer is lost inside a `removed` line. What arrived whole before
        # it is reported; the cut line, and what follows it, is not.
        for error_type in (ResultTooLargeError, SSHTimeoutError):
            for whole in (0, 1):
                with self.subTest(error=error_type.__name__, whole=whole):
                    first, second = self.environment("a"), self.environment("b")
                    real = self.backend._ssh_bounded
                    cut_in = second if whole else first
                    self.backend._ssh_bounded = self.lost_after(
                        real, error_type, b"nest-gc removed " + cut_in.name.encode()
                    )
                    with self.assertRaises(error_type) as caught:
                        self.collect(expired=[first, second])
                    self.backend._ssh_bounded = real
                    arrived = self.backend.arrived(caught.exception)
                    self.assertEqual(
                        arrived.removed, [first.name] if whole else [], "what arrived whole"
                    )
                    self.assertEqual((arrived.runtimes, arrived.kept), ([], {}))
                    self.assertFalse(first.exists() or second.exists())

    def test_what_arrived_before_a_failed_command_is_recorded_once(self):
        first, second, kept = (
            self.environment("a"),
            self.environment("b"),
            self.environment("kept", aged=False),
        )
        index = _FakeIndex(
            idle={first.name, second.name, kept.name}, expired={first.name, second.name}
        )
        audit = mock.Mock()
        maintainer = self.maintainer(index, audit)
        # The maintainer answers the environments in sorted order, so the line
        # answered last is the one of the greater ID. Both expired environments
        # were moved; only the line answered before the last arrived whole.
        real = self.backend._ssh_bounded
        self.backend._ssh_bounded = self.lost_after(
            real, SSHTimeoutError, b"nest-gc removed " + max(first.name, second.name).encode()
        )
        with (
            self.assertLogs("nest.signal", logging.INFO) as logs,
            self.assertRaises(SSHTimeoutError),
        ):
            maintainer.collect_environments()
        audit.record.assert_called_once_with(
            "environment.collected",
            "succeeded",
            resource_type="platform",
            resource_id=mock.ANY,
            details={"environments": 1, "runtimes": 0},
        )
        self.assertEqual([r.getMessage() for r in logs.records], ["signal env_gc outcome=removed"])
        # A later pass finds the two gone, so its answer holds no removal. The
        # answer is lost again, inside a line that is not a removal, and nothing
        # is recorded a second time. The line cut is the last one the command
        # prints, `nest-gc done`, which it prints whatever it removed.
        self.backend._ssh_bounded = self.lost_after(real, SSHTimeoutError, b"nest-gc done")
        with (
            self.assertNoLogs("nest.signal", logging.INFO),
            self.assertRaises(SSHTimeoutError),
        ):
            maintainer.collect_environments()
        audit.record.assert_called_once()

    def test_what_arrived_before_an_answer_over_the_limit_is_recorded(self):
        # An answer that overflows for real: the login node's answer is longer
        # than the Controller reads. The limit is set lower here, because an
        # answer cannot overflow on its own. What arrived whole is recorded
        # before the error is raised.
        first, second = self.environment("a"), self.environment("b")
        index = _FakeIndex(idle={first.name, second.name}, expired={first.name, second.name})
        audit = mock.Mock()
        maintainer = self.maintainer(index, audit)
        real = self.backend._ssh_bounded
        # The command answers the environments in sorted order. A limit that
        # holds the first removed line and 40 bytes of the second.
        answered_last = max(first.name, second.name)
        lowered = len(f"nest-gc removed {answered_last}".encode()) + 40
        command_limit = 200 * 2 + (200 + 150 * GC_RUNTIME_LINES_PER_ENVIRONMENT) * 2 + 4096

        def limited(command, limit):
            # The listing has its own, much larger limit.
            return real(command, lowered if limit == command_limit else limit)

        self.backend._ssh_bounded = limited
        with (
            self.assertLogs("nest.signal", logging.INFO) as logs,
            self.assertRaises(ResultTooLargeError) as caught,
        ):
            maintainer.collect_environments()
        self.backend._ssh_bounded = real
        # What arrived is cut inside a line: it does not end with a newline.
        partial = caught.exception.partial_output
        self.assertTrue(partial is not None and not partial.endswith(b"\n"))
        self.assertEqual([r.getMessage() for r in logs.records], ["signal env_gc outcome=removed"])
        audit.record.assert_called_once_with(
            "environment.collected",
            "succeeded",
            resource_type="platform",
            resource_id=mock.ANY,
            details={"environments": 1, "runtimes": 0},
        )

    def test_listing_shows_environment_directories_only(self):
        env = self.environment("a")
        (self.envs / "not-an-id").mkdir()
        (self.envs / ("a" * 64)).write_bytes(b"a file")
        (self.envs / ("b" * 64)).symlink_to(env)
        self.assertEqual(self.backend.environment_ids(), [env.name])

    def test_invalid_arguments_are_refused_before_anything_runs(self):
        with self.assertRaises(ValueError):
            self.backend.collect_environments(expired=["../x"], idle=["../x"], days=30)
        with self.assertRaises(ValueError):
            self.backend.collect_environments(expired=["a" * 64], idle=[], days=30)
        with self.assertRaises(ValueError):
            ids = [f"{i:064x}" for i in range(MAX_GC_CHUNK + 1)]
            self.backend.collect_environments(expired=[], idle=ids, days=30)
        with self.assertRaises(ValueError):
            self.backend.collect_environments(expired=[], idle=[], days=0)


class EnvironmentGcRaceTests(_Shell):
    """
    A run that comes while environment GC works, without a `flock` that excludes it.

    GC and the run are real shells. GC's `mv` stops before and after each move until the
    test has done its part, or for at most ten seconds.
    """

    def setUp(self):
        self.run_backend = self.make_backend(ssh_timeout=20)
        workdir, image = self.workdir, self.image
        self.tools = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tools, True)
        self.gc_backend = self.make_backend(
            ssh_timeout=20, env={"PATH": f"{self.tools}:{os.environ['PATH']}"}
        )
        self.gc_backend.config = self.run_backend.config
        self.workdir, self.image = workdir, image
        self.tool("flock", "exit 0")
        # A change time can't be moved back: read as the modification time.
        self.tool(
            "find",
            'for a; do shift; [ "$a" = -cmin ] && a=-mmin; set -- "$@" "$a"; done',
            f'exec {shutil.which("find")} "$@"',
        )
        self.tool(
            "mv",
            f"cd_={self.tools}",
            'n=$(($(cat "$cd_/count" 2>/dev/null || echo 0) + 1)); echo $n > "$cd_/count"',
            'stop() { : > "$cd_/$1.$n"; i=0; while [ -e "$cd_/$1.$n" ] && [ $i -lt 1000 ]; '
            "do sleep 0.01; i=$((i + 1)); done; }",
            'for a; do from=$to; to=$a; done; stop before; e=1; if [ -e "$cd_/broken.$n" ]; then :; '
            # What `mv` does between file systems, up to the end or not.
            'elif [ -e "$cd_/partial.$n" ]; then mkdir "$to" && cp -a "$from/." "$to"; '
            'rm -f "$to/ours"; elif [ -e "$cd_/copied.$n" ]; then cp -a "$from" "$to" && '
            'rm -rf "$from"; e=$?; '
            f'else {shutil.which("mv")} "$@"; e=$?; fi',
            "stop after; exit $e",
        )
        # `foreign` and `silent` hold a path, as GC names it: it and what is below it. An
        # empty file means every path.
        self.tool(
            "stat",
            f"cd_={self.tools}; for a; do name=$a; done",
            'is() { [ -e "$cd_/$1" ] || return 1; [ -s "$cd_/$1" ] || return 0; p=/$(cat "$cd_/$1"); '
            'case "/$name" in *"$p" | *"$p"/*) true ;; *) false ;; esac; }',
            "is silent && exit 1",
            'if is foreign; then case "$*" in *%d:%i*) echo 1:1 ;; *) echo 1 ;; esac; exit; fi',
            f'exec {shutil.which("stat")} "$@"',
        )
        old(self.image)
        self.envs = self.workdir / "environments"
        self.trash = self.envs / ".gc-trash"
        self.env = Path(
            self.run_backend.stage_environment_bytes(pyproject_toml=PYPROJECT, uv_lock=LOCK)
        )
        (self.env / "ours").touch()
        self.stale = [self.env / "runtimes" / (c * 64) for c in "ef"]
        for runtime in self.stale:
            runtime.mkdir(parents=True)
            (runtime / "ours").touch()
        old(self.env / ENVIRONMENT_USE_MARK)

    def tool(self, name: str, *lines: str) -> None:
        (self.tools / name).write_text("\n".join(("#!/bin/sh", *lines, "")))
        (self.tools / name).chmod(0o755)

    def use(self) -> None:
        """What a run does on the login node with its environment."""
        self.run_backend.stage_environment_bytes(pyproject_toml=PYPROJECT, uv_lock=LOCK)

    def collect(self, steps=None, *, others=(), whole=True, run=None):
        """GC's answer or error, or that of `run`. `steps` are done at GC's stops, such as `before.1`."""
        steps = dict(steps or {})
        names = [*others, self.env.name]
        answer: list = []

        def gc():
            try:
                answer.append(
                    run()
                    if run is not None
                    else self.gc_backend.collect_environments(
                        expired=names if whole else [], idle=names, days=30
                    )
                )
            except InfrastructureError as error:
                answer.append(error)

        thread = threading.Thread(target=gc)
        thread.start()
        try:
            while thread.is_alive():
                for stop in (*self.tools.glob("before.*"), *self.tools.glob("after.*")):
                    if stop.name in steps:
                        steps.pop(stop.name)()
                    stop.unlink()
                time.sleep(0.005)
        finally:
            thread.join(30)
        self.assertEqual(steps, {}, "GC never came to these stops")
        return answer[0]

    def moved(self) -> list[str]:
        """The names in the trash directories."""
        return sorted(p.name for p in self.trash.glob("*/*"))

    def emptied(self) -> None:
        deadline = time.monotonic() + 10
        while any(self.trash.iterdir()):
            self.assertLess(time.monotonic(), deadline, "the trash was not deleted")
            time.sleep(0.01)

    def broken_put_back(self) -> None:
        (self.tools / "broken.2").touch()

    def reset(self) -> None:
        """As at the start: an old environment with two stale runtimes."""
        shutil.rmtree(self.envs)
        for name in ("count", "foreign", "silent"):
            (self.tools / name).unlink(missing_ok=True)
        for pattern in ("broken.*", "partial.*", "copied.*"):
            for file in self.tools.glob(pattern):
                file.unlink()
        self.use()
        (self.env / "ours").touch()
        for runtime in self.stale:
            runtime.mkdir(parents=True)
            (runtime / "ours").touch()
        old(self.env / ENVIRONMENT_USE_MARK)

    def other(self, name: str) -> Path:
        """Another environment that can go."""
        directory = self.envs / (name * 64)
        directory.mkdir()
        (directory / ENVIRONMENT_USE_MARK).touch()
        old(directory / ENVIRONMENT_USE_MARK)
        return directory

    def passes(self, steps=None, *, whole=True, group=MAX_GC_CHUNK):
        """A whole pass of the Controller: its audit records, its signals and itself."""
        ids = self.gc_backend.environment_ids()
        audit = mock.Mock()
        maintainer = ScratchMaintainer(
            _FakeIndex(idle=ids, expired=ids if whole else ()),  # ty: ignore[invalid-argument-type]
            self.gc_backend,
            uuid.uuid4(),
            interval=60,
            batch=10,
            env_gc_days=30,
            audit=audit,
        )
        with (
            mock.patch("nest.scratch.MAX_GC_CHUNK", group),
            self.assertLogs("nest.signal", logging.INFO) as logs,
        ):
            self.collect(steps, run=maintainer.run_once)
        records = [(c.args[1], c.kwargs["details"]) for c in audit.record.call_args_list]
        lines = [record.getMessage() for record in logs.records]
        return records, [v.removeprefix("signal env_gc outcome=") for v in lines], maintainer

    # Whole environments

    def test_an_environment_used_between_the_look_and_the_move_is_put_back(self):
        inode = self.env.stat().st_ino
        result = self.collect({"before.1": self.use})
        self.assertEqual((result.removed, result.kept), ([], {self.env.name: "recent"}))
        self.assertEqual(self.env.stat().st_ino, inode)
        self.assertTrue((self.env / "ours").exists())
        self.assertTrue(all(r.is_dir() for r in self.stale), "its runtimes are in use, too")
        self.emptied()
        self.assertTrue((self.env / "ours").exists())

    def test_an_environment_whose_mark_is_no_plain_file_after_the_move_is_put_back(self):
        mark = self.env / ENVIRONMENT_USE_MARK
        target = self.root / "old-file"
        target.touch()
        old(target)

        def link():
            mark.unlink()
            mark.symlink_to(target)
            then = target.stat().st_mtime
            os.utime(mark, (then, then), follow_symlinks=False)

        def directory():
            mark.unlink()
            mark.mkdir()
            old(mark)

        for change in (link, directory, mark.unlink):
            result = self.collect({"before.1": change})
            self.assertEqual(result.removed, [])
            self.assertTrue((self.env / "ours").exists())
            (self.tools / "count").unlink()
            if mark.is_dir() and not mark.is_symlink():
                mark.rmdir()
            mark.unlink(missing_ok=True)
            mark.touch()
            old(mark)

    def test_nothing_is_moved_while_the_mark_is_young(self):
        self.use()
        result = self.collect()
        self.assertEqual((result.removed, result.runtimes), ([], []))
        self.assertEqual(result.kept, {self.env.name: "recent"})
        self.assertFalse((self.tools / "count").exists())

    def test_what_could_not_be_moved_is_not_reported(self):
        for whole in (True, False):
            with self.subTest(whole=whole):
                for n in (1, 2, 3):
                    (self.tools / f"broken.{n}").touch()
                result = self.collect(whole=whole)
                self.assertEqual((result.removed, result.runtimes, result.kept), ([], [], {}))
                self.assertTrue(all((r / "ours").exists() for r in self.stale))
                (self.tools / "count").unlink()

    def test_nothing_is_deleted_before_the_second_look(self):
        seen: list = []
        result = self.collect(
            {"after.1": lambda: seen.extend(self.trash.glob(f"*/{self.env.name}/ours"))}
        )
        self.assertEqual((len(seen), result.removed), (1, [self.env.name]))
        self.emptied()
        self.assertFalse(self.env.exists())

    def test_an_environment_that_a_run_makes_anew_is_never_replaced(self):
        def restage():
            self.use()
            (self.env / "new").touch()

        for name, stop, make in (
            ("staged", "after.1", restage),
            ("empty", "after.1", self.env.mkdir),
        ):
            with self.subTest(name):
                result = self.collect({"before.1": self.use, stop: make})
                self.assertEqual(result.removed, [self.env.name])
                self.assertFalse((self.env / "ours").exists())
                self.assertEqual((self.env / "new").exists(), make is restage)
                self.emptied()
                self.assertTrue(self.env.is_dir())
                (self.tools / "count").unlink()
                self.use()
                (self.env / "new").unlink(missing_ok=True)
                (self.env / "ours").touch()
                old(self.env / ENVIRONMENT_USE_MARK)

    def test_after_a_failed_put_back_nothing_is_deleted_until_a_day_later(self):
        def used():
            self.use()
            (self.tools / "broken.3").touch()

        # The first one is removed as always; the second one can't be put back.
        other = self.envs / ("0" * 64)
        other.mkdir()
        (other / ENVIRONMENT_USE_MARK).touch()
        old(other / ENVIRONMENT_USE_MARK)
        error = self.collect({"before.2": used}, others=[other.name])
        self.assertIsInstance(error, InfrastructureError)
        self.assertEqual(self.moved(), sorted((other.name, self.env.name)))
        # The next pass leaves both alone, too.
        self.assertTrue(self.collect().done)
        time.sleep(0.2)
        self.assertEqual(self.moved(), sorted((other.name, self.env.name)))
        [kept] = [p for p in self.trash.iterdir() if any(p.iterdir())]
        old(kept, days=2)
        self.assertTrue(self.collect().done)
        self.emptied()

    # Runtimes

    def test_a_runtime_of_an_environment_used_since_the_look_is_put_back(self):
        result = self.collect({"before.1": self.use}, whole=False)
        self.assertEqual(result.runtimes, [])
        # The mark is young: the second one is not even moved.
        self.assertEqual((self.tools / "count").read_text(), "2\n")
        self.emptied()
        self.assertTrue(all((r / "ours").exists() for r in self.stale))

    def test_a_runtime_that_a_build_makes_anew_is_never_replaced(self):
        first, second = self.stale
        result = self.collect({"before.1": self.use, "after.1": first.mkdir}, whole=False)
        self.assertEqual(result.runtimes, [(self.env.name, first.name)])
        # One move and no try to put it back: the second one is never moved.
        self.assertEqual((self.tools / "count").read_text(), "1\n")
        self.emptied()
        self.assertEqual(list(first.iterdir()), [])
        self.assertTrue((second / "ours").exists())

    def test_after_a_failed_put_back_of_a_runtime_nothing_is_deleted(self):
        def used():
            self.use()
            self.broken_put_back()

        error = self.collect({"before.1": used}, whole=False)
        self.assertIsInstance(error, InfrastructureError)
        time.sleep(0.2)
        self.assertEqual(len(list(self.trash.glob(f"*/*/{self.stale[0].name}/ours"))), 1)
        self.assertTrue((self.stale[1] / "ours").exists())

    # Both

    def ours(self, whole: bool) -> list[Path]:
        """What is left in the trash of the directory that is moved first."""
        name = self.env.name if whole else f"{self.env.name}/{self.stale[0].name}"
        return list(self.trash.glob(f"*/{name}/ours"))

    STRANDED: ClassVar[dict[bool, dict[str, int]]] = {
        whole: {
            "environments": 0,
            "runtimes": 0,
            "stranded_environments": int(whole),
            "stranded_runtimes": int(not whole),
        }
        for whole in (True, False)
    }

    def assert_stranded(self, steps, *, whole: bool, kept: int = 1) -> None:
        """The pass moves this one away, records that and deletes nothing."""
        records, outcomes, _ = self.passes(steps, whole=whole)
        self.assertEqual(records, [("failed", self.STRANDED[whole])])
        self.assertEqual(outcomes, ["stranded", "failed"])
        time.sleep(0.2)
        self.assertEqual(len(self.ours(whole)), kept)
        self.assertTrue(whole or (self.stale[1] / "ours").exists())

    def test_what_could_not_be_put_back_is_recorded(self):
        for whole in (True, False):
            with self.subTest(whole=whole):
                self.reset()
                self.broken_put_back()
                self.assert_stranded({"before.1": self.use}, whole=whole)

    def test_a_link_at_the_name_is_never_replaced(self):
        for whole, path in ((True, self.env), (False, self.stale[0])):
            with self.subTest(whole=whole):
                self.reset()

                def link(path=path):
                    path.symlink_to("nowhere")

                result = self.collect({"before.1": self.use, "after.1": link}, whole=whole)
                self.assertEqual(len(result.removed) + len(result.runtimes), 1)
                self.assertTrue(path.is_symlink())
                self.emptied()

    def test_a_name_made_during_the_put_back_strands_ours(self):
        """It can't be told from a part of a copy."""
        for whole, path in ((True, self.env), (False, self.stale[0])):
            for name in ("directory", "link"):
                with self.subTest(whole=whole, name=name):
                    self.reset()

                    def make(path=path, name=name):
                        path.mkdir() if name == "directory" else path.symlink_to("nowhere")

                    self.assert_stranded({"before.1": self.use, "before.2": make}, whole=whole)
                    self.assertEqual(path.is_symlink(), name == "link")
                    self.assertFalse((path / "ours").exists())

    def test_a_part_of_a_copy_never_passes_for_a_directory_a_run_has_made(self):
        for whole, path in ((True, self.env), (False, self.stale[0])):
            with self.subTest("back", whole=whole):
                self.reset()
                (self.tools / "partial.2").touch()
                self.assert_stranded({"before.1": self.use}, whole=whole)
                self.assertTrue(path.is_dir())
            with self.subTest("out", whole=whole):
                self.reset()
                (self.tools / "partial.1").touch()
                self.assert_stranded({}, whole=whole, kept=0)
                self.assertTrue((path / "ours").exists())
                # Nothing is put back.
                self.assertEqual((self.tools / "count").read_text(), "1\n")

    def test_a_copy_that_worked_stops_the_command_too(self):
        for whole in (True, False):
            for n, steps in ((1, {}), (2, {"before.1": self.use})):
                with self.subTest(whole=whole, n=n):
                    self.reset()
                    (self.tools / f"copied.{n}").touch()
                    self.assert_stranded(steps, whole=whole, kept=2 - n)
                    self.assertEqual((self.tools / "count").read_text(), f"{n}\n")

    def test_a_directory_without_an_inode_number_is_not_the_same(self):
        name = f"{self.env.name}/{self.stale[0].name}"
        for whole, silent in ((True, f"/{self.env.name}"), (False, f"/{name}")):
            with self.subTest(whole=whole):
                self.reset()

                def silence(silent=silent):
                    # Only in the trash.
                    [trash] = [p.name for p in self.trash.iterdir()]
                    (self.tools / "silent").write_text(trash + silent)

                self.assert_stranded({"after.1": silence}, whole=whole)

    def test_nothing_is_moved_to_a_trash_on_another_file_system(self):
        for whole in (True, False):
            for fake, name in (
                ("foreign", ".gc-trash"),
                ("foreign", "."),
                ("silent", ".gc-trash"),
                ("silent", "."),
                ("silent", ""),
            ):
                with self.subTest(whole=whole, fake=fake, name=name):
                    self.reset()
                    (self.tools / fake).write_text(name)
                    records, outcomes, _ = self.passes(whole=whole)
                    self.assertEqual((records, outcomes), ([], ["failed"]))
                    self.assertFalse((self.tools / "count").exists())
                    self.assertEqual(list(self.trash.iterdir()), [])

    def test_a_mount_in_one_environment_never_holds_up_the_others(self):
        mounts = (
            (True, self.env.name),
            (True, f"{self.env.name}/runtimes"),
            (False, f"{self.env.name}/runtimes"),
        )
        for fake in ("foreign", "silent"):
            for whole, name in mounts:
                for group in (MAX_GC_CHUNK, 1):
                    with self.subTest(fake=fake, whole=whole, name=name, group=group):
                        self.reset()
                        (self.tools / fake).write_text(name)
                        last = self.other("f")
                        runtime = last / "runtimes" / ("e" * 64)
                        runtime.mkdir(parents=True)
                        self.assertLess(self.env.name, last.name)
                        with self.assertLogs("nest.scratch", logging.INFO) as logs:
                            records, outcomes, maintainer = self.passes(whole=whole, group=group)
                        self.assertIn(" kept_otherfs=1 ", logs.output[-1])
                        self.assertEqual(
                            records,
                            [("succeeded", {"environments": whole, "runtimes": not whole})],
                        )
                        self.assertNotIn("failed", outcomes)
                        self.assertEqual(maintainer._gc_cursor, last.name)
                        self.assertFalse(runtime.exists())
                        self.assertEqual((self.tools / "count").read_text(), "1\n")
                        self.assertTrue(all((r / "ours").exists() for r in self.stale))

    def test_a_mounted_environment_without_runtimes_is_kept(self):
        for fake in ("foreign", "silent"):
            with self.subTest(fake):
                self.reset()
                shutil.rmtree(self.env / "runtimes")
                (self.tools / fake).write_text(self.env.name)
                result = self.collect()
                self.assertEqual((result.removed, result.kept), ([], {self.env.name: "otherfs"}))
                self.assertTrue((self.env / "ours").exists())

    def test_a_mounted_runtime_is_not_moved_and_the_next_one_is(self):
        first, second = self.stale
        for fake in ("foreign", "silent"):
            with self.subTest(fake):
                self.reset()
                (self.tools / fake).write_text(first.name)
                result = self.collect(whole=False)
                self.assertEqual(result.runtimes, [(self.env.name, second.name)])
                self.assertTrue((first / "ours").exists())
                self.assertEqual((self.tools / "count").read_text(), "1\n")

    def test_what_is_deleted_stays_on_its_file_system(self):
        """This looks at the options only; `MountTests` has a real mount."""
        self.tool("rm", f'echo "$@" >> {self.tools}/deleted', f'exec {shutil.which("rm")} "$@"')
        self.collect()
        self.emptied()
        left = self.trash / "left"
        left.mkdir()
        old(left, days=2)
        self.collect()
        self.emptied()
        lines = (self.tools / "deleted").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertTrue(line.startswith("-rf --one-file-system -- .gc-trash/"), line)
        self.assertIn(" .gc-trash/left", lines[1])

    def test_only_a_whole_line_says_that_something_is_stranded(self):
        a, b = "a" * 64, "b" * 64
        for text, stranded in (
            (f"nest-gc stranded {a}\n", [(a, None)]),
            (f"nest-gc stranded {a} {b}\n", [(a, b)]),
            (f"nest-gc stranded {a} {b}", []),
            (f"nest-gc stranded {a} {b[:9]}\n", []),
        ):
            with self.subTest(text):
                error = InfrastructureError("gone")
                error.partial_output = f"nest-gc removed {b}\n{text}".encode()
                part = self.gc_backend.arrived(error)
                self.assertEqual((part.removed, part.stranded), ([b], stranded))


class MountTests(_Shell):
    """
    A real file system mounted in an environment that is removed.

    It is mounted in a user and mount namespace of the test's own shell: nothing outside
    sees it, and it is gone when that shell ends.
    """

    # $1: GC's command, $2: the runtime, $3: the trash, $4: where the outcome goes.
    SCRIPT = """
        set -e
        mount -t tmpfs tmpfs "$2"
        mkdir "$2/shared"; echo canary > "$2/shared/file"
        mounted=$(stat -c %d "$2")
        for pass in 1 2; do
            sh -c "$1" > "$4/answer.$pass"
            i=0; until [ -e "$4/deleted" ]; do
                [ $i -lt 1000 ]; i=$((i + 1)); sleep 0.01
            done
            command rm "$4/deleted"
            find "$3" -mindepth 1 ! -type d > "$4/files.$pass"
            find "$3" -path '*/shared/file' -exec cat {} + > "$4/canary.$pass"
            find "$3" -mindepth 1 -maxdepth 1 -exec touch -d '2 days ago' {} +
        done
        [ "$(stat -c %d "$3"/*/*/runtimes/*)" = "$mounted" ]
    """

    def test_what_is_mounted_in_a_removed_environment_is_not_deleted(self):
        tools = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tools, True)
        (tools / "probe").mkdir()
        inside = ["unshare", "-Urm"]
        try:
            probe = subprocess.run(
                [*inside, "mount", "-t", "tmpfs", "tmpfs", str(tools / "probe")],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except FileNotFoundError:
            self.skipTest("no real mount: this machine has no unshare")
        if probe.returncode:
            self.skipTest(f"no real mount in a namespace here: {probe.stderr.strip()[:200]}")
        # Says when the deletion in the background has ended.
        (tools / "nohup").write_text(f'#!/bin/sh\n"$@"\n: > {tools}/deleted\n')
        (tools / "nohup").chmod(0o755)
        backend = self.make_backend()
        envs = self.workdir / "environments"
        first, second = (envs / (c * 64) for c in "ab")
        for env in (first, second):
            (env / "runtimes" / ("e" * 64)).mkdir(parents=True)
            (env / "ours").touch()
            (env / ENVIRONMENT_USE_MARK).touch()
            old(env / ENVIRONMENT_USE_MARK)
        names = [first.name, second.name]
        with mock.patch.object(backend, "_ssh_bounded", return_value=b"nest-gc done\n") as run:
            backend.collect_environments(expired=names, idle=names, days=30)
        trash = envs / ".gc-trash"
        done = subprocess.run(
            [
                *(*inside, "sh", "-c", self.SCRIPT, "sh", run.call_args.args[0]),
                *map(str, (first / "runtimes" / ("e" * 64), trash, tools)),
            ],
            env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        answers = [(tools / f"answer.{n}").read_text().splitlines() for n in (1, 2)]
        for name in names:
            self.assertIn(f"nest-gc removed {name}", answers[0])
            self.assertIn(f"nest-gc absent {name}", answers[1])
        self.assertEqual([answer[-1] for answer in answers], ["nest-gc done"] * 2)
        for n in (1, 2):
            # Only the mount's file is left, here and after the leftover's own turn.
            [file] = (tools / f"files.{n}").read_text().splitlines()
            self.assertTrue(file.endswith("/shared/file"), file)
            self.assertEqual((tools / f"canary.{n}").read_text(), "canary\n")


class EnvironmentFilesTests(_Shell):
    """An environment's own files, read back for its check."""

    def setUp(self):
        self.backend = self.make_backend()
        self.env_id = environment_id(PYPROJECT, LOCK)
        self.directory = self.workdir / "environments" / self.env_id
        self.directory.mkdir(parents=True)
        (self.directory / "pyproject.toml").write_bytes(PYPROJECT)
        (self.directory / "uv.lock").write_bytes(LOCK)

    def read(self):
        return self.backend.environment_files(self.env_id)

    def test_the_files_come_back_byte_for_byte(self):
        self.assertEqual(self.read(), (PYPROJECT, LOCK))
        files = b"a\n\n\r\n\0nest-files 1 2\n", bytes(range(256)) * 9
        other = self.directory.with_name(environment_id(*files))
        other.mkdir()
        for name, data in zip(("pyproject.toml", "uv.lock"), files, strict=True):
            (other / name).write_bytes(data)
        self.assertEqual(self.backend.environment_files(other.name), files)
        self.assertEqual({p.name for p in other.iterdir()}, {"pyproject.toml", "uv.lock"})

    def test_files_of_another_environment_are_none(self):
        for name in ("pyproject.toml", "uv.lock"):
            with self.subTest(name=name):
                kept = (self.directory / name).read_bytes()
                (self.directory / name).write_bytes(kept + b" ")
                self.assertIsNone(self.read())
                (self.directory / name).write_bytes(kept)
        self.assertIsNotNone(self.read())

    def test_what_is_no_plain_file_is_never_opened(self):
        lock = self.directory / "uv.lock"
        near = "n" * len(LOCK)  # So that the link is as large as the file.
        for change in (
            lambda: None,
            lambda: lock.mkdir(),
            lambda: os.mkfifo(lock),
            lambda: lock.symlink_to("/dev/zero"),
            lambda: lock.symlink_to(self.root / "same"),
            lambda: lock.symlink_to(near),
        ):
            (self.root / "same").write_bytes(LOCK)
            (self.directory / near).write_bytes(LOCK)
            shutil.rmtree(lock) if lock.is_dir() else lock.unlink()
            change()
            self.assertIsNone(self.read())
            lock.write_bytes(b"") if not os.path.lexists(lock) else None

    def command(self) -> str:
        with mock.patch.object(self.backend, "_ssh_bounded", return_value=b"") as run:
            self.read()
        return run.call_args.args[0]

    def test_an_answer_that_is_cut_is_none(self):
        real = self.backend._ssh_bounded
        for cut in (1, len(LOCK), len(LOCK) + len(PYPROJECT)):
            with self.subTest(cut):
                answer = real(self.command(), 10**6)[:-cut]
                with mock.patch.object(self.backend, "_ssh_bounded", return_value=answer):
                    self.assertIsNone(self.read())

    def test_a_directory_that_is_a_link_or_gone_is_none(self):
        moved = self.directory.rename(self.root / "elsewhere")
        self.assertIsNone(self.read())
        self.directory.symlink_to(moved)
        self.assertIsNone(self.read())

    def test_a_file_over_its_limit_is_none(self):
        with mock.patch.object(slurm, "MAX_ENVIRONMENT_FILES", (len(PYPROJECT), len(LOCK))):
            self.assertIsNotNone(self.read())
        for limits in ((len(PYPROJECT) - 1, len(LOCK)), (len(PYPROJECT), len(LOCK) - 1)):
            with mock.patch.object(slurm, "MAX_ENVIRONMENT_FILES", limits):
                self.assertIsNone(self.read())

    def test_an_invalid_id_runs_nothing(self):
        self.backend._ssh_bounded = mock.Mock()
        for bad in ("../x", "E" * 64, "e" * 63):
            with self.assertRaises(ValueError):
                self.backend.environment_files(bad)
        self.backend._ssh_bounded.assert_not_called()


class BoundedAnswerTests(unittest.TestCase):
    def test_an_answer_over_its_limit_carries_what_arrived(self):
        transport = object.__new__(SlurmTransport)
        transport.check = lambda command, input=None: b"first\nsecond\nthird\n"
        with self.assertRaises(ResultTooLargeError) as caught:
            transport.run_bounded("a command", 12)
        self.assertEqual(caught.exception.partial_output, b"first\nsecond\n")

    def test_a_command_that_fails_carries_what_it_printed(self):
        class Local(_OpenSSHTransport):
            target, timeout = "local", 10.0

            def __init__(self):
                pass

            def ssh_argv(self):
                return ["sh", "-c"]

        with self.assertRaises(RemoteCommandError) as caught:
            Local().run_bounded("echo first; exit 1; echo second", 100)
        self.assertEqual(caught.exception.partial_output, b"first\n")


class DiskUsageTests(_Shell):
    def test_the_fullest_work_file_system_is_reported(self):
        backend = self.make_backend()
        used = backend.disk_usage()
        self.assertTrue(0 <= used <= 100)

    def test_levels(self):
        thresholds = DiskThresholds(85, 95)
        self.assertEqual(
            [disk_level(v, thresholds) for v in (None, 10, 85, 94, 95, 100)],
            ["unknown", "ok", "high", "high", "critical", "critical"],
        )
        with self.assertRaises(ValueError):
            DiskThresholds(96, 95)


class _FakeIndex:
    def __init__(self, jobs=(), idle=(), expired=()):
        self.jobs = list(jobs)
        self.recorded: list[tuple] = []
        self.disk: list[tuple] = []
        self.idle, self.expired = set(idle), set(expired)

    def due_inputs(self, platform_id, *, limit, after_archive, exclude=()):
        return [j for j in self.jobs if j.attempt_id not in set(exclude)][:limit]

    def record_input(self, attempt_id, platform_id, outcome, detail=None):
        self.recorded.append((attempt_id, outcome, detail))
        return True

    def collectable_environments(self, platform_id, found, *, days):
        return self.idle & set(found), self.expired & set(found)

    def record_disk(self, platform_id, level, used):
        self.disk.append((level, used))


class MaintainerTests(unittest.TestCase):
    """The loop's decisions and signals, without a database or login node."""

    def maintainer(self, index, backend, **kw):
        return ScratchMaintainer(index, backend, uuid.uuid4(), interval=60, batch=10, **kw)

    def signals(self):
        return self.assertLogs("nest.signal", logging.INFO)

    def test_each_answer_is_recorded_and_signalled_and_a_failed_try_stays_due(self):
        jobs = [InputJob(i, EXECUTION, i, None) for i in (1, 2, 3, 4)]
        answers = iter(["deleted", "missing", "mismatch link", InfrastructureError("unreachable")])

        def delete_input(execution_id, attempt, job_id=None):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        index = _FakeIndex(jobs)
        backend = mock.Mock(delete_input=delete_input)
        with self.signals() as logs:
            self.assertEqual(self.maintainer(index, backend).delete_due_inputs(), 4)
        self.assertEqual(
            index.recorded, [(1, "deleted", None), (2, "missing", None), (3, "refused", "link")]
        )
        self.assertEqual(
            [r.getMessage() for r in logs.records],
            [
                "signal input_delete outcome=deleted",
                "signal input_delete outcome=missing",
                "signal input_delete outcome=refused",
                "signal input_delete outcome=retry",
            ],
        )

    def test_a_failing_deletion_backs_off_and_does_not_block_the_others(self):
        jobs = [InputJob(i, EXECUTION, i, None) for i in (1, 2)]
        tried: list[int] = []

        def delete_input(execution_id, attempt, job_id=None):
            tried.append(attempt)
            if attempt == 1:
                raise InfrastructureError("read-only")
            return "deleted"

        index = _FakeIndex(jobs)
        maintainer = self.maintainer(index, mock.Mock(delete_input=delete_input))
        maintainer.batch = 1
        maintainer.delete_due_inputs()  # Attempt 1 fails...
        maintainer.delete_due_inputs()  # ...and waits, so attempt 2 gets its turn.
        self.assertEqual(tried, [1, 2])
        self.assertEqual(index.recorded, [(2, "deleted", None)])
        # Once its wait is over it is tried again.
        attempts, _ = maintainer._input_failures[1]
        maintainer._input_failures[1] = (attempts, 0.0)
        maintainer.delete_due_inputs()
        self.assertEqual(tried, [1, 2, 1])
        self.assertEqual(maintainer._input_failures[1][0], 2)

    def test_more_idle_environments_than_one_pass_are_all_reached(self):
        ids = sorted(f"{i:064x}" for i in range(ENV_GC_PER_PASS + 500))
        backend = mock.Mock()
        backend.environment_ids.return_value = ids
        seen: list[str] = []

        def collect(*, expired, idle, days):
            self.assertLessEqual(len(idle), MAX_GC_CHUNK)
            self.assertLessEqual(set(expired), set(idle))
            seen.extend(idle)
            return SimpleNamespace(removed=[], runtimes=[], kept={}, image_unreadable=False)

        backend.collect_environments.side_effect = collect
        maintainer = self.maintainer(_FakeIndex(idle=ids, expired=ids), backend, env_gc_days=30)
        maintainer.collect_environments()
        self.assertEqual(len(seen), ENV_GC_PER_PASS)
        maintainer.collect_environments()
        self.assertEqual(set(seen), set(ids))

    def test_nothing_runs_unless_enabled(self):
        backend = mock.Mock()
        self.maintainer(_FakeIndex([InputJob(1, EXECUTION, 1, None)]), backend).run_once()
        self.assertEqual(backend.mock_calls, [])

    def test_environment_gc_asks_the_login_node_only_about_idle_environments(self):
        a, b, c = ("a" * 64, "b" * 64, "c" * 64)
        backend = mock.Mock()
        backend.environment_ids.return_value = [a, b, c]
        backend.collect_environments.return_value = SimpleNamespace(
            removed=[a], runtimes=[(b, "f" * 64)], kept={}, image_unreadable=False
        )
        index = _FakeIndex(idle={a, b}, expired={a})
        audit = mock.Mock()
        with self.signals() as logs:
            removed = self.maintainer(index, backend, env_gc_days=30, audit=audit)
            self.assertEqual(removed.collect_environments(), 2)
        backend.collect_environments.assert_called_once_with(expired=[a], idle=[a, b], days=30)
        self.assertEqual(
            [r.getMessage() for r in logs.records],
            ["signal env_gc outcome=removed", "signal env_gc outcome=runtime_removed"],
        )
        audit.record.assert_called_once()
        self.assertEqual(
            audit.record.call_args.kwargs["details"], {"environments": 1, "runtimes": 1}
        )

    def test_unknown_or_busy_environments_never_reach_the_login_node(self):
        backend = mock.Mock()
        backend.environment_ids.return_value = ["a" * 64]
        self.assertEqual(
            self.maintainer(_FakeIndex(), backend, env_gc_days=30).collect_environments(), 0
        )
        backend.collect_environments.assert_not_called()

    def test_a_failed_gc_pass_is_signalled_and_runs_at_most_daily(self):
        backend = mock.Mock()
        backend.environment_ids.side_effect = InfrastructureError("unreachable")
        maintainer = self.maintainer(_FakeIndex(), backend, env_gc_days=30)
        with self.signals() as logs:
            maintainer.run_once()
            maintainer.run_once()
        self.assertEqual([r.getMessage() for r in logs.records], ["signal env_gc outcome=failed"])
        self.assertEqual(backend.environment_ids.call_count, 1)

    def test_the_chunks_removed_before_one_fails_are_still_recorded(self):
        ids = sorted(f"{i:064x}" for i in range(2 * MAX_GC_CHUNK))
        backend = mock.Mock()
        backend.environment_ids.return_value = ids
        backend.collect_environments.side_effect = [
            SimpleNamespace(
                removed=ids[:MAX_GC_CHUNK], runtimes=[], kept={}, image_unreadable=False
            ),
            InfrastructureError("busy"),
        ]
        backend.arrived.return_value = EnvironmentCollection()
        index = _FakeIndex(idle=ids, expired=ids)
        audit = mock.Mock()
        maintainer = self.maintainer(index, backend, env_gc_days=30, audit=audit)
        with self.signals() as logs:
            maintainer.run_once()
        # The first chunk's removals are audited and signalled, and the failure
        # is still reported.
        audit.record.assert_called_once_with(
            "environment.collected",
            "succeeded",
            resource_type="platform",
            resource_id=mock.ANY,
            details={"environments": MAX_GC_CHUNK, "runtimes": 0},
        )
        self.assertEqual(
            [r.getMessage() for r in logs.records].count("signal env_gc outcome=removed"),
            MAX_GC_CHUNK,
        )
        self.assertEqual([r.getMessage() for r in logs.records][-1], "signal env_gc outcome=failed")
        # The next pass goes on with the chunk that failed.
        self.assertEqual(maintainer._gc_cursor, ids[MAX_GC_CHUNK - 1])

        # Every chunk is recorded once: two chunks that both remove make two
        # audit records, each with its own count.
        backend.collect_environments.side_effect = lambda expired, idle, days: SimpleNamespace(
            removed=list(idle), runtimes=[], kept={}, image_unreadable=False
        )
        audit.reset_mock()
        with self.signals() as logs:
            removed = self.maintainer(index, backend, env_gc_days=30, audit=audit)
            self.assertEqual(removed.collect_environments(), 2 * MAX_GC_CHUNK)
        self.assertEqual(audit.record.call_count, 2)
        self.assertEqual(
            [r.getMessage() for r in logs.records].count("signal env_gc outcome=removed"),
            2 * MAX_GC_CHUNK,
        )

    def groups(self, ids, change):
        """A maintainer of three groups; `change(index, n)` runs after the n-th command."""
        backend = mock.Mock()
        backend.environment_ids.return_value = ids
        index = _FakeIndex(idle=ids, expired=ids)
        asked: list[tuple[list[str], list[str]]] = []

        def collect(*, expired, idle, days):
            asked.append((expired, idle))
            change(index, len(asked))
            return EnvironmentCollection(removed=list(expired), done=True)

        backend.collect_environments.side_effect = collect
        audit = mock.Mock()
        return self.maintainer(index, backend, env_gc_days=30, audit=audit), asked, audit

    def test_the_database_is_read_again_right_before_each_group(self):
        ids = sorted(f"{i:064x}" for i in range(3 * MAX_GC_CHUNK))
        first, second, third = (ids[i : i + MAX_GC_CHUNK] for i in range(0, len(ids), MAX_GC_CHUNK))

        def change(index, n):
            if n == 1:
                index.idle.discard(second[0])  # A run asked for it.
                index.expired -= {second[0], second[1]}  # One for this ended just now.

        maintainer, asked, _ = self.groups(ids, change)
        with self.assertLogs("nest.scratch", logging.INFO) as logs:
            self.assertEqual(maintainer.collect_environments(), len(ids) - 2)
        self.assertEqual(asked, [(first, first), (second[2:], second[1:]), (third, third)])
        self.assertIn(
            f"found={len(ids)} idle={len(ids)} considered={len(ids)} expired={len(ids) - 2} "
            f"removed={len(ids) - 2} ",
            logs.output[-1],
        )

    def test_a_group_that_is_all_in_use_by_now_is_passed_over(self):
        ids = sorted(f"{i:064x}" for i in range(4 * MAX_GC_CHUNK))
        used = {*ids[MAX_GC_CHUNK : 2 * MAX_GC_CHUNK], *ids[-MAX_GC_CHUNK:]}
        maintainer, asked, _ = self.groups(ids, lambda index, n: index.idle.difference_update(used))
        self.assertEqual(maintainer.collect_environments(), 2 * MAX_GC_CHUNK)
        self.assertEqual([idle[0] for _, idle in asked], [ids[0], ids[2 * MAX_GC_CHUNK]])
        self.assertEqual(maintainer._gc_cursor, ids[-1])

    def test_the_cursor_passes_the_ones_a_group_left_out(self):
        ids = sorted(f"{i:064x}" for i in range(MAX_GC_CHUNK))
        used = set(ids[-2:])
        maintainer, asked, _ = self.groups(ids, lambda index, n: None)
        collectable = maintainer.index.collectable_environments
        answers = iter([collectable(None, ids, days=30), (set(ids) - used, set(ids) - used)])
        maintainer.index.collectable_environments = lambda *a, **k: next(answers)
        self.assertEqual(maintainer.collect_environments(), MAX_GC_CHUNK - 2)
        self.assertEqual(asked[0][1][-1], ids[-3])
        self.assertEqual(maintainer._gc_cursor, ids[-1])

    def test_a_database_that_is_away_in_the_middle_ends_the_pass(self):
        ids = sorted(f"{i:064x}" for i in range(3 * MAX_GC_CHUNK))

        def change(index, n):
            index.collectable_environments = mock.Mock(side_effect=DatabaseError("down"))

        maintainer, asked, audit = self.groups(ids, change)
        with self.signals() as logs:
            maintainer.run_once()
        self.assertEqual(asked, [(ids[:MAX_GC_CHUNK], ids[:MAX_GC_CHUNK])])
        self.assertEqual(
            audit.record.call_args.kwargs["details"], {"environments": MAX_GC_CHUNK, "runtimes": 0}
        )
        audit.record.assert_called_once()
        self.assertEqual(logs.records[-1].getMessage(), "signal env_gc outcome=failed")
        self.assertEqual(maintainer._gc_cursor, ids[MAX_GC_CHUNK - 1])

    def reviewed(self, ids, *answers):
        """A maintainer whose reviewer gives these answers, one for each group."""
        maintainer, asked, _ = self.groups(ids, lambda index, n: None)
        reviewer = mock.Mock()
        reviewer.rebuildable.side_effect = answers
        maintainer.reviewer = reviewer
        return maintainer, asked, reviewer

    def test_only_what_could_be_built_again_reaches_the_login_node(self):
        good, bad, unknown, recent = (c * 64 for c in "abcd")
        when = datetime(2026, 1, 1, tzinfo=UTC)
        unchecked = {(unknown, "x86_64"): when, (recent, "x86_64"): None}
        answer = Rebuildable({good, recent}, {bad}, unchecked)
        maintainer, asked, reviewer = self.reviewed([good, bad, unknown, recent], answer)
        cast(Any, maintainer.index).expired = {good, bad, unknown}
        with self.assertLogs("nest.scratch", logging.INFO) as logs:
            self.assertEqual(maintainer.collect_environments(), 1)
        # Neither whole nor its old runtimes.
        self.assertEqual(asked, [([good], [good, recent])])
        self.assertIn("refused=1 unknown=1 to_check=2", logs.output[-1])
        self.assertIn(" expired=1 ", logs.output[-2])
        reviewer.review.assert_called_once_with(unchecked)

    def test_the_unknown_ones_of_every_group_are_checked(self):
        ids = sorted(f"{i:064x}" for i in range(2 * MAX_GC_CHUNK))
        first, last = ({(env, "x86_64"): None} for env in (ids[0], ids[-1]))
        answers = (Rebuildable(unchecked=dict(first)), Rebuildable(unchecked=dict(last)))
        maintainer, _, reviewer = self.reviewed(ids, *answers)
        self.assertEqual(maintainer.collect_environments(), 0)
        reviewer.review.assert_called_once_with({**first, **last})

    def test_an_environment_in_use_by_now_is_not_checked(self):
        kept, used = "a" * 64, "b" * 64
        answer = Rebuildable(unchecked={(kept, "x86_64"): None, (used, "x86_64"): None})
        maintainer, asked, reviewer = self.reviewed([kept, used], answer)
        index = cast(Any, maintainer.index)

        def rebuildable(ids):
            index.idle.discard(used)
            return answer

        reviewer.rebuildable.side_effect = rebuildable
        with self.assertLogs("nest.scratch", logging.INFO) as logs:
            self.assertEqual(maintainer.collect_environments(), 0)
        self.assertEqual(asked, [])
        self.assertIn("refused=0 unknown=1 to_check=1", logs.output[-1])
        reviewer.review.assert_called_once_with({(kept, "x86_64"): None})

    def test_without_an_answer_from_uv_nothing_more_is_removed(self):
        ids = sorted(f"{i:064x}" for i in range(3 * MAX_GC_CHUNK))
        first = ids[:MAX_GC_CHUNK]
        maintainer, asked, _ = self.reviewed(ids, Rebuildable(set(first)), None)
        with self.assertLogs("nest.scratch", logging.WARNING):
            self.assertEqual(maintainer.collect_environments(), MAX_GC_CHUNK)
        self.assertEqual(asked, [(first, first)])
        self.assertEqual(maintainer._gc_cursor, first[-1])

    def test_disk_levels_are_recorded_and_signalled(self):
        backend = mock.Mock()
        index = _FakeIndex()
        maintainer = self.maintainer(index, backend, disk=DiskThresholds(85, 95))
        with self.signals() as logs:
            for answer in (50, 90, 99, InfrastructureError("unreachable")):
                backend.disk_usage.side_effect = [answer]
                maintainer.check_disk()
        self.assertEqual(
            index.disk, [("ok", 50), ("high", 90), ("critical", 99), ("unknown", None)]
        )
        self.assertEqual(
            [r.getMessage() for r in logs.records],
            [f"signal disk level={v}" for v in ("ok", "high", "critical", "unknown")],
        )

    def test_one_failing_task_does_not_stop_the_others(self):
        backend = mock.Mock()
        backend.disk_usage.return_value = 10
        index = _FakeIndex()
        index.due_inputs = mock.Mock(side_effect=DatabaseError("down"))
        maintainer = self.maintainer(
            index, backend, delete_inputs=True, disk=DiskThresholds(85, 95)
        )
        maintainer.run_once()
        self.assertEqual(index.disk, [("ok", 10)])


class SettingsTests(unittest.TestCase):
    BASE: ClassVar[dict[str, str]] = {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "login.example.org",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_PARTITION": "dev",
        "NEST_SLURM_WORKDIR": "/work/nest",
        "NEST_SLURM_SSH_USER": "nestop",
        "NEST_SLURM_ALLOWED_HOSTS": "login.example.org",
        "NEST_ALLOW_PLAINTEXT": "true",
    }

    def test_everything_is_off_by_default(self):
        config = load_controller_config(self.BASE)
        self.assertFalse(config.input_delete_at_terminal)
        self.assertIsNone(config.env_gc_days)
        self.assertFalse(config.disk_check)

    def test_each_task_needs_the_registry(self):
        for name, value in (
            ("NEST_INPUT_DELETE_AT_TERMINAL", "true"),
            ("NEST_ENV_GC_DAYS", "30"),
            ("NEST_DISK_CHECK", "true"),
        ):
            with self.subTest(name=name), self.assertRaises(ConfigError) as caught:
                load_controller_config(
                    {**self.BASE, name: value, "NEST_MAINTENANCE_ALLOW_UNSAFE": "1"}
                )
            self.assertIn("NEST_EXECUTION_REGISTRY=required", str(caught.exception))

    def test_deletion_and_gc_are_refused_without_the_unsafe_override(self):
        registry = {
            **self.BASE,
            "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
        }
        for name, value in (("NEST_INPUT_DELETE_AT_TERMINAL", "true"), ("NEST_ENV_GC_DAYS", "30")):
            with self.subTest(name=name):
                enabled = {**registry, name: value}
                for override in (
                    {},
                    {"NEST_MAINTENANCE_ALLOW_UNSAFE": "false"},
                    # The archive's and the sweep's overrides do not cover it.
                    {"NEST_ARCHIVE_ALLOW_UNSAFE": "1", "NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE": "1"},
                ):
                    with self.assertRaises(ConfigError) as caught:
                        load_controller_config({**enabled, **override})
                    self.assertIn("NEST_MAINTENANCE_ALLOW_UNSAFE=1", str(caught.exception))
                config = load_controller_config(
                    {**enabled, "NEST_MAINTENANCE_ALLOW_UNSAFE": "true"}
                )
                self.assertTrue(config.input_delete_at_terminal or config.env_gc_days == 30)
        # The disk check deletes nothing and needs no override.
        self.assertTrue(load_controller_config({**registry, "NEST_DISK_CHECK": "true"}).disk_check)

    def test_invalid_values_are_refused(self):
        for extra in (
            {"NEST_ENV_GC_DAYS": "0"},
            {"NEST_ENV_GC_DAYS": "x"},
            {"NEST_DISK_HIGH_PERCENT": "96", "NEST_DISK_CRITICAL_PERCENT": "95"},
            {"NEST_DISK_CRITICAL_PERCENT": "101"},
            {"NEST_SCRATCH_INTERVAL": "0"},
        ):
            with self.subTest(extra=extra), self.assertRaises(ConfigError):
                load_controller_config({**self.BASE, **extra})


class ScratchDatabaseTests(_LogBase):
    """Against PostgreSQL and the fake login node, through real submissions."""

    def setUp(self):
        super().setUp()
        self.index = ScratchIndex(self.db)
        # As with NEST_ENV_GC_DAYS set: cache hits renew the use mark.
        for backend in {id(b): b for b in (self.backend, self.admission.backend)}.values():
            backend.config = dataclasses.replace(backend.config, environment_marks=True)

    def maintainer(self, **kw) -> ScratchMaintainer:
        return ScratchMaintainer(
            self.index,
            self.admission.backend,
            self.admission.platform_id,
            interval=60,
            batch=50,
            audit=AuditLog(self.db),
            **kw,
        )

    def attempt_dir(self, execution_id, attempt=1) -> Path:
        return Path(self.backend.attempt_dir(execution_id, attempt))

    def deletions(self):
        return self.sql("SELECT * FROM attempt_input_deletions ORDER BY attempt_id")

    def submit_env(self, pyproject=PYPROJECT) -> str:
        request = execution_pb2.ExecuteRequest(payload=payload())
        request.environment.CopyFrom(
            execution_pb2.EnvironmentFiles(pyproject_toml=pyproject, uv_lock=LOCK)
        )
        status = self.stub.SubmitExecution(
            request, timeout=30, metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex)
        )
        return status.execution_id

    def age_executions(self, days=31) -> None:
        self.sql("UPDATE executions SET updated_at = now() - make_interval(days => %s)", days)

    # input.pkl ---------------------------------------------------------------

    def test_a_final_attempts_input_is_deleted_once_and_nothing_else(self):
        execution_id, _ = self.finished()
        self.collect()  # Slurm accounting settles the job: it cannot be requeued.
        directory = self.attempt_dir(execution_id)
        self.assertTrue((directory / "input.pkl").exists())
        others = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
        others.pop("input.pkl")
        result = self.result(execution_id)
        with self.assertLogs("nest.signal", logging.INFO) as logs:
            self.assertEqual(self.maintainer(delete_inputs=True).delete_due_inputs(), 1)
        self.assertIn("signal input_delete outcome=deleted", [r.getMessage() for r in logs.records])
        self.assertFalse((directory / "input.pkl").exists())
        self.assertEqual(
            {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}, others
        )
        # The result is unaffected.
        self.assertEqual(self.result(execution_id).result, result.result)
        [row] = self.deletions()
        self.assertEqual((row["outcome"], row["detail"]), ("deleted", None))
        # Recorded once: never due again.
        self.assertEqual(self.maintainer(delete_inputs=True).delete_due_inputs(), 0)

    def test_nothing_is_deleted_until_accounting_rules_out_a_requeue(self):
        execution_id, _ = self.finished()
        path = self.attempt_dir(execution_id) / "input.pkl"
        maintainer = self.maintainer(delete_inputs=True)
        self.assertEqual(maintainer.delete_due_inputs(), 0)  # Accounting pending.
        self.collect()
        for state in ("REQUEUED", "PENDING", "PREEMPTED", "NODE_FAIL", "UNKNOWN", "SOMETHING_NEW"):
            self.sql("UPDATE execution_attempt_accounting SET slurm_state = %s", state)
            self.assertEqual(maintainer.delete_due_inputs(), 0, state)
            self.assertTrue(path.exists())
        self.sql(
            "UPDATE execution_attempt_accounting SET status = 'unavailable', "
            "slurm_state = NULL, raw_record = NULL"
        )
        self.assertEqual(maintainer.delete_due_inputs(), 0)
        self.assertTrue(path.exists())
        self.assertEqual(self.deletions(), [])

    def test_a_live_attempts_input_is_never_touched(self):
        execution_id, _ = self.held_job("RUNNING")
        directory = self.attempt_dir(execution_id)
        self.assertTrue((directory / "input.pkl").exists())
        self.assertEqual(self.maintainer(delete_inputs=True).delete_due_inputs(), 0)
        self.assertTrue((directory / "input.pkl").exists())
        self.assertEqual(self.deletions(), [])

    def test_with_the_archive_on_it_waits_for_the_attempts_archive(self):
        execution_id, _ = self.finished()
        self.collect()  # Slurm accounting settles the job: it cannot be requeued.
        directory = self.attempt_dir(execution_id)
        maintainer = self.maintainer(delete_inputs=True, after_archive=True)
        self.assertEqual(maintainer.delete_due_inputs(), 0)
        self.assertTrue((directory / "input.pkl").exists())
        [attempt] = self.sql("SELECT id, platform_id FROM execution_attempts")
        self.sql(
            "INSERT INTO run_archive_jobs (attempt_id, platform_id) VALUES (%s, %s)",
            attempt["id"],
            attempt["platform_id"],
        )
        self.assertEqual(maintainer.delete_due_inputs(), 0)  # Still pending.
        self.sql("UPDATE run_archive_jobs SET status = 'archived', archived_at = now()")
        self.assertEqual(maintainer.delete_due_inputs(), 1)
        self.assertFalse((directory / "input.pkl").exists())

    def test_a_refusal_is_recorded_and_never_tried_again(self):
        execution_id, _ = self.finished()
        self.collect()  # Slurm accounting settles the job: it cannot be requeued.
        path = self.attempt_dir(execution_id) / "input.pkl"
        path.unlink()
        path.mkdir()
        self.assertEqual(self.maintainer(delete_inputs=True).delete_due_inputs(), 1)
        [row] = self.deletions()
        self.assertEqual((row["outcome"], row["detail"]), ("refused", "not-a-file"))
        self.assertTrue(path.is_dir())
        self.assertEqual(self.maintainer(delete_inputs=True).delete_due_inputs(), 0)

    def test_a_record_is_refused_for_an_attempt_that_is_not_final(self):
        self.held_job("RUNNING")
        [attempt] = self.sql("SELECT id, platform_id FROM execution_attempts")
        self.assertFalse(self.index.record_input(attempt["id"], attempt["platform_id"], "deleted"))
        self.assertEqual(self.deletions(), [])

    # Environment GC ------------------------------------------------------------

    def test_environments_are_classified_by_their_use(self):
        done = self.submit_env()
        self.idle()
        self.get(done)
        env_id = environment_id(PYPROJECT, LOCK)
        unknown = "e" * 64
        platform = self.admission.platform_id
        idle, expired = self.index.collectable_environments(platform, [env_id, unknown], days=30)
        self.assertEqual((idle, expired), ({env_id}, set()))
        self.age_executions()
        idle, expired = self.index.collectable_environments(platform, [env_id, unknown], days=30)
        self.assertEqual((idle, expired), ({env_id}, {env_id}))
        # A live execution asking for it makes it neither.
        self.hpc.hold_jobs("RUNNING")
        live = self.submit_env()
        self.idle()
        self.get(live)
        self.age_executions()
        self.assertEqual(
            self.index.collectable_environments(platform, [env_id], days=30), (set(), set())
        )
        self.assertTrue(self.index.environment_live(env_id))

    def test_gc_removes_an_expired_environment_and_keeps_a_live_ones(self):
        done = self.submit_env()
        self.idle()
        self.get(done)
        expired_dir = self.hpc.base / "environments" / environment_id(PYPROJECT, LOCK)
        self.assertTrue(expired_dir.is_dir())
        # Built once, then asked for again by an execution that stays running.
        other = PYPROJECT + b"# other\n"
        built = self.submit_env(other)
        self.idle()
        self.get(built)
        self.hpc.hold_jobs("RUNNING")
        live = self.submit_env(other)
        self.idle()
        self.get(live)
        live_dir = self.hpc.base / "environments" / environment_id(other, LOCK)
        self.assertTrue(live_dir.is_dir())
        self.age_executions()
        for directory in (expired_dir, live_dir):
            old(directory / ENVIRONMENT_USE_MARK)
        unknown_dir = self.hpc.base / "environments" / ("e" * 64)
        unknown_dir.mkdir()
        (unknown_dir / ENVIRONMENT_USE_MARK).touch()
        old(unknown_dir / ENVIRONMENT_USE_MARK)
        with self.assertLogs("nest.signal", logging.INFO) as logs:
            self.assertEqual(self.maintainer(env_gc_days=30).collect_environments(), 1)
        self.assertIn("signal env_gc outcome=removed", [r.getMessage() for r in logs.records])
        self.assertFalse(expired_dir.exists())
        self.assertTrue(live_dir.is_dir())
        self.assertTrue(unknown_dir.is_dir())
        [audit] = self.sql(
            "SELECT outcome, details FROM security_audit_events "
            "WHERE event = 'environment.collected'"
        )
        self.assertEqual(audit["outcome"], "succeeded")
        self.assertEqual(audit["details"]["environments"], 1)

    # Disk --------------------------------------------------------------------

    def test_a_disk_check_is_recorded_for_the_storage_summary(self):
        self.maintainer(disk=DiskThresholds(85, 95)).check_disk()
        summary = self.index.summary(self.admission.platform_id)
        assert summary.disk is not None
        self.assertIn(summary.disk.level, ("ok", "high", "critical"))
        self.assertEqual(summary.input_deletion, {"deleted": 0, "missing": 0, "refused": 0})


if __name__ == "__main__":
    unittest.main()
