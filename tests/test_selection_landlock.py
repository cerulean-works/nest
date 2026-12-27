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
import tempfile
import types
from pathlib import Path
from typing import Any

import packaging
import pytest

from nest import selection_child, wheel_selection
from nest.wheel_selection import SelectionLimits, WheelSelector

LANDLOCK_ABI = selection_child.landlock_abi()
needs_landlock = pytest.mark.skipif(
    LANDLOCK_ABI is None,
    reason="this kernel doesn't support Landlock (or its syscall is blocked)",
)


class FakeLibc:
    """Records the Landlock syscalls instead of changing the test process."""

    def __init__(self, *, abi: int = 4, fail_on: str | None = None, error: int = errno.EPERM):
        self.abi = abi
        self.fail_on = fail_on
        self.error = error
        self.calls: list[tuple[int, tuple[Any, ...]]] = []
        self.handled: list[int] = []
        self.rules: list[tuple[str, int]] = []
        self.privileges: list[tuple[int, ...]] = []
        self.events: list[str] = []
        self.restricted = False
        self._next_fd = 100

    def _fail(self) -> int:
        ctypes.set_errno(self.error)
        return -1

    def syscall(self, number: int, *args: Any) -> int:
        self.calls.append((number, args))
        if number == selection_child._SYS_LANDLOCK_CREATE_RULESET and args == (0, 0, 1):
            return self._fail() if self.fail_on == "probe" else self.abi
        if number == selection_child._SYS_LANDLOCK_CREATE_RULESET:
            if self.fail_on == "create":
                return self._fail()
            attr = ctypes.cast(args[0], ctypes.POINTER(selection_child._RulesetAttr)).contents
            self.handled.append(attr.handled_access_fs)
            self._next_fd = os.open(os.devnull, os.O_RDONLY)
            return self._next_fd
        if number == selection_child._SYS_LANDLOCK_ADD_RULE:
            if self.fail_on == "rule":
                return self._fail()
            rule = ctypes.cast(args[2], ctypes.POINTER(selection_child._PathBeneathAttr)).contents
            path = os.readlink(f"/proc/self/fd/{rule.parent_fd}")
            self.rules.append((path, rule.allowed_access))
            return 0
        if number == selection_child._SYS_LANDLOCK_RESTRICT_SELF:
            if self.fail_on == "restrict":
                return self._fail()
            self.events.append("restrict")
            self.restricted = True
            return 0
        raise AssertionError(f"unexpected syscall {number}")

    def prctl(self, *args: int) -> int:
        self.privileges.append(args)
        if self.fail_on == "prctl":
            return self._fail()
        self.events.append("prctl")
        return 0


def test_landlock_abi_reads_the_kernel_version() -> None:
    libc = FakeLibc(abi=4)
    assert selection_child.landlock_abi(libc=libc) == 4
    assert libc.calls == [(selection_child._SYS_LANDLOCK_CREATE_RULESET, (0, 0, 1))]


@pytest.mark.parametrize("error", [errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL, errno.EPERM])
def test_landlock_abi_is_none_when_the_kernel_refuses_it(error: int) -> None:
    libc = FakeLibc(fail_on="probe", error=error)
    assert selection_child.landlock_abi(libc=libc) is None
    assert libc.privileges == []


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
    assert temp in rules
    temp_rights = rules[temp]
    assert temp_rights & selection_child._LL_EXECUTE == 0
    for right in (
        selection_child._LL_READ_FILE,
        selection_child._LL_READ_DIR,
        selection_child._LL_WRITE_FILE,
        selection_child._LL_MAKE_REG,
        selection_child._LL_MAKE_DIR,
        selection_child._LL_REMOVE_FILE,
        selection_child._LL_REMOVE_DIR,
        selection_child._LL_REFER,
        selection_child._LL_TRUNCATE,
    ):
        assert temp_rights & right, right

    rx_file = selection_child._LL_READ_FILE | selection_child._LL_EXECUTE
    assert rules[os.path.realpath(uv)] == rx_file
    assert rules[os.path.realpath(sys.executable)] == rx_file
    rx_dir = (
        selection_child._LL_READ_FILE | selection_child._LL_READ_DIR | selection_child._LL_EXECUTE
    )
    for name in ("lib", "lib64"):
        directory = os.path.join(sys.base_prefix, name)
        if os.path.isdir(directory):
            assert rules[os.path.realpath(directory)] == rx_dir
    assert packaging.__file__
    assert rules[os.path.realpath(os.path.dirname(packaging.__file__))] == (
        selection_child._LL_READ_FILE | selection_child._LL_READ_DIR
    )
    for directory in ("/lib", "/lib64", "/usr/lib", "/usr/lib64", "/usr/local/lib"):
        if os.path.isdir(directory):
            assert rules[os.path.realpath(directory)] == rx_dir
    for config in ("/etc/ld.so.cache", "/etc/ld.so.preload"):
        if os.path.exists(config):
            assert rules[config] == selection_child._LL_READ_FILE
    if os.path.exists("/dev/null"):
        assert rules["/dev/null"] == selection_child._LL_READ_FILE | selection_child._LL_WRITE_FILE

    # Nothing outside them: no parent directory, root, /etc directory or /proc at all.
    assert os.path.realpath(canary) not in rules
    assert os.path.realpath(tmp_path) not in rules
    assert "/" not in rules
    for path in rules:
        assert path != "/etc"
        assert path != "/proc" and not path.startswith("/proc/")
        if path.startswith(os.path.realpath(tmp_path) + os.sep):
            assert path in (temp, os.path.realpath(uv))
        assert path != os.path.realpath(tmp_path)
    # Only the temp directory and /dev/null may be written.
    for path, rights in rules.items():
        if path not in (temp, "/dev/null"):
            assert rights & (selection_child._LL_WRITE_FILE | selection_child._LL_TRUNCATE) == 0
            assert (
                rights
                & (
                    selection_child._LL_MAKE_REG
                    | selection_child._LL_MAKE_DIR
                    | selection_child._LL_MAKE_SYM
                    | selection_child._LL_REMOVE_FILE
                    | selection_child._LL_REMOVE_DIR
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


@pytest.mark.parametrize("error", [errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL, errno.EPERM])
def test_unsupported_kernel_keeps_todays_behavior(tmp_path, error) -> None:
    libc = FakeLibc(fail_on="probe", error=error)
    assert selection_child.restrict_filesystem(str(tmp_path), "/usr/bin/uv", libc=libc) == (
        selection_child.LANDLOCK_UNSUPPORTED
    )
    assert [number for number, _ in libc.calls] == [selection_child._SYS_LANDLOCK_CREATE_RULESET]
    assert not libc.restricted
    assert libc.privileges == []


def test_missing_required_right_falls_back_cleanly(tmp_path, monkeypatch) -> None:
    libc = FakeLibc(abi=4)
    monkeypatch.setattr(
        selection_child,
        "_handled_rights",
        lambda abi: selection_child._LL_FS_ABI1 & ~selection_child._LL_READ_FILE,
    )
    assert selection_child.restrict_filesystem(str(tmp_path), "/usr/bin/uv", libc=libc) == (
        selection_child.LANDLOCK_UNSUPPORTED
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


def test_status_file_is_fixed_text(tmp_path) -> None:
    selection_child._write_landlock_status(str(tmp_path), selection_child.LANDLOCK_UNSUPPORTED)
    assert (tmp_path / selection_child.LANDLOCK_STATUS_FILE).read_text() == (
        selection_child.LANDLOCK_UNSUPPORTED
    )
    # A directory that is gone is not an error; the parent just logs nothing.
    selection_child._write_landlock_status(str(tmp_path / "missing"), "active")


def test_parent_and_child_agree_on_the_status_file() -> None:
    assert wheel_selection._LANDLOCK_STATUS_FILE == selection_child.LANDLOCK_STATUS_FILE
    assert wheel_selection._LANDLOCK_UNSUPPORTED == selection_child.LANDLOCK_UNSUPPORTED
    assert wheel_selection._LANDLOCK_FAILED == selection_child.LANDLOCK_FAILED


def test_the_missing_restriction_is_logged_once(tmp_path, caplog, monkeypatch) -> None:
    monkeypatch.setattr(wheel_selection, "_landlock_reported", set())
    caplog.set_level(logging.WARNING)
    for index in range(2):
        directory = tmp_path / f"selection-{index}"
        directory.mkdir()
        (directory / wheel_selection._LANDLOCK_STATUS_FILE).write_text(
            wheel_selection._LANDLOCK_UNSUPPORTED
        )
        wheel_selection._report_landlock(str(directory))
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == wheel_selection._LANDLOCK_WARNING
    assert str(tmp_path) not in caplog.text


def test_a_failed_restriction_is_logged_once_and_active_is_silent(
    tmp_path, caplog, monkeypatch
) -> None:
    monkeypatch.setattr(wheel_selection, "_landlock_reported", set())
    caplog.set_level(logging.WARNING)
    for status in ("active", "missing"):
        directory = tmp_path / status
        directory.mkdir()
        if status == "active":
            (directory / wheel_selection._LANDLOCK_STATUS_FILE).write_text(status)
        wheel_selection._report_landlock(str(directory))
    assert caplog.text == ""
    for index in range(2):
        directory = tmp_path / f"failed-{index}"
        directory.mkdir()
        (directory / wheel_selection._LANDLOCK_STATUS_FILE).write_text(
            wheel_selection._LANDLOCK_FAILED
        )
        wheel_selection._report_landlock(str(directory))
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].getMessage() == wheel_selection._LANDLOCK_ERROR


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
        "import importlib.util, json, sys\n"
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


@needs_landlock
def test_a_restricted_selection_denies_outside_reads_and_still_selects(tmp_path) -> None:
    canary = tmp_path / "canary"
    canary.write_text("canary")
    host = "https://files.pythonhosted.org/packages"
    good = (
        'lock-version = "1.0"\ncreated-by = "uv"\n'
        '[[packages]]\nname = "p0"\nversion = "1.0"\n'
        f'wheels = [{{ url = "{host}/p0-1.0-py3-none-any.whl", size = 5, '
        f'hashes = {{ sha256 = "{"a" * 64}" }} }}]\n'
    )
    pyproject = b'[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.14"\n'
    lock = b'version = 1\nrequires-python = ">=3.14"\n'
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
        f"if denied == 2:\n    print({good!r})\nelse:\n    sys.exit(9)\n"
    )
    fake_uv.chmod(0o755)
    limits = SelectionLimits(seconds=2.0, wait_seconds=0.5, extra_processes=2000)
    wheels = WheelSelector(uv=str(fake_uv), limits=limits).select(
        pyproject, lock, "x86_64", user="u"
    )
    assert [wheel.filename for wheel in wheels] == ["p0-1.0-py3-none-any.whl"]


@needs_landlock
@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
def test_a_real_uv_export_succeeds_under_landlock(tmp_path, monkeypatch) -> None:
    created: list[Path] = []

    class TemporaryDirectory(tempfile.TemporaryDirectory):
        def __init__(self, *args: Any, **kwargs: Any):
            kwargs["dir"] = str(tmp_path)
            kwargs["delete"] = False
            super().__init__(*args, **kwargs)
            created.append(Path(self.name))

    monkeypatch.setattr(
        wheel_selection,
        "tempfile",
        types.SimpleNamespace(TemporaryDirectory=TemporaryDirectory),
    )
    host = "https://files.pythonhosted.org/packages"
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
        f'    {{ url = "{host}/wanted-1.0-py3-none-any.whl", '
        f'hash = "sha256:{"a" * 64}", size = 5 }},\n'
        "]\n"
    ).encode()
    uv = shutil.which("uv")
    assert uv is not None
    wheels = WheelSelector(uv=uv, limits=SelectionLimits(seconds=30)).select(
        pyproject, lock, "x86_64", user="u"
    )
    assert [wheel.filename for wheel in wheels] == ["wanted-1.0-py3-none-any.whl"]
    assert len(created) == 1
    assert (created[0] / selection_child.LANDLOCK_STATUS_FILE).read_text() == (
        selection_child.LANDLOCK_ACTIVE
    )
