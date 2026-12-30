"""
Finds out in the background whether an environment that is ready could be built again on
a Platform with a wheel store (#435 Phase 2).

A run whose environment is ready needs no wheels, so nothing looked at its `uv.lock`: the
environment may be older than the store, or than the present settings. After such a run is
submitted, it is offered to [`environment_checks.EnvironmentChecks`], whose one thread
links the run to the result for its environment and works that out if it is due. The
result is what [`package_status.rebuild_notice`] shows.

It never delays or fails a run. A run stays without a notice when it ends before its
link is written, when too much waits already, or when the Controller stops. A later run
of the environment shows it then.

Environment GC only removes what could be built again, so it also asks about environments
that no such run has offered ([`environment_checks.EnvironmentChecks.review`]). They have
no run to link, and come after every environment of one.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import UUID

from ._logging import get_logger
from .db.connection import DatabaseError
from .errors import InfrastructureError
from .shared_preparation import Key
from .wheel_selection import SelectionError, UnsupportedPackagesError, Wheel, WheelSelector

if TYPE_CHECKING:
    from .db.packages import PackageRegistry

__all__ = ["EnvironmentChecks", "Review"]

logger = get_logger(__name__)

MAX_ENVIRONMENTS = 100
MAX_BYTES = 64 * 1024 * 1024
"""Of the `pyproject.toml` and `uv.lock` files that wait, up to 9 MiB for one environment."""
MAX_RUNS = 1000
"""Runs whose link isn't written yet."""

MAX_REVIEWS = 50
"""Environments without a run that one pass of environment GC may have checked."""
REVIEW_SECONDS = 1800.0
"""For all of them together. None starts later. The one that runs then still ends."""
REVIEW_BYTES = 9 * 1024 * 1024
"""Kept free in `MAX_BYTES` while one of them is checked: the most its files can have."""

DROPS_LOGGED = 60.0
"""Seconds between two log lines about dropped offers."""


@dataclass(frozen=True)
class Review:
    """An environment to check for no run, and the compute nodes' architecture."""

    environment_id: str
    architecture: str


@dataclass
class _Environment:
    """What waits for one environment. No reference to a run, its member or its slot."""

    files: tuple[bytes, bytes]
    attempts: list[int] = field(default_factory=list)
    # A check that is due, its architecture and the policy it was linked under.
    selection: tuple[int, str, str] | None = None

    @property
    def size(self) -> int:
        return sum(map(len, self.files))


_Read = Callable[[str], tuple[bytes, bytes] | None]


class EnvironmentChecks:
    """
    The background check of one Controller.

    Args:
        registry ([`db.packages.PackageRegistry`]): Where links and results are kept.
        selector ([`wheel_selection.WheelSelector`]): Its own, so that a check never takes
            the place of a selection that a run waits for.
        architecture (`Callable`): The compute nodes' architecture for that of a
            [`shared_preparation.Key`]. May ask the login node.
        could_hold (`Callable`): Whether the store's limits allow all these wheels
            ([`package_download.PackageDownloader.could_hold`]). If not, nothing is
            recorded, so the check is due again after a day: the operator may have
            raised a limit by then, and no run is refused for it.
        clock (`Callable`): Replaced only in tests.
    """

    def __init__(
        self,
        registry: PackageRegistry,
        selector: WheelSelector,
        architecture: Callable[[str], str],
        could_hold: Callable[[Sequence[Wheel]], bool],
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._registry = registry
        self._selector = selector
        self._architecture = architecture
        self._could_hold = could_hold
        self._clock = clock
        self._changed = threading.Condition()
        self._waiting: OrderedDict[Key, _Environment] = OrderedDict()
        self._reviews: deque[tuple[UUID, Review, _Read]] = deque()
        self._reviews_end = 0.0
        self._reviewing = False
        self._closed = False
        self._dropped = 0
        self._logged: float | None = None
        self._thread = threading.Thread(
            target=self._serve, name="nest-environment-checks", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        """
        Forgets what waits and stops a check that runs, without waiting for either: it is
        called from a signal handler. A stopped check records nothing and is due again
        after [`db.packages.SELECTION_RETRY`].
        """
        with self._changed:
            self._closed = True
            self._waiting.clear()
            self._reviews.clear()
            self._changed.notify_all()

    def join(self, timeout: float) -> bool:
        """
        Waits after [`environment_checks.EnvironmentChecks.close`] until the thread ended,
        and with it the processes of a check.

        Returns:
            `bool`: `False` if the time ran out. The thread is a daemon and ends with the
                Controller. The selection's processes are a session of their own and
                then end by themselves: the child at its time limit
                ([`wheel_selection.SelectionLimits`], 10 seconds) and uv by its alarm two
                seconds later. Only their private temporary directory can be left.
        """
        if self._thread.ident is not None:
            self._thread.join(timeout)
        return not self._thread.is_alive()

    def offer(self, attempt_id: int, files: tuple[bytes, bytes], key: Key) -> None:
        """
        A run was submitted with an environment that was ready. Only notes it in memory,
        and never raises.

        Args:
            files (`tuple[bytes, bytes]`): The run's `pyproject.toml` and `uv.lock`.
            key ([`shared_preparation.Key`]): Made from these files.
        """
        try:
            with self._changed:
                if self._closed:
                    return
                found = self._waiting.get(key)
                if self._full(files, new=found is None):
                    self._dropped += 1
                else:
                    if found is None:
                        found = self._waiting[key] = _Environment(files)
                    found.attempts.append(attempt_id)
                    self._changed.notify_all()
            self._log_drops()
        except Exception:
            logger.exception("An environment could not be offered for its check")

    def policy(self) -> str:
        """As [`wheel_selection.WheelSelector.policy`], for the results that count now."""
        return self._selector.policy()

    def review(self, platform_id: UUID, reviews: Sequence[Review], read: _Read) -> None:
        """
        Checks these environments one after the other, whenever no run's environment waits.
        Only notes them. What is left of an earlier call is forgotten: its caller asks
        again for what it still wants to know.

        Args:
            reviews (`Sequence[Review]`): The most important first. Those beyond
                [`environment_checks.MAX_REVIEWS`] are left out.
            read (`Callable`): Gives an environment's `pyproject.toml` and `uv.lock` by its
                ID, or `None`. It must have compared them with the ID.
        """
        with self._changed:
            if self._closed:
                return
            self._reviews = deque((platform_id, review, read) for review in reviews[:MAX_REVIEWS])
            self._reviews_end = self._clock() + REVIEW_SECONDS
            self._changed.notify_all()

    def _full(self, files: tuple[bytes, bytes], *, new: bool) -> bool:
        waiting = self._waiting.values()
        if sum(len(e.attempts) for e in waiting) >= MAX_RUNS:
            return True
        return new and (
            len(waiting) >= MAX_ENVIRONMENTS
            or sum(e.size for e in waiting)
            + sum(map(len, files))
            + (REVIEW_BYTES if self._reviewing else 0)
            > MAX_BYTES
        )

    def _log_drops(self) -> None:
        with self._changed:
            now = self._clock()
            if not self._dropped or (
                self._logged is not None and now - self._logged < DROPS_LOGGED
            ):
                return
            count, self._dropped, self._logged = self._dropped, 0, now
        logger.warning("Too many environments wait for their check; runs left out=%s", count)

    # The thread -------------------------------------------------------------------------

    def _serve(self) -> None:
        while (found := self._next()) is not None:
            try:
                if isinstance(found, Key):
                    self._handle(found)
                else:
                    self._review(*found)
            except (DatabaseError, InfrastructureError, SelectionError, ValueError) as error:
                # What failed is dropped, not tried again: a later run asks again.
                logger.warning(
                    "An environment's check failed environment_id=%s error=%s",
                    (found if isinstance(found, Key) else found[1]).environment_id,
                    type(error).__name__,
                )
            except Exception:
                logger.exception("An environment's check failed; the next one goes on")
            self._log_drops()

    def _next(self) -> Key | tuple[UUID, Review, _Read] | None:
        """The environment to go on with, or `None` once closed. Every link comes before
        any check, so a long check holds up the other runs' notices once at most. Those
        without a run come last."""
        with self._changed:
            while not self._closed:
                for key, environment in self._waiting.items():
                    if environment.attempts:
                        return key
                for key in self._waiting:
                    return key
                if self._reviews and self._clock() >= self._reviews_end:
                    logger.info(
                        "No time was left to check environments count=%s", len(self._reviews)
                    )
                    self._reviews.clear()
                if self._reviews:
                    self._reviewing = True
                    return self._reviews.popleft()
                self._changed.wait()
        return None

    def _handle(self, key: Key) -> None:
        with self._changed:
            environment = self._waiting.get(key)
            if environment is None:  # Closed meanwhile.
                return
            attempts, environment.attempts = environment.attempts, []
            check = None
            if not attempts:
                check, environment.selection = environment.selection, None
        try:
            if check is not None:
                self._check(environment.files, *check)
            else:
                due = self._link(key, attempts)
                if due is not None:
                    environment.selection = due
        finally:
            with self._changed:
                # A run that came meanwhile keeps the entry.
                if not environment.attempts and environment.selection is None:
                    self._waiting.pop(key, None)

    def _link(self, key: Key, attempts: list[int]) -> tuple[int, str, str] | None:
        """Links the runs to their environment's result. Returns a check that is due."""
        architecture = self._architecture(key.architecture)
        # Asked every time: uv can be replaced while the Controller runs.
        policy = self._selector.policy()
        due = None
        for attempt_id in attempts:
            if self._closed:
                return None
            found = self._registry.link_selection(
                attempt_id, key.environment_id, architecture=architecture, policy=policy
            )
            if found is not None:
                due = (found, architecture, policy)
        return due

    def _review(self, platform_id: UUID, review: Review, read: _Read) -> None:
        try:
            policy = self._selector.policy()
            found = self._registry.propose_selection(
                platform_id,
                review.environment_id,
                architecture=review.architecture,
                policy=policy,
            )
            # Claimed before its files are read: one that has none, or whose login node
            # doesn't answer, must not be the first again next time.
            if found is None or not self._registry.claim_selection(found):
                return
            files = read(review.environment_id)
            if files is None:
                logger.info(
                    "An environment without its own files can't be checked environment_id=%s",
                    review.environment_id,
                )
                return
            self._decide(files, found, review.architecture, policy)
        finally:
            with self._changed:
                self._reviewing = False

    def _check(
        self, files: tuple[bytes, bytes], selection_id: int, architecture: str, policy: str
    ) -> None:
        # Otherwise another Controller has it, or it is decided.
        if self._registry.claim_selection(selection_id):
            self._decide(files, selection_id, architecture, policy)

    def _decide(
        self, files: tuple[bytes, bytes], selection_id: int, architecture: str, policy: str
    ) -> None:
        try:
            wheels = self._selector.select(
                *files, architecture, user="background", wanted=lambda: not self._closed
            )
        except UnsupportedPackagesError as error:
            refusals = error.refusals
        except SelectionError as error:
            # Says nothing about the lock: the result stays unknown.
            logger.info(
                "An environment's check gave no answer selection_id=%s reason=%s",
                selection_id,
                error.reason,
            )
            return
        else:
            if not self._could_hold(wheels):
                logger.info(
                    "An environment's wheels don't fit the store's limits, or their sizes "
                    "aren't known selection_id=%s",
                    selection_id,
                )
                return
            refusals = ()
        if self._selector.policy() != policy:
            # uv changed since the link, and may have given this answer: it isn't one for
            # that policy. The environment's next run is linked under the new one.
            logger.info("uv changed during an environment's check selection_id=%s", selection_id)
            return
        if self._registry.decide_selection(selection_id, refusals):
            logger.info(
                "An environment's check ended selection_id=%s packages_without_wheel=%s",
                selection_id,
                len(refusals),
            )
