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
- `survey`, `set_aside`, `settle` and `sweep` are for the cleanup ([`store_cleanup`]).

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
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple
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
    "StoreFile",
    "StoreState",
    "Survey",
    "Swept",
    "WheelStore",
    "WheelStoreError",
    "aside_path",
    "build_end",
    "check_store_path",
    "download_record",
    "new_check",
    "new_token",
    "partial_name",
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

SETTLE_SECONDS = 600.0
"""Time for a step of the cleanup that renames or deletes files. Large ones can take a
while."""

SURVEY_FILES = 500
"""How many files one look at the store returns."""

ASIDE_FILES = 20
"""How many files are set aside at once: few, because a new run may miss them."""

SWEEP_AGE = timedelta(hours=24)
"""How long nothing changed in what a killed step left, before it is deleted."""

MARKER_AGE = timedelta(hours=24)
"""How old the Platform's name in the store's marker must be before the cleanup sets
anything aside or deletes it. On a network filesystem, a login node may see only later that
another deployment has put its name there too."""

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
_FIELD = re.compile(r"([a-z]+)=([A-Za-z0-9_./:,-]+)")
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
    "too_young": 21,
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
    "every Platform of every deployment needs a store of its own. If there are several, "
    "make sure which of them uses this one, then remove the other names",
}
"""What the operator reads in the log about a store that is refused."""

_SUCCESS = {
    "prepare": {"used", "free", "have", "parts"},
    "fetch": {"state", "size", "gained"},
    "verify": {"state", "size"},
    "list": set(),
    "survey": {"files", "more", "other"},
    "take": {"taken"},
    "settle": {"ended"},
    "sweep": {"removed", "bytes", "kept"},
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
    "too_young": set(),
}
"""The fields of every other reason."""

_NUMBER = r"[0-9]{1,18}"
_HASH = "[0-9a-f]{64}"
_PARTIAL = rf"{_HASH}\.[0-9a-f]{{32}}\.[A-Za-z0-9_-]{{1,64}}"
_GC = r"\.gc\.[0-9a-f]{32}\."
_FILE = (
    rf"(?:(?:wheels|lists)/(?:{_GC})?{_HASH}|partial/(?:{_GC})?{_PARTIAL}"
    rf"|builds/(?:{_GC}(?:m\.)?)?[1-9][0-9]{{0,17}})"
    rf":{_NUMBER}:[0-9]{{1,18}}\.[0-9]{{1,12}}:{_NUMBER}:{_NUMBER}:{_NUMBER}:{_NUMBER}"
)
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
    "files": rf"-|{_FILE}(,{_FILE})*",
    "more": "[01]",
    "other": _NUMBER,
    "taken": "-|[01]+",
    "ended": "-|[dbrmgs]+",
    "removed": _NUMBER,
    "bytes": _NUMBER,
    "kept": _NUMBER,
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
class StoreFile:
    """
    A file of the store, as [`wheel_store.WheelStore.survey`] saw it, or the directory of a
    build job.

    Attributes:
        path (`str`): Below the store, such as `wheels/<sha256>`.
        inode (`str`), modified (`str`), size (`int`): Which file it was: one that has
            the name later is another.
        disk (`int`): The bytes that deleting it frees, as the store's limit counts them.
            A small file takes a whole block, and one with holes less than its size. For
            a directory, without the files that have another link.
        links (`int`): More than 1 while a build uses it. Always 1 for a directory.
        age (`timedelta`): Since its last modification, by the clock of the server that
            keeps the store.
    """

    path: str
    inode: str
    modified: str
    size: int
    disk: int
    links: int
    age: timedelta

    @property
    def kind(self) -> str:
        """`wheels`, `lists`, `partial` or `builds`."""
        return self.path.partition("/")[0]

    @property
    def sha256(self) -> str:
        """The hash in its name: of the wheel, also of a partial one, or of the list."""
        found = re.search(_HASH, self.path)
        assert found is not None
        return found[0]

    @property
    def job(self) -> int:
        """The Slurm job that made this directory of `builds`."""
        return int(self.path.rpartition("/")[2].rpartition(".")[2])


@dataclass(frozen=True)
class Survey:
    """One look at the store: `more` files follow, and `other` ones have a name or type
    that Nest never gives. Those are only counted."""

    files: tuple[StoreFile, ...]
    more: bool
    other: int


class Swept(NamedTuple):
    """How many files and claims `sweep` removed, the files' `bytes` on disk, and how many old
    claims it `kept` because something else is in them."""

    removed: int
    bytes: int
    kept: int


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


def new_token() -> str:
    """Names what one [`wheel_store.WheelStore.set_aside`] sets aside."""
    return secrets.token_hex(16)


def partial_name(sha256: str, size: int | None, url: str) -> str:
    """How the names of a wheel's partial files begin. A login node's name follows."""
    return f"{_sha256(sha256)}.{_tag(size, url)}."


def aside_path(path: str, token: str) -> str:
    """Where a file is while it is set aside."""
    directory, name = path.split("/")
    return f"{directory}/.gc.{token}.{name}"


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

    def too_large(self, wheel: Wheel) -> bool:
        """Whether the lock's size alone shows that [`wheel_store.WheelStore.fetch`]
        refuses the wheel."""
        return wheel.size is not None and wheel.size > self.max_wheel_bytes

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
        wanted = "\n".join(
            f"{_sha256(w.sha256)} {_size(w.size)} {_tag(w.size, w.url)}" for w in wheels
        )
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
        if self.too_large(wheel):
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

    # The cleanup's steps. [`store_cleanup.collect`] calls them in the right order.

    def survey(self, what: str, *, after: str = "", limit: int = SURVEY_FILES) -> Survey:
        """
        The files of one kind, by name.

        Args:
            what (`str`): `wheels`, `lists`, `partial`, `builds`, or `aside` for what an earlier
                cleanup set aside and never settled.
            after (`str`): The path of the last file of the look before this one.
        """
        if (
            what not in ("wheels", "lists", "partial", "builds", "aside")
            or not 0 < limit <= SURVEY_FILES
        ):
            raise ValueError("Not a look at the store")
        fields = self._step("survey", {"WHAT": what, "AFTER": after, "LIMIT": str(limit)})
        files = [part.split(":") for part in fields["files"].split(",") if part != "-"]
        found = tuple(
            StoreFile(
                path, inode, modified, int(size), int(disk), int(links), timedelta(seconds=int(age))
            )
            for path, inode, modified, size, disk, links, age in files
        )
        if len(found) > limit or any(
            (what != "aside" and file.kind != what) or ("/.gc." in file.path) != (what == "aside")
            for file in found
        ):
            raise WheelStoreError("no_answer")
        return Survey(found, fields["more"] == "1", int(fields["other"]))

    def set_aside(self, files: Sequence[StoreFile], token: str) -> tuple[bool, ...]:
        """
        Gives files of one kind a private name, each only if it is still the one that was
        seen. Builds and other steps don't find them any more.

        Without an answer, any of them may have been set aside: call
        [`wheel_store.WheelStore.settle`] for all.

        Args:
            token (`str`): From [`wheel_store.new_token`], a new one for each call.

        Raises:
            [`wheel_store.WheelStoreError`]: `too_young` before the store has been this
                Platform's for [`wheel_store.MARKER_AGE`]. Then nothing was set aside.
        """
        [what] = {file.kind for file in files}
        if len(files) > ASIDE_FILES or any("/.gc." in file.path for file in files):
            raise ValueError("These files can't be set aside together")
        lines = [f"{file.path} {file.inode} {file.modified} {file.size}" for file in files]
        fields = self._step(
            "take",
            {"WHAT": what, "TOKEN": token, "TAKE": "\n".join(lines)} | _marker_age(),
            timeout=SETTLE_SECONDS,
        )
        if len(fields["taken"]) != len(files) or "-" in fields["taken"]:
            raise WheelStoreError("no_answer")
        return tuple(letter == "1" for letter in fields["taken"])

    def settle(self, asides: Sequence[tuple[str, bool]]) -> tuple[str, ...]:
        """
        Ends what `set_aside` began. Can be repeated.

        Args:
            asides (`Sequence[tuple[str, bool]]`): Paths from [`wheel_store.aside_path`],
                and whether to delete that file. One with another link goes back even so,
                and all do before [`wheel_store.MARKER_AGE`].

        Returns:
            `tuple[str, ...]`: For each, `deleted`, `back`, `gone` when it isn't there, or
                `aside` when that failed and it still is. When another file has its name by
                now, that one stays, and this one is deleted: `back` for a file, `replaced`
                for a build's directory. But one that `set_aside` moved by mistake stays
                aside then: `moved`.
        """
        if not 0 < len(asides) <= SURVEY_FILES:
            raise ValueError("Too many files, or none")
        lines = [f"{'delete' if delete else 'back'} {path}" for path, delete in asides]
        values = {"SETTLE": "\n".join(lines)} | _marker_age()
        fields = self._step("settle", values, timeout=SETTLE_SECONDS)
        if len(fields["ended"]) != len(asides) or "-" in fields["ended"]:
            raise WheelStoreError("no_answer")
        ends = {
            "d": "deleted",
            "b": "back",
            "r": "replaced",
            "m": "moved",
            "g": "gone",
            "s": "aside",
        }
        return tuple(ends[letter] for letter in fields["ended"])

    def sweep(self, age: timedelta = SWEEP_AGE) -> Swept:
        """
        Deletes what killed steps left and nobody can need, when nothing changed there for
        `age`: files that a check found damaged, receipts, unfinished lists, and the
        directories of claims to the store.

        Raises:
            [`wheel_store.WheelStoreError`]: `too_young`, as for `set_aside`.
        """
        values = {"AGE": str(int(age.total_seconds()))} | _marker_age()
        fields = self._step("sweep", values, timeout=SETTLE_SECONDS)
        return Swept(int(fields["removed"]), int(fields["bytes"]), int(fields["kept"]))

    def _wheel(self, wheel: Wheel) -> dict[str, str]:
        return {
            "SHA": _sha256(wheel.sha256),
            "WANTED_SIZE": _size(wheel.size),
            "TAG": _tag(wheel.size, wheel.url),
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


def _marker_age() -> dict[str, str]:
    return {"MARKER_AGE": str(int(MARKER_AGE.total_seconds()))}


def _tag(size: int | None, url: str) -> str:
    """In the partial file's name: only runs whose locks give the same size and URL
    continue each other's download."""
    return hashlib.sha256(f"{_size(size)} {url}".encode()).hexdigest()[:32]
