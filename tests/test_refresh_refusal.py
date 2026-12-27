"""Only Nest's own refusal of a refresh ends the stored login (#511), with a local
server that gives the answers a proxy, a rate limit or a redeployment can give."""

import contextlib
import functools
import http.client
import io
import json
import os
import socket
import tempfile
import threading
import unittest
import unittest.mock
import urllib.request
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

from nest import cli as nest_cli
from nest import login as nest_login
from nest import no_redirect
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
        self.page: tuple[int, object, dict[str, str]] = (200, HTML, {})  # For a GET.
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
                test.requests.append(self.path)
                self.reply(*test.page)

            def reply(self, status, body, headers):
                data = (body if isinstance(body, str) else json.dumps(body)).encode()
                self.send_response(status)
                if "Content-Type" not in headers:
                    kind = "text/html" if isinstance(body, str) else "application/json"
                    self.send_header("Content-Type", kind)
                for name, value in headers.items():
                    self.send_header(name, value)
                if not {"Content-Length", "Transfer-Encoding"} & headers.keys():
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
        nest_login._in_doubt.clear()
        self.addCleanup(nest_login._in_doubt.clear)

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
                status = answer[0]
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

    @contextlib.contextmanager
    def later(self):
        """A minute later: every access token of these tests has expired."""

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(minutes=1)

        with unittest.mock.patch.object(nest_login, "datetime", Later):
            yield

    @contextlib.contextmanager
    def unfinished_answer(self, start: bytes | None):
        """Another server, which answers with `start` and no more, or hangs up at once.
        Yields the requests it got."""
        requests: list[bytes] = []
        connections = []
        server = socket.create_server(("127.0.0.1", 0))
        server.settimeout(0.05)
        done = threading.Event()

        def serve():
            while not done.is_set():
                try:
                    connection, _ = server.accept()
                except TimeoutError:
                    continue
                connection.settimeout(5)
                request = b""
                while not request.endswith(b"}"):
                    request += connection.recv(65536)
                requests.append(request)
                if start is None:
                    connection.close()
                else:
                    connections.append(connection)
                    connection.sendall(start)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.getsockname()[1]}"
        client = functools.partial(nest_login.AuthClient, timeout=0.3)
        try:
            with (
                unittest.mock.patch.object(self, "config", replace(self.config, url=url)),
                unittest.mock.patch.object(nest_login, "AuthClient", client),
            ):
                yield requests
        finally:
            done.set()
            thread.join(10)
            for connection in (*connections, server):
                connection.close()

    def assert_never_sent_again(self, requests: list, seconds: float) -> None:
        """The first refresh of a token that ends in `seconds`, and what follows it."""
        nest_login._in_doubt.clear()
        session, before = self.sign_in(seconds)
        requests.clear()
        if seconds > 0:
            for _ in range(2):
                self.assertEqual(self.ensure(), session)
        else:
            with self.assertRaises(NestUnavailableError):
                self.ensure()
        with self.later():
            for _ in range(2):
                with self.assertRaisesRegex(NestUnavailableError, "Run the command again"):
                    self.ensure()
        self.assertEqual(len(requests), 1)
        self.assertEqual(self.stored(), before)

    def test_without_a_complete_answer_this_program_never_sends_the_secret_again(self):
        """Nest may have used it (ruling 8118786743 on #516)."""
        starts = {
            "no headers": b"",
            "half a body": b'HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{"user_id"',
            "hangs up": None,
        }
        for name, start in starts.items():
            for seconds in (20, -1):
                with self.subTest(name, seconds=seconds), self.unfinished_answer(start) as sent:
                    self.assert_never_sent_again(sent, seconds)
        answers: dict[str, tuple[int, object, dict[str, str]]] = {
            "short": (200, "{", {"Content-Length": "500"}),
            "over the limit": (502, " " * (nest_login._MAX_RESPONSE_BYTES + 1), {}),
            "redirect": (302, "", {"Location": "/page"}),
        }
        for name, answer in answers.items():
            for seconds in (20, -1):
                with self.subTest(name, seconds=seconds):
                    self.answer = answer
                    self.assert_never_sent_again(self.requests, seconds)

    def test_after_ctrl_c_this_program_does_not_send_the_secret_again(self):
        _, before = self.sign_in(-1)
        with (
            unittest.mock.patch.object(no_redirect.opener(), "open", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.ensure()
        with self.assertRaisesRegex(NestUnavailableError, "Run the command again"):
            self.ensure()
        self.assertEqual((self.requests, self.stored()), ([], before))

    def test_after_a_complete_answer_from_something_else_it_refreshes_again(self):
        for status in (429, 404, 502, 504, 200):
            for seconds in (20, -1):
                with self.subTest(status=status, seconds=seconds):
                    self.sign_in(seconds)
                    self.answer = (status, HTML, {})
                    with contextlib.suppress(NestUnavailableError):
                        self.ensure()
                    self.answer = (200, self.session(900), {})
                    with self.later():
                        renewed = self.ensure()
                    self.assertEqual(self.requests, [nest_login.REFRESH_PATH] * 2)
                    self.assertEqual(CredentialStore(self.path).load(self.config.url), renewed)

    def test_without_a_connection_it_refreshes_again(self):
        errors = {
            "refused": ConnectionRefusedError(),
            "no such name": socket.gaierror(),
            "no route": TimeoutError(),
        }
        for name, error in errors.items():
            for seconds in (20, -1):
                with self.subTest(name, seconds=seconds):
                    self.sign_in(seconds)
                    with (
                        unittest.mock.patch.object(socket, "create_connection", side_effect=error),
                        contextlib.suppress(NestUnavailableError),
                    ):
                        self.ensure()
                    self.assertEqual(self.requests, [])
                    self.answer = (200, self.session(900), {})
                    with self.later():
                        self.ensure()
                    self.assertEqual(self.requests, [nest_login.REFRESH_PATH])

    def test_a_newer_login_is_used_after_a_refresh_in_doubt(self):
        """One that another program renewed, or a new `nest login` in this one."""
        for how in ("renewed elsewhere", "nest login"):
            with self.subTest(how):
                self.sign_in(-1)
                self.answer = (302, "", {})
                with self.assertRaises(NestUnavailableError):
                    self.ensure()
                if how == "nest login":
                    newer = self.log_in()
                else:
                    newer = NestSession.from_response(self.config.url, self.session(-1))
                    CredentialStore(self.path).save(newer)
                self.requests.clear()
                self.answer = (200, self.session(900), {})
                with self.later() if how == "nest login" else contextlib.nullcontext():
                    renewed = self.ensure()
                self.assertNotEqual(renewed, newer)
                self.assertEqual(self.requests, [nest_login.REFRESH_PATH])

    def log_in(self) -> NestSession:
        """`nest login`, approved at once, for a login whose access token ends soon."""
        started = {
            "device_code": "d" * 40,
            "user_code": "BCDF-GHJK",
            "verification_uri_complete": f"{self.config.url}/auth/cli/approve?code=BCDF-GHJK",
            "expires_in": 600,
            "interval": 1,
        }
        answers = {
            nest_login.START_PATH: (200, started),
            nest_login.TOKEN_PATH: (200, self.session(50)),
            nest_login.LOGOUT_PATH: (200, {"signed_out": True}),
        }
        with unittest.mock.patch.object(
            nest_login.AuthClient, "request", lambda _client, route, *_a, **_k: answers[route]
        ):
            return nest_login.login(
                self.config, open_browser=False, out=io.StringIO(), sleep=lambda _: None
            )

    def test_a_refusal_must_say_that_it_is_json(self):
        body = json.dumps(REFUSED)
        for kind, refused in (
            ("application/json", True),
            ("Application/JSON; charset=utf-8", True),
            ("text/html", False),
            ("application/problem+json", False),
            ("", False),
        ):
            with self.subTest(kind):
                _, before = self.sign_in(-1)
                self.answer = (401, body, {"Content-Type": kind})
                if refused:
                    with self.assertRaises(NotSignedInError):
                        self.ensure()
                    continue
                with self.assertRaisesRegex(NestUnavailableError, "HTTP 401"):
                    self.ensure()
                self.assertEqual(self.stored(), before)

    def test_an_incomplete_refusal_keeps_the_login(self):
        """Its body reads like Nest's refusal, as far as it goes."""
        json_type = {"Content-Type": "application/json"}
        body = json.dumps(REFUSED)
        chunk = f"{len(body):x}\r\n{body}\r\n"
        chunked = {"Transfer-Encoding": "chunked", **json_type}
        answers: dict[str, tuple[int, object, dict[str, str]]] = {
            "short": (401, body, {"Content-Length": "1000", **json_type}),
            "short session": (200, json.dumps(self.session(900)), {"Content-Length": "5000"}),
            "chunked, cut in a chunk": (401, chunk[:-9], chunked),
            "chunked, without its end": (401, chunk, chunked),
            "one byte over the limit": (
                401,
                body.ljust(nest_login._MAX_RESPONSE_BYTES + 1),
                json_type,
            ),
        }
        for name, answer in answers.items():
            for seconds in (-1, 20):
                with self.subTest(name, seconds=seconds):
                    session, before = self.sign_in(seconds)
                    self.answer = answer
                    if seconds > 0:
                        self.assertEqual(self.ensure(), session)
                    else:
                        with self.assertRaisesRegex(NestUnavailableError, "broke off") as raised:
                            self.ensure()
                        self.assertEqual(raised.exception.status, answer[0])
                    self.assertEqual(self.stored(), before)
                    self.assertEqual(self.requests, [nest_login.REFRESH_PATH])

    def test_a_complete_answer_at_the_limit_or_in_chunks_counts(self):
        body = json.dumps(REFUSED)
        padded = body.ljust(nest_login._MAX_RESPONSE_BYTES)
        chunked = f"{len(body):x}\r\n{body}\r\n0\r\n\r\n"
        for name, text, headers in (
            ("at the limit", padded, {}),
            ("chunked", chunked, {"Transfer-Encoding": "chunked"}),
        ):
            with self.subTest(name):
                self.sign_in(-1)
                self.answer = (401, text, {**headers, "Content-Type": "application/json"})
                with self.assertRaises(NotSignedInError):
                    self.ensure()
                self.assertIsNone(CredentialStore(self.path).load(self.config.url))

    def test_no_redirect_is_followed(self):
        """So another server's answer never counts as Nest's."""
        reached = []

        class Other(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def refuse(self):
                reached.append(self.command)
                data = json.dumps(REFUSED).encode()
                self.send_response(401)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = refuse

        server = HTTPServer(("127.0.0.1", 0), Other)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        location = {"Location": f"http://127.0.0.1:{server.server_address[1]}/"}
        client = nest_login.AuthClient(self.config.url)
        for status in (301, 302, 303, 307, 308):
            self.answer = (status, "", location)
            for seconds in (-1, 20):
                with self.subTest(status=status, seconds=seconds):
                    session, before = self.sign_in(seconds)
                    if seconds > 0:
                        self.assertEqual(self.ensure(), session)
                    else:
                        with self.assertRaisesRegex(NestUnavailableError, f"HTTP {status}"):
                            self.ensure()
                    self.assertEqual(self.stored(), before)
            with (
                self.subTest(status=status, request="GET"),
                unittest.mock.patch.object(self, "page", self.answer),
                self.assertRaisesRegex(NestUnavailableError, f"HTTP {status}"),
            ):
                client.request("/page", bearer="example")
        self.assertEqual(reached, [])

    def test_a_redirect_says_to_check_the_address(self):
        """It names the scheme, host and port of the target, and nothing else of it."""
        url = self.config.url
        cases = {
            "https on the same host": (url.replace("http:", "https:") + "/auth/cli/refresh", True),
            "query and user info": (
                "https://user:hidden@nest.example:8443/a?b=hidden#hidden",
                True,
            ),
            "relative": ("/elsewhere?b=hidden", True),
            "IPv6": ("https://[::1]:8443/hidden", True),
            "another scheme": ("ftp://hidden.example/", False),
            "a bad port": ("https://hidden.example:x/", False),
            "a bad host": ("https://hidden\x1b[31m.example/", False),
            "none": (None, False),
        }
        origins = {
            "https on the same host": url.replace("http:", "https:"),
            "query and user info": "https://nest.example:8443",
            "relative": url,
            "IPv6": "https://[::1]:8443",
        }
        for name, (location, named) in cases.items():
            with self.subTest(name):
                self.answer = (301, "", {"Location": location} if location else {})
                session, _ = self.sign_in(20)
                self.assertEqual(self.ensure(), session)
                self.sign_in(-1)
                code, text = self.run_nest("platforms", "list")
                self.assertEqual(code, 3)
                target = f" to {origins[name]}" if named else ""
                self.assertEqual(
                    text,
                    f"nest: The Nest address {url} answered with a redirect{target} (HTTP 301), "
                    "which is not followed. Check the configured address\n",
                )
                _, text = self.run_nest("logout")
                self.assertIn("(HTTP 301, a redirect: check the configured address)", text)

    def test_requests_keep_the_proxy_and_tls_settings_of_urlopen(self):
        proxy = {"https_proxy": "http://proxy.example:3128", "no_proxy": "localhost"}
        with unittest.mock.patch.dict(os.environ, proxy):
            ours = no_redirect.opener.__wrapped__()
            standard = urllib.request.build_opener()

        def handlers(opener):
            return {
                type(handler).__name__: getattr(handler, "proxies", None)
                for handler in opener.handlers
                if not isinstance(handler, urllib.request.HTTPRedirectHandler)
            }

        self.assertEqual(handlers(ours), handlers(standard))
        self.assertEqual(handlers(ours)["ProxyHandler"]["https"], proxy["https_proxy"])
        self.assertIn("HTTPSHandler", handlers(ours))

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
            "119": "in 119 seconds",
            "3600": "in 60 minutes",
            "7199": "in 120 minutes",
            "90000": "in 25 hours",
            "9999999": "in 116 days",
            "9" * 5000: "in [0-9]+ days",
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
