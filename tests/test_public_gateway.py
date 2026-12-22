"""H08: the public gRPC gateway and the Controller's bounded-pilot profile.

Four parts:

- The gateway's rendered Envoy configuration (`deploy/public-grpc/`) and its
  Traefik route keep the H06 transport contract: SNI, TLS 1.2+, ALPN h2, PROXY
  protocol only from the edge proxy, the path allowlist, no retries, no upstream
  PINGs, the idle and deadline bounds, connection and request limits, and access
  logs without headers. The renderer refuses unsafe or malformed values.
- `NEST_PUBLIC_PILOT=true` fails closed unless every pilot requirement holds.
- Audit records of gRPC calls carry the client address the gateway named.
- With an Envoy binary (`NEST_TEST_ENVOY`, or `envoy` on PATH; required when
  `NEST_TEST_ENVOY_REQUIRED=1`, as in CI), the real gateway runs in front of the
  real Controller, PostgreSQL and the fake login node, behind a local stand-in for
  Traefik's PROXY protocol passthrough. The SDK's hosted profile then signs,
  selects and runs through it, and TLS, authentication, revocation, origin bypass,
  rate limits, timeouts and the absence of duplicate submissions are checked
  end to end. No real host, DNS name, certificate authority or Cloudflare zone is
  contacted.
"""

import importlib.util
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.request
import uuid
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from ipaddress import ip_network
from pathlib import Path
from typing import ClassVar, cast
from unittest import mock

import cloudpickle
import grpc
from hosted_fixture import CertificateAuthority, envoy_ports
from test_registry_admission import _Base, browser

from nest import client as nest_client
from nest import config as nest_config
from nest.audit import AuditLog, audit_interface
from nest.client import execute_remote
from nest.config import (
    PUBLIC_GATEWAY_DEADLINE_MAX,
    PUBLIC_GATEWAY_IDLE_TIMEOUT,
    PUBLIC_PILOT_REQUIREMENTS,
    ConfigError,
    ControllerConfig,
    RpcPolicy,
    load_controller_config,
)
from nest.controller import ExecutionService, build_server, record_start
from nest.errors import RemoteAccessDeniedError, RpcTimeoutError
from nest.login import CredentialStore, NestSession
from nest.proto import execution_pb2, execution_pb2_grpc
from nest.rpc_guard import RpcGuard

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = ROOT / "deploy" / "public-grpc"
RESOURCES = types.SimpleNamespace(gpu=0, cpu=0, nodes=None)
CLIENT = "203.0.113.7"
"""The client address the stand-in edge proxy announces by PROXY protocol."""


# A lambda is pickled by value: the worker on the (fake) cluster cannot import tests.
answer_42 = lambda: 42


def render(out: Path, **env) -> subprocess.CompletedProcess:
    environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **env}
    return subprocess.run(
        ["/bin/sh", str(GATEWAY / "gateway-entrypoint.sh"), "--render", str(out)],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


@unittest.skipUnless(
    (GATEWAY / "gateway-entrypoint.sh").is_file(),
    "requires the repository's deploy/public-grpc files (absent in the Controller image)",
)
class GatewayConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def rendered(self, **env) -> str:
        result = render(self.out, NEST_GRPC_EDGE_PROXY="10.0.1.7/32", **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return (self.out / "envoy.yaml").read_text()

    def test_contract_of_the_rendered_configuration(self):
        text = self.rendered()
        listener, clusters = text.split("\n  clusters:\n")
        # TLS for the one public name, h2 only, TLS 1.2 or later, reloadable certificate.
        self.assertIn('server_names: ["grpc.nest.cerulean.works"]', text)
        self.assertIn('alpn_protocols: ["h2"]', text)
        self.assertIn("tls_minimum_protocol_version: TLSv1_2", text)
        self.assertIn(f"path: {self.out}/certificate-sds.yaml", text)
        sds = (self.out / "certificate-sds.yaml").read_text()
        self.assertIn("watched_directory: { path: /certs }", sds)
        # PROXY protocol is trusted only from the edge proxy's own address, which the
        # RBAC filter Envoy loads from edge-rbac.yaml admits, and nothing else.
        self.assertIn("envoy.filters.listener.proxy_protocol", text)
        # The file is alone in the watched directory (the state file is outside it).
        self.assertIn(f"path: {self.out}/edge/edge-rbac.yaml", text)
        self.assertIn(f"watched_directory: {{ path: {self.out}/edge }}", text)
        self.assertEqual(sorted(p.name for p in (self.out / "edge").iterdir()), ["edge-rbac.yaml"])
        rbac = (self.out / "edge" / "edge-rbac.yaml").read_text()
        self.assertIn('version_info: "10.0.1.7/32"', rbac)
        self.assertIn("action: ALLOW", rbac)
        self.assertEqual(rbac.count("direct_remote_ip"), 1)
        self.assertIn('direct_remote_ip: { address_prefix: "10.0.1.7", prefix_len: 32 }', rbac)
        self.assertIn("status=pinned", (self.out / "edge-proxy.state").read_text())
        # The per-request edge gate comes first among the HTTP filters and passes.
        self.assertIn(f"path: {self.out}/gate/edge-gate.yaml", text)
        self.assertIn(f"watched_directory: {{ path: {self.out}/gate }}", text)
        self.assertLess(
            text.index("name: edge_gate"), text.index("envoy.filters.http.local_ratelimit")
        )
        gate = (self.out / "gate" / "edge-gate.yaml").read_text()
        self.assertIn('version_info: "pass"', gate)
        self.assertIn("rules: { action: DENY, policies: {} }", gate)
        self.assertEqual(sorted(p.name for p in (self.out / "gate").iterdir()), ["edge-gate.yaml"])
        self.assertIn("use_remote_address: true", text)
        self.assertIn("xff_num_trusted_hops: 0", text)
        # Only the Nest service; everything else is 404.
        routes = [line.strip() for line in text.splitlines() if "match: { prefix:" in line]
        self.assertEqual(
            routes,
            [
                '- match: { prefix: "/nest.ExecutionService/", grpc: {} }',
                '- match: { prefix: "/" }',
            ],
        )
        self.assertIn("direct_response: { status: 404 }", text)
        # Deadlines and idle bounds match the Controller's pilot contract.
        self.assertIn(f"stream_idle_timeout: {PUBLIC_GATEWAY_IDLE_TIMEOUT:g}s", text)
        self.assertIn(f"grpc_timeout_header_max: {PUBLIC_GATEWAY_DEADLINE_MAX:g}s", text)
        self.assertIn("timeout: 0s", text)
        # Admission limits at the gateway.
        for needle in (
            "max_active_downstream_connections: 1024",
            "max_connections: 512",
            "envoy.filters.network.local_ratelimit",
            "envoy.filters.http.local_ratelimit",
            "rate_limited_as_resource_exhausted: true",
            "max_concurrent_streams: 16",
            "max_request_headers_kb: 16",
            "request_headers_timeout: 10s",
        ):
            self.assertIn(needle, text)
        # Never retried, never PINGs the Controller, admin only on loopback.
        self.assertNotIn("retry_policy", text)
        self.assertIn("max_retries: 0", clusters)
        self.assertNotIn("connection_keepalive", clusters)
        self.assertIn("connection_keepalive", listener)
        self.assertIn("address: 127.0.0.1, port_value: 9901", text)
        # The grpc-origin-only alias, never the generic `controller` name (#109).
        self.assertIn(
            'socket_address: { address: "controller-grpc-origin", port_value: 50051 }', clusters
        )
        self.assertIn("dns_lookup_family: V4_ONLY", clusters)
        # The access log names no header except the path.
        log = next(line for line in text.splitlines() if "inline_string" in line)
        self.assertEqual(log.count("%REQ("), 1)
        self.assertIn("%REQ(:PATH)%", log)

    def test_values_are_substituted(self):
        text = self.rendered(
            NEST_GRPC_PUBLIC_HOST="grpc.staging.example.org",
            NEST_GRPC_UPSTREAM="nest-controller:50052",
            NEST_GRPC_LISTEN_PORT="9443",
            NEST_GRPC_CERT_DIR="/run/certs",
        )
        self.assertIn('server_names: ["grpc.staging.example.org"]', text)
        self.assertIn('address: "nest-controller", port_value: 50052', text)
        self.assertIn("port_value: 9443", text)
        self.assertIn("/run/certs/fullchain.pem", (self.out / "certificate-sds.yaml").read_text())
        self.assertNotRegex(text, r"@[A-Z][A-Z_]*@")

    def start(self, addresses: str | None, **env) -> subprocess.CompletedProcess:
        """Runs the entrypoint (not --render) with a stub getent answering `addresses`
        and a stub Envoy that only reports it was started."""
        stubs = self.out / "stubs"
        stubs.mkdir(exist_ok=True)
        getent = stubs / "getent"
        if addresses is not None:
            getent.write_text(
                f'#!/bin/sh\nfor a in {addresses}; do echo "$a STREAM $2"; echo "$a DGRAM"; done\n'
            )
            getent.chmod(0o755)
        else:
            # Only the tools the script needs, so there is no getent anywhere on PATH.
            for tool in ("awk", "cat", "date", "dirname", "grep", "mkdir", "mv", "sed", "sort"):
                found = shutil.which(tool)
                assert found, tool
                (stubs / tool).symlink_to(found)
        envoy = stubs / "envoy"
        envoy.write_text(
            '#!/bin/sh\necho ENVOY-STARTED "$@"\n'
            '[ ! -e "$NEST_GRPC_RUN_DIR/admin.address" ] || echo STALE-ADMIN-ADDRESS\n'
        )
        envoy.chmod(0o755)
        environment = {
            "PATH": f"{stubs}:/usr/bin:/bin" if addresses is not None else str(stubs),
            "NEST_GRPC_EDGE_PROXY": "10.0.1.7/32",
            "NEST_GRPC_RUN_DIR": str(self.out / "run"),
            "NEST_ENVOY_BINARY": str(envoy),
            **env,
        }
        return subprocess.run(
            ["/bin/sh", str(GATEWAY / "gateway-entrypoint.sh")],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_port_zero_lets_envoy_bind_the_listener_and_admin_ports(self):
        """For tests only: Envoy binds port 0 itself and reports the admin port it got,
        so no other process can take a port between its choice and Envoy's bind (the
        "Address already in use" flake in PR #188). The upstream still needs a port."""
        text = self.rendered(NEST_GRPC_LISTEN_PORT="0", NEST_GRPC_ADMIN_PORT="0")
        self.assertIn("address: 127.0.0.1, port_value: 0 }", text)
        self.assertIn("address: 0.0.0.0, port_value: 0 }", text)
        refused = render(
            self.out / "upstream-zero",
            NEST_GRPC_EDGE_PROXY="10.0.1.7/32",
            NEST_GRPC_UPSTREAM="nest-controller:0",
        )
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("ports must be 1 to 65535, got '0'", refused.stderr)

        # A previous run's admin address is gone before Envoy starts, and Envoy is
        # told where to write its own.
        (self.out / "run").mkdir()
        (self.out / "run" / "admin.address").write_text("127.0.0.1:9")
        started = self.start("10.253.250.2", NEST_GRPC_ADMIN_PORT="0")
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertIn(f"--admin-address-path {self.out / 'run' / 'admin.address'}", started.stdout)
        self.assertNotIn("STALE-ADMIN-ADDRESS", started.stdout)

    def test_port_values_are_canonical_decimal(self):
        """Review of #190: 00 is port 0 for the watcher too (admin_get compares with 0),
        and a leading zero never makes a port octal."""
        text = self.rendered(NEST_GRPC_LISTEN_PORT="09443", NEST_GRPC_ADMIN_PORT="00")
        self.assertIn("address: 0.0.0.0, port_value: 9443 }", text)
        self.assertIn("address: 127.0.0.1, port_value: 0 }", text)
        # The value rendered is the one admin_get compares with 0, so with 00 the
        # watcher reads admin.address rather than dialing /dev/tcp/127.0.0.1/00.
        self.assertNotRegex(text, r"port_value: 0\d")

    def test_upstream_must_resolve_only_inside_grpc_origin(self):
        """#109: Envoy is not started when the upstream name also resolves elsewhere."""
        origin = {"NEST_GRPC_ORIGIN_SUBNET": "10.253.250.0/28"}
        accepted = self.start("10.253.250.2", **origin)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertIn("ENVOY-STARTED", accepted.stdout)
        self.assertIn("resolves only inside 10.253.250.0/28", accepted.stderr)
        refused = {
            "edge address": ("10.0.1.5", "outside grpc-origin"),
            "edge and origin": ("10.253.250.2 10.0.1.5", "outside grpc-origin"),
            "next subnet": ("10.253.250.16", "outside grpc-origin"),
            "IPv6": ("fd00::2", "not IPv4"),
            "unresolved": ("", "does not resolve"),
        }
        for label, (addresses, message) in refused.items():
            with self.subTest(label):
                result = self.start(addresses, **origin)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertNotIn("ENVOY-STARTED", result.stdout)
        for subnet in ("10.253.250.0", "10.253.250.0/31", "10.253.250.0/7", "fd00::/64", "x/28"):
            with self.subTest(subnet=subnet):
                result = self.start("10.253.250.2", NEST_GRPC_ORIGIN_SUBNET=subnet)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("NEST_GRPC_ORIGIN_SUBNET must be", result.stderr)

    def test_resolution_check_fails_closed_without_getent(self):
        result = self.start(None, NEST_GRPC_ORIGIN_SUBNET="10.253.250.0/28")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("getent is missing", result.stderr)
        self.assertNotIn("ENVOY-STARTED", result.stdout)

    def test_env_examples_follow_the_edge_proxy_by_name(self):
        """#467: Cerulean's Main and Release follow dokploy-traefik by name rather than a
        pinned IP, which a recreated Traefik silently invalidates. Their examples leave
        NEST_GRPC_EDGE_PROXY unset, keep the pin only as a commented rollback and send
        the reader to the trust assumption (review of #182). The generic staging
        example still pins, as an opt-in for hosts the maintainers have not reviewed."""
        for name in ("main.env.example", "release.env.example"):
            with self.subTest(name):
                text = (GATEWAY.parent / "environments" / name).read_text()
                lines = text.splitlines()
                self.assertFalse([x for x in lines if x.startswith("NEST_GRPC_EDGE_PROXY")])
                self.assertIn("# NEST_GRPC_EDGE_PROXY_NAME='dokploy-traefik'", lines)
                self.assertIn(
                    "# NEST_GRPC_EDGE_PROXY='<traefik address on dokploy-network>/32'", lines
                )
                self.assertIn("never a pinned IP", text)
                self.assertIn("public-grpc-gateway.md#follow-the-edge-proxy", text)
        lines = (GATEWAY / "staging.env.example").read_text().splitlines()
        pins = [line for line in lines if line.startswith("NEST_GRPC_EDGE_PROXY=")]
        self.assertEqual(len(pins), 1, pins)
        self.assertRegex(pins[0], r"^NEST_GRPC_EDGE_PROXY='<traefik address[^>]*>/32'$")
        self.assertIn("# NEST_GRPC_EDGE_PROXY_NAME='dokploy-traefik'", lines)

    def test_localhost_is_accepted_for_local_tests(self):
        text = self.rendered(NEST_GRPC_PUBLIC_HOST="localhost")
        self.assertIn('server_names: ["localhost"]', text)

    def test_unsafe_or_malformed_values_are_refused(self):
        cases = {
            # Neither pinned nor resolvable (.invalid never resolves, RFC 6761).
            "unset edge": {"NEST_GRPC_EDGE_PROXY_NAME": "nest-edge.invalid"},
            "default route": {"NEST_GRPC_EDGE_PROXY": "0.0.0.0/0"},
            "wide network": {"NEST_GRPC_EDGE_PROXY": "10.0.0.0/7"},
            "no prefix": {"NEST_GRPC_EDGE_PROXY": "10.0.1.7"},
            "not an address": {"NEST_GRPC_EDGE_PROXY": "traefik/32"},
            "injected name": {
                "NEST_GRPC_EDGE_PROXY": "10.0.1.7/32",
                "NEST_GRPC_PUBLIC_HOST": 'x"]\nadmin: {',
            },
            "single-label name": {
                "NEST_GRPC_EDGE_PROXY": "10.0.1.7/32",
                "NEST_GRPC_PUBLIC_HOST": "controller",
            },
            "bad upstream": {"NEST_GRPC_EDGE_PROXY": "10.0.1.7/32", "NEST_GRPC_UPSTREAM": "a|b:1"},
            "bad port": {"NEST_GRPC_EDGE_PROXY": "10.0.1.7/32", "NEST_GRPC_LISTEN_PORT": "70000"},
            "relative certs": {
                "NEST_GRPC_EDGE_PROXY": "10.0.1.7/32",
                "NEST_GRPC_CERT_DIR": "certs",
            },
        }
        for label, env in cases.items():
            with self.subTest(label):
                result = render(self.out / label.replace(" ", "-"), **env)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse((self.out / label.replace(" ", "-") / "envoy.yaml").exists())

    def follow(self, answers: dict[str, str], *args: str, **env) -> subprocess.CompletedProcess:
        """Runs the entrypoint (`--render` by default) with NEST_GRPC_EDGE_PROXY unset and a
        stub getent answering each name with its whitespace-separated addresses. The
        stub records every name it is asked for in `getent.log`. The gateway's
        interfaces are on 10.0.1.0/24, 10.0.16.0/20, fd00:1::/64 and fd00:3::/62, with
        10.9.0.0/16 and fd00:9::/48 only reachable through a router."""
        stubs = self.out / "edge-stubs"
        stubs.mkdir(exist_ok=True)
        if "NEST_GRPC_PROC_NET" not in env:
            env["NEST_GRPC_PROC_NET"] = str(
                fake_routes(
                    stubs / "net",
                    [("10.0.1.0", 24, None), ("10.0.16.0", 20, None), ("10.9.0.0", 16, "10.0.1.1")],
                    [("fd00:1::", 64, None), ("fd00:3::", 62, None), ("fd00:9::", 48, "fd00:1::1")],
                )
            )
        cases = "".join(
            f'    {name}) for a in {addresses}; do echo "$a STREAM $2"; echo "$a DGRAM"; done ;;\n'
            for name, addresses in answers.items()
        )
        getent = stubs / "getent"
        getent.write_text(
            "#!/bin/sh\n"
            f'echo "$2" >> {stubs}/getent.log\n'
            'case "$2" in\n' + cases + "    *) exit 2 ;;\nesac\n"
        )
        getent.chmod(0o755)
        environment = {"PATH": f"{stubs}:/usr/bin:/bin", **env}
        return subprocess.run(
            [
                "/bin/sh",
                str(GATEWAY / "gateway-entrypoint.sh"),
                *(args or ("--render", str(self.out / "run"))),
            ],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_edge_proxy_is_followed_by_name_as_one_host_prefix(self):
        result = self.follow({"dokploy-traefik": "10.0.1.19"})
        self.assertEqual(result.returncode, 0, result.stderr)
        rbac = (self.out / "run" / "edge" / "edge-rbac.yaml").read_text()
        self.assertIn('direct_remote_ip: { address_prefix: "10.0.1.19", prefix_len: 32 }', rbac)
        self.assertIn('version_info: "10.0.1.19/32"', rbac)
        self.assertIn("followed: dokploy-traefik", result.stderr)
        state = (self.out / "run" / "edge-proxy.state").read_text()
        self.assertIn("status=starting", state)
        self.assertIn("peer=10.0.1.19/32", state)
        # Another name, and IPv6: always the host prefix.
        result = self.follow(
            {"traefik.edge": "fd00:1::19"}, NEST_GRPC_EDGE_PROXY_NAME="traefik.edge"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        rbac = (self.out / "run" / "edge" / "edge-rbac.yaml").read_text()
        self.assertIn('direct_remote_ip: { address_prefix: "fd00:1::19", prefix_len: 128 }', rbac)
        # On-link through a prefix that is not a whole octet or nibble.
        for address in ("10.0.31.5", "fd00:3:0:3::1", "FD00:0001:0:0:0:0:0:19"):
            with self.subTest(address=address):
                result = self.follow({"dokploy-traefik": address})
                self.assertEqual(result.returncode, 0, result.stderr)
        # An off-link answer beside the on-link one does not make the name ambiguous.
        result = self.follow({"dokploy-traefik": "203.0.113.5 10.0.1.19"})
        self.assertEqual(result.returncode, 0, result.stderr)
        rbac = (self.out / "run" / "edge" / "edge-rbac.yaml").read_text()
        self.assertIn('address_prefix: "10.0.1.19", prefix_len: 32', rbac)
        # No routing table to check against: refused, never assumed on-link.
        result = self.follow(
            {"dokploy-traefik": "10.0.1.19"}, NEST_GRPC_PROC_NET=str(self.out / "nothing")
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("not on any network this gateway joins", result.stderr)

    def test_edge_proxy_resolution_fails_closed(self):
        cases = {
            "no address": ("", "dokploy-traefik does not resolve"),
            "two addresses": ("10.0.1.19 10.0.1.54", "resolves to 2 addresses"),
            "both families": ("10.0.1.19 fd00:1::19", "resolves to 2 addresses"),
            "unspecified": ("0.0.0.0", "not one host address"),
            "not an address": ("10.0.1.300", "not one host address"),
            # Docker's DNS forwards names it does not know to the host's resolvers: an
            # answer that is not on one of the gateway's own networks is refused.
            "off-link IPv4": ("10.0.2.19", "not on any network this gateway joins"),
            "public IPv4": ("203.0.113.5", "not on any network this gateway joins"),
            "past a /20": ("10.0.32.1", "not on any network this gateway joins"),
            "behind a router": ("10.9.0.5", "not on any network this gateway joins"),
            "off-link IPv6": ("fd00:2::19", "not on any network this gateway joins"),
            "past a /62": ("fd00:3:0:4::1", "not on any network this gateway joins"),
            "IPv6 behind a router": ("fd00:9::5", "not on any network this gateway joins"),
            # Off-link answers are dropped before counting: never "ambiguous" (which
            # would latch a refusal at runtime), only unresolved.
            "two off-link": ("203.0.113.5 203.0.113.6", "not on any network this gateway joins"),
        }
        for label, (addresses, message) in cases.items():
            with self.subTest(label):
                shutil.rmtree(self.out / "run", ignore_errors=True)
                result = self.follow({"dokploy-traefik": addresses})
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertIn("Set NEST_GRPC_EDGE_PROXY", result.stderr)
                self.assertFalse((self.out / "run" / "envoy.yaml").exists())
                self.assertFalse((self.out / "run" / "edge" / "edge-rbac.yaml").exists())
        for env, message in (
            ({"NEST_GRPC_EDGE_PROXY_NAME": "traefik;rm"}, "NEST_GRPC_EDGE_PROXY_NAME must be"),
            ({"NEST_GRPC_EDGE_PROXY_REFRESH": "0"}, "NEST_GRPC_EDGE_PROXY_REFRESH must be"),
            ({"NEST_GRPC_EDGE_PROXY_REFRESH": "301"}, "NEST_GRPC_EDGE_PROXY_REFRESH must be"),
        ):
            with self.subTest(env=env):
                result = self.follow({"dokploy-traefik": "10.0.1.19"}, **env)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)

    def test_a_pinned_edge_proxy_is_never_resolved(self):
        """An explicit NEST_GRPC_EDGE_PROXY keeps its exact checks; the name is unused."""
        result = self.follow({"dokploy-traefik": "10.0.1.19"}, NEST_GRPC_EDGE_PROXY="10.0.1.54/32")
        self.assertEqual(result.returncode, 0, result.stderr)
        rbac = (self.out / "run" / "edge" / "edge-rbac.yaml").read_text()
        self.assertIn('address_prefix: "10.0.1.54", prefix_len: 32', rbac)
        self.assertFalse((self.out / "edge-stubs" / "getent.log").exists())
        self.assertIn("pinned by NEST_GRPC_EDGE_PROXY", result.stderr)
        result = self.follow({"dokploy-traefik": "10.0.1.19"}, NEST_GRPC_EDGE_PROXY="10.0.1.0/7")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("no wide or default route", result.stderr)

    def test_health_reports_the_enforced_peer(self):
        run = self.out / "health"
        run.mkdir()

        def health(
            status: str | None, checked: int | None = None, **env
        ) -> subprocess.CompletedProcess:
            state = run / "edge-proxy.state"
            moment = int(time.time()) if checked is None else checked
            if status is None:
                state.unlink(missing_ok=True)
            else:
                state.write_text(
                    f"status={status}\npeer=10.0.1.19/32\nchecked={moment}\nreason=why\n"
                )
            return subprocess.run(
                ["/bin/sh", str(GATEWAY / "gateway-entrypoint.sh"), "--health"],
                env={"PATH": "/usr/bin:/bin", "NEST_GRPC_RUN_DIR": str(run), **env},
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(health("pinned", checked=0).returncode, 0)
        self.assertEqual(health("ok").returncode, 0)
        for status in ("stale", "starting"):
            refused = health(status)
            self.assertEqual(refused.returncode, 1, refused.stdout)
            self.assertIn("Envoy keeps 10.0.1.19/32", refused.stdout)
        refused = health("refused")
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("edge proxy refused: why", refused.stdout)
        self.assertIn("10.0.1.19/32 until it confirms admitting none", refused.stdout)
        (run / "edge-proxy.state").write_text(
            f"status=refused\npeer=none\nchecked={int(time.time())}\nreason=why\n"
        )
        refused = subprocess.run(
            ["/bin/sh", str(GATEWAY / "gateway-entrypoint.sh"), "--health"],
            env={"PATH": "/usr/bin:/bin", "NEST_GRPC_RUN_DIR": str(run)},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("Envoy admits no edge proxy", refused.stdout)
        # The watcher stopped: an ok older than three intervals (at least 30 s) fails.
        self.assertEqual(health("ok", checked=int(time.time()) - 25).returncode, 0)
        self.assertEqual(health("ok", checked=int(time.time()) - 40).returncode, 1)
        late = health("ok", checked=int(time.time()) - 100, NEST_GRPC_EDGE_PROXY_REFRESH="60")
        self.assertEqual(late.returncode, 0, late.stdout)
        self.assertEqual(health(None).returncode, 1)

    @unittest.skipUnless(
        os.environ.get("NEST_TEST_ENVOY", "").strip() or shutil.which("envoy"),
        "set NEST_TEST_ENVOY to an Envoy binary to validate the configuration",
    )
    def test_envoy_accepts_the_production_configuration(self):
        certs = self.out / "certs"
        certs.mkdir()
        chain, key = CertificateAuthority().issue("grpc.nest.cerulean.works")
        (certs / "fullchain.pem").write_bytes(chain)
        (certs / "privkey.pem").write_bytes(key)
        self.rendered(NEST_GRPC_CERT_DIR=str(certs))
        envoy = os.environ.get("NEST_TEST_ENVOY", "").strip() or shutil.which("envoy")
        result = subprocess.run(
            [str(envoy), "--mode", "validate", "-c", str(self.out / "envoy.yaml")],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ci_tests_the_envoy_that_compose_deploys(self):
        # The gateway image's base: compose.build.yaml and the deploy-images workflow
        # build on it (#467).
        compose = (ROOT / "compose.build.yaml").read_text()
        workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text()
        deployed = re.search(r"NEST_ENVOY_IMAGE:-(envoyproxy/envoy:v[0-9.]+)", compose)
        assert deployed is not None
        # Pinned by digest in CI, at the tag compose deploys.
        self.assertRegex(
            workflow,
            re.escape(f'docker create --name "$NEST_CI_JOB_ID-envoy-binary" {deployed.group(1)}@')
            + "sha256:[0-9a-f]{64}\n",
        )
        self.assertIn('echo "NEST_TEST_ENVOY_REQUIRED=1"', workflow)

    def test_traefik_route_passes_tls_through_with_proxy_protocol(self):
        text = (GATEWAY / "traefik" / "nest-grpc.yml").read_text()
        self.assertIn("rule: HostSNI(`grpc.nest.cerulean.works`)", text)
        self.assertIn("passthrough: true", text)
        self.assertIn("- address: nest-grpc-gateway:8443", text)
        self.assertRegex(text, r"proxyProtocol:\n\s+version: 2")
        self.assertIn("- websecure", text)

    def test_certificate_renewal_defaults_to_acme_staging_and_fails_closed(self):
        script = (GATEWAY / "renew-certificate.sh").read_text()
        self.assertIn("acme-staging-v02.api.letsencrypt.org", script)
        self.assertIn('NEST_GRPC_ACME_ACCEPT_TOS:-}" = "true"', script)
        result = subprocess.run(
            ["/bin/sh", str(GATEWAY / "renew-certificate.sh")],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("terms of service", result.stderr)


class PublicPilotConfigTests(unittest.TestCase):
    PILOT: ClassVar[dict[str, str]] = {
        "NEST_PUBLIC_PILOT": "true",
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "login",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_WORKDIR": "/w",
        "NEST_SLURM_SSH_USER": "op",
        "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
        "NEST_CONTROLLER_BIND": "0.0.0.0:50051",
        "NEST_CONTROLLER_AUTH": "session",
        "NEST_CONTROLLER_ALLOW_PLAINTEXT": "true",
        "NEST_EXECUTION_REGISTRY": "required",
        "NEST_LIMIT_BATCH_SCRIPTS": "refuse",
        "NEST_GRPC_ALLOWED_PEERS": "172.31.250.0/28,100.64.0.0/10",
        "NEST_GRPC_TRUSTED_PROXIES": "172.31.250.2/32",
        "NEST_ENVIRONMENT_TIMEOUT": "540",
        "NEST_RESULT_TIMEOUT": "600",
    }

    def problems(self, **changes) -> str:
        env = {**self.PILOT, **changes}
        env = {k: v for k, v in env.items() if v is not None}
        with self.assertRaises(ConfigError) as caught:
            load_controller_config(env)
        return str(caught.exception)

    def test_a_complete_pilot_configuration_loads(self):
        config = load_controller_config(self.PILOT)
        self.assertTrue(config.public_pilot)
        self.assertTrue(config.summary()["public_pilot"])
        self.assertFalse(load_controller_config({}).public_pilot)

    def test_each_requirement_is_enforced(self):
        cases = {
            "NEST_CONTROLLER_AUTH=session": {
                "NEST_CONTROLLER_AUTH": "none",
                "NEST_EXECUTION_REGISTRY": None,
            },
            "NEST_EXECUTION_REGISTRY=required": {"NEST_EXECUTION_REGISTRY": "legacy"},
            "NEST_LIMIT_BATCH_SCRIPTS=refuse": {"NEST_LIMIT_BATCH_SCRIPTS": "trusted"},
            "NEST_ADMISSION_POLICY=bounded": {"NEST_ADMISSION_POLICY": "slurm"},
            "NEST_GRPC_ALLOWED_PEERS (the gateway": {"NEST_GRPC_ALLOWED_PEERS": None},
            "without a default route": {"NEST_GRPC_ALLOWED_PEERS": "0.0.0.0/0"},
            "NEST_GRPC_TRUSTED_PROXIES (the gateway": {"NEST_GRPC_TRUSTED_PROXIES": None},
            "inside NEST_GRPC_ALLOWED_PEERS": {"NEST_GRPC_TRUSTED_PROXIES": "10.9.9.9/32"},
            "RATE_LIMIT_PER_USER above 0": {"NEST_GRPC_RATE_LIMIT_PER_USER": "0"},
            "RATE_LIMIT_PER_PEER and": {"NEST_GRPC_RATE_LIMIT_PER_PEER": "0"},
            "the gateway's message limit": {"NEST_GRPC_MAX_MESSAGE_BYTES": str(8 * 1024 * 1024)},
            "not '*'": {
                "NEST_PROVIDER_APPROVALS": "environment",
                "NEST_PROVIDER_ALLOWED_PROJECTS": "*",
            },
            "the gateway's idle timeout": {"NEST_ENVIRONMENT_TIMEOUT": None},
        }
        for expected, changes in cases.items():
            with self.subTest(expected):
                self.assertIn(expected, self.problems(**changes))
        self.assertIn("NEST_EXECUTOR=slurm", self.problems(NEST_EXECUTOR="local"))
        self.assertEqual(len(PUBLIC_PILOT_REQUIREMENTS), 12)

    def test_mapped_form_networks_cannot_hide_an_ipv4_range(self):
        """#109 review: `::ffff:0:0/96` is every IPv4 address; it must not slip past
        the default-route check, nor a mapped trusted proxy past the inside check."""
        for name, value in (
            ("NEST_GRPC_ALLOWED_PEERS", "::ffff:0:0/96,172.31.250.2/32"),
            ("NEST_GRPC_ALLOWED_PEERS", "::ffff:0.0.0.0/97,172.31.250.2/32"),
            ("NEST_GRPC_ALLOWED_PEERS", "172.31.250.0/28,::ffff:10.0.1.0/120"),
            ("NEST_GRPC_TRUSTED_PROXIES", "::ffff:10.9.9.9"),
            ("NEST_GRPC_TRUSTED_PROXIES", "::ffff:172.31.250.2/128"),
        ):
            with self.subTest(name=name, value=value):
                problems = self.problems(**{name: value})
                self.assertIn(f"{name} has", problems)
                self.assertIn("IPv4-mapped IPv6 network", problems)
        # The same refusal outside the pilot: no setting can be a hidden IPv4 range.
        with self.assertRaises(ConfigError):
            load_controller_config({"NEST_GRPC_ALLOWED_PEERS": "::ffff:0:0/96"})
        # Ordinary IPv6, including ranges that contain the mapped block, still loads;
        # it never matches an IPv4 peer (see test_public_api_security).
        rpc = load_controller_config({"NEST_GRPC_ALLOWED_PEERS": "fd00::/64,::/1"}).rpc
        self.assertEqual([str(n) for n in rpc.allowed_peers], ["fd00::/64", "::/1"])

    def test_the_pilot_keeps_bounded_admission(self):
        """#154: Slurm-authoritative admission is for trusted deployments; the pilot's
        H09 contract keeps the Nest compute quotas until a hosted policy is approved."""
        self.assertEqual(load_controller_config(self.PILOT).limits.policy, "bounded")
        config = load_controller_config({**self.PILOT, "NEST_ADMISSION_POLICY": "bounded"})
        self.assertTrue(config.limits.compute_quotas)
        problems = self.problems(NEST_ADMISSION_POLICY="slurm")
        self.assertIn("NEST_PUBLIC_PILOT=true requires NEST_ADMISSION_POLICY=bounded", problems)
        # The same configuration without the pilot flag is a trusted deployment.
        trusted = load_controller_config(
            {**self.PILOT, "NEST_PUBLIC_PILOT": "", "NEST_ADMISSION_POLICY": "slurm"}
        )
        self.assertFalse(trusted.public_pilot)
        self.assertEqual(trusted.limits.policy, "slurm")
        with self.assertLogs("nest.audit", "INFO") as logs:
            record_start(trusted, None)
        self.assertIn('"admission_policy": "slurm"', "\n".join(logs.output))

    def test_tls_or_an_explicit_private_plaintext_is_required(self):
        problems = self.problems(NEST_CONTROLLER_ALLOW_PLAINTEXT=None)
        self.assertIn("ALLOW_PLAINTEXT", problems)

    def test_the_start_is_audited(self):
        config = load_controller_config(self.PILOT)
        with self.assertLogs("nest.audit", "INFO") as logs:
            record_start(config, None)
        self.assertIn('"public_pilot": true', "\n".join(logs.output))
        self.assertIn('"admission_policy": "bounded"', "\n".join(logs.output))


class AuditClientAddressTests(unittest.TestCase):
    def test_grpc_events_record_the_client_address(self):
        from nest._logging import client_context

        with self.assertLogs("nest.audit", "INFO") as logs:
            with audit_interface("grpc"), client_context("203.0.113.9"):
                AuditLog(None).record("run.submit", "denied", reason="role")
            with audit_interface("http"), client_context("203.0.113.9"):
                AuditLog(None).record("project.read", "denied", reason="role")
            with audit_interface("grpc"):
                AuditLog(None).record("run.submit", "denied", reason="role")
        grpc_line, http_line, outside = logs.output
        self.assertIn('"client_address": "203.0.113.9"', grpc_line)
        self.assertNotIn("client_address", http_line)
        self.assertNotIn("client_address", outside)


ENVOY = os.environ.get("NEST_TEST_ENVOY", "").strip() or shutil.which("envoy")
ENVOY_REQUIRED = os.environ.get("NEST_TEST_ENVOY_REQUIRED", "").strip() == "1"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _proxy_v2_header(source: str, source_port: int, destination_port: int) -> bytes:
    """A PROXY protocol v2 header for TCP over IPv4, as Traefik sends."""
    addresses = (
        socket.inet_aton(source)
        + socket.inet_aton("127.0.0.1")
        + struct.pack("!HH", source_port, destination_port)
    )
    return (
        b"\r\n\r\n\x00\r\nQUIT\n"
        + bytes([0x21, 0x11])
        + struct.pack("!H", len(addresses))
        + addresses
    )


class EdgeProxy:
    """
    A stand-in for Dokploy's Traefik TCP router: accepts on loopback, connects to the
    gateway from `bind_address`, sends a PROXY v2 header naming `client`, and relays
    bytes both ways without terminating TLS.
    """

    def __init__(self, upstream_port: int, bind_address: str, client: str = CLIENT):
        self.upstream_port = upstream_port
        self.bind_address = bind_address
        self.client = client
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.closed = False
        self.accepted = 0
        """Connections relayed so far: each is one new TCP connection to the gateway."""
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.closed:
            try:
                downstream, address = self.listener.accept()
            except OSError:
                return
            self.accepted += 1
            threading.Thread(target=self._relay, args=(downstream, address), daemon=True).start()

    def _relay(self, downstream: socket.socket, address):
        try:
            upstream = socket.create_connection(
                ("127.0.0.1", self.upstream_port), source_address=(self.bind_address, 0)
            )
        except OSError:
            downstream.close()
            return
        upstream.sendall(_proxy_v2_header(self.client, address[1], 443))

        def pump(source: socket.socket, sink: socket.socket):
            try:
                while data := source.recv(65536):
                    sink.sendall(data)
            except OSError:
                pass
            finally:
                for sock in (source, sink):
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        threading.Thread(target=pump, args=(downstream, upstream), daemon=True).start()
        pump(upstream, downstream)

    def close(self):
        self.closed = True
        self.listener.close()


VERIFIER = ROOT / "scripts" / "verify-public-grpc.py"
MONITOR = ROOT / "scripts" / "nest-monitor.py"
DOCTOR = ROOT / "scripts" / "nest-deploy-doctor.py"


def _load_doctor():
    spec = importlib.util.spec_from_file_location("nest_deploy_doctor_gateway", DOCTOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


def _load_verifier():
    spec = importlib.util.spec_from_file_location("verify_public_grpc", VERIFIER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_monitor():
    spec = importlib.util.spec_from_file_location("nest_monitor_gateway", MONITOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(VERIFIER.is_file(), "requires the repository's scripts/")
class VerifierTargetTests(unittest.TestCase):
    """The pilot verifier's signed-in and execution checks use the gateway it verifies."""

    GATEWAY = "grpc.staging.example.org:443"

    def setUp(self):
        self.script = _load_verifier()
        for name in (
            "check_tls",
            "check_wrong_name",
            "check_http1",
            "check_unauthenticated",
            "check_non_nest_path",
        ):
            self.enterContext(mock.patch.object(self.script, name, return_value={}))
        self.session = self.enterContext(
            mock.patch("nest.client._session", return_value=types.SimpleNamespace(access_token="t"))
        )
        self.sdk_channel = self.enterContext(mock.patch("nest.client._channel"))
        self.listed = self.enterContext(
            mock.patch("nest.project_selection.list_eligible", return_value=["p"])
        )
        self.remote = self.enterContext(mock.patch("nest.remote"))
        self.remote.return_value = lambda f: types.SimpleNamespace(remote=f)
        ca = Path(self.enterContext(tempfile.TemporaryDirectory())) / "ca.pem"
        ca.write_bytes(CertificateAuthority().pem)
        self.ca_file = str(ca)

    def run_verifier(self, *configs: nest_config.ClientConfig, ca_file: str | None = None):
        loader = self.enterContext(
            mock.patch("nest.config.load_client_config", side_effect=list(configs))
        )
        out = StringIO()
        argv = [self.GATEWAY, "--signed-in", "--execute"]
        if ca_file:
            argv += ["--ca-file", ca_file]
        with redirect_stdout(out):
            code = self.script.main(argv)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        return code, {line["check"]: line for line in lines[:-1]}, lines[-1], loader

    def assert_nothing_authenticated(self):
        self.session.assert_not_called()
        self.listed.assert_not_called()
        self.remote.assert_not_called()

    def test_another_controller_fails_before_any_session_or_job(self):
        sdk = nest_config.ClientConfig(address="private-tailnet.example:50051", tls=True)
        code, checks, summary, _ = self.run_verifier(sdk)
        self.assertEqual(code, 1)
        self.assertEqual(summary["summary"], "fail")
        self.assertFalse(checks["sdk_target"]["passed"])
        self.assertIn("private-tailnet.example:50051", checks["sdk_target"]["error"])
        for name in ("signed_in_projects", "remote_execution"):
            self.assertFalse(checks[name]["passed"])
            self.assertIn("not run", checks[name]["error"])
        self.assert_nothing_authenticated()

    def test_plaintext_or_other_roots_fail_before_any_session_or_job(self):
        cases = {
            "plaintext": (nest_config.ClientConfig(address=self.GATEWAY, tls=False), None),
            "staging CA here, system roots in the SDK": (
                nest_config.ClientConfig(address=self.GATEWAY, tls=True),
                self.ca_file,
            ),
            "system roots here, a CA in the SDK": (
                nest_config.ClientConfig(address=self.GATEWAY, tls=True, tls_ca_file=self.ca_file),
                None,
            ),
        }
        for label, (sdk, ca_file) in cases.items():
            with self.subTest(label):
                code, checks, _, _ = self.run_verifier(sdk, ca_file=ca_file)
                self.assertEqual(code, 1)
                self.assertFalse(checks["sdk_target"]["passed"])
                self.assert_nothing_authenticated()

    def test_settings_changed_before_execution_submit_nothing(self):
        good = nest_config.ClientConfig(address=self.GATEWAY, tls=True)
        moved = nest_config.ClientConfig(address="private-tailnet.example:50051", tls=True)
        code, checks, _, _ = self.run_verifier(good, moved)
        self.assertEqual(code, 1)
        self.assertTrue(checks["signed_in_projects"]["passed"])
        self.assertFalse(checks["remote_execution"]["passed"])
        self.remote.assert_not_called()

    def test_the_verified_gateway_is_used_for_every_check(self):
        same = nest_config.ClientConfig(
            address="GRPC.staging.example.org.:443", tls=True, tls_ca_file=self.ca_file
        )
        code, checks, summary, _ = self.run_verifier(same, same, ca_file=self.ca_file)
        self.assertEqual((code, summary["summary"]), (0, "pass"), checks)
        self.assertEqual(checks["signed_in_projects"]["controller"], same.address)
        self.session.assert_called_once_with(same, interactive=False)
        self.sdk_channel.assert_called_once_with(same)


def _edge_bind_address() -> str:
    """127.0.0.2 where the loopback network allows it (Linux), so a direct
    connection from 127.0.0.1 is not the edge proxy; else 127.0.0.1."""
    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.2", 0))
        return "127.0.0.2"
    except OSError:
        return "127.0.0.1"


def _gateway_deadline_max(seconds: int):
    """Runs the marked [`EnvoyGatewayTests`] test with the gateway's
    `grpc_timeout_header_max` lowered to `seconds`."""

    def mark(test):
        test.gateway_deadline_max = seconds
        return test

    return mark


@unittest.skipUnless(
    ENVOY or ENVOY_REQUIRED, "set NEST_TEST_ENVOY to an Envoy binary to run the gateway tests"
)
class EnvoyGatewayTests(_Base):
    """The real gateway in front of the real Controller (CI evidence for H08)."""

    def setUp(self):
        if not ENVOY:
            self.fail("NEST_TEST_ENVOY_REQUIRED=1 but no Envoy binary was found")
        super().setUp()
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        certs = work / "certs"
        certs.mkdir()
        self.ca = CertificateAuthority()
        self.ca_file = work / "ca.pem"
        self.ca_file.write_bytes(self.ca.pem)
        chain, key = self.ca.issue("localhost")
        (certs / "fullchain.pem").write_bytes(chain)
        (certs / "privkey.pem").write_bytes(key)

        loopback = (ip_network("127.0.0.1/32"),)
        self.policy = RpcPolicy(user_rate=120, allowed_peers=loopback, trusted_proxies=loopback)
        self.guard = RpcGuard(self.policy)
        service = ExecutionService(
            self.backend,
            executor="slurm",
            jobs=self.jobs,
            access=self.access,
            admission=self.admission,
            guard=self.guard,
            local_execution=False,
        )
        server = build_server(ControllerConfig(rpc=self.policy), self.guard)
        execution_pb2_grpc.add_ExecutionServiceServicer_to_server(service, server)
        controller_port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        self.addCleanup(server.stop, None)
        self.server = server

        self.edge_address = _edge_bind_address()
        result = render(
            work / "run",
            NEST_GRPC_PUBLIC_HOST="localhost",
            NEST_GRPC_EDGE_PROXY=f"{self.edge_address}/32",
            NEST_GRPC_UPSTREAM=f"127.0.0.1:{controller_port}",
            NEST_GRPC_LISTEN_PORT="0",
            NEST_GRPC_ADMIN_PORT="0",
            NEST_GRPC_CERT_DIR=str(certs),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        limit = getattr(getattr(self, self._testMethodName), "gateway_deadline_max", None)
        if limit is not None:
            rendered = work / "run" / "envoy.yaml"
            text = rendered.read_text()
            stock = f"grpc_timeout_header_max: {PUBLIC_GATEWAY_DEADLINE_MAX:g}s"
            self.assertEqual(text.count(stock), 1)
            rendered.write_text(text.replace(stock, f"grpc_timeout_header_max: {limit}s"))
        self.log = work / "envoy.log"
        handle = self.enterContext(open(self.log, "w"))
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
        _, self.listen = envoy_ports(self, envoy, work / "run" / "admin.address", self.log, "Envoy")
        self.edge = EdgeProxy(self.listen, self.edge_address)
        self.addCleanup(self.edge.close)

        # The SDK's hosted profile, pointed at the edge: install, sign in, run.
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        os.chmod(self.home, 0o700)
        self.hosted = nest_config.HOSTED_PROFILE
        profile = nest_config.HostedProfile(
            address=f"localhost:{self.edge.port}",
            auth_url=self.hosted.auth_url,
            root_certificates=self.ca.pem,
        )
        self.enterContext(mock.patch.object(nest_config, "HOSTED_PROFILE", profile))
        self.store_session(self.member, self.token_member)

    def access_log(self, *expected: str) -> str:
        """Envoy's log once it holds every expected line. Envoy writes access-log
        entries asynchronously, so a just-finished call may not be there yet."""
        deadline = time.monotonic() + 10
        while True:
            log = self.log.read_text()
            if all(line in log for line in expected) or time.monotonic() > deadline:
                for line in expected:
                    self.assertIn(line, log)
                return log
            time.sleep(0.2)

    def store_session(self, user_id, token):
        now = datetime.now(UTC)
        CredentialStore(str(self.home / "nest" / "credentials.json")).save(
            NestSession(
                auth_url=self.hosted.auth_url,
                user_id=user_id,
                session_id=uuid.uuid4(),
                scope="jobs:run",
                access_token=token,
                refresh_token="refresh-" + "r" * 30,
                access_expires_at=now + timedelta(minutes=9),
                refresh_expires_at=now + timedelta(hours=1),
                session_expires_at=now + timedelta(hours=1),
            )
        )

    def run_hosted(self, **env):
        environment = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("NEST_") or k.startswith("NEST_TEST")
        }
        environment.update(XDG_CONFIG_HOME=str(self.home), NEST_PROFILE="hosted", **env)
        with mock.patch.dict(os.environ, environment, clear=True):
            return execute_remote(answer_42, RESOURCES, None)

    def gateway_stub(self) -> execution_pb2_grpc.ExecutionServiceStub:
        """A stub through the edge. (`_Base.setUp` sets `self.stub` to a direct one.)"""
        channel = grpc.secure_channel(
            f"localhost:{self.edge.port}", grpc.ssl_channel_credentials(self.ca.pem)
        )
        self.addCleanup(channel.close)
        return execution_pb2_grpc.ExecutionServiceStub(channel)

    def tls(self, server_name: str, alpn: list[str], port: int | None = None) -> ssl.SSLSocket:
        context = ssl.create_default_context(cadata=self.ca.pem.decode())
        context.check_hostname = False
        context.set_alpn_protocols(alpn)
        raw = socket.create_connection(("127.0.0.1", port or self.edge.port), timeout=10)
        wrapped = context.wrap_socket(raw, server_hostname=server_name)
        self.addCleanup(wrapped.close)
        return wrapped

    def test_tls_sni_and_alpn(self):
        good = self.tls("localhost", ["h2", "http/1.1"])
        self.assertEqual(good.selected_alpn_protocol(), "h2")
        self.assertIn(good.version(), ("TLSv1.2", "TLSv1.3"))
        with self.assertRaises((ssl.SSLError, OSError)):
            self.tls("grpc.other.example", ["h2"])
        try:
            http1 = self.tls("localhost", ["http/1.1"])
            self.assertNotEqual(http1.selected_alpn_protocol(), "h2")
        except ssl.SSLError, OSError:
            pass  # refusing the handshake is as good

    def test_hosted_sdk_selects_and_runs_through_the_gateway(self):
        self.assertEqual(self.run_hosted(), 42)
        self.assertEqual(
            self.sql("SELECT project_id FROM executions"), [{"project_id": self.project}]
        )
        admits = [e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"]
        self.assertEqual(len(admits), 1)
        # The gateway's x-forwarded-for, from the PROXY header, names the client.
        self.assertEqual(admits[0].details.get("client_address"), CLIENT)
        log = self.access_log("/nest.ExecutionService/Execute")
        self.assertIn("/nest.ExecutionService/ListEligibleProjects", log)
        self.assertNotIn(self.token_member, log)

    def test_client_cannot_choose_its_audited_address(self):
        self.gateway_stub().Execute(
            execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((answer_42, (), {}))),
            timeout=60,
            metadata=self.metadata(x_forwarded_for="198.51.100.66"),
        )
        [admit] = [
            e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"
        ]
        self.assertEqual(admit.details.get("client_address"), CLIENT)

    def test_the_distributed_rpcs_are_routed_to_the_controller(self):
        """Not 404/UNIMPLEMENTED at the gateway: the Controller itself answers them."""
        stub = self.gateway_stub()
        request = execution_pb2.ExecuteRequest(payload=b"x", nodes=2)
        for name, call in (
            ("ExecuteDistributed", stub.ExecuteDistributed),
            ("SubmitDistributed", stub.SubmitDistributed),
        ):
            with self.subTest(name), self.assertRaises(grpc.RpcError) as caught:
                call(request, timeout=30)
            error = cast(grpc.Call, caught.exception)
            self.assertEqual(error.code(), grpc.StatusCode.UNAUTHENTICATED)
            self.assertIn("nest login", error.details() or "")
        # The capability check needs a session through the gateway too.
        with self.assertRaises(grpc.RpcError) as caught:
            stub.GetCapabilities(execution_pb2.CapabilitiesRequest(), timeout=30)
        self.assertEqual(cast(grpc.Call, caught.exception).code(), grpc.StatusCode.UNAUTHENTICATED)
        self.access_log(
            "/nest.ExecutionService/ExecuteDistributed",
            "/nest.ExecutionService/SubmitDistributed",
            "/nest.ExecutionService/GetCapabilities",
        )
        self.assertEqual(self.sbatch_calls(), [])

    def test_unauthenticated_and_unknown_paths_are_refused_before_anything_runs(self):
        with self.assertRaises(grpc.RpcError) as caught:
            self.gateway_stub().ListEligibleProjects(
                execution_pb2.ListEligibleProjectsRequest(), timeout=30
            )
        error = cast(grpc.Call, caught.exception)
        self.assertEqual(error.code(), grpc.StatusCode.UNAUTHENTICATED)
        self.assertIn("nest login", error.details() or "")
        channel = grpc.secure_channel(
            f"localhost:{self.edge.port}", grpc.ssl_channel_credentials(self.ca.pem)
        )
        self.addCleanup(channel.close)
        health = channel.unary_unary("/grpc.health.v1.Health/Check")
        with self.assertRaises(grpc.RpcError) as caught:
            health(b"", timeout=30)
        self.assertEqual(cast(grpc.Call, caught.exception).code(), grpc.StatusCode.UNIMPLEMENTED)
        self.assertEqual(self.sbatch_calls(), [])

    def test_revocation_is_enforced_through_the_gateway(self):
        self.assertEqual(self.run_hosted(), 42)
        self.projects.remove_member(browser(self.owner), self.project, self.member)
        with redirect_stderr(StringIO()), self.assertRaises(Exception) as caught:
            self.run_hosted()
        self.assertIn("no Nest Project", str(caught.exception))
        with self.assertRaises(RemoteAccessDeniedError):
            self.run_hosted(NEST_PROJECT_ID=str(self.project))
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_rate_limits_answer_through_the_gateway(self):
        self.guard.users.capacity = 2.0
        self.guard.users.per_second = 0.01
        codes = []
        for _ in range(4):
            try:
                self.gateway_stub().ListEligibleProjects(
                    execution_pb2.ListEligibleProjectsRequest(),
                    timeout=30,
                    metadata=self.metadata(),
                )
            except grpc.RpcError as exc:
                call = cast(grpc.Call, exc)
                codes.append(call.code())
                trailers = dict(call.trailing_metadata() or ())
                self.assertEqual(trailers.get("nest-error-kind"), "rate_limited")
        self.assertIn(grpc.StatusCode.RESOURCE_EXHAUSTED, codes)

    def test_timeout_is_reported_and_the_submission_is_not_repeated(self):
        self.hpc.hold_jobs("RUNNING")
        # The client's deadline or the gateway's (the same grpc-timeout) ends the call.
        with self.assertRaises((RpcTimeoutError, ConnectionError)):
            self.run_hosted(NEST_RPC_TIMEOUT="5")
        self.assertEqual(len(self.sbatch_calls()), 1)
        time.sleep(1)
        self.assertEqual(len(self.sbatch_calls()), 1)

    @_gateway_deadline_max(3)
    def test_a_deadline_above_the_gateway_limit_ends_there_as_an_rpc_timeout(self):
        # A gateway the SDK does not know as one (its config check passes 10 s),
        # honoring deadlines up to 3 s: it ends the call at 3 s with time left.
        self.hpc.hold_jobs("RUNNING")
        started = time.monotonic()
        with (
            mock.patch.object(nest_client, "PUBLIC_GATEWAY_DEADLINE_MAX", 3.0),
            self.assertRaises(RpcTimeoutError) as caught,
        ):
            self.run_hosted(NEST_RPC_TIMEOUT="10")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 8, "the gateway's limit, not the client's deadline, ended it")
        self.assertIn("was ended after 3 seconds", str(caught.exception))
        self.assertIn("NEST_RPC_TIMEOUT (10 seconds)", str(caught.exception))
        # The limit reaches the client one of two ways, depending on which side's
        # 3 s timer fires first: Envoy's NO_ERROR stream reset (the Controller has
        # sent its headers), or DEADLINE_EXCEEDED from a peer. Nothing else.
        cause = cast(grpc.Call, caught.exception.__cause__)
        if cause.code() == grpc.StatusCode.INTERNAL:
            self.assertRegex(cause.details() or "", r"\bRST_STREAM with error code 0\b")
        else:
            self.assertEqual(cause.code(), grpc.StatusCode.DEADLINE_EXCEEDED)
            self.assertEqual(cause.details(), "Deadline Exceeded")
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_the_controller_is_reached_only_through_the_edge_proxy(self):
        if self.edge_address == "127.0.0.1":
            self.skipTest("needs a second loopback address (Linux) to tell the edge proxy apart")
        # Straight to the gateway's listener, not from the edge proxy: closed by RBAC.
        with self.assertRaises((ssl.SSLError, OSError)):
            self.tls("localhost", ["h2"], port=self.listen)
        # A PROXY header from a non-edge peer cannot be used to pick an address either.
        with socket.create_connection(("127.0.0.1", self.listen), timeout=10) as raw:
            raw.sendall(_proxy_v2_header("198.51.100.66", 1, 443))
            raw.settimeout(10)
            try:
                self.assertEqual(raw.recv(1), b"")
            except ConnectionResetError, TimeoutError:
                pass

    def test_operator_verification_script_passes_through_the_gateway(self):
        script = _load_verifier()
        closed = _free_port()
        out = StringIO()
        environment = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("NEST_") or k.startswith("NEST_TEST")
        }
        environment.update(XDG_CONFIG_HOME=str(self.home), NEST_PROFILE="hosted")
        with mock.patch.dict(os.environ, environment, clear=True), redirect_stdout(out):
            code = script.main(
                [
                    f"localhost:{self.edge.port}",
                    "--ca-file",
                    str(self.ca_file),
                    "--origin",
                    f"127.0.0.1:{closed}",
                    "--signed-in",
                    "--execute",
                ]
            )
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(lines[-1], {"summary": "pass", "failed": 0})
        by_name = {line["check"]: line for line in lines[:-1]}
        self.assertEqual(by_name["tls"]["alpn"], "h2")
        self.assertEqual(by_name["signed_in_projects"]["eligible_projects"], 1)
        self.assertEqual(by_name["remote_execution"]["result"], "nest-public-grpc-ok")
        self.assertNotIn(self.token_member, out.getvalue())

    @unittest.skipUnless(MONITOR.is_file(), "requires the repository's scripts/")
    def test_monitor_counts_the_real_access_log(self):
        """#114: the monitor's parser against what this Envoy actually writes."""
        monitor = _load_monitor()
        stub = self.gateway_stub()
        with self.assertRaises(grpc.RpcError):
            stub.ListEligibleProjects(execution_pb2.ListEligibleProjectsRequest(), timeout=30)
        channel = grpc.secure_channel(
            f"localhost:{self.edge.port}", grpc.ssl_channel_credentials(self.ca.pem)
        )
        self.addCleanup(channel.close)
        with self.assertRaises(grpc.RpcError):
            channel.unary_unary("/grpc.health.v1.Health/Check")(b"", timeout=30)
        self.guard.users.capacity = 1.0
        self.guard.users.per_second = 0.01
        codes = []
        for _ in range(3):
            try:
                stub.ListEligibleProjects(
                    execution_pb2.ListEligibleProjectsRequest(),
                    timeout=30,
                    metadata=self.metadata(),
                )
                codes.append(grpc.StatusCode.OK)
            except grpc.RpcError as exc:
                codes.append(cast(grpc.Call, exc).code())
        self.assertIn(grpc.StatusCode.RESOURCE_EXHAUSTED, codes)
        self.server.stop(None).wait(10)
        with self.assertRaises(grpc.RpcError) as caught:
            stub.ListEligibleProjects(execution_pb2.ListEligibleProjectsRequest(), timeout=30)
        self.assertEqual(cast(grpc.Call, caught.exception).code(), grpc.StatusCode.UNAVAILABLE)

        deadline = time.monotonic() + 10
        while True:
            lines = self.log.read_text().splitlines()
            access = [line for line in lines if monitor.looks_like_access_line(line)]
            if len(access) >= 6 or time.monotonic() > deadline:
                break
            time.sleep(0.2)
        counters: dict = {}
        monitor.count_gateway(lines, counters)
        requests = counters.get("requests", {})
        detail = json.dumps(counters) + "\n" + "\n".join(access)
        self.assertEqual(counters.get("unparsed", 0), 0, detail)
        self.assertEqual(sum(requests.values()), len(access), detail)
        self.assertGreaterEqual(len(access), 6, detail)
        self.assertGreaterEqual(requests.get("service/UNAUTHENTICATED", 0), 1, detail)
        self.assertGreaterEqual(requests.get("service/OK", 0), 1, detail)
        self.assertGreaterEqual(
            sum(v for k, v in requests.items() if k.startswith("other/")), 1, detail
        )
        self.assertEqual(
            counters.get("resource_exhausted"),
            {"controller": codes.count(grpc.StatusCode.RESOURCE_EXHAUSTED)},
            detail,
        )
        flags = counters.get("flags", {})
        self.assertGreaterEqual(flags.get("UF", 0) + flags.get("UH", 0), 1, detail)
        self.assertNotIn("other", flags, detail)


def fake_routes(
    directory: Path,
    ipv4: list[tuple[str, int, str | None]],
    ipv6: list[tuple[str, int, str | None]] | None = None,
) -> Path:
    """A stand-in for /proc/net (NEST_GRPC_PROC_NET) with `route` and `ipv6_route` in
    the kernel's formats: (network, prefix length, gateway or None for on-link). A
    default route through a router is always added, which must never count."""
    directory.mkdir(parents=True, exist_ok=True)

    def le(address: str) -> str:
        return ipaddress.IPv4Address(address).packed[::-1].hex().upper()

    lines = ["Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT"]
    for network, length, gateway in [*ipv4, ("0.0.0.0", 0, "10.0.1.1")]:
        mask = str(ipaddress.IPv4Network(f"0.0.0.0/{length}").netmask)
        lines.append(
            f"eth0\t{le(network)}\t{le(gateway or '0.0.0.0')}\t0001\t0\t0\t0\t{le(mask)}\t0\t0\t0"
        )
    (directory / "route").write_text("\n".join(lines) + "\n")
    zero = "0" * 32
    rows = []
    for network, length, gateway in [*(ipv6 or []), ("::", 0, "fd00:1::1"), ("fe80::", 64, None)]:
        hop = ipaddress.IPv6Address(gateway).packed.hex() if gateway else zero
        rows.append(
            f"{ipaddress.IPv6Address(network).packed.hex()} {length:02x} {zero} 00 {hop} "
            "00000100 00000001 00000000 00000001     eth0"
        )
    (directory / "ipv6_route").write_text("\n".join(rows) + "\n")
    return directory


def _loopback_aliases(*addresses: str) -> bool:
    """Whether every address can be bound (Linux routes all of 127.0.0.0/8 to lo)."""
    for address in addresses:
        try:
            with socket.socket() as sock:
                sock.bind((address, 0))
        except OSError:
            return False
    return True


@unittest.skipUnless(
    ENVOY or ENVOY_REQUIRED, "set NEST_TEST_ENVOY to an Envoy binary to run the gateway tests"
)
@unittest.skipUnless(
    (GATEWAY / "gateway-entrypoint.sh").is_file(),
    "requires the repository's deploy/public-grpc files (absent in the Controller image)",
)
class EdgeProxyFollowTests(unittest.TestCase):
    """
    The gateway follows its edge proxy by name (NEST_GRPC_EDGE_PROXY unset), as after
    Dokploy recreated Traefik on 2026-12-06 and its address moved: the real entrypoint,
    its watcher and the production template in front of the real Envoy, with the
    name's answer (a stub getent) changed while it runs. Three stand-in edge proxies
    connect from three loopback addresses.
    """

    OLD, NEW, OTHER = "127.0.0.2", "127.0.0.3", "127.0.0.4"
    NAME = "nest-edge-fixture"

    def setUp(self):
        if not ENVOY:
            self.fail("NEST_TEST_ENVOY_REQUIRED=1 but no Envoy binary was found")
        if not _loopback_aliases(self.OLD, self.NEW, self.OTHER):
            self.skipTest("needs 127.0.0.2-4 on the loopback interface (Linux)")
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = work
        certs = work / "certs"
        certs.mkdir()
        self.ca = CertificateAuthority()
        chain, key = self.ca.issue("localhost")
        (certs / "fullchain.pem").write_bytes(chain)
        (certs / "privkey.pem").write_bytes(key)

        stubs = work / "stubs"
        stubs.mkdir()
        self.answer = work / "answer"
        self.answer.write_text(self.OLD)
        getent = stubs / "getent"
        getent.write_text(
            "#!/bin/sh\n"
            f'[ "$2" = {self.NAME} ] || exit 2\n'
            f'for a in $(cat {self.answer}); do echo "$a STREAM $2"; echo "$a DGRAM"; done\n'
        )
        getent.chmod(0o755)
        wrapper = stubs / "envoy"
        wrapper.write_text(f'#!/bin/sh\nexec {ENVOY} "$@" --use-dynamic-base-id\n')
        wrapper.chmod(0o755)

        self.run_dir = work / "run"
        self.env = {
            "PATH": f"{stubs}:/usr/bin:/bin",
            "NEST_GRPC_PUBLIC_HOST": "localhost",
            "NEST_GRPC_EDGE_PROXY_NAME": self.NAME,
            "NEST_GRPC_EDGE_PROXY_REFRESH": "1",
            "NEST_GRPC_UPSTREAM": f"127.0.0.1:{_free_port()}",
            # Envoy binds both itself (envoy_ports reads them back), so no other
            # test can take either first.
            "NEST_GRPC_LISTEN_PORT": "0",
            "NEST_GRPC_ADMIN_PORT": "0",
            "NEST_GRPC_CERT_DIR": str(certs),
            "NEST_GRPC_RUN_DIR": str(self.run_dir),
            "NEST_ENVOY_BINARY": str(wrapper),
            # The stand-ins' "edge network" is 127.0.0.0/8.
            "NEST_GRPC_PROC_NET": str(fake_routes(work / "net", [("127.0.0.0", 8, None)])),
        }
        self.log = work / "gateway.log"
        handle = self.enterContext(open(self.log, "w"))
        gateway = subprocess.Popen(
            ["/bin/sh", str(GATEWAY / "gateway-entrypoint.sh")],
            env=self.env,
            stdout=handle,
            stderr=subprocess.STDOUT,
        )
        self.gateway = gateway
        self.stubs = stubs
        self.addCleanup(gateway.wait, 30)
        self.addCleanup(gateway.terminate)
        self.admin, self.listen = envoy_ports(
            self, gateway, self.run_dir / "admin.address", self.log, "the gateway"
        )
        self.wait_state("ok", f"{self.OLD}/32")
        self.edges = {}
        for address in (self.OLD, self.NEW, self.OTHER):
            self.edges[address] = EdgeProxy(self.listen, address)
            self.addCleanup(self.edges[address].close)

    def state(self) -> dict[str, str]:
        path = self.run_dir / "edge-proxy.state"
        lines = path.read_text().splitlines() if path.exists() else []
        return dict(line.split("=", 1) for line in lines if "=" in line)

    def wait_state(self, status: str, peer: str, reason: str = "") -> dict[str, str]:
        deadline = time.monotonic() + 30
        while True:
            state = self.state()
            if (
                state.get("status") == status
                and state.get("peer") == peer
                and reason in state.get("reason", "")
            ):
                return state
            if time.monotonic() > deadline:
                self.fail(f"state {state}, not {status} {peer}: {self.log.read_text()[-4000:]}")
            time.sleep(0.2)

    def stats(self) -> dict[str, str]:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.admin}/stats", timeout=5) as r:
            lines = r.read().decode().splitlines()
        return dict(line.split(": ", 1) for line in lines if ": " in line)

    def health(self) -> int:
        return subprocess.run(
            ["/bin/sh", str(GATEWAY / "gateway-entrypoint.sh"), "--health"],
            env=self.env,
            capture_output=True,
            check=False,
            timeout=30,
        ).returncode

    def channel(self, address: str) -> grpc.Channel:
        """A channel with its own connection (no subchannel shared with another channel)."""
        channel = grpc.secure_channel(
            f"localhost:{self.edges[address].port}",
            grpc.ssl_channel_credentials(self.ca.pem),
            options=[("grpc.use_local_subchannel_pool", 1), ("grpc.enable_retries", 0)],
        )
        self.addCleanup(channel.close)
        return channel

    def call(self, channel: grpc.Channel) -> grpc.StatusCode:
        """A path the gateway answers itself (404, so UNIMPLEMENTED) once the connection
        is admitted; a refused connection is UNAVAILABLE. No upstream is involved."""
        try:
            channel.unary_unary("/grpc.health.v1.Health/Check")(b"", timeout=10)
        except grpc.RpcError as exc:
            return cast(grpc.Call, exc).code()
        return grpc.StatusCode.OK

    def admitted(self, address: str) -> bool:
        return self.call(self.channel(address)) == grpc.StatusCode.UNIMPLEMENTED

    def test_a_moved_edge_proxy_is_followed_without_dropping_connections(self):
        self.assertTrue(self.admitted(self.OLD))
        self.assertFalse(self.admitted(self.NEW))
        self.assertEqual(self.health(), 0)
        # One long-lived connection from the old address, open across the move.
        open_channel = self.channel(self.OLD)
        self.assertEqual(self.call(open_channel), grpc.StatusCode.UNIMPLEMENTED)
        connections = self.edges[self.OLD].accepted
        before = self.stats()

        self.answer.write_text(self.NEW)
        self.wait_state("ok", f"{self.NEW}/32")
        rbac = (self.run_dir / "edge" / "edge-rbac.yaml").read_text()
        self.assertIn(f'address_prefix: "{self.NEW}", prefix_len: 32', rbac)
        self.assertNotIn(self.OLD, rbac)
        after = self.stats()
        prefix = "extension_config_discovery.network_filter.edge_rbac."
        self.assertEqual(after[prefix + "version_text"], f'"{self.NEW}/32"')
        self.assertGreater(
            int(after[prefix + "update_success"]), int(before[prefix + "update_success"])
        )
        # The new peer is admitted and the old one refused, for new connections.
        self.assertTrue(self.admitted(self.NEW))
        denied = int(self.stats().get("edge_only.rbac.denied", "0"))
        self.assertFalse(self.admitted(self.OLD))
        self.assertGreater(int(self.stats()["edge_only.rbac.denied"]), denied)
        # The connection opened before the move still carries calls, on the same TCP
        # connection, and the listener was neither replaced, updated nor drained.
        self.assertEqual(self.call(open_channel), grpc.StatusCode.UNIMPLEMENTED)
        self.assertEqual(self.edges[self.OLD].accepted, connections + 1)  # +1: the refused one
        final = self.stats()
        for name in (
            "listener_manager.listener_modified",
            "listener_manager.listener_in_place_updated",
            "listener_manager.listener_removed",
            "listener_manager.total_filter_chains_draining",
            "listener_manager.total_listeners_draining",
        ):
            self.assertEqual(final[name], before[name], name)
        self.assertEqual(final["listener_manager.total_listeners_active"], "1")
        # An ordinary move never touches the per-request gate.
        self.assertEqual(
            final["extension_config_discovery.http_filter.edge_gate.version_text"], '"pass"'
        )
        self.assertEqual(self.health(), 0)
        log = self.log.read_text()
        self.assertIn(f"moved from {self.OLD}/32 to {self.NEW}/32", log)
        self.assertIn(f"Envoy enforces the new RBAC peer {self.NEW}/32", log)

    def test_an_unresolvable_name_keeps_the_last_good_peer(self):
        for answer, reason in (
            ("", "does not resolve"),
            # Off the gateway's networks (an upstream resolver's answer).
            ("10.99.0.1", "not on any network this gateway joins"),
        ):
            with self.subTest(answer=answer):
                self.answer.write_text(answer)
                self.wait_state("stale", f"{self.OLD}/32", reason)
                self.assertNotEqual(self.health(), 0)
                # Never open: the last good peer only.
                self.assertTrue(self.admitted(self.OLD))
                self.assertFalse(self.admitted(self.OTHER))
                self.assertFalse(self.admitted(self.NEW))
                rbac = (self.run_dir / "edge" / "edge-rbac.yaml").read_text()
                self.assertEqual(rbac.count("direct_remote_ip"), 1)
                self.assertIn(f'address_prefix: "{self.OLD}", prefix_len: 32', rbac)
        self.answer.write_text(self.OLD)
        self.wait_state("ok", f"{self.OLD}/32")
        self.assertEqual(self.health(), 0)
        log = self.log.read_text()
        self.assertIn(f"cannot re-resolve the edge proxy: {self.NAME} does not resolve", log)
        self.assertIn(f"Envoy keeps {self.OLD}/32", log)
        self.assertIn(f"{self.NAME} resolves to {self.OLD}/32 again", log)

    def assert_admits_no_one(self, reason: str) -> None:
        state = self.wait_state("refused", "none", reason)
        self.assertIn(
            "remove the other holder of the name, then recreate the gateway", state["reason"]
        )
        self.assertNotEqual(self.health(), 0)
        for address in (self.OLD, self.NEW, self.OTHER):
            self.assertFalse(self.admitted(address), address)
        rbac = (self.run_dir / "edge" / "edge-rbac.yaml").read_text()
        self.assertIn('version_info: "none"', rbac)
        self.assertNotIn("direct_remote_ip", rbac)
        stats = self.stats()
        self.assertEqual(
            stats["extension_config_discovery.network_filter.edge_rbac.version_text"], '"none"'
        )
        self.assertEqual(
            stats["extension_config_discovery.http_filter.edge_gate.version_text"], '"refused"'
        )
        gate = (self.run_dir / "gate" / "edge-gate.yaml").read_text()
        self.assertIn("rules: { action: ALLOW, policies: {} }", gate)

    def assert_same_channel_refused(self, channel: grpc.Channel, address: str, opened: int):
        """A harmless call on a channel admitted before the refusal is refused now (gRPC
        PERMISSION_DENIED from the gate), on the same TCP connection: no reconnect."""
        self.assertEqual(self.call(channel), grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(self.edges[address].accepted, opened)

    def test_a_squatter_that_held_the_name_while_traefik_was_away_is_not_kept(self):
        """Review of #182: Traefik (OLD) is recreated; while it is away another container
        (OTHER) is the name's only holder and is followed; when the new Traefik (NEW)
        comes up beside it the name is ambiguous, and nobody is admitted, the squatter
        included, from then on, whatever the name resolves to."""
        self.answer.write_text("")
        self.wait_state("stale", f"{self.OLD}/32", "does not resolve")
        self.answer.write_text(self.OTHER)
        self.wait_state("ok", f"{self.OTHER}/32")
        # The squatter opens a channel while it is the followed peer.
        squatter = self.channel(self.OTHER)
        self.assertEqual(self.call(squatter), grpc.StatusCode.UNIMPLEMENTED)
        opened = self.edges[self.OTHER].accepted
        self.answer.write_text(f"{self.NEW} {self.OTHER}")
        self.assert_admits_no_one("resolves to 2 addresses")
        # Its open channel carries no further call (review of #182).
        self.assert_same_channel_refused(squatter, self.OTHER, opened + 1)  # +1: the refused probe
        for answer in (self.OTHER, self.NEW):  # following stays stopped
            self.answer.write_text(answer)
            time.sleep(3)
            self.assert_admits_no_one("resolves to 2 addresses")
        log = self.log.read_text()
        self.assertIn(
            f"switching Envoy from {self.OTHER}/32 to admit no edge proxy, and no longer "
            f"following {self.NAME} until the gateway is recreated",
            log,
        )
        self.assertIn(
            f"Envoy admits no edge proxy: new connections from {self.OTHER}/32 are refused, "
            "and connections already open carry no new request",
            log,
        )

    def assert_envoy_stopped(self, channel: grpc.Channel) -> None:
        """The refusal could not be verified, so the watcher stopped Envoy: the gateway
        process ends, the channel admitted before carries no call, and the state says
        why without claiming that Envoy admits no one."""
        try:
            self.gateway.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.fail(f"Envoy was not stopped: {self.log.read_text()[-4000:]}")
        self.assertNotEqual(self.call(channel), grpc.StatusCode.UNIMPLEMENTED)
        state = self.state()
        self.assertEqual(state.get("status"), "refused", state)
        self.assertEqual(state.get("peer"), f"{self.OLD}/32", state)
        self.assertIn("Envoy did not confirm the refusal and was stopped", state.get("reason", ""))
        self.assertIn(f"could not confirm that Envoy refuses {self.OLD}/32", self.log.read_text())

    def test_a_refusal_that_cannot_be_written_stops_envoy(self):
        """Review of #182: publishing the refusal fails (the gate's directory is gone and
        a file is in its place, which even root cannot rename into)."""
        admitted = self.channel(self.OLD)
        self.assertEqual(self.call(admitted), grpc.StatusCode.UNIMPLEMENTED)
        gate_dir = self.run_dir / "gate"
        shutil.rmtree(gate_dir)
        gate_dir.write_text("not a directory\n")
        self.answer.write_text(f"{self.OLD} {self.OTHER}")
        self.assert_envoy_stopped(admitted)

    def test_a_refusal_envoy_does_not_acknowledge_stops_envoy(self):
        """Review of #182: the files are written but Envoy's acknowledgement cannot be
        read (the watcher's admin requests fail), so the refusal is unverified."""
        admitted = self.channel(self.OLD)
        self.assertEqual(self.call(admitted), grpc.StatusCode.UNIMPLEMENTED)
        failing = self.stubs / "bash"  # admin_get runs bash from PATH; the stubs come first
        failing.write_text("#!/bin/sh\nexit 1\n")
        failing.chmod(0o755)
        self.answer.write_text(f"{self.OLD} {self.OTHER}")
        self.assert_envoy_stopped(admitted)

    def test_a_stalled_admin_port_cannot_hold_up_the_refusal(self):
        """Review of #182: the admin endpoint accepts the watcher's connection and then
        never answers nor closes. Each admin request and the whole wait are bounded, so
        the unverified refusal still stops Envoy, within the documented ~36 s."""
        stall = socket.socket()
        stall.bind(("127.0.0.1", 0))
        stall.listen(64)
        held: list[socket.socket] = []
        self.addCleanup(lambda: [s.close() for s in [*held, stall]])

        def accept() -> None:
            while True:
                try:
                    held.append(stall.accept()[0])  # read nothing, answer nothing
                except OSError:
                    return

        threading.Thread(target=accept, daemon=True).start()
        admitted = self.channel(self.OLD)
        self.assertEqual(self.call(admitted), grpc.StatusCode.UNIMPLEMENTED)
        # The watcher's admin requests (bash -c SCRIPT admin PORT PATH) go to the stall.
        port = stall.getsockname()[1]
        redirect = self.stubs / "bash"
        redirect.write_text(f'#!/bin/sh\nexec /bin/bash "$1" "$2" "$3" {port} "$5"\n')
        redirect.chmod(0o755)
        started = time.monotonic()
        self.answer.write_text(f"{self.OLD} {self.OTHER}")
        self.assert_envoy_stopped(admitted)
        self.assertLess(time.monotonic() - started, 45)
        self.assertTrue(held, "the watcher never connected to the stalled admin port")

    def test_a_second_claimant_beside_traefik_is_never_followed(self):
        """A second holder appears while Traefik runs (the name is ambiguous), then
        Traefik is recreated and the claimant is the only holder: it is never adopted."""
        admitted = self.channel(self.OLD)
        self.assertEqual(self.call(admitted), grpc.StatusCode.UNIMPLEMENTED)
        opened = self.edges[self.OLD].accepted
        self.answer.write_text(f"{self.OLD} {self.OTHER}")
        self.assert_admits_no_one("resolves to 2 addresses")
        self.assert_same_channel_refused(admitted, self.OLD, opened + 1)  # +1: the refused probe
        self.answer.write_text(self.OTHER)
        time.sleep(3)
        self.assert_admits_no_one("resolves to 2 addresses")
        self.assertNotIn(f"to {self.OTHER}/32", self.log.read_text())

    @unittest.skipUnless(DOCTOR.is_file(), "requires the repository's scripts/")
    def test_the_doctor_reads_the_peer_envoy_enforces(self):
        """`nest-deploy-doctor.py gateway-runtime` reads the RBAC peer in effect through
        the same admin request it sends into the gateway, here run locally."""
        doctor = _load_doctor()

        def here(argv):
            argv = list(argv)
            assert argv[:3] == ["docker", "exec", "gateway"], argv
            done = subprocess.run(argv[3:], capture_output=True, text=True, timeout=30, check=False)
            return doctor.Result(done.returncode, done.stdout, done.stderr)

        docker = doctor.Docker(run=here)
        peers = doctor.enforced_edge_peers(docker, "gateway", str(self.admin))
        self.assertEqual(peers, [f"{self.OLD}/32"])
        self.answer.write_text(self.NEW)
        self.wait_state("ok", f"{self.NEW}/32")
        self.assertEqual(
            doctor.enforced_edge_peers(docker, "gateway", str(self.admin)), [f"{self.NEW}/32"]
        )
        # Admitting no one is read as no peer (an empty list), not as unreadable.
        self.answer.write_text(f"{self.NEW} {self.OTHER}")
        self.wait_state("refused", "none", "resolves to 2 addresses")
        self.assertEqual(doctor.enforced_edge_peers(docker, "gateway", str(self.admin)), [])
