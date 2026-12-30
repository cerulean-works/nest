"""Starting `nest login`: turns, the limit of waiting requests, and expired rows."""

import threading
import time
import unittest
from unittest import mock

from postgres_fixture import connect
from test_cli_login import _Flow

from nest.auth import CLISignIn, CLISignInError, SignInCleaner
from nest.auth import cli as module
from nest.db import CLILoginStore, TooManyPendingCLILoginsError, hash_token

LIMIT = 3


class WaitingRequestsTests(_Flow):
    def create(self, name: str, *, max_pending: int = LIMIT, ttl: float = 600):
        return CLILoginStore(self.db).create(
            device_code_hash=hash_token(f"device-{name}"),
            user_code_hash=hash_token(f"user-{name}"),
            scope="jobs:run",
            client_name=name,
            ttl_seconds=ttl,
            max_pending=max_pending,
        )

    def names(self) -> list[str]:
        return [n for (n,) in self.sql("SELECT client_name FROM cli_login_requests ORDER BY 1")]

    def age(self, name: str, seconds: float) -> None:
        with connect(self.url) as conn:
            conn.execute("ALTER TABLE cli_login_requests DISABLE TRIGGER USER")
            conn.execute(
                "UPDATE cli_login_requests SET created_at = created_at - make_interval(secs => %s),"
                " expires_at = expires_at - make_interval(secs => %s) WHERE client_name = %s",
                (seconds, seconds, name),
            )
            conn.execute("ALTER TABLE cli_login_requests ENABLE TRIGGER USER")

    def test_the_oldest_waiting_request_makes_room(self):
        for n, name in enumerate(("a", "b", "c")):
            self.create(name)
            self.age(name, 30 - 10 * n)
        with self.assertLogs("nest.signal", "INFO") as logs:
            self.create("d")
        self.assertEqual(self.names(), ["b", "c", "d"])
        self.assertEqual(logs.output, ["INFO:nest.signal:signal cli_start outcome=replaced"])

    def test_below_the_limit_nothing_is_replaced(self):
        self.create("a")
        with self.assertNoLogs("nest.signal", "INFO"):
            self.create("b")
        self.assertEqual(self.names(), ["a", "b"])

    def test_a_smaller_limit_applies_at_once(self):
        for n, name in enumerate(("a", "b", "c")):
            self.create(name)
            self.age(name, 30 - 10 * n)
        self.create("d", max_pending=2)
        self.assertEqual(self.names(), ["c", "d"])

    def test_an_approved_request_stays_and_does_not_count(self):
        started = self.start()
        self.assertEqual(self.decide(self.browser(), started["user_code"])[0], 200)
        [(approved,)] = self.sql("SELECT client_name FROM cli_login_requests")
        self.age(approved, 60)
        for name in ("a", "b", "c", "d"):
            self.create(name)
        self.assertEqual(len(self.names()), LIMIT + 1)
        self.assertIn(approved, self.names())
        self.assertEqual(self.poll(started["device_code"])[0], 200)

    def test_a_request_being_decided_is_passed_over(self):
        for n, name in enumerate(("a", "b", "c")):
            self.create(name)
            self.age(name, 30 - 10 * n)
        # The row locks go before the threads are joined, whatever happens in between.
        with ThreadGroup() as group, connect(self.url) as conn, conn.transaction():
            conn.execute("SELECT 1 FROM cli_login_requests WHERE client_name = 'a' FOR UPDATE")
            group.run(self.create, "d")
            wait_for(lambda: group.results or group.errors)
            self.assertEqual((group.errors, self.names()), ([], ["a", "c", "d"]))
            conn.execute("SELECT 1 FROM cli_login_requests FOR UPDATE")
            group.run(self.create, "e")
            wait_for(lambda: group.errors)
            self.assertIsInstance(group.errors[0], TooManyPendingCLILoginsError)

    def test_the_limit_holds_when_many_start_at_once(self):
        with ThreadGroup() as group:
            for n in range(12):
                group.run(self.create, f"n{n:02}")
        self.assertEqual(group.errors, [])
        self.assertEqual(len(self.names()), LIMIT)

    def test_expired_rows_go_without_a_new_start(self):
        for name in ("a", "b", "c"):
            self.create(name)
        self.age("a", 600 + 61)
        self.age("b", 600 + 30)
        with connect(self.url) as conn:
            conn.execute(
                "INSERT INTO oidc_login_flows "
                "(state_hash, binding_hash, provider, created_at, expires_at) VALUES "
                "(sha256('1'), sha256('b'), 'google', now() - interval '1 hour', now()), "
                "(sha256('2'), sha256('b'), 'google', now(), now() + interval '1 hour')"
            )
        cleaner = SignInCleaner(self.db, interval=0.05).start()
        self.addCleanup(cleaner.stop)
        deadline = time.monotonic() + 10
        while self.names() != ["b", "c"] and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.names(), ["b", "c"])
        cleaner.stop()
        self.assertEqual(self.sql("SELECT count(*) FROM oidc_login_flows"), [(1,)])

    def test_the_clean_up_goes_on_after_a_failure(self):
        cleaner = SignInCleaner(self.db, interval=0.01)
        passes = []

        def run_once():
            passes.append(1)
            if len(passes) == 1:
                raise RuntimeError("database away")
            return 0

        with (
            mock.patch.object(cleaner, "run_once", run_once),
            self.assertLogs("nest.auth.cli", "ERROR"),
        ):
            cleaner.start()
            deadline = time.monotonic() + 10
            while len(passes) < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            cleaner.stop()
        self.assertGreaterEqual(len(passes), 3)

    def test_the_listener_runs_the_clean_up(self):
        self.assertIsNotNone(self.service.cleaner)
        assert self.service.cleaner is not None
        self.assertTrue(self.service.cleaner._thread.is_alive())
        self.assertEqual(self.service.cleaner.interval, 60)
        self.service.stop()
        self.assertFalse(self.service.cleaner._thread.is_alive())

    def test_waiting_starts_leave_the_connections_to_others(self):
        assert self.config is not None
        cli = CLISignIn(self.db, self.config.sessions, waiting_starts=20)
        size = self.db.config.pool_max_size
        # The lock goes before the threads are joined, whatever happens in between.
        with ThreadGroup() as group, connect(self.url) as conn:
            conn.execute("BEGIN")
            conn.execute("SELECT pg_advisory_xact_lock(%s, 0)", (0x4E53434C,))
            for _ in range(size + 5):
                group.run(cli.start)
            wait_for(lambda: cli._turns._places._value == 21 - (size + 5))
            before = time.monotonic()
            with self.db.connection() as other:
                other.execute("SELECT 1")
            self.assertLess(time.monotonic() - before, 2)
            conn.execute("COMMIT")
        self.assertEqual(group.errors, [])
        self.assertEqual(self.sql("SELECT count(*) FROM cli_login_requests"), [(size + 5,)])


class TurnTests(unittest.TestCase):
    def cli(self, **settings) -> CLISignIn:
        cli = CLISignIn(mock.Mock(), mock.Mock(), **settings)
        cli.store = self.store = mock.Mock()
        return cli

    def busy(self, cli: CLISignIn) -> float:
        before = time.monotonic()
        with (
            self.assertRaises(CLISignInError) as caught,
            self.assertLogs("nest.signal", "INFO") as logs,
        ):
            cli.start()
        self.assertEqual((caught.exception.reason, caught.exception.status), ("busy", 503))
        self.assertEqual(logs.output, ["INFO:nest.signal:signal cli_start outcome=busy"])
        return time.monotonic() - before

    def test_starts_beyond_the_waiting_ones_are_refused_at_once(self):
        cli = self.cli(waiting_starts=2, start_wait=20)
        entered, go = threading.Event(), threading.Event()
        running, most = [0], [0]

        def create(**_):
            running[0] += 1
            most[0] = max(most[0], running[0])
            entered.set()
            go.wait(20)
            running[0] -= 1
            return mock.Mock()

        self.store.create.side_effect = create
        with ThreadGroup() as group:
            for _ in range(3):
                group.run(cli.start)
            entered.wait(10)
            wait_for(lambda: cli._turns._places._value == 0)
            self.assertLess(self.busy(cli), 5)
            go.set()
        self.assertEqual((group.errors, len(group.results), most), ([], 3, [1]))
        cli.start()  # and it works again

    def test_a_start_waits_only_so_long(self):
        cli = self.cli(start_wait=0.1)
        with cli._turns.take() as mine:
            self.assertTrue(mine)
            self.assertLess(self.busy(cli), 5)
            self.store.create.assert_not_called()
        cli.start()

    def test_a_failed_start_gives_its_turn_back(self):
        cli = self.cli(waiting_starts=0, start_wait=0.1)
        self.store.create.side_effect = RuntimeError("database away")
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                cli.start()
        self.store.create.side_effect = None
        cli.start()

    def test_a_full_table_is_busy(self):
        cli = self.cli()
        self.store.create.side_effect = TooManyPendingCLILoginsError()
        self.busy(cli)

    def test_the_bounds(self):
        self.assertEqual((module.MAX_WAITING_STARTS, module.START_WAIT), (20, 5.0))


def wait_for(condition) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.01)


class ThreadGroup:
    """Runs calls on threads and joins them; keeps their results and errors."""

    def __enter__(self):
        self.threads: list[threading.Thread] = []
        self.results: list[object] = []
        self.errors: list[Exception] = []
        return self

    def run(self, call, *args) -> None:
        def body():
            try:
                self.results.append(call(*args))
            except Exception as exc:  # noqa: BLE001 - returned to the test to assert on
                self.errors.append(exc)

        thread = threading.Thread(target=body, daemon=True)
        thread.start()
        self.threads.append(thread)

    def __exit__(self, *_):
        for thread in self.threads:
            thread.join(timeout=30)
