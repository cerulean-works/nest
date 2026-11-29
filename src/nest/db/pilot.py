"""
Per-User hosted pilot visibility (#96 C, migration 0022).

A hosted pilot approval lets one Nest User see the Cerulean-hosted pilot
connection profile in the Management Console while the operator offers it
(`NEST_CONSOLE_HOSTED_PROFILE=pilot`). [`db.HostedPilotStore`] reads and changes
approvals. A User with no approved row is not shown the pilot (default deny), and
a disabled User never is.

An approval is visibility only. It grants no Project, Platform, Slurm account,
Provider approval or execution authority: the Controller authorizes every call
exactly as it would without one. A revocation keeps the row (status `revoked`),
and every change names its operator and is recorded in the security audit log.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import psycopg

from .._logging import get_logger
from ._transaction import as_uuid, audit_context, transaction
from .connection import Database

logger = get_logger("nest.db.pilot")

__all__ = ["PILOT_STATUSES", "HostedPilotAccess", "HostedPilotStore"]

PILOT_STATUSES = ("approved", "revoked")
"""Statuses of a [`db.HostedPilotAccess`]."""

_COLUMNS = "user_id, status, created_at, updated_at"


@dataclass(frozen=True)
class HostedPilotAccess:
    """
    One User's hosted pilot record.

    Attributes:
        user_id (`UUID`): The User.
        status (`str`): `approved` or `revoked`.
        created_at (`datetime`): When the User was first approved or revoked.
        updated_at (`datetime`): When the status last changed.
    """

    user_id: UUID
    status: str
    created_at: datetime
    updated_at: datetime

    @property
    def approved(self) -> bool:
        """Whether the User is currently approved."""
        return self.status == "approved"


class HostedPilotStore:
    """
    Reads and changes hosted pilot approvals. Every change names its `operator`:
    the database refuses one that does not.

    Args:
        database ([`db.Database`]): Open database.
    """

    def __init__(self, database: Database):
        self.database = database

    def is_approved(self, user_id: UUID | str) -> bool:
        """
        Whether the active User is approved now. No answer is cached.

        Raises:
            [`db.DatabaseError`]: If the database cannot answer; callers must then
                not offer the pilot (fail closed).
        """
        uid = as_uuid(user_id, "user_id")
        with transaction(self.database, None, "check a hosted pilot approval") as cursor:
            row = cursor.execute(
                "SELECT 1 FROM hosted_pilot_access a "
                "JOIN users u ON u.id = a.user_id AND u.status = 'active' "
                "WHERE a.user_id = %s AND a.status = 'approved'",
                (uid,),
            ).fetchone()
        return row is not None

    def get(self, user_id: UUID | str) -> HostedPilotAccess | None:
        """The User's record, approved or revoked, or `None` if there was never one."""
        uid = as_uuid(user_id, "user_id")
        with transaction(self.database, None, "read a hosted pilot approval") as cursor:
            row = cursor.execute(
                f"SELECT {_COLUMNS} FROM hosted_pilot_access WHERE user_id = %s", (uid,)
            ).fetchone()
        return HostedPilotAccess(**row) if row else None

    def list_access(
        self, *, status: str | None = None, limit: int = 100
    ) -> list[HostedPilotAccess]:
        """Records, most recently changed first."""
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if status is not None and status not in PILOT_STATUSES:
            raise ValueError(f"status must be one of {PILOT_STATUSES}")
        with transaction(self.database, None, "list hosted pilot approvals") as cursor:
            rows = cursor.execute(
                f"SELECT {_COLUMNS} FROM hosted_pilot_access "
                "WHERE (%(status)s::text IS NULL OR status = %(status)s) "
                "ORDER BY updated_at DESC, user_id LIMIT %(limit)s",
                {"status": status, "limit": limit},
            ).fetchall()
        return [HostedPilotAccess(**row) for row in rows]

    def _set(
        self,
        user_id: UUID | str,
        status: str,
        *,
        operator: str,
        reason: str,
        conn: psycopg.Connection | None,
    ) -> bool:
        from .projects import UserNotFoundError

        uid = as_uuid(user_id, "user_id")
        if not operator or not reason:
            raise ValueError("name the operator making the change and why")
        what = "approve a hosted pilot User" if status == "approved" else "revoke a pilot User"
        with transaction(self.database, conn, what) as cursor:
            # An approval needs an active User; a revocation may name a disabled one.
            active = " AND status = 'active'" if status == "approved" else ""
            if (
                cursor.execute(
                    f"SELECT 1 FROM users WHERE id = %s{active} FOR KEY SHARE", (uid,)
                ).fetchone()
                is None
            ):
                raise UserNotFoundError("The User does not exist or is not active")
            with audit_context(cursor, operator=operator, reason=reason):
                row = cursor.execute(
                    "INSERT INTO hosted_pilot_access (user_id, status) VALUES (%s, %s) "
                    "ON CONFLICT (user_id) DO UPDATE SET status = EXCLUDED.status, "
                    "updated_at = now() WHERE hosted_pilot_access.status <> EXCLUDED.status "
                    "RETURNING 1",
                    (uid, status),
                ).fetchone()
        changed = row is not None
        if changed:
            logger.info("Hosted pilot access %s user_id=%s", status, uid)
        return changed

    def approve(self, user_id: UUID | str, *, operator: str, reason: str, conn=None) -> bool:
        """
        Approves the User, including after a revocation. Returns `False` when the
        User was already approved.

        Raises:
            [`db.UserNotFoundError`]: If there is no such active User.
        """
        return self._set(user_id, "approved", operator=operator, reason=reason, conn=conn)

    def revoke(self, user_id: UUID | str, *, operator: str, reason: str, conn=None) -> bool:
        """
        Revokes the User's approval from their next Console request on, recording
        a `revoked` row even if they were never approved. Returns `False` when a
        revocation was already recorded.

        Raises:
            [`db.UserNotFoundError`]: If there is no such User.
        """
        return self._set(user_id, "revoked", operator=operator, reason=reason, conn=conn)
