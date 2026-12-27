"""Audit records of package downloads in PostgreSQL (#435): `package_audit.py`."""

from __future__ import annotations

from uuid import uuid4

import pytest
from test_package_registry import _PackagesBase

from nest.audit import AuditLog
from nest.db.connection import DatabaseError
from nest.package_audit import DownloadAudit, Requester
from nest.wheel_store import DownloadRecord


class DownloadAuditTests(_PackagesBase):
    def rows(self):
        return self.conn.execute(
            "SELECT outcome, reason, actor_user_id, project_id, resource_type, resource_id, "
            "interface, details, chain_seq IS NOT NULL FROM security_audit_events "
            "WHERE event = 'packages.download' ORDER BY id"
        ).fetchall()

    def test_the_stored_records(self):
        audit = DownloadAudit(AuditLog(self.db))
        user = Requester("exec-1", self.project, actor_user_id=self.owner)
        service = uuid4()
        robot = Requester("exec-2", self.project, service_principal_id=service)
        audit.started("d1", user, files=2, size=None, hosts=["b.example", "a.example", "b.example"])
        audit.joined("d1", robot)
        audit.ended("d1", user, "refused", DownloadRecord(1, 5, ("a.example",)))
        base = ("execution",)
        self.assertEqual(
            [tuple(row) for row in self.rows()],
            [
                (
                    "succeeded",
                    "started",
                    self.owner,
                    self.project,
                    *base,
                    "exec-1",
                    "controller",
                    {
                        "download_id": "d1",
                        "planned_files": 2,
                        "planned_bytes": None,
                        "hosts": "a.example,b.example",
                    },
                    True,
                ),
                (
                    "succeeded",
                    "joined",
                    None,
                    self.project,
                    *base,
                    "exec-2",
                    "controller",
                    {"download_id": "d1", "service_principal_id": str(service)},
                    True,
                ),
                (
                    "failed",
                    "refused",
                    self.owner,
                    self.project,
                    *base,
                    "exec-1",
                    "controller",
                    {"download_id": "d1", "files": 1, "bytes": 5, "hosts": "a.example"},
                    True,
                ),
            ],
        )

    def test_a_start_that_cannot_be_stored_is_a_database_error(self):
        database = self.open_database()
        database.close()
        audit = DownloadAudit(AuditLog(database))
        who = Requester("exec-1", self.project)
        with pytest.raises(DatabaseError):
            audit.started("d1", who, files=1, size=1, hosts=[])
        audit.ended("d1", who, "finished", DownloadRecord(0, 0, ()))  # Only logged.
        self.assertEqual(self.rows(), [])
