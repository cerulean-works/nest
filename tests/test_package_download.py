"""The loop that fills a wheel store (#435): `package_download.py`.

Most tests script the store's answers and use a clock of their own. The last ones run the
real login-node script, as `test_wheel_store.py` does.
"""

from __future__ import annotations

import hashlib
import shutil
import threading
import time
from collections.abc import Callable
from typing import Any, cast
from uuid import uuid4

import pytest
from test_wheel_store import DATA, SYSTEM, Node, _wheel, certificate, node, other, server

from nest import package_download
from nest.db.connection import DatabaseError
from nest.db.packages import DownloadProgress, PackageRegistry
from nest.errors import SSHError, SSHTimeoutError
from nest.package_download import (
    Downloaded,
    DownloadFailed,
    DownloadStopped,
    PackageDownloader,
    Turns,
)
from nest.wheel_store import FetchResult, StoreState, WheelStore, WheelStoreError, wheel_list

__all__ = ["certificate", "node", "other", "server"]  # Fixtures.

SIZE = len(DATA)
CUT = SSHTimeoutError("cut off")


def says(reason: str, **fields: str) -> WheelStoreError:
    return WheelStoreError(reason, fields)


HASH, SHORT = says("damaged", rule="hash"), says("damaged", rule="size")
GONE = says("missing", what="partial")


def part(gained: int = 0) -> FetchResult:
    return FetchResult("partial", gained, gained)


COMPLETE, PRESENT = FetchResult("complete", SIZE, SIZE), FetchResult("present", SIZE, 0)


class Marks:
    """The registry's marks, in memory."""

    def __init__(self, *marked: str):
        self.numbers = {sha256: 7 for sha256 in marked}
        self.failures = 0
        self.calls = 0

    def marks(self, platform_id, wheels):
        self.calls += 1
        if self.failures:
            self.failures -= 1
            raise DatabaseError("away")
        return {w: self.numbers[w] for w in wheels if w in self.numbers}

    def clear_mark(self, platform_id, wheel, mark):
        if self.numbers.get(wheel) != mark:
            return False
        del self.numbers[wheel]
        return True


class Script:
    """A store that gives the listed answers for one wheel, in order. A wheel is present
    after a `verify` that returned a size, or as `present` says."""

    max_wheel_bytes = 10 * SIZE

    def __init__(self, present: bool = False, **answers: Any):
        self.answers = answers
        self.present = present
        self.log: list[str] = []
        self.sizes: list[int | None] = []
        self.checks: list[str | None] = []
        self.on: Callable[[str], None] = lambda step: None

    def _next(self, step: str) -> Any:
        self.log.append(step)
        self.on(step)
        answer = self.answers[step].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def prepare(self, wheels):
        self.log.append("prepare")
        self.on("prepare")
        if self.answers.get("prepare"):
            answer = self.answers["prepare"].pop(0)
            if isinstance(answer, Exception):
                raise answer
            self.present = answer
        return StoreState(0, 10**12, (self.present,) * len(wheels))

    def fetch(self, wheel):
        found = self._next("fetch")
        self.present = self.present or found.state == "present"
        return found

    def verify(self, wheel, *, check=None):
        self.sizes.append(wheel.size)
        self.checks.append(check)
        size = self._next("verify")
        self.present = True
        return size

    def write_list(self, wheels):
        self.log.append("list")
        self.on("list")
        if self.answers.get("list"):
            raise self.answers["list"].pop(0)
        return wheel_list(wheels)[0]


class Run:
    """One download with a clock that only its own pauses move."""

    def __init__(self, store: Any, marks: Marks | None = None, wheel=None, wheels=None):
        self.wheels = wheels if wheels is not None else [wheel or _wheel()]
        self.store, self.marks = store, marks or Marks()
        self.now = 0.0
        self.progress: list[DownloadProgress] = []
        self.begun: list[tuple[Any, ...]] = []
        self.ages: list[float] = []
        self.begin_answer = True
        self.stop_after: int | None = None
        self.turns = Turns()
        self.downloader = PackageDownloader(
            cast(WheelStore, store),
            cast(PackageRegistry, self.marks),
            uuid4(),
            self.turns,
            clock=lambda: self.now,
            sleep=self.sleep,
        )

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def begin(self, *values: Any) -> bool:
        self.begun.append(values)
        return self.begin_answer

    def wanted(self, age: float) -> bool:
        self.ages.append(age)
        return self.stop_after is None or len(self.ages) <= self.stop_after

    def run(self) -> Downloaded:
        self.gains: list[tuple[str, int]] = []
        try:
            return self.downloader.run(
                self.wheels,
                begin=self.begin,
                wanted=self.wanted,
                progress=self.progress.append,
                gained=lambda wheel, size: self.gains.append((wheel.sha256, size)),
            )
        finally:
            assert not self.turns._queue, "a turn was not given back"

    def fails(self) -> str:
        with pytest.raises(DownloadFailed) as caught:
            self.run()
        assert set(caught.value.wheels) <= {w.sha256 for w in self.wheels}
        return caught.value.reason


# The usual way ---------------------------------------------------------------------


def test_slices_a_check_and_the_list():
    store = Script(fetch=[part(5), part(7), COMPLETE], verify=[SIZE])
    run = Run(store)
    done = run.run()
    wheel = run.wheels[0]
    assert store.log == ["prepare", "fetch", "fetch", "fetch", "verify", "prepare", "list"]
    assert run.begun == [(done.list_sha256, [wheel.sha256], SIZE)]
    assert done.fetched == ((wheel, 12 + SIZE),)
    assert run.gains == [(wheel.sha256, size) for size in (5, 7, SIZE)]
    phases = [p.phase for p in run.progress]
    assert phases[0] == "waiting" and phases[-1] == "checking" and run.now == 0


def test_the_bytes_of_a_download_that_fails_are_told_too():
    run = Run(Script(fetch=[part(5), says("store_full")]))
    assert run.fails() == "store_full"
    assert run.gains == [(run.wheels[0].sha256, 5)]


def test_a_store_that_has_everything_only_gets_the_list():
    store = Script(present=True)
    assert Run(store).run().fetched == ()
    assert store.log == ["prepare", "list"]
    empty = Run(Script(), wheels=[])
    assert empty.run().list_sha256 == hashlib.sha256(b"").hexdigest()
    assert empty.begun[0][1:] == ([], 0)


def test_the_store_is_not_touched_when_no_run_got_the_list():
    run = Run(Script())
    run.begin_answer = False
    with pytest.raises(DownloadStopped):
        run.run()
    assert run.store.log == [] and run.marks.calls == 0


def test_an_unknown_size_makes_the_total_unknown():
    other = _wheel(b"o", "other-1.0-py3-none-any.whl")
    run = Run(Script(present=True), wheels=[_wheel(size=None), other])
    run.run()
    assert run.begun[0][2] is None


# Answers and what they lead to ----------------------------------------------------------

ENDS = [
    ("no progress", {"fetch": [part()] * 5}, "no_progress"),
    ("cut off slices", {"fetch": [CUT] * 5}, "no_progress"),
    ("server error", {"fetch": [says("http_status", code="503")] * 5}, "no_progress"),
    ("not found", {"fetch": [says("http_status", code="404")]}, "refused"),
    ("redirect", {"fetch": [says("http_status", code="302")]}, "refused"),
    ("bad certificate", {"fetch": [says("tls", curl="60")]}, "refused"),
    ("handshakes", {"fetch": [says("tls", curl="35")] * 5}, "no_progress"),
    ("server sends more", {"fetch": [says("too_large")]}, "wrong_size"),
    ("server sends less", {"fetch": [SHORT]}, "wrong_size"),
    ("full", {"fetch": [says("store_full")]}, "store_full"),
    ("unsafe", {"fetch": [says("unsafe", rule="mode", what="store")]}, "store_unusable"),
    ("tool", {"fetch": [says("tool_failed", tool="curl")]}, "store_unusable"),
    ("store gone", {"fetch": [says("missing", what="parent")]}, "store_unusable"),
    ("no store", {"prepare": [says("missing", what="parent")]}, "store_unusable"),
    ("no login node", {"prepare": [SSHError("x")] * 5}, "no_progress"),
    ("wrong hash twice", {"fetch": [COMPLETE] * 2, "verify": [HASH] * 2}, "damaged"),
    ("lock's size", {"fetch": [COMPLETE], "verify": [says("wrong_size")]}, "wrong_size"),
    ("slow checks", {"fetch": [COMPLETE] * 3, "verify": [CUT] * 3}, "check_timeout"),
    ("flapping", {"fetch": [COMPLETE] * 5, "verify": [GONE] * 5}, "no_progress"),
    ("list full", {"prepare": [True], "list": [says("store_full")]}, "store_full"),
]


@pytest.mark.parametrize(("answers", "reason"), [e[1:] for e in ENDS], ids=[e[0] for e in ENDS])
def test_an_answer_that_ends_the_download(answers, reason):
    script: dict[str, Any] = {step: list(given) for step, given in answers.items()}
    store = Script(**script)
    assert Run(store).fails() == reason
    assert not any(store.answers.values()), "it ended too early"


def test_the_operators_limit_is_not_the_locks_size():
    big = _wheel(size=Script.max_wheel_bytes + 1)
    for wheel in (_wheel(size=None), big):
        assert Run(Script(fetch=[says("too_large")]), wheel=wheel).fails() == "too_large"


GOES_ON = [
    ("progress resets the count", {"fetch": [*[part()] * 4, part(1), *[part()] * 4, COMPLETE]}),
    ("a passing error", {"fetch": [says("http_status", code="429"), CUT, COMPLETE]}),
    ("one wrong hash", {"fetch": [COMPLETE, COMPLETE], "verify": [HASH, SIZE]}),
    ("another login node", {"fetch": [COMPLETE, COMPLETE], "verify": [GONE, SIZE]}),
    ("changed while checked", {"fetch": [COMPLETE, COMPLETE], "verify": [says("changed"), SIZE]}),
    ("two slow checks", {"fetch": [COMPLETE] * 3, "verify": [CUT, CUT, SIZE]}),
    ("a check that finished alone", {"fetch": [COMPLETE, PRESENT], "verify": [CUT]}),
    ("no answer", {"fetch": [says("no_answer"), COMPLETE]}),
    ("a list that was cut off", {"fetch": [COMPLETE], "list": [CUT, says("changed")]}),
]


@pytest.mark.parametrize("answers", [g[1] for g in GOES_ON], ids=[g[0] for g in GOES_ON])
def test_an_answer_that_does_not_end_the_download(answers):
    script: dict[str, Any] = {step: list(given) for step, given in answers.items()}
    script.setdefault("verify", [SIZE])
    store = Script(**script)
    Run(store).run()
    assert store.log[-1] == "list" and not any(store.answers.values())


def test_a_busy_store_is_asked_again_for_twenty_minutes():
    run = Run(Script(fetch=[*[says("busy")] * 9, COMPLETE], verify=[says("busy"), SIZE]))
    run.run()
    assert run.now == 2 + 4 + 8 + 6 * 15 + 2
    run = Run(Script(fetch=[says("busy")] * 1000))
    assert run.fails() == "store_busy"
    assert 1200 <= run.now <= 1215


def test_a_wheel_that_keeps_disappearing_ends_the_download():
    store = Script(prepare=[False] * 3, fetch=[PRESENT] * 3)
    assert Run(store).fails() == "store_busy"


# Marked wheels -------------------------------------------------------------------------


def _marked(store: Script, wheel=None) -> Run:
    wheel = wheel or _wheel()
    return Run(store, Marks(wheel.sha256), wheel=wheel)


def test_a_marked_wheel_is_checked_although_it_is_there():
    store = Script(present=True, verify=[SIZE])
    run = _marked(store)
    assert run.run().fetched == ()
    assert store.log == ["prepare", "verify", "prepare", "list"]
    assert run.marks.numbers == {}


def test_a_damaged_marked_wheel_is_downloaded_once_more():
    run = _marked(Script(present=True, verify=[HASH, SIZE], fetch=[COMPLETE]))
    assert len(run.run().fetched) == 1
    assert run.marks.numbers == {}


def test_a_mark_made_during_the_check_is_followed_by_another_check():
    store = Script(present=True, verify=[SIZE, SIZE])
    run = _marked(store)
    sha256 = run.wheels[0].sha256

    def mark_again(step):
        if step == "verify" and store.log.count("verify") == 1:
            run.marks.numbers[sha256] = 8

    store.on = mark_again
    run.run()
    assert store.log.count("verify") == 2 and run.marks.numbers == {}


@pytest.mark.parametrize("verify", [[SIZE], [CUT, SIZE]])
def test_a_wrong_size_in_the_lock_clears_the_mark_of_a_good_wheel(verify):
    store = Script(present=True, verify=list(verify))
    run = _marked(store, _wheel(size=SIZE + 1))
    assert run.fails() == "wrong_size"
    assert run.marks.numbers == {}
    assert store.sizes == [None] * len(store.sizes)


def test_a_marked_wheel_found_right_after_a_download_clears_its_mark():
    """Another node stored it meanwhile, and the lock's size is wrong."""
    run = _marked(
        Script(fetch=[COMPLETE], verify=[GONE, says("wrong_size")]), _wheel(size=SIZE + 1)
    )
    assert run.fails() == "wrong_size"
    assert run.marks.numbers == {}


SLOW = [
    ("asked again", [CUT, SIZE], [], None, 0),
    ("third time", [CUT, CUT, SIZE], [], None, 0),
    ("never", [CUT, CUT, CUT], [], "check_timeout", 0),
    ("busy meanwhile", [CUT, says("busy"), SIZE], [], None, 0),
    ("changed meanwhile", [says("changed"), CUT, SIZE], [], None, 0),
    ("removed by the check", [CUT, GONE, SIZE], [COMPLETE], None, 1),
    ("damaged", [CUT, HASH, SIZE], [COMPLETE], None, 1),
    ("the download's check too", [GONE, CUT, SIZE], [COMPLETE, PRESENT], None, 1),
    ("it never ends", [GONE, CUT, CUT, CUT], [COMPLETE, PRESENT, PRESENT], "check_timeout", 1),
    ("it finds damage", [GONE, CUT, HASH, SIZE], [COMPLETE, PRESENT, COMPLETE], None, 1),
]


@pytest.mark.parametrize(
    ("verify", "fetch", "reason", "fetched"), [s[1:] for s in SLOW], ids=[s[0] for s in SLOW]
)
def test_a_marked_wheel_whose_check_is_cut_off(verify, fetch, reason, fetched):
    store = Script(present=True, verify=list(verify), fetch=list(fetch))
    run = _marked(store)
    if reason is not None:
        assert run.fails() == reason
        assert run.marks.numbers, "a wheel nobody checked keeps its mark"
    else:
        assert len(run.run().fetched) == fetched
        assert run.marks.numbers == {}
    assert not any(store.answers.values())


def test_a_check_keeps_its_id_and_the_next_one_gets_another():
    # The stored wheel, the download after it, and the next look after a new mark.
    store = Script(present=True, verify=[CUT, GONE, CUT, SIZE, CUT, SIZE], fetch=[COMPLETE] * 2)
    run = _marked(store)

    def mark_again(step):
        if store.log.count("verify") == 4 and step == "verify":
            run.marks.numbers[run.wheels[0].sha256] = 8

    store.on = mark_again
    run.run()
    a, b, c = store.checks[0], store.checks[2], store.checks[4]
    assert store.checks == [a, a, b, b, c, c]
    assert None not in (a, b, c) and len({a, b, c}) == 3


def test_a_check_of_an_unmarked_wheel_has_no_id():
    store = Script(fetch=[COMPLETE, COMPLETE], verify=[CUT, SIZE])
    Run(store).run()
    assert store.checks == [None, None]


def test_a_marked_wheel_that_appears_meanwhile_is_checked_too():
    """Another Controller stored it, perhaps after a check older than the mark."""
    store = Script(verify=[GONE, SIZE], fetch=[PRESENT])
    run = _marked(store)
    run.run()
    assert store.log == ["prepare", "verify", "fetch", "verify", "prepare", "list"]
    assert run.marks.numbers == {}
    run = _marked(Script(verify=[GONE] * 3, fetch=[PRESENT] * 3))
    assert run.fails() == "store_busy" and run.marks.numbers


# Who still waits, turns and the database ---------------------------------------------------


def test_every_step_asks_the_database_and_pauses_accept_an_older_answer():
    store = Script(fetch=[part(), says("busy"), COMPLETE], verify=[SIZE])
    run = Run(store)
    asked: list[bool] = []
    store.on = lambda step: asked.append(run.ages[-1] == 0)
    run.run()
    assert len(asked) == len(store.log) and all(asked)
    assert set(run.ages) == {0, package_download.PAUSE_AGE}
    assert package_download.PAUSE_AGE <= 15


def test_nothing_runs_once_nobody_waits():
    """The last run leaves at every point where the loop asks."""

    def script() -> Script:
        return Script(
            present=True,
            verify=[CUT, says("busy"), HASH, SIZE],
            fetch=[part(), COMPLETE],
        )

    whole = _marked(script())
    whole.run()
    for count in range(len(whole.ages)):
        run = _marked(script())
        run.stop_after = count
        steps: list[int] = []
        run.store.on = lambda step, run=run, steps=steps: steps.append(len(run.ages))
        with pytest.raises(DownloadStopped):
            run.run()
        assert all(asked <= count for asked in steps), count
    assert len(whole.ages) > 20


@pytest.mark.parametrize("failures", [4, 5])
def test_a_database_that_is_away(failures):
    run = Run(Script(present=True))
    run.marks.failures = failures
    if failures < package_download.DATABASE_TRIES:
        run.run()
    else:
        with pytest.raises(DatabaseError):
            run.run()
        assert run.store.log == ["prepare"]


def test_no_step_starts_while_the_database_cannot_say_who_waits():
    run = Run(Script(present=True))

    def wanted(age: float) -> bool:
        if age == 0:
            raise DatabaseError("away")
        return True

    run.wanted = wanted
    with pytest.raises(DatabaseError):
        run.run()
    assert run.store.log == []


def test_turns_go_in_order_and_a_wait_can_end():
    turns, order = Turns(), []
    entered, leave = threading.Event(), threading.Event()

    def first():
        with turns.turn(lambda age: True):
            entered.set()
            leave.wait(20)
            order.append("first")

    def later(name: str):
        with turns.turn(lambda age: True):
            order.append(name)

    threads = [threading.Thread(target=first)]
    threads[0].start()
    entered.wait(20)
    for name in ("second", "third"):
        threads.append(threading.Thread(target=later, args=(name,)))
        threads[-1].start()
        while len(turns._queue) < len(threads):
            pass
    with pytest.raises(DownloadStopped), turns.turn(lambda age: False):
        pass
    leave.set()
    for thread in threads:
        thread.join(20)
    assert order == ["first", "second", "third"] and not turns._queue


def test_no_text_of_a_step_reaches_the_failure():
    store = Script(fetch=[SSHError("canary login.example /secret")] * 5)
    with pytest.raises(DownloadFailed) as caught:
        Run(store).run()
    assert "canary" not in f"{caught.value!r} {caught.value}"
    assert caught.value.__cause__ is None or "canary" not in repr(caught.value.__cause__)


# The real script ---------------------------------------------------------------------------


def _real(node: Node, *wheels, marks: Marks | None = None) -> Run:
    return Run(node.store, marks, wheels=list(wheels))


def test_the_real_store_is_filled_and_resumed(node):
    wheel = node.serve(_wheel())
    other = node.serve(_wheel(b"other", "other-1.0-py3-none-any.whl"), b"other")
    node.server.mode = "cut"
    run = _real(node, wheel, other)
    original = run.sleep

    def healed(seconds: float) -> None:
        node.server.mode = ""
        original(seconds)

    run.downloader.sleep = healed
    done = run.run()
    assert (node.path / "lists" / done.list_sha256).exists()
    assert node.final(wheel).read_bytes() == DATA
    assert sum(size for _, size in done.fetched) == SIZE + 5
    assert _real(node, wheel, other).run().fetched == ()


@pytest.mark.parametrize("size", [SIZE, SIZE + 1, SIZE - 1, None])
@pytest.mark.parametrize("cut", [1, 2, 3])
def test_a_real_check_that_is_cut_off(node, monkeypatch, size, cut):
    """SSH is given up before the check begins, so nothing finishes by itself."""
    wheel = node.serve(_wheel(size=size))
    node.download(node.serve(_wheel()))
    marks, left, real = Marks(wheel.sha256), [cut], node.store.verify

    def verify(asked, *, check=None):
        if left[0]:
            left[0] -= 1
            raise SSHTimeoutError("cut off")
        return real(asked, check=check)

    monkeypatch.setattr(node.store, "verify", verify)
    run = _real(node, wheel, marks=marks)
    if cut == 3:
        assert run.fails() == "check_timeout"
        assert marks.numbers and node.final(wheel).exists()
    else:
        if size in (SIZE, None):
            assert run.run().fetched == ()
        else:
            assert run.fails() == "wrong_size"
        assert node.final(wheel).read_bytes() == DATA and marks.numbers == {}
    assert [r for _, r in node.server.requests] == [None]


@pytest.mark.parametrize("good", [True, False])
@pytest.mark.parametrize("size", [SIZE, SIZE + 1])
def test_a_real_marked_wheel(node, good, size):
    wheel = node.serve(_wheel(size=size))
    node.download(node.serve(_wheel()))
    if not good:
        node.final(wheel).chmod(0o600)
        node.final(wheel).write_bytes(b"\xff" + DATA[1:])
    marks = Marks(wheel.sha256)
    run = _real(node, wheel, marks=marks)
    if size == SIZE:
        run.run()
        assert node.final(wheel).read_bytes() == DATA and marks.numbers == {}
    else:
        assert run.fails() == "wrong_size"
        # A good wheel stays for the other runs, and nobody has to check it again.
        assert node.final(wheel).exists() == good
        assert (marks.numbers == {}) == good
    node.assert_no_bad_wheel()


@pytest.mark.parametrize("download", [False, True])
def test_an_older_check_on_another_node_does_not_clear_the_mark(node, other, download):
    """It stops between its hash and the final name, and goes on after this run's check was
    cut off. The wheel is there then, but this run's check has not said so."""
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    if not download:
        node.final(wheel).write_bytes(b"\xff" + DATA[1:])
    other.partial(wheel, "other-node").write_bytes(DATA)
    hashed, go = other.tools / "hashed", other.tools / "go"
    real = shutil.which("ln", path=SYSTEM)
    other.tool(
        "ln", f'touch {hashed}; while [[ ! -e {go} ]]; do sleep 0.02; done; exec {real} "$@"'
    )
    older = threading.Thread(target=lambda: other.store.verify(wheel))
    older.start()
    deadline = time.monotonic() + 20
    while not hashed.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    marks, verify = Marks(wheel.sha256), node.store.verify
    cut: list[str | None] = []

    def cut_off(asked, *, check=None):
        if not download or node.partial(wheel).exists():
            if not cut and not download:
                with pytest.raises(WheelStoreError):  # It ends on the node, unheard.
                    verify(asked, check=check)
            go.touch()
            older.join(20)
            cut.append(check)
            raise SSHTimeoutError("cut off")
        return verify(asked, check=check)

    node.store.verify = cut_off
    run = _real(node, wheel, marks=marks)
    assert run.fails() == "check_timeout"
    assert node.store.prepare([wheel]).present == (True,)
    assert marks.numbers, "the mark must stay"
    assert len(cut) == package_download.CHECK_TRIES and len(set(cut)) == 1
    node.store.verify = verify
    assert _real(node, wheel, marks=marks).run().fetched == () and marks.numbers == {}
