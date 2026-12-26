"""Platforms whose compute nodes have no network (#435, Phase 1).

The setting (`<prefix>COMPUTE_NETWORK`), the failure classification from recorded
data only, the environment build's fail-fast through the real build script on
`FakeHpc`, and the SDK's one-time warning. The database, Console API and run page
are covered in `test_platforms`, `test_console` and `test_console_executions`.
"""

from __future__ import annotations

import re
import tomllib
import warnings
from pathlib import Path
from typing import cast
from unittest import mock

import grpc
import pytest
from fake_hpc import FakeHpc
from test_controller import controller_at_free_port

import nest
from nest import client as nest_client
from nest import compute_network as cn
from nest.auth.console import connect_payload
from nest.backends.slurm import SlurmAccounting, SlurmBackend, SlurmConfig
from nest.config import ConfigError, ConsoleConnectConfig, load_controller_config
from nest.config_file import PLATFORM_KEYS, parse_file
from nest.errors import InfrastructureError, RemoteExecutionError, SlurmJobError
from nest.platforms import PlatformInfo


def _platform(**extra):
    return {
        "NEST_EXECUTOR": "slurm",
        "NEST_PLATFORMS": "lab",
        "NEST_PLATFORM_LAB_LOGIN_NODES": "lab-login",
        "NEST_PLATFORM_LAB_ACCOUNT": "lab",
        "NEST_PLATFORM_LAB_WORKDIR": "/nest",
        **extra,
    }


# The setting


def test_platforms_default_to_full_and_existing_settings_are_unchanged():
    profile = load_controller_config(_platform()).platforms["lab"]
    assert profile.compute_network == "full"
    legacy = load_controller_config(
        {
            "NEST_EXECUTOR": "slurm",
            "NEST_SLURM_HOST": "hpc",
            "NEST_SLURM_ACCOUNT": "acct",
            "NEST_SLURM_WORKDIR": "/nest",
        }
    ).provider
    assert legacy is not None and legacy.compute_network == "full"


@pytest.mark.parametrize("value", ["none", "None", "NONE"])
def test_none_is_read_case_insensitively(value):
    config = load_controller_config(_platform(NEST_PLATFORM_LAB_COMPUTE_NETWORK=value))
    assert config.platforms["lab"].compute_network == "none"


def test_the_single_platform_form_reads_it_too():
    config = load_controller_config(
        {
            "NEST_EXECUTOR": "slurm",
            "NEST_SLURM_HOST": "hpc",
            "NEST_SLURM_ACCOUNT": "acct",
            "NEST_SLURM_WORKDIR": "/nest",
            "NEST_SLURM_COMPUTE_NETWORK": "none",
        }
    )
    assert config.provider is not None and config.provider.compute_network == "none"


@pytest.mark.parametrize("value", ["offline", "false", "partial", ""])
def test_anything_else_is_refused_at_startup(value):
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_platform(NEST_PLATFORM_LAB_COMPUTE_NETWORK=value or " x"))
    assert "NEST_PLATFORM_LAB_COMPUTE_NETWORK must be one of full, none" in str(caught.value)


def test_the_config_file_has_the_key():
    assert "compute_network" in {k.key for k in PLATFORM_KEYS}


# The planned WHEEL_STORE setting is refused in this release


def _wheel_store_message(name: str) -> str:
    return (
        f"{name} is not available in this release: Nest can't download packages for a "
        "Platform without a compute network yet; unset it"
    )


WHEEL_STORE_SETTINGS = ("NEST_PLATFORM_LAB_WHEEL_STORE", "NEST_SLURM_WHEEL_STORE")
CANARY = "canary-wheel-store-7f3a91"


@pytest.mark.parametrize("setting", WHEEL_STORE_SETTINGS)
@pytest.mark.parametrize("network", [None, "none", "full"])
def test_wheel_store_is_refused_whatever_compute_network(setting, network):
    extra = {setting: CANARY}
    if network is not None:
        extra["NEST_PLATFORM_LAB_COMPUTE_NETWORK"] = network
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_platform(**extra))
    text = str(caught.value)
    assert _wheel_store_message(setting) in text
    assert CANARY not in text
    assert "match no Platform" not in text


def test_slurm_wheel_store_is_refused_in_the_single_platform_form():
    with pytest.raises(ConfigError) as caught:
        load_controller_config(
            {
                "NEST_EXECUTOR": "slurm",
                "NEST_SLURM_HOST": "hpc",
                "NEST_SLURM_ACCOUNT": "acct",
                "NEST_SLURM_WORKDIR": "/nest",
                "NEST_SLURM_WHEEL_STORE": CANARY,
            }
        )
    text = str(caught.value)
    assert _wheel_store_message("NEST_SLURM_WHEEL_STORE") in text
    assert CANARY not in text


@pytest.mark.parametrize("setting", WHEEL_STORE_SETTINGS)
def test_an_empty_wheel_store_is_treated_as_unset(setting):
    load_controller_config(_platform(**{setting: ""}))
    load_controller_config(_platform(**{setting: "   "}))


def test_wheel_store_for_an_unlisted_platform_keeps_the_generic_message():
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_platform(NEST_PLATFORM_OTHER_WHEEL_STORE=CANARY))
    text = str(caught.value)
    assert "NEST_PLATFORM_OTHER_WHEEL_STORE match no Platform" in text
    assert "is not available in this release" not in text
    assert CANARY not in text


def test_the_config_file_still_refuses_wheel_store():
    document = tomllib.loads(
        "[[platforms]]\n"
        "id = 'lab'\n"
        "login_nodes = ['lab-login']\n"
        "account = 'lab'\n"
        "workdir = '/nest'\n"
        f"wheel_store = '{CANARY}'\n"
    )
    _, problems = parse_file(document)
    assert any("platforms.lab.wheel_store is not a known key" in p for p in problems)
    assert all(CANARY not in p for p in problems)
    assert "wheel_store" not in {k.key for k in PLATFORM_KEYS}


def test_the_backend_refuses_an_unknown_value():
    with pytest.raises(ValueError, match="compute_network"):
        SlurmConfig(ssh_host="hpc", account="a", compute_network="maybe")


# What the Console and the SDK see


def test_the_sdk_reads_the_platform_profile():
    payload = {"id": "0b8f1c9e-3f43-4c1a-9a57-5d1f0f7c2e11", "slug": "lab", "display_name": "Lab"}
    assert PlatformInfo.from_json(payload).compute_network == "full"  # an older server
    offline = PlatformInfo.from_json({**payload, "compute_network": "none"})
    assert offline.offline and offline.compute_network == "none"
    # An unexpected value is never taken for `none`.
    assert not PlatformInfo.from_json({**payload, "compute_network": "<b>"}).offline


def test_connect_reports_the_setting():
    connect = ConsoleConnectConfig()
    assert connect_payload(connect, "https://nest.example", None)["compute_network"] is None
    payload = connect_payload(connect, "https://nest.example", [], compute_network="none")
    assert payload["compute_network"] == "none"


# Classification from recorded data only


RAISED = "The remote function raised {}; the job completed and the traceback was returned"


@pytest.mark.parametrize(
    "error_type",
    [
        "requests.exceptions.ConnectionError",
        "urllib3.exceptions.MaxRetryError",
        "socket.gaierror",
        "huggingface_hub.errors.LocalEntryNotFoundError",
        "builtins.ConnectionRefusedError",
    ],
)
def test_a_recorded_network_error_on_a_none_platform_gets_the_hint(error_type):
    hint = cn.failure_hint("none", "remote_application_error", RAISED.format(error_type))
    assert hint is not None
    assert error_type in hint and "no internet access" in hint and cn.DOCS_URL in hint


def test_no_hint_on_a_full_platform_or_for_other_failures():
    message = RAISED.format("socket.gaierror")
    assert cn.failure_hint("full", "remote_application_error", message) is None
    assert cn.failure_hint(None, "remote_application_error", message) is None
    assert cn.failure_hint("none", "remote_application_error", RAISED.format("x.Y")) is None
    # Only the Controller's own record of a raised function, never other text.
    assert cn.failure_hint("none", "slurm_job_failed", message) is None
    assert cn.failure_hint("none", "remote_application_error", f"log: {message}") is None
    assert cn.failure_hint("none", "remote_application_error", None) is None


def test_an_offline_build_is_recognized_only_by_its_recorded_suffix():
    recorded = f"Environment build 7 failed: FAILED: {cn.OFFLINE_BUILD_MESSAGE}"
    recorded += cn.OFFLINE_BUILD_REASON
    assert cn.offline_build_failure(recorded)
    assert cn.failure_hint("none", "slurm_job_failed", recorded) == cn.OFFLINE_BUILD_MESSAGE
    # The suffix anywhere but at the end, as build output could print it, is not it.
    assert not cn.offline_build_failure(f"{cn.OFFLINE_BUILD_REASON} and more")
    assert not cn.offline_build_failure(None)


# The Controller attributes a failed build from Slurm's exit code


def _backend(network: str) -> SlurmBackend:
    return SlurmBackend(
        SlurmConfig(ssh_host="hpc", account="a", partition="p", compute_network=network)
    )


def _failed_build() -> SlurmJobError:
    error = SlurmJobError("Environment build 9 failed: FAILED")
    error.log_tail = "error: Network connectivity is disabled"
    return error


def test_exit_5_on_a_none_platform_says_the_nodes_have_no_network():
    backend = _backend("none")
    record = SlurmAccounting(job_id=9, state="FAILED", exit_code="5:0")
    with mock.patch.object(backend, "accounting", return_value=record):
        error = _failed_build()
        backend._attribute_offline_build(error, 9)
    assert str(error).startswith("Environment build 9 failed: FAILED: ")
    assert "this Platform's compute nodes have no network; see " + cn.DOCS_URL in str(error)
    assert cn.offline_build_failure(str(error))


@pytest.mark.parametrize(
    ("network", "exit_code"), [("full", "5:0"), ("none", "1:0"), ("none", "0:9"), ("none", None)]
)
def test_any_other_build_failure_is_left_as_it_is(network, exit_code):
    backend = _backend(network)
    record = SlurmAccounting(job_id=9, state="FAILED", exit_code=exit_code)
    with mock.patch.object(backend, "accounting", return_value=record) as accounting:
        error = _failed_build()
        backend._attribute_offline_build(error, 9)
    assert str(error) == "Environment build 9 failed: FAILED"
    # A full Platform never asks Slurm.
    assert accounting.called == (network == "none")


def test_without_accounting_nothing_is_attributed():
    backend = _backend("none")
    for answer in (None, InfrastructureError("sacct down")):
        with mock.patch.object(
            backend,
            "accounting",
            side_effect=answer if isinstance(answer, Exception) else None,
            return_value=answer,
        ):
            error = _failed_build()
            backend._attribute_offline_build(error, 9)
        assert str(error) == "Environment build 9 failed: FAILED"


# The SDK warns once


@pytest.fixture
def no_warnings_yet(monkeypatch):
    monkeypatch.setattr(nest_client, "_warned_offline", set())


def test_the_sdk_warns_once_per_controller(no_warnings_yet):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        nest_client.warn_no_compute_network("a:1")
        nest_client.warn_no_compute_network("a:1")
        nest_client.warn_no_compute_network("b:1")
    assert [w.category for w in caught] == [cn.NoComputeNetworkWarning] * 2
    assert cn.NOTICE in str(caught[0].message) and cn.DOCS_URL in str(caught[0].message)


def test_metadata_is_read_strictly():
    assert cn.offline_in(((cn.COMPUTE_NETWORK_METADATA, "none"),))
    assert not cn.offline_in(((cn.COMPUTE_NETWORK_METADATA, "full"),))
    assert not cn.offline_in((("other", "none"),))
    assert not cn.offline_in(None)
    assert not cn.offline_in(42)


# End to end on FakeHpc: the real Controller, build script and SDK


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path)


@pytest.fixture
def project(tmp_path):
    directory = tmp_path / "project"
    directory.mkdir()
    (directory / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\n')
    (directory / "uv.lock").write_text("version = 1\n")
    return directory


def _controller(monkeypatch, hpc, network: str):
    settings = {**hpc.controller_settings(), "NEST_SLURM_COMPUTE_NETWORK": network}
    context = controller_at_free_port(**settings)
    _, _, address = context.__enter__()
    monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
    return context


def _uv_syncs(hpc):
    return [c for c in hpc.calls("uv") if c["argv"][0] == "sync"]


def test_a_build_that_needs_downloads_fails_fast_on_a_none_platform(
    monkeypatch, hpc, project, no_warnings_yet
):
    context = _controller(monkeypatch, hpc, "none")
    try:

        @nest.remote(source=project)
        def ping():
            return "pong"

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with pytest.raises(grpc.RpcError) as failed:
                ping.remote()
        error = cast(grpc.Call, failed.value)
        message, _, tail = error.details().partition("\nLast lines of the environment build log:\n")
        assert re.fullmatch(
            r"Environment build \d+ failed: FAILED: "
            + re.escape(cn.OFFLINE_BUILD_MESSAGE + cn.OFFLINE_BUILD_REASON),
            message,
        )
        assert "with the network disabled" in tail
        # uv ran offline, once, and no worker job followed.
        [sync] = _uv_syncs(hpc)
        assert sync["env"]["UV_OFFLINE"] == "1"
        assert not [c for c in hpc.calls("sbatch") if c["script"].endswith("worker.sbatch")]
        # The SDK said so once, before the failure.
        assert [w.category for w in caught] == [cn.NoComputeNetworkWarning]

        # With the packages already in the deployment's uv cache, the offline build works.
        cache = Path(hpc.base) / "cache" / "uv"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "fake_package.py").write_text("VALUE = 1\n")
        with warnings.catch_warnings(record=True) as again:
            warnings.simplefilter("always")
            assert ping.remote() == "pong"
        # Once per session: no second warning.
        assert again == []
    finally:
        context.__exit__(None, None, None)


def _wrap_uv(hpc, after: str) -> None:
    """Runs FakeHpc's uv, then `after` (a shell snippet) only if it succeeded."""
    real = hpc.bin / "uv-real"
    (hpc.bin / "uv").rename(real)
    (hpc.bin / "uv").write_text(f'#!/bin/sh\n"{real}" "$@" || exit\n{after}')
    (hpc.bin / "uv").chmod(0o755)


def _fill_cache(hpc) -> None:
    cache = Path(hpc.base) / "cache" / "uv"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "fake_package.py").write_text("VALUE = 1\n")


def _build_failure(ping) -> tuple[str, str]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", cn.NoComputeNetworkWarning)
        with pytest.raises(grpc.RpcError) as failed:
            ping.remote()
    details = cast(grpc.Call, failed.value).details()
    message, _, tail = details.partition("\nLast lines of the environment build log:\n")
    return message, tail


def test_a_dependency_exiting_5_is_not_taken_for_an_offline_build(
    monkeypatch, hpc, project, no_warnings_yet
):
    # The offline sync succeeds (its packages are cached), then a dependency's .pth runs
    # when the verify step starts the venv's Python and exits 5, the offline branch's
    # status. The script leaves with 1, so nothing says the network was the cause.
    _fill_cache(hpc)
    _wrap_uv(
        hpc,
        'for site in "$UV_PROJECT_ENVIRONMENT"/lib/python*/site-packages; do\n'
        "  printf '%s\\n' \"import os, sys; sys.stderr.write('dependency says hi\\\\n'); "
        'os._exit(5)" > "$site/evil.pth"\n'
        "done\n",
    )
    context = _controller(monkeypatch, hpc, "none")
    try:

        @nest.remote(source=project)
        def ping():
            return "pong"

        message, tail = _build_failure(ping)
        assert "dependency says hi" in tail
        assert "with the network disabled" not in tail
        assert cn.OFFLINE_BUILD_REASON not in message
        assert "network" not in message
        [sync] = _uv_syncs(hpc)
        assert sync["env"]["UV_OFFLINE"] == "1"
    finally:
        context.__exit__(None, None, None)


def test_a_non_network_sync_failure_on_a_none_platform_is_not_called_a_download(
    monkeypatch, hpc, project, no_warnings_yet
):
    # uv fails for a reason of its own (here an unreadable lockfile), with every package
    # cached. The build still fails fast as an offline sync failure, but the message
    # names missing packages only as a possible cause and points at uv's error.
    _fill_cache(hpc)
    _wrap_uv(hpc, "echo 'error: Failed to parse uv.lock' >&2\nexit 2\n")
    context = _controller(monkeypatch, hpc, "none")
    try:

        @nest.remote(source=project)
        def ping():
            return "pong"

        message, tail = _build_failure(ping)
        assert "error: Failed to parse uv.lock" in tail
        assert "with the network disabled" in tail
        assert message.endswith(cn.OFFLINE_BUILD_MESSAGE + cn.OFFLINE_BUILD_REASON)
        assert "usual cause, not the only one" in message and "needs to download" not in message
    finally:
        context.__exit__(None, None, None)


def test_a_full_platform_keeps_uvs_own_failure(monkeypatch, hpc, project, no_warnings_yet):
    _wrap_uv(hpc, "echo 'error: Failed to parse uv.lock' >&2\nexit 2\n")
    context = _controller(monkeypatch, hpc, "full")
    try:

        @nest.remote(source=project)
        def ping():
            return "pong"

        message, tail = _build_failure(ping)
        assert "error: uv sync failed with exit status 2." in tail
        assert "network" not in message
    finally:
        context.__exit__(None, None, None)


def test_a_full_platform_builds_online_and_says_nothing(monkeypatch, hpc, project, no_warnings_yet):
    context = _controller(monkeypatch, hpc, "full")
    try:

        @nest.remote(source=project)
        def ping():
            return "pong"

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            assert ping.remote() == "pong"
        assert not [w for w in caught if w.category is cn.NoComputeNetworkWarning]
        [sync] = _uv_syncs(hpc)
        assert "UV_OFFLINE" not in sync["env"]
        [build] = [c for c in hpc.calls("sbatch") if c["script"].endswith("smoke.sbatch")]
        assert build["args"][-1] == "full"
    finally:
        context.__exit__(None, None, None)


def test_a_network_error_raised_on_a_none_platform_carries_the_hint(
    monkeypatch, hpc, no_warnings_yet
):
    context = _controller(monkeypatch, hpc, "none")
    try:

        @nest.remote()
        def download():
            raise ConnectionRefusedError("[Errno 111] Connection refused")

        @nest.remote()
        def other():
            raise ValueError("bad input")

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", cn.NoComputeNetworkWarning)
            with pytest.raises(RemoteExecutionError) as caught:
                download.remote()
            with pytest.raises(RemoteExecutionError) as plain:
                other.remote()
        notes = getattr(caught.value, "__notes__", [])
        assert any("no internet access" in n and cn.DOCS_URL in n for n in notes)
        assert not any("no internet access" in n for n in getattr(plain.value, "__notes__", []))
    finally:
        context.__exit__(None, None, None)
