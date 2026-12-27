"""
The child process of [`wheel_selection`]: runs `uv export` on a user's `uv.lock` and
chooses one wheel per package for the HPC runtime image.

Run as a script by its path with `python -I`, never as part of `nest`, so it imports
only the standard library and `packaging`. It limits itself before it touches the
user's files; uv inherits the limits. On Linux, where the kernel supports Landlock, it
also confines the filesystem of itself and uv to the temporary directory, the uv
binary and the libraries they need. It writes how that went to a pipe the parent
passed, closes it before it reads the lock or starts uv, and the parent logs once when
it isn't active; it is not part of the answer. It prints one JSON object:
`{"wheels", "refused"}` or `{"error": <reason>}`, never text from the lock or from uv.
"""

from __future__ import annotations

import ctypes
import dataclasses
import errno
import json
import math
import os
import platform
import re
import resource
import selectors
import signal
import stat
import subprocess
import sys
import time
import tomllib
from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import unquote, urlparse

import packaging
from packaging.markers import Environment, Marker
from packaging.pylock import (
    Package,
    PackageArchive,
    PackageDirectory,
    PackageSdist,
    PackageVcs,
    PackageWheel,
    Pylock,
    PylockSelectError,
    PylockValidationError,
)
from packaging.tags import Tag, compatible_tags, cpython_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

# What the Dockerfile's hpc-runtime target is; tests/smoke_hpc_runtime.sh compares them.
TARGET_PYTHON = (3, 14)
TARGET_GLIBC = (2, 36)
MACHINES = ("x86_64", "aarch64")

_MIN_GLIBC_MINOR = {"x86_64": 5, "aarch64": 17}
_LEGACY_MANYLINUX: dict[str, dict[int, str]] = {
    "x86_64": {
        17: "manylinux2014_x86_64",
        12: "manylinux2010_x86_64",
        5: "manylinux1_x86_64",
    },
    "aarch64": {17: "manylinux2014_aarch64"},
}
_UNKNOWN_MARKER_VARIABLES = frozenset({"platform_release", "platform_version"})
_MARKER_TOKEN_RE = re.compile(r"""'[^']*'|"[^"]*"|[A-Za-z_][A-Za-z0-9_]*""")


class ChoiceError(ValueError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _manylinux_platforms(machine: str) -> list[str]:
    if machine not in MACHINES:
        raise ValueError(f"unsupported machine: {machine!r}")
    major, minor_max = TARGET_GLIBC
    legacy = _LEGACY_MANYLINUX[machine]
    platforms: list[str] = []
    for minor in range(minor_max, _MIN_GLIBC_MINOR[machine] - 1, -1):
        platforms.append(f"manylinux_{major}_{minor}_{machine}")
        alias = legacy.get(minor)
        if alias is not None:
            platforms.append(alias)
    # Last, as in uv. `packaging` 26.3 puts it first.
    platforms.append(f"linux_{machine}")
    return platforms


def target_tags(machine: str) -> list[Tag]:
    platforms = _manylinux_platforms(machine)
    return [
        *cpython_tags(TARGET_PYTHON, abis=["cp314"], platforms=platforms),
        *compatible_tags(TARGET_PYTHON, interpreter="cp314", platforms=platforms),
    ]


def target_environment(machine: str) -> dict[str, str]:
    if machine not in MACHINES:
        raise ValueError(f"unsupported machine: {machine!r}")
    if sys.version_info[:2] == TARGET_PYTHON:
        # The runtime image and the Controller share the same Python base image.
        full_version = platform.python_version()
    else:
        full_version = "3.14.0"
    return {
        "implementation_name": "cpython",
        "implementation_version": full_version,
        "os_name": "posix",
        "platform_machine": machine,
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_system": "Linux",
        "platform_version": "",
        "python_full_version": full_version,
        "python_version": "3.14",
        "sys_platform": "linux",
    }


def choose(document: dict[str, Any], machine: str) -> dict[str, list[dict[str, Any]]]:
    tags = target_tags(machine)
    tag_set = set(tags)
    env = target_environment(machine)
    try:
        lock = Pylock.from_dict(document)
    except PylockValidationError, ValueError, TypeError, AttributeError, KeyError:
        raise ChoiceError("lock_unreadable") from None
    if lock.requires_python is not None and not lock.requires_python.contains(
        env["python_full_version"]
    ):
        raise ChoiceError("requires_python")

    marker_env: dict[str, str | frozenset[str]] = {
        **env,
        "extras": frozenset(),
        "dependency_groups": frozenset(lock.default_groups or []),
    }
    by_name: dict[str, list[Package]] = {}
    for package in lock.packages:
        by_name.setdefault(str(package.name), []).append(package)

    wheels: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for name in sorted(by_name):
        active: list[Package] = []
        for package in by_name[name]:
            if package.marker is not None:
                if _marker_needs_unknown_platform(package.marker):
                    refused.append(_refusal(package, "marker"))
                    continue
                try:
                    applies = package.marker.evaluate(marker_env, context="lock_file")
                except ValueError, KeyError:
                    refused.append(_refusal(package, "marker"))
                    continue
                if not applies:
                    continue
            active.append(package)
        if len(active) > 1:
            refused.append({"name": name, "version": None, "reason": "ambiguous"})
            continue
        if not active:
            continue
        package = active[0]
        single = dataclasses.replace(lock, packages=[package])
        try:
            selected = list(single.select(environment=cast(Environment, env), tags=tags))
        except PylockSelectError:
            refused.append(_refusal(package, "no_wheel"))
            continue
        if not selected:
            continue
        _, source = selected[0]
        reason, wheel = _classify(package, source, tag_set)
        if reason is not None:
            refused.append(_refusal(package, reason))
        elif wheel is not None:
            wheels.append(wheel)

    wheels.sort(key=_sort_key)
    refused.sort(key=_sort_key)
    return {"wheels": wheels, "refused": refused}


def _classify(
    package: Package,
    source: PackageVcs | PackageDirectory | PackageArchive | PackageWheel | PackageSdist,
    tag_set: set[Tag],
) -> tuple[str | None, dict[str, Any] | None]:
    if isinstance(source, PackageVcs):
        return "git", None
    if isinstance(source, PackageDirectory):
        return "local", None
    if source.path and not source.url:
        return "local", None
    if isinstance(source, PackageSdist):
        return "no_wheel", None
    if isinstance(source, PackageWheel):
        url = source.url
        if url is None:
            return "local", None
        return _wheel_record(package, source.filename, url, source.hashes, source.size)
    if source.subdirectory is not None:
        return "no_wheel", None
    url = source.url
    if url is None:
        return "local", None
    filename = _url_path_name(url)
    try:
        wheel_name, _, _, wheel_tags = parse_wheel_filename(filename)
    except ValueError:
        return "no_wheel", None
    if wheel_name != package.name or not (wheel_tags & tag_set):
        return "no_wheel", None
    return _wheel_record(package, filename, url, source.hashes, source.size)


def _wheel_record(
    package: Package,
    filename: str,
    url: str,
    hashes: Mapping[str, str],
    size: int | None,
) -> tuple[str | None, dict[str, Any] | None]:
    sha256 = hashes.get("sha256")
    if not sha256:
        return "no_hash", None
    return None, {
        "name": str(package.name),
        "version": str(package.version) if package.version is not None else None,
        "filename": filename,
        "url": url,
        "sha256": sha256,
        "size": size,
    }


def _refusal(package: Package, reason: str) -> dict[str, Any]:
    return {
        "name": str(package.name),
        "version": str(package.version) if package.version is not None else None,
        "reason": reason,
    }


def _sort_key(entry: dict[str, Any]) -> tuple[str, int, Any]:
    version = entry["version"]
    if version is None:
        return (entry["name"], 0, "")
    return (entry["name"], 1, Version(version))


def _url_path_name(url: str) -> str:
    return unquote(urlparse(url).path.rsplit("/", 1)[-1])


def _marker_needs_unknown_platform(marker: Marker) -> bool:
    tokens = _MARKER_TOKEN_RE.findall(str(marker))
    return any(token in _UNKNOWN_MARKER_VARIABLES for token in tokens)


# The process -----------------------------------------------------------------

# A change here, or of the rules above, needs a new `wheel_selection.RULES`.
UV_ARGUMENTS = (
    "export",
    "--frozen",
    # Not only for speed: without it uv downloads a file whose hash the lock leaves out.
    "--offline",
    "--no-config",
    "--no-dev",
    "--no-emit-project",
    # The worker supplies Nest itself, as in scripts/environment-smoke.sbatch.
    "--no-emit-package",
    "nest",
    "--no-emit-package",
    "cerulean-nest",
    "--format",
    "pylock.toml",
)

_MAX_STDERR = 64 * 1024
_PID_MAX = 1 << 22
"""Linux's highest `pid_max`, so more processes than one user ID can have."""


class ChildError(Exception):
    """The selection ended for `reason`, a key of `wheel_selection`'s messages."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def limit_process(options: Mapping[str, Any]) -> None:
    """Applies every limit but the process limit, for good (soft and hard)."""
    cpu = math.ceil(options["seconds"]) + 1
    for limit, value in (
        (resource.RLIMIT_CORE, 0),
        # Ends a process that still computes when nobody is left to kill it.
        (resource.RLIMIT_CPU, cpu),
        # Address space. Linux ignores RLIMIT_RSS.
        (resource.RLIMIT_AS, options["memory_bytes"]),
        (resource.RLIMIT_FSIZE, options["file_bytes"]),
        (resource.RLIMIT_NOFILE, 256),
    ):
        hard = resource.getrlimit(limit)[1]
        value = value if hard == resource.RLIM_INFINITY else min(value, hard)
        # Reaching a hard CPU limit gives SIGKILL; one more second keeps SIGXCPU first.
        spare = 1 if limit == resource.RLIMIT_CPU else 0
        resource.setrlimit(limit, (value, value if value == hard else value + spare))


def _can_fork(limit: int, hard: int) -> bool:
    resource.setrlimit(resource.RLIMIT_NPROC, (limit, hard))
    try:
        pid = os.fork()
    except BlockingIOError:
        return False
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)
    return True


def limit_processes(extra: int) -> None:
    """
    Lets this user ID gain `extra` more processes and threads, as far as this process
    and its children are concerned.

    `RLIMIT_NPROC` is compared with every process and thread of the user ID on the
    host. /proc doesn't show those of other containers, so the count is found by trying
    limits: a fork succeeds only when the count is below the limit. It is a snapshot,
    not a quota: other processes that start use up `extra`, and those that end add to it.

    Linux doesn't apply the limit to root (or CAP_SYS_RESOURCE): every fork succeeds,
    and then nothing here limits processes.
    """
    hard = resource.getrlimit(resource.RLIMIT_NPROC)[1]
    top = _PID_MAX if hard == resource.RLIM_INFINITY else min(hard, _PID_MAX)
    if not _can_fork(top, hard):
        raise ChildError("could_not_start")
    low, high = 0, top
    while high - low > 1:
        middle = (low + high) // 2
        if _can_fork(middle, hard):
            high = middle
        else:
            low = middle
    # `high` is one more than the count, which includes this process.
    limit = min(high - 1 + extra, top)
    # The hard limit stays, so `run_uv` can measure again.
    resource.setrlimit(resource.RLIMIT_NPROC, (limit, hard))


# The filesystem restriction --------------------------------------------------

# Linux Landlock (linux/landlock.h). The syscall numbers are the same on x86_64 and
# aarch64, the machines the HPC runtime image supports and this child runs on.
_SYS_LANDLOCK_CREATE_RULESET = 444
_SYS_LANDLOCK_ADD_RULE = 445
_SYS_LANDLOCK_RESTRICT_SELF = 446
_CREATE_RULESET_VERSION = 1 << 0
_RULE_PATH_BENEATH = 1
_PR_SET_NO_NEW_PRIVS = 38

_LL_EXECUTE = 1 << 0
_LL_WRITE_FILE = 1 << 1
_LL_READ_FILE = 1 << 2
_LL_READ_DIR = 1 << 3
_LL_REMOVE_DIR = 1 << 4
_LL_REMOVE_FILE = 1 << 5
_LL_MAKE_CHAR = 1 << 6
_LL_MAKE_DIR = 1 << 7
_LL_MAKE_REG = 1 << 8
_LL_MAKE_SOCK = 1 << 9
_LL_MAKE_FIFO = 1 << 10
_LL_MAKE_BLOCK = 1 << 11
_LL_MAKE_SYM = 1 << 12
_LL_REFER = 1 << 13
_LL_TRUNCATE = 1 << 14

_LL_FS_ABI1 = (1 << 13) - 1
"""Every filesystem right Landlock ABI 1 handles: EXECUTE through MAKE_SYM."""

_DIR_READ = _LL_READ_FILE | _LL_READ_DIR
_FILE_RX = _LL_READ_FILE | _LL_EXECUTE
_FILE_RIGHTS = _LL_EXECUTE | _LL_WRITE_FILE | _LL_READ_FILE | _LL_TRUNCATE
_TEMP_RIGHTS = (
    _LL_READ_FILE
    | _LL_READ_DIR
    | _LL_WRITE_FILE
    | _LL_REMOVE_DIR
    | _LL_REMOVE_FILE
    | _LL_MAKE_DIR
    | _LL_MAKE_REG
    | _LL_REFER
    | _LL_TRUNCATE
)
"""Read, write, create regular files and directories, and remove inside the temporary
directory, but not execute or create symlinks, FIFOs, sockets or device files."""

_REQUIRED_RIGHTS = (
    _LL_EXECUTE
    | _LL_WRITE_FILE
    | _LL_READ_FILE
    | _LL_READ_DIR
    | _LL_REMOVE_DIR
    | _LL_REMOVE_FILE
    | _LL_MAKE_DIR
    | _LL_MAKE_REG
    | _LL_MAKE_SYM
)
"""Rights present since ABI 1 that the ruleset must handle; without them it fails."""

_LANDLOCK_UNAVAILABLE_ERRNOS = frozenset({errno.ENOSYS, errno.EOPNOTSUPP, errno.EPERM})

# The dynamic loader is the one shared-library directory entry executed directly; the
# directories themselves only need read access. Debian and Ubuntu install it here on
# the two machines the runtime image supports.
_LOADER_NAMES = ("ld-linux-x86-64.so.2", "ld-linux-aarch64.so.1")
_LOADER_DIRECTORIES = (
    "/lib64",
    "/lib",
    "/usr/lib64",
    "/usr/lib",
    "/usr/local/lib",
    "/lib/x86_64-linux-gnu",
    "/lib/aarch64-linux-gnu",
    "/usr/lib/x86_64-linux-gnu",
    "/usr/lib/aarch64-linux-gnu",
)

LANDLOCK_ACTIVE = "active"
LANDLOCK_UNSUPPORTED = "unsupported"
LANDLOCK_FAILED = "failed"


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class _PathBeneathAttr(ctypes.Structure):
    # The kernel's struct is packed: u64 then s32, 12 bytes. Without `_pack_` the
    # fields are still at offsets 0 and 8, and the kernel reads only those 12 bytes.
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def _load_libc() -> Any:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    libc.prctl.argtypes = [
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    libc.prctl.restype = ctypes.c_int
    return libc


def landlock_abi(libc: Any | None = None) -> int | None:
    """
    The running kernel's Landlock ABI version.

    Returns None only off Linux, or when the probe syscall reports ENOSYS,
    EOPNOTSUPP or EPERM (the kernel lacks Landlock or seccomp blocks it). Any other
    errno or failure raises, so the caller fails closed instead of running unrestricted.
    """
    if sys.platform != "linux":
        return None
    libc = libc or _load_libc()
    version = libc.syscall(
        ctypes.c_long(_SYS_LANDLOCK_CREATE_RULESET),
        ctypes.c_void_p(None),
        ctypes.c_size_t(0),
        ctypes.c_uint32(_CREATE_RULESET_VERSION),
    )
    if version >= 1:
        return int(version)
    error = ctypes.get_errno() if version < 0 else errno.EINVAL
    if version < 0 and error in _LANDLOCK_UNAVAILABLE_ERRNOS:
        return None
    error = error or errno.EINVAL
    raise OSError(error, os.strerror(error))


def _handled_rights(abi: int) -> int:
    """The filesystem rights a ruleset may handle on this ABI version."""
    if abi < 1:
        return 0
    rights = _LL_FS_ABI1
    if abi >= 2:
        rights |= _LL_REFER
    if abi >= 3:
        rights |= _LL_TRUNCATE
    return rights


def _landlock_rules(home: str, uv: str) -> list[tuple[str, int]]:
    """Every path the child and uv may open, and the rights wanted there."""
    rules: list[tuple[str, int]] = []
    seen: set[str] = set()

    def add(path: str, rights: int) -> None:
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            rules.append((real, rights))

    add(home, _TEMP_RIGHTS)
    add(uv, _FILE_RX)
    add(sys.executable, _FILE_RX)
    # Python's standard library and shared library; uv may start sys.executable.
    for name in ("lib", "lib64"):
        directory = os.path.join(sys.base_prefix, name)
        if os.path.isdir(directory):
            add(directory, _DIR_READ)
    if packaging.__file__:
        add(os.path.dirname(packaging.__file__), _DIR_READ)
    # The dynamic loader and the shared libraries uv and Python link. The directories
    # are read-only; the loader can still map any readable ELF file, including one in
    # the temporary directory, inside this same Landlock domain.
    for directory in ("/lib", "/lib64", "/usr/lib", "/usr/lib64", "/usr/local/lib"):
        if os.path.isdir(directory):
            add(directory, _DIR_READ)
    for directory in _LOADER_DIRECTORIES:
        for name in _LOADER_NAMES:
            loader = os.path.join(directory, name)
            if os.path.exists(loader):
                add(loader, _FILE_RX)
    for config in ("/etc/ld.so.cache", "/etc/ld.so.preload"):
        if os.path.exists(config):
            add(config, _LL_READ_FILE)
    if os.path.exists("/dev/null"):
        add("/dev/null", _LL_READ_FILE | _LL_WRITE_FILE)
    return rules


def _call(libc: Any, number: int, *args: Any) -> int:
    result = libc.syscall(ctypes.c_long(number), *args)
    if result < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return int(result)


def _apply_landlock(libc: Any, handled: int, home: str, uv: str) -> None:
    attr = _RulesetAttr(handled)
    ruleset_fd = _call(
        libc,
        _SYS_LANDLOCK_CREATE_RULESET,
        ctypes.byref(attr),
        ctypes.c_size_t(ctypes.sizeof(attr)),
        ctypes.c_uint32(0),
    )
    try:
        for path, wanted in _landlock_rules(home, uv):
            try:
                path_fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            try:
                allowed = wanted & handled
                if not stat.S_ISDIR(os.fstat(path_fd).st_mode):
                    allowed &= _FILE_RIGHTS
                if not allowed:
                    continue
                rule = _PathBeneathAttr(allowed, path_fd)
                _call(
                    libc,
                    _SYS_LANDLOCK_ADD_RULE,
                    ctypes.c_int(ruleset_fd),
                    ctypes.c_int(_RULE_PATH_BENEATH),
                    ctypes.byref(rule),
                    ctypes.c_uint32(0),
                )
            finally:
                os.close(path_fd)
        if (
            libc.prctl(
                ctypes.c_int(_PR_SET_NO_NEW_PRIVS),
                ctypes.c_ulong(1),
                ctypes.c_ulong(0),
                ctypes.c_ulong(0),
                ctypes.c_ulong(0),
            )
            < 0
        ):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        _call(libc, _SYS_LANDLOCK_RESTRICT_SELF, ctypes.c_int(ruleset_fd), ctypes.c_uint32(0))
    finally:
        os.close(ruleset_fd)


def restrict_filesystem(home: str, uv: str, *, libc: Any | None = None) -> str:
    """
    Confines this process and its children to `home`, `uv` and the runtime libraries.

    Returns `LANDLOCK_ACTIVE` once restricted, `LANDLOCK_UNSUPPORTED` when the kernel
    lacks Landlock or blocks its probe syscall (then nothing is restricted and the
    caller keeps today's behavior), or `LANDLOCK_FAILED` on any other probe or setup
    failure (the process is not left running unrestricted; the caller stops).
    """
    if sys.platform != "linux":
        return LANDLOCK_UNSUPPORTED
    try:
        libc = libc or _load_libc()
        abi = landlock_abi(libc)
        if abi is None:
            return LANDLOCK_UNSUPPORTED
        handled = _handled_rights(abi)
        if handled & _REQUIRED_RIGHTS != _REQUIRED_RIGHTS:
            return LANDLOCK_FAILED
        _apply_landlock(libc, handled, home, uv)
    except Exception:  # noqa: BLE001 - any unexpected probe or setup failure fails closed
        return LANDLOCK_FAILED
    return LANDLOCK_ACTIVE


def _send_landlock_status(fd: int, status: str) -> None:
    """Writes the fixed status to the parent's pipe and closes it before uv runs."""
    try:
        os.write(fd, status.encode("ascii"))
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _start_uv(argv: list[str], home: str, seconds: float) -> subprocess.Popen[bytes]:
    def last_resort() -> None:
        # Both survive exec. The hard limit follows the soft one here, for uv only.
        soft = resource.getrlimit(resource.RLIMIT_NPROC)[0]
        resource.setrlimit(resource.RLIMIT_NPROC, (soft, soft))
        # Ends a uv that only waits, if this process and the Controller are both gone.
        signal.alarm(math.ceil(seconds) + 2)

    return subprocess.Popen(
        argv,
        env={
            "HOME": f"{home}/home",
            "UV_CACHE_DIR": f"{home}/cache",
            "UV_PYTHON": sys.executable,
            "UV_PYTHON_DOWNLOADS": "never",
            # Few threads: they count towards the process limit.
            "TOKIO_WORKER_THREADS": "1",
            "RAYON_NUM_THREADS": "1",
            "UV_CONCURRENT_DOWNLOADS": "1",
            "UV_CONCURRENT_BUILDS": "1",
            "UV_CONCURRENT_INSTALLS": "1",
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        # Safe: this process has one thread.
        preexec_fn=last_resort,  # noqa: PLW1509
    )


def _read_uv(process: subprocess.Popen[bytes], limit: int, deadline: float) -> tuple[bytes, bytes]:
    """uv's output, and the start of its errors, which are only looked at here."""
    assert process.stdout is not None and process.stderr is not None
    output, errors = bytearray(), bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ, output)
        selector.register(process.stderr, selectors.EVENT_READ, errors)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ChildError("time_limit")
            ready = selector.select(min(remaining, 0.05))
            if not ready and process.poll() is not None:
                break  # Something uv started still holds a pipe open.
            for key, _ in ready:
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                elif key.data is output or len(errors) < _MAX_STDERR:
                    key.data.extend(chunk)
                if len(output) > limit:
                    raise ChildError("output_limit")
    return bytes(output), bytes(errors)


def run_uv(uv: str, home: str, options: Mapping[str, Any], deadline: float) -> bytes:
    """
    `uv export`'s output.

    uv starts all its threads before it opens the project's files, so a thread that
    couldn't start is never the lock's fault: other processes of the user ID used up the
    process limit. That gets one more try after a new count. A lock that needs too much
    address space fails later, with an allocation error.
    """
    for _ in range(2):
        limit_processes(options["extra_processes"])
        try:
            process = _start_uv([uv, *UV_ARGUMENTS], home, options["seconds"])
        except BlockingIOError:
            continue
        except subprocess.SubprocessError, OSError:
            raise ChildError("unavailable") from None
        try:
            output, errors = _read_uv(process, options["export_bytes"], deadline)
            status = process.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise ChildError("time_limit") from None
        finally:
            process.kill()
            process.wait()
        if status == 0:
            return output
        if status in (-signal.SIGXCPU, -signal.SIGALRM):
            raise ChildError("time_limit")
        if status == -signal.SIGXFSZ or b"File too large" in errors:
            raise ChildError("file_limit")
        if status != -signal.SIGABRT:
            raise ChildError("lock_unreadable" if status > 0 else "failed")
        if b"Resource temporarily unavailable" not in errors:
            raise ChildError("memory_limit" if b"memory allocation" in errors else "failed")
    raise ChildError("could_not_start")


def packages_without_hash(uv_lock: bytes) -> list[dict[str, Any]]:
    """
    The packages of a lock whose files have no hash, which uv refuses to export
    without naming them all. It can name a package the target doesn't need.
    """
    found = []
    for package in tomllib.loads(uv_lock.decode("utf-8-sig")).get("package", []):
        source = package.get("source", {})
        if not {"registry", "url"} & source.keys():
            continue
        files = [*package.get("wheels", []), *([package["sdist"]] if "sdist" in package else [])]
        if any("hash" not in file for file in files):
            found.append(
                {
                    "name": canonicalize_name(package["name"]),
                    "version": package.get("version"),
                    "reason": "no_hash",
                }
            )
    return found


def select(uv: str, machine: str, home: str, options: Mapping[str, Any]) -> dict[str, Any]:
    deadline = time.monotonic() + options["seconds"]
    try:
        try:
            exported = run_uv(uv, home, options, deadline)
        except ChildError as error:
            if error.reason != "lock_unreadable":
                raise
            with open("uv.lock", "rb") as lock:
                refused = packages_without_hash(lock.read())
            if not refused:
                raise
            return {"wheels": [], "refused": refused}
        return choose(tomllib.loads(exported.decode()), machine)
    except (ChildError, ChoiceError) as error:
        return {"error": error.reason}
    except MemoryError:
        return {"error": "memory_limit"}
    except AttributeError, KeyError, RecursionError, TypeError, ValueError:
        return {"error": "lock_unreadable"}


def main(argv: list[str]) -> None:
    uv, machine, home, raw, status_fd = argv
    options = json.loads(raw)
    limit_process(options)
    status = restrict_filesystem(home, uv)
    _send_landlock_status(int(status_fd), status)
    if status == LANDLOCK_FAILED:
        # The kernel supports Landlock but the restriction didn't apply: stop rather
        # than parse a user's lock with the Controller's full file access.
        print(json.dumps({"error": "unavailable"}))
        return
    print(json.dumps(select(uv, machine, home, options)))


if __name__ == "__main__":
    main(sys.argv[1:])
