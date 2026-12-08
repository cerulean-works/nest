"""Connection-failure messages: worded for the hosted gateway, a private or custom
Controller, or the local default; one line of cause, the gRPC error chained, never
a credential. Everything runs offline or on loopback."""

import os
import socket
import types
from typing import cast
from unittest import mock

import grpc
import pytest

from nest import client as nest_client
from nest.client import _controller_error, execute_remote
from nest.config import (
    DEFAULT_CONTROLLER_ADDRESS,
    HOSTED_GRPC_ADDRESS,
    MAIN_GRPC_ADDRESS,
    MAIN_TAILNET_ADDRESS,
    RELEASE_TAILNET_ADDRESS,
    load_client_config,
)
from nest.errors import CONNECTION_DOCS, connection_error

CANARY = "nest_svc_CANARYcanary0123456789abcdef"
JWT_CANARY = "eyJhbGciOiJIUzI1NiJ9.eyJjYW5hcnkiOnRydWV9.c2lnbmF0dXJlLWNhbmFyeQ"

SOCKET_CLOSED = (
    "failed to connect to all addresses; last error: UNAVAILABLE: "
    "ipv4:203.0.113.7:443: Socket closed"
)
TLS_FAILED = (
    "failed to connect to all addresses; last error: UNKNOWN: ipv4:203.0.113.7:443: "
    "Ssl handshake failed: SSL_ERROR_SSL: error:1000007d:SSL routines:"
    "OPENSSL_internal:CERTIFICATE_VERIFY_FAILED"
)
MID_CALL = "Socket closed"
REFUSED = (
    "failed to connect to all addresses; last error: UNAVAILABLE: "
    "ipv4:198.51.100.4:50051: Connection refused"
)


class FakeCall(grpc.RpcError):
    def __init__(self, code, details=""):
        self._code, self._details = code, details

    def code(self):
        return self._code

    def details(self):
        return self._details

    def trailing_metadata(self):
        return ()


def unavailable(address, details=SOCKET_CLOSED, *, hosted=False, tls=None, submits=True):
    error = _controller_error(
        FakeCall(grpc.StatusCode.UNAVAILABLE, details),
        address,
        900,
        hosted=hosted,
        # The hosted profile and the hosted gateways are TLS unless a test says otherwise.
        tls=(hosted or address.endswith(":443")) if tls is None else tls,
        submits=submits,
    )
    assert type(error) is ConnectionError  # the public type is unchanged
    return str(error)


@pytest.mark.parametrize(
    ("address", "hosted", "deployment"),
    [
        (HOSTED_GRPC_ADDRESS, True, "Release"),  # NEST_PROFILE=hosted
        (MAIN_GRPC_ADDRESS, False, "Main"),  # Main's gateway by NEST_CONTROLLER_ADDRESS
        ("GRPC.MAIN.NEST.CERULEAN.WORKS.:443", False, "Main"),
    ],
)
def test_hosted_gateway_names_the_endpoint_and_gateway_checks_never_vpn(
    address, hosted, deployment
):
    message = unavailable(address, hosted=hosted)
    first = message.splitlines()[0]
    assert first.startswith(f"Cannot connect to Cerulean-hosted Nest ({deployment}) at {address}")
    assert "over verified TLS" in first
    assert "closed it before the call was sent" in first
    assert "Socket closed" in first
    assert "nest auth status --check" in message
    assert f"scripts/verify-public-grpc.py {address}" in message
    assert "never falls back to an unencrypted connection" in message
    assert CONNECTION_DOCS in message
    assert "did not reach the Controller" in message
    for misleading in ("VPN", "Tailnet", "Tailscale"):
        assert misleading not in message
    if hosted:
        assert "To use another Controller, set NEST_CONTROLLER_ADDRESS" in message
    else:
        assert "This address comes from NEST_CONTROLLER_ADDRESS." in message


def test_hosted_profile_on_a_test_address_is_still_the_hosted_path():
    message = unavailable("localhost:8443", TLS_FAILED, hosted=True)
    assert message.startswith("Cannot connect to Cerulean-hosted Nest at localhost:8443")
    assert "the TLS handshake failed" in message.splitlines()[0]
    assert "VPN" not in message and "Tailnet" not in message


@pytest.mark.parametrize("address", [RELEASE_TAILNET_ADDRESS, MAIN_TAILNET_ADDRESS])
def test_tailnet_name_keeps_the_network_hint(address):
    message = unavailable(address)
    assert f"at {address} (NEST_CONTROLLER_ADDRESS)" in message.splitlines()[0]
    assert "Tailnet" in message
    assert "verify-public-grpc" not in message
    assert "verified TLS" not in message


def test_a_hosted_gateway_without_tls_never_claims_verified_tls():
    # load_client_config accepts Main's gateway in plaintext when no hosted session
    # is bound (NEST_CONTROLLER_TLS=false), so the message must not claim TLS.
    message = unavailable(MAIN_GRPC_ADDRESS, MID_CALL, tls=False)
    first = message.splitlines()[0]
    assert first.startswith(
        f"Cannot connect to the Nest Controller at {MAIN_GRPC_ADDRESS} (NEST_CONTROLLER_ADDRESS)"
    )
    assert "NEST_CONTROLLER_TLS=true" in message
    assert "serves only verified TLS" in message
    assert "matches the Controller's TLS setting" not in message  # the specific line suffices
    for wrong in ("over verified TLS", "never falls back", "VPN", "Tailnet"):
        assert wrong not in message


@pytest.mark.parametrize(("tls_setting", "verified"), [("false", False), ("true", True)])
def test_main_gateway_wording_follows_the_loaded_tls_setting(tls_setting, verified):
    # Through the real settings: the mapper gets the effective tls, as every caller passes it.
    config = load_client_config(
        {"NEST_CONTROLLER_ADDRESS": MAIN_GRPC_ADDRESS, "NEST_CONTROLLER_TLS": tls_setting}
    )
    assert (config.address, config.tls, config.profile) == (MAIN_GRPC_ADDRESS, verified, "custom")
    error = _controller_error(
        FakeCall(grpc.StatusCode.UNAVAILABLE, MID_CALL),
        config.address,
        config.rpc_timeout,
        auth_url=config.auth_url,
        hosted=config.profile == "hosted",
        tls=config.tls,
    )
    message = str(error)
    assert ("over verified TLS" in message) is verified
    assert ("never falls back" in message) is verified
    assert ("NEST_CONTROLLER_TLS=true" in message) is not verified


def test_a_read_only_call_says_it_is_safe_to_try_again():
    for address, hosted in ((HOSTED_GRPC_ADDRESS, True), ("nest.lab.example.org:50051", False)):
        message = unavailable(address, MID_CALL, hosted=hosted, submits=False)
        assert "only reads from the Controller, so it is safe to try again" in message
        assert "Slurm job" not in message
    # Never-sent evidence still wins: it is the more specific statement.
    message = unavailable(HOSTED_GRPC_ADDRESS, SOCKET_CLOSED, hosted=True, submits=False)
    assert "did not reach the Controller" in message


def test_custom_controller_names_the_setting_and_keeps_the_network_hint():
    message = unavailable("nest.lab.example.org:50051", REFUSED)
    first = message.splitlines()[0]
    assert first == (
        "Cannot connect to the Nest Controller at nest.lab.example.org:50051 "
        f"(NEST_CONTROLLER_ADDRESS): no connection could be opened (UNAVAILABLE: {REFUSED})."
    )
    assert "NEST_CONTROLLER_ADDRESS names the Controller" in message
    assert "VPN or Tailnet" in message
    assert "NEST_CONTROLLER_TLS" in message
    assert "verify-public-grpc" not in message


def test_local_default_says_to_start_it():
    message = unavailable(DEFAULT_CONTROLLER_ADDRESS, "connection refused")
    assert message.startswith(
        f"Cannot connect to the local Nest Controller at {DEFAULT_CONTROLLER_ADDRESS}"
    )
    assert "The Controller is running here" in message
    assert "VPN" not in message


def test_a_drop_during_the_call_says_the_job_may_still_run():
    for address, hosted in ((HOSTED_GRPC_ADDRESS, True), ("nest.lab.example.org:50051", False)):
        message = unavailable(address, MID_CALL, hosted=hosted)
        assert "the connection was closed" in message.splitlines()[0]
        assert "may have submitted a Slurm job that is still running" in message
        assert "does not cancel it" in message
        assert "never resends" in message
        assert "did not reach the Controller" not in message


@pytest.mark.parametrize(
    ("details", "phase"),
    [
        # gRPC's detail for an in-flight call whose keepalive PING went unanswered:
        # the hosted profile's most likely drop during a long call.
        ("keepalive watchdog timeout", "the connection timed out"),
        # chttp2 closes an established transport with this when a PING goes unanswered.
        ("ping timeout", "the connection timed out"),
        ("Connection timed out", "the connection timed out"),
        ("SSL_ERROR_SYSCALL: Connection reset by peer", "a TLS error ended the connection"),
        ("Connection reset by peer", "the connection was closed"),
        ("Network is unreachable", "the connection was lost"),
    ],
)
def test_mid_call_failures_without_the_pre_connection_marker_may_have_been_sent(details, phase):
    for address, hosted in ((HOSTED_GRPC_ADDRESS, True), ("nest.lab.example.org:50051", False)):
        message = unavailable(address, details, hosted=hosted)
        assert f": {phase} (UNAVAILABLE:" in message.splitlines()[0]
        assert "may have submitted a Slurm job that is still running" in message
        assert "did not reach the Controller" not in message
        for wrong in ("TLS handshake failed", "could be opened", "before the call was sent"):
            assert wrong not in message


@pytest.mark.parametrize(
    ("last_error", "phase"),
    [
        ("Ssl handshake failed: SSL_ERROR_SSL", "the TLS handshake failed"),
        ("Connection timed out", "no connection could be opened"),
        ("Connection refused", "no connection could be opened"),
        ("DNS resolution failed", "no connection could be opened"),
        ("Socket closed", "closed it before the call was sent"),
        ("something new", "no connection could be established"),
    ],
)
def test_failures_with_the_pre_connection_marker_were_never_sent(last_error, phase):
    details = f"failed to connect to all addresses; last error: UNAVAILABLE: {last_error}"
    message = unavailable(HOSTED_GRPC_ADDRESS, details, hosted=True)
    assert phase in message.splitlines()[0]
    assert "did not reach the Controller" in message
    assert "may have submitted" not in message


def test_unknown_details_claim_nothing_about_tls_or_submission():
    message = unavailable(HOSTED_GRPC_ADDRESS, "", hosted=True)
    first = message.splitlines()[0]
    assert first.endswith("over verified TLS (UNAVAILABLE: no details).")
    assert "TLS handshake" not in message
    assert "may have submitted" in message


def test_the_cause_is_one_line_and_bounded():
    details = "line one\n  line two\t" + "x" * 1000
    message = unavailable(HOSTED_GRPC_ADDRESS, details, hosted=True)
    first = message.splitlines()[0]
    assert "line one line two" in first
    assert first.endswith("...).")
    assert len(first) < 500


@pytest.mark.parametrize(
    "leak",
    [
        f"Bearer {CANARY}",
        f"authorization: Bearer {CANARY}",
        f"authorization={CANARY}",
        CANARY,
        JWT_CANARY,
        f"x-nest-project-id: {CANARY}",
    ],
)
def test_a_canary_token_never_appears_in_the_message(leak):
    for address, hosted in (
        (HOSTED_GRPC_ADDRESS, True),
        ("nest.lab.example.org:50051", False),
        (DEFAULT_CONTROLLER_ADDRESS, False),
    ):
        message = str(
            connection_error(address, f"{SOCKET_CLOSED} {leak}", hosted_profile=hosted, tls=hosted)
        )
        assert "CANARY" not in message
        assert JWT_CANARY not in message
        assert "[redacted]" in message


def test_execute_remote_chains_the_grpc_error_as_the_cause():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]  # closed once the block ends: nothing listens
    resources = types.SimpleNamespace(gpu=0, cpu=0, nodes=None)
    environ = {k: v for k, v in os.environ.items() if not k.startswith("NEST_")}
    environ.update(NEST_CONTROLLER_ADDRESS=f"127.0.0.1:{port}", NEST_RPC_TIMEOUT="10")
    with (
        mock.patch.dict("os.environ", environ, clear=True),
        nest_client.source_setting(False),
        pytest.raises(ConnectionError) as caught,
    ):
        execute_remote(abs, resources, None, -1)
    error = caught.value
    assert type(error) is ConnectionError
    assert isinstance(error.__cause__, grpc.RpcError)
    assert cast(grpc.Call, error.__cause__).code() == grpc.StatusCode.UNAVAILABLE
    first = str(error).splitlines()[0]
    assert first.startswith(f"Cannot connect to the Nest Controller at 127.0.0.1:{port}")
    assert "did not reach the Controller" in str(error)
