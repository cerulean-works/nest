"""
What a user is told when a Platform without a compute network can't provide a run's
packages (#435 Phase 2). Nothing uses this yet: a later change connects it to runs.

Every text is fixed and is made from a reason code, the wheels' SHA-256 hashes and **the
run's own lock**. Nothing from the login node, a build log or another run gets in, so a
message can't name a node, a path or whoever leads a shared preparation. The original
error stays in the Controller's log.
"""

from __future__ import annotations

from collections.abc import Iterable

import grpc

from .errors import InfrastructureError
from .shared_preparation import Check, LimitReached, Outcome
from .wheel_selection import SelectionError, UnsupportedPackagesError, Wheel
from .wheel_store import (
    BUILD_STORE_FULL_EXIT,
    BUILD_STORE_UNUSABLE_EXIT,
    BUILD_WHEELS_CHANGED_EXIT,
)

__all__ = [
    "PackageError",
    "build_error",
    "check_error",
    "outcome_error",
    "waited_error",
    "waiting_full_error",
]

_UNSUPPORTED = "unsupported_packages"
_FAILED = "package_download_failed"
_UNUSABLE = "package_store_unusable"
_FULL = "package_store_full"
_BUSY = "package_store_busy"
_TIMEOUT = "package_download_timeout"
_LIMIT = "limit_package_downloads"
_WAITING = "limit_waiting_runs"

_STATUS = {
    _UNSUPPORTED: grpc.StatusCode.FAILED_PRECONDITION,
    _FAILED: grpc.StatusCode.FAILED_PRECONDITION,
    _UNUSABLE: grpc.StatusCode.FAILED_PRECONDITION,
    _FULL: grpc.StatusCode.FAILED_PRECONDITION,
    _BUSY: grpc.StatusCode.RESOURCE_EXHAUSTED,
    _TIMEOUT: grpc.StatusCode.RESOURCE_EXHAUSTED,
    _LIMIT: grpc.StatusCode.RESOURCE_EXHAUSTED,
    _WAITING: grpc.StatusCode.RESOURCE_EXHAUSTED,
}
"""Every kind with its status. An SDK that doesn't know the kind shows the message of these
two. It would replace the message of `UNAVAILABLE`, `DEADLINE_EXCEEDED` or `INTERNAL` with
its own about the connection."""

_CONTINUE = "Run it again to continue where it stopped."

_MESSAGES = {
    "store_unusable": (
        _UNUSABLE,
        "This Platform's package store can't be used. Contact your operator.",
    ),
    "store_full": (_FULL, "The Platform's package store is full. Ask your operator."),
    "store_busy": (_BUSY, "The package store is busy. Run it again."),
    "damaged": (
        _FAILED,
        (
            "{packages} arrived damaged twice: the file doesn't match the hash in uv.lock. Run "
            "it again later, or lock the project again."
        ),
    ),
    "wrong_size": (
        _FAILED,
        "The size of {packages} in uv.lock is wrong. Lock the project again.",
    ),
    "too_large": (
        _FAILED,
        "{packages} is larger than this Platform accepts. Ask your operator.",
    ),
    "refused": (
        _FAILED,
        (
            "The package host didn't give out {packages}. Check that the version still exists, "
            "and lock the project again."
        ),
    ),
    "no_progress": (_FAILED, f"Couldn't download packages. {_CONTINUE}"),
    "check_timeout": (
        _FAILED,
        "Checking a downloaded package takes too long on this Platform. Ask your operator.",
    ),
    "build_failed": (_FAILED, "Building the shared environment failed. Run it again."),
    "database": (_FAILED, f"Nest's database didn't answer during the download. {_CONTINUE}"),
    "internal": (_FAILED, f"Nest couldn't prepare the packages. {_CONTINUE}"),
    "download_timeout": (
        _TIMEOUT,
        (
            "Downloading the packages took longer than {limit}. The downloaded files are kept: "
            "run it again to continue."
        ),
    ),
    "no_answer": (
        _TIMEOUT,
        (
            "The cluster didn't answer in time, so Nest couldn't prepare the packages. Nothing "
            "was submitted: try again later."
        ),
    ),
    "build_wait_timeout": (
        _TIMEOUT,
        (
            "The packages are ready, but this Platform is busy building other environments. Run "
            "it again."
        ),
    ),
}
"""The kind and text for each reason of [`shared_preparation.Outcome`]. `unsupported` and
`slot_timeout` have the texts of a refusal before admission."""

_SEVERAL = {
    "too_large": (
        "These packages are larger than this Platform accepts: {packages}. Ask your operator."
    ),
}
"""The text for more than one package, where the usual one names just one."""


class PackageError(InfrastructureError):
    """
    A run's packages can't be provided, or not now. Nothing was submitted, except when a
    build of the run's environment failed ([`package_errors.build_error`]).

    Attributes:
        kind (`str`): One of the kinds above. A limit's kind is also the reason of the
            refusal before admission.
    """

    def __init__(self, kind: str, message: str, *, job_id: int | None = None):
        super().__init__(message, job_id=job_id)
        self.kind = kind
        self.status = _STATUS[kind]


def check_error(check: Check) -> PackageError | None:
    """
    The refusal for a [`shared_preparation.Check`], or `None` when it refuses nothing. The
    same check gives an admitted run the same kind and message.
    """
    if check.state == "unsupported":
        if check.refusals:
            return PackageError(_UNSUPPORTED, str(UnsupportedPackagesError(check.refusals)))
        return PackageError(_UNSUPPORTED, str(SelectionError(check.reason or "failed")))
    if check.state == "limit":
        return _limit_error(check.limit)
    return None


def outcome_error(
    outcome: Outcome, lock: Iterable[Wheel], *, download_timeout: float
) -> PackageError:
    """
    The error for a `failed` [`shared_preparation.Outcome`].

    Args:
        lock (`Iterable[Wheel]`): The wheels chosen from the run's own lock. A hash that
            isn't among them is named "a package".
        download_timeout (`float`): The time limit in seconds, for its message.
    """
    if outcome.state != "failed":
        raise ValueError(f"A wait that ended with {outcome.state!r} has no error")
    if outcome.reason == "slot_timeout":
        return _limit_error(outcome.limit)
    if outcome.reason == "unsupported" and outcome.check is not None:
        error = check_error(outcome.check)
        if error is not None:
            return error
    kind, text = _MESSAGES.get(outcome.reason or "", _MESSAGES["internal"])
    names = _packages(outcome.wheels, lock)
    if len(names) > 1:
        text = _SEVERAL.get(outcome.reason or "", text)
    packages = ", ".join(names) or "a package"
    message = text.format(packages=packages, limit=_duration(download_timeout))
    if message.startswith("a package"):
        message = "A" + message[1:]
    return PackageError(kind, message)


def build_error(
    exit_code: tuple[int, int] | None, *, job_id: int | None, execution_id: str
) -> PackageError | None:
    """
    The error for the run whose own build ended with one of the statuses that
    `environment-smoke.sbatch` keeps for the store. `None` for any other end: then the
    build's error and log say what failed.

    Args:
        exit_code (`tuple[int, int] | None`): [`errors.SlurmJobError`]'s `exit_code`,
            which comes from Slurm's accounting and never from the log.
    """
    if exit_code == BUILD_WHEELS_CHANGED_EXIT:
        kind, message = (
            _FAILED,
            "A stored package was damaged. Run it again: Nest checks and replaces it.",
        )
    elif exit_code == BUILD_STORE_UNUSABLE_EXIT:
        kind, message = (
            _UNUSABLE,
            (
                "This Platform's package store can't be used from its compute nodes. Contact your "
                f"operator and give them the execution ID {execution_id}."
            ),
        )
    elif exit_code == BUILD_STORE_FULL_EXIT:
        kind, message = _MESSAGES["store_full"]
    else:
        return None
    return PackageError(kind, message, job_id=job_id)


def waiting_full_error() -> PackageError:
    """The refusal for [`shared_preparation.WaitingFull`]."""
    return PackageError(
        _WAITING,
        "Too many runs are waiting for packages on this Platform; nothing was submitted, "
        "retry shortly",
    )


def waited_error(seconds: float, *, kept: bool) -> PackageError:
    """For a blocking call whose own time to wait is over. `kept` if a download started."""
    again = (
        "The downloaded files are kept: run it again to continue, or submit it detached."
        if kept
        else "Run it again later, or submit it detached."
    )
    return PackageError(
        _TIMEOUT, f"This call waited {_duration(seconds)} for its packages. {again}"
    )


def _limit_error(limit: LimitReached | None) -> PackageError:
    """Whose limit it is, but never who holds the slots."""
    if limit is None:
        # A slot became free in the very moment the wait for one ended.
        who = "No package download could start in time"
    else:
        downloads = "1 package download" if limit.limit == 1 else f"{limit.limit} package downloads"
        who = (
            f"You already have {downloads} running"
            if limit.whose == "user"
            else f"This Platform is already running {downloads}"
        )
    return PackageError(_LIMIT, f"{who}; nothing was submitted, retry shortly")


def _packages(hashes: Iterable[str], lock: Iterable[Wheel]) -> list[str]:
    """The packages of these hashes, by the names in the run's own lock."""
    wanted = set(hashes)
    return sorted({f"{w.name} {w.version}" for w in lock if w.sha256 in wanted})


def _duration(seconds: float) -> str:
    for unit, name in ((3600, "hour"), (60, "minute"), (1, "second")):
        if seconds >= unit and seconds % unit == 0:
            count = int(seconds // unit)
            return f"{count} {name}{'' if count == 1 else 's'}"
    return f"{seconds:g} seconds"
