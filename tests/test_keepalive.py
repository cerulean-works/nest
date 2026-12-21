"""
Client keepalive (#350): a dead connection fails within about the keepalive
interval plus its timeout, not at the call's deadline, and the next call reconnects.

The SDK's channel options ([`client.channel_options`]) go through a local TCP proxy
that can blackhole an open connection: it keeps both sockets open but discards
every byte, the way a stalled edge or a dropped NAT entry looks to the client.
The intervals are shortened to seconds; the configuration's range checks apply
only to the environment, not to these direct `ClientConfig`s.
"""

from __future__ import annotations

import os
import selectors
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from concurrent import futures
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest import mock

import cloudpickle
import grpc
from hosted_fixture import CertificateAuthority, envoy_ports
from test_public_gateway import CLIENT, _edge_bind_address, _proxy_v2_header, render

from nest import client as nest_client
from nest.client import channel_options, execute_remote, source_setting
from nest.config import (
    DEFAULT_HOSTED_KEEPALIVE,
    DEFAULT_KEEPALIVE_TIMEOUT,
    ClientConfig,
    ConfigError,
    RpcPolicy,
    load_client_config,
)
from nest.errors import EXECUTION_ID_METADATA
from nest.execution import Execution
from nest.proto import execution_pb2, execution_pb2_grpc
from nest.remote import Resources
from nest.rpc_guard import server_options

KEEPALIVE = 1.0
KEEPALIVE_TIMEOUT = 1.0
SLACK = 3.0
"""Seconds beyond keepalive + timeout allowed for grpc's timers and thread start-up."""
QUIET = 0.5
"""Seconds a local connection needs to answer the PINGs a reply sets off."""

SERVICE = "nest.ExecutionService"
"""The gateway routes only this service's paths; the test method is not one of its RPCs."""
METHOD = f"/{SERVICE}/KeepaliveTestWait"

ENVOY = os.environ.get("NEST_TEST_ENVOY", "").strip() or shutil.which("envoy")
ENVOY_REQUIRED = os.environ.get("NEST_TEST_ENVOY_REQUIRED", "").strip() == "1"


class BlackholeProxy:
    """
    A TCP proxy to `target`. While `blackholed` is set, the connections open at
    that moment read and discard everything in both directions; connections
    accepted later are forwarded normally. As the gateway's edge proxy, it
    connects from `source` and sends `header(client_port)` (PROXY protocol) first.
    """

    def __init__(
        self,
        target: tuple[str, int],
        source: str | None = None,
        header: Callable[[int], bytes] | None = None,
    ):
        self.target = target
        self.source = source
        self.header = header
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.address = f"127.0.0.1:{self.listener.getsockname()[1]}"
        self.blackholed = threading.Event()
        self.accepted = 0
        self.closed = threading.Semaphore(0)
        """Released once for each relayed connection either side has closed."""
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        self.listener.settimeout(0.1)
        while not self._stop.is_set():
            try:
                client, (_, client_port) = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.accepted += 1
            source = (self.source, 0) if self.source else None
            upstream = socket.create_connection(self.target, source_address=source)
            if self.header is not None:
                upstream.sendall(self.header(client_port))
            dead = self.blackholed.is_set()
            threading.Thread(target=self._pump, args=(client, upstream, dead), daemon=True).start()

    def _pump(self, client: socket.socket, upstream: socket.socket, dead: bool) -> None:
        peers = {client: upstream, upstream: client}
        with selectors.DefaultSelector() as selector:
            for sock in peers:
                selector.register(sock, selectors.EVENT_READ)
            try:
                while not self._stop.is_set():
                    for key, _ in selector.select(0.1):
                        sock = cast(socket.socket, key.fileobj)
                        data = sock.recv(65536)
                        if not data:
                            return
                        dead = dead or self.blackholed.is_set()
                        if not dead:
                            peers[sock].sendall(data)
            except OSError:
                return
            finally:
                client.close()
                upstream.close()
                self.closed.release()

    def await_close(self, timeout: float = 10) -> bool:
        """Waits until a relayed connection is closed, such as the dead one the
        client dropped. The client's channel can still count that connection as
        ready for a moment afterwards: before a reconnect call, also wait for
        [`_ProxiedServer.watch_for_drop`]."""
        return self.closed.acquire(timeout=timeout)

    def close(self) -> None:
        self._stop.set()
        self.listener.close()
        self._thread.join(5)


class _ProxiedServer(unittest.TestCase):
    """A server whose one method answers at once, or for `b"wait"` only once
    `release` is set, and a [`BlackholeProxy`] (`self.proxy`) the test points at it."""

    def start_server(self, options: list[tuple[str, int]]) -> int:
        self.started = threading.Event()
        self.release = threading.Event()
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=8), options=options)
        server.add_generic_rpc_handlers(
            (
                grpc.method_handlers_generic_handler(
                    SERVICE, {"KeepaliveTestWait": grpc.unary_unary_rpc_method_handler(self._wait)}
                ),
            )
        )
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        self.addCleanup(server.stop, 0)
        self.addCleanup(self.release.set)
        return port

    def _wait(self, request: bytes, context: grpc.ServicerContext) -> bytes:
        if request == b"wait":
            self.started.set()
            self.release.wait(60)
        return b"ok"

    def proxied(self, proxy: BlackholeProxy) -> None:
        self.proxy = proxy
        self.addCleanup(proxy.close)

    def channel(self, **config) -> grpc.Channel:
        options = channel_options(ClientConfig(address=self.proxy.address, **config))
        channel = grpc.insecure_channel(self.proxy.address, options=options)
        self.addCleanup(channel.close)
        return channel

    @staticmethod
    def call(channel: grpc.Channel, request: bytes, timeout: float) -> bytes:
        return channel.unary_unary(METHOD)(request, timeout=timeout)

    def silent_call_on_a_blackholed_connection(
        self, channel: grpc.Channel, deadline: float
    ) -> tuple[grpc.Call, float]:
        """Starts a silent call, blackholes its connection, and times its failure."""
        self.assertEqual(self.call(channel, b"", 5), b"ok")
        outcome: list[grpc.RpcError] = []

        def silent() -> None:
            try:
                self.call(channel, b"wait", deadline)
            except grpc.RpcError as exc:
                outcome.append(exc)

        thread = threading.Thread(target=silent)
        thread.start()
        self.assertTrue(self.started.wait(5))
        self.proxy.blackholed.set()
        blackholed_at = time.monotonic()
        thread.join(deadline + SLACK)
        elapsed = time.monotonic() - blackholed_at
        self.assertEqual(len(outcome), 1, outcome)
        self.assertIsInstance(outcome[0], grpc.RpcError)
        return cast(grpc.Call, outcome[0]), elapsed

    def watch_for_drop(self, channel: grpc.Channel) -> threading.Event:
        """
        Returns an event set once the channel, having been connected, leaves
        that state. Until then grpc still sends new calls to the old connection,
        even one already closing, and they fail with its close reason.
        """
        states: list[grpc.ChannelConnectivity] = []
        dropped = threading.Event()

        def watch(state: grpc.ChannelConnectivity) -> None:
            if grpc.ChannelConnectivity.READY in states and state in (
                grpc.ChannelConnectivity.IDLE,
                grpc.ChannelConnectivity.TRANSIENT_FAILURE,
                grpc.ChannelConnectivity.CONNECTING,
            ):
                dropped.set()
            states.append(state)

        channel.subscribe(watch)
        self.addCleanup(channel.unsubscribe, watch)
        return dropped

    def idle_blackholed_connection(self, channel: grpc.Channel) -> threading.Event:
        """
        Makes one call, lets the connection go quiet, blackholes it, and returns
        an event set once the channel leaves its connected state.
        """
        dropped = self.watch_for_drop(channel)
        self.assertEqual(self.call(channel, b"", 5), b"ok")
        # A reply makes grpc send a flow-control (BDP) PING, whose unanswered
        # timeout would close the connection by itself; let it be answered first.
        time.sleep(QUIET)
        self.proxy.blackholed.set()
        return dropped


class KeepaliveTests(_ProxiedServer):
    """Directly to a grpcio server that, like the gateway's Envoy, answers PINGs
    with or without a call."""

    def setUp(self):
        port = self.start_server(
            [
                ("grpc.keepalive_permit_without_calls", 1),
                ("grpc.http2.min_recv_ping_interval_without_data_ms", 0),
                ("grpc.http2.max_ping_strikes", 0),
            ]
        )
        self.proxied(BlackholeProxy(("127.0.0.1", port)))

    def test_a_dead_connection_fails_within_keepalive_and_timeout_then_reconnects(self):
        channel = self.channel(
            keepalive=KEEPALIVE, keepalive_timeout=KEEPALIVE_TIMEOUT, keepalive_without_calls=True
        )
        deadline = 60.0
        dropped = self.watch_for_drop(channel)
        error, elapsed = self.silent_call_on_a_blackholed_connection(channel, deadline)
        self.assertEqual(error.code(), grpc.StatusCode.UNAVAILABLE, error)
        self.assertLess(elapsed, KEEPALIVE + KEEPALIVE_TIMEOUT + SLACK)
        # Far from the call's own deadline.
        self.assertLess(elapsed, deadline / 4)
        # The next call on the same channel opens a new connection and succeeds.
        self.assertTrue(dropped.wait(5))
        self.assertTrue(self.proxy.await_close())
        self.proxy.blackholed.clear()
        accepted = self.proxy.accepted
        started = time.monotonic()
        self.assertEqual(self.call(channel, b"", 5), b"ok")
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.proxy.accepted, accepted + 1)

    def test_in_call_keepalive_alone_also_fails_fast(self):
        # A Controller reached directly accepts PINGs only during a call.
        channel = self.channel(
            keepalive=KEEPALIVE, keepalive_timeout=KEEPALIVE_TIMEOUT, keepalive_without_calls=False
        )
        error, elapsed = self.silent_call_on_a_blackholed_connection(channel, 60.0)
        self.assertEqual(error.code(), grpc.StatusCode.UNAVAILABLE, error)
        self.assertLess(elapsed, KEEPALIVE + KEEPALIVE_TIMEOUT + SLACK)

    def test_without_keepalive_the_call_waits_for_its_deadline(self):
        channel = self.channel(keepalive=0.0)
        deadline = 4.0
        error, elapsed = self.silent_call_on_a_blackholed_connection(channel, deadline)
        self.assertEqual(error.code(), grpc.StatusCode.DEADLINE_EXCEEDED, error)
        self.assertGreater(elapsed, deadline - 1)

    def test_an_idle_dead_connection_is_dropped_before_the_next_call(self):
        channel = self.channel(
            keepalive=KEEPALIVE, keepalive_timeout=KEEPALIVE_TIMEOUT, keepalive_without_calls=True
        )
        dropped = self.idle_blackholed_connection(channel)
        # No call is open, yet the dead connection is noticed and closed.
        self.assertTrue(dropped.wait(KEEPALIVE + KEEPALIVE_TIMEOUT + SLACK))
        self.assertTrue(self.proxy.await_close())
        self.proxy.blackholed.clear()
        accepted = self.proxy.accepted
        started = time.monotonic()
        self.assertEqual(self.call(channel, b"", 5), b"ok")
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.proxy.accepted, accepted + 1)

    def test_without_idle_pings_an_idle_dead_connection_goes_unnoticed(self):
        channel = self.channel(
            keepalive=KEEPALIVE, keepalive_timeout=KEEPALIVE_TIMEOUT, keepalive_without_calls=False
        )
        dropped = self.idle_blackholed_connection(channel)
        self.assertFalse(dropped.wait(KEEPALIVE + KEEPALIVE_TIMEOUT + SLACK))


@unittest.skipUnless(
    ENVOY or ENVOY_REQUIRED, "set NEST_TEST_ENVOY to an Envoy binary to run the gateway tests"
)
class GatewayKeepaliveTests(_ProxiedServer):
    """
    The SDK's PINGs through the real gateway (the rendered `envoy.yaml`) to a
    server with the Controller's own PING policy: Envoy answers them, with or
    without a call, and never passes any upstream, where three in a row would be
    refused with `too_many_pings`. The blackhole proxy stands in for the edge.
    """

    def setUp(self):
        if not ENVOY:
            self.fail("NEST_TEST_ENVOY_REQUIRED=1 but no Envoy binary was found")
        port = self.start_server(server_options(RpcPolicy()))
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        certs = work / "certs"
        certs.mkdir()
        self.ca = CertificateAuthority()
        chain, key = self.ca.issue("localhost")
        (certs / "fullchain.pem").write_bytes(chain)
        (certs / "privkey.pem").write_bytes(key)
        edge = _edge_bind_address()
        result = render(
            work / "run",
            NEST_GRPC_PUBLIC_HOST="localhost",
            NEST_GRPC_EDGE_PROXY=f"{edge}/32",
            NEST_GRPC_UPSTREAM=f"127.0.0.1:{port}",
            NEST_GRPC_LISTEN_PORT="0",
            NEST_GRPC_ADMIN_PORT="0",
            NEST_GRPC_CERT_DIR=str(certs),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        log = work / "envoy.log"
        handle = self.enterContext(open(log, "w"))
        envoy = subprocess.Popen(
            [
                str(ENVOY),
                "-c",
                str(work / "run" / "envoy.yaml"),
                "--use-dynamic-base-id",
                "--log-level",
                "warning",
                "--admin-address-path",
                str(work / "run" / "admin.address"),
            ],
            stdout=handle,
            stderr=subprocess.STDOUT,
        )
        self.addCleanup(envoy.wait, 30)
        self.addCleanup(envoy.terminate)
        _, listen = envoy_ports(self, envoy, work / "run" / "admin.address", log, "Envoy")
        self.proxied(
            BlackholeProxy(
                ("127.0.0.1", listen),
                source=edge,
                header=lambda client_port: _proxy_v2_header(CLIENT, client_port, 443),
            )
        )

    def channel(self, **config) -> grpc.Channel:
        address = f"localhost:{self.proxy.address.rpartition(':')[2]}"
        options = channel_options(ClientConfig(address=address, **config))
        channel = grpc.secure_channel(
            address, grpc.ssl_channel_credentials(self.ca.pem), options=options
        )
        self.addCleanup(channel.close)
        return channel

    def test_pings_with_and_without_a_call_keep_one_connection(self):
        channel = self.channel(
            keepalive=KEEPALIVE, keepalive_timeout=KEEPALIVE_TIMEOUT, keepalive_without_calls=True
        )
        states: list[grpc.ChannelConnectivity] = []
        channel.subscribe(states.append)
        self.addCleanup(channel.unsubscribe, states.append)
        self.assertEqual(self.call(channel, b"", 5), b"ok")
        # Idle: a PING a second with no call open, Envoy answering.
        idle = threading.Event()
        idle.wait(4 * KEEPALIVE)
        # Silent: a PING a second for a call that sends nothing; were any passed
        # to the Controller, its third would end the call with too_many_pings.
        outcome: list[bytes] = []
        thread = threading.Thread(target=lambda: outcome.append(self.call(channel, b"wait", 30)))
        thread.start()
        self.assertTrue(self.started.wait(5))
        idle.wait(4 * KEEPALIVE)
        self.release.set()
        thread.join(10)
        self.assertEqual(outcome, [b"ok"])
        self.assertEqual(self.call(channel, b"", 5), b"ok")
        # One connection throughout: no GOAWAY, no reconnect.
        self.assertEqual(self.proxy.accepted, 1)
        ready = states.index(grpc.ChannelConnectivity.READY)
        self.assertEqual(set(states[ready:]), {grpc.ChannelConnectivity.READY}, states)

    def test_a_dead_connection_to_the_gateway_fails_fast_then_reconnects(self):
        channel = self.channel(
            keepalive=KEEPALIVE, keepalive_timeout=KEEPALIVE_TIMEOUT, keepalive_without_calls=True
        )
        dropped = self.watch_for_drop(channel)
        error, elapsed = self.silent_call_on_a_blackholed_connection(channel, 60.0)
        self.assertEqual(error.code(), grpc.StatusCode.UNAVAILABLE, error)
        self.assertLess(elapsed, KEEPALIVE + KEEPALIVE_TIMEOUT + SLACK)
        self.assertTrue(dropped.wait(5))
        self.assertTrue(self.proxy.await_close())
        self.proxy.blackholed.clear()
        self.release.set()
        self.assertEqual(self.call(channel, b"", 10), b"ok")
        self.assertEqual(self.proxy.accepted, 2)


EXECUTION_ID = "4795d3a88c544e069e0be05db9626b03"


class _SilentController(execution_pb2_grpc.ExecutionServiceServicer):
    """Admits `Execute` (sends its execution ID) and then waits, as for a long
    job; `GetExecution` waits once `silent` is set."""

    def __init__(self):
        self.executes = 0
        self.started = threading.Event()
        self.silent = threading.Event()
        self.release = threading.Event()

    def Execute(self, request, context):
        self.executes += 1
        context.send_initial_metadata(((EXECUTION_ID_METADATA, EXECUTION_ID),))
        self.started.set()
        self.release.wait(60)
        return execution_pb2.ExecuteResponse(result=cloudpickle.dumps(None))

    def GetExecution(self, request, context):
        if self.silent.is_set():
            self.started.set()
            self.release.wait(60)
        return execution_pb2.ExecutionStatus(execution_id=EXECUTION_ID, state="RUNNING")


class SdkBlackholeTests(unittest.TestCase):
    """
    The SDK's own calls on a connection that dies under them: they fail as a lost
    connection within about keepalive + timeout, are never sent again, and say
    the job may still run (#321's wording, not a cancellation).
    """

    def setUp(self):
        self.controller = _SilentController()
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=8))
        execution_pb2_grpc.add_ExecutionServiceServicer_to_server(self.controller, server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        self.addCleanup(server.stop, 0)
        self.addCleanup(self.controller.release.set)
        self.proxy = BlackholeProxy(("127.0.0.1", port))
        self.addCleanup(self.proxy.close)
        environment = {k: v for k, v in os.environ.items() if not k.startswith("NEST_")}
        environment.update(
            NEST_CONTROLLER_ADDRESS=self.proxy.address,
            NEST_PROJECT_ID="00000000-0000-0000-0000-000000000001",
            NEST_PROGRESS="off",
            NEST_CONTROLLER_KEEPALIVE="30",
        )
        self.enterContext(mock.patch.dict(os.environ, environment, clear=True))
        # The configured 30 s, shortened for the test; in-call PINGs only, as to
        # a Controller reached directly.
        options = nest_client.channel_options
        self.enterContext(
            mock.patch.object(
                nest_client,
                "channel_options",
                lambda config: options(
                    replace(config, keepalive=KEEPALIVE, keepalive_timeout=KEEPALIVE_TIMEOUT)
                ),
            )
        )

    def blackhole_when_started(self) -> None:
        def cut():
            if self.controller.started.wait(10):
                # Let what the Controller sent (the execution ID) reach the client.
                time.sleep(QUIET)
                self.proxy.blackholed.set()

        threading.Thread(target=cut, daemon=True).start()

    def test_a_remote_call_reports_a_lost_connection_and_is_not_resent(self):
        self.blackhole_when_started()
        started = time.monotonic()
        with source_setting(False), self.assertRaises(ConnectionError) as caught:
            execute_remote(lambda: None, Resources(), None)
        self.assertLess(time.monotonic() - started, QUIET + KEEPALIVE + KEEPALIVE_TIMEOUT + SLACK)
        message = str(caught.exception)
        self.assertIn("the connection timed out", message)
        self.assertIn("Its Slurm job may still be running", message)
        self.assertIn("a lost connection does not cancel it", message)
        self.assertIn("Nest never resends a call", message)
        self.assertIn(f"accepted this call as execution {EXECUTION_ID}", message)
        self.assertEqual(getattr(caught.exception, "execution_id", None), EXECUTION_ID)
        self.assertEqual(self.controller.executes, 1)
        self.assertEqual(self.proxy.accepted, 1)

    def test_a_status_read_fails_fast_and_says_it_submitted_nothing(self):
        self.controller.silent.set()
        self.blackhole_when_started()
        started = time.monotonic()
        with self.assertRaises(ConnectionError) as caught:
            Execution(EXECUTION_ID).status()
        self.assertLess(time.monotonic() - started, QUIET + KEEPALIVE + KEEPALIVE_TIMEOUT + SLACK)
        message = str(caught.exception)
        self.assertIn("the connection timed out", message)
        self.assertIn("submits nothing", message)
        self.assertNotIn("Slurm job", message)


class ControllerPingPolicyTests(unittest.TestCase):
    """The SDK's defaults stay within what the Controller (H06) accepts."""

    def test_controller_policy(self):
        options = dict(server_options(RpcPolicy()))
        self.assertEqual(options["grpc.http2.min_recv_ping_interval_without_data_ms"], 20_000)
        self.assertEqual(options["grpc.keepalive_permit_without_calls"], 0)
        # The shortest interval the SDK accepts is the Controller's floor, and the
        # default is above it.
        self.assertGreater(DEFAULT_HOSTED_KEEPALIVE * 1000, 20_000)
        with self.assertRaisesRegex(ConfigError, "KEEPALIVE"):
            load_client_config({"NEST_PROFILE": "local", "NEST_CONTROLLER_KEEPALIVE": "19"})

    def test_a_direct_controller_never_gets_pings_without_a_call(self):
        for env in (
            {"NEST_PROFILE": "local", "NEST_CONTROLLER_KEEPALIVE": "30"},
            {
                "NEST_CONTROLLER_ADDRESS": "controller.example:50051",
                "NEST_CONTROLLER_TLS": "true",
                "NEST_CONTROLLER_KEEPALIVE": "30",
            },
            # Main's Tailnet name reaches its Controller directly.
            {
                "NEST_CONTROLLER_ADDRESS": "nest-controller.tail8e5ba1.ts.net:50051",
                "NEST_CONTROLLER_TLS": "false",
                "NEST_CONTROLLER_KEEPALIVE": "30",
            },
        ):
            with self.subTest(env=env):
                options = dict(channel_options(load_client_config(env)))
                self.assertEqual(options["grpc.keepalive_time_ms"], 30_000)
                self.assertEqual(options["grpc.keepalive_permit_without_calls"], 0)
                self.assertEqual(
                    options["grpc.keepalive_timeout_ms"], int(DEFAULT_KEEPALIVE_TIMEOUT * 1000)
                )


if __name__ == "__main__":
    unittest.main()
