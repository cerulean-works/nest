"""Tests for confining the lock-reading child with Linux Landlock (#500)."""

from __future__ import annotations

import ctypes
import errno
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import packaging
import pytest

from nest import selection_child, wheel_selection
from nest.wheel_selection import SelectionError, SelectionLimits, WheelSelector

HOST = "https://files.pythonhosted.org/packages"
PYPROJECT = b'[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.14"\n'
LOCK = b'version = 1\nrequires-python = ">=3.14"\n'
GOOD = (
    'lock-version = "1.0"\ncreated-by = "uv"\n'
    '[[packages]]\nname = "p0"\nversion = "1.0"\n'
    f'wheels = [{{ url = "{HOST}/p0-1.0-py3-none-any.whl", size = 5, '
    f'hashes = {{ sha256 = "{"a" * 64}" }} }}]\n'
)

LANDLOCK_ABI = selection_child.landlock_abi()
needs_landlock = pytest.mark.skipif(
    LANDLOCK_ABI is None,
    reason="this kernel doesn't support Landlock (or its syscall is blocked)",
)


def _value(value: Any) -> Any:
    return getattr(value, "value", value)


class FakeLibc:
    """Records the Landlock syscalls instead of changing the test process."""

    def __init__(
        self,
        *,
        abi: int = 4,
        fail_on: str | None = None,
        error: int = errno.EPERM,
        raise_on: str | None = None,
        exception: BaseException | None = None,
    ):
        self.abi = abi
        self.fail_on = fail_on
        self.error = error
        self.raise_on = raise_on
        self.exception = exception
        self.calls: list[tuple[int, tuple[Any, ...]]] = []
        self.raw_calls: list[tuple[Any, tuple[Any, ...]]] = []
        self.handled: list[int] = []
        self.rules: list[tuple[str, int]] = []
        self.privileges: list[tuple[int, ...]] = []
        self.privilege_types: list[tuple[type, ...]] = []
        self.events: list[str] = []
        self.restricted = False
        self._next_fd = 100

    def _fail(self) -> int:
        ctypes.set_errno(self.error)
        return -1

    def syscall(self, number: Any, *args: Any) -> int:
        number_value = int(_value(number))
        values = tuple(_value(arg) for arg in args)
        self.calls.append((number_value, values))
        self.raw_calls.append((number, args))
        if (
            self.raise_on == "probe"
            and number_value == selection_child._SYS_LANDLOCK_CREATE_RULESET
            and values == (None, 0, 1)
        ):
            raise self.exception or RuntimeError("probe failed")
        if number_value == selection_child._SYS_LANDLOCK_CREATE_RULESET and values == (None, 0, 1):
            return self._fail() if self.fail_on == "probe" else self.abi
        if number_value == selection_child._SYS_LANDLOCK_CREATE_RULESET:
            if self.fail_on == "create":
                return self._fail()
            attr = ctypes.cast(args[0], ctypes.POINTER(selection_child._RulesetAttr)).contents
            self.handled.append(attr.handled_access_fs)
            self._next_fd = os.open(os.devnull, os.O_RDONLY)
            return self._next_fd
        if number_value == selection_child._SYS_LANDLOCK_ADD_RULE:
            if self.fail_on == "rule":
                return self._fail()
            rule = ctypes.cast(args[2], ctypes.POINTER(selection_child._PathBeneathAttr)).contents
            path = os.readlink(f"/proc/self/fd/{rule.parent_fd}")
            self.rules.append((path, rule.allowed_access))
            return 0
        if number_value == selection_child._SYS_LANDLOCK_RESTRICT_SELF:
            if self.fail_on == "restrict":
                return self._fail()
            self.events.append("restrict")
            self.restricted = True
            return 0
        raise AssertionError(f"unexpected syscall {number_value}")

    def prctl(self, *args: Any) -> int:
        self.privileges.append(tuple(_value(arg) for arg in args))
        self.privilege_types.append(tuple(type(arg) for arg in args))
        if self.fail_on == "prctl":
            return self._fail()
        self.events.append("prctl")
        return 0


def _mutated_child(tmp_path: Path, old: str, new: str, name: str) -> Path:
    """A copy of the real child with one line forced, for end-to-end status tests."""
    source = Path(selection_child.__file__).read_text()
    assert source.count(old) == 1, old
    path = tmp_path / name
    path.write_text(source.replace(old, new))
    return path


def _fake_uv(tmp_path: Path, body: str, name: str = "uv") -> Path:
    path = tmp_path / name
    path.write_text(f"#!{sys.executable} -IS\n{body}")
    path.chmod(0o755)
    return path


def test_landlock_abi_reads_the_kernel_version() -> None:
    libc = FakeLibc(abi=4)
    assert selection_child.landlock_abi(libc=libc) == 4
    assert libc.calls == [(selection_child._SYS_LANDLOCK_CREATE_RULESET, (None, 0, 1))]
    number, args = libc.raw_calls[0]
    assert isinstance(number, ctypes.c_long)
    assert number.value == selection_child._SYS_LANDLOCK_CREATE_RULESET
    assert isinstance(args[0], ctypes.c_void_p)
    assert args[0].value is None
    assert isinstance(args[1], ctypes.c_size_t)
    assert args[1].value == 0
    assert isinstance(args[2], ctypes.c_uint32)
    assert args[2].value == 1


@pytest.mark.parametrize("error", [errno.ENOSYS, errno.EOPNOTSUPP, errno.EPERM])
def test_landlock_abi_is_none_when_the_kernel_refuses_it(error: int) -> None:
    libc = FakeLibc(fail_on="probe", error=error)
    assert selection_child.landlock_abi(libc=libc) is None
    assert libc.privileges == []


@pytest.mark.parametrize("error", [errno.EINVAL, errno.EIO])
def test_landlock_abi_raises_on_unexpected_probe_errors(error: int) -> None:
    libc = FakeLibc(fail_on="probe", error=error)
    with pytest.raises(OSError) as caught:
        selection_child.landlock_abi(libc=libc)
    assert caught.value.errno == error


@pytest.mark.parametrize("error", [errno.EINVAL, errno.EIO])
def test_unexpected_probe_errors_fail_closed(tmp_path, error: int) -> None:
    libc = FakeLibc(fail_on="probe", error=error)
    assert selection_child.restrict_filesystem(str(tmp_path), "/usr/bin/uv", libc=libc) == (
        selection_child.LANDLOCK_FAILED
    )
    assert [number for number, _ in libc.calls] == [selection_child._SYS_LANDLOCK_CREATE_RULESET]
    assert not libc.restricted
    assert libc.privileges == []


@pytest.mark.parametrize(
    "exception", [RuntimeError("probe failed"), ctypes.ArgumentError("bad arguments")]
)
def test_unexpected_probe_exceptions_fail_closed(tmp_path, exception: BaseException) -> None:
    libc = FakeLibc(raise_on="probe", exception=exception)
    assert selection_child.restrict_filesystem(str(tmp_path), "/usr/bin/uv", libc=libc) == (
        selection_child.LANDLOCK_FAILED
    )
    assert not libc.restricted
    assert libc.privileges == []


def test_loading_libc_failure_stops_the_child_on_linux(tmp_path, monkeypatch) -> None:
    def fail() -> Any:
        raise OSError(errno.ENOENT, "no libc")

    monkeypatch.setattr(selection_child, "_load_libc", fail)
    assert selection_child.restrict_filesystem(str(tmp_path), "/usr/bin/uv") == (
        selection_child.LANDLOCK_FAILED
    )


def test_landlock_abi_is_none_off_linux(monkeypatch) -> None:
    monkeypatch.setattr(selection_child.sys, "platform", "darwin")
    libc = FakeLibc(abi=4)
    assert selection_child.landlock_abi(libc=libc) is None
    assert libc.calls == []
    assert selection_child.restrict_filesystem("/tmp/x", "/usr/bin/uv", libc=libc) == (
        selection_child.LANDLOCK_UNSUPPORTED
    )


def test_handled_rights_follow_the_abi_version() -> None:
    base = selection_child._LL_FS_ABI1
    assert selection_child._handled_rights(0) == 0
    assert selection_child._handled_rights(1) == base
    assert selection_child._handled_rights(2) == base | selection_child._LL_REFER
    full = base | selection_child._LL_REFER | selection_child._LL_TRUNCATE
    assert selection_child._handled_rights(3) == full
    # Later ABIs add none of the rights this restriction handles (no IOCTL_DEV).
    assert selection_child._handled_rights(4) == full
    assert selection_child._handled_rights(99) == full
    assert selection_child._REQUIRED_RIGHTS & base == selection_child._REQUIRED_RIGHTS


def test_path_beneath_layout_matches_the_kernels_packed_struct() -> None:
    # The kernel's struct is 12 bytes: u64 at 0, s32 at 8; trailing padding is ignored.
    assert selection_child._PathBeneathAttr.parent_fd.offset == 8
    assert ctypes.sizeof(selection_child._RulesetAttr) == 8


def test_landlock_rules_allow_only_the_temp_directory_runtime_and_uv(tmp_path) -> None:
    home = tmp_path / "temp"
    home.mkdir()
    uv = tmp_path / "uv"
    uv.write_text("")
    canary = tmp_path / "canary"
    canary.write_text("secret")

    pairs = selection_child._landlock_rules(str(home), str(uv))
    rules = dict(pairs)
    assert len(rules) == len(pairs)  # deduplicated by real path

    temp = os.path.realpath(home)
    expected = {
        temp,
        os.path.realpath(uv),
        os.path.realpath(sys.executable),
    }
    for name in ("lib", "lib64"):
        directory = os.path.join(sys.base_prefix, name)
        if os.path.isdir(directory):
            expected.add(os.path.realpath(directory))
    assert packaging.__file__
    expected.add(os.path.realpath(os.path.dirname(packaging.__file__)))
    for directory in ("/lib", "/lib64", "/usr/lib", "/usr/lib64", "/usr/local/lib"):
        if os.path.isdir(directory):
            expected.add(os.path.realpath(directory))
    for directory in (
        "/lib64",
        "/lib",
        "/usr/lib64",
        "/usr/lib",
        "/usr/local/lib",
        "/lib/x86_64-linux-gnu",
        "/lib/aarch64-linux-gnu",
        "/usr/lib/x86_64-linux-gnu",
        "/usr/lib/aarch64-linux-gnu",
    ):
        for name in ("ld-linux-x86-64.so.2", "ld-linux-aarch64.so.1"):
            loader = os.path.join(directory, name)
            if os.path.exists(loader):
                expected.add(os.path.realpath(loader))
    for config in ("/etc/ld.so.cache", "/etc/ld.so.preload"):
        if os.path.exists(config):
            expected.add(os.path.realpath(config))
    if os.path.exists("/dev/null"):
        expected.add(os.path.realpath("/dev/null"))
    assert set(rules) == expected
    assert os.path.realpath(canary) not in rules
    assert os.path.realpath(tmp_path) not in rules

    # Spelled out so widening the temporary directory's rights fails this test.
    temp_rights = (
        selection_child._LL_READ_FILE
        | selection_child._LL_READ_DIR
        | selection_child._LL_WRITE_FILE
        | selection_child._LL_REMOVE_DIR
        | selection_child._LL_REMOVE_FILE
        | selection_child._LL_MAKE_DIR
        | selection_child._LL_MAKE_REG
        | selection_child._LL_REFER
        | selection_child._LL_TRUNCATE
    )
    assert selection_child._TEMP_RIGHTS == temp_rights
    assert rules[temp] == temp_rights

    rx_file = selection_child._LL_READ_FILE | selection_child._LL_EXECUTE
    assert rules[os.path.realpath(uv)] == rx_file
    assert rules[os.path.realpath(sys.executable)] == rx_file
    read_dir = selection_child._LL_READ_FILE | selection_child._LL_READ_DIR
    for name in ("lib", "lib64"):
        directory = os.path.join(sys.base_prefix, name)
        if os.path.isdir(directory):
            assert rules[os.path.realpath(directory)] == read_dir
    assert rules[os.path.realpath(os.path.dirname(packaging.__file__))] == read_dir
    for directory in ("/lib", "/lib64", "/usr/lib", "/usr/lib64", "/usr/local/lib"):
        if os.path.isdir(directory):
            assert rules[os.path.realpath(directory)] == read_dir
    for directory in (
        "/lib64",
        "/lib",
        "/usr/lib64",
        "/usr/lib",
        "/usr/local/lib",
        "/lib/x86_64-linux-gnu",
        "/lib/aarch64-linux-gnu",
        "/usr/lib/x86_64-linux-gnu",
        "/usr/lib/aarch64-linux-gnu",
    ):
        for name in ("ld-linux-x86-64.so.2", "ld-linux-aarch64.so.1"):
            loader = os.path.join(directory, name)
            if os.path.exists(loader):
                assert rules[os.path.realpath(loader)] == rx_file
    for config in ("/etc/ld.so.cache", "/etc/ld.so.preload"):
        if os.path.exists(config):
            assert rules[os.path.realpath(config)] == selection_child._LL_READ_FILE
    if os.path.exists("/dev/null"):
        assert rules[os.path.realpath("/dev/null")] == (
            selection_child._LL_READ_FILE | selection_child._LL_WRITE_FILE
        )

    # Only the temporary directory and /dev/null may be written or changed.
    for path, rights in rules.items():
        if path == temp:
            continue
        if path == os.path.realpath("/dev/null"):
            assert rights == selection_child._LL_READ_FILE | selection_child._LL_WRITE_FILE
            continue
        assert (
            rights
            & (
                selection_child._LL_WRITE_FILE
                | selection_child._LL_TRUNCATE
                | selection_child._LL_REMOVE_DIR
                | selection_child._LL_REMOVE_FILE
                | selection_child._LL_MAKE_CHAR
                | selection_child._LL_MAKE_DIR
                | selection_child._LL_MAKE_REG
                | selection_child._LL_MAKE_SOCK
                | selection_child._LL_MAKE_FIFO
                | selection_child._LL_MAKE_BLOCK
                | selection_child._LL_MAKE_SYM
                | selection_child._LL_REFER
            )
            == 0
        )


@pytest.mark.parametrize("abi", [1, 2, 3, 4])
def test_applying_landlock_masks_rights_by_abi_and_sets_no_new_privileges(tmp_path, abi) -> None:
    home = tmp_path / "temp"
    home.mkdir()
    uv = tmp_path / "uv"
    uv.write_text("")
    libc = FakeLibc(abi=abi)

    assert selection_child.restrict_filesystem(str(home), str(uv), libc=libc) == (
        selection_child.LANDLOCK_ACTIVE
    )
    assert libc.restricted
    assert libc.privileges == [(selection_child._PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)]
    assert libc.privilege_types == [
        (ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong)
    ]
    assert libc.events == ["prctl", "restrict"]
    handled = selection_child._handled_rights(abi)
    assert libc.handled == [handled]

    rules = dict(libc.rules)
    assert set(rules) == {path for path, _ in selection_child._landlock_rules(str(home), str(uv))}
    assert all(rights & ~handled == 0 for rights in rules.values())
    temp_rights = rules[os.path.realpath(home)]
    assert temp_rights & selection_child._LL_EXECUTE == 0
    for optional in (selection_child._LL_REFER, selection_child._LL_TRUNCATE):
        supported = optional & handled
        assert temp_rights & optional == supported
    assert (
        rules[os.path.realpath(uv)] == selection_child._LL_READ_FILE | selection_child._LL_EXECUTE
    )

    # Landlock syscall arguments are typed ctypes values, not untyped variadic ints.
    add_rule = next(
        args
        for number, args in libc.raw_calls
        if _value(number) == selection_child._SYS_LANDLOCK_ADD_RULE
    )
    assert isinstance(add_rule[0], ctypes.c_int)
    assert isinstance(add_rule[1], ctypes.c_int)
    assert isinstance(add_rule[3], ctypes.c_uint32)
    restrict_self = next(
        args
        for number, args in libc.raw_calls
        if _value(number) == selection_child._SYS_LANDLOCK_RESTRICT_SELF
    )
    assert all(isinstance(arg, (ctypes.c_int, ctypes.c_uint32)) for arg in restrict_self)


@pytest.mark.parametrize("error", [errno.ENOSYS, errno.EOPNOTSUPP, errno.EPERM])
def test_unsupported_kernel_keeps_todays_behavior(tmp_path, error) -> None:
    libc = FakeLibc(fail_on="probe", error=error)
    assert selection_child.restrict_filesystem(str(tmp_path), "/usr/bin/uv", libc=libc) == (
        selection_child.LANDLOCK_UNSUPPORTED
    )
    assert [number for number, _ in libc.calls] == [selection_child._SYS_LANDLOCK_CREATE_RULESET]
    assert not libc.restricted
    assert libc.privileges == []


def test_missing_required_right_fails_closed(tmp_path, monkeypatch) -> None:
    libc = FakeLibc(abi=4)
    monkeypatch.setattr(
        selection_child,
        "_handled_rights",
        lambda abi: selection_child._LL_FS_ABI1 & ~selection_child._LL_READ_FILE,
    )
    assert selection_child.restrict_filesystem(str(tmp_path), "/usr/bin/uv", libc=libc) == (
        selection_child.LANDLOCK_FAILED
    )
    assert [number for number, _ in libc.calls] == [selection_child._SYS_LANDLOCK_CREATE_RULESET]
    assert not libc.restricted
    assert libc.privileges == []


@pytest.mark.parametrize("failure", ["create", "rule", "prctl", "restrict"])
def test_setup_failure_is_not_left_running_unrestricted(tmp_path, failure) -> None:
    home = tmp_path / "temp"
    home.mkdir()
    uv = tmp_path / "uv"
    uv.write_text("")
    libc = FakeLibc(abi=4, fail_on=failure)
    assert selection_child.restrict_filesystem(str(home), str(uv), libc=libc) == (
        selection_child.LANDLOCK_FAILED
    )
    assert not libc.restricted


def test_landlock_status_pipe_receives_fixed_bytes_and_closes() -> None:
    read_fd, write_fd = os.pipe()
    try:
        selection_child._send_landlock_status(write_fd, selection_child.LANDLOCK_UNSUPPORTED)
        with pytest.raises(OSError):
            os.fstat(write_fd)
        assert os.read(read_fd, 16) == b"unsupported"
        assert os.read(read_fd, 1) == b""
    finally:
        os.close(read_fd)


def test_parent_and_child_agree_on_the_status_values() -> None:
    assert wheel_selection._LANDLOCK_ACTIVE == selection_child.LANDLOCK_ACTIVE
    assert wheel_selection._LANDLOCK_UNSUPPORTED == selection_child.LANDLOCK_UNSUPPORTED
    assert wheel_selection._LANDLOCK_FAILED == selection_child.LANDLOCK_FAILED


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (b"active", selection_child.LANDLOCK_ACTIVE),
        (b"unsupported", selection_child.LANDLOCK_UNSUPPORTED),
        (b"failed", selection_child.LANDLOCK_FAILED),
        (b"", None),
        (b"active\n", selection_child.LANDLOCK_FAILED),
        (b" active", selection_child.LANDLOCK_FAILED),
        (b"unknown", selection_child.LANDLOCK_FAILED),
        (b"active" + b" " * 32, selection_child.LANDLOCK_FAILED),
        (b"\xff", selection_child.LANDLOCK_FAILED),
    ],
)
def test_read_landlock_status_is_bounded_and_strict(payload: bytes, expected: str | None) -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, payload)
        os.close(write_fd)
        os.set_blocking(read_fd, False)
        assert wheel_selection._read_landlock_status(read_fd) == expected
    finally:
        os.close(read_fd)


def test_read_landlock_status_without_written_bytes_is_none() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.set_blocking(read_fd, False)
        assert wheel_selection._read_landlock_status(read_fd) is None
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_read_landlock_status_treats_other_read_errors_as_failed(monkeypatch) -> None:
    def fail(_fd: int, _size: int) -> bytes:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(os, "read", fail)
    assert wheel_selection._read_landlock_status(0) == wheel_selection._LANDLOCK_FAILED


def test_the_missing_restriction_is_logged_once(caplog, monkeypatch) -> None:
    monkeypatch.setattr(wheel_selection, "_landlock_reported", set())
    caplog.set_level(logging.WARNING)
    for _ in range(2):
        wheel_selection._report_landlock(wheel_selection._LANDLOCK_UNSUPPORTED)
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert [record.getMessage() for record in warnings] == [wheel_selection._LANDLOCK_WARNING]


def test_a_failed_restriction_is_logged_once_and_active_is_silent(caplog, monkeypatch) -> None:
    monkeypatch.setattr(wheel_selection, "_landlock_reported", set())
    caplog.set_level(logging.WARNING)
    wheel_selection._report_landlock(wheel_selection._LANDLOCK_ACTIVE)
    assert caplog.text == ""
    for _ in range(2):
        wheel_selection._report_landlock(wheel_selection._LANDLOCK_FAILED)
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert [record.getMessage() for record in errors] == [wheel_selection._LANDLOCK_ERROR]


def test_unsupported_status_keeps_working_and_logs_once(tmp_path, monkeypatch, caplog) -> None:
    child = _mutated_child(
        tmp_path,
        "    status = restrict_filesystem(home, uv)\n",
        "    status = LANDLOCK_UNSUPPORTED\n",
        "child_unsupported.py",
    )
    monkeypatch.setattr(wheel_selection, "_CHILD", child)
    monkeypatch.setattr(wheel_selection, "_landlock_reported", set())
    caplog.set_level(logging.WARNING)
    uv = _fake_uv(tmp_path, f"print({GOOD!r})\n")
    selector = WheelSelector(uv=str(uv), limits=SelectionLimits(seconds=2.0, wait_seconds=0.5))
    for _ in range(2):
        wheels = selector.select(PYPROJECT, LOCK, "x86_64", user="u")
        assert [wheel.filename for wheel in wheels] == ["p0-1.0-py3-none-any.whl"]
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert [record.getMessage() for record in warnings] == [wheel_selection._LANDLOCK_WARNING]


def test_failed_status_stops_the_child_before_uv_starts(tmp_path, monkeypatch, caplog) -> None:
    child = _mutated_child(
        tmp_path,
        "    status = restrict_filesystem(home, uv)\n",
        "    status = LANDLOCK_FAILED\n",
        "child_failed.py",
    )
    monkeypatch.setattr(wheel_selection, "_CHILD", child)
    monkeypatch.setattr(wheel_selection, "_landlock_reported", set())
    caplog.set_level(logging.ERROR)
    marker = tmp_path / "uv-ran"
    uv = _fake_uv(
        tmp_path,
        f"import pathlib\npathlib.Path({str(marker)!r}).write_text('ran')\nprint({GOOD!r})\n",
    )
    selector = WheelSelector(uv=str(uv), limits=SelectionLimits(seconds=2.0, wait_seconds=0.5))
    with pytest.raises(SelectionError) as caught:
        selector.select(PYPROJECT, LOCK, "x86_64", user="u")
    assert caught.value.reason == "unavailable"
    assert not marker.exists()
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert [record.getMessage() for record in errors] == [wheel_selection._LANDLOCK_ERROR]


def test_cancelled_or_crashed_child_without_status_does_not_log_landlock_error(
    tmp_path, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(wheel_selection, "_landlock_reported", set())
    caplog.set_level(logging.WARNING)
    limits = SelectionLimits(seconds=5.0, wait_seconds=1.0)
    with pytest.raises(SelectionError) as caught:
        wheel_selection._run_group(
            [sys.executable, "-I", "-c", "import time; time.sleep(60)"],
            tmp_path,
            limits,
            lambda: False,
            landlock_status=True,
        )
    assert caught.value.reason == "cancelled"
    assert caplog.text == ""
    assert wheel_selection._landlock_reported == set()

    with pytest.raises(SelectionError) as caught:
        wheel_selection._run_group(
            [sys.executable, "-I", "-c", "import sys; sys.exit(3)"],
            tmp_path,
            limits,
            lambda: True,
            landlock_status=True,
        )
    assert caught.value.reason == "failed"
    errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    assert errors == ["Wheel selection child failed status=3"]
    assert wheel_selection._landlock_reported == set()


def test_child_exiting_zero_without_status_is_unavailable_and_logs_once(
    tmp_path, monkeypatch, caplog
) -> None:
    child = _mutated_child(
        tmp_path,
        "    _send_landlock_status(int(status_fd), status)\n",
        "    os.close(int(status_fd))\n",
        "child_silent.py",
    )
    monkeypatch.setattr(wheel_selection, "_CHILD", child)
    monkeypatch.setattr(wheel_selection, "_landlock_reported", set())
    caplog.set_level(logging.ERROR)
    uv = _fake_uv(tmp_path, f"print({GOOD!r})\n")
    selector = WheelSelector(uv=str(uv), limits=SelectionLimits(seconds=2.0, wait_seconds=0.5))
    with pytest.raises(SelectionError) as caught:
        selector.select(PYPROJECT, LOCK, "x86_64", user="u")
    assert caught.value.reason == "unavailable"
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert [record.getMessage() for record in errors] == [wheel_selection._LANDLOCK_ERROR]
    assert wheel_selection._landlock_reported == {wheel_selection._LANDLOCK_FAILED}


def test_parent_rejects_failed_status_even_if_the_child_ignores_it(
    tmp_path, monkeypatch, caplog
) -> None:
    source = Path(selection_child.__file__).read_text()
    for old, new in (
        ("    status = restrict_filesystem(home, uv)\n", "    status = LANDLOCK_FAILED\n"),
        ("    if status == LANDLOCK_FAILED:\n", "    if False:\n"),
    ):
        assert source.count(old) == 1, old
        source = source.replace(old, new)
    child = tmp_path / "child_failed_continues.py"
    child.write_text(source)
    monkeypatch.setattr(wheel_selection, "_CHILD", child)
    monkeypatch.setattr(wheel_selection, "_landlock_reported", set())
    caplog.set_level(logging.ERROR)
    uv = _fake_uv(tmp_path, f"print({GOOD!r})\n")
    selector = WheelSelector(uv=str(uv), limits=SelectionLimits(seconds=2.0, wait_seconds=0.5))
    with pytest.raises(SelectionError) as caught:
        selector.select(PYPROJECT, LOCK, "x86_64", user="u")
    assert caught.value.reason == "unavailable"
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert [record.getMessage() for record in errors] == [wheel_selection._LANDLOCK_ERROR]


@pytest.mark.parametrize("target", ["zero", "fifo"])
def test_uv_cannot_turn_the_status_channel_into_a_symlink_or_fifo(tmp_path, target: str) -> None:
    child = _mutated_child(
        tmp_path,
        "    status = restrict_filesystem(home, uv)\n",
        "    status = LANDLOCK_UNSUPPORTED\n",
        "child_unsupported.py",
    )
    plant = "os.symlink('/dev/zero', path)" if target == "zero" else "os.mkfifo(path)"
    uv = _fake_uv(
        tmp_path,
        "import os\n"
        "out = os.path.dirname(os.environ['HOME'])\n"
        "path = out + '/.landlock'\n"
        "try:\n"
        "    os.remove(path)\n"
        "except FileNotFoundError:\n"
        "    pass\n"
        f"{plant}\n"
        f"print({GOOD!r})\n",
    )
    code = (
        "import json, resource\n"
        f"resource.setrlimit(resource.RLIMIT_AS, ({512 << 20}, {512 << 20}))\n"
        "from pathlib import Path\n"
        "from nest import wheel_selection\n"
        f"wheel_selection._CHILD = Path({str(child)!r})\n"
        "wheel_selection._landlock_reported = set()\n"
        f"wheels = wheel_selection.WheelSelector(uv={str(uv)!r}, "
        "limits=wheel_selection.SelectionLimits(seconds=3.0, wait_seconds=1.0)).select("
        f"{PYPROJECT!r}, {LOCK!r}, 'x86_64', user='u')\n"
        "print(json.dumps([wheel.filename for wheel in wheels]))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == ["p0-1.0-py3-none-any.whl"]


@needs_landlock
def test_restricted_process_cannot_open_files_outside_the_allowed_paths(tmp_path) -> None:
    temp = tmp_path / "temp"
    (temp / "project").mkdir(parents=True)
    inside = temp / "project" / "allowed"
    inside.write_text("inside")
    canary = tmp_path / "canary"
    canary.write_text("canary")
    link = temp / "link"
    link.symlink_to(canary)
    script = (
        "import importlib.util, json, os, sys\n"
        f"spec = importlib.util.spec_from_file_location('c', {selection_child.__file__!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules['c'] = module\n"
        "spec.loader.exec_module(module)\n"
        f"status = module.restrict_filesystem({str(temp)!r}, {str(tmp_path / 'uv')!r})\n"
        "out = {'status': status}\n"
    )
    for key, action in (
        ("canary", f"open({str(canary)!r}).read()"),
        ("link", f"open({str(link)!r}).read()"),
        ("inside", f"open({str(inside)!r}).read()"),
        ("write", f"open({str(temp / 'new')!r}, 'w').write('x')"),
        ("outside_write", f"open({str(tmp_path / 'outside')!r}, 'w').write('x')"),
        ("symlink", f"os.symlink({str(inside)!r}, {str(temp / 'newlink')!r})"),
        ("mkfifo", f"os.mkfifo({str(temp / 'newfifo')!r})"),
        ("proc", "open('/proc/self/environ', 'rb').read()"),
    ):
        script += (
            "try:\n"
            f"    out[{key!r}] = {action}\n"
            "except PermissionError:\n"
            f"    out[{key!r}] = 'denied'\n"
            "except OSError as error:\n"
            f"    out[{key!r}] = type(error).__name__\n"
        )
    script += "print(json.dumps(out))\n"
    done = subprocess.run(
        [sys.executable, "-I", "-c", script], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr[-2000:]
    result = json.loads(done.stdout)
    assert result["status"] == selection_child.LANDLOCK_ACTIVE
    assert result["canary"] == "denied"
    assert result["link"] == "denied"
    assert result["proc"] == "denied"
    assert result["inside"] == "inside"
    assert result["write"] == 1
    assert result["outside_write"] == "denied"
    assert result["symlink"] == "denied"
    assert result["mkfifo"] == "denied"


@needs_landlock
def test_a_restricted_selection_denies_outside_reads_and_still_selects(tmp_path) -> None:
    canary = tmp_path / "canary"
    canary.write_text("canary")
    fake_uv = tmp_path / "uv"
    fake_uv.write_text(
        f"#!{sys.executable} -IS\n"
        "import os, sys\n"
        "denied = 0\n"
        f"for path in ({str(canary)!r}, f'/proc/{{os.getppid()}}/environ'):\n"
        "    try:\n"
        "        open(path, 'rb').read()\n"
        "    except PermissionError:\n"
        "        denied += 1\n"
        f"if denied == 2:\n    print({GOOD!r})\nelse:\n    sys.exit(9)\n"
    )
    fake_uv.chmod(0o755)
    limits = SelectionLimits(seconds=2.0, wait_seconds=0.5, extra_processes=2000)
    wheels = WheelSelector(uv=str(fake_uv), limits=limits).select(
        PYPROJECT, LOCK, "x86_64", user="u"
    )
    assert [wheel.filename for wheel in wheels] == ["p0-1.0-py3-none-any.whl"]


@needs_landlock
@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
def test_a_real_uv_export_succeeds_under_landlock(caplog, monkeypatch) -> None:
    monkeypatch.setattr(wheel_selection, "_landlock_reported", set())
    caplog.set_level(logging.WARNING)
    pyproject = (
        b'[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.14"\n'
        b'dependencies = ["wanted"]\n'
    )
    lock = (
        'version = 1\nrevision = 3\nrequires-python = ">=3.14"\n\n'
        '[[package]]\nname = "demo"\nversion = "0"\nsource = { virtual = "." }\n'
        'dependencies = [\n    { name = "wanted" },\n]\n\n'
        '[[package]]\nname = "wanted"\nversion = "1.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        "wheels = [\n"
        f'    {{ url = "{HOST}/wanted-1.0-py3-none-any.whl", '
        f'hash = "sha256:{"a" * 64}", size = 5 }},\n'
        "]\n"
    ).encode()
    uv = shutil.which("uv")
    assert uv is not None
    wheels = WheelSelector(uv=uv, limits=SelectionLimits(seconds=30)).select(
        pyproject, lock, "x86_64", user="u"
    )
    assert [wheel.filename for wheel in wheels] == ["wanted-1.0-py3-none-any.whl"]
    assert wheel_selection._LANDLOCK_WARNING not in caplog.text
    assert wheel_selection._LANDLOCK_ERROR not in caplog.text
