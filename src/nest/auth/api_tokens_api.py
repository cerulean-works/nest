"""
Personal API tokens and the Usage API (#457), served by the auth listener.

| Method | Route | Who | Does |
| --- | --- | --- | --- |
| `GET` | `/api/account/api-tokens` | Any signed-in User (browser) | Their tokens, revoked and expired ones included |
| `POST` | `/api/account/api-tokens` | Any signed-in User (browser) | Create one: `{"name", "scopes", "project_ids" or "all_projects": true, "expires_in_days"}`; answers `201` with the token's `value`, shown this once |
| `POST` | `/api/account/api-tokens/<id>/rotate` | Its owner (browser) | A new value: `{"expires_in_days", "overlap_hours" (0 to 168, default 0)}`; the old value stops at once or after the overlap |
| `POST` | `/api/account/api-tokens/<id>/revoke` | Its owner (browser) | Revoke it |
| `GET` | `/api/admin/api-tokens?user_id` | Active `platform_admin` (browser) | Everyone's tokens, or one User's, never a value |
| `POST` | `/api/admin/api-tokens/<id>/revoke` | Active `platform_admin` (browser) | Revoke anyone's: `{"reason"}` |
| `GET` | `/api/v1/usage` | A personal API token (Bearer) | GPU-hours the token may read now (see [`authz.api_tokens`]) |

The token management routes take a browser session and its same-origin check: a
token, or a CLI session, can neither create, rotate nor revoke one. A token is
accepted only by `/api/v1/usage`, only in the `Authorization: Bearer` header,
and only from a server: a request a browser sends (`Origin` or `Sec-Fetch-Site`)
is refused, and no CORS header is ever sent. Every other route, the Console and
the sign-in pages included, refuses a token (`403 forbidden`, `reason`
`api_token`), and the gRPC Controller does too.

`GET /api/v1/usage` takes `from` and `to` (as `/api/usage`), `group_by` (any of
`user`, `project`, `platform`, `gpu_type`, and `day` or `month`, comma-separated),
the filters `project_id`, `user_id`, `platform` (id or slug) and `gpu_type`
(repeated or comma-separated), `limit` (1 to 1000, default 500) and `cursor`. It
answers `api_version`, `as_of`, `from`, `to`, `group_by`, `rows` and
`next_cursor` (`null` on the last page). Each row holds its groups' keys
(`owner_kind`, `user_id`, `service_principal_id`, `project_id`, `platform`,
`gpu_type`, `period`), `gpu_hours`, `gpu_seconds`, `attempts_counted`, and the
attempts left out: `attempts_running`, `attempts_pending`,
`attempts_unavailable`, `attempts_incomplete`. The CPU-hours (#460) are on the
same row: `cpu_hours`, `cpu_seconds`, `cpu_attempts` and the attempts left out of
them, `cpu_attempts_running`, `cpu_attempts_pending`, `cpu_attempts_unavailable`
and `cpu_attempts_incomplete`. They are `null` on every row of a query that
groups or filters by `gpu_type`, since CPU-hours cannot be split by GPU type. `email` and `display_name` appear
only with `users.read_identity`, for people the token's owner may see. A
CPU-only Platform's rows answer `gpu_hours` and `gpu_seconds` as `null`. Rows sort
by their keys; a cursor is bound to its query and range.

Refusals: `401 unauthenticated` (no token, or one that is malformed, wrong,
expired, revoked or whose owner is no longer active: never which), `404
not_found` (a `project_id` the token may not read, whether or not it exists),
`403 forbidden` (`api_token` on any other route, `cross_origin` from a browser,
`token_only` for a session on `/api/v1`), `429 rate_limited` with `Retry-After`
(per token once it is checked; per address for failed checks),
and `400 invalid_request`.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from datetime import datetime
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from .._logging import get_logger
from ..authz.api_tokens import (
    MAX_PAGE,
    ApiTokenService,
    TokenView,
    UsagePage,
    UsageQuery,
    decode_cursor,
    encode_cursor,
)
from ..authz.policy import Principal
from ..authz.service import AccessDeniedError
from ..authz.usage import parse_range
from ..config import ACCOUNT_API_PATH, USAGE_V1_API_PATH
from ..db.api_tokens import API_TOKEN_PREFIX, ApiToken, IssuedToken
from .usage_api import _hours

if TYPE_CHECKING:
    from .web import _Handler

logger = get_logger("nest.auth.api_tokens")

__all__ = ["RateLimiter", "account_api", "admin_api_tokens", "token_api"]

API_TOKENS_PATH = ACCOUNT_API_PATH + "/api-tokens"

ADMIN_TOKEN_ROUTES: dict[tuple[str, ...], tuple[str, ...]] = {
    ("api-tokens",): ("GET",),
    ("api-tokens", "{id}", "revoke"): ("POST",),
}
"""The `/api/admin` routes of this module."""

RATE_LIMIT = 60
"""Usage API calls one token may make per [`auth.api_tokens_api.RATE_WINDOW`]."""

RATE_WINDOW = 60.0
"""Seconds."""

USAGE_PARAMETERS = frozenset(
    ("from", "to", "group_by", "project_id", "user_id", "platform", "gpu_type", "limit", "cursor")
)
"""The query parameters of `GET /api/v1/usage`, as `docs/source/usage-api.openapi.json`
describes them."""

FAILURE_LIMIT = 300
"""Failed token checks answered `401` per peer address per window; past it they are
answered `429`. A valid token is never charged to it or refused by it."""

_UNAUTHENTICATED = {"WWW-Authenticate": 'Bearer realm="nest"'}


class RateLimiter:
    """
    At most `limit` calls per `window` seconds for each key (a token's id), in
    this process. Keys are forgotten oldest first beyond `max_keys`, so random
    ids cannot grow it without bound.
    """

    def __init__(
        self, limit: int = RATE_LIMIT, window: float = RATE_WINDOW, *, max_keys: int = 10_000
    ):
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._calls: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def acquire(self, key: str, now: float | None = None) -> float:
        """Counts a call; returns `0` if allowed, else the seconds to wait."""
        now = time.monotonic() if now is None else now
        with self._lock:
            calls = self._calls.pop(key, None) or deque()
            while calls and calls[0] <= now - self.window:
                calls.popleft()
            wait = 0.0
            if len(calls) >= self.limit:
                wait = calls[0] + self.window - now
            else:
                calls.append(now)
            self._calls[key] = calls
            while len(self._calls) > self.max_keys:
                self._calls.popitem(last=False)
            return max(wait, 0.0)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def token_json(token: ApiToken, now: datetime | None = None) -> dict[str, object]:
    """A token as its owner or an administrator sees it: never its value or hash."""
    now = now or datetime.now(token.created_at.tzinfo)
    state = "revoked" if token.revoked_at else "expired" if token.expires_at <= now else "active"
    return {
        "id": str(token.id),
        "user_id": str(token.user_id),
        "name": token.name,
        "prefix": API_TOKEN_PREFIX + token.id.hex[:8],
        "scopes": list(token.scopes),
        "all_projects": token.all_projects,
        "project_ids": [str(p) for p in token.project_ids],
        "created_at": _iso(token.created_at),
        "expires_at": _iso(token.expires_at),
        "last_used_at": _iso(token.last_used_at),
        "revoked_at": _iso(token.revoked_at),
        "revoked_reason": token.revoked_reason,
        "rotated_from": str(token.rotated_from) if token.rotated_from else None,
        "state": state,
    }


def _issued_json(issued: IssuedToken) -> dict[str, object]:
    return {**token_json(issued.token), "value": issued.value}


def _view_json(view: TokenView) -> dict[str, object]:
    return {
        **token_json(view.token),
        "owner": {"display_name": view.owner_name, "email": view.owner_email},
    }


def account_api(handler: _Handler, method: str, path: str, who: Principal, body: dict) -> None:
    """`/api/account/api-tokens` and below: the caller's own tokens."""
    service: ApiTokenService = handler.app.api_tokens
    if path.rstrip("/") == API_TOKENS_PATH:
        if not handler._route(method, ("GET", "POST")):
            return
        if method == "GET":
            tokens = service.list_own(who)
            handler._json(HTTPStatus.OK, {"tokens": [token_json(t) for t in tokens]})
            return
        issued = service.create(
            who,
            name=body.get("name"),
            scopes=body.get("scopes"),
            all_projects=body.get("all_projects", False),
            project_ids=body.get("project_ids", []),
            expires_in_days=body.get("expires_in_days"),
        )
        handler._json(HTTPStatus.CREATED, _issued_json(issued))
        return
    rest = path[len(API_TOKENS_PATH) :].strip("/").split("/")
    if not path.startswith(API_TOKENS_PATH + "/") or len(rest) != 2 or _uuid(rest[0]) is None:
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        return
    if rest[1] not in ("rotate", "revoke"):
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        return
    if not handler._route(method, ("POST",)):
        return
    if rest[1] == "revoke":
        changed = service.revoke_own(who, rest[0])
        handler._json(HTTPStatus.OK, {"revoked": changed})
        return
    issued = service.rotate(
        who,
        rest[0],
        expires_in_days=body.get("expires_in_days"),
        overlap_hours=body.get("overlap_hours", 0),
    )
    handler._json(HTTPStatus.CREATED, _issued_json(issued))


def admin_api_tokens(
    handler: _Handler,
    method: str,
    route: tuple[str, ...],
    parts: list[str],
    who: Principal,
    body: dict,
) -> None:
    """`/api/admin/api-tokens`: everyone's tokens, for platform administrators."""
    service: ApiTokenService = handler.app.api_tokens
    if route == ("api-tokens",):
        user = handler._query_value("user_id")
        views = service.admin_list(who, user_id=user)
        handler._json(HTTPStatus.OK, {"tokens": [_view_json(v) for v in views]})
        return
    changed = service.admin_revoke(who, parts[1], reason=body.get("reason"))
    handler._json(HTTPStatus.OK, {"revoked": changed})


def _uuid(value: str) -> UUID | None:
    try:
        return UUID(value) if len(value) == 36 else None
    except ValueError:
        return None


# The Usage API -------------------------------------------------------------------


def _values(query: dict[str, list[str]], name: str) -> tuple[str, ...] | None:
    """A repeated or comma-separated parameter; `None` when absent."""
    if name not in query:
        return None
    values = [v.strip() for raw in query[name] for v in raw.split(",")]
    if any(not v for v in values):
        raise ValueError(f"{name} has an empty value")
    return tuple(dict.fromkeys(values))


def _one(query: dict[str, list[str]], name: str) -> str | None:
    values = query.get(name)
    if values is None:
        return None
    if len(values) != 1:
        raise ValueError(f"give {name} once")
    return values[0]


def parse_usage_query(raw: str) -> UsageQuery:
    """
    Reads a Usage API query string.

    Raises:
        `ValueError`: If any parameter is malformed or unknown.
    """
    query = parse_qs(raw, keep_blank_values=True, max_num_fields=400, strict_parsing=False)
    unknown = set(query) - USAGE_PARAMETERS
    if unknown:
        raise ValueError(f"unknown parameter {min(unknown)}")
    cursor = _one(query, "cursor")
    after: tuple[str, ...] | None = None
    start_text, end_text = _one(query, "from"), _one(query, "to")
    fingerprint: str | None = None
    if cursor:
        fingerprint, cursor_from, cursor_to, after = decode_cursor(cursor)
        # A cursor pins the range of its first page, so later pages read the same one.
        if (start_text and start_text != cursor_from) or (end_text and end_text != cursor_to):
            raise ValueError("cursor belongs to another range")
        start_text, end_text = cursor_from, cursor_to
    start, end = parse_range(start_text, end_text)
    group_by = _values(query, "group_by") or ()
    projects = _values(query, "project_id")
    users = _values(query, "user_id")
    for name, ids in (("project_id", projects), ("user_id", users)):
        if ids is not None and any(_uuid(v) is None for v in ids):
            raise ValueError(f"{name} must hold IDs")
    limit_text = _one(query, "limit")
    if limit_text is not None and not (limit_text.isascii() and limit_text.isdigit()):
        raise ValueError(f"limit must be 1 to {MAX_PAGE}")
    parsed = UsageQuery(
        start,
        end,
        group_by=group_by,
        project_ids=tuple(UUID(v) for v in projects) if projects is not None else None,
        user_ids=tuple(UUID(v) for v in users) if users is not None else None,
        platforms=_values(query, "platform"),
        gpu_types=_values(query, "gpu_type"),
        limit=int(limit_text) if limit_text else 500,
        after=after,
    )
    if fingerprint is not None and fingerprint != parsed.fingerprint():
        raise ValueError("cursor belongs to another query")
    return parsed


def usage_page_json(page: UsagePage) -> dict[str, object]:
    """The Usage API answer."""
    group_by = page.query.group_by
    rows: list[dict[str, object]] = []
    for row in page.rows:
        item: dict[str, object] = {}
        if "user" in group_by:
            item["owner_kind"] = row.owner_kind
            item["user_id"] = str(row.user_id) if row.user_id else None
            item["service_principal_id"] = (
                str(row.service_principal_id) if row.service_principal_id else None
            )
            if row.email is not None or row.display_name is not None:
                item["email"] = row.email
                item["display_name"] = row.display_name
        if "project" in group_by:
            item["project_id"] = str(row.project_id) if row.project_id else None
        # A CPU-only Platform (#460) has no GPU-hours to count: n/a, not zero.
        cpu_only = row.platform_id is not None and row.platform_id in page.cpu_only
        if "platform" in group_by:
            item["platform"] = (
                {
                    "id": str(row.platform_id),
                    "slug": page.platforms.get(row.platform_id),
                    "gpu": "none" if cpu_only else "available",
                }
                if row.platform_id
                else None
            )
        if "gpu_type" in group_by:
            item["gpu_type"] = row.gpu_type
        if "day" in group_by or "month" in group_by:
            item["period"] = row.period.isoformat() if row.period else None
        left = row.uncounted
        item.update(
            {
                "gpu_hours": None if cpu_only else _hours(row.gpu_seconds),
                "gpu_seconds": None if cpu_only else row.gpu_seconds,
                "attempts_counted": row.attempts_counted,
                "attempts_running": left.running,
                "attempts_pending": left.pending,
                "attempts_unavailable": left.unavailable,
                "attempts_incomplete": left.incomplete,
                "cpu_hours": None if row.cpu_seconds is None else _hours(row.cpu_seconds),
                "cpu_seconds": row.cpu_seconds,
                "cpu_attempts": row.cpu_attempts,
                "cpu_attempts_running": row.cpu_uncounted.running if row.cpu_uncounted else None,
                "cpu_attempts_pending": row.cpu_uncounted.pending if row.cpu_uncounted else None,
                "cpu_attempts_unavailable": (
                    row.cpu_uncounted.unavailable if row.cpu_uncounted else None
                ),
                "cpu_attempts_incomplete": (
                    row.cpu_uncounted.incomplete if row.cpu_uncounted else None
                ),
            }
        )
        rows.append(item)
    query = page.query
    return {
        "api_version": "v1",
        "as_of": page.as_of.isoformat(),
        "from": query.start.isoformat(),
        "to": query.end.isoformat(),
        "group_by": list(group_by),
        "rows": rows,
        "next_cursor": encode_cursor(query, page.next_key) if page.next_key else None,
    }


def _rate_limited(handler: _Handler, wait: float) -> None:
    retry = max(1, int(wait + 0.999))
    handler._json(
        HTTPStatus.TOO_MANY_REQUESTS,
        {"error": "rate_limited", "retry_after": retry},
        headers={"Retry-After": str(retry)},
    )


def token_api(handler: _Handler, method: str, path: str, value: str) -> None:
    """
    A request bearing a personal API token. Only `GET /api/v1/usage` is served,
    to servers; everything else is refused before or after the token is checked.
    """
    if handler.headers.get("Origin") is not None or handler.headers.get("Sec-Fetch-Site"):
        logger.warning("API token request refused reason=browser_origin")
        handler._json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "reason": "cross_origin"})
        return
    service: ApiTokenService | None = getattr(handler.app, "api_tokens", None)
    failures: RateLimiter = handler.app.api_token_failures
    peer = str(handler.client_address[0])
    # A check is one HMAC and one lookup by primary key, as a session's is. Failed
    # checks are counted by address and answered 429 past the limit; a valid token
    # always passes it, so a flood of bad ones locks no integration out. A token's
    # own allowance is charged only once it is proven: knowing its id is not enough.
    token = service.authenticate(value) if service is not None else None
    if service is None or token is None:
        if wait := failures.acquire(peer):
            _rate_limited(handler, wait)
            return
        handler._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthenticated"}, _UNAUTHENTICATED)
        return
    # Every call a proven token makes is audited, refusals too; never the raw query.
    route = "usage" if path.rstrip("/") == USAGE_V1_API_PATH else "other"
    if wait := handler.app.api_token_limiter.acquire(str(token.id)):
        service.denied(token, "rate_limited", {"route": route, "method": method})
        _rate_limited(handler, wait)
        return
    if route != "usage":
        service.denied(token, "api_token", {"route": "other", "method": method})
        handler._json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "reason": "api_token"})
        return
    if method != "GET":
        service.denied(token, "method_not_allowed", {"route": route, "method": method})
        handler._not_allowed("GET")
        return
    try:
        query = parse_usage_query(urlsplit(handler.path).query)
    except ValueError:
        service.denied(token, "invalid_request", {"route": route, "method": method})
        handler._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request"})
        return
    try:
        page = service.usage(token, query)
    except AccessDeniedError as exc:
        if exc.reason == "unauthenticated":
            handler._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthenticated"}, _UNAUTHENTICATED)
        else:
            handler._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        return
    handler._json(HTTPStatus.OK, usage_page_json(page))
