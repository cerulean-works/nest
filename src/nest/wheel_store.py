"""
The wheel store of a Platform whose compute nodes have no network (#435 Phase 2): files
named by their SHA-256 in a directory of the login node's filesystem, outside the work
directory. Nothing uses it yet: a later change connects it to runs.

[`wheel_store.WheelStore`] runs one short step at a time over the Platform's SSH
connection:

- `prepare` creates the store and says which wheels it has, and how full it is.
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

**A store belongs to one Platform of one deployment.** Only that deployment's database
knows which files are in use. `prepare` writes the Platform's ID into the store, and every
step refuses a store with another one. A copy of a database has the same ID and isn't
noticed.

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
from uuid import UUID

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
    "build_end",
    "check_store_path",
    "download_record",
    "new_check",
    "wheel_list",
]

logger = get_logger(__name__)

MAX_WHEEL_BYTES = 5 * 1000**3
"""Largest wheel fetched unless the operator allows more."""

MAX_STORE_BYTES = 50 * 1000**3
"""Most a store takes unless the operator allows more. [`package_download`] keeps it."""

SLICE_SECONDS = 25
"""How long one `fetch` downloads, or less when the transport's timeout is short."""

SLICE_MARGIN = 15
"""Seconds of the transport's timeout that `fetch` leaves for connecting, starting the
script and its checks, so that curl has always ended before SSH is given up."""

VERIFY_SECONDS = 600.0
"""Time for `verify`, which reads the whole file."""

PREPARE_SECONDS = 600.0
"""Time for `prepare`, which looks at every file of the store. Half of it is for measuring
the store; when that isn't enough, the answer says that the size isn't known."""

BUILD_WHEELS_CHANGED_EXIT = (6, 0)
"""The `ExitCode` of a build whose list or wheel is missing or damaged in the store."""

BUILD_STORE_UNUSABLE_EXIT = (7, 0)
"""The `ExitCode` of a build that can't use the store: it isn't there on the compute
node, isn't safe, or the job can't write to it."""

BUILD_STORE_FULL_EXIT = (8, 0)
"""The `ExitCode` of a build without space for its own copies of the wheels."""

BUILD_NODE_FAILED_EXIT = (9, 0)
"""The `ExitCode` of a build on a node that can't run builds: the script's own steps
failed there, or the container doesn't start."""

_SCRIPT = Path(__file__).with_name("wheel_store.sh")
_TOOLS = "/usr/bin:/bin"
_MAX_OUTPUT = 256 * 1024
_MAX_WHEELS = 20_000
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CHECK = re.compile(r"[0-9a-f]{32}")
_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+!-]{0,250}\.whl")
_FIELD = re.compile(r"([a-z]+)=([A-Za-z0-9_-]+)")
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
    "wrong_size": 20,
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
    "platform": "`.nest-store` in it names another Platform or deployment, or several; "
    "every Platform of every deployment needs a store of its own. If two were started on "
    "this one, make sure which of them uses it, then remove the other name",
}
"""What the operator reads in the log about a store that is refused."""

_SUCCESS = {
    "prepare": {"used", "free", "have", "parts"},
    "fetch": {"state", "size", "gained"},
    "verify": {"state", "size"},
    "list": set(),
}
"""The fields of each step's `ok`. A `partial` fetch also has `curl`."""

_REFUSAL = {
    "busy": set(),
    "unsafe": {"rule", "what"},
    "tool_failed": {"tool"},
    "missing": {"what"},
    "damaged": {"rule"},
    "too_large": set(),
    "http_status": {"code"},
    "tls": {"curl"},
    "store_full": set(),
    "changed": set(),
    "wrong_size": set(),
}
"""The fields of every other reason."""

_NUMBER = r"[0-9]{1,18}"
_VALUES = {
    "used": rf"-|{_NUMBER}",
    "free": _NUMBER,
    "size": _NUMBER,
    "gained": _NUMBER,
    "have": r"-|[01]+",
    "parts": r"-|[0-9]{1,5}_[0-9]{1,18}(-[0-9]{1,5}_[0-9]{1,18})*",
    "curl": r"[0-9]{1,3}",
    "code": r"[0-9]{3}",
    "what": r"[a-z]+",
    "tool": r"[a-z0-9]+",
}
"""What each field may hold. `state` and `rule` depend on the step and the reason."""


class WheelStoreError(InfrastructureError):
    """
    A step that did not succeed.

    Attributes:
        reason (`str`): `busy` (another step holds the store's lock), `unsafe`,
            `tool_failed`, `missing`, `damaged`, `too_large`, `http_status`, `tls`,
            `store_full`, `changed`, `wrong_size` (the stored wheel is right and stays,
            but the lock gives another size, so a new download can't help), or
            `no_answer` when the login node's output doesn't hold exactly one valid
            answer.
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
        used (`int | None`): Bytes in the store, with partial files, builds and what a
            killed step left. A file that moved meanwhile isn't missed; one that was
            deleted meanwhile may count. `None` when every wheel is there, or when there
            was no time to be sure.
        free (`int`): Bytes `df` calls available. A quota may not show in it.
        present (`tuple[bool, ...]`): For each wheel asked about, whether a file with
            its name and size is there. Its hash is not checked.
        partial (`tuple[int, ...]`): For each wheel, the bytes that `fetch` would continue.
    """

    used: int | None
    free: int
    present: tuple[bool, ...]
    partial: tuple[int, ...]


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


# Not when the store or the container can't be used: that may be so on one node only.
_SHARED_EXITS = (
    (1, 0),
    BUILD_WHEELS_CHANGED_EXIT,
    BUILD_STORE_FULL_EXIT,
)


def build_end(state: str | None, exit_code: tuple[int, int] | None) -> tuple[str, bool]:
    """
    What the end of a failed build from the store means for others.

    Args:
        state (`str | None`): The build job's final state in Slurm.
        exit_code (`tuple[int, int] | None`): Its exit status and signal, if known.

    Returns:
        `tuple[str, bool]`: `shared_failure` when the packages or the store's content
            are the reason, so that every run waiting for this build fails, else
            `own_failure` (see [`shared_preparation.Member.built`]); and whether the
            listed wheels must be marked "check before use". They are marked too when
            nobody knows the exit status.
    """
    if not state or state.split()[0] != "FAILED":
        return "own_failure", False
    if exit_code is None:
        return "own_failure", True
    shared = exit_code in _SHARED_EXITS
    return "shared_failure" if shared else "own_failure", exit_code == BUILD_WHEELS_CHANGED_EXIT


def new_check() -> str:
    """An ID for one check of a marked wheel. Make it after the mark was read, and use it
    only to ask for that check again: a check that began earlier can't know it."""
    return secrets.token_hex(16)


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
        platform_id (`UUID`): The catalog Platform, which the store then belongs to.
        max_wheel_bytes (`int`): Largest wheel accepted, whatever the lock says.
        max_store_bytes (`int`): Most the store may take. No step enforces it: see
            [`package_download.PackageDownloader`].
        tools (`str`): Where the login node's programs are. Only tests change it: it is
            no setting, and the script ignores the login node's own `PATH`.
    """

    def __init__(
        self,
        transport: SlurmTransport,
        path: str,
        work_dir: str,
        platform_id: UUID,
        *,
        max_wheel_bytes: int = MAX_WHEEL_BYTES,
        max_store_bytes: int = MAX_STORE_BYTES,
        tools: str = _TOOLS,
    ):
        self.path = check_store_path(path)
        if not work_dir.startswith("/"):
            raise ValueError("The work directory is not an absolute path")
        self._work_dir = work_dir
        self._transport = transport
        self._platform = str(platform_id)
        self.max_wheel_bytes = max_wheel_bytes
        self.max_store_bytes = max_store_bytes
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
        wanted = "\n".join(f"{_sha256(w.sha256)} {_size(w.size)} {_tag(w)}" for w in wheels)
        fields = self._step("prepare", {"WANTED": wanted}, timeout=PREPARE_SECONDS)
        # `-` only stands for an empty request.
        have = fields["have"] if wheels else fields["have"].removeprefix("-")
        if len(have) != len(wheels) or "-" in have:
            raise WheelStoreError("no_answer")
        partial = [0] * len(wheels)
        for part in fields["parts"].split("-") if fields["parts"] != "-" else ():
            index, size = map(int, part.split("_"))
            if index >= len(wheels) or have[index] == "1" or partial[index]:
                raise WheelStoreError("no_answer")
            partial[index] = size
        return StoreState(
            None if fields["used"] == "-" else int(fields["used"]),
            int(fields["free"]),
            tuple(c == "1" for c in have),
            tuple(partial),
        )

    def fetch(self, wheel: Wheel, *, seconds: int | None = None) -> FetchResult:
        """
        Downloads part of one wheel. `wheel.url` must have passed
        [`wheel_selection.WheelSelector`], which allows only HTTPS, port 443 and listed
        hosts.

        When the store has the wheel with another size than the lock's, the answer is
        `complete` without a download: `verify` then finds out which of the two is wrong.

        Args:
            seconds (`int`, *optional*): How long to download, by default
                [`wheel_store.SLICE_SECONDS`].

        Raises:
            `ValueError`: If the download could outlast the transport's timeout. It
                would go on under the store's lock after SSH was given up.
        """
        longest = int(self._transport.timeout - SLICE_MARGIN)
        if longest < 1:
            raise ValueError(
                f"The SSH timeout must be above {SLICE_MARGIN} seconds to download wheels"
            )
        if seconds is None:
            seconds = min(SLICE_SECONDS, longest)
        if not 1 <= seconds <= longest:
            raise ValueError(f"A download step takes 1 to {longest} seconds, not {seconds}")
        if wheel.size is not None and wheel.size > self.max_wheel_bytes:
            raise WheelStoreError("too_large")
        if not wheel.url.startswith("https://") or not wheel.url.isascii():
            raise ValueError("Not an HTTPS URL")
        if any(c.isspace() or not c.isprintable() for c in wheel.url):
            raise ValueError("Not a plain URL")
        fields = self._step(
            "fetch", {**self._wheel(wheel), "URL": wheel.url, "SECONDS_LIMIT": str(int(seconds))}
        )
        return FetchResult(fields["state"], int(fields["size"]), int(fields["gained"]))

    def verify(self, wheel: Wheel, *, check: str | None = None) -> int:
        """
        Checks a complete download's size and hash, gives it its final name and returns
        its size. Without a download it checks the stored wheel instead, and removes one
        with a wrong hash. A stored wheel with the right hash always stays: if the lock
        gives another size, the step fails with `wrong_size`.

        Only this answer shows that a wheel was checked, never its presence: an older
        check on another login node may still give a file its final name.

        Args:
            check (`str`, *optional*): An ID from [`wheel_store.new_check`], for a wheel
                that was marked. If SSH was given up, ask again with the same ID: once
                the check has ended on the login node and found the stored wheel right,
                this answers without hashing it again.
        """
        if check is not None and not _CHECK.fullmatch(check):
            raise ValueError("Not a check's ID")
        fields = self._step(
            "verify", {**self._wheel(wheel), "CHECK": check or "-"}, timeout=VERIFY_SECONDS
        )
        return int(fields["size"])

    def write_list(self, wheels: Sequence[Wheel]) -> str:
        """Writes the run's list of hashes and file names, and returns its SHA-256."""
        digest, text = wheel_list(wheels)
        self._step("list", {"SHA": digest, "LIST": text})
        return digest

    def _wheel(self, wheel: Wheel) -> dict[str, str]:
        return {
            "SHA": _sha256(wheel.sha256),
            "WANTED_SIZE": _size(wheel.size),
            "TAG": _tag(wheel),
            "MAX_BYTES": str(self.max_wheel_bytes),
        }

    def _step(
        self, op: str, values: dict[str, str], *, timeout: float | None = None
    ) -> dict[str, str]:
        nonce = secrets.token_hex(8)
        fixed = {"OP": op, "STORE": self.path, "WORK_DIR": self._work_dir, "NONCE": nonce}
        fixed["PLATFORM"] = self._platform
        # The other half is for hashing the file that the step waited for.
        fixed["WAIT_SECONDS"] = str(int((timeout or self._transport.timeout) / 2))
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
        answer = _answer(result.stdout, nonce, op)
        if answer is None or _STATUS[answer[0]] != result.returncode:
            # Its output may be a profile's text, so it is not quoted.
            logger.error(
                "Wheel store gave no valid answer step=%s status=%s", op, result.returncode
            )
            raise WheelStoreError("no_answer")
        reason, fields = answer
        if reason == "unsafe":
            logger.error(
                "Wheel store refused path=%s part=%s: %s",
                self.path,
                fields["what"],
                _RULES[fields["rule"]],
            )
        elif reason == "tool_failed":
            logger.error("Wheel store step failed step=%s tool=%s", op, fields["tool"])
        if reason != "ok":
            raise WheelStoreError(reason, fields)
        return fields


def _answer(output: bytes, nonce: str, op: str) -> tuple[str, dict[str, str]] | None:
    """
    The one line that starts with this step's marker, with exactly the fields that
    `wheel_store.sh` sends for its step and reason. A login profile's own lines are
    ignored; anything else is no answer.
    """
    if len(output) > _MAX_OUTPUT:
        return None
    marker = f"nest-wheel-store {nonce} ".encode()
    lines = [line for line in output.split(b"\n") if line.startswith(marker)]
    if len(lines) != 1 or not lines[0].isascii():
        return None
    reason, *parts = lines[0][len(marker) :].decode("ascii").split(" ")
    fields: dict[str, str] = {}
    for part in parts:
        match = _FIELD.fullmatch(part)
        if match is None or match[1] in fields:
            return None
        fields[match[1]] = match[2]
    if reason not in _STATUS:
        return None
    expected = _SUCCESS[op] if reason == "ok" else _REFUSAL[reason]
    values = dict(_VALUES)
    if reason == "ok" and op == "fetch":
        values["state"] = "partial|complete|present"
        if fields.get("state") == "partial":
            expected = expected | {"curl"}
    elif reason == "ok":
        values["state"] = "stored"
    elif reason == "unsafe":
        values["rule"] = "|".join(_RULES)
    else:
        values["rule"] = "hash|size"
    if fields.keys() != expected:
        return None
    if not all(re.fullmatch(values[name], value) for name, value in fields.items()):
        return None
    return reason, fields


def wheel_list(wheels: Sequence[Wheel]) -> tuple[str, str]:
    """The SHA-256 and the text of a run's list, as `write_list` stores it."""
    if len(wheels) > _MAX_WHEELS:
        raise ValueError("Too many wheels")
    for wheel in wheels:
        if not _FILENAME.fullmatch(wheel.filename):
            raise ValueError("Not a plain wheel file name")
    if len({wheel.filename for wheel in wheels}) != len(wheels):
        raise ValueError("Two wheels have the same file name")
    text = "".join(sorted(f"{_sha256(w.sha256)}  {w.filename}\n" for w in wheels))
    return hashlib.sha256(text.encode()).hexdigest(), text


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


def _tag(wheel: Wheel) -> str:
    """In the partial file's name: only runs whose locks give the same size and URL
    continue each other's download."""
    return hashlib.sha256(f"{_size(wheel.size)} {wheel.url}".encode()).hexdigest()[:32]
