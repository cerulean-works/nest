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

import os
from collections.abc import Iterator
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


def walk(directory) -> Walked:
    """The folder `directory` as it is on this machine: every regular file under
    it is hashed once, and the pages of their manifest are made. The folder may
    be a link; no link inside it is followed. Nothing is sent to any Controller.

    Raises [`errors.InvalidManifestError`]: A file or a folder cannot be read, a
        symbolic link, a file that is not a regular file or one over the limit
        of a file set is under the folder, a path is one the manifest does not
        take, a file changed while it was hashed, or the folder is over the
        limits of a file set.
    Raises `ValueError`: `directory` is not a folder, or it holds no file.
    """
    shown = _shown(directory)
    entries: list[manifest.Entry] = []
    dotted = 0
    for path, entry in _under(_folder(directory), shown):
        entries.append(_file(path, entry))
        dotted += _dotted(path)
    if not entries:
        raise ValueError(f"The folder {shown} holds no file to send.")
    entries.sort(key=lambda entry: entry.path.encode("utf-8"))
    try:
        made = tuple(manifest.pages(entries))
    except manifest.ManifestRefused as refused:
        raise InvalidManifestError(str(refused)) from None
    return Walked(tuple(entries), made, dotted)
