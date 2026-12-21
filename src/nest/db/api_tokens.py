"""
Personal API tokens (#457, migration 0051): what is stored, and how a presented
token is checked.

A token is `nest_pat_<id>_<secret>`: `<id>` is the row's UUID as 32 hex digits,
`<secret>` 43 URL-safe characters (256 random bits). Only HMAC-SHA256 of the
secret, keyed by the row's own salt, is stored, so neither the database nor a
backup holds a usable token. A slow KDF adds nothing for a 256-bit random secret
and would let unauthenticated requests buy CPU and memory, so the check is one
cheap HMAC. A presented token is found by its id and its secret compared in
constant time; a token whose id names no row costs the same HMAC, so the
answer's timing does not tell which ids exist. The secret is returned once, by
[`db.ApiTokenStore.create`] and [`db.ApiTokenStore.rotate`], and never logged.

This module checks only that a token is live: unrevoked, unexpired and owned by
an active User. What it may read is decided at each call by
[`authz.ApiTokenService`] from the owner's roles at that moment.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, LiteralString
from uuid import UUID, uuid4

import psycopg

from .._logging import get_logger
from ._transaction import as_uuid, transaction
from .connection import Database

logger = get_logger("nest.db.api_tokens")

__all__ = [
    "ADMIN_SCOPE",
    "API_TOKEN_PREFIX",
    "IDENTITY_SCOPE",
    "MAX_ADMIN_LIFETIME",
    "MAX_LIFETIME",
    "MAX_PROJECTS",
    "SCOPES",
    "USAGE_SCOPE",
    "ApiToken",
    "ApiTokenStore",
    "IssuedToken",
    "is_api_token",
    "revoke_user_tokens",
]

API_TOKEN_PREFIX = "nest_pat_"
"""Every personal API token starts with this, so it is never looked up as a
session or service token, and a secret scanner can recognize it."""

USAGE_SCOPE = "usage.read"
"""Read GPU-hours through the Usage API. Every token holds it."""

IDENTITY_SCOPE = "users.read_identity"
"""Also return emails and display names the owner may see. Off unless chosen."""

ADMIN_SCOPE = "admin.usage.read"
"""Read every Project's GPU-hours, while the owner is an active `platform_admin`.
Granted only by a `platform_admin`, for at most [`db.api_tokens.MAX_ADMIN_LIFETIME`]."""

SCOPES = (USAGE_SCOPE, IDENTITY_SCOPE, ADMIN_SCOPE)
"""Every scope a token may hold."""

MAX_LIFETIME = timedelta(days=365)
"""The longest a token may live."""

MAX_ADMIN_LIFETIME = timedelta(days=90)
"""The longest a token with [`db.api_tokens.ADMIN_SCOPE`] may live."""

MAX_PROJECTS = 200
"""The longest Project allowlist."""

REVOKE_REASONS = (
    "owner",
    "admin",
    "rotated",
    "user_disabled",
    "user_deleted",
    "sessions_revoked",
)
"""Why a token was revoked (see migration 0051)."""

_ID_HEX = 32
_SECRET_LENGTH = 43
_SALT_BYTES = 16
_DUMMY_SALT = bytes(_SALT_BYTES)

_USED_EVERY = timedelta(minutes=1)
"""How stale `last_used_at` may be before a call updates it, so a busy token does
not write its row on every call."""

_COLUMNS: LiteralString = (
    "t.id, t.user_id, t.name, t.scopes, t.all_projects, t.project_ids, t.created_at, "
    "t.expires_at, t.rotated_from, t.last_used_at, t.revoked_at, t.revoked_reason, "
    "t.revoked_by_user_id"
)


def is_api_token(token: str) -> bool:
    """Whether a bearer token is a personal API token by its form."""
    return token.startswith(API_TOKEN_PREFIX)


def _hash(secret: str, salt: bytes) -> bytes:
    return hmac.new(salt, secret.encode(), hashlib.sha256).digest()


def _parse(token: str) -> tuple[UUID, str] | None:
    """The id and secret of a well-formed token, else `None`."""
    if not is_api_token(token) or len(token) != len(API_TOKEN_PREFIX) + _ID_HEX + 1 + (
        _SECRET_LENGTH
    ):
        return None
    rest = token[len(API_TOKEN_PREFIX) :]
    hex_id, separator, secret = rest[:_ID_HEX], rest[_ID_HEX], rest[_ID_HEX + 1 :]
    if separator != "_" or not all(c in "0123456789abcdef" for c in hex_id):
        return None
    if not all(c.isascii() and (c.isalnum() or c in "-_") for c in secret):
        return None
    return UUID(hex=hex_id), secret


@dataclass(frozen=True)
class ApiToken:
    """
    A personal API token as stored: never its secret or hash.

    Attributes:
        id (`UUID`): The token's id, also the middle of the token itself.
        user_id (`UUID`): Its owner, whose permissions bound it at every call.
        name (`str`): The owner's label.
        scopes (`tuple[str, ...]`): Some of [`db.api_tokens.SCOPES`].
        all_projects (`bool`): "All my Projects", chosen explicitly.
        project_ids (`tuple[UUID, ...]`): The Project allowlist otherwise.
        created_at, expires_at (`datetime`): Lifetime.
        rotated_from (`UUID`, *optional*): The token a rotation replaced.
        last_used_at (`datetime`, *optional*): Last accepted call, to the minute.
        revoked_at (`datetime`, *optional*), revoked_reason (`str`, *optional*),
            revoked_by_user_id (`UUID`, *optional*): Revocation.
    """

    id: UUID
    user_id: UUID
    name: str
    scopes: tuple[str, ...]
    all_projects: bool
    project_ids: tuple[UUID, ...]
    created_at: datetime
    expires_at: datetime
    rotated_from: UUID | None = None
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    revoked_reason: str | None = None
    revoked_by_user_id: UUID | None = None

    def has(self, scope: str) -> bool:
        """Whether the token holds `scope`."""
        return scope in self.scopes

    def covers(self, project_id: UUID) -> bool:
        """Whether the allowlist names the Project, or the token covers all."""
        return self.all_projects or project_id in self.project_ids

    def active(self, now: datetime) -> bool:
        """Whether it is neither revoked nor expired at `now`."""
        return self.revoked_at is None and self.expires_at > now


@dataclass(frozen=True)
class IssuedToken:
    """
    A token just created: the only time its value exists outside the caller.

    Attributes:
        token ([`db.ApiToken`]): As stored.
        value (`str`): The token to hand to the owner once. Never printed.
    """

    token: ApiToken
    value: str = field(repr=False)


def _token(row: dict[str, Any]) -> ApiToken:
    return ApiToken(
        row["id"],
        row["user_id"],
        row["name"],
        tuple(row["scopes"]),
        row["all_projects"],
        tuple(row["project_ids"]),
        row["created_at"],
        row["expires_at"],
        row["rotated_from"],
        row["last_used_at"],
        row["revoked_at"],
        row["revoked_reason"],
        row["revoked_by_user_id"],
    )


def revoke_user_tokens(cursor: psycopg.Cursor[Any], user_id: UUID, reason: str) -> int:
    """
    Revokes every live token of a User in the caller's transaction, such as when
    they are disabled or deleted. Returns how many.
    """
    if reason not in REVOKE_REASONS:
        raise ValueError(f"Unknown revocation reason {reason!r}")
    # A database still below migration 0051 (mid-upgrade) has no tokens to revoke.
    row = cursor.execute("SELECT to_regclass('api_tokens') IS NOT NULL AS present").fetchone()
    present = row["present"] if isinstance(row, dict) else bool(row and row[0])
    if not present:
        return 0
    cursor.execute(
        "UPDATE api_tokens SET revoked_at = now(), revoked_reason = %s "
        "WHERE user_id = %s AND revoked_at IS NULL",
        (reason, user_id),
    )
    return cursor.rowcount


class ApiTokenStore:
    """
    Stores, finds and revokes personal API tokens. Enforces their shape (scopes,
    lifetime, allowlist size); who may do what is [`authz.ApiTokenService`]'s.

    Args:
        database ([`db.Database`]): Open database.
    """

    def __init__(self, database: Database):
        self.database = database

    def _insert(
        self,
        cursor: psycopg.Cursor[dict[str, Any]],
        user_id: UUID,
        name: str,
        scopes: Sequence[str],
        all_projects: bool,
        project_ids: Collection[UUID],
        expires_at: datetime,
        rotated_from: UUID | None,
    ) -> IssuedToken:
        token_id = uuid4()
        secret = secrets.token_urlsafe(32)
        assert len(secret) == _SECRET_LENGTH
        salt = secrets.token_bytes(_SALT_BYTES)
        row = cursor.execute(
            "INSERT INTO api_tokens AS t (id, user_id, name, scopes, all_projects, project_ids, "
            "salt, secret_hash, expires_at, rotated_from) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            f"RETURNING {_COLUMNS}",
            (
                token_id,
                user_id,
                name,
                list(scopes),
                all_projects,
                list(project_ids),
                salt,
                _hash(secret, salt),
                expires_at,
                rotated_from,
            ),
        ).fetchone()
        assert row is not None
        value = f"{API_TOKEN_PREFIX}{token_id.hex}_{secret}"
        return IssuedToken(_token(row), value)

    @staticmethod
    def check_lifetime(now: datetime, expires_at: datetime, scopes: Collection[str]) -> datetime:
        """
        The expiry, checked against `now`: after it, and at most a year (90 days
        with [`db.api_tokens.ADMIN_SCOPE`]) later.

        Raises:
            `ValueError`: If it is naive, past or too far.
        """
        if expires_at.tzinfo is None:
            raise ValueError("expires_at needs a time zone")
        longest = MAX_ADMIN_LIFETIME if ADMIN_SCOPE in scopes else MAX_LIFETIME
        if expires_at <= now:
            raise ValueError("expires_at must be in the future")
        if expires_at > now + longest:
            raise ValueError(f"a token may live at most {longest.days} days")
        return expires_at

    def create(
        self,
        user_id: UUID | str,
        *,
        name: str,
        scopes: Sequence[str],
        all_projects: bool,
        project_ids: Collection[UUID],
        expires_at: datetime,
        cursor: psycopg.Cursor[dict[str, Any]],
    ) -> IssuedToken:
        """
        Stores a new token in the caller's transaction and returns it with its
        value, which is never stored or returned again.

        Raises:
            `ValueError`: If the expiry is past or too far (see
                [`db.ApiTokenStore.check_lifetime`]).
        """
        uid = as_uuid(user_id, "user_id")
        clock = cursor.execute("SELECT now() AS now").fetchone()
        assert clock is not None
        self.check_lifetime(clock["now"], expires_at, scopes)
        return self._insert(cursor, uid, name, scopes, all_projects, project_ids, expires_at, None)

    def rotate(
        self,
        token: ApiToken,
        *,
        expires_at: datetime,
        overlap: timedelta,
        cursor: psycopg.Cursor[dict[str, Any]],
    ) -> IssuedToken | None:
        """
        Replaces a live token with a new one of the same name, scopes and
        allowlist, in the caller's transaction. The old one stops at once, or
        after `overlap` (at most its own expiry), so a consumer can switch over.
        Returns `None` if it is no longer live.

        Raises:
            `ValueError`: If the expiry is past or too far.
        """
        locked = cursor.execute(
            "SELECT now() AS now, expires_at, revoked_at FROM api_tokens WHERE id = %s FOR UPDATE",
            (token.id,),
        ).fetchone()
        if locked is None or locked["revoked_at"] is not None:
            return None
        now = locked["now"]
        if locked["expires_at"] <= now:
            return None
        self.check_lifetime(now, expires_at, token.scopes)
        if overlap <= timedelta(0):
            cursor.execute(
                "UPDATE api_tokens SET revoked_at = now(), revoked_reason = 'rotated', "
                "revoked_by_user_id = user_id WHERE id = %s",
                (token.id,),
            )
        else:
            cursor.execute(
                "UPDATE api_tokens SET expires_at = LEAST(expires_at, now() + %s) WHERE id = %s",
                (overlap, token.id),
            )
        return self._insert(
            cursor,
            token.user_id,
            token.name,
            token.scopes,
            token.all_projects,
            token.project_ids,
            expires_at,
            token.id,
        )

    def get(
        self, token_id: UUID | str, *, cursor: psycopg.Cursor[dict[str, Any]] | None = None
    ) -> ApiToken | None:
        """One token, revoked and expired ones included."""
        tid = as_uuid(token_id, "token_id")
        query = f"SELECT {_COLUMNS} FROM api_tokens t WHERE t.id = %s"
        if cursor is not None:
            row = cursor.execute(query + " FOR UPDATE", (tid,)).fetchone()
            return _token(row) if row else None
        with transaction(self.database, None, "read an API token") as own:
            row = own.execute(query, (tid,)).fetchone()
        return _token(row) if row else None

    def list_tokens(
        self,
        *,
        user_id: UUID | None = None,
        include_inactive: bool = True,
        limit: int = 200,
    ) -> list[ApiToken]:
        """
        Tokens, newest first: a User's, or everyone's for administrators.
        `include_inactive=False` leaves out revoked and expired ones.
        """
        if not 1 <= limit <= 500:
            raise ValueError("limit must be 1 to 500")
        where: list[LiteralString] = []
        params: list[object] = []
        if user_id is not None:
            where.append("t.user_id = %s")
            params.append(user_id)
        if not include_inactive:
            where.append("t.revoked_at IS NULL AND t.expires_at > now()")
        clause: LiteralString = (" WHERE " + " AND ".join(where)) if where else ""
        with transaction(self.database, None, "list API tokens") as cursor:
            rows = cursor.execute(
                "SELECT " + _COLUMNS + " FROM api_tokens t" + clause + " "
                "ORDER BY t.created_at DESC, t.id LIMIT %s",
                (*params, limit),
            ).fetchall()
        return [_token(row) for row in rows]

    def revoke(
        self,
        token_id: UUID,
        *,
        reason: str,
        by_user_id: UUID | None,
        cursor: psycopg.Cursor[dict[str, Any]],
    ) -> bool:
        """Revokes a live token in the caller's transaction; returns whether it was live."""
        if reason not in REVOKE_REASONS:
            raise ValueError(f"Unknown revocation reason {reason!r}")
        cursor.execute(
            "UPDATE api_tokens SET revoked_at = now(), revoked_reason = %s, "
            "revoked_by_user_id = %s WHERE id = %s AND revoked_at IS NULL "
            "AND expires_at > now()",
            (reason, by_user_id, token_id),
        )
        return cursor.rowcount == 1

    def authenticate(self, token: str) -> ApiToken | None:
        """
        The token a presented value names, if it is accepted now: well formed,
        its secret matching, unrevoked, unexpired and its owner active. Otherwise
        `None`, with no hint of why. Records its use, at most once a minute.
        """
        parsed = _parse(token) if isinstance(token, str) else None
        token_id, secret = parsed if parsed is not None else (None, "")
        row = None
        if token_id is not None:
            with transaction(self.database, None, "check an API token") as cursor:
                row = cursor.execute(
                    f"SELECT {_COLUMNS}, t.salt, t.secret_hash FROM api_tokens t "
                    "JOIN users u ON u.id = t.user_id AND u.status = 'active' "
                    "WHERE t.id = %s AND t.revoked_at IS NULL AND t.expires_at > now()",
                    (token_id,),
                ).fetchone()
        # Always one HMAC, so a missing, revoked or malformed token is not faster.
        salt = bytes(row["salt"]) if row else _DUMMY_SALT
        expected = bytes(row["secret_hash"]) if row else bytes(32)
        matches = hmac.compare_digest(_hash(secret, salt), expected)
        if row is None or not matches:
            return None
        found = _token(row)
        if (
            found.last_used_at is None
            or found.last_used_at < datetime.now(found.created_at.tzinfo) - _USED_EVERY
        ):
            with transaction(self.database, None, "record an API token's use") as cursor:
                cursor.execute(
                    "UPDATE api_tokens SET last_used_at = now() WHERE id = %s", (found.id,)
                )
        return found
