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
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar, cast
from unittest import mock

from test_detached import payload
from test_execution_logs import _LogBase

from nest.audit import AuditLog
from nest.backends.slurm import (
    ENVIRONMENT_USE_MARK,
    MAX_GC_CHUNK,
    SlurmBackend,
    environment_id,
)
from nest.config import ConfigError, load_controller_config
from nest.db.connection import DatabaseError
from nest.db.scratch import InputJob, ScratchIndex
from nest.errors import InfrastructureError
from nest.gpu_types import ARCHITECTURES
from nest.proto import execution_pb2
from nest.scratch import ENV_GC_PER_PASS, DiskThresholds, ScratchMaintainer, disk_level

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
        shell would provide it: the tests use it to make the work root disappear
        after it was resolved. `timeout` fails a command that runs longer.
        """
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workdir = self.root / "nest"
        (self.workdir / "jobs").mkdir(parents=True)
        (self.workdir / "images").mkdir()
        self.image = self.workdir / "images" / "uv-python314.sif"
        self.image.write_bytes(b"image")
        # Ahead on `PATH`: the tests put stand-ins for commands here.
        self.shims = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.shims, True)
        backend = object.__new__(SlurmBackend)
        backend.config = SimpleNamespace(  # ty: ignore[invalid-assignment]
            worker_workdir=str(self.workdir),
            work_root=str(self.workdir / "jobs"),
            ssh_timeout=ssh_timeout,
            environment_marks=True,
        )
        run_env = {**os.environ, **(env or {})}
        run_env["PATH"] = f"{self.shims}:{run_env['PATH']}"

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
                raise InfrastructureError(f"remote command failed: {done.stderr!r}")
            return done.stdout

        backend._ssh = run
        backend._ssh_bounded = lambda command, limit: run(command)[:limit]
        backend._require_session = lambda operation, job_id=None: None
        return backend

    def shim(self, name: str, body: str) -> None:
        """Puts `body`'s shell ahead of the real `name` on the login node's `PATH`."""
        real = shutil.which(name)
        (self.shims / name).write_text(f"#!/bin/sh\nREAL={real}\n{body}\n")
        (self.shims / name).chmod(0o755)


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

    def private(self) -> list[Path]:
        """What a try left in the attempt's directory: none of it is the run's."""
        return self.private_of(self.attempt)

    @staticmethod
    def private_of(directory: Path) -> list[Path]:
        return [p for p in directory.iterdir() if p.name.startswith(".nest-input.")]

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
        self.assertEqual(self.private(), [])

    def test_only_this_name_of_a_hard_linked_file_is_removed(self):
        other = self.root / "other-name"
        os.link(self.attempt / "input.pkl", other)
        self.assertEqual(self.backend.delete_input(EXECUTION, 1), "deleted")
        self.assertEqual(other.read_bytes(), b"input.pkl")

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_a_regular_file_that_cannot_be_read_or_written_is_still_deleted(self):
        (self.attempt / "input.pkl").chmod(0)
        self.assertEqual(self.backend.delete_input(EXECUTION, 1), "deleted")
        self.assertEqual(self.private(), [])

    @unittest.skipIf(os.geteuid() == 0, "root writes anywhere")
    def test_an_attempt_directory_that_cannot_be_written_is_an_error(self):
        self.attempt.chmod(0o500)
        self.addCleanup(self.attempt.chmod, 0o755)
        with self.assertRaises(InfrastructureError):
            self.backend.delete_input(EXECUTION, 1)
        self.attempt.chmod(0o755)
        self.assertEqual((self.attempt / "input.pkl").read_bytes(), b"input.pkl")
        self.assertEqual(self.private(), [])

    def test_the_file_removed_is_the_one_checked_not_a_name_swapped_in_after(self):
        # Between the check and the removal, something else takes the name in the
        # attempt's directory. What was checked is removed; the new name is not.
        target = self.root / "elsewhere"
        target.write_bytes(b"keep")
        self.shim(
            "rm", f'[ "$1" = -f ] && ln -sf {shlex.quote(str(target))} input.pkl; exec "$REAL" "$@"'
        )
        self.assertEqual(self.backend.delete_input(EXECUTION, 1), "deleted")
        self.assertEqual((self.attempt / "input.pkl").readlink(), target)
        self.assertEqual(target.read_bytes(), b"keep")

    def test_a_try_cut_short_after_the_move_is_finished_by_the_next(self):
        # The login node stops answering after the name was moved: nothing says
        # `missing` while the file is still there.
        self.shim("rm", 'kill -9 "$PPID"; exit 1')
        with self.assertRaises(InfrastructureError):
            self.backend.delete_input(EXECUTION, 1)
        [left] = self.private()
        self.assertEqual((left / "input.pkl").read_bytes(), b"input.pkl")
        (self.shims / "rm").unlink()
        self.assertEqual(self.backend.delete_input(EXECUTION, 1), "deleted")
        self.assertEqual(self.private(), [])

    def test_a_leftover_whose_name_is_taken_again_is_an_error_that_removes_nothing(self):
        self.shim("rm", 'kill -9 "$PPID"; exit 1')
        with self.assertRaises(InfrastructureError):
            self.backend.delete_input(EXECUTION, 1)
        [left] = self.private()
        (self.shims / "rm").unlink()
        fresh = self.attempt / "input.pkl"
        fresh.write_bytes(b"a rerun's input")
        with self.assertRaises(InfrastructureError):
            self.backend.delete_input(EXECUTION, 1)
        self.assertEqual(fresh.read_bytes(), b"a rerun's input")
        self.assertEqual((left / "input.pkl").read_bytes(), b"input.pkl")

    def test_a_name_taken_while_a_directory_was_moved_back_is_an_error(self):
        held = self.attempt / "input.pkl"
        held.write_bytes(b"")
        held.unlink()
        held.mkdir()
        state = self.root / "state"
        # After the directory was moved out, another one takes its place.
        self.shim(
            "mv",
            '"$REAL" "$@"; rc=$?; '
            f"if [ ! -e {state} ]; then : > {state}; mkdir input.pkl; fi; "
            "exit $rc",
        )
        with self.assertRaises(InfrastructureError):
            self.backend.delete_input(EXECUTION, 1)
        self.assertTrue(held.is_dir())
        [left] = self.private()
        self.assertTrue((left / "input.pkl").is_dir())

    def test_an_empty_directory_left_behind_is_removed_by_the_next_try(self):
        (self.attempt / ".nest-input.zZ01234567").mkdir()
        self.assertEqual(self.backend.delete_input(EXECUTION, 1), "deleted")
        self.assertEqual(self.private(), [])

    def test_a_directory_of_the_runs_own_that_shares_the_prefix_is_not_touched(self):
        # Only a directory of the exact shape the tries leave (ten characters
        # after `.nest-input.`) is put back or removed. A directory of the run's
        # own whose name is shorter, longer or a word is never touched, and
        # keeps its files, even one called `input.pkl`, though `input.pkl`
        # itself is absent.
        (self.attempt / "input.pkl").unlink()
        for name in (".nest-input.cache", ".nest-input.z12345678", ".nest-input.z12345678901"):
            with self.subTest(name=name):
                own = self.attempt / name
                own.mkdir()
                (own / "input.pkl").write_bytes(b"the run's own")
                self.assertEqual(self.backend.delete_input(EXECUTION, 1), "missing")
                self.assertEqual((own / "input.pkl").read_bytes(), b"the run's own")
                self.assertFalse((self.attempt / "input.pkl").exists())
                shutil.rmtree(own)

    def test_a_directory_of_the_tries_shape_that_holds_more_than_the_name_is_an_error(self):
        left = self.attempt / ".nest-input.zZ01234567"
        (left / "notes").mkdir(parents=True)
        (left / "input.pkl").write_bytes(b"not known to be ours")
        with self.assertRaises(InfrastructureError):
            self.backend.delete_input(EXECUTION, 1)
        self.assertEqual((left / "input.pkl").read_bytes(), b"not known to be ours")
        self.assertTrue((left / "notes").is_dir())
        self.assertEqual(self.private(), [left])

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

    def test_a_directory_moved_out_between_the_path_check_and_the_move_removes_nothing(self):
        # The working directory follows the attempt's directory when it is moved
        # out of the work directory, so relative names still work there. The
        # physical path is checked again at the move, and then by the removal.
        others = self.others()
        moved, fresh = self.root / "moved", self.root / "replacement"
        fresh.mkdir()
        (fresh / "input.pkl").write_bytes(b"another run's input")
        move = shlex.quote(cast(str, shutil.which("mv")))
        here = shlex.quote(str(self.attempt))
        self.shim(
            "mktemp",
            f'[ "$1" = -d ] && {move} {here} {shlex.quote(str(moved))} '
            f'&& {move} {shlex.quote(str(fresh))} {here}; exec "$REAL" "$@"',
        )
        with self.assertRaises(InfrastructureError):
            self.backend.delete_input(EXECUTION, 1)
        self.assertEqual((moved / "input.pkl").read_bytes(), b"input.pkl")
        self.assertEqual({p.name for p in moved.iterdir()}, others | {"input.pkl"})
        self.assertEqual((self.attempt / "input.pkl").read_bytes(), b"another run's input")
        self.assertEqual([p.name for p in self.attempt.iterdir()], ["input.pkl"])

    def test_a_directory_moved_out_between_the_move_and_the_removal_removes_nothing(self):
        # `mv` is the move into the private directory. Right after it, before
        # the removal, the attempt's directory is moved out of the work
        # directory: the removal is not made.
        others, moved = self.others(), self.root / "moved"
        here, there = shlex.quote(str(self.attempt)), shlex.quote(str(moved))
        self.shim("mv", f'"$REAL" "$@"; rc=$?; "$REAL" {here} {there} 2>/dev/null; exit $rc')
        with self.assertRaises(InfrastructureError):
            self.backend.delete_input(EXECUTION, 1)
        [left] = self.private_of(moved)
        self.assertEqual((left / "input.pkl").read_bytes(), b"input.pkl")
        self.assertFalse((moved / "input.pkl").exists())
        self.assertEqual({p.name for p in moved.iterdir()}, others | {left.name})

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

    def test_an_environments_directory_reached_through_a_link_is_refused(self):
        # The working directory must be the configured environments directory
        # itself: one reached through a link at that name is refused, and
        # nothing in it is listed or touched.
        real = self.root / "real-environments"
        shutil.move(str(self.envs), str(real))
        self.envs.symlink_to(real)
        env = self.environment("a")
        sentinel = real / "sentinel"
        sentinel.write_bytes(b"keep")
        with self.assertRaises(InfrastructureError):
            self.backend.environment_ids()
        with self.assertRaises(InfrastructureError):
            self.collect(expired=[env], idle=[env])
        self.assertTrue(env.is_dir())
        self.assertEqual(sentinel.read_bytes(), b"keep")
        self.assertEqual(sorted(p.name for p in real.iterdir()), [env.name, "sentinel"])

    def test_a_trash_replaced_by_a_link_before_the_temporary_directory_writes_nothing_outside(
        self,
    ):
        # `mkdir` makes the trash under the lock. Right after it, before the
        # temporary directory is made there, the trash is replaced by a link
        # to a directory outside.
        env = self.environment("a")
        outside, aside = self.root / "outside", self.root / "aside"
        outside.mkdir()
        sentinel = outside / "sentinel"
        sentinel.write_bytes(b"keep")
        trash, link = ".gc-trash", shlex.quote(str(outside))
        move = shlex.quote(cast(str, shutil.which("mv")))
        self.shim(
            "mkdir",
            f'"$REAL" "$@"; rc=$?; [ -d {trash} ] && [ ! -L {trash} ] '
            f"&& {move} {trash} {shlex.quote(str(aside))} && ln -s {link} {trash}; exit $rc",
        )
        with self.assertRaises(InfrastructureError):
            self.collect(expired=[env], idle=[env])
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ["sentinel"])
        self.assertEqual(sentinel.read_bytes(), b"keep")
        self.assertEqual(list(aside.iterdir()), [])
        self.assertTrue(env.is_dir())

    def test_a_trash_replaced_by_a_link_before_the_deletion_deletes_nothing_outside(self):
        # The deletion runs on after the command has answered, from inside the
        # trash directory it entered by name and checked. A link put at the
        # trash's name meanwhile is not followed.
        env = self.environment("a")
        outside, aside, done = self.root / "outside", self.root / "aside", self.root / "done"
        outside.mkdir()
        sentinel = outside / "sentinel"
        sentinel.write_bytes(b"keep")
        trash = ".gc-trash"
        move = shlex.quote(cast(str, shutil.which("mv")))
        self.shim(
            "nohup",
            f"[ -d {trash} ] && [ ! -L {trash} ] "
            f"&& {move} {trash} {shlex.quote(str(aside))} && ln -s {shlex.quote(str(outside))} {trash}; "
            f'"$REAL" "$@"; : > {shlex.quote(str(done))}',
        )
        self.assertEqual(self.collect(expired=[env], idle=[env]).removed, [env.name])
        deadline = time.monotonic() + 10
        while not done.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(done.exists(), "the deletion never ended")
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ["sentinel"])
        self.assertEqual(sentinel.read_bytes(), b"keep")
        [held] = aside.iterdir()
        self.assertEqual([p.name for p in held.iterdir()], [env.name])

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
