"""
Downloads one lock's wheels into a Platform's wheel store (#435 Phase 2). Nothing uses it
yet: a later change connects it to runs.

[`package_download.PackageDownloader`] repeats the short steps of
[`wheel_store.WheelStore`] on the thread that calls it, until every wheel is in the store
and none is marked "check before use", then writes the build's list. It knows no run,
user or Project: a failure is a fixed code and wheel hashes.

It also keeps the store below its size limit ([`package_download.Space`]). The limit is a
soft one: another Controller's downloads aren't known here, so two Controllers can go over
it together by what both download at that moment.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID

from ._logging import get_logger
from .db.connection import DatabaseError
from .db.packages import DownloadProgress, PackageRegistry
from .errors import InfrastructureError
from .wheel_selection import Wheel
from .wheel_store import (
    FetchResult,
    StoreFile,
    StoreState,
    WheelStore,
    WheelStoreError,
    new_check,
    partial_name,
    wheel_list,
)

__all__ = [
    "DownloadFailed",
    "DownloadStopped",
    "Downloaded",
    "PackageDownloader",
    "Space",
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

TOOL_TRIES = 3
"""How often a step is tried in which a program of the login node failed. On a network
filesystem that can pass, and every run that waits would fail with it. Steps can be
repeated: one that is cut off is, too."""

ROOM_TRIES = 3
"""How many cleanups in a row may fail before a run that needs room gets `store_busy`: there
may be room to make, so the store isn't said to be full."""

ROOM_PASSES = 5
"""How many cleanups that deleted something a run waits for. Each makes room for all that
wait, so usually one is enough. Others can be faster every time, so there is an end."""

ROOM_STEP = 1000**3
"""How much room a wheel of unknown size asks for at once."""

DATABASE_TRIES = 5

PAUSE_AGE = 15.0
"""How old, in seconds, the answer to "does anyone still wait?" may be in a pause."""

_FIRST_PAUSE, _LONGEST_PAUSE = 2.0, 15.0


Room = Literal["freed", "nothing", "unsure", "failed"]
"""What a cleanup did for a run that needs room: `freed` something, so another look is
worth it, or `nothing`, because what is unused isn't enough. `unsure` is the same, but Slurm
didn't say which builds have ended, so there may be more. After `failed` nobody knows."""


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


@dataclass
class _File:
    """
    A file that downloads of this Controller fetch. Runs with the same entry in their
    locks continue the same partial file, so its bytes count once, whoever fetches them.

    Attributes:
        on_disk (`int`): Its bytes that `Space` counts as used.
        needed (`int`): Those still to come; 0 when nobody knows.
        runs (`set[object]`): Who waits for it. Without any, nothing is reserved.
    """

    on_disk: int
    needed: int
    runs: set[object]


def _key(wheel: Wheel) -> tuple[str, int | None, str]:
    """What names a wheel's partial file in the store."""
    return wheel.sha256, wheel.size, wheel.url


def _still_needed(wheel: Wheel, on_disk: int) -> int:
    return max((wheel.size or 0) - on_disk, 0)


def _distinct(wheels: Sequence[Wheel]) -> list[Wheel]:
    """What a download needs: files with the same content only once."""
    return list({wheel.sha256: wheel for wheel in wheels}.values())


class Space:
    """
    The room in a Platform's store, as far as this Controller knows: what `prepare` last
    measured, what its own downloads added since, and what they still need.

    Its numbers only fit together when they change during a turn of
    [`package_download.Turns`]: then no other download of this Controller adds bytes
    between a measurement and what is made of it.
    """

    def __init__(self, limit: int):
        self.limit = limit
        self._lock = threading.Lock()
        self._used = 0
        self._files: dict[tuple[str, int | None, str], _File] = {}
        self._promised: dict[object, int] = {}

    def too_small(self, needed: int) -> bool:
        """Whether so many bytes don't fit even when the store is empty."""
        return needed > self.limit

    def admit(self, run: object, state: StoreState, wheels: Sequence[Wheel]) -> int:
        """
        How many bytes are missing for what `run` still needs, beside the other downloads.
        With 0 it fits, and is reserved until [`package_download.Space.end`]. What another
        run fetches too is needed only once.

        When there was no time to measure (`state.used` is `None`), what was known before
        stays: the last measurement, and what this Controller's downloads added since. It
        is at least the run's own wheels that are there. So a slow store stays usable, and
        a run that is larger than the limit by itself is refused all the same. Before the
        first measurement, other files in the store aren't counted.
        """
        here = need = 0
        unsized = False
        parts: dict[tuple[str, int | None, str], _File] = {}
        for wheel, there, part in zip(wheels, state.present, state.partial, strict=True):
            if there:
                here += wheel.size or 0
                continue
            here += part
            need += _still_needed(wheel, part)
            unsized = unsized or wheel.size is None
            parts[_key(wheel)] = _File(part, _still_needed(wheel, part), {run})
        with self._lock:
            self._promised.pop(run, None)
            # A measurement can lower the number. Not knowing can't: other downloads have
            # added bytes that their reservations don't hold any more.
            used = max(self._used, here) if state.used is None else state.used
            self._used = used
            others = sum(
                file.needed
                for key, file in self._files.items()
                if key not in parts and file.runs != {run}
            ) + sum(self._promised.values())
            # A wheel of unknown size needs room for at least one byte.
            more = need + unsized
            short = max(used - self.limit, -state.free) + others + more if more else 0
            if short <= 0:
                self._forget(run)
                for key, file in parts.items():
                    if key in self._files:
                        file.runs |= self._files[key].runs
                    self._files[key] = file
        if state.used is None:
            logger.warning("Wheel store's size is not known: measuring it took too long")
        if short > 0:
            logger.warning(
                "Wheel store has no room used=%s measured=%s limit=%s free=%s needed=%s "
                "other_downloads=%s",
                used,
                "no" if state.used is None else "yes",
                self.limit,
                state.free,
                need,
                others,
            )
        return max(short, 0)

    def holds(self, run: object, wheel: Wheel, size: int) -> None:
        """A step of `run` found so many bytes of the wheel's partial file."""
        with self._lock:
            file = self._join(run, wheel)
            self._used += size - file.on_disk
            file.on_disk, file.needed = size, _still_needed(wheel, size)

    def stored(self, run: object, wheel: Wheel) -> None:
        """`run` found the wheel in the store, so nothing is added any more. If it wasn't
        this Controller that stored it, the next measurement counts its bytes."""
        with self._lock:
            self._join(run, wheel).needed = 0

    def repair(self, run: object, wheel: Wheel) -> None:
        """The stored wheel is gone, and `run` will fetch it again. That says nothing about
        a partial file that another run may fetch already."""
        with self._lock:
            self._join(run, wheel)

    def exceeded(self, run: object) -> int:
        """
        By how many bytes the store is over its limit, or will be by what is reserved for
        others and for `run`'s other wheels. What was promised to `run` ends with this: from
        now on its bytes count as they arrive.
        """
        with self._lock:
            self._promised.pop(run, None)
            used = self._used + sum(file.needed for file in self._files.values())
            return max(used + sum(self._promised.values()) - self.limit, 0)

    def promise(self, run: object, needed: int) -> None:
        """The cleanup made room for so many bytes that `run` needs. Nobody else gets it
        until `run` looks again, or ends."""
        with self._lock:
            self._promised[run] = needed

    def removed(self, bytes: int, files: Sequence[StoreFile] = ()) -> None:
        """
        The cleanup deleted so many bytes: `files`, or some that it has no names for.

        A cancelled download can still be in its last step when its partial file goes. Its
        next answer must not take the same bytes off again.
        """
        with self._lock:
            self._used = max(self._used - bytes, 0)
            paths = [file.path for file in files if file.kind == "partial"]
            for key, file in self._files.items():
                if any(partial_name(*key) in path for path in paths):
                    file.on_disk, file.needed = 0, key[1] or 0

    def end(self, run: object) -> None:
        with self._lock:
            self._forget(run)

    # With the lock held -----------------------------------------------------------

    def _join(self, run: object, wheel: Wheel) -> _File:
        file = self._files.setdefault(_key(wheel), _File(0, _still_needed(wheel, 0), set()))
        file.runs.add(run)
        return file

    def _forget(self, run: object) -> None:
        self._promised.pop(run, None)
        for file in self._files.values():
            file.runs.discard(run)
        self._files = {key: file for key, file in self._files.items() if file.runs}


class PackageDownloader:
    """
    Fills one Platform's wheel store.

    Args:
        store ([`wheel_store.WheelStore`]): The store.
        registry ([`db.packages.PackageRegistry`]): Has the marks.
        platform_id (`UUID`): The catalog Platform.
        turns ([`package_download.Turns`]): Shared by the Platform's downloads and its
            cleanup.
        space ([`package_download.Space`], *optional*): Shared in the same way.
        make_room (`Callable`, *optional*): Deletes unused files for a run that is so many
            bytes short of so many that it needs, and waits for that; see
            [`store_cleanup.StoreCleaner.make_room`]. Never called during a turn, because
            it needs turns itself. Without it, a full store stays full.
        clock, sleep (`Callable`): Replaced only in tests.
    """

    def __init__(
        self,
        store: WheelStore,
        registry: PackageRegistry,
        platform_id: UUID,
        turns: Turns,
        *,
        space: Space | None = None,
        make_room: Callable[
            [object, int, int, Callable[[float], bool]], Room
        ] = lambda run, short, needed, wanted: "nothing",
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.store = store
        self.registry = registry
        self.platform_id = platform_id
        self.turns = turns
        self.space = space or Space(store.max_store_bytes)
        self.make_room = make_room
        self.clock = clock
        self.sleep = sleep

    def could_hold(self, wheels: Sequence[Wheel]) -> bool:
        """
        Whether the sizes in the lock show that the store could have all these wheels at
        once, if it had nothing else. `False` also when a size isn't known. Asks nobody,
        and says nothing about a run: a run's download decides by itself.
        """
        wheels = _distinct(wheels)
        return not (
            any(wheel.size is None or self.store.too_large(wheel) for wheel in wheels)
            or self.space.too_small(sum(_still_needed(wheel, 0) for wheel in wheels))
        )

    def run(
        self,
        wheels: Sequence[Wheel],
        *,
        begin: Callable[[str, Sequence[str], int | None], bool],
        wanted: Callable[[float], bool],
        progress: Callable[[DownloadProgress], None],
        gained: Callable[[Wheel, int], None] = lambda wheel, size: None,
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
            gained (`Callable`): Told how many bytes of a wheel each step downloaded, also
                when the download then fails. Must not block.

        Raises:
            [`package_download.DownloadStopped`], [`package_download.DownloadFailed`]
            [`db.DatabaseError`]: If the database stays away.
        """
        run = _Run(self, wheels, wanted, progress, gained)
        try:
            return run.download(begin)
        finally:
            self.space.end(run)


class _Run:
    def __init__(
        self,
        owner: PackageDownloader,
        wheels: Sequence[Wheel],
        wanted: Callable[[float], bool],
        progress: Callable[[DownloadProgress], None],
        gained: Callable[[Wheel, int], None],
    ):
        self.owner = owner
        self.store = owner.store
        self.listed = wheels
        self.wheels = _distinct(wheels)
        self.wanted = wanted
        self.progress = progress
        self.gained = gained
        self.marks: dict[str, int] = {}
        self.passes = 0
        self.asked: dict[str, int] = {}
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
            present = self._find_room()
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

    # Room. None of this runs during a turn ---------------------------------------------

    def _find_room(self) -> tuple[bool, ...]:
        """Which wheels are there, once there is room for the others."""
        while True:
            present, short, needed = self._patiently(self._look)
            if not short:
                return present
            if self.passes >= ROOM_PASSES:
                logger.warning("Other downloads took the room each time passes=%s", self.passes)
                raise DownloadFailed("store_full")
            self._make_room(short, needed)
            self.passes += 1

    def _keep_room(self, wheel: Wheel) -> None:
        """For a wheel of unknown size, after each slice. Nobody could know before how much
        it needs, so it asks for a fixed amount, or for what is missing when there isn't
        that much. All that it asks for never passes the size of the largest wheel. If more
        is missing than what is left of that, other runs took the room."""
        while short := self.owner.space.exceeded(self):
            logger.warning("Wheel store went over its limit with a wheel of unknown size")
            asked = self.asked.get(wheel.sha256, 0)
            left = self.store.max_wheel_bytes - asked
            if short > left:
                raise DownloadFailed("store_busy")
            step = min(ROOM_STEP, left)
            # Less than a step may be all it needs, and all there is.
            if short < step and self._ask_for_room(step, step) == "freed":
                self.asked[wheel.sha256] = asked + step
            else:
                self._make_room(short, short)
                self.asked[wheel.sha256] = asked + short

    def _make_room(self, short: int, needed: int) -> None:
        answer = self._ask_for_room(short, needed)
        if answer == "unsure":
            # Slurm had its time already: asking again would only make the run wait.
            raise DownloadFailed("store_busy")
        if answer != "freed":
            raise DownloadFailed("store_full")

    def _ask_for_room(self, short: int, needed: int) -> Room:
        for count in range(ROOM_TRIES):
            if count:
                self._pause(_LONGEST_PAUSE)
            answer = self.owner.make_room(self, short, needed, self.wanted)
            if answer != "failed":
                return answer
        raise DownloadFailed("store_busy")

    # Space. Each of these runs during a turn ------------------------------------------

    def _look(self) -> tuple[tuple[bool, ...], int, int]:
        """Which wheels are there, how many bytes of room are missing for the others, and
        how many those need. With no room missing, it is reserved."""
        state = self.store.prepare(self.wheels)
        if all(state.present):
            self.owner.space.end(self)
            return state.present, 0, 0
        short = self.owner.space.admit(self, state, self.wheels)
        needed = sum(
            _still_needed(wheel, part)
            for wheel, there, part in zip(self.wheels, state.present, state.partial, strict=True)
            if not there
        )
        if short and self.owner.space.too_small(needed):
            raise DownloadFailed("store_full")  # Even an empty store is too small.
        return state.present, short, needed

    def _fetch(self, wheel: Wheel) -> FetchResult:
        found = self.store.fetch(wheel)
        if found.state == "present":
            self.owner.space.stored(self, wheel)
        else:
            self.owner.space.holds(self, wheel, found.size)
        return found

    def _verify(self, wheel: Wheel, check: str | None) -> int:
        try:
            return self.store.verify(wheel, check=check)
        except WheelStoreError as error:
            if error.reason in ("damaged", "too_large", "changed", "missing"):
                # The partial file is gone, or may be. If it is still there, the next
                # slice says so; until then its bytes only count as needed, not as used.
                self.owner.space.holds(self, wheel, 0)
            raise

    def _recheck(self, wheel: Wheel, check: str) -> int:
        """Checks a stored wheel, without the lock's size, which says nothing about it."""
        try:
            return self.store.verify(replace(wheel, size=None), check=check)
        except WheelStoreError as error:
            gone = error.reason == "damaged" or (
                error.reason == "missing" and error.fields["what"] in _OF_A_WHEEL
            )
            # It was there at the last look, so no space is reserved for it. The run isn't
            # refused for it: the new copy takes the old one's place.
            if gone:
                self.owner.space.repair(self, wheel)
            raise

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

        Only the check's own answer counts: another node may give a file its final name
        after a check older than the mark. If SSH is given up, the same check is asked for
        again, which waits until it has ended on the login node.
        """
        check = new_check()
        for _ in range(CHECK_TRIES):
            self._tell("checking")
            try:
                return self._step(lambda: self._recheck(wheel, check))
            except _CutOff:
                pass
            except WheelStoreError as error:
                if error.reason != "changed":
                    return None  # Damaged and removed, or gone.
        raise DownloadFailed("check_timeout", wheel.sha256)

    def _fetch_and_check(self, wheel: Wheel) -> int | None:
        """Downloads a wheel and returns its size, or `None` when a marked one is there
        that must be checked like any other stored wheel."""
        check = new_check() if wheel.sha256 in self.marks else None
        stalled = cut_off = wrong = again = 0
        while True:
            self._tell("downloading")
            try:
                found = self._slice(wheel)
                if found.state == "present":
                    if check is None:
                        return found.size
                    if not cut_off:
                        # Another check stored it, which may have begun before the mark.
                        return None
                    # This check may have stored it, or another one: ask again below.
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
                return self._step(lambda: self._verify(wheel, check))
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
        found = self._step(lambda: self._fetch(wheel))
        if found.gained:
            before = self.fetched.get(wheel.sha256, (wheel, 0))[1]
            self.fetched[wheel.sha256] = (wheel, before + found.gained)
            self.gained(wheel, found.gained)
        self._tell("downloading", found.size)
        if wheel.size is None and found.state != "present":
            self._keep_room(wheel)
        return found

    # Steps, pauses and the database --------------------------------------------------

    def _step[T](self, step: Callable[[], T]) -> T:
        """
        Runs one store step in turn, and again while the store is busy or, a few times,
        when a program of the login node fails.

        Raises:
            `_CutOff`: If there was no answer.
            [`wheel_store.WheelStoreError`]: For an answer about the wheel.
            [`package_download.DownloadFailed`]: For one about the store.
        """
        pause, busy_since, failed = _FIRST_PAUSE, None, 0
        while True:
            busy = True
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
                    if error.reason == "tool_failed":
                        busy, failed = False, failed + 1
                        # `finalname` has already waited for half of the step's time.
                        if failed >= TOOL_TRIES or error.fields["tool"] == "finalname":
                            raise DownloadFailed("store_unusable") from None
                    elif error.reason == "unsafe" or (
                        error.reason == "missing" and error.fields["what"] not in _OF_A_WHEEL
                    ):
                        raise DownloadFailed("store_unusable") from None
                    elif error.reason != "busy":
                        raise
                except InfrastructureError as error:
                    logger.warning("Wheel store step cut off error=%s", type(error).__name__)
                    raise _CutOff from None
            if busy:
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
