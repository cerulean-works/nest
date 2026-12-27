"""
Downloads one lock's wheels into a Platform's wheel store (#435 Phase 2). Nothing uses it
yet: a later change connects it to runs.

[`package_download.PackageDownloader`] repeats the short steps of
[`wheel_store.WheelStore`] on the thread that calls it, until every wheel is in the store
and none is marked "check before use", then writes the build's list. It knows no run,
user or Project: a failure is a fixed code and wheel hashes.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from uuid import UUID

from ._logging import get_logger
from .db.connection import DatabaseError
from .db.packages import DownloadProgress, PackageRegistry
from .errors import InfrastructureError
from .wheel_selection import Wheel
from .wheel_store import FetchResult, WheelStore, WheelStoreError, wheel_list

__all__ = [
    "DownloadFailed",
    "DownloadStopped",
    "Downloaded",
    "PackageDownloader",
    "Turns",
]

logger = get_logger(__name__)

STALLED_SLICES = 5
"""Slices in a row without progress that end a download."""

CHECK_TRIES = 3
"""Checks of one wheel that may be cut off before the download fails."""

BUSY_SECONDS = 20 * 60.0
"""How long to wait for a store that another Controller or an orphaned step holds."""

ROUNDS = 3
"""How often the store is looked over: a wheel can be marked or moved meanwhile."""

DATABASE_TRIES = 5

PAUSE_AGE = 15.0
"""How old, in seconds, the answer to "does anyone still wait?" may be in a pause."""

_FIRST_PAUSE, _LONGEST_PAUSE = 2.0, 15.0


class DownloadStopped(Exception):
    """Nobody waits for the download any more. Its files stay."""


class DownloadFailed(Exception):
    """
    The packages can't be provided.

    Attributes:
        reason (`str`): `store_unusable`, `store_full`, `store_busy`, `damaged` (a wrong
            hash twice), `wrong_size` (the lock's size is wrong), `too_large`, `refused`
            (the host's answer), `no_progress` or `check_timeout`.
        wheels (`tuple[str, ...]`): The SHA-256 of the wheel concerned, if it is one.
    """

    def __init__(self, reason: str, *wheels: str):
        super().__init__(reason)
        self.reason = reason
        self.wheels = wheels


class _CutOff(Exception):
    """A step gave no answer: it may still run on the login node, or have finished."""


@dataclass(frozen=True)
class Downloaded:
    """`list_sha256` for the build, and the wheels this download fetched, with their
    sizes, for [`wheel_store.download_record`]."""

    list_sha256: str
    fetched: tuple[tuple[Wheel, int], ...]


class Turns:
    """One store step at a time on a Platform, in order of arrival, so that several
    downloads share the store's lock instead of finding it busy."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._queue: deque[object] = deque()

    @contextmanager
    def turn(self, wanted: Callable[[float], bool]) -> Generator[None]:
        """Waits for a turn. Raises [`package_download.DownloadStopped`] once `wanted`
        says no."""
        ticket = object()
        with self._changed:
            self._queue.append(ticket)
        try:
            while True:
                if not wanted(PAUSE_AGE):
                    raise DownloadStopped
                with self._changed:
                    if self._queue[0] is ticket:
                        break
                    self._changed.wait(1.0)
            yield
        finally:
            with self._changed:
                self._queue.remove(ticket)
                self._changed.notify_all()


class PackageDownloader:
    """
    Fills one Platform's wheel store.

    Args:
        store ([`wheel_store.WheelStore`]): The store.
        registry ([`db.packages.PackageRegistry`]): Has the marks.
        platform_id (`UUID`): The catalog Platform.
        turns ([`package_download.Turns`]): Shared by the Platform's downloads.
        clock, sleep (`Callable`): Replaced only in tests.
    """

    def __init__(
        self,
        store: WheelStore,
        registry: PackageRegistry,
        platform_id: UUID,
        turns: Turns,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.store = store
        self.registry = registry
        self.platform_id = platform_id
        self.turns = turns
        self.clock = clock
        self.sleep = sleep

    def run(
        self,
        wheels: Sequence[Wheel],
        *,
        begin: Callable[[str, Sequence[str], int | None], bool],
        wanted: Callable[[float], bool],
        progress: Callable[[DownloadProgress], None],
    ) -> Downloaded:
        """
        Downloads and checks what the store doesn't have, and writes the list.

        Args:
            begin (`Callable`): Records the list's hash, the wheels' hashes and their
                total size for the waiting runs, before the store is touched. If it
                returns `False`, nothing is downloaded.
            wanted (`Callable`): Whether anyone still waits, by an answer of the database
                that is at most the given seconds old. Before every step that is 0, so a
                cancellation in another Controller counts; the call may then raise
                [`db.DatabaseError`]. During pauses it is
                [`package_download.PAUSE_AGE`], and the call must not raise. A step that
                runs is never interrupted.
            progress (`Callable`): Told about every step's result. Must not block.

        Raises:
            [`package_download.DownloadStopped`], [`package_download.DownloadFailed`]
            [`db.DatabaseError`]: If the database stays away.
        """
        return _Run(self, wheels, wanted, progress).download(begin)


class _Run:
    def __init__(
        self,
        owner: PackageDownloader,
        wheels: Sequence[Wheel],
        wanted: Callable[[float], bool],
        progress: Callable[[DownloadProgress], None],
    ):
        self.owner = owner
        self.store = owner.store
        self.listed = wheels
        self.wheels = list({wheel.sha256: wheel for wheel in wheels}.values())
        self.wanted = wanted
        self.progress = progress
        self.marks: dict[str, int] = {}
        self.done: dict[str, int] = {}
        self.fetched: dict[str, tuple[Wheel, int]] = {}

    def download(self, begin: Callable[[str, Sequence[str], int | None], bool]) -> Downloaded:
        digest, _ = wheel_list(self.listed)
        hashes = [wheel.sha256 for wheel in self.wheels]
        sizes = [wheel.size for wheel in self.wheels]
        total = None if None in sizes else sum(size or 0 for size in sizes)
        if not self._database(lambda: begin(digest, hashes, total)):
            raise DownloadStopped
        for _ in range(ROUNDS):
            present = self._patiently(lambda: self.store.prepare(self.wheels)).present
            # Read before any check starts, so a mark made during one stays.
            self.marks = self._database(
                lambda: self.owner.registry.marks(self.owner.platform_id, hashes)
            )
            self.done = {
                wheel.sha256: wheel.size or 0
                for wheel, there in zip(self.wheels, present, strict=True)
                if there and wheel.sha256 not in self.marks
            }
            missing = [wheel for wheel in self.wheels if wheel.sha256 not in self.done]
            if not missing:
                self._patiently(lambda: self.store.write_list(self.listed))
                return Downloaded(digest, tuple(self.fetched.values()))
            self._tell("waiting")
            for wheel in missing:
                self.done[wheel.sha256] = self._provide(wheel)
        # Every wheel was right when it was checked, and each time one was gone again.
        raise DownloadFailed("store_busy")

    # One wheel -------------------------------------------------------------------

    def _provide(self, wheel: Wheel) -> int:
        """Makes sure that the store has a wheel checked since its mark, if it has one."""
        size = None
        for _ in range(ROUNDS):
            if wheel.sha256 in self.marks:
                size = self._check_stored(wheel)
            if size is None:
                size = self._fetch_and_check(wheel)
            if size is not None:
                break
        else:
            raise DownloadFailed("store_busy", wheel.sha256)
        self._clear_mark(wheel)
        if wheel.size is not None and size != wheel.size:
            raise DownloadFailed("wrong_size", wheel.sha256)
        return size

    def _clear_mark(self, wheel: Wheel) -> None:
        """After a check found the stored wheel right."""
        mark = self.marks.get(wheel.sha256)
        if mark is not None:
            self._database(
                lambda: self.owner.registry.clear_mark(self.owner.platform_id, wheel.sha256, mark)
            )

    def _check_stored(self, wheel: Wheel) -> int | None:
        """
        Checks a marked wheel and returns its size, or `None` if it must be downloaded.

        Its presence proves nothing. If the check in place is cut off, the wheel is moved
        back to a partial file: then it is stored only after a check that began later.
        """
        # Without the lock's size, which says nothing about a stored wheel.
        unsized = replace(wheel, size=None)
        moved = False
        cut_off = stalled = 0
        while True:
            try:
                if cut_off and not moved:
                    self._step(lambda: self.store.recheck(wheel))
                    moved = True
            except _CutOff:
                stalled = self._stalled(stalled, wheel)
                continue
            except WheelStoreError as error:
                if error.reason == "too_large":
                    raise DownloadFailed("too_large", wheel.sha256) from None
                return None
            try:
                self._tell("checking")
                return self._step(lambda: self.store.verify(unsized))
            except _CutOff:
                pass
            except WheelStoreError as error:
                if error.reason == "too_large":
                    raise DownloadFailed("too_large", wheel.sha256) from None
                if error.reason != "changed":
                    return None  # Damaged and removed, or on another login node.
            cut_off += 1
            if cut_off >= CHECK_TRIES:
                raise DownloadFailed("check_timeout", wheel.sha256)
            if not moved:
                continue
            # The check may have finished on the login node. This waits until it has.
            try:
                found = self._slice(unsized)
            except _CutOff:
                continue
            except WheelStoreError:
                return None
            if found.state == "present":
                return found.size
            if found.state == "partial" and (found.gained or not found.size):
                return None
            # Complete, or the host couldn't say so: the wheel was moved as a whole.

    def _fetch_and_check(self, wheel: Wheel) -> int | None:
        """Downloads a wheel and returns its size, or `None` when a marked one is there
        that must be checked like any other stored wheel."""
        stalled = cut_off = wrong = again = 0
        while True:
            self._tell("downloading")
            try:
                found = self._slice(wheel)
                if found.state == "present":
                    if wheel.sha256 in self.marks and not cut_off:
                        # Another check stored it, which may have begun before the mark.
                        return None
                    return found.size
                if found.state == "partial":
                    stalled = 0 if found.gained else self._stalled(stalled, wheel)
                    continue
            except _CutOff:
                stalled = self._stalled(stalled, wheel)
                continue
            except WheelStoreError as error:
                self._refuse(error, wheel)
                stalled = self._stalled(stalled, wheel)
                continue
            stalled = 0
            self._tell("checking", found.size)
            try:
                return self._step(lambda: self.store.verify(wheel))
            except _CutOff:
                # The next slice waits for a check that still runs, and finds its result.
                cut_off += 1
                if cut_off >= CHECK_TRIES:
                    raise DownloadFailed("check_timeout", wheel.sha256) from None
            except WheelStoreError as error:
                if error.reason == "wrong_size":
                    # The stored wheel is right, and the lock isn't.
                    self._clear_mark(wheel)
                if error.reason == "damaged" and error.fields["rule"] == "hash":
                    wrong += 1
                    if wrong > 1:
                        raise DownloadFailed("damaged", wheel.sha256) from None
                    continue
                self._refuse(error, wheel)
                # On another login node, or changed by one: download again.
                again = self._stalled(again, wheel)

    def _refuse(self, error: WheelStoreError, wheel: Wheel) -> None:
        """Ends the download for an answer that trying again can't change."""
        reason, fields = error.reason, error.fields
        if reason == "too_large":
            # More than the lock's size, unless the lock's size itself is over the limit.
            above = wheel.size is None or wheel.size > self.store.max_wheel_bytes
            raise DownloadFailed("too_large" if above else "wrong_size", wheel.sha256) from None
        if reason == "wrong_size" or (reason == "damaged" and wheel.size is not None):
            raise DownloadFailed("wrong_size", wheel.sha256) from None
        passing = reason == "http_status" and (
            fields["code"] in ("408", "429") or fields["code"].startswith("5")
        )
        # 35: the connection ended during the TLS handshake.
        passing = passing or reason == "tls" and fields["curl"] == "35"
        if reason in ("http_status", "tls") and not passing:
            raise DownloadFailed("refused", wheel.sha256) from None

    def _slice(self, wheel: Wheel) -> FetchResult:
        found = self._step(lambda: self.store.fetch(wheel))
        if found.gained:
            before = self.fetched.get(wheel.sha256, (wheel, 0))[1]
            self.fetched[wheel.sha256] = (wheel, before + found.gained)
        self._tell("downloading", found.size)
        return found

    # Steps, pauses and the database --------------------------------------------------

    def _step[T](self, step: Callable[[], T]) -> T:
        """
        Runs one store step in turn, and again while the store is busy.

        Raises:
            `_CutOff`: If there was no answer.
            [`wheel_store.WheelStoreError`]: For an answer about the wheel.
            [`package_download.DownloadFailed`]: For one about the store.
        """
        pause, busy_since = _FIRST_PAUSE, None
        while True:
            with self.owner.turns.turn(self.wanted):
                if not self._database(lambda: self.wanted(0)):
                    raise DownloadStopped
                try:
                    return step()
                except WheelStoreError as error:
                    if error.reason == "no_answer":
                        raise _CutOff from None
                    if error.reason == "store_full":
                        raise DownloadFailed("store_full") from None
                    if error.reason in ("unsafe", "tool_failed") or (
                        error.reason == "missing" and error.fields["what"] not in _OF_A_WHEEL
                    ):
                        raise DownloadFailed("store_unusable") from None
                    if error.reason != "busy":
                        raise
                except InfrastructureError as error:
                    logger.warning("Wheel store step cut off error=%s", type(error).__name__)
                    raise _CutOff from None
            now = self.owner.clock()
            busy_since = now if busy_since is None else busy_since
            if now - busy_since >= BUSY_SECONDS:
                raise DownloadFailed("store_busy")
            self._pause(pause)
            pause = min(pause * 2, _LONGEST_PAUSE)

    def _patiently[T](self, step: Callable[[], T]) -> T:
        """A step without a wheel: tried again when it is cut off."""
        stalled = 0
        while True:
            try:
                return self._step(step)
            except _CutOff, WheelStoreError:
                stalled = self._stalled(stalled)

    def _stalled(self, count: int, wheel: Wheel | None = None) -> int:
        """Counts a try without progress, and pauses or ends the download."""
        if count + 1 >= STALLED_SLICES:
            raise DownloadFailed("no_progress", *([wheel.sha256] if wheel else []))
        self._pause(min(_FIRST_PAUSE * 2**count, _LONGEST_PAUSE))
        return count + 1

    def _database[T](self, call: Callable[[], T]) -> T:
        for count in range(DATABASE_TRIES - 1):
            try:
                return call()
            except DatabaseError:
                self._pause(min(_FIRST_PAUSE * 2**count, _LONGEST_PAUSE))
        return call()

    def _pause(self, seconds: float) -> None:
        while seconds > 0:
            if not self.wanted(PAUSE_AGE):
                raise DownloadStopped
            self.owner.sleep(min(seconds, 1.0))
            seconds -= 1.0

    def _tell(self, phase: str, current: int = 0) -> None:
        """Progress: the finished wheels, and what is there of the current one."""
        self.progress(DownloadProgress(phase, len(self.done), sum(self.done.values()) + current))


_OF_A_WHEEL = ("wheel", "partial")
"""What `missing` names when a file is gone and not the store."""
