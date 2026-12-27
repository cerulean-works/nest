"""Only Nest's own refusal of a refresh ends the stored login (#511), with a local
server that gives the answers a proxy, a rate limit or a redeployment can give."""

import contextlib
import http.client
import io
import json
import os
import tempfile
import threading
import unittest
import unittest.mock
import uuid
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

from nest import cli as nest_cli
from nest import login as nest_login
from nest.config import CLIAuthConfig
from nest.login import CredentialStore, NestSession, NestUnavailableError, NotSignedInError

REFUSED = {"error": "unauthenticated"}
HTML = "<html>Not Found</html>"


class RefreshRefusalTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "credentials.json")
        self.answer: tuple[int, object, dict[str, str]] = (200, {}, {})
        self.requests: list[str] = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                test.requests.append(self.path)
                self.reply(*test.answer)

            def do_GET(self):
                self.reply(200, HTML, {})

            def reply(self, status, body, headers):
                data = (body if isinstance(body, str) else json.dumps(body)).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.config = CLIAuthConfig(
            url=f"http://127.0.0.1:{server.server_address[1]}",
            credentials_file=self.path,
            url_source="NEST_AUTH_URL",
        )
        nest_login._not_renewed.clear()
        self.addCleanup(nest_login._not_renewed.clear)

    def session(self, seconds: float) -> dict[str, object]:
        """A login whose access token ends in `seconds`: below 30 it is refreshed."""
        now = datetime.now(UTC)
        return {
            "user_id": str(uuid.uuid4()),
            "session_id": str(uuid.uuid4()),
            "scope": "jobs:run",
            "access_token": "access-" + "a" * 40,
            "refresh_token": "refresh-" + "r" * 40,
            "access_expires_at": (now + timedelta(seconds=seconds)).isoformat(),
            "refresh_expires_at": (now + timedelta(days=30)).isoformat(),
            "session_expires_at": (now + timedelta(days=30)).isoformat(),
        }

    def sign_in(self, seconds: float) -> tuple[NestSession, bytes]:
        session = NestSession.from_response(self.config.url, self.session(seconds))
        CredentialStore(self.path).save(session)
        self.requests.clear()
        return session, self.stored()

    def stored(self) -> bytes:
        with open(self.path, "rb") as handle:
            return handle.read()

    def ensure(self) -> NestSession:
        return nest_login.ensure_session(self.config, interactive=False)

    def unclear_answers(self):
        return {
            "rate limit": (429, HTML, {}),
            "no route": (404, HTML, {}),
            "forbidden": (403, {"error": "forbidden"}, {}),
            "timeout": (408, "", {}),
            "redirect to a page": (302, "", {"Location": "/page"}),
            "redirect with the body": (307, "", {"Location": "/page"}),
            "bad request": (400, {"error": "invalid_request"}, {}),
            "refusal with another status": (403, REFUSED, {}),
            "401 from a proxy": (401, HTML, {}),
            "401 with another error": (401, {"error": "proxy"}, {}),
            "401 with a list": (401, ["unauthenticated"], {}),
            "page": (200, HTML, {}),
            "half a session": (200, {**self.session(900), "refresh_token": None}, {}),
            "unavailable": (503, HTML, {}),
        }

    def test_an_unclear_answer_keeps_the_login_and_fails(self):
        for name, answer in self.unclear_answers().items():
            with self.subTest(name):
                _, before = self.sign_in(-1)
                self.answer = answer
                status = 200 if name == "redirect to a page" else answer[0]
                with self.assertRaisesRegex(NestUnavailableError, f"HTTP {status}") as raised:
                    self.ensure()
                self.assertEqual(raised.exception.status, status)
                self.assertEqual(self.stored(), before)
                self.assertEqual(self.requests, [nest_login.REFRESH_PATH])  # No retry.

    def test_with_a_usable_access_token_the_command_goes_on(self):
        for name, answer in self.unclear_answers().items():
            with self.subTest(name):
                session, before = self.sign_in(20)
                self.answer = answer
                self.assertEqual(self.ensure(), session)
                # The secret may be used: this program does not send it again.
                self.assertEqual(self.ensure(), session)
                self.assertEqual(self.requests, [nest_login.REFRESH_PATH])
                self.assertEqual(self.stored(), before)

    def test_without_any_answer_the_login_stays(self):
        session, before = self.sign_in(20)
        unreachable = NestUnavailableError("down")
        with unittest.mock.patch.object(nest_login.AuthClient, "request", side_effect=unreachable):
            self.assertEqual(self.ensure(), session)
            _, before = self.sign_in(-1)
            with self.assertRaisesRegex(NestUnavailableError, "down"):
                self.ensure()
        self.assertEqual(self.stored(), before)

    def test_an_answer_that_breaks_off_keeps_the_login(self):
        """It has a status, but the rest never comes."""
        self.answer = (200, self.session(900), {})
        for error in (TimeoutError("timed out"), http.client.IncompleteRead(b"")):
            for seconds in (-1, 10):
                with (
                    self.subTest(type(error).__name__, seconds=seconds),
                    unittest.mock.patch.object(http.client.HTTPResponse, "read", side_effect=error),
                ):
                    session, before = self.sign_in(seconds)
                    if seconds > 0:
                        self.assertEqual(self.ensure(), session)
                    else:
                        with self.assertRaisesRegex(NestUnavailableError, "broke off"):
                            self.ensure()
                    self.assertEqual(self.stored(), before)
                    self.assertEqual(len(self.requests), 1)

    def test_only_nests_refusal_removes_the_login(self):
        for seconds in (-1, 20):
            with self.subTest(seconds=seconds):
                self.sign_in(seconds)
                self.answer = (401, REFUSED, {})
                with self.assertRaises(NotSignedInError):
                    self.ensure()
                self.assertFalse(os.path.exists(self.path))

    def test_a_login_is_renewed_after_an_unclear_answer(self):
        self.sign_in(-1)
        self.answer = (404, HTML, {})
        with self.assertRaises(NestUnavailableError):
            self.ensure()
        new = self.session(900)
        self.answer = (200, new, {})
        self.assertEqual(str(self.ensure().session_id), new["session_id"])

    def test_retry_after_is_in_the_message_of_a_rate_limit(self):
        later = datetime.now(UTC) + timedelta(seconds=90)
        cases = {
            "30": "in 30 seconds",
            "3600": "in 3600 seconds",
            format_datetime(later, usegmt=True): r"in (8[0-9]|9[01]) seconds",
            "0": "shortly",
            "-5": "shortly",
            "Wed, 21 Oct 2015 07:28:00 GMT": "shortly",
            "soon; rm -rf": "shortly",
            "": "shortly",
        }
        for header, expected in cases.items():
            with self.subTest(header):
                self.sign_in(-1)
                self.answer = (429, "", {"Retry-After": header})
                with self.assertRaisesRegex(NestUnavailableError, f"try again {expected}$"):
                    self.ensure()

    def run_nest(self, *argv: str) -> tuple[int, str]:
        err = io.StringIO()
        environment = {"NEST_CLI_CREDENTIALS_FILE": self.path, "NEST_AUTH_URL": self.config.url}
        with (
            unittest.mock.patch.dict(os.environ, environment),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            code = nest_cli.main(list(argv))
        return code, err.getvalue()

    def test_the_command_line_names_the_status(self):
        _, before = self.sign_in(-1)
        self.answer = (404, HTML, {})
        code, text = self.run_nest("platforms", "list")
        self.assertEqual(code, 3)
        self.assertEqual(
            text,
            f"nest: Nest at {self.config.url} could not renew the login (HTTP 404); "
            "try again shortly\n",
        )
        self.assertEqual(self.stored(), before)

    def test_logout_names_the_status_of_an_unclear_answer(self):
        for status, body in ((404, HTML), (429, ""), (503, HTML), (200, HTML)):
            with self.subTest(status=status):
                self.sign_in(900)
                self.answer = (status, body, {})
                code, text = self.run_nest("logout")
                self.assertEqual(code, 0)
                self.assertIn(f"did not confirm that the session ended (HTTP {status})", text)
                self.assertFalse(os.path.exists(self.path))
        self.sign_in(900)
        self.answer = (200, {"signed_out": True}, {})
        self.assertEqual(self.run_nest("logout"), (0, "Signed out of Nest.\n"))


if __name__ == "__main__":
    unittest.main()
