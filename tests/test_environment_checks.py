"""The background check whether a ready environment could be built again (#435).

Most tests use a registry in memory, so each step can fail or wait. The last ones use the
real `WheelSelector` with a fake uv, to see that no process is left.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from nest import environment_checks, selection_child, wheel_selection
from nest.db.connection import DatabaseError
from nest.environment_checks import EnvironmentChecks, Review
from nest.errors import SSHError
from nest.shared_preparation import Key
from nest.wheel_selection import (
    Refusal,
    SelectionError,
    SelectionLimits,
    UnsupportedPackagesError,
    WheelSelector,
)

PYPROJECT = b'[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.14"\n'
FILES = (PYPROJECT, b'version = 1\nrequires-python = ">=3.14"\n')
PLATFORM = uuid4()
REFUSALS = (Refusal("demo-canary", "1.0", "no_wheel"),)


def key(number: int = 0, architecture: str = "x86_64") -> Key:
    return Key(f"{number:064x}", architecture)


def until(what: Callable[[], Any], seconds: float = 10) -> Any:
    deadline = time.monotonic() + seconds
    while not (found := what()):
        assert time.monotonic() < deadline, "never happened"
        time.sleep(0.01)
    return found


class Registry:
    """`PackageRegistry`'s methods, in memory. Every environment has one result."""

    def __init__(self) -> None:
        self.links: dict[int, tuple[str, str, str]] = {}
        self.ids: dict[tuple[str, str, str], int] = {}
        self.claimed: list[int] = []
        self.results: dict[int, tuple[Refusal, ...]] = {}
        self.errors: list[Exception] = []

    def link_selection(self, attempt_id, environment_id, *, architecture, policy):
        if self.errors:
            raise self.errors.pop(0)
        row = (environment_id, architecture, policy)
        found = self.ids.setdefault(row, len(self.ids) + 1)
        self.links[attempt_id] = row
        return None if found in self.claimed or found in self.results else found

    def propose_selection(self, platform_id, environment_id, *, architecture, policy):
        assert platform_id == PLATFORM
        found = self.ids.setdefault((environment_id, architecture, policy), len(self.ids) + 1)
        return None if found in self.claimed or found in self.results else found

    def claim_selection(self, selection_id):
        if selection_id in self.claimed:
            return False
        self.claimed.append(selection_id)
        return True

    def decide_selection(self, selection_id, refusals):
        self.results[selection_id] = tuple(refusals)
        return True


class Selector:
    """Answers `answer`, once `gate` is open."""

    def __init__(self, answer: Exception | None = None) -> None:
        self.answer = answer
        self.calls: list[tuple] = []
        self.gate = threading.Event()
        self.gate.set()
        self.reached = threading.Event()

    def policy(self) -> str:
        return "d" * 64

    def select(self, pyproject_toml, uv_lock, machine, *, user, wanted):
        self.calls.append((pyproject_toml, uv_lock, machine, user))
        self.reached.set()
        while not self.gate.wait(0.01):
            if not wanted():
                raise SelectionError("cancelled")
        if self.answer is not None:
            raise self.answer
        return ()


@pytest.fixture
def make(request):
    def make(
        selector: Any = None,
        architecture=lambda name: name,
        start=True,
        clock=None,
        could_hold=lambda wheels: True,
    ):
        registry = Registry()
        checks = EnvironmentChecks(
            cast(Any, registry),
            selector if selector is not None else cast(Any, Selector()),
            architecture,
            could_hold,
            clock=clock or time.monotonic,
        )

        def stop():
            checks.close()
            assert checks.join(10)

        request.addfinalizer(stop)
        if start:
            checks.start()
        return checks, registry

    return make


def empty(checks: EnvironmentChecks) -> bool:
    return not checks._waiting


@pytest.mark.parametrize(
    ("answer", "result"),
    [
        (None, ()),
        (UnsupportedPackagesError(REFUSALS), REFUSALS),
        *(
            (SelectionError(reason), None)
            for reason in ("time_limit", "failed", "output_limit", "unavailable", "busy")
        ),
        (SelectionError("could_not_start"), None),
        (RuntimeError("unexpected"), None),
    ],
    ids=lambda value: getattr(value, "reason", None) or type(value).__name__,
)
def test_only_an_answer_about_the_lock_is_recorded(make, caplog, answer, result):
    caplog.set_level(logging.DEBUG, "nest")
    selector = Selector(answer)
    checks, registry = make(selector)
    checks.offer(1, FILES, key())
    until(lambda: registry.claimed and empty(checks))
    assert registry.results == ({} if result is None else {1: result})
    assert registry.links == {1: (key().environment_id, "x86_64", "d" * 64)}
    assert selector.calls == [(*FILES, "x86_64", "background")]
    assert "canary" not in caplog.text


@pytest.mark.parametrize("run", [True, False])
def test_wheels_over_the_stores_limits_are_no_answer(make, caplog, run):
    """The same whether a run or environment GC asked. Not an answer about the lock."""
    caplog.set_level(logging.INFO, "nest")
    asked: list = []
    checks, registry = make(could_hold=lambda wheels: bool(asked.append(wheels)))
    if run:
        checks.offer(1, FILES, key())
    else:
        checks.review(PLATFORM, reviews(1), lambda env: FILES)
    until(lambda: asked and quiet(checks) and empty(checks))
    assert (asked, registry.claimed, registry.results) == ([()], [1], {})
    assert "don't fit the store's limits" in caplog.text


def reviews(*numbers: int) -> list[Review]:
    return [Review(key(number).environment_id, "x86_64") for number in numbers]


def quiet(checks: EnvironmentChecks) -> bool:
    return empty(checks) and not checks._reviews and not checks._reviewing


def test_environments_without_a_run_are_checked_one_after_the_other(make):
    selector, read = Selector(), []
    checks, registry = make(selector)
    checks.review(PLATFORM, reviews(2, 1), lambda env: read.append(env) or FILES)
    until(lambda: quiet(checks) and len(registry.results) == 2)
    assert read == [key(2).environment_id, key(1).environment_id]
    assert selector.calls == [(*FILES, "x86_64", "background")] * 2
    assert (registry.results, registry.links) == ({1: (), 2: ()}, {})
    checks.review(PLATFORM, [Review(key(3).environment_id, "aarch64")], lambda env: FILES)
    until(lambda: quiet(checks) and len(registry.results) == 3)
    assert selector.calls.pop() == (*FILES, "aarch64", "background")
    # Decided already: its files aren't read again.
    checks.review(PLATFORM, reviews(1), lambda env: 1 / 0)
    until(lambda: quiet(checks))
    assert len(selector.calls) == 2


def test_every_run_comes_before_an_environment_without_one(make):
    selector = Selector()
    selector.gate.clear()
    checks, registry = make(selector, start=False)
    checks.review(PLATFORM, reviews(1, 2, 3), lambda env: FILES)
    checks.offer(1, FILES, key(9))
    checks.start()
    assert selector.reached.wait(10)
    assert registry.claimed == [registry.ids[key(9).environment_id, "x86_64", "d" * 64]]
    selector.reached.clear()
    selector.gate.set()
    until(lambda: quiet(checks) and len(registry.results) == 4)
    # One comes while the first of them is read: it is next.
    order: list[str] = []
    select = selector.select

    def noted(pyproject, lock, machine, *, user, wanted):
        order.append(lock.decode())
        return select(pyproject, lock, machine, user=user, wanted=wanted)

    cast(Any, selector).select = noted

    def read(env):
        if not order:
            checks.offer(2, (PYPROJECT, b"run"), key(8))
        return PYPROJECT, env[-1:].encode()

    checks.review(PLATFORM, reviews(4, 5), read)
    until(lambda: quiet(checks) and len(order) == 3)
    assert order == ["4", "run", "5"]


def test_one_without_files_is_not_the_first_again(make, caplog):
    caplog.set_level(logging.INFO, "nest")
    selector = Selector()
    checks, registry = make(selector)

    def read(env):
        assert registry.claimed
        if env == key(1).environment_id:
            return
        raise SSHError("canary-host")

    checks.review(PLATFORM, reviews(1, 2), read)
    until(lambda: len(registry.claimed) == 2 and quiet(checks))
    assert (registry.results, selector.calls) == ({}, [])
    assert "own files" in caplog.text and "canary" not in caplog.text


def test_only_so_many_are_checked_and_only_for_so_long(make, caplog):
    caplog.set_level(logging.INFO, "nest")
    now = [0.0]
    checks, registry = make(clock=lambda: now[0], start=False)
    checks.review(PLATFORM, reviews(*range(100)), lambda env: FILES)
    assert len(checks._reviews) == environment_checks.MAX_REVIEWS == 50
    read: list[str] = []

    def slow(env):
        read.append(env)
        now[0] += environment_checks.REVIEW_SECONDS / 2
        return FILES

    # What was left of the first call is forgotten.
    checks.review(PLATFORM, reviews(1, 2, 3, 4), slow)
    checks.start()
    until(lambda: quiet(checks))
    assert read == [key(1).environment_id, key(2).environment_id]
    assert "No time was left to check environments count=2" in caplog.text
    checks.review(PLATFORM, reviews(3), slow)  # The next pass has its own time.
    until(lambda: quiet(checks) and len(registry.results) == 3)


def test_the_files_of_one_without_a_run_count_in_the_limit(make):
    checks, _ = make(start=False)
    reading, go = threading.Event(), threading.Event()

    def read(env):
        reading.set()
        assert go.wait(10)
        return FILES

    checks.review(PLATFORM, reviews(1), read)
    checks.start()
    assert reading.wait(10)
    large = (b"", b"x" * (8 * 1024 * 1024))
    for attempt in range(8):
        checks.offer(attempt, large, key(attempt + 10))
    assert len(checks._waiting) == 6
    go.set()
    until(lambda: quiet(checks))


def test_close_forgets_environments_without_a_run(make):
    selector = Selector()
    selector.gate.clear()
    checks, registry = make(selector)
    checks.review(PLATFORM, reviews(1, 2), lambda env: FILES)
    assert selector.reached.wait(10)
    checks.close()
    assert checks.join(5)
    checks.review(PLATFORM, reviews(3), lambda env: FILES)
    assert not checks._reviews and registry.results == {}


def test_an_answer_of_another_uv_is_not_kept_for_one_without_a_run(make):
    selector = Selector()
    policies = iter(["d" * 64, "e" * 64])
    cast(Any, selector).policy = lambda: next(policies)
    checks, registry = make(selector)
    checks.review(PLATFORM, reviews(1), lambda env: FILES)
    until(lambda: selector.calls and quiet(checks))
    assert registry.results == {}


def test_a_run_of_a_checked_environment_is_linked_and_not_checked_again(make):
    selector = Selector()
    checks, registry = make(selector)
    checks.offer(1, FILES, key())
    until(lambda: registry.results and empty(checks))
    checks.offer(2, FILES, key())
    until(lambda: 2 in registry.links and empty(checks))
    assert len(selector.calls) == 1


def test_a_result_of_another_controller_is_not_worked_out_again(make):
    selector = Selector()
    checks, registry = make(selector, start=False)
    registry.claim_selection = lambda selection_id: False
    checks.offer(1, FILES, key())
    checks.start()
    until(lambda: 1 in registry.links and empty(checks))
    assert (selector.calls, registry.results) == ([], {})


def test_runs_are_linked_while_a_check_takes_long_only_after_it(make):
    selector = Selector()
    checks, registry = make(selector, start=False)
    for attempt in range(6):  # Three environments, two runs each.
        checks.offer(attempt, FILES, key(attempt % 3))
    selector.gate.clear()
    checks.start()
    assert selector.reached.wait(10)
    # Every link that waited was written before the first check.
    assert sorted(registry.links) == [0, 1, 2, 3, 4, 5]
    checks.offer(6, FILES, key(0))  # The environment that is being checked.
    checks.offer(7, FILES, key(3))
    assert len(checks._waiting) == 4
    selector.gate.set()
    until(lambda: empty(checks))
    assert sorted(registry.links) == list(range(8))
    assert len(selector.calls) == len(registry.results) == 4


def test_the_login_nodes_architecture_is_asked_on_the_thread(make):
    asked = []

    def architecture(name):
        asked.append((name, threading.current_thread().name))
        return name or "aarch64"

    selector = Selector()
    checks, registry = make(selector, architecture)
    checks.offer(1, FILES, key(architecture=""))
    until(lambda: registry.results)
    assert asked == [("", "nest-environment-checks")]
    assert (registry.links[1][1], selector.calls[0][2]) == ("aarch64", "aarch64")


@pytest.mark.parametrize(
    "error",
    [
        SSHError("canary-host"),
        DatabaseError("canary-db"),
        ValueError("canary"),
        RuntimeError("unexpected"),
    ],
)
@pytest.mark.parametrize("step", ["architecture", "link", "claim", "decide"])
def test_the_thread_survives_a_failure_of_any_step(make, caplog, step, error):
    failures = [error]

    def fail_once(call):
        def wrapped(*args, **kwargs):
            if failures:
                raise failures.pop()
            return call(*args, **kwargs)

        return wrapped

    checks, registry = make(
        architecture=fail_once(lambda n: n) if step == "architecture" else lambda n: n,
        start=False,
    )
    if step != "architecture":
        name = f"{step}_selection"
        setattr(registry, name, fail_once(getattr(registry, name)))
    checks.offer(1, FILES, key(1))
    checks.start()
    until(lambda: not failures and empty(checks))
    assert registry.results == {}
    checks.offer(2, FILES, key(2))
    until(lambda: registry.results and empty(checks))
    assert "canary" not in caplog.text


def test_the_limits_drop_offers_and_log_a_count_once_a_minute(make, caplog, monkeypatch):
    now = [0.0]
    checks, _ = make(start=False, clock=lambda: now[0])

    def waiting() -> tuple[int, int]:
        found = checks._waiting.values()
        return len(found), sum(len(e.attempts) for e in found)

    def lines() -> list[str]:
        return [r.getMessage() for r in caplog.records if "left out" in r.getMessage()]

    for attempt in range(environment_checks.MAX_ENVIRONMENTS + 5):
        checks.offer(attempt, FILES, key(attempt))
    assert waiting() == (100, 100)
    checks.offer(200, FILES, key(0))  # A known environment has room.
    assert waiting() == (100, 101)
    monkeypatch.setattr(environment_checks, "MAX_RUNS", 101)
    checks.offer(201, FILES, key(0))
    assert waiting() == (100, 101)
    text = "Too many environments wait for their check; runs left out="
    assert lines() == [text + "1"]
    now[0] = 59.0
    checks.offer(202, FILES, key(0))
    assert lines() == [text + "1"]
    now[0] = 60.0
    checks.offer(203, FILES, key(0))
    assert lines() == [text + "1", text + "7"]


def test_the_files_that_wait_have_a_limit_in_bytes(make):
    checks, _ = make(start=False)
    large = (b"", b"x" * (8 * 1024 * 1024))
    for attempt in range(10):
        checks.offer(attempt, large, key(attempt))
    assert len(checks._waiting) == 8
    checks.offer(10, large, key(0))  # The same files are kept once.
    checks.offer(11, FILES, key(11))
    assert len(checks._waiting) == 8


def test_an_offer_waits_for_nothing_and_never_raises(make, monkeypatch, caplog):
    selector = Selector()
    selector.gate.clear()
    checks, _ = make(selector)
    checks.offer(0, FILES, key())
    assert selector.reached.wait(10)
    started = time.monotonic()
    for attempt in range(1, 500):
        checks.offer(attempt, FILES, key(attempt % 50))
    assert time.monotonic() - started < 2
    monkeypatch.setattr(checks, "_full", lambda *a, **k: 1 / 0)
    checks.offer(1000, FILES, key())
    assert "could not be offered" in caplog.text


def test_close_forgets_what_waits_and_stops_a_check(make):
    selector = Selector()
    selector.gate.clear()
    checks, registry = make(selector)
    checks.offer(1, FILES, key(1))
    checks.offer(2, FILES, key(2))
    assert selector.reached.wait(10)
    started = time.monotonic()
    checks.close()
    assert time.monotonic() - started < 1
    assert checks.join(5)
    assert empty(checks)
    checks.offer(3, FILES, key(3))
    assert empty(checks)
    assert (registry.results, len(selector.calls)) == ({}, 1)


def test_close_before_the_start_ends_the_thread_at_once(make):
    checks, registry = make(start=False)
    checks.offer(1, FILES, key())
    checks.close()
    assert checks.join(0)
    checks.start()
    assert checks.join(5)
    assert registry.links == {}


def test_an_entry_keeps_nothing_but_numbers_and_files(make):
    checks, _ = make(start=False)
    checks.offer(1, FILES, key())
    [environment] = checks._waiting.values()
    assert vars(environment) == {"files": FILES, "attempts": [1], "selection": None}


# The policy -----------------------------------------------------------------------------


def uv(tmp_path: Path, text: str) -> str:
    path = tmp_path / "uv"
    path.write_text(f"#!/bin/sh\n{text}\n")
    path.chmod(0o755)
    return str(path)


def test_the_policy_changes_with_everything_an_answer_depends_on(tmp_path, monkeypatch):
    program = uv(tmp_path, "echo 'uv 1.2.3 (abc 2026-01-01)'")
    first = WheelSelector(["a.example", "b.example"], uv=program).policy()
    assert len(first) == 64
    assert WheelSelector(["b.example", "a.example"], uv=program).policy() == first
    seen = {first, WheelSelector(["a.example"], uv=program).policy()}
    for module, name, value in (
        (wheel_selection, "RULES", 0),
        (selection_child, "TARGET_PYTHON", (3, 15)),
        (selection_child, "TARGET_GLIBC", (2, 99)),
        (wheel_selection.packaging, "__version__", "27.0"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(module, name, value)
            seen.add(WheelSelector(["a.example", "b.example"], uv=program).policy())
    uv(tmp_path, "echo 'uv 1.2.4'")
    seen.add(WheelSelector(["a.example", "b.example"], uv=program).policy())
    assert len(seen) == 7


def test_an_environment_is_checked_again_after_uv_changed_in_place(make, tmp_path):
    program = uv(tmp_path, "echo 'uv 1.2.3'")
    selector = WheelSelector(uv=program)
    calls = []

    def select(*files, **rest):
        calls.append(files)
        if len(calls) == 2:
            raise UnsupportedPackagesError(REFUSALS)
        return ()

    cast(Any, selector).select = select
    checks, registry = make(selector)
    for attempt in (1, 2):  # The same uv: one check.
        checks.offer(attempt, FILES, key())
        until(lambda attempt=attempt: attempt in registry.links and empty(checks))
    assert (len(calls), registry.results) == (1, {1: ()})
    uv(tmp_path, "echo 'uv 1.2.4'")
    checks.offer(3, FILES, key())
    until(lambda: 3 in registry.links and empty(checks))
    assert (len(calls), registry.results) == (2, {1: (), 2: REFUSALS})
    assert registry.links[1] == registry.links[2] != registry.links[3]


def test_runs_are_dropped_while_uv_does_not_answer_and_the_next_ones_go_on(make, tmp_path, caplog):
    program = uv(tmp_path, "echo 'uv 1.2.3'")
    selector = WheelSelector(uv=program)
    cast(Any, selector).select = lambda *files, **rest: ()
    checks, registry = make(selector)
    checks.offer(1, FILES, key())
    until(lambda: registry.results and empty(checks))
    uv(tmp_path, "exit 1")
    caplog.set_level(logging.WARNING, "nest")
    checks.offer(2, FILES, key())
    until(lambda: "check failed" in caplog.text and empty(checks))
    uv(tmp_path, "echo 'uv 1.2.3'")
    checks.offer(3, FILES, key())
    until(lambda: 3 in registry.links and empty(checks))
    assert set(registry.links) == {1, 3}


def test_an_answer_is_not_recorded_when_uv_changed_after_the_link(make, tmp_path):
    program = uv(tmp_path, "echo 'uv 1.2.3'")
    selector = WheelSelector(uv=program)
    calls = []

    def select(*files, **rest):
        calls.append(files)
        if len(calls) == 1:
            uv(tmp_path, "echo 'uv 1.2.4'")
        return ()

    cast(Any, selector).select = select
    checks, registry = make(selector)
    checks.offer(1, FILES, key())
    until(lambda: registry.claimed and empty(checks))
    assert registry.results == {}
    checks.offer(2, FILES, key())
    until(lambda: registry.results and empty(checks))
    assert (len(calls), registry.results) == (2, {2: ()})


def test_a_controller_with_an_older_packaging_starts_and_has_no_policy():
    # `packaging.pylock` came with 26.0; `pyproject.toml` allows older versions.
    code = """
import logging, sys
logging.basicConfig()
sys.modules["packaging.pylock"] = None
import packaging
packaging.__version__ = "25.0"
import nest.controller
from nest.wheel_selection import SelectionError, WheelSelector
try:
    WheelSelector(uv="/bin/true").policy()
except SelectionError as exc:
    print(exc.reason)
"""
    done = subprocess.run(
        [sys.executable, "-c", code], check=False, capture_output=True, text=True, timeout=60
    )
    assert done.stdout == "unavailable\n", done.stderr
    assert "needs packaging>=26.3, and this Controller has 25.0" in done.stderr


@pytest.mark.parametrize("text", ["exit 1", "echo nonsense", "true"])
def test_without_uvs_version_there_is_no_policy(tmp_path, text):
    for program in (uv(tmp_path, text), str(tmp_path / "missing")):
        with pytest.raises(SelectionError) as caught:
            WheelSelector(uv=program).policy()
        assert caught.value.reason == "unavailable"


# Real processes ---------------------------------------------------------------------------


def slow_uv(tmp_path: Path) -> tuple[str, Callable[[], tuple[int, list[int]]]]:
    """A uv that notes its group and processes, and then hangs."""
    path = tmp_path / "uv"
    note = "family"
    path.write_text(
        f"#!{sys.executable} -IS\n"
        + textwrap.dedent(
            f"""
            import json, os, signal, sys, time
            if sys.argv[1:] == ["--version"]:
                print("uv 1.2.3")
                sys.exit()
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            out = os.path.dirname(os.environ["HOME"])
            with open(out + "/new", "w") as f:
                f.write(json.dumps([os.getpgid(0), [os.getpid(), os.getppid()]]))
            os.rename(out + "/new", out + "/{note}")
            time.sleep(60)
            """
        )
    )
    path.chmod(0o755)

    def family() -> tuple[int, list[int]]:
        [found] = until(lambda: list(tmp_path.glob(f"tmp/nest-select-*/{note}")), 20)
        group, pids = json.loads(found.read_text())
        return group, pids

    return str(path), family


def alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    except OSError:
        return False
    return state != "Z"


@pytest.fixture
def selections(tmp_path, monkeypatch):
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(wheel_selection.tempfile, "tempdir", str(tmp_path / "tmp"))
    return tmp_path


def test_close_during_a_check_leaves_no_process(make, selections):
    program, family = slow_uv(selections)
    limits = SelectionLimits(extra_processes=2000)
    checks, registry = make(WheelSelector(uv=program, limits=limits))
    checks.offer(1, FILES, key())
    group, pids = family()
    assert group != os.getpgrp() and all(map(alive, pids))
    checks.close()
    assert checks.join(5)
    # The kernel needs a moment to end what was killed.
    until(lambda: not any(map(alive, pids)), 10)
    assert list((selections / "tmp").iterdir()) == []
    assert (registry.claimed, registry.results) == ([1], {})


def test_no_process_is_left_when_the_controller_ends_before_the_check(selections):
    program, family = slow_uv(selections)
    # A Controller whose thread doesn't get to stop its check within the time of `join`.
    code = textwrap.dedent(
        f"""
        import tempfile, threading, time
        tempfile.tempdir = {str(selections / "tmp")!r}
        from nest import wheel_selection
        from nest.environment_checks import EnvironmentChecks
        from nest.shared_preparation import Key

        class Registry:
            link_selection = lambda self, *args, **kwargs: 1
            claim_selection = lambda self, selection_id: True

        wheel_selection._read_output = lambda *args, **kwargs: time.sleep(60)
        limits = wheel_selection.SelectionLimits(seconds=2, extra_processes=2000)
        selector = wheel_selection.WheelSelector(uv={program!r}, limits=limits)
        checks = EnvironmentChecks(Registry(), selector, lambda name: name, bool)
        checks.start()
        checks.offer(1, {FILES!r}, Key("0" * 64, "x86_64"))
        input()
        checks.close()
        print(checks.join(0.2), flush=True)
        """
    )
    controller = subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        group, pids = family()
        # The selection child leads the group, a session of its own.
        assert pids[1] == group != os.getpgrp()
        answer, _ = controller.communicate("\n", timeout=20)
        assert (answer.strip(), controller.returncode) == ("False", 0)
        until(lambda: not any(map(alive, pids)), 10)
    finally:
        if controller.poll() is None:
            controller.send_signal(signal.SIGKILL)
            controller.wait()
