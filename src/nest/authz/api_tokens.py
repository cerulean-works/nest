"""
Personal API tokens and the Usage API (#457): who may manage which token, and
what a token may read.

**A token never does more than its owner.** At every call its scopes and Project
allowlist are intersected with what its owner may do at that moment, read in the
same snapshot as the figures:

| Owner, at the call | Token reads |
| --- | --- |
| An active `platform_admin`, token holding `admin.usage.read` | Every Project (or the allowlist's) and every User in it, as `/api/admin/usage` |
| Any other active User | Each Project they belong to now (support access aside) that the allowlist covers: its total, their own figures, and each member's in the Projects they are Owner or Admin of, as `/api/projects/<id>/usage` |

So removing the owner from a Project, lowering their role, revoking their
`platform_admin`, or disabling or deleting them narrows or ends what the token
reads from the next call on. The allowlist only ever narrows: a token limited to
Project A cannot read Project B even when its owner can. People who have left a
Project count together as `former`, with no id, as in the Project's own view.

**Emails and display names** (`users.read_identity`, off by default) appear only
for the people the owner may see at the call (#447): everyone for an
administrator's `admin.usage.read`, the current members of the Projects an Owner or
Admin manages within the allowlist, and otherwise only the owner. Every answer that
carries them is audited with `identity: true`; neither ever reaches a log.

**Managing tokens** takes a browser session: a token or a CLI session cannot create,
rotate or revoke one. Any signed-in User manages their own; only an active
`platform_admin` may put `admin.usage.read` on one, for at most 90 days. Platform
administrators list and revoke anyone's, never seeing a value. Every change, and
every Usage API call (`api.usage.read`, `via: token`, with the token, its owner
and the query's shape, never the figures), is recorded in the security audit log.
"""

from __future__ import annotations

import base64
import hashlib
import json
import unicodedata
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg

from ..audit import AuditLog
from ..db import gpu_usage
from ..db._transaction import transaction
from ..db.api_tokens import (
    ADMIN_SCOPE,
    IDENTITY_SCOPE,
    MAX_PROJECTS,
    SCOPES,
    USAGE_SCOPE,
    ApiToken,
    ApiTokenStore,
    IssuedToken,
)
from ..db.connection import Database
from ..db.gpu_usage import GROUPS, CpuUsage, GpuUsage, Uncounted, UsageFilter
from ..db.projects import LIVE_MEMBERSHIP, PROJECT_ROLES
from ..errors import DatabaseUnavailableError
from .policy import Decision, Principal
from .service import AccessDeniedError, is_platform_admin, require_reason

__all__ = [
    "ApiTokenService",
    "UsagePage",
    "UsageQuery",
    "UsageRow",
]

CREATE_EVENT = "api_token.create"
ROTATE_EVENT = "api_token.rotate"
REVOKE_EVENT = "api_token.revoke"
LIST_EVENT = "api_token.list"
USAGE_EVENT = "api.usage.read"

MAX_OVERLAP = timedelta(days=7)
"""The longest a rotated token keeps working beside its replacement."""

MAX_PAGE = 1000
"""The most rows one Usage API page holds."""

_MANAGERS = ("owner", "admin")


def _deny(reason: str) -> AccessDeniedError:
    denied = AccessDeniedError("api_token", Decision(False, reason))
    # As for workload refusals: a `not_found` never says whether the object exists.
    denied.visible = denied.visible and reason != "not_found"
    return denied


def check_name(name: object) -> str:
    """
    A token's name: 1 to 100 characters after trimming, no control characters.

    Raises:
        `ValueError`: Otherwise.
    """
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
        raise ValueError("name must be 1 to 100 characters")
    name = name.strip()
    # Cc covers C0, DEL and C1, as PostgreSQL's [[:cntrl:]] does; line and paragraph
    # separators would break a name across lines.
    if any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in name):
        raise ValueError("name must not hold control characters")
    return name


def check_scopes(scopes: object) -> tuple[str, ...]:
    """
    Scopes, in the canonical order. `usage.read` is required.

    Raises:
        `ValueError`: If any is unknown, repeated or `usage.read` is missing.
    """
    if not isinstance(scopes, list | tuple) or not all(isinstance(s, str) for s in scopes):
        raise ValueError("scopes must be a list of scope names")
    unknown = [s for s in scopes if s not in SCOPES]
    if unknown or len(set(scopes)) != len(scopes):
        raise ValueError(f"scopes must be distinct names among {', '.join(SCOPES)}")
    if USAGE_SCOPE not in scopes:
        raise ValueError(f"scopes must include {USAGE_SCOPE}")
    return tuple(s for s in SCOPES if s in scopes)


@dataclass(frozen=True)
class TokenView:
    """A token as its owner or an administrator sees it, with the owner's name."""

    token: ApiToken
    owner_name: str | None = None
    owner_email: str | None = None


@dataclass(frozen=True)
class UsageQuery:
    """
    A Usage API read.

    Attributes:
        start, end (`datetime`): The range, `end` exclusive.
        group_by (`tuple[str, ...]`): Any of [`db.gpu_usage.GROUPS`].
        project_ids, user_ids (`tuple[UUID, ...]`, *optional*): Filters.
        platforms (`tuple[str, ...]`, *optional*): Platform ids or slugs.
        gpu_types (`tuple[str, ...]`, *optional*): GPU types.
        limit (`int`): Page size, 1 to [`authz.api_tokens.MAX_PAGE`].
        after (`tuple[str, ...]`, *optional*): The last row's key of the previous page.
    """

    start: datetime
    end: datetime
    group_by: tuple[str, ...] = ()
    project_ids: tuple[UUID, ...] | None = None
    user_ids: tuple[UUID, ...] | None = None
    platforms: tuple[str, ...] | None = None
    gpu_types: tuple[str, ...] | None = None
    limit: int = 500
    after: tuple[str, ...] | None = None

    def __post_init__(self):
        UsageFilter(self.start, self.end)
        unknown = [g for g in self.group_by if g not in GROUPS]
        if unknown or len(set(self.group_by)) != len(self.group_by):
            raise ValueError(f"group_by must be distinct names among {', '.join(GROUPS)}")
        if "day" in self.group_by and "month" in self.group_by:
            raise ValueError("group by day or by month, not both")
        if not 1 <= self.limit <= MAX_PAGE:
            raise ValueError(f"limit must be 1 to {MAX_PAGE}")
        for name, values in (
            ("project_id", self.project_ids),
            ("user_id", self.user_ids),
            ("platform", self.platforms),
            ("gpu_type", self.gpu_types),
        ):
            if values is not None and len(values) > MAX_PROJECTS:
                raise ValueError(f"at most {MAX_PROJECTS} {name} values")

    def fingerprint(self) -> str:
        """What a cursor is bound to: everything but the page."""
        shape = {
            "from": self.start.isoformat(),
            "to": self.end.isoformat(),
            "group_by": sorted(self.group_by),
            "project_id": sorted(map(str, self.project_ids)) if self.project_ids else None,
            "user_id": sorted(map(str, self.user_ids)) if self.user_ids else None,
            "platform": sorted(self.platforms) if self.platforms else None,
            "gpu_type": sorted(self.gpu_types) if self.gpu_types else None,
        }
        digest = hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()
        return digest[:16]

    def shape(self) -> dict[str, object]:
        """What the audit log keeps of the query: its form, never a figure or name."""
        return {
            "via": "token",
            "group_by": ",".join(self.group_by) or "total",
            "from": self.start.isoformat(),
            "to": self.end.isoformat(),
            "project_filter": len(self.project_ids) if self.project_ids is not None else None,
            "user_filter": len(self.user_ids) if self.user_ids is not None else None,
            "platform_filter": len(self.platforms) if self.platforms is not None else None,
            "gpu_type_filter": len(self.gpu_types) if self.gpu_types is not None else None,
            "page": self.after is not None,
        }


def encode_cursor(query: UsageQuery, key: tuple[str, ...]) -> str:
    """The opaque cursor of the page after the row with `key`."""
    raw = json.dumps(
        {
            "q": query.fingerprint(),
            "from": query.start.isoformat(),
            "to": query.end.isoformat(),
            "after": list(key),
        },
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, str, str, tuple[str, ...]]:
    """
    A cursor's query fingerprint, range and last key.

    Raises:
        `ValueError`: If it is not one this API returned.
    """
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        after = tuple(str(v) for v in data["after"])
        return str(data["q"]), str(data["from"]), str(data["to"]), after
    except ValueError, KeyError, TypeError:
        raise ValueError("cursor is not valid") from None


@dataclass(frozen=True)
class UsageRow:
    """
    One Usage API row. Only the keys of the query's `group_by` are set.

    Attributes:
        owner_kind (`str`, *optional*): `user`, `former` (members who have left,
            together) or `service` (CI identities), when grouped by `user`.
        user_id, service_principal_id, project_id, platform_id (`UUID`, *optional*).
        gpu_type (`str`, *optional*): `None` on a row that holds only attempts not
            yet recorded, which have no GPU type.
        period (`date`, *optional*).
        gpu_seconds, attempts_counted (`int`): Counted.
        uncounted ([`db.gpu_usage.Uncounted`]): Left out of the GPU-hours, and why.
        cpu_seconds, cpu_attempts (`int`, *optional*): CPU-hours counted and the
            attempts that added time to them; `None` when the query groups or
            filters by GPU type, which the CPU-hours cannot be split by.
        cpu_uncounted ([`db.gpu_usage.Uncounted`], *optional*): Left out of the
            CPU-hours, and why.
        email, display_name (`str`, *optional*): With `users.read_identity`, for
            people the owner may see.
    """

    key: tuple[str, ...]
    gpu_seconds: int = 0
    attempts_counted: int = 0
    uncounted: Uncounted = field(default_factory=Uncounted)
    owner_kind: str | None = None
    user_id: UUID | None = None
    service_principal_id: UUID | None = None
    project_id: UUID | None = None
    platform_id: UUID | None = None
    gpu_type: str | None = None
    period: Any = None
    email: str | None = None
    display_name: str | None = None
    cpu_seconds: int | None = None
    cpu_attempts: int | None = None
    cpu_uncounted: Uncounted | None = None


@dataclass(frozen=True)
class UsagePage:
    """One page of a Usage API answer."""

    query: UsageQuery
    as_of: datetime
    rows: list[UsageRow]
    next_key: tuple[str, ...] | None
    platforms: dict[UUID, str]
    identity: bool
    admin: bool
    cpu_only: frozenset[UUID] = frozenset()


class ApiTokenService:
    """
    Manages personal API tokens and serves the Usage API, each authorized for its
    caller. See the module documentation.

    Args:
        database ([`db.Database`]): Open database.
        audit ([`audit.AuditLog`], *optional*): Defaults to one on `database`.
    """

    def __init__(self, database: Database, audit: AuditLog | None = None):
        self.database = database
        self.store = ApiTokenStore(database)
        self.audit = audit or AuditLog(database)

    # Management ------------------------------------------------------------------

    def _browser(self, principal: Principal, event: str, details: dict[str, object]) -> None:
        if principal.session_kind != "browser":
            self._record(principal, event, "denied", reason="browser_only", details=details)
            raise _deny("browser_only")

    def _record(
        self,
        principal: Principal,
        event: str,
        outcome: str,
        *,
        token: ApiToken | None = None,
        reason: str | None = None,
        details: dict[str, object] | None = None,
        required: bool = False,
    ) -> None:
        self.audit.record(
            event,
            outcome,
            actor_user_id=principal.user_id,
            session_id=principal.session_id,
            target_user_id=token.user_id if token else None,
            resource_type="api_token" if token else None,
            resource_id=str(token.id) if token else None,
            reason=reason,
            details=details,
            interface="http",
            required=required,
        )

    def list_own(self, principal: Principal) -> list[ApiToken]:
        """The caller's tokens, newest first, revoked and expired ones included."""
        self._browser(principal, LIST_EVENT, {})
        return self.store.list_tokens(user_id=principal.user_id)

    def create(
        self,
        principal: Principal,
        *,
        name: object,
        scopes: object,
        all_projects: object = False,
        project_ids: object = (),
        expires_in_days: object,
    ) -> IssuedToken:
        """
        Creates a token for the caller and returns its value, shown once.

        Raises:
            `ValueError`: If an argument is malformed, or the expiry too far.
            [`authz.AccessDeniedError`]: `browser_only`, `platform_admin_required`
                (for `admin.usage.read`), or `not_found` (a Project the caller may
                not read, answered as if it did not exist).
        """
        name = check_name(name)
        chosen = check_scopes(scopes)
        if not isinstance(all_projects, bool):
            raise ValueError("all_projects must be true or false")  # noqa: TRY004
        pids = _uuids(project_ids, "project_ids")
        if all_projects and pids:
            raise ValueError("choose all_projects or project_ids, not both")
        if not all_projects and not pids:
            raise ValueError("choose the Projects the token may read, or all_projects")
        days = _days(expires_in_days)
        admin = ADMIN_SCOPE in chosen
        details: dict[str, object] = {
            "scopes": ",".join(chosen),
            "all_projects": all_projects,
            "projects": len(pids),
            "expires_in_days": days,
            "admin": admin,
        }
        self._browser(principal, CREATE_EVENT, details)
        issued: IssuedToken | None = None
        refusal: str | None = None
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "create an API token") as cursor,
        ):
            if admin and not is_platform_admin(cursor, principal.user_id):
                refusal = "platform_admin_required"
            elif pids and not _may_name(cursor, principal.user_id, pids, admin=admin):
                refusal = "not_found"
            else:
                now = _now(cursor)
                issued = self.store.create(
                    principal.user_id,
                    name=name,
                    scopes=chosen,
                    all_projects=all_projects,
                    project_ids=pids,
                    expires_at=now + timedelta(days=days),
                    cursor=cursor,
                )
        if issued is None:
            assert refusal is not None
            self._record(principal, CREATE_EVENT, "denied", reason=refusal, details=details)
            raise _deny(refusal)
        self._sealed(principal, CREATE_EVENT, issued, details, required=admin)
        return issued

    def _sealed(
        self,
        principal: Principal,
        event: str,
        issued: IssuedToken,
        details: dict[str, object],
        *,
        required: bool,
    ) -> None:
        """Records a new token. An administrator's token must have a sealed record:
        if it cannot be written, the token is revoked before its value is shown."""
        try:
            self._record(
                principal,
                event,
                "succeeded",
                token=issued.token,
                details=details,
                required=required,
            )
        except DatabaseUnavailableError:
            with transaction(self.database, None, "revoke an unaudited API token") as cursor:
                self.store.revoke(
                    issued.token.id, reason="admin", by_user_id=principal.user_id, cursor=cursor
                )
            raise

    def rotate(
        self,
        principal: Principal,
        token_id: UUID | str,
        *,
        expires_in_days: object,
        overlap_hours: object = 0,
    ) -> IssuedToken:
        """
        Replaces one of the caller's live tokens with a new value; the old one
        stops at once or after `overlap_hours` (at most 168).

        Raises:
            `ValueError`: If an argument is malformed.
            [`authz.AccessDeniedError`]: `browser_only`, `not_found` (not the
                caller's live token), `platform_admin_required`.
        """
        days = _days(expires_in_days)
        if (
            not isinstance(overlap_hours, int)
            or isinstance(overlap_hours, bool)
            or not 0 <= overlap_hours <= MAX_OVERLAP.days * 24
        ):
            raise ValueError(f"overlap_hours must be 0 to {MAX_OVERLAP.days * 24}")
        details: dict[str, object] = {"expires_in_days": days, "overlap_hours": overlap_hours}
        self._browser(principal, ROTATE_EVENT, details)
        tid = _uuid(token_id)
        issued: IssuedToken | None = None
        refusal = "not_found"
        old: ApiToken | None = None
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "rotate an API token") as cursor,
        ):
            old = self.store.get(tid, cursor=cursor) if tid else None
            if old is None or old.user_id != principal.user_id:
                old = None
            elif old.has(ADMIN_SCOPE) and not is_platform_admin(cursor, principal.user_id):
                refusal = "platform_admin_required"
            else:
                now = _now(cursor)
                issued = self.store.rotate(
                    old,
                    expires_at=now + timedelta(days=days),
                    overlap=timedelta(hours=overlap_hours),
                    cursor=cursor,
                )
        if issued is None:
            self._record(
                principal, ROTATE_EVENT, "denied", token=old, reason=refusal, details=details
            )
            raise _deny(refusal)
        self._sealed(
            principal,
            ROTATE_EVENT,
            issued,
            {
                **details,
                "replaced": str(issued.token.rotated_from),
                "admin": issued.token.has(ADMIN_SCOPE),
            },
            required=issued.token.has(ADMIN_SCOPE),
        )
        return issued

    def revoke_own(self, principal: Principal, token_id: UUID | str) -> bool:
        """
        Revokes one of the caller's tokens. Returns whether it was live.

        Raises:
            [`authz.AccessDeniedError`]: `browser_only`, `not_found`.
        """
        self._browser(principal, REVOKE_EVENT, {})
        return self._revoke(principal, token_id, own=True, reason=None)

    def _revoke(
        self, principal: Principal, token_id: UUID | str, *, own: bool, reason: str | None
    ) -> bool:
        tid = _uuid(token_id)
        token: ApiToken | None = None
        changed = False
        allowed = False
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "revoke an API token") as cursor,
        ):
            token = self.store.get(tid, cursor=cursor) if tid else None
            if own:
                allowed = token is not None and token.user_id == principal.user_id
            else:
                allowed = is_platform_admin(cursor, principal.user_id)
            if allowed and token is not None:
                changed = self.store.revoke(
                    token.id,
                    reason="owner" if own else "admin",
                    by_user_id=principal.user_id,
                    cursor=cursor,
                )
        details: dict[str, object] = {"admin": not own}
        if not allowed:
            refusal = "not_found" if own else "platform_admin_required"
            self._record(principal, REVOKE_EVENT, "denied", reason=refusal, details=details)
            raise _deny(refusal)
        if token is None:
            self._record(principal, REVOKE_EVENT, "denied", reason="not_found", details=details)
            raise _deny("not_found")
        self._record(
            principal,
            REVOKE_EVENT,
            "succeeded",
            token=token,
            details={**details, "changed": changed, "note": reason},
            required=not own,
        )
        return changed

    def admin_list(
        self, principal: Principal, *, user_id: UUID | str | None = None
    ) -> list[TokenView]:
        """
        Everyone's tokens (or one User's), newest first, for an active
        `platform_admin` through a browser session; recorded in the audit log.

        Raises:
            [`authz.AccessDeniedError`]: `browser_only`, `platform_admin_required`.
        """
        uid = _uuid(user_id) if user_id is not None else None
        if user_id is not None and uid is None:
            raise _deny("not_found")
        details: dict[str, object] = {"user_filter": uid is not None}
        self._browser(principal, LIST_EVENT, details)
        with (
            self.database.connection() as conn,
            transaction(self.database, conn, "list API tokens") as cursor,
        ):
            allowed = is_platform_admin(cursor, principal.user_id)
        if not allowed:
            self._record(
                principal, LIST_EVENT, "denied", reason="platform_admin_required", details=details
            )
            raise _deny("platform_admin_required")
        tokens = self.store.list_tokens(user_id=uid, limit=500)
        names: dict[UUID, tuple[str | None, str | None]] = {}
        if tokens:
            with transaction(self.database, None, "name API token owners") as cursor:
                names = {
                    row["id"]: (row["display_name"], row["email"])
                    for row in cursor.execute(
                        "SELECT id, display_name, email FROM users WHERE id = ANY(%s)",
                        (list({t.user_id for t in tokens}),),
                    ).fetchall()
                }
        self.audit.record(
            LIST_EVENT,
            "succeeded",
            actor_user_id=principal.user_id,
            session_id=principal.session_id,
            target_user_id=uid,
            details={**details, "admin": True, "count": len(tokens)},
            interface="http",
        )
        return [TokenView(t, *names.get(t.user_id, (None, None))) for t in tokens]

    def admin_revoke(self, principal: Principal, token_id: UUID | str, *, reason: object) -> bool:
        """
        Revokes anyone's token, for an active `platform_admin` through a browser
        session, with a reason for the audit log. Returns whether it was live.

        Raises:
            `ValueError`: If the reason is missing.
            [`authz.AccessDeniedError`]: `browser_only`, `platform_admin_required`,
                `not_found`.
        """
        note = require_reason(reason if isinstance(reason, str) else None)
        self._browser(principal, REVOKE_EVENT, {"admin": True})
        return self._revoke(principal, token_id, own=False, reason=note[:200])

    # The Usage API ---------------------------------------------------------------

    def authenticate(self, value: str) -> ApiToken | None:
        """The live token a bearer value names, or `None`."""
        return self.store.authenticate(value)

    def denied(self, token: ApiToken | None, reason: str, details: dict[str, object]) -> None:
        """Records a refused Usage API call."""
        self.audit.record(
            USAGE_EVENT,
            "denied",
            actor_user_id=token.user_id if token else None,
            resource_type="api_token" if token else None,
            resource_id=str(token.id) if token else None,
            reason=reason,
            details={"via": "token", **details},
            interface="http",
        )

    def usage(self, token: ApiToken, query: UsageQuery) -> UsagePage:
        """
        One page of GPU-hours the token may read now (see the module documentation).

        Raises:
            [`authz.AccessDeniedError`]: `unauthenticated` if the token stopped
                being live since it was checked, `not_found` if the query names a
                Project it may not read; recorded.
        """

        def read(cursor: psycopg.Cursor[dict[str, Any]]) -> UsagePage | str:
            return self._usage(cursor, token, query)

        answer = gpu_usage.read_snapshot(self.database, "read GPU usage for a token", read)
        if isinstance(answer, str):
            self.denied(token, answer, query.shape())
            raise _deny("unauthenticated" if answer == "token_inactive" else "not_found")
        self.audit.record(
            USAGE_EVENT,
            "succeeded",
            actor_user_id=token.user_id,
            resource_type="api_token",
            resource_id=str(token.id),
            details={
                **query.shape(),
                "rows": len(answer.rows),
                "admin": answer.admin,
                "identity": answer.identity,
            },
            interface="http",
        )
        return answer

    def _usage(
        self, cursor: psycopg.Cursor[dict[str, Any]], token: ApiToken, query: UsageQuery
    ) -> UsagePage | str:
        """The page, or why it is refused."""
        owner = token.user_id
        live = cursor.execute(
            "SELECT now() AS now FROM api_tokens t "
            "JOIN users u ON u.id = t.user_id AND u.status = 'active' "
            "WHERE t.id = %s AND t.revoked_at IS NULL AND t.expires_at > now()",
            (token.id,),
        ).fetchone()
        if live is None:
            return "token_inactive"
        as_of = live["now"]
        admin = token.has(ADMIN_SCOPE) and is_platform_admin(cursor, owner)
        identity = token.has(IDENTITY_SCOPE)
        group_by = query.group_by
        per_user = "user" in group_by or query.user_ids is not None

        managed: dict[UUID, set[UUID]] = {}
        if admin:
            readable: set[UUID] | None = None if token.all_projects else set(token.project_ids)
        else:
            roles = {
                row["project_id"]: row["role"]
                for row in cursor.execute(
                    "SELECT m.project_id, m.role FROM project_memberships m "
                    "JOIN projects p ON p.id = m.project_id AND p.deleted_at IS NULL "
                    "WHERE m.user_id = %s AND m.support_expires_at IS NULL",
                    (owner,),
                ).fetchall()
                if row["role"] in PROJECT_ROLES and token.covers(row["project_id"])
            }
            readable = set(roles)
            ids = [pid for pid, role in roles.items() if role in _MANAGERS]
            for pid in ids:
                managed[pid] = set()
            if ids and per_user:
                for row in cursor.execute(
                    "SELECT m.project_id, m.user_id FROM project_memberships m "
                    f"WHERE m.project_id = ANY(%s) AND {LIVE_MEMBERSHIP}",
                    (ids,),
                ).fetchall():
                    managed[row["project_id"]].add(row["user_id"])

        if query.project_ids is not None:
            if readable is not None and not set(query.project_ids) <= readable:
                return "not_found"
            project_ids: Collection[UUID] | None = query.project_ids
        else:
            project_ids = None if readable is None else sorted(readable)

        platform_ids: list[UUID] | None = None
        platforms: dict[UUID, str] = {}
        if query.platforms is not None:
            wanted_ids = [UUID(p) for p in query.platforms if _is_uuid(p)]
            slugs = [p for p in query.platforms if not _is_uuid(p)]
            platform_ids = [
                row["id"]
                for row in cursor.execute(
                    "SELECT id FROM hpc_platforms WHERE id = ANY(%s) OR slug = ANY(%s)",
                    (wanted_ids, slugs),
                ).fetchall()
            ]
        usage_filter = UsageFilter(
            query.start,
            query.end,
            project_ids=project_ids,
            user_ids=query.user_ids,
            platform_ids=platform_ids,
            gpu_types=query.gpu_types,
        )
        # A non-administrator's per-person rows are decided per Project, then summed
        # up to the query's groups.
        restrict = per_user and not admin
        inner = tuple(group_by)
        if restrict:
            inner = tuple(dict.fromkeys((*group_by, "project", "user")))
        counted = gpu_usage.gpu_usage(cursor, usage_filter, inner)
        left_out = gpu_usage.uncounted(
            cursor, usage_filter, tuple(g for g in inner if g != "gpu_type")
        )
        # The CPU-hours are by owner, Project, Platform and period, never by GPU
        # type: a query that groups or filters by GPU type has none of them.
        by_type = "gpu_type" in inner or query.gpu_types is not None
        cpu_inner = tuple(g for g in inner if g != "gpu_type")
        cpu_counted = () if by_type else gpu_usage.cpu_usage(cursor, usage_filter, cpu_inner)
        cpu_left_out = () if by_type else gpu_usage.cpu_uncounted(cursor, usage_filter, cpu_inner)

        def visible(project_id: UUID | None, user_id: UUID | None) -> str | None:
            """The owner kind of a (Project, person) pair the token may see, else None."""
            if not restrict:
                if user_id is None:
                    return "service"
                return "user"
            if user_id == owner:
                return "user"
            members = managed.get(project_id) if project_id is not None else None
            if members is None:
                return None
            if user_id is None:
                return "service"
            if user_id in members:
                return "user"
            # Members who left are seen only together: a filter naming one of them
            # would single their figures out, so it answers as an unknown id does.
            return None if query.user_ids is not None else "former"

        rows: dict[tuple[str, ...], _Bucket] = {}

        def bucket(
            part: GpuUsage | CpuUsage | Uncounted,
            gpu_type: str | None,
            *,
            typed: bool = True,
        ) -> _Bucket | None:
            kind = visible(part.project_id, part.user_id) if per_user else None
            if per_user and kind is None:
                return None
            values: dict[str, Any] = {}
            if "user" in group_by:
                values["owner_kind"] = kind
                values["user_id"] = part.user_id if kind == "user" else None
                values["service_principal_id"] = (
                    part.service_principal_id if kind == "service" else None
                )
            if "project" in group_by:
                values["project_id"] = part.project_id
            if "platform" in group_by:
                values["platform_id"] = part.platform_id
            if "gpu_type" in group_by and typed:
                values["gpu_type"] = gpu_type
            if "day" in group_by or "month" in group_by:
                values["period"] = part.period
            key = _key(group_by, values)
            entry = rows.get(key)
            if entry is None:
                entry = rows[key] = _Bucket(values)
            if part.project_id is not None:
                entry.projects.add(part.project_id)
            return entry

        for part in counted:
            entry = bucket(part, part.gpu_type)
            if entry is not None:
                entry.gpu_seconds += part.gpu_seconds
                entry.attempts += part.attempts
        for part in left_out:
            entry = bucket(part, None)
            if entry is not None:
                for i, n in enumerate(
                    (part.running, part.pending, part.unavailable, part.incomplete)
                ):
                    entry.uncounted[i] += n
        for part in cpu_counted:
            entry = bucket(part, None, typed=False)
            if entry is not None:
                entry.cpu_seconds += part.cpu_seconds
                entry.cpu_attempts += part.attempts
        for part in cpu_left_out:
            entry = bucket(part, None, typed=False)
            if entry is not None:
                for i, n in enumerate(
                    (part.running, part.pending, part.unavailable, part.incomplete)
                ):
                    entry.cpu_uncounted[i] += n

        ordered = sorted(rows)
        if query.after is not None:
            ordered = [k for k in ordered if k > query.after]
        page = ordered[: query.limit]
        next_key = page[-1] if len(ordered) > query.limit else None

        names: dict[UUID, tuple[str | None, str | None]] = {}
        if identity and "user" in group_by:
            shown = {
                rows[k].values["user_id"] for k in page if rows[k].values.get("user_id") is not None
            }
            if not admin:
                shown = {
                    uid
                    for uid in shown
                    if uid == owner or any(uid in members for members in managed.values())
                }
            if shown:
                names = {
                    row["id"]: (row["display_name"], row["email"])
                    for row in cursor.execute(
                        "SELECT id, display_name, email FROM users WHERE id = ANY(%s)",
                        (list(shown),),
                    ).fetchall()
                }

        result: list[UsageRow] = []
        identity_shown = False
        for k in page:
            entry = rows[k]
            values = entry.values
            uid = values.get("user_id")
            name = email = None
            # A manager sees a member's identity only in the Projects they manage.
            if (
                uid is not None
                and uid in names
                and (
                    admin
                    or uid == owner
                    or "project" not in group_by
                    or any(uid in managed.get(pid, ()) for pid in entry.projects)
                )
            ):
                name, email = names[uid]
                identity_shown = True
            result.append(
                UsageRow(
                    k,
                    entry.gpu_seconds,
                    entry.attempts,
                    Uncounted(
                        entry.uncounted[0],
                        entry.uncounted[1],
                        entry.uncounted[2],
                        entry.uncounted[3],
                    ),
                    owner_kind=values.get("owner_kind"),
                    user_id=values.get("user_id"),
                    service_principal_id=values.get("service_principal_id"),
                    project_id=values.get("project_id"),
                    platform_id=values.get("platform_id"),
                    gpu_type=values.get("gpu_type"),
                    period=values.get("period"),
                    email=email,
                    display_name=name,
                    cpu_seconds=entry.cpu_seconds if not by_type else None,
                    cpu_attempts=entry.cpu_attempts if not by_type else None,
                    cpu_uncounted=(
                        Uncounted(
                            entry.cpu_uncounted[0],
                            entry.cpu_uncounted[1],
                            entry.cpu_uncounted[2],
                            entry.cpu_uncounted[3],
                        )
                        if not by_type
                        else None
                    ),
                )
            )
        ids = {r.platform_id for r in result if r.platform_id is not None}
        cpu_only: set[UUID] = set()
        if ids:
            for row in cursor.execute(
                "SELECT id, slug, gpu FROM hpc_platforms WHERE id = ANY(%s)", (list(ids),)
            ).fetchall():
                platforms[row["id"]] = row["slug"]
                if row["gpu"] == "none":
                    cpu_only.add(row["id"])
        return UsagePage(
            query,
            as_of,
            result,
            next_key,
            platforms,
            identity_shown,
            admin,
            frozenset(cpu_only),
        )


@dataclass
class _Bucket:
    """One answer row being summed: its group values, figures and Projects."""

    values: dict[str, Any]
    gpu_seconds: int = 0
    attempts: int = 0
    uncounted: list[int] = field(default_factory=lambda: [0, 0, 0, 0])
    projects: set[UUID] = field(default_factory=set)
    cpu_seconds: int = 0
    cpu_attempts: int = 0
    cpu_uncounted: list[int] = field(default_factory=lambda: [0, 0, 0, 0])


def _now(cursor: psycopg.Cursor[dict[str, Any]]) -> datetime:
    """The transaction's time, the clock every expiry is measured on."""
    row = cursor.execute("SELECT now() AS now").fetchone()
    assert row is not None
    return row["now"]


def _key(group_by: Sequence[str], values: dict[str, Any]) -> tuple[str, ...]:
    """A row's sort key: its groups in a fixed order, as text, so pages are stable."""
    parts: list[str] = []
    if "day" in group_by or "month" in group_by:
        parts.append(values["period"].isoformat() if values["period"] else "")
    if "project" in group_by:
        parts.append(str(values["project_id"] or ""))
    if "user" in group_by:
        parts.append(values["owner_kind"] or "")
        parts.append(str(values["user_id"] or values["service_principal_id"] or ""))
    if "platform" in group_by:
        parts.append(str(values["platform_id"] or ""))
    if "gpu_type" in group_by:
        # Rows of attempts not yet recorded (no type) sort first.
        parts.append(values["gpu_type"] or "")
    return tuple(parts)


def _is_uuid(value: str) -> bool:
    return _uuid(value) is not None


def _uuid(value: object) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def _uuids(values: object, name: str) -> tuple[UUID, ...]:
    if not isinstance(values, list | tuple):
        raise ValueError(f"{name} must be a list of IDs")  # noqa: TRY004
    parsed = [_uuid(v) for v in values]
    if any(p is None for p in parsed):
        raise ValueError(f"{name} must be a list of IDs")
    unique = tuple(dict.fromkeys(p for p in parsed if p is not None))
    if len(unique) > MAX_PROJECTS:
        raise ValueError(f"{name} may name at most {MAX_PROJECTS}")
    return unique


def _days(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 365:
        raise ValueError("expires_in_days must be 1 to 365")
    return value


def _may_name(
    cursor: psycopg.Cursor[dict[str, Any]], user_id: UUID, pids: Collection[UUID], *, admin: bool
) -> bool:
    """Whether the creator may read every Project named now: a member of each
    (support access aside), or, for an administrator's token, each exists."""
    if admin:
        found = cursor.execute(
            "SELECT count(*) AS n FROM projects WHERE id = ANY(%s)", (list(pids),)
        ).fetchone()
    else:
        found = cursor.execute(
            "SELECT count(DISTINCT m.project_id) AS n FROM project_memberships m "
            "JOIN projects p ON p.id = m.project_id AND p.deleted_at IS NULL "
            "WHERE m.user_id = %s AND m.project_id = ANY(%s) AND m.support_expires_at IS NULL",
            (user_id, list(pids)),
        ).fetchone()
    return found is not None and found["n"] == len(pids)
