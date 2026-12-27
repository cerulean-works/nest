"""Settings for package downloads, and what a Platform with a wheel store needs (#435)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from types import MappingProxyType

import pytest
from test_shared_preparation import OTHER, World

from nest import config_file
from nest.config import (
    MIN_PACKAGE_DOWNLOAD_TIMEOUT,
    ConfigError,
    ControllerConfig,
    LoginNode,
    PlatformProfile,
    _check_stores_apart,
    _check_wheel_store,
    _Reader,
    load_controller_config,
)
from nest.controller import package_times, recovery_threshold
from nest.errors import SSHError
from nest.package_errors import outcome_error
from nest.shared_preparation import Times
from nest.wheel_selection import SelectionError


def _profile(**changes) -> PlatformProfile:
    profile = PlatformProfile(
        id="lab",
        ssh_mode="A",
        login_nodes=(LoginNode("login.example"),),
        account="a",
        workdir="/a/nest",
        compute_network="none",
        wheel_store="/a/nest-store",
    )
    return replace(profile, **changes)


def _problems(profile: PlatformProfile, ssh_timeout=60.0, registry="required") -> list[str]:
    reader = _Reader({})
    _check_wheel_store(reader, profile, ssh_timeout=ssh_timeout, execution_registry=registry)
    return list(reader.problems)


def test_the_defaults_and_the_settings():
    config = load_controller_config({})
    assert (config.package_downloads, config.package_download_timeout) == (4, 7200.0)
    config = load_controller_config(
        {"NEST_LIMIT_PACKAGE_DOWNLOADS": "64", "NEST_PACKAGE_DOWNLOAD_TIMEOUT": "1200.5"}
    )
    assert (config.package_downloads, config.package_download_timeout) == (64, 1200.5)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("NEST_LIMIT_PACKAGE_DOWNLOADS", "0"),
        ("NEST_LIMIT_PACKAGE_DOWNLOADS", "65"),
        ("NEST_LIMIT_PACKAGE_DOWNLOADS", "many"),
    ],
)
def test_a_wrong_setting_stops_the_start(name, value):
    with pytest.raises(ConfigError) as caught:
        load_controller_config({name: value})
    [problem] = caught.value.problems
    assert name in problem


def _timeout(value: str, source: str) -> float:
    """The setting as the Controller reads it at its start."""
    environ = {"NEST_PACKAGE_DOWNLOAD_TIMEOUT": value}
    if source == "file":
        toml = f"[controller]\npackage_download_timeout = {value}\n"
        environ = config_file.resolve({config_file.CONFIG_TOML_ENV: toml}).environ
    return load_controller_config(environ).package_download_timeout


@pytest.mark.parametrize("source", ["environment", "file"])
def test_the_total_has_a_range(source):
    assert MIN_PACKAGE_DOWNLOAD_TIMEOUT == 2 * Times().slot == 1200
    for value in ("1200", "1200.0", "86400"):
        assert _timeout(value, source) == float(value)
    for value in ("0", "-1200", "123", "1199.9", "86400.1", "1e300", "1e-300", "inf", "nan"):
        with pytest.raises(ConfigError) as caught:
            _timeout(value, source)
        [problem] = caught.value.problems
        assert "PACKAGE_DOWNLOAD_TIMEOUT" in problem or "package_download_timeout" in problem
        assert "from 1200 to 86400 seconds" in problem


def test_an_empty_total_counts_as_unset():
    assert _timeout("", "environment") == 7200.0


HOST, SAME, ELSEWHERE = "login.example", "LOGIN.example.", "login.elsewhere"


@pytest.mark.parametrize(
    ("first", "second", "host", "apart"),
    [
        ("/a/store", "/a/store", HOST, False),
        ("/a/store", "/a/store", SAME, False),
        ("/a/store", "/a/store/", HOST, False),
        ("/a/store", "/a/store/two", HOST, False),
        ("/a/store/two", "/a/store", HOST, False),
        ("/a/store", "/a/store-two", HOST, True),
        ("/a/store", "/a/two", HOST, True),
        # Another cluster: the same path is another directory.
        ("/a/store", "/a/store", ELSEWHERE, True),
        ("/a/store", None, HOST, True),
        (None, None, HOST, True),
    ],
)
def test_two_platforms_never_share_a_store(first, second, host, apart):
    reader = _Reader({})
    nodes = (LoginNode("other.example"), LoginNode(host, 2222))
    profiles = [
        _profile(wheel_store=first),
        _profile(id="none", wheel_store=None),
        _profile(id="two", wheel_store=second, login_nodes=nodes),
    ]
    _check_stores_apart(reader, profiles)
    problems = list(reader.problems)
    assert (problems == []) == apart
    if not apart:
        [problem] = problems
        assert "Platforms lab and two" in problem and "/a/" not in problem


def test_every_pair_of_platforms_is_compared():
    reader = _Reader({})
    stores = {"one": "/a/x", "two": "/a/y", "three": "/a/z", "four": "/a/y"}
    _check_stores_apart(reader, [_profile(id=i, wheel_store=s) for i, s in stores.items()])
    [problem] = reader.problems
    assert "Platforms two and four" in problem


def test_a_usable_store_and_no_store_have_no_problems():
    assert _problems(_profile()) == []
    assert _problems(_profile(), ssh_timeout=16) == []
    nothing = _profile(wheel_store=None, compute_network="full", workdir=None)
    assert _problems(nothing, ssh_timeout=1, registry="legacy") == []


@pytest.mark.parametrize(
    ("changes", "words"),
    [
        ({"wheel_store": "relative/store"}, "absolute path"),
        ({"wheel_store": "/a/../store"}, "absolute path"),
        ({"wheel_store": "/a/nest"}, "outside the Platform's WORKDIR"),
        ({"wheel_store": "/a/nest/store"}, "outside the Platform's WORKDIR"),
        ({"wheel_store": "/a/nest/store", "workdir": "/a/nest/"}, "outside the Platform's WORKDIR"),
        ({"wheel_store": "/a/b", "workdir": "/a/b/nest"}, "outside the Platform's WORKDIR"),
        ({"compute_network": "full"}, "COMPUTE_NETWORK=none"),
    ],
)
def test_a_store_that_cannot_work_stops_the_start(changes, words):
    [problem] = _problems(_profile(**changes))
    assert words in problem and "Platform lab" in problem


@pytest.mark.parametrize("timeout", [1, 15, 15.9])
def test_a_store_needs_time_for_a_download_step(timeout):
    [problem] = _problems(_profile(), ssh_timeout=timeout)
    assert f"NEST_SSH_TIMEOUT of at least 16 seconds, got {timeout:g}" in problem


def test_a_store_needs_the_registry():
    [problem] = _problems(_profile(), registry="legacy")
    assert "NEST_EXECUTION_REGISTRY=required" in problem


def test_the_start_checks_every_platforms_store(monkeypatch):
    checked, compared = [], []
    monkeypatch.setattr(
        "nest.config._check_stores_apart",
        lambda reader, profiles: compared.append([p.id for p in profiles]),
    )
    monkeypatch.setattr(
        "nest.config._check_wheel_store",
        lambda reader, profile, **values: checked.append((profile.id, values)),
    )
    environ = {"NEST_PLATFORMS": "one,two", "NEST_SSH_TIMEOUT": "20"}
    for name in ("ONE", "TWO"):
        environ |= {
            f"NEST_PLATFORM_{name}_LOGIN_NODES": f"{name.lower()}.example",
            f"NEST_PLATFORM_{name}_ACCOUNT": "a",
            f"NEST_PLATFORM_{name}_WORKDIR": "/a/nest",
        }
    load_controller_config(environ)
    values = {"ssh_timeout": 20.0, "execution_registry": "legacy"}
    assert checked == [("one", values), ("two", values)]
    assert compared == [["one", "two"]]


@pytest.mark.parametrize(
    ("store", "environment", "ssh", "seconds"),
    [
        (None, 60.0, 30.0, 60 + 120 + 300),
        (None, 1800.0, 60.0, 1800 + 240 + 300),
        ("/a/nest-store", 60.0, 30.0, 600 + 120 + 300),
        ("/a/nest-store", 600.0, 16.0, 600 + 64 + 300),
        ("/a/nest-store", 1800.0, 60.0, 1800 + 240 + 300),
    ],
)
def test_recovery_waits_long_enough_for_the_check_of_a_large_wheel(
    store, environment, ssh, seconds
):
    config = ControllerConfig(
        platforms=MappingProxyType({"lab": _profile(wheel_store=store)}),
        environment_timeout=environment,
        ssh_timeout=ssh,
    )
    assert recovery_threshold(config) == timedelta(seconds=seconds)


@pytest.mark.parametrize("stores", [("/a/nest-store", None), (None, "/a/nest-store")])
def test_recovery_waits_longer_when_any_platform_has_a_store(stores):
    platforms = {f"p{n}": _profile(id=f"p{n}", wheel_store=s) for n, s in enumerate(stores)}
    config = ControllerConfig(
        platforms=MappingProxyType(platforms), environment_timeout=60.0, ssh_timeout=30.0
    )
    assert recovery_threshold(config) == timedelta(seconds=600 + 120 + 300)


def test_no_setting_changes_the_ten_minutes_for_a_download_slot():
    """With the smallest total, a run still waits for the whole time and is told why."""
    settings = {
        "NEST_LIMIT_PACKAGE_DOWNLOADS": "1",
        "NEST_PACKAGE_DOWNLOAD_TIMEOUT": f"{MIN_PACKAGE_DOWNLOAD_TIMEOUT:g}",
        "NEST_ENVIRONMENT_TIMEOUT": "45",
        "NEST_SSH_TIMEOUT": "17",
    }
    # A new package setting must be added here.
    package = {s.env for s in config_file.SETTINGS if "PACKAGE" in s.env}
    assert package <= set(settings)
    times = package_times(load_controller_config(settings))
    world = World(total=1)
    world.shared._times = times
    holder = world.waiting("alice", OTHER)
    world.downloading()
    waits = world.waiting("bob")
    world.until(lambda: waits._slot_wait is not None)
    start = world.now
    for later in (300, 599):
        world.now = start + later
        world.shared.tick()
        assert waits.wait(0) is None
    world.now = start + 601
    world.shared.tick()
    outcome = waits.wait(0)
    assert outcome is not None and outcome.reason == "slot_timeout"
    error = outcome_error(outcome, (), download_timeout=times.download)
    assert (error.kind, str(error)) == (
        "limit_package_downloads",
        "This Platform is already running 1 package download; nothing was submitted, retry shortly",
    )
    for member in (holder, waits):
        member.leave()
    world.settled()
    assert package_times(load_controller_config({})) == Times(download=7200.0, build=3600.0)


_DOWNLOAD = (
    "package_download_timeout",
    (
        "Downloading the packages took longer than 20 minutes. The downloaded files are kept: "
        "run it again to continue."
    ),
)
_SLOT = (
    "limit_package_downloads",
    "This Platform is already running 1 package download; nothing was submitted, retry shortly",
)
_NO_ANSWER = (
    "package_download_timeout",
    (
        "The cluster didn't answer in time, so Nest couldn't prepare the packages. Nothing was "
        "submitted: try again later."
    ),
)
_INTERNAL = (
    "package_download_failed",
    "Nest couldn't prepare the packages. Run it again to continue where it stopped.",
)


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("the download runs", _DOWNLOAD),
        ("the download began late and hangs", _DOWNLOAD),
        ("the slot wait began late", _SLOT),
        ("the login node never answers", _NO_ANSWER),
        ("the store never answers", _NO_ANSWER),
        ("the selection never succeeds", _INTERNAL),
        ("the selection never reaches the login node", _NO_ANSWER),
    ],
)
def test_a_run_whose_whole_time_is_over_is_told_what_it_waited_for(case, expected):
    """With the smallest total. Files are only kept if a download really started."""
    settings = {
        "NEST_LIMIT_PACKAGE_DOWNLOADS": "1",
        "NEST_PACKAGE_DOWNLOAD_TIMEOUT": f"{MIN_PACKAGE_DOWNLOAD_TIMEOUT:g}",
    }
    times = package_times(load_controller_config(settings))
    assert times.download == 1200
    world = World(total=1)
    world.shared._times = times
    holder = None
    if case == "the slot wait began late":
        holder = world.waiting("alice", OTHER)
        world.downloading()
    if case == "the login node never answers":
        world.answers = [None] * 1000
    elif case == "the selection never succeeds":
        world.selections = [SelectionError("busy")] * 1000
    elif case == "the selection never reaches the login node":
        world.selections = [SSHError("no route")] * 1000
    elif case.endswith(("late", "hangs")):
        world.answers = [None] * 45
    world.downloads.silent = case == "the store never answers"
    run = world.waiting("bob")
    group, start = run._group, world.now
    while world.now + 15 < start + 1200:
        world.now += 15
        world.shared.tick()
        assert run.wait(0) is None
        # The answer to this question, before the clock goes on.
        world.until(lambda: not group.working or group.slot is not None)
    if case.endswith(("runs", "hangs")):
        world.until(lambda: group.progress is not None)
    world.now = start + 1199
    world.shared.tick()
    assert run.wait(0) is None
    if case.endswith(("late", "hangs")):
        assert run._slot_wait is not None and run._slot_wait > start + 600
    world.now = start + 1201
    world.shared.tick()
    outcome = run.wait(0)
    assert outcome is not None
    error = outcome_error(outcome, (), download_timeout=times.download)
    assert (error.kind, str(error)) == expected
    if run._attempt in world.registry.joined:
        assert world.registry.ends[run._attempt] == outcome.reason
    for member in (run, holder):
        if member is not None:
            member.leave()
    world.settled()
    world.shared.close()
