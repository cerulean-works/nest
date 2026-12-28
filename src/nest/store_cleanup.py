"""
Deletes files of a wheel store that no run needs any more (#435). Nothing calls it yet: a
later change decides when, and what comes first.

The lock on the login node may not work across nodes, and builds take none. So nothing
depends on it. [`store_cleanup.collect`] does four things, in this order:

1. It asks the database which files are unused.
2. It sets those aside: gives them a private name, so nobody finds them any more.
3. It asks the database again, in a new transaction.
4. It deletes what is still unused, and puts the rest back.

A run commits its list of wheels before it looks into the store. So either step 3 sees
the list, and the file goes back, or the run looks after step 2, doesn't find the file,
and downloads it.

**Without a proof, nothing is deleted.** If anything fails before step 4, everything goes
back. One case remains: when step 2 is cut off, it may go on for a while on its login node,
at most for half of [`wheel_store.SETTLE_SECONDS`], and set files aside after they were put
back. So [`store_cleanup.settle_leftovers`] comes before every cleanup, however the last
one ended.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from ._logging import get_logger
from .db.packages import PackageRegistry, StoreUse
from .errors import InfrastructureError
from .wheel_store import (
    ASIDE_FILES,
    StoreFile,
    Survey,
    WheelStore,
    WheelStoreError,
    aside_path,
    new_token,
)

__all__ = ["Collected", "UnsettledError", "collect", "settle_leftovers"]

logger = get_logger(__name__)

IDLE = timedelta(hours=24)
"""How long no run may have used a wheel or a list before it is deleted."""


@dataclass(frozen=True)
class Collected:
    """
    What became of the files that were set aside.

    Attributes:
        deleted (`tuple[StoreFile, ...]`): Those that are gone for good.
        back (`int`): How many went back: a run or a build needs them, or may.
    """

    deleted: tuple[StoreFile, ...] = ()
    back: int = 0


class UnsettledError(Exception):
    """
    Files are still set aside, or may be, because the step that ends that failed. Its
    cause is what failed first, if anything else did.

    Attributes:
        collected ([`store_cleanup.Collected`] | None): What became of the others, or
            `None` when nobody knows.
    """

    def __init__(self, collected: Collected | None = None):
        super().__init__("Files may still be set aside")
        self.collected = collected


def collect(
    store: WheelStore,
    registry: PackageRegistry,
    platform_id: UUID,
    files: Sequence[StoreFile],
    *,
    before_delete: Callable[[Sequence[StoreFile]], None],
) -> Collected:
    """
    Deletes those of `files` that are unused.

    Args:
        files (`Sequence[StoreFile]`): Of one kind, as `survey` found them; at most
            [`wheel_store.ASIDE_FILES`].
        before_delete (`Callable`): Called with what will be deleted, right before that.
            If it raises, everything goes back and nothing is deleted.

    Raises:
        [`store_cleanup.UnsettledError`]: If files may still be set aside.
        `Exception`: Whatever else failed. Nothing was deleted, and everything was put back.
            A [`wheel_store.WheelStoreError`] with the reason `too_young` says that the
            store hasn't been this Platform's for long enough to delete anything.
            But when `set_aside` got no answer, it may still be running and set files aside
            again.
    """
    kinds = {file.kind for file in files}
    if len(files) > ASIDE_FILES or len(kinds) > 1 or not kinds <= _QUESTIONS.keys():
        raise ValueError("Too many files, or not of one kind that can be collected")
    unused = _unused(registry, platform_id, files)
    # A build may use a file with another link, and deleting it would free nothing.
    chosen = [file for file in files if file.path in unused and file.links == 1]
    if not chosen:
        return Collected()
    token = new_token()
    doomed: list[StoreFile] = []
    try:
        taken = store.set_aside(chosen, token)
        aside = [file for file, is_aside in zip(chosen, taken, strict=True) if is_aside]
        if not aside:
            return Collected()
        # A new transaction, which starts only now.
        unused = _unused(registry, platform_id, aside)
        doomed = [file for file in aside if file.path in unused]
        if doomed:
            before_delete(doomed)
    except BaseException as error:
        if not (isinstance(error, WheelStoreError) and error.reason in _NOTHING_DONE):
            # Also those that were not said to be aside: there may be no answer at all.
            back = [(aside_path(file.path, token), False) for file in chosen]
            _settle(store, chosen, back, error)
        raise
    paths = {file.path for file in doomed}
    asides = [(aside_path(file.path, token), file.path in paths) for file in aside]
    return _settle(store, aside, asides)


def settle_leftovers(
    store: WheelStore,
    registry: PackageRegistry,
    platform_id: UUID,
    *,
    before_delete: Callable[[Sequence[StoreFile]], None],
) -> Collected:
    """
    Ends what an earlier cleanup set aside and didn't finish, also another Controller's.
    Call it before anything else is set aside. Repeat it while it finds files: it takes
    one look's worth at a time.

    The files were set aside before they are seen here, so one reading of the database is
    enough: it is the second one.

    Raises:
        [`store_cleanup.UnsettledError`]: If some are still aside. The others are settled.
    """
    found: Survey = store.survey("aside")
    if not found.files:
        return Collected()
    unused = _unused(registry, platform_id, found.files)
    doomed = [file for file in found.files if file.path in unused and file.links == 1]
    if doomed:
        before_delete(doomed)
    paths = {file.path for file in doomed}
    return _settle(store, found.files, [(file.path, file.path in paths) for file in found.files])


def _unused(
    registry: PackageRegistry, platform_id: UUID, files: Sequence[StoreFile]
) -> frozenset[str]:
    """The paths of the files that no run needs, as the database says now. It is the same
    question before and after they are set aside."""
    unused: set[str] = set()
    for kind in {file.kind for file in files}:
        ask, may_go = _QUESTIONS[kind]
        same = [file for file in files if file.kind == kind]
        use = ask(registry, platform_id, {file.sha256 for file in same})
        unused.update(file.path for file in same if may_go(use.get(file.sha256)))
    return frozenset(unused)


def _old(use: StoreUse | None) -> bool:
    # Unknown: not from a run of this database, so nobody can say that it is unused. And a
    # run that joined a download gets its list a moment later. If the run that listed the
    # wheels is cancelled in that moment, only their recent use says that they are needed.
    return use is not None and not use.protected and use.idle >= IDLE


def _unprotected(use: StoreUse | None) -> bool:
    # At worst, its download starts again.
    return use is None or not use.protected


_QUESTIONS = {
    "wheels": (PackageRegistry.wheel_use, _old),
    "lists": (PackageRegistry.list_use, _old),
    "partial": (PackageRegistry.wheel_use, _unprotected),
}


_NOTHING_DONE = ("busy", "too_young")
"""Answers of `set_aside` that say it hasn't begun."""


def _settle(
    store: WheelStore,
    files: Sequence[StoreFile],
    asides: list[tuple[str, bool]],
    error: BaseException | None = None,
) -> Collected:
    """`asides` says for each of `files` where it is and whether to delete it."""
    try:
        ends = store.settle(asides)
    except InfrastructureError as failure:
        logger.error("Files of the wheel store may still be set aside files=%s", len(asides))
        raise UnsettledError from (error or failure)
    done = Collected(
        tuple(file for file, end in zip(files, ends, strict=True) if end == "deleted"),
        ends.count("back"),
    )
    if "aside" in ends:
        logger.error("Files of the wheel store are still set aside files=%s", ends.count("aside"))
        raise UnsettledError(done) from error
    return done
