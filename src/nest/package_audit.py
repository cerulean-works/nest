"""
Audit records of package downloads (#435 Phase 2): event `packages.download`.

One is written before the first byte, and one when the download ends or another run
leads it. A run that shares a download gets a record of its own. The random
`download_id` links them for the operator: no record names another run, user or Project.

The store's cleanup writes `wheel_store.collecting` before it deletes files, and
`wheel_store.collected` afterwards. One case has only the second: an old build directory
that went because there was a new one when it should go back.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from .audit import AuditLog
from .db.connection import DatabaseError
from .errors import DatabaseUnavailableError
from .wheel_store import DownloadRecord, StoreFile

__all__ = ["CleanupAudit", "DownloadAudit", "Requester"]

EVENT = "packages.download"


@dataclass(frozen=True)
class Requester:
    """Whose run it is: the fields its own audit records carry."""

    execution_id: str
    project_id: UUID
    actor_user_id: UUID | None = None
    session_id: UUID | None = None
    service_principal_id: UUID | None = None


class DownloadAudit:
    """
    Writes the records.

    Args:
        log ([`audit.AuditLog`]): The security audit log.
    """

    def __init__(self, log: AuditLog):
        self._log = log

    def started(
        self,
        download_id: str,
        who: Requester,
        *,
        files: int,
        size: int | None,
        hosts: Iterable[str],
    ) -> None:
        """
        This run leads the download from now on. `files`, `size` and `hosts` are what its
        lock lists; `size` is `None` when the lock doesn't give every size.

        Raises:
            [`db.DatabaseError`]: If the record can't be stored. Nothing may be
                downloaded then.
        """
        details: dict[str, object] = {
            "planned_files": files,
            "planned_bytes": size,
            "hosts": _hosts(hosts),
        }
        try:
            self._write(download_id, who, "started", details, required=True)
        except DatabaseUnavailableError as error:
            raise DatabaseError(str(error)) from None

    def joined(self, download_id: str, who: Requester) -> None:
        """This run waits for a download that another one leads."""
        self._write(download_id, who, "joined", {})

    def ended(self, download_id: str, who: Requester, reason: str, record: DownloadRecord) -> None:
        """
        This run leads the download no more.

        Args:
            reason (`str`): `finished`, `stopped` (nobody waits any more), `handed_over`
                (another run leads it now) or the code of a failure.
            record ([`wheel_store.DownloadRecord`]): What was downloaded while it led.
        """
        details: dict[str, object] = {
            "files": record.files,
            "bytes": record.bytes,
            "hosts": _hosts(record.hosts),
        }
        self._write(download_id, who, reason, details)

    def _write(
        self,
        download_id: str,
        who: Requester,
        reason: str,
        details: dict[str, object],
        *,
        required: bool = False,
    ) -> None:
        if who.service_principal_id is not None:
            details["service_principal_id"] = str(who.service_principal_id)
        done = reason in ("started", "joined", "finished", "stopped", "handed_over")
        self._log.record(
            EVENT,
            "succeeded" if done else "failed",
            actor_user_id=who.actor_user_id,
            session_id=who.session_id,
            project_id=who.project_id,
            resource_type="execution",
            resource_id=who.execution_id,
            reason=reason,
            details={"download_id": download_id, **details},
            interface="controller",
            required=required,
        )


class CleanupAudit:
    """
    Writes the records of a store's cleanup: how many files of each kind and their bytes on
    disk, never a name or a hash. A build's directory counts as one file.

    Args:
        log ([`audit.AuditLog`]): The security audit log.
        platform_id (`UUID`): Whose store it is.
    """

    def __init__(self, log: AuditLog, platform_id: UUID):
        self._log = log
        self._platform_id = platform_id

    def collecting(self, reason: str, files: Sequence[StoreFile]) -> None:
        """
        These files will be deleted now. Without any, the step itself decides which.

        Args:
            reason (`str`): `space` (a run needs room), `age`, `ended` (of build jobs), or
                `leftovers` (of steps that were cut off).

        Raises:
            [`errors.DatabaseUnavailableError`]: If the record can't be stored. Nothing may
                be deleted then.
        """
        self._write("collecting", "succeeded", reason, _kinds(files), required=True)

    def collected(
        self, reason: str, done: Sequence[StoreFile] | Mapping[str, tuple[int, int]] | None
    ) -> None:
        """What was really deleted: the files, or files and bytes by kind. `None` when the
        store gave no answer. Without a `collecting` before it: old build directories that
        were deleted because there were new ones."""
        outcome = "failed" if done is None else "succeeded"
        kinds = done if isinstance(done, Mapping) else _kinds(done or ())
        self._write("collected", outcome, reason, kinds)

    def _write(
        self,
        what: str,
        outcome: str,
        reason: str,
        kinds: Mapping[str, tuple[int, int]],
        *,
        required: bool = False,
    ) -> None:
        details = {}
        for kind, (files, size) in kinds.items():
            details |= {f"{kind}_files": files, f"{kind}_bytes": size}
        self._log.record(
            f"wheel_store.{what}",
            outcome,
            resource_type="platform",
            resource_id=str(self._platform_id),
            reason=reason,
            details=details,
            interface="controller",
            required=required,
        )


def _kinds(files: Sequence[StoreFile]) -> dict[str, tuple[int, int]]:
    kinds: dict[str, tuple[int, int]] = {}
    for file in files:
        count, size = kinds.get(file.kind, (0, 0))
        kinds[file.kind] = (count + 1, size + file.disk)
    return kinds


def _hosts(hosts: Iterable[str]) -> str:
    """One string, because the audit log masks lists."""
    return ",".join(sorted(set(hosts)))
