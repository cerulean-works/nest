"""The browser Management Console (G02a).

The HTTP tests check what the auth listener serves for the Console (its pages,
headers and sign-in return) and that the JSON routes the Console calls keep
enforcing the Project role matrix, sessions and the same-origin (CSRF) check
whatever a client sends. The browser tests drive the Console in a real Chromium
(through Playwright) signed in with the fake Google provider in `fake_oidc`.

Platform-admin features (Project creation with an explicit Owner, the user
directory, Platform grants, Slurm account links and Provider approvals) use the
privileged management API of G03 (#79): `test_privileged_ui_is_gated_on_the_admin_api`
checks that the Console shows none of them without it, and the `ConsoleAdmin*Tests`
drive them against it, in each Provider approval mode, checking what the page
says against the admission authority the Controller would use.
"""

import base64
import contextlib
import dataclasses
import hashlib
import html.parser
import http.client
import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from typing import Any, ClassVar, cast
from unittest import mock

from admin_fixture import owned_project
from browser_fixture import BrowserTestCase, PlaywrightError
from fake_oidc import CLIENT_ID, CLIENT_SECRET, Account, FakeGoogle
from test_authz import _Base, browser
from test_google_auth import Browser, free_port, start_on_free_port

from nest import project_selection
from nest.auth import INSECURE_SESSION_COOKIE, LOGIN_PATH, GoogleSignIn, start_auth_service
from nest.auth.console import (
    CONSOLE_CSP,
    CONSOLE_STYLESHEET,
    PAGE_CSP,
    connect_payload,
    connection_profiles,
    missing_profile,
)
from nest.authz import (
    Action,
    AllowedProjects,
    DatabaseProviderApprovals,
    ExecutionAccess,
    Principal,
)
from nest.authz.admin import ProviderPolicy
from nest.config import (
    HOSTED_AUTH_URL,
    MAIN_AUTH_URL,
    MAIN_GRPC_ADDRESS,
    ConfigError,
    ConsoleConnectConfig,
    load_client_config,
    load_controller_config,
)
from nest.db import (
    PlatformStore,
    ProviderApprovalStore,
    SessionStore,
    SlurmAccountStore,
    hash_token,
)

API_CSP = "default-src 'none'; frame-ancestors 'none'"
EVIL = "https://evil.example"
ASSETS = files("nest.auth").joinpath("console_assets")


class _ConsoleBase(_Base):
    """An auth listener with Google sign-in through the fake provider."""

    provider_policy: ProviderPolicy | None = None
    """The Provider policy the listener reports to the admin API, as the Controller passes it."""

    console_env: ClassVar[dict[str, str]] = {}
    """`NEST_CONSOLE_*` settings: the connection profiles the Console offers."""

    def eligibility(self) -> ExecutionAccess | None:
        """The execution access check the listener asks for eligibility; none by default."""
        return None

    def email_service(self) -> Any:
        """The listener's email service (a `mail.EmailService`); email is off by default."""
        return None

    def prepare_listener_origin(self, base: str) -> None:
        """Adjusts origin-dependent settings before the listener's config is loaded."""

    def setUp(self):
        super().setUp()
        self.fake = FakeGoogle()
        self.addCleanup(self.fake.close)
        eligibility, email = self.eligibility(), self.email_service()

        def start(port: int):
            base = f"http://127.0.0.1:{port}"
            self.prepare_listener_origin(base)
            config = load_controller_config(
                {
                    "NEST_DATABASE_URL": self.url,
                    "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
                    "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
                    "NEST_GOOGLE_REDIRECT_URL": f"{base}/auth/google/callback",
                    "NEST_AUTH_HTTP_BIND": f"127.0.0.1:{port}",
                    **self.console_env,
                }
            ).google
            assert config is not None
            sign_in = GoogleSignIn(config, self.db, endpoints=self.fake.endpoints, timeout=5)
            return start_auth_service(
                config,
                self.db,
                sign_in=sign_in,
                provider_policy=self.provider_policy,
                eligibility=eligibility,
                email=email,
            )

        port, self.http = start_on_free_port(start)
        self.base = f"http://127.0.0.1:{port}"
        self.addCleanup(self.http.stop)
        self.sessions = SessionStore(self.db)

    def token(self, user_id, kind="browser", scope=None) -> str:
        """A browser (or CLI) access token for `user_id`."""
        session = self.identities.create_session(
            user_id,
            kind=kind,
            token_hash=hash_token(secrets.token_urlsafe()),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scope=scope,
        )
        access = secrets.token_urlsafe()
        self.sessions.issue_access_token(session.id, token_hash=hash_token(access), ttl_seconds=600)
        return access

    def request(self, method, path, *, cookie=None, headers=None, body=None, raw=None):
        sent = dict(headers or {})
        if cookie:
            sent["Cookie"] = f"{INSECURE_SESSION_COOKIE}={cookie}"
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            sent.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=sent)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.headers, response.read().decode()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.headers, exc.read().decode()

    def call(self, method, path, cookie, body=None, *, origin: str | None = "same"):
        """A JSON request as the Console sends it: same-origin, with the session cookie."""
        headers = {}
        if method == "POST" and origin is not None:
            headers["Origin"] = self.base if origin == "same" else origin
            headers["Sec-Fetch-Site"] = "same-origin" if origin == "same" else "cross-site"
        if method == "POST" and body is None:
            body = {}
        status, _, text = self.request(method, path, cookie=cookie, headers=headers, body=body)
        return status, json.loads(text or "{}")

    def listener_pages(self) -> dict[str, str]:
        """A path that serves each kind of the listener's own pages to a signed-in browser."""
        status, _, answer = self.request("POST", "/auth/cli/start", body={"client_name": "nest"})
        self.assertEqual(status, 200, answer)
        approve = json.loads(answer)["verification_uri_complete"]
        return {
            "message": "/auth/cli/approve?code=BCDF-GHJK",
            "code": "/auth/cli/approve",
            "approval": approve.removeprefix(self.base),
            "invitation": "/invitations/accept",
        }


class _Icons(html.parser.HTMLParser):
    """The icon links (`href`, `type`, `sizes`) and the images of a page."""

    def __init__(self, page: str):
        super().__init__()
        self.links: list[tuple[str | None, ...]] = []
        self.images: list[str | None] = []
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        found = dict(attrs)
        if tag == "link" and "icon" in (found.get("rel") or "").split():
            self.links.append((found.get("href"), found.get("type"), found.get("sizes")))
        elif tag == "img":
            self.images.append(found.get("src"))


class ListenerPortRetryTests(_ConsoleBase):
    """A listener setup retries a lost port without repeating one-time work."""

    def eligibility(self) -> ExecutionAccess | None:
        self.platforms = PlatformStore(self.db)
        self.nano = self.platforms.create_platform("nano", "Nano", **OPS)
        return ExecutionAccess(
            self.db,
            DatabaseProviderApprovals(self.db),
            provider_id="nano",
            platform_id=self.nano.id,
        )

    def setUp(self):
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            chosen: list[int] = []

            def chosen_port() -> int:
                if not chosen:
                    chosen.append(occupied.getsockname()[1])
                else:
                    chosen.append(free_port())
                return chosen[-1]

            with mock.patch("test_google_auth.free_port", side_effect=chosen_port):
                super().setUp()
            self.chosen_ports = chosen

    def test_setup_retries_without_repeating_eligibility(self):
        self.assertGreaterEqual(len(self.chosen_ports), 2)
        self.assertEqual(self.base, f"http://127.0.0.1:{self.chosen_ports[-1]}")
        self.assertEqual([p.slug for p in self.platforms.list_platforms()], ["nano"])


UUID_EXAMPLE = "0b8f1c9e-3f43-4c1a-9a57-5d1f0f7c2e11"


class ConsoleHTTPTests(_ConsoleBase):
    def test_console_page_and_assets(self):
        status, headers, page = self.request("GET", "/console")
        self.assertEqual(status, 200, page)
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(headers["Content-Security-Policy"], CONSOLE_CSP)
        self.assertEqual(headers["Referrer-Policy"], "same-origin")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Cross-Origin-Opener-Policy"], "same-origin")
        self.assertIsNone(headers["Access-Control-Allow-Origin"])
        # Two inline scripts (the theme, then SvelteKit's start), each allowed by its hash
        # and nothing else inline: no style element or attribute, which the CSP refuses.
        inline = re.findall(r"<script>(.*?)</script>", page, flags=re.DOTALL)
        self.assertEqual(len(inline), 2)
        self.assertEqual(len(re.findall(r"<script", page)), 2)
        for body in inline:
            digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
            self.assertIn(f"'sha256-{digest}'", CONSOLE_CSP)
        self.assertIn("script-src 'self' 'sha256-", CONSOLE_CSP)
        self.assertNotIn("unsafe-inline", CONSOLE_CSP)
        self.assertNotIn("unsafe-eval", CONSOLE_CSP)
        # The fixed style attributes in the app's templates, each allowed by its hash:
        # SvelteKit's visually hidden route announcer. The app's other styles use the CSSOM.
        script = "".join(
            f.read_text()
            for f in ASSETS.joinpath("app", "_app", "immutable").iterdir()
            if f.name.endswith(".js")
        )
        styles = sorted(set(re.findall(r'style="([^"]*)"', script)))
        self.assertEqual(len(styles), 1, styles)
        self.assertTrue(styles[0].startswith("position: absolute;"), styles)
        for style in styles:
            attr = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
            self.assertIn(f"'sha256-{attr}'", CONSOLE_CSP)
        self.assertIn("style-src-attr 'unsafe-hashes' 'sha256-", CONSOLE_CSP)
        self.assertNotIn("<style", page)
        self.assertNotIn("style=", page)
        self.assertEqual(self.request("GET", "/console/")[0], 200)
        # Every file the page names is served, with its type; the hashed ones are cached.
        named = re.findall(r'(?:href|src)="/console/(_app/[^"]+)"', page)
        self.assertTrue(any(n.endswith(".js") for n in named), named)
        self.assertTrue(any(n.endswith(".css") for n in named), named)
        for name in named:
            status, headers, _ = self.request("GET", f"/console/{name}")
            self.assertEqual(status, 200, name)
            self.assertEqual(headers["Cache-Control"], "public, max-age=31536000, immutable")
            self.assertEqual(headers["Content-Security-Policy"], CONSOLE_CSP)
        built = ASSETS.joinpath("app", "_app", "immutable", "assets")
        fonts = [f.name for f in built.iterdir() if f.name.endswith(".woff2")]
        self.assertTrue(fonts)
        raw = urllib.request.urlopen(f"{self.base}/console/_app/immutable/assets/{fonts[0]}")
        with raw:
            self.assertEqual(raw.headers["Content-Type"], "font/woff2")
            self.assertEqual(raw.read(), built.joinpath(fonts[0]).read_bytes())
        status, headers, _ = self.request("GET", "/console/_app/version.json")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        # The marks, byte for byte. The listener's pages link the Console's own
        # stylesheet; there is no second one.
        self.assertEqual(self.request("GET", "/console/console.css")[0], 404)
        for name, kind in (
            ("cerulean-mark.png", "image/png"),
            ("favicon.svg", "image/svg+xml"),
            ("favicon.ico", "image/x-icon"),
        ):
            with urllib.request.urlopen(f"{self.base}/console/{name}") as raw:
                self.assertEqual(raw.status, 200, name)
                self.assertEqual(raw.headers["Content-Type"], kind)
                self.assertEqual(raw.headers["Cache-Control"], "no-store")
                self.assertEqual(raw.read(), ASSETS.joinpath(name).read_bytes())
        for path in (
            "/console/index.html",
            "/console/legacy.html",
            "/console/app/index.html",
            "/console/_app",
            "/console/_app/immutable",
            "/console/_app/../web.py",
            "/console/_app/immutable/../../legacy.html",
            "/console/console.js",
            "/console/x/console.css",
            "/console/legacy/console.js",
        ):
            self.assertEqual(self.request("GET", path)[0], 404, path)
        status, headers, _ = self.request("POST", "/console", headers={"Origin": self.base})
        self.assertEqual((status, headers["Allow"]), (405, "GET"))

    def test_the_old_console_address_opens_the_console(self):
        # The previous Console lived here while stage 2 ported its pages; links to it land on
        # the Console, and nothing of the old page is served.
        host = self.base.removeprefix("http://")
        for path in ("/console/legacy", "/console/legacy/"):
            connection = http.client.HTTPConnection(host, timeout=10)
            self.addCleanup(connection.close)
            connection.request("GET", path)
            answer = connection.getresponse()
            self.assertEqual((answer.status, answer.getheader("Location")), (303, "/console"), path)
        for name in ("legacy.html", "console.js"):
            self.assertFalse(ASSETS.joinpath(name).is_file(), name)

    def test_a_page_address_without_its_hash_opens_the_page(self):
        # #372: /console/connect is the page at /console#/connect, not a 404.
        host = self.base.removeprefix("http://")
        for path, location in (
            ("/console/connect", "/console#/connect"),
            ("/console/connect/", "/console#/connect"),
            ("/console/projects/new", "/console#/projects/new"),
            (
                f"/console/projects/{UUID_EXAMPLE}/executions",
                f"/console#/projects/{UUID_EXAMPLE}/executions",
            ),
            ("/console/connect?x=1", "/console#/connect"),
        ):
            connection = http.client.HTTPConnection(host, timeout=10)
            self.addCleanup(connection.close)
            connection.request("GET", path)
            answer = connection.getresponse()
            self.assertEqual((answer.status, answer.getheader("Location")), (303, location), path)
        # Never a file, the built app's own directory, or another address.
        for path in (
            "/console/_app/x",
            "/console/main.py",
            "/console/connect%2F..%2Fapi",
            "/console//evil.example",
            "/console/a//b",
        ):
            self.assertEqual(self.request("GET", path)[0], 404, path)

    def test_api_routes_keep_their_strict_csp(self):
        for path in ("/api/projects", "/api/connect", "/auth/session"):
            status, headers, _ = self.request("GET", path)
            self.assertEqual(status, 401, path)
            self.assertEqual(headers["Content-Security-Policy"], API_CSP, path)
        # The listener's own pages may load the Console's stylesheet and mark, never a
        # same-origin script: the invitation page allows only its one hashed script.
        status, headers, page = self.request("GET", "/invitations/accept")
        self.assertEqual(status, 200)
        csp = headers["Content-Security-Policy"]
        self.assertTrue(csp.startswith(PAGE_CSP), csp)
        self.assertNotIn("script-src 'self'", csp)
        self.assertIn(f'href="{CONSOLE_STYLESHEET}"', page)
        self.assertNotIn("style=", page)

    def test_every_page_links_both_favicons(self):
        # The ICO names its size: with `any`, Chromium takes it instead of the SVG, which
        # alone has colours for a dark tab bar.
        links = [
            ("/console/favicon.svg", "image/svg+xml", None),
            ("/console/favicon.ico", None, "32x32"),
        ]
        cookie = self.token(self.user("someone"))
        for kind, path in {"Console": "/console", **self.listener_pages()}.items():
            with self.subTest(page=kind):
                _, headers, page = self.request("GET", path, cookie=cookie)
                self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
                icons = _Icons(page)
                self.assertEqual(icons.links, links)
                # The Console's script adds its mark: see the browser test.
                expected = [] if kind == "Console" else ["/console/favicon.svg"]
                self.assertEqual(icons.images, expected)

    def test_the_mark_is_a_plain_image(self):
        # The mark is a bitmap (Cerulean's disc, cropped round): nothing in it can run or load.
        mark = ASSETS.joinpath("cerulean-mark.png").read_bytes()
        self.assertTrue(mark.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_console_holds_no_secret_and_talks_only_to_its_listener(self):
        user = self.user("someone")
        cookie = self.token(user)
        _, _, page = self.request("GET", "/console", cookie=cookie)
        built = ASSETS.joinpath("app", "_app", "immutable")
        bundle = page + "".join(
            f.read_text() for f in built.iterdir() if f.name.endswith((".js", ".css"))
        )
        bundle += "".join(
            f.read_text()
            for f in built.joinpath("assets").iterdir()
            if f.name.endswith((".js", ".css"))
        )
        for secret in (cookie, CLIENT_SECRET, self.url):
            self.assertNotIn(secret, bundle)
        # No other origin: the only absolute URLs are XML namespaces, which fetch nothing.
        # Comments name the libraries' docs, and SvelteKit parses redirects against a
        # placeholder origin; nothing loads from either. Paraglide's runtime (#466) parses
        # URLs against `example.com`, has `fallback.com` as the origin outside a browser and
        # names its docs in an error; it fetches none of them.
        origins = {u for u in re.findall(r"https?://[\w.-]+", bundle)}
        self.assertLessEqual(
            origins,
            {
                "http://www.w3.org",
                "https://svelte.dev",
                "https://tailwindcss.com",
                "https://sveltekit-redirect.invalid",
                "http://example.com",
                "http://fallback.com",
                "https://paraglidejs.com",
            },
            origins,
        )
        self.assertNotIn("fetch('http", bundle)
        # It calls only the listener's own routes.
        self.assertLessEqual(
            set(re.findall(r"['\"`](/(?:api|auth)/[\w/.-]*)", bundle)),
            {
                "/auth/session",
                "/auth/session/refresh",
                "/api/usage",
                "/api/admin/usage",
                "/auth/session/logout",
                "/auth/google/login",
                "/api/connect",
                "/api/executions/lookup",
                "/api/projects",
                "/api/projects/",
                "/api/invitations",
                "/api/invitations/",
                "/api/invitations/preview",
                "/api/invitations/redeem",
                "/api/admin/email",
                "/api/admin/email/tests",
                "/api/admin/audit",
                "/api/admin/ci-access",
                "/api/admin/ci-access/",
                "/api/account/api-tokens",
                "/api/account/api-tokens/",
                "/api/account/locale",
                "/api/admin/api-tokens",
                "/api/admin/api-tokens/",
                "/api/admin/limits",
                "/api/admin/platforms",
                "/api/admin/platforms/",
                "/api/admin/projects",
                "/api/admin/projects/",
                "/api/admin/provider-approvals/approve",
                "/api/admin/provider-approvals/revoke",
                "/api/admin/settings",
                "/api/admin/settings/import",
                "/api/admin/settings/console",
                "/api/admin/users",
                "/api/admin/users/",
            },
        )
        # What the browser keeps: no secret.
        self.assertEqual(
            set(re.findall(r"['\"`](nest-[a-z-]+)['\"`]", bundle)),
            # Cookies: the appearance and the sidebar. Session storage: the page sign-in was
            # started from. The name of the lock that keeps tabs' refreshes apart, and of the
            # channel a sign-out is announced on to the other tabs (no payload but the event).
            # The language: a cookie with the one chosen, and in session storage the profile's
            # language this tab already switched to (#466).
            {
                "nest-theme",
                "nest-sidebar",
                "nest-sidebar-w",
                "nest-console-return",
                "nest-session-refresh",
                "nest-console-sign-out",
                "nest-locale",
                "nest-locale-adopted",
            },
        )
        # In localStorage, two things per User: the ID of the Project last opened, which Connect
        # offers first, and the command menu's Recent (addresses and names, never a token).
        self.assertEqual(set(re.findall(r"localStorage\.(\w+)\(", bundle)), {"getItem", "setItem"})
        self.assertEqual(
            set(re.findall(r"['\"`](nest\.[a-z.]+)['\"`]", bundle)),
            {"nest.console.project.", "nest.console.recent."},
        )
        # Its tabs' session refreshes take turns through one lock: two tabs refreshing at once
        # would replay the rotated secret and end the session.
        self.assertRegex(bundle, r"navigator\.locks\.request\(.nest-session-refresh.,")

    def test_privileged_ui_is_gated_on_the_admin_api(self):
        # The Console shows platform-admin features only where the server has the
        # G03 management API (`AuthHTTPServer.admin`), and even then asks it whether
        # the caller is a platform admin before showing one.
        server = self.http.server
        assert server is not None
        original = getattr(server, "admin", None)
        self.addCleanup(setattr, server, "admin", original)
        for path in ("/console",):
            vars(server)["admin"] = None
            _, _, page = self.request("GET", path)
            self.assertIn('data-privileged-api="unavailable"', page)
            vars(server)["admin"] = object()
            _, _, page = self.request("GET", path)
            self.assertIn('data-privileged-api="available"', page)

    def test_sign_in_returns_to_the_console(self):
        browser = Browser()
        status, headers, _ = browser.get(f"{self.base}{LOGIN_PATH}?next=console")
        self.assertEqual(status, 302)
        cookie = browser.cookies["nest_console_return"]
        self.assertEqual((cookie[0], cookie[1]), ("1", "/auth/google/callback"))
        self.assertEqual(cookie[2]["httponly"], "True")
        status, headers, _ = browser.get(headers["Location"])
        status, headers, body = browser.get(headers["Location"])
        self.assertEqual((status, headers["Location"]), (303, "/console"), body)
        self.assertNotIn("nest_console_return", browser.cookies)
        session = browser.cookies[INSECURE_SESSION_COOKIE]
        self.assertEqual((session[1], session[2]["httponly"]), ("/", "True"))
        self.assertEqual(session[2]["samesite"], "Lax")
        self.assertEqual(browser.cookies["nest_refresh"][1], "/auth/session")
        self.assertEqual(browser.cookies["nest_refresh"][2]["samesite"], "Strict")
        # A plain sign-in still ends on the "Signed in" page.
        plain = Browser()
        _, headers, _ = plain.get(self.base + LOGIN_PATH)
        _, headers, _ = plain.get(headers["Location"])
        status, _, body = plain.get(headers["Location"])
        self.assertEqual(status, 200)
        self.assertIn("Signed in", body)

    def test_redirect_url_cannot_be_a_console_route(self):
        for path in ("/console", "/console/console.css"):
            with self.assertRaises(ConfigError) as caught:
                load_controller_config(
                    {
                        "NEST_DATABASE_URL": self.url,
                        "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
                        "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
                        "NEST_GOOGLE_REDIRECT_URL": f"{self.base}{path}",
                    }
                )
            self.assertIn("Management Console route", str(caught.exception))

    def test_cross_site_and_non_json_changes_are_refused(self):
        pid, users = self.team()
        owner = self.token(users["owner"])
        newcomer = str(self.user("newcomer"))
        path = f"/api/projects/{pid}/members"
        body = {"user_id": newcomer, "role": "viewer"}
        self.assertEqual(
            self.call("POST", path, owner, body, origin=EVIL), (403, {"error": "cross_origin"})
        )
        self.assertEqual(
            self.call("POST", path, owner, body, origin=None), (403, {"error": "cross_origin"})
        )
        # A form or text/plain POST (which needs no CORS preflight) is refused.
        status, _, _ = self.request(
            "POST",
            path,
            cookie=owner,
            headers={"Origin": self.base, "Content-Type": "text/plain"},
            raw=json.dumps(body).encode(),
        )
        self.assertEqual(status, 415)
        # No CORS: a cross-origin page can neither read answers nor preflight.
        status, headers, _ = self.request("GET", path, cookie=owner, headers={"Origin": EVIL})
        self.assertEqual(status, 200)
        self.assertIsNone(headers["Access-Control-Allow-Origin"])
        self.assertIsNone(headers["Access-Control-Allow-Credentials"])
        status, headers, _ = self.request(
            "OPTIONS", path, headers={"Origin": EVIL, "Access-Control-Request-Method": "POST"}
        )
        self.assertNotIn(status, (200, 204))
        self.assertIsNone(headers["Access-Control-Allow-Origin"])
        self.assertEqual(
            self.count("SELECT count(*) FROM project_memberships WHERE user_id = %s", newcomer),
            0,
        )
        # Refreshing and signing out are same-origin only too.
        for route in ("/auth/session/refresh", "/auth/session/logout"):
            status, _, text = self.request("POST", route, cookie=owner, headers={"Origin": EVIL})
            self.assertEqual((status, json.loads(text)), (403, {"error": "cross_origin"}), route)
        self.assertEqual(self.call("GET", "/api/projects", owner)[0], 200)

    def count(self, sql: str, *args) -> int:
        row = self.conn.execute(sql, args).fetchone()
        assert row is not None
        return row[0]

    def test_role_matrix_on_the_console_routes(self):
        pid, users = self.team()
        token = {role: self.token(user) for role, user in users.items()}
        newcomer = str(self.user("newcomer"))
        members = f"/api/projects/{pid}/members"
        member_id, viewer_id = users["member"], users["viewer"]

        # A nonmember can neither read nor change the Project, and learns nothing.
        outsider = token["outsider"]
        for path in (f"/api/projects/{pid}", members, f"/api/projects/{pid}/invitations"):
            self.assertEqual(self.call("GET", path, outsider), (404, {"error": "not_found"}))
        self.assertEqual(
            self.call("POST", members, outsider, {"user_id": newcomer, "role": "viewer"}),
            (404, {"error": "not_found"}),
        )
        listed = self.call("GET", "/api/projects", outsider)[1]["projects"]
        self.assertEqual(listed, [])

        # Viewers and Members read, but change nothing.
        for role in ("viewer", "member"):
            status, project = self.call("GET", f"/api/projects/{pid}", token[role])
            self.assertEqual((status, project["role"]), (200, role))
            self.assertEqual(self.call("GET", members, token[role])[0], 200)
            denied = (403, {"error": "forbidden", "reason": "role"})
            self.assertEqual(
                self.call("POST", members, token[role], {"user_id": newcomer, "role": "viewer"}),
                denied,
            )
            other = viewer_id if role == "member" else member_id
            self.assertEqual(
                self.call("POST", f"{members}/{other}/role", token[role], {"role": "admin"}),
                denied,
            )
            self.assertEqual(self.call("POST", f"{members}/{other}/remove", token[role]), denied)
            self.assertEqual(
                self.call(
                    "POST",
                    f"/api/projects/{pid}/invitations",
                    token[role],
                    {"email": "x@example.org", "role": "viewer"},
                ),
                denied,
            )
            self.assertEqual(
                self.call("GET", f"/api/projects/{pid}/invite-links", token[role]), denied
            )

        # Admins manage non-Owner members, but cannot touch the Owner or grant `owner`.
        admin = token["admin"]
        owner_id = users["owner"]
        status, added = self.call("POST", members, admin, {"user_id": newcomer, "role": "viewer"})
        self.assertEqual((status, added["role"]), (201, "viewer"))
        self.assertEqual(
            self.call("POST", f"{members}/{newcomer}/role", admin, {"role": "member"})[0], 200
        )
        self.assertEqual(
            self.call("POST", f"{members}/{newcomer}/role", admin, {"role": "owner"}),
            (403, {"error": "forbidden", "reason": "owner_by_transfer_only"}),
        )
        self.assertEqual(
            self.call("POST", f"{members}/{owner_id}/role", admin, {"role": "viewer"}),
            (403, {"error": "forbidden", "reason": "owner_protected"}),
        )
        self.assertEqual(
            self.call("POST", f"{members}/{owner_id}/remove", admin),
            (403, {"error": "forbidden", "reason": "owner_protected"}),
        )
        # The Owner cannot leave without a transfer.
        self.assertEqual(
            self.call("POST", f"{members}/{owner_id}/remove", token["owner"]),
            (403, {"error": "forbidden", "reason": "owner_protected"}),
        )

        # Removal takes effect on the very next request of the removed member.
        self.assertEqual(self.call("POST", f"{members}/{member_id}/remove", admin)[0], 200)
        self.assertEqual(
            self.call("GET", f"/api/projects/{pid}", token["member"]), (404, {"error": "not_found"})
        )
        # A demotion does too: the former Admin, now a Viewer, can change nothing.
        self.assertEqual(
            self.call(
                "POST", f"{members}/{users['admin']}/role", token["owner"], {"role": "viewer"}
            )[0],
            200,
        )
        self.assertEqual(
            self.call("POST", f"{members}/{newcomer}/remove", admin),
            (403, {"error": "forbidden", "reason": "role"}),
        )

    def test_revoked_or_unknown_sessions_are_refused(self):
        pid, users = self.team()
        owner = self.token(users["owner"])
        self.assertEqual(self.call("GET", f"/api/projects/{pid}", owner)[0], 200)
        self.identities.revoke_user_sessions(users["owner"])
        for method, path in (("GET", f"/api/projects/{pid}"), ("GET", "/auth/session")):
            self.assertEqual(self.call(method, path, owner), (401, {"error": "unauthenticated"}))
        self.assertEqual(
            self.call("POST", f"/api/projects/{pid}/members", owner, {"user_id": "x"}),
            (401, {"error": "unauthenticated"}),
        )
        self.assertEqual(
            self.call("GET", "/api/projects", "not-a-session"), (401, {"error": "unauthenticated"})
        )
        # A CLI token in the cookie is not a browser session.
        cli = self.token(users["owner"], kind="cli", scope="projects:read")
        self.assertEqual(self.call("GET", "/api/projects", cli)[0], 401)


OPS: dict[str, Any] = {"operator": "console-tests", "reason": "Console admin tests"}

HOME = re.compile("^Welcome")
"""Home's title: its greeting (the sidebar already says which page this is)."""
WHO = Principal(uuid.uuid4(), "browser")
"""Any caller: the Provider authority decides per Project, not per User."""


class _BrowserBase(BrowserTestCase, _ConsoleBase):
    """The Console in Chromium. Skipped without Playwright unless required (CI)."""

    def setUp(self):
        self.require_playwright()
        super().setUp()
        self.context = self.shared_chromium().new_context()
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.page.set_default_timeout(10_000)
        self.problems: list[str] = []
        # Every refused answer Chromium logged: a refusal the Console expects (such as a
        # 403) is not a problem, but a 401 on a page load is (see the expired-token test).
        self.refused: list[str] = []

        def on_console(m):
            if m.type not in ("error", "warning"):
                return
            if m.text.startswith("Failed to load resource: the server responded"):
                self.refused.append(m.text)
            else:  # such as a CSP violation or a script error
                self.problems.append(m.text)

        self.page.on("console", on_console)
        self.page.on("pageerror", lambda e: self.problems.append(str(e)))
        self.posts: list[dict[str, str]] = []
        self.posted: list[str] = []
        self.page.on("request", self.record)
        # The Console asks with its own dialogs; a browser `confirm()` would be a regression.
        self.page.on("dialog", self.browser_dialog)

    def browser_dialog(self, dialog) -> None:
        self.problems.append(f"dialog: {dialog.message}")
        dialog.dismiss()

    def record(self, request):
        if request.method == "POST":
            self.posts.append(request.all_headers())
            self.posted.append(request.url.removeprefix(self.base))

    @property
    def nav(self):
        """The sidebar's navigation."""
        return self.page.get_by_role("navigation", name="Main")

    def go(self, route: str, heading: str):
        """Opens a page of the Console by its hash route and waits for its title."""
        self.page.goto(f"{self.base}/console#{route}")
        self.page.get_by_role("heading", name=heading, level=1).wait_for()

    def note(self, text: str):
        """Waits for the message the Console shows after a change."""
        live = self.page.locator('[aria-live="polite"] [data-sonner-toast]')
        live.get_by_text(text).first.wait_for()

    def pick(self, select, value: str):
        """Chooses the option with `value` in one of the Console's select menus."""
        select.click()
        self.page.locator(f'[role="option"][data-value="{value}"]').click()

    def picked(self, select) -> str | None:
        """The value chosen in a select menu, read from its open list."""
        select.click()
        chosen = self.page.locator('[role="option"][aria-selected="true"]')
        value = chosen.get_attribute("data-value") if chosen.count() else None
        self.page.keyboard.press("Escape")
        return value

    def dialog(self):
        dialog = self.page.get_by_role("alertdialog").or_(self.page.get_by_role("dialog"))
        dialog.wait_for()
        return dialog

    def confirm(self, action: str) -> str:
        """Confirms the Console's own dialog with its `action` button; returns its text."""
        dialog = self.dialog()
        text = dialog.inner_text()
        dialog.get_by_role("button", name=action, exact=True).click()
        dialog.wait_for(state="detached")
        return text

    def dismiss(self) -> str:
        """Cancels the Console's own dialog; returns its text."""
        dialog = self.dialog()
        text = dialog.inner_text()
        dialog.get_by_role("button", name="Cancel").click()
        dialog.wait_for(state="detached")
        return text

    def sign_in(self, account: Account | None = None):
        """Signs in from the Console's own button and lands on Home. Returns the User's ID."""
        if account is not None:
            self.fake.account = account
        self.page.goto(self.base + "/console")
        self.page.get_by_role("heading", name="Sign in to Nest").wait_for()
        self.page.get_by_role("link", name="Continue with Google").click()
        self.page.wait_for_url(self.base + "/console")
        self.page.get_by_role("heading", name=HOME, level=1).wait_for()
        email = (account or self.fake.account).email
        row = self.conn.execute(
            "SELECT user_id FROM user_identities WHERE email = %s", (email,)
        ).fetchone()
        assert row is not None
        return row[0]

    def sign_out(self):
        self.page.get_by_role("button", name=re.compile("^Account: ")).click()
        self.page.get_by_role("menuitem", name="Sign out").click()
        self.page.get_by_role("heading", name="Sign in to Nest").wait_for()

    def assert_clean(self):
        self.assertEqual(self.problems, [])
        for headers in self.posts:
            if headers.get("origin") is not None:
                self.assertEqual(headers["origin"], self.base)
                self.assertEqual(headers.get("sec-fetch-site", "same-origin"), "same-origin")
        # The creator-is-Owner route that G03 restricts is never used: platform admins
        # create Projects through the admin API, with an explicit Owner.
        self.assertNotIn("/api/projects", self.posted)

    def role(self, pid, user_id) -> str | None:
        row = self.conn.execute(
            "SELECT role FROM project_memberships WHERE project_id = %s AND user_id = %s",
            (pid, user_id),
        ).fetchone()
        return row[0] if row else None

    def invite(self, pid, owner, email: str) -> None:
        """An email invitation to `email`, as the Project's Owner sends it."""
        status, answer = self.call(
            "POST",
            f"/api/projects/{pid}/invitations",
            self.token(owner),
            {"email": email, "role": "member", "send_email": False},
        )
        self.assertEqual(status, 201, answer)


class ShellBrowserTests(_BrowserBase):
    """The Console's shell: navigation, roles, appearance, sign-in and sign-out."""

    def test_sidebar_opens_the_project_in_view(self):
        me = self.sign_in()
        pid, users = self.team()
        self.service.add_member(browser(users["owner"]), pid, me, "admin")
        owned_project(self.service, users["owner"], "Shared")
        self.page.reload()
        self.nav.get_by_role("link", name="Home").wait_for()
        self.assertEqual(
            self.nav.get_by_role("link", name="Home").get_attribute("aria-current"), "page"
        )
        # The caller sees only their own Project (not the other "Shared"), by its plain name.
        self.nav.get_by_role("link", name="shared", exact=True).click()
        # SvelteKit's hash links carry the base's slash; the old form loads the same page.
        self.page.wait_for_url(f"{self.base}/console/#/projects/{pid}")
        self.page.get_by_role("heading", name="Members", level=1).wait_for()
        pages = self.nav.get_by_role("group", name="Project pages")
        self.assertEqual(
            pages.get_by_role("link").all_inner_texts(),
            [
                "Members",
                "Executions",
                "Usage limits",
                "GPU usage",
                "Invitations",
                "Activity",
                "CI access",
            ],
        )
        self.assertEqual(
            pages.get_by_role("link", name="Members").get_attribute("aria-current"), "page"
        )
        trail = self.page.get_by_role("navigation", name="Breadcrumbs")
        self.assertEqual(trail.get_by_role("link").all_inner_texts(), ["shared"])
        # The tab names the page, which the route announcer reads after each navigation.
        self.assertEqual(self.page.title(), "Members · shared · Nest")
        self.go(f"/projects/{pid}/activity", "Activity")
        # A Project the caller can't see, and an address that is no Project at all.
        self.go(f"/projects/{uuid.uuid4()}", "Project not available")
        self.go("/projects/not-a-uuid", "Page not found")
        self.assert_clean()

    def test_members_see_only_the_pages_their_role_allows(self):
        me = self.sign_in()
        pid, users = self.team()
        self.service.add_member(browser(users["owner"]), pid, me, "viewer")
        self.go(f"/projects/{pid}", "Members")
        pages = self.nav.get_by_role("group", name="Project pages")
        # Viewers see every run's metadata (#338), so Executions is offered too, and the
        # Project's GPU usage (its total and their own, #456).
        self.assertEqual(
            pages.get_by_role("link").all_inner_texts(),
            ["Members", "Executions", "Usage limits", "GPU usage"],
        )
        # Not a platform administrator: no Platform section.
        self.assertEqual(self.nav.get_by_text("Platform", exact=True).count(), 0)
        # Opened by address, the pages the sidebar hides say so.
        self.go(f"/projects/{pid}/invitations", "Invitations")
        self.page.get_by_text("Only the Project’s Owner and Admins can see this.").wait_for()
        self.assertEqual(self.page.get_by_role("button", name="Invite", exact=True).count(), 0)
        self.go("/admin/users", "Administration not available")
        self.assert_clean()

    def test_theme_and_sidebar_are_remembered(self):
        self.sign_in()
        root = self.page.locator("html")
        self.page.get_by_role("button", name=re.compile("^Account: ")).click()
        self.page.get_by_role("menuitemradio", name="Dark").click()
        self.assertIn("dark", root.get_attribute("class") or "")
        self.page.reload()
        self.page.get_by_role("heading", name=HOME, level=1).wait_for()
        self.assertEqual(root.get_attribute("data-theme"), "dark")
        self.assertIn("dark", root.get_attribute("class") or "")
        # `[` hides the sidebar, and focus lands on the button that shows it again.
        self.page.keyboard.press("[")
        self.page.get_by_role("button", name="Show sidebar").first.wait_for()
        self.assertEqual(self.nav.count(), 0)
        self.page.reload()
        self.page.get_by_role("heading", name=HOME, level=1).wait_for()
        self.assertEqual(self.nav.count(), 0)
        self.page.get_by_role("button", name="Show sidebar").first.click()
        self.nav.wait_for()
        self.assert_clean()

    def test_sign_in_returns_to_the_page_asked_for(self):
        # Any page: one of another User's Projects reads as not available.
        pid = uuid.uuid4()
        self.page.goto(f"{self.base}/console#/projects/{pid}/activity")
        self.page.get_by_role("link", name="Continue with Google").click()
        self.page.wait_for_url(re.compile(rf"/console/?#/projects/{pid}/activity$"))
        self.page.get_by_role("heading", name="Project not available", level=1).wait_for()
        # Only once: a later visit to /console is Home.
        self.page.goto(f"{self.base}/console")
        self.page.get_by_role("heading", name=HOME, level=1).wait_for()
        # The old Console's address lands on the Console.
        self.page.goto(f"{self.base}/console/legacy#/overview")
        self.page.get_by_role("heading", name=HOME, level=1).wait_for()
        self.assert_clean()

    def test_a_failing_refresh_is_not_a_sign_out(self):
        self.sign_in()
        # The access token is refused and the refresh can't be answered: Nest is down, and
        # the session may well still be valid, so the Console offers to try again.
        self.page.route("**/auth/session", lambda r: r.fulfill(status=401, body="{}"))
        self.page.route("**/auth/session/refresh", lambda r: r.fulfill(status=503, body="{}"))
        self.page.reload()
        self.page.get_by_role("heading", name="Nest is unavailable").wait_for()
        self.page.unroute("**/auth/session")
        self.page.unroute("**/auth/session/refresh")
        self.page.get_by_role("button", name="Try again").click()
        self.page.get_by_role("heading", name=HOME, level=1).wait_for()

    def test_a_failed_sign_out_says_so(self):
        self.sign_in()
        self.page.route("**/auth/session/logout", lambda r: r.fulfill(status=503, body="{}"))
        self.page.get_by_role("button", name=re.compile("^Account: ")).click()
        self.page.get_by_role("menuitem", name="Sign out").click()
        self.page.get_by_role("heading", name="Couldn’t sign out").wait_for()
        self.page.unroute("**/auth/session/logout")
        self.page.get_by_role("button", name="Try again").click()
        self.page.get_by_text("You have signed out.").wait_for()
        self.assertEqual(self.request("GET", "/auth/session")[0], 401)

    def browser_session(self) -> int:
        """`GET /auth/session` from the page, with the browser's own cookies."""
        return self.page.evaluate(
            "fetch('/auth/session', {credentials: 'same-origin', cache: 'no-store'})"
            ".then(r => r.status)"
        )

    def test_signing_out_returns_to_sign_in(self):
        self.sign_in()
        self.sign_out()
        self.page.get_by_text("You have signed out.").wait_for()
        self.assertEqual(self.posted.count("/auth/session/logout"), 1)
        self.assertEqual(self.browser_session(), 401)
        self.assertEqual(self.request("GET", "/auth/session")[0], 401)
        self.assert_clean()

    def test_signed_out_page_never_shows_a_stale_shell(self):
        me = self.sign_in()
        # A shell read that answers as if still signed in, as one started before the sign-out
        # and answered after it would: the page still drops to the signed-out view.
        stale = {
            "**/auth/session": {"user_id": str(me), "display_name": "Ada", "email": None},
            "**/api/projects": {"projects": []},
            "**/api/invitations": {"invitations": []},
        }

        def answer(body):
            return lambda r: (
                r.fulfill(status=200, body=json.dumps(body), content_type="application/json")
                if r.request.method == "GET"
                else r.continue_()
            )

        for path, body in stale.items():
            self.page.route(path, answer(body))
        self.page.get_by_role("button", name=re.compile("^Account: ")).click()
        self.page.get_by_role("menuitem", name="Sign out").click()
        self.page.get_by_text("You have signed out.").wait_for()
        self.assertEqual(self.page.get_by_text("Welcome", exact=False).count(), 0)
        self.assertEqual(self.page.get_by_role("button", name=re.compile("^Account: ")).count(), 0)
        # A refocus check answered by the same stale "still signed in" doesn't bring it back.
        self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.page.wait_for_timeout(300)
        self.page.get_by_text("You have signed out.").wait_for()
        self.assertEqual(self.page.get_by_text("Welcome", exact=False).count(), 0)
        for path in stale:
            self.page.unroute(path)
        self.assertEqual(self.browser_session(), 401)

    def test_signing_out_from_the_drawer_and_the_command_menu(self):
        # A narrow window opens the sidebar as a drawer: its account menu signs out on the
        # first choice, and the page drops to the sign-in view without a reload.
        self.sign_in()
        # Another Console tab of this browser, open on Home.
        other = self.context.new_page()
        other.goto(self.base + "/console")
        other.get_by_role("heading", name=HOME, level=1).wait_for()
        self.page.bring_to_front()
        self.page.set_viewport_size({"width": 400, "height": 740})
        self.page.get_by_role("button", name="Show sidebar").click()
        self.page.get_by_role("button", name=re.compile("^Account: ")).click()
        self.page.get_by_role("menuitem", name="Sign out").click()
        self.page.get_by_text("You have signed out.").wait_for()
        self.assertEqual(self.posted.count("/auth/session/logout"), 1)
        self.assertEqual(self.browser_session(), 401)
        self.assertEqual(self.page.get_by_text("Welcome").count(), 0)
        # The other tab drops to the sign-in view too, without a reload.
        other.get_by_role("heading", name="Sign in to Nest").wait_for()
        other.get_by_text("You have signed out.").wait_for()
        self.assertEqual(other.get_by_text("Welcome").count(), 0)
        other.close()
        # The command menu's Sign out does the same.
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.sign_in()
        self.page.keyboard.press("ControlOrMeta+k")
        self.page.get_by_role("combobox").fill("sign out")
        self.page.keyboard.press("Enter")
        self.page.get_by_text("You have signed out.").wait_for()
        self.assertEqual(self.posted.count("/auth/session/logout"), 2)
        self.assertEqual(self.browser_session(), 401)
        self.assert_clean()

    def test_a_sign_out_announced_during_a_check_reads_the_session_again(self):
        # Another tab's refocus check is in flight when this tab signs out; its answer, given
        # before the sign-out landed, says "signed in". The broadcast must not settle for it.
        me = self.sign_in()
        other = self.context.new_page()
        other.goto(self.base + "/console")
        other.get_by_role("heading", name=HOME, level=1).wait_for()
        other.wait_for_load_state("networkidle")
        held = []

        def hold_first(route):
            if route.request.method == "GET" and not held:
                held.append(route)
            else:
                route.continue_()

        other.route("**/auth/session", hold_first)
        other.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        for _ in range(100):
            if held:
                break
            other.wait_for_timeout(50)
        self.assertEqual(len(held), 1)
        self.page.bring_to_front()
        self.sign_out()
        self.page.get_by_text("You have signed out.").wait_for()
        held[0].fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"user_id": str(me), "display_name": "Ada", "email": None}),
        )
        other.get_by_role("heading", name="Sign in to Nest").wait_for()
        other.get_by_text("You have signed out.").wait_for()
        other.unroute("**/auth/session")
        other.close()
        self.assert_clean()

    def test_a_shell_read_from_before_a_change_of_user_is_never_shown(self):
        # The sidebar's data is read again behind each navigation (#285). A read sent for one
        # user and answered after the browser signed in as another must not bring back the
        # first user's Projects.
        first = self.sign_in()
        owner = self.user("pi")
        p = owned_project(self.service, owner, "First users lab")
        self.service.add_member(browser(owner), p.id, first, "member")
        self.page.reload()
        self.nav.get_by_role("link", name="First users lab").wait_for()
        self.page.wait_for_load_state("networkidle")
        held = []

        def hold_first(route):
            if route.request.method == "GET" and not held:
                held.append(route)
            else:
                route.continue_()

        self.page.route("**/api/projects", hold_first)
        self.nav.get_by_role("link", name="Invitations").click()
        self.page.get_by_role("heading", name="Invitations", level=1).wait_for()
        for _ in range(100):
            if held:
                break
            self.page.wait_for_timeout(50)
        self.assertEqual(len(held), 1)
        # Another tab of this browser signs in as someone else meanwhile.
        other = self.context.new_page()
        self.fake.account = Account(
            sub="108000000000000000778", email="second@example.org", name="Second Person"
        )
        other.goto(self.base + LOGIN_PATH + "?next=console")
        other.get_by_role("heading", name=HOME, level=1).wait_for()
        other.close()
        # This tab notices on refocus and reads the shell as the second user.
        self.page.bring_to_front()
        self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.page.get_by_role("button", name="Account: Second Person").wait_for()
        # The first user's read answers only now.
        held[0].fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {"projects": [{"id": str(p.id), "name": "First users lab", "role": "member"}]}
            ),
        )
        self.page.wait_for_timeout(500)
        self.assertEqual(self.nav.get_by_role("link", name="First users lab").count(), 0)
        self.page.unroute("**/api/projects")
        self.assert_clean()

    def test_a_navigation_after_a_change_of_user_reads_the_shell_afresh(self):
        # A sidebar read for the first user is still in flight when this tab learns of a second
        # user (#285). That read is cancelled and dropped; the next navigation must read the
        # shell again for the second user rather than wait on the dropped one.
        first = self.sign_in()
        owner = self.user("pi")
        p = owned_project(self.service, owner, "First users lab")
        self.service.add_member(browser(owner), p.id, first, "member")
        self.page.reload()
        self.nav.get_by_role("link", name="First users lab").wait_for()
        self.page.wait_for_load_state("networkidle")
        held = []

        def hold_first(route):
            if route.request.method == "GET" and not held:
                held.append(route)
            else:
                route.continue_()

        self.page.route("**/api/projects", hold_first)
        self.nav.get_by_role("link", name="Invitations").click()
        self.page.get_by_role("heading", name="Invitations", level=1).wait_for()
        for _ in range(100):
            if held:
                break
            self.page.wait_for_timeout(50)
        self.assertEqual(len(held), 1)
        other = self.context.new_page()
        second = Account(sub="108000000000000000779", email="third@example.org", name="Third One")
        self.fake.account = second
        other.goto(self.base + LOGIN_PATH + "?next=console")
        other.get_by_role("heading", name=HOME, level=1).wait_for()
        other.close()
        self.page.bring_to_front()
        self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.page.get_by_role("button", name="Account: Third One").wait_for()
        # The second user joins a Project; the next navigation's sidebar read must show it.
        row = self.conn.execute(
            "SELECT user_id FROM user_identities WHERE email = %s", (second.email,)
        ).fetchone()
        assert row is not None
        q = owned_project(self.service, owner, "Third users lab")
        self.service.add_member(browser(owner), q.id, row[0], "member")
        self.nav.get_by_role("link", name="Home").click()
        self.page.get_by_role("heading", name=HOME, level=1).wait_for()
        self.nav.get_by_role("link", name="Third users lab").wait_for(timeout=5000)
        # The first user's read, answered only now (if the browser still waits for it).
        with contextlib.suppress(PlaywrightError):  # Already cancelled by the Console.
            held[0].fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {"projects": [{"id": str(p.id), "name": "First users lab", "role": "member"}]}
                ),
            )
        self.page.wait_for_timeout(500)
        self.assertEqual(self.nav.get_by_role("link", name="First users lab").count(), 0)
        self.nav.get_by_role("link", name="Third users lab").wait_for()
        self.page.unroute("**/api/projects")
        self.assert_clean()

    def test_command_menu_and_list_keys(self):
        me = self.sign_in()
        owner = self.user("pi")
        for name in ("alpha", "beta"):
            p = owned_project(self.service, owner, name)
            self.service.add_member(browser(owner), p.id, me, "member")
        self.page.reload()
        self.page.get_by_role("heading", name=HOME, level=1).wait_for()
        # Cmd+K (Ctrl+K here) opens the command menu from anywhere; Enter opens the match.
        self.page.keyboard.press("ControlOrMeta+k")
        menu = self.page.get_by_role("dialog")
        menu.get_by_role("heading", name="Command palette").wait_for()
        menu.get_by_role("combobox").fill("invitations")
        self.page.keyboard.press("Enter")
        self.page.get_by_role("heading", name="Invitations", level=1).wait_for()
        # The sidebar's Search row opens it too; a Project opens by name.
        self.nav.get_by_role("button", name=re.compile("^Search")).click()
        menu.get_by_role("combobox").fill("beta")
        self.page.keyboard.press("Enter")
        self.page.get_by_role("heading", name="Members", level=1).wait_for()
        self.assertIn("/projects/", self.page.url)
        # j and k move through a list's rows; Enter opens the row.
        self.go("/projects", "Projects")
        table = self.page.get_by_role("table", name="Projects you’re a member of")
        self.page.keyboard.press("j")
        self.page.keyboard.press("j")
        self.assertEqual(table.locator("[data-cursor]").inner_text().split("\n")[0], "beta")
        self.page.keyboard.press("k")
        self.page.keyboard.press("Enter")
        self.page.get_by_role("heading", name="Members", level=1).wait_for()
        self.assertEqual(
            self.page.get_by_role("navigation", name="Breadcrumbs").inner_text().splitlines()[0],
            "alpha",
        )
        self.assert_clean()


class _EligibilityBrowserBase(_BrowserBase):
    """The Console of a Controller that serves the Platform `nano` with database
    Provider approvals, so `/api/connect` reports eligibility as the SDK gets it."""

    console_env: ClassVar[dict[str, str]] = {
        "NEST_CONSOLE_CONTROLLER_ADDRESS": "nest-controller.example.ts.net:50051",
        "NEST_CONSOLE_CONTROLLER_TLS": "false",
    }

    def eligibility(self) -> ExecutionAccess | None:
        self.platforms = PlatformStore(self.db)
        self.nano = self.platforms.create_platform("nano", "Nano", **OPS)
        self.platforms.add_login_node(self.nano.id, "login.nano", transport_modes=["A"], **OPS)
        self.approvals = ProviderApprovalStore(self.db)
        self.accounts = SlurmAccountStore(self.db)
        self.accounts.register_account(self.nano.id, "lab-acct", **OPS)
        return ExecutionAccess(
            self.db,
            DatabaseProviderApprovals(self.db),
            provider_id="nano",
            platform_id=self.nano.id,
        )

    def make_ready(self, pid):
        """Everything a Project needs to run on `nano`, granted by the operator."""
        self.approvals.approve("nano", pid, **OPS)
        self.platforms.grant_project(self.nano.id, pid, **OPS)
        self.accounts.link_project(pid, self.nano.id, "lab-acct", modes=["A"], default=True, **OPS)


class ConsoleBrowserTests(_BrowserBase):
    def assert_shows_the_mark(self, image):
        """`image` is Nest's SVG mark, loaded and visible."""
        image.wait_for()
        self.page.wait_for_function("i => i.complete", arg=image.element_handle())
        self.assertGreater(image.evaluate("i => i.naturalWidth"), 0)
        answer = self.context.request.get(image.evaluate("i => i.currentSrc"))
        self.assertEqual(answer.headers["content-type"], "image/svg+xml")
        self.assertEqual(answer.body(), ASSETS.joinpath("favicon.svg").read_bytes())

    def test_every_page_shows_the_mark(self):
        self.page.goto(self.base + "/console")
        self.page.get_by_role("heading", name="Sign in to Nest").wait_for()
        with self.subTest(page="Console sign-in"):
            self.assert_shows_the_mark(self.page.locator("main img"))
        self.sign_in()
        with self.subTest(page="Console sidebar"):
            self.assert_shows_the_mark(self.page.locator("aside img"))
        for kind, path in self.listener_pages().items():
            with self.subTest(page=kind):
                self.page.goto(self.base + path)
                self.assert_shows_the_mark(self.page.locator(".page-brand img"))
        self.assertEqual(self.problems, [])

    def test_home_shows_only_the_steps_that_apply(self):
        me = self.sign_in()
        steps = self.page.locator(
            "section", has=self.page.get_by_role("heading", name="Next steps")
        )
        steps.get_by_text("You aren’t in any Project yet").wait_for()
        # No advice to send a user ID, and no Platform for an ordinary user.
        self.assertEqual(steps.get_by_text("User ID").count(), 0)
        self.assertEqual(steps.get_by_text("Platform administration").count(), 0)
        self.assertEqual(self.nav.get_by_role("link", name="All projects").count(), 0)
        self.assertEqual(steps.get_by_text("Connect your computer").count(), 0)
        pid, users = self.team()
        self.service.add_member(browser(users["owner"]), pid, me, "member")
        other = owned_project(self.service, users["owner"], "next")
        self.invite(other.id, users["owner"], "researcher@example.org")
        self.page.reload()
        steps.get_by_text("1 pending invitation").wait_for()
        steps.get_by_text("Connect your computer").wait_for()
        self.assertEqual(steps.get_by_text("You aren’t in any Project yet").count(), 0)
        yours = self.page.get_by_role("table", name="Your projects")
        yours.get_by_role("link", name="shared").wait_for()
        # The sidebar counts it.
        self.assertTrue(
            self.nav.get_by_role("link", name="Invitations")
            .inner_text()
            .startswith("Invitations\n1")
        )
        steps.get_by_role("link", name="Review invitations").click()
        self.page.get_by_role("heading", name="Invitations", level=1).wait_for()
        self.assert_clean()

    def test_owner_manages_members_and_invitations(self):
        me = self.sign_in()
        pid, users = self.team()
        self.service.add_member(browser(users["owner"]), pid, me, "admin")
        self.page.reload()
        self.nav.get_by_role("link", name="shared", exact=True).click()
        self.page.get_by_role("heading", name="Members", level=1).wait_for()
        self.page.locator("[data-slot=page-header]").get_by_text("5\xa0members").wait_for()
        # Members are shown by name, never by ID.
        main = self.page.locator("#main")
        main.get_by_text("Test Researcher").wait_for()
        self.assertNotIn(str(users["member"]), main.inner_text())

        # Add someone who has signed in, by their email: no user ID is asked for.
        newcomer = self.identities.create_user(
            display_name="newcomer", email="newcomer@example.org"
        ).id
        self.assertEqual(self.page.get_by_label("User ID").count(), 0)
        email = self.page.get_by_label("Email", exact=True)
        self.assertEqual(email.get_attribute("placeholder"), "ada@example.org")
        email.fill("Newcomer@Example.org")
        self.pick(self.page.get_by_label("Role", exact=True), "member")
        self.page.get_by_role("button", name="Add member").click()
        self.note("Newcomer@Example.org added.")
        self.page.locator("[data-slot=page-header]").get_by_text("6\xa0members").wait_for()
        self.assertEqual(self.role(pid, newcomer), "member")
        # Adding them again reports the server's refusal and keeps the address.
        email.fill("newcomer@example.org")
        self.page.get_by_role("button", name="Add member").click()
        self.page.get_by_role("alert").get_by_text("already a member").wait_for()
        self.assertEqual(email.input_value(), "newcomer@example.org")
        # Someone who has never signed in: the Console offers an invitation instead.
        email.fill("stranger@example.org")
        self.page.get_by_role("button", name="Add member").click()
        self.page.get_by_text("Nobody with that email has signed in to Nest yet.").wait_for()
        self.page.get_by_role("button", name="Send an invitation instead").click()
        link = self.page.get_by_label("Invitation link", exact=True).input_value()
        self.assertTrue(link.startswith(self.base + "/invitations/accept#token="), link)
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM project_email_invitations "
                "WHERE invited_email_normalized = 'stranger@example.org'"
            ).fetchone(),
            ("pending",),
        )

        # Change their role in a dialog, then remove them after confirming.
        self.page.get_by_role("button", name="Change role of newcomer").click()
        dialog = self.dialog()
        self.pick(dialog.get_by_label("Role", exact=True), "viewer")
        dialog.get_by_role("button", name="Change role").click()
        self.note("newcomer is now Viewer.")
        self.assertEqual(self.role(pid, newcomer), "viewer")
        # The Owner's row has no controls, for an Admin.
        owner_row = main.get_by_role("row").filter(has=self.page.get_by_text("owner", exact=True))
        self.assertEqual(owner_row.get_by_role("button").count(), 0)
        # Cancelling the confirmation changes nothing.
        self.page.get_by_role("button", name="Remove newcomer").click()
        self.dismiss()
        self.assertEqual(self.role(pid, newcomer), "viewer")
        self.page.get_by_role("button", name="Remove newcomer").click()
        self.assertIn("lose access to shared", self.confirm("Remove member"))
        self.note("Member removed.")
        self.assertIsNone(self.role(pid, newcomer))

        # Invite by email: the link is shown once; renew it, then revoke it.
        self.nav.get_by_role("group", name="Project pages").get_by_role(
            "link", name="Invitations"
        ).click()
        self.page.get_by_role("heading", name="Email invitations").wait_for()
        self.page.get_by_label("Emails", exact=True).fill("guest@example.org")
        self.page.get_by_label("Email the invitations").uncheck()
        self.page.get_by_role("button", name="Invite", exact=True).click()
        self.note("Invitation created.")
        first = self.page.get_by_label("Invitation link", exact=True).input_value()
        self.assertTrue(first.startswith(self.base + "/invitations/accept#token="), first)
        self.page.get_by_role("button", name="Resend invitation to guest@example.org").click()
        self.note("Invitation renewed.")
        renewed = self.page.get_by_label("New invitation link", exact=True).input_value()
        self.assertNotEqual(renewed, first)
        self.page.get_by_role("button", name="Revoke invitation to guest@example.org").click()
        self.confirm("Revoke invitation")
        self.note("Invitation revoked.")
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM project_email_invitations "
                "WHERE invited_email_normalized = 'guest@example.org'"
            ).fetchone(),
            ("revoked",),
        )

        # Two Invite Links: the older revoked, the newer joined by another user.
        self.page.get_by_role("button", name="Create Invite Link").click()
        self.note("Invite Link created.")
        links = self.page.get_by_role("table", name="Invite Links")
        links.get_by_role("button", name=re.compile("^Revoke Invite Link")).wait_for()
        self.page.get_by_role("button", name="Create Invite Link").click()
        links.get_by_role("button", name=re.compile("^Revoke Invite Link")).nth(1).wait_for()
        invite_link = self.page.get_by_label("Invite Link", exact=True).input_value()
        # Newest first: the older link is the last row.
        links.get_by_role("button", name=re.compile("^Revoke Invite Link")).last.click()
        self.confirm("Revoke link")
        self.note("Invite Link revoked.")
        self.assertEqual(
            self.conn.execute(
                "SELECT array_agg(revoked_at IS NOT NULL ORDER BY created_at) "
                "FROM project_invite_links"
            ).fetchone(),
            ([True, False],),
        )
        self.nav.get_by_role("group", name="Project pages").get_by_role(
            "link", name="Activity"
        ).click()
        self.page.get_by_role("heading", name="Activity", level=1).wait_for()
        self.page.get_by_role("table", name="Recent membership changes").get_by_text(
            "Member removed"
        ).first.wait_for()
        self.assert_clean()

        self.sign_out()
        joiner = self.sign_in(Account(sub="108000000000000000777", email="joiner@example.org"))
        self.nav.get_by_role("link", name="Invitations").click()
        self.page.get_by_label("Invitation link").fill(invite_link)
        self.page.get_by_role("button", name="Review invitation").click()
        self.page.get_by_text("as Viewer?").wait_for()
        self.page.get_by_role("button", name="Accept").click()
        self.note("You joined shared.")
        self.assertEqual(self.role(pid, str(joiner)), "viewer")
        self.nav.get_by_role("link", name="shared", exact=True).wait_for()
        self.assert_clean()

    def test_owner_invites_several_people_at_once(self):
        me = self.sign_in()
        pid, users = self.team()
        self.service.add_member(browser(users["owner"]), pid, me, "admin")
        self.invite(pid, users["owner"], "pending@example.org")
        self.go(f"/projects/{pid}/invitations", "Invitations")
        field = self.page.get_by_label("Emails", exact=True)
        # Pasted addresses, repeats counted once; one role and one request for all.
        field.fill(
            "ann@example.org Bo@Example.org, not-an-address\npending@example.org bo@example.org"
        )
        self.page.get_by_label("Email the invitations").uncheck()
        self.page.get_by_role("button", name="Invite 4 people", exact=True).click()
        self.note("2 invitations created. 2 not invited: see below.")
        results = self.page.get_by_role("table", name="Invitation results")
        for address, outcome in (
            ("ann@example.org", "Invited"),
            ("bo@example.org", "Invited"),
            ("not-an-address", "Not a valid email address"),
            ("pending@example.org", "Already has a pending invitation"),
        ):
            results.get_by_role("row").filter(has_text=address).get_by_text(outcome).wait_for()
        for address in ("ann@example.org", "bo@example.org"):
            results.get_by_role("button", name=f"Copy invitation link for {address}").wait_for()
        self.assertEqual(results.get_by_role("button").count(), 2)
        # Only what is worth fixing stays in the field.
        self.assertEqual(field.input_value(), "not-an-address")
        self.assertEqual(
            [
                row[0]
                for row in self.conn.execute(
                    "SELECT invited_email_normalized FROM project_email_invitations "
                    "WHERE project_id = %s AND status = 'pending' "
                    "ORDER BY invited_email_normalized",
                    (pid,),
                )
            ],
            ["ann@example.org", "bo@example.org", "pending@example.org"],
        )
        self.assertIn(f"/api/projects/{pid}/invitations/batch", self.posted)
        self.assert_clean()

    def test_own_invitations_are_accepted_and_declined(self):
        self.sign_in()
        owner = self.user("pi")
        alpha = owned_project(self.service, owner, "alpha")
        beta = owned_project(self.service, owner, "beta")
        for p in (alpha, beta):
            self.invite(p.id, owner, "researcher@example.org")
        self.nav.get_by_role("link", name="Invitations").click()
        pending = self.page.get_by_role("table", name="Your pending invitations")
        pending.get_by_text("alpha").wait_for()
        self.page.get_by_role("button", name="Accept invitation to alpha").click()
        self.note("You joined alpha.")
        self.nav.get_by_role("link", name="alpha", exact=True).wait_for()
        self.page.get_by_role("button", name="Decline invitation to beta").click()
        self.assertIn("won’t join beta", self.confirm("Decline"))
        self.note("Invitation declined.")
        self.page.get_by_text("No pending invitations for your verified email address").wait_for()
        self.assertEqual(self.nav.get_by_role("link", name="beta", exact=True).count(), 0)
        self.assert_clean()

    def test_viewer_sees_no_management_and_cannot_bypass_it(self):
        me = self.sign_in()
        pid, users = self.team()
        self.service.add_member(browser(users["owner"]), pid, me, "viewer")
        self.go(f"/projects/{pid}", "Members")
        self.page.get_by_text("Only the Project’s Owner and Admins can manage").wait_for()
        for name in ("Add member", "Invite", "Create Invite Link", "Change role", "Remove"):
            self.assertEqual(self.page.get_by_role("button", name=name, exact=True).count(), 0)
        self.assertEqual(self.page.get_by_label("Email", exact=True).count(), 0)
        # A direct link to a manager's page says it isn't theirs.
        self.go(f"/projects/{pid}/invitations", "Invitations")
        self.page.get_by_text("Only the Project’s Owner and Admins can see this.").wait_for()
        self.assertEqual(self.page.get_by_role("heading", name="Email invitations").count(), 0)
        # The same request the hidden form would send, made from the page itself.
        answer = self.page.evaluate(
            """async ([pid, user]) => {
                const r = await fetch(`/api/projects/${pid}/members`, {
                    method: 'POST', credentials: 'same-origin',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({user_id: user, role: 'admin'})});
                return [r.status, await r.json()];
            }""",
            [str(pid), str(me)],
        )
        self.assertEqual(answer, [403, {"error": "forbidden", "reason": "role"}])
        for path in (f"/api/projects/{pid}/invitations", f"/api/projects/{pid}/audit"):
            status = self.page.evaluate(
                "async (p) => (await fetch(p, {credentials: 'same-origin'})).status", path
            )
            self.assertEqual(status, 403, path)
        # Leaving removes the membership and returns to the (now empty) list.
        self.go(f"/projects/{pid}", "Members")
        self.page.get_by_role("button", name="Leave Project").click()
        self.confirm("Leave Project")
        self.note("You left the Project.")
        self.page.get_by_role("heading", name="Projects", level=1).wait_for()
        self.page.get_by_text("You aren’t in any Project yet").wait_for()
        self.assertIsNone(self.role(pid, str(me)))
        self.assert_clean()

    def test_nonmember_link_and_stale_access(self):
        me = self.sign_in()
        pid, users = self.team()
        self.go(f"/projects/{pid}", "Project not available")
        # Removed while the page is open: the next change shows the loss of access.
        self.service.add_member(browser(users["owner"]), pid, me, "admin")
        self.page.reload()
        self.page.get_by_role("heading", name="Members", level=1).wait_for()
        self.service.remove_member(browser(users["owner"]), pid, me)
        self.page.get_by_label("Email", exact=True).fill("late@example.org")
        self.page.get_by_role("button", name="Add member").click()
        self.page.get_by_role("heading", name="Project not available", level=1).wait_for()
        self.note("This doesn’t exist, or you no longer have access to it.")
        self.assertEqual(self.problems, [])

    def test_revoked_session_returns_to_sign_in(self):
        me = self.sign_in()
        self.identities.revoke_user_sessions(me)
        self.nav.get_by_role("link", name="Invitations").click()
        self.page.get_by_role("heading", name="Sign in to Nest").wait_for()
        self.assertEqual(self.page.get_by_role("button", name=re.compile("^Account: ")).count(), 0)
        self.assertEqual(self.nav.count(), 0)

    def test_expired_access_token_is_refreshed(self):
        self.sign_in()
        # Expire the access token only: the Console refreshes it and carries on.
        self.conn.execute(
            "UPDATE session_access_tokens SET created_at = now() - interval '10 min', expires_at = now() - interval '1 s'"
        )
        self.nav.get_by_role("link", name="Invitations").click()
        self.page.get_by_role("heading", name="Invitations", level=1).wait_for()
        self.page.get_by_text("No pending invitations").wait_for()
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM user_sessions WHERE revoked_at IS NULL AND replaced_by_session_id IS NULL"
            ).fetchone(),
            (1,),
        )
        self.assert_clean()

    def hint(self) -> Any:
        [cookie] = [c for c in self.context.cookies() if c["name"] == "nest_access_exp"]
        return cookie

    def test_the_server_issues_a_readable_expiry_hint(self):
        self.sign_in()
        cookie = self.hint()
        self.assertFalse(cookie["httpOnly"])
        self.assertEqual((cookie["sameSite"], cookie["path"]), ("Lax", "/"))
        self.assertFalse(cookie["secure"])  # the test origin is http://localhost
        body = self.page.evaluate("fetch('/auth/session').then(r => r.json())")
        expires = datetime.fromisoformat(body["access_expires_at"])
        self.assertEqual(int(cookie["value"]), round(expires.timestamp()))
        # It outlives the access token (it lasts as long as the refresh session).
        self.assertGreater(cookie["expires"], expires.timestamp())
        # A refresh issues a new one, and signing out clears it.
        refreshed = self.page.evaluate(
            "fetch('/auth/session/refresh', {method: 'POST', body: '{}', "
            "headers: {'Content-Type': 'application/json'}}).then(r => r.json())"
        )
        self.assertEqual(
            int(self.hint()["value"]),
            round(datetime.fromisoformat(refreshed["access_expires_at"]).timestamp()),
        )
        self.page.get_by_role("button", name=re.compile("^Account: ")).click()
        self.page.get_by_role("menuitem", name="Sign out").click()
        self.page.get_by_text("You have signed out.").wait_for()
        self.assertEqual([c for c in self.context.cookies() if c["name"] == "nest_access_exp"], [])

    def expire_access_token(self):
        """What a browser does once the access token lapses: its cookie is gone, and the
        server's own hint is left, now in the past."""
        self.conn.execute(
            "UPDATE session_access_tokens SET created_at = now() - interval '10 min', expires_at = now() - interval '1 s'"
        )
        hint = self.hint()
        self.context.clear_cookies(name="nest_session")
        self.context.clear_cookies(name="nest_access_exp")
        self.context.add_cookies(
            [{"name": hint["name"], "value": str(int(hint["value"]) - 3600), "url": self.base}]
        )

    def test_expired_access_token_page_load_logs_no_console_error(self):
        self.sign_in()
        self.expire_access_token()
        self.refused.clear()
        self.page.reload()
        self.page.get_by_role("heading", name=HOME, level=1).wait_for()
        self.page.get_by_role("button", name=re.compile("^Account: ")).wait_for()
        # Refreshed ahead of the first request: no 401 was ever logged.
        self.assertEqual(self.refused, [])
        self.assert_clean()

    def test_cold_load_without_a_hint_after_expiry_logs_no_console_error(self):
        self.sign_in()
        self.expire_access_token()
        # A session older than the hint: no expiry cookie at all.
        self.context.clear_cookies(name="nest_access_exp")
        self.refused.clear()
        self.page.reload()
        self.page.get_by_role("heading", name=HOME, level=1).wait_for()
        self.page.get_by_role("button", name=re.compile("^Account: ")).wait_for()
        self.assertEqual(self.refused, [])
        self.assert_clean()

    def test_a_failed_proactive_refresh_still_surfaces(self):
        self.sign_in()
        self.expire_access_token()
        self.page.route("**/auth/session/refresh", lambda r: r.fulfill(status=503, body="{}"))
        self.refused.clear()
        self.page.reload()
        self.page.get_by_role("heading", name="Nest is unavailable").wait_for()
        self.assertTrue(any("503" in m for m in self.refused), self.refused)

    def test_projects_list_searches_and_filters(self):
        me = self.sign_in()
        owner = self.user("pi")
        for n in range(20):
            p = owned_project(self.service, owner, f"course {n:02}")
            self.service.add_member(browser(owner), p.id, me, "viewer" if n % 2 else "member")
        self.go("/projects", "Projects")
        table = self.page.get_by_role("table", name="Projects you’re a member of")
        rows = table.locator("[data-keyrow]")
        self.assertEqual(rows.count(), 20)
        self.page.get_by_text("20 of 20 shown").wait_for()
        search = self.page.get_by_label("Search projects")
        search.fill("course 1")
        self.assertEqual(rows.count(), 10)
        self.assertTrue(search.evaluate("e => e === document.activeElement"))
        self.pick(self.page.get_by_label("Role", exact=True), "member")
        self.assertEqual(rows.count(), 5)
        self.page.get_by_text("5 of 20 shown").wait_for()
        search.fill("nothing like it")
        self.page.get_by_text("No Project matches").wait_for()
        self.assert_clean()

    def test_layout_fits_a_phone_and_works_from_the_keyboard(self):
        me = self.sign_in()
        owner = self.user("pi")
        project = owned_project(self.service, owner, "Long Project name " * 4)
        self.service.add_member(browser(owner), project.id, me, "admin")
        self.page.set_viewport_size({"width": 360, "height": 740})
        for route in ("/", "/connect", "/projects", "/invitations", f"/projects/{project.id}"):
            self.page.goto(f"{self.base}/console#{route}")
            self.page.reload()
            self.page.locator("h1").first.wait_for()
            self.page.wait_for_load_state("networkidle")
            overflow = self.page.evaluate(
                "document.documentElement.scrollWidth - document.documentElement.clientWidth"
            )
            self.assertLessEqual(overflow, 0, route)
        # The skip link is the first focusable element and moves focus to the content.
        self.page.keyboard.press("Tab")
        self.assertEqual(
            self.page.evaluate("document.activeElement.textContent"), "Skip to content"
        )
        self.page.keyboard.press("Enter")
        self.assertEqual(self.page.evaluate("document.activeElement.id"), "main")
        self.assertTrue(self.page.url.endswith(f"#/projects/{project.id}"), self.page.url)
        # A confirmation opens on Cancel, closes on Escape and gives focus back.
        newcomer = self.user("newcomer")
        self.service.add_member(browser(owner), project.id, newcomer, "viewer")
        self.page.reload()
        remove = self.page.get_by_role("button", name="Remove newcomer")
        remove.focus()
        self.page.keyboard.press("Enter")
        self.dialog()
        self.assertEqual(self.page.evaluate("document.activeElement.textContent.trim()"), "Cancel")
        self.page.keyboard.press("Escape")
        self.page.get_by_role("alertdialog").wait_for(state="detached")
        self.assertTrue(remove.evaluate("e => e === document.activeElement"))
        self.assertEqual(self.role(project.id, newcomer), "viewer")
        self.page.screenshot(path=os.path.join(_evidence(), "console-mobile.png"), full_page=True)
        self.assert_clean()


class _AdminBrowserBase(_EligibilityBrowserBase):
    """A platform admin in the Console, against the G03 management API, on a Controller that
    serves `nano` (so the server judges each Project's readiness as the Controller would)."""

    def setUp(self):
        super().setUp()
        self.owner = self.identities.create_user(
            display_name="future owner", email="owner@example.org"
        ).id

    def admin_signs_in(self):
        me = self.sign_in()
        self.assertEqual(self.nav.get_by_role("link", name="All projects").count(), 0)
        self.identities.grant_platform_role(me, **OPS)
        self.page.reload()
        self.nav.get_by_role("link", name="All projects").click()
        self.page.get_by_role("heading", name="All projects", level=1).wait_for()
        return me

    def create_project(self, name: str = "lab") -> uuid.UUID:
        """Creates a Project, picking its Owner by searching for them: no ID is typed."""
        self.header().get_by_role("link", name="New project").click()
        self.page.get_by_role("heading", name="New project", level=1).wait_for()
        self.page.get_by_label("Project name").fill(name)
        owner = self.page.get_by_role("combobox", name="Owner")
        self.assertIn("name or email", owner.get_attribute("placeholder") or "")
        # Nobody yet: the page says how they get there, with the address to send them.
        owner.fill("nobody-here")
        self.page.get_by_text("Nobody matching “nobody-here” has signed in to Nest yet.").wait_for()
        self.page.get_by_role("button", name="Copy sign-in link").wait_for()
        owner.fill("future")
        self.page.get_by_role("option", name=re.compile("future owner")).click()
        self.page.get_by_role("button", name="Choose someone else").wait_for()
        reason = self.page.get_by_label("Reason", exact=True)
        self.assertEqual(reason.input_value(), "New Project for future owner")
        reason.fill(f"onboard {name}")
        self.page.get_by_role("button", name="Create project").click()
        self.page.get_by_role("heading", name=name, level=1).wait_for()
        # Created for someone else: the admin is told it isn't theirs and can't run yet.
        self.note(f"Created {name} for future owner. You aren’t a member")
        row = self.conn.execute("SELECT id FROM projects WHERE name = %s", (name,)).fetchone()
        assert row is not None
        return row[0]

    def header(self):
        """The page's header row: its breadcrumbs, title and actions (not the sidebar)."""
        return self.page.locator("header", has=self.page.get_by_role("heading", level=1))

    def checklist(self) -> dict[str, bool]:
        """Each Ready to run row: whether it's in place."""
        rows = self.page.locator(
            "section", has=self.page.get_by_role("heading", name="Ready to run")
        ).locator("li")
        return {
            r.locator("p.font-medium")
            .inner_text()
            .split("\n")[0]
            .replace(" (in place)", "")
            .replace(" (missing)", ""): "(in place)" in r.inner_text()
            for r in rows.all()
        }

    def section(self, title: str):
        return self.page.locator("section", has=self.page.get_by_role("heading", name=title))

    def effect(self, provider: str) -> str:
        row = self.page.get_by_role("table", name="Provider approvals").get_by_role(
            "row", name=re.compile(f"^{provider} ")
        )
        return row.get_by_role("cell").nth(2).inner_text()

    def act(self, button, *, reason: str, submit: str):
        """Opens a change's dialog, gives its reason and submits it."""
        button.click()
        dialog = self.dialog()
        dialog.get_by_label("Reason", exact=True).fill(reason)
        dialog.get_by_role("button", name=submit, exact=True).click()
        dialog.wait_for(state="detached")

    def audited(self, me, pid) -> list[tuple[str, str | None]]:
        return self.conn.execute(
            "SELECT event, note FROM security_audit_events "
            "WHERE actor_user_id = %s AND project_id = %s AND event LIKE 'provider.approval.%%' "
            "ORDER BY id",
            (me, pid),
        ).fetchall()


class ConsoleAdminDatabaseModeTests(_AdminBrowserBase):
    provider_policy = ProviderPolicy("database", "nano")

    def test_admin_sets_up_a_project_until_it_can_run(self):
        me = self.admin_signs_in()
        pid = self.create_project()
        self.assertEqual(self.role(pid, self.owner), "owner")
        self.assertIsNone(self.role(pid, me))  # An admin who names an Owner joins nothing.
        self.assertEqual(
            self.checklist(),
            {"Provider approval": False, "Platform granted": False, "Default Slurm account": False},
        )
        authority = DatabaseProviderApprovals(self.db)
        self.assertFalse(authority.permits(WHO, pid, Action.RUN_SUBMIT, "nano"))

        # Every change asks for its reason, prefilled and editable; an empty one is refused.
        self.page.get_by_role("button", name="Grant a Platform").click()
        dialog = self.dialog()
        self.assertEqual(self.picked(dialog.get_by_label("Platform")), "nano")
        self.assertEqual(
            dialog.get_by_label("Reason", exact=True).input_value(), "Grant Nano to lab"
        )
        dialog.get_by_label("Reason", exact=True).fill("")
        dialog.get_by_role("button", name="Grant Platform").click()
        dialog.get_by_text("Say why").wait_for()
        dialog.get_by_label("Reason", exact=True).fill("platform for lab")
        dialog.get_by_role("button", name="Grant Platform").click()
        self.note("Granted Nano.")
        self.section("Platforms").get_by_role("button", name="Revoke Nano").wait_for()

        # The account is chosen from those registered on the granted Platform.
        self.page.get_by_role("button", name="Link an account").click()
        dialog = self.dialog()
        account = dialog.get_by_label("Slurm account")
        self.assertEqual(self.picked(account), "lab-acct")
        self.assertTrue(dialog.get_by_role("checkbox").is_checked())
        dialog.get_by_label("Reason", exact=True).fill("account for lab")
        dialog.get_by_role("button", name="Link account").click()
        self.note("Linked lab-acct as the default.")

        self.page.get_by_role("button", name="Approve", exact=True).first.click()
        dialog = self.dialog()
        self.assertEqual(dialog.get_by_label("Provider").input_value(), "nano")
        self.assertEqual(
            dialog.get_by_text("This won’t let the Project run work here yet.").count(), 0
        )
        dialog.get_by_label("Reason", exact=True).fill("approve lab")
        dialog.get_by_role("button", name="Approve", exact=True).click()
        self.note("Provider approved.")
        self.page.get_by_text("Everything is in place.").wait_for()
        self.assertEqual(set(self.checklist().values()), {True})
        self.assertEqual(self.effect("nano"), "In effect")
        self.assertTrue(authority.permits(WHO, pid, Action.RUN_SUBMIT, "nano"))
        # Members and recent changes, by name.
        self.section("Members").get_by_role("heading", name="Members 1").wait_for()
        self.section("Members").get_by_role("link", name="future owner").wait_for()
        self.section("Recent changes").get_by_text("platform for lab").wait_for()

        # The list says the same: ready to run, found by part of its name.
        self.nav.get_by_role("link", name="All projects").click()
        self.page.get_by_label("Find a project").fill("la")
        listed = self.page.get_by_role("table", name="Projects matching la")
        listed.get_by_role("row").filter(has=self.page.get_by_role("link", name="lab")).get_by_text(
            "Ready to run"
        ).wait_for()
        listed.get_by_role("link", name="lab").click()
        self.page.get_by_role("heading", name="lab", level=1).wait_for()

        self.act(
            self.page.get_by_role("button", name="Revoke the nano approval"),
            reason="offboard lab",
            submit="Revoke approval",
        )
        self.note("Approval revoked.")
        self.assertEqual(self.effect("nano"), "In effect: new work is refused")
        self.assertFalse(authority.permits(WHO, pid, Action.RUN_SUBMIT, "nano"))
        self.assertFalse(self.checklist()["Provider approval"])

        # A record for a Provider this Controller doesn't check decides nothing here.
        self.section("Provider approvals").get_by_role("button", name="Approve").click()
        dialog = self.dialog()
        dialog.get_by_label("Provider").fill("other")
        dialog.get_by_text("This won’t let the Project run work here yet.").wait_for()
        self.assertIn("checks “nano”, not “other”", dialog.inner_text())
        dialog.get_by_label("Reason", exact=True).fill("other provider")
        dialog.get_by_role("button", name="Record approval anyway").click()
        self.note("Approval recorded. It doesn’t change what can run here yet.")
        self.assertEqual(self.effect("other"), "Recorded only, not in effect here")
        self.assertEqual(
            self.audited(me, pid),
            [
                ("provider.approval.granted", "approve lab"),
                ("provider.approval.revoked", "offboard lab"),
                ("provider.approval.granted", "other provider"),
            ],
        )
        self.page.screenshot(
            path=os.path.join(_evidence(), "console-admin-database.png"), full_page=True
        )
        self.assert_clean()

    def test_users_are_found_by_name_and_show_their_projects(self):
        ada = self.identities.create_user(display_name="Ada Lovelace", email="ada@example.org").id
        self.identities.create_user(display_name="Alan Turing", email="alan@example.org")
        project = owned_project(self.service, self.owner, "engines")
        self.service.add_member(browser(self.owner), project.id, ada, "admin")
        self.admin_signs_in()
        self.nav.get_by_role("link", name="Users").click()
        self.page.get_by_role("heading", name="Users", level=1).wait_for()
        self.page.get_by_label("Find a person").fill("lovel")
        found = self.page.get_by_role("table", name="Users matching lovel")
        found.get_by_role("link", name="Ada Lovelace").wait_for()
        self.assertEqual(found.get_by_text("Alan Turing").count(), 0)
        found.get_by_role("link", name="Ada Lovelace").click()
        self.page.get_by_role("heading", name="Ada Lovelace", level=1).wait_for()
        self.assertEqual(
            self.nav.get_by_role("link", name="Users").get_attribute("aria-current"), "page"
        )
        self.page.get_by_text("ada@example.org").wait_for()
        theirs = self.page.get_by_role("table", name="Their Projects")
        theirs.get_by_role("row").filter(
            has=self.page.get_by_role("link", name="engines")
        ).get_by_text("Admin").wait_for()
        self.assert_clean()

    def test_revocation_seen_while_paging_the_directory_drops_administration(self):
        # More users than one page (50), so "Load more" is offered.
        for n in range(55):
            self.user(f"user {n:02}")
        me = self.admin_signs_in()
        self.nav.get_by_role("link", name="Users").click()
        more = self.page.get_by_role("button", name="Load more")
        more.wait_for()
        revoked: list[str] = []

        def revoke_when_loaded(route):
            if route.request.method == "GET" and "after=" in route.request.url:
                # Another administrator removes this admin's role as the next page is loaded.
                self.identities.revoke_platform_role(me, **OPS)
                revoked.append(route.request.url)
            route.continue_()

        self.page.route("**/api/admin/users?*", revoke_when_loaded)
        with self.page.expect_response(
            lambda r: (
                r.request.method == "GET" and "/api/admin/users?" in r.url and "after=" in r.url
            )
        ) as response:
            more.click()
        self.page.unroute("**/api/admin/users?*")
        self.assertEqual(len(revoked), 1)
        self.assertEqual(response.value.status, 403)
        self.assertEqual(
            response.value.json(), {"error": "forbidden", "reason": "platform_admin_required"}
        )
        self.page.get_by_role("heading", name="Administration not available", level=1).wait_for()
        self.assertEqual(self.nav.get_by_role("link", name="All projects").count(), 0)
        self.assert_clean()


class ConsoleAdminEnvironmentModeTests(_AdminBrowserBase):
    provider_policy = ProviderPolicy("environment", "nano")

    def test_recorded_approvals_are_labelled_not_effective(self):
        self.admin_signs_in()
        pid = self.create_project()
        self.section("Provider approvals").get_by_text(
            "This Controller’s own configuration decides which Projects are approved."
        ).wait_for()

        # The dialog says plainly that recording it won't let the Project run; cancelling
        # records nothing.
        self.page.get_by_role("button", name="Approve", exact=True).first.click()
        text = self.dismiss()
        self.assertIn("This won’t let the Project run work here yet.", text)
        self.assertIn("allow-list", text)
        self.assertIsNone(self.approvals.get("nano", pid))

        self.act(
            self.page.get_by_role("button", name="Approve", exact=True).first,
            reason="record it",
            submit="Record approval anyway",
        )
        self.note("Approval recorded. It doesn’t change what can run here yet.")
        self.assertEqual(self.effect("nano"), "Recorded only, not in effect here")
        # What the Controller would decide: the database approval admits nothing,
        # only its environment list does.
        unlisted = AllowedProjects([], revocations=self.approvals)
        listed = AllowedProjects([str(pid)], revocations=self.approvals)
        self.assertFalse(unlisted.permits(WHO, pid, Action.RUN_SUBMIT, "nano"))
        self.assertTrue(listed.permits(WHO, pid, Action.RUN_SUBMIT, "nano"))

        # A recorded revocation does take effect, even for a listed Project.
        self.act(
            self.page.get_by_role("button", name="Revoke the nano approval"),
            reason="offboard",
            submit="Revoke approval",
        )
        self.note("Approval revoked.")
        self.assertEqual(self.effect("nano"), "In effect: new work is refused")
        self.assertFalse(listed.permits(WHO, pid, Action.RUN_SUBMIT, "nano"))
        self.page.screenshot(
            path=os.path.join(_evidence(), "console-admin-environment.png"), full_page=True
        )
        self.assert_clean()


class ConsoleAdminRevocationTests(_AdminBrowserBase):
    """No Provider policy reported (`unknown`), and admin rights that end mid-session."""

    def test_admin_role_and_session_revocation_take_effect(self):
        me = self.admin_signs_in()
        pid = self.create_project()
        self.section("Provider approvals").get_by_text(
            "This Controller didn’t report how it decides approvals."
        ).wait_for()

        # The role is revoked while the page is open: the next change is refused by
        # the server and the Console drops its Platform pages.
        self.page.get_by_role("button", name="Grant a Platform").click()
        dialog = self.dialog()
        grant = f"/api/admin/projects/{pid}/platforms/grant"
        revoked: list[str] = []

        def revoke_when_posted(route):
            if route.request.method == "POST":
                # Another administrator removes this admin's role as the dialog posts its change.
                self.identities.revoke_platform_role(me, **OPS)
                revoked.append(route.request.url)
            route.continue_()

        self.page.route(f"**{grant}", revoke_when_posted)
        with self.page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith(grant)
        ) as response:
            dialog.get_by_role("button", name="Grant Platform").click()
        self.page.unroute(f"**{grant}")
        self.assertEqual(len(revoked), 1)
        self.assertEqual(response.value.status, 403)
        self.assertEqual(
            response.value.json(), {"error": "forbidden", "reason": "platform_admin_required"}
        )
        self.page.get_by_role("heading", name="Administration not available", level=1).wait_for()
        self.assertEqual(self.nav.get_by_role("link", name="All projects").count(), 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM hpc_platform_project_grants WHERE project_id = %s", (pid,)
            ).fetchone(),
            (0,),
        )
        # Nor can the page go around the Console.
        answer = self.page.evaluate(
            """async () => {
                const r = await fetch('/api/admin/projects', {
                    method: 'POST', credentials: 'same-origin',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({name: 'sneaky', reason: 'bypass'})});
                return [r.status, await r.json()];
            }"""
        )
        self.assertEqual(answer, [403, {"error": "forbidden", "reason": "platform_admin_required"}])
        # Reloaded, the server's answer still decides: no Platform pages.
        self.page.reload()
        self.page.get_by_role("heading", name="Administration not available", level=1).wait_for()
        self.assertEqual(self.nav.get_by_role("link", name="All projects").count(), 0)

        # An admin whose sessions are revoked is back at sign-in.
        self.identities.grant_platform_role(me, **OPS)
        self.page.reload()
        self.nav.get_by_role("link", name="All projects").wait_for()
        self.identities.revoke_user_sessions(me)
        self.nav.get_by_role("link", name="All projects").click()
        self.page.get_by_role("heading", name="Sign in to Nest").wait_for()
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM projects WHERE name = 'sneaky'").fetchone(),
            (0,),
        )
        self.assert_clean()


def _evidence() -> str:
    """Where browser screenshots go: `NEST_TEST_EVIDENCE_DIR`, or a temporary directory."""
    path = os.environ.get("NEST_TEST_EVIDENCE_DIR") or os.path.join(
        os.environ.get("TMPDIR", "/tmp"), "nest-console-evidence"
    )
    os.makedirs(path, exist_ok=True)
    return path


class ConnectAPITests(_ConsoleBase):
    """`GET /api/connect` (G02c): operator profiles and server-side eligibility."""

    console_env: ClassVar[dict[str, str]] = {
        "NEST_CONSOLE_CONTROLLER_ADDRESS": "nest-controller.example.ts.net:50051",
        "NEST_CONSOLE_CONTROLLER_TLS": "false",
    }

    def eligibility(self) -> ExecutionAccess | None:
        self.platforms = PlatformStore(self.db)
        self.nano = self.platforms.create_platform("nano", "Nano", **OPS)
        self.approvals = ProviderApprovalStore(self.db)
        self.accounts = SlurmAccountStore(self.db)
        self.accounts.register_account(self.nano.id, "secret-acct-name", **OPS)
        return ExecutionAccess(
            self.db,
            DatabaseProviderApprovals(self.db),
            provider_id="nano",
            platform_id=self.nano.id,
        )

    def test_profiles_and_commands_come_from_the_server(self):
        user = self.user("someone")
        status, body = self.call("GET", "/api/connect", self.token(user))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["auth_url"], self.base)
        self.assertEqual(body["auth_export"], f"export NEST_AUTH_URL={self.base}")
        self.assertEqual(
            body["install"],
            "uv add 'cerulean-nest @ git+https://github.com/cerulean-works/nest@main'",
        )
        # This server's build recorded no commit, so the page says `@main` is a fallback.
        self.assertEqual((body["install_ref"], body["build_revision"]), ("main", None))
        [profile] = body["profiles"]
        self.assertIsNone(body["missing_profile"])
        self.assertEqual((profile["id"], profile["status"]), ("private", "available"))
        self.assertEqual(
            profile["exports"],
            [
                f"export NEST_AUTH_URL={self.base}",
                "export NEST_CONTROLLER_ADDRESS=nest-controller.example.ts.net:50051",
                "export NEST_CONTROLLER_TLS=false",
            ],
        )
        # The exact settings the panel copies are accepted by the SDK as they are.
        client = load_client_config(settings_of(profile))
        self.assertEqual(
            (client.address, client.tls, client.auth_url),
            ("nest-controller.example.ts.net:50051", False, self.base),
        )
        self.assertEqual(body["eligibility"], {"evaluated": True, "projects": []})

    def test_connect_says_whether_compute_nodes_reach_the_network(self):
        """#435: the Controller's Platform's setting, as recorded with the Platform."""
        user = self.user("someone")
        _, body = self.call("GET", "/api/connect", self.token(user))
        self.assertEqual(body["compute_network"], "full")
        with self.db.connection() as conn:
            conn.execute("SELECT set_config('nest.audit_operator', 'psql-ops', false)")
            conn.execute(
                "UPDATE hpc_platforms SET compute_network = 'none' WHERE id = %s", (self.nano.id,)
            )
        _, body = self.call("GET", "/api/connect", self.token(user))
        self.assertEqual(body["compute_network"], "none")

    def test_the_install_is_pinned_to_the_commit_this_controller_was_built_from(self):
        # #395: the image's commit (NEST_BUILD_REVISION), unless a release tag is set.
        server = self.http.server
        assert server is not None
        revision = "0123456789abcdef0123456789abcdef01234567"
        server.connect = dataclasses.replace(server.connect, build_revision=revision)
        status, body = self.call("GET", "/api/connect", self.token(self.user("someone")))
        self.assertEqual(status, 200, body)
        self.assertEqual(
            body["install"],
            f"uv add 'cerulean-nest @ git+https://github.com/cerulean-works/nest@{revision}'",
        )
        self.assertEqual((body["install_ref"], body["build_revision"]), ("revision", revision))
        server.connect = dataclasses.replace(server.connect, install_ref="v0.1.0a5")
        status, body = self.call("GET", "/api/connect", self.token(self.user("other")))
        self.assertEqual(status, 200, body)
        self.assertEqual(
            body["install"], "uv add 'nest @ git+https://github.com/cerulean-works/nest@v0.1.0a5'"
        )
        self.assertEqual(body["install_ref"], "tag")

    def test_eligibility_reasons_follow_each_grant_and_never_name_an_account(self):
        pid, users = self.team()
        tokens = {role: self.token(user) for role, user in users.items()}

        def reasons(role):
            status, body = self.call("GET", "/api/connect", tokens[role])
            self.assertEqual(status, 200, body)
            self.assertNotIn("secret-acct-name", json.dumps(body))
            return {p["id"]: (p["eligible"], p["reasons"]) for p in body["eligibility"]["projects"]}

        self.assertEqual(reasons("member")[str(pid)], (False, ["provider", "platform", "account"]))
        self.assertEqual(reasons("outsider"), {})
        self.approvals.approve("nano", pid, **OPS)
        self.platforms.grant_project(self.nano.id, pid, **OPS)
        self.assertEqual(reasons("member")[str(pid)], (False, ["account"]))
        self.accounts.link_project(
            pid, self.nano.id, "secret-acct-name", modes=["A"], default=True, **OPS
        )
        self.assertEqual(reasons("member")[str(pid)], (True, []))
        self.assertEqual(reasons("owner")[str(pid)], (True, []))
        # Management access and compute eligibility differ: a Viewer may read, not run.
        self.assertEqual(reasons("viewer")[str(pid)], (False, ["role"]))
        # A revoked grant shows on the next read, as the SDK's listing would.
        self.platforms.revoke_project(self.nano.id, pid, **OPS)
        eligible, missing = reasons("member")[str(pid)]
        self.assertFalse(eligible)
        self.assertIn("platform", missing)

    def test_route_is_read_only_authenticated_and_same_origin(self):
        user = self.user("someone")
        cookie = self.token(user)
        self.assertEqual(
            self.call("GET", "/api/connect", None), (401, {"error": "unauthenticated"})
        )
        self.assertEqual(self.call("POST", "/api/connect", cookie, origin=EVIL)[0], 403)
        status, headers, _ = self.request(
            "POST",
            "/api/connect",
            cookie=cookie,
            headers={"Origin": self.base, "Sec-Fetch-Site": "same-origin"},
            body={},
        )
        self.assertEqual((status, headers["Allow"]), (405, "GET"))
        self.assertEqual(self.call("GET", "/api/connect/x", cookie)[0], 404)
        # A CLI session needs its Projects scope to read eligibility.
        cli = self.token(user, kind="cli", scope="jobs:run")
        status, _, _ = self.request(
            "GET", "/api/connect", headers={"Authorization": f"Bearer {cli}"}
        )
        self.assertEqual(status, 200)

    def test_session_names_the_signed_in_user_and_members_have_names(self):
        pid, users = self.team()
        cookie = self.token(users["member"])
        status, body = self.call("GET", "/auth/session", cookie)
        self.assertEqual((status, body["display_name"]), (200, "member"))
        _, listed = self.call("GET", f"/api/projects/{pid}/members", cookie)
        self.assertEqual(
            {m["role"]: m["display_name"] for m in listed["members"]},
            {"owner": "owner", "admin": "admin", "member": "member", "viewer": "viewer"},
        )


def settings_of(profile: dict[str, Any]) -> dict[str, str]:
    """A profile's settings as an environment."""
    return {name: value for name, value in cast(list[list[str]], profile["settings"])}


class ConnectProfileTests(unittest.TestCase):
    """Which profiles the Console offers, and that each is valid for the SDK."""

    def test_no_settings_offer_no_profile(self):
        self.assertEqual(connection_profiles(ConsoleConnectConfig(), "https://nest.example"), [])

    def test_hosted_profile_is_a_labelled_pilot_on_the_hosted_origin_only(self):
        connect = ConsoleConnectConfig(
            "nest-controller-release.tail8e5ba1.ts.net:50051", False, hosted_profile="pilot"
        )
        # With the SDK's hosted default off (before v0.1.0a5, or rolled back), it is
        # offered to a caller the operator approved for the pilot (default deny).
        with mock.patch("nest.config.HOSTED_PROFILE_DEFAULT", False):
            self.assertEqual(
                [p["id"] for p in connection_profiles(connect, HOSTED_AUTH_URL)], ["private"]
            )
            private, hosted = connection_profiles(connect, HOSTED_AUTH_URL, pilot_approved=True)
            self.assertEqual(private["id"], "private")  # the existing Tailnet path first
            self.assertEqual(
                (hosted["status"], hosted["exports"]), ("pilot", ["export NEST_PROFILE=hosted"])
            )
            for profile in (private, hosted):
                load_client_config(settings_of(profile))
        # Another origin is never offered the hosted session's profile.
        self.assertEqual(
            [p["id"] for p in connection_profiles(connect, "https://nest.example")], ["private"]
        )
        # Since H09 (v0.1.0a5) the hosted profile is the default and needs no setting:
        # zero settings resolve to it in the SDK. The Console still shows it only to
        # the approved pilot cohort (default deny), as the H09 approval covers.
        self.assertEqual(
            [p["id"] for p in connection_profiles(connect, HOSTED_AUTH_URL)], ["private"]
        )
        self.assertEqual(
            missing_profile(ConsoleConnectConfig(hosted_profile="pilot"), HOSTED_AUTH_URL),
            {"reason": "pilot_not_approved", "operator_settings": []},
        )
        private, hosted = connection_profiles(connect, HOSTED_AUTH_URL, pilot_approved=True)
        self.assertEqual((hosted["status"], hosted["exports"]), ("default", []))
        self.assertIn("no setting is needed", str(hosted["summary"]))
        self.assertEqual(load_client_config(settings_of(hosted)).profile, "hosted")
        self.assertEqual(load_client_config(settings_of(private)).profile, "custom")
        self.assertIsNone(missing_profile(connect, HOSTED_AUTH_URL, pilot_approved=True))

    def test_a_custom_address_gets_the_hosted_session_only_when_named_twice_over_tls(self):
        connect = ConsoleConnectConfig("staging.example.org:443", True)
        [profile] = connection_profiles(connect, HOSTED_AUTH_URL)
        self.assertEqual(profile["id"], "direct-tls")
        self.assertIn(
            ("NEST_HOSTED_SESSION_ADDRESS", "staging.example.org:443"),
            settings_of(profile).items(),
        )
        load_client_config(settings_of(profile))

    def test_main_publishes_its_own_public_gateway(self):
        # Main (#118) offers no hosted profile: its operator names Main's gateway.
        connect = ConsoleConnectConfig(MAIN_GRPC_ADDRESS, True)
        [profile] = connection_profiles(connect, MAIN_AUTH_URL)
        self.assertEqual((profile["label"], profile["transport"]), ("Public gateway", "tls"))
        self.assertEqual(profile["id"], "public-gateway")
        self.assertEqual(
            settings_of(profile),
            {
                "NEST_AUTH_URL": MAIN_AUTH_URL,
                "NEST_CONTROLLER_ADDRESS": MAIN_GRPC_ADDRESS,
                "NEST_CONTROLLER_TLS": "true",
            },
        )
        client = load_client_config(settings_of(profile))
        self.assertEqual((client.address, client.tls), (MAIN_GRPC_ADDRESS, True))
        self.assertIsNone(missing_profile(connect, MAIN_AUTH_URL))

    def test_missing_profile_says_why_and_names_only_this_deployment(self):
        nothing = ConsoleConnectConfig()
        main = missing_profile(nothing, MAIN_AUTH_URL)
        self.assertEqual(
            main,
            {
                "reason": "unpublished",
                "operator_settings": [
                    ["NEST_CONSOLE_CONTROLLER_ADDRESS", MAIN_GRPC_ADDRESS],
                    ["NEST_CONSOLE_CONTROLLER_TLS", "true"],
                ],
            },
        )
        release = missing_profile(nothing, HOSTED_AUTH_URL)
        other = missing_profile(nothing, "https://nest.example")
        for answer in (release, other):
            self.assertEqual(
                answer,
                {
                    "reason": "unpublished",
                    "operator_settings": [
                        ["NEST_CONSOLE_CONTROLLER_ADDRESS", None],
                        ["NEST_CONSOLE_CONTROLLER_TLS", None],
                    ],
                },
            )
        # Never the other deployment's names.
        self.assertNotIn("grpc.nest.cerulean.works", json.dumps(main))
        self.assertNotIn("main.nest", json.dumps(release))
        # A pilot setting where the hosted profile never applies is called out.
        pilot = ConsoleConnectConfig(hosted_profile="pilot")
        elsewhere = missing_profile(pilot, MAIN_AUTH_URL)
        assert elsewhere is not None
        self.assertEqual(elsewhere["reason"], "pilot_elsewhere")
        # With the SDK's hosted default off (before v0.1.0a5, or rolled back): on the
        # hosted origin, an unapproved caller is told so; an approved one gets it.
        with mock.patch("nest.config.HOSTED_PROFILE_DEFAULT", False):
            self.assertEqual(
                missing_profile(pilot, HOSTED_AUTH_URL),
                {"reason": "pilot_not_approved", "operator_settings": []},
            )
            self.assertIsNone(missing_profile(pilot, HOSTED_AUTH_URL, pilot_approved=True))
            # An approval that could not be checked offers nothing, and says so.
            self.assertEqual(
                missing_profile(pilot, HOSTED_AUTH_URL, pilot_approved=None),
                {"reason": "pilot_unavailable", "operator_settings": []},
            )
            self.assertEqual(
                connect_payload(pilot, HOSTED_AUTH_URL, None, pilot_approved=None)["profiles"],
                [],
            )
        # With the default on (v0.1.0a5) the approved cohort gets the zero-env profile;
        # everyone else gets exactly the answer they got with the default off.
        for approved in (False, None):
            with self.subTest(approved=approved):
                payload = connect_payload(pilot, HOSTED_AUTH_URL, None, pilot_approved=approved)
                with mock.patch("nest.config.HOSTED_PROFILE_DEFAULT", False):
                    before = connect_payload(pilot, HOSTED_AUTH_URL, None, pilot_approved=approved)
                self.assertEqual(payload, before)
                self.assertEqual(payload["profiles"], [])
        self.assertIsNone(missing_profile(pilot, HOSTED_AUTH_URL, pilot_approved=True))
        payload = connect_payload(pilot, HOSTED_AUTH_URL, None, pilot_approved=True)
        [hosted] = cast(list[dict[str, Any]], payload["profiles"])
        self.assertEqual((hosted["status"], hosted["exports"]), ("default", []))


class ConnectBrowserTests(_EligibilityBrowserBase):
    """The Connect page, its own Project picker and eligibility in a real browser."""

    def setUp(self):
        super().setUp()
        self.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=self.base)

    # Runnable commands (G02c, #95): offered only for a Project the server says can run
    # here, and bound to it, so a copied command never runs in another Project.

    SETUP_ONLY: ClassVar[list[str]] = ["Install Nest", "Connection settings and sign-in"]
    RUNNABLE: ClassVar[list[str]] = [
        *SETUP_ONLY,
        "Choose the Project",
        "Example main.py",
        "Run the example",
    ]

    def offered(self) -> list[str | None]:
        """The names of the copyable command blocks the Connect page shows now."""
        blocks = self.page.locator("#main [data-slot=copy-block] button").all()
        return [(b.get_attribute("aria-label") or "").removeprefix("Copy: ") for b in blocks]

    def block(self, name: str):
        """A command block, found by its copy button's name."""
        return self.page.locator(
            f'#main [data-slot=copy-block]:has(button[aria-label="Copy: {name}"]) pre'
        )

    def command(self, name: str) -> str:
        return self.block(name).inner_text()

    def copy(self, name: str) -> str:
        """Copies a command block with its button; returns what reached the clipboard."""
        self.page.get_by_role("button", name=f"Copy: {name}").click()
        self.page.get_by_role("button", name="Copied").wait_for()
        return self.page.evaluate("navigator.clipboard.readText()")

    def open_connect(self):
        self.page.goto(f"{self.base}/console#/connect")
        self.page.reload()
        self.page.get_by_role("heading", name="Connect", level=1).wait_for()

    @property
    def picker(self):
        return self.page.get_by_label("Project", exact=True)

    def choose(self, pid):
        self.pick(self.picker, str(pid))

    def assert_runnable_for(self, pid):
        self.page.get_by_text("can run on this Controller.").wait_for()
        self.assertEqual(self.offered(), self.RUNNABLE)
        self.assertEqual(self.page.locator("#connect-not-runnable").count(), 0)
        self.assertEqual(
            self.command("Choose the Project").splitlines(),
            [f"uv run nest projects use {pid}", "uv run nest projects current"],
        )
        self.assertEqual(
            self.command("Run the example"), f"NEST_PROJECT_ID={pid} uv run python main.py"
        )

    def assert_not_runnable(self, why: str):
        self.page.locator("#connect-not-runnable").get_by_text(why).wait_for()
        self.assertEqual(self.offered(), self.SETUP_ONLY)
        text = "\n".join(self.page.locator("#main pre").all_inner_texts())
        self.assertNotIn("NEST_PROJECT_ID", text)
        self.assertNotIn("python main.py", text)
        self.assertNotIn("projects use", text)

    def test_connect_copies_safe_commands_for_the_chosen_project(self):
        me = self.sign_in()
        owner = self.user("pi")
        ready = owned_project(self.service, owner, "Shared lab")
        twin = owned_project(self.service, owner, "Shared lab")
        hostile = owned_project(self.service, owner, "<img src=x onerror=alert(1)>'; rm -rf ~")
        for pid, role in ((ready.id, "member"), (twin.id, "member"), (hostile.id, "viewer")):
            self.service.add_member(browser(owner), pid, me, role)
        self.make_ready(ready.id)
        self.open_connect()
        # The only Project that can run is chosen first; duplicates are told apart.
        self.assertEqual(self.picked(self.picker), str(ready.id))
        self.picker.click()
        labels = self.page.get_by_role("option").all_inner_texts()
        self.page.keyboard.press("Escape")
        self.assertIn(f"Shared lab ({str(ready.id)[:8]}) · can run here", labels)
        self.assertIn(f"Shared lab ({str(twin.id)[:8]}) · can’t run yet", labels)
        # Names are text, never markup.
        self.assertIn("<img src=x onerror=alert(1)>'; rm -rf ~ · can’t run yet", labels)
        self.assertEqual(self.page.locator("#main img").count(), 0)
        self.assertEqual(
            self.copy("Choose the Project"),
            f"uv run nest projects use {ready.id}\nuv run nest projects current",
        )
        self.assertEqual(
            self.command("Connection settings and sign-in").splitlines(),
            [
                f"export NEST_AUTH_URL={self.base}",
                "export NEST_CONTROLLER_ADDRESS=nest-controller.example.ts.net:50051",
                "export NEST_CONTROLLER_TLS=false",
                "uv run nest login",
                "uv run nest auth status --check",
            ],
        )

        # A Project that cannot run says why, and offers no select command.
        self.choose(hostile.id)
        self.page.get_by_text("Your role can’t run work").wait_for()
        self.page.get_by_text("isn’t approved for this Controller’s Provider").wait_for()
        self.assertEqual(self.block("Choose the Project").count(), 0)
        commands = self.page.locator("#main pre").all_inner_texts()
        self.assertFalse(any("rm -rf" in c or "onerror" in c for c in commands))
        self.page.screenshot(path=os.path.join(_evidence(), "console-connect.png"), full_page=True)
        self.assert_clean()

    def test_connect_says_when_compute_nodes_have_no_internet(self):
        """#435: the notice for a `none` Platform, and none for a `full` one."""
        self.sign_in()
        self.open_connect()
        self.page.get_by_text("Install Nest").first.wait_for()
        self.assertEqual(self.page.get_by_test_id("compute-network-notice").count(), 0)
        with self.db.connection() as conn:
            conn.execute("SELECT set_config('nest.audit_operator', 'psql-ops', false)")
            conn.execute(
                "UPDATE hpc_platforms SET compute_network = 'none' WHERE id = %s", (self.nano.id,)
            )
        self.open_connect()
        notice = self.page.get_by_test_id("compute-network-notice")
        notice.wait_for()
        self.assertEqual(
            notice.inner_text(), "Compute nodes on this Platform have no internet access."
        )
        self.assert_clean()

    def test_connect_offers_the_last_project_opened_and_follows_revocation(self):
        me = self.sign_in()
        owner = self.user("pi")
        first = owned_project(self.service, owner, "alpha")
        second = owned_project(self.service, owner, "beta")
        for pid in (first.id, second.id):
            self.service.add_member(browser(owner), pid, me, "member")
            self.make_ready(pid)
        # Opening a Project makes it Connect's first choice, in this browser only, by ID.
        self.go(f"/projects/{second.id}", "Members")
        self.open_connect()
        self.assertEqual(self.picked(self.picker), str(second.id))
        stored = dict(self.page.evaluate("Object.entries(localStorage)"))
        self.assertEqual(stored[f"nest.console.project.{me}"], str(second.id))
        self.assertEqual(set(stored), {f"nest.console.project.{me}", f"nest.console.recent.{me}"})
        # Revoked grant: shown as soon as the page is read again.
        self.platforms.revoke_project(self.nano.id, second.id, **OPS)
        self.open_connect()
        self.page.get_by_text("beta can’t run on this Controller yet.").wait_for()
        self.page.get_by_text("HPC Platform isn’t granted to the Project").wait_for()
        # Removed from the remembered Project: the first that can run is chosen instead.
        self.service.remove_member(browser(owner), second.id, me)
        self.open_connect()
        self.assertEqual(self.picked(self.picker), str(first.id))
        self.assert_runnable_for(first.id)
        self.assert_clean()

    def test_the_install_names_the_deployed_commit_or_says_it_is_main(self):
        # #395: pinned to the Controller's own commit, else `@main` with a visible note.
        server = self.http.server
        assert server is not None
        self.sign_in()
        self.open_connect()
        self.assertIn("nest@main'", self.command("Install Nest"))
        self.page.get_by_text("doesn’t report the commit it runs").wait_for()
        revision = "0123456789abcdef0123456789abcdef01234567"
        server.connect = dataclasses.replace(server.connect, build_revision=revision)
        self.open_connect()
        self.assertIn(f"nest@{revision}'", self.command("Install Nest"))
        self.page.get_by_text("the one this Nest runs").wait_for()
        self.assertEqual(self.page.get_by_text("doesn’t report the commit it runs").count(), 0)
        self.assert_clean()

    def test_without_a_profile_only_install_and_sign_in_are_offered(self):
        server = self.http.server
        assert server is not None
        server.connect = ConsoleConnectConfig()  # the operator published no profile
        admin_reads: list[str] = []
        self.page.on(
            "request", lambda r: admin_reads.append(r.url) if "/api/admin/" in r.url else None
        )
        me = self.sign_in()
        owner = self.user("pi")
        project = owned_project(self.service, owner, "lab")
        self.service.add_member(browser(owner), project.id, me, "member")
        self.make_ready(project.id)
        self.open_connect()
        why = self.page.locator("#connect-no-profile")
        why.get_by_text("doesn’t offer its connection settings in the Console yet").wait_for()
        self.assertEqual(why.get_attribute("data-reason"), "unpublished")
        # A member is told to ask the operator, never what the operator would set (#372),
        # and no page load asks an admin-only route.
        why.get_by_text("Ask your operator to publish them").wait_for()
        self.page.locator("#connect-needs-controller").get_by_text(
            "once your operator publishes"
        ).wait_for()
        self.assertEqual(self.page.locator("#connect-operator").count(), 0)
        self.assertNotIn("NEST_CONSOLE_", self.page.locator("#main").inner_text())
        self.assertEqual(admin_reads, [])
        # A platform admin is told which settings publish one; only they know the values here.
        self.identities.grant_platform_role(me, **OPS)
        self.open_connect()
        self.assertEqual(why.get_by_text("Ask your operator").count(), 0)
        operator = self.page.locator("#connect-operator")
        operator.get_by_text("For the operator").click()
        self.assertIn(
            "NEST_CONSOLE_CONTROLLER_ADDRESS=<host:port>\nNEST_CONSOLE_CONTROLLER_TLS=<true|false>",
            operator.locator("code").inner_text(),
        )
        self.assertEqual(self.offered(), self.SETUP_ONLY)
        self.assertEqual(
            self.command("Connection settings and sign-in").splitlines(),
            [
                f"export NEST_AUTH_URL={self.base}",
                "uv run nest login",
                "uv run nest auth status --check",
            ],
        )
        self.page.locator("#connect-needs-controller").wait_for()
        self.assert_clean()

    # Main (#118): its own sign-in origin, no hosted profile. The answer is the server's own
    # `connect_payload` for Main's origin, around this backend's real eligibility.

    def serve_main_origin(self, connect: ConsoleConnectConfig):
        # Whether the server would give the caller the operator settings: an active platform
        # admin. This backend serves a profile, so its own answer can't say; tests set it.
        self.main_operator = False

        def answer(route):
            response = route.fetch()
            if response.status != 200:  # signed out, refused: the server's own answer
                route.fulfill(response=response)
                return
            body = response.json()
            projects = body["eligibility"]["projects"] if body["eligibility"]["evaluated"] else None
            route.fulfill(
                json=connect_payload(connect, MAIN_AUTH_URL, projects, operator=self.main_operator)
            )

        self.page.route("**/api/connect", answer)

    def test_main_with_its_gateway_published_runs_an_eligible_project(self):
        self.serve_main_origin(ConsoleConnectConfig(MAIN_GRPC_ADDRESS, True))
        me = self.sign_in()
        owner = self.user("pi")
        project = owned_project(self.service, owner, "lab")
        self.service.add_member(browser(owner), project.id, me, "member")
        self.make_ready(project.id)
        self.open_connect()
        self.page.get_by_text("Public gateway:").wait_for()
        self.assert_runnable_for(project.id)
        self.assertEqual(
            self.command("Connection settings and sign-in").splitlines(),
            [
                f"export NEST_AUTH_URL={MAIN_AUTH_URL}",
                f"export NEST_CONTROLLER_ADDRESS={MAIN_GRPC_ADDRESS}",
                "export NEST_CONTROLLER_TLS=true",
                "uv run nest login",
                "uv run nest auth status --check",
            ],
        )
        self.assertEqual(self.page.locator("#connect-no-profile").count(), 0)
        # Never Release's names on Main.
        text = self.page.locator("#main").inner_text()
        self.assertNotIn("grpc.nest.cerulean.works", text)
        self.assertNotIn("NEST_PROFILE", text)
        self.page.screenshot(
            path=os.path.join(_evidence(), "console-connect-main.png"), full_page=True
        )
        self.assert_clean()

    def test_main_without_its_gateway_tells_the_operator_the_exact_setting(self):
        self.serve_main_origin(ConsoleConnectConfig())
        me = self.sign_in()
        owner = self.user("pi")
        project = owned_project(self.service, owner, "lab")
        self.service.add_member(browser(owner), project.id, me, "member")
        self.make_ready(project.id)
        self.open_connect()
        # A member gets no operator box: only a platform admin is told the setting.
        self.page.locator("#connect-no-profile").get_by_text("Ask your operator").wait_for()
        self.assertEqual(self.page.locator("#connect-operator").count(), 0)
        self.assertNotIn(MAIN_GRPC_ADDRESS, self.page.locator("#main").inner_text())
        self.identities.grant_platform_role(me, **OPS)
        self.main_operator = True
        self.open_connect()
        operator = self.page.locator("#connect-operator")
        operator.get_by_text("For the operator").click()
        self.assertEqual(
            operator.locator("code").inner_text(),
            f"NEST_CONSOLE_CONTROLLER_ADDRESS={MAIN_GRPC_ADDRESS}\nNEST_CONSOLE_CONTROLLER_TLS=true",
        )
        self.page.locator("#connect-needs-controller").wait_for()
        self.assertEqual(self.offered(), self.SETUP_ONLY)
        self.assertNotIn("grpc.nest.cerulean.works", self.page.locator("#main").inner_text())
        self.assert_clean()

    def test_an_unapproved_pilot_user_is_told_why_not_unpublished(self):
        # With the SDK's hosted default off (before v0.1.0a5, or rolled back).
        with mock.patch("nest.config.HOSTED_PROFILE_DEFAULT", False):
            payload = connect_payload(
                ConsoleConnectConfig(hosted_profile="pilot"), HOSTED_AUTH_URL, None
            )

        def answer(route):
            route.fulfill(json=payload)

        self.page.route("**/api/connect", answer)
        self.sign_in()
        self.open_connect()
        why = self.page.locator("#connect-no-profile")
        why.get_by_text("your account isn’t in it yet").wait_for()
        self.assertEqual(self.page.locator("#connect-operator").count(), 0)
        self.page.locator("#connect-needs-controller").get_by_text(
            "adds you to the hosted pilot"
        ).wait_for()
        self.assert_clean()

    def test_refused_connection_settings_say_so(self):
        self.page.route(
            "**/api/connect",
            lambda route: route.fulfill(status=403, json={"error": "forbidden"}),
        )
        self.sign_in()
        self.open_connect()
        self.page.locator("#connect-unavailable").get_by_text(
            "isn’t allowed to read the connection settings"
        ).wait_for()

    def test_no_sign_in_export_where_the_cli_default_names_this_nest(self):
        # On Cerulean-hosted Nest the server sends no `NEST_AUTH_URL` line (null).
        def hosted(route):
            answer = route.fetch().json()
            answer.update(auth_export=None, profiles=[])
            route.fulfill(json=answer)

        self.page.route("**/api/connect", hosted)
        self.sign_in()
        self.open_connect()
        self.assertEqual(
            self.command("Connection settings and sign-in").splitlines(),
            ["uv run nest login", "uv run nest auth status --check"],
        )
        self.assert_clean()

    # Where the server offers the hosted gateway (the hosted sign-in origin, an approved
    # pilot or the default), the page starts on it; the private network stays a choice.

    def serve_hosted_origin(self, *, pilot_approved: bool, hosted_default: bool = False):
        """Answers `/api/connect` with the profiles the hosted sign-in origin offers,
        by default as with the SDK's hosted default off (the pilot)."""
        connect = ConsoleConnectConfig(
            "nest-controller-release.tail8e5ba1.ts.net:50051", False, hosted_profile="pilot"
        )
        with mock.patch("nest.config.HOSTED_PROFILE_DEFAULT", hosted_default):
            profiles = connection_profiles(connect, HOSTED_AUTH_URL, pilot_approved=pilot_approved)

        def answer(route):
            body = route.fetch().json()
            body["profiles"] = profiles
            route.fulfill(json=body)

        self.page.route("**/api/connect", answer)

    def test_an_approved_pilot_starts_on_the_hosted_gateway(self):
        self.serve_hosted_origin(pilot_approved=True)
        self.sign_in()
        self.open_connect()
        choice = self.page.locator('input[name="profile"]')
        self.assertEqual([c.get_attribute("value") for c in choice.all()], ["private", "hosted"])
        self.assertTrue(choice.and_(self.page.locator('[value="hosted"]')).is_checked())
        self.assertEqual(
            self.command("Connection settings and sign-in").splitlines(),
            ["export NEST_PROFILE=hosted", "uv run nest login", "uv run nest auth status --check"],
        )
        # The private network is still offered, and choosing it gives its settings.
        choice.and_(self.page.locator('[value="private"]')).check()
        settings = self.command("Connection settings and sign-in")
        self.assertIn("export NEST_CONTROLLER_TLS=false", settings)
        self.assertNotIn("NEST_PROFILE", settings)
        self.assert_clean()

    def test_the_hosted_default_needs_no_setting(self):
        # v0.1.0a5 (#221): an approved pilot User starts on the zero-env hosted path.
        self.serve_hosted_origin(pilot_approved=True, hosted_default=True)
        self.sign_in()
        self.open_connect()
        choice = self.page.locator('input[name="profile"]')
        self.assertEqual([c.get_attribute("value") for c in choice.all()], ["private", "hosted"])
        self.assertTrue(choice.and_(self.page.locator('[value="hosted"]')).is_checked())
        self.page.get_by_text("It is the SDK's default: no setting is needed.").wait_for()
        self.page.get_by_role("heading", name="2. Sign in", exact=True).wait_for()
        self.page.get_by_text("connects to Cerulean-hosted Nest by default").wait_for()
        self.assertEqual(
            self.command("Connection settings and sign-in").splitlines(),
            ["uv run nest login", "uv run nest auth status --check"],
        )
        # The private network stays a choice, with its own settings.
        choice.and_(self.page.locator('[value="private"]')).check()
        settings = self.command("Connection settings and sign-in")
        self.assertIn("export NEST_CONTROLLER_TLS=false", settings)
        self.page.get_by_role(
            "heading", name="2. Connect and sign in (each new terminal)"
        ).wait_for()
        self.assert_clean()

    def test_an_unapproved_user_is_offered_only_the_private_network(self):
        self.check_unapproved(hosted_default=False)

    def test_the_hosted_default_is_not_shown_outside_the_pilot_cohort(self):
        # v0.1.0a5 (#221): the H09 approval covers the trusted pilot cohort only, so
        # an unapproved User's Connect page is the same with the default on.
        self.check_unapproved(hosted_default=True)

    def check_unapproved(self, *, hosted_default: bool):
        self.serve_hosted_origin(pilot_approved=False, hosted_default=hosted_default)
        self.sign_in()
        self.open_connect()
        self.page.get_by_text("Private network:").wait_for()
        self.assertEqual(self.page.locator('input[name="profile"]').count(), 0)
        settings = self.command("Connection settings and sign-in")
        self.assertIn("export NEST_CONTROLLER_TLS=false", settings)
        self.assertNotIn("NEST_PROFILE", settings)
        self.assert_clean()

    def test_an_ineligible_project_offers_no_selection_or_run_commands(self):
        me = self.sign_in()
        owner = self.user("pi")
        a = owned_project(self.service, owner, "alpha")
        b = owned_project(self.service, owner, "beta")
        for p in (a, b):
            self.service.add_member(browser(owner), p.id, me, "member")
        self.make_ready(a.id)  # B is never approved
        self.open_connect()
        self.assert_runnable_for(a.id)
        self.choose(b.id)
        self.page.get_by_text("beta can’t run on this Controller yet.").wait_for()
        self.assert_not_runnable("The commands to choose and run appear here once")
        # The page keeps the Project the user chose; it never switches to A by itself.
        self.assertEqual(self.picked(self.picker), str(b.id))
        self.choose(a.id)
        self.assert_runnable_for(a.id)
        self.assert_clean()

    def test_revoked_eligibility_removes_runnable_commands(self):
        me = self.sign_in()
        owner = self.user("pi")
        project = owned_project(self.service, owner, "lab")
        self.service.add_member(browser(owner), project.id, me, "member")
        self.make_ready(project.id)
        self.open_connect()
        self.assert_runnable_for(project.id)
        self.platforms.revoke_project(self.nano.id, project.id, **OPS)
        self.open_connect()
        self.assert_not_runnable("The commands to choose and run appear here once")
        self.assert_clean()

    def test_unknown_eligibility_offers_no_runnable_commands(self):
        server = self.http.server
        assert server is not None
        server.eligibility = None  # the Controller cannot evaluate eligibility
        me = self.sign_in()
        owner = self.user("pi")
        project = owned_project(self.service, owner, "lab")
        self.service.add_member(browser(owner), project.id, me, "member")
        self.open_connect()
        self.assert_not_runnable("couldn’t confirm that lab can run")
        self.assert_clean()

    def test_without_a_project_no_runnable_commands_are_offered(self):
        self.sign_in()
        self.open_connect()
        self.page.get_by_text("You aren’t in any Project yet").first.wait_for()
        self.assert_not_runnable("Join a Project")
        self.assert_clean()

    def test_run_command_is_bound_to_the_chosen_project_despite_overrides(self):
        me = self.sign_in()
        owner = self.user("pi")
        first = owned_project(self.service, owner, "alpha")
        second = owned_project(self.service, owner, "beta")
        for p in (first, second):
            self.service.add_member(browser(owner), p.id, me, "member")
            self.make_ready(p.id)
        self.open_connect()
        self.choose(second.id)
        self.page.get_by_text("beta can run on this Controller.").wait_for()
        self.assert_runnable_for(second.id)
        self.page.get_by_text("Saves this Project for this Controller").wait_for()
        run = self.copy("Run the example")
        self.assertEqual(run, f"NEST_PROJECT_ID={second.id} uv run python main.py")
        settings = self.command("Connection settings and sign-in").splitlines()
        exports = [line for line in settings if line.startswith("export ")]

        # In a real POSIX shell, with the other Project both saved for this account and
        # exported as NEST_PROJECT_ID, the copied command still runs in the chosen one.
        with tempfile.TemporaryDirectory() as home:
            prefs = os.path.join(home, "prefs.json")
            env = {k: v for k, v in os.environ.items() if not k.startswith("NEST_")}
            env["NEST_PREFERENCES_FILE"] = prefs
            exported = (shlex.split(e.removeprefix("export "))[0].split("=", 1) for e in exports)
            saved = load_client_config({**env, **dict(exported)})
            key = project_selection.preference_key(saved, me)
            assert key is not None
            project_selection.PreferenceStore(prefs).set(key, str(first.id))
            probe = (
                "from nest.config import load_client_config\n"
                "from nest import project_selection as s\n"
                f"c = s.select_project(load_client_config(), None, 'token', {str(me)!r},"
                " interactive=False)\n"
                "print(c.project_id, c.source)\n"
            )
            program = f"{shlex.quote(sys.executable)} -c {shlex.quote(probe)}"
            script = "\n".join(
                [
                    *exports,
                    f"export NEST_PROJECT_ID={first.id}",
                    run.removesuffix("uv run python main.py") + program,
                ]
            )
            self.assertTrue(run.endswith(" uv run python main.py"))
            done = subprocess.run(
                ["sh", "-c", script], env=env, capture_output=True, text=True, check=True
            )
            # Nothing global was changed: the saved choice is still the other Project.
            self.assertEqual(project_selection.PreferenceStore(prefs).get(key), str(first.id))
        self.assertEqual(done.stdout.split(), [str(second.id), "NEST_PROJECT_ID"])
        self.assert_clean()


class ConsoleProjectCreationTests(_AdminBrowserBase):
    """Creating a Project starts under Projects (#144), for platform administrators only: the
    same form and the same privileged API as before, which the server still decides."""

    provider_policy = ProviderPolicy("database", "nano")

    def created(self, name: str) -> list[tuple[uuid.UUID, str | None, str | None]]:
        """Each `project_created` record for Projects named `name`: id, actor, reason."""
        return self.conn.execute(
            "SELECT p.id, e.actor_user_id::text, e.reason FROM projects p "
            "JOIN project_audit_events e ON e.project_id = p.id AND e.event = 'project_created' "
            "WHERE p.name = %s",
            (name,),
        ).fetchall()

    def grants(self, pid) -> int:
        """Every compute grant the Project holds: Platforms, Slurm accounts, approvals."""
        row = self.conn.execute(
            "SELECT (SELECT count(*) FROM hpc_platform_project_grants WHERE project_id = %(p)s)"
            " + (SELECT count(*) FROM project_platform_accounts WHERE project_id = %(p)s)"
            " + (SELECT count(*) FROM provider_project_approvals WHERE project_id = %(p)s)",
            {"p": pid},
        ).fetchone()
        assert row is not None
        return row[0]

    def shown(self, element):
        """Waits until `element` is fully visible (it fades in)."""
        self.page.wait_for_function(
            "e => getComputedStyle(e).opacity === '1'", arg=element.element_handle()
        )

    def fill(self, name: str, owner: str, reason: str):
        self.page.get_by_label("Project name").fill(name)
        self.page.get_by_role("combobox", name="Owner").fill(owner)
        self.page.get_by_role("option", name=re.compile(owner)).click()
        self.page.get_by_label("Reason", exact=True).fill(reason)

    def test_admin_creates_from_projects_for_self_and_another_owner(self):
        me = self.admin_signs_in()
        # Projects, empty: the admin is offered creation, in the header and the empty state.
        self.go("/projects", "Projects")
        self.page.get_by_text("As a platform administrator, you can create one").wait_for()
        self.assertEqual(self.page.get_by_role("link", name="New project").count(), 3)
        # The sidebar's action sits on the Projects heading now, not on Platform's.
        plus = self.nav.get_by_role("link", name="New project")
        self.assertEqual(plus.get_attribute("href"), "#/projects/new")
        self.assertEqual(plus.evaluate("e => getComputedStyle(e).opacity"), "0")
        plus.focus()  # Reached from the keyboard, it shows.
        self.shown(plus)
        self.page.screenshot(path=os.path.join(_evidence(), "console-projects-admin-empty.png"))
        self.page.keyboard.press("Enter")
        self.page.get_by_role("heading", name="New project", level=1).wait_for()
        self.assertTrue(self.page.url.endswith("#/projects/new"), self.page.url)
        self.assertEqual(plus.get_attribute("aria-current"), "page")
        crumbs = self.page.get_by_role("navigation", name="Breadcrumbs")
        self.assertEqual(crumbs.get_by_role("link").all_inner_texts(), ["Projects"])
        self.assertIn("gives nobody compute access", self.page.locator("main").inner_text())
        # Cancel returns to Projects; nothing is created.
        self.page.get_by_role("link", name="Cancel").click()
        self.page.get_by_role("heading", name="Projects", level=1).wait_for()

        # The command menu opens the same page.
        self.page.keyboard.press("ControlOrMeta+k")
        menu = self.page.get_by_role("dialog")
        menu.get_by_role("combobox").fill("new project")
        self.page.keyboard.press("Enter")
        self.page.get_by_role("heading", name="New project", level=1).wait_for()
        # A refresh keeps the page.
        self.page.reload()
        self.page.get_by_role("heading", name="New project", level=1).wait_for()

        # For themself: they're its Owner, it's in their Projects, and it can't run yet.
        self.fill("mine", "Test Researcher", "my own lab")
        self.page.get_by_role("button", name="Create project").click()
        self.page.get_by_role("heading", name="mine", level=1).wait_for()
        self.note("Created mine. You’re its Owner.")
        self.page.locator("main").get_by_text("You’re its Owner.").wait_for()
        [(mine, actor, why)] = self.created("mine")
        self.assertEqual((actor, why), (str(me), "my own lab"))
        self.assertEqual(self.role(mine, me), "owner")
        self.assertEqual(self.grants(mine), 0)
        self.assertEqual(set(self.checklist().values()), {False})
        self.nav.get_by_role("link", name="mine").wait_for()
        self.page.reload()
        self.page.get_by_role("heading", name="mine", level=1).wait_for()
        self.page.get_by_role("link", name="Open it in your Projects").click()
        self.page.get_by_role("heading", name="Members", level=1).wait_for()

        # From Platform > All projects, for someone else: Cancel goes back there.
        self.nav.get_by_role("link", name="All projects").click()
        self.page.get_by_role("heading", name="All projects", level=1).wait_for()
        self.header().get_by_role("link", name="New project").click()
        self.page.get_by_role("heading", name="New project", level=1).wait_for()
        self.page.get_by_role("link", name="Cancel").click()
        self.page.get_by_role("heading", name="All projects", level=1).wait_for()
        self.header().get_by_role("link", name="New project").click()
        self.fill("theirs", "future owner", "onboard theirs")
        self.page.get_by_role("button", name="Create project").click()
        self.page.get_by_role("heading", name="theirs", level=1).wait_for()
        self.note("Created theirs for future owner. You aren’t a member")
        self.page.get_by_text("You aren’t a member, so it isn’t in your Projects.").wait_for()
        [(theirs, actor, why)] = self.created("theirs")
        self.assertEqual((actor, why), (str(me), "onboard theirs"))
        self.assertEqual(self.role(theirs, self.owner), "owner")
        self.assertIsNone(self.role(theirs, me))
        self.assertEqual(self.grants(theirs), 0)
        # It isn't shown as one of theirs: not in the sidebar, nor on Projects.
        self.go("/projects", "Projects")
        table = self.page.get_by_role("table", name="Projects you’re a member of")
        table.get_by_role("link", name="mine").wait_for()
        self.assertEqual(table.get_by_role("link", name="theirs").count(), 0)
        # With Projects listed, the header still offers creation; the empty state is gone.
        self.header().get_by_role("link", name="New project").wait_for()
        self.assertEqual(self.page.get_by_text("You aren’t in any Project yet").count(), 0)
        self.assertEqual(self.nav.get_by_role("link", name="theirs").count(), 0)
        # Exactly one Project, and one creation record, per confirmed action.
        self.assertEqual(self.conn.execute("SELECT count(*) FROM projects").fetchone(), (2,))
        self.assertEqual(self.posted.count("/api/admin/projects"), 2)
        self.assert_clean()

    def test_the_action_is_shown_where_nothing_hovers(self):
        self.admin_signs_in()
        # A touch screen wide enough for the sidebar: the action can't wait for a hover.
        browser = self.context.browser
        assert browser is not None
        touch = browser.new_context(storage_state=self.context.storage_state(), has_touch=True)
        self.addCleanup(touch.close)
        page = touch.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"{self.base}/console#/projects")
        page.get_by_role("heading", name="Projects", level=1).wait_for()
        self.assertTrue(page.evaluate("matchMedia('(pointer: coarse)').matches"))
        plus = page.get_by_role("navigation", name="Main").get_by_role("link", name="New project")
        self.assertEqual(plus.evaluate("e => getComputedStyle(e).opacity"), "1")
        self.assertEqual(errors, [])
        self.assert_clean()

    def test_the_old_address_opens_the_new_page(self):
        self.admin_signs_in()
        self.page.goto(f"{self.base}/console#/admin/new")
        self.page.get_by_role("heading", name="New project", level=1).wait_for()
        self.page.wait_for_url(re.compile(r"#/projects/new$"))
        self.assert_clean()

    def test_members_are_offered_no_creation_and_cannot_create(self):
        me = self.sign_in()
        # No Project: they are told whom to ask; there is no action anywhere.
        self.go("/projects", "Projects")
        self.page.get_by_text("Ask a platform administrator to create one for you").wait_for()
        self.assertEqual(self.page.get_by_role("link", name="New project").count(), 0)
        self.page.keyboard.press("ControlOrMeta+k")
        menu = self.page.get_by_role("dialog")
        menu.get_by_role("combobox").fill("project")
        menu.get_by_role("option", name=re.compile("Your projects")).wait_for()
        self.assertEqual(menu.get_by_role("option", name=re.compile("New project")).count(), 0)
        self.page.keyboard.press("Escape")
        # An Owner of one, too.
        owned_project(self.service, me, "own")
        self.page.reload()
        self.page.get_by_role("table", name="Projects you’re a member of").wait_for()
        self.assertEqual(self.page.get_by_role("link", name="New project").count(), 0)
        # Opened directly, at the new address or the old one, the page offers no form.
        for route in ("/projects/new", "/admin/new"):
            self.page.goto(f"{self.base}/console#{route}")
            self.page.get_by_role(
                "heading", name="Only platform administrators can create Projects"
            ).wait_for()
            self.assertEqual(self.page.get_by_label("Project name").count(), 0)
        # And the server refuses the request itself.
        answer = self.page.evaluate(
            """async (owner) => {
                const r = await fetch('/api/admin/projects', {
                    method: 'POST', credentials: 'same-origin',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({name: 'sneaky', owner_user_id: owner, reason: 'x'})});
                return [r.status, await r.json()];
            }""",
            str(me),
        )
        self.assertEqual(answer, [403, {"error": "forbidden", "reason": "platform_admin_required"}])
        self.assertEqual(self.created("sneaky"), [])
        self.assert_clean()

    def test_an_admin_revoked_while_creating_is_refused(self):
        me = self.admin_signs_in()
        self.go("/projects/new", "New project")
        self.fill("late", "future owner", "too late")
        self.page.wait_for_load_state("networkidle")
        self.identities.revoke_platform_role(me, **OPS)
        self.page.get_by_role("button", name="Create project").click()
        self.page.get_by_role(
            "heading", name="Only platform administrators can create Projects"
        ).wait_for()
        self.assertEqual(self.nav.get_by_role("link", name="New project").count(), 0)
        self.assertEqual(self.nav.get_by_role("link", name="All projects").count(), 0)
        self.assertEqual(self.created("late"), [])
        self.assert_clean()

    def test_the_action_is_found_on_a_phone(self):
        self.admin_signs_in()
        self.page.set_viewport_size({"width": 360, "height": 740})
        self.go("/projects", "Projects")
        self.page.get_by_role("button", name="Show sidebar").click()
        plus = self.page.get_by_role("navigation", name="Main").get_by_role(
            "link", name="New project"
        )
        # Nothing hovers on a phone: in the drawer the action is always shown.
        self.shown(plus)
        plus.click()
        self.page.get_by_role("heading", name="New project", level=1).wait_for()
        self.assertLessEqual(
            self.page.evaluate(
                "document.documentElement.scrollWidth - document.documentElement.clientWidth"
            ),
            0,
        )
        # After the drawer's closing animation, so the evidence shows the page as people see it.
        self.page.evaluate(
            "Promise.all(document.getAnimations().map((a) => a.finished.catch(() => null)))"
        )
        self.page.screenshot(
            path=os.path.join(_evidence(), "console-new-project-mobile.png"), full_page=True
        )
        self.assert_clean()


class ConsoleConnectConfigTests(unittest.TestCase):
    """`NEST_CONSOLE_*`: operator-set, shell-safe, and never a way around the SDK's rules."""

    def load(self, origin="https://nest.example.com", **extra):
        return load_controller_config(
            {
                "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
                "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
                "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
                "NEST_GOOGLE_REDIRECT_URL": f"{origin}/auth/google/callback",
                **extra,
            }
        ).google

    def problems(self, **extra) -> str:
        with self.assertRaises(ConfigError) as caught:
            self.load(**extra)
        return str(caught.exception)

    def test_defaults_offer_nothing(self):
        google = self.load()
        assert google is not None
        self.assertEqual(google.console, ConsoleConnectConfig())
        self.assertEqual(google.summary()["console"]["hosted_profile"], "off")

    def test_main_accepts_its_own_public_gateway(self):
        # The settings the Console tells Main's operator to set (missing_profile) start.
        google = self.load(
            MAIN_AUTH_URL,
            NEST_CONSOLE_CONTROLLER_ADDRESS=MAIN_GRPC_ADDRESS,
            NEST_CONSOLE_CONTROLLER_TLS="true",
        )
        assert google is not None
        self.assertEqual(google.console, ConsoleConnectConfig(MAIN_GRPC_ADDRESS, True))

    def test_private_address_needs_an_explicit_transport(self):
        google = self.load(
            NEST_CONSOLE_CONTROLLER_ADDRESS="controller.example.org:50051",
            NEST_CONSOLE_CONTROLLER_TLS="true",
        )
        assert google is not None
        self.assertEqual(google.console.controller_address, "controller.example.org:50051")
        self.assertIn(
            "explicit NEST_CONSOLE_CONTROLLER_TLS",
            self.problems(NEST_CONSOLE_CONTROLLER_ADDRESS="controller.example.org:50051"),
        )
        self.assertIn(
            "needs NEST_CONSOLE_CONTROLLER_ADDRESS",
            self.problems(NEST_CONSOLE_CONTROLLER_TLS="false"),
        )

    def test_values_that_could_inject_into_a_shell_are_refused(self):
        for address in (
            "host;rm -rf ~:50051",
            "$(id):50051",
            "host:50051 extra",
            "host",
            "host:0",
            "`x`:1",
            "https://host:443",
        ):
            self.assertIn(
                "must be the Controller's host:port",
                self.problems(
                    NEST_CONSOLE_CONTROLLER_ADDRESS=address, NEST_CONSOLE_CONTROLLER_TLS="true"
                ),
                address,
            )
        self.assertIn(
            "NEST_CONSOLE_HOSTED_PROFILE must be one of off, pilot",
            self.problems(NEST_CONSOLE_HOSTED_PROFILE="on"),
        )

    def test_hosted_rules_match_the_sdk(self):
        # The hosted profile is offered only by the hosted sign-in origin.
        self.assertIn(
            "this Nest signs in at https://nest.example.com",
            self.problems(NEST_CONSOLE_HOSTED_PROFILE="pilot"),
        )
        google = self.load(origin=HOSTED_AUTH_URL, NEST_CONSOLE_HOSTED_PROFILE="pilot")
        assert google is not None
        self.assertEqual(google.console.hosted_profile, "pilot")
        # The gateway is the hosted profile, not a private address.
        self.assertIn(
            "names the hosted public gateway",
            self.problems(
                NEST_CONSOLE_CONTROLLER_ADDRESS="grpc.nest.cerulean.works:443",
                NEST_CONSOLE_CONTROLLER_TLS="true",
            ),
        )
        # The hosted session never goes in plaintext to a non-hosted address...
        self.assertIn(
            "only over TLS",
            self.problems(
                origin=HOSTED_AUTH_URL,
                NEST_CONSOLE_CONTROLLER_ADDRESS="staging.example.org:50051",
                NEST_CONSOLE_CONTROLLER_TLS="false",
            ),
        )
        # ...but each deployment's own Tailnet path stays available...
        google = self.load(
            origin=HOSTED_AUTH_URL,
            NEST_CONSOLE_CONTROLLER_ADDRESS="nest-controller-release.tail8e5ba1.ts.net:50051",
            NEST_CONSOLE_CONTROLLER_TLS="false",
        )
        assert google is not None
        self.assertFalse(google.console.controller_tls)
        # ...and the other deployment's is refused, over TLS or not (review of #122).
        for tls in ("false", "true"):
            self.assertIn(
                "Main deployment's Controller",
                self.problems(
                    origin=HOSTED_AUTH_URL,
                    NEST_CONSOLE_CONTROLLER_ADDRESS="nest-controller.tail8e5ba1.ts.net:50051",
                    NEST_CONSOLE_CONTROLLER_TLS=tls,
                ),
            )

    def test_settings_need_google_sign_in(self):
        with self.assertRaises(ConfigError) as caught:
            load_controller_config({"NEST_CONSOLE_HOSTED_PROFILE": "pilot"})
        self.assertIn(
            "NEST_CONSOLE_HOSTED_PROFILE needs NEST_GOOGLE_CLIENT_ID", str(caught.exception)
        )
