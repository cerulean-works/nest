"""
Runs that need the same environment at the same time share one readiness check, one
selection of wheels, one download and one build (#435 Phase 2). Nothing uses this yet: a
later change connects it to runs.

[`shared_preparation.Preparations`] is in the Controller's memory. A run joins with
[`shared_preparation.Preparations.join`] before it is admitted and waits as a
[`shared_preparation.Member`], without a thread if it likes.

**Who does what.** Only the timer ([`shared_preparation.Preparations.serve`]) takes download
slots, chooses the leading run, starts work and enforces the time limits. Every other
thread changes a little state under one lock and wakes the timer. No SSH command,
database call, selection or callback runs while that lock is held.

**What a run learns about another:** nothing. A member gets codes, wheel hashes and the
progress of its own lock, never another member.

**Restart:** all of this is lost with the Controller. Recovery settles the waiting
attempts, because nothing updates them any more.
"""

from __future__ import annotations

import queue
import secrets
import threading
import time
from collections import Counter
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass, field
from typing import Protocol, Self
from uuid import UUID

from ._logging import get_logger
from .config import PACKAGE_SLOT_SECONDS
from .db.connection import DatabaseError
from .db.packages import DownloadProgress, PackageRegistry
from .errors import InfrastructureError
from .package_audit import DownloadAudit, Requester
from .package_download import Downloaded, DownloadFailed, DownloadStopped, PackageDownloader
from .wheel_selection import Refusal, SelectionError, UnsupportedPackagesError, Wheel
from .wheel_store import download_record

__all__ = [
    "Check",
    "DownloadSlots",
    "Key",
    "LimitReached",
    "Member",
    "MemberDropped",
    "Outcome",
    "Preparations",
    "Times",
    "TooManyStarts",
    "WaitingFull",
]

logger = get_logger(__name__)

MAX_WAITING_BYTES = 512 * 1024 * 1024
"""Most bytes of requests kept in memory for waiting runs. Not a setting."""

LATER_CHECKS = 2
"""Threads for checks that the login node didn't answer before admission."""

_POLL = 1.0
_DEADLOCK = "40P01"
_DEADLOCK_TRIES = 3


class MemberDropped(Exception):
    """The member is no longer part of the preparation, for example because its run was
    not admitted in time. Join again; there is no slot for it."""


class TooManyStarts(Exception):
    """The caller may not start another shared preparation now. Joining one is no start."""


class WaitingFull(Exception):
    """The requests of the waiting runs take all the memory they may."""


@dataclass(frozen=True)
class LimitReached:
    """No download slot: `whose` limit (`user` or `platform`) and how high it is."""

    whose: str
    limit: int


@dataclass(frozen=True)
class Key:
    """What runs must have in common to share a preparation. The files are part of the
    environment's ID."""

    environment_id: str
    architecture: str


@dataclass(frozen=True)
class Check:
    """
    What is known before a run is admitted.

    Attributes:
        state (`str`): `ready` (nothing to download or build), `download`,
            `unsupported`, `limit` (all slots taken), `no_answer` (admit the run: it is
            checked again) or `closed`.
        refusals (`tuple[Refusal, ...]`): For `unsupported`: every package.
        reason (`str | None`): For `unsupported`: the
            [`wheel_selection.SelectionError`]'s code.
        limit ([`shared_preparation.LimitReached`] | `None`): For `limit`.
    """

    state: str
    refusals: tuple[Refusal, ...] = ()
    reason: str | None = None
    limit: LimitReached | None = None


@dataclass(frozen=True)
class Outcome:
    """
    How a run's wait ended.

    Attributes:
        state (`str`): `ready` (the environment is there), `build` (this run builds it
            now, for all), `failed`, `lost` (cancelled, settled or not updated: it must
            submit nothing) or `closed` (the Controller stops; recovery settles the run).
        reason (`str | None`): For `failed`: a code of
            [`package_download.DownloadFailed`], or `unsupported`, `build_failed`
            (another run's build), `database`, `internal`, or a time limit:
            `download_timeout`, `slot_timeout`, `build_wait_timeout`, or `no_answer` (the
            login node gave none until the run's time was over).
        wheels (`tuple[str, ...]`): For `failed`: the SHA-256 of the wheels concerned.
        list_sha256 (`str | None`): For `build`: the build's list.
        check ([`shared_preparation.Check`] | `None`): For `unsupported`: the same object
            that a check before admission returns.
        limit ([`shared_preparation.LimitReached`] | `None`): For `slot_timeout`: the limit
            that is reached now, if one still is.
    """

    state: str
    reason: str | None = None
    wheels: tuple[str, ...] = ()
    list_sha256: str | None = None
    check: Check | None = None
    limit: LimitReached | None = None


@dataclass(frozen=True)
class Times:
    """
    Seconds. The timer enforces all of them.

    Attributes:
        download (`float`): From a run's admission to the written list.
        slot (`float`): For a download slot, after admission.
        build (`float`): For another run's build, after the download.
        admission (`float`): From a check to the run's admission.
        update (`float`): Between two updates of the waiting attempts.
        stale (`float`): Without an update, after which a run may submit nothing.
    """

    download: float = 7200.0
    slot: float = PACKAGE_SLOT_SECONDS
    build: float = 3600.0
    admission: float = 60.0
    update: float = 15.0
    stale: float = 300.0


class Slot:
    """One download slot. It counts for `principal` until it is released."""

    def __init__(self, slots: DownloadSlots, principal: Hashable):
        self._slots = slots
        self.principal = principal
        self.held = True

    def hand_over(self, principal: Hashable) -> None:
        """Counts for another principal from now on, also above its limit."""
        with self._slots._lock:
            if self.held:
                self._slots._held[self.principal] -= 1
                self._slots._held[principal] += 1
                self.principal = principal

    def release(self) -> None:
        """Gives the slot back. A second call does nothing."""
        with self._slots._lock:
            if self.held:
                self.held = False
                self._slots._held[self.principal] -= 1


class DownloadSlots:
    """At most `total` downloads at once, and half of them, at least one, for each
    principal."""

    def __init__(self, total: int):
        if total < 1:
            raise ValueError("At least one download slot is needed")
        self.total = total
        self.each = max(1, total // 2)
        self._lock = threading.Lock()
        self._held: Counter[Hashable] = Counter()

    def take(self, principal: Hashable) -> Slot | LimitReached:
        """A slot, or whose limit is reached. Never waits."""
        with self._lock:
            refused = self._refusal(principal)
            if refused is not None:
                return refused
            self._held[principal] += 1
            return Slot(self, principal)

    def full_for(self, principal: Hashable) -> LimitReached | None:
        """Why [`take`] would give no slot now."""
        with self._lock:
            return self._refusal(principal)

    def _refusal(self, principal: Hashable) -> LimitReached | None:
        if self._held[principal] >= self.each:
            return LimitReached("user", self.each)
        if self._held.total() >= self.total:
            return LimitReached("platform", self.total)
        return None

    def allows(self, principal: Hashable, slot: Slot) -> bool:
        """Whether `slot` could count for `principal` without exceeding its limit."""
        with self._lock:
            others = self._held[principal] - (slot.held and slot.principal == principal)
            return others < self.each

    def held(self) -> int:
        with self._lock:
            return self._held.total()


class _Threads:
    """
    Up to `count` daemon threads that work off a queue. A `ThreadPoolExecutor`'s threads
    are no daemons: the process can't end before their work has, and a store step can take
    minutes. What a thread leaves behind when the process ends needs no cleaning up here:
    slots are only in memory, and recovery settles the attempts.
    """

    def __init__(self, count: int, name: str):
        self._count = count
        self._name = name
        self._lock = threading.Lock()
        self._work: queue.SimpleQueue[Callable[[], None] | None] = queue.SimpleQueue()
        self._threads = 0
        self._pending = 0  # Queued or running.
        self._closed = False

    def submit(self, work: Callable[[], None]) -> None:
        """Queues `work`, which must not raise. Does nothing after [`close`]."""
        with self._lock:
            if self._closed:
                return
            self._pending += 1
            self._work.put(work)
            if self._threads < min(self._count, self._pending):
                threading.Thread(
                    target=self._run, name=f"{self._name}-{self._threads}", daemon=True
                ).start()
                self._threads += 1

    def _run(self) -> None:
        while (work := self._work.get()) is not None:
            try:
                # Queued before the end, but not begun.
                if not self._closed:
                    work()
            except Exception:
                logger.exception("The work of a shared preparation failed")
            finally:
                with self._lock:
                    self._pending -= 1

    def close(self) -> None:
        """Begins no more work. What runs is not waited for."""
        with self._lock:
            if not self._closed:
                self._closed = True
                for _ in range(self._threads):
                    self._work.put(None)


class _Ready(Protocol):
    def __call__(self, key: Key, timeout: float | None) -> bool | None: ...


class _Select(Protocol):
    def __call__(
        self, files: tuple[bytes, bytes], architecture: str, principal: Hashable
    ) -> tuple[Wheel, ...]: ...


class Member:
    """
    One run's place in a shared preparation. Use it as a context manager, so that every
    way out leaves.
    """

    def __init__(self, owner: Preparations, group: _Group, principal: Hashable, size: int):
        self._owner = owner
        self._group = group
        self._principal = principal
        self._size = size
        self._idle_since: float | None = owner._clock()
        self._attempt: int | None = None
        self._admitted_at = 0.0
        self._slot_wait: float | None = None
        self._updated = 0.0
        self._recorded = self._listed = self._ended = False
        self._who: Requester | None = None
        self._gone = False
        self._outcome: Outcome | None = None
        self._callback: Callable[[Outcome], None] | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.leave()

    def check(self, timeout: float) -> Check:
        """
        Before admission: whether the environment is ready, and if not, whether its
        packages can be downloaded now. The first member asks; the others wait for its
        answer.

        Args:
            timeout (`float`): For the login node's answer, and how long another member's
                work is waited for.
        """
        return self._owner._check(self, timeout)

    def admitted(self, attempt_id: int, who: Requester | None = None) -> None:
        """
        The run is admitted and waits from now on.

        Args:
            attempt_id (`int`): Its attempt.
            who ([`package_audit.Requester`]): For its audit records. Needed when the
                preparations have an audit log.

        Raises:
            [`shared_preparation.MemberDropped`]: If it was dropped before. It has no
                part in any download: join again and call this on the new member, which
                then waits for a slot like any admitted run.
        """
        self._owner._admitted(self, attempt_id, who)

    def progress(self) -> DownloadProgress | None:
        """How far the download is, or `None` when there is none."""
        with self._owner._lock:
            return self._group.progress if not self._gone else None

    def wheels(self) -> tuple[Wheel, ...]:
        """The wheels chosen from this run's lock, as far as they are known."""
        with self._owner._lock:
            return self._group.wheels or ()

    def wait(self, timeout: float | None = None) -> Outcome | None:
        """Blocks until the wait ends. `None` after `timeout` seconds."""
        with self._owner._changed:
            self._owner._changed.wait_for(lambda: self._outcome is not None, timeout)
            return self._outcome

    @property
    def outcome(self) -> Outcome | None:
        """How the wait ended, or `None` while it goes on."""
        with self._owner._lock:
            return self._outcome

    @property
    def recorded(self) -> bool:
        """Whether the run's download has a record. An attempt has one at most."""
        with self._owner._lock:
            return self._recorded

    @property
    def gone(self) -> bool:
        """Whether the member has left, for example because its run was cancelled."""
        with self._owner._lock:
            return self._gone

    def confirm(self) -> bool | None:
        """
        Asks the database whether the run may go on after its wait: its attempt is still
        `submitting` and nobody cancelled it. `None` when the database doesn't answer now;
        ask again. After five minutes without an answer it is `False`.
        """
        return self._owner._confirm(self)

    def notify(self, callback: Callable[[Outcome], None]) -> None:
        """
        Calls `callback` once with the outcome, also when it is there already.

        It runs on one thread for all callbacks, never the timer's. It may only hand the
        run over: while it blocks, other callbacks wait. An exception is logged.
        """
        self._owner._notify(self, callback)

    def built(self, result: str) -> None:
        """
        Ends this member's build. Does nothing for a member that doesn't build.

        Args:
            result (`str`): `ready`; `shared_failure`, when Slurm reports the build as
                `FAILED` with a status that says the packages or the store are the
                reason: every waiting run fails; or `own_failure` for any other end: the
                next run builds.
        """
        if result not in ("ready", "shared_failure", "own_failure"):
            raise ValueError("Unknown build result")
        self._owner._built(self, result)

    def leave(self) -> None:
        """
        The run is over or goes on without this. A second call does nothing. It may come
        from another thread, for example for a cancellation: [`wait`] then returns `lost`
        at once, and no callback is called.
        """
        self._owner._leave(self)


@dataclass(eq=False)
class _Group:
    key: Key
    files: tuple[bytes, bytes]
    members: list[Member] = field(default_factory=list)
    # What is known: `None` until asked, and again when there was no answer.
    ready: bool | None = None
    unsupported: Check | None = None
    wheels: tuple[Wheel, ...] | None = None
    # A thread asks, selects or downloads now. Only one does at a time.
    working: bool = False
    unanswered: bool = False
    # The question that runs now was asked before the environment was found gone.
    outdated: bool = False
    # The last selection had to ask the login node for something, and got no answer.
    unreachable: bool = False
    retry_at: float = 0.0
    slot: Slot | None = None
    lead: Member | None = None
    # The list's hash, the wheels' hashes and their total size, once recorded.
    listing: tuple[str, list[str], int | None] | None = None
    progress: DownloadProgress | None = None
    downloaded: Downloaded | None = None
    downloaded_at: float = 0.0
    builder: Member | None = None
    asked_at: float = float("-inf")
    # The download was told that nobody waits, and will stop. Its next answer from
    # `_wanted`, also in the next download, says it anew.
    stopping: bool = False
    final: Outcome | None = None
    # The audit records: the download's random ID, whether it runs, whose record is open,
    # which runs have one, and what was downloaded since the last one was closed.
    download_id: str | None = None
    auditing: bool = False
    audited: Requester | None = None
    noted: list[Requester] = field(default_factory=list)
    gained: dict[str, tuple[Wheel, int]] = field(default_factory=dict)
    # Held while rows of this group's runs are written, so that none is added after the
    # rows were ended. Taken before the state's lock, never while holding it.
    recording: threading.Lock = field(default_factory=threading.Lock)

    def waiting(self) -> list[Member]:
        """The admitted members without an outcome, the longest-waiting first. Only with
        the state's lock held."""
        found = [m for m in self.members if m._attempt is not None and m._outcome is None]
        return sorted(found, key=lambda m: m._admitted_at)


class Preparations:
    """
    The shared preparations of one Controller.

    Args:
        ready (`Callable`): Asks the login node whether an environment is ready, within
            the given seconds or its own usual limit. `None` or an exception is no answer.
        select (`Callable`): Chooses the wheels, as [`wheel_selection.WheelSelector`].
        downloader ([`package_download.PackageDownloader`]): Fills the store.
        registry ([`db.packages.PackageRegistry`]): Updates and records waiting attempts.
        platform_id (`UUID`): The catalog Platform.
        slots ([`shared_preparation.DownloadSlots`]): The download slots.
        audit ([`package_audit.DownloadAudit`], *optional*): Gets a record before the first
            byte, or nothing is downloaded. Without it nothing is recorded.
        times ([`shared_preparation.Times`], *optional*): The limits.
        max_waiting_bytes (`int`): Most bytes of waiting requests.
        clock (`Callable`): Replaced only in tests.
    """

    def __init__(
        self,
        ready: _Ready,
        select: _Select,
        downloader: PackageDownloader,
        registry: PackageRegistry,
        platform_id: UUID,
        slots: DownloadSlots,
        times: Times | None = None,
        *,
        audit: DownloadAudit | None = None,
        max_waiting_bytes: int = MAX_WAITING_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._ready = ready
        self._select = select
        self._downloader = downloader
        self._registry = registry
        self._platform_id = platform_id
        self._slots = slots
        self._times = times or Times()
        self._audit = audit
        self._max_bytes = max_waiting_bytes
        self._clock = clock
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._wake = threading.Event()
        self._groups: dict[Key, _Group] = {}
        # Ended, but with runs that haven't gone on yet: their attempts are still updated.
        self._ended: set[_Group] = set()
        self._bytes = 0
        self._closed = False
        self._later = _Threads(LATER_CHECKS, "nest-package-check")
        self._downloads = _Threads(slots.total, "nest-packages")
        self._callbacks: queue.SimpleQueue[tuple[Callable[[Outcome], None], Outcome]] = (
            queue.SimpleQueue()
        )
        self._calling_since: float | None = None
        self._caller: threading.Thread | None = None

    # Members ------------------------------------------------------------------------

    @property
    def closed(self) -> bool:
        return self._closed

    def join(
        self,
        key: Key,
        files: tuple[bytes, bytes],
        principal: Hashable,
        *,
        size: int,
        may_start: Callable[[Hashable], bool] | None = None,
        fresh: bool = False,
    ) -> Member:
        """
        Joins the preparation of this environment, or starts one. No SSH command runs.

        Args:
            files (`tuple[bytes, bytes]`): `pyproject.toml` and `uv.lock`.
            principal (`Hashable`): The authenticated user or service principal.
            size (`int`): Bytes of the request that is kept while the run waits.
            may_start (`Callable`, *optional*): Asked only when no preparation of this
                environment exists. It must not block.
            fresh (`bool`): The environment was ready and is gone. An answer that it is
                ready doesn't count any more, nor one that is on its way: the login node
                is asked again, for every member.

        Raises:
            [`shared_preparation.TooManyStarts`]: If `may_start` says no.
            `ValueError`: If the files aren't those of the runs with the same key. Runs of
                different Projects share a preparation only because their files are
                identical, so this doesn't depend on how the key was made. The message
                says nothing about the other runs.
            [`shared_preparation.WaitingFull`]: If the waiting requests take too much
                memory.
        """
        with self._lock:
            group = self._groups.get(key)
            if group is not None and group.files != files:
                raise ValueError("The environment's files and its key don't belong together")
            if self._bytes + size > self._max_bytes:
                raise WaitingFull
            if group is None:
                if may_start is not None and not self._closed and not may_start(principal):
                    raise TooManyStarts
                group = _Group(key, files)
                if not self._closed:
                    self._groups[key] = group
            elif fresh and group.ready is not False:
                group.ready = None
                group.outdated = group.working
            member = Member(self, group, principal, size)
            group.members.append(member)
            self._bytes += size
            if self._closed:
                self._end(member, Outcome("closed"))
            return member

    def _leave(self, member: Member) -> None:
        with self._lock:
            if member._gone:
                return
            member._gone = True
            if member._outcome is None:
                # Ends a `wait` in another thread. No callback: whoever leaves knows.
                member._outcome = Outcome("lost")
            self._bytes -= member._size
            group = member._group
            group.members.remove(member)
            if group.builder is member:
                group.builder = None  # The next run builds.
            if group.lead is member:
                group.lead = None
            self._free_slot(group)
            self._tidy(group)
            self._changed.notify_all()
        self._wake.set()

    def _free_slot(self, group: _Group) -> None:
        """
        Gives the group's download slot back unless it is still needed: while a thread works
        for the group, and before the download is over while a member has no outcome,
        admitted or not. A member with an outcome never counts, although it hasn't left.
        Called whenever a member gets an outcome or leaves and when a thread's work ends.
        The lock is held.
        """
        if group.working:
            return
        over = group.downloaded is not None or group.final is not None
        if over or all(m._outcome is not None for m in group.members):
            self._give_back(group)

    def _give_back(self, group: _Group) -> None:
        """Without a slot nobody leads. A later run takes one again. The lock is held."""
        if group.slot is not None:
            group.slot.release()
            group.slot = group.lead = None
            self._wake.set()

    def _tidy(self, group: _Group) -> None:
        """Ends a group that nobody needs. A thread that works for it does this later."""
        if not group.members and not group.working:
            self._forget(group)

    def _worked(self, group: _Group) -> None:
        """A thread's work for the group is over. The lock is held."""
        group.working = False
        self._free_slot(group)
        self._tidy(group)
        self._changed.notify_all()

    def _waiting(self, group: _Group) -> list[Member]:
        with self._lock:
            return group.waiting()

    def _forget(self, group: _Group) -> None:
        self._ended.discard(group)
        if self._groups.get(group.key) is group:
            del self._groups[group.key]

    def _end(self, member: Member, outcome: Outcome) -> None:
        """Gives a member its outcome, once. The lock is held."""
        if member._outcome is not None:
            return
        member._outcome = outcome
        self._free_slot(member._group)
        if member._callback is not None:
            self._call(member._callback, outcome)
        self._changed.notify_all()

    def _finish(self, group: _Group, outcome: Outcome) -> None:
        """Ends the group for every member. A call that comes later starts a new one."""
        group.final = outcome
        self._forget(group)
        if group.members:
            self._ended.add(group)
        self._free_slot(group)
        for member in group.members:
            if member._attempt is not None:
                self._end(member, outcome)
        self._changed.notify_all()

    def _notify(self, member: Member, callback: Callable[[Outcome], None]) -> None:
        with self._lock:
            if member._callback is not None:
                raise RuntimeError("A member has one callback")
            member._callback = callback
            if member._outcome is not None:
                self._call(callback, member._outcome)

    # Before admission ------------------------------------------------------------------

    def _check(self, member: Member, timeout: float) -> Check:
        deadline = self._clock() + timeout
        with self._lock:
            member._idle_since = None
        try:
            while True:
                with self._changed:
                    known = self._known(member)
                    if known is not None:
                        return known
                    group = member._group
                    if group.working:
                        left = deadline - self._clock()
                        if left <= 0 or not self._changed.wait(left):
                            return Check("no_answer")
                        continue
                    group.working = True
                    ask = group.ready is None
                if ask:
                    self._ask(group, timeout)
                else:
                    self._choose(group, member._principal)
        finally:
            with self._lock:
                member._idle_since = self._clock()

    def _known(self, member: Member) -> Check | None:
        """The answer if there is one already. Takes the group's slot if it has none."""
        group = member._group
        if self._closed:
            return Check("closed")
        if member._gone:
            raise MemberDropped
        if group.ready:
            return Check("ready")
        if group.unsupported is not None:
            return group.unsupported
        if group.unanswered:
            return Check("no_answer")
        if group.final is not None:
            return Check("no_answer")
        if group.downloaded is not None or (group.wheels is not None and group.slot is not None):
            return Check("download")  # Also while it runs. After it, no slot is needed.
        if group.ready is None or group.working:
            return None
        if group.slot is None:
            taken = self._slots.take(member._principal)
            if isinstance(taken, LimitReached):
                return Check("limit", limit=taken)
            group.slot, group.lead = taken, member
        return Check("download") if group.wheels is not None else None

    def _ask(self, group: _Group, timeout: float | None) -> None:
        """Asks the login node. The caller has set `working`."""
        answer = None
        try:
            answer = self._ready(group.key, timeout)
        except Exception as error:  # noqa: BLE001 - no answer, whatever the reason
            logger.warning("Environment check got no answer error=%s", type(error).__name__)
        finally:
            with self._lock:
                again, group.outdated = answer is True and group.outdated, False
                group.ready = None if again else answer
                group.unanswered = answer is None
                group.retry_at = self._clock() + (self._times.update if answer is None else 0)
                self._worked(group)
            self._wake.set()

    def _choose(self, group: _Group, principal: Hashable) -> None:
        """Selects the wheels. The caller has set `working`."""
        wheels, refused, unreachable = None, None, False
        try:
            wheels = self._select(group.files, group.key.architecture, principal)
        except UnsupportedPackagesError as error:
            refused = Check("unsupported", tuple(error.refusals), error.reason)
        except SelectionError as error:
            # A busy selector says nothing about the lock.
            refused = None if error.retryable else Check("unsupported", (), error.reason)
        except InfrastructureError as error:
            unreachable = True
            logger.warning("Wheel selection got no answer error=%s", type(error).__name__)
        except Exception as error:  # noqa: BLE001 - as no answer; the type only
            logger.error("Wheel selection failed error=%s", type(error).__name__)
        finally:
            with self._lock:
                group.wheels, group.unsupported = wheels, refused
                group.unreachable = unreachable
                group.unanswered = wheels is None and refused is None
                group.retry_at = self._clock() + (self._times.update if group.unanswered else 0)
                if wheels is None:
                    self._give_back(group)
                now = self._clock()
                for member in group.waiting():
                    member._slot_wait = now
                self._worked(group)
            self._wake.set()

    def _admitted(self, member: Member, attempt_id: int, who: Requester | None) -> None:
        if who is None and self._audit is not None:
            raise ValueError("The audit log needs to know whose run it is")
        with self._lock:
            if member._gone:
                raise MemberDropped
            member._who = who
            now = self._clock()
            member._attempt = attempt_id
            member._admitted_at = member._updated = now
            if member._group.wheels is not None:
                member._slot_wait = now
            if member._group.final is not None:
                self._end(member, member._group.final)
        self._wake.set()

    def _confirm(self, member: Member) -> bool | None:
        attempt, started = member._attempt, self._clock()
        assert attempt is not None
        try:
            alive = attempt in self._keep({attempt: None})
        except DatabaseError:
            return None if started - member._updated <= self._times.stale else False
        with self._lock:
            if alive:
                member._updated = started
            return alive and not member._gone and not self._closed

    # The build --------------------------------------------------------------------------

    def _built(self, member: Member, result: str) -> None:
        with self._lock:
            group = member._group
            if group.builder is not member:
                return
            if result == "own_failure":
                group.builder = None
            elif result == "ready":
                self._finish(group, Outcome("ready"))
            else:
                self._finish(group, Outcome("failed", "build_failed"))
        self._wake.set()

    # The timer ---------------------------------------------------------------------------

    def serve(self) -> None:
        """The timer thread: runs until [`shared_preparation.Preparations.close`]."""
        due = self._clock()
        while not self._closed:
            self._wake.clear()
            try:
                if self._clock() >= due:
                    due = self._clock() + self._times.update
                    self.tick()
                else:
                    self.pump()
            except Exception:
                logger.exception("The timer of the waiting runs failed; it goes on")
                self._wake.wait(1.0)
                continue
            self._wake.wait(min(_POLL, max(0.0, due - self._clock())))

    def tick(self) -> None:
        """One round of the timer: updates every waiting attempt in one statement, drops
        the lost ones and those out of time, then does what [`pump`] does."""
        with self._lock:
            groups = [*self._groups.values(), *self._ended]
            waiting = {
                m._attempt: group.progress if m._listed else None
                for group in groups
                for m in group.members
                if m._attempt is not None
            }
        try:
            if waiting:
                self._update(groups, waiting)
        except DatabaseError as error:
            logger.warning("Cannot update the waiting runs error=%s", error)
        except Exception:
            logger.exception("Cannot update the waiting runs")
        for group in groups:
            try:
                self._drop_late(group)
            except Exception:
                logger.exception("Cannot end the waits of one shared preparation")
        with self._lock:
            since = self._calling_since
        if since is not None and self._clock() - since > self._times.update:
            logger.error("A waiting run's callback has been running for over 15 seconds")
        self.pump()

    def pump(self) -> None:
        """Does what can be done now: checks, slots, leading runs, downloads and builds."""
        with self._lock:
            groups = sorted(
                self._groups.values(),
                key=lambda g: min((m._admitted_at for m in g.waiting()), default=float("inf")),
            )
        for group in groups:
            try:
                self._advance(group)
            except DatabaseError as error:
                logger.warning("A shared preparation waits for the database error=%s", error)
            except Exception:
                # Its runs only: the other preparations go on.
                logger.exception("A shared preparation failed unexpectedly")
                self._fail(group, Outcome("failed", "internal"))

    def _update(
        self, groups: Iterable[_Group], waiting: dict[int, DownloadProgress | None]
    ) -> None:
        """Updates these attempts and ends the members that no longer wait."""
        started = self._clock()
        alive = self._keep(waiting)
        with self._lock:
            for group in groups:
                for member in list(group.members):
                    if member._attempt not in waiting:
                        continue
                    if member._attempt in alive:
                        member._updated = started
                    elif member._outcome is None:
                        self._lose(member)
                if all(m._attempt in waiting for m in group.waiting()):
                    group.asked_at = started

    def _keep(self, waiting: dict[int, DownloadProgress | None]) -> frozenset[int]:
        for _ in range(_DEADLOCK_TRIES - 1):
            try:
                return self._registry.keep_waiting(waiting)
            except DatabaseError as error:
                # Recovery updated the same rows. PostgreSQL ended one of the two.
                if error.sqlstate != _DEADLOCK:
                    raise
        return self._registry.keep_waiting(waiting)

    def _lose(self, member: Member) -> None:
        self._end(member, Outcome("lost"))
        if member._group.lead is member:
            member._group.lead = None

    def _still_waits(self, member: Member) -> bool:
        """The update that must pass before a member takes a slot or a lead."""
        attempt = member._attempt
        assert attempt is not None
        self._update([member._group], {attempt: None})
        with self._lock:
            return not member._gone and member._outcome is None and not self._closed

    def _drop_late(self, group: _Group) -> None:
        now, times = self._clock(), self._times
        late: list[tuple[Member, Outcome]] = []
        with self._lock:
            for member in list(group.members):
                if member._attempt is None:
                    if member._idle_since is not None and (
                        now - member._idle_since > times.admission
                    ):
                        self._leave(member)
                elif member._outcome is not None:
                    continue
                elif now - member._updated > times.stale:
                    self._lose(member)
                elif group.downloaded is not None:
                    since = max(group.downloaded_at, member._admitted_at)
                    if now - since > times.build:
                        late.append((member, Outcome("failed", "build_wait_timeout")))
                elif now - member._admitted_at > times.download:
                    late.append((member, self._too_late(member)))
                elif (
                    group.slot is None
                    and member._slot_wait is not None
                    and now - member._slot_wait > times.slot
                ):
                    late.append((member, self._no_slot(member)))
        for member, outcome in late:
            with group.recording:
                self._record_end([member], outcome.reason)
                with self._lock:
                    self._end(member, outcome)
                    if group.lead is member:
                        group.lead = None

    def _too_late(self, member: Member) -> Outcome:
        """
        What the run waited for when its whole time was over. Only a download that really
        started leaves files behind, and stays the reason if the login node stops
        answering later. The lock is held.
        """
        group = member._group
        if group.progress is not None:  # Told once the store has answered.
            return Outcome("failed", "download_timeout")
        if group.ready is not None and group.wheels is None:
            # The selection never succeeded.
            return Outcome("failed", "no_answer" if group.unreachable else "internal")
        if group.slot is None and member._slot_wait is not None:
            return self._no_slot(member)
        return Outcome("failed", "no_answer")

    def _no_slot(self, member: Member) -> Outcome:
        full = self._slots.full_for(member._principal)
        return Outcome("failed", "slot_timeout", limit=full)

    def _advance(self, group: _Group) -> None:
        with self._lock:
            if self._closed or group.final is not None or not group.waiting():
                return
            if group.ready:
                self._finish(group, Outcome("ready"))
                return
            unsupported = group.unsupported
            if (
                unsupported is None
                and group.ready is None
                or (unsupported is None and group.wheels is None)
            ):
                if not group.working and self._clock() >= group.retry_at:
                    group.working = True
                    group.unanswered = False
                    principal = group.waiting()[0]._principal
                    self._later.submit(lambda: self._check_later(group, principal))
                return
        if unsupported is not None:
            with self._lock:
                self._finish(group, Outcome("failed", "unsupported", check=unsupported))
            return
        self._record(group)
        if group.downloaded is not None:
            self._start_build(group)
            return
        if group.slot is None and not self._take_slot(group):
            return
        if group.lead is None or group.lead not in self._waiting(group):
            self._choose_lead(group)
        with self._lock:
            # Nobody leads when the runs, or the download, have ended meanwhile.
            if group.working or group.lead is None or self._closed:
                return
            if self._clock() < group.retry_at:
                return
            group.working = True
            self._downloads.submit(lambda: self._download(group))

    def _check_later(self, group: _Group, principal: Hashable) -> None:
        """The check for runs that were admitted without an answer."""
        if group.ready is None:
            self._ask(group, None)
            with self._lock:
                if group.ready is not False or group.working or self._closed:
                    return
                group.working = True
        self._choose(group, principal)

    def _take_slot(self, group: _Group) -> bool:
        """Takes a slot for the longest-waiting run that may have one."""
        for member in self._waiting(group):
            # Asked first without the database: a full queue is looked at often.
            if self._slots.full_for(member._principal) or not self._still_waits(member):
                continue
            with self._lock:
                if group.slot is not None or group.downloaded is not None:
                    break
                if member._gone or member._outcome is not None:
                    continue
                taken = self._slots.take(member._principal)
                if isinstance(taken, Slot):
                    group.slot, group.lead = taken, member
                    return True
        return group.slot is not None

    def _choose_lead(self, group: _Group) -> Member | None:
        """
        The longest-waiting run whose principal is below its limit leads. Only if there is
        none, the longest-waiting one does, and exceeds it.
        """
        slot = group.slot
        if slot is None:
            return None
        members = self._waiting(group)
        members.sort(key=lambda m: not self._slots.allows(m._principal, slot))
        for member in members:
            if not self._still_waits(member):
                continue
            with self._lock:
                if group.slot is not slot:
                    return None  # Freed meanwhile: nobody waited, or the download is over.
                if member._gone or member._outcome is not None:
                    continue
                slot.hand_over(member._principal)
                group.lead = member
                return member
        return None

    def _start_build(self, group: _Group) -> None:
        """The longest-waiting run builds. That needs no download slot."""
        if group.builder is not None:
            return
        for member in self._waiting(group):
            if not self._still_waits(member):
                continue
            with self._lock:
                if self._closed:
                    return
                if member._gone or member._outcome is not None:
                    continue
                assert group.downloaded is not None
                group.builder = member
                self._end(member, Outcome("build", list_sha256=group.downloaded.list_sha256))
                return

    # The download ------------------------------------------------------------------------

    def _download(self, group: _Group) -> None:
        """Runs on its own thread, whoever leads meanwhile."""
        outcome = None
        try:
            assert group.wheels is not None
            done = self._downloader.run(
                group.wheels,
                begin=lambda *listed: self._begin(group, *listed),
                wanted=lambda age: self._wanted(group, age),
                progress=lambda progress: self._progress(group, progress),
                gained=lambda wheel, size: self._gained(group, wheel, size),
            )
            # The timer ends the rows, also of runs that join from now on.
            with self._lock:
                group.downloaded = done
                group.downloaded_at = self._clock()
        except DownloadStopped:
            # A run that joined meanwhile starts it again, but never in a tight loop.
            group.retry_at = self._clock() + _POLL
        except DownloadFailed as error:
            outcome = Outcome("failed", error.reason, error.wheels)
        except DatabaseError:
            logger.error("A package download stopped: the database is away")
            outcome = Outcome("failed", "database")
        except Exception:
            logger.exception("A package download failed unexpectedly")
            outcome = Outcome("failed", "internal")
        finally:
            try:
                reason = "finished" if group.downloaded is not None else "stopped"
                self._end_audit(group, reason if outcome is None else outcome.reason or "internal")
                if outcome is not None:
                    self._fail(group, outcome)
            finally:
                with self._lock:
                    self._worked(group)
                self._wake.set()

    def _fail(self, group: _Group, outcome: Outcome) -> None:
        """
        Ends the group with a failure. The rows are ended before the runs get their
        outcome, because only a waiting run's row can be. A run that joins meanwhile has
        no row yet and gets none.
        """
        with group.recording:
            self._record_end(self._waiting(group), outcome.reason)
            with self._lock:
                if group.final is None:
                    self._finish(group, outcome)

    def _progress(self, group: _Group, progress: DownloadProgress) -> None:
        with self._lock:
            group.progress = progress

    def _wanted(self, group: _Group, age: float) -> bool:
        """
        Whether an admitted run still waits. Nothing is downloaded for runs that aren't
        admitted yet: they keep the group's slot, and the download goes on once one is.
        """
        with self._lock:
            if self._closed:
                return False
            attempts = {m._attempt: None for m in group.waiting() if m._attempt is not None}
            old = self._clock() - group.asked_at
        if attempts and old >= age:
            try:
                self._update([group], dict(attempts))
            except DatabaseError:
                if age <= 0:
                    raise
        with self._lock:
            group.stopping = self._closed or not group.waiting()
            return not group.stopping

    def _begin(self, group: _Group, digest: str, hashes: list[str], total: int | None) -> bool:
        with group.recording:
            self._write_rows(group, (digest, hashes, total))
            with self._lock:
                listed = [m for m in group.waiting() if m._listed]
                lead = group.lead if group.lead in listed else next(iter(listed), None)
            if lead is not None and self._audit is not None:
                self._lead_audit(group, lead)
                self._join_audit(group)
            return lead is not None

    def _record(
        self, group: _Group, listing: tuple[str, list[str], int | None] | None = None
    ) -> None:
        """Records the downloads of members that have no row, or no list, yet, and their
        end once the download is over."""
        with group.recording:
            self._write_rows(group, listing)
            if self._audit is None or group.download_id is None:
                return
            if group.stopping or (not group.auditing and group.downloaded is None):
                return  # It stops, or has stopped. The next one has its own record.
            with self._lock:
                lead = group.lead if group.lead in group.waiting() else None
            if group.auditing and lead is not None:
                self._lead_audit(group, lead)
            self._join_audit(group)

    # The audit records. Only with the group's `recording` held.

    def _lead_audit(self, group: _Group, lead: Member) -> None:
        """Closes the record of the run that led before, also if that run is gone, and
        opens this one's. It raises if the new record can't be written."""
        assert self._audit is not None
        if lead._who is None or group.audited == lead._who:
            return
        if group.audited is not None:
            self._close_audit(group, "handed_over")
        elif not group.auditing:
            group.download_id = secrets.token_hex(16)
            group.auditing = True
            group.noted.clear()
        wheels = group.wheels or ()
        assert group.download_id is not None
        self._audit.started(
            group.download_id,
            lead._who,
            files=len({wheel.sha256 for wheel in wheels}),
            size=group.listing[2] if group.listing is not None else None,
            hosts=(wheel.host for wheel in wheels),
        )
        group.audited = lead._who
        group.noted.append(lead._who)

    def _join_audit(self, group: _Group) -> None:
        assert self._audit is not None and group.download_id is not None
        with self._lock:
            new = [m._who for m in group.waiting() if m._listed and m._who is not None]
        for who in new:
            if who not in group.noted:
                self._audit.joined(group.download_id, who)
                group.noted.append(who)

    def _close_audit(self, group: _Group, reason: str) -> None:
        assert self._audit is not None and group.download_id is not None
        assert group.audited is not None
        with self._lock:
            record = download_record(group.gained.values())
            group.gained = {}
        self._audit.ended(group.download_id, group.audited, reason, record)
        group.audited = None

    def _end_audit(self, group: _Group, reason: str) -> None:
        """Closes the open record. Never stops the runs."""
        with group.recording:
            try:
                if group.audited is not None:
                    self._close_audit(group, reason)
            except Exception:
                logger.exception("Cannot record the end of a package download")
                group.audited = None
            group.auditing = False

    def _gained(self, group: _Group, wheel: Wheel, size: int) -> None:
        with self._lock:
            before = group.gained.get(wheel.sha256, (wheel, 0))[1]
            group.gained[wheel.sha256] = (wheel, before + size)

    def _write_rows(self, group: _Group, listing: tuple[str, list[str], int | None] | None) -> None:
        with self._lock:
            if listing is not None:
                group.listing = listing
            listing = group.listing
            new = [m for m in group.waiting() if not m._recorded]
        for member in new:
            assert member._attempt is not None
            self._registry.join_download(member._attempt, group.key.environment_id)
            member._recorded = True
        with self._lock:
            unlisted = {
                m._attempt: m
                for m in group.waiting()
                if m._recorded and not m._listed and m._attempt is not None
            }
        if listing is None:
            return
        if unlisted:
            digest, hashes, total = listing
            for attempt in self._registry.list_wheels(
                list(unlisted),
                platform_id=self._platform_id,
                list_sha256=digest,
                wheels=hashes,
                total_bytes=total,
            ):
                unlisted[attempt]._listed = True
        with self._lock:
            over = [
                m
                for m in group.waiting()
                if group.downloaded is not None and m._listed and not m._ended
            ]
        if over:
            self._registry.finish_downloads([m._attempt for m in over if m._attempt is not None])
            for member in over:
                member._ended = True

    def _record_end(self, members: Iterable[Member], reason: str | None) -> None:
        """Records how the downloads of these runs ended. Never stops the runs."""
        attempts = [m._attempt for m in members if m._attempt is not None]
        try:
            self._registry.finish_downloads(attempts, reason=reason)
        except DatabaseError as error:
            logger.warning("Cannot record the end of a package download error=%s", error)
        except Exception:
            logger.exception("Cannot record the end of a package download")

    # Callbacks and the end -----------------------------------------------------------------

    def _call(self, callback: Callable[[Outcome], None], outcome: Outcome) -> None:
        """Queues a callback. The lock is held."""
        if self._caller is None:
            self._caller = threading.Thread(
                target=self._run_callbacks, name="nest-package-callbacks", daemon=True
            )
            self._caller.start()
        self._callbacks.put((callback, outcome))

    def _run_callbacks(self) -> None:
        while True:
            callback, outcome = self._callbacks.get()
            with self._lock:
                self._calling_since = self._clock()
            try:
                callback(outcome)
            except Exception:
                logger.exception("A waiting run's callback failed")
            with self._lock:
                self._calling_since = None

    def close(self) -> None:
        """
        Ends every wait with `closed` and starts nothing more. A store step that runs is
        not waited for, not even by the process when it ends. The attempts stay
        `submitting`, and recovery settles them.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for group in list(self._groups.values()):
                self._finish(group, Outcome("closed"))
            self._changed.notify_all()
        self._wake.set()
        self._later.close()
        self._downloads.close()
