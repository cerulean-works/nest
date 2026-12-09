"""Every Nest container uses its deployment's own home and uv cache (G7).

`scripts/worker.sbatch`, `scripts/environment-smoke.sbatch` and
`scripts/apptainer-smoke.sbatch` run unchanged under `FakeHpc`. These tests prove
the `apptainer exec` options the scripts pass; they make no claim about a real
Apptainer installation.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import cloudpickle
import pytest
from fake_hpc import REPOSITORY, FakeHpc

from nest.backends.slurm import new_execution_id

# Module-level helpers run remotely, where this test module cannot be imported.
cloudpickle.register_pickle_by_value(sys.modules[__name__])

SCRIPTS = ("worker.sbatch", "environment-smoke.sbatch", "apptainer-smoke.sbatch")
ENV_ID = "e" * 64


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path)


def _sbatch(hpc, script, *args, flags=()):
    env = {**os.environ, **hpc.controller_settings()}
    result = subprocess.run(
        ["sbatch", "--parsable", *flags, f"project/scripts/{script}", *args],
        cwd=hpc.base,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    job_id = int(result.stdout.split(";")[0])
    return hpc.job_state(job_id), hpc.job_output(job_id)


def _submit_worker(hpc, func, *args, flags=()):
    execution_id = new_execution_id()
    job_dir = hpc.base / "jobs" / execution_id
    job_dir.mkdir(parents=True)
    (job_dir / "input.pkl").write_bytes(cloudpickle.dumps((func, (), {})))
    state, output = _sbatch(
        hpc, "worker.sbatch", execution_id, "", str(hpc.base), "", "INFO", *args, flags=flags
    )
    return state, output, job_dir


def _assert_isolated(hpc, calls):
    """Each container gets the deployment's home and caches, never the host home."""
    assert calls
    base = str(hpc.base)
    for call in calls:
        assert call["clean"] is True
        assert call["home"] == [f"{base}/home", "/workspace/home"]
        assert call["binds"] == [[base, "/workspace"]]
        # Container paths, rewritten to the host paths the bind maps them to.
        assert call["env"]["UV_CACHE_DIR"] == f"{base}/cache/uv"
        assert call["env"]["XDG_CACHE_HOME"] == f"{base}/cache"
        assert "HOME" not in call["env"]
    assert (hpc.base / "home").is_dir()
    assert (hpc.base / "cache" / "uv").is_dir()


def _home():
    """Runs remotely: the worker's view of its home and caches."""
    import os

    return {key: os.environ.get(key) for key in ("HOME", "UV_CACHE_DIR", "XDG_CACHE_HOME")}


def test_every_container_exec_goes_through_the_shared_options():
    # One `apptainer exec` per script, in its helper; every other site calls the helper.
    for name in SCRIPTS:
        lines = (REPOSITORY / "scripts" / name).read_text().splitlines()
        execs = [line for line in lines if re.search(r"^\s*[^#]*\bapptainer exec\b", line)]
        assert len(execs) == 1, (name, execs)


def test_worker_runs_with_the_deployment_home_and_cache(hpc):
    state, output, job_dir = _submit_worker(hpc, _home, "0")
    assert state == "COMPLETED", output
    base = str(hpc.base)
    assert cloudpickle.loads((job_dir / "output.pkl").read_bytes()) == {
        "HOME": f"{base}/home",
        "UV_CACHE_DIR": f"{base}/cache/uv",
        "XDG_CACHE_HOME": f"{base}/cache",
    }
    [worker] = hpc.calls("apptainer")
    _assert_isolated(hpc, [worker])
    [uv] = hpc.calls("uv")
    assert uv["env"]["HOME"] == f"{base}/home"
    assert uv["env"]["UV_CACHE_DIR"] == f"{base}/cache/uv"
    assert not uv["env"]["HOME"].startswith(os.environ["HOME"])


def test_run_worker_command_is_unchanged_apart_from_the_new_options(hpc):
    state, output, job_dir = _submit_worker(hpc, _home, "0")
    assert state == "COMPLETED", output
    [worker] = hpc.calls("apptainer")
    assert worker["nv"] is False
    assert worker["image"] == str(hpc.image)
    assert worker["env"] == {
        "CUDA_VISIBLE_DEVICES": "",
        "NEST_GPU_REQUESTED": "0",
        "NEST_REQUEST_ID": "",
        "NEST_LOG_LEVEL": "INFO",
        "UV_CACHE_DIR": f"{hpc.base}/cache/uv",
        "XDG_CACHE_HOME": f"{hpc.base}/cache",
    }
    command = worker["command"]
    assert command[:2] == ["sh", "-c"]
    assert f"cd {hpc.base}/project" in command[2]
    assert 'uv run --frozen --no-dev "$@" python -m nest.worker' in command[2]
    assert command[3:] == ["sh", job_dir.name, "output.pkl", ""]


def test_gpu_worker_keeps_passthrough_with_the_deployment_home(hpc):
    hpc.gpu_environment(CUDA_VISIBLE_DEVICES="0")
    state, output, _ = _submit_worker(hpc, _home, "1", flags=["--gpus-per-node=1"])
    assert state == "COMPLETED", output
    [worker] = hpc.calls("apptainer")
    assert worker["nv"] is True
    assert worker["env"]["CUDA_VISIBLE_DEVICES"] == "0"
    _assert_isolated(hpc, [worker])


def test_distributed_worker_containers_use_the_deployment_home(hpc):
    state, output, _ = _submit_worker(
        hpc, _home, "0", "", "distributed", flags=["--nodes=2", "--ntasks-per-node=1"]
    )
    assert state == "COMPLETED", output
    calls = hpc.calls("apptainer")
    # The sync, one container per rank and the merge.
    assert len(calls) == 4
    _assert_isolated(hpc, calls)


def test_environment_build_uses_the_deployment_cache(hpc):
    env_dir = hpc.base / "environments" / ENV_ID
    env_dir.mkdir(parents=True)
    (env_dir / "pyproject.toml").write_text('[project]\nname = "user"\nversion = "0"\n')
    (env_dir / "uv.lock").write_text('version = 1\nrequires-python = ">=3.14"\n')

    state, output = _sbatch(hpc, "environment-smoke.sbatch", ENV_ID, str(hpc.base))
    assert state == "COMPLETED", output
    calls = hpc.calls("apptainer")
    # The build and the verification.
    assert len(calls) == 2
    _assert_isolated(hpc, calls)
    [sync] = [call for call in hpc.calls("uv") if call["argv"][0] == "sync"]
    assert sync["env"]["UV_CACHE_DIR"] == f"{hpc.base}/cache/uv"
    # uv-managed Pythons go to the deployment's home, outside the per-build home.
    assert sync["env"]["UV_PYTHON_INSTALL_DIR"] == f"{hpc.base}/home/.local/share/uv/python"


def test_apptainer_smoke_probes_use_the_deployment_home(hpc):
    if not Path("/etc/ssl/certs/ca-certificates.crt").is_file():
        pytest.skip("no CA bundle for the probe")
    # The version probes need only an answer: replace the cluster shims.
    for tool in ("git", "ssh", "uv"):
        (hpc.bin / tool).write_text("#!/bin/sh\necho fake\n")
        (hpc.bin / tool).chmod(0o755)
    subprocess.run(
        ["bash", str(REPOSITORY / "scripts" / "apptainer-smoke.sbatch"), str(hpc.base)],
        env={**os.environ, **hpc.controller_settings()},
        capture_output=True,
        text=True,
        check=True,
    )
    calls = hpc.calls("apptainer")
    assert len(calls) == 6
    _assert_isolated(hpc, calls)


def test_scripts_create_the_deployment_directories_before_any_container():
    for name in SCRIPTS:
        text = (REPOSITORY / "scripts" / name).read_text()
        mkdir = text.index('mkdir -p "$BASE/home" "$BASE/cache/uv"')
        assert mkdir < text.index("apptainer exec"), name
