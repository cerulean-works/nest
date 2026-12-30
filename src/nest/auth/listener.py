"""
Connections of the web listener ([`auth.AuthHTTPServer`]).

Each connection has one request and a thread of its own. Waiting for the request, that is
its line, headers and body together, may take [`listener.REQUEST_SECONDS`]. Time in a
handler or in sending the answer doesn't count.

At most [`listener.connection_limit`] connections are open at once. One more closes the
connection that has waited longest for its request, never one whose request is being
answered. When every connection is being answered, the new one gets a `503` instead.

A closed connection keeps its file and its thread until that thread has seen the end of
its read, which waits for no client. So for a moment a few more files than the limit can
be open.
"""

from __future__ import annotations

import io
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

from .._logging import get_logger

logger = get_logger("nest.auth")

__all__ = [
    "MAX_CONNECTIONS",
    "REQUEST_SECONDS",
    "RETRY_AFTER",
    "LimitedHTTPServer",
    "LimitedRequestHandler",
    "RequestNotReceivedError",
    "connection_limit",
]

REQUEST_SECONDS = 30.0
"""Most seconds a connection waits for its request."""

MAX_CONNECTIONS = 1000
"""Most connections open at once, if the process may open twice as many files."""

RETRY_AFTER = 5
"""Seconds after which a refused client may try again."""

_LOG_EVERY = 60.0
"""Seconds between two log lines that say the same about the limit."""

_REFUSAL_TEXT = b"Nest is busy. Try again in a few seconds.\n"
_REFUSAL = (
    b"HTTP/1.0 503 Service Unavailable\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"Content-Length: %d\r\n"
    b"Cache-Control: no-store\r\n"
    b"Retry-After: %d\r\n\r\n%s" % (len(_REFUSAL_TEXT), RETRY_AFTER, _REFUSAL_TEXT)
)


def connection_limit() -> int:
    """
    [`listener.MAX_CONNECTIONS`], or half of the files this process may open if that is
    lower: the gRPC server, the database and SSH need files too.
    """
    try:
        import resource
    except ImportError:  # Windows
        return MAX_CONNECTIONS
    files = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    if files == resource.RLIM_INFINITY:
        return MAX_CONNECTIONS
    return max(1, min(MAX_CONNECTIONS, files // 2))


class RequestNotReceivedError(TimeoutError):
    """The request didn't arrive in time, or its connection was closed for another one.
    There is nobody to answer."""


class _Connection:
    """One open connection. The server's lock guards every attribute but `socket`."""

    def __init__(self, sock: socket.socket, now: float):
        self.socket = sock
        self.waited = 0.0
        self.waiting_since: float | None = now
        """When it began to wait for more of its request; `None` while it is answered."""
        self.closed = False

    def total(self, now: float) -> float:
        since = self.waiting_since
        return self.waited + (now - since if since is not None else 0.0)


class _RequestReader(io.RawIOBase):
    """Reads a connection's request and counts the time it waits for it."""

    def __init__(self, server: LimitedHTTPServer, connection: _Connection, timeout: float | None):
        self._server = server
        self._connection = connection
        self._timeout = timeout

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        connection = self._connection
        left = self._server.begin_wait(connection)
        try:
            connection.socket.settimeout(left)
            return connection.socket.recv_into(buffer)
        except TimeoutError:
            raise RequestNotReceivedError("The request did not arrive in time") from None
        finally:
            self._server.end_wait(connection)
            connection.socket.settimeout(self._timeout)


class LimitedRequestHandler(BaseHTTPRequestHandler):
    """A handler whose `rfile` counts the time spent waiting for the request."""

    def setup(self):
        super().setup()
        self.rfile.close()
        server = cast("LimitedHTTPServer", self.server)
        self.rfile = io.BufferedReader(
            _RequestReader(server, server.connection_of(self.request), self.timeout)
        )


class LimitedHTTPServer(ThreadingHTTPServer):
    """An HTTP server with a limited number of connections. See the module."""

    daemon_threads = True
    request_queue_size = 128
    request_seconds = REQUEST_SECONDS

    def __init__(self, address: tuple[str, int], handler: type[LimitedRequestHandler]):
        self.max_connections = connection_limit()
        self._connections: dict[Any, _Connection] = {}
        self._lock = threading.Lock()
        self._logged_at: dict[bool, float] = {}  # Whether it admitted -> when.
        super().__init__(address, handler)

    # One connection -----------------------------------------------------------

    def connection_of(self, request: Any) -> _Connection:
        with self._lock:
            connection = self._connections.get(request)
        if connection is None:  # Closed for another one before its thread ran.
            connection = _Connection(request, time.monotonic())
            connection.closed = True
        return connection

    def begin_wait(self, connection: _Connection) -> float:
        """The seconds `connection` may wait for more of its request."""
        with self._lock:
            now = time.monotonic()
            left = self.request_seconds - connection.total(now)
            if connection.closed or left <= 0:
                raise RequestNotReceivedError("The request did not arrive in time")
            if connection.waiting_since is None:
                connection.waiting_since = now
            return left

    def end_wait(self, connection: _Connection) -> None:
        with self._lock:
            connection.waited = connection.total(time.monotonic())
            connection.waiting_since = None
            if connection.closed:
                raise RequestNotReceivedError("The connection was closed for another one")
            if connection.waited >= self.request_seconds:
                raise RequestNotReceivedError("The request did not arrive in time")

    # All connections ----------------------------------------------------------

    def process_request(self, request: Any, client_address: Any) -> None:
        if self._admit(request):
            super().process_request(request, client_address)
        else:
            self._refuse(request)

    def shutdown_request(self, request: Any) -> None:
        # Every accepted connection ends here, also one whose thread didn't start. Its
        # place is free before it is closed, so a new one doesn't close another for it.
        with self._lock:
            self._connections.pop(request, None)
        super().shutdown_request(request)

    def _admit(self, request: Any) -> bool:
        with self._lock:
            now = time.monotonic()
            closed = None
            full = len(self._connections) >= self.max_connections
            if full:
                waiting = [
                    item for item in self._connections.items() if item[1].waiting_since is not None
                ]
                if waiting:
                    key, closed = max(waiting, key=lambda item: item[1].total(now))
                    closed.closed = True
                    del self._connections[key]
                    try:
                        # Ends its read; its own thread closes it.
                        closed.socket.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
            admitted = not full or closed is not None
            if admitted:
                self._connections[request] = _Connection(request, now)
            last = self._logged_at.get(admitted)
            log = full and (last is None or now - last >= _LOG_EVERY)
            if log:
                self._logged_at[admitted] = now
        if log:
            logger.warning(
                "Web listener at its limit connections=%d %s",
                self.max_connections,
                "closing the ones that wait longest for their request"
                if admitted
                else "refusing new ones, every connection is being answered",
            )
        return admitted

    def _refuse(self, request: Any) -> None:
        """Answers without a thread, so without waiting for the client."""
        try:
            request.setblocking(False)
            try:
                # Closing with unread data would reset the connection before the answer.
                request.recv(65536)
            except BlockingIOError:
                pass
            request.send(_REFUSAL)
        except OSError:
            pass
        self.shutdown_request(request)
