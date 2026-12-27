"""
Which wheels a run needs on a Platform whose compute nodes have no network (#435
Phase 2), worked out from its `pyproject.toml` and `uv.lock` without the cluster.

[`wheel_selection.WheelSelector`] answers with the exact wheels, or refuses and names
every package Nest can't serve.

**The lock is a user's file, and the Controller holds secrets**, so the Controller
never parses it. A child process (`selection_child.py`) runs `uv export` and chooses
the wheels, and this module checks every value the child returns again.

What the child gets, and what each limit is for:

- An environment of fixed values only, no file descriptors except its three pipes, and
  a private temporary directory that holds just the two files.
- `--offline`: uv would otherwise download a file whose hash the lock leaves out, so a
  lock could make the Controller send requests.
- Limits on time, CPU time, address space, file size, processes and output (see
  [`wheel_selection.SelectionLimits`]). The CPU limit and a timer also end a child
  whose Controller has died.
- A session of its own, killed as a group on every way out.
- On Linux where the kernel supports Landlock, a deny-by-default filesystem
  restriction for the child and uv: only the temporary directory, the uv binary, the
  Python runtime and the system libraries may be opened. A kernel without Landlock
  keeps the limits above; the child reports that and one warning is logged per
  Controller process. If the kernel supports Landlock but the restriction fails, the
  selection fails closed. See `security.md`.

What this does not do:

- Landlock restricts opening files, not every metadata operation (the kernel doesn't
  mediate `stat`, `chmod` or `flock`), and it does not restrict network access. On a
  kernel without Landlock the child has the Controller's user ID, so a bug in uv's
  parser could reach the Controller's secret files; the limits don't prevent that.
- `RLIMIT_NPROC` is not a private quota. Linux counts every process and thread of the
  user ID, other containers' included, so the child measures that count and allows a
  few more. Other processes can use up the margin, and then uv can't start, which is
  reported as [`wheel_selection.COULD_NOT_START`]. **Linux doesn't apply it to root**,
  so it limits nothing in a Controller that runs as root.
- A process that leaves the session would escape the group kill. uv starts none here.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Hashable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import packaging
from packaging.utils import (
    InvalidWheelFilename,
    canonicalize_name,
    is_normalized_name,
    parse_wheel_filename,
)
from packaging.version import InvalidVersion, Version

from ._logging import get_logger

__all__ = [
    "DEFAULT_ALLOWED_HOSTS",
    "Refusal",
    "SelectionError",
    "SelectionLimits",
    "UnsupportedPackagesError",
    "Wheel",
    "WheelSelector",
]

logger = get_logger(__name__)

DEFAULT_ALLOWED_HOSTS = frozenset({"files.pythonhosted.org"})
"""Hosts wheels may come from when the operator lists none."""

RULES = 1
"""
Which version of our own rules chooses the wheels. Raise it with every change after which
the same lock could be refused or accepted differently: here, in `selection_child.py`
(`UV_ARGUMENTS`, the tags, the markers). Stored results of the background check
([`environment_checks.EnvironmentChecks`]) are final, so without a new number an
environment keeps an answer that is no longer right. The Python and glibc targets, the
versions of uv and `packaging` and the allowed hosts are part of
[`wheel_selection.WheelSelector.policy`] by themselves.
"""

MIN_PACKAGING = "26.3"
"""The oldest `packaging` the child works with: 26.0 lacks functions it needs, and 26.1 and
26.2 refuse a wheel whose URL encodes a `+`, as PyTorch's do. The package itself allows
older ones, since the bound would apply to every project that uses the SDK."""

_CHILD = Path(__file__).with_name("selection_child.py")

# How `selection_child` reports its Landlock restriction on a dedicated pipe fd.
_LANDLOCK_ACTIVE = "active"
_LANDLOCK_UNSUPPORTED = "unsupported"
_LANDLOCK_FAILED = "failed"
_LANDLOCK_STATUSES = frozenset({_LANDLOCK_ACTIVE, _LANDLOCK_UNSUPPORTED, _LANDLOCK_FAILED})
_LANDLOCK_STATUS_BYTES = 16
_LANDLOCK_WARNING = (
    "Wheel selection child runs without Landlock filesystem restrictions: "
    "this kernel doesn't support Landlock or the syscall is blocked"
)
_LANDLOCK_ERROR = "Wheel selection child could not apply Landlock filesystem restrictions"
_landlock_reported: set[str] = set()
_landlock_lock = threading.Lock()

BUSY = "busy"
COULD_NOT_START = "could_not_start"

_MESSAGES = {
    BUSY: "Nest is reading other projects' lockfiles right now. Try again shortly.",
    COULD_NOT_START: "Nest couldn't start reading uv.lock. Try again shortly.",
    "cancelled": "The call was cancelled before its packages were chosen.",
    "unavailable": "This Controller can't read lockfiles. Ask your operator.",
    "pyproject_too_large": "pyproject.toml is larger than Nest accepts.",
    "lock_too_large": "uv.lock is larger than Nest accepts.",
    "time_limit": "uv.lock takes too long to read. Trying again won't help.",
    "memory_limit": "uv.lock needs too much memory to read. Trying again won't help.",
    "file_limit": "Reading uv.lock writes too much data. Trying again won't help.",
    "output_limit": "uv.lock lists more packages than Nest accepts.",
    "lock_unreadable": "Nest couldn't read uv.lock. Run `uv lock` and try again.",
    "requires_python": "The project's requires-python excludes this Platform's Python.",
    "failed": "Nest couldn't choose packages from uv.lock. Ask your operator.",
    "unsupported": "Nest can't install these packages on this Platform",
}
"""What a user is told for each reason. Fixed text: uv's own errors quote the lock and
can hold credentials, so they are never shown or logged."""

RETRYABLE = frozenset({BUSY, COULD_NOT_START})
"""Reasons that say nothing about the lock, so the same call can succeed later."""

_REFUSALS = {
    "git": "comes from Git",
    "local": "is a local package",
    "no_wheel": "has no usable wheel",
    "no_hash": "has no SHA-256 hash in uv.lock",
    "marker": "depends on the operating system's release",
    "ambiguous": "is listed more than once",
    "credentials": "has credentials in its URL",
    "host": "comes from a host this Platform doesn't allow",
    "url": "has a URL Nest doesn't accept",
}
"""Why one package can't be served, as it follows the package's name."""

_CHILD_REASONS = frozenset(_MESSAGES) - {BUSY, "cancelled", "unsupported"}
_CHILD_REFUSALS = frozenset({"git", "local", "no_wheel", "no_hash", "marker", "ambiguous"})
_HOST = re.compile(r"(?=.{1,253}\Z)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")
# The URL characters wheels use. No quote, space, backslash or shell character.
_URL_PATH = re.compile(r"(/[A-Za-z0-9._~+%!-]+)+")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MAX_URL = 2048
_MAX_MESSAGE = 3000


@dataclass(frozen=True)
class SelectionLimits:
    """
    Limits of one selection.

    Attributes:
        lock_bytes, pyproject_bytes (`int`): Largest files accepted, checked before
            anything starts.
        seconds (`float`): Time for uv and the choice together.
        memory_bytes (`int`): `RLIMIT_AS`: address space, not resident memory, which
            Linux can't limit per process. It applies to each of the two processes. An
            8 MiB lock needs more than 256 MiB.
        file_bytes (`int`): `RLIMIT_FSIZE`: the largest file either process may write.
        output_bytes (`int`): Most bytes of the answer read before the group is killed.
        export_bytes (`int`): The same for uv's own output, read by the child.
        extra_processes (`int`): Processes and threads the user ID may gain while uv
            runs, uv's three or four included. A busy host's own changes within that
            second must fit too, or uv can't start.
        slots (`int`): Selections one Controller runs at once, one per user.
        wait_seconds (`float`): How long a call waits for a slot.
    """

    lock_bytes: int = 8 * 1024 * 1024
    pyproject_bytes: int = 1024 * 1024
    seconds: float = 10.0
    memory_bytes: int = 1024 * 1024 * 1024
    file_bytes: int = 1024 * 1024
    output_bytes: int = 4 * 1024 * 1024
    export_bytes: int = 16 * 1024 * 1024
    extra_processes: int = 64
    slots: int = 2
    wait_seconds: float = 10.0


@dataclass(frozen=True)
class Wheel:
    """One wheel to install. `size` is `None` when the lock doesn't give it."""

    name: str
    version: str
    filename: str
    url: str
    sha256: str
    size: int | None

    @property
    def host(self) -> str:
        return urlsplit(self.url).hostname or ""


@dataclass(frozen=True)
class Refusal:
    """A package Nest can't serve. `host` is set only when the host is the reason."""

    name: str
    version: str | None
    reason: str
    host: str | None = None

    def __str__(self) -> str:
        package = f"{self.name} {self.version}" if self.version else self.name
        host = f" ({self.host})" if self.host else ""
        return f"{package} {_REFUSALS[self.reason]}{host}"


class SelectionError(Exception):
    """
    No wheels were chosen.

    Attributes:
        reason (`str`): A fixed code, a key of the messages above.
        retryable (`bool`): Whether the same call can succeed later.
    """

    def __init__(self, reason: str, message: str | None = None):
        super().__init__(message or _MESSAGES[reason])
        self.reason = reason

    @property
    def retryable(self) -> bool:
        return self.reason in RETRYABLE


class UnsupportedPackagesError(SelectionError):
    """The lock needs packages Nest can't serve; `refusals` has every one of them."""

    def __init__(self, refusals: Iterable[Refusal]):
        self.refusals = tuple(refusals)
        super().__init__("unsupported", _refusal_message(self.refusals))


def _refusal_message(refusals: tuple[Refusal, ...]) -> str:
    """Every package while they fit in an error message, then how many are left."""
    text = _MESSAGES["unsupported"] + ": "
    for index, refusal in enumerate(refusals):
        part = ("; " if index else "") + str(refusal)
        if len(text) + len(part) > _MAX_MESSAGE:
            return f"{text}; and {len(refusals) - index} more."
        text += part
    return text + "."


class _Slots:
    """At most `total` selections at once, and one per user."""

    def __init__(self, total: int):
        self._total = total
        self._users: set[Hashable] = set()
        self._changed = threading.Condition()

    @contextlib.contextmanager
    def take(self, user: Hashable, wait: float, wanted: Callable[[], bool]):
        deadline = time.monotonic() + wait
        with self._changed:
            while len(self._users) >= self._total or user in self._users:
                if not wanted():
                    raise SelectionError("cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SelectionError(BUSY)
                # Short, because nothing wakes this thread when a client leaves.
                self._changed.wait(min(remaining, 0.1))
            self._users.add(user)
        try:
            yield
        finally:
            with self._changed:
                self._users.discard(user)
                self._changed.notify_all()


def _require_packaging() -> None:
    if Version(packaging.__version__) < Version(MIN_PACKAGING):
        logger.error(
            "Wheel selection needs packaging>=%s, and this Controller has %s",
            MIN_PACKAGING,
            packaging.__version__,
        )
        raise SelectionError("unavailable")


class WheelSelector:
    """
    Chooses the wheels of a project for a Platform's runtime image.

    One instance serves the whole Controller: its slots bound the selections that run
    at once. It decides nothing about environments that are already built.

    Args:
        allowed_hosts (`Iterable[str]`): Exact host names wheels may come from.
        uv (`str`, *optional*): The uv executable, an absolute path. Unset looks for
            `uv` on the Controller's `PATH`.
        limits ([`wheel_selection.SelectionLimits`], *optional*): The limits.
    """

    def __init__(
        self,
        allowed_hosts: Iterable[str] = DEFAULT_ALLOWED_HOSTS,
        *,
        uv: str | None = None,
        limits: SelectionLimits | None = None,
    ):
        self.allowed_hosts = frozenset(allowed_hosts)
        for host in self.allowed_hosts:
            if not _HOST.fullmatch(host):
                raise ValueError(f"Not a lowercase host name: {host[:80]!r}")
        self.limits = limits or SelectionLimits()
        self._uv = uv or shutil.which("uv")
        self._slots = _Slots(self.limits.slots)

    def policy(self) -> str:
        """
        A SHA-256 over what an answer depends on besides the files and the architecture.
        Runs `uv --version`.

        Raises:
            [`wheel_selection.SelectionError`]: `unavailable`, if uv doesn't answer or
                `packaging` is too old.
        """
        _require_packaging()
        # Not at the top: the child's module needs a newer `packaging` than Nest does, and
        # a Controller with an older one must still start.
        from .selection_child import TARGET_GLIBC, TARGET_PYTHON

        try:
            if self._uv is None:
                raise FileNotFoundError
            answer = subprocess.run(
                [self._uv, "--version"],
                env={},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=True,
            ).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("uv did not tell its version error=%s", type(exc).__name__)
            raise SelectionError("unavailable") from None
        version = re.match(rb"uv (\d+\.\d+\.\d+\S*)", answer)
        if version is None:
            logger.error("uv gave no version")
            raise SelectionError("unavailable")
        parts = {
            "rules": RULES,
            "python": TARGET_PYTHON,
            "glibc": TARGET_GLIBC,
            "uv": version[1].decode("ascii", "replace"),
            "packaging": packaging.__version__,
            "hosts": sorted(self.allowed_hosts),
        }
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    def select(
        self,
        pyproject_toml: bytes,
        uv_lock: bytes,
        machine: str,
        *,
        user: Hashable,
        wanted: Callable[[], bool] = lambda: True,
    ) -> tuple[Wheel, ...]:
        """
        The wheels of the project's locked dependencies, without the development group
        and `nest` itself, which the worker supplies.

        Blocks its own thread only, for `wait_seconds` plus `seconds` and two more
        seconds at most.

        Args:
            pyproject_toml, uv_lock (`bytes`): The submitted files.
            machine (`str`): The compute nodes' `uname -m`: `x86_64` or `aarch64`.
            user (`Hashable`): Who asks. A user has one selection at a time.
            wanted (`Callable`): Whether the caller still waits. Once it says no, the
                child is killed and the slot is freed.

        Raises:
            [`wheel_selection.UnsupportedPackagesError`]: Naming every package that
                can't be served.
            [`wheel_selection.SelectionError`]: For any other reason.
        """
        if len(uv_lock) > self.limits.lock_bytes:
            raise SelectionError("lock_too_large")
        if len(pyproject_toml) > self.limits.pyproject_bytes:
            raise SelectionError("pyproject_too_large")
        if self._uv is None:
            logger.error("Wheel selection needs uv, which is not on the Controller's PATH")
            raise SelectionError("unavailable")
        _require_packaging()
        with self._slots.take(user, self.limits.wait_seconds, wanted):
            answer = self._run(pyproject_toml, uv_lock, machine, wanted)
        return self._checked(answer)

    def _run(
        self, pyproject_toml: bytes, uv_lock: bytes, machine: str, wanted: Callable[[], bool]
    ) -> bytes:
        assert self._uv is not None
        # Private (0700). uv follows symbolic links, so both files are new regular files
        # written here from the submitted bytes.
        with tempfile.TemporaryDirectory(prefix="nest-select-", ignore_cleanup_errors=True) as tmp:
            project = Path(tmp, "project")
            for directory in (project, Path(tmp, "home"), Path(tmp, "cache")):
                directory.mkdir(mode=0o700)
            (project / "pyproject.toml").write_bytes(pyproject_toml)
            (project / "uv.lock").write_bytes(uv_lock)
            options = {k: v for k, v in asdict(self.limits).items() if k in _CHILD_LIMITS}
            argv = [sys.executable, "-I", str(_CHILD), self._uv, machine, tmp, json.dumps(options)]
            return _run_group(argv, project, self.limits, wanted, landlock_status=True)

    def _checked(self, answer: bytes) -> tuple[Wheel, ...]:
        """The child's answer, with every value checked as if the user had sent it."""
        try:
            document = json.loads(answer)
            if document.keys() == {"error"}:
                error = document["error"]
                raise SelectionError(error if error in _CHILD_REASONS else "failed")
            # An empty object or string would read as "no wheels".
            if document.keys() != {"wheels", "refused"} or not all(
                isinstance(entries, list) for entries in document.values()
            ):
                raise ValueError("Neither an error nor two lists")
            refused = [_refusal(entry) for entry in document["refused"]]
            wheels: list[Wheel] = []
            for entry in document["wheels"]:
                found = self._wheel(entry)
                if isinstance(found, Wheel):
                    wheels.append(found)
                else:
                    refused.append(found)
            if len({w.name for w in wheels}) != len(wheels):
                raise ValueError("A package was chosen twice")
        except (AttributeError, KeyError, RecursionError, TypeError, ValueError) as exc:
            # The type only: the text can quote the lock.
            logger.error("Wheel selection gave an invalid answer error=%s", type(exc).__name__)
            raise SelectionError("failed") from None
        if refused:
            raise UnsupportedPackagesError(sorted(refused, key=lambda r: (r.name, r.version or "")))
        return tuple(wheels)

    def _wheel(self, entry: dict[str, Any]) -> Wheel | Refusal:
        if entry.keys() != _WHEEL_KEYS:
            raise ValueError("Not a wheel's fields")
        name = _name(entry["name"])
        filename, url, sha256, size = (entry[k] for k in ("filename", "url", "sha256", "size"))
        try:
            package, version, _, _ = parse_wheel_filename(filename)
        except InvalidWheelFilename:
            raise ValueError("Not a wheel's file name") from None
        if package != name or entry["version"] is not None and Version(entry["version"]) != version:
            raise ValueError("The wheel is another package's")
        if not _SHA256.fullmatch(sha256):
            raise ValueError("Not a SHA-256")
        if size is not None and (type(size) is not int or size < 0):
            raise ValueError("Not a size")
        problem, host = self._url_problem(url, filename)
        if problem is not None:
            return Refusal(name, str(version), problem, host)
        return Wheel(name, str(version), filename, url, sha256, size)

    def _url_problem(self, url: str, filename: str) -> tuple[str | None, str | None]:
        """
        Why Nest won't fetch `url`, and the host when that is the reason.

        Only `https`, port 443 and an exact allowed host pass, so a lock can't name an
        internal address. Whether the host's DNS answer points inside is left to the
        certificate check of the download.
        """
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return "url", None
        if "@" in parts.netloc:
            return "credentials", None
        host = parts.hostname or ""
        if (
            len(url) > _MAX_URL
            or not url.startswith("https://")
            or port not in (None, 443)
            or parts.netloc not in (host, f"{host}:443")
            or url != f"https://{parts.netloc}{parts.path}"
            or not _URL_PATH.fullmatch(parts.path)
            or any(unquote(s) in (".", "..") for s in parts.path.split("/"))
            or unquote(parts.path.rsplit("/", 1)[-1]) != filename
        ):
            return "url", None
        if host not in self.allowed_hosts:
            return "host", host if _HOST.fullmatch(host) else None
        return None, None


_CHILD_LIMITS = frozenset(
    {"seconds", "memory_bytes", "file_bytes", "export_bytes", "extra_processes"}
)


def _read_landlock_status(fd: int) -> str | None:
    """
    Reads at most 16 bytes from the child's status pipe.

    Returns None when no bytes arrived, a known status word, or `failed` for anything
    unexpected.
    """
    try:
        raw = os.read(fd, _LANDLOCK_STATUS_BYTES)
    except BlockingIOError:
        return None
    except OSError:
        return _LANDLOCK_FAILED
    if not raw:
        return None
    try:
        status = raw.decode("ascii")
    except UnicodeError:
        return _LANDLOCK_FAILED
    return status if status in _LANDLOCK_STATUSES else _LANDLOCK_FAILED


def _report_landlock(status: str) -> None:
    """Logs once per process when the child couldn't apply its filesystem restriction."""
    if status not in {_LANDLOCK_UNSUPPORTED, _LANDLOCK_FAILED}:
        return
    with _landlock_lock:
        if status in _landlock_reported:
            return
        _landlock_reported.add(status)
    if status == _LANDLOCK_UNSUPPORTED:
        logger.warning(_LANDLOCK_WARNING)
    else:
        logger.error(_LANDLOCK_ERROR)


# What `selection_child` sends for each entry.
_WHEEL_KEYS = frozenset({"name", "version", "filename", "url", "sha256", "size"})
_REFUSAL_KEYS = frozenset({"name", "version", "reason"})


def _name(value: str) -> str:
    if not is_normalized_name(value) or len(value) > 200:
        raise ValueError("Not a normalized package name")
    return canonicalize_name(value)


def _refusal(entry: dict[str, Any]) -> Refusal:
    if entry.keys() != _REFUSAL_KEYS:
        raise ValueError("Not a refusal's fields")
    if entry["reason"] not in _CHILD_REFUSALS:
        raise ValueError("Unknown refusal")
    version = entry["version"]
    if version is not None:
        if not isinstance(version, str):
            raise ValueError("Not a version")
        try:
            version = str(Version(version))
        except InvalidVersion:
            version = None
    return Refusal(_name(entry["name"]), version, entry["reason"])


def _run_group(
    argv: list[str],
    cwd: Path,
    limits: SelectionLimits,
    wanted: Callable[[], bool],
    *,
    landlock_status: bool = False,
) -> bytes:
    """
    The standard output of `argv`, run in a session of its own. Every way out kills
    the whole process group first.

    With `landlock_status`, a pipe fd is appended to `argv`; the child writes its fixed
    Landlock status there and closes it before touching the lock or starting uv. The
    parent closes its copy of the write end, reads a bounded non-blocking status after
    killing the group, and refuses the answer unless the status is active or
    unsupported.
    """
    read_fd = write_fd = None
    if landlock_status:
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        argv = [*argv, str(write_fd)]
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env={},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            pass_fds=() if write_fd is None else (write_fd,),
        )
    except OSError as exc:
        if read_fd is not None:
            os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)
        logger.warning("Wheel selection could not start error=%s", type(exc).__name__)
        raise SelectionError(COULD_NOT_START) from None
    except BaseException:
        if read_fd is not None:
            os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)
        raise
    if write_fd is not None:
        os.close(write_fd)
    lock_status = None
    status: int | None = None
    try:
        # The child stops itself at `seconds`; the rest covers a child that can't.
        output = _read_output(process, limits, wanted, time.monotonic() + limits.seconds + 2)
    finally:
        try:
            status = _kill_group(process)
        finally:
            if read_fd is not None:
                try:
                    lock_status = _read_landlock_status(read_fd)
                finally:
                    os.close(read_fd)
                if lock_status is not None:
                    _report_landlock(lock_status)
                elif status == 0:
                    _report_landlock(_LANDLOCK_FAILED)
    if status == -signal.SIGXCPU:
        raise SelectionError("time_limit")
    if status != 0:
        logger.error("Wheel selection child failed status=%s", status)
        raise SelectionError("failed")
    if landlock_status and lock_status not in {_LANDLOCK_ACTIVE, _LANDLOCK_UNSUPPORTED}:
        raise SelectionError("unavailable")
    return output


def _read_output(
    process: subprocess.Popen[bytes],
    limits: SelectionLimits,
    wanted: Callable[[], bool],
    deadline: float,
) -> bytes:
    """Reads until the child closes its output, a limit is reached or nobody waits."""
    assert process.stdout is not None
    output = bytearray()
    with process.stdout, selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            if not wanted():
                raise SelectionError("cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SelectionError("time_limit")
            if not selector.select(min(remaining, 0.1)):
                if _has_exited(process):
                    break  # Something it started still holds the pipe open.
                continue
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                break
            output += chunk
            if len(output) > limits.output_bytes:
                raise SelectionError("output_limit")
    while not _has_exited(process):
        if not wanted():
            raise SelectionError("cancelled")
        if time.monotonic() >= deadline:
            raise SelectionError("time_limit")
        time.sleep(0.005)
    return bytes(output)


def _has_exited(process: subprocess.Popen[bytes]) -> bool:
    """Leaves the child unreaped, so its group ID isn't reused before the group is killed."""
    options = os.WEXITED | os.WNOHANG | os.WNOWAIT
    return os.waitid(os.P_PID, process.pid, options) is not None


def _kill_group(process: subprocess.Popen[bytes]) -> int:
    """Kills the group and returns how its leader ended (negative for a signal)."""
    # The leader is not reaped yet, so the group is still this one.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    status = process.wait()
    # When the Controller is a container's process 1, its killed grandchildren become
    # its own children and would stay as zombies.
    with contextlib.suppress(ChildProcessError):
        while True:
            os.waitpid(-process.pid, 0)
    return status
