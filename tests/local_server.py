"""A local HTTP server that gives every request the same answer, such as a redirect to
another one, and records the requests."""

from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REDIRECTS = (301, 302, 303, 307, 308)


class LocalServer:
    """Runs on 127.0.0.1 until `test` ends. `requests` has the method of each request."""

    def __init__(
        self,
        test: unittest.TestCase,
        status: int,
        body: object = None,
        *,
        location: str | None = None,
    ):
        requests: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def answer(self):
                requests.append(self.command)
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                data = json.dumps(body).encode()
                self.send_response(status)
                if location is not None:
                    self.send_header("Location", location)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = answer

        self.requests = requests
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
