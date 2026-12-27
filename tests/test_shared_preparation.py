"""Runs that share one preparation (#435): `shared_preparation.py`.

The registry, the login node and the downloader are stand-ins, and most tests move the
clock and call the timer themselves. `Registry` checks what the database would: only a
known, uncancelled attempt still waits.
"""

from __future__ import annotations

import random
import threading
import time
from typing import Any, cast
from uuid import uuid4

import pytest
from test_wheel_store import _wheel

from nest.db.connection import DatabaseError
from nest.db.packages import DownloadProgress, PackageRegistry
from nest.package_download import (
    Downloaded,
    DownloadFailed,
    DownloadStopped,
    PackageDownloader,
)
from nest.shared_preparation import (
    Check,
    DownloadSlots,
    Key,
    LimitReached,
    Member,
    MemberDropped,
    Outcome,
    Preparations,
    Slot,
    Times,
    WaitingFull,
)
from nest.wheel_selection import Refusal, SelectionError, UnsupportedPackagesError

KEY, OTHER = Key("a" * 64, "x86_64"), Key("b" * 64, "x86_64")
FILES = (b"pyproject", b"lock")
LIST = "1" * 64
REFUSALS = (Refusal("demo", "1.0", "no_wheel"),)
WAIT = 20.0


class Registry:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cancelled: set[int] = set()
        self.joined: list[int] = []
        self.listed: list[int] = []
        self.ends: dict[int, str | None] = {}
        self.updates: list[dict[int, Any]] = []
        self.errors: list[Exception] = []
        self.refuse_list = False

    def keep_waiting(self, waiting):
        with self.lock:
            if self.errors:
                raise self.errors.pop(0)
            self.updates.append(dict(waiting))
            return frozenset(waiting) - self.cancelled

    def join_download(self, attempt, environment):
        self.joined.append(attempt)
        return attempt not in self.cancelled

    def list_wheels(self, attempts, **listing):
        if self.refuse_list:
            return frozenset()
        found = frozenset(attempts) - self.cancelled
        self.listed.extend(found)
        return found

    def finish_downloads(self, attempts, *, reason=None):
        for attempt in attempts:
            self.ends.setdefault(attempt, reason)
        return frozenset(attempts)


class Downloads:
    """Runs until the test says how it ends, asking `wanted` all the time."""

    def __init__(self) -> None:
        self.running = 0
        self.most = 0
        self.started = 0
        self.lock = threading.Lock()
        self.end = threading.Event()
        self.error: Exception | None = None

    def run(self, wheels, *, begin, wanted, progress):
        with self.lock:
            self.running += 1
            self.started += 1
            self.most = max(self.most, self.running)
        try:
            if not begin(LIST, [w.sha256 for w in wheels], 1):
                raise DownloadStopped
            progress(DownloadProgress("downloading", 0, 1))
            while not self.end.wait(0.002):
                if not wanted(0):
                    raise DownloadStopped
            if self.error is not None:
                raise self.error
            return Downloaded(LIST, ())
        finally:
            with self.lock:
                self.running -= 1


class World:
    def __init__(self, total: int = 4, **options: Any):
        self.now = 0.0
        self.registry, self.downloads = Registry(), Downloads()
        self.slots = DownloadSlots(total)
        self.answers: list[Any] = []
        self.selections: list[Any] = []
        self.asked: list[float | None] = []
        self.selected: list[Any] = []
        self.numbers = iter(range(1, 10**6))
        self.shared = Preparations(
            self.ready,
            self.select,
            cast(PackageDownloader, self.downloads),
            cast(PackageRegistry, self.registry),
            uuid4(),
            self.slots,
            Times(build=1000.0),
            clock=lambda: self.now,
            **options,
        )

    def ready(self, key, timeout):
        self.asked.append(timeout)
        answer = self.answers.pop(0) if self.answers else False
        if isinstance(answer, Exception):
            raise answer
        return answer

    def select(self, files, architecture, principal):
        self.selected.append(principal)
        answer = self.selections.pop(0) if self.selections else (_wheel(),)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def join(self, principal: str = "alice", key: Key = KEY, size: int = 1) -> Member:
        return self.shared.join(key, FILES, principal, size=size)

    def admit(self, member: Member) -> int:
        attempt = next(self.numbers)
        member.admitted(attempt)
        self.now += 0.001  # So that the order of admission is clear.
        return attempt

    def waiting(self, principal: str = "alice", key: Key = KEY) -> Member:
        """An admitted member, with no check before."""
        member = self.join(principal, key)
        self.admit(member)
        return member

    def until(self, condition) -> None:
        """Runs the timer's work until something is so."""
        deadline = time.monotonic() + WAIT
        while not condition():
            assert time.monotonic() < deadline, "it never happened"
            self.shared.pump()
            time.sleep(0.002)

    def downloading(self, count: int = 1) -> None:
        self.until(lambda: self.downloads.running == count)

    def finish_download(self) -> None:
        self.downloads.end.set()
        self.until(lambda: self.downloads.running == 0)

    def settled(self) -> None:
        """Nothing is left: no slot, no group, no memory, no thread at work."""
        self.until(lambda: not self.shared._groups and not self.downloads.running)
        assert self.slots.held() == 0 and self.shared._bytes == 0


@pytest.fixture
def world():
    world = World()
    yield world
    world.shared.close()


def state(member: Member) -> Any:
    found = member.wait(0)
    return found and (found.state, found.reason)


# Before admission -----------------------------------------------------------------------


def test_the_first_call_asks_and_the_others_use_its_answer(world):
    members = [world.join(name) for name in ("alice", "bob", "carol")]
    results: list[Check] = []
    threads = [threading.Thread(target=lambda m=m: results.append(m.check(WAIT))) for m in members]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT)
    assert [r.state for r in results] == ["download"] * 3
    assert len(world.asked) == len(world.selected) == world.slots.held() == 1
    for member in members:
        member.leave()
    world.settled()


def test_a_ready_environment_needs_no_slot(world):
    world.answers = [True]
    with world.join() as member:
        assert member.check(1).state == "ready"
        assert world.slots.held() == 0 and world.selected == []
        world.admit(member)
        world.until(lambda: state(member) == ("ready", None))
    world.settled()


def test_refused_packages_are_the_same_object_before_and_after_admission(world):
    world.selections = [UnsupportedPackagesError(REFUSALS)] * 2
    with world.join() as first, world.join("bob") as second:
        check = first.check(1)
        assert (check.state, check.refusals) == ("unsupported", REFUSALS)
        assert second.check(1) is check
        assert world.slots.held() == 0
        world.admit(second)
        world.until(lambda: state(second) == ("failed", "unsupported"))
        assert second.wait(0).check is check
    # The login node didn't answer before admission: the later check says the same.
    world.answers = [None, False]
    with world.join() as late:
        assert late.check(1).state == "no_answer"
        world.admit(late)
        world.now += 15
        world.until(lambda: state(late) == ("failed", "unsupported"))
        assert late.wait(0).check == check
    assert world.asked[-1] is None
    world.settled()


@pytest.mark.parametrize("error", [SelectionError("busy"), RuntimeError("canary")])
def test_a_selector_without_an_answer_gives_back_the_slot(world, error):
    world.selections = [error]
    with world.join() as member:
        assert member.check(1).state == "no_answer"
        assert world.slots.held() == 0
        world.admit(member)
        world.now += 15
        world.downloading()
    world.settled()


def test_a_lock_that_cannot_be_read_is_refused_with_its_reason(world):
    world.selections = [SelectionError("lock_unreadable")]
    with world.join() as member:
        assert member.check(1) == Check("unsupported", (), "lock_unreadable")


def test_limits_name_whose_they_are(world):
    held = [world.join("alice", Key(c * 64, "x86_64")) for c in "cd"]
    assert [m.check(1).state for m in held] == ["download"] * 2
    with world.join("alice") as third:
        assert third.check(1) == Check("limit", limit=LimitReached("user", 2))
        # Another user of the same environment still may.
        with world.join("bob") as bob:
            assert bob.check(1).state == "download"
            assert third.check(1).state == "download"
            fourth = world.join("carol", OTHER)
            assert fourth.check(1).state == "download"
            with world.join("dave", Key("e" * 64, "x86_64")) as dave:
                assert dave.check(1) == Check("limit", limit=LimitReached("platform", 4))
            fourth.leave()
    for member in held:
        member.leave()
    world.settled()


def test_a_call_that_joins_a_running_download_does_not_wait_for_it(world):
    with world.waiting():
        world.downloading()
        with world.join("bob") as bob:
            assert bob.check(0.01).state == "download"
    world.settled()


def test_a_run_that_is_not_admitted_in_time_is_dropped_and_told_so(world):
    member = world.join()
    member.check(1)
    world.now = 60
    world.shared.tick()
    assert world.slots.held() == 1
    world.now = 61
    world.shared.tick()
    assert world.slots.held() == 0
    with pytest.raises(MemberDropped):
        member.admitted(1)
    member.leave()
    # Joined again after admission, it waits for a slot like any other run.
    with world.waiting():
        world.downloading()
        assert world.slots.held() == 1
    world.settled()


def test_the_memory_of_waiting_requests_is_bounded():
    world = World(max_waiting_bytes=10)
    first = world.join(size=6)
    with pytest.raises(WaitingFull):
        world.join(size=5)
    world.join(size=4).leave()
    first.leave()
    first.leave()
    world.join(size=10).leave()
    world.settled()


# The download and who leads ------------------------------------------------------------------


def test_one_download_and_one_build_for_all(world):
    a, b, c = (world.waiting(name) for name in ("alice", "bob", "carol"))
    world.downloading()
    assert a.progress() == b.progress() == DownloadProgress("downloading", 0, 1)
    world.finish_download()
    world.until(lambda: state(a) == ("build", None))
    assert a.wait(0).list_sha256 == LIST and state(b) is None
    assert world.slots.held() == 1  # Until the build slot is taken.
    b.build_slot_taken()
    b.built("ready")
    assert world.slots.held() == 1 and state(c) is None  # It doesn't build.
    a.build_slot_taken()
    assert world.slots.held() == 0
    a.built("ready")
    assert state(b) == state(c) == ("ready", None)
    assert world.downloads.started == 1
    assert world.registry.ends == {1: None, 2: None, 3: None}
    for member in (a, b, c):
        member.leave()
    world.settled()


@pytest.mark.parametrize("result", ["shared_failure", "own_failure", "leaves"])
@pytest.mark.parametrize("took_slot", [True, False])
def test_how_a_build_ends(world, result, took_slot):
    a, b = world.waiting("alice"), world.waiting("bob")
    world.downloading()
    world.finish_download()
    world.until(lambda: state(a) == ("build", None))
    if took_slot:
        a.build_slot_taken()
    a.leave() if result == "leaves" else a.built(result)
    if result == "shared_failure":
        assert state(b) == ("failed", "build_failed") and world.slots.held() == 0
    else:
        world.until(lambda: state(b) == ("build", None))
        assert world.slots.held() == (not took_slot)
        assert world.slots._held["alice"] == 0
        a.build_slot_taken()  # Too late: it changes nothing for the new builder.
        assert world.slots.held() == (not took_slot)
    a.leave()
    b.leave()
    world.settled()


def test_a_failed_download_ends_every_run_with_its_code(world):
    a, b, early = world.waiting("alice"), world.waiting("bob"), world.join("carol")
    world.downloading()
    world.downloads.error = DownloadFailed("damaged", "c" * 64)
    world.finish_download()
    expected = Outcome("failed", "damaged", ("c" * 64,))
    world.until(lambda: a.wait(0) is not None)
    assert a.wait(0) == b.wait(0) == expected
    world.admit(early)  # It joined before the end.
    assert early.wait(0) == expected
    assert world.registry.ends == {1: "damaged", 2: "damaged"}
    with world.join() as later:  # A new call starts anew.
        assert later.check(1).state == "download"
    for member in (a, b, early):
        member.leave()
    world.settled()


@pytest.mark.parametrize(
    ("error", "reason"), [(DatabaseError("x"), "database"), (RuntimeError("x"), "internal")]
)
def test_an_unexpected_end_of_the_download(world, error, reason):
    with world.waiting() as member:
        world.downloading()
        world.downloads.error = error
        world.finish_download()
        world.until(lambda: state(member) == ("failed", reason))
    world.settled()


def test_the_next_leader_is_the_first_below_its_limit(world):
    # bob already leads two downloads.
    others = [world.waiting("bob", Key(c * 64, "x86_64")) for c in "cd"]
    world.downloading(2)
    a, b, c = world.waiting("alice"), world.waiting("bob"), world.waiting("carol")
    world.downloading(3)
    a.leave()
    world.until(lambda: world.slots._held["carol"] == 1)
    assert world.slots.held() == 3 and world.slots._held["alice"] == 0
    # Only bob is left: he exceeds his limit, and starts nothing new.
    c.leave()
    world.until(lambda: world.slots._held["bob"] == 3)
    with world.join("bob", OTHER) as new:
        assert new.check(1).limit == LimitReached("user", 2)
    others[0].leave()
    world.downloading(2)
    with world.join("bob", OTHER) as new:
        assert new.check(1).limit == LimitReached("user", 2)
    others[1].leave()
    b.leave()
    world.settled()


STEPS = ["checked", "admitted", "downloading", "building", "slot taken"]


@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("how", ["leaves", "cancelled elsewhere", "raises"])
@pytest.mark.parametrize("others", [True, False])
def test_a_leader_that_goes_at_any_step(world, step, how, others):
    second = world.waiting("bob") if others and step != "checked" else None
    if second is not None:
        world.now += 1
    leader = world.join("alice")
    member_attempt = None
    if step == "checked":
        leader.check(1)
        second = world.waiting("bob") if others else None
    else:
        member_attempt = world.admit(leader)
        leader._admitted_at = -1.0  # The longest-waiting one.
    if step not in ("checked", "admitted"):
        world.downloading()
        assert world.shared._groups[KEY].lead is leader
    if step in ("building", "slot taken"):
        world.finish_download()
        world.until(lambda: state(leader) == ("build", None))
    if step == "slot taken":
        leader.build_slot_taken()
    if how == "cancelled elsewhere" and member_attempt is not None:
        world.registry.cancelled.add(member_attempt)
        world.now += 15
        world.shared.tick()
        if step not in ("building", "slot taken"):
            assert state(leader) == ("lost", None)
    if how == "raises":
        with pytest.raises(KeyError), leader:
            raise KeyError
    leader.leave()
    if second is not None:
        world.downloads.end.set()
        world.until(lambda: state(second) == ("build", None))
        assert world.slots._held["alice"] == 0
        second.build_slot_taken()
        second.built("ready")
        second.leave()
    world.settled()


def _transfers(monkeypatch) -> list[Any]:
    """Everyone who gets a slot, however briefly."""
    got: list[Any] = []
    take, hand_over = DownloadSlots.take, Slot.hand_over

    def taken(slots, principal):
        found = take(slots, principal)
        if isinstance(found, Slot):
            got.append(principal)
        return found

    def handed(slot, principal):
        got.append(principal)
        hand_over(slot, principal)

    monkeypatch.setattr(DownloadSlots, "take", taken)
    monkeypatch.setattr(Slot, "hand_over", handed)
    return got


def test_a_lead_never_goes_to_a_cancelled_run(world, monkeypatch):
    a, cancelled, c = world.waiting("alice"), world.waiting("bob"), world.waiting("carol")
    world.downloading()
    got = _transfers(monkeypatch)
    with world.shared._lock:  # The download can't notice the cancellation first.
        world.registry.cancelled.add(2)
        a.leave()
        world.shared._choose_lead(world.shared._groups[KEY])
    assert got == ["carol"] and state(cancelled) == ("lost", None)
    cancelled.leave()
    c.leave()
    world.settled()


def test_a_download_goes_on_for_a_run_that_is_not_admitted_yet(world):
    first = world.waiting()
    world.downloading()
    with world.join("bob") as second:
        first.leave()
        group = world.shared._groups[KEY]
        assert world.shared._wanted(group, 0) and world.shared._wanted(group, 15)
        time.sleep(0.05)
        assert world.downloads.running == world.downloads.started == 1
        world.admit(second)
        world.until(lambda: world.slots._held["bob"] == 1)
    world.settled()


def test_a_slot_never_goes_to_a_cancelled_run(monkeypatch):
    world = World(total=1)
    got = _transfers(monkeypatch)
    first = world.waiting("alice", OTHER)
    world.downloading()
    cancelled, waits = world.waiting("bob"), world.waiting("carol")
    world.now += 15
    world.until(lambda: cancelled._slot_wait is not None)
    assert cancelled._attempt is not None
    world.registry.cancelled.add(cancelled._attempt)
    first.leave()
    world.until(lambda: world.slots._held["carol"] == 1)
    assert state(cancelled) == ("lost", None) and got == ["alice", "carol"]
    cancelled.leave()
    waits.leave()
    world.settled()


def test_a_run_that_joins_a_download_nobody_wanted_starts_it_again(world):
    first = world.waiting()
    world.downloading()
    with world.shared._lock:  # The download can't notice before bob has joined.
        first.leave()
        second = world.join("bob")
    world.admit(second)
    world.now += 1
    world.downloading()
    second.leave()
    world.settled()


def test_without_a_recorded_list_nothing_runs_and_nothing_spins(world):
    world.registry.refuse_list = True
    with world.waiting():
        world.until(lambda: world.downloads.started == 1 and not world.downloads.running)
        for _ in range(20):
            world.shared.pump()
            time.sleep(0.005)
        assert world.downloads.started == 1
    world.now += 1
    world.settled()


# Time --------------------------------------------------------------------------------------


def test_each_run_has_its_own_two_hours(world):
    a = world.waiting("alice")
    world.downloading()
    world.now = 4000
    world.shared.tick()
    b = world.waiting("bob")
    for now in (7000, 7201):
        world.now = now
        world.shared.tick()
    assert state(a) == ("failed", "download_timeout") and state(b) is None
    assert world.registry.ends == {1: "download_timeout"}
    world.until(lambda: world.slots._held["bob"] == 1)
    assert world.downloads.running == 1
    a.leave()
    b.leave()
    world.settled()


def test_an_admitted_run_waits_ten_minutes_for_a_slot():
    world = World(total=1)
    holder = world.waiting("alice", OTHER)
    world.downloading()
    a = world.waiting("bob")
    world.until(lambda: a._slot_wait is not None)
    start = world.now
    world.now = start + 300
    world.shared.tick()
    b = world.waiting("carol")  # Joins a group that waits already.
    for later in (590, 601):
        world.now = start + later
        world.shared.tick()
    assert state(a) == ("failed", "slot_timeout") and state(b) is None
    for later in (890, 902):
        world.now = start + later
        world.shared.tick()
    assert state(b) == ("failed", "slot_timeout")
    for member in (a, b, holder):
        member.leave()
    world.settled()


def test_the_wait_for_another_runs_build_ends(world):
    a, b = world.waiting("alice"), world.waiting("bob")
    world.downloading()
    world.finish_download()
    world.until(lambda: state(a) == ("build", None))
    since = world.now
    for later in (500, 999, 1001):
        world.now = since + later
        world.shared.tick()
    assert state(b) == ("failed", "build_wait_timeout")
    assert state(a) == ("build", None)
    a.leave()
    b.leave()
    world.settled()


# The timer, the database and callbacks ----------------------------------------------------------


def _deadlock() -> DatabaseError:
    error = DatabaseError("deadlock")
    error.sqlstate = "40P01"
    return error


def test_a_deadlock_is_tried_again_at_once(world):
    with world.waiting() as member:
        world.registry.errors = [_deadlock()]
        world.now += 100
        world.shared.tick()
        assert world.registry.updates[0] == {1: None}
        assert member._updated == pytest.approx(world.now)


def test_a_run_that_cannot_be_updated_for_five_minutes_is_lost(world):
    with world.waiting() as member:
        world.registry.errors = [DatabaseError("away")] * 1000
        for now in (100, 299):
            world.now = now
            world.shared.tick()
        assert state(member) is None
        world.now = 302
        world.shared.tick()
        assert state(member) == ("lost", None)


def test_one_statement_updates_every_run(world):
    members = [world.waiting(n, k) for n in "abc" for k in (KEY, OTHER)]
    world.shared.tick()
    assert len(world.registry.updates[0]) == 6
    for member in members:
        member.leave()
    world.settled()


def test_a_download_asks_the_database_as_often_as_it_must(world):
    a, b = world.waiting("alice"), world.waiting("bob")
    group = world.shared._groups[KEY]
    world.shared._update([group], {1: None, 2: None})
    count = len(world.registry.updates)
    world.now += 14
    assert world.shared._wanted(group, 15)
    assert len(world.registry.updates) == count
    assert world.shared._still_waits(a)  # One run's answer says nothing about the others.
    world.now += 2
    assert world.shared._wanted(group, 15)
    assert len(world.registry.updates) == count + 2
    assert world.shared._wanted(group, 0)
    assert len(world.registry.updates) == count + 3
    world.registry.errors = [DatabaseError("away")] * 2
    world.now += 100
    assert world.shared._wanted(group, 15)
    with pytest.raises(DatabaseError):
        world.shared._wanted(group, 0)
    # Cancelled in another Controller.
    world.registry.cancelled = {1, 2}
    assert not world.shared._wanted(group, 0)
    assert state(a) == state(b) == ("lost", None)
    a.leave()
    b.leave()


def test_callbacks_that_raise_or_block_stop_nobody(world, caplog):
    world.answers = [True, True]
    bad, slow, good = (world.join(n) for n in "abc")
    release, called = threading.Event(), threading.Event()
    names: list[str] = []

    def raises(outcome):
        raise RuntimeError("broken")

    def blocks(outcome):
        names.append(threading.current_thread().name)
        release.wait(WAIT)

    bad.notify(raises)
    slow.notify(blocks)
    good.notify(lambda outcome: called.set())
    with pytest.raises(RuntimeError):
        good.notify(blocks)
    for member in (bad, slow, good):
        world.admit(member)
    world.now += 15
    world.until(lambda: state(good) == ("ready", None) and names != [])
    # The callback blocks, and the timer goes on for others.
    with world.waiting("dave", OTHER) as other:
        world.now += 16
        world.until(lambda: state(other) == ("ready", None))
        world.shared.tick()
    assert names == ["nest-package-callbacks"] and not called.is_set()
    assert "callback failed" in caplog.text and "over 15 seconds" in caplog.text
    release.set()
    assert called.wait(WAIT)
    for member in (bad, slow, good):
        member.leave()
    world.settled()


def test_the_timer_thread_goes_on_after_an_error(world, monkeypatch):
    calls = threading.Semaphore(0)

    def tick():
        calls.release()
        raise RuntimeError("broken")

    monkeypatch.setattr(world.shared, "tick", tick)
    thread = threading.Thread(target=world.shared.serve)
    thread.start()
    assert calls.acquire(timeout=WAIT)
    world.now += 100
    assert calls.acquire(timeout=WAIT)
    world.shared.close()
    thread.join(WAIT)
    assert not thread.is_alive()


def test_the_timer_and_close_never_wait_for_a_download(world, monkeypatch):
    """Its step, or its turn, can take minutes."""
    entered, release = threading.Event(), threading.Event()

    def stuck(wheels, **calls):
        entered.set()
        release.wait(WAIT)
        raise DownloadStopped

    monkeypatch.setattr(world.downloads, "run", stuck)
    member = world.waiting()
    world.until(entered.is_set)
    start = time.monotonic()
    world.now += 15
    world.shared.tick()
    member.leave()
    assert world.slots.held() == 1  # The step still runs.
    world.shared.close()
    assert time.monotonic() - start < WAIT / 2
    release.set()


def test_close_wakes_everyone_and_starts_nothing(world):
    timer = threading.Thread(target=world.shared.serve)
    timer.start()
    a, b, c = world.waiting("alice"), world.waiting("bob"), world.join("carol", OTHER)
    called: list[Outcome] = []
    done = threading.Event()
    b.notify(lambda outcome: (called.append(outcome), done.set()))
    results: list[Outcome | None] = []
    blocked = threading.Thread(target=lambda: results.append(a.wait()))
    blocked.start()
    world.until(lambda: world.downloads.running == 1)
    world.shared.close()
    world.shared.close()
    for thread in (timer, blocked):
        thread.join(WAIT)
        assert not thread.is_alive()
    assert done.wait(WAIT) and called == results == [Outcome("closed")]
    assert c.check(1).state == "closed"
    late = world.join("dave")
    assert late.wait(0) == Outcome("closed")
    again = threading.Event()
    late.notify(lambda outcome: again.set())
    assert again.wait(WAIT)
    for member in (a, b, c, late):
        member.leave()
    deadline = time.monotonic() + WAIT
    while world.downloads.running and time.monotonic() < deadline:
        time.sleep(0.01)
    assert world.downloads.running == world.slots.held() == 0
    assert world.downloads.started == 1
    assert world.registry.ends == {}  # Left to recovery.


# Many threads at once -----------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(3))
def test_many_threads_never_lose_or_invent_a_slot(seed):
    world = World(total=3)
    world.downloads.end.set()
    world.shared._clock = time.monotonic
    stop, errors, bad = threading.Event(), [], []
    timer = threading.Thread(target=world.shared.serve)
    timer.start()
    counts: dict[str, int] = {}
    numbers, lock = iter(range(1, 10**6)), threading.Lock()

    def watch():
        while not stop.is_set():
            with world.slots._lock:
                held = dict(world.slots._held)
            if any(n < 0 for n in held.values()) or sum(held.values()) > 3:
                bad.append(held)
            time.sleep(0.0005)

    def ticks():
        while not stop.is_set():
            world.shared.tick()
            time.sleep(0.001)

    def run(number: int) -> None:
        rng = random.Random(seed * 100 + number)
        try:
            for _ in range(15):
                key = Key(rng.choice("abcd") * 64, "x86_64")
                with world.join(rng.choice(["alice", "bob", "carol"]), key) as member:
                    if rng.random() < 0.5 and member.check(5).state == "limit":
                        continue
                    if rng.random() < 0.2:
                        continue
                    with lock:
                        attempt = next(numbers)
                    member.admitted(attempt)
                    if rng.random() < 0.2:
                        time.sleep(rng.random() / 200)
                        world.registry.cancelled.add(attempt)
                    if rng.random() < 0.2:
                        continue
                    found = member.wait(WAIT)
                    assert found is not None, "it waited for ever"
                    with lock:
                        counts[found.state] = counts.get(found.state, 0) + 1
                    if found.state == "build":
                        if rng.random() < 0.7:
                            member.build_slot_taken()
                        if rng.random() < 0.7:
                            member.built(rng.choice(["ready", "shared_failure", "own_failure"]))
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    helpers = [threading.Thread(target=f) for f in (watch, ticks)]
    runs = [threading.Thread(target=run, args=(n,)) for n in range(12)]
    for thread in helpers + runs:
        thread.start()
    for thread in runs:
        thread.join(90)
        assert not thread.is_alive()
    stop.set()
    for thread in helpers:
        thread.join(WAIT)
    assert errors == [] and bad == []
    assert counts["build"] and counts["ready"] and counts["lost"]
    assert world.downloads.most <= 3
    world.settled()
    world.shared.close()
    timer.join(WAIT)
