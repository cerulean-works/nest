"""
Audit records of package downloads (#435 Phase 2): event `packages.download`.

One is written before the first byte, and one when the download ends or another run
leads it. A run that shares a download gets a record of its own. The random
`download_id` links them for the operator: no record names another run, user or Project.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID

from .audit import AuditLog
from .db.connection import DatabaseError
from .errors import DatabaseUnavailableError
from .wheel_store import DownloadRecord

__all__ = ["DownloadAudit", "Requester"]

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


def _hosts(hosts: Iterable[str]) -> str:
    """One string, because the audit log masks lists."""
    return ",".join(sorted(set(hosts)))
