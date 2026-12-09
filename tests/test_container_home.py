"""Worker containers never mount the host home directory (G7 runtime isolation).

`scripts/worker.sbatch`, `scripts/environment-smoke.sbatch` and
`scripts/apptainer-smoke.sbatch` run unchanged under `FakeHpc`. Every `apptainer exec`
must replace the host home with `$BASE/home` and point the uv and XDG caches under
`$BASE`, so two deployments that run as one account share no home or uv cache. The
fake Apptainer refuses a container without `--home`, so every other `FakeHpc` test
also covers these rules; the tests here check the exact options and their effect.
"""

import subprocess

import pytest
from fake_hpc import FakeHpc
from test_controller import controller_at_free_port

import nest

ISOLATION = ["UV_CACHE_DIR=/workspace/cache/uv", "XDG_CACHE_HOME=/workspace/cache"]
NANO4_HCAS = {
    "mlx5_0": ("4: ACTIVE", "InfiniBand"),
    "mlx5_1": ("4: ACTIVE", "InfiniBand"),
}


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path / "cluster")


@pytest.fixture
def host_home(tmp_path):
    """The account's home on the cluster, which no container may see or change."""
    home = tmp_path / "host-home"
    (home / ".cache" / "uv").mkdir(parents=True)
    return home


@pytest.fixture
def start(monkeypatch, hpc, host_home):
    from contextlib import ExitStack

    with ExitStack() as stack:

        def run(**settings):
            merged = {
                "NEST_SLURM_MEMORY_PER_GPU": "1G",
                **hpc.controller_settings(),
                "HOME": str(host_home),
                **settings,
            }
            _, stub, address = stack.enter_context(controller_at_free_port(**merged))
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
            return stub

        yield run


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "user-project"
    root.mkdir()
    (root / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\n')
    (root / "uv.lock").write_text("version = 1\n")
    return root


def _assert_isolated(hpc, call):
    """One container's options: the per-deployment home and caches, nothing else."""
    base = hpc.base
    assert call["clean"] is True
    assert call["home"] == f"{base}/home:/workspace/home"
    assert call["env"]["UV_CACHE_DIR"] == "/workspace/cache/uv"
    assert call["env"]["XDG_CACHE_HOME"] == "/workspace/cache"
    assert "HOME" not in call["env"]
    assert [str(base), "/workspace"] in call["binds"]
    argv = call["argv"]
    assert argv[argv.index("--home") + 1] == f"{base}/home:/workspace/home"
    assert argv.count("--home") == 1
    assert "--no-home" not in argv
    assert not any(flag in argv for flag in ("--contain", "--containall"))


def _assert_uv_isolated(hpc, host_home, call):
    """What `uv` saw inside the container, rewritten to host paths by the fake."""
    base = hpc.base
    assert call["env"]["UV_CACHE_DIR"] == str(base / "cache" / "uv")
    assert call["env"]["XDG_CACHE_HOME"] == str(base / "cache")
    home = call["env"]["HOME"]
    assert not home.startswith(str(host_home))
    assert home.startswith(str(base))


def _assert_host_home_untouched(host_home):
    assert sorted(str(p.relative_to(host_home)) for p in host_home.rglob("*")) == [
        ".cache",
        ".cache/uv",
    ]


def test_environment_build_and_worker_use_the_deployment_home(start, hpc, host_home, project):
    start()

    @nest.remote(project=project)
    def where():
        import os

        return os.environ["HOME"], os.environ["UV_CACHE_DIR"], os.environ["XDG_CACHE_HOME"]

    home, uv_cache, xdg_cache = where.remote()
    base = hpc.base
    assert (home, uv_cache, xdg_cache) == (
        str(base / "home"),
        str(base / "cache" / "uv"),
        str(base / "cache"),
    )
    calls = hpc.calls("apptainer")
    # The build, its check and the call itself.
    assert len(calls) >= 3
    for call in calls:
        _assert_isolated(hpc, call)
    uv = hpc.calls("uv")
    [sync] = [c for c in uv if c["argv"][0] == "sync"]
    _assert_uv_isolated(hpc, host_home, sync)
    # The build still runs with an empty per-build home; Python installs stay put.
    assert sync["env"]["HOME"].endswith("/.build-home")
    assert sync["env"]["UV_PYTHON_INSTALL_DIR"] == str(base / "home/.local/share/uv/python")
    [run] = [c for c in uv if c["argv"][0] == "run"]
    _assert_uv_isolated(hpc, host_home, run)
    assert run["env"]["HOME"] == str(base / "home")
    assert (base / "home").is_dir()
    assert (base / "cache" / "uv").is_dir()
    _assert_host_home_untouched(host_home)


def test_worker_command_is_unchanged_apart_from_the_home_options(start, hpc):
    start()

    @nest.remote(gpu=1)
    def double(x):
        return x * 2

    assert double.remote(21) == 42
    [call] = [c for c in hpc.calls("apptainer") if "NEST_GPU_REQUESTED" in c["env"]]
    argv = list(call["argv"])
    home = argv.index("--home")
    assert argv[home : home + 2] == ["--home", f"{hpc.base}/home:/workspace/home"]
    del argv[home : home + 2]
    for value in ISOLATION:
        index = argv.index(value)
        assert argv[index - 1] == "--env"
        del argv[index - 1 : index + 1]
    # The worker launch as before: GPU options, request metadata, the workspace bind,
    # the image and the frozen `uv run`.
    assert argv[:9] == [
        "exec",
        "--cleanenv",
        "--nv",
        "--env",
        "CUDA_VISIBLE_DEVICES=0",
        "--env",
        "NEST_GPU_REQUESTED=1",
        "--env",
        argv[8],
    ]
    assert argv[8].startswith("NEST_REQUEST_ID=")
    assert argv[9:15] == [
        "--env",
        "NEST_LOG_LEVEL=INFO",
        "--bind",
        f"{hpc.base}:/workspace",
        str(hpc.image),
        "sh",
    ]
    assert "uv run --frozen --no-dev" in argv[16]


def test_distributed_call_isolates_every_container(start, hpc, host_home):
    hpc.fabric(NANO4_HCAS, verbs=["mlx5_0", "mlx5_1"])
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="warn")

    @nest.remote(gpu=2, nodes=2)
    def train():
        import os

        return os.environ["HOME"], os.environ["UV_CACHE_DIR"]

    assert train.remote() == (str(hpc.base / "home"), str(hpc.base / "cache" / "uv"))
    calls = hpc.calls("apptainer")
    commands = [" ".join(c["argv"]) for c in calls]
    # The project sync, one probe per node, the summary, four ranks and the merge.
    assert sum("nest.interconnect probe" in c for c in commands) == 2
    assert sum("nest.interconnect summarize" in c for c in commands) == 1
    assert sum("NEST_DISTRIBUTED=1" in c for c in commands) == 4
    assert sum("--merge-ranks" in c for c in commands) == 1
    for call in calls:
        _assert_isolated(hpc, call)
    for call in hpc.calls("uv"):
        _assert_uv_isolated(hpc, host_home, call)
    _assert_host_home_untouched(host_home)


def test_apptainer_smoke_does_not_mount_the_host_home(hpc, host_home):
    env = {**hpc.controller_settings(), "HOME": str(host_home)}
    result = subprocess.run(
        ["bash", "project/scripts/apptainer-smoke.sbatch", str(hpc.base)],
        cwd=hpc.base,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert "Python " in result.stdout
    # The fake uv refuses `uv --version`, which stops the probes there; every probe
    # that ran is checked.
    calls = hpc.calls("apptainer")
    assert [c["argv"][-2:] for c in calls[:2]] == [["python", "--version"], ["uv", "--version"]]
    for call in calls:
        _assert_isolated(hpc, call)
    assert (hpc.base / "home").is_dir()


def test_apptainer_smoke_refuses_a_missing_work_directory(hpc, tmp_path):
    missing = tmp_path / "missing"
    result = subprocess.run(
        ["bash", "project/scripts/apptainer-smoke.sbatch", str(missing), str(hpc.image)],
        cwd=hpc.base,
        env=hpc.controller_settings(),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "Nest work directory does not exist" in result.stdout
    assert not missing.exists()
    assert hpc.calls("apptainer") == []
