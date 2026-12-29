"""The manifest of a file set (file transfer, part 2).

A file set is described by pages of JSON in a fixed form. Every page holds up to
`PAGE_FILES` records and `PAGE_BYTES`; a record is never split. The sender makes
the pages with `pages()` and the Controller reads them back with `check_page()`
and `check_manifest()`, which refuse anything that is not of the exact form.
"""

from __future__ import annotations

import errno
import hashlib
import itertools
import json
import os
import re
import stat
import time
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

VERSION = 1
PART_BYTES = 64 * 1024 * 1024
MAX_PARTS = 10_000
MAX_PART_BYTES = 5 * 1024**3
MAX_FILE_BYTES = MAX_PARTS * MAX_PART_BYTES
PAGE_FILES = 1_000
PAGE_BYTES = 1024 * 1024
SET_FILES = 100_000
SET_PAGES = 1_000
SET_MANIFEST_BYTES = 128 * 1024 * 1024
PATH_BYTES = 1_024
NAME_BYTES = 255
MiB = 1024 * 1024

_CHUNK = MiB
SETTLE_NS = 2 * 1_000_000_000
"""How old the change time of a file is when it is looked at the first time."""
SETTLE_MOST_NS = 3 * 1_000_000_000
"""The most one file is waited for: `SETTLE_NS` and one second of margin."""
_NOT_BYTES = "A page of the manifest is bytes and nothing else."
_PAGE_KEYS = frozenset({"files", "page", "version"})
_RECORD_KEYS = frozenset({"path", "sha256", "size"})
_PART_KEYS = frozenset({"part_size", "parts"})
# A control character (U+0000 to U+001F, U+007F to U+009F) and 64 lowercase hex letters.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")
_HEX = re.compile("[0-9a-f]{64}")


class ManifestRefused(ValueError):
    """The sender cannot make a manifest: a file, a path or a page is refused."""


class InvalidManifest(ValueError):
    """The Controller refuses a page: malformed, not of the exact form, over a limit.

    `rule` names the rule broken over the pages of a whole manifest
    ([`check_manifest`]) when it is one of them, and is `None` for the rules of
    one page. The text may name a path; the rule never does.
    """

    def __init__(self, text: str, rule: str | None = None):
        super().__init__(text)
        self.rule = rule


@dataclass(frozen=True)
class Entry:
    """One file: its path, its size, the SHA-256 of all its bytes and of its parts."""

    path: str
    size: int
    sha256: str
    part_size: int | None = None
    parts: tuple[str, ...] = ()


def _ceil(size: int, part: int) -> int:
    """The number of parts of `part` bytes that hold `size` bytes."""
    return -(-size // part)


def cut(size: int) -> tuple[int, int]:
    """The number of parts and the size of every part but the last for a file of `size`.

    A file of at most `PART_BYTES` is one part. A larger file is cut into parts of
    `PART_BYTES`; above `MAX_PARTS * PART_BYTES` the part grows to the least whole
    number of MiB that keeps at most `MAX_PARTS` parts. `ValueError` for a negative
    size or one over `MAX_FILE_BYTES`.
    """
    if size < 0:
        raise ValueError("The size of a file cannot be negative.")
    if size > MAX_FILE_BYTES:
        raise ValueError(f"No file over {MAX_FILE_BYTES} bytes is sent.")
    if size <= PART_BYTES:
        return 1, size
    if size > MAX_PARTS * PART_BYTES:
        part = _ceil(_ceil(size, MiB), MAX_PARTS) * MiB
        return _ceil(size, part), part
    return _ceil(size, PART_BYTES), PART_BYTES


def has_control(text: str) -> bool:
    """Whether `text` holds a control character: U+0000 to U+001F or U+007F to U+009F.

    A path in a manifest refuses them ([`check_path`]), and so does the label of a
    file set, so that neither is cut short nor changes a terminal that prints it.
    """
    return _CONTROL.search(text) is not None


def shown(path: str) -> str:
    """`path` as text that can be told in an error. A control character, as a
    line break, and a character that is no text, as the surrogate of a name
    that is not UTF-8, are written as an escape; every other character stays
    as it is."""
    told = []
    for char in path:
        number = ord(char)
        if has_control(char) or 0xD800 <= number <= 0xDFFF:
            # As Python writes them: `\x01` under 256, `\u00e9` above.
            told.append(f"\\x{number:02x}" if number < 0x100 else f"\\u{number:04x}")
        else:
            told.append(char)
    return "".join(told)


def check_path(path: str) -> str:
    """A path a manifest may hold: relative, `/` between names, no control character.

    Raises `ValueError` naming the path. Allowed: a name that starts with a dot, any
    letter, two names that differ by case only. Refused: empty, a leading `/`, a
    backslash, an empty name or `.` or `..`, a control character (U+0000 to U+001F and
    U+007F to U+009F), text that is not UTF-8, a path over `PATH_BYTES` bytes in
    UTF-8 or a name over `NAME_BYTES` bytes.
    """
    if not isinstance(path, str) or not path:
        raise ValueError("A path in a manifest is empty.")
    told = shown(path)
    try:
        encoded = path.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"The path {told} is not UTF-8 text.") from None
    if len(encoded) > PATH_BYTES:
        raise ValueError(f"The path {told} is over {PATH_BYTES} bytes.")
    if "\\" in path or path.startswith("/"):
        raise ValueError(f"The path {told} does not lead from the root of the file set.")
    if has_control(path):
        raise ValueError(f"The path {told} has a control character in it.")
    for name in encoded.split(b"/"):
        if name in (b"", b".", b".."):
            raise ValueError(f"The path {told} has an empty name, `.` or `..` in it.")
        if len(name) > NAME_BYTES:
            raise ValueError(f"A name of the path {told} is over {NAME_BYTES} bytes.")
    return path


class _Order:
    """The order of the paths of one file set, held across its pages."""

    def __init__(self) -> None:
        self.last: str | None = None
        self.last_bytes = b""

    def add(self, path: str) -> None:
        """Take one more path; `ValueError` when it does not come after the last one.

        A path comes after another in the order of UTF-8 bytes and is never the
        same as the last one. The path itself was checked before, by `check_path`.
        """
        encoded = path.encode("utf-8")
        if self.last is not None:
            if path == self.last:
                raise ValueError(f"The path {path} is in the manifest twice.")
            if encoded < self.last_bytes:
                raise ValueError(f"The path {path} comes before the path {self.last}.")
        self.last, self.last_bytes = path, encoded


def _after_normalization(paths: Iterable[str]) -> None:
    """The rules between paths that hold for their text after Unicode normalization.

    Two paths may not be the same text after normalization, and a path may not be
    both a file and a folder, under either spelling. Every path is taken in its
    NFC form as UTF-8 bytes, with the byte 0x00 in place of `/`, which no path
    holds, and these keys are sorted: the order of UTF-8 bytes is the order of
    the code points, so it is the order of the paths. Two keys that are the same
    are neighbours, and a file stands directly before anything inside a folder
    of the same name, so two neighbours are enough. The keys are bytes and not
    `str`, as a path with one character outside the Basic Multilingual Plane
    would make Python hold four bytes for every character of a `str`. No set of
    folders is kept.
    """
    keys = sorted(
        unicodedata.normalize("NFC", path).encode().replace(b"/", b"\0") for path in paths
    )
    for first, second in itertools.pairwise(keys):
        if first == second:
            name = first.replace(b"\0", b"/").decode()
            raise ValueError(
                f"The path {name} is in the manifest twice after Unicode normalization."
            )
        if second.startswith(first + b"\0"):
            name = first.replace(b"\0", b"/").decode()
            raise ValueError(
                f"The path {name} is a file and also a folder after Unicode normalization."
            )


def _text(value: object) -> str:
    """`value` as the page form: JSON, no space outside strings, keys in the order of names."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _record(entry: Entry) -> dict:
    record = {"path": entry.path, "sha256": entry.sha256, "size": entry.size}
    if entry.part_size is not None:
        record["part_size"] = entry.part_size
        record["parts"] = list(entry.parts)
    return record


def page(entries: Sequence[Entry], number: int) -> bytes:
    """The bytes of page `number` of the manifest: the form every page must have exactly."""
    return _text(
        {"files": [_record(entry) for entry in entries], "page": number, "version": VERSION}
    ).encode("utf-8")


def pages(entries: Iterable[Entry]) -> Iterator[bytes]:
    """The pages of a file set, in the order of the entries.

    The entries come in the order of their paths as UTF-8 bytes. A page ends at
    `PAGE_FILES` entries or `PAGE_BYTES`; a record is never split. All pages are
    made before the first is given out, as the rules between paths hold over the
    whole file set: nothing is given out for a file set that is refused. Raises
    `ManifestRefused`, naming the path, for a path the rules refuse and when the
    file set is over its limits.
    """
    order = _Order()
    held: list[Entry] = []
    batches: list[list[Entry]] = [[]]
    used = len(page([], 999))
    for count, entry in enumerate(entries, 1):
        if count > SET_FILES:
            raise ManifestRefused(f"The file set has more than {SET_FILES} files.")
        try:
            check_path(entry.path)
            order.add(entry.path)
        except ValueError as refused:
            raise ManifestRefused(str(refused)) from None
        held.append(entry)
        need = len(_text(_record(entry)).encode("utf-8")) + 1
        batch = batches[-1]
        if len(batch) == PAGE_FILES or (batch and used + need > PAGE_BYTES):
            batch, used = [], len(page([], 999))
            batches.append(batch)
        batch.append(entry)
        used += need
    try:
        _after_normalization(entry.path for entry in held)
    except ValueError as refused:
        raise ManifestRefused(str(refused)) from None
    made = [page(batch, number) for number, batch in enumerate(batches)]
    if len(made) > SET_PAGES or sum(map(len, made)) > SET_MANIFEST_BYTES:
        raise ManifestRefused(
            f"The pages of the file set are over {SET_MANIFEST_BYTES} bytes"
            f" or over {SET_PAGES} pages."
        )
    return iter(made)


def _settle(handle: int, relative: str) -> None:
    """Waits until the change time of the open file is `SETTLE_NS` old.

    Some file systems keep the times of a file in whole seconds. A rewrite of
    the same size inside the second of the last change then leaves the size and
    the two times as they were, and `hash_file` would not see that its read
    caught the file in the middle of that rewrite. Two seconds after the
    second of the change time began, every write lands in another second. So a
    file changed less than two seconds ago is waited for before the first look
    at it; an older file is not. Nothing is read from the file during the wait.

    The change time is read and not the modification time: a rewrite that puts
    the old modification time back still moves the change time.

    The wait is at most `SETTLE_MOST_NS`, counted on the clock that never
    steps. A file whose change time is still too new at the end, because it
    was written again or because its time is ahead of the clock of this
    machine, raises `ManifestRefused`, naming `relative`.
    """
    began = _tick()
    while (left := os.fstat(handle).st_ctime_ns + SETTLE_NS - _now()) > 0:
        if left > SETTLE_MOST_NS - (_tick() - began):
            raise ManifestRefused(
                f"The file {relative} changed less than {SETTLE_NS // 1_000_000_000} seconds ago. "
                "Send it again later."
            )
        _sleep(left / 1_000_000_000)


_now = time.time_ns
"""The clock the change time of a file is read against; a test stands in for
it."""
_tick = time.monotonic_ns
"""The clock the bound of a wait is counted on, which never steps back."""
_sleep = time.sleep


BY_HANDLE = os.open in os.supports_dir_fd and os.scandir in os.supports_fd
"""Whether a folder can be used through a handle here: `os.open` takes
`dir_fd` and `os.scandir` takes a handle. Both hold: a folder is listed
through a handle, and a file of a folder is opened through a handle of the
folder's root, folder by folder. One does not, as on Windows: a folder is
listed by its path and the file is opened by its path, and nobody else should
be able to change the folder during a send."""

_DIR_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_ROOT_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
"""The flags of the one opening of the root of a send: the folder as the
caller gave it, with the links on its way followed. It is opened once, and
what is under it is reached through the handle of it, where each folder is
opened without following a link ([`_DIR_FLAGS`])."""


def _leads_out(part: str, folder: int) -> bool:
    """Whether `part`, in the open folder `folder`, is a link. Asked through the
    handle of the folder when that part cannot be opened as a folder: the
    system refuses a link there as one that is not a folder."""
    try:
        os.readlink(part, dir_fd=folder)
    except OSError:
        return False
    return True


def _no_folder(relative: str, error: OSError, link: bool) -> ManifestRefused:
    """What ends the opening when a folder of the path cannot be opened through
    the handle of the folder above it. The path in the folder is named; where a
    link points is neither read nor named. `link` says that the folder is one."""
    # The root itself is named as the folder given.
    told = shown(relative) if relative else "given"
    if link or error.errno == errno.ELOOP:
        return ManifestRefused(f"The folder {told} is a symbolic link, which is not sent.")
    if error.errno == errno.ENOTDIR:
        return ManifestRefused(f"The path {told} is not a folder.")
    reason = error.strerror or type(error).__name__
    return ManifestRefused(
        f"The folder {told} could not be read: {reason[0].lower() + reason[1:]}."
    )


class Root:
    """The folder a send walks and sends its files from, with the one handle of
    it that the send keeps from before its walk to after its end. Every folder is
    listed, and every file is hashed and sent, through this handle: a folder
    above the root that is moved, or changed into a link, during the send
    changes nothing of what is sent. Where no handle can be used
    ([`BY_HANDLE`] is false) there is none, and the files are opened by their
    paths.

    Where a handle can be used, the folder is opened once, as the caller gave
    it: the links on its way are followed, and what the path leads to at that
    moment is the folder of the root. The opening raises `OSError` when the
    folder cannot be opened; [`file_transfer.open_root`] makes the errors of
    the SDK of it.

    Attributes:
        path (`Path`): The folder as the caller gave it, where a handle can be
            used; as it was resolved once before the walk, where none can.
        given (`str`): The text of the folder as the caller gave it. An error
            names this, not the resolved path.
        handle (`int | None`): The handle; `None` where none can be used, and
            after `close`.
    """

    def __init__(self, path: Path, given: str) -> None:
        self.path = path
        self.given = given
        self.handle = os.open(path, _ROOT_FLAGS) if BY_HANDLE else None

    def __fspath__(self) -> str:
        return os.fspath(self.path)

    @property
    def closed(self) -> bool:
        """Whether the handle is closed, or was never opened."""
        return self.handle is None

    def close(self) -> None:
        """Closes the handle. A send closes it at its end, also when an error
        ends the send and on Ctrl+C. Closing a closed handle changes nothing."""
        if self.handle is not None:
            os.close(self.handle)
            self.handle = None


def _opening(root) -> int:
    """A handle to open what is under `root` from, which the caller closes: a
    double of the handle a send keeps, when it keeps one that can be used; else
    the folder given by its path, opened by it. A [`Root`] is used through its
    handle only: one that is closed raises `OSError` (`EBADF`) and nothing is
    opened by its path."""
    if isinstance(root, Root):
        # A root is used through its handle and never through its path: one
        # that is closed has no handle to give, and nothing under it is opened.
        if root.handle is None:
            raise OSError(errno.EBADF, "the handle of the root is closed")
        return os.dup(root.handle)
    return os.open(os.fspath(root), _DIR_FLAGS)


def open_under(root, relative: str) -> int:
    """The handle of the file at `relative` under the folder `root`, open to
    read only, without waiting and without following a link. The hashing and
    the upload open a file of a folder through this one helper.

    Each folder of `relative` is opened through the handle of the folder above
    it, and the file through the handle of its folder. A link, or a file, put
    in the place of a folder after the walk leads nowhere: the error names that
    folder by its path under `root`, and no file of the place it points to is
    read. The caller closes the handle.

    Args:
        root: The folder the path is under, as `file_transfer.walk` resolved
            it, or the [`Root`] a send keeps: its handle is used then, and no
            folder above it is opened by its path.
        relative: The path of the file under it, with `/` between its names.

    Returns:
        `int`: The handle of the file.
    Raises:
        `ManifestRefused`: A folder of the path is a link, is not a folder or
            cannot be opened.
        `OSError`: The file itself cannot be opened; `ELOOP` says it is a link.
            Where `os.open` takes no `dir_fd`, the file is opened by its path
            under `root`, and a link is refused by its path before that.
    """
    parts = relative.split("/")
    if not BY_HANDLE:
        return _open_by_path(os.fspath(root), parts)
    try:
        folder = _opening(root)
    except OSError as error:
        raise _no_folder("", error, False) from None
    try:
        for depth, part in enumerate(parts[:-1], start=1):
            try:
                below = os.open(part, _DIR_FLAGS, dir_fd=folder)
            except OSError as error:
                to_open = "/".join(parts[:depth])
                raise _no_folder(to_open, error, _leads_out(part, folder)) from None
            os.close(folder)
            folder = below
        return os.open(parts[-1], _FILE_FLAGS, dir_fd=folder)
    finally:
        os.close(folder)


def open_folder(root, relative: str) -> int | str:
    """The handle of the folder at `relative` under the folder `root`, open to
    read only and without following a link. The walk of a folder lists each
    folder through the handle this answers, so a link put in the place of a
    folder is refused and never followed. Each folder of `relative` is opened
    through the handle of the folder above it. The caller closes the handle.
    Where no handle can be used ([`BY_HANDLE`] is false), no folder is opened:
    a link in the place of a folder of the path is refused by its path, and
    the path of the folder is the answer, to be listed by its path.

    Args:
        root: The folder the path is under, as `file_transfer.walk` resolved
            it, or the [`Root`] a send keeps: its handle is used then, and no
            folder above it is opened by its path.
        relative: The path of the folder under it, with `/` between its names;
            empty for `root` itself.

    Returns:
        `int | str`: The handle of the folder, or its path where no handle can
        be used.
    Raises:
        `ManifestRefused`: A folder of the path is a link, is not a folder or
            cannot be opened. `OSError` when `root` itself cannot be opened,
            or is a [`Root`] that is closed.
    """
    parts = relative.split("/") if relative else []
    where = os.path.join(os.fspath(root), *parts)
    if not BY_HANDLE:
        # By path: no folder is opened and no handle is given. A link in the
        # place of a folder of the path is refused by its path, as the system
        # refuses a link opened as a folder without following it.
        for depth in range(1, len(parts) + 1):
            if os.path.islink(os.path.join(os.fspath(root), *parts[:depth])):
                told = "/".join(parts[:depth])
                raise _no_folder(told, OSError(errno.ELOOP, "symbolic link loop"), True)
        try:
            mode = os.stat(where).st_mode
        except OSError as error:
            if relative:
                raise _no_folder(relative, error, False) from None
            raise
        if not stat.S_ISDIR(mode):
            error = OSError(errno.ENOTDIR, "Not a directory")
            if relative:
                raise _no_folder(relative, error, False) from None
            raise error
        return where
    if not parts:
        return _opening(root)
    folder = _opening(root)
    try:
        for depth, part in enumerate(parts, start=1):
            try:
                below = os.open(part, _DIR_FLAGS, dir_fd=folder)
            except OSError as error:
                to_open = "/".join(parts[:depth])
                raise _no_folder(to_open, error, _leads_out(part, folder)) from None
            os.close(folder)
            folder = below
    except BaseException:
        os.close(folder)
        raise
    return folder


def _open_by_path(where: str, parts: list[str]) -> int:
    """`open_under` where `os.open` takes no `dir_fd`: the file is opened by its
    path, as before. Each link put in the place of a folder of the path, and
    one put in the place of the file, is refused by its path before the file is
    opened."""
    checked = where
    for depth, part in enumerate(parts, start=1):
        checked = os.path.join(checked, part)
        if os.path.islink(checked):
            told = shown("/".join(parts[:depth]))
            what = "The path" if depth == len(parts) else "The folder"
            raise ManifestRefused(f"{what} {told} is a symbolic link, which is not sent.")
    return os.open(checked, _FILE_FLAGS)


def hash_file(root: Path | Root, relative: str) -> Entry:
    """The entry of one regular file, read once, without following a link.

    The whole file and every part are hashed in that one pass. Raises
    `ManifestRefused`, naming `relative`, for a path the manifest allows no, a
    symbolic link, a file that is not a regular file, a file over the largest
    size and a file that changes while it is read. The file is known to be
    regular before any wait: a FIFO put in the place of a regular file is
    refused at once. A file changed less than two seconds ago is waited for
    before it is read. One that is still too new after that wait is refused.

    The entry describes the file as it was after the wait: a file written again
    during the wait is hashed as it is after it. A file put under the same path
    during the read is not seen here. The caller sends the bytes of the same
    open file, or looks at the path again before it sends.

    The file is opened through `open_under`, by a handle of `root`: a folder of
    `relative` that is a link, or is not a folder, is refused by its path
    under `root`, and no file of the place it points to is hashed.
    """
    try:
        check_path(relative)
    except ValueError as refused:
        raise ManifestRefused(str(refused)) from None
    told = shown(relative)

    def link() -> ManifestRefused:
        return ManifestRefused(f"The path {told} is a symbolic link, which is not sent.")

    try:
        handle = open_under(root, relative)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise link() from None
        raise
    try:
        # The file is known to be regular before any wait: a FIFO put in the
        # place of a regular file is refused at once.
        before = os.fstat(handle)
        if not stat.S_ISREG(before.st_mode):
            raise ManifestRefused(f"The path {told} is not a regular file.")
        _settle(handle, told)
        # The file may have been written again during the wait: what it is
        # now is read again after the wait, and its bytes are read to that size.
        before = os.fstat(handle)
        source = os.fdopen(handle, "rb")
    except BaseException:
        os.close(handle)
        raise
    with source:
        try:
            count, part_size = cut(before.st_size)
        except ValueError as refused:
            raise ManifestRefused(f"The path {told}: {refused}") from None
        whole, part = hashlib.sha256(), hashlib.sha256()
        parts: list[str] = []
        in_part = total = 0
        for chunk in iter(lambda: source.read(_CHUNK), b""):
            if total + len(chunk) > before.st_size:
                # No byte past the size read first is hashed, and the reading stops here.
                raise ManifestRefused(f"The file {told} changed while it was read.")
            whole.update(chunk)
            while chunk:
                take = min(len(chunk), part_size - in_part)
                part.update(chunk[:take])
                chunk, in_part, total = chunk[take:], in_part + take, total + take
                if in_part == part_size:
                    parts.append(part.hexdigest())
                    part, in_part = hashlib.sha256(), 0
        if in_part or not parts:
            parts.append(part.hexdigest())
        after = os.fstat(source.fileno())
    # The change time moves with a rewrite that put the old modification time back.
    if (
        (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        != (
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        or total != before.st_size
        or len(parts) != count
    ):
        raise ManifestRefused(f"The file {told} changed while it was read.")
    if count == 1:
        return Entry(relative, total, whole.hexdigest())
    return Entry(relative, total, whole.hexdigest(), part_size, tuple(parts))


def page_hash(data: bytes) -> str:
    """The SHA-256 of the bytes of one page, as 64 lowercase hex letters."""
    return hashlib.sha256(data).hexdigest()


def manifest_hash(page_hashes: Iterable[str]) -> str:
    """The SHA-256 of a manifest: over the raw 32 bytes of each page hash, in order.

    Raises `ValueError` for a page hash that is not 64 lowercase hex letters.
    """
    whole = hashlib.sha256()
    for text in page_hashes:
        whole.update(_digest(text))
    return whole.hexdigest()


def _digest(text: object) -> bytes:
    """The 32 bytes of a SHA-256 written as 64 lowercase hex letters."""
    if not isinstance(text, str) or not _HEX.fullmatch(text):
        raise ValueError("A SHA-256 in the manifest is not 64 lowercase hex letters.")
    return bytes.fromhex(text)


def _not_whole(text: str) -> None:
    """`parse_float` and `parse_constant` of the reader: no such number is accepted."""
    raise InvalidManifest("A page of the manifest has a number that is not a plain whole number.")


def _object(pairs: Sequence[tuple[str, object]]) -> dict:
    """`object_pairs_hook` of the reader: a key that is given twice is refused."""
    answer: dict = {}
    for key, value in pairs:
        if key in answer:
            raise InvalidManifest(f"A page of the manifest gives the key {key} twice.")
        answer[key] = value
    return answer


def _entry(record: object) -> Entry:
    """One record of a page as an `Entry`, or `InvalidManifest`."""
    if not isinstance(record, dict):
        raise InvalidManifest("A record of a page is not an object.")
    keys = set(record)
    with_parts = len(keys) == 5
    if keys != _RECORD_KEYS | (_PART_KEYS if with_parts else frozenset()):
        raise InvalidManifest("A record of a page has a key that is missing or not allowed.")
    path, whole, size = record["path"], record["sha256"], record["size"]
    if not isinstance(path, str):
        raise InvalidManifest("The path of a record is not text.")
    check_path(path)
    _digest(whole)
    if type(size) is not int or size < 0:
        raise InvalidManifest(f"The size of the file {path} is not a number of bytes.")
    count, part_size = cut(size)
    if with_parts and count == 1:
        raise InvalidManifest(f"The file {path} is one part and has a list of parts.")
    if not with_parts:
        if count != 1:
            raise InvalidManifest(f"The file {path} is over one part and has no list of parts.")
        return Entry(path, size, whole)
    parts = record["parts"]
    if record["part_size"] != part_size:
        raise InvalidManifest(f"The part size of the file {path} is not what its size gives.")
    if not isinstance(parts, list) or len(parts) != count:
        raise InvalidManifest(f"The file {path} does not have the number of parts its size gives.")
    for part in parts:
        _digest(part)
    return Entry(path, size, whole, part_size, tuple(parts))


def _read_page(data: bytes) -> tuple[list[Entry], int]:
    """The entries and the number of one page, or `InvalidManifest`.

    A page is refused unless its bytes are exactly what `page()` writes for what
    was read: so a space outside strings, a key out of order, a letter written as an
    escape and a number that is not plain are refused. A key given twice, an
    unknown or missing key and another `version` are refused by name.
    """
    if type(data) is not bytes:
        raise InvalidManifest(_NOT_BYTES)
    if len(data) > PAGE_BYTES:
        raise InvalidManifest(f"A page of the manifest is over {PAGE_BYTES} bytes.")
    try:
        doc = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_object,
            parse_float=_not_whole,
            parse_constant=_not_whole,
        )
        if not isinstance(doc, dict) or set(doc) != _PAGE_KEYS:
            raise InvalidManifest(
                "A page of the manifest has a key that is missing or not allowed."
            )
        if type(doc["version"]) is not int or doc["version"] != VERSION:
            raise InvalidManifest("A page of the manifest is not of version 1.")
        if type(doc["page"]) is not int or not 0 <= doc["page"] < SET_PAGES:
            raise InvalidManifest("A page of the manifest has a number outside 0 to 999.")
        if not isinstance(doc["files"], list) or len(doc["files"]) > PAGE_FILES:
            raise InvalidManifest(f"A page of the manifest has more than {PAGE_FILES} records.")
        entries = [_entry(record) for record in doc["files"]]
        order = _Order()
        for entry in entries:
            order.add(entry.path)
        _after_normalization(entry.path for entry in entries)
        if page(entries, doc["page"]) != data:
            raise InvalidManifest("A page of the manifest is not in the exact form.")
    except InvalidManifest:
        raise
    except RecursionError:
        raise InvalidManifest(
            "A page of the manifest is nested more deeply than its reader reads."
        ) from None
    except ValueError as refused:
        raise InvalidManifest(str(refused)) from None
    return entries, doc["page"]


def check_page(data: bytes) -> list[Entry]:
    """The entries of one page of the manifest, or `InvalidManifest`."""
    return _read_page(data)[0]


def read_page(data: bytes) -> tuple[list[Entry], int]:
    """The entries and the number of one page of the manifest, checked as
    `check_page` checks them; the number is the one the sender wrote in it."""
    return _read_page(data)


def check_manifest(pages: Iterable[bytes]) -> list[Entry]:
    """The entries of a whole file set, or `InvalidManifest`.

    The pages come in their order. What one page cannot see is checked here: the
    order of paths over all pages, a path twice, two paths the same after Unicode
    normalization, a path that is a file and a folder, the number of files, the
    number of pages and the bytes of all pages together. A manifest has at least
    one page, and a page with no record is allowed only as the only page: the
    sender writes exactly one form of a manifest for a file set.
    """
    order = _Order()
    entries: list[Entry] = []
    total = seen = emptied = 0
    for seen, data in enumerate(pages, 1):
        if seen > SET_PAGES:
            raise InvalidManifest(f"The manifest has more than {SET_PAGES} pages.", "pages")
        if type(data) is not bytes:
            raise InvalidManifest(_NOT_BYTES, "form")
        if total + len(data) > SET_MANIFEST_BYTES:
            raise InvalidManifest(
                f"The pages of the manifest are over {SET_MANIFEST_BYTES} bytes together.",
                "bytes",
            )
        found, number = _read_page(data)
        if number != seen - 1:
            raise InvalidManifest(
                f"Page {number} of the manifest comes where page {seen - 1} is due.",
                "page_number",
            )
        try:
            for entry in found:
                order.add(entry.path)
        except ValueError as refused:
            raise InvalidManifest(str(refused), "path_order") from None
        emptied += not found
        entries.extend(found)
        total += len(data)
        if len(entries) > SET_FILES:
            raise InvalidManifest(f"The file set has more than {SET_FILES} files.", "files")
    if not seen:
        raise InvalidManifest("A manifest of a file set has no page.", "no_page")
    if emptied and seen > 1:
        raise InvalidManifest(
            "A page of the manifest with no record is allowed only as the only page.",
            "empty_page",
        )
    try:
        _after_normalization(entry.path for entry in entries)
    except ValueError as refused:
        raise InvalidManifest(str(refused), "normalization") from None
    return entries


PLACE_DIGITS = 6
"""The width of the place of a file in its key, `000123`: fixed, so that the
order of the keys is the order of the places."""


def object_key(set_id: str, entry: int) -> str:
    """The key of the file at place `entry` of the file set `set_id`. The place
    starts at 0 and is written with `PLACE_DIGITS` digits, so that the keys of
    the files of a set come in the order of their places.

    `ValueError`: As `_key` raises.
    """
    return _key(set_id, "files", entry, SET_FILES, width=PLACE_DIGITS)


def page_key(set_id: str, number: int, sha256: str) -> str:
    """The key of page `number` of the file set `set_id`, with the SHA-256 of
    its bytes: a page written whose row was never accepted does not stand in
    the way of a page with other bytes and the same number.

    `ValueError` for a hash that is not 64 lowercase hex letters, and as
    `_key` raises.
    """
    if not isinstance(sha256, str) or not _HEX.fullmatch(sha256):
        raise ValueError("The hash of a page is 64 lowercase hex letters.")
    return _key(set_id, "pages", number, SET_PAGES) + "-" + sha256


def _key(set_id: str, kind: str, number: int, limit: int, *, width: int = 0) -> str:
    """A key of the file store. `width`, when it is not 0, is the number of digits
    the place or the number of a page is written with.

    `ValueError` for another ID, for a place that is not a whole number from 0,
    and for a place past the largest one the format allows (`limit`).
    """
    # Read here and not at the top of the module: `nest.archive` loads the modules of
    # the Controller's database, which the SDK does not need to read a manifest.
    from nest import archive

    archive.check_key(set_id)
    if "/" in set_id:
        raise ValueError("The ID of a file set is one segment of a key.")
    if type(number) is not int or number < 0:
        raise ValueError("The place of a file or a page is a whole number from 0.")
    if number >= limit:
        raise ValueError(f"The place {number} is past the last one, {limit - 1}.")
    place = f"{number:0{width}d}" if width else str(number)
    key = f"sets/{set_id}/{kind}/{place}"
    archive.check_key(key)
    return key
