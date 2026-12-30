"""End-to-end regressions for the existing execution runtime.

These tests drive the public SDK (`nest.remote`) through a real Controller
process over gRPC. Slurm tests use `FakeHpc`, so the Controller's SSH commands,
`sbatch` submission, `scripts/worker.sbatch`, the Apptainer invocation, the uv
environment build, and the worker all run unchanged without a cluster.
"""

import hashlib
import json
import os
import re
import select
import subprocess
import sys
from contextlib import ExitStack
from importlib import metadata
from pathlib import Path
from typing import cast

import grpc
import pytest
from fake_hpc import FakeHpc, build_worker_bundle, nest_git_lock
from test_controller import controller_at_free_port

import nest
from nest.controller import MAX_STATUS_DETAILS_BYTES, _encoded_size
from nest.errors import (
    ERROR_KIND_METADATA,
    ExecutionTimeoutError,
    JobBlockedError,
    NestTimeoutError,
    QueueTimeoutError,
    RemoteCommandError,
    RemoteExecutionError,
    RpcTimeoutError,
    SlurmJobError,
    SSHError,
    SSHTimeoutError,
    SubmissionUnknownError,
)
from nest.proto import execution_pb2
from nest.worker import NEST_DISTRIBUTIONS

WORKER_SCRIPT = "project/scripts/worker.sbatch"
BUILD_SCRIPT = "project/scripts/environment-smoke.sbatch"


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path)


@pytest.fixture
def project(tmp_path):
    directory = tmp_path / "project"
    directory.mkdir()
    (directory / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\n')
    (directory / "uv.lock").write_text("version = 1\n")
    return directory


@pytest.fixture
def local_controller(monkeypatch):
    with controller_at_free_port() as (_, stub, address):
        monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
        yield stub


@pytest.fixture
def slurm_controller(monkeypatch, hpc):
    with controller_at_free_port(**hpc.controller_settings()) as (_, stub, address):
        monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
        yield stub


@pytest.fixture
def start_slurm_controller(monkeypatch, hpc):
    """Starts a FakeHpc Controller with extra settings, such as short timeouts."""
    launcher = Path(__file__).with_name("hung_command_controller.py")
    with ExitStack() as stack:

        def start(*, timeout_from_hung_command=False, **settings):
            entrypoint = [sys.executable, str(launcher)] if timeout_from_hung_command else None
            _, stub, address = stack.enter_context(
                controller_at_free_port(
                    entrypoint=entrypoint, **{**hpc.controller_settings(), **settings}
                )
            )
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
            return stub

        yield start


FAST_POLLING = {"NEST_POLL_INTERVAL": "0.1"}


def _metadata(error: grpc.Call) -> dict:
    return dict(error.trailing_metadata() or ())


def _worker_jobs(hpc):
    return [
        call for call in hpc.calls("sbatch") if call["script"].endswith("scripts/worker.sbatch")
    ]


def _build_jobs(hpc):
    return [
        call
        for call in hpc.calls("sbatch")
        if call["script"].endswith("scripts/environment-smoke.sbatch")
    ]


def _assert_meaningful_traceback(error: RemoteExecutionError, *frames: str):
    assert error.remote_traceback.startswith("Traceback (most recent call last)")
    for frame in frames:
        assert f"in {frame}" in error.remote_traceback
    assert error.remote_traceback.rstrip().endswith(
        f"{error.remote_type.rsplit('.', 1)[-1]}: {error.remote_message}"
    )
    # The local exception message carries the remote traceback for display.
    assert "Remote traceback:" in str(error)
    assert error.remote_traceback in str(error)


# Local execution


def test_local_remote_call_returns_result(local_controller):
    @nest.remote(cpu=2)
    def add(a, b, *, scale=1):
        return (a + b) * scale

    assert add.remote(2, 3, scale=10) == 50
    assert add.local(2, 3) == add(2, 3) == 5


def test_local_remote_call_runs_in_a_separate_process(local_controller):
    import os

    @nest.remote()
    def pid():
        import os

        return os.getpid()

    assert pid.remote() != os.getpid()


def test_local_remote_exception_has_meaningful_traceback(local_controller):
    @nest.remote()
    def outer():
        return inner(0)

    def inner(value):
        return 1 / value

    with pytest.raises(RemoteExecutionError) as caught:
        outer.remote()
    assert caught.value.remote_type == "builtins.ZeroDivisionError"
    assert caught.value.remote_message == "division by zero"
    _assert_meaningful_traceback(caught.value, "outer", "inner")


def test_local_executor_accepts_and_ignores_project_environment(local_controller, project):
    @nest.remote(project=project)
    def answer():
        return 42

    assert answer.remote() == 42


# Slurm execution


def test_slurm_job_executes_and_returns_result(slurm_controller, hpc):
    @nest.remote(gpu=1)
    def compute(values):
        import socket

        return {"total": sum(values), "host": socket.gethostname()}

    result = compute.remote([1, 2, 3])
    assert result["total"] == 6

    [job] = _worker_jobs(hpc)
    execution_id, environment_id, workdir, request_id, log_level, gpu, attempt = job["args"][:7]
    # This Controller records only the legacy jobs table: one directory per execution.
    assert attempt == ""
    # A single-process GPU call leaves the distributed mode empty and runs the
    # interconnect preflight (warn, 60 seconds); the twelfth pins the job to the
    # staged worker bundle, which ran it.
    assert job["args"][7:] == ["", "warn", "60", "default", hpc.bundle_id]
    assert job["script"] == f"{hpc.base}/releases/{hpc.bundle_id}/scripts/worker.sbatch"
    assert f"Worker bundle: [{hpc.bundle_id}]" in hpc.job_output(job["job_id"])
    job_dir = hpc.base / "jobs" / execution_id
    assert (job_dir / "input.pkl").is_file()
    assert (job_dir / "output.pkl").stat().st_size > 0
    assert environment_id == ""
    assert workdir == str(hpc.base)
    assert log_level == "INFO"
    assert gpu == "1"
    assert "Worker finished successfully" in hpc.job_output(job["job_id"])
    assert f"request_id={request_id}" in hpc.job_output(job["job_id"])
    assert _build_jobs(hpc) == []


def test_slurm_remote_exception_has_meaningful_traceback(slurm_controller, hpc):
    @nest.remote()
    def train():
        return load_batch("missing.parquet")

    def load_batch(path):
        raise FileNotFoundError(f"No such dataset: {path}")

    with pytest.raises(RemoteExecutionError) as caught:
        train.remote()
    assert caught.value.remote_type == "builtins.FileNotFoundError"
    assert caught.value.remote_message == "No such dataset: missing.parquet"
    _assert_meaningful_traceback(caught.value, "train", "load_batch")
    # A user error is a successful job that returns an error record.
    assert "Worker finished successfully" in hpc.job_output(_worker_jobs(hpc)[0]["job_id"])


def test_slurm_job_failure_surfaces_as_internal_rpc_error(slurm_controller, hpc):
    @nest.remote()
    def crash():
        import os

        os._exit(3)

    with pytest.raises(grpc.RpcError) as caught:
        crash.remote()
    error = caught.value
    job_id = _worker_jobs(hpc)[0]["job_id"]
    # Still a grpc.RpcError with the original status and details.
    assert isinstance(error, SlurmJobError)
    assert error.code() == grpc.StatusCode.INTERNAL
    assert error.details() == f"Slurm job {job_id} failed: FAILED"
    assert error.job_id == job_id


def test_slurm_unreachable_host_surfaces_ssh_error(start_slurm_controller, hpc):
    start_slurm_controller(NEST_SLURM_HOST="unknown-hpc")

    @nest.remote()
    def noop():
        return None

    with pytest.raises(SSHError) as caught:
        noop.remote()
    error = caught.value
    assert not isinstance(error, TimeoutError)
    assert error.code() == grpc.StatusCode.UNAVAILABLE
    assert "could not connect to the Platform's login node. Nothing was sub" in error.details()
    assert "unknown-hpc" not in error.details()
    assert _worker_jobs(hpc) == []


# uv dependency environments


def test_slurm_environment_runs_in_user_venv_with_traceback(slurm_controller, hpc, project):
    @nest.remote(project=project)
    def where():
        import os
        import sys

        return sys.prefix, os.environ.get("VIRTUAL_ENV")

    @nest.remote(project=project)
    def fail():
        class DatasetError(Exception):
            pass

        raise DatasetError("bad shard 7")

    prefix, virtual_env = where.remote()
    [build] = _build_jobs(hpc)
    environment_id = build["args"][0]
    assert re.fullmatch(r"[0-9a-f]{64}", environment_id)
    runtime = hpc.base / "environments" / environment_id / "runtimes"
    assert Path(prefix).parent.parent == runtime
    assert virtual_env == prefix
    assert _worker_jobs(hpc)[0]["args"][1] == environment_id

    with pytest.raises(RemoteExecutionError) as caught:
        fail.remote()
    assert caught.value.remote_type.endswith("DatasetError")
    assert caught.value.remote_message == "bad shard 7"
    _assert_meaningful_traceback(caught.value, "fail")


def test_a_cached_image_digest_never_changes_the_runtime_id(slurm_controller, hpc, project):
    cache = hpc.base / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    stat = hpc.image.stat()
    stamp = f"{stat.st_size}:{int(stat.st_mtime)}:{stat.st_ino}"
    cached = "f" * 64
    (cache / "image-sha256").write_text(f"{stamp}\n{cached}\n")
    real = hashlib.sha256(hpc.image.read_bytes()).hexdigest()
    arch = subprocess.check_output(["uname", "-m"], text=True).strip()
    expected = hashlib.sha256(f"{real}:{arch}".encode()).hexdigest()
    assert cached != real

    @nest.remote(project=project, gpu=1)
    def ping():
        return "pong"

    assert ping.remote() == "pong"
    [runtime] = _runtimes(hpc)
    assert runtime.name == expected
    [job] = _worker_jobs(hpc)
    output = hpc.job_output(job["job_id"])
    assert f"Runtime ID: [{expected}]" in output
    assert cached not in output
    [report_path] = hpc.base.glob(f"jobs/{job['args'][0]}/**/interconnect.json")
    assert json.loads(report_path.read_text())["image_sha256"] == real


def test_every_script_starts_containers_through_container_exec():
    # A raw `apptainer exec` (or `singularity exec`) would skip --home and could mount
    # the submitting account's host HOME, so only the container_exec helper may start a
    # container. The program and its leading options are chosen in CONTAINER_RUN
    # assignments (#485), which only container_exec runs.
    scripts = sorted((Path(__file__).resolve().parents[1] / "scripts").glob("*.sbatch"))
    assert scripts
    launch = re.compile(r"""(\b(apptainer|singularity)|"\$[A-Za-z_{}]+")\s+exec\b""")
    for script in scripts:
        lines = script.read_text().splitlines()
        code = [
            (n, line.strip()) for n, line in enumerate(lines) if not line.lstrip().startswith("#")
        ]
        raw = [
            n for n, line in code if launch.search(line) and not line.startswith("CONTAINER_RUN=(")
        ]
        assert not raw, f"{script.name}:{raw[0] + 1} starts a container outside container_exec"
        runs = [n for n, line in code if '"${CONTAINER_RUN[@]}"' in line]
        for n in runs:
            # container_exec may first declare and choose CONTAINER_RUN.
            body = [line.strip() for line in lines[n - 3 : n]]
            assert "container_exec() {" in body, (
                f"{script.name}:{n + 1} runs CONTAINER_RUN outside container_exec"
            )
        assert len(runs) <= 1, f"{script.name} defines container_exec more than once"
        if any("exec" in line for _, line in code if "CONTAINER_RUN=(" in line):
            assert runs, f"{script.name} chooses a container program but never runs it"


def test_containers_never_mount_the_host_home(slurm_controller, hpc, project):
    @nest.remote(project=project)
    def home():
        import os

        return os.environ["HOME"], os.environ["UV_CACHE_DIR"], os.environ["XDG_CACHE_HOME"]

    assert home.remote() == (
        str(hpc.base / "home"),
        str(hpc.base / "cache" / "uv"),
        str(hpc.base / "cache"),
    )
    # The scripts create the deployment's home and caches before any container starts.
    assert (hpc.base / "home").is_dir()
    assert (hpc.base / "cache" / "uv").is_dir()

    # Every container, of the build and of the worker, has the same home control and
    # caches; the fake Apptainer refuses one that would mount the host home.
    isolation = [
        "exec",
        "--cleanenv",
        "--home",
        str(hpc.base / "home"),
        "--pwd",
        "/workspace",
        "--env",
        "UV_CACHE_DIR=/workspace/cache/uv",
        "--env",
        "XDG_CACHE_HOME=/workspace/cache",
        "--bind",
        f"{hpc.base}:/workspace",
    ]
    calls = hpc.calls("apptainer")
    assert len(calls) >= 3
    for call in calls:
        assert call["argv"][: len(isolation)] == isolation
        assert call["home"] == str(hpc.base / "home")
    for call in hpc.calls("uv"):
        assert call["env"]["HOME"] in (
            str(hpc.base / "home"),
            *[str(runtime / ".build-home") for runtime in _runtimes(hpc)],
        )
        assert call["env"]["UV_CACHE_DIR"] == str(hpc.base / "cache" / "uv")

    # Apart from the isolation, run_worker runs the staged worker bundle's code.
    [build] = _build_jobs(hpc)
    [job] = _worker_jobs(hpc)
    [run] = [call for call in calls if "NEST_GPU_REQUESTED" in call["env"]]
    environment_id, runtime = build["args"][0], _runtimes(hpc)[0].name
    request_id, gpus = job["args"][3], job["args"][5]
    python = f"python{sys.version_info.major}.{sys.version_info.minor}"
    job_dir = f"/workspace/jobs/{job['args'][0]}"
    assert run["argv"][len(isolation) :] == [
        "--env",
        "CUDA_VISIBLE_DEVICES=",
        "--env",
        f"NEST_GPU_REQUESTED={gpus}",
        "--env",
        f"NEST_REQUEST_ID={request_id}",
        "--env",
        "NEST_LOG_LEVEL=INFO",
        "--env",
        f"PYTHONPATH=/workspace/releases/{hpc.bundle_id}/site",
        "--env",
        "PYTHONNOUSERSITE=1",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
        "--env",
        "PYTHONSAFEPATH=1",
        str(hpc.image),
        "sh",
        "-c",
        'cd /workspace && exec "$@"',
        "sh",
        python,
        "-m",
        "nest.worker",
        f"{job_dir}/input.pkl",
        f"{job_dir}/output.pkl",
        f"/workspace/environments/{environment_id}/runtimes/{runtime}/.venv/bin/python",
    ]


def test_runtime_built_with_the_host_home_is_checked_then_kept_or_rebuilt(
    slurm_controller, hpc, project
):
    @nest.remote(project=project)
    def ping():
        return "pong"

    def syncs():
        return [c for c in hpc.calls("uv") if c["argv"][0] == "sync"]

    assert ping.remote() == "pong"
    [runtime] = _runtimes(hpc)
    assert (runtime / ".ready").read_text() == "nest-runtime-home: workdir\n"

    # A runtime from before the deployment's own home has an empty .ready. The
    # Controller has it checked; its Python still runs, so it is kept and marked.
    (runtime / ".ready").write_text("")
    assert ping.remote() == "pong"
    assert len(_build_jobs(hpc)) == 2
    assert len(syncs()) == 1
    assert (runtime / ".ready").read_text() == "nest-runtime-home: workdir\n"

    # One whose Python links into the host home, which containers no longer see, is
    # rebuilt instead of failing every call.
    (runtime / ".ready").write_text("")
    python = runtime / ".venv" / "bin" / "python"
    python.unlink()
    python.symlink_to(hpc.base.parent / "host-home" / "python" / "bin" / "python3.12")
    assert ping.remote() == "pong"
    assert len(_build_jobs(hpc)) == 3
    assert len(syncs()) == 2
    assert python.resolve().exists()
    assert (runtime / ".ready").read_text() == "nest-runtime-home: workdir\n"

    # A marked runtime is a cache hit: no build job.
    assert ping.remote() == "pong"
    assert len(_build_jobs(hpc)) == 3


def test_environment_cache_miss_then_hit(slurm_controller, hpc, project):
    @nest.remote(project=project)
    def ping():
        return "pong"

    def uploads():
        return [c for c in hpc.calls("ssh") if ".tmp-" in c["argv"][-1]]

    # First call: files and runtime are both missing.
    assert ping.remote() == "pong"
    assert len(_build_jobs(hpc)) == 1
    assert len(uploads()) == 2
    syncs = [c for c in hpc.calls("uv") if c["argv"][0] == "sync"]
    assert len(syncs) == 1

    # Second call: both caches hit, so nothing is uploaded or rebuilt.
    assert ping.remote() == "pong"
    assert len(_build_jobs(hpc)) == 1
    assert len(uploads()) == 2
    assert len([c for c in hpc.calls("uv") if c["argv"][0] == "sync"]) == 1

    [first, second] = _worker_jobs(hpc)
    assert first["args"][1] == second["args"][1] == _build_jobs(hpc)[0]["args"][0]


def test_environment_changes_when_lock_changes(slurm_controller, hpc, project):
    @nest.remote(project=project)
    def ping():
        return "pong"

    assert ping.remote() == "pong"
    (project / "uv.lock").write_text("version = 1\n# updated\n")
    assert ping.remote() == "pong"

    first, second = (job["args"][0] for job in _build_jobs(hpc))
    assert first != second
    assert [job["args"][1] for job in _worker_jobs(hpc)] == [first, second]


def test_missing_runtime_is_rebuilt_from_cached_files(slurm_controller, hpc, project):
    @nest.remote(project=project)
    def ping():
        return "pong"

    assert ping.remote() == "pong"
    [ready] = (hpc.base / "environments").glob("*/runtimes/*/.ready")
    ready.unlink()
    uploads_before = len([c for c in hpc.calls("ssh") if ".tmp-" in c["argv"][-1]])

    assert ping.remote() == "pong"
    assert len(_build_jobs(hpc)) == 2
    assert len([c for c in hpc.calls("ssh") if ".tmp-" in c["argv"][-1]]) == uploads_before
    assert "Environment cache miss" in hpc.job_output(_build_jobs(hpc)[1]["job_id"])


def test_failed_environment_build_aborts_without_running_worker(slurm_controller, hpc, project):
    (hpc.bin / "uv").write_text("#!/bin/sh\necho 'resolution failed' >&2\nexit 1\n")

    @nest.remote(project=project)
    def ping():
        return "pong"

    with pytest.raises(grpc.RpcError) as caught:
        ping.remote()
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.INTERNAL
    # The caller also gets the end of the build log, which the service user owns (#234).
    message, _, tail = error.details().partition("\nLast lines of the environment build log:\n")
    assert re.fullmatch(r"Environment build \d+ failed: FAILED", message)
    assert "resolution failed" in tail
    assert "uv sync failed with exit status 1." in tail
    assert str(hpc.base) not in tail
    assert _worker_jobs(hpc) == []


# Git-based dependencies in the HPC runtime image

GIT_LOCK = """\
version = 1
requires-python = ">=3.14"

[[package]]
name = "six"
version = "1.17.0"
source = { git = "https://github.com/benjaminp/six?rev=ebd9b3af#ebd9b3af90247b8858d415a05e96e9ee61e48d07" }
"""


def _runtimes(hpc):
    return sorted((hpc.base / "environments").glob("*/runtimes/*"))


@pytest.mark.parametrize("link_mode", [None, "hardlink"])
def test_environment_build_link_mode(start_slurm_controller, hpc, project, link_mode):
    start_slurm_controller(**({} if link_mode is None else {"NEST_SLURM_ENV_LINK_MODE": link_mode}))

    @nest.remote(project=project)
    def ping():
        return "pong"

    assert ping.remote() == "pong"
    [sync] = [c for c in hpc.calls("uv") if c["argv"][0] == "sync"]
    assert sync["env"]["UV_LINK_MODE"] == (link_mode or "copy")
    [runtime] = _runtimes(hpc)
    cached = hpc.base / "cache" / "uv" / "fake_package.py"
    installed = runtime / ".venv" / "lib" / "fake_package.py"
    # A file shared with the cache loses write permission, so it cannot be edited in
    # place; a copy stays as uv left it.
    shared = link_mode == "hardlink"
    assert installed.samefile(cached) is shared
    assert bool(installed.stat().st_mode & 0o222) is not shared
    output = hpc.job_output(_build_jobs(hpc)[0]["job_id"])
    [size] = [line for line in output.splitlines() if line.startswith("Environment size: ")]
    hardlinked = float(size.split(", ")[1].split()[0])
    assert (hardlinked > 0) is shared

    # Clearing the cache leaves the environment complete, and the rerun reuses it.
    cached.unlink()
    assert installed.read_text().startswith("VALUE = 1\n")
    assert ping.remote() == "pong"
    assert len(_build_jobs(hpc)) == 1


def test_switching_to_copy_unshares_a_built_environment_in_place(
    start_slurm_controller, hpc, project
):
    def ping():
        return "pong"

    start_slurm_controller(NEST_SLURM_ENV_LINK_MODE="hardlink")
    assert nest.remote(project=project)(ping).remote() == "pong"
    [runtime] = _runtimes(hpc)
    cached = hpc.base / "cache" / "uv" / "fake_package.py"
    installed = runtime / ".venv" / "lib" / "fake_package.py"
    assert installed.samefile(cached)
    assert (runtime / ".ready").read_text().splitlines()[1] == "nest-venv-files: shared"

    # A running job holds the old file open across the switch.
    with installed.open() as held:
        start_slurm_controller(NEST_SLURM_ENV_LINK_MODE="copy")
        assert nest.remote(project=project)(ping).remote() == "pong"
        assert held.read().startswith("VALUE = 1\n")

    # Same environment and runtime, not reinstalled, now private and writable.
    assert _runtimes(hpc) == [runtime]
    assert len([c for c in hpc.calls("uv") if c["argv"][0] == "sync"]) == 1
    assert not installed.samefile(cached)
    assert installed.read_bytes() == cached.read_bytes()
    assert installed.stat().st_mode & 0o200
    assert not list(installed.parent.glob("*.nest-copy"))
    assert (runtime / ".ready").read_text() == "nest-runtime-home: workdir\n"

    # Converted once; the next call is a plain cache hit.
    assert nest.remote(project=project)(ping).remote() == "pong"
    assert len(_build_jobs(hpc)) == 2


def test_unsharing_never_overwrites_a_file_and_retries_after_a_failed_copy(
    start_slurm_controller, hpc, project, tmp_path
):
    def ping():
        return "pong"

    start_slurm_controller(NEST_SLURM_ENV_LINK_MODE="hardlink")
    assert nest.remote(project=project)(ping).remote() == "pong"
    [runtime] = _runtimes(hpc)
    cached = hpc.base / "cache" / "uv" / "fake_package.py"
    installed = runtime / ".venv" / "lib" / "fake_package.py"
    # Files a package may legitimately hold beside one being converted.
    outside = tmp_path / "outside"
    outside.write_text("outside")
    sibling = installed.with_name("fake_package.py.nest-copy")
    sibling.symlink_to(outside)

    cp = hpc.bin / "cp"
    cp.write_text("#!/bin/sh\necho 'cp: No space left on device' >&2\nexit 1\n")
    cp.chmod(0o755)
    start_slurm_controller(NEST_SLURM_ENV_LINK_MODE="copy")
    with pytest.raises(grpc.RpcError):
        nest.remote(project=project)(ping).remote()
    # The shared file is intact, still marked, and no temporary file is left.
    assert installed.samefile(cached)
    assert "nest-venv-files: shared" in (runtime / ".ready").read_text()
    assert not list(installed.parent.glob(".nest-unshare.*"))

    cp.unlink()
    # A cache clean leaves a read-only file with one link: it must become writable.
    lone = installed.with_name("lone.py")
    lone.write_text("lone")
    lone.chmod(0o444)
    assert nest.remote(project=project)(ping).remote() == "pong"
    assert not installed.samefile(cached)
    assert lone.stat().st_mode & 0o200
    assert sibling.is_symlink() and outside.read_text() == "outside"
    assert not list(installed.parent.glob(".nest-unshare.*"))


def _remove_git_from_image(hpc):
    (hpc.bin / "git").write_text("#!/bin/sh\necho 'git: not found' >&2\nexit 127\n")
    (hpc.bin / "git").chmod(0o755)


def test_environment_build_isolates_git_from_operator_credentials(slurm_controller, hpc, project):
    (project / "uv.lock").write_text(GIT_LOCK)

    @nest.remote(project=project)
    def ping():
        return "pong"

    assert ping.remote() == "pong"
    [sync] = [c for c in hpc.calls("uv") if c["argv"][0] == "sync"]
    env = sync["env"]
    [runtime] = _runtimes(hpc)
    # An empty per-build home hides ~/.netrc, ~/.gitconfig and stored credentials.
    assert env["HOME"] == str(runtime / ".build-home")
    assert not (runtime / ".build-home").exists()
    # uv keeps its cache in the deployment's own directory, not the host home.
    assert env["UV_CACHE_DIR"] == str(hpc.base / "cache" / "uv")
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert "SSH_AUTH_SOCK" not in env
    ssh = env["GIT_SSH_COMMAND"].split()
    for option in (
        "BatchMode=yes",
        "StrictHostKeyChecking=yes",
        "IdentityAgent=none",
        "PubkeyAuthentication=no",
        "GSSAPIAuthentication=no",
    ):
        assert option in ssh
    assert ssh[1:3] == ["-F", "/dev/null"]


def test_git_dependency_without_git_in_image_fails_with_diagnostic(slurm_controller, hpc, project):
    (project / "uv.lock").write_text(GIT_LOCK)
    _remove_git_from_image(hpc)

    @nest.remote(project=project)
    def ping():
        return "pong"

    with pytest.raises(grpc.RpcError) as caught:
        ping.remote()
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.INTERNAL
    message, _, tail = error.details().partition("\nLast lines of the environment build log:\n")
    assert re.fullmatch(r"Environment build \d+ failed: FAILED", message)
    assert "has no git executable" in tail
    assert f"{hpc.base}/images" not in tail and "<workdir>/images" in tail
    [build] = _build_jobs(hpc)
    output = hpc.job_output(build["job_id"])
    assert "uv.lock pins Git dependencies, but" in output
    assert "has no git executable" in output
    assert "hpc-runtime target" in output
    assert "the runtime was not marked ready" in output
    # The build stops before uv, and nothing is marked ready or executed.
    assert [c for c in hpc.calls("uv") if c["argv"][0] == "sync"] == []
    assert not list((hpc.base / "environments").glob("*/runtimes/*/.ready"))
    assert _worker_jobs(hpc) == []


@pytest.mark.parametrize("distribution", ["nest", "cerulean-nest"])
def test_git_pinned_nest_builds_without_git_in_image(slurm_controller, hpc, project, distribution):
    # `cerulean-nest`: the distribution's name after its PyPI rename (#370).
    (project / "uv.lock").write_text(nest_git_lock(distribution=distribution))
    _remove_git_from_image(hpc)

    @nest.remote(project=project)
    def where():
        import sys
        from importlib import metadata

        import nest

        found = {}
        for name in ("nest", "cerulean-nest"):
            try:
                found[name] = metadata.version(name)
            except metadata.PackageNotFoundError:
                pass
        return nest.__file__, sys.prefix, nest.__version__, found

    nest_file, prefix, dunder_version, metadata_versions = where.remote()
    [sync] = [c for c in hpc.calls("uv") if c["argv"][0] == "sync"]
    assert sync["argv"][-4:] == [
        "--no-install-package",
        "nest",
        "--no-install-package",
        "cerulean-nest",
    ]
    assert "Environment ready" in hpc.job_output(_build_jobs(hpc)[0]["job_id"])
    # The call ran in the project environment, importing the worker's own nest.
    [runtime] = _runtimes(hpc)
    assert Path(prefix) == runtime / ".venv"
    assert Path(nest_file).parent.parent.name == ".nest-bootstrap"
    bundled = hpc.base / "releases" / hpc.bundle_id / "site" / "nest"
    assert Path(nest_file).parent.resolve() == bundled.resolve()
    assert not list((runtime / ".venv").glob("lib/python*/site-packages/nest"))
    # #395: the supplied nest reports the bundle's version, not `0+unknown`, under
    # the distribution name the bundle's own metadata has, whichever it is.
    [bundled_metadata] = [
        info
        for name in NEST_DISTRIBUTIONS
        for info in bundled.parent.glob(f"{name.replace('-', '_')}-*.dist-info")
    ]
    bundled_name = metadata.PathDistribution(bundled_metadata).metadata["Name"]
    expected = metadata.PathDistribution(bundled_metadata).version
    assert expected != "0+unknown"
    assert metadata_versions == {bundled_name: expected}
    assert dunder_version == expected


def test_a_bundle_named_cerulean_nest_reports_its_version(start_slurm_controller, hpc, project):
    # #395 with #370: a bundle whose metadata names the PyPI distribution.
    hpc.bundle = build_worker_bundle(
        hpc.state.parent / "bundle-renamed", distribution="cerulean-nest"
    )
    start_slurm_controller()
    (project / "uv.lock").write_text(nest_git_lock(distribution="cerulean-nest"))

    @nest.remote(project=project)
    def versions():
        from importlib import metadata

        import nest

        return nest.__version__, metadata.version("cerulean-nest")

    dunder_version, metadata_version = versions.remote()
    site = hpc.base / "releases" / hpc.bundle_id / "site"
    [info] = site.glob("cerulean_nest-*.dist-info")
    expected = metadata.PathDistribution(info).version
    assert dunder_version == metadata_version == expected != "0+unknown"


@pytest.mark.parametrize("distribution", ["nest", "cerulean-nest"])
def test_an_environment_locked_for_an_older_nest_is_refused_before_the_call(
    slurm_controller, hpc, project, distribution
):
    # Review of #391: a lock made for a nest before `packaging` lacks it; the
    # worker's nest would fail to import mid-call. Under either distribution name.
    _remove_git_from_image(hpc)
    lock = nest_git_lock(without=("packaging",), distribution=distribution)
    (project / "uv.lock").write_text(lock)

    @nest.remote(project=project)
    def ping():
        return "pong"

    with pytest.raises(RemoteExecutionError) as caught:
        ping.remote()
    assert caught.value.remote_type == "nest.errors.SuppliedNestRequirementsError"
    message = caught.value.remote_message
    assert "packaging (not installed)" in message
    assert f"uv lock --upgrade-package {distribution}`" in message
    assert "the call did not run" in message
    assert "Environment ready" in hpc.job_output(_build_jobs(hpc)[0]["job_id"])


def test_an_environment_without_nest_in_its_lock_is_not_checked(slurm_controller, hpc, project):
    # Its code never imported nest before #375 either: nothing to refuse.
    (project / "uv.lock").write_text('version = 1\n\n[[package]]\nname = "six"\nversion = "0"\n')

    @nest.remote(project=project)
    def ping():
        return "pong"

    assert ping.remote() == "pong"


def test_another_git_dependency_beside_nest_still_needs_git(slurm_controller, hpc, project):
    (project / "uv.lock").write_text(nest_git_lock() + GIT_LOCK.split("\n", 2)[2])
    _remove_git_from_image(hpc)

    @nest.remote(project=project)
    def ping():
        return "pong"

    with pytest.raises(grpc.RpcError) as caught:
        ping.remote()
    assert "has no git executable" in cast(grpc.Call, caught.value).details()
    output = hpc.job_output(_build_jobs(hpc)[0]["job_id"])
    assert "uv.lock pins Git dependencies, but" in output
    # Names the package that needs Git, not the nest the worker supplies.
    assert "hint: Git dependencies: six." in output
    assert [c for c in hpc.calls("uv") if c["argv"][0] == "sync"] == []
    assert _worker_jobs(hpc) == []


def test_pypi_only_environment_does_not_need_git(slurm_controller, hpc, project):
    _remove_git_from_image(hpc)

    @nest.remote(project=project)
    def ping():
        return "pong"

    assert ping.remote() == "pong"
    assert "Environment ready" in hpc.job_output(_build_jobs(hpc)[0]["job_id"])


def test_failed_git_build_is_sanitized_and_not_ready(slurm_controller, hpc, project):
    (project / "uv.lock").write_text(GIT_LOCK)
    (hpc.bin / "uv").write_text(
        "#!/bin/sh\n"
        'mkdir -p "$UV_PROJECT_ENVIRONMENT/lib"\n'
        "echo \"fatal: unable to access 'https://nest:hunter2@git.example/six/'\" >&2\n"
        "echo 'token ghp_abcdefghijklmnop0123456789 rejected' >&2\n"
        "exit 1\n"
    )

    @nest.remote(project=project)
    def ping():
        return "pong"

    with pytest.raises(grpc.RpcError) as caught:
        ping.remote()
    details = cast(grpc.Call, caught.value).details()
    assert "hunter2" not in details and "abcdefghijklmnop" not in details
    assert "https://***@git.example/six/" in details
    output = hpc.job_output(_build_jobs(hpc)[0]["job_id"])
    assert "hunter2" not in output
    assert "abcdefghijklmnop" not in output
    assert "https://***@git.example/six/" in output
    assert "uv sync failed with exit status 1" in output
    assert "Compute nodes must reach each Git host" in output
    assert "private" in output
    # A partial environment is removed and never marked ready.
    [runtime] = _runtimes(hpc)
    assert not (runtime / ".ready").exists()
    assert not (runtime / ".venv").exists()
    assert not (runtime / ".build-home").exists()
    assert _worker_jobs(hpc) == []


def test_failed_pypi_build_has_no_git_hint(slurm_controller, hpc, project):
    (hpc.bin / "uv").write_text("#!/bin/sh\necho 'resolution failed' >&2\nexit 2\n")

    @nest.remote(project=project)
    def ping():
        return "pong"

    with pytest.raises(grpc.RpcError):
        ping.remote()
    output = hpc.job_output(_build_jobs(hpc)[0]["job_id"])
    assert "uv sync failed with exit status 2" in output
    assert "Git" not in output


def test_changed_image_invalidates_runtime_cache(slurm_controller, hpc, project):
    @nest.remote(project=project)
    def where():
        import sys

        return sys.prefix

    first = where.remote()
    hpc.image.write_bytes(b"rebuilt apptainer image with git")
    second = where.remote()

    # Same dependency files, new runtime: rebuilt beside the old one, not over it.
    builds = _build_jobs(hpc)
    assert len(builds) == 2
    assert builds[0]["args"][0] == builds[1]["args"][0]
    assert "Environment cache miss" in hpc.job_output(builds[1]["job_id"])
    old, new = Path(first).parent, Path(second).parent
    assert old != new and old.parent == new.parent
    assert (old / ".ready").exists() and (new / ".ready").exists()

    # The new image is then a cache hit.
    assert where.remote() == second
    assert len(_build_jobs(hpc)) == 2


# Controller-owned SSH backward compatibility


def test_controller_ssh_and_sbatch_commands_are_stable(slurm_controller, hpc, project):
    @nest.remote(gpu=1, project=project)
    def ping():
        return "pong"

    @nest.remote(cpu=0)
    def ping_cpu():
        return "pong"

    assert ping.remote() == "pong"
    assert ping_cpu.remote() == "pong"

    # Every cluster operation is one noninteractive SSH command to the configured host.
    ssh_calls = hpc.calls("ssh")
    assert ssh_calls
    for call in ssh_calls:
        assert call["argv"][:3] == ["-o", "BatchMode=yes", hpc.host]
        assert len(call["argv"]) == 4

    (build,) = _build_jobs(hpc)
    gpu_job, cpu_job = _worker_jobs(hpc)
    common = ["--parsable", "--account=test-account", "--partition=h200_256gpu"]
    # The SDK's default cpu=0 leaves the CPU count to the worker script.
    resources = ["--gpus-per-node=1"]
    # The build asks for the Platform's build CPUs and no GPU; its time limit is
    # its script's.
    assert build["flags"] == [*common, "--cpus-per-task=4"]
    assert gpu_job["flags"] == [*common, *resources, "--time=00:05:00"]
    # cpu=0 and gpu=0 leave both counts to the deployed worker script.
    assert cpu_job["flags"] == [*common, "--time=00:05:00"]
    for job in (build, gpu_job, cpu_job):
        assert job["cwd"] == str(hpc.base)

    # Positional contract with scripts/environment-smoke.sbatch and worker.sbatch.
    assert build["args"] == [build["args"][0], str(hpc.base), "copy", "apptainer", "full"]
    for job, environment_id, gpus, preflight in (
        (gpu_job, build["args"][0], "1", ["", "warn", "60", "default"]),
        (cpu_job, "", "0", ["", "", "", ""]),
    ):
        execution_id, env, workdir, request_id, log_level, gpu, attempt = job["args"][:7]
        # A GPU call passes the interconnect preflight arguments; a CPU-only call
        # leaves them empty, as before.
        assert job["args"][7:] == [*preflight, hpc.bundle_id]
        assert attempt == ""
        assert re.fullmatch(r"[0-9a-f]{32}", execution_id)
        assert re.fullmatch(r"[0-9a-f]{32}", request_id)
        assert (env, workdir, log_level, gpu) == (environment_id, str(hpc.base), "INFO", gpus)

    # The worker runs in the deployed image with a clean environment.
    for call in hpc.calls("apptainer"):
        assert call["image"] == str(hpc.image)
        assert call["clean"] is True
    # NVIDIA passthrough only for the explicit GPU request (leaving out the GPU
    # call's interconnect preflight probe, which runs in its own container launch).
    worker_runs = [
        c
        for c in hpc.calls("apptainer")
        if "NEST_GPU_REQUESTED" in c["env"]
        and not any("nest.interconnect" in arg for arg in c["argv"])
    ]
    gpu_run, cpu_run = worker_runs
    assert (gpu_run["nv"], gpu_run["env"]["NEST_GPU_REQUESTED"]) == (True, "1")
    assert (cpu_run["nv"], cpu_run["env"]["NEST_GPU_REQUESTED"]) == (False, "0")


def test_batch_job_rpcs_submit_query_and_cancel(slurm_controller, hpc, tmp_path):
    workdir = tmp_path / "batch"
    workdir.mkdir()
    (workdir / "hello.sbatch").write_text("#!/bin/bash\necho hello > hello.out\n")
    (workdir / "pending.sbatch").write_text("#!/bin/bash\nexit 0\n")
    stub = slurm_controller

    submitted = stub.SubmitJob(
        execution_pb2.SubmitJobRequest(
            workdir=str(workdir),
            script="hello.sbatch",
            gpu=1,
            account="other-account",
            partition="gpu",
            time="00:01:00",
        ),
        timeout=30,
    )
    assert (workdir / "hello.out").read_text() == "hello\n"
    assert hpc.calls("sbatch")[-1]["flags"] == [
        "--parsable",
        "--account=other-account",
        "--partition=gpu",
        "--gpus-per-node=1",
        "--time=00:01:00",
    ]
    status = stub.GetJobStatus(execution_pb2.JobStatusRequest(job_id=submitted.job_id), timeout=30)
    assert status.state == "COMPLETED"

    pending = stub.SubmitJob(
        execution_pb2.SubmitJobRequest(workdir=str(workdir), script="pending.sbatch"), timeout=30
    )
    # Request defaults fall back to the Controller's Slurm configuration.
    assert hpc.calls("sbatch")[-1]["flags"] == [
        "--parsable",
        "--account=test-account",
        "--partition=h200_256gpu",
        "--time=00:05:00",
    ]
    assert hpc.calls("sbatch")[-1]["args"] == []
    assert (
        stub.GetJobStatus(execution_pb2.JobStatusRequest(job_id=pending.job_id), timeout=30).state
        == "PENDING"
    )
    stub.CancelJob(execution_pb2.CancelJobRequest(job_id=pending.job_id), timeout=30)
    assert hpc.calls("scancel")[-1]["job_id"] == str(pending.job_id)
    assert stub.GetJobStatus(
        execution_pb2.JobStatusRequest(job_id=pending.job_id), timeout=30
    ).state.startswith("CANCELLED")

    with pytest.raises(grpc.RpcError) as caught:
        stub.CancelJob(execution_pb2.CancelJobRequest(job_id=999999), timeout=30)
    assert cast(grpc.Call, caught.value).code() == grpc.StatusCode.FAILED_PRECONDITION


def test_submit_job_passes_script_args_verbatim_and_cpu(slurm_controller, hpc, tmp_path):
    workdir = tmp_path / "batch"
    workdir.mkdir()
    (workdir / "args.sbatch").write_text('#!/bin/bash\nprintf "%s\\n" "$@" > args.out\n')
    script_args = ["abc123", "flock eval run", "--out=/work/a b", "$(touch pwned)", "it's;ls"]

    slurm_controller.SubmitJob(
        execution_pb2.SubmitJobRequest(
            workdir=str(workdir), script="args.sbatch", cpu=4, script_args=script_args
        ),
        timeout=30,
    )
    # Each argument reaches the script unchanged and nothing in it runs as shell code.
    assert (workdir / "args.out").read_text().splitlines() == script_args
    assert not (workdir / "pwned").exists()
    assert hpc.calls("sbatch")[-1]["flags"] == [
        "--parsable",
        "--account=test-account",
        "--partition=h200_256gpu",
        "--cpus-per-task=4",
        "--time=00:05:00",
    ]

    submitted = len(hpc.calls("sbatch"))
    with pytest.raises(grpc.RpcError) as caught:
        slurm_controller.SubmitJob(
            execution_pb2.SubmitJobRequest(workdir=str(workdir), script="args.sbatch", cpu=-1),
            timeout=30,
        )
    assert cast(grpc.Call, caught.value).code() == grpc.StatusCode.INVALID_ARGUMENT
    assert len(hpc.calls("sbatch")) == submitted

    # A NUL byte cannot reach a command line, so it is refused before SSH.
    ssh_calls = len(hpc.request_ssh_calls())
    with pytest.raises(grpc.RpcError) as caught:
        slurm_controller.SubmitJob(
            execution_pb2.SubmitJobRequest(
                workdir=str(workdir), script="args.sbatch", script_args=["ok", "a\0b"]
            ),
            timeout=30,
        )
    assert cast(grpc.Call, caught.value).code() == grpc.StatusCode.INVALID_ARGUMENT
    assert len(hpc.request_ssh_calls()) == ssh_calls


# CPU resource forwarding


def test_cpu_request_is_forwarded_to_worker(slurm_controller, hpc, project):
    @nest.remote(cpu=8, project=project)
    def threads():
        return "ok"

    @nest.remote(cpu=3)
    def plain():
        return "ok"

    assert threads.remote() == "ok"
    assert plain.remote() == "ok"
    (build,) = _build_jobs(hpc)
    with_env, without_env = _worker_jobs(hpc)
    assert "--cpus-per-task=8" not in build["flags"]
    assert "--cpus-per-task=8" in with_env["flags"]
    assert "--cpus-per-task=3" in without_env["flags"]
    # GPU defaults to zero, so no GPU flag accompanies a CPU-only request.
    assert not any(flag.startswith("--gpus") for flag in without_env["flags"])


def test_negative_resources_are_rejected_before_submission(slurm_controller, hpc):
    with pytest.raises(ValueError, match="cpu cannot be negative"):
        nest.remote(cpu=-1)

    with pytest.raises(grpc.RpcError) as caught:
        slurm_controller.Execute(
            execution_pb2.ExecuteRequest(payload=b"unused", cpu=-2), timeout=30
        )
    assert cast(grpc.Call, caught.value).code() == grpc.StatusCode.INVALID_ARGUMENT
    assert hpc.request_ssh_calls() == []


# Timeout classification


def test_ssh_timeout_while_staging_is_an_ssh_timeout(start_slurm_controller, hpc):
    start_slurm_controller(NEST_SSH_TIMEOUT="1")
    hpc.hang_ssh("input.pkl")

    @nest.remote()
    def noop():
        return None

    with pytest.raises(SSHTimeoutError) as caught:
        noop.remote()
    error = caught.value
    assert isinstance(error, TimeoutError)
    assert error.code() == grpc.StatusCode.DEADLINE_EXCEEDED
    assert "did not answer in time. Nothing was submitted." in error.details()
    assert hpc.calls("sbatch") == []


def test_queue_timeout_when_job_never_starts(start_slurm_controller, hpc):
    start_slurm_controller(NEST_RESULT_TIMEOUT="0.5", **FAST_POLLING)
    hpc.hold_jobs("PENDING")

    @nest.remote()
    def noop():
        return None

    with pytest.raises(QueueTimeoutError) as caught:
        noop.remote()
    error = caught.value
    [job] = _worker_jobs(hpc)
    assert not isinstance(error, ExecutionTimeoutError)
    assert error.code() == grpc.StatusCode.DEADLINE_EXCEEDED
    assert error.job_id == job["job_id"]
    assert "did not start within 0.5 seconds. Last state: PENDING" in error.details()
    # A timeout never cancels the job.
    assert hpc.calls("scancel") == []
    assert hpc.job_state(job["job_id"]) == "PENDING"


def test_queue_timeout_names_the_gpu_limit_pending_reason(start_slurm_controller, hpc):
    start_slurm_controller(NEST_RESULT_TIMEOUT="0.5", **FAST_POLLING)
    hpc.hold_jobs("PENDING", reason="MaxGRESPerAccount")

    @nest.remote(gpu=8)
    def train():
        return None

    with pytest.raises(QueueTimeoutError) as caught:
        train.remote()
    error = caught.value
    [job] = _worker_jobs(hpc)
    # A usage limit can clear as other jobs finish, so it waits for the deadline.
    assert not isinstance(error, JobBlockedError)
    assert error.code() == grpc.StatusCode.DEADLINE_EXCEEDED
    assert (error.job_id, error.pending_reason) == (job["job_id"], "MaxGRESPerAccount")
    details = error.details()
    assert "Last state: PENDING. Pending reason: MaxGRESPerAccount" in details
    assert "account=test-account" in details
    assert "partition=h200_256gpu" in details
    assert "gres/gpu=8" in details
    assert hpc.calls("scancel") == []
    assert hpc.job_state(job["job_id"]) == "PENDING"


def test_incompatible_partition_stops_waiting_early(start_slurm_controller, hpc):
    start_slurm_controller(
        NEST_RESULT_TIMEOUT="30", NEST_PENDING_BLOCKED_TIMEOUT="0.3", **FAST_POLLING
    )
    hpc.hold_jobs("PENDING", reason="PartitionConfig")

    @nest.remote()
    def noop():
        return None

    with pytest.raises(JobBlockedError) as caught:
        noop.remote()
    error = caught.value
    [job] = _worker_jobs(hpc)
    assert isinstance(error, QueueTimeoutError)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert (error.job_id, error.pending_reason) == (job["job_id"], "PartitionConfig")
    assert "does not fit partition h200_256gpu" in error.details()
    # Without NEST_CANCEL_BLOCKED_JOBS the job is left queued.
    assert hpc.calls("scancel") == []
    assert hpc.job_state(job["job_id"]) == "PENDING"


def test_blocked_job_is_cancelled_when_configured(start_slurm_controller, hpc):
    start_slurm_controller(
        NEST_PENDING_BLOCKED_TIMEOUT="0.1", NEST_CANCEL_BLOCKED_JOBS="true", **FAST_POLLING
    )
    hpc.hold_jobs("PENDING", reason="InvalidQOS")

    @nest.remote()
    def noop():
        return None

    with pytest.raises(JobBlockedError) as caught:
        noop.remote()
    [job] = _worker_jobs(hpc)
    assert "requested its cancellation and will not resubmit it" in caught.value.details()
    assert [call["job_id"] for call in hpc.calls("scancel")] == [str(job["job_id"])]
    # Never resubmitted.
    assert len(hpc.calls("sbatch")) == 1


def test_execution_timeout_when_running_job_does_not_finish(start_slurm_controller, hpc):
    start_slurm_controller(NEST_RESULT_TIMEOUT="0.5", **FAST_POLLING)
    hpc.hold_jobs("RUNNING")

    @nest.remote()
    def noop():
        return None

    with pytest.raises(ExecutionTimeoutError) as caught:
        noop.remote()
    [job] = _worker_jobs(hpc)
    assert caught.value.job_id == job["job_id"]
    assert "did not finish within 0.5 seconds. Last state: RUNNING" in caught.value.details()
    assert hpc.calls("scancel") == []


def test_slurm_time_limit_is_an_execution_timeout(slurm_controller, hpc):
    hpc.hold_jobs("TIMEOUT")

    @nest.remote()
    def noop():
        return None

    with pytest.raises(ExecutionTimeoutError) as caught:
        noop.remote()
    job_id = _worker_jobs(hpc)[0]["job_id"]
    assert caught.value.details() == f"Slurm job {job_id} exceeded its Slurm time limit: TIMEOUT"


def test_environment_build_queue_timeout(start_slurm_controller, hpc, project):
    start_slurm_controller(NEST_ENVIRONMENT_TIMEOUT="0.5", **FAST_POLLING)
    hpc.hold_jobs("PENDING")

    @nest.remote(project=project)
    def noop():
        return None

    with pytest.raises(QueueTimeoutError) as caught:
        noop.remote()
    [build] = _build_jobs(hpc)
    assert caught.value.job_id == build["job_id"]
    assert caught.value.details().startswith(f"Environment build {build['job_id']} did not start")
    assert _worker_jobs(hpc) == []


def test_client_rpc_deadline_is_an_rpc_timeout(start_slurm_controller, hpc, monkeypatch):
    start_slurm_controller(NEST_RESULT_TIMEOUT="3", **FAST_POLLING)
    hpc.hold_jobs("PENDING")
    monkeypatch.setenv("NEST_RPC_TIMEOUT", "0.5")

    @nest.remote()
    def noop():
        return None

    with pytest.raises(RpcTimeoutError) as caught:
        noop.remote()
    error = caught.value
    assert isinstance(error, TimeoutError)
    assert isinstance(error.__cause__, grpc.RpcError)
    assert error.code() == grpc.StatusCode.DEADLINE_EXCEEDED
    assert "did not reply within 0.5 seconds" in str(error)


def test_timeout_kinds_are_distinct():
    kinds = [SSHTimeoutError, QueueTimeoutError, ExecutionTimeoutError, RpcTimeoutError]
    assert len({kind.kind for kind in kinds}) == len(kinds)
    for kind in kinds:
        assert issubclass(kind, NestTimeoutError)
        assert issubclass(kind, TimeoutError)
        assert [other for other in kinds if issubclass(kind, other)] == [kind]
    # An ambiguous submission is not a plain timeout: it must not be retried blindly.
    assert not issubclass(SubmissionUnknownError, TimeoutError)


# Ambiguous submissions


def test_ssh_timeout_during_sbatch_is_reported_and_not_resubmitted(start_slurm_controller, hpc):
    start_slurm_controller(NEST_SSH_TIMEOUT="1", timeout_from_hung_command=True, **FAST_POLLING)
    hpc.hang_ssh("sbatch --parsable", after=True)

    @nest.remote()
    def noop():
        return None

    with pytest.raises(SubmissionUnknownError) as caught:
        noop.remote()
    error = caught.value
    # sbatch really submitted the job, but the Controller never received its ID. The
    # SSH timeout can fire before the fake sbatch has even logged the submission, or
    # while it still runs the job: wait for it before reading either.
    assert hpc.wait_for_hung_command() == 0
    assert len(hpc.sbatch_ssh_attempts()) == 1
    [job] = _worker_jobs(hpc)
    assert hpc.job_state(job["job_id"]) == "COMPLETED"
    assert error.code() == grpc.StatusCode.UNKNOWN
    assert error.job_id is None
    execution_id = job["args"][0]
    assert error.details().startswith("Nest could not confirm whether Slurm accepted the job")
    assert hpc.bundle_id not in error.details() and execution_id not in error.details()
    # Exactly one submission, and no polling or download afterward.
    assert len(hpc.calls("sbatch")) == 1
    last_ssh = hpc.calls("ssh")[-1]["argv"][-1]
    assert "sbatch" in last_ssh


def test_a_hung_ssh_command_runs_to_its_end_after_the_client_is_killed(hpc, tmp_path):
    # The remote command reports that it started, then blocks on `gate` until the test
    # opens it, so the SSH client is killed while the command is still running,
    # whatever the machine's speed. Its record (`marker`) appears only after the kill,
    # as the fake sbatch's log line can. As in `SSHTransport`, the client's output
    # goes to pipes, which close with it; the command then writes to both, as `sbatch`
    # prints the job ID, and still exits 0.
    started, gate, marker = tmp_path / "started", tmp_path / "gate", tmp_path / "marker"
    os.mkfifo(started)
    os.mkfifo(gate)
    # Read-write: `select` waits for the line instead of seeing end of file. The test
    # holds both FIFOs open throughout, so neither side's open waits and a line
    # written before the other side opens is kept, not discarded.
    started_fd = os.open(started, os.O_RDWR | os.O_NONBLOCK)
    gate_fd = os.open(gate, os.O_RDWR)
    hpc.hang_ssh("from-the-gate", after=True)
    command = (
        f"echo up > {started}; head -n 1 {gate} > /dev/null; touch {marker}; "
        "echo after-kill; "
        f"{sys.executable} -c 'import sys; print(1); print(2, file=sys.stderr)'"
        "  # from-the-gate"
    )
    client = subprocess.Popen(
        [str(hpc.bin / "ssh"), hpc.host, command],
        env={**os.environ, **hpc.controller_settings()},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert select.select([started_fd], [], [], 60)[0], "the remote command never started"
        client.kill()
        client.wait()
        assert client.stdout is not None and client.stderr is not None
        client.stdout.close()
        client.stderr.close()
        os.write(gate_fd, b"go\n")
        assert hpc.wait_for_hung_command() == 0
    finally:
        os.close(started_fd)
        os.close(gate_fd)
    assert marker.exists()


def test_ssh_drop_after_sbatch_started_is_ambiguous(slurm_controller, hpc):
    hpc.drop_ssh("sbatch --parsable")

    @nest.remote()
    def noop():
        return None

    with pytest.raises(SubmissionUnknownError) as caught:
        noop.remote()
    details = caught.value.details()
    assert details.startswith("Nest could not confirm whether Slurm accepted the job")
    assert "closed by remote host" not in details and hpc.host not in details
    assert len(hpc.calls("sbatch")) == 1


UNEXPLAINED = "A command on the Platform's login node failed. Ask your operator. Request ID: "


def test_an_unexplained_sbatch_failure_claims_nothing_about_the_run(slurm_controller, hpc):
    _fail_noisily(hpc, "sbatch", "an unknown end")

    @nest.remote()
    def noop():
        return None

    with pytest.raises(RemoteCommandError) as caught:
        noop.remote()
    assert (caught.value.details() or "").startswith(UNEXPLAINED)


def test_an_unexplained_sbatch_failure_of_a_batch_job(slurm_controller, hpc, tmp_path):
    (tmp_path / "hello.sbatch").write_text("#!/bin/bash\nexit 0\n")
    _fail_noisily(hpc, "sbatch", "an unknown end")
    with pytest.raises(grpc.RpcError) as caught:
        slurm_controller.SubmitJob(
            execution_pb2.SubmitJobRequest(workdir=str(tmp_path), script="hello.sbatch"),
            timeout=30,
        )
    assert (cast(grpc.Call, caught.value).details() or "").startswith(UNEXPLAINED)


def test_ambiguous_submit_job_rpc_reports_unknown_kind(start_slurm_controller, hpc, tmp_path):
    stub = start_slurm_controller(NEST_SSH_TIMEOUT="1", timeout_from_hung_command=True)
    (tmp_path / "hello.sbatch").write_text("#!/bin/bash\nexit 0\n")
    hpc.hang_ssh("sbatch --parsable", after=True)

    with pytest.raises(grpc.RpcError) as caught:
        stub.SubmitJob(
            execution_pb2.SubmitJobRequest(workdir=str(tmp_path), script="hello.sbatch"),
            timeout=30,
        )
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.UNKNOWN
    assert _metadata(error)[ERROR_KIND_METADATA] == "submission_unknown"
    assert hpc.wait_for_hung_command() == 0
    assert len(hpc.sbatch_ssh_attempts()) == 1
    assert len(hpc.calls("sbatch")) == 1


def test_rejected_submit_job_rpc_keeps_failed_precondition(slurm_controller, hpc, tmp_path):
    with pytest.raises(grpc.RpcError) as caught:
        slurm_controller.SubmitJob(
            execution_pb2.SubmitJobRequest(workdir=str(tmp_path / "missing"), script="x.sbatch"),
            timeout=30,
        )
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert _metadata(error)[ERROR_KIND_METADATA] == "remote_command_error"
    assert hpc.calls("sbatch") == []


def _fail_noisily(hpc, tool: str, last_line: str) -> None:
    """Replaces a shim with one that prints far more stderr than a gRPC trailer can hold."""
    # Non-ASCII bytes are percent-encoded threefold in the grpc-message trailer.
    (hpc.bin / tool).write_text(
        "#!/bin/sh\n"
        f"echo '{tool}: warning: start of the noise' >&2\n"
        "i=0\n"
        f"while [ $i -lt 2000 ]; do echo '{'\u00e9' * 9} noise' >&2; i=$((i + 1)); done\n"
        f"echo '{last_line}' >&2\n"
        "exit 1\n"
    )


def _assert_bounded(error: grpc.Call, status: grpc.StatusCode, last_line: str) -> None:
    """Checks that an oversized remote error kept its status and kind, with a text of Nest's."""
    details = error.details() or ""
    assert error.code() == status
    assert _metadata(error)[ERROR_KIND_METADATA] == "remote_command_error"
    assert _encoded_size(details) <= MAX_STATUS_DETAILS_BYTES
    assert details.startswith(("A command on the Platform's login", "The submission failed."))
    assert "Request ID: " in details
    assert "noise" not in details and last_line not in details


# Unbounded stderr must not push the status trailer past gRPC's trailer size limits.


def test_huge_stderr_from_submit_job_keeps_failed_precondition(slurm_controller, hpc, tmp_path):
    workdir = tmp_path / "batch"
    workdir.mkdir()
    (workdir / "job.sbatch").write_text("#!/bin/bash\nexit 0\n")
    last_line = "sbatch: error: Batch job submission failed"
    _fail_noisily(hpc, "sbatch", last_line)

    with pytest.raises(grpc.RpcError) as caught:
        slurm_controller.SubmitJob(
            execution_pb2.SubmitJobRequest(workdir=str(workdir), script="job.sbatch"),
            timeout=30,
        )
    _assert_bounded(cast(grpc.Call, caught.value), grpc.StatusCode.FAILED_PRECONDITION, last_line)


def test_huge_stderr_from_execute_keeps_internal_and_error_kind(slurm_controller, hpc):
    last_line = "sbatch: error: Batch job submission failed"
    _fail_noisily(hpc, "sbatch", last_line)

    @nest.remote()
    def ping():
        return "pong"

    with pytest.raises(RemoteCommandError) as caught:
        ping.remote()
    # The client rebuilt the typed error from the kind; check the RPC it came from.
    assert isinstance(caught.value.__cause__, grpc.Call)
    _assert_bounded(caught.value.__cause__, grpc.StatusCode.INTERNAL, last_line)
    assert caught.value.details().startswith("The submission failed. Ask your operator.")


def test_huge_stderr_from_get_job_status_keeps_internal(slurm_controller, hpc):
    last_line = "squeue: error: slurm_receive_msg: Socket timed out"
    _fail_noisily(hpc, "squeue", last_line)

    with pytest.raises(grpc.RpcError) as caught:
        slurm_controller.GetJobStatus(execution_pb2.JobStatusRequest(job_id=1000), timeout=30)
    _assert_bounded(cast(grpc.Call, caught.value), grpc.StatusCode.INTERNAL, last_line)


def test_huge_stderr_from_cancel_job_keeps_failed_precondition(slurm_controller, hpc):
    last_line = "scancel: error: Kill job error on job id 1000"
    _fail_noisily(hpc, "scancel", last_line)

    with pytest.raises(grpc.RpcError) as caught:
        slurm_controller.CancelJob(execution_pb2.CancelJobRequest(job_id=1000), timeout=30)
    _assert_bounded(cast(grpc.Call, caught.value), grpc.StatusCode.FAILED_PRECONDITION, last_line)


def test_managed_ssh_profile_runs_without_any_ssh_config(start_slurm_controller, hpc, tmp_path):
    """Mode B: a Provider Profile from ENV alone, with no SSH config or Tailscale setting."""
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(f"{hpc.host} ssh-ed25519 AAAA\n")
    start_slurm_controller(
        NEST_SLURM_HOST="",
        NEST_SLURM_ACCOUNT="",
        NEST_SLURM_WORKDIR="",
        NEST_PROVIDERS="fake",
        NEST_PROVIDER_FAKE_SSH_MODE="B",
        NEST_PROVIDER_FAKE_LOGIN_NODES=f"{hpc.host}:2222",
        NEST_PROVIDER_FAKE_SSH_USER="svc-nest",
        NEST_PROVIDER_FAKE_ACCOUNT="managed-account",
        NEST_PROVIDER_FAKE_PARTITION="gpu",
        NEST_PROVIDER_FAKE_TIME="00:10:00",
        NEST_PROVIDER_FAKE_WORKDIR=str(hpc.base),
        NEST_SSH_KNOWN_HOSTS=str(known_hosts),
        # Split so the repository credential scan does not match the placeholder.
        NEST_SSH_PRIVATE_KEY="-----BEGIN OPENSSH "
        "PRIVATE KEY-----\\nplaceholder\\n"
        "-----END OPENSSH "
        "PRIVATE KEY-----",
    )

    @nest.remote()
    def ping():
        return "pong"

    assert ping.remote() == "pong"

    for call in hpc.calls("ssh"):
        argv = call["argv"]
        assert argv[:2] == ["-F", "none"]
        assert "StrictHostKeyChecking=yes" in argv
        assert f"UserKnownHostsFile={known_hosts}" in argv
        assert argv[-6:-2] == ["-p", "2222", "-l", "svc-nest"]
        assert argv[-2] == hpc.host
    (job,) = _worker_jobs(hpc)
    assert job["flags"] == [
        "--parsable",
        "--account=managed-account",
        "--partition=gpu",
        "--time=00:10:00",
    ]
