"""
Rows of browser sign-ins that an earlier version started.

A sign-in is no longer stored: its `state` carries it ([`auth.SignInStates`]). The
`oidc_login_flows` table stays for a rollback, and its expired rows are deleted.
"""

from __future__ import annotations

from ._transaction import transaction
from .connection import Database

__all__ = ["delete_expired_login_flows"]


def delete_expired_login_flows(database: Database) -> int:
    """Deletes the expired rows of `oidc_login_flows`; returns how many."""
    with transaction(database, None, "delete expired sign-ins") as cursor:
        return cursor.execute("DELETE FROM oidc_login_flows WHERE expires_at <= now()").rowcount
