"""
Connects runs to the shared preparations of a Platform with a wheel store (#435 Phase 2).
On any other Platform nothing here is created.

A run goes through [`package_runs.PackageRun`]:

1. **Before admission**, for an authorized call only: join the preparation of its
   environment and check it. Whatever refuses the run here costs no attempt.
2. **Admitted**: the run waits. A blocking call waits on the thread it has anyway, a
   detached run as an entry in memory, without a thread.
3. **The wait is over**: the run goes on when its environment is ready, or builds it for
   all who wait. Then it is submitted like any other run.

The run's own reservation, cancellation and recovery are those of any attempt that is
still `submitting`.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Collection, Hashable, Mapping
from datetime import datetime
from pathlib import PurePosixPath
from typing import Self

import grpc

from ._logging import get_logger
from .admission import (
    Admission,
    AdmissionRefusedError,
    BuildSlot,
    RegistryAdmission,
    SubmissionFencedError,
    SubmissionRequest,
)
from .authz.policy import Principal
from .authz.workload import ServiceCaller, actor_fields
from .backends.slurm import environment_id
from .config import AUTO_PARTITION
from .db.connection import DatabaseError
from .db.executions import ExecutionRegistryError
from .db.packages import PackageRegistry
from .detached import DetachedRunner
from .environment_checks import EnvironmentChecks, Review
from .errors import InfrastructureError, SlurmJobError
from .package_audit import CleanupAudit, DownloadAudit, Requester
from .package_download import PackageDownloader, Space, Turns
from .package_errors import (
    build_error,
    check_error,
    outcome_error,
    waited_error,
    waiting_full_error,
)
from .rpc_guard import TokenBuckets
from .scratch import Rebuildable
from .shared_preparation import (
    DownloadSlots,
    Key,
    Member,
    MemberDropped,
    Outcome,
    Preparations,
    Times,
    TooManyStarts,
    WaitingFull,
)
from .store_cleanup import BuildJobs, StoreCleaner
from .wheel_selection import SelectionError, Wheel, WheelSelector
from .wheel_store import WheelStore, build_end

__all__ = [
    "ControllerStoppingError",
    "EnvironmentGoneError",
    "PackageRun",
    "PackageRuns",
    "preparation_key",
]

logger = get_logger(__name__)

CHECK_SECONDS = 10.0
"""For the login node's answer before admission. Without one the run is admitted and
checked later."""

DETACHED_THREADS = 4
"""Most of the detached runner's threads that runs from a shared preparation use at once,
so that other runs get one too."""

_POLL = 1.0
_LOGIN_NODE = ""
"""The architecture in a [`shared_preparation.Key`] when the inventory doesn't describe it:
the login node's."""


def preparation_key(files: tuple[bytes, bytes], architecture: str) -> Key:
    """
    What runs must have in common to share one readiness check, download and build. The
    only place that makes a key.

    Args:
        files (`tuple[bytes, bytes]`): The request's `pyproject.toml` and `uv.lock`, the
            same bytes that [`shared_preparation.Preparations.join`] gets and the build
            stages. The key has a hash over both, byte for byte.
        architecture (`str`): Of the compute nodes, as the Platform's inventory says, or
            empty for the login node's. Never text from the caller.

    What else goes into a build:

    - The same for the whole process: the work directory and its image (with Python and
      uv), `COMPUTE_NETWORK`, the store, the link mode, the container program, the allowed
      hosts, and the packages the worker supplies.
    - Not part of the environment: the partition and account a build job runs with. Only
      the partition's architecture matters, and that is in the key.

    An operator can replace the image while the Controller runs. Every run therefore looks
    for the runtime of the current image again before it is submitted.
    """
    return Key(environment_id(*files), architecture)


class ControllerStoppingError(Exception):
    """The Controller stops. Nothing was submitted, and recovery settles the attempt."""

    def __init__(self) -> None:
        super().__init__("The Controller is stopping; nothing was submitted")


class EnvironmentGoneError(Exception):
    """The run's environment was ready before its admission, and is gone since. Nothing was
    submitted: call [`package_runs.PackageRun.admitted`] again, and wait again."""

    def __init__(self) -> None:
        super().__init__("The environment that was ready is gone")


class PackageRun:
    """
    One run with an environment. A context manager: every way out leaves the shared
    preparation.
    """

    def __init__(
        self, owner: PackageRuns, files: tuple[bytes, bytes], principal: Hashable, size: int
    ):
        self._owner = owner
        self._files = files
        self._principal = principal
        self._size = size
        self._key: Key | None = None
        self._member: Member | None = None
        self._admission: Admission | None = None
        self._since = 0.0
        self._list: str | None = None
        self._gone = False
        self.ready = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.leave()

    def leave(self) -> None:
        """The run needs the shared preparation no more. A second call does nothing."""
        self._owner._forget(self)
        if self._member is not None:
            self._member.leave()

    @property
    def waits(self) -> bool:
        """Whether the run has to wait after its admission."""
        return not self.ready

    # Before admission -------------------------------------------------------------------

    def check(self, request: SubmissionRequest) -> None:
        """
        Refuses the run if its packages can't be provided, or not now. Only for a call that
        is authorized: it can run SSH commands.

        Raises:
            [`package_errors.PackageError`]: The refusal.
            [`admission.AdmissionRefusedError`]: If the caller starts too many preparations.
            [`package_runs.ControllerStoppingError`]
        """
        self._join(self._owner._expected_architecture(request), limited=True)
        assert self._member is not None
        try:
            found = self._member.check(self._owner.check_seconds)
        except MemberDropped:
            return  # Joins again once it is admitted.
        if found.state == "closed":
            raise ControllerStoppingError
        error = check_error(found)
        if error is not None:
            raise error
        if found.state == "ready":
            self.ready = True
            self._member.leave()

    def _join(self, architecture: str, *, limited: bool = False, fresh: bool = False) -> None:
        owner = self._owner
        if self._member is not None:
            self._member.leave()
        self._key = preparation_key(self._files, architecture)
        try:
            self._member = owner.preparations.join(
                self._key,
                self._files,
                self._principal,
                size=self._size,
                may_start=owner._may_start if limited else None,
                fresh=fresh,
            )
        except WaitingFull:
            raise waiting_full_error() from None
        except TooManyStarts:
            raise AdmissionRefusedError(
                "limit_submissions_per_minute",
                "You are starting runs with new environments too quickly; nothing was "
                "submitted, retry shortly",
                grpc.StatusCode.RESOURCE_EXHAUSTED,
            ) from None

    # After admission ----------------------------------------------------------------------

    def admitted(self, admission: Admission, principal: Principal | ServiceCaller) -> None:
        """
        The run is admitted. It waits from now on, unless its environment is ready. Once
        more after an [`package_runs.EnvironmentGoneError`]: then it always waits.

        Raises:
            [`package_errors.PackageError`]: If too many runs wait. The caller records it.
        """
        self._admission = admission
        # Only admission knows the partition for certain.
        architecture = self._owner.admission.cache_architecture(admission.partition) or _LOGIN_NODE
        if self._gone or self._key is None or self._key.architecture != architecture:
            self.ready = False
            self._since = 0.0
            self._join(architecture, fresh=self._gone)
        elif self.ready:
            return
        who = _requester(admission, principal)
        self._owner._remember(self)
        assert self._member is not None
        try:
            self._member.admitted(admission.attempt.id, who)
        except MemberDropped:
            self._join(architecture)
            self._member.admitted(admission.attempt.id, who)

    def wait(self, check: Callable[[str], None], until: float) -> BuildSlot:
        """
        Blocks until the run can go on.

        Args:
            check (`Callable`): Raises when the client is gone.
            until (`float`): [`package_runs.PackageRuns.blocking_deadline`].

        Raises:
            As [`package_runs.PackageRun.proceed`].
        """
        owner = self._owner
        if self.ready:
            return BuildSlot(None)
        assert self._member is not None
        while (slot := self.proceed()) is None:
            check("its packages were ready")
            if owner.clock() >= until:
                started = self._member.progress() is not None
                raise waited_error(owner.blocking_seconds, kept=started)
            if self._member.outcome is None:
                self._member.wait(_POLL)
            else:
                time.sleep(_POLL)  # For a build slot, or the database.
        return slot

    def proceed(self, start: bool = True) -> BuildSlot | None:
        """
        Whether the run can go on now, without waiting for it.

        Args:
            start (`bool`): Whether it could be started now. If not, only a wait that ended
                otherwise is told.

        Returns:
            `BuildSlot | None`: The slot the run needs from now on (none for a ready
                environment), or `None` to ask again.

        Raises:
            [`package_errors.PackageError`]: The packages can't be provided.
            [`admission.SubmissionFencedError`]: The run was cancelled or settled.
            [`package_runs.ControllerStoppingError`]
        """
        owner, member = self._owner, self._member
        assert member is not None
        outcome = member.outcome
        if owner.preparations.closed or (outcome is not None and outcome.state == "closed"):
            raise ControllerStoppingError
        if member.gone or (outcome is not None and outcome.state == "lost"):
            raise self._stopped()
        if outcome is None:
            return None
        if outcome.state == "failed":
            raise self._error(outcome)
        build = outcome.state == "build"
        if not self._since:
            self._since = owner.clock()
        if build and owner.clock() - self._since > owner.times.build:
            raise self._error(Outcome("failed", "build_wait_timeout"))
        if not start:
            return None
        slot = BuildSlot(None)
        if build:
            try:
                slot = owner.admission.environment_slot()
            except AdmissionRefusedError:
                return None
        try:
            alive = member.confirm()
        except BaseException:
            slot.release()
            raise
        if not alive:
            slot.release()
            if alive is None:
                return None
            if owner.preparations.closed:
                raise ControllerStoppingError
            raise self._stopped()
        if build:
            self._list = outcome.list_sha256
        return slot

    def _error(self, outcome: Outcome) -> InfrastructureError:
        assert self._member is not None
        return outcome_error(
            outcome, self._member.wheels(), download_timeout=self._owner.times.download
        )

    def _stopped(self) -> Exception:
        """Why the attempt may submit nothing, by its row."""
        assert self._admission is not None
        try:
            stopped = self._owner.admission.stopped(self._admission, "its packages were ready")
        except DatabaseError, ExecutionRegistryError:
            stopped = None
        # Still waiting by its row: the database was away for too long.
        return stopped or self._error(Outcome("failed", "database"))

    # The build ----------------------------------------------------------------------------

    @property
    def wheel_store(self) -> tuple[str, str] | None:
        """The build's two arguments, or `None` for a run that doesn't build."""
        return None if self._list is None else (self._owner.store_path, self._list)

    def before_build(self) -> None:
        """
        Raises for a run whose environment was ready and that finds none, because it was
        removed since: only a run with a list and a build slot builds.

        That can happen once, between the look before admission and the run's record. From
        then on, environment GC knows that the run needs it. A run whose download has a
        record was admitted before anybody looked.

        Raises:
            [`package_runs.EnvironmentGoneError`]: The first time.
            [`package_errors.PackageError`]: Afterwards.
        """
        if self._list is not None:
            return
        logger.warning(
            "A ready environment is gone key=%s execution_id=%s",
            self._key,
            self._admission.execution_id if self._admission is not None else None,
        )
        assert self._member is not None
        if self._gone or self._member.recorded:
            raise self._error(Outcome("failed", "internal"))
        self._gone = True
        raise EnvironmentGoneError

    def built(self) -> None:
        """The environment is ready, for every run that waits for it."""
        if self._list is not None and self._member is not None:
            self._member.built("ready")
        self.leave()

    def build_failed(self, error: Exception) -> Exception:
        """
        Tells the others what this run's failed preparation means for them.

        Returns:
            `Exception`: The error for this run: a fixed message when the store is the
                reason, else `error`.
        """
        if self._list is None or self._member is None:
            return error
        result, damaged, found = "own_failure", False, None
        if isinstance(error, SlurmJobError):
            result, damaged = build_end(error.slurm_state, error.exit_code)
            assert self._admission is not None
            found = build_error(
                error.exit_code, job_id=error.job_id, execution_id=self._admission.execution_id
            )
        if damaged:
            self._owner._mark(self._list)  # Before another run can use the store.
        self._member.built(result)
        if found is not None:
            logger.error("Environment build failed on the wheel store error=%s", error)
        return found or error

    def submitted(self) -> None:
        """
        The run's `sbatch` succeeded and is recorded. If its environment was ready before
        admission, nobody has looked at its packages: whether it could be built again is
        then found out in the background. Never raises or waits.
        """
        if self.ready and self._admission is not None and self._key is not None:
            self._owner.checks.offer(self._admission.attempt.id, self._files, self._key)


class _Entry:
    """A detached run that waits, with what starts or ends it."""

    def __init__(
        self,
        run: PackageRun,
        task: Callable[[BuildSlot], None],
        failed: Callable[[Exception], None],
    ):
        self.run = run
        self.task = task
        self.failed = failed


class PackageRuns:
    """
    The runs of one Controller on a Platform with a wheel store.

    Args:
        admission ([`admission.RegistryAdmission`]): Of that Platform.
        store ([`wheel_store.WheelStore`]): The store.
        selector ([`wheel_selection.WheelSelector`]): Chooses the wheels.
        background ([`wheel_selection.WheelSelector`]): Another one with the same settings,
            for [`package_runs.PackageRuns.checks`].
        downloads (`int`): Most package downloads at once.
        times ([`shared_preparation.Times`]): The limits of a wait.
        runner ([`detached.DetachedRunner`], *optional*): Prepares detached runs.
        check_seconds (`float`): For the check before admission.
        blocking_seconds (`float`, *optional*): How long a blocking call may wait, from its
            start. Unset is never shorter than the other limits together.
        clock (`Callable`): Replaced only in tests.
    """

    def __init__(
        self,
        admission: RegistryAdmission,
        store: WheelStore,
        selector: WheelSelector,
        *,
        background: WheelSelector,
        downloads: int,
        times: Times,
        runner: DetachedRunner | None = None,
        check_seconds: float = CHECK_SECONDS,
        blocking_seconds: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.admission = admission
        self.store_path = store.path
        self.times = times
        self.check_seconds = check_seconds
        self.blocking_seconds = (
            times.download + times.build if blocking_seconds is None else blocking_seconds
        )
        self.clock = clock
        self._selector = selector
        self._runner = runner
        self._registry = PackageRegistry(admission.registry.database)
        limits = admission.limits
        rate = limits.submissions_per_minute if limits is not None else 0
        self._starts = TokenBuckets(rate, burst=rate, clock=clock)
        self._login_architecture: str | None = None
        turns, space = Turns(), Space(store.max_store_bytes)
        self.cleaner = StoreCleaner(
            store,
            self._registry,
            admission.platform_id,
            turns,
            space,
            CleanupAudit(admission.audit, admission.platform_id),
            BuildJobs(self._registry, admission.backend, admission.platform_id),
        )
        downloader = PackageDownloader(
            store,
            self._registry,
            admission.platform_id,
            turns,
            space=space,
            make_room=self.cleaner.make_room,
        )
        self.preparations = Preparations(
            self._ready,
            self._select,
            downloader,
            self._registry,
            admission.platform_id,
            DownloadSlots(downloads),
            times,
            audit=DownloadAudit(admission.audit),
            clock=clock,
        )
        self.checks = EnvironmentChecks(
            self._registry, background, self._architecture, downloader.could_hold
        )
        self._lock = threading.Lock()
        self._runs: dict[int, PackageRun] = {}  # The admitted ones, by attempt.
        self._entries: list[_Entry] = []  # Detached runs whose wait is over, in order.
        self._active = 0
        self._wake = threading.Event()

    def start(self) -> None:
        """Starts the timer of the waiting runs, the thread that starts detached
        ones, the store's cleanup and the background check."""
        for name, target in (
            ("nest-package-timer", self.preparations.serve),
            ("nest-package-runs", self._serve),
        ):
            threading.Thread(target=target, name=name, daemon=True).start()
        self.cleaner.start()
        self.checks.start()

    def close(self) -> None:
        """Ends every wait and the background check. Waits for nothing that runs."""
        self.preparations.close()
        self._wake.set()
        self.cleaner.close()
        self.checks.close()

    def join(self, timeout: float) -> bool:
        """After [`package_runs.PackageRuns.close`]: waits for the background check's
        processes to end ([`environment_checks.EnvironmentChecks.join`])."""
        return self.checks.join(timeout)

    def run(
        self, files: tuple[bytes, bytes], principal: Principal | ServiceCaller, size: int
    ) -> PackageRun:
        """
        A new run's [`package_runs.PackageRun`]. Nothing is joined yet.

        Args:
            files (`tuple[bytes, bytes]`): The request's `pyproject.toml` and `uv.lock`,
                unchanged.
            size (`int`): Bytes of the whole request.
        """
        return PackageRun(self, files, _principal(principal), size)

    # Environment GC -------------------------------------------------------------------------

    def rebuildable(self, environment_ids: Collection[str]) -> Rebuildable | None:
        """
        Which of these environments could be built again if they were removed. Any doubt
        about one, also about where it was used, makes it unknown.

        Returns:
            [`scratch.Rebuildable`] | `None`: `None` if uv doesn't answer: then nothing is
                known about any of them.
        """
        try:
            policy = self.checks.policy()
        except SelectionError:
            return None
        uses = self._registry.environment_uses(
            self.admission.platform_id, environment_ids, policy=policy
        )
        found = Rebuildable()
        for env, use in uses.items():
            machines = {self._used_architecture(partition) for partition in use.partitions}
            results = {m: use.results.get(m, "unknown") for m in machines if m is not None}
            if "refused" in results.values():
                found.refused.add(env)
            elif None in machines:
                continue  # No check could change that.
            elif set(results.values()) == {"supported"}:
                found.supported.add(env)
            else:
                found.unchecked.update(
                    ((env, m), use.tried.get(m))
                    for m, result in results.items()
                    if result == "unknown" and m not in use.waits
                )
        return found

    def review(self, unchecked: Mapping[tuple[str, str], datetime | None]) -> None:
        """Has some of these [`scratch.Rebuildable.unchecked`] environments checked in the
        background: first those that never were, then those whose last try is oldest."""
        order = sorted(
            unchecked,
            key=lambda e: (
                (when := unchecked[e]) is not None,
                when.timestamp() if when else 0.0,
                e,
            ),
        )
        self.checks.review(
            self.admission.platform_id,
            [Review(*environment) for environment in order],
            self.admission.backend.environment_files,
        )

    def _used_architecture(self, partition: str | None) -> str | None:
        """The compute nodes' architecture in a partition that a run used, or `None` when
        the inventory doesn't say it (any more), or there is none. The login node's is no
        answer here: the run may have used another."""
        if partition is None:
            return None
        try:
            return self.admission.cache_architecture(partition)
        except ValueError:
            return None

    def blocking_deadline(self) -> float:
        """When a blocking call that starts now stops waiting for its packages. The one
        place that decides it."""
        return self.clock() + self.blocking_seconds

    def cancelled(self, attempt_id: int) -> None:
        """A run was cancelled before any `sbatch`: its wait ends at once."""
        with self._lock:
            run = self._runs.get(attempt_id)
        if run is not None:
            run.leave()
            self._wake.set()

    # Detached runs ------------------------------------------------------------------------

    def enqueue(
        self,
        run: PackageRun,
        task: Callable[[BuildSlot], None],
        failed: Callable[[Exception], None],
    ) -> None:
        """
        Starts an admitted detached run once its wait is over. It has no thread until then.

        Args:
            task (`Callable`): Prepares and submits the run, on a thread of the detached
                runner, and releases the slot it gets. Must record its own outcome, or
                enqueue the run again.
            failed (`Callable`): Records why the run ends instead. Neither is called when
                the Controller stops.
        """
        entry = _Entry(run, task, failed)

        def over(outcome: Outcome) -> None:
            with self._lock:
                self._entries.append(entry)
            self._wake.set()

        assert run._member is not None
        run._member.notify(over)

    def _serve(self) -> None:
        while not self.preparations.closed:
            with self._lock:
                waiting = bool(self._entries)
            self._wake.wait(_POLL if waiting else None)
            self._wake.clear()
            try:
                self.start_ready()
            except Exception:
                logger.exception("Starting the detached runs failed; it goes on")
                time.sleep(_POLL)

    def start_ready(self) -> None:
        """One look at every detached run whose wait is over. A run that can't start yet
        holds up no other."""
        with self._lock:
            entries = list(self._entries)
        for entry in entries:
            if self.preparations.closed:
                return
            try:
                started = self._start(entry)
            except ControllerStoppingError:
                return
            except Exception as error:
                if not isinstance(error, (InfrastructureError, SubmissionFencedError)):
                    logger.exception("A detached run could not be started")
                    error = entry.run._error(Outcome("failed", "internal"))
                self._drop(entry)
                try:
                    entry.failed(error)
                except Exception:
                    logger.exception("The end of a detached run could not be recorded")
                finally:
                    entry.run.leave()
            else:
                if started:
                    self._drop(entry)

    def _start(self, entry: _Entry) -> bool:
        runner = self._runner
        assert runner is not None
        with self._lock:
            free = self._active < DETACHED_THREADS
        if not free or not runner.reserve():
            entry.run.proceed(start=False)
            return False
        try:
            slot = entry.run.proceed()
        except BaseException:
            runner.release()
            raise
        if slot is None:
            runner.release()
            return False
        with self._lock:
            self._active += 1

        member = entry.run._member

        def work() -> None:
            try:
                entry.task(slot)
            finally:
                # Unless it waits again: see `EnvironmentGoneError`.
                if entry.run._member is member:
                    entry.run.leave()
                with self._lock:
                    self._active -= 1
                self._wake.set()

        try:
            runner.run(work)
        except RuntimeError:  # Shutting down: the slots go with the process.
            slot.release()
            runner.release()
            raise ControllerStoppingError from None
        return True

    def _drop(self, entry: _Entry) -> None:
        with self._lock:
            if entry in self._entries:
                self._entries.remove(entry)

    # For the runs ---------------------------------------------------------------------------

    def _remember(self, run: PackageRun) -> None:
        assert run._admission is not None
        with self._lock:
            self._runs[run._admission.attempt.id] = run

    def _forget(self, run: PackageRun) -> None:
        if run._admission is not None:
            with self._lock:
                self._runs.pop(run._admission.attempt.id, None)

    def _may_start(self, principal: Hashable) -> bool:
        return self._starts.allow(str(principal)) is None

    def _mark(self, list_sha256: str) -> None:
        try:
            self._registry.mark_list(self.admission.platform_id, list_sha256)
        except DatabaseError as error:
            # The next build with these wheels fails and marks them.
            logger.error("Cannot mark the wheels of a failed build error=%s", error)

    def _expected_architecture(self, request: SubmissionRequest) -> str:
        """What admission will most likely say. If it says something else, the run joins
        again then."""
        profile = self.admission.profile
        partition = request.partition
        if partition == AUTO_PARTITION:
            inventory = profile.gpu_types
            return (inventory.architecture if inventory is not None else None) or _LOGIN_NODE
        if partition is None and request.gpu == 0:
            partition = profile.shape.cpu_partition
        try:
            found = self.admission.cache_architecture(partition or profile.partition)
        except ValueError:
            found = None
        return found or _LOGIN_NODE

    # Callbacks of the shared preparations -----------------------------------------------------

    def _ready(self, key: Key, timeout: float | None) -> bool:
        backend = self.admission.backend
        workdir = backend.config.worker_workdir
        assert workdir is not None
        path = PurePosixPath(workdir) / "environments" / key.environment_id
        return backend.environment_ready(
            str(path), architecture=key.architecture or None, timeout=timeout
        )

    def _select(
        self, files: tuple[bytes, bytes], architecture: str, principal: Hashable
    ) -> tuple[Wheel, ...]:
        return self._selector.select(*files, self._architecture(architecture), user=principal)

    def _architecture(self, architecture: str) -> str:
        """The compute nodes' architecture for that of a [`shared_preparation.Key`]."""
        if architecture:
            return architecture
        if self._login_architecture is None:
            self._login_architecture = self.admission.backend.login_architecture()
        return self._login_architecture


def _principal(principal: Principal | ServiceCaller) -> Hashable:
    """Whom a download slot and a selection count for."""
    if isinstance(principal, ServiceCaller):
        return ("service", principal.service_principal_id)
    return ("user", principal.user_id)


def _requester(admission: Admission, principal: Principal | ServiceCaller) -> Requester:
    actor = actor_fields(principal)
    return Requester(
        admission.execution_id,
        admission.execution.project_id,
        actor["actor_user_id"],
        actor["session_id"],
        principal.service_principal_id if isinstance(principal, ServiceCaller) else None,
    )
