"""Canonical Web/Auth origin migration and hosted pilot visibility (#96).

A. The auth listener at its canonical origin (`NEST_GOOGLE_REDIRECT_URL`) and the
   earlier origins it still answers (`NEST_AUTH_LEGACY_ORIGINS`): browser pages
   redirect by `GET` only, to the exact canonical origin; Google's callback is
   never forwarded; a legacy origin's session cookies are never accepted for the
   API or refreshed, but logout still revokes; CLI JSON routes keep working there
   for older clients, with an approval link on the origin they called.
C. The per-User hosted pilot cohort: default deny, operator managed and audited,
   revocable, read on every request, visibility only.

The SDK side of B (the new default origin, the legacy origin's session binding
and the retired plaintext address) is in `test_hosted_defaults.py` and
`test_hosted_profile.py`.
"""

import io
import json
import os
import socket
import unittest
import urllib.error
import urllib.request
import uuid
from contextlib import redirect_stderr, redirect_stdout
from types import ModuleType
from typing import ClassVar
from unittest import mock

import psycopg
from fake_oidc import CLIENT_ID, CLIENT_SECRET
from test_authz import _Base
from test_console import OPS, _ConsoleBase, settings_of

import nest.auth.console as auth_console
from nest import config as nest_config
from nest.audit import AuditLog
from nest.auth.console import connect_payload, connection_profiles
from nest.config import (
    HOSTED_AUTH_URL,
    LEGACY_HOSTED_AUTH_URLS,
    MAIN_TAILNET_ADDRESS,
    RELEASE_TAILNET_ADDRESS,
    ConfigError,
    ConsoleConnectConfig,
    HostedDeployment,
    load_client_config,
    load_controller_config,
)
from nest.db import DatabaseError, HostedPilotStore, UserNotFoundError
from nest.db import cli as db_cli

LEGACY = "https://auth.example.org"
TAILNET = RELEASE_TAILNET_ADDRESS
MAIN_TAILNET = MAIN_TAILNET_ADDRESS


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class LegacyOriginTests(_ConsoleBase):
    """A. One listener, its canonical origin and one earlier origin."""

    console_env: ClassVar[dict[str, str]] = {"NEST_AUTH_LEGACY_ORIGINS": LEGACY + "/"}

    def send(self, method, path, *, host=None, cookie=None, headers=None, body=None):
        sent = dict(headers or {})
        if host is not None:
            sent["Host"] = host
        if cookie is not None:
            sent["Cookie"] = cookie
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            sent.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=sent)
        try:
            with _OPENER.open(request, timeout=10) as response:
                return response.status, response.headers, response.read().decode()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.headers, exc.read().decode()

    def legacy(self, method, path, **kwargs):
        return self.send(method, path, host="auth.example.org", **kwargs)

    def cookie(self, user):
        from nest.auth import INSECURE_SESSION_COOKIE

        return f"{INSECURE_SESSION_COOKIE}={self.token(user)}"

    def test_root_leads_to_the_console(self):
        status, headers, _ = self.send("GET", "/")
        self.assertEqual((status, headers["Location"]), (303, "/console"))
        status, headers, _ = self.legacy("GET", "/")
        self.assertEqual((status, headers["Location"]), (303, self.base + "/console"))

    def test_legacy_browser_pages_redirect_to_the_exact_canonical_origin(self):
        cases = {
            "/console": "/console",
            "/console/console.js": "/console/console.js",
            # The token of an invitation link is in its fragment, which the
            # browser keeps across the redirect and the server never sees.
            "/invitations/accept": "/invitations/accept",
            "/auth/cli/approve?code=bcdf-ghjk": "/auth/cli/approve?code=BCDF-GHJK",
            # Anything but a valid user code is dropped, never passed on.
            "/auth/cli/approve?code=https://evil.example": "/auth/cli/approve",
            "/auth/google/login?next=console": "/auth/google/login?next=console",
            "/auth/google/login?next=https://evil.example": "/auth/google/login",
            "/auth/google/login?cli_code=BCDF-GHJK&next=x": "/auth/google/login?cli_code=BCDF-GHJK",
        }
        for path, target in cases.items():
            with self.subTest(path=path):
                status, headers, _ = self.legacy("GET", path)
                self.assertEqual(status, 303)
                self.assertEqual(headers["Location"], self.base + target)
                self.assertIsNone(headers.get("Set-Cookie"))
        # The same pages on the canonical origin are served as before.
        self.assertEqual(self.send("GET", "/console")[0], 200)

    def test_legacy_callback_is_never_forwarded_or_completed(self):
        status, headers, body = self.legacy("GET", "/auth/google/callback?code=c&state=s")
        self.assertEqual(status, 410)
        self.assertIsNone(headers.get("Location"))
        self.assertIn("Sign in again", body)
        cookies = headers.get_all("Set-Cookie") or []
        # Only the sign-in cookie is cleared; no session is set.
        self.assertEqual(len(cookies), 1)
        self.assertIn("Max-Age=0", cookies[0])

    def test_legacy_session_cookies_are_never_accepted_or_refreshed(self):
        user = self.user("someone")
        cookie = self.cookie(user)
        for method, path in (
            ("GET", "/api/projects"),
            ("GET", "/api/connect"),
            ("GET", "/auth/session"),
        ):
            with self.subTest(path=path):
                status, _, text = self.legacy(method, path, cookie=cookie)
                self.assertEqual(status, 410)
                self.assertEqual(json.loads(text), {"error": "legacy_origin", "origin": self.base})
        same = {"Origin": LEGACY, "Sec-Fetch-Site": "same-origin"}
        status, headers, text = self.legacy(
            "POST", "/auth/session/refresh", cookie=cookie, headers=same, body={}
        )
        self.assertEqual((status, json.loads(text)["error"]), (410, "legacy_origin"))
        self.assertTrue(all("Max-Age=0" in c for c in headers.get_all("Set-Cookie") or []))
        for path in ("/api/projects", "/auth/cli/approve", "/invitations/accept"):
            with self.subTest(path=path):
                self.assertEqual(
                    self.legacy("POST", path, cookie=cookie, headers=same, body={})[0], 410
                )
        # The same cookie on the canonical origin still works: nothing was revoked.
        self.assertEqual(self.send("GET", "/api/projects", cookie=cookie)[0], 200)

    def test_legacy_logout_revokes_but_only_from_that_origin(self):
        user = self.user("someone")
        cookie = self.cookie(user)
        # A canonical-origin page cannot drive the legacy host's logout, nor evil.
        for origin in (self.base, "https://evil.example"):
            with self.subTest(origin=origin):
                status, _, _ = self.legacy(
                    "POST",
                    "/auth/session/logout",
                    cookie=cookie,
                    headers={"Origin": origin, "Sec-Fetch-Site": "same-origin"},
                    body={},
                )
                self.assertEqual(status, 403)
        self.assertEqual(self.send("GET", "/api/projects", cookie=cookie)[0], 200)
        status, _, text = self.legacy(
            "POST",
            "/auth/session/logout",
            cookie=cookie,
            headers={"Origin": LEGACY, "Sec-Fetch-Site": "same-origin"},
            body={},
        )
        self.assertEqual((status, json.loads(text)), (200, {"signed_out": True}))
        self.assertEqual(self.send("GET", "/api/projects", cookie=cookie)[0], 401)

    def test_older_clis_keep_working_on_the_legacy_origin(self):
        # The CLI checks that the approval link is on the origin it called: the
        # legacy page then redirects to the canonical one.
        status, _, text = self.legacy("POST", "/auth/cli/start", body={"scope": "jobs:run"})
        self.assertEqual(status, 200, text)
        started = json.loads(text)
        self.assertTrue(started["verification_uri_complete"].startswith(LEGACY + "/auth/cli/"))
        status, headers, _ = self.legacy("GET", started["verification_uri_complete"][len(LEGACY) :])
        self.assertEqual(status, 303)
        self.assertTrue(headers["Location"].startswith(self.base + "/auth/cli/approve?code="))
        # Polling and bearer API calls are answered as on the canonical origin.
        status, _, text = self.legacy(
            "POST", "/auth/cli/token", body={"device_code": started["device_code"]}
        )
        self.assertEqual((status, json.loads(text)["error"]), (400, "authorization_pending"))
        cli = self.token(self.user("cli"), kind="cli", scope="projects:read")
        status, _, _ = self.legacy(
            "GET", "/api/projects", headers={"Authorization": f"Bearer {cli}"}
        )
        self.assertEqual(status, 200)
        status, _, _ = self.legacy(
            "GET", "/auth/cli/session", headers={"Authorization": f"Bearer {cli}"}
        )
        self.assertEqual(status, 200)
        # On the canonical origin the link is canonical.
        status, _, text = self.send("POST", "/auth/cli/start", body={"scope": "jobs:run"})
        self.assertTrue(
            json.loads(text)["verification_uri_complete"].startswith(self.base + "/auth/cli/")
        )

    def raw(self, request: str) -> bytes:
        """Sends one raw request to the legacy host and reads until the server closes."""
        host, port = self.base.removeprefix("http://").split(":")
        with socket.create_connection((host, int(port)), timeout=10) as sock:
            sock.sendall(request.encode())
            chunks = []
            while chunk := sock.recv(65536):
                chunks.append(chunk)
        return b"".join(chunks)

    def pending_sign_ins(self) -> int:
        row = self.conn.execute("SELECT count(*) FROM oidc_login_flows").fetchone()
        assert row is not None
        return row[0]

    def test_an_error_in_a_legacy_handler_is_answered_once_and_never_falls_through(self):
        # Review of #122 (P2): an exception in the legacy branch used to be
        # answered and then routed again with canonical semantics, starting a
        # sign-in on the legacy host. Too many query fields made it raise.
        many = "&".join(f"f{i}=1" for i in range(25))
        for path in (f"/auth/google/login?{many}", f"/auth/cli/approve?{many}"):
            with self.subTest(path=path):
                response = self.raw(
                    f"GET {path} HTTP/1.1\r\nHost: auth.example.org\r\nConnection: close\r\n\r\n"
                )
                self.assertEqual(response.count(b"HTTP/1."), 1, response[:400])
                self.assertTrue(response.startswith(b"HTTP/1.0 303"), response[:200])
                self.assertIn(f"Location: {self.base}{path.split('?')[0]}\r\n".encode(), response)
                self.assertNotIn(b"nest_google_signin=", response)
        self.assertEqual(self.pending_sign_ins(), 0)
        # A failing logout on the legacy host is one 503, not a 503 and a 403.
        user = self.user("someone")
        cookie = self.cookie(user)
        server = self.http.server
        assert server is not None
        identities = type(server.sign_in.identities)
        with mock.patch.object(identities, "revoke_session", side_effect=DatabaseError("down")):
            response = self.raw(
                "POST /auth/session/logout HTTP/1.1\r\nHost: auth.example.org\r\n"
                f"Origin: {LEGACY}\r\nSec-Fetch-Site: same-origin\r\nCookie: {cookie}\r\n"
                "Content-Type: application/json\r\nContent-Length: 2\r\n"
                "Connection: close\r\n\r\n{}"
            )
        self.assertEqual(response.count(b"HTTP/1."), 1, response[:400])
        self.assertTrue(response.startswith(b"HTTP/1.0 503"), response[:200])

    def test_other_hosts_are_served_as_before_and_redirects_stay_on_our_origin(self):
        # A Host that is not listed (a health check, a local proxy) is unchanged.
        self.assertEqual(self.send("GET", "/console", host="localhost")[0], 200)
        # A path that only looks like another origin is never turned into one.
        for path in ("//evil.example/console", "/console/../../evil"):
            with self.subTest(path=path):
                status, headers, _ = self.legacy("GET", path)
                location = headers.get("Location") or ""
                self.assertTrue(status != 303 or location.startswith(self.base + "/"), location)
        # Port-qualified Host values of the legacy origin are recognized.
        status, headers, _ = self.send("GET", "/", host="AUTH.example.org:443")
        self.assertEqual((status, headers["Location"]), (303, self.base + "/console"))


class LegacyOriginSettingsTests(unittest.TestCase):
    """`NEST_AUTH_LEGACY_ORIGINS`: exact https origins, never the canonical one."""

    def load(self, value, origin="https://nest.example.com"):
        return load_controller_config(
            {
                "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
                "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
                "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
                "NEST_GOOGLE_REDIRECT_URL": f"{origin}/auth/google/callback",
                "NEST_AUTH_LEGACY_ORIGINS": value,
            }
        ).google

    def test_valid_and_invalid_values(self):
        google = self.load(
            " https://Auth.Example.org/ , https://old.example.org,https://old.example.org "
        )
        assert google is not None
        self.assertEqual(
            google.legacy_origins, ("https://auth.example.org", "https://old.example.org")
        )
        self.assertEqual(google.summary()["legacy_origins"], list(google.legacy_origins))
        for value, message in (
            ("https://*.example.org", "wildcards"),
            ("http://auth.example.org", "https://"),
            ("https://auth.example.org/path", "no path"),
            ("https://nest.example.com", "must not list"),
            ("https://u:p@auth.example.org", "no credentials"),
            (",".join(f"https://o{i}.example.org" for i in range(5)), "at most 4"),
        ):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, message):
                self.load(value)
        with self.assertRaisesRegex(ConfigError, "needs NEST_GOOGLE_CLIENT_ID"):
            load_controller_config({"NEST_AUTH_LEGACY_ORIGINS": LEGACY})


class ConsoleOriginCopyTests(unittest.TestCase):
    """B. Console copy at the canonical hosted origin and its earlier one."""

    def test_hosted_origin_needs_no_auth_export(self):
        payload = connect_payload(ConsoleConnectConfig(), HOSTED_AUTH_URL, None)
        self.assertIsNone(payload["auth_export"])
        self.assertEqual(
            connect_payload(ConsoleConnectConfig(), "https://nest.example.com", None)[
                "auth_export"
            ],
            "export NEST_AUTH_URL=https://nest.example.com",
        )

    def test_each_deployments_private_profile_is_accepted_by_the_sdk(self):
        # Release's Console offers Release's node, Main's (still at the earlier
        # origin) offers Main's; neither copy names NEST_HOSTED_SESSION_ADDRESS.
        for origin, address in (
            (HOSTED_AUTH_URL, TAILNET),
            (LEGACY_HOSTED_AUTH_URLS[0], MAIN_TAILNET),
        ):
            with self.subTest(origin=origin):
                connect = ConsoleConnectConfig(address, False, hosted_profile="pilot")
                private = connection_profiles(connect, origin, pilot_approved=True)[0]
                settings = settings_of(private)
                self.assertEqual(settings["NEST_AUTH_URL"], origin)
                self.assertNotIn("NEST_HOSTED_SESSION_ADDRESS", settings)
                config = load_client_config(settings)
                self.assertEqual((config.address, config.auth_url), (address, origin))
        # The pilot is offered only on the canonical origin, whose session it sends.
        connect = ConsoleConnectConfig(MAIN_TAILNET, False, hosted_profile="pilot")
        legacy = connection_profiles(connect, LEGACY_HOSTED_AUTH_URLS[0], pilot_approved=True)
        self.assertEqual([p["id"] for p in legacy], ["private"])

    def test_upgrade_before_the_move_still_starts(self):
        # A deployment still signing in at the earlier origin with the pilot on
        # keeps starting after the upgrade; the pilot just is not offered there.
        google = load_controller_config(
            {
                "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
                "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
                "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
                "NEST_GOOGLE_REDIRECT_URL": LEGACY_HOSTED_AUTH_URLS[0] + "/auth/google/callback",
                "NEST_CONSOLE_HOSTED_PROFILE": "pilot",
                "NEST_CONSOLE_CONTROLLER_ADDRESS": MAIN_TAILNET,
                "NEST_CONSOLE_CONTROLLER_TLS": "false",
            }
        ).google
        assert google is not None
        self.assertEqual(google.console.hosted_profile, "pilot")

    def test_retired_address_is_never_offered(self):
        with self.assertRaisesRegex(ConfigError, "is retired"):
            load_controller_config(
                {
                    "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
                    "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
                    "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
                    "NEST_GOOGLE_REDIRECT_URL": HOSTED_AUTH_URL + "/auth/google/callback",
                    "NEST_CONSOLE_CONTROLLER_ADDRESS": "nest.cerulean.works:50051",
                    "NEST_CONSOLE_CONTROLLER_TLS": "false",
                }
            )

    def test_pilot_profile_is_default_deny(self):
        connect = ConsoleConnectConfig(TAILNET, False, hosted_profile="pilot")
        # With the SDK's hosted default off (before v0.1.0a5, or rolled back).
        with mock.patch.object(nest_config, "HOSTED_PROFILE_DEFAULT", False):
            ids = [p["id"] for p in connection_profiles(connect, HOSTED_AUTH_URL)]
            self.assertEqual(ids, ["private"])
            _, hosted = connection_profiles(connect, HOSTED_AUTH_URL, pilot_approved=True)
            self.assertEqual(
                (hosted["status"], hosted["exports"]), ("pilot", ["export NEST_PROFILE=hosted"])
            )
        # Off: never offered, approved or not, default or not.
        off = ConsoleConnectConfig(TAILNET, False)
        self.assertEqual(
            [p["id"] for p in connection_profiles(off, HOSTED_AUTH_URL, pilot_approved=True)],
            ["private"],
        )
        # Since H09 (v0.1.0a5) it is the SDK's default, still shown only to the
        # approved pilot cohort: the approval covers that cohort only.
        self.assertEqual(
            [p["id"] for p in connection_profiles(connect, HOSTED_AUTH_URL)], ["private"]
        )
        _, hosted = connection_profiles(connect, HOSTED_AUTH_URL, pilot_approved=True)
        self.assertEqual((hosted["status"], hosted["exports"]), ("default", []))


class PilotCohortAPITests(_ConsoleBase):
    """C. `/api/connect` offers the hosted pilot only to approved Users.

    The pilot applies while the SDK's hosted default is off: before v0.1.0a5, and
    after a rollback of [`config.HOSTED_PROFILE_DEFAULT`]."""

    hosted_default: ClassVar[bool] = False

    console_env: ClassVar[dict[str, str]] = {
        "NEST_CONSOLE_CONTROLLER_ADDRESS": TAILNET,
        "NEST_CONSOLE_CONTROLLER_TLS": "false",
        "NEST_CONSOLE_HOSTED_PROFILE": "pilot",
    }

    def setUp(self):
        # The fixture serves http://127.0.0.1:port; let that stand for the hosted
        # origin, as the deployment at https://nest.cerulean.works would be.
        self._saved_origin_settings: dict[tuple[ModuleType, str], object] = {
            (nest_config, name): getattr(nest_config, name)
            for name in (
                "HOSTED_AUTH_URL",
                "HOSTED_DEPLOYMENTS",
                "HOSTED_SESSION_ORIGINS",
                "HOSTED_PROFILE_DEFAULT",
            )
        }
        self._saved_origin_settings.update(
            {
                (auth_console, name): getattr(auth_console, name)
                for name in ("HOSTED_AUTH_URL", "HOSTED_SESSION_ORIGINS")
            }
        )
        self.addCleanup(self._restore_origin_settings)
        super().setUp()
        self.pilot = HostedPilotStore(self.db)

    def prepare_listener_origin(self, base: str) -> None:
        release = HostedDeployment("Release", (base,), (TAILNET,), ())
        for module, name, value in (
            (nest_config, "HOSTED_AUTH_URL", base),
            (nest_config, "HOSTED_DEPLOYMENTS", (release,)),
            (nest_config, "HOSTED_SESSION_ORIGINS", (base,)),
            (auth_console, "HOSTED_AUTH_URL", base),
            (auth_console, "HOSTED_SESSION_ORIGINS", (base,)),
            (nest_config, "HOSTED_PROFILE_DEFAULT", self.hosted_default),
        ):
            setattr(module, name, value)

    def _restore_origin_settings(self) -> None:
        for (module, name), value in self._saved_origin_settings.items():
            setattr(module, name, value)

    def profiles(self, user) -> list[str]:
        status, body = self.call("GET", "/api/connect", self.token(user))
        self.assertEqual(status, 200, body)
        return [p["id"] for p in body["profiles"]]

    def test_only_approved_active_users_see_the_pilot_and_revocation_applies_now(self):
        approved, other = self.user("approved"), self.user("other")
        self.assertEqual(self.profiles(approved), ["private"])  # default deny
        self.assertTrue(self.pilot.approve(approved, **OPS))
        self.assertEqual(self.profiles(approved), ["private", "hosted"])
        self.assertEqual(self.profiles(other), ["private"])
        # Visibility only: nothing else in the answer changes.
        _, body = self.call("GET", "/api/connect", self.token(approved))
        self.assertEqual(body["eligibility"], {"evaluated": False, "projects": []})
        self.assertIsNone(body["auth_export"])
        self.assertTrue(self.pilot.revoke(approved, **OPS))
        self.assertEqual(self.profiles(approved), ["private"])
        self.assertTrue(self.pilot.approve(approved, **OPS))
        self.identities.set_user_status(approved, "disabled")
        self.identities.set_user_status(approved, "active")
        self.assertEqual(self.profiles(approved), ["private", "hosted"])
        with mock.patch.object(HostedPilotStore, "is_approved", side_effect=DatabaseError("down")):
            self.assertEqual(self.profiles(approved), ["private"])  # fails closed

    def test_profile_off_hides_it_from_approved_users(self):
        user = self.user("approved")
        self.pilot.approve(user, **OPS)
        server = self.http.server
        assert server is not None
        server.connect = ConsoleConnectConfig(TAILNET, False, hosted_profile="off")
        with mock.patch.object(HostedPilotStore, "is_approved") as asked:
            self.assertEqual(self.profiles(user), ["private"])
        asked.assert_not_called()


class PilotOnlyAPITests(PilotCohortAPITests):
    """`/api/connect` with the hosted pilot as the only profile: why none is offered."""

    console_env: ClassVar[dict[str, str]] = {"NEST_CONSOLE_HOSTED_PROFILE": "pilot"}

    def missing(self, user) -> object:
        status, body = self.call("GET", "/api/connect", self.token(user))
        self.assertEqual(status, 200, body)
        return body["missing_profile"]

    # The cohort tests above assume a private profile too; they run there.
    def test_only_approved_active_users_see_the_pilot_and_revocation_applies_now(self):
        self.skipTest("covered by PilotCohortAPITests")

    def test_profile_off_hides_it_from_approved_users(self):
        self.skipTest("covered by PilotCohortAPITests")

    def test_a_failed_pilot_check_is_not_reported_as_a_refusal(self):
        user = self.user("approved")
        self.assertEqual(
            self.missing(user), {"reason": "pilot_not_approved", "operator_settings": []}
        )
        self.pilot.approve(user, **OPS)
        self.assertEqual(self.profiles(user), ["hosted"])
        self.assertIsNone(self.missing(user))
        with mock.patch.object(HostedPilotStore, "is_approved", side_effect=DatabaseError("down")):
            self.assertEqual(self.profiles(user), [])  # still fails closed
            self.assertEqual(
                self.missing(user), {"reason": "pilot_unavailable", "operator_settings": []}
            )


class HostedDefaultAPITests(PilotCohortAPITests):
    """`/api/connect` with the SDK's hosted default on (v0.1.0a5, #221): the hosted
    profile is the default and needs no setting, and the Console still shows it only
    to the approved pilot cohort (the cohort tests above run here too)."""

    hosted_default: ClassVar[bool] = True

    def test_both_cohorts_under_the_default(self):
        approved, other = self.user("approved"), self.user("unapproved")
        self.pilot.approve(approved, **OPS)
        _, before = self.call("GET", "/api/connect", self.token(other))
        with mock.patch("nest.config.HOSTED_PROFILE_DEFAULT", False):
            _, rolled_back = self.call("GET", "/api/connect", self.token(other))
        # Not approved: exactly the answer the Console gave before the switch.
        self.assertEqual(before, rolled_back)
        self.assertEqual([p["id"] for p in before["profiles"]], ["private"])
        # Approved: the hosted profile as the default, with nothing to set.
        status, body = self.call("GET", "/api/connect", self.token(approved))
        self.assertEqual(status, 200, body)
        private, hosted = body["profiles"]
        self.assertEqual(private["id"], "private")  # the Tailnet path stays offered
        self.assertEqual(
            (hosted["id"], hosted["status"], hosted["settings"], hosted["exports"]),
            ("hosted", "default", [], []),
        )
        self.assertIn("no setting is needed", hosted["summary"])
        self.assertIsNone(body["missing_profile"])
        self.assertIsNone(body["auth_export"])
        # NEST_CONSOLE_INSTALL_REF is unchanged by the switch.
        self.assertIn("@main", body["install"])


class HostedPilotStoreTests(_Base):
    """C. The cohort table: operator managed, audited, revocable, never deleted."""

    def setUp(self):
        super().setUp()
        self.pilot = HostedPilotStore(self.db)

    def test_approve_revoke_and_audit(self):
        user = self.user("pilot")
        self.assertFalse(self.pilot.is_approved(user))
        self.assertIsNone(self.pilot.get(user))
        self.assertTrue(self.pilot.approve(user, **OPS))
        self.assertFalse(self.pilot.approve(user, **OPS))
        self.assertTrue(self.pilot.is_approved(user))
        self.assertTrue(self.pilot.revoke(user, **OPS))
        self.assertFalse(self.pilot.revoke(user, **OPS))
        record = self.pilot.get(user)
        assert record is not None
        self.assertEqual(record.status, "revoked")
        self.assertFalse(self.pilot.is_approved(user))
        events = [
            (e.event, e.actor_operator, str(e.target_user_id))
            for e in AuditLog(self.db).events(limit=10)
            if e.event.startswith("hosted_pilot.")
        ]
        self.assertEqual(
            events,
            [
                ("hosted_pilot.access.revoked", OPS["operator"], str(user)),
                ("hosted_pilot.access.granted", OPS["operator"], str(user)),
            ],
        )
        self.assertEqual([a.user_id for a in self.pilot.list_access(status="revoked")], [user])

    def test_disabled_and_unknown_users(self):
        user = self.user("pilot")
        self.pilot.approve(user, **OPS)
        self.identities.set_user_status(user, "disabled")
        self.assertFalse(self.pilot.is_approved(user))
        with self.assertRaises(UserNotFoundError):
            self.pilot.approve(user, **OPS)
        # A disabled User may still be revoked.
        self.assertTrue(self.pilot.revoke(user, **OPS))
        with self.assertRaises(UserNotFoundError):
            self.pilot.revoke(uuid.uuid4(), **OPS)
        with self.assertRaises(ValueError):
            self.pilot.approve(user, operator="", reason="x")

    def test_database_refuses_unnamed_changes_and_deletion(self):
        user = self.user("pilot")
        with self.assertRaises(psycopg.errors.InsufficientPrivilege), self.conn.transaction():
            self.conn.execute(
                "INSERT INTO hosted_pilot_access (user_id, status) VALUES (%s, 'approved')",
                (user,),
            )
        self.pilot.approve(user, **OPS)
        with (
            self.assertRaises(psycopg.errors.IntegrityConstraintViolation),
            self.conn.transaction(),
        ):
            self.conn.execute("DELETE FROM hosted_pilot_access WHERE user_id = %s", (user,))
        with self.assertRaises(psycopg.errors.InsufficientPrivilege), self.conn.transaction():
            self.conn.execute(
                "UPDATE hosted_pilot_access SET status = 'revoked' WHERE user_id = %s", (user,)
            )
        self.assertTrue(self.pilot.is_approved(user))

    def test_nest_db_pilot_commands(self):
        user = self.user("pilot")
        env = {"NEST_DATABASE_URL": self.url}

        def run(*argv) -> tuple[int, str, str]:
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
                code = db_cli.main(list(argv))
            return code, out.getvalue(), err.getvalue()

        change = ("--operator", "ops", "--reason", "pilot cohort")
        code, out, _ = run("pilot", "approve", "--user-id", str(user), *change)
        self.assertEqual(code, 0, out)
        self.assertIn("may now see the hosted pilot profile", out)
        self.assertEqual(run("pilot", "approve", "--user-id", str(user), *change)[0], 1)
        code, out, _ = run("pilot", "list")
        self.assertEqual(code, 0)
        self.assertIn(f"user={user} status=approved", out)
        self.assertEqual(run("pilot", "revoke", "--user-id", str(user), *change)[0], 0)
        self.assertFalse(self.pilot.is_approved(user))
        # A change must name the operator and the reason.
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run("pilot", "approve", "--user-id", str(user))


class ConsoleInstallRefTests(unittest.TestCase):
    """G6(d): a Release deployment's Console offers its tag, a Main one `@main`."""

    def load(self, **extra):
        return load_controller_config(
            {
                "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
                "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
                "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
                "NEST_GOOGLE_REDIRECT_URL": "https://nest.example.com/auth/google/callback",
                **extra,
            }
        ).google

    def test_default_is_main_and_a_tag_is_offered_as_set(self):
        google = self.load()
        assert google is not None
        self.assertEqual(
            connect_payload(google.console, "https://nest.example.com", None)["install"],
            "uv add 'cerulean-nest @ git+https://github.com/cerulean-works/nest@main'",
        )
        google = self.load(NEST_CONSOLE_INSTALL_REF="v0.1.0a5")
        assert google is not None
        self.assertEqual(google.console.summary()["install_ref"], "v0.1.0a5")
        self.assertEqual(
            connect_payload(google.console, "https://nest.example.com", None)["install"],
            "uv add 'nest @ git+https://github.com/cerulean-works/nest@v0.1.0a5'",
        )
        # A tag released to PyPI installs from there.
        google = self.load(NEST_CONSOLE_INSTALL_REF="v0.1.0a6")
        assert google is not None
        self.assertEqual(
            connect_payload(google.console, "https://nest.example.com", None)["install"],
            "uv add cerulean-nest==0.1.0a6",
        )

    def test_the_build_revision_pins_the_install_unless_a_tag_is_set(self):
        # #395: NEST_BUILD_REVISION (set by the image build) replaces `@main`; a release
        # tag still wins, for the Release deployment.
        revision = "0123456789abcdef0123456789abcdef01234567"
        google = self.load(NEST_BUILD_REVISION=revision)
        assert google is not None
        self.assertEqual(google.console.summary()["build_revision"], revision)
        payload = connect_payload(google.console, "https://nest.example.com", None)
        self.assertEqual(
            payload["install"],
            f"uv add 'cerulean-nest @ git+https://github.com/cerulean-works/nest@{revision}'",
        )
        self.assertEqual(
            (payload["install_ref"], payload["build_revision"]), ("revision", revision)
        )
        google = self.load(NEST_BUILD_REVISION=revision, NEST_CONSOLE_INSTALL_REF="v0.1.0a5")
        assert google is not None
        payload = connect_payload(google.console, "https://nest.example.com", None)
        self.assertIn("nest@v0.1.0a5'", str(payload["install"]))
        self.assertEqual((payload["install_ref"], payload["build_revision"]), ("tag", revision))
        google = self.load(NEST_BUILD_REVISION="")
        assert google is not None
        payload = connect_payload(google.console, "https://nest.example.com", None)
        self.assertEqual((payload["install_ref"], payload["build_revision"]), ("main", None))
        self.assertIn("nest@main'", str(payload["install"]))

    def test_the_images_release_tag_is_the_default_install_ref(self):
        # #424: a tagged image shows its tag with no setting; an untagged one `main`;
        # an invalid record falls back to `main`; the file and env values win.
        revision = "0123456789abcdef0123456789abcdef01234567"
        for extra, ref, source in (
            ({"NEST_BUILD_TAG": "v0.1.0b1"}, "v0.1.0b1", "tag"),
            ({"NEST_BUILD_TAG": ""}, "main", "main"),
            ({}, "main", "main"),
            ({"NEST_BUILD_TAG": "$(id)"}, "main", "main"),
            ({"NEST_BUILD_TAG": "dev"}, "main", "main"),
            (
                {"NEST_BUILD_TAG": "v0.1.0b1", "NEST_CONSOLE_INSTALL_REF": "v0.1.0b2"},
                "v0.1.0b2",
                "tag",
            ),
            ({"NEST_BUILD_TAG": "v0.1.0b1", "NEST_CONSOLE_INSTALL_REF": "main"}, "main", "main"),
        ):
            with self.subTest(extra=extra):
                google = self.load(**extra)
                assert google is not None
                self.assertEqual(google.console.install_ref, ref)
                payload = connect_payload(google.console, "https://nest.example.com", None)
                self.assertEqual(payload["install_ref"], source)
        google = self.load(NEST_BUILD_TAG="v0.1.0b1", NEST_BUILD_REVISION=revision)
        assert google is not None
        self.assertEqual(google.console.install_pin, "v0.1.0b1")

    def test_the_release_channel_derives_the_install_ref_from_the_version(self):
        # #424: `release` + a release version -> `v<version>`; `main` -> `main`; a
        # `.dev`/local/post version warns and keeps the revision pin; the tag record
        # and an explicit ref still come first.
        def ref(version, **extra):
            with mock.patch("nest.__version__", version, create=True):
                google = self.load(**extra)
            assert google is not None
            return google.console.install_ref

        release = {"NEST_BUILD_CHANNEL": "release"}
        self.assertEqual(ref("0.1.0b1", **release), "v0.1.0b1")
        self.assertEqual(ref("0.1.0", **release), "v0.1.0")
        self.assertEqual(ref("0.1.0rc2", **release), "v0.1.0rc2")
        self.assertEqual(ref("0.1.0b1", NEST_BUILD_CHANNEL="main"), "main")
        self.assertEqual(ref("0.1.0b1"), "main")
        self.assertEqual(ref("0.1.0b1", NEST_BUILD_CHANNEL="staging"), "main")
        # A recorded tag counts on `release` only when it is this build's version.
        self.assertEqual(ref("0.1.0b1", NEST_BUILD_TAG="v0.1.0b1", **release), "v0.1.0b1")
        self.assertEqual(ref("0.1.0b1", NEST_BUILD_TAG="v0.1.0a5", **release), "v0.1.0b1")
        self.assertEqual(ref("0.1.0b2.dev3", NEST_BUILD_TAG="v0.1.0a5", **release), "main")
        self.assertEqual(ref("0.1.0b1", NEST_BUILD_TAG="v0.1.0a5"), "v0.1.0a5")
        self.assertEqual(ref("0.1.0b1", NEST_CONSOLE_INSTALL_REF="v0.1.0a9", **release), "v0.1.0a9")
        self.assertEqual(ref("0.1.0b1", NEST_CONSOLE_INSTALL_REF="main", **release), "main")
        for bad in ("0.1.0b2.dev3", "0.1.0b1+local", "0.1.0.post1", "0+unknown", "1.0"):
            with self.subTest(version=bad), self.assertLogs("nest.config", "WARNING") as logs:
                self.assertEqual(ref(bad, **release), "main")
            self.assertIn("not a release", logs.output[0])

    def test_anything_but_a_full_commit_is_refused_as_the_build_revision(self):
        for revision in ("0123456", "0123456789ABCDEF0123456789ABCDEF01234567", "main", "$(id)"):
            with (
                self.subTest(revision=revision),
                self.assertRaisesRegex(ConfigError, "NEST_BUILD_REVISION"),
            ):
                self.load(NEST_BUILD_REVISION=revision)

    def test_the_build_revision_needs_no_sign_in(self):
        # Every image records it, including one without Google sign-in.
        config = load_controller_config({"NEST_BUILD_REVISION": "0" * 40})
        self.assertIsNone(config.google)

    def test_anything_but_main_or_a_release_tag_is_refused(self):
        for ref in ("dev", "v0.1", "v0.1.0a5;id", "$(id)", "../main", "v0.1.0-a5"):
            with self.subTest(ref=ref), self.assertRaisesRegex(ConfigError, "INSTALL_REF"):
                self.load(NEST_CONSOLE_INSTALL_REF=ref)
