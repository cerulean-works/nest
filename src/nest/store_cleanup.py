"""
Deletes files of a wheel store that no run needs any more (#435).

[`store_cleanup.StoreCleaner`] decides when: once a day, and when a download needs room.

The lock on the login node may not work across nodes, and builds take none. So nothing
depends on it. [`store_cleanup.collect`] does four things, in this order:

1. It asks the database which files are unused.
2. It sets those aside: gives them a private name, so nobody finds them any more.
3. It asks the database again, in a new transaction.
4. It deletes what is still unused, and puts the rest back.

A run commits its list of wheels before it looks into the store. So either step 3 sees
the list, and the file goes back, or the run looks after step 2, doesn't find the file,
and downloads it.

The directory of a build job (`builds/<job ID>`) goes the same way, but there Slurm is
asked, both times ([`store_cleanup.BuildJobs`]): the job must have ended for good. Slurm may
have started it again after step 1, and it then uses the same name.

**Without a proof, nothing is deleted.** If anything fails before step 4, everything goes
back. One case remains: when step 2 is cut off, it may go on for a while on its login node,
at most for half of [`wheel_store.SETTLE_SECONDS`], and set files aside after they were put
back. So [`store_cleanup.settle_leftovers`] comes before every cleanup, however the last
one ended.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from uuid import UUID

from . import signals
from ._logging import get_logger
from .db.connection import DatabaseError
from .db.packages import PackageRegistry, StoreUse
from .db.scratch import SETTLED_JOB_STATES
from .errors import InfrastructureError
from .package_audit import CleanupAudit
from .package_download import PAUSE_AGE, DownloadStopped, Room, Space, Turns
from .wheel_store import (
    ASIDE_FILES,
    SURVEY_FILES,
    StoreFile,
    Survey,
    Swept,
    WheelStore,
    WheelStoreError,
    aside_path,
    new_token,
)

__all__ = [
    "BuildJobs",
    "Collected",
    "StoreCleaner",
    "UnsettledError",
    "collect",
    "settle_leftovers",
]

logger = get_logger(__name__)

IDLE = timedelta(hours=24)
"""How long no run may have used a wheel or a list before it is deleted."""

PARTIAL_AGE = timedelta(days=7)
"""How long nothing was added to a partial file before the daily pass deletes it. One that a
run may continue saves its download, so it stays for a while."""

EVERY = 24 * 3600.0
"""Seconds between two daily passes."""

FIRST = 60.0
"""Seconds from the start to the first one, which also settles what the last Controller
left."""

STUCK_FILES = 20
"""How many files may stay aside, because deleting or putting them back failed, before a
pass ends. A few must not stop the cleanup for good."""

BUSY_TRIES = 3
BUSY_PAUSE = 15.0
"""How often a step is tried while another login node holds the store, and the seconds in
between."""

NOTHING_SECONDS = 120.0
"""How long "nothing" counts for later runs too, unless a run ends meanwhile. It doesn't
while a build runs, or how it ended isn't clear yet: its directory may be deletable soon."""

PUT_BACKS = 3
"""How often files may go back in a pass because the runs they were for are cancelled. Then
it ends, so that the daily pass gets its turn. Runs that wait get the next one."""

SLURM_SECONDS = 60.0
"""How long a pass may wait for Slurm in all. The question that runs then still ends."""

QUEUED_SECONDS = 30.0
"""How long a job that Slurm still had is taken for one in the first look of later passes.
While the store is full, each run that doesn't fit may start one, and Slurm answers for
everyone on the cluster."""

JOBS_ASKED = 200
"""How many build jobs one question to Slurm names: as many as one `squeue` takes."""


@dataclass(frozen=True)
class _Nothing:
    """
    A pass couldn't make enough room for a run. It may have made some for others.

    Attributes:
        began (`float`), ended (`float`): When the pass did, by the cleaner's clock.
        possible (`int`): The bytes of the unused files that it left.
    """

    began: float
    ended: float
    possible: int


class _SlurmTooSlow(Exception):
    """Slurm had all the time that a pass gives it."""


class SlurmJobs(Protocol):
    """What [`backends.slurm.SlurmBackend`] says about jobs."""

    def queue_batch(self, job_ids: list[int]) -> Mapping[int, object]: ...

    def final_states(
        self, job_ids: list[int], since: Mapping[int, datetime] | None = None
    ) -> Mapping[int, str]: ...


class BuildJobs:
    """
    Says which build jobs of a Platform have ended.

    Args:
        registry ([`db.packages.PackageRegistry`]): Knows when each was submitted.
        slurm ([`store_cleanup.SlurmJobs`]): Knows how each ended.
        platform_id (`UUID`): The catalog Platform.
        clock (`Callable`): Replaced only in tests.

    Attributes:
        silent (`bool`): Whether Slurm gave no answer in this pass, or took too long. It
            isn't asked again until the next one.
    """

    def __init__(
        self,
        registry: PackageRegistry,
        slurm: SlurmJobs,
        platform_id: UUID,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._registry = registry
        self._slurm = slurm
        self._platform_id = platform_id
        self._clock = clock
        self._queued: dict[int, float] = {}
        """When Slurm said that it still had these jobs. That a job has ended is never kept:
        only a new answer proves it."""
        self.begin()

    def begin(self) -> None:
        """A new pass begins. Which jobs were queued a moment ago stays known."""
        self.silent = False
        self._waited = 0.0

    def look(self, jobs: Iterable[int]) -> dict[int, str]:
        """
        As [`store_cleanup.BuildJobs.states`], for the first look of a pass. Slurm isn't asked
        about a job that it had in the last [`store_cleanup.QUEUED_SECONDS`]: at worst, its
        directory goes a little later.
        """
        since = self._clock() - QUEUED_SECONDS
        self._queued = {job: when for job, when in self._queued.items() if when > since}
        asked = set(jobs)
        known = asked & self._queued.keys()
        states = self.states(asked - known) if asked - known else {}
        return states | dict.fromkeys(known, "queued")

    def states(self, jobs: Iterable[int]) -> dict[int, str]:
        """
        For each job `ended`, `queued`, or `unclear`: this deployment has no record of its
        own for it, accounting has none, or it says something that Slurm also says about a
        job that it starts again, such as `NODE_FAIL`. Empty when Slurm gives no answer, or
        took more than [`store_cleanup.SLURM_SECONDS`] in this pass.

        Never call it during a turn: each of the two questions may take as long as the
        transport allows.

        Raises:
            [`db.DatabaseError`]: If the database gives none.
        """
        if self.silent:
            return {}
        asked = sorted(set(jobs))
        begun = self._registry.build_jobs(self._platform_id, asked)
        states = dict.fromkeys(asked, "unclear")
        if not begun:
            return states
        try:
            # In this order. Asked the other way round, a job could look final and only then
            # go back into the queue.
            queued = self._ask(lambda: self._slurm.queue_batch(list(begun)))
            now = self._clock()
            left = [job for job in begun if job not in queued]
            # An older job may have had the same ID.
            final = self._ask(lambda: self._slurm.final_states(left, since=begun)) if left else {}
        except (InfrastructureError, _SlurmTooSlow) as error:
            logger.warning(
                "Slurm didn't say which build jobs have ended error=%s", type(error).__name__
            )
            self.silent = True
            return {}
        states |= dict.fromkeys(queued.keys() & begun.keys(), "queued")
        self._queued |= dict.fromkeys(queued.keys() & begun.keys(), now)
        for job, state in final.items():
            if state.split()[0] in SETTLED_JOB_STATES:
                states[job] = "ended"
        return states

    def _ask[T](self, question: Callable[[], T]) -> T:
        if self._waited >= SLURM_SECONDS:
            raise _SlurmTooSlow
        began = self._clock()
        try:
            return question()
        finally:
            self._waited += self._clock() - began


@dataclass(frozen=True)
class Collected:
    """
    What became of the files that were set aside.

    Attributes:
        deleted (`tuple[StoreFile, ...]`): Those that are gone for good.
        back (`int`): How many went back: a run or a build needs them, or may.
        replaced (`tuple[StoreFile, ...]`): Build directories that should have gone back,
            but there were new ones. So these are gone, too.
        moved (`int`): How many build directories stay aside that were moved by mistake:
            their names are taken, and nothing shows that their jobs have ended.
    """

    deleted: tuple[StoreFile, ...] = ()
    back: int = 0
    replaced: tuple[StoreFile, ...] = ()
    moved: int = 0


class UnsettledError(Exception):
    """
    Files are still set aside, or may be, because the step that ends that failed. Its
    cause is what failed first, if anything else did.

    Attributes:
        collected ([`store_cleanup.Collected`] | None): What became of the others, or
            `None` when nobody knows.
        aside (`int`): How many are, or may be.
        builds (`bool`): Whether nobody knows what became of build directories that should
            go back. One that has been replaced is deleted then.
    """

    def __init__(self, aside: int, collected: Collected | None = None, *, builds: bool = False):
        super().__init__("Files may still be set aside")
        self.aside = aside
        self.collected = collected
        self.builds = builds


class Steps:
    """
    How [`store_cleanup.collect`] runs its steps on the store. Here: at once.

    [`store_cleanup.StoreCleaner`] has its own, which takes turns.
    """

    def run[T](self, step: Callable[[], T]) -> T:
        return step()

    def deleted(self, files: Sequence[StoreFile]) -> None:
        """Told what was deleted, during the step that did."""

    def replaced(self, files: Sequence[StoreFile]) -> None:
        """Told after a step which build directories it deleted because there were new ones.
        They are in `deleted`, too."""


def collect(
    store: WheelStore,
    registry: PackageRegistry,
    platform_id: UUID,
    files: Sequence[StoreFile],
    *,
    before_delete: Callable[[Sequence[StoreFile]], None],
    steps: Steps | None = None,
    jobs: BuildJobs | None = None,
) -> Collected:
    """
    Deletes those of `files` that are unused.

    Args:
        files (`Sequence[StoreFile]`): Of one kind, as `survey` found them; at most
            [`wheel_store.ASIDE_FILES`].
        before_delete (`Callable`): Called with what will be deleted, right before that.
            If it raises, everything goes back and nothing is deleted.
        steps ([`store_cleanup.Steps`], *optional*): Runs each step on the store.
        jobs ([`store_cleanup.BuildJobs`], *optional*): Needed for directories of
            build jobs.

    Raises:
        [`store_cleanup.UnsettledError`]: If files may still be set aside.
        `Exception`: Whatever else failed. Nothing was deleted, and everything was put back.
            A [`wheel_store.WheelStoreError`] with the reason `too_young` says that the
            store hasn't been this Platform's for long enough to delete anything.
            But when `set_aside` got no answer, it may still be running and set files aside
            again.
    """
    steps = steps or Steps()
    kinds = {file.kind for file in files}
    known = {*_QUESTIONS, "builds"} if jobs is not None else {*_QUESTIONS}
    if len(files) > ASIDE_FILES or len(kinds) > 1 or not kinds <= known:
        raise ValueError("Too many files, or not of one kind that can be collected")
    unused = _unused(registry, platform_id, files, jobs)
    # A build may use a file with another link, and deleting it would free nothing.
    chosen = [file for file in files if file.path in unused and file.links == 1]
    if not chosen:
        return Collected()
    token = new_token()
    doomed: list[StoreFile] = []
    try:
        taken = steps.run(lambda: store.set_aside(chosen, token))
        aside = [file for file, is_aside in zip(chosen, taken, strict=True) if is_aside]
        if not aside:
            return Collected()
        # A new transaction, which starts only now.
        unused = _unused(registry, platform_id, aside, jobs)
        doomed = [file for file in aside if file.path in unused]
        if doomed:
            before_delete(doomed)
    except BaseException as error:
        if not (isinstance(error, WheelStoreError) and error.reason in _NOTHING_DONE):
            # Also those that were not said to be aside: there may be no answer at all.
            back = [(aside_path(file.path, token), False) for file in chosen]
            _settle(store, steps, chosen, back, error)
        raise
    paths = {file.path for file in doomed}
    asides = [(aside_path(file.path, token), file.path in paths) for file in aside]
    return _settle(store, steps, aside, asides)


def settle_leftovers(
    store: WheelStore,
    registry: PackageRegistry,
    platform_id: UUID,
    *,
    before_delete: Callable[[Sequence[StoreFile]], None],
    steps: Steps | None = None,
    jobs: BuildJobs | None = None,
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
    steps = steps or Steps()
    found: Survey = steps.run(lambda: store.survey("aside"))
    if not found.files:
        return Collected()
    unused = _unused(registry, platform_id, found.files, jobs)
    doomed = [file for file in found.files if file.path in unused and file.links == 1]
    if doomed:
        before_delete(doomed)
    paths = {file.path for file in doomed}
    asides = [(file.path, file.path in paths) for file in found.files]
    return _settle(store, steps, found.files, asides)


def _unused(
    registry: PackageRegistry,
    platform_id: UUID,
    files: Sequence[StoreFile],
    jobs: BuildJobs | None,
) -> frozenset[str]:
    """The paths of the files that no run needs, as the database and Slurm say now. It is
    the same question before and after they are set aside."""
    unused: set[str] = set()
    builds = [file for file in files if file.kind == "builds"]
    if builds and jobs is not None:
        states = jobs.states(file.job for file in builds)
        unused.update(file.path for file in builds if states.get(file.job) == "ended")
    for kind in {file.kind for file in files} - {"builds"}:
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
    steps: Steps,
    files: Sequence[StoreFile],
    asides: list[tuple[str, bool]],
    error: BaseException | None = None,
) -> Collected:
    """`asides` says for each of `files` where it is and whether to delete it."""

    def step() -> tuple[str, ...]:
        ends = store.settle(asides)
        steps.deleted(_ended(files, ends, "deleted", "replaced"))
        return ends

    try:
        ends = steps.run(step)
    except InfrastructureError as failure:
        logger.error("Files of the wheel store may still be set aside files=%s", len(asides))
        builds = any(
            file.kind == "builds" and not delete
            for file, (_, delete) in zip(files, asides, strict=True)
        )
        raise UnsettledError(len(asides), builds=builds) from (error or failure)
    replaced = _ended(files, ends, "replaced")
    if replaced:
        steps.replaced(replaced)  # Here, so that it is told whatever failed before or after.
    done = Collected(
        _ended(files, ends, "deleted"), ends.count("back"), replaced, ends.count("moved")
    )
    if aside := ends.count("aside"):
        logger.error("Files of the wheel store are still set aside files=%s", aside)
        raise UnsettledError(aside, done) from error
    return done


def _ended(files: Sequence[StoreFile], ends: Sequence[str], *how: str) -> tuple[StoreFile, ...]:
    return tuple(file for file, end in zip(files, ends, strict=True) if end in how)


class _Closed(Exception):
    """The Controller stops. Ends a pass between two groups of files."""


class _NobodyWaits(Exception):
    """The runs that files were chosen for are cancelled. The files went back."""


class _Failed(Exception):
    """A pass can't go on. The log says why already."""


@dataclass
class _Request:
    """
    A download that waits for room.

    Attributes:
        run (`object`): Which one, for [`package_download.Space`]. It also tells two that
            need the same apart.
        needed (`int`): What it still has to download.
        goal (`int`): Enough for it once `StoreCleaner` has freed so many bytes in all, if
            no other run gets any.
        freed (`int`): What it had freed when the download asked, or when the pass began
            to delete files for the runs that wait.
        answer (`str` | None): Of the pass that ended meanwhile.
    """

    run: object
    needed: int
    goal: int
    freed: int
    answer: Room | None = None


class StoreCleaner(Steps):
    """
    Cleans one Platform's wheel store, on a thread of its own: once a day, and when a
    download needs room. One pass runs at a time. Another Controller's can run beside it.

    A pass first settles what an earlier one left, and deletes the directories of build
    jobs that have ended. For room it then deletes the partial files that no run needs
    and, as long as that isn't enough, the wheels, those unused for longest first. Both go
    only when that helps a run that waits.

    Args:
        store ([`wheel_store.WheelStore`]): The store.
        registry ([`db.packages.PackageRegistry`]): Knows what is in use.
        platform_id (`UUID`): The catalog Platform.
        turns ([`package_download.Turns`]), space ([`package_download.Space`]): Those of the
            Platform's downloads. Each step takes a turn of its own, so downloads go on
            between them.
        audit ([`package_audit.CleanupAudit`]): Has to say yes before anything is deleted.
            One exception is only recorded afterwards: a build's directory that should go
            back, but there is a new one. Only the script on the login node sees that.
        jobs ([`store_cleanup.BuildJobs`], *optional*): Knows which build jobs have ended.
            Without it their directories stay.
        clock (`Callable`): Replaced only in tests.
    """

    def __init__(
        self,
        store: WheelStore,
        registry: PackageRegistry,
        platform_id: UUID,
        turns: Turns,
        space: Space,
        audit: CleanupAudit,
        jobs: BuildJobs | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.store = store
        self.registry = registry
        self.platform_id = platform_id
        self.turns = turns
        self.space = space
        self.audit = audit
        self.jobs = jobs
        self.clock = clock
        self._changed = threading.Condition()
        # All of these only with the lock held.
        self._closed = False
        self._requests: list[_Request] = []
        self._freed = 0
        self._helped: list[_Request] = []
        """Those that the pass has made room for."""
        self._left_out: list[_Request] = []
        """Those that don't fit beside them, whatever is deleted."""
        self._chosen: list[_Request] = []
        """Those that the next files are for."""
        self._nothing: _Nothing | None = None
        # Only the thread that runs the pass has these.
        self._began = 0.0
        self._stuck = 0
        self._building = False
        """Whether build directories stay that may soon be deletable."""
        self._outcomes: set[str] = set()

    def start(self) -> None:
        threading.Thread(target=self._serve, name="nest-store-cleanup", daemon=True).start()

    def close(self) -> None:
        """Ends the pass after its current files. Doesn't wait for it."""
        with self._changed:
            self._closed = True
            self._changed.notify_all()

    # For downloads ----------------------------------------------------------------

    def make_room(
        self, run: object, short: int, needed: int, wanted: Callable[[float], bool]
    ) -> Room:
        """
        Asks for more room, and waits for the pass that answers. Runs that ask while one
        runs share it, and it makes room for all of them as far as that goes. That room is
        kept for them until they look again. To the others, `freed` only says that
        something was deleted.

        Never call it during a turn: the pass takes turns, and would wait for this one.

        Args:
            run (`object`): As for [`package_download.Space.admit`].
            short (`int`): How many bytes are missing.
            needed (`int`): How many the run still has to download. The rest of them has
                room, but another run that waits may count on the same.
            wanted (`Callable`): As for [`package_download.PackageDownloader.run`].

        Raises:
            [`package_download.DownloadStopped`]: When nobody waits for the download any
                more. The pass goes on.
        """
        if self._still_nothing(short):
            return "nothing"
        with self._changed:
            request = _Request(run, needed, self._freed + short, self._freed)
            self._requests.append(request)
            self._changed.notify_all()
        try:
            while True:
                if not wanted(PAUSE_AGE):
                    raise DownloadStopped
                with self._changed:
                    if request.answer is not None:
                        return request.answer
                    if self._closed:
                        raise DownloadStopped
                    self._changed.wait(1.0)
        finally:
            with self._changed:
                if request in self._requests:
                    self._requests.remove(request)

    def _still_nothing(self, short: int) -> bool:
        """
        Whether the last pass that couldn't make enough room answers this run too.

        A run that has ended since may have left a partial file. Only the database says
        when: a run that fails gives its room back first, and the file is unused only once
        the attempt is final. Another Controller's run counts as well.
        """
        with self._changed:
            last = self._nothing
        if last is None or short <= last.possible:
            return False
        now = self.clock()
        if now - last.ended >= NOTHING_SECONDS:
            return False
        try:
            return not self.registry.ended_since(self.platform_id, now - last.began)
        except DatabaseError:
            return False  # The pass finds out whether the database is away.

    # The thread -------------------------------------------------------------------

    def _serve(self) -> None:
        due = self.clock() + FIRST
        while True:
            with self._changed:
                while not (self._closed or self._requests or self.clock() >= due):
                    self._changed.wait(min(due - self.clock(), 60.0))
                if self._closed:
                    return
                # Runs that keep asking must not put the daily pass off. Those that wait get
                # their answer from the pass after it.
                daily = self.clock() >= due
            if daily:
                due = self.clock() + EVERY
            self.clean(room=not daily)

    def clean(self, *, room: bool) -> None:
        """
        One pass. Never raises.

        Args:
            room (`bool`): For the downloads that wait, instead of the daily one.
        """
        self._began = self.clock()
        self._stuck = 0
        self._outcomes = set()
        possible: int | None = 0
        if self.jobs is not None:
            self.jobs.begin()
        try:
            moved = self._settle_all()
            if moved and not room:
                logger.warning(
                    "Build directories that were moved by mistake stay aside in the wheel "
                    "store until their jobs have ended directories=%s",
                    moved,
                )
            if room:
                self._collect_builds("space")
                with self._changed:
                    # Builds go whether or not that is enough for a run. What they freed only
                    # counts for one that needs no more.
                    for request in self._requests:
                        request.freed = self._freed
                possible = self._make_room()
            else:
                self._sweep()
                self._collect_builds("ended")
                old = [file for file in self._unused("partial") if file.age >= PARTIAL_AGE]
                self._collect_all(old, "age")
                self._collect_all(self._unused("lists"), "age")
        except _Closed:
            return
        except WheelStoreError as error:
            what = error.fields.get("what")
            if error.reason == "too_young":
                logger.info("The wheel store is not cleaned yet: it is too new")
            elif error.reason == "missing" and what in ("store", "marker"):
                logger.info("The wheel store is not cleaned: there is none yet")
            else:
                logger.error("Cleaning the wheel store failed reason=%s", error)
                possible = None
        except _Failed:
            possible = None
        except (DatabaseError, InfrastructureError) as error:
            logger.error("Cleaning the wheel store failed error=%s", type(error).__name__)
            possible = None
        except Exception:
            logger.exception("Cleaning the wheel store failed")
            possible = None
        if possible is None:
            self._outcomes.add("failed")
        for outcome in sorted(self._outcomes):
            signals.emit("wheel_store_gc", outcome=outcome)
        if room:
            self._answer(possible)

    def _answer(self, possible: int | None) -> None:
        """Tells every run that waits. `possible` is what could still be freed; `None`
        after a failure."""
        with self._changed:
            helped = [request for request in self._helped if request in self._requests]
            left_out = self._left_out if helped else []
            if len(helped) < len(self._helped) and possible is not None and self._unsure():
                # Only the room of those that are cancelled is there for others. One that
                # needs what could still be deleted, too, looks again and asks for it.
                helped, _ = self._fit(0, helped)
                fit, _ = self._fit(possible, helped)
                left_out = [request for request in self._requests if request not in fit]
            for request in helped:
                # Otherwise one that needs more could take the room of several.
                self.space.promise(request.run, request.needed)
            self._helped, self._left_out = [], []
            waiting = self._requests
            for request in list(waiting):
                beyond = possible is not None and (
                    request.goal - self._freed > possible or request in left_out
                )
                if beyond and self._unsure():
                    # Before the next one: what was deleted for another run says nothing
                    # about this one.
                    request.answer = "unsure"
                elif self._freed > request.freed or self._freed >= request.goal:
                    request.answer = "freed"
                elif possible is None:
                    request.answer = "failed"
                elif request.goal - self._freed > possible:
                    request.answer = "nothing"
                    self._nothing = (
                        None if self._building else _Nothing(self._began, self.clock(), possible)
                    )
                else:
                    continue  # It came when this pass was over: the next one is for it.
                waiting.remove(request)
            self._changed.notify_all()

    def _unsure(self) -> bool:
        """Whether ended builds may still take room: Slurm didn't say."""
        return self.jobs is not None and self.jobs.silent

    # What a pass does -------------------------------------------------------------

    def _settle_all(self) -> int:
        """What earlier passes left aside, also another Controller's. Returns how many
        build directories stay that were moved by mistake."""
        while True:
            self._check_open()
            done = self._settled(
                lambda before: settle_leftovers(
                    self.store,
                    self.registry,
                    self.platform_id,
                    before_delete=before,
                    steps=self,
                    jobs=self.jobs,
                ),
                "leftovers",
            )
            # The files that stay are found again each time.
            if not (done.deleted or done.back or done.replaced):
                return done.moved
            self._stuck = 0

    def _sweep(self) -> None:
        self._check_open()
        self.audit.collecting("leftovers", ())

        def step() -> Swept:
            swept = self.store.sweep()
            self._gained(swept.bytes, ())
            return swept

        try:
            swept = self.run(step)
        except InfrastructureError as error:
            nothing = isinstance(error, WheelStoreError) and error.reason in _NOTHING_DONE
            self.audit.collected("leftovers", () if nothing else None)
            raise
        self.audit.collected("leftovers", {"leftovers": (swept.removed, swept.bytes)})
        if swept.removed:
            self._outcomes.add("removed")
        if swept.kept:
            logger.warning(
                "Claims of the wheel store can't be removed: something else is in them claims=%s",
                swept.kept,
            )

    def _unused(self, kind: str) -> list[StoreFile]:
        """The files of a kind that may go now, those unused for longest first. A partial
        file's age is that of its last bytes."""
        files = self._survey(kind)
        ask, may_go = _QUESTIONS[kind]
        unused: list[tuple[timedelta, StoreFile]] = []
        for start in range(0, len(files), SURVEY_FILES):
            group = files[start : start + SURVEY_FILES]
            use = ask(self.registry, self.platform_id, {file.sha256 for file in group})
            for file in group:
                found_use = use.get(file.sha256)
                if may_go(found_use):
                    known = found_use is not None and kind != "partial"
                    unused.append((found_use.idle if known else file.age, file))
        return [file for _, file in sorted(unused, key=lambda item: item[0], reverse=True)]

    def _collect_builds(self, reason: str) -> None:
        """Deletes the directories of build jobs that have ended, as far as Slurm answers in
        time. The daily pass also says how many stay although nothing shows that they are
        needed.

        They go even when that helps no run, so `_check_wanted` isn't asked: nobody can use
        the directory of a job that has ended, and the daily pass deletes it anyway.
        """
        if self.jobs is None:
            return
        builds = self._survey("builds")
        unclear: list[StoreFile] = []
        waiting = 0
        for start in range(0, len(builds), JOBS_ASKED):
            group = builds[start : start + JOBS_ASKED]
            states = self.jobs.look(file.job for file in group)
            unclear += [
                file for file in group if states.get(file.job) == "unclear" and file.age >= IDLE
            ]
            ended = [file for file in group if states.get(file.job) == "ended"]
            # Also those that stay although they had ended: Slurm may have started the job
            # again since, or say nothing now.
            waiting += len(group) - self._collect_all(ended, reason)
        # A cancelled run's job may end only later, or accounting may be late.
        self._building = waiting > len(unclear)
        if reason == "ended" and unclear:
            logger.warning(
                "Build directories stay in the wheel store: it isn't clear that their jobs "
                "have ended directories=%s bytes=%s",
                len(unclear),
                sum(file.disk for file in unclear),
            )

    def _survey(self, kind: str) -> list[StoreFile]:
        """All files of a kind that have no other link."""
        files: list[StoreFile] = []
        after = ""
        while True:
            self._check_open()
            last = after
            found = self.run(lambda last=last: self.store.survey(kind, after=last))
            files += [file for file in found.files if file.links == 1]
            if not found.more or not found.files:
                break
            after = found.files[-1].path
        return files

    def _collect_all(self, files: Sequence[StoreFile], reason: str) -> int:
        """Returns how many were deleted."""
        return sum(
            len(self._collect(files[start : start + ASIDE_FILES], reason).deleted)
            for start in range(0, len(files), ASIDE_FILES)
        )

    def _make_room(self) -> int:
        """Deletes unused files until there is room for as many of the runs that wait as can
        get it: the partial ones first. Returns how many bytes of unused files are left."""
        put_backs = 0
        files = self._unused("partial") + self._unused("wheels")
        left = sum(file.disk for file in files)
        while (missing := self._missing(left)) > 0:
            group: list[StoreFile] = []
            while files and len(group) < ASIDE_FILES and missing > 0:
                if group and files[0].kind != group[0].kind:
                    break
                group.append(files.pop(0))
                missing -= group[-1].disk
            try:
                self._collect(group, "space", self._check_wanted)
            except _NobodyWaits:
                files[:0] = group
                put_backs += 1
                if put_backs == PUT_BACKS:
                    break
            else:
                left -= sum(file.disk for file in group)
        return left

    def _check_wanted(self) -> None:
        """Another run that waits doesn't count: it may need fewer files, or be beyond
        help."""
        with self._changed:
            if not any(request in self._requests for request in self._chosen):
                raise _NobodyWaits

    def _missing(self, left: int) -> int:
        """
        What to free for the runs that wait now, when `left` bytes can be. If that isn't
        enough for all, for as many as possible, those that need least first. The others
        don't count: deleting files for them would help nobody.

        A wheel that two of them need counts twice, which costs at most some old wheels.
        """
        with self._changed:
            helped, goal = self._fit(left)
            self._chosen = helped
            self._helped = helped if goal <= self._freed else []
            self._left_out = [request for request in self._requests if request not in helped]
            return goal - self._freed

    def _fit(self, left: int, first: Sequence[_Request] = ()) -> tuple[list[_Request], int]:
        """The runs that all get their room when `left` more bytes are freed, and what has to
        be freed for them in all. Those in `first` come before the others, then those that
        need least. The lock is held."""
        goal = needed = 0
        spare: int | None = None
        fit: list[_Request] = []
        for request in sorted(self._requests, key=lambda r: (r not in first, r.needed)):
            # Each of them counted on the same room that is there already.
            own = request.needed - request.goal
            least = own if spare is None else min(spare, own)
            if needed + request.needed - least <= self._freed + left:
                needed, spare = needed + request.needed, least
                goal = needed - spare
                fit.append(request)
        return fit, goal

    def _collect(
        self,
        files: Sequence[StoreFile],
        reason: str,
        check: Callable[[], None] = lambda: None,
    ) -> Collected:
        """`check` is called right before anything is deleted, and may raise."""
        self._check_open()

        def work(before: Callable[[Sequence[StoreFile]], None]) -> Collected:
            def checked(doomed: Sequence[StoreFile]) -> None:
                check()
                before(doomed)

            return collect(
                self.store,
                self.registry,
                self.platform_id,
                files,
                before_delete=checked,
                steps=self,
                jobs=self.jobs,
            )

        return self._settled(work, reason)

    def _settled(
        self,
        work: Callable[[Callable[[Sequence[StoreFile]], None]], Collected],
        reason: str,
    ) -> Collected:
        """Runs `work` with its audit records. A few files that stay aside don't end the
        pass."""
        said = False

        def before(files: Sequence[StoreFile]) -> None:
            nonlocal said
            self.audit.collecting(reason, files)
            said = True

        stuck: UnsettledError | None = None
        try:
            done: Collected | None = work(before)
        except UnsettledError as error:
            stuck, done = error, error.collected
        if said:
            self.audit.collected(reason, None if done is None else done.deleted)
        elif stuck is not None and stuck.builds:
            # Nothing was announced, but an old directory may be gone. See `replaced`.
            self.audit.collected("ended", None)
        if done is not None:
            if done.deleted:
                self._outcomes.add("removed")
            if done.back:
                self._outcomes.add("put_back")
        if stuck is not None:
            self._stuck += stuck.aside
            self._outcomes.add("kept")
            cause = stuck.__cause__
            if cause is not None:
                logger.error("Cleaning the wheel store failed error=%s", type(cause).__name__)
            # With a cause, something failed before that, and what is aside is unclear.
            if done is None or cause is not None or self._stuck > STUCK_FILES:
                raise _Failed from stuck
        assert done is not None
        return done

    def _check_open(self) -> None:
        with self._changed:
            if self._closed:
                raise _Closed

    # Steps ------------------------------------------------------------------------

    def run[T](self, step: Callable[[], T]) -> T:
        """A step in a turn of its own. Also when the Controller stops: what is aside
        should still go back."""
        for _ in range(BUSY_TRIES - 1):
            try:
                with self.turns.turn(lambda age: True):
                    return step()
            except WheelStoreError as error:
                if error.reason != "busy":
                    raise
            with self._changed:
                self._changed.wait_for(lambda: self._closed, BUSY_PAUSE)
        with self.turns.turn(lambda age: True):
            return step()

    def deleted(self, files: Sequence[StoreFile]) -> None:
        self._gained(sum(file.disk for file in files), files)

    def replaced(self, files: Sequence[StoreFile]) -> None:
        # It couldn't be announced: it was decided on the login node. If the log fails now,
        # it says so itself, and the directories are gone all the same.
        self.audit.collected("ended", files)
        self._outcomes.add("removed")
        logger.info(
            "Old build directories were deleted instead of put back: there are new ones "
            "directories=%s bytes=%s",
            len(files),
            sum(file.disk for file in files),
        )

    def _gained(self, bytes: int, files: Sequence[StoreFile]) -> None:
        self.space.removed(bytes, files)
        with self._changed:
            self._freed += bytes
