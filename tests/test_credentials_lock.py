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
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from test_file_lock import LOCKS, FakeMsvcrt, use_lock

from nest import cli as nest_cli
from nest import file_lock, no_redirect
from nest import login as nest_login
from nest.config import CLIAuthConfig
from nest.login import CredentialsBusyError, CredentialStore, NestSession, NotSignedInError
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
        self.sent: list[str] = []
        self.logouts: list[str] = []
        self.delay = 0.0
        self.usable = True  # Whether new access tokens outlive the command.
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
            self.sent.append(secret)
            if self.revoked is None and secret == self.secrets[-1]:
                self.secrets.append(f"refresh-{len(self.secrets)}-" + "r" * 40)
                return 200, self.session(usable=self.usable)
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


def refuse_changes(path: str, held: str | None = None) -> contextlib.ExitStack:
    """Makes changing `path` fail in this process as on Windows while it is open: always,
    or as long as the file `held` exists."""
    stack = contextlib.ExitStack()
    stack.enter_context(unittest.mock.patch.object(file_lock, "WINDOWS", True))
    for name in ("replace", "unlink"):
        real = getattr(os, name)

        def change(source, *args, real=real):
            if path in (source, *args) and (held is None or os.path.exists(held)):
                raise PermissionError(13, "Access is denied")
            return real(source, *args)

        stack.enter_context(unittest.mock.patch.object(os, name, change))
    return stack


def refuse_renewed_files(*, empty: bool = True) -> contextlib.ExitStack:
    """Makes writing a file of a renewed login fail, and with `empty=False` creating
    an empty one too."""
    replace, open_file = os.replace, os.open

    def refuse_replace(source, target):
        if ".next-" in str(target):
            raise OSError(28, "No space left on device")
        replace(source, target)

    def refuse_open(path, flags, *args, **kwargs):
        if ".next-" in str(path) and flags & os.O_CREAT:
            raise OSError(28, "No space left on device")
        return open_file(path, flags, *args, **kwargs)

    stack = contextlib.ExitStack()
    stack.enter_context(unittest.mock.patch.object(os, "replace", refuse_replace))
    if not empty:
        stack.enter_context(unittest.mock.patch.object(os, "open", refuse_open))
    return stack


def disk_full() -> contextlib.AbstractContextManager:
    """Every file written in this process fails; an empty one can still be created."""
    return unittest.mock.patch.object(os, "fsync", side_effect=OSError(28, "No space left"))


def never_delete_renewed_files(path: str) -> contextlib.AbstractContextManager:
    """Says so in a file and then waits to be killed, instead of deleting one."""
    real = os.unlink

    def unlink(name, *args, **kwargs):
        if ".next-" in str(name):
            with open(path + ".deleting", "w"):
                time.sleep(120)
        real(name, *args, **kwargs)

    return unittest.mock.patch.object(os, "unlink", unlink)


def stop_in_write(path: str, count: int) -> contextlib.AbstractContextManager:
    """Stops in the `count`th file it writes, says so in a file and waits to be killed."""
    written = []

    def fsync(_fd):
        written.append(None)
        if len(written) == count:
            with open(path + ".writing", "w"):
                time.sleep(120)

    return unittest.mock.patch.object(os, "fsync", fsync)


def cli_with_the_file_open(*argv: str) -> int:
    """Runs `nest` in a process of its own, whose test keeps the file open."""
    # As in a terminal, also when the tests themselves run with Ctrl-C switched off.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    if os.name == "nt":
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
    nest_login.REPLACE_LIMIT = float(os.environ.get("TEST_REPLACE_LIMIT", "0.3"))
    path = os.environ["NEST_CLI_CREDENTIALS_FILE"]
    with contextlib.ExitStack() as stack:
        if os.name != "nt" and not os.environ.get("TEST_FILE_CLOSED"):
            stack.enter_context(refuse_changes(path, os.environ.get("TEST_HELD_WHILE")))
        if os.environ.get("TEST_NEVER_DELETES"):
            stack.enter_context(never_delete_renewed_files(path))
        if count := os.environ.get("TEST_STOPS_IN_WRITE"):
            stack.enter_context(stop_in_write(path, int(count)))
        if os.environ.get("TEST_NO_RENEWED_FILE"):
            stack.enter_context(refuse_renewed_files())
        if os.environ.get("TEST_NOTHING_WRITABLE"):
            stack.enter_context(disk_full())
            stack.enter_context(refuse_renewed_files(empty=False))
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

    def run_nest(self, *argv: str, stdout: bool = False) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        environment = {"NEST_CLI_CREDENTIALS_FILE": self.path, "NEST_AUTH_URL": self.nest.url}
        with (
            unittest.mock.patch.dict(os.environ, environment),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = nest_cli.main(list(argv))
        if stdout:
            return code, out.getvalue()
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

    def renewed(self) -> list[str]:
        return self.store.renewed_files()

    def newest(self) -> NestSession | None:
        with self.store.locked():
            return self.store.newest(self.nest.url).session

    def renew(self, times: int = 1, *, usable: bool = False) -> list[NestSession]:
        """Refreshes the login `times` times while the credentials file is open."""
        self.nest.usable = usable
        with self.file_is_open(), self.assertNoLogs("nest.login", "WARNING"):
            return [self.ensure() for _ in range(times)]

    def test_processes_go_on_with_a_login_renewed_while_the_file_is_open(self):
        """The case of the review of #510: each command is a process that has ended,
        and released the lock, before the next one starts."""
        old = self.sign_in()
        with open(self.path):
            first = self.platforms(subprocess.PIPE)
            second = self.platforms(subprocess.PIPE)
            for result in (first, second):
                self.assertEqual((result.returncode, result.stderr), (0, b""))
            self.assertEqual(self.nest.refreshes, 1)
            self.assertEqual(self.store.load(self.nest.url), old)
            self.assertEqual(len(self.renewed()), 1)
        self.assertIsNone(self.nest.revoked)
        self.assertEqual(self.platforms(subprocess.PIPE, TEST_FILE_CLOSED="1").returncode, 0)
        self.assertEqual((self.nest.refreshes, self.renewed()), (1, []))
        stored = self.stored()
        assert stored is not None
        self.assertEqual(stored.refresh_token, self.nest.secrets[-1])

    def test_processes_refresh_with_the_newest_secret_while_the_file_is_open(self):
        old = self.sign_in()
        self.nest.usable = False
        with open(self.path):
            for count in range(1, 4):
                result = self.platforms(subprocess.PIPE)
                self.assertEqual((result.returncode, result.stderr), (0, b""))
                self.assertEqual((self.nest.refreshes, self.nest.revoked), (count, None))
                self.assertEqual(len(self.renewed()), count)
            self.assertEqual(self.store.load(self.nest.url), old)
        self.nest.usable = True
        self.assertEqual(self.platforms(subprocess.PIPE, TEST_FILE_CLOSED="1").returncode, 0)
        self.assertEqual((self.nest.refreshes, self.nest.revoked), (4, None))
        stored = self.stored()
        assert stored is not None
        self.assertEqual(stored.refresh_token, self.nest.secrets[-1])
        self.assertEqual(self.renewed(), [])
        self.assertIsNotNone(self.store.load(OTHER))

    def test_a_renewed_file_is_private_and_says_what_it_belongs_to(self):
        old = self.sign_in()
        [new] = self.renew()
        [path] = self.renewed()
        self.assertEqual(path, f"{self.path}.next-{old.session_id}")
        if os.name == "posix":
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path) as handle:
            content = json.load(handle)
        self.assertEqual(content["replaces"], str(old.session_id))
        self.assertEqual(content["auth_url"], self.nest.url)
        self.assertEqual(self.newest(), new)

    def test_a_damaged_renewed_file_stops_refreshing_until_a_new_login(self):
        old = self.sign_in()
        self.renew()
        [path] = self.renewed()
        with open(path) as handle:
            good = json.load(handle)
        loop = {**good, "session": old.to_json()}
        damaged = {
            "empty": "",
            "half": json.dumps(good)[:100],
            "deep": "[" * 60_000,
            "another session": json.dumps({**good, "replaces": str(uuid.uuid4())}),
            "another Nest": json.dumps({**good, "auth_url": OTHER}),
            "loop": json.dumps(loop),
        }
        for name, text in damaged.items():
            with self.subTest(name):
                with open(path, "w") as handle:
                    handle.write(text)
                with self.assertRaisesRegex(NotSignedInError, "next-.*run nest login"):
                    self.ensure()
                self.assertEqual(self.nest.refreshes, 1)
                self.assertTrue(os.path.exists(path))
                # A usable access token needs no secret.
                usable = replace(old, access_expires_at=datetime.now(UTC) + timedelta(minutes=9))
                self.store.save(usable)
                self.assertEqual(self.ensure(), usable)
                self.store.save(old)
        self.assertTrue(self.run_nest("auth", "status", stdout=True)[1])
        # Signing in again repairs it.
        new = self.log_in()
        self.assertEqual((self.ensure(), self.renewed()), (new, []))
        self.assertIsNone(self.nest.revoked)

    if os.name == "posix":  # Defined, not skipped: CI lets no test be skipped on Windows.

        def test_a_link_or_an_exposed_renewed_file_is_not_followed(self):
            self.sign_in()
            self.renew()
            [path] = self.renewed()
            os.chmod(path, 0o644)
            with self.assertRaises(NotSignedInError):
                self.ensure()
            os.chmod(path, 0o600)
            os.rename(path, self.path + ".moved")
            os.symlink(self.path + ".moved", path)
            with self.assertRaises(NotSignedInError):
                self.ensure()
            os.unlink(path)
            os.mkfifo(path, 0o600)
            with self.assertRaises(NotSignedInError):
                self.ensure()
            self.assertEqual(self.nest.refreshes, 1)

    def refuse_open(self, path: str):
        """`path` as Windows shows it while a program opened it without sharing."""
        self.patch(file_lock, WINDOWS=True)
        self.patch(nest_login, READ_LIMIT=0.2)
        real = os.open

        def refuse(name, *args, **kwargs):
            if name == path:
                raise PermissionError(13, "Access is denied")
            return real(name, *args, **kwargs)

        return unittest.mock.patch.object(os, "open", refuse)

    def test_a_renewed_file_in_use_is_busy_and_nothing_after_it_is_deleted(self):
        old = self.sign_in()
        *_, last = self.renew(3)
        files = self.renewed()
        with (
            self.refuse_open(f"{self.path}.next-{old.session_id}"),
            self.assertRaisesRegex(CredentialsBusyError, "Try again"),
        ):
            self.ensure()
        self.assertEqual(self.renewed(), files)
        self.assertEqual((self.newest(), self.nest.refreshes), (last, 3))

    def test_an_unsaved_login_survives_a_renewed_file_in_use(self):
        old = self.sign_in()
        self.renew()
        self.nest.usable = True
        with self.file_is_open(), refuse_renewed_files(), self.assertLogs("nest.login", "WARNING"):
            last = self.ensure()
        with (
            self.refuse_open(f"{self.path}.next-{old.session_id}"),
            self.assertRaises(CredentialsBusyError),
        ):
            self.ensure()
        self.assertEqual((self.ensure(), self.stored()), (last, last))
        self.assertEqual((self.nest.refreshes, self.renewed()), (2, []))

    def test_a_leftover_is_never_used_and_is_deleted_by_the_next_command(self):
        self.sign_in()
        self.renew(2)
        # A command that died after it replaced the file, before it deleted the others.
        with unittest.mock.patch.object(CredentialStore, "clean", return_value=[]):
            newer = self.sign_in(usable=True)
            self.assertEqual(self.ensure(), newer)
            self.assertEqual(len(self.renewed()), 2)
        self.assertEqual((self.ensure(), self.renewed()), (newer, []))

    def test_status_and_the_reminder_read_without_waiting(self):
        old = self.sign_in()
        [new] = self.renew()
        self.assertEqual(self.store.peek(self.nest.url), new)
        self.lock_is_taken()
        self.patch(file_lock, WINDOWS_WAIT_LIMIT=60.0)
        started = time.monotonic()
        self.assertEqual(self.store.peek(self.nest.url), old)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(self.nest.refreshes, 1)

    def test_a_login_that_cannot_be_saved_anywhere_is_kept_and_saved_later(self):
        for empty in (True, False):
            with self.subTest(empty_file=empty):
                session = self.sign_in()
                other = self.store.load(OTHER)
                before = self.nest.refreshes
                with self.file_is_open(), refuse_renewed_files(empty=empty):
                    with self.assertLogs("nest.login", "WARNING") as logs:
                        refreshed = self.ensure()
                    self.assertIn("the next program may need a new sign-in", logs.output[0])
                    for secret in (refreshed.refresh_token, refreshed.access_token):
                        self.assertNotIn(secret, "".join(logs.output))
                    self.assertEqual(self.store.load(self.nest.url), session)
                    self.assertEqual(
                        [os.path.getsize(path) for path in self.renewed()], [0] if empty else []
                    )
                    # The same program goes on with it, never with the used secret.
                    self.assertEqual(self.ensure(), refreshed)
                    if empty:
                        # Another program cannot send that one either.
                        with (
                            unittest.mock.patch.dict(nest_login._unsaved, clear=True),
                            self.assertRaises(NotSignedInError),
                        ):
                            self.ensure()
                self.assertEqual(self.nest.refreshes, before + 1)
                self.assertEqual(self.ensure(), refreshed)
                self.assertEqual(self.stored(), refreshed)
                self.assertEqual(self.store.load(OTHER), other)
                self.assertIsNone(self.nest.revoked)
                self.assertEqual((nest_login._unsaved, self.renewed()), ({}, []))

    def platforms(self, stderr, *argv: str, **env: str) -> subprocess.CompletedProcess:
        """`nest platforms list` in a real process. `stderr` `None` starts it closed."""
        process = self.start_platforms(stderr, *argv, **env)
        out, err = process.communicate(timeout=60)
        return subprocess.CompletedProcess(process.args, process.returncode, out, err)

    def start_platforms(self, stderr, *argv: str, **env: str) -> subprocess.Popen:
        script = (
            "import sys, test_credentials_lock as t; "
            "sys.exit(t.cli_with_the_file_open('platforms', 'list', *sys.argv[1:]))"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", script, *argv],
            env={
                **os.environ,
                "PYTHONPATH": os.path.dirname(os.path.abspath(__file__)),
                "NEST_CLI_CREDENTIALS_FILE": self.path,
                "NEST_AUTH_URL": self.nest.url,
                **env,
            },
            stdout=subprocess.PIPE,
            stderr=stderr,
            preexec_fn=(lambda: os.close(2)) if stderr is None else None,  # noqa: PLW1509
            # For Ctrl-Break, which goes to a whole process group.
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        self.addCleanup(process.wait, 60)
        self.addCleanup(process.kill)
        return process

    def temporary_files(self) -> list[str]:
        names = os.listdir(os.path.dirname(self.path))
        return [name for name in names if ".tmp-" in name]

    def wait_until(self, condition) -> None:
        deadline = time.monotonic() + 30
        while not condition():
            self.assertLess(time.monotonic(), deadline, "waited too long")
            time.sleep(0.02)

    def no_secret_was_sent_twice(self) -> None:
        self.assertIsNone(self.nest.revoked)
        self.assertEqual(len(set(self.nest.sent)), len(self.nest.sent))

    def interrupt(self, process: subprocess.Popen) -> None:
        """Ctrl-C, or on Windows Ctrl-Break, which alone reaches one process group:
        that of the command, never the test runner."""
        process.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)

    def test_a_command_ended_while_it_waits_for_the_file_loses_nothing(self):
        """The second case of the review of #510."""
        for name, end in (("Ctrl-C", self.interrupt), ("kill", subprocess.Popen.kill)):
            with self.subTest(name):
                old = self.sign_in()
                before = self.nest.refreshes
                self.nest.usable = False
                with open(self.path):
                    process = self.start_platforms(subprocess.PIPE, TEST_REPLACE_LIMIT="60")
                    self.wait_until(self.renewed)
                    self.assertIsNone(process.poll())
                    end(process)
                    process.communicate(timeout=30)
                    self.assertNotEqual(process.returncode, 0)
                    self.assertEqual(self.store.load(self.nest.url), old)
                    self.assertEqual(self.nest.refreshes, before + 1)
                self.nest.usable = True
                result = self.platforms(subprocess.PIPE, TEST_FILE_CLOSED="1")
                self.assertEqual((result.returncode, result.stderr), (0, b""))
                self.assertEqual(self.nest.refreshes, before + 2)
                stored = self.stored()
                assert stored is not None
                self.assertEqual(stored.refresh_token, self.nest.secrets[-1])
                self.assertEqual((self.renewed(), self.temporary_files()), ([], []))
                self.no_secret_was_sent_twice()

    def test_a_command_killed_before_it_deletes_the_second_file(self):
        old = self.sign_in()
        self.nest.usable = False
        held = self.path + ".held"
        with open(held, "w"), open(self.path):
            process = self.start_platforms(
                subprocess.PIPE,
                TEST_REPLACE_LIMIT="60",
                TEST_HELD_WHILE=held,
                TEST_NEVER_DELETES="1",
            )
            self.wait_until(self.renewed)
        os.unlink(held)
        self.wait_until(lambda: os.path.exists(self.path + ".deleting"))
        process.kill()
        process.communicate(timeout=30)
        leftover = [f"{self.path}.next-{old.session_id}"]
        self.assertEqual(self.renewed(), leftover)
        stored = self.stored()
        assert stored is not None
        self.assertEqual(stored.refresh_token, self.nest.secrets[-1])
        self.nest.usable = True
        result = self.platforms(subprocess.PIPE, TEST_FILE_CLOSED="1")
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertEqual((self.nest.refreshes, self.renewed()), (2, []))
        self.no_secret_was_sent_twice()

    def ctrl_c(self, *_args, **_kwargs) -> None:
        signal.raise_signal(signal.SIGINT)

    def ensure_interrupted(self) -> None:
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.ensure()
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        finally:
            signal.signal(signal.SIGINT, previous)

    def test_ctrl_c_after_the_answer_waits_for_the_first_write(self):
        real_replace, real_read = os.replace, NestSession.from_response
        for moment in ("answer", "credentials file", "second file", "nothing but empty"):
            with self.subTest(moment):
                old = self.sign_in()
                before = self.nest.refreshes

                def answered(url, data, moment=moment, old=old):
                    session = real_read(url, data)
                    if moment == "answer" and session.session_id != old.session_id:
                        self.ctrl_c()
                    return session

                def change(source, target, moment=moment):
                    second = ".next-" in target
                    if moment != "answer":
                        if second == (moment != "credentials file"):
                            self.ctrl_c()
                        if not second or moment == "nothing but empty":
                            raise OSError(28, "No space left on device")
                    real_replace(source, target)

                with (
                    unittest.mock.patch.object(os, "replace", change),
                    unittest.mock.patch.object(NestSession, "from_response", answered),
                ):
                    self.ensure_interrupted()
                self.assertEqual(self.nest.refreshes, before + 1)
                self.assertEqual(self.temporary_files(), [])
                newest = self.stored() if moment == "answer" else None
                if moment == "nothing but empty":
                    self.assertEqual([os.path.getsize(path) for path in self.renewed()], [0])
                    # This process still has it.
                    self.assertTrue(nest_login.has_unsaved_login())
                    nest_login._unsaved.clear()
                    with self.assertRaises(NotSignedInError):
                        self.ensure()
                    self.assertEqual(self.nest.refreshes, before + 1)
                    continue
                newest = newest or self.newest()
                assert newest is not None
                self.assertEqual(newest.refresh_token, self.nest.secrets[-1])
                self.ensure()
                self.no_secret_was_sent_twice()

    def test_ctrl_c_before_the_answer_takes_effect_at_once(self):
        old = self.sign_in()

        def request(*_args, **_kwargs):
            self.ctrl_c()
            time.sleep(0.01)
            self.fail("the request went on")

        with unittest.mock.patch.object(no_redirect.opener(), "open", request):
            self.ensure_interrupted()
        self.assertEqual((self.stored(), self.renewed()), (old, []))

    def test_another_exception_in_a_write_still_leaves_a_second_file(self):
        """Such as from the handler of another signal."""
        real = os.replace
        for failing in ("credentials file", "second file"):
            with self.subTest(failing):
                self.sign_in()

                def change(source, target, failing=failing):
                    if target == self.path and failing == "second file":
                        raise OSError(28, "No space left on device")
                    if (target == self.path) == (failing == "credentials file"):
                        raise SystemExit(143)
                    real(source, target)

                with (
                    unittest.mock.patch.object(os, "replace", change),
                    self.assertRaises(SystemExit),
                ):
                    self.ensure()
                [path] = self.renewed()
                self.assertEqual(os.path.getsize(path) > 0, failing == "credentials file")
                nest_login._unsaved.clear()

    def test_nothing_waits_before_the_second_file(self):
        """Not even deleting the unfinished file, when that is open elsewhere too."""
        self.sign_in()
        real_unlink, real_sleep = os.unlink, time.sleep
        refused, early = [], []

        def unlink(path, *args, **kwargs):
            if ".tmp-" in str(path) and len(refused) < 3:
                refused.append(path)
                raise PermissionError(13, "Access is denied")
            real_unlink(path, *args, **kwargs)

        def sleep(seconds):
            if seconds and not self.renewed():  # The fake Nest sleeps for 0.
                early.append(seconds)
            real_sleep(seconds)

        with (
            self.file_is_open(),
            unittest.mock.patch.object(os, "unlink", unlink),
            unittest.mock.patch.object(file_lock.time, "sleep", sleep),
        ):
            self.ensure()
        self.assertEqual((len(refused), early), (3, []))
        self.assertEqual(self.temporary_files(), [])

    # Unfinished files --------------------------------------------------------

    def unfinished(self, name: str = "abcd_123", path: str | None = None) -> str:
        """An unfinished file for the credentials file `path`."""
        directory, credentials = os.path.split(path or self.path)
        path = os.path.join(directory, f".{credentials}.tmp-{name}")
        with open(path, "w") as handle:
            handle.write("a secret")
        os.chmod(path, 0o600)
        return path

    def test_a_file_that_a_killed_command_was_writing_is_deleted(self):
        for argv in (["platforms", "list"], ["logout"]):
            with self.subTest(argv=argv):
                self.sign_in()
                before = self.nest.refreshes
                # In the third write: the retry, after the second file is complete.
                with open(self.path):
                    process = self.start_platforms(
                        subprocess.PIPE, TEST_REPLACE_LIMIT="60", TEST_STOPS_IN_WRITE="3"
                    )
                    self.wait_until(lambda: os.path.exists(self.path + ".writing"))
                    process.kill()
                    process.communicate(timeout=30)
                os.unlink(self.path + ".writing")
                [name] = self.temporary_files()
                with open(os.path.join(os.path.dirname(self.path), name)) as handle:
                    self.assertIn(self.nest.secrets[-1], handle.read())
                self.assertEqual(len(self.renewed()), 1)
                if argv == ["logout"]:
                    self.assertEqual(self.run_nest(*argv), (0, "Signed out of Nest.\n"))
                    self.assertEqual(self.nest.revoked, "logout")
                else:
                    result = self.platforms(subprocess.PIPE, TEST_FILE_CLOSED="1")
                    self.assertEqual((result.returncode, result.stderr), (0, b""))
                    self.no_secret_was_sent_twice()
                self.assertEqual((self.temporary_files(), self.renewed()), ([], []))
                self.assertEqual(self.nest.refreshes, before + 1)

    def test_an_interrupted_write_deletes_its_own_file(self):
        """At once, not only through the next command."""
        self.sign_in()
        old = self.stored()
        new = NestSession.from_response(self.nest.url, self.nest.session(usable=True))
        with (
            unittest.mock.patch.object(os, "replace", side_effect=KeyboardInterrupt) as replaced,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.store.save(new)
        replaced.assert_called_once()
        self.assertEqual((self.temporary_files(), self.stored()), ([], old))

    def test_only_unfinished_files_of_this_credentials_file_are_deleted(self):
        self.sign_in(usable=True)
        directory = os.path.dirname(self.path)
        ours = self.unfinished()
        kept = [
            self.unfinished(path=os.path.join(directory, "other.json")),
            self.unfinished(path=os.path.join(directory, "credentialsXjson")),
            self.unfinished("abcd_12"),
            self.unfinished("abcd_1234"),
            self.unfinished("abcd-123"),
            self.unfinished("abcd_123.bak"),
            os.path.join(directory, ".credentials-abcd_123"),  # An earlier version's.
            os.path.join(directory, "credentials.json.tmp-abcd_123"),
            os.path.join(directory, ".credentials.json.tmp-folder_1"),
        ]
        for path in kept[-3:-1]:
            with open(path, "w"):
                pass
        os.mkdir(kept[-1])
        self.ensure()
        self.assertFalse(os.path.exists(ours))
        self.assertEqual([path for path in kept if not os.path.exists(path)], [])
        self.assertEqual(self.run_nest("logout"), (0, "Signed out of Nest.\n"))
        self.assertEqual([path for path in kept if not os.path.exists(path)], [])

    if os.name == "posix":  # Defined, not skipped, as above.

        def test_an_unfinished_file_that_is_a_link_or_of_another_user_stays(self):
            self.sign_in(usable=True)
            target = self.path + ".mine"
            with open(target, "w"):
                pass
            link = f"{os.path.dirname(self.path)}/.credentials.json.tmp-linked_1"
            os.symlink(target, link)
            self.ensure()
            self.assertTrue(os.path.islink(link) and os.path.exists(target))
            path = self.unfinished()
            with (
                self.store.locked(),
                unittest.mock.patch.object(os, "getuid", return_value=os.getuid() + 1),
            ):
                self.unfinished()
                self.assertEqual(self.store.clean_temporary(), [])
                self.assertTrue(os.path.exists(path))

    def test_what_another_credentials_file_is_writing_stays(self):
        """Two files in one directory have two locks."""
        self.sign_in(usable=True)
        other = CredentialStore(os.path.join(os.path.dirname(self.path), "other.json"))
        session = NestSession.from_response(OTHER, self.nest.session(usable=True))
        real = os.replace
        seen = []

        def change(source, target):
            if target == other.path:
                seen.append(self.temporary_files())
                self.ensure()
                self.assertEqual(self.temporary_files(), seen[0])
            real(source, target)

        with unittest.mock.patch.object(os, "replace", change), other.locked():
            other.save(session)
        self.assertEqual([len(names) for names in seen], [1])
        self.assertEqual(other.load(OTHER), session)

    def test_an_unfinished_file_that_cannot_be_deleted_fails_no_command(self):
        session = self.sign_in(usable=True)
        path = self.unfinished()
        self.patch(nest_login, READ_LIMIT=0.2)
        real = os.unlink

        def refuse(name, *args, **kwargs):
            if name == path:
                raise PermissionError(13, "Access is denied")
            real(name, *args, **kwargs)

        with unittest.mock.patch.object(os, "unlink", refuse):
            self.assertEqual(self.ensure(), session)
            code, text = self.run_nest("logout")
        self.assertEqual(code, 0)
        self.assertIn("Signed out of Nest.", text)
        self.assertIn(f"could not delete {path}", text)
        self.assertEqual(self.run_nest("logout"), (0, "Not signed in to Nest.\n"))
        self.assertEqual(self.temporary_files(), [])

    def test_without_the_lock_no_unfinished_file_is_deleted(self):
        session = self.sign_in(usable=True)
        path = self.unfinished()
        with unittest.mock.patch.multiple(file_lock, fcntl=None, msvcrt=None):
            self.assertEqual(self.ensure(), session)
            code, text = self.run_nest("logout")
            self.assertEqual(code, 0)
            self.assertIn(path, text)
        self.assertTrue(os.path.exists(path))
        self.sign_in()
        self.lock_is_taken()
        self.unfinished()  # The other command may be writing it.
        code, text = self.run_nest("logout", "--local")
        self.assertEqual(code, 1)
        self.assertNotIn(path, text)
        self.assertTrue(os.path.exists(path))

    def test_the_command_line_says_that_the_login_was_not_saved(self):
        self.sign_in(usable=True)
        quiet = self.platforms(subprocess.PIPE)
        self.assertEqual((quiet.returncode, quiet.stderr), (0, b""))
        warning = (
            "nest: the renewed login could not be saved, because the credentials file cannot "
            "be written now. The next command may need a new sign-in: run nest login."
        )
        for argv in ([], ["--json"]):
            with self.subTest(argv=argv):
                self.sign_in()
                before = self.nest.refreshes
                with open(self.path):
                    result = self.platforms(subprocess.PIPE, *argv, TEST_NO_RENEWED_FILE="1")
                self.assertEqual(self.nest.refreshes, before + 1)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stderr.decode().splitlines(), [warning])
                self.assertIn(b"example", result.stdout)
                self.assertNotIn(b"renewed login", result.stdout)

    def test_a_full_disk_stops_the_next_command_from_refreshing(self):
        """On every system, without the stand-ins for Windows."""
        old = self.sign_in()
        with disk_full(), self.assertLogs("nest.login", "WARNING") as logs:
            refreshed = self.ensure()
            self.assertEqual(self.ensure(), refreshed)
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.store.load(self.nest.url), old)
        self.assertEqual([os.path.getsize(path) for path in self.renewed()], [0])
        # No temporary file with the secret is left.
        self.assertEqual(self.temporary_files(), [])
        result = self.platforms(subprocess.PIPE, TEST_FILE_CLOSED="1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"run nest login", result.stderr)
        self.assertEqual((self.nest.refreshes, self.nest.revoked), (1, None))
        # The program that renewed it saves it once there is room.
        self.assertEqual((self.ensure(), self.stored()), (refreshed, refreshed))
        self.assertEqual(self.renewed(), [])

    def test_when_nothing_can_be_written_the_command_says_so(self):
        self.sign_in(usable=True)
        expected = self.platforms(subprocess.PIPE, TEST_FILE_CLOSED="1").stdout
        old = self.sign_in()
        environment = {"TEST_FILE_CLOSED": "1", "TEST_NOTHING_WRITABLE": "1"}
        result = self.platforms(subprocess.PIPE, **environment)
        self.assertEqual((result.returncode, result.stdout), (0, expected))
        [line] = result.stderr.decode().splitlines()
        self.assertIn("the renewed login could not be saved", line)
        self.assertIn("The next command may need a new sign-in", line)
        self.assertEqual((self.nest.refreshes, self.renewed()), (1, []))
        self.assertEqual(self.store.load(self.nest.url), old)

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
                    result = self.platforms(stderr, TEST_NO_RENEWED_FILE="1")
                self.assertEqual(self.nest.refreshes, before + 1)
                self.assertEqual((result.returncode, result.stdout), (0, expected))

    def test_an_unsaved_login_gives_way_to_a_newer_stored_one(self):
        self.sign_in()
        with (
            self.file_is_open(),
            refuse_renewed_files(),
            self.assertLogs("nest.login", "WARNING"),
        ):
            self.ensure()
        newer = self.sign_in(usable=True)
        self.assertEqual(self.ensure(), newer)

    def test_a_blocked_read_deletes_nothing(self):
        self.sign_in()
        with self.refuse_open(self.path):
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

    def test_logout_ends_a_renewed_login_and_deletes_its_files(self):
        self.sign_in()
        self.renew(2)
        self.assertEqual(self.run_nest("logout"), (0, "Signed out of Nest.\n"))
        self.assertEqual((self.nest.revoked, self.renewed()), ("logout", []))
        self.assertIsNone(self.stored())
        self.assertIsNotNone(self.store.load(OTHER))

    def test_logout_keeps_the_renewed_files_only_while_the_login_goes_on(self):
        self.sign_in()
        [new] = self.renew()
        files = self.renewed()
        with self.file_is_open():
            code, text = self.run_nest("logout", "--local")
            self.assertEqual((code, self.renewed()), (1, files))
            self.assertIn("the login is still stored", text)
            self.assertIn(files[0], text)
            self.assertEqual(self.newest(), new)
            self.assertEqual(self.run_nest("logout")[0], 0)
            self.assertEqual((self.nest.revoked, self.renewed()), ("logout", []))

    def test_logout_works_with_a_damaged_renewed_file(self):
        self.sign_in()
        self.renew()
        with open(self.renewed()[0], "w"):
            pass
        self.assertEqual(self.run_nest("logout"), (0, "Signed out of Nest.\n"))
        self.assertEqual((self.nest.revoked, self.renewed()), ("logout", []))

    def keep_renewed_files(self):
        """The files of renewed logins cannot be deleted while this lasts."""
        self.patch(nest_login, READ_LIMIT=0.2)
        real = os.unlink

        def refuse(path, *args, **kwargs):
            if ".next-" in str(path):
                raise PermissionError(13, "Access is denied")
            real(path, *args, **kwargs)

        return unittest.mock.patch.object(os, "unlink", refuse)

    def test_login_and_logout_name_a_renewed_file_they_cannot_delete(self):
        self.sign_in()
        self.renew()
        [path] = self.renewed()
        out = io.StringIO()
        with self.keep_renewed_files():
            new = self.log_in(out)
            self.assertIn(f"could not delete {path}", out.getvalue())
            # It never overrides the new login.
            self.assertEqual(self.ensure(), new)
            code, text = self.run_nest("logout")
        self.assertEqual(code, 0)
        self.assertIn(f"could not delete {path}", text)
        self.assertEqual(self.run_nest("logout"), (0, "Not signed in to Nest.\n"))
        self.assertEqual(self.renewed(), [])

    def test_a_new_login_that_cannot_be_stored_keeps_the_renewed_files(self):
        self.sign_in()
        [new] = self.renew()
        with self.file_is_open(), self.assertRaises(CredentialsBusyError):
            self.log_in()
        self.assertEqual(self.newest(), new)

    def log_in(self, out: io.StringIO | None = None) -> NestSession:
        """`nest login`, approved at once. Ending a login is not sent to the fake."""
        started = {
            "device_code": "d" * 40,
            "user_code": "BCDF-GHJK",
            "verification_uri_complete": f"{self.nest.url}/auth/cli/approve?code=BCDF-GHJK",
            "expires_in": 600,
            "interval": 1,
        }
        answers = {
            nest_login.START_PATH: (200, started),
            nest_login.TOKEN_PATH: (200, self.nest.session(usable=True)),
            nest_login.LOGOUT_PATH: (200, {"signed_out": True}),
        }
        with unittest.mock.patch.object(
            nest_login.AuthClient, "request", lambda _client, route, *_a, **_k: answers[route]
        ):
            return nest_login.login(
                self.config, open_browser=False, out=out or io.StringIO(), sleep=lambda _: None
            )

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
