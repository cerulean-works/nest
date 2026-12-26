"""
The wheel store of a Platform whose compute nodes have no network (#435 Phase 2): files
named by their SHA-256 in a directory of the login node's filesystem, outside the work
directory. Nothing uses it yet: a later change connects it to runs.

[`wheel_store.WheelStore`] runs one short step at a time over the Platform's SSH
connection:

- `prepare` creates the store and says which wheels it has.
- `fetch` continues one download for some seconds, with the login node's own `curl`.
- `verify` checks a complete file and gives it its final name.
- `write_list` writes the run's list, whose SHA-256 the build job gets as an argument.

`scripts/environment-smoke.sbatch` then installs from the store and checks every hash
again.

**The login node runs only host programs**, never the runtime image or a file of the
work directory, which any job can change. The script, `wheel_store.sh`, travels over
standard input with values checked here, into a shell with an empty environment. It gets
URLs, hashes and sizes, and in `write_list` checked file names, never other text of the
user's lock.

**What the store does not protect against.** Every Project's jobs may run as the same HPC
user, whose batch scripts can change the store at any time. The checks find accidents and
earlier changes, not a change made between a check and the use. Only separate HPC users
prevent that.

The compute nodes that build environments must see the store and be able to write to it.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import shlex
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ._logging import get_logger
from .backends.transport import SlurmTransport
from .errors import InfrastructureError
from .wheel_selection import Wheel

__all__ = [
    "BUILD_STORE_FULL_EXIT",
    "BUILD_STORE_UNUSABLE_EXIT",
    "BUILD_WHEELS_CHANGED_EXIT",
    "DownloadRecord",
    "FetchResult",
    "StoreState",
    "WheelStore",
    "WheelStoreError",
    "check_store_path",
    "download_record",
]

logger = get_logger(__name__)

MAX_WHEEL_BYTES = 5 * 1000**3
"""Largest wheel fetched unless the operator allows more."""

SLICE_SECONDS = 25
"""How long one `fetch` downloads. SSH commands have 60 seconds by default."""

VERIFY_SECONDS = 600.0
"""Time for `verify`, which reads the whole file."""

BUILD_WHEELS_CHANGED_EXIT = (6, 0)
"""The `ExitCode` of a build whose list or wheel is missing or damaged in the store."""

BUILD_STORE_UNUSABLE_EXIT = (7, 0)
"""The `ExitCode` of a build that can't use the store: it isn't there on the compute
node, isn't safe, or the job can't write to it."""

BUILD_STORE_FULL_EXIT = (8, 0)
"""The `ExitCode` of a build without space for its own copies of the wheels."""

_SCRIPT = Path(__file__).with_name("wheel_store.sh")
_TOOLS = "/usr/bin:/bin"
_MAX_OUTPUT = 256 * 1024
_MAX_WHEELS = 20_000
_SHA256 = re.compile(r"[0-9a-f]{64}")
_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+!-]{0,250}\.whl")
_FIELD = re.compile(r"([a-z]+)=([A-Za-z0-9_-]+)")
_NUMBER = re.compile(r"[0-9]{1,18}")
_STORE_PATH = re.compile(r"(/[A-Za-z0-9_+-][A-Za-z0-9._+-]*)+")

_STATUS = {
    "ok": 0,
    "busy": 10,
    "unsafe": 11,
    "tool_failed": 12,
    "missing": 13,
    "damaged": 14,
    "too_large": 15,
    "http_status": 16,
    "tls": 17,
    "store_full": 18,
    "changed": 19,
}
"""Every reason of `wheel_store.sh` and its exit status. Both must agree."""

_RULES = {
    "symlink": "it is a symbolic link",
    "type": "it has the wrong file type",
    "owner": "it belongs to another account",
    "mode": "its mode is not 0700",
    "realpath": "a parent directory is a symbolic link; set the path `realpath` prints",
    "workdir": "it is, contains or lies inside the work directory, which every function "
    "can change; choose a directory beside it",
}
"""What the operator reads in the log about a store that is refused."""


class WheelStoreError(InfrastructureError):
    """
    A step that did not succeed.

    Attributes:
        reason (`str`): `busy` (another step holds the store's lock), `unsafe`,
            `tool_failed`, `missing`, `damaged`, `too_large`, `http_status`, `tls`,
            `store_full`, `changed`, or `no_answer` when the login node's output
            doesn't hold exactly one valid answer.
        fields (`dict[str, str]`): The answer's fixed fields, such as `code` or `rule`.
    """

    def __init__(self, reason: str, fields: dict[str, str] | None = None):
        self.reason = reason
        self.fields = fields or {}
        details = " ".join(f"{k}={v}" for k, v in self.fields.items())
        super().__init__(f"Wheel store step failed: {reason} {details}".rstrip())


@dataclass(frozen=True)
class StoreState:
    """
    The store as `prepare` found it.

    Attributes:
        used, free (`int`): Bytes in the store, partial files included, and bytes
            `df` calls available. A quota may not show in `free`.
        present (`tuple[bool, ...]`): For each wheel asked about, whether a file with
            its name and size is there. Its hash is not checked.
    """

    used: int
    free: int
    present: tuple[bool, ...]


@dataclass(frozen=True)
class FetchResult:
    """
    One slice of a download.

    Attributes:
        state (`str`): `partial` (fetch again), `complete` (now `verify`) or `present`
            (nothing to do).
        size (`int`): Bytes on disk.
        gained (`int`): Bytes this slice added. `0` is a slice without progress.
    """

    state: str
    size: int
    gained: int


@dataclass(frozen=True)
class DownloadRecord:
    """What the audit log keeps about a download: never a URL."""

    files: int
    bytes: int
    hosts: tuple[str, ...]


def download_record(downloaded: Iterable[tuple[Wheel, int]]) -> DownloadRecord:
    """The record of the wheels a run downloaded, each with its size on disk."""
    found = list(downloaded)
    hosts = {urlsplit(wheel.url).hostname or "" for wheel, _ in found}
    return DownloadRecord(len(found), sum(size for _, size in found), tuple(sorted(hosts)))


def check_store_path(path: str) -> str:
    """
    Returns `path` when it can be a store: absolute and normalized, below the root, of
    characters no shell interprets.

    Raises:
        `ValueError`: Otherwise.
    """
    if len(path) > 1024 or not _STORE_PATH.fullmatch(path) or path.count("/") < 2:
        raise ValueError(
            "A wheel store is an absolute path of at least two directories, without '.' or "
            "'..', using letters, digits and . _ + -"
        )
    return path


class WheelStore:
    """
    One Platform's wheel store.

    Args:
        transport ([`backends.transport.SlurmTransport`]): Runs commands on the login
            node.
        path (`str`): The store's directory. Its parent must exist.
        work_dir (`str`): The Platform's work directory. Every function's container
            mounts it, so a store that is, contains or lies inside it is refused.
        max_wheel_bytes (`int`): Largest wheel accepted, whatever the lock says.
        tools (`str`): Where the login node's programs are. Only tests change it: it is
            no setting, and the script ignores the login node's own `PATH`.
    """

    def __init__(
        self,
        transport: SlurmTransport,
        path: str,
        work_dir: str,
        *,
        max_wheel_bytes: int = MAX_WHEEL_BYTES,
        tools: str = _TOOLS,
    ):
        self.path = check_store_path(path)
        if not work_dir.startswith("/"):
            raise ValueError("The work directory is not an absolute path")
        self._work_dir = work_dir
        self._transport = transport
        self._max_wheel_bytes = max_wheel_bytes
        self._tools = tools

    def prepare(self, wheels: Sequence[Wheel]) -> StoreState:
        """
        Creates the store when needed, checks it, and says which wheels it has.

        A wheel counts as present by its name and size; its hash is not checked. After a
        build that ended with [`wheel_store.BUILD_WHEELS_CHANGED_EXIT`], call
        [`wheel_store.WheelStore.verify`] for each listed wheel first: it removes a
        damaged one. Otherwise every later build would fail the same way.
        """
        if len(wheels) > _MAX_WHEELS:
            raise ValueError("Too many wheels")
        wanted = "\n".join(f"{_sha256(w.sha256)} {_size(w.size)}" for w in wheels)
        fields = self._step("prepare", {"WANTED": wanted})
        have = fields.get("have", "").replace("-", "")
        if len(have) != len(wheels) or have.strip("01"):
            raise WheelStoreError("no_answer")
        return StoreState(
            _number(fields, "used"), _number(fields, "free"), tuple(c == "1" for c in have)
        )

    def fetch(self, wheel: Wheel, *, seconds: int = SLICE_SECONDS) -> FetchResult:
        """
        Downloads part of one wheel. `wheel.url` must have passed
        [`wheel_selection.WheelSelector`], which allows only HTTPS, port 443 and listed
        hosts.
        """
        if wheel.size is not None and wheel.size > self._max_wheel_bytes:
            raise WheelStoreError("too_large")
        if not wheel.url.startswith("https://") or not wheel.url.isascii():
            raise ValueError("Not an HTTPS URL")
        if any(c.isspace() or not c.isprintable() for c in wheel.url):
            raise ValueError("Not a plain URL")
        fields = self._step(
            "fetch", {**self._wheel(wheel), "URL": wheel.url, "SECONDS_LIMIT": str(int(seconds))}
        )
        state = fields.get("state")
        if state not in ("partial", "complete", "present"):
            raise WheelStoreError("no_answer")
        return FetchResult(state, _number(fields, "size"), _number(fields, "gained"))

    def verify(self, wheel: Wheel) -> int:
        """
        Checks a complete download's size and hash, gives it its final name and returns
        its size. Without a download it checks the stored wheel instead, and removes a
        damaged one.
        """
        fields = self._step("verify", self._wheel(wheel), timeout=VERIFY_SECONDS)
        if fields.get("state") != "stored":
            raise WheelStoreError("no_answer")
        return _number(fields, "size")

    def write_list(self, wheels: Sequence[Wheel]) -> str:
        """Writes the run's list of hashes and file names, and returns its SHA-256."""
        if len(wheels) > _MAX_WHEELS:
            raise ValueError("Too many wheels")
        for wheel in wheels:
            if not _FILENAME.fullmatch(wheel.filename):
                raise ValueError("Not a plain wheel file name")
        if len({wheel.filename for wheel in wheels}) != len(wheels):
            raise ValueError("Two wheels have the same file name")
        lines = sorted(f"{_sha256(w.sha256)}  {w.filename}\n" for w in wheels)
        text = "".join(lines)
        digest = hashlib.sha256(text.encode()).hexdigest()
        self._step("list", {"SHA": digest, "LIST": text})
        return digest

    def _wheel(self, wheel: Wheel) -> dict[str, str]:
        return {
            "SHA": _sha256(wheel.sha256),
            "WANTED_SIZE": _size(wheel.size),
            "MAX_BYTES": str(self._max_wheel_bytes),
        }

    def _step(
        self, op: str, values: dict[str, str], *, timeout: float | None = None
    ) -> dict[str, str]:
        nonce = secrets.token_hex(8)
        fixed = {"OP": op, "STORE": self.path, "WORK_DIR": self._work_dir, "NONCE": nonce}
        values = {**fixed, **values}
        assignments = "".join(f"{key}={shlex.quote(value)}\n" for key, value in values.items())
        script = _SCRIPT.read_text(encoding="utf-8") + assignments + "main\n"
        # An empty environment: nothing a login profile exports reaches the script.
        command = (
            f"exec /usr/bin/env -i PATH={shlex.quote(self._tools)} LC_ALL=C "
            "bash --noprofile --norc -s"
        )
        result = self._transport.run(command, script.encode(), timeout=timeout)
        if result.returncode == 255:
            raise self._transport.error(result)
        answer = _answer(result.stdout, nonce)
        if answer is None or _STATUS[answer[0]] != result.returncode:
            # Its output may be a profile's text, so it is not quoted.
            logger.error(
                "Wheel store gave no valid answer step=%s status=%s", op, result.returncode
            )
            raise WheelStoreError("no_answer")
        reason, fields = answer
        if reason == "unsafe":
            rule = fields.get("rule", "")
            logger.error(
                "Wheel store refused path=%s part=%s: %s",
                self.path,
                fields.get("what"),
                _RULES.get(rule, rule),
            )
        elif reason == "tool_failed":
            logger.error("Wheel store step failed step=%s tool=%s", op, fields.get("tool"))
        if reason != "ok":
            raise WheelStoreError(reason, fields)
        return fields


def _answer(output: bytes, nonce: str) -> tuple[str, dict[str, str]] | None:
    """
    The one line that starts with this step's marker. A login profile's own lines are
    ignored; no such line, two of them or a malformed one is no answer.
    """
    if len(output) > _MAX_OUTPUT:
        return None
    marker = f"nest-wheel-store {nonce} ".encode()
    lines = [line for line in output.split(b"\n") if line.startswith(marker)]
    if len(lines) != 1 or not lines[0].isascii():
        return None
    reason, *parts = lines[0][len(marker) :].decode("ascii").split(" ")
    fields = {}
    for part in parts:
        match = _FIELD.fullmatch(part)
        if match is None or match[1] in fields:
            return None
        fields[match[1]] = match[2]
    return (reason, fields) if reason in _STATUS else None


def _number(fields: dict[str, str], name: str) -> int:
    value = fields.get(name, "")
    if not _NUMBER.fullmatch(value):
        raise WheelStoreError("no_answer")
    return int(value)


def _sha256(value: str) -> str:
    if not _SHA256.fullmatch(value):
        raise ValueError("Not a SHA-256")
    return value


def _size(value: int | None) -> str:
    if value is None:
        return "-"
    if value < 0:
        raise ValueError("Not a size")
    return str(value)
