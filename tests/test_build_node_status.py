"""Exit status 9 of the environment build script: this node can't run builds (#435).

The real script with a fake container program. What it does with a wheel store otherwise is
in `test_wheel_store.py`.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

import pytest
from test_wheel_store import BUILD, ENV_ID, SYSTEM, Build, build, certificate, node, server

from nest.backends.slurm import _BUILD_NODE_FAILED, member_build_log
from nest.wheel_store import BUILD_NODE_FAILED_EXIT

__all__ = ["build", "certificate", "node", "server"]

FAILED = BUILD_NODE_FAILED_EXIT[0]
LINE = "error: this node can't run builds: "


def _run(
    build: Build,
    *,
    store: bool,
    program: str = "apptainer",
    work: str | None = None,
    network: str = "none",
):
    arguments = [ENV_ID, work or str(build.base), "copy", program, network]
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


def _assert_line(done, reason: str) -> None:
    """The operator's line is this reason and the node. A member sees neither."""
    host = socket.gethostname()
    [line] = [line for line in done.stderr.splitlines() if line.startswith("error: this node")]
    assert line == f"{LINE}{reason} on {host}."
    found = _BUILD_NODE_FAILED.search(done.stderr)
    assert found is not None and found.group(1) == host
    shown = member_build_log(done.stdout + done.stderr)
    assert shown is not None and "the runtime was not marked ready" in shown
    # The host's name may also be part of a path in a tool's own error.
    assert _BUILD_NODE_FAILED.search(shown) is None and "this node" not in shown


def _assert_node_failed(build: Build, done, reason: str) -> None:
    text = done.stdout + done.stderr
    assert done.returncode == FAILED, text
    _assert_line(done, reason)
    # Nor what bash says about a process that is gone or was killed.
    assert "No such process" not in text and "Killed" not in text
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
    _assert_node_failed(
        build, done, "the container program is neither Apptainer nor SingularityCE 4 or later"
    )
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
    _assert_line(done, "a step before the build failed")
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
    limits = logged.bin.parent / "limits"
    logged.tool(
        "timeout", f'echo "$1 $2" >> {limits}; exec {shutil.which("timeout", path=SYSTEM)} "$@"'
    )
    done = _run(logged, store=True)
    assert done.returncode == 0, done.stdout + done.stderr
    trial, install, *_ = _starts(logged)
    # The trial alone has a limit: an installation may take longer.
    assert limits.read_text() == "--kill-after=10 60\n"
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


def _trial(build: Build, body: str) -> None:
    """The trial, and nothing else, does this."""
    build.tool("container-trial", body)
    real = (build.bin / "apptainer").read_text().split("\n", 1)[1]
    build.tool(
        "apptainer",
        f'[[ "${{@: -1}}" != true ]] || exec {build.bin}/container-trial "$@"\n{real}',
    )


def _hangs(build: Build, body: str, seconds: int = 1) -> None:
    """As `_trial`, and the script's own limit is made shorter."""
    _trial(build, body)
    timeout = shutil.which("timeout", path=SYSTEM)
    build.tool(
        "timeout",
        f'echo "$1 $2" > {build.bin.parent}/limit; shift 2; exec {timeout} --kill-after=1 {seconds} "$@"',
    )


@pytest.mark.parametrize(
    "body",
    [
        "echo canary >&2; exit 1",
        "exit 255",
        "kill -KILL $$",
        "exec sleep 50",
        # Ends by itself, so that nothing stays if the script doesn't end it.
        "trap '' TERM; echo canary; for (( i = 0; i < 500; i++ )); do sleep 0.1; done",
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


def _leaves(build: Build, does: str) -> str:
    """For the trial's body: leaves a process that ignores TERM and does this. It writes
    `left` when it is there."""
    left = build.bin.parent / "left"
    build.tool("descendant", f"trap '' TERM; echo $$ > {left}.new; mv {left}.new {left}; {does}")
    return (
        f"{build.bin}/descendant & for (( i = 0; i < 300; i++ )); do\n"
        f"[[ ! -e {left} ]] || break; {shutil.which('sleep', path=SYSTEM)} 0.1; done"
    )


@pytest.mark.parametrize(
    ("then", "status"),
    [("wait", FAILED), ("exit 1", FAILED), ("exit 0", 0)],
    ids=["hangs", "fails", "starts"],
)
def test_nothing_of_the_trial_is_left(build, then, status):
    """Also what ignores TERM, when the process that `timeout` started ends before it."""
    ended, waits = build.bin.parent / "ended", build.bin.parent / "waits"
    # Only the script starts this one.
    sleep = shutil.which("sleep", path=SYSTEM)
    build.tool("sleep", f'echo >> {waits}; exec {sleep} "$@"')
    # Ends by itself, so that nothing stays if the script doesn't end it.
    body = _leaves(build, f"for (( i = 0; i < 500; i++ )); do {sleep} 0.1; done; touch {ended}")
    if then == "wait":
        # Enough for a slow machine to get as far as `left`.
        _hangs(build, f"{body}; {then}", seconds=8)
    else:
        _trial(build, f"{body}; {then}")
    done = _run(build, store=True)
    assert done.returncode == status, done.stdout + done.stderr
    assert (build.runtime / ".ready").exists() == (status == 0)
    process = Path("/proc", (build.bin.parent / "left").read_text().strip(), "cmdline")

    def is_there() -> bool:
        try:
            return f"{build.bin}/descendant".encode() in process.read_bytes()
        except OSError:
            return False

    # A signal takes a moment to arrive.
    deadline = time.monotonic() + 20
    while is_there() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not is_there() and not ended.exists()
    # At once after a failure, and else after two seconds.
    assert (len(waits.read_text()) if waits.exists() else 0) == (0 if status else 20)


def test_a_container_that_started_may_clean_up(build):
    """For a moment, before what is left of it is killed."""
    cleaned = build.bin.parent / "cleaned"
    _trial(build, _leaves(build, f"sleep 0.3; touch {cleaned}") + "; exit 0")
    done = _run(build, store=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert cleaned.exists()


def test_the_trial_has_its_own_process_group(build):
    """`timeout` leads it, and the script isn't in it."""
    groups = build.bin.parent / "groups"
    _trial(build, f"echo $PPID $(ps -o pgid= -p $$) $(ps -o ppid= -p $PPID) > {groups}; exit 1")
    assert _run(build, store=True).returncode == FAILED
    timeout, group, script = groups.read_text().split()
    assert group == timeout != script


@pytest.mark.parametrize("group", ["", "0", "1", "-1", "x", "$$", "$own", "12345678"])
@pytest.mark.parametrize("tries", [0, 2])
def test_only_a_process_group_of_its_own_is_killed(group, tries):
    script = BUILD.read_text()
    start = script.index("end_trial() {")
    function = script[start : script.index("\n}\n", start) + 3]
    # `kill` only says what it would do.
    setup = 'kill() { echo "$*"; }; sleep() { :; }; own=$(ps -o pgid= -p $$); own=${own// }'
    done = subprocess.run(
        ["bash", "-c", f'set -euo pipefail\n{setup}\n{function}end_trial "{group}" {tries}'],
        capture_output=True,
        text=True,
        check=True,
    )
    kills = ["-0 -- -12345678"] * tries + ["-KILL -- -12345678"]
    assert done.stdout.splitlines() == (kills if group == "12345678" else [])


@pytest.mark.parametrize("group", [False, True], ids=["shell", "process group"])
@pytest.mark.parametrize("during", ["lock", "trial"])
def test_a_build_that_is_cancelled_is_not_the_nodes_fault(build, group, during):
    """While it waits for the runtime's lock, or for the trial."""
    assert _run(build, store=True).returncode == 0
    waits, stop = build.bin.parent / "waits", build.bin.parent / "stop"
    if during == "lock":
        build.tool("flock", f'touch {waits}; exec {shutil.which("flock", path=SYSTEM)} "$@"')
    else:
        (build.runtime / ".ready").unlink()
        # The trial isn't in the script's process group. It ends when the test says so.
        _trial(build, f"touch {waits}; while [[ ! -e {stop} && -e {waits} ]]; do sleep 0.1; done")
    with (build.runtime / ".build.lock").open("w") as lock:
        if during == "lock":
            fcntl.flock(lock, fcntl.LOCK_EX)
        process = subprocess.Popen(
            ["bash", str(BUILD), ENV_ID, str(build.base), "copy", "apptainer", "none"]
            + [str(build.node.path), build.list],
            env={"PATH": f"{build.bin}:{os.environ['PATH']}", "HOME": str(build.base)}
            | {"SLURM_JOB_ID": "7", "LOG": str(build.bin.parent)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 30
            while not waits.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert waits.exists() and process.poll() is None
            if group:
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
            assert process.wait(30) == -signal.SIGTERM
        finally:
            stop.touch()
            if process.poll() is None:
                process.kill()
            # A `flock` that is left gets the lock now and ends.
            fcntl.flock(lock, fcntl.LOCK_UN)
            stdout, stderr = process.communicate(timeout=30)
    assert LINE not in stdout + stderr


def test_a_trial_that_hangs_does_not_keep_the_lock(build):
    held = build.bin.parent / "held"
    _hangs(build, f"[[ ! -e /proc/$$/fd/9 ]] || touch {held}; exit 1")
    assert _run(build, store=True).returncode == FAILED
    assert not held.exists()


# Not from a dependency ----------------------------------------------------------------

VERIFY = "assert sys.prefix != sys.base_prefix"


@pytest.mark.parametrize(
    ("ready", "store", "starts", "last"),
    [
        (False, False, [" uv sync "], "Environment cache miss"),
        (False, True, [" uv venv "], "Environment cache miss"),
        (False, True, [VERIFY], "Environment ready"),
        (True, False, [VERIFY], "Environment cache hit"),
        (True, True, [VERIFY], "Environment cache hit"),
        # The runtime's Python is started to look at a runtime from before the mark.
        (True, False, ["bin/python -c ", " uv sync "], "Environment cache miss"),
        (True, True, ["bin/python -c ", " uv venv "], "Environment cache miss"),
    ],
    ids=[
        "install",
        "install from the store",
        "verify",
        "verify after a hit",
        "verify after a hit, store",
        "cache check",
        "cache check, store",
    ],
)
def test_a_dependency_cannot_make_the_nodes_status(build, ready, store, starts, last):
    """Not even when it prints the script's own line. The fake container plays it."""
    if ready:
        done = _run(build, store=True)
        assert done.returncode == 0, done.stderr
        if len(starts) == 2:
            (build.runtime / ".ready").write_text("")
    says = f'echo "{LINE}the work directory is missing on gpu07." >&2; exit {FAILED}'
    real = (build.bin / "apptainer").read_text().split("\n", 1)[1]
    plays = "".join(
        f"if [[ \"$*\" == *'{start}'* ]]; then echo x >> {build.bin.parent}/played{i}; {says}; fi\n"
        for i, start in enumerate(starts)
    )
    build.tool("apptainer", plays + real)
    done = _run(build, store=store, network="none" if store else "full")
    assert done.returncode == 1, done.stdout + done.stderr
    assert last in done.stdout
    # Each of them was reached, and the last one ended the build.
    assert all((build.bin.parent / f"played{i}").exists() for i in range(len(starts)))
    assert "gpu07" not in (member_build_log(done.stdout + done.stderr) or "")
