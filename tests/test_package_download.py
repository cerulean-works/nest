"""The loop that fills a wheel store (#435): `package_download.py`.

Most tests script the store's answers and use a clock of their own. The last ones run the
real login-node script, as `test_wheel_store.py` does.
"""

from __future__ import annotations

import hashlib
import shutil
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from test_wheel_store import DATA, SYSTEM, Node, _hold, _wheel, certificate, node, other, server

from nest import package_download
from nest.db.connection import DatabaseError
from nest.db.packages import DownloadProgress, PackageRegistry
from nest.errors import SSHError, SSHTimeoutError
from nest.package_download import (
    Downloaded,
    DownloadFailed,
    DownloadStopped,
    PackageDownloader,
    Space,
    Turns,
)
from nest.wheel_selection import Wheel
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
    max_store_bytes = 10**12

    def __init__(self, present: bool = False, **answers: Any):
        self.answers = answers
        self.present = present
        self.log: list[str] = []
        self.sizes: list[int | None] = []
        self.checks: list[str | None] = []
        self.on: Callable[[str], None] = lambda step: None

    too_large = WheelStore.too_large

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
            if isinstance(answer, StoreState):
                return answer
            self.present = answer
        return StoreState(0, 10**12, (self.present,) * len(wheels), (0,) * len(wheels))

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
    ("tool", {"fetch": [says("tool_failed", tool="curl")] * 3}, "store_unusable"),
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


@pytest.mark.parametrize(
    ("sizes", "fits"),
    [
        ((), True),
        ((SIZE,), True),
        ((10 * SIZE,), True),
        ((10 * SIZE + 1,), False),
        ((SIZE, 10 * SIZE + 1), False),
        ((None,), False),
        ((SIZE, None), False),
        ((10 * SIZE, 5 * SIZE), True),
        ((10 * SIZE, 5 * SIZE + 1), False),
    ],
)
def test_what_an_empty_store_could_hold(sizes, fits):
    store = Script()
    wheels = [
        _wheel(bytes([i]) * SIZE, f"demo{i}-1.0-py3-none-any.whl", size=size)
        for i, size in enumerate(sizes)
    ]
    owner = PackageDownloader(
        cast(Any, store), cast(Any, None), uuid4(), Turns(), space=Space(15 * SIZE)
    )
    assert owner.could_hold(wheels) is fits
    # The same file twice is stored once.
    assert owner.could_hold(wheels * 2) is fits
    assert store.log == []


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


@pytest.mark.parametrize("step", ["prepare", "fetch", "verify", "list"])
def test_a_tool_that_fails_twice_ends_nothing(step):
    failing = [says("tool_failed", tool="find")] * 2
    answers: dict[str, Any] = {"prepare": [False], "fetch": [COMPLETE], "verify": [SIZE]}
    answers[step] = [*failing, *answers.get(step, [])]
    run = Run(Script(False, **answers))
    run.run()
    assert run.store.log.count(step) >= 3 and run.now == 2 + 4


@pytest.mark.parametrize("step", ["prepare", "fetch", "verify", "list"])
@pytest.mark.parametrize(
    ("answer", "tries"),
    [
        (says("tool_failed", tool="find"), 3),
        (says("tool_failed", tool="finalname"), 1),
        (says("unsafe", rule="platform", what="marker"), 1),
        (says("missing", what="marker"), 1),
    ],
    ids=["tool", "finalname", "unsafe", "no marker"],
)
def test_how_often_a_store_that_cannot_be_used_is_tried(step, answer, tries):
    answers: dict[str, Any] = {"fetch": [COMPLETE], "verify": [SIZE]}
    answers[step] = [answer] * 9
    store = Script(False, **answers)
    assert Run(store).fails() == "store_unusable"
    assert len(store.answers[step]) == 9 - tries


# The store's limit ----------------------------------------------------------------------

LIMIT = Script.max_store_bytes
OTHER = _wheel(b"o" * SIZE, "other-1.0-py3-none-any.whl")


def holds(*partial: int, used: int | None = 0, free: int = 10**15, present=None) -> StoreState:
    partial = partial or (0,)
    return StoreState(used, free, present or (False,) * len(partial), partial)


@pytest.mark.parametrize(
    ("state", "size", "fits"),
    [
        (holds(used=LIMIT - SIZE), SIZE, True),
        (holds(used=LIMIT - SIZE + 1), SIZE, False),
        (holds(used=LIMIT + 1), SIZE, False),
        (holds(free=SIZE), SIZE, True),
        (holds(free=SIZE - 1), SIZE, False),
        # What is there already is in `used`, and isn't needed again.
        (holds(100, used=LIMIT - SIZE + 100), SIZE, True),
        (holds(100, used=LIMIT - SIZE + 101), SIZE, False),
        (holds(100, free=SIZE - 100), SIZE, True),
        (holds(100, free=SIZE - 101), SIZE, False),
        # Only the check is missing, which adds nothing.
        (holds(SIZE, used=LIMIT + 5, free=0), SIZE, True),
        # A size nobody knows needs one byte at least.
        (holds(used=LIMIT - 1), None, True),
        (holds(used=LIMIT), None, False),
        (holds(free=0), None, False),
        (holds(50, used=LIMIT), None, False),
        # The store's size isn't known: only its own wheels and `free` count.
        (holds(used=None), SIZE, True),
        (holds(used=None), LIMIT, True),
        (holds(used=None), LIMIT + 1, False),
        (holds(100, used=None), LIMIT + 1, False),
        (holds(used=None, free=SIZE - 1), SIZE, False),
        (holds(used=None), None, True),
    ],
)
def test_whether_a_download_fits(state, size, fits):
    store = Script(prepare=[state], fetch=[COMPLETE], verify=[SIZE])
    store.max_wheel_bytes = 2 * LIMIT
    run = Run(store, wheel=_wheel(size=size))
    if fits:
        # The size in the answers is not the lock's in every case here.
        try:
            run.run()
        except DownloadFailed as error:
            # Or, for the size nobody knew, over the limit after its first slice.
            assert error.reason == ("wrong_size" if size else "store_full")
        assert "fetch" in store.log
    else:
        assert run.fails() == "store_full"
        assert store.log == ["prepare"]
    assert run.downloader.space._files == {}


def test_an_unknown_size_counts_the_runs_wheels_that_are_there():
    big = _wheel(b"b", "big-1.0-py3-none-any.whl", size=LIMIT - SIZE + 1)
    for size, reason in ((big.size, "store_full"), (LIMIT - SIZE, None)):
        store = Script(
            prepare=[holds(0, 0, used=None, present=(True, False)), True],
            fetch=[COMPLETE],
            verify=[SIZE],
        )
        run = Run(store, wheels=[replace(big, size=size), _wheel()])
        if reason:
            assert run.fails() == reason
        else:
            run.run()


def test_a_store_without_a_known_size_is_told_in_the_log(caplog):
    Run(Script(prepare=[holds(used=None), True], fetch=[COMPLETE], verify=[SIZE])).run()
    assert "size is not known" in caplog.text
    caplog.clear()
    # Not measured, because nothing is missing.
    Run(Script(prepare=[holds(used=None, present=(True,))])).run()
    assert caplog.text == ""
    assert Run(Script(prepare=[holds(used=LIMIT)])).fails() == "store_full"
    assert f"used={LIMIT} measured=yes limit={LIMIT}" in caplog.text
    caplog.clear()
    # The number that decided, and that nobody measured it now.
    state = holds(5, used=None)
    assert Run(Script(prepare=[state]), wheel=_wheel(size=LIMIT + 1)).fails() == "store_full"
    assert f"used=5 measured=no limit={LIMIT}" in caplog.text


def test_a_full_store_does_not_stop_a_run_that_has_everything():
    run = Run(Script(prepare=[holds(used=LIMIT + 5, free=0, present=(True,))]))
    assert run.run().fetched == ()


GB = 1000**3


def _own(run: str, size: int | None) -> Wheel:
    """A wheel that only this run needs."""
    return _wheel(run.encode(), f"{run}-1.0-py3-none-any.whl", size=size)


def _admits(space: Space, run: str, size: int, *, used: int | None, there: int = 0) -> bool:
    return not space.admit(run, holds(there, used=used), [_own(run, size)])


@pytest.mark.parametrize(("size", "fits"), [(30, False), (21, False), (20, True)])
def test_an_unknown_size_never_forgets_what_other_downloads_added(size, fits):
    """The first one has 25 of its 30 GB. Only 5 are still reserved for it."""
    space = Space(50 * GB)
    assert _admits(space, "first", 30 * GB, used=None)
    space.holds("first", _own("first", 30 * GB), 25 * GB)
    assert _admits(space, "second", size * GB, used=None) == fits
    # Nor when the first one has ended: its wheel is still there.
    space.end("second")
    space.holds("first", _own("first", 30 * GB), 30 * GB)
    space.end("first")
    assert _admits(space, "third", size * GB, used=None) == fits


def test_an_unknown_size_never_forgets_a_measurement():
    space = Space(50 * GB)
    assert _admits(space, "first", GB, used=40 * GB)
    space.end("first")
    assert not _admits(space, "second", 11 * GB, used=None)
    assert _admits(space, "second", 10 * GB, used=None)
    space.end("second")
    # A run's own bytes that are there can be more than what was known.
    assert not _admits(space, "third", 51 * GB, used=None, there=45 * GB)
    assert not _admits(space, "fourth", 6 * GB, used=None)


def test_a_run_that_looks_again_does_not_count_its_bytes_twice():
    space = Space(50 * GB)
    assert _admits(space, "run", 50 * GB, used=30 * GB, there=30 * GB)
    assert _admits(space, "run", 50 * GB, used=None, there=30 * GB)
    space.holds("run", _own("run", 50 * GB), 40 * GB)
    assert _admits(space, "run", 50 * GB, used=None, there=40 * GB)


def test_a_new_measurement_can_lower_the_size():
    space = Space(50 * GB)
    assert _admits(space, "first", GB, used=49 * GB)
    space.end("first")
    assert not _admits(space, "second", 30 * GB, used=None)
    assert _admits(space, "second", 30 * GB, used=20 * GB)
    space.end("second")
    assert _admits(space, "third", 30 * GB, used=None)


@pytest.mark.parametrize("used", [None, 0])
def test_a_run_that_is_larger_than_the_limit_is_refused(used):
    space = Space(50 * GB)
    assert not _admits(space, "large", 50 * GB + 1, used=used)
    assert not _admits(space, "large", 51 * GB, used=used, there=GB - 1)
    assert _admits(Space(50 * GB), "all of it", 50 * GB, used=used)


def test_a_run_with_an_unknown_size_is_stopped_also_after_another_was_admitted():
    space = Space(50 * GB)
    unsized = _own("first", None)
    assert not space.admit("first", holds(used=49 * GB + GB // 2), [unsized])
    space.holds("first", unsized, GB * 6 // 10)
    assert space.exceeded("first")
    # It has all it needs, but nobody could measure the store.
    assert not space.admit("second", holds(used=None), [_own("second", 0)])
    space.holds("first", unsized, GB * 12 // 10)
    assert space.exceeded("first")


# A wheel that two runs need. They continue the same partial file.
TORCH = _wheel(b"torch", "torch-1.0-py3-none-any.whl", size=3 * GB)


def _both(space: Space, used: int | None = 44 * GB, more: int = GB) -> bool:
    """`A` needs torch, and then `B` needs it and `more`."""
    assert not space.admit("A", holds(used=used), [TORCH])
    return not space.admit("B", holds(0, 0, used=used), [TORCH, _own("B", more)])


@pytest.mark.parametrize(("more", "fits"), [(GB, True), (3 * GB, True), (3 * GB + 1, False)])
def test_a_wheel_that_two_runs_need_is_reserved_once(more, fits):
    assert _both(Space(50 * GB), more=more) == fits
    # Also for the free space.
    space = Space(10**15)
    assert not space.admit("A", holds(free=6 * GB), [TORCH])
    short = space.admit("B", holds(0, 0, free=6 * GB), [TORCH, _own("B", more)])
    assert short == (0 if fits else 1)


def test_what_one_run_fetches_of_a_shared_wheel_counts_once_for_the_other():
    space = Space(50 * GB)
    assert _both(space)
    # 48 GB with everything that is reserved, whoever fetches.
    for run, size in (("A", GB), ("B", 2 * GB), ("A", 3 * GB), ("B", 3 * GB)):
        space.holds(run, TORCH, size)
        assert not _admits(space, "C", 2 * GB + 1, used=None)
        assert _admits(space, "C", 2 * GB, used=None)
        space.end("C")
    # Damaged: its bytes are gone, and needed again.
    space.holds("B", TORCH, 0)
    assert not _admits(space, "C", 2 * GB + 1, used=None)
    assert _admits(space, "C", 2 * GB, used=None)


@pytest.mark.parametrize(("used", "stopped"), [(47 * GB - 10, False), (47 * GB - 9, True)])
def test_a_shared_wheel_counts_once_when_an_unknown_size_is_stopped(used, stopped):
    space, unsized = Space(50 * GB), _own("B", None)
    assert not space.admit("A", holds(used=used), [TORCH])
    assert not space.admit("B", holds(0, 0, used=used), [TORCH, unsized])
    space.holds("B", unsized, 10)
    assert bool(space.exceeded("B")) == stopped
    # Nor does it matter who has fetched how much of it.
    space.holds("A", TORCH, GB)
    assert bool(space.exceeded("B")) == stopped


@pytest.mark.parametrize("left", ["A", "B"])
def test_a_shared_wheel_stays_reserved_until_the_last_run_ends(left):
    space = Space(50 * GB)
    assert _both(space, more=0)
    gone = "A" if left == "B" else "B"
    space.holds(gone, TORCH, GB)
    space.end(gone)
    assert not _admits(space, "C", 3 * GB + 1, used=None)
    assert _admits(space, "C", 3 * GB, used=None)
    space.end("C")
    space.end(left)
    assert space._files == {}
    # What was fetched is still there.
    assert not _admits(space, "C", 5 * GB + 1, used=None)
    assert _admits(space, "C", 5 * GB, used=None)


def test_a_run_that_looks_again_leaves_a_shared_wheel_to_the_others():
    space = Space(50 * GB)
    assert _both(space, more=0)
    # Now `A` needs something else, beside what `B` still needs.
    assert space.admit("A", holds(used=44 * GB), [_own("A", 3 * GB + 1)])
    assert not space.admit("A", holds(used=44 * GB), [_own("A", 3 * GB)])
    space.end("B")
    assert _admits(space, "C", 3 * GB, used=None)
    space.end("C")
    # And what it needed before is no other download's.
    assert not space.admit("A", holds(used=44 * GB), [_own("other", 6 * GB)])


@pytest.mark.parametrize("other", [{"url": "https://b.test/torch.whl"}, {"size": 3 * GB - 1}])
def test_the_same_hash_from_another_url_or_of_another_size_is_another_file(other):
    """Both partial files can be there at once."""
    space = Space(50 * GB)
    assert not space.admit("A", holds(used=45 * GB), [TORCH])
    assert space.admit("B", holds(used=45 * GB), [replace(TORCH, **other)])
    assert not space.admit("B", holds(used=45 * GB), [replace(TORCH, name="Torch")])


def test_a_shared_wheel_that_is_stored_is_not_reserved_for_anyone():
    space = Space(50 * GB)
    assert _both(space, used=47 * GB, more=0)
    space.stored("B", TORCH)
    assert _admits(space, "C", 3 * GB, used=None)


def test_a_repair_does_not_forget_what_another_run_has_fetched_already():
    space = Space(50 * GB)
    space.repair("A", TORCH)
    space.holds("A", TORCH, GB)
    space.repair("B", TORCH)
    assert space._used == GB
    assert _admits(space, "C", 47 * GB, used=None)
    assert not _admits(space, "D", 1, used=None)


class Two:
    """Two downloads of one Controller: the second begins once the first has got a slice."""

    def __init__(
        self,
        first: list[Any],
        second: list[StoreState],
        used: int = 0,
        wheels: Sequence[Wheel] = (OTHER,),
    ):
        self.first = Run(Script(prepare=[holds(used=used), True], fetch=first, verify=[SIZE] * 3))
        self.second = Run(
            Script(prepare=[*second, True], fetch=[COMPLETE] * 3, verify=[SIZE] * 3),
            wheels=wheels,
        )
        self.second.downloader.space = self.first.downloader.space
        self.second.downloader.turns = self.first.turns
        self.answer: str | None = "it never began"

    def run(self, after: int = 1) -> str | None:
        """What became of the second one."""
        slices = [after]

        def gained(wheel: Any, size: int) -> None:
            slices[0] -= 1
            if slices[0] == 0:
                try:
                    self.second.run()
                    self.answer = None
                except DownloadFailed as error:
                    self.answer = error.reason

        first = self.first
        first.downloader.run(
            first.wheels,
            begin=first.begin,
            wanted=first.wanted,
            progress=first.progress.append,
            gained=gained,
        )
        assert first.downloader.space._files == {}
        return self.answer


@pytest.mark.parametrize(("spare", "answer"), [(0, None), (-1, "store_full")])
def test_two_downloads_fit_only_together(spare, answer):
    """The first has 10 bytes and needs the rest."""
    used = LIMIT - 2 * SIZE + 10 - spare
    two = Two([part(10), COMPLETE], [holds(used=used)])
    assert two.run() == answer
    two = Two([part(10), COMPLETE], [holds(free=2 * SIZE - 10 + spare)])
    assert two.run() == answer


@pytest.mark.parametrize(("spare", "answer"), [(0, None), (-1, "store_full")])
def test_two_downloads_that_share_a_wheel(spare, answer):
    """The first has 10 bytes of it. The second needs the rest too, and one more wheel."""
    state = holds(10, 0, used=LIMIT - 2 * SIZE + 10 - spare)
    assert Two([part(10), COMPLETE], [state], wheels=(_wheel(), OTHER)).run() == answer


@pytest.mark.parametrize(("spare", "answer"), [(0, None), (-1, "store_full")])
def test_two_downloads_whose_size_nobody_could_measure(spare, answer):
    """The first got all but 5 bytes before the second looked. The store was measured before
    that, and then never again."""
    first = [FetchResult("partial", SIZE - 5, SIZE - 5), COMPLETE]
    two = Two(first, [holds(used=None)], used=LIMIT - 2 * SIZE - spare)
    assert two.run() == answer


def test_what_a_download_has_got_is_not_reserved_any_more():
    first = [FetchResult("partial", 10, 10), FetchResult("partial", SIZE - 5, SIZE - 15), COMPLETE]
    state = holds(used=LIMIT - SIZE - 5)
    assert Two(list(first), [state]).run(after=1) == "store_full"
    assert Two(list(first), [state]).run(after=2) is None


def test_a_download_that_ended_reserves_nothing():
    run = Run(Script(fetch=[says("http_status", code="404")]))
    assert run.fails() == "refused"
    assert run.downloader.space._files == {}
    run = Run(Script(fetch=[part(5)] * 9))
    run.stop_after = 6
    with pytest.raises(DownloadStopped):
        run.run()
    assert "fetch" in run.store.log and run.downloader.space._files == {}


def _needs(store: Script, run: Run) -> list[int]:
    """What was reserved whenever a step began."""
    seen: list[int] = []
    store.on = lambda step: seen.append(sum(f.needed for f in run.downloader.space._files.values()))
    run.run()
    return seen


@pytest.mark.parametrize("answer", [HASH, GONE, says("changed")])
def test_a_download_that_has_to_begin_again_is_reserved_again(answer):
    store = Script(fetch=[part(10), COMPLETE, COMPLETE], verify=[answer, SIZE])
    run = Run(store)
    # prepare, two slices, the check, the slice after it, the check, and the last look.
    assert _needs(store, run) == [0, SIZE, SIZE - 10, 0, SIZE, 0, 0, 0]
    assert run.downloader.space._used == SIZE


def test_a_wheel_that_another_node_stored_is_not_reserved_any_more():
    store = Script(fetch=[PRESENT])
    assert _needs(store, Run(store)) == [0, SIZE, 0, 0]


@pytest.mark.parametrize("answer", [HASH, GONE])
def test_a_wheel_that_is_repaired_is_reserved_but_never_refused(answer):
    store = Script(
        prepare=[holds(used=None, present=(True,)), True],
        verify=[answer, SIZE],
        fetch=[part(10), COMPLETE],
    )
    run = _marked(store)
    assert _needs(store, run) == [0, 0, SIZE, SIZE - 10, 0, 0, 0]


def test_a_wheel_of_unknown_size_is_stopped_at_the_limit():
    fetch = [FetchResult("partial", 10, 10), FetchResult("partial", 21, 11), COMPLETE]
    for used, slices in ((LIMIT - 20, 2), (LIMIT - 9, 1)):
        store = Script(prepare=[holds(used=used)], fetch=list(fetch), verify=[SIZE])
        run = Run(store, wheel=_wheel(size=None))
        assert run.fails() == "store_full"
        assert store.log == ["prepare", *["fetch"] * slices]
        # What it got is in the audit record all the same.
        assert len(run.gains) == slices
    store = Script(prepare=[holds(used=LIMIT - SIZE), True], fetch=[COMPLETE], verify=[SIZE])
    Run(store, wheel=_wheel(size=None)).run()


def test_a_wheel_of_unknown_size_leaves_the_others_their_space():
    unsized = _wheel(size=None)
    store = Script(
        prepare=[holds(0, 0, used=LIMIT - SIZE - 5)], fetch=[FetchResult("partial", 6, 6)]
    )
    assert Run(store, wheels=[unsized, OTHER]).fails() == "store_full"
    store = Script(
        prepare=[holds(0, 0, used=LIMIT - SIZE - 5), True],
        fetch=[FetchResult("complete", 5, 5), COMPLETE],
        verify=[5, SIZE],
    )
    Run(store, wheels=[unsized, OTHER]).run()


def test_space_is_only_counted_during_a_turn(monkeypatch):
    """Otherwise another download could measure and reserve in between."""
    store = Script(
        present=True,
        prepare=[holds(0, 0, present=(True, False)), True],
        verify=[HASH, SIZE, HASH, SIZE],
        fetch=[COMPLETE, part(3), COMPLETE, COMPLETE],
    )
    wheel = _wheel()
    run = Run(store, Marks(wheel.sha256), wheels=[wheel, OTHER])
    counted: list[bool] = []
    for name in ("admit", "holds", "stored", "repair", "end"):
        real = getattr(Space, name)

        def noted(self, key, *args, real=real, name=name, **kwargs):
            if name != "end":
                counted.append(bool(run.turns._queue))
            return real(self, key, *args, **kwargs)

        monkeypatch.setattr(Space, name, noted)
    run.run()
    assert len(counted) >= 6 and all(counted)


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


def test_the_real_store_is_kept_below_its_limit(node):
    first = node.serve(_wheel())
    second = node.serve(_wheel(b"2" * SIZE, "two-1.0-py3-none-any.whl"), b"2" * SIZE)
    _real(node, first).run()
    used = node.store.prepare([second]).used
    assert used is not None and used >= SIZE
    # The two lists and the partial file's name need a little more than the wheel itself.
    node.store.max_store_bytes = used + SIZE - 1
    requests = len(node.server.requests)
    assert _real(node, second).fails() == "store_full"
    assert len(node.server.requests) == requests and not node.final(second).exists()
    assert _real(node, first).run().fetched == ()
    node.store.max_store_bytes = used + SIZE
    _real(node, second).run()
    assert node.final(second).exists()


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
    other.tool("ln", f'touch {hashed}\n{_hold(go)}\nexec {real} "$@"')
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


# A partial file that the cleanup takes away meanwhile -------------------------------------

MOMENTS = ["between slices", "before the check", "while curl writes", "before curl writes"]


def _takes_away(node: Node, wheel, moment: str, times: int = 1) -> Path:
    """The file has another name from then on, as after `set_aside`. Returns the log of
    how often that happened."""
    path, log = node.partial(wheel), node.tools.parent / "taken"
    away = f"[[ $(wc -l < {log}) -ge {times} ]] || {{ echo >> {log}; mv {path} {path}.away; }}"
    log.touch()
    curl = (node.tools / "curl").read_text().split("\n", 1)[1].strip().removeprefix("exec ")
    if moment == "while curl writes":
        # It has the file open, so it goes on and ends well.
        node.tool("curl", f"{curl}\nstatus=$?\n{away}\nexit $status")
    elif moment == "before curl writes":
        node.tool("curl", f"{away}\n{curl}")
    return log


@pytest.mark.parametrize("sized", [True, False])
@pytest.mark.parametrize("moment", MOMENTS)
def test_a_partial_file_that_is_taken_away_is_downloaded_again(node, moment, sized):
    wheel = node.serve(_wheel())
    wheel = wheel if sized else replace(wheel, size=None)
    node.store.prepare([wheel])
    node.partial(wheel).write_bytes(DATA[:1000])
    log = _takes_away(node, wheel, moment)
    run = Run(node.store, wheel=wheel)

    def take(progress) -> None:
        run.progress.append(progress)
        path = node.partial(wheel)
        due = "checking" if moment == "before the check" else "downloading"
        if moment in MOMENTS[:2] and progress.phase == due and not log.read_text():
            path.rename(f"{path}.away")
            log.write_text("\n")

    done = run.downloader.run(
        run.wheels,
        begin=run.begin,
        wanted=run.wanted,
        progress=take,
        gained=lambda wheel, size: None,
    )
    assert log.read_text() == "\n"
    assert node.final(wheel).read_bytes() == DATA
    assert [w.sha256 for w, _ in done.fetched] == [wheel.sha256]


def test_a_partial_file_that_is_taken_away_every_time_ends_the_download(node):
    wheel = node.serve(_wheel())
    log = _takes_away(node, wheel, "while curl writes", times=100)
    run = Run(node.store, wheel=wheel)
    assert run.fails() == "no_progress"
    assert len(log.read_text()) == package_download.STALLED_SLICES


@pytest.mark.parametrize("creates", [True, False])
def test_an_empty_answer_of_the_server_ends_as_a_wrong_size(node, creates):
    """Whether curl creates an empty file then, or none."""
    wheel = node.serve(_wheel(), b"")
    if not creates:
        curl = (node.tools / "curl").read_text().split("\n", 1)[1].strip().removeprefix("exec ")
        path = node.partial(wheel)
        node.tool("curl", f"{curl}\nstatus=$?\n[[ -s {path} ]] || rm -f {path}\nexit $status")
    assert Run(node.store, wheel=wheel).fails() == "wrong_size"
    assert len(node.server.requests) == 1
