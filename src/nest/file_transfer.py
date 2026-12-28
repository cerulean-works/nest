"""The sending of a folder to a file set, on the machine of the user (#527, PR 4b-2b).

What is sent: every regular file under the folder given, under the path it has
from that folder. A symbolic link inside the folder, a file that is not a
regular file and a file over the limit of a file set are refused, and the error
names the path. A folder that holds no file sends nothing and names nothing. The
folder given may be a link: it is resolved once, before the walk.

No link to the file store leaves this module in a log, an error or a line told to
a user. The errors made here are the three that `nest.errors` names for a folder
on the machine of the user.
"""

from __future__ import annotations

import fnmatch
import os
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from . import manifest
from .errors import InvalidManifestError
from .file_objects import LARGEST_FILE_BYTES

BLOCK = 1024 * 1024
"""How many bytes of a file are read at one time while it is sent."""


def _shown(given: object) -> str:
    """`given` as text for an error: a path as it was given, anything else as `str`."""
    if isinstance(given, str | bytes | os.PathLike):
        return os.fsdecode(os.fspath(given))
    return str(given)


def _unread(what: str, path: str, error: OSError) -> str:
    """What an error of the system says about a path that could not be read: the
    reason of the system, and never the text of the error, which may hold more."""
    reason = error.strerror or type(error).__name__
    return f"The {what} {path} could not be read: {reason[0].lower() + reason[1:]}."


def _folder(directory) -> Path:
    """The folder `directory` names, resolved once: a link is followed here and
    nowhere else. What is not a folder raises `ValueError`, naming the folder as
    it was given."""
    real = os.path.realpath(os.fspath(directory))
    if not os.path.isdir(real):
        raise ValueError(f"The folder {_shown(directory)} is not a folder.")
    return Path(real)


def _under(root: Path, top: str) -> Iterator[tuple[str, os.DirEntry[str]]]:
    """Every entry under `root` that is not a folder, folder by folder, each
    with the path it has from the folder given. A folder is walked into and a
    link is never followed. A folder that cannot be read raises
    [`errors.InvalidManifestError`]; `top` names the first folder in that error."""
    folders = [("", root)]
    while folders:
        prefix, folder = folders.pop()
        try:
            with os.scandir(folder) as found:
                entries = sorted(found, key=lambda entry: entry.name)
        except OSError as error:
            raise InvalidManifestError(_unread("folder", prefix or top, error)) from None
        for entry in entries:
            path = f"{prefix}/{entry.name}" if prefix else entry.name
            if not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                folders.append((path, Path(entry.path)))
            else:
                yield path, entry


def _patterns(exclude) -> tuple[str, ...]:
    """The patterns of `exclude` as text, or `TypeError` for the patterns given
    as one text and for anything else that is not text."""
    if isinstance(exclude, str):
        raise TypeError("exclude takes its patterns in a list or a tuple, not as text alone.")
    given = tuple(exclude)
    if any(not isinstance(pattern, str) for pattern in given):
        raise TypeError("Every pattern of exclude is text.")
    return given


class _Leaving:
    """Says whether the file at a path is left out by `exclude`.

    A file is left out when its path, or the path of a folder of its path,
    matches a pattern with `fnmatchcase` on the whole path, where `*` also
    matches `/`. So a pattern that matches the path of a folder leaves the
    folder out with all that is under it.
    """

    def __init__(self, patterns: tuple[str, ...]) -> None:
        self.patterns = patterns
        self.matched: set[str] = set()
        """The patterns that matched a path so far."""
        self.folders: dict[str, bool] = {}
        """For each folder met: whether a file under it is left out."""

    def _matches(self, path: str) -> bool:
        hit = {pattern for pattern in self.patterns if fnmatch.fnmatchcase(path, pattern)}
        self.matched.update(hit)
        return bool(hit)

    def __call__(self, path: str) -> bool:
        names = path.split("/")
        out = False
        for count in range(1, len(names)):
            folder = "/".join(names[:count])
            if folder not in self.folders:
                self.folders[folder] = out or self._matches(folder)
            out = self.folders[folder]
        return out or self._matches(path)

    def nothing(self) -> tuple[str, ...]:
        """The patterns that matched no path, in the order they were given."""
        return tuple(p for p in self.patterns if p not in self.matched)


@dataclass(frozen=True)
class Walked:
    """A folder as it was walked: what a send of it sends.

    Attributes:
        entries (`tuple[manifest.Entry, ...]`): The files by the path of their
            record in the manifest, in the order of the pages.
        pages (`tuple[bytes, ...]`): The pages of their manifest, by number.
        dotted (`int`): How many of the files have a name, or are in a folder,
            that starts with a dot.
    """

    entries: tuple[manifest.Entry, ...]
    pages: tuple[bytes, ...]
    dotted: int

    @property
    def size(self) -> int:
        """How many bytes the files hold together."""
        return sum(entry.size for entry in self.entries)


def _dotted(path: str) -> bool:
    """Whether a path has a name, or a folder of its path has a name, that starts
    with a dot."""
    return any(name.startswith(".") for name in path.split("/"))


def _file(path: str, entry: os.DirEntry[str]) -> manifest.Entry:
    """The record of one entry under the folder given: `manifest.hash_file` for a
    regular file under the limit.

    Raises [`errors.InvalidManifestError`]: The entry is a symbolic link or is
        not a regular file, the file is over the limit of a file set, its path
        is one the manifest does not take, it could not be read, or it changed
        while it was hashed.
    """
    if entry.is_symlink():
        raise InvalidManifestError(f"The path {path} is a symbolic link, which is not sent.")
    if not entry.is_file(follow_symlinks=False):
        raise InvalidManifestError(f"The path {path} is not a regular file.")
    try:
        if entry.stat(follow_symlinks=False).st_size > LARGEST_FILE_BYTES:
            raise InvalidManifestError(
                f"The file {path} is over {LARGEST_FILE_BYTES // BLOCK} MiB."
            )
        return manifest.hash_file(Path(entry.path), path)
    except manifest.ManifestRefused as refused:
        raise InvalidManifestError(str(refused)) from None
    except OSError as error:
        raise InvalidManifestError(_unread("file", path, error)) from None


def walk(directory, *, exclude: Iterable[str] = ()) -> Walked:
    """The folder `directory` as it is on this machine: every regular file under
    it that `exclude` leaves out is skipped, each other one is hashed once, and
    the pages of their manifest are made. The folder may be a link; no link
    inside it is followed. Nothing is sent to any Controller.

    `exclude` holds patterns on the whole path of a file, where `*` also
    matches `/`. A file is left out when its path, or the path of a folder of
    its path, matches a pattern.

    Raises [`errors.InvalidManifestError`]: What is not left out cannot be
        read, is a link, is not a regular file or is over the limit of a file
        set, has a path the manifest does not take, changed while it was
        hashed; or the folder is over the limits of a file set.
    Raises `ValueError`: `directory` is no folder, a pattern matches no file,
        or no file is left to send.
    Raises `TypeError`: `exclude` is one text, or holds something not text.
    """
    shown = _shown(directory)
    patterns = _patterns(exclude)
    leaving = _Leaving(patterns) if patterns else None
    entries: list[manifest.Entry] = []
    dotted = 0
    met = 0
    for path, entry in _under(_folder(directory), shown):
        met += 1
        if leaving is not None and leaving(path):
            continue
        entries.append(_file(path, entry))
        dotted += _dotted(path)
    if not met:
        raise ValueError(f"The folder {shown} holds no file to send.")
    if leaving is not None:
        for pattern in leaving.nothing():
            raise ValueError(f'The pattern "{pattern}" of exclude matches no file in the folder.')
    if not entries:
        if patterns:
            raise ValueError(
                f"exclude took every file of the folder {shown}, so there is no file to send."
            )
        raise ValueError(f"The folder {shown} holds no file to send.")
    entries.sort(key=lambda entry: entry.path.encode("utf-8"))
    try:
        made = tuple(manifest.pages(entries))
    except manifest.ManifestRefused as refused:
        raise InvalidManifestError(str(refused)) from None
    return Walked(tuple(entries), made, dotted)


KIB = 1024
"""How many bytes make one KiB, and each next unit 1024 of the one before."""

UNITS = ("KiB", "MiB", "GiB", "TiB")
"""The units a number of bytes is told in, over a byte."""


def _size_text(size: int) -> str:
    """A number of bytes as a whole number with the unit that fits, or with
    one decimal under ten of a unit: `912 bytes`, `18 KiB`, `4.1 GiB`."""
    number = float(size)
    unit = "byte"
    for name in UNITS:
        # A number that would be told as 1024 of a unit is told in the next one.
        if number < KIB - 0.5:
            break
        number /= KIB
        unit = name
    if unit == "byte":
        return f"{size} byte" + ("s" if size != 1 else "")
    shown = f"{number:.1f}".rstrip("0").rstrip(".") if number < 10 else f"{number:.0f}"
    return f"{shown} {unit}"


def tell(walked: Walked) -> None:
    """Write the line told once before the first call of a send to `sys.stderr`:
    how many files are sent and their bytes together, then, when some have a
    name, or are in a folder, that starts with a dot, how many, and that
    `exclude=` leaves them out. With no such file the second sentence is
    left out."""
    count = len(walked.entries)
    second = (
        f" {walked.dotted} of them have a name, or are in a folder, that starts"
        " with a dot; exclude= leaves them out."
        if walked.dotted
        else ""
    )
    print(
        f"nest: sending {count:,} file{'s' if count != 1 else ''} ({_size_text(walked.size)}).{second}",
        file=sys.stderr,
    )
