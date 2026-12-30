"""Runs that share one preparation (#435): `shared_preparation.py`.

The registry, the login node and the downloader are stand-ins, and most tests move the
clock and call the timer themselves. `Registry` checks what the database would: only a
known, uncancelled attempt still waits.
"""

from __future__ import annotations

import os
import random
import subprocess
import sys
import threading
import time
from collections.abc import Hashable
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from test_wheel_store import _wheel

from nest.audit import AuditLog
from nest.db.connection import DatabaseError
from nest.db.packages import DownloadProgress, PackageRegistry
from nest.errors import DatabaseUnavailableError
from nest.package_audit import DownloadAudit, Requester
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
    TooManyStarts,
    WaitingFull,
    _Threads,
)
from nest.wheel_selection import Refusal, SelectionError, UnsupportedPackagesError

KEY, OTHER = Key("a" * 64, "x86_64"), Key("b" * 64, "x86_64")
FILES = (b"pyproject", b"lock")
LIST = "1" * 64
REFUSALS = (Refusal("demo", "1.0", "no_wheel"),)
WAIT = 20.0


def _who(attempt: int) -> Requester:
    return Requester(f"exec-{attempt}", uuid4(), uuid4())


class Audit(AuditLog):
    """Keeps the records. `fail` counts required ones that can't be stored."""

    def __init__(self) -> None:
        super().__init__(None)
        self.records: list[dict[str, Any]] = []
        self.fail = 0

    def record(self, event, outcome, **values):
        if values.get("required") and self.fail:
            self.fail -= 1
            raise DatabaseUnavailableError("down")
        self.records.append({"event": event, "outcome": outcome, **values})

    def told(self) -> list[tuple[str, str]]:
        return [(r["resource_id"], r["reason"]) for r in self.records]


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
        if attempt in self.cancelled:
            return False
        self.joined.append(attempt)
        return True

    def list_wheels(self, attempts, **listing):
        if self.refuse_list:
            return frozenset()
        found = frozenset(attempts) - self.cancelled
        self.listed.extend(found)
        return found

    def finish_downloads(self, attempts, *, reason=None):
        # Only a waiting run's row, if it has one.
        found = {a for a in attempts if a in self.joined} - self.cancelled - set(self.ends)
        self.ends.update(dict.fromkeys(found, reason))
        return frozenset(found)


class Downloads:
    """Runs until the test says how it ends, asking `wanted` all the time."""

    def __init__(self) -> None:
        self.running = 0
        self.begun = 0  # Those of them that have told their progress.
        self.most = 0
        self.started = 0
        self.lock = threading.Lock()
        self.end = threading.Event()
        self.error: Exception | None = None
        self.silent = False  # The login node never answers the store's first step.

    def run(self, wheels, *, begin, wanted, progress, gained):
        with self.lock:
            self.running += 1
            self.started += 1
            self.most = max(self.most, self.running)
        begun = 0
        try:
            if not begin(LIST, [w.sha256 for w in wheels], 1):
                raise DownloadStopped
            if not self.silent:
                progress(DownloadProgress("downloading", 0, 1))
            self.gained = gained
            with self.lock:
                begun = 1
                self.begun += 1
            while not self.end.wait(0.002):
                if not wanted(0):
                    raise DownloadStopped
            if self.error is not None:
                raise self.error
            return Downloaded(LIST, ())
        finally:
            with self.lock:
                self.running -= 1
                self.begun -= begun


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

    def join(self, principal: Hashable = "alice", key: Key = KEY, size: int = 1) -> Member:
        return self.shared.join(key, FILES, principal, size=size)

    def admit(self, member: Member) -> int:
        attempt = next(self.numbers)
        member.admitted(attempt, _who(attempt))
        self.now += 0.001  # So that the order of admission is clear.
        return attempt

    def waiting(self, principal: Hashable = "alice", key: Key = KEY) -> Member:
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
        self.until(lambda: self.downloads.running == self.downloads.begun == count)

    def finish_download(self) -> None:
        self.downloads.end.set()
        self.until(lambda: self.downloads.running == 0)

    def settled(self) -> None:
        """Nothing is left: no slot, no group, no memory, no thread at work."""
        self.until(lambda: not self.shared._groups and not self.downloads.running)
        # A thread gives the slot back a moment after its download has ended.
        self.until(lambda: self.slots.held() == 0)
        assert self.shared._bytes == 0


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


def _again(world: World) -> Member:
    """An admitted run whose environment was ready, and is gone."""
    member = world.shared.join(KEY, FILES, "bob", size=1, fresh=True)
    world.admit(member)
    return member


def test_a_run_whose_environment_is_gone_gets_no_old_answer(world):
    world.answers = [True, False]
    with world.join() as other:
        assert other.check(1).state == "ready"
        with _again(world) as member:
            world.downloading()
            assert (len(world.asked), state(member)) == (2, None)
            world.admit(other)  # The new answer is for everybody.
            world.finish_download()
            world.until(lambda: member.outcome is not None)
            assert (state(member), state(other)) == (("build", None), None)
            member.built("ready")
            assert state(other) == ("ready", None)
    world.settled()


def test_an_environment_that_is_there_again_is_asked_about_once(world):
    world.answers = [True, True]
    with world.join() as other:
        assert other.check(1).state == "ready"
        with _again(world) as member:
            world.until(lambda: state(member) == ("ready", None))
            assert len(world.asked) == 2
    world.settled()


def test_a_run_that_joins_a_ready_environment_doesnt_ask_again(world):
    world.answers = [True]
    with world.join() as first:
        assert first.check(1).state == "ready"
        with world.join("bob") as second:
            assert second.check(1).state == "ready"
            assert len(world.asked) == 1
    world.settled()


@pytest.mark.parametrize("answers", [[True, False], [True, True], [None, False], [False]])
def test_a_question_that_was_asked_before_the_environment_was_gone(world, monkeypatch, answers):
    """Only its yes is out of date."""
    asked, go = threading.Event(), threading.Event()
    world.answers = list(answers)
    ready = world.shared._ready

    def held(key, timeout):
        answer = ready(key, timeout)
        if len(world.asked) == 1:
            asked.set()
            assert go.wait(WAIT)
        return answer

    monkeypatch.setattr(world.shared, "_ready", held)
    with world.join() as other:
        found: list[Check] = []
        thread = threading.Thread(target=lambda: found.append(other.check(WAIT)))
        thread.start()
        assert asked.wait(WAIT)
        with _again(world) as member:
            go.set()
            thread.join(WAIT)
            if answers == [True, True]:  # It is there again.
                world.until(lambda: state(member) == ("ready", None))
                assert found[0].state == "ready"
            else:
                world.now += 20
                world.downloading()
                assert found[0].state == ("no_answer" if answers[0] is None else "download")
                world.downloads.end.set()
            assert len(world.asked) == len(answers)
            assert not member._group.outdated
    world.settled()


def test_a_run_whose_environment_is_gone_leaves_a_known_no_alone(world):
    with world.join() as other:
        assert other.check(1).state == "download"
        with _again(world) as member:
            assert member._group is other._group
            world.downloading()
            assert len(world.asked) == len(world.selected) == 1
    world.finish_download()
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
    b.built("ready")
    assert state(c) is None  # It doesn't build.
    a.built("ready")
    assert state(b) == state(c) == ("ready", None)
    assert world.downloads.started == 1
    assert world.registry.ends == {1: None, 2: None, 3: None}
    for member in (a, b, c):
        member.leave()
    world.settled()


@pytest.mark.parametrize("result", ["shared_failure", "own_failure", "leaves"])
def test_how_a_build_ends(world, result):
    a, b = world.waiting("alice"), world.waiting("bob")
    world.downloading()
    world.finish_download()
    world.until(lambda: state(a) == ("build", None))
    a.leave() if result == "leaves" else a.built(result)
    if result == "shared_failure":
        assert state(b) == ("failed", "build_failed")
    else:
        world.until(lambda: state(b) == ("build", None))
        a.built("ready")  # Too late: it changes nothing for the new builder.
        assert world.shared._groups[KEY].builder is b
    assert world.slots.held() == 0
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


STEPS = ["checked", "admitted", "downloading", "building"]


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
    if step == "building":
        world.finish_download()
        world.until(lambda: state(leader) == ("build", None))
    if how == "cancelled elsewhere" and member_attempt is not None:
        world.registry.cancelled.add(member_attempt)
        world.now += 15
        world.shared.tick()
        if step != "building":
            assert state(leader) == ("lost", None)
    if how == "raises":
        with pytest.raises(KeyError), leader:
            raise KeyError
    leader.leave()
    if second is not None:
        world.downloads.end.set()
        world.until(lambda: state(second) == ("build", None))
        assert world.slots._held["alice"] == 0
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


def test_a_download_stops_until_a_run_is_admitted(world):
    """The run that isn't admitted yet keeps the slot, but nothing is downloaded for it."""
    first = world.waiting()
    world.downloading()
    with world.join("bob") as second:
        first.leave()
        group = world.shared._groups[KEY]
        assert not world.shared._wanted(group, 0) and not world.shared._wanted(group, 15)
        world.until(lambda: not group.working)
        world.now += 30
        for _ in range(3):
            world.shared.tick()
        assert (world.downloads.running, world.downloads.started) == (0, 1)
        assert world.slots.held() == 1
        world.admit(second)
        world.downloading()
        assert (world.downloads.started, world.slots._held["bob"]) == (2, 1)
    world.settled()


def test_calls_at_the_same_time_start_no_more_than_the_limit():
    """One call for each environment that exists already is free, also when it was made a
    moment ago."""
    world = World()
    left, asked = [None] * 3, []
    barrier = threading.Barrier(16)
    joined: list[Member] = []
    refused: list[int] = []

    def may_start(principal):
        asked.append(principal)
        time.sleep(0.002)  # Another call would get in here.
        return bool(left) and left.pop() is None

    def call(number: int) -> None:
        # Twelve different environments, and four calls for one more.
        key = Key(f"{min(number, 12):064x}", "x86_64")
        barrier.wait(WAIT)
        try:
            joined.append(world.shared.join(key, FILES, "alice", size=1, may_start=may_start))
        except TooManyStarts:
            refused.append(number)

    threads = [threading.Thread(target=call, args=(n,)) for n in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT)
    groups = world.shared._groups
    assert len(groups) == 3 and len(joined) + len(refused) == 16
    assert len(asked) == len(refused) + 3  # Whoever found an environment wasn't counted.
    # Whichever three they are, another call for one of them is free.
    joined += [world.shared.join(k, FILES, "bob", size=1, may_start=may_start) for k in groups]
    assert len(asked) == len(refused) + 3
    assert sum(len(g.members) for g in groups.values()) == world.shared._bytes == len(joined)
    assert world.asked == [] and world.slots.held() == 0
    for member in joined:
        member.leave()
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


def _row_states(registry: Registry) -> set[int]:
    """The attempts whose row is still open."""
    return set(registry.joined) - set(registry.ends)


@pytest.mark.parametrize("error", [None, DownloadFailed("store_full")])
@pytest.mark.parametrize("known", [True, False])
def test_a_run_that_joins_while_the_end_is_recorded_has_its_row_ended(
    world, monkeypatch, error, known
):
    """`known`: the timer recorded it before the end was written, or only comes later."""
    a = world.waiting("alice")
    world.downloading()
    joined: list[Member] = []
    real = world.registry.finish_downloads

    def finish(attempts, *, reason=None):
        if not joined:
            joined.append(world.waiting("bob"))
            if known:
                timer = threading.Thread(target=world.shared.pump)
                timer.start()
                timer.join(0.1)  # It may have to wait for this call.
        return real(attempts, reason=reason)

    monkeypatch.setattr(world.registry, "finish_downloads", finish)
    world.downloads.error = error
    world.finish_download()
    world.until(lambda: a.wait(0) is not None and joined)
    b = joined[0]
    if error is None:
        world.until(lambda: not _row_states(world.registry) and 2 in world.registry.ends)
        assert state(b) is None
        a.built("ready")
    world.until(lambda: b.wait(0) is not None)
    assert _row_states(world.registry) == set()
    assert world.registry.ends[1] == (error and error.reason)
    for member in (a, b):
        member.leave()
    world.settled()


def test_a_row_added_while_the_rows_are_ended(world, monkeypatch):
    """The timer is about to add bob's row when the download fails."""
    a = world.waiting("alice")
    world.downloading()
    entered, release = threading.Event(), threading.Event()
    real = world.registry.join_download

    def slow(attempt, environment):
        entered.set()
        release.wait(WAIT)
        return real(attempt, environment)

    monkeypatch.setattr(world.registry, "join_download", slow)
    b = world.waiting("bob")
    timer = threading.Thread(target=world.shared.pump)
    timer.start()
    assert entered.wait(WAIT)
    world.downloads.error = DownloadFailed("damaged")
    world.downloads.end.set()
    time.sleep(0.05)
    assert b.wait(0) is None
    release.set()
    timer.join(WAIT)
    assert b.wait(WAIT) == a.wait(WAIT) == Outcome("failed", "damaged")
    assert world.registry.ends == {1: "damaged", 2: "damaged"}
    a.leave()
    b.leave()
    world.settled()


def test_a_late_run_gets_no_row_after_its_end(world):
    """The download's thread is about to record a run that the timer ends."""
    world.shared._times = Times(download=100.0)
    a = world.waiting("alice")
    world.downloading()
    b = world.waiting("bob")
    group = b._group

    class Watched:
        lock = threading.Lock()
        left = 2  # The timer ends alice's row first and then bob's.

        def __enter__(self):
            self.lock.acquire()

        def __exit__(self, *_):
            self.lock.release()
            if threading.current_thread() is not threading.main_thread():
                return
            self.left -= 1
            if not self.left:
                other = threading.Thread(target=world.shared._record, args=(group,))
                other.start()
                other.join(WAIT)

    group.recording = cast(threading.Lock, Watched())
    world.now += 101
    world.shared.tick()
    assert state(a) == state(b) == ("failed", "download_timeout")
    assert _row_states(world.registry) == set()
    a.leave()
    b.leave()
    world.settled()


@pytest.mark.parametrize("error", ["store_full", "download_timeout"])
def test_a_row_is_ended_before_the_run_gets_its_outcome(world, error):
    """With the outcome the run fails, and then its row can't be ended any more."""
    if error == "download_timeout":
        world.shared._times = Times(download=100.0)
    a = world.waiting()
    world.downloading()
    rows: list[dict[int, str | None]] = []
    a.notify(lambda outcome: rows.append(dict(world.registry.ends)))
    ended = world.shared._end

    def end(member, outcome):
        rows.append(dict(world.registry.ends))
        ended(member, outcome)

    world.shared._end = end
    if error == "download_timeout":
        world.now += 101
        world.shared.tick()
    else:
        world.downloads.error = DownloadFailed(error)
        world.finish_download()
    world.until(lambda: len(rows) == 2)
    assert rows == [{1: error}] * 2
    a.leave()
    world.settled()


def test_an_end_that_the_database_missed_is_written_later(world, monkeypatch):
    a = world.waiting()
    world.downloading()
    real, left = world.registry.finish_downloads, [2]

    def finish(attempts, *, reason=None):
        if left[0]:
            left[0] -= 1
            raise DatabaseError("away")
        return real(attempts, reason=reason)

    monkeypatch.setattr(world.registry, "finish_downloads", finish)
    world.finish_download()
    world.until(lambda: state(a) == ("build", None))
    assert world.registry.ends == {1: None}
    a.leave()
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
    # Whose limit it is, as a refusal before admission says it.
    found = [member.wait(0) for member in (a, b)]
    assert [f and f.limit for f in found] == [LimitReached("platform", 1)] * 2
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


def test_no_run_is_told_that_nothing_was_submitted_once_a_build_was(world):
    """Also when the store had every package, so that no download began."""
    world.shared._times = Times(download=100.0, build=1000.0)
    world.downloads.silent = True
    a, b = world.waiting("alice"), world.waiting("bob")
    world.downloading()
    world.finish_download()
    world.until(lambda: state(a) == ("build", None))
    since = world.now
    for later in (101, 999):
        world.now = since + later
        world.shared.tick()
        assert state(b) is None
    world.now = since + 1001
    world.shared.tick()
    assert state(b) == ("failed", "build_wait_timeout")
    a.leave()
    b.leave()
    world.settled()


@pytest.mark.parametrize("ending", ["timeout", "lost"])
def test_a_run_that_ended_stays_so_when_the_group_ends_later(world, ending):
    """Its reservation is released, so it must never be told to go on."""
    a = world.waiting("alice")
    calls: list[Outcome] = []
    a.notify(calls.append)
    world.downloading()
    world.now += 7000
    b = world.waiting("bob")
    if ending == "timeout":
        expected = Outcome("failed", "download_timeout")
        world.now += 300
    else:
        expected = Outcome("lost")
        world.registry.cancelled.add(1)
    world.shared.tick()
    assert a.wait(0) == expected and b.wait(0) is None
    world.finish_download()
    world.until(lambda: state(b) == ("build", None))
    b.built("ready")
    assert a.wait(0) == expected
    # One thread makes all calls in order, so a second call for `a` would be before this one.
    after = threading.Event()
    b.notify(lambda outcome: after.set())
    assert after.wait(WAIT) and calls == [expected]
    a.leave()
    b.leave()
    world.settled()


@pytest.mark.parametrize("changed", [0, 1], ids=["pyproject.toml", "uv.lock"])
def test_other_files_never_join_whatever_the_key(world, changed):
    """Two Projects: neither learns anything about the other's lock."""
    a = world.waiting(("project-a", "alice"))
    group = a._group
    before = (list(group.members), group.files, world.shared._bytes, dict(world.shared._groups))
    files = list(FILES)
    files[changed] = b"canary-mine"
    with pytest.raises(ValueError) as caught:
        world.shared.join(KEY, (files[0], files[1]), ("project-b", "bob"), size=5)
    after = (list(group.members), group.files, world.shared._bytes, dict(world.shared._groups))
    assert before == after
    text = str(caught.value)
    for secret in (KEY.environment_id, "alice", "project", "bob", "canary", "demo", "lock"):
        assert secret not in text
    # The same files join, although they are another object.
    b = world.shared.join(KEY, (bytes(bytearray(FILES[0])), FILES[1]), ("project-b", "bob"), size=5)
    assert b._group is group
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


def test_leaving_ends_a_wait_in_another_thread(world):
    member = world.waiting()
    called: list[Outcome] = []
    member.notify(called.append)
    results: list[Outcome | None] = []
    blocked = threading.Thread(target=lambda: results.append(member.wait()), daemon=True)
    blocked.start()
    time.sleep(0.05)
    member.leave()
    blocked.join(WAIT)
    assert results == [Outcome("lost")]
    time.sleep(0.05)
    assert called == []
    world.settled()


def test_an_unexpected_error_ends_one_group_and_no_other(world, monkeypatch, caplog):
    real = world.registry.join_download

    def broken(attempt, environment):
        if environment == KEY.environment_id:
            raise ValueError("broken")
        return real(attempt, environment)

    monkeypatch.setattr(world.registry, "join_download", broken)
    bad = world.waiting("alice")
    good = world.waiting("bob", OTHER)
    world.downloading()
    world.until(lambda: state(bad) == ("failed", "internal"))
    assert state(good) is None and "failed unexpectedly" in caplog.text
    bad.leave()
    good.leave()
    world.settled()


def test_an_error_during_a_download_keeps_its_slot_until_it_has_stopped(world, monkeypatch):
    a = world.waiting("alice")
    world.downloading()
    release = threading.Event()
    monkeypatch.setattr(world.shared, "_wanted", lambda group, age: not release.is_set())

    def broken(attempt, environment):
        raise ValueError("broken")

    monkeypatch.setattr(world.registry, "join_download", broken)
    b = world.waiting("bob")
    world.until(lambda: state(b) == ("failed", "internal"))
    assert world.downloads.running == world.slots.held() == 1
    release.set()
    world.until(lambda: world.slots.held() == 0)
    a.leave()
    b.leave()
    world.settled()


def test_the_time_limits_hold_when_the_update_fails_unexpectedly(world):
    world.shared._times = Times(download=100.0)
    # Only the timer meets the error. The download asks the same registry on its own
    # thread, and would end with "internal" if it came first.
    world.shared._wanted = lambda group, age: True
    with world.waiting() as member:
        world.downloading()
        world.registry.errors = [cast(Exception, ValueError("broken"))] * 1000
        world.now += 101
        world.shared.tick()
        assert state(member) == ("failed", "download_timeout")
    world.finish_download()
    world.settled()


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
    while (world.downloads.running or world.slots.held()) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert world.downloads.running == world.slots.held() == 0
    assert world.downloads.started == 1
    assert world.registry.ends == {}  # Left to recovery.


def test_no_step_starts_when_close_comes_during_the_question(world, monkeypatch):
    """The database is asked before a step, and the answer comes after `close`."""
    member = world.waiting()
    group = member._group
    assert world.shared._wanted(group, 0)
    keep = world.registry.keep_waiting

    def answer(waiting):
        found = keep(waiting)
        world.shared.close()
        return found

    monkeypatch.setattr(world.registry, "keep_waiting", answer)
    assert not world.shared._wanted(group, 0)


# A slot depends on no callback and no `leave` ---------------------------------------------------------


@pytest.fixture
def one_slot():
    """One download slot, and the thread for callbacks is held by another run's callback."""
    world = World(total=1)
    release, called = threading.Event(), threading.Event()

    def block(outcome):
        called.set()
        release.wait(3 * WAIT)  # Longer than any test waits for a slot.

    blocker = world.waiting("dave", Key("e" * 64, "x86_64"))
    blocker.notify(block)
    world.registry.cancelled.add(cast(int, blocker._attempt))
    world.shared.tick()
    assert called.wait(WAIT) and world.slots.held() == 0
    yield world
    release.set()
    blocker.leave()
    world.downloads.end.set()
    world.settled()


def _end_all(world: World, how: str, *members: Member) -> None:
    """Ends the wait of these runs, which don't leave."""
    for member in members:
        member.notify(lambda outcome, m=member: m.leave())  # The thread is held: not called.
    if how == "timeout":
        world.now += 7201
    else:
        world.registry.cancelled.update(cast(int, m._attempt) for m in members)
    world.shared.tick()
    expected = ("failed", "download_timeout") if how == "timeout" else ("lost", None)
    assert [state(m) for m in members] == [expected] * len(members)
    assert not any(m._gone for m in members)


@pytest.mark.parametrize("how", ["timeout", "lost"])
def test_a_run_that_ended_holds_no_slot_although_it_has_not_left(one_slot, how):
    """The slot is given back when the step has stopped, not earlier and not later."""
    world = one_slot
    a, b = world.waiting("alice"), world.waiting("bob")
    world.downloading()
    group = world.shared._groups[KEY]
    stopping, stop = threading.Event(), threading.Event()
    wanted = world.shared._wanted

    def slow(*args):
        found = wanted(*args)
        if not found:
            stopping.set()
            assert stop.wait(WAIT)
        return found

    world.shared._wanted = slow
    world.until(lambda: group.progress is not None)  # The list is recorded.
    _end_all(world, how, a, b)
    assert stopping.wait(WAIT)
    # Before its admission: refused, because the step still runs.
    with world.join("carol", OTHER) as early:
        assert early.check(1).limit == LimitReached("platform", 1)
    assert world.slots.held() == 1 and group.working
    c = world.waiting("carol", OTHER)
    world.shared.pump()
    stop.set()
    world.until(lambda: world.shared._groups[OTHER].slot is not None)
    assert (world.slots.held(), world.slots._held["carol"]) == (1, 1)
    assert group.slot is None and group.lead is None
    for member in (a, b, c):
        member.leave()
    assert world.downloads.most == 1


@pytest.mark.parametrize("how", ["timeout", "lost"])
@pytest.mark.parametrize("free", [True, False])
def test_a_run_that_joins_after_the_slot_was_given_back_takes_one_again(one_slot, how, free):
    world = one_slot
    a = world.waiting("alice")
    world.downloading()
    _end_all(world, how, a)
    world.until(lambda: world.slots.held() == 0)
    other = None if free else world.waiting("carol", OTHER)
    if other is not None:
        world.until(lambda: world.slots.held() == 1)
        with world.join("bob") as early:
            assert early._group is a._group
            assert early.check(1).limit == LimitReached("platform", 1)
    b = world.waiting("bob")
    assert b._group is a._group
    world.now += 2  # A download that stopped begins again after a second.
    if other is not None:
        for _ in range(3):
            world.shared.pump()
        assert state(b) is None and b._group.slot is None and world.slots.held() == 1
        other.leave()
    world.until(lambda: world.slots._held["bob"] == 1)
    world.downloading()
    assert (world.slots.held(), world.downloads.most) == (1, 1)
    a.leave()
    b.leave()


def test_a_check_after_the_slot_was_given_back_takes_one_again(one_slot):
    world = one_slot
    a = world.waiting("alice")
    world.downloading()
    _end_all(world, "lost", a)
    world.until(lambda: world.slots.held() == 0)
    with world.join("bob") as b:
        assert b.check(1).state == "download" and b._group.lead is b
        assert (world.slots.held(), world.slots._held["bob"]) == (1, 1)
    assert world.slots.held() == 0
    a.leave()


def test_a_builder_that_never_leaves_holds_no_slot(one_slot):
    world = one_slot
    a = world.waiting("alice")
    world.downloading()
    world.downloads.end.set()
    world.until(lambda: state(a) == ("build", None))
    assert world.slots.held() == 0
    c = world.waiting("carol", OTHER)
    world.until(lambda: state(c) == ("build", None))
    # Joining what is downloaded needs no slot, even when there is none.
    world.downloads.end.clear()
    third = world.waiting("dave", Key("c" * 64, "x86_64"))
    world.downloading()
    with world.join("bob") as b:
        assert b.check(1).state == "download"
        world.admit(b)
        a.leave()
        world.until(lambda: state(b) == ("build", None))
        assert (world.slots.held(), world.slots._held["dave"]) == (1, 1)
    c.leave()
    third.leave()


def test_a_run_that_is_not_admitted_yet_keeps_the_slot(one_slot):
    world = one_slot
    a = world.waiting("alice")
    world.downloading()
    b = world.join("bob")
    group = b._group
    assert b.check(1).state == "download"
    _end_all(world, "lost", a)
    world.until(lambda: not group.working)
    assert world.slots.held() == 1 and group.slot is not None
    world.admit(b)
    world.now += 2  # A download that stopped begins again after a second.
    world.downloading()
    assert world.slots._held["bob"] == 1
    b.leave()
    world.until(lambda: world.slots.held() == 0)
    a.leave()


def test_no_slot_is_taken_for_a_download_that_is_over(world):
    """It can end after the timer looked, and gives its slot back then."""
    a = world.waiting()
    world.downloading()
    group = a._group
    world.downloads.end.set()
    deadline = time.monotonic() + WAIT
    while group.working and time.monotonic() < deadline:
        time.sleep(0.002)  # Without the timer.
    assert group.downloaded is not None and world.slots.held() == 0
    assert not world.shared._take_slot(group) and world.slots.held() == 0
    assert world.shared._choose_lead(group) is None
    world.until(lambda: state(a) == ("build", None))
    a.leave()
    world.settled()


def _checked(world: World, principal: str = "alice") -> Member:
    """A member that took a slot in its check. No thread works for its group."""
    member = world.join(principal)
    assert member.check(1).state == "download"
    assert world.slots.held() == 1 and not member._group.working
    return member


@pytest.mark.parametrize("undecided", [True, False])
def test_without_a_step_the_slot_goes_when_the_last_run_ends(world, undecided):
    """Not when only the admitted ones have ended."""
    a = _checked(world)
    b = world.join("bob") if undecided else None
    world.registry.cancelled.add(world.admit(a))
    world.shared.tick()
    assert state(a) == ("lost", None) and not a._gone
    assert world.slots.held() == undecided
    if b is not None:
        b.leave()
        assert world.slots.held() == 0
    a.leave()


@pytest.mark.parametrize("how", ["failed", "closed"])
def test_a_group_that_ended_keeps_no_slot_for_an_undecided_run(world, how):
    a = _checked(world)
    if how == "closed":
        world.shared.close()
        assert world.slots.held() == 0
    else:
        b = world.waiting("bob")
        world.downloading()
        world.downloads.error = DownloadFailed("download_failed")
        world.downloads.end.set()
        world.until(lambda: state(b) is not None)
        world.until(lambda: not a._group.working)
        assert world.slots.held() == 0
        b.leave()
    assert a._outcome is None
    a.leave()


@pytest.mark.parametrize("lead_left", [True, False])
def test_a_download_that_ends_while_the_timer_looks_never_starts_again(
    world, monkeypatch, lead_left
):
    a, b = world.waiting("alice"), world.waiting("bob")
    world.downloading()
    group = a._group
    if lead_left:
        a.leave()
        assert group.lead is None
    name = "_still_waits" if lead_left else "_waiting"
    real = getattr(world.shared, name)

    def ends(argument):
        found = real(argument)
        if group.slot is not None:  # The timer has seen a download that isn't over.
            world.downloads.end.set()
            deadline = time.monotonic() + WAIT
            while group.working and time.monotonic() < deadline:
                time.sleep(0.002)
            assert group.downloaded is not None
        return found

    monkeypatch.setattr(world.shared, name, ends)
    world.shared.pump()
    assert group.slot is None and group.lead is None
    world.until(lambda: group.builder is not None)
    assert world.downloads.started == 1 and world.slots.held() == 0
    a.leave()
    b.leave()
    world.settled()


def test_a_cancelled_run_is_never_told_to_build(world):
    a, b = world.waiting("alice"), world.waiting("bob")
    world.downloading()
    world.downloads.end.set()
    deadline = time.monotonic() + WAIT
    while a._group.working and time.monotonic() < deadline:
        time.sleep(0.002)  # Without the timer.
    world.registry.cancelled.add(cast(int, a._attempt))
    world.until(lambda: state(b) == ("build", None))
    assert state(a) == ("lost", None)
    a.leave()
    b.leave()
    world.settled()


def test_a_slot_is_given_back_once():
    slots = DownloadSlots(4)
    first, second = slots.take("alice"), slots.take("alice")
    assert isinstance(first, Slot) and isinstance(second, Slot)
    first.release()
    first.release()
    first.hand_over("bob")
    assert (slots.held(), slots._held["alice"], slots._held["bob"]) == (1, 1, 0)
    second.hand_over("bob")
    second.release()
    assert slots.held() == slots._held["bob"] == 0


def test_a_member_gives_the_wheels_of_its_own_lock(world):
    with world.join() as member:
        assert member.wheels() == ()
        assert member.check(1).state == "download"
        assert member.wheels() == (_wheel(),)


def test_the_process_ends_although_steps_hang():
    """In a real process: one download and both later checks hang for ten minutes, and
    work is queued behind them. After `close` the process ends, and nothing else began."""
    code = """
import threading, time
from test_shared_preparation import Key, World

world, begun = World(total=1), []

def hang(name):
    begun.append(name)
    time.sleep(600)

world.downloads.run = lambda wheels, **calls: hang("download")
download = world.waiting("alice")
world.until(lambda: begun == ["download"])
world.shared._ready = lambda key, timeout: hang("check")
checks = [world.waiting(f"user{n}", Key(str(n) * 64, "x86_64")) for n in range(4)]
world.until(lambda: len(begun) == 3)
world.shared.close()
time.sleep(0.3)
assert begun == ["download", "check", "check"], begun
assert all(m.wait(0).state == "closed" for m in [download, *checks])
print("closed", world.slots.held())
"""
    tests = str(Path(__file__).parent)
    done = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        env={**os.environ, "PYTHONPATH": tests},
        capture_output=True,
        text=True,
        timeout=60,
    )
    # The slot was still taken: it is gone with the process.
    assert (done.returncode, done.stdout) == (0, "closed 1\n"), done.stderr


def test_threads_begin_at_most_so_much_at_once_and_go_on_after_an_error():
    threads = _Threads(2, "test")
    running, most, done = [], [], threading.Semaphore(0)
    lock = threading.Lock()

    def work(number):
        with lock:
            running.append(number)
            most.append(len(running))
        time.sleep(0.01)
        with lock:
            running.remove(number)
        done.release()
        if number % 3 == 0:
            raise RuntimeError("broken")

    for number in range(12):
        threads.submit(lambda number=number: work(number))
    for _ in range(12):
        assert done.acquire(timeout=WAIT)
    assert max(most) == 2
    threads.close()
    threads.close()
    threads.submit(lambda: done.release())
    assert not done.acquire(timeout=0.1)


def test_after_close_queued_work_is_dropped_and_no_thread_stays():
    before = set(threading.enumerate())
    threads, idle = _Threads(1, "test"), _Threads(1, "test")
    entered, release = threading.Event(), threading.Event()
    begun: list[str] = []

    def hold() -> None:
        entered.set()
        release.wait(WAIT)

    threads.submit(hold)
    threads.submit(lambda: begun.append("queued"))
    assert entered.wait(WAIT)
    for each in (threads, idle):
        each.close()
        each.submit(lambda: begun.append("late"))
    assert idle._threads == 0
    release.set()
    for thread in set(threading.enumerate()) - before:
        thread.join(WAIT)
        assert not thread.is_alive()
    assert begun == []


def test_close_ends_the_threads_that_have_nothing_to_do():
    before = set(threading.enumerate())
    world = World()
    world.answers = [None]
    a, b = world.join("alice"), world.waiting("bob", OTHER)
    assert a.check(1).state == "no_answer"
    world.admit(a)
    world.now += 15  # Then it is asked again, on a thread of its own.
    world.downloading(2)
    world.finish_download()
    left = set(threading.enumerate()) - before
    assert {t.name.rpartition("-")[0] for t in left} == {"nest-package-check", "nest-packages"}
    world.shared.close()
    for thread in left:
        thread.join(WAIT)
        assert not thread.is_alive()
    for member in (a, b):
        member.leave()


# The audit log -----------------------------------------------------------------------------


@pytest.fixture
def audited():
    log = Audit()
    world = World(audit=DownloadAudit(log))
    yield world, log
    world.shared.close()


def test_a_download_is_recorded_before_it_starts_and_when_it_ends(audited):
    world, log = audited
    a = world.waiting("alice")
    world.until(lambda: hasattr(world.downloads, "gained"))
    [start] = log.records
    assert (start["event"], start["outcome"], start["required"]) == (
        "packages.download",
        "succeeded",
        True,
    )
    details = start["details"]
    assert details["planned_files"] == 1 and details["planned_bytes"] == 1
    assert details["hosts"] == _wheel().host
    b = world.waiting("bob")
    world.until(lambda: len(log.records) == 2)
    world.downloads.gained(_wheel(), 100)
    world.downloads.gained(_wheel(), 50)
    world.finish_download()
    world.until(lambda: state(a) == ("build", None))
    assert log.told() == [("exec-1", "started"), ("exec-2", "joined"), ("exec-1", "finished")]
    end = log.records[-1]["details"]
    assert (end["files"], end["bytes"], end["hosts"]) == (1, 150, _wheel().host)
    # One random ID links them, and nothing else does.
    assert len({r["details"]["download_id"] for r in log.records}) == 1
    joined = log.records[1]
    assert set(joined["details"]) == {"download_id"}
    assert joined["project_id"] != start["project_id"]
    # A run that comes for the build has its own record too.
    c = world.waiting("carol")
    world.until(lambda: len(log.records) == 4)
    assert log.told()[-1] == ("exec-3", "joined")
    for member in (a, b, c):
        member.leave()


@pytest.mark.parametrize("fail", [1, 10**6])
def test_nothing_is_downloaded_without_the_first_record(audited, monkeypatch, fail):
    world, log = audited
    log.fail = fail
    begun = []

    def run(wheels, *, begin, wanted, progress, gained):
        for _ in range(3):  # As the real loop does.
            try:
                if begin(LIST, [w.sha256 for w in wheels], 1):
                    begun.append(len(log.records))
                    return Downloaded(LIST, ())
            except DatabaseError:
                continue
        raise DatabaseError("away")

    monkeypatch.setattr(world.downloads, "run", run)
    a = world.waiting()
    world.until(lambda: state(a) is not None)
    if fail == 1:
        assert begun == [1] and state(a) == ("build", None)
        assert log.told() == [("exec-1", "started"), ("exec-1", "finished")]
    else:
        assert begun == [] and state(a) == ("failed", "database")
        assert log.records == []
    a.leave()


def test_a_new_leading_run_closes_the_old_record_although_that_run_is_gone(audited):
    world, log = audited
    a, b = world.waiting("alice"), world.waiting("bob")
    world.until(lambda: len(log.records) == 2)
    world.downloads.gained(_wheel(), 100)
    log.fail = 2
    a.leave()
    # The new record can't be written at first. It is tried again, the old one isn't.
    world.until(lambda: len(log.records) == 4)
    world.downloads.gained(_wheel(), 7)
    world.downloads.error = DownloadFailed("refused", _wheel().sha256)
    world.finish_download()
    world.until(lambda: state(b) is not None)
    assert log.told() == [
        ("exec-1", "started"),
        ("exec-2", "joined"),
        ("exec-1", "handed_over"),
        ("exec-2", "started"),
        ("exec-2", "refused"),
    ]
    assert [r["details"].get("bytes") for r in log.records] == [None, None, 100, None, 7]
    assert [r["outcome"] for r in log.records] == ["succeeded"] * 4 + ["failed"]
    b.leave()


def test_a_download_that_nobody_waits_for_is_closed_and_a_new_one_has_its_own_id(audited):
    world, log = audited
    a, b = world.waiting("alice"), world.join("bob")  # Bob keeps the group.
    world.until(lambda: len(log.records) == 1)
    a.leave()
    world.until(lambda: len(log.records) == 2)
    assert log.told()[-1] == ("exec-1", "stopped")
    world.until(lambda: not b._group.working)
    world.admit(b)
    world.now += 2
    world.until(lambda: len(log.records) == 3)
    assert log.told()[-1] == ("exec-2", "started")  # And it never joined the old one.
    ids = [r["details"]["download_id"] for r in log.records]
    assert ids[0] == ids[1] != ids[2]
    b.leave()


def test_a_run_admitted_while_a_download_stops_belongs_to_the_next_one_only(audited):
    """The download was told to stop, but hasn't yet."""
    world, log = audited
    told, stop = threading.Event(), threading.Event()
    wanted = world.shared._wanted

    def slow(*args):
        found = wanted(*args)
        if not found:
            told.set()
            assert stop.wait(WAIT)
        return found

    world.shared._wanted = slow
    a, b, c = world.waiting("alice"), world.join("bob"), world.join("carol")
    world.until(lambda: len(log.records) == 1)
    a.leave()
    assert told.wait(WAIT)
    world.admit(b)
    world.admit(c)
    for _ in range(3):
        world.shared.pump()
    assert log.told() == [("exec-1", "started")]
    stop.set()
    world.until(lambda: not b._group.working)
    world.now += 2
    world.until(lambda: len(log.records) == 4)
    for _ in range(3):
        world.shared.pump()
    assert log.told() == [
        ("exec-1", "started"),
        ("exec-1", "stopped"),
        ("exec-2", "started"),
        ("exec-3", "joined"),
    ]
    ids = [r["details"]["download_id"] for r in log.records]
    assert ids[0] == ids[1] != ids[2] == ids[3]
    b.leave()
    c.leave()


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_run_admitted_while_a_download_ends_joins_it_once(audited, when):
    world, log = audited
    end = world.shared._end_audit
    a, b = world.waiting("alice"), world.join("bob")

    def ending(group, reason):
        for step in ("before", "after"):
            if step == when:
                world.admit(b)
                for _ in range(3):
                    world.shared.pump()
            if step == "before":
                end(group, reason)

    world.shared._end_audit = ending
    world.until(lambda: len(log.records) == 1)
    world.finish_download()
    world.until(lambda: state(a) == ("build", None) and len(log.records) == 3)
    for _ in range(3):
        world.shared.pump()
    assert sorted(log.told()) == [
        ("exec-1", "finished"),
        ("exec-1", "started"),
        ("exec-2", "joined"),
    ]
    assert len({r["details"]["download_id"] for r in log.records}) == 1
    a.leave()
    b.leave()


def test_a_run_never_joins_the_old_record_before_the_next_download_begins(audited):
    world, log = audited
    a, b, c = world.waiting("alice"), world.join("bob"), world.join("carol")
    world.until(lambda: len(log.records) == 1)
    a.leave()
    world.until(lambda: len(log.records) == 2 and not b._group.working)
    run, entered, go_on = world.downloads.run, threading.Event(), threading.Event()

    def late(*args, **values):
        entered.set()
        assert go_on.wait(WAIT)
        return run(*args, **values)

    world.downloads.run = late
    world.admit(b)
    world.now += 2
    world.until(entered.is_set)
    world.admit(c)
    for _ in range(3):
        world.shared.pump()
    assert log.told() == [("exec-1", "started"), ("exec-1", "stopped")]
    go_on.set()
    world.until(lambda: len(log.records) == 4)
    assert log.told()[2:] == [("exec-2", "started"), ("exec-3", "joined")]
    ids = [r["details"]["download_id"] for r in log.records]
    assert ids[0] == ids[1] != ids[2] == ids[3]
    b.leave()
    c.leave()


def test_a_run_admitted_after_a_download_failed_joins_no_record(audited):
    """Its record is closed, but the runs haven't been told yet."""
    world, log = audited
    end = world.shared._end_audit
    a, b = world.waiting("alice"), world.join("bob")

    def ending(group, reason):
        end(group, reason)
        world.admit(b)
        world.shared.pump()

    world.shared._end_audit = ending
    world.downloads.error = DownloadFailed("store_full")
    world.until(lambda: len(log.records) == 1)
    world.finish_download()
    world.until(lambda: state(a) == state(b) == ("failed", "store_full"))
    assert log.told() == [("exec-1", "started"), ("exec-1", "store_full")]
    a.leave()
    b.leave()


def test_a_run_without_a_name_is_refused_when_downloads_are_recorded(audited):
    world, _ = audited
    member = world.join()
    with pytest.raises(ValueError, match="audit"):
        member.admitted(1)
    member.leave()


def test_a_refused_check_delays_no_waiting_run():
    """The login node answered, so the wheels are chosen at once for whoever waits."""
    world = World(total=2)  # One slot for each principal.
    first = world.waiting("alice", OTHER)
    world.downloading()
    asking, waits = world.join("alice"), world.waiting("bob")
    assert asking.check(1).limit == LimitReached("user", 1)
    asking.leave()
    now = world.now
    world.downloading(2)
    assert world.now == now and len(world.asked) == 2
    for member in (first, waits):
        member.leave()
    world.settled()


# Many threads at once -----------------------------------------------------------------------------


class _Watched:
    """The state's lock, which checks the rule of the slots each time it is given back."""

    def __init__(self, world: World):
        self.world = world
        self.lock = world.shared._lock
        self.depth = 0
        self.groups: set[Any] = set()
        self.broken: list[str] = []

    def __enter__(self):
        self.lock.acquire()
        self.depth += 1

    def __exit__(self, *exc):
        self.depth -= 1
        if self.depth == 0:
            self.check()
        self.lock.release()

    def check(self) -> None:
        self.groups.update(self.world.shared._groups.values())
        held = [g for g in self.groups if g.slot is not None]
        for group in held:
            waits = any(m._outcome is None for m in group.members)
            if not group.slot.held or not (
                group.working or (waits and group.downloaded is None and group.final is None)
            ):
                self.broken.append(f"a slot for nobody: {group}")
        if len(held) != self.world.slots.held():
            self.broken.append(f"{len(held)} groups have {self.world.slots.held()} slots")


@pytest.mark.parametrize("seed", range(3))
def test_many_threads_never_lose_or_invent_a_slot(seed):
    world = World(total=3)
    world.downloads.end.set()
    world.shared._clock = time.monotonic
    stop, errors, bad = threading.Event(), [], []
    watched = _Watched(world)
    world.shared._lock = cast(Any, watched)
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
                    if found.state == "build" and rng.random() < 0.7:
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
    assert errors == [] and bad == [] and watched.broken == []
    assert counts["build"] and counts["ready"]
    assert world.downloads.most <= 3
    world.settled()
    world.shared.close()
    timer.join(WAIT)
