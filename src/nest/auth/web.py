"""
The Controller's auth listener: a small HTTP server for the browser side of
Google sign-in.

It serves these routes and nothing else:

- `GET /auth/google/login` stores a pending sign-in, sets the sign-in cookie, and
  redirects to Google.
- `GET <path of NEST_GOOGLE_REDIRECT_URL>` is Google's callback. It finishes the
  sign-in and sets the session (access token) and refresh cookies.
- `GET /auth/session` describes the session of the presented access token.
- `POST /auth/session/refresh` rotates the refresh session and issues a new access
  token.
- `POST /auth/session/logout` revokes the session and clears both cookies.
- `/auth/cli/*` serve browser-approved CLI sign-in (see [`auth.CLISignIn`]): the
  CLI's JSON routes `POST /auth/cli/start`, `/auth/cli/token`, `/auth/cli/refresh`
  and `/auth/cli/logout` and `GET /auth/cli/session`, and the browser's approval
  page `GET`/`POST /auth/cli/approve`.
- `/api/projects` and below serve the Projects API (see *Share Projects and manage
  roles*). Every request is authorized by [`authz.ProjectService`], and its
  invitation routes by [`authz.InvitationService`].
- `GET /api/projects/<id>/platforms` lists a Project's eligible HPC Platforms, its
  default Platform and what a request naming none resolves to, and `POST
  /api/projects/<id>/platforms/default` lets its Owners and Admins choose or clear
  that default among the eligible Platforms (see [`authz.PlatformCatalog`]).
- `GET /api/usage`, `GET /api/projects/<id>/usage` and `GET /api/admin/usage` show
  GPU-hours read-only: the caller's own, a Project's (each member's to its Owners
  and Admins) and everything to platform administrators (#456, see
  [`auth.usage_api`] and [`authz.UsageService`]).
- `GET /api/projects/<id>/limits` describes a Project's usage limits, its
  Platforms' ceilings and its current use to any member, and `POST
  /api/projects/<id>/limits` and `/limits/clear` let its Owners and Admins set and
  clear them (see [`authz.LimitService`]).
- `/api/projects/<id>/ci-access` and below let a Project's Owners and Admins
  request, withdraw and revoke CI access, and `/api/admin/ci-access` lets platform
  administrators approve, reject or revoke it (G02e, see [`authz.CIAccessService`]
  and [`auth.ci_access_api`]).
- `/api/projects/<id>/executions` and below list the Project's executions on the
  served Platform and show one, its log and its cancellation (G01/G02b, see
  [`auth.executions_api`]), decided by the Controller's own execution checks;
  `GET /api/executions/lookup?q=` finds a run by Slurm job ID or Execution ID in
  every Project the caller may list (#491).
- `/api/organizations` and below serve Organization CRUD and membership (see
  [`authz.OrganizationService`]).
- `GET /api/platforms` lists the HPC Platforms the signed-in User may use, with the
  server's default for them, and `GET /api/platforms/<id or slug>` describes one
  (see [`authz.PlatformCatalog`]). Platforms the User is not authorized for are
  answered as not found. No host, port or host key is ever returned.
- `/api/admin` and below serve the privileged management API, for active
  `platform_admin`s only (see [`authz.AdminService`] and *Privileged management
  API*).
- `POST /auth/workload/token` exchanges a CI workload identity token (a GitHub
  Actions OIDC token) for a short-lived service session, `GET
  /auth/workload/session` describes one and `POST /auth/workload/logout` ends it
  (see [`auth.WorkloadExchange`]). Served only with `NEST_WORKLOAD_OIDC_AUDIENCE`.
- `GET /api/workload/projects[/<id>]` is the only API a service session may call:
  the Projects it was granted, with its capabilities (see
  [`authz.ServiceAccess`]). Every other API answers a service session `403`.
- `/api/invitations` and below serve the signed-in User's own invitations, and
  `GET`/`POST /invitations/accept` is the browser page that reviews and accepts an
  invitation link (see *Invite people to a Project*).
- `GET /console` and its two static files serve the browser Management Console
  (see *Manage Projects in the browser*), which calls the
  routes above with the session cookies. `GET /auth/google/login?next=console`
  returns to it after sign-in. `GET /` redirects to it.

The canonical origin is the one of `NEST_GOOGLE_REDIRECT_URL`. During a move of
the sign-in origin, `NEST_AUTH_LEGACY_ORIGINS` names the earlier ones, recognized
by the request's `Host`: there, browser pages (`/`, the Console, the CLI approval
and invitation pages, the sign-in start) redirect to the same page on the
canonical origin by `GET` only; Google's callback is never forwarded (the user
signs in again); browser session cookies are never accepted for the API, the
session description or a refresh (`410`, `legacy_origin`), but logout still
revokes the session; and the CLI's and CI's JSON routes, which carry no cookie,
work as before, so an older CLI that still names the earlier origin keeps signing
in and refreshing. Nothing moves a session or cookie from one origin to another.

The listener speaks plain HTTP. Put it behind a TLS-terminating reverse proxy that
serves `NEST_GOOGLE_REDIRECT_URL` and forwards paths unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qs, quote, urlsplit
from uuid import UUID

from .. import signals
from .._logging import get_logger
from ..audit import audit_interface
from ..authz import (
    MAX_BATCH,
    AccessDeniedError,
    AdminService,
    BatchOutcome,
    BatchTooLargeError,
    ExecutionAccess,
    InvitationRateLimitError,
    InvitationService,
    LastPlatformAdminError,
    Organization,
    OrganizationMembership,
    OrganizationRuleError,
    OrganizationService,
    PlatformCatalog,
    PlatformResolutionError,
    PlatformSummary,
    Principal,
    ProjectPlatforms,
    ProjectService,
    ProviderPolicy,
    UserDeletionBlockedError,
)
from ..authz.api_tokens import ApiTokenService
from ..authz.ci_access import CIAccessService, CIAccessSettings
from ..authz.email_test import EmailTestService
from ..authz.limits import LimitService, ProjectLimitsView
from ..authz.usage import UsageService
from ..authz.workload import (
    ServiceAccess,
    ServiceCaller,
    ServiceDeniedError,
    is_service_token,
)
from ..config import (
    ACCOUNT_API_PATH,
    ACCOUNT_LOCALE_PATH,
    ADMIN_API_PATH,
    API_V1_PATH,
    AUTH_CLI_PREFIX,
    AUTH_SESSION_PATHS,
    CLI_SCOPES,
    CONNECT_API_PATH,
    CONSOLE_PATH,
    DEFAULT_SERVICE_SESSION_LIMIT_MAX,
    INVITATION_PAGE_PATH,
    INVITATIONS_API_PATH,
    ORGANIZATIONS_API_PATH,
    PLATFORMS_API_PATH,
    PROJECTS_API_PATH,
    USAGE_API_PATH,
    AdmissionLimits,
    ConsoleConnectConfig,
    GoogleAuthConfig,
)
from ..db import (
    Acceptance,
    AccessGrant,
    AccountLinkNotFoundError,
    AlreadyInvitedError,
    Database,
    DatabaseError,
    DecidingSessionNotActiveError,
    DuplicateMemberError,
    EmailInvitation,
    EmailMismatchError,
    HostedPilotStore,
    InvitationNotFoundError,
    InvitationPreview,
    InvitationUnavailableError,
    InviteLink,
    MemberNotFoundError,
    Membership,
    NoAccountForEmailError,
    OwnerRuleError,
    PendingInvitation,
    PlatformNotFoundError,
    PlatformNotGrantedError,
    Project,
    ProjectAuditEvent,
    ProjectNotFoundError,
    Session,
    SessionRefreshError,
    SlurmAccountError,
    SlurmAccountNotFoundError,
    UserNotActiveError,
    UserNotFoundError,
    hash_token,
)
from ..db.api_tokens import is_api_token
from ..db.limits import (
    AboveCeilingError,
    LimitError,
    LimitLockedError,
    LimitVersionConflictError,
)
from .admin_api import admin_api, limits_view_json
from .api_tokens_api import FAILURE_LIMIT, RateLimiter, account_api, token_api
from .ci_access import GitHubRepositoryLookup
from .ci_access_api import project_ci_access_api
from .cli import (
    CLI_LOGIN_TTL,
    CLISignIn,
    CLISignInError,
    expires_in,
    format_user_code,
    normalize_user_code,
)
from .console import (
    CONSOLE_HEADERS,
    CONSOLE_INDEX_PATHS,
    CONSOLE_STYLESHEET,
    IMMUTABLE,
    LOCALE_COOKIE,
    PAGE_CSP,
    connect_payload,
    console_asset,
    console_locale,
    console_page,
    console_route,
)
from .executions_api import ExecutionConsole, execution_lookup_api, project_executions_api
from .google import SIGN_IN_TTL, GoogleSignIn, SignInError
from .listener import (
    RETRY_AFTER,
    LimitedHTTPServer,
    LimitedRequestHandler,
    RequestNotReceivedError,
)
from .usage_api import own_usage_api, project_usage_api
from .workload import WorkloadExchange, WorkloadExchangeError

if TYPE_CHECKING:
    from ..admission import RegistryAdmission
    from ..mail import EmailService
    from ..rpc_guard import TokenBuckets
    from ..settings_monitor import SettingsMonitor

logger = get_logger("nest.auth.web")

LOGIN_PATH = "/auth/google/login"
"""Route that starts a Google sign-in."""

SIGN_IN_COOKIE = "nest_google_signin"
"""Cookie binding a pending sign-in to the browser that started it."""

SESSION_PATH, REFRESH_PATH, LOGOUT_PATH = AUTH_SESSION_PATHS
"""Routes that describe, refresh and end the browser session."""

SESSION_COOKIE = "__Host-nest_session"
"""Browser session cookie, holding the short-lived access token, when the redirect
URL is `https://`."""

INSECURE_SESSION_COOKIE = "nest_session"
"""Browser session cookie for an `http://localhost` redirect URL, where browsers
refuse the `__Host-` prefix."""

REFRESH_COOKIE = "__Secure-nest_refresh"
"""Refresh cookie when the redirect URL is `https://`. Scoped to `/auth/session`,
so it is sent only to refresh and log out."""

INSECURE_REFRESH_COOKIE = "nest_refresh"
"""Refresh cookie for an `http://localhost` redirect URL."""

ACCESS_EXPIRY_COOKIE = "nest_access_exp"
"""Readable (not `HttpOnly`) hint holding the access token's expiry, as Unix seconds. It
holds no secret and confers nothing; it outlives the access cookie so the Console can
refresh before the token lapses instead of provoking a 401. The server never reads it."""

CLI_START_PATH = AUTH_CLI_PREFIX + "start"
"""CLI route that starts a browser-approved CLI sign-in."""

CLI_TOKEN_PATH = AUTH_CLI_PREFIX + "token"
"""CLI route polled with the device code until the sign-in is approved."""

CLI_APPROVE_PATH = AUTH_CLI_PREFIX + "approve"
"""Browser page where a signed-in User approves or denies a CLI sign-in."""

CLI_SESSION_PATH = AUTH_CLI_PREFIX + "session"
"""CLI route that describes the CLI session of a bearer access token."""

CLI_REFRESH_PATH = AUTH_CLI_PREFIX + "refresh"
"""CLI route that rotates a CLI session's refresh secret."""

CLI_LOGOUT_PATH = AUTH_CLI_PREFIX + "logout"
"""CLI route that revokes a CLI session."""

CLI_API_PATHS = (CLI_START_PATH, CLI_TOKEN_PATH, CLI_REFRESH_PATH, CLI_LOGOUT_PATH)
"""The CLI's JSON `POST` routes."""

WORKLOAD_TOKEN_PATH = "/auth/workload/token"
"""Route that exchanges a CI workload identity token for a service session."""

WORKLOAD_SESSION_PATH = "/auth/workload/session"
"""Route that describes the service session of a bearer service token."""

WORKLOAD_LOGOUT_PATH = "/auth/workload/logout"
"""Route that revokes the service session of a bearer service token."""

WORKLOAD_API_PATH = "/api/workload"
"""The API service sessions may call: their granted Projects."""

EXECUTIONS_API_PATH = "/api/executions"
"""The API that finds a run across the caller's Projects (`/lookup`), see [`auth.executions_api`]."""

CLI_RETURN_COOKIE = "nest_cli_approval"
"""Cookie holding the user code of a CLI approval that sent the browser to sign in
first, so the callback returns to that approval."""

INVITATION_RETURN_COOKIE = "nest_invitation_return"
"""Cookie set when the invitation page sent the browser to sign in first, so the
callback returns to that page."""

CONSOLE_RETURN_COOKIE = "nest_console_return"
"""Cookie set when the Management Console sent the browser to sign in, so the
callback returns to the Console."""

MAX_BODY_BYTES = 4096
"""Largest request body accepted."""

WORKLOAD_MAX_BODY_BYTES = 16384
"""Largest workload token exchange body accepted: a workload token plus its JSON."""

BATCH_INVITE_MAX_BODY_BYTES = 32768
"""Largest batch invitation body accepted: `MAX_BATCH` addresses of up to 320
characters each, plus their JSON."""

_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    # The callback URL holds the authorization code: never pass it on as a referrer.
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}

# A form POST from a `no-referrer` page carries `Origin: null`, which the
# same-origin check of a browser-only form route refuses. Pages holding such a
# form use `same-origin` instead: it still sends no referrer to any other site.
_FORM_PAGE_HEADERS = {"Referrer-Policy": "same-origin", "Content-Security-Policy": PAGE_CSP}


def _frame(title: str, body: str, *, root: str = "") -> str:
    """
    A `str.format` template of one of the listener's own pages: the Console's
    sign-in card, with its mark, around `title` (a `{title}` field or text without
    braces) and `body`. It links the Console's own stylesheet, whose
    `listener.css` styles these classes, and `scheme-auto` follows the operating
    system's light or dark appearance. No script and no inline style, for `PAGE_CSP`.
    """
    return (
        f'<!doctype html><html lang="en" class="scheme-auto"{root}><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        f"<title>{title} · Nest</title>"
        f'<link rel="icon" href="{CONSOLE_PATH}/favicon.svg" type="image/svg+xml">'
        f'<link rel="icon" href="{CONSOLE_PATH}/favicon.ico" sizes="32x32">'
        f'<link rel="stylesheet" href="{CONSOLE_STYLESHEET}"></head>'
        '<body class="listener-page"><main class="page-main"><div class="page-card">'
        f'<a class="page-brand" href="{CONSOLE_PATH}" aria-label="Nest Console">'
        f'<img src="{CONSOLE_PATH}/favicon.svg" alt="" width="32" height="32"></a>'
        f"<h1>{title}</h1>{body}"
        '<p class="page-foot">Nest never asks for your HPC password or one-time code.</p>'
        "</div></main></body></html>"
    )


_PAGE = _frame("{title}", '<p class="lead">{message}</p>{link}')

_APPROVE_PAGE = _frame(
    "Approve CLI sign-in",
    '<p class="lead">A Nest command line asks to sign in as you.</p>'
    '<div class="code-check"><span class="code-check-label">Code</span>'
    '<strong class="code-check-value">{code}</strong></div>'
    '<dl class="facts"><dt>Client</dt><dd>{client}</dd></dl>'
    '<p>It will be able to:</p><ul class="checklist">{scopes}</ul>'
    '<div class="callout warn"><p>Approve only if you started <code>nest login</code> '
    "yourself just now and your terminal shows this same code. Nest will never ask you "
    "for your NCHC password or one-time code here.</p></div>"
    '<form class="actions-row" method="post" action="{action}">'
    '<input type="hidden" name="code" value="{code}">'
    '<input type="hidden" name="csrf" value="{csrf}">'
    '<button class="btn primary" type="submit" name="decision" value="approve">Approve</button> '
    '<button class="btn secondary" type="submit" name="decision" value="deny">Deny</button>'
    "</form>",
)

_CODE_PAGE = _frame(
    "CLI sign-in",
    '<p class="lead">{message}</p>'
    '<form class="stack" method="get" action="{action}">'
    '<div class="field"><label for="cli-code">Code shown in your terminal</label>'
    '<input id="cli-code" class="mono" name="code" autocomplete="off" '
    'autocapitalize="characters" maxlength="16" required></div>'
    '<div class="actions-row"><button class="btn primary" type="submit">Continue</button></div>'
    "</form>",
)


# The invitation page's only script. The token travels in the URL fragment, which
# browsers never send to a server; this moves it into the form (and, across a
# sign-in, into sessionStorage), and drops it from the address bar.
_INVITATION_SCRIPT = (
    "(function(){var k='nest_invitation',v=null,"
    "m=/(?:^|&)token=([^&]*)/.exec(location.hash.slice(1));"
    "if(m){try{v=decodeURIComponent(m[1]);}catch(e){v=null;}"
    "history.replaceState(null,'',location.pathname);}"
    "try{if(v){sessionStorage.setItem(k,v);}else{v=sessionStorage.getItem(k);}"
    "if(document.documentElement.hasAttribute('data-done')){sessionStorage.removeItem(k);}"
    "}catch(e){}"
    "var t=document.getElementById('token');if(t&&v&&!t.value){t.value=v;}})();"
)

_INVITATION_CSP = (
    PAGE_CSP
    + "; script-src 'sha256-"
    + base64.b64encode(hashlib.sha256(_INVITATION_SCRIPT.encode()).digest()).decode()
    + "'"
)

_INVITATION_PAGE = _frame("{title}", "{content}", root="{done}").replace(
    "</body>",
    "<script>" + _INVITATION_SCRIPT.replace("{", "{{").replace("}", "}}") + "</script></body>",
)

_PAGE_HEADERS = {"Content-Security-Policy": PAGE_CSP}
"""Headers of the listener's own HTML pages, over its security headers."""


def _invitation_csrf(access_token: str, token: str) -> str:
    """The invitation form's CSRF token: bound to the browser's access token and the
    invitation token, so it is useless to another browser or for another invitation."""
    return hmac.new(
        access_token.encode(), b"nest invitation " + hash_token(token), "sha256"
    ).hexdigest()


def _approval_csrf(access_token: str, request_id: object) -> str:
    """The approval form's CSRF token: bound to the browser's access token and the
    request, so it is useless to another browser or for another request."""
    return hmac.new(
        access_token.encode(), f"nest cli approve {request_id}".encode(), "sha256"
    ).hexdigest()


def _cookie(
    name: str,
    value: str,
    *,
    path: str,
    max_age: int,
    secure: bool,
    same_site: str = "Lax",
    http_only: bool = True,
) -> str:
    # Lax by default: sent on Google's top-level redirect back and on navigations.
    attributes = [f"{name}={value}", f"Path={path}", f"Max-Age={max_age}"]
    if http_only:
        attributes.append("HttpOnly")
    attributes.append(f"SameSite={same_site}")
    if secure:
        attributes.append("Secure")
    return "; ".join(attributes)


class _Handler(LimitedRequestHandler):
    # Bounds how long a client that doesn't read its answer holds a worker thread.
    timeout = 30
    server_version = "Nest"
    sys_version = ""

    @property
    def app(self) -> AuthHTTPServer:
        return cast(AuthHTTPServer, self.server)

    def log_message(self, format, *args):
        # The default logs the request line, whose query holds the code and state.
        pass

    def _send(
        self,
        status: int,
        body: str | bytes = "",
        headers: dict[str, str] | None = None,
        content_type: str = "text/html; charset=utf-8",
    ):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        for name, value in {**_SECURITY_HEADERS, **(headers or {})}.items():
            self.send_header(name, value)
        if self._set_cookies:
            for value in self._set_cookies:
                self.send_header("Set-Cookie", value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        logger.info(
            "Auth request method=%s path=%s status=%s",
            self.command,
            urlsplit(self.path).path[:200],
            status,
        )

    def _json(self, status: int, payload: dict[str, object], headers: dict[str, str] | None = None):
        self._send(status, json.dumps(payload), headers, content_type="application/json")

    def _fail(self, status: int, title: str, message: str):
        """Answers an error in the route's format: JSON for session routes."""
        path = urlsplit(self.path).path
        if (
            path in AUTH_SESSION_PATHS
            or path in CLI_API_PATHS
            or path == CLI_SESSION_PATH
            or _is_api(path)
        ):
            self._json(status, {"error": title.lower().replace(" ", "_")})
        else:
            self._page(status, title, message)

    def _page(self, status: int, title: str, message: str, *, retry: bool = False):
        link = (
            f'<p class="actions-row"><a class="btn primary" href="{html.escape(LOGIN_PATH)}">'
            "Sign in again</a></p>"
            if retry
            else f'<p class="actions-row"><a class="btn secondary" href="{CONSOLE_PATH}">'
            "Open the Nest Console</a></p>"
        )
        self._send(
            status,
            _PAGE.format(title=html.escape(title), message=html.escape(message), link=link),
            _PAGE_HEADERS,
        )

    def _dispatch(self, route):
        self._set_cookies: list[str] = []
        try:
            with audit_interface("http"):
                route()
        except RequestNotReceivedError:
            raise  # Its connection is closed without an answer.
        except DatabaseError:
            logger.error("Auth request failed: the database is unavailable")
            self._fail(
                HTTPStatus.SERVICE_UNAVAILABLE, "Unavailable", "Nest is unavailable. Try later."
            )
        except Exception:
            logger.exception("Auth request failed")
            self._fail(HTTPStatus.INTERNAL_SERVER_ERROR, "Error", "Sign-in failed.")

    # Origins ------------------------------------------------------------------

    def _legacy_origin(self) -> str | None:
        """The earlier origin (`NEST_AUTH_LEGACY_ORIGINS`) this request's `Host`
        names, or `None` for the canonical origin or any other host."""
        hosts = self.app.legacy_hosts
        if not hosts:
            return None
        return hosts.get((self.headers.get("Host") or "").strip().lower().removesuffix("."))

    def _served_origin(self) -> str:
        """The origin this request was addressed to: a legacy one, else canonical."""
        return self._legacy_origin() or self.app.origin

    def _to_canonical(self, path: str, query: str = ""):
        """Redirects a `GET` to the same page on the canonical origin. `path` is one
        of this listener's own routes and `query` was rebuilt from validated values,
        so the target is always this listener's exact canonical origin."""
        location = self.app.origin + path + (f"?{query}" if query else "")
        logger.info("Legacy origin request path=%s action=redirect", path)
        self._send(HTTPStatus.SEE_OTHER, headers={"Location": location})

    def _legacy_refused(self, path: str):
        """Answers a cookie-bearing request on a legacy origin: sign in again."""
        logger.info("Legacy origin request path=%s action=refused", path[:200])
        if path in AUTH_SESSION_PATHS or _is_api(path):
            self._json(HTTPStatus.GONE, {"error": "legacy_origin", "origin": self.app.origin})
        else:
            self._page(
                HTTPStatus.GONE,
                "Nest has moved",
                f"Nest now signs in at {self.app.origin}. Open the Nest Console there and "
                "sign in again.",
            )

    def _legacy_get(self, path: str):
        """
        The handler of a `GET` on a legacy origin, or `None` for routes served as on
        the canonical origin: those that carry no browser cookie. The choice is made
        from the path and headers alone, before anything that could raise, and a
        chosen handler owns the request: an error in it is answered once and never
        falls through to the canonical routes.
        """
        if path == "/" or _is_console(path) or path == INVITATION_PAGE_PATH:
            # An invitation token travels in the fragment, which the browser keeps.
            return lambda: self._to_canonical(path if path != "/" else CONSOLE_PATH)
        if path == CLI_APPROVE_PATH:
            return self._legacy_approve_redirect
        if path == LOGIN_PATH:
            return self._legacy_login_redirect
        if path == self.app.callback_path:
            return self._legacy_callback
        if path == SESSION_PATH or (_is_api(path) and self.headers.get("Authorization") is None):
            return lambda: self._legacy_refused(path)
        return None

    def _legacy_query(self, name: str) -> str | None:
        """A query value, or `None` when the query cannot be read (such as too many
        fields): on a legacy origin that only drops the value from the redirect."""
        try:
            return self._query_value(name)
        except ValueError:
            return None

    def _legacy_approve_redirect(self):
        code = normalize_user_code(self._legacy_query("code"))
        self._to_canonical(
            CLI_APPROVE_PATH, f"code={quote(format_user_code(code))}" if code else ""
        )

    def _legacy_login_redirect(self):
        code = normalize_user_code(self._legacy_query("cli_code"))
        follow = self._legacy_query("next")
        if code is not None:
            query = f"cli_code={quote(format_user_code(code))}"
        elif follow in ("invitation", "console"):
            query = f"next={follow}"
        else:
            query = ""
        self._to_canonical(LOGIN_PATH, query)

    def _legacy_callback(self):
        # Never forwarded: its code and state belong to a sign-in started here,
        # bound to this origin's cookie. The user signs in again.
        path = self.app.callback_path
        self._set_cookies.append(
            _cookie(
                SIGN_IN_COOKIE,
                "",
                path=self.app.callback_path,
                max_age=0,
                secure=self.app.secure,
            )
        )
        logger.info("Legacy origin request path=%s action=refused", path[:200])
        self._page(
            HTTPStatus.GONE,
            "Sign in again",
            f"Nest now signs in at {self.app.origin}. Start the sign-in again there.",
            retry=True,
        )

    def _legacy_post(self, path: str):
        """The handler of a `POST` on a legacy origin, or `None`, like
        [`_legacy_get`]: chosen before anything runs, and never falls through."""
        if path == LOGOUT_PATH:
            expected = self._legacy_origin()

            def logout():
                # Signing out still revokes the session this origin's cookies hold.
                if self._same_origin(expected=expected):
                    self._logout()

            return logout
        if path == REFRESH_PATH:

            def refresh():
                # Never extended here: its cookies are cleared, the user signs in again.
                self._clear_session_cookies()
                self._legacy_refused(path)

            return refresh
        if path in (CLI_APPROVE_PATH, INVITATION_PAGE_PATH) or (
            _is_api(path) and self.headers.get("Authorization") is None
        ):
            return lambda: self._legacy_refused(path)
        return None

    def do_GET(self):
        path = urlsplit(self.path).path
        if self.app.legacy_hosts and self._legacy_origin() is not None:
            handler = self._legacy_get(path)
            if handler is not None:
                # The legacy handler owns the request, errors included.
                self._dispatch(handler)
                return
        if path == "/":
            self._dispatch(
                lambda: self._send(HTTPStatus.SEE_OTHER, headers={"Location": CONSOLE_PATH})
            )
        elif path == LOGIN_PATH:
            self._dispatch(self._login)
        elif path == self.app.callback_path:
            self._dispatch(self._callback)
        elif path == SESSION_PATH:
            self._dispatch(self._describe)
        elif path in (REFRESH_PATH, LOGOUT_PATH) or path in CLI_API_PATHS:
            self._dispatch(lambda: self._not_allowed("POST"))
        elif path == CLI_APPROVE_PATH:
            self._dispatch(self._cli_approve_page)
        elif path == CLI_SESSION_PATH:
            self._dispatch(self._cli_describe)
        elif path == WORKLOAD_SESSION_PATH:
            self._dispatch(self._workload_describe)
        elif path in (WORKLOAD_TOKEN_PATH, WORKLOAD_LOGOUT_PATH):
            self._dispatch(lambda: self._not_allowed("POST"))
        elif path == INVITATION_PAGE_PATH:
            self._dispatch(self._invitation_page)
        elif _is_console(path):
            self._dispatch(lambda: self._console(path))
        elif _is_api(path):
            self._dispatch(lambda: self._api("GET", path))
        else:
            self._dispatch(
                lambda: self._fail(HTTPStatus.NOT_FOUND, "Not found", "There is nothing here.")
            )

    def do_POST(self):
        path = urlsplit(self.path).path
        if self.app.legacy_hosts and self._legacy_origin() is not None:
            handler = self._legacy_post(path)
            if handler is not None:
                # The legacy handler owns the request, errors included.
                self._dispatch(handler)
                return
        if path == REFRESH_PATH:
            self._dispatch(lambda: self._same_origin() and self._refresh())
        elif path == LOGOUT_PATH:
            self._dispatch(lambda: self._same_origin() and self._logout())
        elif path in CLI_API_PATHS:
            self._dispatch(lambda: self._cli_api(path))
        elif path in (WORKLOAD_TOKEN_PATH, WORKLOAD_LOGOUT_PATH):
            self._dispatch(lambda: self._workload_api(path))
        elif path == CLI_APPROVE_PATH:
            self._dispatch(lambda: self._same_origin(require_origin=True) and self._cli_decide())
        elif path == INVITATION_PAGE_PATH:
            self._dispatch(
                lambda: self._same_origin(require_origin=True) and self._invitation_decide()
            )
        elif _is_api(path):
            self._dispatch(lambda: self._api("POST", path))
        else:
            self.do_HEAD()

    def do_HEAD(self):
        path = urlsplit(self.path).path
        if path in (REFRESH_PATH, LOGOUT_PATH, WORKLOAD_TOKEN_PATH, WORKLOAD_LOGOUT_PATH) or (
            path in CLI_API_PATHS
        ):
            allow = "POST"
        elif path in (CLI_APPROVE_PATH, INVITATION_PAGE_PATH) or _is_api(path):
            allow = "GET, POST"
        else:
            allow = "GET"
        self._dispatch(lambda: self._not_allowed(allow))

    # HEAD too: it would otherwise start a sign-in or consume a callback's state.
    do_PUT = do_DELETE = do_PATCH = do_HEAD

    def _not_allowed(self, allow: str):
        self._send(HTTPStatus.METHOD_NOT_ALLOWED, headers={"Allow": allow})

    def _login(self):
        sign_in = self.app.sign_in
        try:
            started = sign_in.start()
        except SignInError as exc:
            self._page(exc.status, "Cannot sign in", str(exc))
            return
        self._set_cookies.append(
            _cookie(
                SIGN_IN_COOKIE,
                started.binding,
                path=self.app.callback_path,
                max_age=int(SIGN_IN_TTL),
                secure=self.app.secure,
            )
        )
        cli_code = normalize_user_code(self._query_value("cli_code"))
        if cli_code is not None:
            self._set_cookies.append(
                _cookie(
                    CLI_RETURN_COOKIE,
                    cli_code,
                    path=self.app.callback_path,
                    max_age=int(SIGN_IN_TTL),
                    secure=self.app.secure,
                )
            )
        elif self._query_value("next") in ("invitation", "console"):
            name = (
                INVITATION_RETURN_COOKIE
                if self._query_value("next") == "invitation"
                else CONSOLE_RETURN_COOKIE
            )
            self._set_cookies.append(
                _cookie(
                    name,
                    "1",
                    path=self.app.callback_path,
                    max_age=int(SIGN_IN_TTL),
                    secure=self.app.secure,
                )
            )
        self._send(HTTPStatus.FOUND, headers={"Location": started.authorization_url})

    def _query_value(self, name: str) -> str | None:
        query = parse_qs(urlsplit(self.path).query, max_num_fields=20)
        values = query.get(name)
        return values[0] if values and len(values) == 1 else None

    def _callback(self):
        """
        Finishes a sign-in. At most a fifth of the connections may do so at once, so that
        a slow answer of Google leaves the others to every other page. One more gets a
        `503` before its sign-in is touched, so loading the page again continues it.
        """
        if not self.app.callbacks.acquire(blocking=False):
            signals.emit("sign_in", outcome="failed", reason="busy")
            self._send(
                HTTPStatus.SERVICE_UNAVAILABLE,
                _PAGE.format(
                    title="Nest is busy",
                    message="Many people are signing in. Load this page again in a few seconds.",
                    link="",
                ),
                {**_PAGE_HEADERS, "Retry-After": str(RETRY_AFTER)},
            )
            return
        try:
            self._finish_sign_in()
        finally:
            self.app.callbacks.release()

    def _finish_sign_in(self):
        query = parse_qs(urlsplit(self.path).query, max_num_fields=20)

        def one(name: str) -> str | None:
            values = query.get(name)
            return values[0] if values and len(values) == 1 else None

        # Clear the sign-in cookie whatever happens: it is good for one callback.
        self._set_cookies.append(
            _cookie(
                SIGN_IN_COOKIE,
                "",
                path=self.app.callback_path,
                max_age=0,
                secure=self.app.secure,
            )
        )
        cli_code = normalize_user_code(self._read_cookie(CLI_RETURN_COOKIE))
        if cli_code is not None:
            self._set_cookies.append(
                _cookie(
                    CLI_RETURN_COOKIE,
                    "",
                    path=self.app.callback_path,
                    max_age=0,
                    secure=self.app.secure,
                )
            )
        to_invitation = self._read_cookie(INVITATION_RETURN_COOKIE) == "1"
        if to_invitation:
            self._set_cookies.append(
                _cookie(
                    INVITATION_RETURN_COOKIE,
                    "",
                    path=self.app.callback_path,
                    max_age=0,
                    secure=self.app.secure,
                )
            )
        to_console = self._read_cookie(CONSOLE_RETURN_COOKIE) == "1"
        if to_console:
            self._set_cookies.append(
                _cookie(
                    CONSOLE_RETURN_COOKIE,
                    "",
                    path=self.app.callback_path,
                    max_age=0,
                    secure=self.app.secure,
                )
            )
        try:
            result = self.app.sign_in.finish(
                state=one("state"),
                code=one("code"),
                binding=self._read_cookie(SIGN_IN_COOKIE),
                error="denied" if "error" in query else None,
            )
        except SignInError as exc:
            logger.info("Sign-in refused reason=%s", exc.reason)
            signals.emit("sign_in", outcome="failed", reason=exc.reason)
            self._page(exc.status, "Sign-in failed", str(exc), retry=True)
            return
        signals.emit("sign_in", outcome="ok", reason="none")
        self._set_session_cookies(
            result.access_token,
            result.access_expires_at,
            result.refresh_token,
            result.session.expires_at,
        )
        if cli_code is not None:
            # Only ever our own approval page, with a code that passed validation.
            location = f"{CLI_APPROVE_PATH}?code={quote(format_user_code(cli_code))}"
            self._send(HTTPStatus.SEE_OTHER, headers={"Location": location})
            return
        if to_invitation:
            self._send(HTTPStatus.SEE_OTHER, headers={"Location": INVITATION_PAGE_PATH})
            return
        if to_console:
            self._send(HTTPStatus.SEE_OTHER, headers={"Location": CONSOLE_PATH})
            return
        joined = getattr(result, "joined", ())
        message = f"You are signed in to Nest as {result.identity.email}."
        if joined:
            count = len(joined)
            message += f" Your invitations added you to {count} Project{'s' * (count != 1)}."
        self._page(HTTPStatus.OK, "Signed in", message + " You can close this page.")

    # Browser sessions --------------------------------------------------------

    def _set_session_cookies(
        self,
        access_token: str,
        access_expires_at: datetime,
        refresh_token: str,
        refresh_expires_at: datetime,
    ):
        now = datetime.now(UTC)
        self._set_cookies.append(
            _cookie(
                self.app.session_cookie,
                access_token,
                path="/",
                max_age=max(1, round((access_expires_at - now).total_seconds())),
                secure=self.app.secure,
            )
        )
        self._set_cookies.append(
            _cookie(
                ACCESS_EXPIRY_COOKIE,
                str(round(access_expires_at.timestamp())),
                path="/",
                max_age=max(1, round((refresh_expires_at - now).total_seconds())),
                secure=self.app.secure,
                http_only=False,
            )
        )
        self._set_cookies.append(
            _cookie(
                self.app.refresh_cookie,
                refresh_token,
                path=SESSION_PATH,
                max_age=max(1, round((refresh_expires_at - now).total_seconds())),
                secure=self.app.secure,
                # Only Nest's own pages refresh: never sent on cross-site requests.
                same_site="Strict",
            )
        )

    def _clear_session_cookies(self):
        self._set_cookies.append(
            _cookie(
                ACCESS_EXPIRY_COOKIE,
                "",
                path="/",
                max_age=0,
                secure=self.app.secure,
                http_only=False,
            )
        )
        self._set_cookies.append(
            _cookie(self.app.session_cookie, "", path="/", max_age=0, secure=self.app.secure)
        )
        self._set_cookies.append(
            _cookie(
                self.app.refresh_cookie,
                "",
                path=SESSION_PATH,
                max_age=0,
                secure=self.app.secure,
                same_site="Strict",
            )
        )

    def _same_origin(
        self,
        *,
        require_origin: bool = False,
        expected: str | None = None,
        on_refuse: Callable[[], None] | None = None,
    ) -> bool:
        """
        Refuses a cross-site POST. Browsers send `Origin` on every POST and
        `Sec-Fetch-Site` on most; a client that sends neither is not a browser that
        another site could drive. With `require_origin`, a POST without `Origin` is
        refused too, for routes only a browser form uses. `expected` is the exact
        origin the request must come from: the canonical one unless given. `on_refuse`
        runs before the refusal is sent, so a required audit row is stored first.
        """
        origin = self.headers.get("Origin")
        site = self.headers.get("Sec-Fetch-Site")
        if (
            (origin is not None and origin != (expected or self.app.origin))
            or (origin is None and require_origin)
            or (site is not None and site != "same-origin")
        ):
            logger.warning("Session request refused reason=cross_origin")
            if on_refuse is not None:
                on_refuse()
            self._json(HTTPStatus.FORBIDDEN, {"error": "cross_origin"})
            return False
        return True

    def _describe(self):
        grant = self._browser_grant()
        if grant is None:
            refresh = self._read_cookie(self.app.refresh_cookie)
            if refresh and self.app.sessions.is_refreshable(hash_token(refresh), kind="browser"):
                # The access token has lapsed but its refresh session is still valid (checked,
                # not rotated). Answering 200 lets the Console refresh without a 401 in the
                # browser console; the answer carries no identity.
                self._json(HTTPStatus.OK, {"refresh_needed": True})
                return
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthenticated"})
            return
        user = self.app.sign_in.identities.get_user(grant.session.user_id)
        self._json(
            HTTPStatus.OK,
            {
                "user_id": str(grant.session.user_id),
                # The signed-in User's own name and address, for the account menu.
                "display_name": user.display_name if user else None,
                "email": user.email if user else None,
                # The language they chose in the Console, which it applies when offered.
                "locale": self.app.sign_in.identities.get_locale(grant.session.user_id),
                # Whether the Console offers its administration pages: the API checks again.
                "platform_admin": self._platform_admin(Principal.from_session(grant.session)),
                "access_expires_at": grant.access_expires_at.isoformat(),
                "refresh_expires_at": grant.session.expires_at.isoformat(),
                "session_expires_at": grant.session.family_expires_at.isoformat(),
            },
        )

    def _refresh(self):
        token = self._read_cookie(self.app.refresh_cookie)
        if not token:
            self._clear_session_cookies()
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthenticated"})
            return
        policy = self.app.sign_in.sessions
        new_refresh, new_access = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        try:
            rotation = self.app.sessions.rotate(
                hash_token(token),
                new_refresh_hash=hash_token(new_refresh),
                new_access_hash=hash_token(new_access),
                refresh_ttl=policy.refresh_ttl,
                access_ttl=policy.access_token_ttl,
                kind="browser",
            )
        except SessionRefreshError:
            # The reason is logged; the browser learns only that it must sign in.
            self._clear_session_cookies()
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthenticated"})
            return
        self._set_session_cookies(
            new_access, rotation.access_expires_at, new_refresh, rotation.session.expires_at
        )
        self._json(
            HTTPStatus.OK,
            {
                "user_id": str(rotation.session.user_id),
                "access_expires_at": rotation.access_expires_at.isoformat(),
                "refresh_expires_at": rotation.session.expires_at.isoformat(),
                "session_expires_at": rotation.session.family_expires_at.isoformat(),
            },
        )

    def _logout(self):
        session_id = None
        refresh = self._read_cookie(self.app.refresh_cookie)
        if refresh:
            found = self.app.sessions.find_by_refresh(hash_token(refresh), kind="browser")
            session_id = found.id if found else None
        if session_id is None:
            grant = self._browser_grant()
            session_id = grant.session.id if grant else None
        if session_id is not None:
            self.app.sign_in.identities.revoke_session(session_id, reason="logout")
            logger.info("Signed out session_id=%s", session_id)
        self._clear_session_cookies()
        self._json(HTTPStatus.OK, {"signed_out": True})

    def _browser_grant(self) -> AccessGrant | None:
        """The browser session of the presented session cookie, or `None`."""
        token = self._read_cookie(self.app.session_cookie)
        return self.app.sessions.authenticate(hash_token(token), kind="browser") if token else None

    # Management Console ------------------------------------------------------

    def _console(self, path: str):
        """The Console page and its static files: no session needed to load them."""
        # The privileged UI is shown only where the G03 management API is served.
        available = getattr(self.app, "admin", None) is not None
        if path in CONSOLE_INDEX_PATHS:
            offered = self.app.connect.languages
            locale = console_locale(
                offered,
                cookie=self._read_cookie(LOCALE_COOKIE),
                accept_language=self.headers.get("Accept-Language"),
            )
            page = console_page(privileged_api=available, locale=locale, locales=offered)
            # The page differs by the language cookie and header: never one cached for another.
            headers = {**CONSOLE_HEADERS, "Vary": "Cookie, Accept-Language"}
            self._send(HTTPStatus.OK, page, headers)
            return
        if path in ("/console/legacy", "/console/legacy/"):
            # The previous Console's address while stage 2 ported its pages: now the Console.
            self._send(HTTPStatus.SEE_OTHER, headers={"Location": CONSOLE_PATH})
            return
        name = path[len(CONSOLE_PATH) + 1 :]
        asset = console_asset(name)
        if asset is None:
            # A page's address typed or linked without its hash (#372): open that page.
            route = console_route(name)
            if route is not None:
                self._send(HTTPStatus.SEE_OTHER, headers={"Location": route})
                return
            self._fail(HTTPStatus.NOT_FOUND, "Not found", "There is nothing here.")
            return
        headers = {**CONSOLE_HEADERS, "Cache-Control": IMMUTABLE} if asset.immutable else None
        self._send(
            HTTPStatus.OK,
            asset.content,
            headers or CONSOLE_HEADERS,
            content_type=asset.content_type,
        )

    # CLI sign-in: the browser's approval page --------------------------------

    def _cli_approve_page(self):
        raw = self._query_value("code")
        code = normalize_user_code(raw)
        grant = self._browser_grant()
        if grant is None:
            # Sign in with Google first; the callback comes back to this code.
            location = LOGIN_PATH + (f"?cli_code={quote(code)}" if code else "")
            self._send(HTTPStatus.SEE_OTHER, headers={"Location": location})
            return
        if code is None:
            message = (
                "Enter the code shown by nest login."
                if raw is None
                else "That is not a valid code. Check the code in your terminal."
            )
            self._send(
                HTTPStatus.OK if raw is None else HTTPStatus.BAD_REQUEST,
                _CODE_PAGE.format(message=html.escape(message), action=CLI_APPROVE_PATH),
                _FORM_PAGE_HEADERS,
            )
            return
        request = self.app.cli.find(code)
        if request is None:
            self._page(
                HTTPStatus.NOT_FOUND,
                "Unknown code",
                "This code is unknown, already used or expired. Run nest login again.",
            )
            return
        token = self._read_cookie(self.app.session_cookie) or ""
        scopes = "".join(
            f"<li>{html.escape(CLI_SCOPES.get(scope, scope))}</li>"
            for scope in request.scope.split()
        )
        self._send(
            HTTPStatus.OK,
            _APPROVE_PAGE.format(
                code=html.escape(format_user_code(code)),
                client=html.escape(request.client_name),
                scopes=scopes,
                action=CLI_APPROVE_PATH,
                csrf=_approval_csrf(token, request.id),
            ),
            _FORM_PAGE_HEADERS,
        )

    def _cli_decide(self):
        form = self._read_form()
        grant = self._browser_grant()
        token = self._read_cookie(self.app.session_cookie) or ""
        if grant is None:
            signals.emit("cli_approval", outcome="failed", reason="not_signed_in")
            self._page(
                HTTPStatus.UNAUTHORIZED,
                "Not signed in",
                "Sign in to Nest, then open the approval link again.",
            )
            return
        code = normalize_user_code(form.get("code"))
        decision = form.get("decision")
        request = self.app.cli.find(code) if code else None
        if request is None or decision not in ("approve", "deny"):
            signals.emit("cli_approval", outcome="failed", reason="unknown_code")
            self._page(
                HTTPStatus.NOT_FOUND,
                "Unknown code",
                "This code is unknown, already used or expired. Run nest login again.",
            )
            return
        csrf = form.get("csrf") or ""
        if not hmac.compare_digest(csrf.encode(), _approval_csrf(token, request.id).encode()):
            logger.warning("CLI approval refused reason=csrf request_id=%s", request.id)
            signals.emit("cli_approval", outcome="failed", reason="csrf")
            self._page(
                HTTPStatus.FORBIDDEN,
                "Not approved",
                "This approval did not come from Nest's page. Open the approval link again.",
            )
            return
        approve = decision == "approve"
        try:
            decided = self.app.cli.decide(
                request,
                approve=approve,
                user_id=grant.session.user_id,
                session_id=grant.session.id,
            )
        except DecidingSessionNotActiveError, UserNotActiveError:
            # Signed out, revoked or disabled since the session was checked above.
            # CLISignIn already reports a disabled User as DecidingSessionNotActiveError;
            # UserNotActiveError is caught too for a replacement `cli` service.
            logger.warning("CLI approval refused reason=session_ended request_id=%s", request.id)
            signals.emit("cli_approval", outcome="failed", reason="session_ended")
            self._page(
                HTTPStatus.UNAUTHORIZED,
                "Not signed in",
                "Your Nest session has ended. Sign in again, then open the approval link.",
            )
            return
        if decided is None:
            signals.emit("cli_approval", outcome="failed", reason="not_waiting")
            self._page(
                HTTPStatus.CONFLICT,
                "Not approved",
                "This sign-in is no longer waiting for approval. Run nest login again.",
            )
        elif approve:
            signals.emit("cli_approval", outcome="approved", reason="none")
            self._page(
                HTTPStatus.OK,
                "CLI sign-in approved",
                "The command line is now signed in. You can close this page and return "
                "to your terminal.",
            )
        else:
            signals.emit("cli_approval", outcome="denied", reason="none")
            self._page(
                HTTPStatus.OK,
                "CLI sign-in denied",
                "The command line was not signed in. You can close this page.",
            )

    def _read_body(self, limit: int = MAX_BODY_BYTES) -> bytes | None:
        """The request body, or `None` (after answering) when it is too large."""
        raw = self.headers.get("Content-Length") or "0"
        length = int(raw) if raw.isdecimal() else -1
        if not 0 <= length <= limit:
            self.close_connection = True
            self._fail(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Too large", "Request too large.")
            return None
        return self.rfile.read(length) if length else b""

    def _read_form(self) -> dict[str, str]:
        body = self._read_body() or b""
        try:
            fields = parse_qs(body.decode(), max_num_fields=10)
        except UnicodeDecodeError, ValueError:
            return {}
        return {name: values[0] for name, values in fields.items() if len(values) == 1}

    # Invitations: the browser's review and accept page ----------------------

    def _invitation_send(self, status: int, title: str, content: str, *, done: bool = False):
        self._send(
            status,
            _INVITATION_PAGE.format(
                title=html.escape(title), content=content, done=" data-done" if done else ""
            ),
            # The token is only ever in the fragment, which browsers never put in
            # a referrer.
            headers={**_FORM_PAGE_HEADERS, "Content-Security-Policy": _INVITATION_CSP},
        )

    def _invitation_message(self, status: int, title: str, message: str, *, done: bool = False):
        link = (
            f'<p class="actions-row"><a class="btn primary" href="{CONSOLE_PATH}#/overview">'
            "Go to the Nest Console</a></p>"
        )
        self._invitation_send(
            status, title, f'<p class="lead">{html.escape(message)}</p>{link}', done=done
        )

    def _invitation_page(self):
        """
        The page an invitation link opens. It only shows a form: opening a link
        never joins a Project. Without a session it offers sign-in and keeps the
        token in this tab's sessionStorage for the way back.
        """
        if self._browser_grant() is None:
            login = html.escape(LOGIN_PATH + "?next=invitation")
            self._invitation_send(
                HTTPStatus.OK,
                "Nest invitation",
                '<p class="lead">Sign in to Nest to see this invitation. Use the Google '
                "account of the address the invitation was sent to.</p>"
                f'<p class="actions-row"><a class="btn primary" href="{login}">'
                "Sign in with Google</a></p>",
            )
            return
        self._invitation_send(
            HTTPStatus.OK,
            "Nest invitation",
            '<p class="lead">Review the invitation before you decide. Opening a link never '
            "joins a Project by itself.</p>"
            f'<form class="stack" method="post" action="{INVITATION_PAGE_PATH}">'
            '<div class="field"><label for="token">Invitation code</label>'
            '<input id="token" class="mono" name="token" autocomplete="off" '
            'maxlength="200" required>'
            '<span class="hint">Filled in from your invitation link.</span></div>'
            '<input type="hidden" name="step" value="review">'
            '<div class="actions-row"><button class="btn primary" type="submit">'
            "Review the invitation</button></div></form>",
        )

    def _invitation_decide(self):
        form = self._read_form()
        grant = self._browser_grant()
        if grant is None:
            self._invitation_message(
                HTTPStatus.UNAUTHORIZED,
                "Not signed in",
                "Sign in to Nest, then open the invitation link again.",
            )
            return
        principal = Principal.from_session(grant.session)
        access = self._read_cookie(self.app.session_cookie) or ""
        token = (form.get("token") or "").strip()
        step = form.get("step")
        if not token or len(token) > 200 or step not in ("review", "accept", "decline"):
            self._invitation_message(
                HTTPStatus.BAD_REQUEST, "Invitation not found", "Check the invitation link."
            )
            return
        service = self.app.invitations
        try:
            if step == "review":
                self._invitation_review(service.preview(principal, token), token, access)
                return
            csrf = form.get("csrf") or ""
            if not hmac.compare_digest(csrf.encode(), _invitation_csrf(access, token).encode()):
                logger.warning("Invitation decision refused reason=csrf")
                self._invitation_message(
                    HTTPStatus.FORBIDDEN,
                    "Not accepted",
                    "This decision did not come from Nest's page. Open the invitation again.",
                )
                return
            outcome = service.redeem(principal, token, accept=step == "accept")
        except InvitationNotFoundError:
            self._invitation_message(
                HTTPStatus.NOT_FOUND,
                "Invitation not found",
                "This invitation link is unknown or was replaced by a newer one.",
            )
            return
        except EmailMismatchError:
            self._invitation_message(
                HTTPStatus.FORBIDDEN,
                "Wrong account",
                "This invitation is for another email address. Sign in with the Google "
                "account of the address it was sent to.",
            )
            return
        except InvitationUnavailableError as exc:
            self._invitation_message(
                HTTPStatus.GONE,
                "Invitation not available",
                _UNAVAILABLE.get(exc.reason, "This invitation can no longer be used."),
            )
            return
        except DuplicateMemberError:
            self._invitation_message(
                HTTPStatus.CONFLICT, "Already a member", "You are already in this Project."
            )
            return
        if isinstance(outcome, Acceptance):
            role = outcome.role.capitalize()
            message = (
                f"You were already in this Project; your role is still {role}."
                if outcome.already_member
                else f"You joined the Project as {role}."
            )
            self._invitation_message(HTTPStatus.OK, "Invitation accepted", message, done=True)
        else:
            self._invitation_message(
                HTTPStatus.OK, "Invitation declined", "You did not join the Project.", done=True
            )

    def _invitation_review(self, preview: InvitationPreview, token: str, access: str):
        if preview.status not in ("pending", "active"):
            self._invitation_message(
                HTTPStatus.GONE,
                "Invitation not available",
                _UNAVAILABLE.get(preview.status, "This invitation can no longer be used."),
            )
            return
        decline = (
            ' <button class="btn secondary" type="submit" name="step" value="decline">'
            "Decline</button>"
            if preview.kind == "email"
            else ""
        )
        self._invitation_send(
            HTTPStatus.OK,
            "Join a Nest Project",
            f'<p class="lead">You are invited to join <strong>'
            f"{html.escape(preview.project_name)}</strong> "
            f"as <strong>{html.escape(preview.role.capitalize())}</strong>.</p>"
            '<dl class="facts">'
            f"<dt>Project</dt><dd>{html.escape(preview.project_name)}</dd>"
            f"<dt>Role</dt><dd>{html.escape(preview.role.capitalize())}</dd>"
            f"<dt>Expires</dt><dd>{html.escape(preview.expires_at.isoformat())}</dd></dl>"
            '<div class="callout"><p>Joining gives you this Project role only. It grants '
            "no HPC, Slurm or Provider account.</p></div>"
            f'<form class="actions-row" method="post" action="{INVITATION_PAGE_PATH}">'
            f'<input type="hidden" name="token" value="{html.escape(token)}">'
            f'<input type="hidden" name="csrf" value="{_invitation_csrf(access, token)}">'
            '<button class="btn primary" type="submit" name="step" value="accept">Accept</button>'
            f"{decline}</form>",
        )

    # CLI sign-in: the CLI's JSON routes ---------------------------------------

    def _cli_api(self, path: str):
        """
        Checks and parses a CLI request, then runs its route. A browser always sends
        `Origin` on a POST, so a request with one is refused: no web page can drive
        these routes. They read no cookies; the CLI sends its secrets in the body
        or the `Authorization` header, never in the URL.
        """
        if self.headers.get("Origin") is not None or self.headers.get("Sec-Fetch-Site"):
            logger.warning("CLI request refused reason=browser_origin")
            self._json(HTTPStatus.FORBIDDEN, {"error": "cross_origin"})
            return
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "invalid_request"})
            return
        body = self._read_body()
        if body is None:
            return
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request"})
            return
        {
            CLI_START_PATH: self._cli_start,
            CLI_TOKEN_PATH: self._cli_token,
            CLI_REFRESH_PATH: self._cli_refresh,
            CLI_LOGOUT_PATH: self._cli_logout,
        }[path](payload)

    def _cli_start(self, payload: dict):
        try:
            started = self.app.cli.start(
                scope=payload.get("scope"), client_name=payload.get("client_name")
            )
        except CLISignInError as exc:
            self._json(exc.status, {"error": exc.reason, "error_description": str(exc)})
            return
        # The origin the CLI called: an older CLI on a legacy origin checks that the
        # link is its own, and that page redirects to the canonical one.
        verification = self._served_origin() + CLI_APPROVE_PATH
        self._json(
            HTTPStatus.OK,
            {
                "device_code": started.device_code,
                "user_code": started.user_code,
                "verification_uri": verification,
                "verification_uri_complete": f"{verification}?code={quote(started.user_code)}",
                "expires_in": int(CLI_LOGIN_TTL),
                "interval": self.app.cli.poll_interval,
                "scope": started.request.scope,
            },
        )

    def _cli_session_payload(
        self, session: Session, access_expires_at: datetime, **secrets_: str
    ) -> dict[str, object]:
        now = datetime.now(UTC)
        return {
            **secrets_,
            "token_type": "Bearer",
            "expires_in": expires_in(access_expires_at, now),
            "user_id": str(session.user_id),
            "session_id": str(session.id),
            "scope": session.scope or "",
            "access_expires_at": access_expires_at.isoformat(),
            "refresh_expires_at": session.expires_at.isoformat(),
            "session_expires_at": session.family_expires_at.isoformat(),
        }

    def _cli_token(self, payload: dict):
        tokens = self.app.cli.redeem(payload.get("device_code"))
        poll = tokens.poll
        if poll.outcome != "issued":
            self._json(HTTPStatus.BAD_REQUEST, {"error": poll.outcome})
            return
        assert poll.session is not None and poll.access_expires_at is not None
        self._json(
            HTTPStatus.OK,
            self._cli_session_payload(
                poll.session,
                poll.access_expires_at,
                access_token=tokens.access_token,
                refresh_token=tokens.refresh_token,
            ),
        )

    def _cli_refresh(self, payload: dict):
        token = payload.get("refresh_token")
        if not isinstance(token, str) or not token:
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthenticated"})
            return
        policy = self.app.sign_in.sessions
        new_refresh, new_access = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        try:
            rotation = self.app.sessions.rotate(
                hash_token(token),
                new_refresh_hash=hash_token(new_refresh),
                new_access_hash=hash_token(new_access),
                refresh_ttl=policy.refresh_ttl,
                access_ttl=policy.access_token_ttl,
                kind="cli",
            )
        except SessionRefreshError:
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthenticated"})
            return
        self._json(
            HTTPStatus.OK,
            self._cli_session_payload(
                rotation.session,
                rotation.access_expires_at,
                access_token=new_access,
                refresh_token=new_refresh,
            ),
        )

    def _bearer_token(self) -> str | None:
        header = self.headers.get("Authorization") or ""
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None
        return token.strip()

    def _bearer_grant(self) -> AccessGrant | None:
        token = self._bearer_token()
        if token is None or is_service_token(token) or is_api_token(token):
            return None
        return self.app.sessions.authenticate(hash_token(token), kind="cli")

    # CI workload identity ----------------------------------------------------

    def _service_caller(self) -> ServiceCaller | None:
        token = self._bearer_token()
        if token is None or self.app.service_access is None:
            return None
        return self.app.service_access.authenticate(token)

    def _workload_api(self, path: str):
        """
        `POST /auth/workload/token` and `/auth/workload/logout`. Like the CLI's JSON
        routes, they read no cookies and refuse anything a browser sends.
        """
        exchange = self.app.workload
        if exchange is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        if self.headers.get("Origin") is not None or self.headers.get("Sec-Fetch-Site"):
            logger.warning("Workload request refused reason=browser_origin")
            self._json(HTTPStatus.FORBIDDEN, {"error": "cross_origin"})
            return
        if path == WORKLOAD_LOGOUT_PATH:
            caller = self._service_caller()
            if caller is not None:
                exchange.store.revoke_session(caller.session_id, reason="logout")
                logger.info("Service session ended session_id=%s", caller.session_id)
            self._json(HTTPStatus.OK, {"signed_out": caller is not None})
            return
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "invalid_request"})
            return
        # A workload token is larger than the default body limit allows.
        body = self._read_body(limit=WORKLOAD_MAX_BODY_BYTES)
        if body is None:
            return
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request"})
            return
        try:
            issued = exchange.exchange(payload.get("token"), payload.get("service_principal_id"))
        except WorkloadExchangeError as exc:
            self._json(exc.status, {"error": exc.reason})
            return
        session = issued.session
        self._json(
            HTTPStatus.OK,
            {
                "access_token": issued.token,
                "token_type": "Bearer",
                **self._service_session_payload(
                    session.service_principal_id, session.id, session.expires_at
                ),
            },
        )

    def _service_session_payload(
        self, principal_id: UUID, session_id: UUID, expires_at: datetime
    ) -> dict[str, object]:
        return {
            "principal_type": "service",
            "service_principal_id": str(principal_id),
            "session_id": str(session_id),
            "expires_in": expires_in(expires_at, datetime.now(UTC)),
            "expires_at": expires_at.isoformat(),
        }

    def _workload_describe(self):
        caller = self._service_caller() if self.app.workload is not None else None
        if caller is None:
            self._json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthenticated"},
                headers={"WWW-Authenticate": 'Bearer realm="nest"'},
            )
            return
        self._json(
            HTTPStatus.OK,
            self._service_session_payload(
                caller.service_principal_id, caller.session_id, caller.expires_at
            ),
        )

    def _service_api(self, method: str, path: str, token: str):
        """
        An API request with a service token. Only `GET /api/workload/projects` and
        `/api/workload/projects/<id>` are served; every other route is refused, so
        no User API (Projects, invitations, the Console, administration) ever
        accepts a service principal.
        """
        access = self.app.service_access
        caller = access.authenticate(token) if access is not None else None
        if access is None or caller is None:
            self._json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthenticated"},
                headers={"WWW-Authenticate": 'Bearer realm="nest"'},
            )
            return
        parts = [p for p in path.removeprefix(WORKLOAD_API_PATH).split("/") if p]
        if not path.startswith(WORKLOAD_API_PATH + "/") or not parts or parts[0] != "projects":
            access.record(
                caller,
                "service.api",
                "denied",
                reason="service_principal",
                details={"method": method},
            )
            self._json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "reason": "service_principal"})
            return
        if len(parts) > 2:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        if method != "GET":
            self._not_allowed("GET")
            return
        grants = access.grants(caller)
        exchange = self.app.workload
        executes = exchange is not None and exchange.config.service_execution
        if len(parts) == 1:
            # Grants in force now, read once; a Project is listed only with project.read.
            readable = dict.fromkeys(
                g.project_id for g in grants if "project.read" in g.capabilities
            )
            listed = [
                _service_project_json(
                    pid,
                    self.app.projects.store.get_project(pid),
                    [g for g in grants if g.project_id == pid],
                    executes=executes,
                )
                for pid in readable
            ]
            access.record(caller, "project.list", "succeeded", details={"projects": len(listed)})
            self._json(HTTPStatus.OK, {"projects": listed})
            return
        project_id = _parse_uuid(parts[1])
        if project_id is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        try:
            access.require(caller, "project.read", project_id)
        except ServiceDeniedError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        project = self.app.projects.store.get_project(project_id)
        if project is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        items = [g for g in grants if g.project_id == project_id]
        access.record(caller, "project.read", "succeeded", project_id=project_id)
        self._json(
            HTTPStatus.OK, _service_project_json(project_id, project, items, executes=executes)
        )

    def _cli_logout(self, payload: dict):
        session_id = None
        token = payload.get("refresh_token")
        if isinstance(token, str) and token:
            found = self.app.sessions.find_by_refresh(hash_token(token), kind="cli")
            session_id = found.id if found else None
        if session_id is None:
            grant = self._bearer_grant()
            session_id = grant.session.id if grant else None
        if session_id is not None:
            self.app.sign_in.identities.revoke_session(session_id, reason="logout")
            logger.info("CLI signed out session_id=%s", session_id)
        self._json(HTTPStatus.OK, {"signed_out": session_id is not None})

    def _cli_describe(self):
        grant = self._bearer_grant()
        if grant is None:
            self._json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthenticated"},
                headers={"WWW-Authenticate": 'Bearer realm="nest"'},
            )
            return
        self._json(HTTPStatus.OK, self._cli_session_payload(grant.session, grant.access_expires_at))

    # Projects API ------------------------------------------------------------

    def _principal(self) -> Principal | None:
        """
        The caller: a CLI session by its bearer token when the request carries an
        `Authorization` header, otherwise the browser session cookie.
        """
        if self.headers.get("Authorization") is not None:
            grant = self._bearer_grant()
        else:
            grant = self._browser_grant()
        return Principal.from_session(grant.session) if grant else None

    def _api(self, method: str, path: str):
        """Authenticates, parses and routes a Projects API request."""
        token = self._bearer_token()
        if token is not None and is_api_token(token):
            token_api(self, method, path, token)
            return
        if token is not None and is_service_token(token):
            self._service_api(method, path, token)
            return
        if path == API_V1_PATH or path.startswith(API_V1_PATH + "/"):
            # Only personal API tokens call it; a session is refused as such.
            if self._principal() is None:
                self._json(
                    HTTPStatus.UNAUTHORIZED,
                    {"error": "unauthenticated"},
                    headers={"WWW-Authenticate": 'Bearer realm="nest"'},
                )
            else:
                self._json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "reason": "token_only"})
            return
        if path == WORKLOAD_API_PATH or path.startswith(WORKLOAD_API_PATH + "/"):
            # Only service sessions call it; a User's session is refused as such.
            if self._principal() is None:
                self._json(
                    HTTPStatus.UNAUTHORIZED,
                    {"error": "unauthenticated"},
                    headers={"WWW-Authenticate": 'Bearer realm="nest"'},
                )
            else:
                self._json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "reason": "service_only"})
            return
        principal = self._principal()
        if principal is None:
            self._json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthenticated"},
                headers={"WWW-Authenticate": 'Bearer realm="nest"'},
            )
            return
        payload: dict = {}
        if method == "POST":
            # A browser session's change must come from Nest's own pages.
            if principal.session_kind == "browser" and not self._same_origin(
                require_origin=True,
                on_refuse=lambda: self._audit_settings_cross_origin(principal, path),
            ):
                return
            content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if content_type != "application/json":
                self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "invalid_request"})
                return
            # A full batch of long addresses is larger than the default body limit allows.
            batch = path.startswith(PROJECTS_API_PATH + "/") and path.rstrip("/").endswith(
                "/invitations/batch"
            )
            body = self._read_body(limit=BATCH_INVITE_MAX_BODY_BYTES if batch else MAX_BODY_BYTES)
            if body is None:
                return
            try:
                parsed = json.loads(body or b"{}")
            except ValueError:
                parsed = None
            if not isinstance(parsed, dict):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request"})
                return
            payload = parsed
        try:
            self._api_call(method, path, principal, payload)
        except AccessDeniedError as exc:
            if exc.reason == "member_not_found":
                self._json(HTTPStatus.NOT_FOUND, {"error": "member_not_found"})
            elif exc.visible:
                self._json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "reason": exc.reason})
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        except ProjectNotFoundError, PlatformNotFoundError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        except SlurmAccountNotFoundError, AccountLinkNotFoundError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "account_not_found"})
        except PlatformNotGrantedError:
            self._json(HTTPStatus.CONFLICT, {"error": "platform_not_granted"})
        except SlurmAccountError as exc:
            self._json(HTTPStatus.CONFLICT, {"error": "account_rule", "message": str(exc)})
        except MemberNotFoundError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "member_not_found"})
        except UserNotFoundError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "user_not_found"})
        except NoAccountForEmailError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "no_account_for_email"})
        except InvitationRateLimitError as exc:
            self._json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": "rate_limited", "limit": exc.scope, "retry_after": exc.retry_after},
                headers={"Retry-After": str(exc.retry_after)},
            )
        except BatchTooLargeError as exc:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": "batch_too_large", "max_batch": MAX_BATCH, "count": exc.count},
            )
        except DuplicateMemberError:
            self._json(HTTPStatus.CONFLICT, {"error": "already_member"})
        except AlreadyInvitedError as exc:
            self._json(
                HTTPStatus.CONFLICT,
                {"error": "already_invited", "invitation_id": exc.invitation_id},
            )
        except InvitationNotFoundError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "invitation_not_found"})
        except EmailMismatchError:
            self._json(HTTPStatus.FORBIDDEN, {"error": "email_mismatch"})
        except InvitationUnavailableError as exc:
            self._json(HTTPStatus.GONE, {"error": "invitation_unavailable", "reason": exc.reason})
        except OwnerRuleError:
            self._json(HTTPStatus.CONFLICT, {"error": "owner_rule"})
        except LastPlatformAdminError:
            self._json(HTTPStatus.CONFLICT, {"error": "last_platform_admin"})
        except UserDeletionBlockedError as exc:
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "error": "deletion_blocked",
                    "reason": exc.reason,
                    "ids": [str(i) for i in exc.ids],
                },
            )
        except UserNotActiveError:
            self._json(HTTPStatus.CONFLICT, {"error": "user_not_active"})
        except OrganizationRuleError as exc:
            self._json(HTTPStatus.CONFLICT, {"error": "organization_rule", "reason": exc.reason})
        except LimitVersionConflictError as exc:
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "error": "version_conflict",
                    "current_version": exc.current_version,
                    "message": str(exc),
                },
            )
        except LimitLockedError as exc:
            self._json(
                HTTPStatus.CONFLICT,
                {
                    "error": "locked_by_platform_override",
                    "current_version": exc.current_version,
                    "message": str(exc),
                },
            )
        except AboveCeilingError as exc:
            self._json(
                HTTPStatus.CONFLICT,
                {"error": "above_platform_ceiling", "ceiling": exc.ceiling, "message": str(exc)},
            )
        except LimitError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_limit", "message": str(exc)})
        except LookupError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "user_not_found"})
        except ValueError, TypeError:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request"})

    def _api_call(self, method: str, path: str, who: Principal, body: dict):
        """Runs one Projects API route. Authorization happens in the service."""
        if path == CONNECT_API_PATH or path.startswith(CONNECT_API_PATH + "/"):
            if path != CONNECT_API_PATH:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            self._connect_api(method, who)
            return
        if path == INVITATIONS_API_PATH or path.startswith(INVITATIONS_API_PATH + "/"):
            self._own_invitations_api(method, path, who, body)
            return
        if path == PLATFORMS_API_PATH or path.startswith(PLATFORMS_API_PATH + "/"):
            self._platforms_api(method, path, who)
            return
        if path == ORGANIZATIONS_API_PATH or path.startswith(ORGANIZATIONS_API_PATH + "/"):
            self._organizations_api(method, path, who, body)
            return
        if path == ADMIN_API_PATH or path.startswith(ADMIN_API_PATH + "/"):
            admin_api(self, method, path, who, body)
            return
        if path.rstrip("/") == ACCOUNT_LOCALE_PATH:
            self._account_locale(method, who, body)
            return
        if path == ACCOUNT_API_PATH or path.startswith(ACCOUNT_API_PATH + "/"):
            account_api(self, method, path, who, body)
            return
        if path == EXECUTIONS_API_PATH or path.startswith(EXECUTIONS_API_PATH + "/"):
            execution_lookup_api(self, method, path, who)
            return
        if path == USAGE_API_PATH or path.startswith(USAGE_API_PATH + "/"):
            own_usage_api(self, method, path, who)
            return
        service = self.app.projects
        rest = path[len(PROJECTS_API_PATH) :].strip("/")
        parts = rest.split("/") if rest else []
        if len(parts) >= 2 and parts[1] in ("invitations", "invite-links"):
            self._project_invitations_api(method, parts, who, body)
            return
        if len(parts) >= 2 and parts[1] == "platforms":
            self._project_platforms_api(method, parts, who, body)
            return
        if len(parts) >= 2 and parts[1] == "limits":
            self._project_limits_api(method, parts, who, body)
            return
        if len(parts) >= 2 and parts[1] == "usage":
            project_usage_api(self, method, parts, who)
            return
        if len(parts) >= 2 and parts[1] == "ci-access":
            project_ci_access_api(self, method, parts, who, body)
            return
        if len(parts) >= 2 and parts[1] == "executions":
            project_executions_api(self, method, parts, who)
            return
        ids = [_parse_uuid(part) for part in parts[0:1] + parts[2:3]]
        pid, uid = (ids + [None, None])[:2]
        if None in ids:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        shape = tuple("{id}" if i in (0, 2) else part for i, part in enumerate(parts))
        allowed = _API_ROUTES.get(shape)
        if allowed is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        if method not in allowed:
            self._not_allowed(", ".join(allowed))
            return
        if not parts:
            if method == "GET":
                projects = [_project_json(p, r) for p, r in service.list_projects(who)]
                self._json(HTTPStatus.OK, {"projects": projects})
            else:
                fields = {}
                for name in ("organization_id", "owner_user_id", "reason"):
                    value = body.get(name)
                    if value is not None and not isinstance(value, str):
                        raise TypeError(f"{name} must be a string")
                    fields[name] = value or None
                project = service.create_project(who, _string(body, "name"), **fields)
                role = "owner" if project.owner_user_id == who.user_id else None
                self._json(HTTPStatus.CREATED, _project_json(project, role))
            return
        assert pid is not None
        action = parts[-1] if len(parts) > 1 else ""
        if shape == ("{id}",):
            self._json(HTTPStatus.OK, _project_json(*service.get_project(who, pid)))
        elif action == "rename":
            project = service.rename_project(who, pid, _string(body, "name"))
            self._json(HTTPStatus.OK, _project_json(project, None))
        elif action == "delete":
            self._json(HTTPStatus.OK, _project_json(service.delete_project(who, pid), None))
        elif action == "transfer":
            previous = body.get("previous_owner_role", "admin")
            if not isinstance(previous, str):
                raise TypeError("previous_owner_role must be a string")
            project = service.transfer_ownership(
                who, pid, _string(body, "user_id"), previous_owner_role=previous
            )
            self._json(HTTPStatus.OK, _project_json(project, None))
        elif action == "members" and method == "GET":
            listed = service.members(who, pid)
            # Names of the members the caller may already see, so pages need no IDs.
            names = self.app.sign_in.identities.display_names([m.user_id for m in listed])
            members = [_member_json(m, names.get(m.user_id)) for m in listed]
            # Owners and Admins only: the day each member was last active, nothing finer.
            activity = service.member_activity(who, pid)
            if activity is not None:
                for member, row in zip(listed, members, strict=True):
                    seen = activity.get(member.user_id)
                    row["last_active_on"] = seen.isoformat() if seen else None
            # Owners, Admins and platform support only: the address, else no key at all.
            emails = service.member_emails(who, pid)
            if emails is not None:
                for member, row in zip(listed, members, strict=True):
                    row["email"] = emails.get(member.user_id)
            self._json(HTTPStatus.OK, {"members": members})
        elif action == "members":
            # Exactly one of `user_id` and `email` (stage 2: the Console adds by email).
            if ("user_id" in body) == ("email" in body):
                raise ValueError("give exactly one of user_id and email")
            if "email" in body:
                member = service.add_member_by_email(
                    who, pid, _string(body, "email"), _string(body, "role")
                )
            else:
                member = service.add_member(
                    who, pid, _string(body, "user_id"), _string(body, "role")
                )
            self._json(HTTPStatus.CREATED, _member_json(member))
        elif action == "audit":
            limit = int(self._query_value("limit") or 100)
            before = _optional_int(self._query_value("before"))
            events = service.audit_history(who, pid, limit=limit, before_id=before)
            self._json(HTTPStatus.OK, {"events": [_audit_json(e) for e in events]})
        else:
            assert uid is not None
            if action == "role":
                member = service.change_role(who, pid, uid, _string(body, "role"))
                self._json(HTTPStatus.OK, _member_json(member))
            else:
                service.remove_member(who, pid, uid)
                self._json(HTTPStatus.OK, {"removed": True})

    def _audit_settings_cross_origin(self, principal: Principal, path: str) -> None:
        """Records a refused settings write after the same-origin check, without its body."""
        clean = path.split("?", 1)[0].rstrip("/")
        if clean == f"{ADMIN_API_PATH}/settings/import":
            action = "admin.settings.import"
        elif clean == f"{ADMIN_API_PATH}/settings/console":
            action = "admin.settings.update"
        else:
            return
        self.app.admin.record_settings_refusal(
            principal,
            action,
            "cross_origin",
            {"scope": "deployment", "section": "console"},
        )

    def _connect_api(self, method: str, who: Principal):
        """
        `GET /api/connect`: the Console's *Connect to Project* answer (G02c).

        The connection profiles are the effective settings: the stored `console`
        section when its version applies (and a platform admin may edit it), else
        env and file. Before the first successful read of a database-backed
        Controller, the stored section is unknown, so this answers
        `config_unavailable` and never uses env or file values. An invalid applied
        version fails closed with `config_invalid` and its value-free problems,
        never falling back to env or an earlier version and never showing an
        install command. The eligibility is the Controller's own
        [`authz.ExecutionAccess.project_eligibility`], evaluated now for this
        caller, or `evaluated: false` where this listener has no execution access
        to ask (a Controller without session authentication, or tests).
        """
        if not self._route(method, ("GET",)):
            return
        monitor = getattr(self.app, "runtime_settings", None)
        if monitor is not None and getattr(monitor, "unavailable", False):
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "error": "config_unavailable",
                    "section": "console",
                    "message": (
                        "The stored console settings have not been loaded yet; connection "
                        "settings are hidden until this Controller can read the database"
                    ),
                },
            )
            return
        connect, problems = self._effective_connect()
        if problems:
            self._json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "error": "config_invalid",
                    "section": "console",
                    "problems": problems,
                    "message": (
                        "The stored console settings are invalid; connection settings are "
                        "hidden until a platform admin writes a valid version"
                    ),
                },
            )
            return
        assert connect is not None
        access = self.app.eligibility
        eligibility: list[dict[str, object]] | None = None
        compute_network: str | None = None
        if access is not None:
            compute_network = self._compute_network(access)
            eligibility = [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "role": p.role,
                    "eligible": p.eligible,
                    "reasons": list(p.reasons),
                }
                for p in access.project_eligibility(who)
            ]
        else:
            # Reading the Projects still needs the session's permission to.
            self.app.projects.list_projects(who)
        self._json(
            HTTPStatus.OK,
            connect_payload(
                connect,
                self.app.origin,
                eligibility,
                pilot_approved=self._pilot_approved(who, connect),
                operator=self._platform_admin(who),
                compute_network=compute_network,
            ),
        )

    def _effective_connect(self) -> tuple[ConsoleConnectConfig | None, list[str]]:
        """The Console connection settings in force now: the stored `console`
        section when one applies, else the startup env and file settings."""
        method = getattr(self.app, "effective_connect", None)
        if method is not None:
            return method()
        return getattr(self.app, "connect", None), []

    @staticmethod
    def _compute_network(access) -> str | None:
        """
        Whether the compute nodes of the Controller's Platform reach the network, as
        recorded with the Platform (#435); `None` where there is no such Platform.
        Says nothing about who may run there: the eligibility does.
        """
        platform_id = getattr(access, "platform_id", None)
        if platform_id is None:
            return None
        platform = access.platforms.store.get_platform(platform_id)
        return platform.compute_network if platform is not None else None

    def _platform_admin(self, who: Principal) -> bool:
        """
        Whether the caller is an active platform admin of the management API this
        listener serves (`False` where it serves none). What the Console offers, not
        an authorization: the API checks again on every call.
        """
        admin = getattr(self.app, "admin", None)
        return admin is not None and admin.is_admin(who)

    def _pilot_approved(
        self, who: Principal, connect: ConsoleConnectConfig | None = None
    ) -> bool | None:
        """
        Whether the caller may be shown the hosted pilot profile: asked only while
        it is offered. `None` when the database cannot say, which offers nothing
        (fail closed) but tells the caller the check failed rather than that they
        are not approved. Visibility only; the Controller authorizes every call.
        """
        settings = getattr(self.app, "connect", None) if connect is None else connect
        if settings is None or settings.hosted_profile != "pilot":
            return False
        try:
            approved = self.app.pilot.is_approved(who.user_id)
        except DatabaseError:
            logger.warning("Hosted pilot check failed: not offering it")
            signals.emit("pilot_approval", result="unavailable")
            return None
        if approved:
            logger.info("Hosted pilot profile offered user_id=%s", who.user_id)
        signals.emit("pilot_approval", result="approved" if approved else "not_approved")
        return approved

    def _platforms_api(self, method: str, path: str, who: Principal):
        """`/api/platforms`: discovery of the caller's authorized HPC Platforms."""
        rest = path[len(PLATFORMS_API_PATH) :].strip("/")
        parts = rest.split("/") if rest else []
        if len(parts) > 1:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        if not self._route(method, ("GET",)):
            return
        catalog = self.app.platforms
        project_id = self._query_value("project_id")
        if project_id is not None and _parse_uuid(project_id) is None:
            raise ValueError("project_id is not a valid UUID")
        if parts:
            platform = catalog.resolve_platform(who, parts[0], project_id=project_id)
            summary = next(
                (
                    s
                    for s in catalog.list_platforms(who, project_id=project_id)
                    if s.platform.id == platform.id
                ),
                None,
            )
            if summary is None:  # Access ended between the two reads.
                raise PlatformNotFoundError("No such Platform")
            self._json(HTTPStatus.OK, _platform_json(summary))
            return
        summaries = catalog.list_platforms(who, project_id=project_id)
        try:
            default = str(catalog.resolve_platform(who, project_id=project_id).id)
        except PlatformResolutionError:
            default = None
        self._json(
            HTTPStatus.OK,
            {"platforms": [_platform_json(s) for s in summaries], "default_platform_id": default},
        )

    def _project_platforms_api(self, method: str, parts: list[str], who: Principal, body: dict):
        """`/api/projects/<id>/platforms[/default]`: Project-to-Platform eligibility."""
        pid = _parse_uuid(parts[0])
        shape = tuple(parts[1:])
        allowed = {("platforms",): ("GET",), ("platforms", "default"): ("POST",)}.get(shape)
        if pid is None:
            allowed = None
        if not self._route(method, allowed):
            return
        assert pid is not None
        catalog = self.app.platforms
        if shape == ("platforms",):
            self._json(HTTPStatus.OK, _project_platforms_json(catalog.project_platforms(who, pid)))
            return
        if "platform" not in body:
            raise TypeError("platform must be given, or null to clear the default")
        reference = body["platform"]
        if reference is not None and not isinstance(reference, str):
            raise TypeError("platform must be a string or null")
        view = catalog.set_project_default(who, pid, reference)
        self._json(HTTPStatus.OK, _project_platforms_json(view))

    def _project_limits_api(self, method: str, parts: list[str], who: Principal, body: dict):
        """
        `/api/projects/<id>/limits[/clear]`: the Project's usage limits (F02c).

        `GET` answers the limits, the Platform ceilings and current use to any
        member. `POST` sets one, `POST .../clear` clears one: Owners and Admins
        only, each with `{"platform": <id, slug or null for all>, "limit": <name>,
        "expected_version": <version read, 0 for none>}` and, to set, `"value"`.
        """
        pid = _parse_uuid(parts[0])
        shape = tuple(parts[1:])
        allowed = {("limits",): ("GET", "POST"), ("limits", "clear"): ("POST",)}.get(shape)
        if pid is None:
            allowed = None
        if not self._route(method, allowed):
            return
        assert pid is not None
        service: LimitService = self.app.limits
        if method == "GET":
            self._json(HTTPStatus.OK, limits_view_json(service.project_view(who, pid)))
            return
        platform, name, expected = _limit_body(body)
        if shape == ("limits", "clear"):
            change = service.clear_project_limit(
                who, pid, platform, name, expected_version=expected
            )
        else:
            # Setting never clears: a missing or null value is a malformed request, and
            # clearing is its own route.
            if body.get("value") is None:
                raise TypeError("value must be a whole number; use /limits/clear to clear")
            change = service.set_project_limit(
                who, pid, platform, name, body["value"], expected_version=expected
            )
        view: ProjectLimitsView = service.project_view(who, pid)
        self._json(HTTPStatus.OK, {"changed": change.changed, **limits_view_json(view)})

    def _organizations_api(self, method: str, path: str, who: Principal, body: dict):
        """`/api/organizations`: Organization CRUD and membership."""
        service = self.app.organizations
        rest = path[len(ORGANIZATIONS_API_PATH) :].strip("/")
        parts = rest.split("/") if rest else []
        ids = [_parse_uuid(part) for part in parts[0:1] + parts[2:3]]
        if None in ids:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        oid, uid = (ids + [None, None])[:2]
        shape = tuple("{id}" if i in (0, 2) else part for i, part in enumerate(parts))
        if not self._route(method, _ORGANIZATION_ROUTES.get(shape)):
            return
        if not parts:
            if method == "GET":
                items = [_organization_json(o, r) for o, r in service.list_organizations(who)]
                self._json(HTTPStatus.OK, {"organizations": items})
            else:
                organization = service.create_organization(who, _string(body, "name"))
                self._json(HTTPStatus.CREATED, _organization_json(organization, "org_admin"))
            return
        assert oid is not None
        action = parts[-1] if len(parts) > 1 else ""
        if shape == ("{id}",):
            self._json(HTTPStatus.OK, _organization_json(*service.get_organization(who, oid)))
        elif action == "rename":
            organization = service.rename_organization(who, oid, _string(body, "name"))
            self._json(HTTPStatus.OK, _organization_json(organization, None))
        elif action == "delete":
            service.delete_organization(who, oid)
            self._json(HTTPStatus.OK, {"deleted": True})
        elif action == "members" and method == "GET":
            members = [_org_member_json(m) for m in service.members(who, oid)]
            self._json(HTTPStatus.OK, {"members": members})
        elif action == "members":
            member = service.add_member(who, oid, _string(body, "user_id"), _string(body, "role"))
            self._json(HTTPStatus.CREATED, _org_member_json(member))
        else:
            assert uid is not None
            if action == "role":
                member = service.change_role(who, oid, uid, _string(body, "role"))
                self._json(HTTPStatus.OK, _org_member_json(member))
            else:
                service.remove_member(who, oid, uid)
                self._json(HTTPStatus.OK, {"removed": True})

    def _account_locale(self, method: str, who: Principal, body: dict):
        """`/api/account/locale`: the caller's own Console language, `{"locale": ...}`. Only
        a language this Console offers, or `null` to follow the browser again. Only the
        Console's own (browser) sessions use it."""
        if not self._route(method, ("GET", "POST")):
            return
        if who.session_kind != "browser":
            self._json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "reason": "browser_only"})
            return
        identities = self.app.sign_in.identities
        if method == "GET":
            self._json(HTTPStatus.OK, {"locale": identities.get_locale(who.user_id)})
            return
        locale = body.get("locale")
        if set(body) != {"locale"} or not (
            locale is None or (isinstance(locale, str) and locale in self.app.connect.languages)
        ):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request"})
            return
        if not identities.set_locale(who.user_id, locale):
            self._json(HTTPStatus.NOT_FOUND, {"error": "user_not_found"})
            return
        self._json(HTTPStatus.OK, {"locale": locale})

    def _route(self, method: str, allowed: tuple[str, ...] | None) -> bool:
        """Whether a route exists and takes `method`, answering when not."""
        if allowed is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return False
        if method not in allowed:
            self._not_allowed(", ".join(allowed))
            return False
        return True

    def _project_invitations_api(self, method: str, parts: list[str], who: Principal, body: dict):
        """`/api/projects/<id>/invitations` and `/invite-links`, for Owners and Admins."""
        pid = _parse_uuid(parts[0])
        # `invitations/batch` is a named route, not an ID.
        named = len(parts) == 3 and parts[1] == "invitations" and parts[2] in _NAMED_INVITATIONS
        item = _parse_int_id(parts[2]) if len(parts) > 2 and not named else None
        if pid is None or (len(parts) > 2 and not named and item is None):
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        shape = tuple(
            "{n}" if i == 2 and not named else part for i, part in enumerate(parts[1:], 1)
        )
        if not self._route(method, _INVITATION_ROUTES.get(shape)):
            return
        service = self.app.invitations
        include_closed = self._query_value("include_closed") == "true"
        if shape == ("invitations", "batch"):
            emails = body.get("emails")
            if isinstance(emails, str):
                emails = [emails]
            if not isinstance(emails, list) or not all(isinstance(e, str) for e in emails):
                raise TypeError("emails must be a list of strings")
            outcomes = service.invite_many(
                who,
                pid,
                emails,
                _string(body, "role"),
                ttl_seconds=_optional_number(body, "ttl_seconds"),
                send_email=_optional_bool(body, "send_email", True),
            )
            self._json(HTTPStatus.OK, _batch_json(outcomes))
        elif shape == ("invitations",) and method == "GET":
            found = service.invitations(who, pid, include_closed=include_closed)
            self._json(HTTPStatus.OK, {"invitations": [_invitation_json(i) for i in found]})
        elif shape == ("invitations",):
            issued = service.invite(
                who,
                pid,
                _string(body, "email"),
                _string(body, "role"),
                ttl_seconds=_optional_number(body, "ttl_seconds"),
                send_email=_optional_bool(body, "send_email", True),
            )
            self._json(
                HTTPStatus.CREATED, _issued_json(issued.invitation, issued.link, issued.emailed)
            )
        elif shape == ("invitations", "{n}", "resend"):
            assert item is not None
            issued = service.resend(
                who, pid, item, send_email=_optional_bool(body, "send_email", True)
            )
            self._json(HTTPStatus.OK, _issued_json(issued.invitation, issued.link, issued.emailed))
        elif shape == ("invitations", "{n}", "revoke"):
            assert item is not None
            self._json(
                HTTPStatus.OK, {"invitation": _invitation_json(service.revoke(who, pid, item))}
            )
        elif shape == ("invite-links",) and method == "GET":
            links = service.links(who, pid, include_closed=include_closed)
            self._json(HTTPStatus.OK, {"invite_links": [_link_json(link) for link in links]})
        elif shape == ("invite-links",):
            max_uses = body.get("max_uses", 1)
            if not isinstance(max_uses, int) or isinstance(max_uses, bool):
                raise TypeError("max_uses must be an integer")
            created = service.create_link(
                who,
                pid,
                _string(body, "role"),
                max_uses=max_uses,
                ttl_seconds=_optional_number(body, "ttl_seconds"),
            )
            self._json(
                HTTPStatus.CREATED,
                {"invite_link": _link_json(created.invite_link), "link": created.link},
            )
        else:
            assert item is not None
            revoked = service.revoke_link(who, pid, item)
            self._json(HTTPStatus.OK, {"invite_link": _link_json(revoked)})

    def _own_invitations_api(self, method: str, path: str, who: Principal, body: dict):
        """`/api/invitations`: the caller's own pending invitations and redemption."""
        rest = path[len(INVITATIONS_API_PATH) :].strip("/")
        parts = rest.split("/") if rest else []
        item = _parse_int_id(parts[0]) if len(parts) == 2 else None
        if len(parts) == 2 and item is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        shape = tuple("{n}" if i == 0 and len(parts) == 2 else p for i, p in enumerate(parts))
        if not self._route(method, _OWN_INVITATION_ROUTES.get(shape)):
            return
        service = self.app.invitations
        if not parts:
            pending = [_pending_json(p) for p in service.pending(who)]
            self._json(HTTPStatus.OK, {"invitations": pending})
        elif shape == ("preview",):
            self._json(HTTPStatus.OK, _preview_json(service.preview(who, _string(body, "token"))))
        elif shape == ("redeem",):
            decision = body.get("decision", "accept")
            if decision not in ("accept", "decline"):
                raise ValueError("decision must be accept or decline")
            outcome = service.redeem(who, _string(body, "token"), accept=decision == "accept")
            if isinstance(outcome, Acceptance):
                self._json(HTTPStatus.OK, _acceptance_json(outcome))
            else:
                self._json(HTTPStatus.OK, {"invitation_id": outcome.id, "status": outcome.status})
        elif shape == ("{n}", "accept"):
            assert item is not None
            self._json(HTTPStatus.OK, _acceptance_json(service.accept(who, item)))
        else:
            assert item is not None
            declined = service.decline(who, item)
            self._json(HTTPStatus.OK, {"invitation_id": declined.id, "status": declined.status})

    def _read_cookie(self, name: str) -> str | None:
        raw = self.headers.get_all("Cookie") or []
        jar: SimpleCookie = SimpleCookie()
        for header in raw:
            try:
                jar.load(header)
            except CookieError:
                return None
        morsel = jar.get(name)
        return morsel.value if morsel is not None and morsel.value else None


_API_ROUTES: dict[tuple[str, ...], tuple[str, ...]] = {
    (): ("GET", "POST"),
    ("{id}",): ("GET",),
    ("{id}", "rename"): ("POST",),
    ("{id}", "delete"): ("POST",),
    ("{id}", "transfer"): ("POST",),
    ("{id}", "members"): ("GET", "POST"),
    ("{id}", "members", "{id}", "role"): ("POST",),
    ("{id}", "members", "{id}", "remove"): ("POST",),
    ("{id}", "audit"): ("GET",),
}
"""Projects API routes under `PROJECTS_API_PATH` and their methods."""

_ORGANIZATION_ROUTES: dict[tuple[str, ...], tuple[str, ...]] = {
    (): ("GET", "POST"),
    ("{id}",): ("GET",),
    ("{id}", "rename"): ("POST",),
    ("{id}", "delete"): ("POST",),
    ("{id}", "members"): ("GET", "POST"),
    ("{id}", "members", "{id}", "role"): ("POST",),
    ("{id}", "members", "{id}", "remove"): ("POST",),
}
"""Organizations API routes under `ORGANIZATIONS_API_PATH` and their methods."""


_NAMED_INVITATIONS = ("batch",)
"""Routes under `<id>/invitations/` that are names, not invitation IDs."""

_INVITATION_ROUTES: dict[tuple[str, ...], tuple[str, ...]] = {
    ("invitations",): ("GET", "POST"),
    ("invitations", "batch"): ("POST",),
    ("invitations", "{n}", "resend"): ("POST",),
    ("invitations", "{n}", "revoke"): ("POST",),
    ("invite-links",): ("GET", "POST"),
    ("invite-links", "{n}", "revoke"): ("POST",),
}
"""Invitation routes under `PROJECTS_API_PATH/<id>/` and their methods."""

_OWN_INVITATION_ROUTES: dict[tuple[str, ...], tuple[str, ...]] = {
    (): ("GET",),
    ("preview",): ("POST",),
    ("redeem",): ("POST",),
    ("{n}", "accept"): ("POST",),
    ("{n}", "decline"): ("POST",),
}
"""Routes under `INVITATIONS_API_PATH` and their methods."""

_UNAVAILABLE = {
    "expired": "This invitation has expired. Ask a Project administrator for a new one.",
    "revoked": "This invitation was revoked.",
    "accepted": "This invitation was already accepted.",
    "declined": "This invitation was declined.",
    "exhausted": "This invite link has been used as many times as it allows.",
    "already_redeemed": "You have already used this invite link.",
    "issuer_not_authorized": "The person who invited you can no longer invite members.",
    "project_deleted": "This Project no longer exists.",
    "user_disabled": "Your Nest account is disabled.",
}
"""What the invitation page says for each [`db.InvitationUnavailableError`] reason."""


def _service_project_json(
    project_id: UUID, project: Project | None, grants: list, *, executes: bool
) -> dict:
    """
    A granted Project as a service principal sees it: no members, no roles.
    `executes` says whether this deployment honours `run.*` grants at all
    (`NEST_SERVICE_EXECUTION=enabled`).
    """
    return {
        "id": str(project_id),
        "name": project.name if project else None,
        "grants": [
            {
                "id": grant.id,
                "platform_id": _id(grant.platform_id),
                "capabilities": list(grant.capabilities),
            }
            for grant in grants
        ],
        # Whether a grant here carries an execution capability that this
        # deployment honours (D10). The Controller still checks each call against
        # the grants in force then.
        "hpc_authority": executes
        and any(
            capability.startswith("run.") for grant in grants for capability in grant.capabilities
        ),
    }


def _is_api(path: str) -> bool:
    return any(
        path == root or path.startswith(root + "/")
        for root in (
            WORKLOAD_API_PATH,
            CONNECT_API_PATH,
            PROJECTS_API_PATH,
            INVITATIONS_API_PATH,
            PLATFORMS_API_PATH,
            ORGANIZATIONS_API_PATH,
            ADMIN_API_PATH,
            USAGE_API_PATH,
            ACCOUNT_API_PATH,
            API_V1_PATH,
            EXECUTIONS_API_PATH,
        )
    )


def _is_console(path: str) -> bool:
    return path == CONSOLE_PATH or path.startswith(CONSOLE_PATH + "/")


def _parse_int_id(value: str) -> int | None:
    return int(value) if value.isdecimal() and value.isascii() and len(value) <= 18 else None


def _optional_number(body: dict, name: str) -> float | None:
    value = body.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{name} must be a number")
    return float(value)


def _optional_bool(body: dict, name: str, default: bool) -> bool:
    value = body.get(name, default)
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be true or false")
    return value


def _parse_uuid(value: str) -> UUID | None:
    try:
        return UUID(value) if len(value) == 36 else None
    except ValueError:
        return None


def _string(body: dict, name: str) -> str:
    value = body.get(name)
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    return value


def _limit_body(body: dict) -> tuple[str | None, str, int]:
    """`platform` (a string or null), `limit` and `expected_version` of a limit change."""
    if "platform" not in body:
        raise TypeError("platform must be given: a Platform ID or slug, or null for all")
    platform = body["platform"]
    if platform is not None and not isinstance(platform, str):
        raise TypeError("platform must be a string or null")
    expected = body.get("expected_version")
    if isinstance(expected, bool) or not isinstance(expected, int):
        raise TypeError("expected_version must be the version read, 0 when none was set")
    return platform, _string(body, "limit"), expected


def _optional_int(value: str | None) -> int | None:
    return int(value) if value else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _id(value: UUID | None) -> str | None:
    return str(value) if value else None


def _project_json(project: Project, role: str | None) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": str(project.id),
        "name": project.name,
        "organization_id": _id(project.organization_id),
        "owner_user_id": str(project.owner_user_id),
        "created_by_user_id": str(project.created_by_user_id),
        "created_at": _iso(project.created_at),
        "deleted_at": _iso(project.deleted_at),
    }
    if role is not None:
        payload["role"] = role
    return payload


def _platform_json(summary: PlatformSummary) -> dict[str, object]:
    platform = summary.platform
    return {
        "id": str(platform.id),
        "slug": platform.slug,
        "display_name": platform.display_name,
        "operator_name": platform.operator_name,
        "scheduler": platform.scheduler,
        "is_default": platform.is_default,
        "transport_modes": list(summary.transport_modes),
        "login_node_count": summary.login_node_count,
        "compute_network": platform.compute_network,
        "gpu": platform.gpu,
    }


def _project_platforms_json(view: ProjectPlatforms) -> dict[str, object]:
    selection = view.selection
    platforms = []
    for summary in view.platforms:
        item = _platform_json(summary)
        item["is_project_default"] = summary.platform.id == view.project_default_platform_id
        platforms.append(item)
    return {
        "project_id": str(view.project_id),
        "platforms": platforms,
        "project_default_platform_id": _id(view.project_default_platform_id),
        "default_platform_id": str(selection.platform.id) if selection else None,
        "default_origin": selection.origin if selection else None,
        "unresolved_reason": view.unresolved_reason,
    }


def _organization_json(organization: Organization, role: str | None) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": str(organization.id),
        "name": organization.name,
        "created_by_user_id": _id(organization.created_by_user_id),
        "created_at": _iso(organization.created_at),
    }
    if role is not None:
        payload["role"] = role
    return payload


def _org_member_json(member: OrganizationMembership) -> dict[str, object]:
    return {
        "organization_id": str(member.organization_id),
        "user_id": str(member.user_id),
        "role": member.role,
        "created_at": _iso(member.created_at),
    }


def _member_json(member: Membership, display_name: str | None = None) -> dict[str, object]:
    return {
        "user_id": str(member.user_id),
        "display_name": display_name,
        "role": member.role,
        "added_by_user_id": _id(member.added_by_user_id),
        "created_at": _iso(member.created_at),
        "support_expires_at": _iso(member.support_expires_at),
    }


def _audit_json(event: ProjectAuditEvent) -> dict[str, object]:
    return {
        "id": event.id,
        "occurred_at": _iso(event.occurred_at),
        "event": event.event,
        "target_user_id": _id(event.target_user_id),
        "old_role": event.old_role,
        "new_role": event.new_role,
        "actor_user_id": _id(event.actor_user_id),
        "actor_operator": event.actor_operator,
        "reason": event.reason,
        "support_expires_at": _iso(event.support_expires_at),
    }


def _delivery_json(invitation: EmailInvitation) -> dict[str, object] | None:
    d = invitation.delivery
    if d is None:
        return None
    return {
        "status": d.status,
        "attempts": d.attempts,
        "max_attempts": d.max_attempts,
        "last_error": d.last_error,
        "last_error_kind": d.last_error_kind,
        "next_attempt_at": _iso(d.next_attempt_at),
        "sent_at": _iso(d.sent_at),
    }


def _invitation_json(invitation: EmailInvitation) -> dict[str, object]:
    return {
        "id": invitation.id,
        "project_id": str(invitation.project_id),
        "email": invitation.email,
        "role": invitation.role,
        "status": invitation.status,
        "invited_by_user_id": str(invitation.invited_by_user_id),
        "created_at": _iso(invitation.created_at),
        "expires_at": _iso(invitation.expires_at),
        "accepted_at": _iso(invitation.accepted_at),
        "accepted_by_user_id": _id(invitation.accepted_by_user_id),
        "declined_at": _iso(invitation.declined_at),
        "revoked_at": _iso(invitation.revoked_at),
        "delivery": _delivery_json(invitation),
    }


def _issued_json(invitation: EmailInvitation, link: str, emailed: bool) -> dict[str, object]:
    return {"invitation": _invitation_json(invitation), "link": link, "emailed": emailed}


def _outcome_json(outcome: BatchOutcome) -> dict[str, object]:
    item: dict[str, object] = {"email": outcome.email, "status": outcome.status}
    if outcome.issued is not None:
        issued = outcome.issued
        item.update(_issued_json(issued.invitation, issued.link, issued.emailed))
    if outcome.invitation_id is not None:
        item["invitation_id"] = outcome.invitation_id
    if outcome.retry_after is not None:
        item["retry_after"] = outcome.retry_after
    return item


def _batch_json(outcomes: list[BatchOutcome]) -> dict[str, object]:
    """A batch invitation's answer: each address's outcome, and how many had each."""
    counts: dict[str, int] = {}
    for outcome in outcomes:
        counts[outcome.status] = counts.get(outcome.status, 0) + 1
    return {"results": [_outcome_json(o) for o in outcomes], "counts": counts}


def _link_json(link: InviteLink) -> dict[str, object]:
    return {
        "id": link.id,
        "project_id": str(link.project_id),
        "role": link.role,
        "status": link.status,
        "max_uses": link.max_uses,
        "use_count": link.use_count,
        "created_by_user_id": str(link.created_by_user_id),
        "created_at": _iso(link.created_at),
        "expires_at": _iso(link.expires_at),
        "revoked_at": _iso(link.revoked_at),
    }


def _pending_json(pending: PendingInvitation) -> dict[str, object]:
    return {
        "id": pending.id,
        "project_id": str(pending.project_id),
        "project_name": pending.project_name,
        "role": pending.role,
        "invited_by_name": pending.invited_by_name,
        "created_at": _iso(pending.created_at),
        "expires_at": _iso(pending.expires_at),
    }


def _preview_json(preview: InvitationPreview) -> dict[str, object]:
    return {
        "kind": preview.kind,
        "id": preview.id,
        "project_id": str(preview.project_id),
        "project_name": preview.project_name,
        "role": preview.role,
        "status": preview.status,
        "expires_at": _iso(preview.expires_at),
    }


def _acceptance_json(acceptance: Acceptance) -> dict[str, object]:
    return {
        "kind": acceptance.kind,
        "id": acceptance.invitation_id,
        "project_id": str(acceptance.project_id),
        "role": acceptance.role,
        "already_member": acceptance.already_member,
    }


class AuthHTTPServer(LimitedHTTPServer):
    """
    HTTP server for the sign-in routes. Each request runs in its own daemon thread. How
    many there are and how long they wait for a request is in [`listener`].

    Args:
        sign_in ([`auth.GoogleSignIn`]): The sign-in service.
        address (`tuple[str, int]`): Host and port to listen on.
        cli ([`auth.CLISignIn`], *optional*): CLI sign-in service. Defaults to one
            on the sign-in's database and session lifetimes.
        projects ([`authz.ProjectService`], *optional*): Projects API service.
            Defaults to one on the sign-in's database.
        platforms ([`authz.PlatformCatalog`], *optional*): Platforms API service.
            Defaults to one on the sign-in's database.
        invitations ([`authz.InvitationService`], *optional*): Invitation service.
            Defaults to one on the Projects service and `email`, whose links use
            `NEST_PUBLIC_URL` with email enabled and this listener's origin otherwise.
        email ([`mail.EmailService`], *optional*): Email delivery for invitations
            and administrators' test messages (`/api/admin/email`).
        organizations ([`authz.OrganizationService`], *optional*): Organizations API
            service. Defaults to one on the Projects service's authorizer.
        admin ([`authz.AdminService`], *optional*): Privileged management API
            service. Defaults to one on the Projects service.
        provider_policy ([`authz.ProviderPolicy`], *optional*): The Controller's
            Provider approval source, reported by the default `admin` service.
        eligibility ([`authz.ExecutionAccess`], *optional*): The Controller's
            execution access check, which the Console's `/api/connect` asks which
            Projects may run here and why not. Without it, eligibility is not reported.
        workload ([`auth.WorkloadExchange`], *optional*): The CI workload token
            exchange. Without it, `/auth/workload/token` is not found and no service
            token is accepted.
        pilot ([`db.HostedPilotStore`], *optional*): Who may be shown the hosted
            pilot profile. Defaults to one on the sign-in's database.
        limits ([`authz.LimitService`], *optional*): Project usage limits and
            Platform ceilings (F02c). Defaults to one on the Projects service.
        usage ([`authz.UsageService`], *optional*): GPU-hour showback (#456).
            Defaults to one on the Projects service.
        admission_limits ([`config.AdmissionLimits`], *optional*): The deployment's
            limits the default `limits` service shows as context.
        ci_access ([`authz.CIAccessService`], *optional*): The Console's CI access
            requests (G02e). Defaults to one enabled only while `workload` is given
            with service Executions on, with GitHub ID lookups.
        admission ([`admission.RegistryAdmission`], *optional*): The Controller's
            Execution Registry admission, which the Console's Executions pages read
            through `eligibility`'s checks. Without either, they answer
            `executions_unavailable`.
        execution_limiter ([`rpc_guard.TokenBuckets`], *optional*): The per-User
            rate limit of the Executions routes that reach the HPC system; the
            Controller passes its `RpcGuard`'s User buckets.
    """

    allow_reuse_address = False

    def __init__(
        self,
        sign_in: GoogleSignIn,
        address: tuple[str, int],
        *,
        cli: CLISignIn | None = None,
        projects: ProjectService | None = None,
        invitations: InvitationService | None = None,
        platforms: PlatformCatalog | None = None,
        email: EmailService | None = None,
        organizations: OrganizationService | None = None,
        admin: AdminService | None = None,
        provider_policy: ProviderPolicy | None = None,
        eligibility: ExecutionAccess | None = None,
        workload: WorkloadExchange | None = None,
        pilot: HostedPilotStore | None = None,
        limits: LimitService | None = None,
        usage: UsageService | None = None,
        admission_limits: AdmissionLimits | None = None,
        ci_access: CIAccessService | None = None,
        admission: RegistryAdmission | None = None,
        execution_limiter: TokenBuckets | None = None,
        runtime_settings: SettingsMonitor | None = None,
    ):
        self.sign_in = sign_in
        self.runtime_settings = runtime_settings
        self.eligibility = eligibility
        self.executions = (
            ExecutionConsole(eligibility, admission, execution_limiter)
            if eligibility is not None
            else None
        )
        self.workload = workload
        self.service_access = (
            ServiceAccess(sign_in.database, workload.audit) if workload is not None else None
        )
        self.cli = cli or CLISignIn(sign_in.database, sign_in.sessions)
        config = sign_in.config
        self.callback_path = urlsplit(config.redirect_url).path
        self.secure = config.secure_cookies
        self.session_cookie = SESSION_COOKIE if self.secure else INSECURE_SESSION_COOKIE
        self.refresh_cookie = REFRESH_COOKIE if self.secure else INSECURE_REFRESH_COOKIE
        redirect = urlsplit(config.redirect_url)
        self.origin = f"{redirect.scheme}://{redirect.netloc}"
        self.legacy_origins: tuple[str, ...] = tuple(getattr(config, "legacy_origins", ()) or ())
        self.legacy_hosts = _legacy_hosts(self.legacy_origins)
        self.connect = getattr(config, "console", None) or ConsoleConnectConfig()
        self.pilot = pilot or HostedPilotStore(sign_in.database)
        self.sessions = sign_in.session_store
        self.projects = projects or ProjectService(sign_in.database)
        self.platforms = platforms or PlatformCatalog(sign_in.database, projects=self.projects)
        self.organizations = organizations or OrganizationService(
            sign_in.database, self.projects.authorizer
        )
        self.invitations = invitations or InvitationService(
            sign_in.database, self.projects, email, link_base_url=self.origin
        )
        self.admin = admin or AdminService(
            sign_in.database, self.projects, policy=provider_policy, email=email
        )
        self.email_tests = EmailTestService(self.admin, email)
        self.limits = limits or LimitService(
            sign_in.database, self.projects, deployment=admission_limits
        )
        self.usage = usage or UsageService(sign_in.database, self.projects)
        self.api_tokens = ApiTokenService(sign_in.database, self.projects.authorizer.audit)
        self.api_token_limiter = RateLimiter()
        self.api_token_failures = RateLimiter(limit=FAILURE_LIMIT)
        self.ci_access = ci_access or CIAccessService(
            sign_in.database,
            self.projects,
            settings=CIAccessSettings(
                workload.config.audience if workload is not None else None,
                workload is not None and workload.config.service_execution,
                workload.config.session_limit_max
                if workload is not None
                else DEFAULT_SERVICE_SESSION_LIMIT_MAX,
            ),
            lookup=GitHubRepositoryLookup(),
        )
        super().__init__(address, _Handler)
        self.callbacks = threading.BoundedSemaphore(max(1, self.max_connections // 5))

    def effective_connect(self) -> tuple[ConsoleConnectConfig | None, list[str]]:
        """
        The Console connection settings in force now. With a runtime settings
        monitor and an applied stored `console` section, the effective settings are
        built from that document merged with the current bootstrap; before the
        first successful stored read, or when the applied version is invalid, this
        returns `(None, problems)` and does not fall back to env, file or an
        earlier version. Otherwise env and file stay in force.
        """
        monitor = self.runtime_settings
        if monitor is None:
            return self.connect, []
        connect, problems = monitor.effective_console(self.sign_in.config.redirect_url)
        if problems:
            return None, problems
        return (self.connect if connect is None else connect), []


@dataclass
class AuthService:
    """
    The Controller's sign-in service.

    Attributes:
        server ([`auth.AuthHTTPServer`] or `None`): The listener, or `None` when
            Google sign-in is not configured.
    """

    server: AuthHTTPServer | None = None
    thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        """Whether Google sign-in is served."""
        return self.server is not None

    @property
    def address(self) -> str | None:
        """The listener's bound `host:port`, or `None`."""
        if self.server is None:
            return None
        host, port = self.server.server_address[:2]
        return f"{host}:{port}"

    def stop(self) -> None:
        """Stops the listener and waits for its loop to exit."""
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=10)


def _legacy_hosts(origins: tuple[str, ...]) -> dict[str, str]:
    """Maps each `Host` header value a legacy origin is reached by to that origin."""
    hosts: dict[str, str] = {}
    for origin in origins:
        parts = urlsplit(origin)
        netloc = parts.netloc.lower()
        hosts[netloc] = origin
        default = {"https": 443, "http": 80}.get(parts.scheme)
        if parts.port is None and default is not None:
            hosts[f"{netloc}:{default}"] = origin
        elif parts.port == default and parts.hostname:
            hosts[parts.hostname] = origin
    return hosts


def _split_bind(bind: str) -> tuple[str, int]:
    host, _, port = bind.rpartition(":")
    return host.strip("[]"), int(port)


def start_auth_service(
    config: GoogleAuthConfig | None,
    database: Database | None,
    *,
    sign_in=None,
    cli: CLISignIn | None = None,
    bootstrap_admin_email: str | None = None,
    email: EmailService | None = None,
    provider_policy: ProviderPolicy | None = None,
    eligibility: ExecutionAccess | None = None,
    workload: WorkloadExchange | None = None,
    admission_limits: AdmissionLimits | None = None,
    admission: RegistryAdmission | None = None,
    execution_limiter: TokenBuckets | None = None,
    runtime_settings: SettingsMonitor | None = None,
) -> AuthService:
    """
    Starts the auth listener when Google sign-in is configured.

    Never contacts Google at startup: a Google outage cannot stop the Controller.

    Args:
        config ([`config.GoogleAuthConfig`] or `None`): Google settings, or `None`.
        database ([`db.Database`] or `None`): Open database; required when enabled.
        sign_in ([`auth.GoogleSignIn`], *optional*): Replaces the default service,
            for tests with a fake provider.
        cli ([`auth.CLISignIn`], *optional*): Replaces the default CLI sign-in
            service, for tests with a shorter poll interval.
        bootstrap_admin_email (`str`, *optional*): `NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL`,
            passed to the default [`auth.GoogleSignIn`].
        email ([`mail.EmailService`], *optional*): Email delivery for invitations;
            invitations are shared by link only without it.
        provider_policy ([`authz.ProviderPolicy`], *optional*): The Controller's
            Provider approval source, reported by the privileged management API.
        eligibility ([`authz.ExecutionAccess`], *optional*): The Controller's
            execution access check, for the Console's Project eligibility.
        workload ([`auth.WorkloadExchange`], *optional*): The CI workload token
            exchange (`NEST_WORKLOAD_OIDC_AUDIENCE`).
        admission_limits ([`config.AdmissionLimits`], *optional*): The deployment's
            admission limits, shown beside the Project usage limits (F02c).
        admission ([`admission.RegistryAdmission`], *optional*): The Controller's
            Execution Registry admission, for the Console's Executions pages.
        execution_limiter ([`rpc_guard.TokenBuckets`], *optional*): The per-User
            rate limit those pages' HPC-reaching routes share with the RPCs.
        runtime_settings ([`settings_monitor.SettingsMonitor`], *optional*): The
            Controller's runtime settings, for the Console's read-only view.

    Raises:
        `OSError`: If `NEST_AUTH_HTTP_BIND` cannot be bound.
    """
    if config is None:
        logger.info("Google sign-in disabled")
        return AuthService()
    if database is None:
        raise RuntimeError("Google sign-in needs the database")
    sign_in = sign_in or GoogleSignIn(config, database, bootstrap_admin_email=bootstrap_admin_email)
    server = AuthHTTPServer(
        sign_in,
        _split_bind(config.http_bind),
        cli=cli,
        email=email,
        provider_policy=provider_policy,
        eligibility=eligibility,
        workload=workload,
        admission_limits=admission_limits,
        admission=admission,
        execution_limiter=execution_limiter,
        runtime_settings=runtime_settings,
    )
    thread = threading.Thread(target=server.serve_forever, name="nest-auth-http", daemon=True)
    thread.start()
    service = AuthService(server, thread)
    policy = sign_in.sessions
    logger.info(
        "Google sign-in enabled listening=%s login_path=%s cli_approve_path=%s redirect_url=%s "
        "access_token_ttl=%g refresh_ttl=%g session_max_lifetime=%g",
        service.address,
        LOGIN_PATH,
        CLI_APPROVE_PATH,
        config.redirect_url,
        policy.access_token_ttl,
        policy.refresh_ttl,
        policy.max_lifetime,
    )
    return service
