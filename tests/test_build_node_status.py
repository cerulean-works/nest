"""Exit status 9 of the environment build script: this node can't run builds (#435).

The real script with a fake container program. What it does with a wheel store otherwise is
in `test_wheel_store.py`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time

import pytest
from test_wheel_store import BUILD, ENV_ID, SYSTEM, Build, build, certificate, node, server

from nest.wheel_store import BUILD_NODE_FAILED_EXIT

__all__ = ["build", "certificate", "node", "server"]

FAILED = BUILD_NODE_FAILED_EXIT[0]
LINE = "error: this node can't run builds: "


def _run(build: Build, *, store: bool, program: str = "apptainer", work: str | None = None):
    arguments = [ENV_ID, work or str(build.base), "copy", program, "none"]
    if store:
        arguments += [str(build.node.path), build.list]
    return subprocess.run(
        ["bash", str(BUILD), *arguments],
        env={
            "PATH": f"{build.bin}:{os.environ['PATH']}",
            "HOME": str(build.base),
            "SLURM_JOB_ID": "7",
            "LOG": str(build.bin.parent),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _starts(build: Build) -> list[list[str]]:
    """The arguments of each start of the container so far."""
    log = build.bin.parent / "starts"
    if not log.exists():
        return []
    return [start.split("\0") for start in log.read_text().split("\0\n") if start]


@pytest.fixture
def logged(build):
    """A `build` whose container program writes down its arguments."""
    log = build.bin.parent / "starts"
    (build.bin / "apptainer").rename(build.bin / "container")
    build.tool(
        "apptainer",
        f'printf \'%s\\0\' "$@" >> {log}; echo >> {log}; exec {build.bin}/container "$@"',
    )
    return build


def _assert_node_failed(build: Build, done, reason: str) -> None:
    text = done.stdout + done.stderr
    assert done.returncode == FAILED, text
    assert f"{LINE}{reason}" in done.stderr
    assert "the runtime was not marked ready" in done.stderr
    assert str(build.base) not in text and str(build.node.path) not in text
    assert list((build.node.path / "builds").iterdir()) == []


# Before any code of the caller --------------------------------------------------------


@pytest.mark.parametrize("store", [False, True])
def test_a_missing_work_directory_is_the_nodes_fault(build, tmp_path, store):
    done = _run(build, store=store, work=str(tmp_path / "gone"))
    _assert_node_failed(build, done, "the work directory is missing")
    assert str(tmp_path / "gone") not in done.stdout + done.stderr


@pytest.mark.parametrize("version", ["singularity version 3.8.7", "", "canary"])
def test_an_unknown_container_program_is_the_nodes_fault(build, version):
    build.tool("singularity", f'[[ "$1" != --version ]] || echo "{version}"')
    done = _run(build, store=False, program="singularity")
    _assert_node_failed(build, done, "the container program is neither Apptainer nor")
    assert "canary" not in done.stdout + done.stderr


@pytest.mark.parametrize(
    "problem", ["no image", "home", "runtime", "lock file", "flock", "sha256sum", "uname"]
)
@pytest.mark.parametrize("store", [False, True])
def test_a_failing_step_of_the_script_itself_is_the_nodes_fault(build, problem, store):
    if problem == "no image":
        (build.base / "images" / "uv-python314.sif").unlink()
    elif problem == "home":
        (build.base / "home").write_text("")
    elif problem == "runtime":
        (build.directory / "runtimes").write_text("")
    elif problem == "lock file":
        mkdir = shutil.which("mkdir", path=SYSTEM)
        build.tool(
            "mkdir",
            f'{mkdir} "$@" || exit 1; [[ "$*" != */runtimes/* ]] || {mkdir} "${{@: -1}}/.build.lock"',
        )
    else:
        # Also a status that means something else in this script.
        build.tool(problem, "exit 4" if problem == "flock" else "exit 1")
    done = _run(build, store=store)
    assert done.returncode == FAILED, done.stdout + done.stderr
    assert f"{LINE}a step before the build failed" in done.stderr
    assert "Environment cache" not in done.stdout


@pytest.mark.parametrize(
    ("index", "value"), [(0, "x"), (1, "relative"), (2, "x"), (3, "a/../b"), (4, "x")]
)
def test_an_invalid_argument_is_not_the_nodes_fault(build, index, value):
    arguments = [ENV_ID, str(build.base), "copy", "apptainer", "none"]
    arguments[index] = value
    done = subprocess.run(
        ["bash", str(BUILD), *arguments], capture_output=True, text=True, check=False
    )
    assert done.returncode == 1 and LINE not in done.stdout + done.stderr


def test_a_missing_container_program_keeps_its_status(build):
    done = _run(build, store=False, program="/nowhere/apptainer")
    assert done.returncode == 4 and LINE not in done.stderr


# The trial start ----------------------------------------------------------------------


def test_the_trial_starts_the_container_as_the_installation_does(logged):
    done = _run(logged, store=True)
    assert done.returncode == 0, done.stdout + done.stderr
    trial, install, *_ = _starts(logged)
    image = trial.index(str(logged.base / "images" / "uv-python314.sif"))
    assert trial[: image + 1] == install[: image + 1]
    assert f"{logged.node.path}/builds/7:/wheels:ro" in trial
    assert trial[image + 1 :] == ["true"]
    # A ready environment needs none.
    before = len(_starts(logged))
    assert "Environment cache hit" in _run(logged, store=True).stdout
    later = _starts(logged)[before:]
    assert later and not any(start[-1] == "true" for start in later)


def test_without_a_store_there_is_no_trial(logged):
    _run(logged, store=False)
    assert _starts(logged) and not any(start[-1] == "true" for start in _starts(logged))


def _hangs(build: Build, body: str) -> None:
    """The trial, and nothing else, does this. The script's own limit is made shorter."""
    build.tool("container-trial", body)
    real = (build.bin / "apptainer").read_text().split("\n", 1)[1]
    build.tool(
        "apptainer",
        f'[[ "${{@: -1}}" != true ]] || exec {build.bin}/container-trial "$@"\n{real}',
    )
    timeout = shutil.which("timeout", path=SYSTEM)
    build.tool(
        "timeout",
        f'echo "$1 $2" > {build.bin.parent}/limit; shift 2; exec {timeout} --kill-after=1 1 "$@"',
    )


@pytest.mark.parametrize(
    "body",
    [
        "echo canary >&2; exit 1",
        "exit 255",
        "kill -KILL $$",
        "exec sleep 50",
        "trap '' TERM; echo canary; while :; do sleep 0.1; done",
    ],
    ids=["fails", "255", "killed", "hangs", "ignores TERM"],
)
def test_a_container_that_does_not_start_is_the_nodes_fault(build, body):
    _hangs(build, body)
    began = time.monotonic()
    done = _run(build, store=True)
    assert time.monotonic() - began < 30
    _assert_node_failed(build, done, "the container doesn't start")
    assert (build.bin.parent / "limit").read_text() == "--kill-after=10 60\n"
    assert "canary" not in done.stdout + done.stderr
    assert not (build.bin.parent / "uv").exists()
    assert not (build.runtime / ".ready").exists() and not (build.runtime / ".venv").exists()


def test_a_trial_that_hangs_does_not_keep_the_lock(build):
    held = build.bin.parent / "held"
    _hangs(build, f"[[ ! -e /proc/$$/fd/9 ]] || touch {held}; exit 1")
    assert _run(build, store=True).returncode == FAILED
    assert not held.exists()


# Not from a dependency ----------------------------------------------------------------


@pytest.mark.parametrize("store", [False, True])
@pytest.mark.parametrize("where", ["install", "verify", "cache check"])
def test_a_dependency_cannot_make_the_nodes_status(build, where, store):
    """Neither when it prints the script's own line. The fake container plays it."""
    says = f'echo "{LINE}the work directory is missing." >&2; exit {FAILED}'
    install, python = (" uv sync " if not store else " uv venv "), ".venv/bin/python"
    if where == "cache check":
        # A runtime from before the mark: its own Python is started to look at it.
        done = _run(build, store=True)
        assert done.returncode == 0, done.stderr
        (build.runtime / ".ready").write_text("")
    match = {"install": install, "verify": python, "cache check": python}[where]
    real = (build.bin / "apptainer").read_text().split("\n", 1)[1]
    build.tool("apptainer", f'if [[ "$*" == *"{match}"* ]]; then {says}; fi\n{real}')
    if where != "install" and not store:
        build.tool("uv", "exit 0")
    done = _run(build, store=store)
    assert done.returncode not in (0, FAILED), done.stdout + done.stderr
    assert "Environment cache" in done.stdout
