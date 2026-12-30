"""The connections of the web listener: how long one waits for its request, and how many
there are (`nest.auth.listener`)."""

import contextlib
import logging
import resource
import select
import socket
import threading
import time
from unittest import mock

import pytest
from test_google_auth import Browser, GoogleSignInFlowTests

from nest.auth import LOGIN_PATH, SIGN_IN_COOKIE, listener
from nest.auth.listener import LimitedHTTPServer, LimitedRequestHandler, connection_limit

SECONDS = 0.6
"""The time a request may take to arrive in these tests."""


class _Handler(LimitedRequestHandler):
    timeout = 30

    def log_message(self, format, *args):
        pass

    def _answer(self, body: bytes) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        server = self.server
        assert isinstance(server, _Server)
        if self.path == "/held":
            server.entered.release()
            assert server.leave.wait(20)
        elif self.path == "/slow":
            time.sleep(SECONDS * 2)
        elif self.path == "/large":
            for _ in range(20):
                self._answer(b"x" * 400_000)
            return
        self._answer(b"ok")

    def do_POST(self):
        if self.path == "/slow":
            time.sleep(SECONDS * 2)
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self._answer(b"got " + body)


class _Server(LimitedHTTPServer):
    request_seconds = SECONDS

    def __init__(self, limit: int):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.max_connections = limit
        self.entered = threading.Semaphore(0)
        self.leave = threading.Event()
        self.accepted = 0

    def _admit(self, request):
        try:
            return super()._admit(request)
        finally:
            self.accepted += 1

    def open_connections(self) -> int:
        with self._lock:
            return len(self._connections)


@pytest.fixture
def serve():
    with contextlib.ExitStack() as stack:

        def start(limit: int = 100) -> _Server:
            server = _Server(limit)
            stack.callback(server.server_close)
            stack.callback(server.shutdown)
            stack.callback(server.leave.set)
            threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
            return server

        yield start


def connect(server, data: bytes = b"") -> socket.socket:
    return connect_to(server.server_address[:2], data)


def connect_to(address, data: bytes = b"") -> socket.socket:
    client = socket.create_connection(address, timeout=20)
    if data:
        client.sendall(data)
    return client


def read(client: socket.socket) -> bytes:
    """Everything until the server closes; empty when it closes without an answer."""
    data = b""
    with client, contextlib.suppress(ConnectionError):
        while piece := client.recv(65536):
            data += piece
    return data


def get(server, path: str = "/") -> bytes:
    return read(connect(server, f"GET {path} HTTP/1.0\r\n\r\n".encode()))


def until(condition) -> None:
    end = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < end
        time.sleep(0.005)


# The time to send a request.


@pytest.mark.parametrize(
    "start",
    [
        b"GET /",
        b"GET / HTTP/1.0\r\nX-A: ",
        b"POST / HTTP/1.0\r\nContent-Length: 4000\r\n\r\n",
    ],
    ids=["line", "headers", "body"],
)
def test_a_request_that_keeps_arriving_slowly_ends_at_the_limit(serve, start):
    client = connect(serve(), start)
    began = time.monotonic()
    client.settimeout(0.05)
    data = None
    while data is None and time.monotonic() - began < 10:
        try:
            client.sendall(b"a")
            data = client.recv(100)
        except TimeoutError:
            continue
        except ConnectionError:
            data = b""
    client.close()
    assert data == b""  # No answer.
    assert SECONDS * 0.9 < time.monotonic() - began < SECONDS * 4


def test_a_connection_without_a_request_ends_at_the_limit(serve):
    server = serve()
    began = time.monotonic()
    assert read(connect(server)) == b""
    assert SECONDS * 0.9 < time.monotonic() - began < SECONDS * 4
    until(lambda: server.open_connections() == 0)


def test_the_parts_of_a_request_share_the_limit(serve):
    client = connect(serve(), b"POST / HTTP/1.0\r\n")
    time.sleep(SECONDS * 0.6)
    client.sendall(b"Content-Length: 5\r\n\r\n")
    time.sleep(SECONDS * 0.6)
    with contextlib.suppress(ConnectionError):
        client.sendall(b"hello")
    assert read(client) == b""


def test_only_the_wait_for_the_request_counts(serve):
    server = serve()
    assert get(server, "/slow").endswith(b"ok")
    # The body is read after a long check.
    client = connect(server, b"POST /slow HTTP/1.0\r\nContent-Length: 5\r\n\r\n")
    time.sleep(SECONDS * 2.2)
    client.sendall(b"hello")
    assert read(client).endswith(b"got hello")


def test_a_slow_download_finishes(serve):
    client = connect(serve(), b"GET /large HTTP/1.0\r\n\r\n")
    began, size = time.monotonic(), 0
    while piece := client.recv(200_000):
        size += len(piece)
        time.sleep(0.03)
    client.close()
    assert size > 8_000_000
    assert time.monotonic() - began > SECONDS


# The number of connections.


def test_one_more_connection_closes_the_one_that_waits_longest(serve):
    server = serve(limit=3)
    server.request_seconds = 30
    clients = []
    for number in range(3):
        clients.append(connect(server, b"POST / HTTP/1.0\r\nContent-Length: 2\r\n\r\n"))
        until(lambda n=number: server.open_connections() == n + 1)
        time.sleep(0.02)
    assert get(server).endswith(b"ok")
    assert read(clients[0]) == b""
    for client in clients[1:]:
        client.sendall(b"hi")
        assert read(client).endswith(b"got hi")
    until(lambda: server.open_connections() == 0)


def test_the_longest_wait_counts_not_the_oldest_connection(serve):
    server = serve(limit=2)
    server.request_seconds = 30
    oldest = connect(server, b"POST /slow HTTP/1.0\r\nContent-Length: 2\r\n\r\n")
    until(lambda: server.open_connections() == 1)
    time.sleep(SECONDS)
    waiting = connect(server, b"GET /")
    time.sleep(SECONDS * 1.3)  # `oldest` waits for its body only since a moment ago.
    assert get(server).endswith(b"ok")
    assert read(waiting) == b""
    oldest.sendall(b"hi")
    assert read(oldest).endswith(b"got hi")


def test_a_connection_that_is_answered_is_never_closed(serve):
    server = serve(limit=2)
    server.request_seconds = 30
    answered = connect(server, b"GET /held HTTP/1.0\r\n\r\n")
    assert server.entered.acquire(timeout=10)
    waiting = connect(server)
    until(lambda: server.open_connections() == 2)
    assert get(server).endswith(b"ok")
    assert read(waiting) == b""
    server.leave.set()
    assert read(answered).endswith(b"ok")


def test_a_connection_is_refused_at_once_while_all_are_answered(serve, caplog):
    server = serve(limit=2)
    answered = [connect(server, b"GET /held HTTP/1.0\r\n\r\n") for _ in range(2)]
    for _ in answered:
        assert server.entered.acquire(timeout=10)
    threads = threading.active_count()
    with caplog.at_level(logging.WARNING, logger="nest"):
        for _ in range(5):
            began = time.monotonic()
            answer = get(server)
            assert time.monotonic() - began < SECONDS
            assert answer.startswith(b"HTTP/1.0 503 ")
            assert b"\r\nRetry-After: 5\r\n" in answer
            assert answer.endswith(b"Nest is busy. Try again in a few seconds.\n")
    assert threading.active_count() <= threads
    # One line, not one for each connection.
    assert sum("at its limit" in r.getMessage() for r in caplog.records) == 1
    server.leave.set()
    for client in answered:
        assert read(client).endswith(b"ok")
    until(lambda: server.open_connections() == 0)
    assert get(server).endswith(b"ok")


def test_a_refusal_waits_for_no_client(serve):
    server = serve(limit=2)
    answered = [connect(server, b"GET /held HTTP/1.0\r\n\r\n") for _ in range(2)]
    for _ in answered:
        assert server.entered.acquire(timeout=10)
    silent = [connect(server) for _ in range(5)]
    began = time.monotonic()
    assert get(server).startswith(b"HTTP/1.0 503 ")
    assert time.monotonic() - began < 2
    for client in silent:
        assert read(client).startswith(b"HTTP/1.0 503 ")
    server.leave.set()
    for client in answered:
        assert read(client).endswith(b"ok")


def test_the_whole_wait_counts_not_the_current_read(serve):
    server = serve(limit=2)
    server.request_seconds = 30
    slow = connect(server, b"GET /")
    until(lambda: server.open_connections() == 1)
    time.sleep(SECONDS)
    silent = connect(server)
    until(lambda: server.open_connections() == 2)
    for _ in range(5):  # Its current read is always the newest.
        slow.sendall(b"a")
        time.sleep(0.05)
    assert get(server).endswith(b"ok")
    assert read(slow) == b""
    silent.sendall(b"GET / HTTP/1.0\r\n\r\n")
    assert read(silent).endswith(b"ok")


@pytest.mark.parametrize("path", ["/", None], ids=["answered", "closed by its client"])
def test_a_finished_connection_costs_no_waiting_one_its_place(serve, path):
    server = serve(limit=2)
    server.request_seconds = 30
    waiting = connect(server, b"GET /")
    until(lambda: server.open_connections() == 1)
    closing, go = threading.Event(), threading.Event()
    real = LimitedHTTPServer.close_request

    def close_request(request):
        if not closing.is_set():
            closing.set()
            assert go.wait(20)
        real(server, request)

    with mock.patch.object(server, "close_request", close_request):
        finished = connect(server, b"GET / HTTP/1.0\r\n\r\n" if path else b"")
        if path is None:
            finished.close()
        assert closing.wait(10)
        # The new one takes the place of the connection that is being closed.
        new = connect(server, b"POST / HTTP/1.0\r\nContent-Length: 2\r\n\r\n")
        until(lambda: server.accepted == 3)
        go.set()
    waiting.sendall(b" HTTP/1.0\r\n\r\n")
    assert read(waiting).endswith(b"ok")
    new.sendall(b"hi")
    assert read(new).endswith(b"got hi")
    finished.close()
    until(lambda: server.open_connections() == 0)


def test_data_that_arrives_after_the_limit_is_not_used(serve):
    server = serve()
    ours, theirs = socket.socketpair()
    with ours, theirs:
        connection = listener._Connection(ours, time.monotonic())
        reader = listener._RequestReader(server, connection, 7)
        real = server.begin_wait

        def begin_wait(connection):
            left = real(connection)
            time.sleep(SECONDS * 1.1)  # The thread doesn't run for a while.
            theirs.sendall(b"GET /")
            return left

        with mock.patch.object(server, "begin_wait", begin_wait), pytest.raises(TimeoutError):
            reader.readinto(bytearray(10))


def test_closing_and_refusing_are_each_logged_once_a_minute(serve, caplog):
    server = serve(limit=1)
    server.request_seconds = 30
    with caplog.at_level(logging.WARNING, logger="nest"):
        silent = []
        for number in range(3):  # Each closes the one before.
            silent.append(connect(server))
            until(lambda n=number: server.accepted == n + 1)
        held = connect(server, b"GET /held HTTP/1.0\r\n\r\n")
        assert server.entered.acquire(timeout=10)
        for client in silent:
            assert read(client) == b""
        for _ in range(3):
            assert get(server).startswith(b"HTTP/1.0 503 ")
        server.leave.set()
        assert read(held).endswith(b"ok")
        until(lambda: server.open_connections() == 0)
        lines = [record.getMessage() for record in caplog.records]
        assert ["closing" in lines[0], "refusing" in lines[1], len(lines)] == [True, True, 2]
        server._logged_at = {key: at - 60 for key, at in server._logged_at.items()}
        first = connect(server)
        until(lambda: server.open_connections() == 1)
        assert get(server).endswith(b"ok")
        assert read(first) == b""
        assert "closing" in caplog.records[2].getMessage()


def test_a_connection_whose_thread_does_not_start_is_not_counted(serve, capsys):
    server = serve(limit=1)
    server.request_seconds = 30
    with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")):
        assert get(server) == b""
    until(lambda: server.open_connections() == 0)
    assert get(server).endswith(b"ok")


def test_a_connection_closed_before_its_thread_runs_has_no_answer(serve, capsys):
    server = serve()
    client = connect(server, b"")
    until(lambda: server.open_connections() == 1)
    with server._lock:
        [request] = server._connections
        gone = server._connections.pop(request)
    replaced = server.connection_of(request)
    assert replaced.closed and replaced is not gone
    with pytest.raises(TimeoutError):
        server.begin_wait(replaced)
    client.close()
    assert "Traceback" not in capsys.readouterr().err


def test_data_that_arrives_as_a_connection_is_closed_is_not_used(serve):
    server = serve()
    connection = listener._Connection(mock.Mock(), time.monotonic())
    server.begin_wait(connection)
    connection.closed = True
    with pytest.raises(TimeoutError):
        server.end_wait(connection)


def test_a_refused_client_reads_the_whole_answer(serve):
    server = serve()
    with socket.create_server(("127.0.0.1", 0)) as accepting:
        client = connect_to(accepting.getsockname(), b"GET / HTTP/1.0\r\n\r\n")
        request, _ = accepting.accept()
        assert select.select([request], [], [], 10)[0]
        server._refuse(request)
        answer = b""
        with client:
            while piece := client.recv(65536):
                answer += piece
            # A reset could make a client drop the answer.
            assert client.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
    assert answer.endswith(b"Try again in a few seconds.\n")


@pytest.mark.parametrize(
    ("files", "limit"),
    [
        (1024, 512),
        (1999, 999),
        (2000, 1000),
        (524288, 1000),
        (resource.RLIM_INFINITY, 1000),
        (1, 1),
    ],
)
def test_the_limit_is_read_when_the_listener_starts(files, limit):
    with mock.patch("resource.getrlimit", return_value=(files, resource.RLIM_INFINITY)):
        assert connection_limit() == limit
        with LimitedHTTPServer(("127.0.0.1", 0), _Handler) as server:
            assert server.max_connections == limit
    assert (listener.REQUEST_SECONDS, LimitedHTTPServer.request_seconds) == (30, 30)
    assert LimitedHTTPServer.request_queue_size == 128


# The Controller's own listener.


class SignInListenerTests(GoogleSignInFlowTests):
    def setUp(self):
        super().setUp()
        assert self.service.server is not None
        self.server = self.service.server

    def test_a_body_that_never_arrives_is_no_failure_of_nest(self):
        self.server.request_seconds = SECONDS
        with self.assertNoLogs("nest", "WARNING"):
            client = connect(
                self.server,
                b"POST /auth/cli/start HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                b"Content-Length: 40\r\n\r\n",
            )
            self.assertEqual(read(client), b"")

    def test_a_fifth_of_the_connections_may_finish_a_sign_in_at_once(self):
        places = 0
        while self.server.callbacks.acquire(blocking=False):
            places += 1
        self.assertEqual(places, max(1, self.server.max_connections // 5))
        self.server.callbacks = threading.BoundedSemaphore(2)
        browser = Browser()
        callback = self.start(browser)
        entered, leave = threading.Semaphore(0), threading.Event()
        exchange = self.sign_in._exchange

        def slow(*args):
            entered.release()
            assert leave.wait(20)
            return exchange(*args)

        results = []
        with mock.patch.object(self.sign_in, "_exchange", slow):
            threads = [
                threading.Thread(target=lambda: results.append(self.login()[1])) for _ in range(2)
            ]
            for thread in threads:
                thread.start()
            for _ in threads:
                self.assertTrue(entered.acquire(timeout=10))
            status, headers, body = browser.get(callback)
            self.assertEqual((status, headers["Retry-After"]), (503, "5"), body)
            self.assertIn("Load this page again", body)
            self.assertIn(SIGN_IN_COOKIE, browser.cookies)
            # Any other page is served.
            self.assertEqual(Browser().get(self.base + LOGIN_PATH)[0], 302)
            leave.set()
            for thread in threads:
                thread.join(20)
        self.assertEqual(results, [200, 200])
        # The same page works once there is room.
        self.assertEqual(browser.get(callback)[0], 200)

    def test_a_refused_sign_in_gives_its_place_back(self):
        self.server.callbacks = threading.BoundedSemaphore(1)
        for _ in range(3):
            status, _, _ = Browser().get(f"{self.redirect_url}?state=x&code=y")
            self.assertEqual(status, 400)


# Only this file's tests of that class.
for _name in [n for n in dir(GoogleSignInFlowTests) if n.startswith("test_")]:
    setattr(SignInListenerTests, _name, None)
del GoogleSignInFlowTests
