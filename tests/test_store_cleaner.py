"""When a wheel store is cleaned, and for whom (`store_cleanup.StoreCleaner`, #435), with a
store and a database in memory. `test_store_cleanup.py` has the real ones."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast
from uuid import uuid4

import pytest
from test_wheel_store import _wheel

from nest import package_download, store_cleanup
from nest.audit import AuditLog
from nest.db import DatabaseError
from nest.db.packages import PackageRegistry, StoreUse
from nest.errors import DatabaseUnavailableError, SSHTimeoutError
from nest.package_audit import CleanupAudit
from nest.package_download import (
    DownloadFailed,
    DownloadStopped,
    PackageDownloader,
    Space,
    Turns,
)
from nest.store_cleanup import StoreCleaner, _Request
from nest.wheel_selection import Wheel
from nest.wheel_store import (
    FetchResult,
    StoreFile,
    StoreState,
    Survey,
    Swept,
    WheelStore,
    WheelStoreError,
    partial_name,
)

GB = 1024**3
LIMIT = 99 * GB
DAY = timedelta(days=1)
TEST_SECONDS = 60.0
"""More than any test here takes."""


def _sha(number: int) -> str:
    return f"{number:064x}"


def _new(number: int, size: int | None = 3 * GB) -> Wheel:
    return _wheel(f"new {number}".encode(), f"new{number}-1.0-py3-none-any.whl", size=size)


class World:
    """A store, what the database says about it, and the cleaner. A wheel's number is its
    hash and how many days nobody used it."""

    def __init__(self, limit: int = LIMIT):
        self.files: dict[str, StoreFile] = {}
        self.deleted: list[str] = []
        self.steps: list[str] = []
        self.on: Callable[[str], None] = lambda step: None
        self.uses: dict[str, StoreUse] = {}
        self.stuck: set[str] = set()
        self.swept = Swept(0, 0, 0)
        self.free = 10**15
        self.max_store_bytes, self.max_wheel_bytes = limit, limit
        self.lock = threading.Lock()
        self.now = 0.0
        # When runs ended, as the database has it.
        self.ended: list[float] = []
        self.records: list[tuple[str, str, str, dict[str, int]]] = []
        self.audit_fails = False
        self.turns, self.space = Turns(), Space(limit)
        self.cleaner = StoreCleaner(
            cast(WheelStore, self),
            cast(PackageRegistry, self),
            uuid4(),
            self.turns,
            self.space,
            CleanupAudit(cast(AuditLog, self), uuid4()),
            clock=lambda: self.now,
        )

    # What is there ------------------------------------------------------------------

    def put(self, path: str, size: int = 3 * GB, *, links: int = 1, days: float = 0) -> str:
        # The size of the file itself, which must not count, is something else.
        file = StoreFile(path, "1", "1.0", 1, size, links, timedelta(days=days))
        with self.lock:
            self.files[path] = file
        return path

    def wheel(self, number: int, size: int = 3 * GB, *, protected: bool = False) -> str:
        self.uses[_sha(number)] = StoreUse(protected, number * DAY)
        return self.put(f"wheels/{_sha(number)}", size)

    def partial(self, sha256: str, size: int = GB, *, tag: str = "1" * 32, days=0.0) -> str:
        return self.put(f"partial/{sha256}.{tag}.login-1", size, days=days)

    @property
    def used(self) -> int:
        with self.lock:
            return sum(file.disk for file in self.files.values())

    @property
    def passes(self) -> int:
        return self.steps.count("survey aside")

    # The registry and the audit log ---------------------------------------------------

    def _use(self, items, having, platform, hashes):
        self._step("use")
        return {sha256: self.uses[sha256] for sha256 in hashes if sha256 in self.uses}

    def ended_since(self, platform, seconds):
        self._step("ended")
        return any(when >= self.now - seconds for when in self.ended)

    def marks(self, platform, wheels):
        return {}

    def record(self, event, outcome, *, reason, details, required=False, **fields):
        assert fields["resource_type"] == "platform" and "actor_user_id" not in fields
        assert required == (event == "wheel_store.collecting")
        if required and self.audit_fails:
            raise DatabaseUnavailableError("away")
        self.records.append((event.partition(".")[2], outcome, reason, details))

    # The store ------------------------------------------------------------------------

    def _step(self, step: str) -> None:
        self.steps.append(step)
        self.on(step)

    def survey(self, what, *, after="", limit=3):
        assert self.turns._queue, "a step without a turn"
        self._step(f"survey {what}")
        with self.lock:
            found = sorted(
                (
                    file
                    for path, file in self.files.items()
                    if (".gc." in path) == (what == "aside")
                    and (what == "aside" or file.kind == what)
                    and path > after
                ),
                key=lambda file: file.path,
            )
        return Survey(tuple(found[:limit]), len(found) > limit, 0)

    def _rename(self, old: str, new: str) -> None:
        file = self.files.pop(old)
        self.files[new] = replace(file, path=new)

    def set_aside(self, files, token):
        assert self.turns._queue and len({file.kind for file in files}) == 1
        self._step("take")
        with self.lock:
            taken = tuple(file.path in self.files for file in files)
            for file, there in zip(files, taken, strict=True):
                if there:
                    self._rename(file.path, store_cleanup.aside_path(file.path, token))
        return taken

    def settle(self, asides):
        assert self.turns._queue
        self._step("settle")
        ends = []
        with self.lock:
            for path, delete in asides:
                directory, name = path.split("/")
                name = name.split(".", 3)[3]
                if path not in self.files:
                    ends.append("gone")
                elif name.partition(".")[0] in self.stuck:
                    ends.append("aside")
                elif not delete and directory == "builds" and f"builds/{name}" in self.files:
                    del self.files[path]
                    ends.append("replaced")
                elif delete:
                    del self.files[path]
                    self.deleted.append(f"{directory}/{name}")
                    ends.append("deleted")
                else:
                    self._rename(path, f"{directory}/{name}")
                    ends.append("back")
        return tuple(ends)

    def sweep(self):
        assert self.turns._queue
        self._step("sweep")
        return self.swept

    # And its download steps: one slice for each wheel.

    def prepare(self, wheels):
        self._step("prepare")
        with self.lock:
            present = tuple(f"wheels/{wheel.sha256}" in self.files for wheel in wheels)
        return StoreState(self.used, self.free, present, (0,) * len(wheels))

    def fetch(self, wheel):
        self._step("fetch")
        size = wheel.size or 3 * GB
        name = partial_name(wheel.sha256, wheel.size, wheel.url)
        self.put(f"partial/{name}login-1", size)
        assert self.used <= self.max_store_bytes or wheel.size is None
        return FetchResult("complete", size, size)

    def verify(self, wheel, *, check=None):
        name = partial_name(wheel.sha256, wheel.size, wheel.url)
        with self.lock:
            self._rename(f"partial/{name}login-1", f"wheels/{wheel.sha256}")
            return self.files[f"wheels/{wheel.sha256}"].disk

    def write_list(self, wheels):
        return "0" * 64

    # Who uses them --------------------------------------------------------------------

    def download(self, *wheels: Wheel, wanted=lambda age: True) -> str | None:
        """What a run gets: nothing when it succeeds."""
        downloader = PackageDownloader(
            cast(WheelStore, self),
            cast(PackageRegistry, self),
            uuid4(),
            self.turns,
            space=self.space,
            make_room=self.cleaner.make_room,
            sleep=lambda seconds: None,
        )

        def begin(*values) -> bool:
            self.uses.update((wheel.sha256, StoreUse(True, timedelta())) for wheel in wheels)
            return True

        try:
            downloader.run(wheels, begin=begin, wanted=wanted, progress=lambda progress: None)
        except DownloadFailed as error:
            return error.reason
        return None

    def ask(self, short: int, wanted=lambda age: True, needed: int | None = None) -> str:
        needed = short if needed is None else needed
        run = object()
        try:
            return self.cleaner.make_room(run, short, needed, wanted)
        finally:
            self.space.end(run)

    def requests_end(self) -> None:
        until = time.monotonic() + 20
        while self.cleaner._requests:
            assert time.monotonic() < until
            time.sleep(0.005)

    def requests(self, count: int) -> None:
        """Waits until so many runs wait for room."""
        until = time.monotonic() + 20
        while len(self.cleaner._requests) < count:
            assert time.monotonic() < until
            time.sleep(0.005)


def _together(*calls: Callable[[], Any], world: World | None = None) -> list[Any]:
    """What calls on threads of their own return. Each has to end. The cleaner of `world`
    starts once all of them wait for room."""
    answers: list[Any] = [None] * len(calls)

    def work(number: int) -> None:
        try:
            answers[number] = calls[number]()
        except BaseException as error:  # noqa: BLE001
            answers[number] = error

    threads = [threading.Thread(target=work, args=(n,), daemon=True) for n in range(len(calls))]
    for thread in threads:
        thread.start()
    if world is not None:
        world.requests(len(calls))
        world.cleaner.start()
    for thread in threads:
        thread.join(60)
        assert not thread.is_alive(), "a run waits for ever"
    return answers


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(store_cleanup, "BUSY_PAUSE", 0.0)
    made = World()
    # A pass that never ends would keep the test, and CI, for ever. This ends it.
    slow = threading.Event()

    def end() -> None:
        slow.set()
        made.cleaner.close()

    limit = threading.Timer(TEST_SECONDS, end)
    limit.daemon = True
    limit.start()
    yield made
    limit.cancel()
    made.cleaner.close()
    assert not slow.is_set(), "a pass or a run took too long"
    assert not made.turns._queue, "a turn was not given back"
    assert not made.space._promised and not made.space._files, "room stays reserved"


@contextmanager
def _signals(caplog):
    """The outcomes that a pass signalled."""
    outcomes: list[str] = []
    caplog.clear()
    with caplog.at_level(logging.INFO, "nest"):
        yield outcomes
    start = "signal wheel_store_gc outcome="
    outcomes += [m.removeprefix(start) for m in caplog.messages if m.startswith(start)]


# Room for a download ---------------------------------------------------------------


@pytest.mark.parametrize("spare", [0, 2])
def test_one_pass_makes_room_for_twenty_runs(world, spare):
    """Together, with what is free already counted once. It isn't enough for any of them."""
    world.wheel(2, (3 - spare) * GB)
    for number in range(3, 35):
        world.wheel(number)
    assert world.used == LIMIT - spare * GB
    runs = [_new(number) for number in range(20)]
    calls = [lambda w=wheel: world.download(w) for wheel in runs]
    assert _together(*calls, world=world) == [None] * 20
    assert all(f"wheels/{wheel.sha256}" in world.files for wheel in runs)
    # Those unused for longest went first, and no more than were needed.
    gone = [int(path.removeprefix("wheels/"), 16) for path in world.deleted]
    assert gone == list(range(34, 14, -1)) and world.passes == 1


def test_twenty_runs_that_come_at_any_time_all_get_their_room(world):
    for number in range(2, 35):
        world.wheel(number)
    world.cleaner.start()
    runs = [_new(number) for number in range(20)]

    def run(number: int) -> str | None:
        time.sleep(number * 0.003)
        return world.download(runs[number])

    assert _together(*(lambda n=n: run(n) for n in range(20))) == [None] * 20
    assert 20 <= len(world.deleted) <= 33


@pytest.mark.parametrize(("faster", "answer"), [(5, None), (6, "store_full")])
def test_a_run_whose_room_others_take_every_time_ends(world, faster, answer):
    """After five passes that did delete something."""
    for number in range(2, 35):
        world.wheel(number)
    left = [faster - 1]

    def on(step: str) -> None:
        if step == "prepare" and world.deleted and left[0]:
            left[0] -= 1
            world.wheel(100 + left[0], 3 * GB, protected=True)

    world.on = on
    world.cleaner.start()
    assert world.download(_new(1)) == answer
    assert world.passes == len(world.deleted) == 5


def test_as_many_runs_as_possible_get_their_room(world):
    """Not all of them can."""
    for number in range(2, 5):
        world.wheel(number)
    world.wheel(50, LIMIT - 9 * GB, protected=True)
    runs = [_new(1, 8 * GB), *(_new(number) for number in range(2, 5))]
    answers = _together(*(lambda w=wheel: world.download(w) for wheel in runs), world=world)
    assert answers == ["store_full", None, None, None] and len(world.deleted) == 3


def test_room_is_kept_for_the_run_it_was_made_for():
    """Until it looks again, or ends."""
    space = Space(50 * GB)
    full = StoreState(45 * GB, 10**15, (False,), (0,))
    unsized = _new(9, None)
    assert space.admit("unsized", full, [unsized]) == 0
    space.promise("A", 3 * GB)
    space.promise("B", GB)
    assert space.admit("C", full, [_new(3, 2 * GB)]) == GB
    space.holds("unsized", unsized, 2 * GB)
    assert space.exceeded("unsized") == GB
    # Its own promise doesn't count, and is used up.
    assert space.exceeded("A") == 0 and space.exceeded("unsized") == 0
    space.promise("A", 3 * GB)
    space.holds("unsized", unsized, 0)
    assert space.admit("A", full, [_new(1)]) == 0
    assert space.admit("C", full, [_new(3, 2 * GB)]) == GB
    space.end("B")
    assert space.admit("C", full, [_new(3, 2 * GB)]) == 0
    space.end("A")
    space.end("C")
    space.end("unsized")
    assert space._promised == {} and space._files == {}


@pytest.mark.parametrize("asks", [((1, 2), (3, 3)), ((2, 2), (2, 3))])
def test_the_smallest_free_room_counts(world, asks):
    """What one run found free, another may have taken before the next one looked."""
    for number in range(2, 9):
        world.wheel(number, GB)
    calls = [lambda s=short, n=needed: world.ask(s * GB, needed=n * GB) for short, needed in asks]
    assert _together(*calls, world=world) == ["freed", "freed"]
    assert len(world.deleted) == 5


def test_a_promise_ends_when_the_run_looks_again():
    """Also when something else took the room meanwhile, and the run is short again."""
    space = Space(50 * GB)
    space.promise("A", 3 * GB)
    full = StoreState(50 * GB, 10**15, (False,), (0,))
    assert space.admit("A", full, [_new(1)]) == 3 * GB
    assert space._promised == {}
    assert space.admit("B", full, [_new(3, 2 * GB)]) == 2 * GB


def test_a_run_that_lost_its_room_takes_none_from_others(world):
    """A build took what was freed for the first run, which can't be helped any more. The
    second one can, and only what it needs goes."""
    world.put("builds/x", LIMIT - 4 * GB)
    kept, gone = world.wheel(2, 2 * GB), world.wheel(3, 2 * GB)
    first, second = object(), object()
    world.space.promise(first, 5 * GB)
    state = StoreState(world.used, world.free, (False,), (0,))

    def ask(run: object, needed: int) -> str:
        short = world.space.admit(run, state, [_new(needed // GB, needed)])
        try:
            return world.cleaner.make_room(run, short, needed, lambda age: True)
        finally:
            world.space.end(run)

    # The first one looks before the second one does.
    calls = [lambda: ask(first, 5 * GB), lambda: (world.requests(1), ask(second, 2 * GB))[1]]
    assert _together(*calls, world=world) == ["freed", "freed"]
    assert world.deleted == [gone] and kept in world.files


@pytest.fixture
def promised(world, monkeypatch):
    """The bytes kept for all runs, after each time that some were."""
    kept: list[int] = []
    promise = world.space.promise

    def spy(run, needed: int) -> None:
        promise(run, needed)
        kept.append(sum(world.space._promised.values()))

    monkeypatch.setattr(world.space, "promise", spy)
    return kept


@pytest.mark.parametrize(
    "end", ["stored", "cancelled", "store fails", "bug", "gone in the pass", "gone at its end"]
)
def test_no_room_stays_reserved(world, monkeypatch, promised, end):
    """However a run ends after a pass has made room for it."""
    world.wheel(2, LIMIT)
    gone, over = threading.Event(), threading.Event()
    missing, tell = world.cleaner._missing, world.cleaner._answer

    def leave() -> None:
        gone.set()
        world.requests_end()

    def measured(left: int) -> int:
        result = missing(left)
        if world.cleaner._helped and end == "gone at its end":
            leave()
        return result

    def answered(possible: int | None) -> None:
        tell(possible)
        over.set()

    def on(step: str) -> None:
        if step == "prepare" and promised and end == "store fails":
            raise SSHTimeoutError("cut off")
        if step == "prepare" and promised and end == "bug":
            raise RuntimeError("a bug")
        if step == "settle" and end == "gone in the pass":
            leave()

    monkeypatch.setattr(world.cleaner, "_missing", measured)
    monkeypatch.setattr(world.cleaner, "_answer", answered)
    world.on = on
    world.cleaner.start()

    def wanted(age: float) -> bool:
        return not gone.is_set() and not (promised and end == "cancelled")

    [answer] = _together(lambda: world.download(_new(1), wanted=wanted))
    if end == "stored":
        assert answer is None
    elif end == "store fails":
        assert answer == "no_progress"
    else:
        assert isinstance(answer, RuntimeError if end == "bug" else DownloadStopped)
    # Nothing is kept for a run that ended before the pass did.
    assert over.wait(20)
    assert promised == ([] if gone.is_set() else [3 * GB])
    assert world.space._promised == {} and world.space._files == {}
    # So all of it is there for the next one.
    world.files.clear()
    world.on = lambda step: None
    assert world.download(_new(3, LIMIT)) is None


def test_a_failed_pass_promises_nothing(world, promised):
    """It has chosen the run, and then couldn't delete anything."""

    def on(step: str) -> None:
        if step == "take":
            raise SSHTimeoutError("cut off")

    world.on = on
    world.wheel(2)
    world.cleaner.start()
    assert world.ask(GB) == "failed" and promised == []


def test_those_that_need_least_come_first(world):
    """All three need more than there is, and the largest one alone would take everything."""
    for number in range(2, 5):
        world.wheel(number)
    calls = [lambda size=size: world.ask(size * GB) for size in (8, 2, 2)]
    assert _together(*calls, world=world) == ["freed"] * 3 and len(world.deleted) == 2


@pytest.mark.parametrize("unused", [0, 9])
def test_a_run_that_can_never_fit_costs_nothing(world, unused):
    for number in range(2, 2 + unused):
        world.wheel(number)
    world.wheel(50, LIMIT - world.used - 2 * GB, protected=True)
    world.partial(_sha(99), GB)
    world.cleaner.start()
    assert world.download(_new(1, 30 * GB)) == "store_full"
    assert world.passes == 1 and "take" not in world.steps


def test_a_run_that_is_larger_than_the_store_starts_no_pass(world):
    world.wheel(2)
    world.cleaner.start()
    assert world.download(_new(1, LIMIT + 1)) == "store_full"
    assert world.passes == 0


def test_what_cannot_be_reached_does_not_count(world):
    """One run needs more than there is. It must not keep the others from getting theirs,
    nor cost more wheels than they need."""
    for number in range(2, 8):
        world.wheel(number)
    answers = _together(*(lambda n=n: world.ask(n * GB) for n in (40, 5, 2)), world=world)
    assert answers == ["freed"] * 3 and len(world.deleted) == 3
    # What is still short asks again, and now nothing helps.
    assert world.ask(40 * GB) == "nothing" and len(world.deleted) == 3


def test_runs_that_do_not_fit_share_one_pass(world, monkeypatch):
    """Also those that come later, for two minutes."""
    monkeypatch.setattr(store_cleanup, "FIRST", 1e9)
    world.wheel(2)
    assert _together(*[lambda: world.ask(4 * GB)] * 20, world=world) == ["nothing"] * 20
    assert [world.ask(4 * GB) for _ in range(20)] == ["nothing"] * 20
    assert world.passes == 1
    world.now = 119.9
    assert world.ask(4 * GB) == "nothing" and world.passes == 1
    world.now = 120.0
    assert world.ask(4 * GB) == "nothing" and world.passes == 2
    assert world.deleted == []


def test_a_smaller_run_is_not_refused_for_a_larger_one(world):
    """The pass before freed nothing, because it wasn't enough for that one."""
    path = world.wheel(2)
    world.cleaner.start()
    assert world.ask(4 * GB) == "nothing"
    assert world.ask(3 * GB) == "freed" and world.deleted == [path]


def test_wheels_go_only_as_long_as_that_is_needed(world):
    """Not the ones in use, linked, used today or unknown."""
    keep = [world.wheel(90, protected=True), world.wheel(0), world.put(f"wheels/{_sha(91)}")]
    world.uses[_sha(92)] = StoreUse(False, 92 * DAY)
    keep.append(world.put(f"wheels/{_sha(92)}", links=2))
    paths = [world.wheel(number) for number in range(2, 60)]
    world.cleaner.start()
    # Two groups of files.
    assert world.ask(63 * GB) == "freed"
    assert world.deleted == paths[:-22:-1]
    assert world.ask(1) == "freed" and world.deleted == paths[:-23:-1]
    assert set(keep) <= world.files.keys()


def test_a_wheel_that_goes_back_does_not_count_as_room(world):
    """A run lists it right after it was set aside, so another one goes instead."""
    first, second = world.wheel(9), world.wheel(8)

    def on(step: str) -> None:
        if step == "take" and world.deleted == []:
            world.uses[_sha(9)] = StoreUse(True, timedelta())

    world.on = on
    world.cleaner.start()
    assert world.ask(3 * GB) == "freed"
    assert world.deleted == [second] and first in world.files


def test_a_wheel_that_goes_back_can_end_the_pass(world):
    """What is left isn't enough any more. The run looks again, and may ask again."""
    first, second = world.wheel(9), world.wheel(8)

    def on(step: str) -> None:
        if step == "take":
            world.uses[_sha(9)] = StoreUse(True, timedelta())

    world.on = on
    world.cleaner.start()
    assert _together(lambda: world.ask(6 * GB)) == ["freed"]
    assert world.deleted == [second] and first in world.files
    assert world.ask(3 * GB) == "nothing"


def test_a_linked_wheel_is_no_room(world):
    """Deleting it frees nothing, so the other alone isn't enough."""
    world.wheel(2)
    world.uses[_sha(3)] = StoreUse(False, 3 * DAY)
    world.put(f"wheels/{_sha(3)}", links=2)
    world.cleaner.start()
    assert world.ask(6 * GB) == "nothing" and world.deleted == []


def test_unfinished_downloads_go_first_and_can_be_enough(world):
    wheel = world.wheel(2)
    old, new = world.partial(_sha(98), GB, days=3), world.partial(_sha(97), 2 * GB, days=1)
    # When its wheel was used says nothing about the partial file.
    world.uses[_sha(98)] = StoreUse(False, timedelta())
    world.uses[_sha(96)] = StoreUse(True, timedelta())
    needed = world.partial(_sha(96), GB, days=9)
    world.cleaner.start()
    assert world.ask(3 * GB) == "freed"
    assert world.deleted == [old, new] and {wheel, needed} <= world.files.keys()


def test_an_unfinished_download_stays_when_that_helps_no_run(world):
    """The user was told that it is kept."""
    partial = world.partial(_sha(7), 2 * GB)
    world.wheel(50, LIMIT - world.used - 1, protected=True)
    world.cleaner.start()
    assert world.download(_new(1, 20 * GB)) == "store_full"
    assert world.deleted == [] and partial in world.files


def test_unfinished_downloads_and_wheels_count_together(world):
    """Neither of them is enough. More than one group of each goes, and no more than it takes."""
    partials = [world.partial(_sha(100 + number), GB, days=number / 9) for number in range(25)]
    wheels = [world.wheel(number, GB) for number in range(2, 25)]
    world.cleaner.start()
    assert world.ask(47 * GB) == "freed"
    assert world.deleted == partials[::-1] + wheels[:0:-1]
    assert list(world.files) == wheels[:1]


def test_no_more_unfinished_downloads_go_than_help(world):
    old, new = world.partial(_sha(98), days=3), world.partial(_sha(97), days=1)
    wheel = world.wheel(2)
    world.cleaner.start()
    assert world.ask(GB) == "freed"
    assert world.deleted == [old] and {new, wheel} == set(world.files)
    # What is left of them counts for later runs too.
    assert world.ask(5 * GB) == "nothing"
    assert world.ask(4 * GB) == "freed" and world.files == {}


def test_a_download_that_a_run_needs_is_no_room(world):
    """Also one whose run is just ending: until the database says that it has."""
    partial = world.partial(_sha(7), 5 * GB)
    world.uses[_sha(7)] = StoreUse(True, timedelta())
    world.cleaner.start()
    assert world.ask(5 * GB) == "nothing" and world.deleted == []
    # It has ended, so its file is unused, and the answer of that pass counts no more.
    world.uses[_sha(7)] = StoreUse(False, timedelta())
    assert world.ask(5 * GB) == "nothing" and world.passes == 1
    world.now = 30.0
    world.ended.append(29.0)
    assert world.ask(5 * GB) == "freed" and world.deleted == [partial]


def test_a_run_that_ends_during_a_pass_makes_its_answer_worth_nothing(world):
    """It may have ended after the pass had asked about its file."""
    world.now = 100.0
    world.ended.append(99.0)

    def on(step: str) -> None:
        if step == "survey wheels" and world.passes == 1:
            world.now = 110.0
            world.ended.append(105.0)
            world.now = 130.0

    world.on = on
    world.cleaner.start()
    assert world.ask(GB) == "nothing" and world.passes == 1
    assert world.ask(GB) == "nothing" and world.passes == 2
    # The next one began after that. And what ended before it had been seen.
    assert world.ask(GB) == "nothing" and world.passes == 2


def test_an_answer_counts_no_more_when_the_database_is_away(world):
    world.cleaner.start()
    assert world.ask(GB) == "nothing"

    def on(step: str) -> None:
        if step == "ended":
            raise DatabaseError("away")

    world.on = on
    assert world.ask(GB) == "nothing" and world.passes == 2


@pytest.mark.parametrize("silent", [False, True])
def test_a_run_that_comes_when_a_pass_is_over_gets_the_next_one(world, silent):
    """The pass has decided already that nothing more has to go, whatever Slurm said."""
    if silent:
        world.cleaner.jobs = cast(Any, _Silent())
        world.put("builds/7")
    first, second = world.wheel(9), world.wheel(8)
    late: list[Any] = []
    thread = threading.Thread(target=lambda: late.append(world.ask(3 * GB)))
    real = world.cleaner._answer

    def answer(possible):
        if not late and thread.ident is None:
            thread.start()
            world.requests(2)
        real(possible)

    world.cleaner._answer = answer
    world.cleaner.start()
    assert world.ask(3 * GB) == "freed"
    thread.join(20)
    assert late == ["freed"] and world.deleted == [first, second] and world.passes == 2


@pytest.mark.parametrize("first", [False, True])
def test_a_cancelled_run_waits_for_no_pass(world, first):
    """And the pass goes on for the other, which needs just as much."""
    path = world.wheel(2)
    ended = threading.Event()
    begun = threading.Event()

    def on(step: str) -> None:
        if step == "take":
            begun.set()
            assert ended.wait(20)

    world.on = on

    def cancelled():
        world.requests(0 if first else 1)
        try:
            return world.ask(3 * GB, lambda age: not begun.is_set())
        finally:
            ended.set()

    def other():
        world.requests(1 if first else 0)
        return world.ask(3 * GB)

    def start():
        world.requests(2)
        world.cleaner.start()

    answers = _together(cancelled, other, start)
    assert isinstance(answers[0], DownloadStopped)
    assert answers[1] == "freed" and world.deleted == [path]
    assert world.cleaner._requests == []


def test_nothing_goes_when_the_only_run_is_cancelled_meanwhile(world, caplog):
    """The files are aside already. They go back, and that is no fault."""
    partial, wheel = world.partial(_sha(7)), world.wheel(9)
    gone, over = threading.Event(), threading.Event()
    answer = world.cleaner._answer

    def on(step: str) -> None:
        if step == "take":
            gone.set()
            world.requests_end()

    def answered(possible: int | None) -> None:
        answer(possible)
        over.set()

    world.on, world.cleaner._answer = on, answered
    with _signals(caplog) as outcomes:
        [result] = _together(lambda: world.ask(3 * GB, lambda age: not gone.is_set()), world=world)
        assert isinstance(result, DownloadStopped) and over.wait(20)
    assert world.deleted == [] and set(world.files) == {partial, wheel}
    assert (world.records, outcomes, world.steps.count("take")) == ([], [], 1)


def _waiting(world: World, short: int, needed: int | None = None) -> _Request:
    """A run that waits for room. To cancel it, take it out of `_requests`."""
    freed = world.cleaner._freed
    request = _Request(object(), needed or short, freed + short, freed)
    world.cleaner._requests.append(request)
    return request


@pytest.mark.parametrize("other", ["came later", "waits for the same", "cannot be helped"])
def test_files_go_only_for_a_run_that_they_were_chosen_for(world, other):
    first, second = world.wheel(9), world.wheel(8)
    requests = world.cleaner._requests
    cancelled = _waiting(world, 3 * GB if other == "waits for the same" else 6 * GB)
    late: list[_Request] = []
    if other == "came later":
        world.wheel(7)  # Used more recently: not its turn yet.
    else:
        late.append(_waiting(world, 3 * GB if other == "waits for the same" else 7 * GB))

    def on(step: str) -> None:
        if step == "take" and cancelled in requests:
            requests.remove(cancelled)
            if other == "came later":
                late.append(_waiting(world, 3 * GB))

    world.on = on
    world.cleaner.clean(room=True)
    [request] = late
    world.space.end(request.run)
    assert requests == []
    if other == "waits for the same":
        # What was chosen for both goes for the one that is left.
        assert (request.answer, world.deleted) == ("freed", [first, second])
    elif other == "came later":
        # The two went back. It needs only one of them, the older one.
        assert (request.answer, world.deleted) == ("freed", [first])
        assert world.steps.count("take") == 2
    else:
        assert (request.answer, world.deleted) == ("nothing", [])
        # What went back is still possible room for the next run.
        world.cleaner.start()
        assert world.ask(6 * GB) == "freed" and world.passes == 2


def test_a_pass_ends_when_its_files_go_back_every_time(world):
    """Each run is cancelled while the next one comes. The daily pass must get its turn."""
    world.wheel(9)
    requests = world.cleaner._requests
    _waiting(world, 3 * GB)

    def on(step: str) -> None:
        if step == "take":
            requests.clear()
            _waiting(world, 3 * GB)

    world.on = on
    world.cleaner.clean(room=True)
    assert world.steps.count("take") == store_cleanup.PUT_BACKS and world.deleted == []
    # The last one still waits, and the next pass is for it.
    [request] = requests
    assert request.answer is None and world.cleaner._nothing is None
    world.on = lambda step: None
    world.cleaner.clean(room=True)
    world.space.end(request.run)
    assert request.answer == "freed" and len(world.deleted) == 1


def test_a_run_waits_no_longer_when_the_controller_stops(world):
    world.on = lambda step: world.cleaner.close()
    world.wheel(2)
    world.cleaner.start()
    [answer] = _together(lambda: world.ask(GB))
    assert isinstance(answer, DownloadStopped) and world.deleted == []


@pytest.mark.parametrize(("failures", "answer"), [(1, None), (2, None), (3, "store_busy")])
@pytest.mark.parametrize("what", ["ssh", "database", "busy", "bug"])
def test_a_pass_that_fails_is_not_the_answer(world, failures, answer, what):
    """Unused files may still be there, so the store isn't said to be full."""
    error = {
        "ssh": SSHTimeoutError("cut off"),
        "database": DatabaseError("away"),
        "busy": WheelStoreError("busy"),
        "bug": RuntimeError("bug"),
    }[what]
    step = "use" if what == "database" else "survey aside"
    left = [failures * (3 if what == "busy" else 1)]

    def on(now: str) -> None:
        if now == step and left[0]:
            left[0] -= 1
            raise error

    world.on = on
    world.wheel(2, LIMIT)
    world.cleaner.start()
    assert world.download(_new(1)) == answer
    assert left == [0] and (len(world.deleted) == 1) == (answer is None)


def test_a_wheel_of_unknown_size_gets_room_when_it_needs_it(world):
    old = world.wheel(2)
    world.wheel(50, LIMIT - 4 * GB, protected=True)
    world.cleaner.start()
    assert world.download(_new(1, None)) is None and world.deleted == [old]
    assert world.download(_new(2, None)) == "store_full"


def _slices(world: World, sizes: list[int]) -> None:
    """The steps in which a wheel of unknown size arrives."""

    def fetch(wheel):
        size = sizes.pop(0)
        path = f"partial/{partial_name(wheel.sha256, wheel.size, wheel.url)}login-1"
        gained = size - (world.files[path].disk if path in world.files else 0)
        world.put(path, size)
        return FetchResult("partial" if sizes else "complete", size, gained)

    world.fetch = fetch


@pytest.fixture
def asked(world, monkeypatch):
    """The requests for room that were met."""
    met: list[int] = []
    real = world.cleaner.make_room

    def ask(run, short, needed, wanted):
        assert 0 < short <= needed
        answer = real(run, short, needed, wanted)
        met.extend([short] if answer == "freed" else [])
        return answer

    monkeypatch.setattr(world.cleaner, "make_room", ask)
    return met


def _others_take(world: World, monkeypatch, part: Callable[[int], int]) -> None:
    """Of what a pass frees, other runs take so much at once."""
    real = world.space.removed

    def removed(bytes, files=()):
        real(bytes, files)
        real(-part(bytes))

    monkeypatch.setattr(world.space, "removed", removed)


@pytest.mark.parametrize("steps", [2, 3])
@pytest.mark.parametrize(("taken", "answer"), [(0, None), (2, "store_busy"), (GB, "store_busy")])
def test_a_wheel_of_unknown_size_asks_in_steps(world, asked, monkeypatch, steps, taken, answer):
    """It gets what the largest wheel can need, and never asks for more."""
    step = package_download.ROOM_STEP
    world.max_wheel_bytes = steps * step
    # Two of them for each step.
    for number in range(2, 22):
        world.wheel(number, step // 2)
    # Room for one byte.
    world.wheel(50, LIMIT - world.used - 1, protected=True)
    _others_take(world, monkeypatch, lambda bytes: taken)
    _slices(world, [number * step + 2 for number in range(steps)] + [steps * step])
    world.cleaner.start()
    assert world.download(_new(1, None)) == answer
    assert asked == [step] * steps and len(world.deleted) == 2 * steps


@pytest.mark.parametrize(
    ("last", "size", "answer"), [(10, 24, None), (4, 24, None), (4, 25, "store_full")]
)
def test_the_last_step_is_what_is_left_of_the_largest_wheel(world, asked, last, size, answer):
    """2.5 GB are allowed. When less than the last half is unused, that can be enough too."""
    tenth = package_download.ROOM_STEP // 10
    world.max_wheel_bytes = 25 * tenth
    for number, tenths in ((9, 10), (8, 10), (7, last)):
        world.wheel(number, tenths * tenth)
    world.wheel(50, LIMIT - world.used - 1, protected=True)
    _slices(world, [2, 10 * tenth + 2, 20 * tenth + 2, size * tenth])
    world.cleaner.start()
    assert world.download(_new(1, None)) == answer
    assert asked[:2] == [10 * tenth] * 2 and sum(asked) <= world.max_wheel_bytes
    assert len(world.deleted) == 3


def test_exactly_what_is_left_can_still_be_asked_for(world, asked, monkeypatch):
    """Another run took the byte that was free before."""
    step = package_download.ROOM_STEP
    world.max_wheel_bytes = 2 * step
    for number in range(2, 4):
        world.wheel(number, step)
    world.wheel(50, LIMIT - world.used - 1, protected=True)
    taken = [1, 0]
    _others_take(world, monkeypatch, lambda bytes: taken.pop(0))
    _slices(world, [2, 2 * step])
    world.cleaner.start()
    assert world.download(_new(1, None)) is None
    assert asked == [step, step]


def test_more_than_a_step_is_asked_for_at_once(world, asked):
    step = package_download.ROOM_STEP
    world.max_wheel_bytes = 3 * step
    for number in range(2, 5):
        world.wheel(number, step)
    world.wheel(50, LIMIT - world.used - 1, protected=True)
    _slices(world, [1, 5 * step // 2])
    world.cleaner.start()
    assert world.download(_new(1, None)) is None
    assert asked == [5 * step // 2 - 1]


def test_small_wheels_are_enough_for_one_of_unknown_size(world):
    """There is never as much as a step asks for. What it asked for counts, not how often."""
    small = 100 * 1000**2
    world.max_wheel_bytes = 2 * package_download.ROOM_STEP
    for number in range(2, 10):
        world.wheel(number, small)
    world.wheel(50, LIMIT - world.used - 1, protected=True)
    _slices(world, [small // 2 * number for number in range(1, 10)])
    world.cleaner.start()
    assert world.download(_new(1, None)) is None
    # As many as it needed: 450 MB, less the byte that was free.
    assert len(world.deleted) == 5


def test_small_asks_count_too(world, asked, monkeypatch):
    """There is never as much as a step asks for, and others take the room each time."""
    small = 100 * 1000**2
    world.max_wheel_bytes = 5 * small // 2
    for number in range(2, 4):
        world.wheel(number, small)
    world.wheel(50, LIMIT - world.used - 1, protected=True)
    _others_take(world, monkeypatch, lambda bytes: bytes)
    _slices(world, [small, 2 * small])
    world.cleaner.start()
    assert world.download(_new(1, None)) == "store_busy"
    assert asked == [small - 1] * 2 and len(world.deleted) == 2


class _Silent:
    """`BuildJobs` for a Slurm that gives no answer."""

    silent = False
    asked = 0

    def begin(self) -> None:
        self.silent = False

    def look(self, jobs):
        return self.states(jobs)

    def states(self, jobs):
        self.silent = True
        self.asked += 1
        return {}


class _Slurm(_Silent):
    """`BuildJobs` for a Slurm that says the same about every job."""

    def __init__(self, state: str = "ended"):
        self.state = state

    def states(self, jobs):
        return dict.fromkeys(jobs, self.state)


@pytest.mark.parametrize("cancelled", [False, True])
def test_a_build_that_ended_goes_although_that_helps_no_run(world, cancelled):
    """Unlike other files (`_check_wanted`). It is no room for a run that needs more."""
    world.cleaner.jobs = cast(Any, _Slurm())
    build = world.put("builds/7", GB)
    partial, wheel = world.partial(_sha(7)), world.wheel(9)
    request = _waiting(world, 4 * GB if cancelled else 6 * GB)

    def on(step: str) -> None:
        if step == "take" and cancelled:
            world.cleaner._requests.clear()

    world.on = on
    world.cleaner.clean(room=True)
    assert world.deleted == [build] and set(world.files) == {partial, wheel}
    assert world.records == [
        ("collecting", "succeeded", "space", {"builds_files": 1, "builds_bytes": GB}),
        ("collected", "succeeded", "space", {"builds_files": 1, "builds_bytes": GB}),
    ]
    if cancelled:
        assert request.answer is None and world.cleaner._nothing is None
    else:
        # At once, and without the build's bytes: those are free already.
        assert request.answer == "nothing"
        assert world.cleaner._nothing is not None and world.cleaner._nothing.possible == 4 * GB


@pytest.mark.parametrize("short", [1, 2])
def test_no_more_goes_than_a_build_that_ended_leaves_to_free(world, short):
    world.cleaner.jobs = cast(Any, _Slurm())
    build, wheel = world.put("builds/7", GB), world.wheel(9)
    request = _waiting(world, short * GB)
    world.cleaner.clean(room=True)
    assert request.answer == "freed" and world.passes == 1
    assert world.deleted == ([build] if short == 1 else [build, wheel])
    assert world.space._promised == {request.run: short * GB}
    world.space.end(request.run)


def test_a_small_build_is_not_a_whole_step(world, asked):
    """Otherwise it would count as one, and the largest wheel would seem to be reached."""
    world.cleaner.jobs = cast(Any, _Slurm())
    world.max_wheel_bytes = package_download.ROOM_STEP
    build, wheel = world.put("builds/7", 10), world.wheel(2, 1000)
    world.wheel(50, LIMIT - world.used - 1, protected=True)
    _slices(world, [500])
    world.cleaner.start()
    assert world.download(_new(1, None)) is None
    assert world.deleted == [build, wheel] and sum(asked) < 500


@pytest.mark.parametrize(
    ("state", "days", "remembered"),
    [("queued", 0, False), ("queued", 2, False), ("unclear", 0.9, False), ("unclear", 1, True)],
)
def test_nothing_is_not_remembered_while_a_build_may_end(world, state, days, remembered):
    """The run may be cancelled already, so nobody would see that its job ends later."""
    world.cleaner.jobs = slurm = cast(Any, _Slurm(state))
    build = world.put("builds/7", GB, days=days)
    world.cleaner.start()
    assert world.ask(GB) == "nothing"
    slurm.state = "ended"
    assert world.ask(GB) == ("nothing" if remembered else "freed")
    assert world.passes == (1 if remembered else 2)
    assert world.deleted == ([] if remembered else [build])


@pytest.mark.parametrize("proof", [1, 2])
@pytest.mark.parametrize("state", ["queued", "unclear", "no answer"])
def test_nothing_is_not_remembered_when_a_build_starts_again_during_the_pass(world, state, proof):
    """The first look says that it has ended, and only a proof right before or after it is
    set aside says something else. The run that waits is over already."""
    world.cleaner.jobs = slurm = cast(Any, _Slurm())
    proofs: list[int] = []

    def states(jobs):
        proofs.append(len(proofs) + 1)
        if proofs[-1] != proof:
            return dict.fromkeys(jobs, "ended")
        slurm.silent = state == "no answer"
        return {} if slurm.silent else {job: state if job == 7 else "ended" for job in jobs}

    slurm.look, slurm.states = lambda jobs: dict.fromkeys(jobs, "ended"), states
    again, ended = world.put("builds/7", GB, days=2), world.put("builds/8", GB)
    world.cleaner.start()
    assert world.ask(3 * GB) == ("unsure" if state == "no answer" else "nothing")
    kept = {again, ended} if state == "no answer" else {again}
    assert set(world.files) == kept and world.cleaner._nothing is None
    # Its job ends within the two minutes, and that is seen.
    assert world.ask(GB) == "freed"
    assert world.passes == 2 and world.files == {}


def test_a_run_ends_at_once_when_slurm_could_have_made_the_difference(world, caplog):
    """It isn't said to be full, and no later run hears it either."""
    world.cleaner.jobs = jobs = cast(Any, _Silent())
    world.put("builds/7", 50 * GB)
    old = world.wheel(2)
    world.wheel(50, LIMIT - world.used, protected=True)
    world.cleaner.start()
    with _signals(caplog) as outcomes:
        assert world.download(_new(1, 4 * GB)) == "store_busy"
    assert (world.passes, jobs.asked, outcomes) == (1, 1, [])
    assert world.deleted == [] and world.cleaner._nothing is None
    # When the other files are enough, it changes nothing.
    assert world.download(_new(2)) is None
    assert world.deleted == [old] and "builds/7" in world.files
    # And when Slurm answers, the store is full.
    jobs.states = lambda jobs: dict.fromkeys(jobs, "queued")
    assert world.download(_new(3, 4 * GB)) == "store_full"


@pytest.mark.parametrize("silent", [True, False])
@pytest.mark.parametrize("larger", [1, 4])
def test_without_slurm_only_the_runs_that_got_room_look_again(world, larger, silent):
    """What was deleted is for another run, so it says nothing about this one's chances."""
    world.cleaner.jobs = cast(Any, _Silent() if silent else _Slurm("queued"))
    build, wheel = world.put("builds/7", 50 * GB), world.wheel(9, GB)
    second = _waiting(world, larger * GB)
    first = _waiting(world, GB)
    if larger == 1:
        first, second = second, first  # Who came first gets it.
    world.cleaner.clean(room=True)
    assert world.space._promised == {first.run: GB}
    world.space.end(first.run)
    assert (first.answer, second.answer) == ("freed", "unsure" if silent else "freed")
    assert world.deleted == [wheel] and set(world.files) == {build}
    assert world.cleaner._requests == [] and world.cleaner._nothing is None


@pytest.mark.parametrize("room", [True, False])
@pytest.mark.parametrize("silent", [True, False])
def test_an_old_build_directory_that_is_replaced_is_seen(world, caplog, silent, room):
    """Its job starts again while it is aside. The new one is that job's, so it may go soon,
    and nothing is remembered."""
    world.cleaner.jobs = slurm = cast(Any, _Slurm())
    build = world.put("builds/7", GB, days=2)
    world.space.removed(-10 * GB)

    def on(step: str) -> None:
        if step == "take":
            world.on = lambda step: None

            def states(jobs):
                world.put(build, 5)
                slurm.silent = silent
                return {} if silent else dict.fromkeys(jobs, "queued")

            slurm.states = states

    world.on = on
    slurm.look = lambda jobs: dict.fromkeys(jobs, "ended")
    request = _waiting(world, 5 * GB) if room else None
    with _signals(caplog) as outcomes:
        world.cleaner.clean(room=room)
    assert [file.disk for file in world.files.values()] == [5] and build in world.files
    assert world.records[-1] == (
        "collected",
        "succeeded",
        "ended",
        {"builds_files": 1, "builds_bytes": GB},
    )
    said = [r for r in world.records if "builds_files" in r[3]]
    assert len(said) == 1 and outcomes == ["removed"]
    assert (world.space._used, world.cleaner._freed) == (9 * GB, GB)
    [line] = [m for m in caplog.messages if "instead of put back" in m]
    assert line.endswith(f"directories=1 bytes={GB}")
    if request is not None:
        assert request.answer == ("unsure" if silent else "nothing")
        assert world.cleaner._nothing is None


def test_more_leftovers_are_ended_after_replaced_ones(world):
    """One look finds three."""
    world.cleaner.jobs = cast(Any, _Slurm("queued"))
    for job in (1, 2, 3, 4):
        world.put(store_cleanup.aside_path(f"builds/{job}", "1" * 32), GB)
        world.put(f"builds/{job}", 5)
    world.cleaner.clean(room=True)
    assert set(world.files) == {f"builds/{job}" for job in (1, 2, 3, 4)}
    assert [r[3]["builds_files"] for r in world.records] == [3, 1]


def test_without_slurm_a_larger_run_ends_in_the_pass_that_helps_a_smaller_one(world):
    world.cleaner.jobs = cast(Any, _Silent())
    world.put("builds/7", 50 * GB)
    wheel = world.wheel(9, GB)
    world.wheel(50, LIMIT - world.used, protected=True)
    calls = [lambda size=size: world.download(_new(size, size * GB)) for size in (4, 1)]
    assert _together(*calls, world=world) == ["store_busy", None]
    assert world.deleted == [wheel] and world.passes == 1


def _cancel(world: World, monkeypatch, request: _Request) -> None:
    """Right before the runs get their answers."""
    real = world.cleaner._answer

    def answer(possible):
        world.cleaner._requests.remove(request)
        real(possible)

    monkeypatch.setattr(world.cleaner, "_answer", answer)


@pytest.mark.parametrize(("larger", "answered"), [(2, "freed"), (4, "unsure")])
def test_without_slurm_a_run_may_take_the_room_of_one_that_was_cancelled(
    world, monkeypatch, larger, answered
):
    world.cleaner.jobs = cast(Any, _Silent())
    world.put("builds/7", 50 * GB)
    world.wheel(9, 2 * GB)
    first, second = _waiting(world, GB), _waiting(world, larger * GB)
    _cancel(world, monkeypatch, first)
    world.cleaner.clean(room=True)
    assert (first.answer, second.answer) == (None, answered)
    promised = {second.run: 2 * GB} if answered == "freed" else {}
    assert world.space._promised == promised
    world.space.end(second.run)


@pytest.mark.parametrize(
    ("third", "wheels", "answered"),
    [
        (1, 2, "freed"),  # Exactly the room of the cancelled one.
        (2, 2, "unsure"),
        (2, 3, "freed"),  # It looks again, and one more wheel can go for it.
        (3, 3, "unsure"),
    ],
)
def test_without_slurm_only_the_room_of_the_cancelled_run_is_there_for_others(
    world, monkeypatch, third, wheels, answered
):
    world.cleaner.jobs = cast(Any, _Silent())
    world.put("builds/7", 50 * GB)
    for number in range(wheels):
        world.wheel(9 + number, GB)
    cancelled, helped, other = (_waiting(world, size * GB) for size in (1, 1, third))
    _cancel(world, monkeypatch, cancelled)
    world.cleaner.clean(room=True)
    assert (cancelled.answer, helped.answer, other.answer) == (None, "freed", answered)
    assert len(world.deleted) == 2
    promised = {helped.run: GB} | ({other.run: GB} if third == 1 else {})
    assert world.space._promised == promised
    for request in (helped, other):
        world.space.end(request.run)


def _three_downloads(world: World, monkeypatch) -> list[Any]:
    """Runs of 1, 1 and 2 GB wait, and Slurm is silent. The first one is cancelled when 2 GB
    were deleted. Each of the unused wheels has 1 GB."""
    world.put("builds/7", LIMIT - world.used)
    cancelled = threading.Event()
    real, requests = world.cleaner._answer, world.cleaner._requests

    def answer(possible):
        if not cancelled.is_set():
            [first] = [r for r in requests if cast(Any, r.run).wheels == [_new(1, GB)]]
            cancelled.set()
            deadline = time.monotonic() + 30
            while first in requests and time.monotonic() < deadline:
                with world.cleaner._changed:
                    world.cleaner._changed.notify_all()
                time.sleep(0.001)
        real(possible)

    monkeypatch.setattr(world.cleaner, "_answer", answer)
    return _together(
        lambda: world.download(_new(1, GB), wanted=lambda age: not cancelled.is_set()),
        lambda: world.download(_new(2, GB)),
        lambda: world.download(_new(3, 2 * GB)),
        world=world,
    )


def test_without_slurm_the_next_pass_makes_room_for_a_run_that_looks_again(world, monkeypatch):
    world.cleaner.jobs = cast(Any, _Silent())
    wheels = [world.wheel(number, GB) for number in (11, 10, 9)]
    first, *others = _three_downloads(world, monkeypatch)
    assert isinstance(first, DownloadStopped) and others == [None, None]
    assert world.deleted == wheels and world.passes == 2
    assert {f"wheels/{_new(number).sha256}" for number in (2, 3)} < set(world.files)
    assert world.used == LIMIT


def test_without_slurm_a_run_looks_again_only_once_for_the_same_files(world, monkeypatch):
    """Another run needs the last wheel by then."""
    world.cleaner.jobs = cast(Any, _Silent())
    last = [world.wheel(number, GB) for number in (11, 10, 9)][-1]

    def on(step: str) -> None:
        if step == "take" and world.passes == 2:
            world.uses[_sha(9)] = StoreUse(True, timedelta())

    world.on = on
    first, *others = _three_downloads(world, monkeypatch)
    assert isinstance(first, DownloadStopped) and others == [None, "store_busy"]
    assert last in world.files and len(world.deleted) == 2
    assert (world.passes, world.steps.count("take")) == (2, 2)


@pytest.mark.parametrize("looked", ["silent", "ended"])
def test_without_slurm_a_build_is_no_room_to_look_again_for(world, monkeypatch, looked):
    """It has far more than the run needs, but nobody knows whether it can go."""
    world.cleaner.jobs = jobs = cast(Any, _Silent())
    if looked == "ended":  # Silent only once its directory is aside.
        jobs.look = lambda builds: dict.fromkeys(builds, "ended")
    for number in (11, 10):
        world.wheel(number, GB)
    first, *others = _three_downloads(world, monkeypatch)
    assert isinstance(first, DownloadStopped) and others == [None, "store_busy"]
    assert "builds/7" in world.files and world.passes == 1


def test_without_slurm_a_run_that_has_its_room_comes_before_a_smaller_one(world, monkeypatch):
    """The smaller one didn't fit beside the one that is cancelled."""
    world.cleaner.jobs = cast(Any, _Silent())
    world.put("builds/7", 50 * GB)
    world.wheel(9, 5 * GB)
    cancelled = _waiting(world, GB, 3 * GB)
    smaller, helped = _waiting(world, 3 * GB), _waiting(world, 2 * GB, 4 * GB)
    _cancel(world, monkeypatch, cancelled)
    world.cleaner.clean(room=True)
    assert (helped.answer, smaller.answer) == ("freed", "unsure")
    assert world.space._promised == {helped.run: 4 * GB}
    world.space.end(helped.run)


def test_with_slurm_a_run_looks_again_when_another_one_was_cancelled(world, monkeypatch):
    world.wheel(9, 2 * GB)
    cancelled, helped, other = (_waiting(world, GB) for _ in range(3))
    _cancel(world, monkeypatch, cancelled)
    world.cleaner.clean(room=True)
    assert (helped.answer, other.answer) == ("freed", "freed")
    assert world.space._promised == {helped.run: GB}
    world.space.end(helped.run)


def test_without_slurm_a_run_is_not_left_out_for_one_that_got_no_room(world):
    """The files go back each time, so the pass ends before any run has its room."""
    world.cleaner.jobs = cast(Any, _Silent())
    world.put("builds/7", 50 * GB)
    world.wheel(9)
    requests = world.cleaner._requests
    larger = _waiting(world, 3 * GB)
    _waiting(world, 2 * GB)

    def on(step: str) -> None:
        if step == "take":  # The smaller one is cancelled, and another one comes.
            requests.pop()
            _waiting(world, 2 * GB)

    world.on = on
    world.cleaner.clean(room=True)
    smaller = requests[1]
    assert (larger.answer, smaller.answer, world.deleted) == (None, None, [])
    world.on = lambda step: None
    world.cleaner.clean(room=True)
    world.space.end(smaller.run)
    assert (larger.answer, smaller.answer) == ("unsure", "freed")


def test_a_pass_that_fails_without_slurm_is_tried_again(world):
    world.cleaner.jobs = cast(Any, _Silent())
    world.put("builds/7", 50 * GB)
    request = _waiting(world, GB)

    def on(step: str) -> None:
        if step == "survey wheels":
            raise SSHTimeoutError("away")

    world.on = on
    world.cleaner.clean(room=True)
    assert request.answer == "failed"


def test_builds_are_counted_over_several_groups(world, monkeypatch):
    monkeypatch.setattr(store_cleanup, "ASIDE_FILES", 1)
    world.cleaner.jobs = cast(Any, _Slurm())
    for job in (7, 8, 9):
        world.put(f"builds/{job}", GB)
    request = _waiting(world, 5 * GB)
    world.cleaner.clean(room=True)
    # All of them are gone, so nothing may end soon.
    assert request.answer == "nothing" and world.cleaner._nothing is not None
    assert world.files == {} and world.steps.count("settle") == 3


def test_a_build_that_stays_aside_does_not_stop_the_memory_for_good(world):
    """The next pass finds it among what is aside, and deletes nothing there."""
    world.cleaner.jobs = cast(Any, _Slurm())
    world.put("builds/7", GB)
    world.stuck.add("7")
    world.cleaner.start()
    assert [world.ask(3 * GB) for _ in range(3)] == ["nothing"] * 3
    assert world.passes == 2


@pytest.mark.parametrize(("size", "answer"), [(10, None), (3, "store_busy")])
def test_a_wheel_of_unknown_size_takes_what_there_is_without_slurm(world, size, answer):
    """A whole step isn't there, but what it needs may be."""
    world.cleaner.jobs = cast(Any, _Silent())
    world.put("builds/7", 10)
    small = world.wheel(2, size)
    world.wheel(50, LIMIT - world.used - 1, protected=True)
    _slices(world, [5, 11])
    world.cleaner.start()
    assert world.download(_new(1, None)) == answer
    assert world.deleted == ([small] if answer is None else [])


def test_a_wheel_of_unknown_size_takes_what_there_is(world):
    """Less than a step is unused, and it is enough."""
    small = world.wheel(2, 10)
    world.wheel(50, LIMIT - 11, protected=True)
    _slices(world, [5, 11])
    world.cleaner.start()
    assert world.download(_new(1, None)) is None and world.deleted == [small]
    # And without anything to delete it ends.
    _slices(world, [5, 11])
    assert world.download(_new(2, None)) == "store_full"


def test_the_free_space_is_a_reason_too(world):
    world.free = 2 * GB
    path = world.wheel(2)

    def on(step: str) -> None:
        if step == "prepare" and world.deleted:
            world.free = 5 * GB

    world.on = on
    world.cleaner.start()
    assert world.download(_new(1)) is None and world.deleted == [path]


# Bytes ---------------------------------------------------------------------------------


@pytest.mark.parametrize("aside", [False, True])
def test_deleted_bytes_are_not_taken_off_twice(aside):
    """The partial file of a download goes while its last step still runs."""
    space, wheel = Space(50 * GB), _new(1, 10 * GB)
    other = _new(2, 10 * GB)
    state = StoreState(20 * GB, 10**15, (False,), (0,))
    assert space.admit("A", state, [wheel]) == space.admit("B", state, [other]) == 0
    space.holds("A", wheel, 4 * GB)
    space.holds("B", other, 5 * GB)
    name = partial_name(wheel.sha256, wheel.size, wheel.url) + "login-1"
    path = f"partial/.gc.{'7' * 32}.{name}" if aside else f"partial/{name}"
    space.removed(4 * GB, [StoreFile(path, "1", "1.0", 1, 4 * GB, 1, timedelta())])
    # 25 are there, and 10 and 5 are still needed.
    unknown = StoreState(None, 10**15, (False,), (0,))
    assert space.admit("C", unknown, [_new(3, 10 * GB + 1)]) == 1
    space.holds("A", wheel, GB)
    assert space.admit("C", unknown, [_new(3, 10 * GB)]) == 0
    assert space.admit("D", unknown, [_new(4, GB)]) == GB


def test_more_than_was_known_can_be_deleted():
    """What comes next counts in full all the same."""
    space = Space(50 * GB)
    space.removed(GB)
    space.holds("A", _new(2, None), 50 * GB + 2)
    assert space.exceeded("A") == 2


# The daily pass --------------------------------------------------------------------------


def test_the_daily_pass(world, caplog):
    wheel = world.wheel(90)
    old, new = world.partial(_sha(98), days=7), world.partial(_sha(97), days=7 - 1 / 86400)
    world.uses[_sha(5)], world.uses[_sha(0)] = StoreUse(False, DAY), StoreUse(False, DAY / 2)
    world.uses[_sha(6)] = StoreUse(False, DAY)
    also = world.put(f"lists/{_sha(6)}", 4)
    listed, recent = world.put(f"lists/{_sha(5)}", 5), world.put(f"lists/{_sha(0)}", 9)
    aside = store_cleanup.aside_path(world.partial(_sha(96), 5), "7" * 32)
    world._rename(f"partial/{_sha(96)}.{'1' * 32}.login-1", aside)
    world.swept = Swept(2, 7, 0)
    world.space.removed(-60 * GB)
    with _signals(caplog) as outcomes:
        world.cleaner.clean(room=False)
    assert outcomes == ["removed"]
    assert set(world.deleted) == {f"partial/{_sha(96)}.{'1' * 32}.login-1", old, listed, also}
    assert world.files.keys() == {wheel, new, recent}
    assert world.records == [
        ("collecting", "succeeded", "leftovers", {"partial_files": 1, "partial_bytes": 5}),
        ("collected", "succeeded", "leftovers", {"partial_files": 1, "partial_bytes": 5}),
        ("collecting", "succeeded", "leftovers", {}),
        ("collected", "succeeded", "leftovers", {"leftovers_files": 2, "leftovers_bytes": 7}),
        ("collecting", "succeeded", "age", {"partial_files": 1, "partial_bytes": GB}),
        ("collected", "succeeded", "age", {"partial_files": 1, "partial_bytes": GB}),
        ("collecting", "succeeded", "age", {"lists_files": 2, "lists_bytes": 9}),
        ("collected", "succeeded", "age", {"lists_files": 2, "lists_bytes": 9}),
    ]
    # Everything that went is taken off what is known.
    assert world.space._used == 60 * GB - GB - 5 - 7 - 9


def test_claims_that_stay_are_said_once_a_day(world, caplog):
    world.swept = Swept(0, 0, 2)
    with _signals(caplog) as outcomes:
        world.cleaner.clean(room=False)
    assert outcomes == []
    [warning] = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
    assert warning.endswith("claims=2") and "nest-store" not in warning


@pytest.mark.parametrize(
    ("error", "failed"),
    [
        (WheelStoreError("too_young"), False),
        (WheelStoreError("missing", {"what": "store"}), False),
        (WheelStoreError("missing", {"what": "marker"}), False),
        (WheelStoreError("missing", {"what": "wheels"}), True),
        (WheelStoreError("unsafe", {"rule": "platform", "what": "marker"}), True),
        (WheelStoreError("busy"), True),
        (SSHTimeoutError("cut off"), True),
        (DatabaseError("away"), True),
        (RuntimeError("bug"), True),
    ],
)
def test_how_a_pass_ends(world, caplog, error, failed):
    def on(step: str) -> None:
        if step == "sweep":
            raise error

    world.on = on
    with _signals(caplog) as outcomes:
        world.cleaner.clean(room=False)
    assert outcomes == ["failed"] * failed
    assert any(record.levelno >= logging.ERROR for record in caplog.records) == failed
    assert world.steps.count("sweep") == (3 if str(error).endswith("busy") else 1)
    assert not any(step.startswith("survey partial") for step in world.steps)


@pytest.mark.parametrize(
    ("reason", "outcome"), [("too_young", "succeeded"), ("no_answer", "failed")]
)
def test_a_sweep_without_a_result_is_recorded(world, reason, outcome):
    def on(step: str) -> None:
        if step == "sweep":
            raise WheelStoreError(reason)

    world.on = on
    world.cleaner.clean(room=False)
    assert world.records == [
        ("collecting", "succeeded", "leftovers", {}),
        ("collected", outcome, "leftovers", {}),
    ]


def test_a_store_that_is_too_young_gives_no_room(world, caplog):
    world.wheel(2)

    def on(step: str) -> None:
        if step == "take":
            raise WheelStoreError("too_young")

    world.on = on
    world.cleaner.start()
    with _signals(caplog) as outcomes:
        assert (world.ask(GB), world.ask(GB)) == ("nothing", "nothing")
    assert outcomes == [] and world.passes == 1


def test_a_short_wait_for_a_busy_store(world):
    left = [2]

    def on(step: str) -> None:
        if step == "take" and left[0]:
            left[0] -= 1
            raise WheelStoreError("busy")

    world.on = on
    path = world.wheel(2)
    world.cleaner.start()
    assert world.ask(GB) == "freed" and world.deleted == [path]


def test_without_an_audit_record_nothing_is_deleted(world, caplog):
    path = world.partial(_sha(98), days=9)
    world.audit_fails = True
    with _signals(caplog) as outcomes:
        world.cleaner.clean(room=False)
        world.cleaner.start()
        assert world.ask(GB) == "failed"
    assert outcomes == ["failed"] * 2
    assert world.files.keys() == {path} and world.deleted == [] and world.records == []


@pytest.mark.parametrize(("count", "failed"), [(20, False), (21, True)])
def test_a_few_files_that_stay_aside_do_not_stop_the_cleanup(
    world, caplog, monkeypatch, count, failed
):
    monkeypatch.setattr(World.survey, "__defaults__", None)
    monkeypatch.setattr(World.survey, "__kwdefaults__", {"after": "", "limit": 500})
    for number in range(100, 100 + count):
        world.stuck.add(_sha(number))
        world.partial(_sha(number))
        name = f"partial/{_sha(number)}.{'1' * 32}.login-1"
        world._rename(name, store_cleanup.aside_path(name, "7" * 32))
    other = world.wheel(2)
    world.cleaner.start()
    with _signals(caplog) as outcomes:
        assert world.ask(GB) == ("failed" if failed else "freed")
    assert outcomes == (["failed", "kept"] if failed else ["kept", "removed"])
    assert (other in world.files) == failed


def test_a_file_that_stays_aside_after_an_error_ends_the_pass(world, caplog):
    """The error counts, not that there is only one such file."""
    first, second = world.partial(_sha(98), days=9), world.put(f"lists/{_sha(5)}", 9)
    world.uses[_sha(5)] = StoreUse(False, DAY)
    world.stuck.add(_sha(98))

    def on(step: str) -> None:
        if step == "use" and "take" in world.steps:
            raise DatabaseError("away")

    world.on = on
    with _signals(caplog) as outcomes:
        world.cleaner.clean(room=False)
    assert outcomes == ["failed", "kept"]
    assert first not in world.files and second in world.files
    assert world.steps[-1] == "settle"
    assert any("DatabaseError" in message for message in caplog.messages)


def test_leftovers_are_ended_before_anything_else(world, caplog):
    """More than one look finds, and one that a run needs again."""
    for number in range(100, 107):
        path = world.partial(_sha(number))
        world._rename(path, store_cleanup.aside_path(path, "7" * 32))
    world.uses[_sha(103)] = StoreUse(True, timedelta())
    with _signals(caplog) as outcomes:
        world.cleaner.clean(room=False)
    assert outcomes == ["put_back", "removed"]
    assert len(world.deleted) == 6 and len(world.files) == 1
    assert world.steps.index("sweep") > max(
        n for n, step in enumerate(world.steps) if step == "survey aside"
    )


def test_a_lost_end_stops_the_pass_and_is_recorded(world, caplog):
    def on(step: str) -> None:
        if step == "settle":
            raise SSHTimeoutError("cut off")

    world.on = on
    world.partial(_sha(98), days=9)
    listed = world.put(f"lists/{_sha(5)}", 9)
    world.uses[_sha(5)] = StoreUse(False, DAY)
    with _signals(caplog) as outcomes:
        world.cleaner.clean(room=False)
    assert outcomes == ["failed", "kept"] and listed in world.files
    assert world.records[-1] == ("collected", "failed", "age", {})
    # The next one ends it.
    world.on = lambda step: None
    world.cleaner.clean(room=False)
    assert world.files == {}


def test_a_pass_each_day(world, monkeypatch):
    monkeypatch.setattr(store_cleanup, "FIRST", 0.0)
    done = threading.Semaphore(0)
    real = world.cleaner.clean
    rooms: list[bool] = []

    def clean(*, room):
        rooms.append(room)
        real(room=room)
        done.release()

    def tick() -> None:
        with world.cleaner._changed:
            world.cleaner._changed.notify_all()

    world.cleaner.clean = clean
    world.cleaner.start()
    assert done.acquire(timeout=20)
    world.now = store_cleanup.EVERY - 1
    tick()
    assert not done.acquire(timeout=0.3)
    world.now += 1
    tick()
    assert done.acquire(timeout=20)
    # A run that needs room doesn't move the daily one.
    world.now += 100
    assert world.ask(GB) == "nothing" and done.acquire(timeout=20)
    world.now += store_cleanup.EVERY - 100
    tick()
    assert done.acquire(timeout=20)
    assert rooms == [False, False, True, False]


def _passes(world: World) -> list[str]:
    """What each pass was for."""
    rooms: list[str] = []
    real = world.cleaner.clean

    def clean(*, room: bool) -> None:
        rooms.append("room" if room else "daily")
        real(room=room)

    world.cleaner.clean = clean
    return rooms


def test_runs_that_keep_asking_do_not_put_the_daily_pass_off(world, monkeypatch):
    monkeypatch.setattr(store_cleanup, "FIRST", 10.0)
    for number in range(2, 12):
        world.wheel(number)
    rooms = _passes(world)
    asked: list[threading.Thread] = []
    answers: list[Any] = []
    real = world.cleaner._answer

    def answer(possible: int | None) -> None:
        """Another run comes at the end of each pass, so one always waits."""
        if len(asked) < 5:
            waiting = len(world.cleaner._requests)
            asked.append(threading.Thread(target=lambda: answers.append(world.ask(3 * GB))))
            asked[-1].start()
            world.requests(waiting + 1)
            world.now += 4
        real(possible)

    world.cleaner._answer = answer
    world.cleaner.start()
    assert world.ask(3 * GB) == "freed"
    for thread in asked:
        thread.join(20)
        assert not thread.is_alive()
    assert answers == ["freed"] * 5
    # It was due after 10 seconds: three passes of 4.
    assert rooms == ["room"] * 3 + ["daily"] + ["room"] * 3


def test_a_run_that_waits_during_the_daily_pass_uses_what_that_frees(world, monkeypatch):
    """The pass after it answers, and deletes nothing when that was enough."""
    monkeypatch.setattr(store_cleanup, "FIRST", 0.0)
    old, wheel = world.partial(_sha(98), days=9), world.wheel(2)
    rooms = _passes(world)
    assert _together(lambda: world.ask(GB), world=world) == ["freed"]
    assert rooms == ["daily", "room"]
    assert world.deleted == [old] and wheel in world.files


def test_a_daily_pass_that_fails_is_not_repeated_for_each_run(world, monkeypatch):
    monkeypatch.setattr(store_cleanup, "FIRST", 0.0)
    world.wheel(2)

    def on(step: str) -> None:
        if step == "sweep":
            raise SSHTimeoutError("cut off")

    world.on = on
    rooms = _passes(world)
    assert _together(lambda: world.ask(GB), world=world) == ["freed"]
    assert world.ask(GB) == "nothing"
    assert rooms == ["daily", "room", "room"]


def test_the_first_pass_is_not_at_once(world):
    world.cleaner.start()
    time.sleep(0.2)
    assert world.steps == []


def test_a_closed_cleaner_stops_after_its_files(world):
    paths = [world.partial(_sha(number), days=9) for number in range(100, 125)]
    world.on = lambda step: world.cleaner.close() if step == "take" else None
    world.cleaner.clean(room=False)
    assert len(world.deleted) == 20 and set(world.files) | set(world.deleted) == set(paths)
    assert not any(".gc." in path for path in world.files)
