"""The one-line `nest` notice when a stored Nest login is about to end (#506)."""

import concurrent.futures
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
import uuid
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path

import grpc

from nest import cli as nest_cli
from nest import login as nest_login
from nest.config import CLIAuthConfig, ConfigError, load_cli_auth_config
from nest.errors import AuthenticationRequiredError
from nest.login import AuthError, CredentialStore, NestSession, SessionRefusedError
from nest.login_notice import (
    WARNING_INTERVAL,
    NoticeStore,
    login_warning,
    remaining_text,
)

try:
    import fcntl
except ImportError:  # pragma: no cover - not on Windows
    fcntl = None


def session_fixture(auth_url="https://nest.example.com", now=None, **overrides) -> NestSession:
    now = now or datetime.now(UTC)
    values = {
        "auth_url": auth_url,
        "user_id": uuid.uuid4(),
        "session_id": uuid.uuid4(),
        "scope": "jobs:run projects:read",
        "access_token": "access-" + "a" * 40,
        "refresh_token": "refresh-" + "r" * 40,
        "access_expires_at": now + timedelta(minutes=15),
        "refresh_expires_at": now + timedelta(hours=24),
        "session_expires_at": now + timedelta(days=7),
    }
    values.update(overrides)
    return NestSession(**values)


class _Unauthenticated(grpc.RpcError, grpc.Call):
    """The Controller's refusal of a revoked or ended login."""

    def code(self):
        return grpc.StatusCode.UNAUTHENTICATED

    def details(self):
        return "a Nest session is required"

    def initial_metadata(self):
        return ()

    def trailing_metadata(self):
        return ()

    def is_active(self):
        return False

    def time_remaining(self):
        return None

    def cancel(self):
        return False

    def add_callback(self, callback):
        return False


def local_time(value: str) -> str:
    return datetime.fromisoformat(value).astimezone().isoformat(sep=" ", timespec="minutes")


class RemainingTextTests(unittest.TestCase):
    def test_rounds_down(self):
        cases = [
            (timedelta(days=3), "in 3 days"),
            (timedelta(days=3) - timedelta(seconds=1), "in 2 days"),
            (timedelta(days=2), "in 2 days"),
            (timedelta(hours=47, minutes=59), "in 1 day"),
            (timedelta(days=1), "in 1 day"),
            (timedelta(hours=23, minutes=59), "in 23 hours"),
            (timedelta(hours=2), "in 2 hours"),
            (timedelta(hours=1, minutes=59), "in 1 hour"),
            (timedelta(hours=1), "in 1 hour"),
            (timedelta(minutes=59), "in less than an hour"),
            (timedelta(0), "in less than an hour"),
            (timedelta(seconds=-1), "in less than an hour"),
        ]
        for left, expected in cases:
            with self.subTest(left=left):
                self.assertEqual(remaining_text(left), expected)


class NoticeStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.path = os.path.join(self.directory, "credentials.json.notices.json")
        self.store = NoticeStore(self.path)
        self.url = "https://nest.example.com"
        self.other = "https://other.example.com"
        self.now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)

    def write_state(self, contents: bytes) -> None:
        Path(self.path).write_bytes(contents)

    def read_state(self) -> dict:
        return json.loads(Path(self.path).read_text(encoding="utf-8"))

    def test_claims_once_then_again_after_a_day(self):
        self.assertTrue(self.store.claim(self.url, self.now))
        self.assertEqual(
            self.read_state(),
            {
                "kind": "nest-cli-notices",
                "version": 1,
                "warned_at": {self.url: self.now.isoformat()},
            },
        )
        self.assertFalse(
            self.store.claim(self.url, self.now + WARNING_INTERVAL - timedelta(seconds=1))
        )
        self.assertFalse(
            self.store.claim(self.url, self.now + timedelta(hours=23, minutes=59, seconds=59))
        )
        self.assertTrue(self.store.claim(self.url, self.now + WARNING_INTERVAL))
        self.assertEqual(
            self.read_state()["warned_at"],
            {self.url: (self.now + WARNING_INTERVAL).isoformat()},
        )
        self.assertFalse(
            self.store.claim(self.url, self.now + WARNING_INTERVAL + timedelta(seconds=1))
        )

    def test_origins_are_independent_and_old_or_malformed_entries_are_dropped(self):
        self.assertTrue(self.store.claim(self.url, self.now))
        self.assertTrue(self.store.claim(self.other, self.now))
        self.assertFalse(self.store.claim(self.url, self.now + timedelta(hours=1)))
        self.assertFalse(self.store.claim(self.other, self.now + timedelta(hours=1)))
        state = self.read_state()
        self.assertEqual(set(state["warned_at"]), {self.url, self.other})

        later = self.now + timedelta(hours=12)
        old = (later - WARNING_INTERVAL - timedelta(seconds=1)).isoformat()
        state["warned_at"].update(
            {
                "https://old.example.com": old,
                "https://naive.example.com": later.replace(tzinfo=None).isoformat(),
                "https://future.example.com": (later + timedelta(hours=1)).isoformat(),
                "https://bad.example.com": "not a time",
                "https://number.example.com": 7,
            }
        )
        self.write_state(json.dumps(state).encode())
        third = "https://third.example.com"
        self.assertTrue(self.store.claim(third, later))
        warned = self.read_state()["warned_at"]
        self.assertEqual(set(warned), {self.url, self.other, third})
        self.assertEqual(warned[self.url], self.now.isoformat())
        self.assertEqual(warned[self.other], self.now.isoformat())
        self.assertEqual(warned[third], later.isoformat())

    def test_a_command_that_read_its_clock_just_before_the_last_warning_is_quiet(self):
        self.assertTrue(self.store.claim(self.url, self.now + timedelta(seconds=2)))
        self.assertFalse(self.store.claim(self.url, self.now))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_a_fifo_at_the_state_path_does_not_hang(self):
        os.mkfifo(self.path)
        self.assertTrue(self.store.claim(self.url, self.now))
        self.assertFalse(self.store.claim(self.url, self.now))

    def test_clock_moved_back_counts_as_never_warned(self):
        future = self.now + timedelta(hours=1)
        self.assertTrue(self.store.claim(self.url, future))
        self.assertTrue(self.store.claim(self.url, self.now))
        self.assertEqual(self.read_state()["warned_at"], {self.url: self.now.isoformat()})

    def test_unusable_state_counts_as_never_warned_and_is_replaced(self):
        recent = self.now.isoformat()
        valid = {"kind": "nest-cli-notices", "version": 1, "warned_at": {self.url: recent}}
        cases = [
            ("damaged", b"{not json"),
            ("empty", b""),
            ("non-utf-8", b"\xff\xfe\x00\x01"),
            ("deeply nested", b"[" * 5000 + b"]" * 5000),
            ("oversized", json.dumps(valid).encode() + b" " * (64 * 1024 + 10)),
            ("root list", b"[]"),
            ("root number", b"7"),
            ("wrong kind", json.dumps({**valid, "kind": "other"}).encode()),
            ("wrong version", json.dumps({**valid, "version": 2}).encode()),
            ("warned_at not an object", json.dumps({**valid, "warned_at": []}).encode()),
            (
                "naive time",
                json.dumps({**valid, "warned_at": {self.url: "2026-12-27T12:00:00"}}).encode(),
            ),
        ]
        for label, contents in cases:
            with self.subTest(label=label):
                self.write_state(contents)
                self.assertTrue(self.store.claim(self.url, self.now))
                self.assertEqual(
                    self.read_state(),
                    {
                        "kind": "nest-cli-notices",
                        "version": 1,
                        "warned_at": {self.url: self.now.isoformat()},
                    },
                )
                self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_missing_state_warns(self):
        self.assertFalse(os.path.exists(self.path))
        self.assertTrue(self.store.claim(self.url, self.now))
        self.assertEqual(self.read_state()["warned_at"], {self.url: self.now.isoformat()})

    def test_symlinked_state_is_ignored_and_replaced_not_followed(self):
        target = Path(self.directory) / "target.json"
        original = {
            "kind": "nest-cli-notices",
            "version": 1,
            "warned_at": {self.url: self.now.isoformat()},
        }
        target.write_text(json.dumps(original), encoding="utf-8")
        os.symlink(target, self.path)
        self.assertTrue(self.store.claim(self.url, self.now))
        self.assertFalse(os.path.islink(self.path))
        self.assertEqual(self.read_state()["warned_at"], {self.url: self.now.isoformat()})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), original)

    def test_directory_at_state_path_returns_false(self):
        os.mkdir(self.path)
        self.assertFalse(self.store.claim(self.url, self.now))
        self.assertTrue(os.path.isdir(self.path))
        leftovers = [name for name in os.listdir(self.directory) if name.startswith(".notices-")]
        self.assertEqual(leftovers, [])

    def test_missing_directory_returns_false(self):
        path = os.path.join(self.directory, "missing", "credentials.json.notices.json")
        self.assertFalse(NoticeStore(path).claim(self.url, self.now))
        self.assertFalse(os.path.exists(os.path.dirname(path)))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores file permissions")
    def test_unwritable_directory_returns_false(self):
        readonly = os.path.join(self.directory, "readonly")
        os.mkdir(readonly)
        self.addCleanup(os.chmod, readonly, 0o700)
        os.chmod(readonly, 0o500)
        path = os.path.join(readonly, "credentials.json.notices.json")
        self.assertFalse(NoticeStore(path).claim(self.url, self.now))

    @unittest.skipIf(fcntl is None, "fcntl is unavailable")
    def test_lock_held_by_another_file_descriptor_returns_false(self):
        assert fcntl is not None
        lock_path = self.path + ".lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertFalse(self.store.claim(self.url, self.now))
        finally:
            os.close(fd)
        self.assertTrue(self.store.claim(self.url, self.now))
        self.assertEqual(stat.S_IMODE(os.stat(lock_path).st_mode), 0o600)

    def test_concurrent_claims_have_exactly_one_winner(self):
        count = 8
        barrier = threading.Barrier(count)

        def claim(_index: int) -> bool:
            barrier.wait(timeout=10)
            return NoticeStore(self.path).claim(self.url, self.now)

        with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
            results = list(pool.map(claim, range(count)))
        self.assertEqual(results.count(True), 1)
        state = self.read_state()
        self.assertEqual(state["kind"], "nest-cli-notices")
        self.assertEqual(state["version"], 1)
        self.assertEqual(state["warned_at"], {self.url: self.now.isoformat()})
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)


class LoginWarningTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = directory.name
        self.url = "https://nest.example.com"
        self.credentials = os.path.join(self.home, "credentials.json")
        self.now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
        environment = unittest.mock.patch.dict(os.environ, {"HOME": self.home}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def config(self, url=None, *, credentials=None, via_url=False) -> CLIAuthConfig:
        url = url or self.url
        environment = {
            "HOME": self.home,
            "NEST_AUTH_URL": "https://unused.example.com" if via_url else url,
            "NEST_CLI_CREDENTIALS_FILE": credentials or self.credentials,
        }
        return load_cli_auth_config(environment, url=url if via_url else None)

    def save(self, session: NestSession, credentials=None) -> None:
        CredentialStore(credentials or self.credentials).save(session)

    def short_session(self, auth_url=None, credentials=None, **overrides) -> NestSession:
        values = {
            "refresh_expires_at": self.now + timedelta(days=30),
            "session_expires_at": self.now + timedelta(days=2),
        }
        values.update(overrides)
        session = session_fixture(auth_url or self.url, now=self.now, **values)
        self.save(session, credentials)
        return session

    def test_warns_within_three_days_and_rounds_down(self):
        cases = [
            (timedelta(days=3), "in 3 days"),
            (timedelta(days=3, seconds=1), None),
            (timedelta(hours=48), "in 2 days"),
            (timedelta(hours=47, minutes=59), "in 1 day"),
            (timedelta(hours=24), "in 1 day"),
            (timedelta(hours=23, minutes=59), "in 23 hours"),
            (timedelta(hours=2), "in 2 hours"),
            (timedelta(hours=1), "in 1 hour"),
            (timedelta(minutes=59), "in less than an hour"),
            (timedelta(0), None),
            (timedelta(seconds=-1), None),
            (timedelta(hours=-2), None),
        ]
        for index, (left, expected) in enumerate(cases):
            with self.subTest(left=left):
                credentials = os.path.join(self.home, f"case-{index}", "credentials.json")
                session = session_fixture(
                    self.url,
                    now=self.now,
                    refresh_expires_at=self.now + timedelta(days=30),
                    session_expires_at=self.now + left,
                )
                self.save(session, credentials)
                config = self.config(credentials=credentials)
                text = login_warning(config, now=self.now)
                state = credentials + ".notices.json"
                if expected is None:
                    self.assertIsNone(text)
                    self.assertFalse(os.path.exists(state))
                else:
                    self.assertEqual(
                        text,
                        f"Your Nest login ends {expected}. Run nest login to sign in again.",
                    )
                    self.assertTrue(os.path.exists(state))

    def test_no_session_warns_nothing(self):
        self.assertIsNone(login_warning(self.config(), now=self.now))
        self.assertFalse(os.path.exists(self.credentials + ".notices.json"))

    def test_expired_refresh_with_login_still_open_does_not_warn(self):
        self.short_session(
            refresh_expires_at=self.now - timedelta(seconds=1),
            session_expires_at=self.now + timedelta(days=2),
        )
        self.assertIsNone(login_warning(self.config(), now=self.now))
        self.assertFalse(os.path.exists(self.credentials + ".notices.json"))

    def test_warns_once_a_day(self):
        self.short_session(
            refresh_expires_at=self.now + timedelta(days=7),
            session_expires_at=self.now + timedelta(days=3),
        )
        config = self.config()
        self.assertEqual(
            login_warning(config, now=self.now),
            "Your Nest login ends in 3 days. Run nest login to sign in again.",
        )
        self.assertIsNone(
            login_warning(config, now=self.now + timedelta(hours=23, minutes=59, seconds=59))
        )
        self.assertEqual(
            login_warning(config, now=self.now + WARNING_INTERVAL),
            "Your Nest login ends in 2 days. Run nest login to sign in again.",
        )
        self.assertIsNone(
            login_warning(config, now=self.now + WARNING_INTERVAL + timedelta(seconds=1))
        )

    def test_clock_moved_back_warns_again(self):
        self.short_session(
            refresh_expires_at=self.now + timedelta(days=7),
            session_expires_at=self.now + timedelta(days=3),
        )
        config = self.config()
        self.assertEqual(
            login_warning(config, now=self.now + timedelta(hours=2)),
            "Your Nest login ends in 2 days. Run nest login to sign in again.",
        )
        self.assertEqual(
            login_warning(config, now=self.now),
            "Your Nest login ends in 3 days. Run nest login to sign in again.",
        )

    def test_origins_are_independent(self):
        other = "https://other.example.com"
        self.short_session()
        self.short_session(other)
        first, second = self.config(self.url), self.config(other)
        self.assertEqual(
            login_warning(first, now=self.now),
            "Your Nest login ends in 2 days. Run nest login to sign in again.",
        )
        self.assertEqual(
            login_warning(second, now=self.now),
            "Your Nest login ends in 2 days. Run nest login to sign in again.",
        )
        self.assertIsNone(login_warning(first, now=self.now))
        self.assertIsNone(login_warning(second, now=self.now))
        warned = json.loads(Path(self.credentials + ".notices.json").read_text(encoding="utf-8"))[
            "warned_at"
        ]
        self.assertEqual(set(warned), {self.url, other})

    def test_explicit_url_text_names_the_origin(self):
        self.short_session()
        config = self.config(self.url, via_url=True)
        self.assertEqual(config.url_source, "--url")
        self.assertEqual(
            login_warning(config, now=self.now),
            "Your Nest login ends in 2 days. Run nest login --url https://nest.example.com "
            "to sign in again.",
        )

    def test_state_file_is_private_and_holds_no_session_data(self):
        session = self.short_session()
        self.assertIsNotNone(login_warning(self.config(), now=self.now))
        state_path = self.credentials + ".notices.json"
        self.assertEqual(stat.S_IMODE(os.stat(state_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(state_path + ".lock").st_mode), 0o600)
        contents = Path(state_path).read_text(encoding="utf-8")
        for secret in (
            session.access_token,
            session.refresh_token,
            str(session.user_id),
            str(session.session_id),
        ):
            self.assertNotIn(secret, contents)
        self.assertEqual(
            json.loads(contents),
            {
                "kind": "nest-cli-notices",
                "version": 1,
                "warned_at": {self.url: self.now.isoformat()},
            },
        )

    def test_never_contacts_nest(self):
        self.short_session()
        with unittest.mock.patch.object(
            nest_login.AuthClient, "request", side_effect=AssertionError("network request")
        ) as request:
            text = login_warning(self.config(), now=self.now)
        self.assertEqual(
            text,
            "Your Nest login ends in 2 days. Run nest login to sign in again.",
        )
        request.assert_not_called()


class CLIWarningTests(unittest.TestCase):
    url = "https://nest.example.com"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = directory.name
        self.credentials = os.path.join(self.home, "credentials.json")
        self.warning_text = "Your Nest login ends in 2 days. Run nest login to sign in again."

    def save_session(self, *, url=None, **overrides) -> NestSession:
        now = datetime.now(UTC)
        values = {
            "access_expires_at": now + timedelta(minutes=15),
            "refresh_expires_at": now + timedelta(days=7),
            "session_expires_at": now + timedelta(days=2, hours=12),
        }
        values.update(overrides)
        session = session_fixture(url or self.url, now=now, **values)
        CredentialStore(self.credentials).save(session)
        return session

    def env(self, **overrides) -> dict[str, str]:
        return {
            "HOME": self.home,
            "NEST_PROFILE": "local",
            "NEST_AUTH_URL": self.url,
            "NEST_CLI_CREDENTIALS_FILE": self.credentials,
            **overrides,
        }

    def remove_notices(self) -> None:
        for suffix in (".notices.json", ".notices.json.lock"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self.credentials + suffix)

    def invoke(self, argv, environment=None):
        out, err = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.dict(os.environ, environment or self.env(), clear=True),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = nest_cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_commands_using_the_login_warn_on_stderr_only(self):
        self.save_session()
        commands = [
            (["platforms", "list"], "_platforms"),
            (["projects", "list"], "_projects"),
            (["partitions", "list"], "_partitions"),
            (["gpu-types", "list"], "_gpu_types"),
            (["limits"], "_limits"),
            (["execution", "list"], "_execution"),
        ]
        for argv, name in commands:
            with self.subTest(command=argv[0]):

                def command(*_args, **_kwargs):
                    print("command output")
                    return 0

                self.remove_notices()
                with unittest.mock.patch.object(nest_cli, name, side_effect=command):
                    code, out, err = self.invoke(argv)
                self.assertEqual(code, 0)
                self.assertEqual(out, "command output\n")
                self.assertEqual(err, self.warning_text + "\n")

    def test_exit_codes_are_preserved(self):
        self.save_session()
        cases = [
            (0, ["platforms", "list"], "_platforms"),
            (1, ["projects", "list"], "_projects"),
            (4, ["execution", "status", "exec-1"], "_execution"),
            (5, ["execution", "status", "exec-1"], "_execution"),
        ]
        for expected, argv, name in cases:
            with self.subTest(code=expected):
                self.remove_notices()
                with unittest.mock.patch.object(nest_cli, name, return_value=expected):
                    code, out, err = self.invoke(argv)
                self.assertEqual(code, expected)
                self.assertEqual(out, "")
                self.assertEqual(err, self.warning_text + "\n")

    def test_failures_that_make_the_warning_pointless_are_quiet(self):
        refused = [
            (["limits"], "_limits", AuthenticationRequiredError("sign in again"), 1),
            (["execution", "list"], "_execution", _Unauthenticated(), 1),
            (["platforms", "list"], "_platforms", SessionRefusedError("run nest login"), 1),
            (["limits"], "_limits", ValueError("bad argument"), 2),
            (["projects", "list"], "_projects", ConfigError(["bad setting"]), 2),
            (["limits"], "_limits", KeyboardInterrupt(), 130),
        ]
        # Any other failure still warns.
        other = [
            (["limits"], "_limits", PermissionError("not your Project"), 1),
            (["limits"], "_limits", BrokenPipeError(32, "Broken pipe"), 3),
            (["limits"], "_limits", ConnectionError("unreachable"), 3),
            (["platforms", "list"], "_platforms", AuthError("Not allowed: forbidden"), 1),
        ]
        self.save_session()
        for warns, cases in ((False, refused), (True, other)):
            for argv, function, error, expected in cases:
                with self.subTest(argv=argv, error=repr(error)):
                    self.remove_notices()
                    with unittest.mock.patch.object(nest_cli, function, side_effect=error):
                        code, _, err = self.invoke(argv)
                    self.assertEqual(code, expected)
                    self.assertEqual(self.warning_text in err, warns, err)

    def test_a_controller_that_refuses_the_login_is_not_followed_by_the_warning(self):
        self.save_session()
        for argv in (["projects", "list"], ["partitions", "list"], ["gpu-types", "list"]):
            with (
                self.subTest(argv=argv),
                unittest.mock.patch("nest.client._channel", side_effect=_Unauthenticated()),
            ):
                self.remove_notices()
                code, _, err = self.invoke(argv)
                self.assertEqual(code, 1, err)
                self.assertIn("requires a Nest session", err)
                self.assertNotIn("Your Nest login ends", err)

    def test_a_refused_platform_request_is_a_session_refusal(self):
        self.save_session()
        with unittest.mock.patch.object(nest_login.AuthClient, "request", return_value=(401, {})):
            code, _, err = self.invoke(["platforms", "list"])
        self.assertEqual(code, 1)
        self.assertIn("Nest did not accept the session; run nest login", err)
        self.assertNotIn("Your Nest login ends", err)

    def test_json_commands_do_not_warn(self):
        self.save_session()
        commands = [
            (["platforms", "list", "--json"], "_platforms"),
            (["projects", "list", "--json"], "_projects"),
            (["partitions", "list", "--json"], "_partitions"),
            (["gpu-types", "list", "--json"], "_gpu_types"),
            (["limits", "--json"], "_limits"),
            (["execution", "list", "--json"], "_execution"),
        ]
        for argv, name in commands:
            with self.subTest(command=argv):

                def command(*_args, **_kwargs):
                    print("{}")
                    return 0

                self.remove_notices()
                with unittest.mock.patch.object(nest_cli, name, side_effect=command):
                    code, out, err = self.invoke(argv)
                self.assertEqual(code, 0)
                self.assertEqual(out, "{}\n")
                self.assertEqual(err, "")
                self.assertFalse(os.path.exists(self.credentials + ".notices.json"))

    def test_service_identity_settings_suppress_the_warning(self):
        self.save_session()
        for name, value in [
            ("NEST_SERVICE_TOKEN", "nest_svc_" + "a" * 20),
            ("NEST_SERVICE_PRINCIPAL_ID", str(uuid.uuid4())),
            ("NEST_WORKLOAD_AUDIENCE", "https://nest.example.com"),
        ]:
            with self.subTest(setting=name):
                self.remove_notices()
                with unittest.mock.patch.object(nest_cli, "_platforms", return_value=0):
                    code, out, err = self.invoke(["platforms", "list"], self.env(**{name: value}))
                self.assertEqual(code, 0)
                self.assertEqual((out, err), ("", ""))
                self.assertFalse(os.path.exists(self.credentials + ".notices.json"))
        self.remove_notices()
        with unittest.mock.patch.object(nest_cli, "_platforms", return_value=0):
            code, out, err = self.invoke(["platforms", "list"], self.env(NEST_SERVICE_TOKEN="   "))
        self.assertEqual(code, 0)
        self.assertEqual(err, self.warning_text + "\n")

    def test_commands_without_the_stored_login_do_not_warn(self):
        self.save_session()
        with unittest.mock.patch.object(nest_cli, "login") as login_mock:
            code, out, err = self.invoke(["login", "--no-browser"])
        self.assertEqual((code, out, err), (0, "", ""))
        login_mock.assert_called_once()
        self.assertFalse(os.path.exists(self.credentials + ".notices.json"))

        result = nest_login.LogoutResult(removed=True, revoked=True)
        with unittest.mock.patch.object(nest_cli, "logout", return_value=result):
            code, out, err = self.invoke(["logout"])
        self.assertEqual((code, out), (0, ""))
        self.assertIn("Signed out of Nest.", err)
        self.assertNotIn("Your Nest login ends", err)

        code, out, err = self.invoke(["auth", "status"])
        self.assertEqual(code, 0)
        self.assertIn("Signed in:", out)
        self.assertNotIn("Your Nest login ends", err)
        self.assertFalse(os.path.exists(self.credentials + ".notices.json"))

        code, out, err = self.invoke(["version"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("nest "))
        self.assertEqual(err, "")

        for argv in (["profile", "list"], ["profiles", "list"]):
            with self.subTest(command=argv[0]):
                code, out, err = self.invoke(argv)
                self.assertEqual(code, 0)
                self.assertIn("hosted", out)
                self.assertNotIn("Your Nest login ends", err)
        self.assertFalse(os.path.exists(self.credentials + ".notices.json"))

    def test_explicit_url_text_and_env_origin_text(self):
        other = "https://other.example.com"
        self.save_session(url=other)
        with unittest.mock.patch.object(nest_cli, "_platforms", return_value=0):
            code, out, err = self.invoke(["platforms", "list", "--url", other])
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(
            err,
            f"Your Nest login ends in 2 days. Run nest login --url {other} to sign in again.\n",
        )
        self.remove_notices()
        self.save_session()
        with unittest.mock.patch.object(nest_cli, "_limits", return_value=0):
            code, out, err = self.invoke(["limits"])
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(err, self.warning_text + "\n")

    def test_closed_or_broken_stderr_does_not_raise(self):
        self.save_session()
        closed = io.StringIO()
        closed.close()
        with (
            unittest.mock.patch.object(nest_cli, "_platforms", return_value=4),
            unittest.mock.patch.dict(os.environ, self.env(), clear=True),
            redirect_stderr(closed),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(nest_cli.main(["platforms", "list"]), 4)

        class Broken:
            def write(self, _text):
                raise BrokenPipeError("stderr is a broken pipe")

            def flush(self):
                raise BrokenPipeError("stderr is a broken pipe")

        self.remove_notices()
        out = io.StringIO()
        with (
            unittest.mock.patch.object(nest_cli, "_platforms", return_value=5),
            unittest.mock.patch.dict(os.environ, self.env(), clear=True),
            redirect_stderr(Broken()),
            redirect_stdout(out),
        ):
            self.assertEqual(nest_cli.main(["platforms", "list"]), 5)
        self.assertEqual(out.getvalue(), "")

    def run_nest(self, stderr: int | None):
        """Runs the real program; `stderr=None` starts it with standard error closed."""
        command = [sys.executable, "-m", "nest.cli", "projects", "forget"]
        if stderr is None:
            command = ["sh", "-c", 'exec "$@" 2>&-', "sh", *command]
        return subprocess.run(
            command, env=self.env(), stdout=subprocess.PIPE, stderr=stderr, timeout=60, check=False
        )

    @unittest.skipUnless(os.name == "posix", "needs POSIX file descriptors")
    def test_an_unusable_stderr_changes_neither_stdout_nor_the_exit_status(self):
        self.save_session()
        expected = b"No Project was saved here.\n"

        def closed():
            return self.run_nest(None)

        def full():
            with open("/dev/full", "wb") as target:
                return self.run_nest(target.fileno())

        def broken_pipe():
            reader, writer = os.pipe()
            os.close(reader)
            try:
                return self.run_nest(writer)
            finally:
                os.close(writer)

        cases = {"closed": closed, "broken pipe": broken_pipe}
        if os.path.exists("/dev/full"):
            cases["full"] = full
        for name, run in cases.items():
            with self.subTest(stderr=name):
                result = run()
                self.assertEqual((result.returncode, result.stdout), (0, expected))
        # None of them counted as shown: the next command with a working stderr warns.
        result = self.run_nest(subprocess.PIPE)
        self.assertEqual((result.returncode, result.stdout), (0, expected))
        self.assertEqual(result.stderr.decode(), self.warning_text + "\n")
        result = self.run_nest(subprocess.PIPE)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, expected, b""))

    def test_warning_failure_never_changes_exit_code(self):
        self.save_session()
        with unittest.mock.patch.object(nest_cli, "_platforms", return_value=0):
            code, _out, err = self.invoke(["platforms", "list", "--url", "ftp://bad"])
        self.assertEqual(code, 2)
        self.assertIn("--url must be an https:// URL", err)
        self.assertNotIn("Your Nest login ends", err)

    def test_warning_never_calls_auth_client(self):
        self.save_session()
        for argv, name in [
            (["platforms", "list"], "_platforms"),
            (["limits"], "_limits"),
        ]:
            with self.subTest(command=argv[0]):
                self.remove_notices()
                with (
                    unittest.mock.patch.object(nest_cli, name, return_value=0),
                    unittest.mock.patch.object(
                        nest_login.AuthClient,
                        "request",
                        side_effect=AssertionError("network request"),
                    ) as request,
                ):
                    code, out, err = self.invoke(argv)
                self.assertEqual((code, out), (0, ""))
                self.assertEqual(err, self.warning_text + "\n")
                request.assert_not_called()

    def test_sdk_import_and_ensure_session_print_nothing(self):
        session = self.save_session()
        out, err = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.dict(os.environ, self.env(), clear=True),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            current = nest_login.ensure_session(load_cli_auth_config(), interactive=False)
        self.assertEqual(current, session)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        self.assertFalse(os.path.exists(self.credentials + ".notices.json"))

        script = (
            "import nest\n"
            "from nest.config import load_cli_auth_config\n"
            "from nest.login import ensure_session\n"
            "ensure_session(load_cli_auth_config(), interactive=False)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")
        self.assertFalse(os.path.exists(self.credentials + ".notices.json"))


class AuthStatusTests(unittest.TestCase):
    url = "https://nest.example.com"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = directory.name
        self.credentials = os.path.join(self.home, "credentials.json")
        self.environment = {
            "HOME": self.home,
            "NEST_PROFILE": "local",
            "NEST_AUTH_URL": self.url,
            "NEST_CLI_CREDENTIALS_FILE": self.credentials,
        }

    def store(self, **overrides) -> NestSession:
        now = datetime.now(UTC)
        session = session_fixture(self.url, now=now, **overrides)
        CredentialStore(self.credentials).save(session)
        return session

    def run_status(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.dict(os.environ, self.environment, clear=True),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = nest_cli.main(["auth", "status", *extra])
        return code, out.getvalue(), err.getvalue()

    def test_normal_login_shows_local_times_and_remaining_days(self):
        now = datetime.now(UTC)
        end = now + timedelta(days=30)
        session = self.store(
            access_expires_at=now + timedelta(minutes=15),
            refresh_expires_at=end,
            session_expires_at=end,
        )
        code, out, err = self.run_status()
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"Signed in: {self.url}\n", out)
        self.assertIn(
            f"  access token:  expires {local_time(session.access_expires_at.isoformat())}\n",
            out,
        )
        self.assertIn(
            f"  refresh:       expires {local_time(session.refresh_expires_at.isoformat())}\n",
            out,
        )
        self.assertIn(
            f"  login ends:    {local_time(session.session_expires_at.isoformat())} "
            "(in 29 days); using Nest doesn't extend it\n",
            out,
        )
        self.assertNotIn("login ended:", out)
        self.assertNotIn("if unused:", out)

    def test_shorter_refresh_says_it_ends_earlier_if_unused(self):
        now = datetime.now(UTC)
        refresh = now + timedelta(days=2)
        end = now + timedelta(days=10)
        session = self.store(
            access_expires_at=now + timedelta(minutes=15),
            refresh_expires_at=refresh,
            session_expires_at=end,
        )
        code, out, err = self.run_status()
        self.assertEqual((code, err), (0, ""))
        self.assertIn(
            f"  login ends:    {local_time(session.session_expires_at.isoformat())} "
            "(in 9 days); using Nest doesn't extend it\n",
            out,
        )
        self.assertIn(
            f"  if unused:     ends earlier, {local_time(session.refresh_expires_at.isoformat())}\n",
            out,
        )

    def test_ended_refresh_before_login_end_says_why(self):
        now = datetime.now(UTC)
        refresh = now - timedelta(hours=1)
        end = now + timedelta(days=2)
        session = self.store(
            access_expires_at=refresh,
            refresh_expires_at=refresh,
            session_expires_at=end,
        )
        code, out, err = self.run_status()
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertIn("Session ended; run nest login", out)
        self.assertIn(
            f"  login ends:    {local_time(session.session_expires_at.isoformat())} "
            "(in 1 day); using Nest doesn't extend it\n",
            out,
        )
        self.assertIn(
            f"  if unused:     ended {local_time(session.refresh_expires_at.isoformat())}, "
            "because Nest wasn't used\n",
            out,
        )
        self.assertNotIn("login ended:", out)

    def test_ended_login_prints_login_ended(self):
        now = datetime.now(UTC)
        end = now - timedelta(hours=1)
        refresh = now - timedelta(days=2)
        session = self.store(
            access_expires_at=refresh,
            refresh_expires_at=refresh,
            session_expires_at=end,
        )
        code, out, err = self.run_status()
        self.assertEqual((code, err), (1, ""))
        self.assertIn(
            f"  login ended:   {local_time(session.session_expires_at.isoformat())}\n", out
        )
        self.assertNotIn("login ends:", out)
        self.assertNotIn("if unused:", out)
        self.assertNotIn("using Nest doesn't extend it", out)

    def test_json_output_is_unchanged(self):
        now = datetime.now(UTC)
        end = now + timedelta(days=30)
        session = self.store(
            access_expires_at=now + timedelta(minutes=15),
            refresh_expires_at=end,
            session_expires_at=end,
        )
        code, out, err = self.run_status("--json")
        self.assertEqual((code, err), (0, ""))
        info = json.loads(out)
        self.assertEqual(
            set(info),
            {
                "signed_in",
                "auth_url",
                "auth_url_source",
                "credentials_file",
                "user_id",
                "session_id",
                "scope",
                "access_expires_at",
                "refresh_expires_at",
                "session_expires_at",
            },
        )
        self.assertTrue(info["signed_in"])
        self.assertEqual(info["auth_url"], self.url)
        self.assertEqual(info["user_id"], str(session.user_id))
        self.assertEqual(info["session_id"], str(session.session_id))
        self.assertEqual(info["access_expires_at"], session.access_expires_at.isoformat())
        self.assertEqual(info["refresh_expires_at"], session.refresh_expires_at.isoformat())
        self.assertEqual(info["session_expires_at"], session.session_expires_at.isoformat())
        self.assertFalse(os.path.exists(self.credentials + ".notices.json"))


if __name__ == "__main__":
    unittest.main()
