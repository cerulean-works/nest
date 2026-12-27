"""The stored login when several programs use it at once (#509), with real processes
and a fake Nest that, like the real one, takes a refresh secret sent twice for a
stolen one and ends the login.

On POSIX the processes lock with `flock` and with a stand-in for Windows' `msvcrt`;
on Windows with the real `msvcrt`, where a file that is open elsewhere really cannot
be replaced. CI runs this file and `test_file_lock.py` there too."""

import contextlib
import io
import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from test_file_lock import LOCKS, FakeMsvcrt, use_lock

from nest import cli as nest_cli
from nest import file_lock
from nest import login as nest_login
from nest.config import CLIAuthConfig
from nest.login import CredentialsBusyError, CredentialStore, NestSession
from nest.login_notice import NoticeStore

OTHER = "https://other.example.com"
PLATFORM = {"id": str(uuid.UUID(int=1)), "slug": "example", "display_name": "Example"}


class FakeNest:
    """One login: its current refresh secret, every earlier one, and the requests."""

    def __init__(self):
        self.user = str(uuid.uuid4())
        self.secrets = ["refresh-0-" + "r" * 40]
        self.revoked: str | None = None
        self.refreshes = 0
        self.logouts: list[str] = []
        self.delay = 0.0
        self.lock = threading.Lock()
        nest = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                self.answer(200, {"platforms": [PLATFORM]})

            def do_POST(self):
                length = int(self.headers["Content-Length"])
                secret = json.loads(self.rfile.read(length)).get("refresh_token")
                answer = nest.logout if self.path == nest_login.LOGOUT_PATH else nest.refresh
                self.answer(*answer(secret))

            def answer(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def session(self, *, usable: bool) -> dict:
        now = datetime.now(UTC)
        return {
            "user_id": self.user,
            "session_id": str(uuid.uuid4()),
            "scope": "jobs:run",
            "access_token": f"access-{len(self.secrets)}-" + "a" * 40,
            "refresh_token": self.secrets[-1],
            "access_expires_at": (now + timedelta(minutes=15 if usable else -1)).isoformat(),
            "refresh_expires_at": (now + timedelta(days=30)).isoformat(),
            "session_expires_at": (now + timedelta(days=30)).isoformat(),
        }

    def refresh(self, secret: str) -> tuple[int, dict]:
        time.sleep(self.delay)
        with self.lock:
            self.refreshes += 1
            if self.revoked is None and secret == self.secrets[-1]:
                self.secrets.append(f"refresh-{len(self.secrets)}-" + "r" * 40)
                return 200, self.session(usable=True)
            if self.revoked is None and secret in self.secrets:
                self.revoked = "refresh_reuse"
            return 401, {"error": "unauthenticated"}

    def logout(self, secret: str) -> tuple[int, dict]:
        with self.lock:
            self.logouts.append(secret)
            known = secret in self.secrets
            if known and self.revoked is None:
                self.revoked = "logout"
            return 200, {"signed_out": known}


def _config(url: str, path: str) -> CLIAuthConfig:
    return CLIAuthConfig(url=url, credentials_file=path, url_source="NEST_AUTH_URL")


def _ensure(lock: str, url: str, path: str, barrier, results) -> None:
    use_lock(lock)
    barrier.wait(60)
    results.put(nest_login.ensure_session(_config(url, path), interactive=False).refresh_token)


def _hold_lock(lock: str, path: str, held) -> None:
    use_lock(lock)
    with CredentialStore(path).locked():
        held.set()
        time.sleep(120)


def _keep_open(path: str, opened, seconds: float) -> None:
    with open(path):
        opened.set()
        time.sleep(seconds)


def _claim(lock: str, path: str, now: datetime, barrier, results) -> None:
    use_lock(lock)
    read = NoticeStore._read

    def slow_read(store):
        entries = read(store)
        time.sleep(0.5)
        return entries

    with unittest.mock.patch.object(NoticeStore, "_read", slow_read):
        barrier.wait(60)
        results.put(NoticeStore(path).claim(OTHER, now))


def refuse_changes(path: str) -> contextlib.ExitStack:
    """Makes changing `path` fail in this process as on Windows while it is open."""
    stack = contextlib.ExitStack()
    stack.enter_context(unittest.mock.patch.object(file_lock, "WINDOWS", True))
    for name in ("replace", "unlink"):
        real = getattr(os, name)

        def change(source, *args, real=real):
            if path in (source, *args):
                raise PermissionError(13, "Access is denied")
            return real(source, *args)

        stack.enter_context(unittest.mock.patch.object(os, name, change))
    return stack


def cli_with_the_file_open(*argv: str) -> int:
    """Runs `nest` in a process of its own, whose test keeps the file open."""
    nest_login.REPLACE_LIMIT = 0.3
    path = os.environ["NEST_CLI_CREDENTIALS_FILE"]
    with contextlib.nullcontext() if os.name == "nt" else refuse_changes(path):
        return nest_cli.main(list(argv))


class CredentialsLockTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "credentials.json")
        self.context = multiprocessing.get_context("spawn")
        self.nest = FakeNest()
        self.addCleanup(self.nest.close)
        self.config = _config(self.nest.url, self.path)
        self.store = CredentialStore(self.path)
        nest_login._unsaved.clear()
        self.addCleanup(nest_login._unsaved.clear)

    def patch(self, target, **values) -> None:
        patcher = unittest.mock.patch.multiple(target, **values)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sign_in(self, *, usable: bool = False) -> NestSession:
        """Stores the fake's login, and one of another Nest beside it."""
        other = NestSession.from_response(OTHER, self.nest.session(usable=True))
        self.store.save(other)
        session = NestSession.from_response(self.nest.url, self.nest.session(usable=usable))
        self.store.save(session)
        return session

    def ensure(self) -> NestSession:
        return nest_login.ensure_session(self.config, interactive=False)

    def stored(self) -> NestSession | None:
        return self.store.load(self.nest.url)

    def run_nest(self, *argv: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        environment = {"NEST_CLI_CREDENTIALS_FILE": self.path, "NEST_AUTH_URL": self.nest.url}
        with (
            unittest.mock.patch.dict(os.environ, environment),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = nest_cli.main(list(argv))
        self.assertEqual(out.getvalue(), "")
        return code, err.getvalue()

    def process(self, target, *args):
        process = self.context.Process(target=target, args=args)
        process.start()
        self.addCleanup(process.join, 60)
        self.addCleanup(process.kill)
        return process

    def windows_lock(self) -> None:
        """Locks as on Windows in this process, giving up after a moment."""
        self.patch(file_lock, WINDOWS_WAIT_LIMIT=0.5)
        if os.name != "nt":
            self.patch(file_lock, fcntl=None, msvcrt=FakeMsvcrt())

    def lock_is_taken(self) -> None:
        """Another process holds the lock for the rest of the test."""
        self.windows_lock()
        held = self.context.Event()
        self.process(_hold_lock, "msvcrt", self.path, held)
        self.assertTrue(held.wait(60))

    def file_is_open(self) -> contextlib.AbstractContextManager:
        """While this lasts, the credentials file cannot be replaced or deleted."""
        self.patch(nest_login, REPLACE_LIMIT=0.5)
        self.store = CredentialStore(self.path)
        return open(self.path) if os.name == "nt" else refuse_changes(self.path)

    # Refreshing --------------------------------------------------------------

    def test_programs_that_refresh_at_once_send_one_request(self):
        for lock in LOCKS:
            with self.subTest(lock=lock):
                self.sign_in()
                self.nest.refreshes, self.nest.delay = 0, 0.3
                barrier, results = self.context.Barrier(4), self.context.Queue()
                arguments = (lock, self.nest.url, self.path, barrier, results)
                processes = [self.process(_ensure, *arguments) for _ in range(4)]
                secrets = {results.get(timeout=60) for _ in processes}
                self.assertEqual(self.nest.refreshes, 1)
                self.assertEqual(secrets, {self.nest.secrets[-1]})
                self.assertIsNone(self.nest.revoked)
                stored = self.stored()
                assert stored is not None
                self.assertEqual(stored.refresh_token, self.nest.secrets[-1])

    def test_a_killed_program_does_not_block_the_next_refresh(self):
        for lock in LOCKS:
            with self.subTest(lock=lock):
                self.sign_in()
                held = self.context.Event()
                holder = self.process(_hold_lock, lock, self.path, held)
                self.assertTrue(held.wait(60))
                holder.kill()
                holder.join(60)
                barrier, results = self.context.Barrier(1), self.context.Queue()
                self.process(_ensure, lock, self.nest.url, self.path, barrier, results)
                self.assertEqual(results.get(timeout=60), self.nest.secrets[-1])
                self.assertIsNone(self.nest.revoked)

    def test_at_the_limit_nothing_is_refreshed(self):
        session = self.sign_in()
        self.lock_is_taken()
        with self.assertRaisesRegex(CredentialsBusyError, "Try again, or end that command"):
            self.ensure()
        self.assertEqual(self.nest.refreshes, 0)
        self.assertEqual(self.stored(), session)

    def test_at_the_limit_a_usable_access_token_still_works(self):
        session = self.sign_in(usable=True)
        self.lock_is_taken()
        self.assertEqual(self.ensure(), session)
        self.assertEqual(self.nest.refreshes, 0)

    def test_without_any_file_lock_nothing_is_refreshed(self):
        self.patch(file_lock, fcntl=None, msvcrt=None)
        self.sign_in()
        with self.assertRaisesRegex(CredentialsBusyError, "cannot lock .* run nest login"):
            self.ensure()
        self.assertEqual(self.nest.refreshes, 0)
        session = self.sign_in(usable=True)
        self.assertEqual(self.ensure(), session)
        self.assertEqual(self.run_nest("logout"), (0, "Signed out of Nest.\n"))
        self.assertIsNone(self.stored())

    # Replacing the file ------------------------------------------------------

    def test_a_file_open_elsewhere_for_a_moment_is_replaced(self):
        self.sign_in()
        opened = self.context.Event()
        self.process(_keep_open, self.path, opened, 1.0)
        self.assertTrue(opened.wait(60))
        with self.assertNoLogs("nest.login", "WARNING"):
            refreshed = self.ensure()
        self.assertEqual(self.stored(), refreshed)
        self.assertEqual(refreshed.refresh_token, self.nest.secrets[-1])

    def test_a_login_that_cannot_be_saved_is_kept_and_saved_later(self):
        session = self.sign_in()
        other = self.store.load(OTHER)
        with self.file_is_open():
            with self.assertLogs("nest.login", "WARNING") as logs:
                refreshed = self.ensure()
            self.assertIn("you may have to run nest login again", logs.output[0])
            for secret in (refreshed.refresh_token, refreshed.access_token):
                self.assertNotIn(secret, "".join(logs.output))
            self.assertEqual(self.stored(), session)
            # The same program goes on with it, never with the stored, used secret.
            with self.assertNoLogs("nest.login", "WARNING"):
                self.assertEqual(self.ensure(), refreshed)
        self.assertEqual(self.nest.refreshes, 1)
        self.assertEqual(self.ensure(), refreshed)
        self.assertEqual(self.stored(), refreshed)
        self.assertEqual(self.store.load(OTHER), other)
        self.assertIsNone(self.nest.revoked)
        self.assertEqual(nest_login._unsaved, {})

    def platforms(self, stderr, *argv: str) -> subprocess.CompletedProcess:
        """`nest platforms list` in a real process. `stderr` `None` starts it closed."""
        script = (
            "import sys, test_credentials_lock as t; "
            "sys.exit(t.cli_with_the_file_open('platforms', 'list', *sys.argv[1:]))"
        )
        return subprocess.run(
            [sys.executable, "-c", script, *argv],
            env={
                **os.environ,
                "PYTHONPATH": os.path.dirname(os.path.abspath(__file__)),
                "NEST_CLI_CREDENTIALS_FILE": self.path,
                "NEST_AUTH_URL": self.nest.url,
            },
            stdout=subprocess.PIPE,
            stderr=stderr,
            preexec_fn=(lambda: os.close(2)) if stderr is None else None,
            timeout=60,
            check=False,
        )

    def test_the_command_line_says_that_the_login_was_not_saved(self):
        self.sign_in(usable=True)
        quiet = self.platforms(subprocess.PIPE)
        self.assertEqual((quiet.returncode, quiet.stderr), (0, b""))
        warning = (
            "nest: the renewed login could not be saved, because another program has the "
            "credentials file open. You may have to run nest login again."
        )
        for argv in ([], ["--json"]):
            with self.subTest(argv=argv):
                self.sign_in()
                before = self.nest.refreshes
                with open(self.path):
                    result = self.platforms(subprocess.PIPE, *argv)
                self.assertEqual(self.nest.refreshes, before + 1)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stderr.decode().splitlines(), [warning])
                self.assertIn(b"example", result.stdout)
                self.assertNotIn(b"renewed login", result.stdout)

    def test_an_unusable_stderr_changes_neither_stdout_nor_the_exit_status(self):
        self.sign_in(usable=True)
        expected = self.platforms(subprocess.PIPE).stdout
        reader, broken = os.pipe()
        os.close(reader)
        self.addCleanup(os.close, broken)
        cases: dict[str, int | None] = {"broken pipe": broken}
        if os.name == "posix":
            cases["closed"] = None
        if os.path.exists("/dev/full"):
            full = os.open("/dev/full", os.O_WRONLY)
            self.addCleanup(os.close, full)
            cases["full"] = full
        for name, stderr in cases.items():
            with self.subTest(stderr=name):
                self.sign_in()
                before = self.nest.refreshes
                with open(self.path):
                    result = self.platforms(stderr)
                self.assertEqual(self.nest.refreshes, before + 1)
                self.assertEqual((result.returncode, result.stdout), (0, expected))

    def test_an_unsaved_login_gives_way_to_a_newer_stored_one(self):
        self.sign_in()
        with self.file_is_open(), self.assertLogs("nest.login", "WARNING"):
            self.ensure()
        newer = self.sign_in(usable=True)
        self.assertEqual(self.ensure(), newer)

    def test_a_blocked_read_deletes_nothing(self):
        self.sign_in()
        self.patch(file_lock, WINDOWS=True)
        self.patch(nest_login, READ_LIMIT=0.2)
        real = os.open

        def refuse(path, *args, **kwargs):
            if path == self.path:
                raise PermissionError(13, "Access is denied")
            return real(path, *args, **kwargs)

        with unittest.mock.patch.object(os, "open", refuse):
            code, text = self.run_nest("logout")
        self.assertEqual(code, 1)
        self.assertIn("another program has it open", text)
        self.assertIsNotNone(self.stored())
        self.assertIsNotNone(self.store.load(OTHER))

    # Signing out and in ------------------------------------------------------

    def test_logout_at_the_limit_ends_the_login_and_leaves_the_file(self):
        session = self.sign_in()
        # The other command has refreshed, but not saved yet.
        self.nest.refresh(session.refresh_token)
        self.lock_is_taken()
        with open(self.path) as handle:
            before = handle.read()
        code, text = self.run_nest("logout")
        self.assertEqual(code, 0)
        self.assertIn("Signed out of Nest. The ended login is still in the credentials", text)
        self.assertEqual(self.nest.revoked, "logout")
        with open(self.path) as handle:
            self.assertEqual(handle.read(), before)

    def test_logout_at_the_limit_fails_when_the_login_goes_on(self):
        session = self.sign_in()
        self.lock_is_taken()
        code, text = self.run_nest("logout", "--local")
        self.assertEqual(code, 1)
        self.assertIn("the login is still stored", text)
        self.assertEqual(self.nest.logouts, [])
        self.nest.close()
        with unittest.mock.patch.object(
            nest_login.AuthClient, "request", side_effect=nest_login.NestUnavailableError("down")
        ):
            self.assertEqual(self.run_nest("logout"), (1, text))
        self.assertEqual(self.stored(), session)

    def test_logout_at_the_limit_needs_an_answer_that_the_login_is_over(self):
        self.sign_in()
        self.lock_is_taken()
        over = {"signed_out": False}  # Nest does not know this login.
        for answer, code in (((200, over), 0), ((429, {}), 1), ((200, {}), 1), ((403, over), 1)):
            with (
                self.subTest(answer=answer),
                unittest.mock.patch.object(nest_login.AuthClient, "request", return_value=answer),
            ):
                self.assertEqual(self.run_nest("logout")[0], code)
        self.assertIsNotNone(self.stored())

    def test_logout_with_the_file_open_elsewhere(self):
        self.sign_in()
        with self.file_is_open():
            code, text = self.run_nest("logout", "--local")
            self.assertEqual((code, self.nest.revoked), (1, None))
            self.assertIn("the login is still stored", text)
            self.assertEqual(self.run_nest("logout")[0], 0)
            self.assertEqual(self.nest.revoked, "logout")
        self.assertIsNotNone(self.stored())
        self.assertEqual(self.run_nest("logout"), (0, "Signed out of Nest.\n"))
        self.assertIsNone(self.stored())
        self.assertIsNotNone(self.store.load(OTHER))

    def test_a_new_login_that_cannot_be_stored_is_ended(self):
        old = self.sign_in(usable=True)
        started = {
            "device_code": "d" * 40,
            "user_code": "BCDF-GHJK",
            "verification_uri_complete": f"{self.nest.url}/auth/cli/approve?code=BCDF-GHJK",
            "expires_in": 600,
            "interval": 1,
        }
        new = {**self.nest.session(usable=True), "refresh_token": "new-" + "n" * 40}
        sent = []

        def request(_client, route, payload: dict, *, bearer=None):
            if route == nest_login.LOGOUT_PATH:
                sent.append(payload["refresh_token"])
            return 200, {nest_login.START_PATH: started, nest_login.TOKEN_PATH: new}.get(route, {})

        self.lock_is_taken()
        with (
            unittest.mock.patch.object(nest_login.AuthClient, "request", request),
            self.assertRaises(CredentialsBusyError),
        ):
            nest_login.login(
                self.config, open_browser=False, out=io.StringIO(), sleep=lambda _: None
            )
        # Only the new login ends; the stored one goes on.
        self.assertEqual(sent, [new["refresh_token"]])
        self.assertEqual(self.stored(), old)

    # The reminder ------------------------------------------------------------

    def test_the_reminder_is_claimed_once_and_never_waits(self):
        now = datetime.now(UTC)
        for lock in LOCKS:
            with self.subTest(lock=lock):
                path = f"{self.path}.{lock}.notices.json"
                barrier, results = self.context.Barrier(4), self.context.Queue()
                processes = [
                    self.process(_claim, lock, path, now, barrier, results) for _ in range(4)
                ]
                claims = [results.get(timeout=60) for _ in processes]
                self.assertEqual(claims.count(True), 1, claims)
        self.patch(file_lock, fcntl=None, msvcrt=None)
        self.assertFalse(NoticeStore(self.path + ".notices.json").claim(OTHER, now))


if __name__ == "__main__":
    unittest.main()
