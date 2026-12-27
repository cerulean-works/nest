"""Choosing wheels in the Controller for Platforms without a compute network (#435).

A fake `uv` reports what the child process gives it and then breaks each limit in turn.
The last tests run the real uv on hostile projects, when it is installed.
"""

from __future__ import annotations

import json
import logging
import os
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
from concurrent import futures
from dataclasses import replace
from pathlib import Path

import grpc
import pytest

from nest import selection_child, wheel_selection
from nest.wheel_selection import (
    Refusal,
    SelectionError,
    SelectionLimits,
    UnsupportedPackagesError,
    WheelSelector,
)

PYPROJECT = b'[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.14"\n'
LOCK = b'version = 1\nrequires-python = ">=3.14"\n'
# Other tests of this user start hundreds of processes meanwhile, so only the tests of
# the process limit use a small margin.
FAST = SelectionLimits(seconds=2.0, wait_seconds=0.5, extra_processes=2000)
OWN_LIMITS = (
    resource.RLIMIT_AS,
    resource.RLIMIT_CPU,
    resource.RLIMIT_FSIZE,
    resource.RLIMIT_NPROC,
)
HOST = "https://files.pythonhosted.org/packages"


def _pylock(*wheels: str) -> str:
    entries = "".join(
        f'[[packages]]\nname = "p{i}"\nversion = "1.0"\n'
        f'wheels = [{{ url = "{url}", size = 5, hashes = {{ sha256 = "{"a" * 64}" }} }}]\n'
        for i, url in enumerate(wheels)
    )
    return f'lock-version = "1.0"\ncreated-by = "uv"\n{entries}'


GOOD = _pylock(f"{HOST}/p0-1.0-py3-none-any.whl")


def _temporary_under(root: Path, created: list[Path] | None = None, *, keep: bool = True):
    """A `TemporaryDirectory` factory that puts selection directories under `root`.

    With `keep`, it copies the test's control files from `root.parent/control` into
    each new directory and leaves it in place, so the fake uv can write notes the test
    reads and later selections still see the control files. `selection_root` removes
    them afterwards.
    """
    control = root.parent / "control" if keep else None

    class TemporaryDirectory(tempfile.TemporaryDirectory):
        def __init__(self, *args, **kwargs):
            kwargs["dir"] = str(root)
            kwargs["delete"] = not keep
            super().__init__(*args, **kwargs)
            if control is not None and control.is_dir():
                for item in control.iterdir():
                    shutil.copy2(item, Path(self.name, item.name))
            if created is not None:
                created.append(Path(self.name))

    return types.SimpleNamespace(TemporaryDirectory=TemporaryDirectory)


@pytest.fixture
def selection_root(tmp_path, monkeypatch):
    """Selection temporary directories under `tmp_path/selections`, kept for the test."""
    root = tmp_path / "selections"
    root.mkdir()
    created: list[Path] = []
    monkeypatch.setattr(wheel_selection, "tempfile", _temporary_under(root, created))
    yield created
    for path in created:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def fake_uv(tmp_path, selection_root):
    """Writes a `uv` that runs `body`; `out` in it is the selection's temp directory."""

    def write(body: str) -> str:
        path = tmp_path / "uv"
        path.write_text(
            # -S skips site: the restricted child may not read the venv's pyvenv.cfg,
            # and the fake uv only needs the standard library.
            f"#!{sys.executable} -IS\n"
            "import json, os, resource, signal, sys, time\n"
            'out = os.path.dirname(os.environ["HOME"])\n'
            f"GOOD = {GOOD!r}\n"
            "def note(name, value):\n"
            "    with open(f'{out}/{name}', 'w') as f: f.write(json.dumps(value))\n"
            + textwrap.dedent(body)
        )
        path.chmod(0o755)
        return str(path)

    return write


def _select(uv: str, limits: SelectionLimits = FAST):
    return WheelSelector(uv=uv, limits=limits).select(PYPROJECT, LOCK, "x86_64", user="u")


def _reason(uv: str, limits: SelectionLimits = FAST) -> str:
    with pytest.raises(SelectionError) as caught:
        _select(uv, limits)
    return caught.value.reason


def _notes(tmp_path: Path, name: str) -> list[Path]:
    return sorted((tmp_path / "selections").glob(f"nest-select-*/{name}"))


def _read(tmp_path: Path, name: str, seconds: float = 10.0):
    """A note of the fake uv, once it is complete; the newest when there are several."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        notes = _notes(tmp_path, name)
        for path in sorted(notes, key=lambda p: p.stat().st_mtime_ns, reverse=True):
            try:
                return json.loads(path.read_text())
            except FileNotFoundError, json.JSONDecodeError, OSError:
                continue
        time.sleep(0.02)
    raise AssertionError(f"{name} was not written")


def _note_text(tmp_path: Path, name: str) -> str:
    notes = _notes(tmp_path, name)
    assert len(notes) == 1, notes
    return notes[0].read_text()


def _control(tmp_path: Path, name: str) -> None:
    """Gives running and later selection temporary directories the file `name`."""
    control = tmp_path / "control"
    control.mkdir(exist_ok=True)
    (control / name).touch()
    for directory in (tmp_path / "selections").glob("nest-select-*"):
        (directory / name).touch()


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError, ProcessLookupError:
        return False
    return stat.rpartition(")")[2].split()[0] not in ("Z", "X")


def _assert_group_gone(group: int, pids: list[int], seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        members = [
            int(entry.name)
            for entry in Path("/proc").iterdir()
            if entry.name.isdigit() and _alive(int(entry.name)) and _group(int(entry.name)) == group
        ]
        if not members and not any(_alive(pid) for pid in pids):
            return
        time.sleep(0.05)
    raise AssertionError(f"Processes are left in group {group}")


def _group(pid: int) -> int | None:
    try:
        return os.getpgid(pid)
    except ProcessLookupError:
        return None


# What the child gets ----------------------------------------------------------


def test_the_selection_process_gets_an_empty_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("NEST_DATABASE_PASSWORD", "canary")
    code = (
        "import json, os; print(json.dumps({"
        "'names': sorted(os.environ), "
        "'canary': any('canary' in v for v in os.environ.values())}))"
    )
    output = wheel_selection._run_group(
        [sys.executable, "-IS", "-c", code], tmp_path, FAST, lambda: True
    )
    seen = json.loads(output)
    # LC_CTYPE is Python's own addition when it starts with an empty environment.
    assert set(seen["names"]) - {"LC_CTYPE"} == set()
    assert not seen["canary"]


def test_the_child_and_uv_see_none_of_the_controllers_environment(
    fake_uv, tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(wheel_selection, "_landlock_reported", set())
    caplog.set_level(logging.WARNING)
    for name in ("NEST_DATABASE_PASSWORD", "NEST_API_TOKEN", "HOME", "PYTHONSTARTUP"):
        monkeypatch.setenv(name, "canary")
    # /proc/PID/environ is what a process was started with. The selection child is uv's
    # parent. With Landlock neither process can open /proc at all, which is stronger
    # than finding it empty. Only names are noted: a failure must not print the test
    # runner's values.
    uv = fake_uv("""
        seen = {}
        for who, pid in (("uv", os.getpid()), ("child", os.getppid())):
            try:
                with open(f"/proc/{pid}/environ", "rb") as f: raw = f.read()
                with open(f"/proc/{pid}/cmdline", "rb") as f: command = f.read()
                names = [v.partition(b"=")[0].decode() for v in raw.split(b"\\0") if v]
                seen[who] = {"names": names, "canary": b"canary" in raw,
                             "command": command.decode().split("\\0")}
            except PermissionError:
                seen[who] = "denied"
        seen["uv_env"] = dict(os.environ)
        note("seen", seen)
        print(GOOD)
    """)
    _select(uv)
    seen = _read(tmp_path, "seen")

    if selection_child.landlock_abi() is None:
        warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert [record.getMessage() for record in warnings] == [wheel_selection._LANDLOCK_WARNING]
        assert str(wheel_selection._CHILD) in seen["child"]["command"]
        assert seen["child"]["names"] == []
        assert not seen["child"]["canary"]
        assert uv in seen["uv"]["command"]
        assert "HOME" in seen["uv"]["names"]
        assert not any(name.startswith("NEST_") for name in seen["uv"]["names"])
        assert not seen["uv"]["canary"]
    else:
        assert wheel_selection._LANDLOCK_WARNING not in caplog.text
        assert wheel_selection._LANDLOCK_ERROR not in caplog.text
        assert seen["child"] == "denied"
        assert seen["uv"] == "denied"
    assert "HOME" in seen["uv_env"]
    assert not any(name.startswith("NEST_") for name in seen["uv_env"])
    assert not any("canary" in value for value in seen["uv_env"].values())


def test_uv_gets_fixed_values_its_pipes_and_only_the_two_files(fake_uv, tmp_path, monkeypatch):
    monkeypatch.setenv("NEST_DATABASE_PASSWORD", "canary")
    before = [resource.getrlimit(n) for n in OWN_LIMITS]
    inherited = os.open(tmp_path, os.O_RDONLY)
    os.set_inheritable(inherited, True)
    uv = fake_uv("""
        def open_fds():
            found = []
            for n in range(256):
                try:
                    os.fstat(n)
                except OSError:
                    continue
                found.append(str(n))
            return found
        note("seen", {
            "env": dict(os.environ), "argv": sys.argv[1:], "cwd": os.getcwd(),
            "files": sorted(os.listdir(".")),
            "links": [os.path.islink(n) for n in os.listdir(".")],
            "fds": open_fds(),
            "group": os.getpgid(0), "session": os.getsid(0), "parent": os.getppid(),
            "limits": {n: resource.getrlimit(getattr(resource, n)) for n in (
                "RLIMIT_AS", "RLIMIT_CPU", "RLIMIT_FSIZE", "RLIMIT_CORE", "RLIMIT_NPROC")},
            "alarm": signal.alarm(0),
        })
        print(GOOD)
    """)
    try:
        wheels = _select(uv)
    finally:
        os.close(inherited)
    seen = _read(tmp_path, "seen")

    assert [w.filename for w in wheels] == ["p0-1.0-py3-none-any.whl"]
    assert wheels[0].host == "files.pythonhosted.org"
    assert "canary" not in json.dumps(seen)
    # LC_CTYPE is Python's own addition to the fake uv.
    assert set(seen["env"]) - {"LC_CTYPE"} == {
        "HOME",
        "UV_CACHE_DIR",
        "UV_PYTHON",
        "UV_PYTHON_DOWNLOADS",
        "TOKIO_WORKER_THREADS",
        "RAYON_NUM_THREADS",
        "UV_CONCURRENT_DOWNLOADS",
        "UV_CONCURRENT_BUILDS",
        "UV_CONCURRENT_INSTALLS",
    }
    assert seen["argv"] == list(selection_child.UV_ARGUMENTS)
    assert {"--frozen", "--offline", "--no-config"} <= set(seen["argv"])
    assert seen["files"] == ["pyproject.toml", "uv.lock"]
    assert seen["links"] == [False, False]
    assert sorted(seen["fds"]) == ["0", "1", "2"]
    assert seen["group"] == seen["session"] == seen["parent"] != os.getsid(0)
    limits = seen["limits"]
    assert limits["RLIMIT_AS"] == [FAST.memory_bytes] * 2
    assert limits["RLIMIT_CPU"] == [3, 4]
    assert limits["RLIMIT_FSIZE"] == [FAST.file_bytes] * 2
    assert limits["RLIMIT_CORE"] == [0, 0]
    assert limits["RLIMIT_NPROC"][0] == limits["RLIMIT_NPROC"][1] != resource.RLIM_INFINITY
    assert seen["alarm"] > 0
    # The Controller's own limits are unchanged.
    assert [resource.getrlimit(n) for n in OWN_LIMITS] == before


def test_the_selection_temporary_directory_is_removed(fake_uv, monkeypatch):
    created: list[Path] = []
    monkeypatch.setattr(
        wheel_selection,
        "tempfile",
        _temporary_under(Path(tempfile.gettempdir()), created, keep=False),
    )
    assert len(_select(fake_uv("print(GOOD)"))) == 1
    assert len(created) == 1
    assert not created[0].exists()


# Each limit --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "limits", "reason"),
    [
        ("time.sleep(60)", {"seconds": 0.5}, "time_limit"),
        ("while True: pass", {"seconds": 0.5}, "time_limit"),
        (
            """
            import mmap
            try:
                mmap.mmap(-1, 400 << 20)
            except OSError:
                # As Rust ends when an allocation fails.
                sys.stderr.write("memory allocation of 419430400 bytes failed\\n")
                sys.stderr.flush()
                os.abort()
            print(GOOD)
            """,
            {"memory_bytes": 300 << 20},
            "memory_limit",
        ),
        (
            """
            signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
            with open(os.environ["HOME"] + "/big", "wb") as f:
                f.write(b"x" * 300_000)
            print(GOOD)
            """,
            {"file_bytes": 200_000},
            "file_limit",
        ),
        ("print('x' * 300_000)", {"export_bytes": 200_000}, "output_limit"),
        ("print(GOOD)", {"output_bytes": 10}, "output_limit"),
        ("sys.stderr.write('x' * 1_000_000); sys.exit(2)", {}, "lock_unreadable"),
        ("print('not toml [')", {}, "lock_unreadable"),
        ("os.kill(os.getpid(), signal.SIGSEGV)", {}, "failed"),
    ],
)
def test_each_limit_has_its_own_reason_and_no_retry(fake_uv, body, limits, reason):
    with pytest.raises(SelectionError) as caught:
        _select(fake_uv(body), replace(FAST, **limits))
    assert caught.value.reason == reason
    assert not caught.value.retryable
    assert "again shortly" not in str(caught.value)


def test_the_process_limit_stops_forks_and_can_be_retried(fake_uv, tmp_path):
    if os.getuid() == 0:
        pytest.skip("Linux doesn't apply RLIMIT_NPROC to root")
    uv = fake_uv("""
        n = 0
        try:
            while n < 500:
                if os.fork() == 0:
                    time.sleep(60)
                n += 1
        except BlockingIOError:
            note("forks", n)
            sys.stderr.write("OS can't spawn worker thread: Resource temporarily unavailable\\n")
            sys.stderr.flush()
            os.abort()
        note("forks", n)
        print(GOOD)
    """)
    limits = replace(FAST, extra_processes=16, seconds=5.0)
    with pytest.raises(SelectionError) as caught:
        _select(uv, limits)
    assert caught.value.reason == "could_not_start"
    assert caught.value.retryable
    # About 16: other processes of this user that start or end meanwhile change it.
    assert _read(tmp_path, "forks") < 500


def test_measuring_the_process_count_allows_a_few_more():
    if os.getuid() == 0:
        pytest.skip("Linux doesn't apply RLIMIT_NPROC to root")
    code = (
        "import json, os, resource, sys\n"
        "from importlib.util import module_from_spec, spec_from_file_location as f\n"
        f"s = f('c', {selection_child.__file__!r}); c = module_from_spec(s)\n"
        "sys.modules['c'] = c; s.loader.exec_module(c)\n"
        "c.limit_processes(40); n = 0\n"
        "import time\n"
        "try:\n"
        "    while n < 200:\n"
        "        if os.fork() == 0: time.sleep(3); os._exit(0)\n"
        "        n += 1\n"
        "except BlockingIOError: pass\n"
        "print(n)\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False
    )
    # Other tests of this user start and end processes meanwhile.
    assert 0 < int(done.stdout) < 200, done.stderr


@pytest.mark.parametrize("failures", [1, 2])
def test_a_thread_that_cannot_start_is_tried_twice(fake_uv, tmp_path, failures):
    uv = fake_uv(f"""
        import pathlib
        tries = pathlib.Path(out + "/tries")
        tries.write_text((tries.read_text() if tries.exists() else "") + "x")
        if len(tries.read_text()) <= {failures}:
            sys.stderr.write("OS can't spawn worker thread: Resource temporarily unavailable\\n")
            sys.stderr.flush()
            os.abort()
        print(GOOD)
    """)
    if failures == 1:
        _select(uv)
    else:
        with pytest.raises(SelectionError) as caught:
            _select(uv)
        assert caught.value.reason == "could_not_start"
        assert caught.value.retryable
    assert _note_text(tmp_path, "tries") == "xx"


def test_size_is_checked_before_anything_starts(tmp_path):
    selector = WheelSelector(uv=str(tmp_path / "missing"), limits=FAST)
    big = b"x" * (FAST.lock_bytes + 1)
    for pyproject, lock, reason in (
        (PYPROJECT, big, "lock_too_large"),
        (big, LOCK, "pyproject_too_large"),
    ):
        with pytest.raises(SelectionError) as caught:
            selector.select(pyproject, lock, "x86_64", user="u")
        assert caught.value.reason == reason


def test_a_missing_uv_is_the_operators_problem(tmp_path, monkeypatch):
    assert _reason(str(tmp_path / "missing")) == "unavailable"
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(SelectionError) as caught:
        WheelSelector(limits=FAST).select(PYPROJECT, LOCK, "x86_64", user="u")
    assert caught.value.reason == "unavailable"


@pytest.mark.parametrize(
    ("version", "works"), [("25.0", False), ("26.2", False), ("26.3", True), ("27.0", True)]
)
def test_an_older_packaging_is_the_operators_problem(fake_uv, monkeypatch, caplog, version, works):
    monkeypatch.setattr(wheel_selection.packaging, "__version__", version)
    uv = fake_uv("print(GOOD)")
    if works:
        assert len(_select(uv)) == 1
        return
    assert _reason(uv) == "unavailable"
    assert f"needs packaging>=26.3, and this Controller has {version}" in caplog.text


# The group is always killed ------------------------------------------------------

FAMILY = """
signal.signal(signal.SIGTERM, signal.SIG_IGN)
r, w = os.pipe()
if os.fork() == 0:
    if os.fork() == 0:
        os.write(w, f"{os.getpid()} ".encode())
        time.sleep(60)
    os.write(w, f"{os.getpid()} ".encode())
    time.sleep(60)
pids = b""
while len(pids.split()) < 2 or not pids.endswith(b" "):
    pids += os.read(r, 100)
note("family", [os.getpgid(0), [os.getpid(), *map(int, pids.split())]])
"""
# The selection child leads the group and session it was started in, and is uv's parent.
# Anything else, or the tests' own group, is left alone.
KILL_CHILD = f"""
child = os.getpgrp()
if child == os.getsid(0) == os.getppid() and child != {os.getpgrp()}:
    os.kill(child, signal.SIGKILL)
time.sleep(60)
"""


def _how_it_ended(process: subprocess.Popen[bytes], seconds: float = 5.0) -> tuple[int, int] | None:
    """How `process` ended, by itself or by a signal, without reaping it."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        ended = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        if ended is not None:
            return ended.si_code, ended.si_status
        time.sleep(0.02)
    return None


@pytest.mark.parametrize(
    ("ending", "limits", "reason"),
    [
        ("time.sleep(60)", {"seconds": 1.0}, "time_limit"),
        ("print('x' * 300_000, flush=True); time.sleep(60)", {"export_bytes": 9}, "output_limit"),
        ("os.kill(os.getpid(), signal.SIGSEGV)", {}, "failed"),
        (KILL_CHILD, {}, "failed"),
    ],
    ids=["timeout", "too much output", "uv crashed", "child killed"],
)
def test_no_process_of_the_group_is_left(fake_uv, tmp_path, monkeypatch, ending, limits, reason):
    ended = []
    kill_group = wheel_selection._kill_group

    def watched(process):
        # Before the Controller kills the group, which would end the child the same way.
        if ending == KILL_CHILD:
            ended.append(_how_it_ended(process))
        return kill_group(process)

    monkeypatch.setattr(wheel_selection, "_kill_group", watched)
    uv = fake_uv(FAMILY + ending)
    assert _reason(uv, replace(FAST, **limits)) == reason
    if ending == KILL_CHILD:
        assert ended == [(os.CLD_KILLED, signal.SIGKILL)]
    group, pids = _read(tmp_path, "family")
    assert group != os.getpgid(0)
    _assert_group_gone(group, pids)


def test_no_process_is_left_after_success(fake_uv, tmp_path):
    uv = fake_uv(
        FAMILY.replace("time.sleep(60)", "os.close(1); os.close(2); time.sleep(60)") + "print(GOOD)"
    )
    assert len(_select(uv)) == 1
    _assert_group_gone(*_read(tmp_path, "family"))


@pytest.mark.parametrize("body", ["while True: pass", "time.sleep(60)"], ids=["busy", "asleep"])
@pytest.mark.parametrize("child", [False, True], ids=["child alive", "child killed too"])
def test_uv_ends_after_the_controller_died(fake_uv, tmp_path, body, child):
    uv = fake_uv(
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "note('family', [os.getpgid(0), [os.getpid(), os.getppid()]])\n" + body
    )
    root = tmp_path / "selections"
    root.mkdir(exist_ok=True)
    code = (
        "import tempfile, types\n"
        "import nest.wheel_selection as ws\n"
        "class TD(tempfile.TemporaryDirectory):\n"
        "    def __init__(self, *a, **k):\n"
        f"        k['dir'] = {str(root)!r}\n"
        "        k['delete'] = False\n"
        "        super().__init__(*a, **k)\n"
        "ws.tempfile = types.SimpleNamespace(TemporaryDirectory=TD)\n"
        f"ws.WheelSelector(uv={uv!r}, limits=ws.SelectionLimits(seconds=1)).select("
        f"{PYPROJECT!r}, {LOCK!r}, 'x86_64', user=1)"
    )
    controller = subprocess.Popen([sys.executable, "-c", code])
    group, pids = _read(tmp_path, "family")
    # uv's parent is the group's leader, the selection child. Had that died already, it
    # would be a process outside this test, which must get no signal.
    assert pids[1] == group != os.getpgrp()
    if child:
        os.kill(pids[1], signal.SIGKILL)
    controller.kill()
    controller.wait()
    assert child or _alive(pids[0])
    _assert_group_gone(group, pids, seconds=8)


# Slots ---------------------------------------------------------------------------


def test_one_selection_per_user_and_a_few_overall(fake_uv, tmp_path):
    uv = fake_uv("""
        note(f"run-{os.getpid()}", 1)
        end = time.monotonic() + 60
        while not os.path.exists(f"{out}/go"):
            if time.monotonic() > end or not os.path.isdir(out): sys.exit(1)
            time.sleep(0.02)
        print(GOOD)
    """)
    selector = WheelSelector(uv=uv, limits=replace(FAST, seconds=20, wait_seconds=0.3))

    def run(user):
        return selector.select(PYPROJECT, LOCK, "x86_64", user=user)

    def started(count):
        deadline = time.monotonic() + 10
        while len(_notes(tmp_path, "run-*")) < count:
            assert time.monotonic() < deadline
            time.sleep(0.02)

    with futures.ThreadPoolExecutor(4) as pool:
        first = pool.submit(run, "a")
        started(1)
        with pytest.raises(SelectionError) as same_user:
            run("a")
        second = pool.submit(run, "b")
        started(2)
        with pytest.raises(SelectionError) as third_user:
            run("c")
        _control(tmp_path, "go")
        assert len(first.result(10)) == len(second.result(10)) == 1
    for caught in (same_user, third_user):
        assert caught.value.reason == "busy"
        assert caught.value.retryable
    # Both slots are free again.
    assert len(run("a")) == len(run("c")) == 1


def test_a_waiting_call_gets_the_slot_once_it_is_free(fake_uv, tmp_path):
    uv = fake_uv("note('ran', 1); time.sleep(0.5); print(GOOD)")
    selector = WheelSelector(uv=uv, limits=replace(FAST, seconds=10, wait_seconds=10))
    with futures.ThreadPoolExecutor(3) as pool:
        runs = [
            pool.submit(selector.select, PYPROJECT, LOCK, "x86_64", user="same") for _ in range(3)
        ]
        assert [len(r.result(30)) for r in runs] == [1, 1, 1]


@pytest.fixture
def server(fake_uv, tmp_path):
    """A gRPC server like the Controller's: one method selects, another only answers."""
    uv = fake_uv(FAMILY + "time.sleep(60)")
    selector = WheelSelector(uv=uv, limits=replace(FAST, seconds=30, wait_seconds=30, slots=1))
    ended: list[str] = []

    def select(request, context):
        try:
            selector.select(
                PYPROJECT, LOCK, "x86_64", user=request.decode(), wanted=context.is_active
            )
        except SelectionError as exc:
            ended.append(exc.reason)
        return b""

    handlers = grpc.method_handlers_generic_handler(
        "t.S",
        {
            "Select": grpc.unary_unary_rpc_method_handler(select),
            "Ping": grpc.unary_unary_rpc_method_handler(lambda request, context: b"pong"),
        },
    )
    server = grpc.server(futures.ThreadPoolExecutor(4))
    server.add_generic_rpc_handlers((handlers,))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
        yield channel, ended
    server.stop(0).wait()


def test_other_calls_are_answered_and_a_cancelled_call_frees_its_slot(server, tmp_path):
    channel, ended = server
    select, ping = channel.unary_unary("/t.S/Select"), channel.unary_unary("/t.S/Ping")

    running = select.future(b"a")
    group, pids = _read(tmp_path, "family")
    waiting = select.future(b"b")
    time.sleep(0.3)
    slowest = 0.0
    for _ in range(50):
        started = time.monotonic()
        assert ping(b"", timeout=5) == b"pong"
        slowest = max(slowest, time.monotonic() - started)
    assert slowest < 1

    # A client that leaves while it waits for the slot stops waiting.
    waiting.cancel()
    _wait_for(lambda: ended == ["cancelled"])
    assert _alive(pids[0])

    # A client that leaves while uv runs ends uv, and the next call gets the slot.
    for note in _notes(tmp_path, "family"):
        note.unlink()
    running.cancel()
    _wait_for(lambda: ended == ["cancelled", "cancelled"])
    _assert_group_gone(group, pids)
    third = select.future(b"c")
    assert _read(tmp_path, "family")[0] != group
    third.cancel()
    _wait_for(lambda: len(ended) == 3)


def test_a_client_that_disconnects_frees_its_slot(server, tmp_path):
    channel, ended = server
    # `future` keeps the call until the channel closes.
    call = channel.unary_unary("/t.S/Select").future(b"a")
    group, pids = _read(tmp_path, "family")
    channel.close()
    _wait_for(lambda: ended == ["cancelled"])
    _assert_group_gone(group, pids)
    assert call.cancelled() or call.done()


def _wait_for(condition, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


# URLs and hosts --------------------------------------------------------------------

NAME = "p0-1.0-py3-none-any.whl"


@pytest.mark.parametrize(
    ("url", "reason", "host"),
    [
        (f"http://files.pythonhosted.org/{NAME}", "url", None),
        (f"HTTPS://files.pythonhosted.org/{NAME}", "url", None),
        (f"ftp://files.pythonhosted.org/{NAME}", "url", None),
        (f"file:///etc/{NAME}", "url", None),
        (f"//files.pythonhosted.org/{NAME}", "url", None),
        (f"https://files.pythonhosted.org:8443/{NAME}", "url", None),
        (f"https://files.pythonhosted.org:x/{NAME}", "url", None),
        (f"https://files.pythonhosted.org:/{NAME}", "url", None),
        (f"https://u:canary@files.pythonhosted.org/{NAME}", "credentials", None),
        (f"https://canary@files.pythonhosted.org/{NAME}", "credentials", None),
        (f"https://files.pythonhosted.org@evil.example/{NAME}", "credentials", None),
        (f"https://files.pythonhosted.org\\@evil.example/{NAME}", "credentials", None),
        (f"https://files.pythonhosted.org./{NAME}", "host", None),
        (f"https://FILES.pythonhosted.org/{NAME}", "url", None),
        (f"https://files.pythonhosted.org.evil.example/{NAME}", "host", True),
        (f"https://evil-files.pythonhosted.org/{NAME}", "host", True),
        (f"https://169.254.169.254/{NAME}", "host", True),
        (f"https://127.0.0.1/{NAME}", "host", True),
        (f"https://localhost/{NAME}", "host", None),
        (f"https://[::1]/{NAME}", "url", None),
        (f"https://2130706433/{NAME}", "host", None),
        (f"https://f\u0131les.pythonhosted.org/{NAME}", "host", None),
        (f"{HOST}/{NAME}?canary=1", "url", None),
        (f"{HOST}/{NAME}#canary", "url", None),
        (f"{HOST}/../{NAME}", "url", None),
        (f"{HOST}/%2e%2e/{NAME}", "url", None),
        (f"{HOST}/a b/{NAME}", "url", None),
        (f"{HOST}/$(id)/{NAME}", "url", None),
        (f"{HOST}/'x'/{NAME}", "url", None),
        (f"{HOST}/a\nb/{NAME}", "url", None),
        (f"{HOST}/other-1.0-py3-none-any.whl", "url", None),
        (f"{HOST}/{'a' * 2048}/{NAME}", "url", None),
        ("", "url", None),
    ],
)
def test_urls_nest_does_not_fetch(url, reason, host):
    selector = WheelSelector(uv="/unused")
    problem, named = selector._url_problem(url, NAME)
    assert problem is not None and problem == reason
    assert (named is not None) == bool(host)
    message = str(Refusal("p0", "1.0", problem, named))
    assert "canary" not in message


def test_urls_nest_fetches():
    selector = WheelSelector({"files.pythonhosted.org", "wheels.example.org"}, uv="/unused")
    for url, name in (
        (f"{HOST}/{NAME}", NAME),
        (f"https://files.pythonhosted.org:443/{NAME}", NAME),
        ("https://wheels.example.org/t-2.0%2Bcpu-py3-none-any.whl", "t-2.0+cpu-py3-none-any.whl"),
    ):
        assert selector._url_problem(url, name) == (None, None)


@pytest.mark.parametrize("host", ["", "Files.example", "a.example/", "a b", "*.example", "a.b:443"])
def test_an_allowed_host_must_be_a_plain_name(host):
    with pytest.raises(ValueError, match="host name"):
        WheelSelector({host}, uv="/unused")


# The child's answer is checked again -------------------------------------------------


def _without(entry, key):
    return {k: v for k, v in entry.items() if k != key}


_REFUSED = {"name": "p0", "version": None, "reason": "git"}


def _entry(**changes):
    return {
        "name": "p0",
        "version": "1.0",
        "filename": NAME,
        "url": f"{HOST}/{NAME}",
        "sha256": "a" * 64,
        "size": 5,
        **changes,
    }


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "[]",
        "null",
        "{}",
        '{"wheels": []}',
        "[" * 100_000,
        {"error": "canary"},
        {"error": ["x"]},
        # Only `error`, or only `wheels` and `refused`.
        "[{}]",
        {"error": None},
        {"error": "time_limit", "wheels": [], "refused": []},
        {"error": None, "wheels": [], "refused": []},
        {"error": "time_limit", "wheels": []},
        {"error": "time_limit", "refused": []},
        {"refused": []},
        {"wheels": [], "refused": [], "more": []},
        # Both are lists: an empty string or object would read as "no wheels".
        {"wheels": {}, "refused": ""},
        *({"wheels": bad, "refused": []} for bad in ("", {}, None)),
        *({"wheels": [], "refused": bad} for bad in ("", {}, None)),
        {"wheels": [_entry(name="../x")], "refused": []},
        {"wheels": [_entry(name="P0")], "refused": []},
        {"wheels": [_entry(name="other")], "refused": []},
        {"wheels": [_entry(version="2.0")], "refused": []},
        *({"wheels": [_entry(version=v)], "refused": []} for v in (False, 0, [], {}, "", "canary")),
        {"wheels": [_entry(filename="../p0-1.0-py3-none-any.whl")], "refused": []},
        {"wheels": [_entry(filename="p0.tar.gz")], "refused": []},
        {"wheels": [_entry(sha256="a" * 63)], "refused": []},
        {"wheels": [_entry(sha256="a" * 64 + "\n")], "refused": []},
        {"wheels": [_entry(size=-1)], "refused": []},
        {"wheels": [_entry(size=True)], "refused": []},
        {"wheels": [_entry(url=None)], "refused": []},
        {"wheels": [_entry(), _entry()], "refused": []},
        {"wheels": [], "refused": [{"name": "p0", "version": None, "reason": "canary"}]},
        {"wheels": [], "refused": [{"name": "p 0", "version": None, "reason": "git"}]},
        *(
            {"wheels": [], "refused": [{"name": "p0", "version": v, "reason": "git"}]}
            for v in (False, 0, [], {})
        ),
        # Every entry has exactly its own fields.
        {"wheels": [_entry(more=1)], "refused": []},
        *({"wheels": [_without(_entry(), key)], "refused": []} for key in _entry()),
        {"wheels": [], "refused": [{**_REFUSED, "more": 1}]},
        *({"wheels": [], "refused": [_without(_REFUSED, key)]} for key in _REFUSED),
    ],
)
def test_an_invalid_answer_is_never_used(answer, caplog):
    raw = answer if isinstance(answer, str) else json.dumps(answer)
    with pytest.raises(SelectionError) as caught:
        WheelSelector(uv="/unused")._checked(raw.encode())
    assert caught.value.reason == "failed"
    assert "canary" not in str(caught.value) + caplog.text


def test_two_empty_lists_are_an_empty_selection():
    assert WheelSelector(uv="/unused")._checked(b'{"wheels": [], "refused": []}') == ()


@pytest.mark.parametrize("version", [None, "", "not a version"])
def test_a_refusal_without_a_valid_version_still_names_the_package(version):
    answer = {"wheels": [], "refused": [{"name": "p0", "version": version, "reason": "git"}]}
    with pytest.raises(UnsupportedPackagesError) as caught:
        WheelSelector(uv="/unused")._checked(json.dumps(answer).encode())
    assert [(r.name, r.version, r.reason) for r in caught.value.refusals] == [("p0", None, "git")]


def test_every_unsupported_package_is_named_at_once():
    answer = {
        "wheels": [
            _entry(),
            _entry(
                name="p1",
                filename="p1-1.0-py3-none-any.whl",
                url="https://mirror.example/p1-1.0-py3-none-any.whl",
            ),
        ],
        "refused": [
            {"name": "zed", "version": None, "reason": "git"},
            {"name": "docopt", "version": "0.6.2", "reason": "no_wheel"},
        ],
    }
    with pytest.raises(UnsupportedPackagesError) as caught:
        WheelSelector(uv="/unused")._checked(json.dumps(answer).encode())
    assert str(caught.value) == (
        "Nest can't install these packages on this Platform: "
        "docopt 0.6.2 has no usable wheel; "
        "p1 1.0 comes from a host this Platform doesn't allow (mirror.example); "
        "zed comes from Git."
    )
    assert not caught.value.retryable


def test_a_long_refusal_says_how_many_are_left():
    refusals = [Refusal(f"package-{i}", "1.0", "no_wheel") for i in range(1000)]
    error = UnsupportedPackagesError(refusals)
    assert len(str(error)) < 3100
    named = str(error).count("package-")
    assert str(error).endswith(f"; and {1000 - named} more.")
    assert len(error.refusals) == 1000


def test_every_reason_of_the_child_has_a_message():
    source = Path(selection_child.__file__).read_text()
    for reason in wheel_selection._CHILD_REFUSALS:
        assert f'"{reason}"' in source
        assert reason in wheel_selection._REFUSALS
    assert wheel_selection.RETRYABLE <= wheel_selection._MESSAGES.keys()


# The real uv -----------------------------------------------------------------------

UV = shutil.which("uv")
real_uv = pytest.mark.skipif(UV is None, reason="needs uv")


def _registry(name: str, extra: str = "", *, hashed: bool = True, pad: int = 0) -> str:
    digest = f', hash = "sha256:{"a" * 64}"' if hashed else ""
    wheels = "".join(
        f'    {{ url = "{HOST}/{name}-1.0-{tag}.whl"{digest}, size = 5 }},\n'
        for tag in (
            "py3-none-any",
            *(f"cp3{n}-cp3{n}-manylinux_2_28_x86_64" for n in range(20, 20 + pad)),
        )
    )
    return (
        f'\n[[package]]\nname = "{name}"\nversion = "1.0"\n'
        f'source = {{ registry = "https://pypi.org/simple" }}\n{extra}wheels = [\n{wheels}]\n'
    )


def _project(*names: str, packages: str = "", root: str = 'virtual = "."') -> tuple[bytes, bytes]:
    listed = ", ".join(f'"{n}"' for n in names)
    pyproject = (
        f'[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.14"\n'
        f"dependencies = [{listed}]\n"
    )
    dependencies = "".join(f'    {{ name = "{n}" }},\n' for n in names)
    lock = (
        'version = 1\nrevision = 3\nrequires-python = ">=3.14"\n\n'
        f'[[package]]\nname = "demo"\nversion = "0"\nsource = {{ {root} }}\n'
        f"dependencies = [\n{dependencies}]\n{packages}"
    )
    return pyproject.encode(), lock.encode()


def _real(pyproject: bytes, lock: bytes, limits: SelectionLimits | None = None):
    limits = limits or SelectionLimits(seconds=30)
    return WheelSelector(uv=UV, limits=limits).select(pyproject, lock, "x86_64", user="u")


@real_uv
def test_real_uv_leaves_out_nest_and_development_packages():
    pyproject, lock = _project(
        "wanted", "nest", packages=_registry("wanted") + _registry("nest") + _registry("unused")
    )
    assert [w.name for w in _real(pyproject, lock)] == ["wanted"]


@real_uv
def test_real_uv_ignores_what_a_hostile_project_asks_for(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "canary"\nversion = "1"\n')
    marker = tmp_path / "ran"
    (tmp_path / "evil.py").write_text(f"open({str(marker)!r}, 'w')\n")
    pyproject, lock = _project("wanted", packages=_registry("wanted"))
    hostile = [
        f'[tool.uv.workspace]\nmembers = ["{tmp_path}"]\n',
        '[tool.uv.workspace]\nmembers = ["../*", "../../*"]\n',
        f'[tool.uv.sources]\nwanted = {{ path = "{tmp_path}" }}\n',
        f'[tool.uv]\nrequired-version = "==0.1.0"\ncache-dir = "{tmp_path}/cache"\n',
        '[[tool.uv.index]]\nname = "x"\nurl = "https://u:canary@index.invalid/simple"\n',
        f'[build-system]\nrequires = []\nbuild-backend = "evil"\nbackend-path = ["{tmp_path}"]\n',
    ]
    for settings in hostile:
        try:
            wheels = _real(pyproject + settings.encode(), lock)
        except SelectionError as exc:
            # With Landlock, uv's walk of a workspace glob that leaves the temporary
            # directory is denied, so the lock is reported unreadable. Before Landlock
            # (and without it) uv ignored the glob.
            assert "workspace" in settings and exc.reason == "lock_unreadable", settings
            continue
        assert [w.name for w in wheels] == ["wanted"], settings
    assert not marker.exists()
    assert not (tmp_path / "cache").exists()


@real_uv
def test_real_uv_names_a_package_without_a_hash_and_fetches_nothing():
    pyproject, lock = _project(
        "bare", "wanted", packages=_registry("bare", hashed=False) + _registry("wanted")
    )
    with pytest.raises(UnsupportedPackagesError) as caught:
        _real(pyproject, lock)
    assert [(r.name, r.reason) for r in caught.value.refusals] == [("bare", "no_hash")]


@real_uv
@pytest.mark.parametrize(
    "lock",
    [
        b"canary = canary",
        b"zz = " + b"[" * 200_000 + b"]" * 200_000,
        b"\xff\xfe",
        b"",
        _project("w", packages=_registry("w").replace('"w"', '"../canary;$(id)"'))[1],
        _project("w", packages=_registry("w").replace("w-1.0", "..%2f..%2fcanary-1"))[1],
    ],
    ids=["syntax", "nesting", "encoding", "empty", "name", "wheel name"],
)
def test_real_uv_errors_never_reach_the_user_or_the_log(lock, caplog):
    with pytest.raises(SelectionError) as caught:
        _real(_project("w")[0], lock)
    assert caught.value.reason == "lock_unreadable"
    assert "canary" not in str(caught.value) + caplog.text


@real_uv
def test_real_uv_reads_a_lock_near_the_size_limit_and_needs_the_memory():
    names = [f"p{i}" for i in range(1000)]
    pyproject, lock = _project(*names, packages="".join(_registry(n, pad=40) for n in names))
    assert 7 << 20 < len(lock) < SelectionLimits().lock_bytes
    assert len(_real(pyproject, lock)) == len(names)
    with pytest.raises(SelectionError) as caught:
        _real(pyproject, lock, SelectionLimits(seconds=30, memory_bytes=160 << 20))
    assert caught.value.reason == "memory_limit"


def test_a_cancelled_call_ends_when_the_child_closed_its_output_but_still_runs(tmp_path):
    code = "import os, time; os.write(1, b'x'); os.close(1); time.sleep(60)"
    started = time.monotonic()
    with pytest.raises(SelectionError) as caught:
        wheel_selection._run_group(
            [sys.executable, "-I", "-c", code],
            tmp_path,
            replace(FAST, seconds=30.0),
            lambda: time.monotonic() < started + 1,
        )
    assert caught.value.reason == "cancelled"
    assert time.monotonic() < started + 5


def test_selection_leaves_no_threads(fake_uv):
    before = threading.active_count()
    _select(fake_uv("print(GOOD)"))
    assert threading.active_count() == before
