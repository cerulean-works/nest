"""The sending of a folder to a file set, on the machine of the user (#527, PR 4b-2b),
and the reading of the files of a set into a folder there (#527, PR 4b-2c).

What is sent: every regular file under the folder given, under the path it has
from that folder. A symbolic link inside the folder, a file that is not a
regular file and a file over the limit of a file set are refused, and the error
names the path. A folder that holds no file sends nothing and names nothing. The
folder given may be a link: it is opened once, before the walk, as it was given,
and the links on its way are followed there and nowhere else.

No link to the file store leaves this module in a log, an error or a line told to
a user. The errors made here are the three that `nest.errors` names for a folder
on the machine of the user.
"""

from __future__ import annotations

import contextlib
import errno
import fnmatch
import functools
import hashlib
import http.client
import os
import re
import secrets
import selectors
import socket
import ssl
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, NamedTuple
from urllib.request import OpenerDirector

from . import manifest, no_redirect
from .errors import FileChangedError, FileSetBusyError, FileTransferError, InvalidManifestError
from .file_objects import LARGEST_FILE_BYTES
from .file_set_calls import FileLink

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
    told = manifest.shown(path)
    return f"The {what} {told} could not be read: {reason[0].lower() + reason[1:]}."


def _folder(directory) -> Path:
    """The folder `directory` names, resolved once, for a system where no handle
    can be used: a link is followed here and nowhere else, and the files are
    reached by their paths under the folder resolved. What is not a folder
    raises `ValueError`, naming the folder as it was given. The path is turned
    into text here, whatever its kind: a folder given as bytes has no path
    object made of bytes."""
    real = os.path.realpath(os.fspath(directory))
    if not os.path.isdir(real):
        raise ValueError(f"The folder {manifest.shown(_shown(directory))} is not a folder.")
    return Path(os.fsdecode(real))


def named_folder(directory) -> str:
    """The folder `directory` names, as it was given, checked before anything
    is asked of the system or of a service: text, bytes or a path object that
    is not empty. It is the check a send and a download make of their folder
    first, before anything is opened or asked for.

    Raises:
        `TypeError`: `directory` is no path.
        `ValueError`: `directory` is empty text.
    """
    if not isinstance(directory, str | bytes | os.PathLike):
        raise TypeError(
            f"The folder is given as text or as a path, not as {type(directory).__name__}."
        )
    shown = _shown(directory)
    if not shown:
        raise ValueError("The folder is named by an empty text.")
    return shown


def open_root(directory) -> manifest.Root:
    """The folder `directory` names, opened once as the caller gave it, as the
    root a send keeps.

    Where a handle can be used ([`manifest.BY_HANDLE`]), the folder is opened
    by the path given, once, following the links on its way: what that path
    leads to at that moment is the folder of the root. Nothing is resolved
    before the opening. Its handle stays open while the folder is walked and
    its files are sent, and the send closes it at its end. Where no handle can
    be used, the folder is resolved once as `_folder` resolves it, and its
    files are reached by their paths.

    Raises `ValueError`, before anything is opened, when `directory` is empty
    text; and `TypeError` when it is no path. Raises `ValueError`, naming the
    folder as it was given, when it is missing, is not a folder or is a loop
    of links. Raises `InvalidManifestError`, naming the folder as it was
    given, when it cannot be opened, as when it cannot be read.

    `directory` may be text, bytes or any path object, as the functions of the
    system take a path: a folder whose name is not UTF-8 may be given as
    bytes."""
    shown = named_folder(directory)
    try:
        if manifest.BY_HANDLE:
            return manifest.Root(Path(shown), shown)
        return manifest.Root(_folder(directory), shown)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            raise ValueError(f"The folder {manifest.shown(shown)} is not a folder.") from None
        raise InvalidManifestError(_unread("folder", shown, error)) from None


WINDOWS = os.name == "nt"
"""Whether the process runs on Windows, as `os.name` tells it. There some
names cannot be made that Linux and macOS hold; a test stands in another
answer."""

_WINDOWS_FORBIDDEN = frozenset(r'<>:"\|?*')
"""The characters a name may not hold on Windows. A control character, a
backslash and a colon that names a drive are refused with them."""

_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"{kind}{number}" for kind in ("COM", "LPT") for number in range(1, 10)}
)
"""The names Windows keeps for devices, in any case and also with an ending
after a dot, as `NUL.txt`, and with spaces before the dot, as `NUL .txt`. A
digit in the form of an exponent, as `COM¹`, stands for the digit."""

_WINDOWS_DIGITS = str.maketrans("¹²³", "123")
"""How the digits in the form of an exponent are read in a reserved name."""


def unheld_on_windows(path: str) -> str | None:
    """The first part of `path` that Windows cannot hold, or `None` when it can
    hold each of them. A part is a name of a file or of a folder, between two
    `/`. The answer asks nothing of the system and is the same on every
    system, so that a download on Windows refuses a path before its first
    folder is made. The rules are those of Windows, as `ntpath` shows them
    when it joins paths.

    Windows cannot hold a name with a forbidden character or a control
    character, with a reserved name, or with a dot or a space at its end. A
    drive is a name with a colon, as `C:x`: `ntpath.join("D:\\out", "C:x")`
    gives `C:x`, which leaves the folder, and the colon is a forbidden
    character."""
    for part in path.split("/"):
        stem = part.partition(".")[0].rstrip(" ")
        if (
            not part
            or any(letter in _WINDOWS_FORBIDDEN or ord(letter) < 32 for letter in part)
            or part[-1] in " ."
            or stem.translate(_WINDOWS_DIGITS).upper() in _WINDOWS_RESERVED
        ):
            return part
    return None


def refuse_unheld_on_windows(entries: Sequence[manifest.Entry]) -> None:
    """On Windows ([`WINDOWS`]), before the first folder or file of a
    download is made, ends it when a part of a path of `entries` is one
    Windows cannot hold ([`unheld_on_windows`]). On another system nothing
    is looked at.

    Raises:
        [`errors.FileTransferError`]: The first path, in the order of the
            files, whose part Windows cannot hold; the part is named.
    """
    if not WINDOWS:
        return
    for place, entry in enumerate(entries):
        part = unheld_on_windows(entry.path)
        if part is not None:
            raise FileTransferError(
                f"The path {manifest.shown(entry.path)} (at place {place}) has the name "
                f"{manifest.shown(part)}, which Windows cannot hold: it has a character "
                "Windows refuses, is a name Windows keeps for a device, or ends with a "
                "dot or a space. Nothing was written.",
                entry.path,
                place,
            )


def _under(
    root: manifest.Root, top: str, leaving: _Leaving | None = None
) -> Iterator[tuple[str, _Seen]]:
    """Every entry under `root` that is not a folder, folder by folder, each
    with the path it has from the folder given. A folder is opened through a
    handle, as [`manifest.open_folder`] says, and listed through it, so a
    link put in the place of a folder is refused and never followed; where no
    handle can be used, it is listed by its path. A folder is walked into and
    a link is never followed. A folder that `leaving` leaves out is not
    opened: it is answered as its one entry. A folder that is not left out
    and cannot be read raises [`errors.InvalidManifestError`]; `top` names the
    first folder in that error."""
    folders = [""]
    while folders:
        prefix = folders.pop()
        try:
            folder = manifest.open_folder(root, prefix)
        except manifest.ManifestRefused as refused:
            raise InvalidManifestError(str(refused)) from None
        except OSError as error:
            raise InvalidManifestError(_unread("folder", prefix or top, error)) from None
        try:
            with os.scandir(folder) as found:
                entries = []
                for entry in sorted(found, key=lambda entry: entry.name):
                    # What the walk asks of an entry is read while the handle of
                    # its folder is open: an entry says nothing once it is closed.
                    link = entry.is_symlink()
                    below = entry.is_dir(follow_symlinks=False)
                    size = -1 if link or below else entry.stat(follow_symlinks=False).st_size
                    entries.append((entry.name, _Seen(link, below, size)))
        except OSError as error:
            raise InvalidManifestError(_unread("folder", prefix or top, error)) from None
        finally:
            # By path the answer is the path of the folder, not a handle.
            if isinstance(folder, int):
                os.close(folder)
        for name, seen in entries:
            path = f"{prefix}/{name}" if prefix else name
            # A folder that is left out is answered as its one entry and is not
            # opened: what cannot be read there does not stop the walk.
            left_out = leaving is not None and leaving(path)
            if seen.link or not seen.folder or left_out:
                yield path, seen
            else:
                folders.append(path)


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
        root (`manifest.Root`): The folder that was walked, opened once before
            the walk as it was given, with the handle of it that the files are
            hashed and sent through. A walk alone closes that handle before it
            answers; a send keeps it until the send ends.
    """

    entries: tuple[manifest.Entry, ...]
    pages: tuple[bytes, ...]
    dotted: int
    root: manifest.Root

    @property
    def size(self) -> int:
        """How many bytes the files hold together."""
        return sum(entry.size for entry in self.entries)


def _dotted(path: str) -> bool:
    """Whether a path has a name, or a folder of its path has a name, that starts
    with a dot."""
    return any(name.startswith(".") for name in path.split("/"))


class _Seen(NamedTuple):
    """What the walk read of one entry while the handle of its folder was open:
    whether it is a link, whether it is a folder, and the size of a regular
    file, or `-1` for any other entry."""

    link: bool
    folder: bool
    size: int


def _file(path: str, seen: _Seen, root: manifest.Root) -> manifest.Entry:
    """The record of one entry under the folder given, as the walk saw it:
    `manifest.hash_file` for a regular file under the limit. The file is opened
    through `manifest.open_under`, by a handle of `root`: a folder of its path
    that was changed into a link, or into a file, after the walk is refused by
    its path in the folder.

    Raises [`errors.InvalidManifestError`]: The entry is a symbolic link or is
        not a regular file, the file is over the limit of a file set, its path
        is one the manifest does not take, it could not be read, or it changed
        while it was hashed.
    """
    told = manifest.shown(path)
    if seen.link:
        raise InvalidManifestError(f"The path {told} is a symbolic link, which is not sent.")
    if seen.folder or seen.size < 0:
        raise InvalidManifestError(f"The path {told} is not a regular file.")
    try:
        if seen.size > LARGEST_FILE_BYTES:
            raise InvalidManifestError(
                f"The file {manifest.shown(path)} is over {LARGEST_FILE_BYTES // BLOCK} MiB."
            )
        return manifest.hash_file(root, path)
    except manifest.ManifestRefused as refused:
        raise InvalidManifestError(str(refused)) from None
    except OSError as error:
        raise InvalidManifestError(_unread("file", path, error)) from None


def walk(directory, *, exclude: Iterable[str] = ()) -> Walked:
    """The folder `directory` as it is on this machine: every regular file under
    it that `exclude` leaves out is skipped, each other one is hashed once, and
    the pages of their manifest are made. The folder may be a link; no link
    inside it is followed. Nothing is sent to any Controller. The answer holds
    the folder that was walked (`Walked.root`): the folder is opened once,
    here, as it was given, and a send reads the files through the handle of
    it. A walk of a folder alone closes that handle before it answers. A send
    gives the root it keeps open instead, as [`open_root`] answers it, and
    closes the handle when the send ends. Where no handle can be used, the
    folder is resolved once, here, and a send reads the files from that one by
    their paths.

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
    given = isinstance(directory, manifest.Root)
    root = directory if given else open_root(directory)
    try:
        # A root a send keeps says what the caller gave: an error names that,
        # in the escaped form of `manifest.shown` when the name holds a
        # control character.
        shown = manifest.shown(directory.given if given else _shown(directory))
        patterns = _patterns(exclude)
        leaving = _Leaving(patterns) if patterns else None
        entries: list[manifest.Entry] = []
        dotted = 0
        met = 0
        for path, entry in _under(root, shown, leaving):
            met += 1
            if leaving is not None and leaving(path):
                continue
            entries.append(_file(path, entry, root))
            dotted += _dotted(path)
        if not met:
            raise ValueError(f"The folder {shown} holds no file to send.")
        if leaving is not None:
            for pattern in leaving.nothing():
                raise ValueError(
                    f'The pattern "{pattern}" of exclude matches no file in the folder.'
                )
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
        return Walked(tuple(entries), made, dotted, root)
    finally:
        # A walk of a folder alone closes the handle it opened. A send that
        # gave its own root keeps that handle open until the send ends.
        if not given:
            root.close()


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


def _tell(line: str) -> None:
    """Writes one line to `sys.stderr`. A stderr that is closed, or that has
    no descriptor, does not end the send."""
    try:
        print(line, file=sys.stderr)
    except OSError, ValueError:
        # The stream is closed or its descriptor is gone: nothing can be told.
        pass


def tell(walked: Walked, ident: str, *, command: str | None = None, resume: bool = False) -> None:
    """Write the line told once the Controller made the file set `ident` of a
    send, before any page of the folder is sent, to `sys.stderr`: how many
    files are sent and their bytes together, or for a resume how many the whole
    folder holds (not how many remain); the ID of the file set, then,
    when some files have a name, or are in a folder, that starts with a dot,
    how many, and that `exclude=` leaves them out, and at the end how a send
    that ends before the seal is taken up again. With no such file the
    sentence on the files left out is left out. `command` is the CLI's form of
    that continuation; by default the SDK names its own keyword."""
    count = len(walked.entries)
    leaving = "--exclude" if command is not None else "exclude="
    dotted = (
        f" {walked.dotted} of them have a name, or are in a folder, that starts"
        f" with a dot; {leaving} leaves them out."
        if walked.dotted
        else ""
    )
    count_text = f"{count:,} file{'s' if count != 1 else ''} ({_size_text(walked.size)})"
    if resume:
        message = f"nest: the whole folder has {count_text}; the file set is {ident}."
    else:
        message = f"nest: sending {count_text} as the file set {ident}."
    message += f"{dotted} A send that ends before the seal is taken up again"
    if command is None:
        _tell(f"{message} with {TAKE_UP.format(ident=ident)}.")
    else:
        _tell(f"{message} as follows")
        _tell(command)


TAKE_UP = 'file_set_id="{ident}"'
"""How a send that ended before the seal is taken up again, in the lines told."""


def tell_stopped(ident: str, *, command: str | None = None) -> None:
    """Write one line to `sys.stderr` when Ctrl+C ends the send of the file set
    `ident` before its seal: how the send is taken up again."""
    if command is None:
        _tell(
            f"nest: the send of the file set {ident} stopped before the seal. Take it "
            f"up again with {TAKE_UP.format(ident=ident)}."
        )
    else:
        _tell(
            f"nest: the send of the file set {ident} stopped before the seal. "
            "Take it up again as follows"
        )
        _tell(command)


SEND_SECONDS = 30.0
"""How many seconds one call to the file store may take, as on the Controller
(`files.SEND_SECONDS`), which this module does not read: it is the module of
the server."""

LOOK_SECONDS = 1.0
"""How many seconds at most each read of the second look takes: the answer of
the file store that is looked for after the body ran out of time. The limit is
on one read of the socket, not on the whole look: a read that gets nothing ends
after it, so bytes that wait on the connection and are no answer, as the
tickets of a TLS 1.3 session, do not make the call take a second
`SEND_SECONDS`. A store that keeps sending bytes that are no answer keeps the
look going."""


def _waiting(sock: socket.socket) -> bool:
    """Whether the socket has bytes to read at once, without waiting for any.
    Asked through `selectors`, which takes a handle of any number, where
    `select.select` fails from 1024 on, and which works on Windows too."""
    with selectors.DefaultSelector() as waiting:
        waiting.register(sock, selectors.EVENT_READ)
        return bool(waiting.select(0.0))


class _Answering(http.client.HTTPConnection):
    """A connection to the file store that reads the answer of the store when
    the body could not be sent to its end. The store may refuse a large body
    before reading it and close the connection; the socket then breaks while the
    body is sent, and the answer is still there to be read. It may answer and
    then neither read on nor close: the body then runs out of time, and an
    answer that is there already is read, unless it says that the file was
    taken ([`_kept`]). The answer is read only when the connection was made.
    When there is none, the error of the socket stands."""

    _early: http.client.HTTPResponse | None = None
    """The answer read after the body broke off, waiting for the call that
    asks for the answer."""

    def _gone(self) -> bool:
        """Whether no answer can be read on the connection: none was made,
        or the socket was closed meanwhile. `ssl` closes the socket when it
        cannot make it ready, as when a handshake times out: the socket is
        still there then, without a handle. The error of the socket is the
        one that ends the call."""
        return self.sock is None or self.sock.fileno() == -1

    def request(self, *args: Any, **kwargs: Any) -> None:
        try:
            super().request(*args, **kwargs)
        except TimeoutError as error:
            # The body could not be sent to its end in time. The store may have
            # answered while the body waited and read on no more: an answer
            # that is there already is read, and else the call ran out of time.
            if self._gone() or not _waiting(self.sock):
                raise
            try:
                # Bytes may wait on the connection that are no answer, as the
                # tickets of a TLS 1.3 session. The limit is on each read of
                # the look, not on the whole of it: a read that gets nothing
                # ends soon, and a store that keeps sending bytes that are no
                # answer keeps the look going.
                self.sock.settimeout(LOOK_SECONDS)
                self._early = self._kept()
            except OSError, http.client.HTTPException:
                raise error from None
            finally:
                if self.sock is not None:
                    self.sock.settimeout(self.timeout)
        except OSError as error:
            if self._gone():
                # No connection was made or none is left, so there is no
                # answer to read: the error of the socket is the one that
                # ends the call.
                raise error from None
            try:
                self._early = self._kept()
            except OSError, http.client.HTTPException:
                raise error from None

    def _kept(self) -> http.client.HTTPResponse:
        """The answer of the store read after the body broke off, when it is one
        to read: an error, as 401, 403 or 412. An answer that the file was taken
        (`2xx`) is no answer then: the body broke off, so the store is not known
        to hold the file, and that answer never counts as one that took it. It
        is closed, and reading it ends with an error, so that the error of the
        body stands."""
        answer = super().getresponse()
        if 200 <= answer.status < 300:
            answer.close()
            raise OSError(errno.EIO, "The file store answered that the file was taken.")
        return answer

    def getresponse(self) -> http.client.HTTPResponse:
        if self._early is not None:
            answer, self._early = self._early, None
            return answer
        return super().getresponse()


class _AnsweringSecure(_Answering, http.client.HTTPSConnection):
    """[`_Answering`] over TLS."""


class _EarlyAnswer(urllib.request.HTTPHandler):
    """The request of HTTP over a connection that reads an early answer."""

    def http_open(self, req):
        return self.do_open(_Answering, req)


class _EarlyAnswerSecure(urllib.request.HTTPSHandler):
    """The request of HTTPS over a connection that reads an early answer."""

    _given: ssl.SSLContext | None = None
    """The context given to the handler; none, as in the handler of `urllib`,
    which leaves the context to `http.client`."""

    def https_open(self, req):
        return self.do_open(_AnsweringSecure, req, context=self._given)


@functools.cache
def _opener() -> urllib.request.OpenerDirector:
    """What [`no_redirect.opener`] is, with the handlers of HTTP and HTTPS that
    read an early answer of the file store."""
    return urllib.request.build_opener(
        no_redirect._NoRedirect, _EarlyAnswer(), _EarlyAnswerSecure()
    )


def _changed(path: str) -> FileChangedError:
    """The error of a file that is no longer the one the link was made for."""
    return FileChangedError(
        f"The file {path} changed while the folder was sent. Send the folder as a new file set."
    )


def checked(link: FileLink, entries: Sequence[manifest.Entry]) -> FileLink:
    """`link` when it is the link of the file at its place in `entries`, the
    files of the folder as they were walked: the path, the size and the SHA-256
    are those of that file. Any other link, also one whose place is outside
    the files of the walk, raises `FileTransferError` before a file is opened
    for it. So a link that names another path, as one that leads out of the
    folder, is never used."""
    where = entries[link.place] if 0 <= link.place < len(entries) else None
    if where is None or (where.path, where.size, where.sha256) != (
        link.path,
        link.size,
        link.sha256,
    ):
        shown = manifest.shown(link.path)
        raise FileTransferError(
            f"The link of the file {shown} (place {link.place}) is not the link of the file "
            "at that place in the folder as it was walked; nothing was sent through it.",
            link.path,
            link.place,
        )
    return link


def _opened(root: manifest.Root | Path, path: str) -> tuple[IO[bytes], os.stat_result]:
    """The file at `path` under the folder `root`, opened as `manifest.hash_file`
    opens one, through `manifest.open_under`, and what `fstat` says of it then.
    What is not a regular file, or cannot be opened, raises
    [`errors.InvalidManifestError`] that names `path`, the path of the file in
    the folder. The file is opened without waiting, so that a FIFO does not
    hold the caller until something writes to it. A folder of `path` that is a
    link, or is not a folder, is refused by its path in the folder: nothing of
    the place a link points to is opened."""
    try:
        handle = manifest.open_under(root, path)
    except manifest.ManifestRefused as refused:
        raise InvalidManifestError(str(refused)) from None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise InvalidManifestError(
                f"The path {manifest.shown(path)} is a symbolic link, which is not sent."
            ) from None
        raise InvalidManifestError(_unread("file", path, error)) from None
    try:
        before = os.fstat(handle)
        if not stat.S_ISREG(before.st_mode):
            told = manifest.shown(path)
            raise InvalidManifestError(f"The path {told} is not a regular file.")
        source = os.fdopen(handle, "rb")
    except BaseException:
        os.close(handle)
        raise
    return source, before


class _Stopped(Exception):
    """The body of a file stopped between two of its reads, because the round
    that sends it was stopped. What went to the store before is a part of the
    file with its last block left out, and the store keeps nothing of a body
    shorter than the length of its link. Only the round that stopped catches
    it."""


class _UnreadFile(Exception):
    """The body of a file could not read the file: an error of the system
    ([`_Body`]) is on it. What went to the store before is a part of the
    file without its last block, and nothing of the file counts as sent.
    The error is of the user's folder, not of the store, so it is an error
    of its own: one of the system would be wrapped by `urllib` as one that
    says the store could not be reached, and the connection would wait for
    an answer of the store. Only the send of that file handles it."""

    def __init__(self, error: OSError) -> None:
        super().__init__(type(error).__name__)
        self.error = error
        """The error of the system on the read of the file."""


class _Body:
    """The body of the `PUT` that sends a file: the bytes of the open file,
    read by blocks of `BLOCK`. The SHA-256 is made as the bytes pass, and the
    last block is held back until the bytes read, their SHA-256 and `fstat` of
    the file agree with what the link was made for. So the store never gets a
    whole body of a file that changed: it lacks the last block.

    When `stop` is given and says so, `read` stops between two of its reads
    and raises `_Stopped`: what was read to then went to the store, and no
    last block did.

    Raises [`errors.FileChangedError`]: from `read`, when the file is not the
        one the link was made for. The store then gets no last block.

    An error of the system on a read of the file is raised as `_UnreadFile`,
    an error of its own: left as it is, it would come back from the request
    as one that says the store could not be reached, and the connection
    would wait for an answer of the store to a body that broke off.
    """

    def __init__(
        self,
        source: IO[bytes],
        before: os.stat_result,
        link: FileLink,
        stop: Callable[[], bool] | None = None,
    ) -> None:
        self._source = source
        self._stop = stop
        """Says whether the body is to stop; never asked when unset."""
        self._before = (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        self._link = link
        self._whole = hashlib.sha256()
        self._read = 0
        self._block = b""
        """The bytes that the next `read` answers."""
        self._held = b""
        """The bytes read last, which may be the last block of the file."""

    def _pass(self, fresh: bytes) -> None:
        """Counts and hashes one block as it was read from the file."""
        self._read += len(fresh)
        if self._read > self._link.size:
            raise _changed(self._link.path)
        self._whole.update(fresh)

    @property
    def whole(self) -> bool:
        """Whether every byte of the file was handed over, the last block too,
        which is held back until the file is still the one the link was made
        for. An answer of the store that came before is no proof that the
        store has the file."""
        return self._read == self._link.size and not self._block and not self._held

    def _check(self) -> None:
        """Says, at the last byte of the file, whether it is still the one the
        link was made for: as many bytes as the link says, their SHA-256, and
        the size and times of `fstat` as they were read first. An error of
        the system on `fstat` is kept alone, as one of a read is: the file
        could not be looked at."""
        try:
            after = os.fstat(self._source.fileno())
        except OSError as error:
            raise _UnreadFile(error) from None
        if (
            self._read != self._link.size
            or self._whole.hexdigest() != self._link.sha256
            or (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != self._before
        ):
            raise _changed(self._link.path)

    def _fill(self) -> None:
        """Reads on until a block may be answered: one that is not held back."""
        while not self._block:
            try:
                fresh = self._source.read(BLOCK)
            except OSError as error:
                raise _UnreadFile(error) from None
            self._pass(fresh)
            self._block, self._held = self._held, fresh
            if fresh == b"":
                # Nothing follows the block that was held back: it is the last.
                self._check()
                return

    def read(self, size: int = -1) -> bytes:
        """The next bytes, at most `size` of them when `size` is not negative,
        and `b""` after the last byte. Raises `_Stopped` between two reads
        when `stop` says so."""
        if self._stop is not None and self._stop():
            raise _Stopped
        self._fill()
        take = self._block if size is None or size < 0 else self._block[:size]
        self._block = self._block[len(take) :]
        return take


def _no_request(url: str) -> bool:
    """Whether no request can be made for `url`, so that none is to be made
    or tried again: the link has no scheme that is HTTP or HTTPS, no host, a
    port that is no number or out of its range, or it cannot be cut into its
    parts, or it holds a space or a character of control. It is looked at
    before any request: `urllib` refuses such a link or asks for it wrongly,
    and the next try would end the same way. `urllib` takes a tab, a line
    break and a return out of a link before it cuts it, which makes another
    link of it, and `http.client` refuses the others before it sends
    anything; a space or a character of control in the name of the host
    would be looked up on the network."""
    if any(ord(character) < 0x21 or ord(character) == 0x7F for character in url):
        return True
    try:
        parts = urllib.parse.urlsplit(url)
        scheme, host = parts.scheme, parts.hostname
        _ = parts.port
    except ValueError:
        return True
    return scheme not in ("http", "https") or not host


def _no_request_error(link: FileLink, place: str) -> FileTransferError:
    """The error of a file whose link no request can be made for: it names
    the file and says that no request was made, and holds no part of the
    link."""
    return FileTransferError(
        f"{place}: its link is one that no request can be made for, so no request was made.",
        link.path,
        link.place,
    )


REFUSED = (401, 403)
"""The statuses with which the store refuses a link, as it answers 401 or 403
to a link that ran out or was not signed right. A send and a download read them
the same way: the file waits for a new round with a new link."""


def _refused(link: FileLink, times: int, ident: str | None = None) -> FileSetBusyError:
    """The error of a file whose link the store refused `times` times. It names
    the file and its place, and it never holds the link or a part of it. With
    `ident`, the ID of the file set of a download is on it, as on every error
    of a file that is read."""
    said = "once" if times == 1 else f"{times} times"
    error = FileSetBusyError(
        f"The link of the file {link.path} (place {link.place}) was refused {said}"
        " by the file store; ask again later."
    )
    if ident is not None:
        error.file_set_id = ident
    return error


AGAIN = frozenset({429, 500, 502, 503, 504})
"""The statuses with which the store says to ask for the file again: a try
that gets one of them raises [`_Again`], and the file is tried again. Every
other status ends the file as before."""


class _Again(Exception):
    """A try of a file that the next try may mend: the store could not be
    reached or timed out, the connection broke, the answer was shorter than
    the size of the file, or the store answered with one of [`AGAIN`]. It
    holds the error that ends the file when the tries are over, which names
    the file and never the link or a text of the store.

    It never leaves the SDK. The worker that has the file makes the tries
    ([`file_set_calls._sent`]), each from the start, and raises the error
    after the last. A refusal of a link is not a try to be made again: it is
    `FileSetBusyError`, raised as it is, and the file waits for a new round
    with a new link."""

    def __init__(self, error: FileTransferError) -> None:
        super().__init__(type(error).__name__)
        self.error = error


def _certificate(error: BaseException) -> bool:
    """Whether `error` says that the certificate of the store does not check
    out. Such a try is never made again: the next would end the same way."""
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    return isinstance(reason, ssl.SSLCertVerificationError)


def _send_file(
    link: FileLink,
    root,
    *,
    opener: OpenerDirector | None = None,
    stop: Callable[[], bool] | None = None,
) -> tuple[int, str]:
    """One try to send the file at `link.path` under the folder `root` through
    `link`, with its last block held back until the file is still the one the
    link was made for. Nothing here asks for a new link: the one given is used
    once, and the caller that makes more tries gives the same link again.

    A try the next may mend raises [`_Again`] with the error that ends the file
    when the tries are over: the store could not be reached or timed out, the
    connection broke, or it answered with one of [`AGAIN`]. Every other ending
    raises its error as it is, also a refusal of the link ([`REFUSED`]) and
    a certificate of the store that does not check out. A link that no request
    can be made for ([`_no_request`]) ends the try before the file is opened,
    with no request made.

    Args:
        link (`FileLink`): The link of the file and what it was made for.
        root: The folder that was walked, as `walk` resolved it. The file at
            `link.path` under it is opened through `manifest.open_under`, by a
            handle of `root`, as the hashing opened it.
        opener (`OpenerDirector`, *optional*): What makes the `PUT`; the one
            that follows no redirect when unset.
        stop (`Callable[[], bool]`, *optional*): Says whether the send is to
            stop. The body then stops between two of its reads and raises
            `_Stopped`; what went to the store before is not kept there.

    Returns:
        `tuple[int, str]`: The size and the SHA-256 of the bytes that were sent,
        or that the store had already: its answer 412 says the file is there,
        as the link lets no file be replaced and is signed for both.
    Raises:
        `_Again`: The try may be mended by the next.
        [`errors.InvalidManifestError`]: The file is a link, is not a regular
            file or cannot be opened. Nothing was sent.
        [`errors.FileChangedError`]: The file is not the one the link was made
            for. The store got no last block of it.
        [`errors.FileSetBusyError`]: The store refused the link.
        [`errors.FileTransferError`]: No request was made for the link, as
            it is one that no request can be made for; the file could not be
            read; the store answered another status or could not be reached;
            or its answer could not be read. Also when the store answered that
            the file was taken and the whole file was not sent; that answer
            names its status.
    """
    place = f"The file {link.path} (place {link.place}) could not be sent"
    if _no_request(link.url):
        raise _no_request_error(link, place)
    source, before = _opened(root, link.path)
    with source:
        if before.st_size != link.size:
            raise _changed(link.path)
        body = _Body(source, before, link, stop)
        status, refused, failed, again, stopped = None, False, False, False, False
        unread: OSError | None = None
        try:
            # Made here: a link that urllib refuses raises ValueError, with the link
            # in the text of that error.
            request = urllib.request.Request(
                link.url, data=body, headers=link.headers, method="PUT"
            )
            ask = opener if opener is not None else _opener()
            with ask.open(request, timeout=SEND_SECONDS) as answer:
                status = answer.status
        except FileChangedError:
            # That error says what it is and names the file: it is not an error of
            # the store.
            raise
        except _Stopped:
            # Raised again below, outside this block: its frames keep the
            # connection to the store open until they are gone.
            stopped = True
        except _UnreadFile as error:
            # The error of the system on the read is kept alone, and the error
            # of the send is made below, outside this block.
            unread = error.error
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
        except http.client.InvalidURL:
            # `http.client` refuses the link before it sends anything, as one
            # with a control character in its path: no request was made.
            refused = True
        except http.client.HTTPException:
            # An answer of the store with a bad status line raises HTTPException,
            # and its text holds the line the store wrote: the connection broke.
            again = True
        except ValueError as error:
            # A link that `urllib` refuses, before any request was made. An
            # error of `ssl` is a `ValueError` too: it is one of the store,
            # which could not be reached, as before.
            failed, refused = isinstance(error, OSError), not isinstance(error, OSError)
        except OSError as error:
            failed, again = _certificate(error), not _certificate(error)
        # The errors are made here and not in the blocks above: an error of
        # `urllib` holds the link, and no error of the SDK may keep it.
        if stopped:
            raise _Stopped
        if refused:
            raise _no_request_error(link, place)
        if unread is not None:
            raise FileTransferError(
                f"{place}: the file could not be read ({unread.strerror or str(unread)}).",
                link.path,
                link.place,
            )
        if failed:
            raise FileTransferError(
                f"{place}: the file store could not be reached.", link.path, link.place
            )
        if again:
            raise _Again(
                FileTransferError(
                    f"{place}: the file store could not be reached.",
                    link.path,
                    link.place,
                    again=True,
                )
            )
        if status in REFUSED:
            raise _refused(link, 1)
        if status == 412:
            # The link does not let its file be replaced, and is signed for the
            # size and the SHA-256: the store has this file already. It counts as
            # sent.
            return link.size, link.sha256
        if status is None or not 200 <= status < 300:
            error = FileTransferError(
                f"{place}: the file store answered HTTP {status}.",
                link.path,
                link.place,
                status,
                again=status in AGAIN,
            )
            if status in AGAIN:
                raise _Again(error)
            raise error
        if not body.whole:
            # A guard that no way of the SDK itself reaches now: an answer of 2xx
            # comes only after the body was read to its end, and an answer of
            # 2xx read after the body broke off ends above as an error that
            # says the store could not be reached. An opener given by a caller
            # may answer that the file was taken without reading the body. The
            # file then does not count as sent.
            raise FileTransferError(
                f"{place}: the file store answered HTTP {status} before the whole file was sent.",
                link.path,
                link.place,
                status,
            )
    return link.size, link.sha256


def compare_pages(pages: Sequence[bytes], accepted: Iterable[str], whole: bool = False) -> None:
    """Say whether the first pages of a folder, as it is now, are the pages the
    Controller accepted for a file set. A page agrees when the SHA-256 of its
    bytes is the hash the Controller accepted for it. The comparison makes no
    call: the hashes accepted are those `GetFileSetPages` answered. Pages the
    Controller did not accept yet are not compared: they are sent after. With
    `whole`, the folder must have as many pages as the set accepted and no page
    more: a set that is `ready` has every page of the folder it was sealed from.

    Raises [`errors.FileChangedError`]: The folder has fewer pages than were
        accepted, or a page differs; the error then names the first file of
        the first page that differs, as the folder holds it now. Nothing of
        the folder is sent to the file set then: send it as a new one. The
        text fits a page that another sender put into the file set too: what
        was compared says only that the folder is not the one of that page.
    """
    made = [manifest.page_hash(data) for data in pages]
    taken = tuple(accepted)
    again = "Send the folder again as a new file set."
    if len(made) < len(taken) or (whole and len(made) != len(taken)):
        raise FileChangedError(
            "The folder is not the one of every page the file set accepted: it has "
            f"{len(made)} page{'' if len(made) == 1 else 's'} now and the file set "
            f"accepted {len(taken)}. {again}"
        )
    for number, (was, is_now) in enumerate(zip(taken, made)):
        if was != is_now:
            [first, *_] = manifest.check_page(pages[number])
            raise FileChangedError(
                f"The folder is not the one of page {number} that the file set accepted: "
                f"{manifest.shown(first.path)} is the first file of that page in the "
                f"folder as it is now. {again}"
            )


TEMPORARY = ".nest-{ident}-{place}-{random}.part"
"""The name under which the file of a download is written until it has its real
name: the ID of its file set, its place in the set and 16 random hex letters.
Two calls on one folder never write one file, and a file that is not whole is
never named as the file."""

TEMPORARY_TRIES = 3
"""How many names of the form [`TEMPORARY`] are tried in a folder before the
file is not made: a name is taken by another call only by chance."""

NEW_FILE = 0o666
"""The rights asked for a file that is made: those the umask of the user leaves
of them, and no right to run it."""

_NEW_FILE_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_BINARY", 0)
)
"""How a file is made in a folder: it must not be there, and a link in its place
is not followed."""


@dataclass(frozen=True)
class _Written:
    """What [`_receive_file`] leaves in the folder of a file it read whole.

    Attributes:
        where (`str`): The folder of the path under the root, with `/` between
            its names; empty for the root itself.
        name (`str`): The name of the file in that folder, of the form

            [`TEMPORARY`].
        written (`tuple[int, int]`): The device and the inode of the file, as
            `fstat` told of it when its last byte was written.
    """

    where: str
    name: str
    written: tuple[int, int]


class _Unread(Exception):
    """The answer of the file store could not be read to its end: the
    connection broke, or the answer is not one of HTTP. Raised between the
    bytes that came; the text of the store is not kept."""


def _held(folder: int | str, name: str) -> Any:
    """Where the file `name` is in the open folder `folder`: the name alone,
    used with the handle of the folder, where handles can be used; else its
    path in the folder."""
    return name if isinstance(folder, int) else os.path.join(folder, name)


def _through(folder: int | str) -> dict[str, int]:
    """How a call on the file `name` of the open folder `folder` says where the
    file is: through the handle of the folder where handles can be used; by
    the path of the file elsewhere, and then with nothing."""
    return {"dir_fd": folder} if isinstance(folder, int) else {}


def _is_link(path: str) -> bool:
    """Whether a link or a junction is at `path`. A junction is a folder that
    leads to another folder, as on Windows, where the system does not count it
    as a link ([`os.path.isjunction`]). Asked by its path only, where no
    handle can be used: an open or a look by path may follow a link."""
    return os.path.islink(path) or os.path.isjunction(path)


def _folder_of(root: manifest.Root, where: str) -> int | str:
    """The folder at `where` under the folder `root`, open as
    [`manifest.open_folder`] opens one: by handle where handles can be used,
    else its path. The caller closes the handle.

    Raises:
        `NotADirectoryError`: A folder of the way is a link, a junction or is
            not a folder; the text names it by its path under the root.
    """
    # A junction is a folder to the system, so it is refused here, before the
    # folder of the way is opened, made, swept or written in by path.
    parts = where.split("/") if where else []
    for depth in range(1, len(parts) + 1):
        told = "/".join(parts[:depth])
        if os.path.isjunction(os.path.join(os.fspath(root), *parts[:depth])):
            raise NotADirectoryError(
                errno.ENOTDIR,
                f"The folder {manifest.shown(told)} is a junction, which is not followed.",
                os.path.join(root.given, told),
            )
    try:
        return manifest.open_folder(root, where)
    except manifest.ManifestRefused as refused:
        # The words of the manifest are those of a send. In a download the link
        # is not followed, and the path in the folder is on the error, once.
        said = str(refused).replace(", which is not sent.", ", which is not followed.")
        raise NotADirectoryError(errno.ENOTDIR, said, os.path.join(root.given, where)) from None


def _removed(folder: int | str, name: str) -> None:
    """Takes the file of `name` out of the folder `folder` after an error: the
    error that is raised is the one of the download, and one that comes from
    the system on the way out is not put over it."""
    with contextlib.suppress(OSError):
        os.unlink(_held(folder, name), **_through(folder))


def _placed(error: OSError, where: str) -> OSError:
    """The error of the system with the path in the folder on it. A call made
    through the handle of a folder names only the last part of a path or the
    temporary name of a file, and the system puts that name on its error; the
    path of that name in the folder `where`, as the folder was given, is put
    on the error in its place, as on the other errors of a download. A name
    with a separator in it is a path already, and an error that names nothing,
    as one of a write, is left as it is."""
    for attribute in ("filename", "filename2"):
        named = getattr(error, attribute)
        if named is not None and os.sep not in named:
            setattr(error, attribute, os.path.join(where, named))
    return error


def _created(folder: int | str, ident: str, place: int) -> tuple[str, int]:
    """A file made in the open folder `folder` under a name of the form
    [`TEMPORARY`] that was free, and its open handle. The caller writes through
    the handle, closes it and gives the file its real name.

    Raises `FileExistsError` when every name tried is taken."""
    for _ in range(TEMPORARY_TRIES):
        name = TEMPORARY.format(ident=ident, place=place, random=secrets.token_hex(8))
        try:
            return name, os.open(_held(folder, name), _NEW_FILE_FLAGS, NEW_FILE, **_through(folder))
        except FileExistsError:
            continue
    raise FileExistsError(errno.EEXIST, "Every temporary name tried is taken.", name)


def _write(out: int, block: bytes) -> None:
    """Writes all of `block` to the open file `out`."""
    while block:
        block = block[os.write(out, block) :]


def _receive(
    answer: IO[bytes], out: int, link: FileLink, ident: str, stop: Callable[[], bool] | None
) -> None:
    """Reads the answer of the store into the open file `out` and checks that
    it is the file of `link`: as many bytes as its size, with its SHA-256. At

    most the size of the file is written: one byte more is asked for than is
    left, and when the store sends it, its file is longer than the one of the
    link. When `stop` says so, the reading stops between two of its reads.

    Raises:
        `_Again`: The answer is shorter than the size of the file; a next try
            may read the file whole.
        [`errors.FileTransferError`]: The answer is longer than the size of
            the file or of another SHA-256.
        `_Unread`: The answer could not be read to its end.
        `_Stopped`: When `stop` says so.
        `OSError`: The file could not be written.
    """

    def came() -> bytes:
        """The next block of the answer, or `_Unread` when it cannot be read."""
        try:
            return answer.read(min(BLOCK, left + 1))
        except http.client.HTTPException, OSError:
            raise _Unread from None

    whole = hashlib.sha256()
    left = link.size
    while True:
        if stop is not None and stop():
            raise _Stopped
        block = came()
        if not block:
            break
        if len(block) > left:
            raise _received(
                link, ident, "the file store sent more bytes than the size of the file."
            )
        whole.update(block)
        _write(out, block)
        left -= len(block)
    if left:
        raise _Again(
            _received(
                link,
                ident,
                f"the file store sent {left} bytes fewer than the size of the file.",
                again=True,
            )
        )
    if whole.hexdigest() != link.sha256:
        raise _received(
            link, ident, "the bytes the file store sent have another SHA-256 than the file."
        )


def _received(
    link: FileLink, ident: str, text: str, status: int | None = None, *, again: bool = False
) -> FileTransferError:
    """The error of a file that could not be read from the store: it names the
    file and its place, says what the store did, and never holds the link or a
    text of the store. The ID of the file set and structured retryability are on it."""
    error = FileTransferError(
        f"The file {manifest.shown(link.path)} (at place {link.place}) could not be "
        f"received: {text}",
        link.path,
        link.place,
        status,
        again=again or status in AGAIN,
    )
    error.file_set_id = ident
    return error


def _no_room_at(path: str, place: int, ident: str, root: manifest.Root) -> FileTransferError:
    """The structured error of a file or its folder that has no room left."""
    error = FileTransferError(
        f"The file {manifest.shown(path)} (at place {place}) could not be "
        f"received: the folder {manifest.shown(root.given)} has no space left.",
        path,
        place,
        again=True,
    )
    error.file_set_id = ident
    return error


def _no_room(link: FileLink, ident: str, root: manifest.Root) -> FileTransferError:
    """The error of a file whose bytes could not be written for want of room in
    the folder: it names the file and the folder as it was given, and the ID
    of the file set is on it. The temporary file is taken away before it is
    raised."""
    return _no_room_at(link.path, link.place, ident, root)


def _answered(link: FileLink, ident: str, out: int, opener, stop) -> None:
    """Asks the store for the file of `link` and reads its answer into the open
    file `out`, through [`_receive`]. The link is asked for as it is, with no
    change of its bytes: the request says that no compression is wanted.

    Raises:
        [`errors.FileSetBusyError`]: The store refused the link, as it answers
            [`REFUSED`]. The file waits for a new round with a new link.
        [`errors.FileTransferError`]: No request was made for the link, as
            it is not one of HTTP or HTTPS, has no host, a port that is no
            number, or a space or a character of control; the store answered
            another status than one that takes the file or one of [`AGAIN`],
            could not be
            reached, or its answer could not be read to the end. No error
            keeps the link: the errors are made outside the blocks that handle
            an error of `urllib`, which would be the context of an error made
            in them and holds it.
        `_Again`: The store could not be reached or timed out, the connection
            broke, the answer was shorter than the size of the file, or the
            store answered with one of [`AGAIN`]. The error of the try is on
            it.
    """
    ask = opener if opener is not None else _opener()
    if _no_request(link.url):
        raise _received(
            link, ident, "its link is one that no request can be made for, so no request was made."
        )
    # Made here: a link that urllib refuses raises ValueError, with the link
    # in the text of that error.
    request = urllib.request.Request(
        link.url, headers={"Accept-Encoding": "identity"}, method="GET"
    )
    answer: IO[bytes] | None = None
    status, failed, again, unread, refused = None, False, False, False, False
    try:
        answer = ask.open(request, timeout=SEND_SECONDS)
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
    except http.client.InvalidURL:
        # `http.client` refuses the link before it sends anything.
        refused = True
    except http.client.HTTPException:
        again = True
    except ValueError as error:
        # A link that `urllib` refuses, before any request was made. An error
        # of `ssl` is a `ValueError` too: it is one of the store, as in a send.
        failed, refused = isinstance(error, OSError), not isinstance(error, OSError)
    except OSError as error:
        failed, again = _certificate(error), not _certificate(error)
    # The errors are made here and not in the blocks above, as in `_send_file`.
    if refused:
        raise _received(
            link, ident, "its link is one that no request can be made for, so no request was made."
        )
    if failed:
        raise _received(link, ident, "the file store could not be reached.")
    if again:
        raise _Again(_received(link, ident, "the file store could not be reached.", again=True))
    if answer is not None:
        with answer:
            status = answer.status
            if 200 <= status < 300:
                try:
                    _receive(answer, out, link, ident, stop)
                except _Unread:
                    unread = True
    if unread:
        raise _Again(
            _received(link, ident, "the answer of the file store could not be read.", again=True)
        )
    if status is None or not 200 <= status < 300:
        if status in REFUSED:
            raise _refused(link, 1, ident)
        error = _received(link, ident, f"the file store answered HTTP {status}.", status)
        if status in AGAIN:
            raise _Again(error)
        raise error


def _receive_file(
    link: FileLink,
    entries: Sequence[manifest.Entry],
    root: manifest.Root,
    ident: str,
    *,
    opener: OpenerDirector | None = None,
    stop: Callable[[], bool] | None = None,
) -> _Written:
    """One try to read the file of `link`, a download link of the file set
    `ident`, into a file made in the folder of its path under the folder
    `root` ([`TEMPORARY`]), and say where that file is and which file it is.
    The caller that makes more tries calls this again with the same link: each
    try makes a new temporary file, and the one of the try before is removed
    before, with any other ending. An old temporary file that cannot be taken
    out is left where it is, and the sweep of a later call on the folder
    takes it out ([`sweep_folders`]). Nothing is written under the real name
    of the file: that is the work of the step after, which also
    gives the file its name or takes it for one that is the same file.

    The link is one of the list of the files ([`checked`]): by its place, its path,
    its size and its SHA-256. The answer of the store is read as it
    is, with no compression asked for, in waits like those of a send. At most
    the size of the file is written and its SHA-256 is made while they are.

    Args:
        link: The download link of the file.
        entries: The files of the page as the store has them, by place.
        root: The folder under which the files of the set are written.
        ident: The ID of the file set, for the name of the file and its errors.
        opener: The opener that asks for the link; the one of the SDK else.
        stop: Says between two reads whether the reading should stop.

    Returns:
        What was left in the folder: where, under which name, and which file.

    Raises:
        `_Again`: The store could not be reached or timed out, the connection
            broke, the answer was shorter than the size of the file, or the
            store answered with one of [`AGAIN`]. A next try may read the
            file whole; the error of the try is on it.
        [`errors.FileSetBusyError`]: The store refused the link ([`REFUSED`]),
            as it does to one that ran out. The file waits for a new round
            with a new link.
        [`errors.FileTransferError`]: The link is not one of the list, the
            store answered another status than one that takes the file or one
            of [`AGAIN`], could not be reached, or its answer could not be
            read; or the answer is longer than the size of the file or of
            another SHA-256.
        `_Stopped`: `stop` said so.
        [`errors.FileTransferError`]: The folder of the path has no room
            left for the file, as the system says with `ENOSPC` or `EDQUOT`
            when its temporary file is made, written or closed: the folder is
            named with the file.
        `OSError`: The folder of the path could not be opened, or the file
            could not be made in it or written for another reason; where the
            system named only the temporary name, the path in the folder is on it.
        `KeyboardInterrupt`: The user ended the reading.

    In each of these endings the file made in the folder is removed again.
    """
    checked(link, entries)
    where = link.path.rpartition("/")[0]
    folder = _folder_of(root, where)
    try:
        try:
            name, out = _created(folder, ident, link.place)
        except FileExistsError:
            raise _received(link, ident, "no temporary name was free in the folder of its path.")
        except OSError as error:
            if error.errno in NO_ROOM:
                raise _no_room(link, ident, root) from None
            raise _placed(error, os.path.join(root.given, where)) from None
        try:
            _answered(link, ident, out, opener, stop)
            after = os.fstat(out)
        except BaseException as error:
            # A close error replaces only an error whose try could be repeated;
            # a terminal error or an interruption stays the one that is raised.
            # The file is still taken out, and the handle is not closed twice.
            close_error = None
            try:
                os.close(out)
            except OSError as error_of_close:
                if isinstance(error, _Again):
                    close_error = error_of_close
            _removed(folder, name)
            if close_error is not None:
                if close_error.errno in NO_ROOM:
                    raise _no_room(link, ident, root) from None
                raise close_error from None
            if isinstance(error, OSError) and error.errno in NO_ROOM:
                raise _no_room(link, ident, root) from None
            raise
        try:
            os.close(out)
        except OSError as error:
            # The close lets the handle go even where it fails, and another
            # file of the download may have taken the handle since: it is not
            # closed a second time.
            _removed(folder, name)
            if error.errno in NO_ROOM:
                raise _no_room(link, ident, root) from None
            raise
        return _Written(where, name, (after.st_dev, after.st_ino))
    finally:
        if isinstance(folder, int):
            os.close(folder)


DAY = 24 * 60 * 60
"""How old the temporary file of an earlier call must be before a call on the
folder of it, for the same file set, takes it out: no call keeps one so long."""

NO_MORE_FILES = frozenset({errno.EMFILE, errno.ENFILE})
"""The errors of the system that say that the process, or the system, has no
room for one more open file."""

NO_ROOM = frozenset({errno.ENOSPC, getattr(errno, "EDQUOT", None)} - {None})
"""What the system says where a file cannot be written for want of room: the
device is full, or the quota of the user is. It is said at a write, and by
some systems at the close of the file only."""

_NO_LINK = frozenset({errno.EPERM, errno.EACCES, errno.EINVAL, errno.ENOSYS, errno.ENOTSUP})
"""What the system says where it cannot make a link between two names of one
folder: there the real name is looked at and the temporary file is renamed."""

_OLD = re.compile(r"\.nest-(?P<ident>[0-9a-f-]{36})-(?P<place>[0-9]+)-[0-9a-f]{16}\.part")
"""The form of the name of a temporary file ([`TEMPORARY`]), with the ID of the
file set and the place of the file in it."""


def _now() -> float:
    """The clock that reads how old a temporary file of an earlier call is. A
    test steps it."""
    return time.time()


def _swept(folder: int | str, ident: str) -> None:
    """Takes out of the open folder `folder` the temporary files of the file set
    `ident` that an earlier call left there, when they are more than a day old.
    A temporary file of another file set, a file of another form, a link or a
    folder with such a name is left as it is, and so is one that cannot be
    taken out."""
    try:
        with os.scandir(folder) as listing:
            for entry in listing:
                found = _OLD.fullmatch(entry.name)
                if found is None or found["ident"] != ident:
                    continue
                try:
                    said = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(said.st_mode) and _now() - said.st_mtime > DAY:
                    with contextlib.suppress(OSError):
                        os.unlink(_held(folder, entry.name), **_through(folder))
    except OSError:
        pass


def sweep_folders(root: manifest.Root, entries: Sequence[manifest.Entry], ident: str) -> None:
    """Takes out of every folder of the paths of `entries` under the folder
    `root`, once for each folder and before the first file is read, the
    temporary files of the file set `ident` that an earlier call left there
    and that are more than a day old ([`_swept`]). The folder `root` itself
    is one of them when the set has a file in it.

    Raises:
        `NotADirectoryError`: A folder of the way is a link or is not a
            folder; the text names it by its path under the root.
        `OSError`: A folder cannot be opened or listed.
    """
    where_all = sorted({entry.path.rpartition("/")[0] for entry in entries})
    for where in where_all:
        folder = _folder_of(root, where)
        try:
            _swept(folder, ident)
        finally:
            if isinstance(folder, int):
                os.close(folder)


def own_temporary(path: str, ident: str) -> str | None:
    """The first part of `path` that has the form of a temporary file
    ([`TEMPORARY`]) of the file set `ident` itself, or `None` when no part
    does."""
    for part in path.split("/"):
        found = _OLD.fullmatch(part)
        if found is not None and found["ident"] == ident:
            return part
    return None


def refuse_own_temporary(entries: Sequence[manifest.Entry], ident: str) -> None:
    """Before the first folder or file of a download of the file set `ident` is
    made, ends it when a part of a path of `entries` has the form of a
    temporary file of this file set itself ([`own_temporary`]). A file
    written under such a name would be taken out by the sweep of a later
    download as one that an earlier call left.

    Raises:
        [`errors.FileTransferError`]: The first such path, in the order of the
            files; the part is named.
    """
    for place, entry in enumerate(entries):
        part = own_temporary(entry.path, ident)
        if part is not None:
            raise FileTransferError(
                f"The path {manifest.shown(entry.path)} (at place {place}) has the name "
                f"{manifest.shown(part)}, which is the form of a temporary file of this "
                "file set: a later download would take a file under it out as one that an "
                "earlier call left. Nothing was written.",
                entry.path,
                place,
            )


def _exists(root: manifest.Root, relative: str, what: str) -> FileExistsError:
    """The error that ends the download before anything of the user is written
    over: something is at `relative` under the folder `root` that is not the
    file of the file set. The path in the folder is on the error and is in its
    text once, as the name of the file: the rest of the text says what is
    there (`what`, a text that ends without a dot)."""
    told = os.path.join(root.given, relative)
    return FileExistsError(errno.EEXIST, what, told)


def _same(folder: int | str, name: str, entry: manifest.Entry) -> bool | None:
    """Whether the file `name` of the open folder `folder` is a regular file
    with the size and the SHA-256 of `entry`: then it is the same file, and
    `True` is the answer. A link or a folder in its place, or a file of another
    size or of another SHA-256, answers `None`; no file there answers `False`.
    The file is opened without following a link and without waiting for one,
    and no more than the size of `entry` and one byte are read from it: the
    byte more says that the file is longer than its size.

    Raises:
        `OSError`: The file cannot be opened because the process has too many
            open files ([`NO_MORE_FILES`]); it is then not said to be another
            file.
    """
    try:
        handle = os.open(_held(folder, name), manifest._FILE_FLAGS, **_through(folder))
    except FileNotFoundError:
        return False
    except OSError as error:
        if error.errno in NO_MORE_FILES:
            raise
        return None
    before = os.fstat(handle)
    if not stat.S_ISREG(before.st_mode) or before.st_size != entry.size:
        os.close(handle)
        return None
    with os.fdopen(handle, "rb") as held:
        whole, left = hashlib.sha256(), entry.size
        while left >= 0:
            chunk = held.read(min(BLOCK, left + 1))
            if not chunk:
                break
            left -= len(chunk)
            whole.update(chunk)
    return True if left == 0 and whole.hexdigest() == entry.sha256 else None


def _kept_if_same(root: manifest.Root, folder: int | str, relative: str, entry) -> bool:
    """[`_same`] for the file at `relative` under the folder `root`, with the
    name `entry` says; `None` ends with [`_exists`]."""
    name = relative.rpartition("/")[2]
    if not isinstance(folder, int) and _is_link(os.path.join(folder, name)):
        # By path an open may follow a link, as where the system has no flag
        # to refuse one: the link is refused before the file is read.
        raise _exists(root, relative, "A link or a junction is in its place")
    same = _same(folder, relative.rpartition("/")[2], entry)
    if same is None:
        raise _exists(root, relative, "It is not the same file as the one of the file set")
    return same


def files_there(root: manifest.Root, entries: Sequence[manifest.Entry]) -> set[int]:
    """The places of the files of `entries` that are under the folder `root`
    already, as the same files: regular files of their size and their
    SHA-256. They are kept and are to be counted as done.

    A link or a folder in the place of a file, or a file of another size or of
    another SHA-256, raises `FileExistsError` with the path of the file in the
    folder: nothing of the user is written over or taken out. Call it before
    the first byte of a download is written, after [`make_folders`] made the
    folders of the paths.

    Raises:
        `OSError`: The file that is there cannot be opened, as where the
            process has no handle left ([`NO_MORE_FILES`]); the path in
            the folder is on it.
    """
    same: set[int] = set()
    for place, entry in enumerate(entries):
        folder = _folder_of(root, entry.path.rpartition("/")[0])
        try:
            if _kept_if_same(root, folder, entry.path, entry):
                same.add(place)
        except OSError as error:
            raise _placed(error, os.path.join(root.given, entry.path.rpartition("/")[0])) from None
        finally:
            if isinstance(folder, int):
                os.close(folder)
    return same


def _folder_made(root: manifest.Root, above: str, part: str, relative: str) -> None:
    """Makes the folder `part` in the open folder at `above` under `root` when
    it is not there, through the handle of the folder above it, and opens it
    without following a link to see that it is a folder.

    Raises:
        `NotADirectoryError`: A file, a link or a junction is in the place of
            the folder;
            the path in the folder is on the error, once, as the name of the
            file. Where no folder can be opened and another call made the
            folder first, it is looked at again the same way, without
            following a link.
        `OSError`: The folder cannot be made or opened; where the system named
            only its name, the path in the folder is on it.
    """
    folder = _folder_of(root, above)
    told = os.path.join(root.given, relative)
    said = "A file, a link or a junction is there where a folder of a path is wanted"
    try:
        if not isinstance(folder, int):
            # By path, as where no folder can be opened: what is at the path
            # is asked of the system without following a link.
            placed = os.path.join(folder, part)
            if os.path.isjunction(placed):
                said = (
                    f"The folder {manifest.shown(relative)} is a junction, which is not followed."
                )
                raise NotADirectoryError(errno.ENOTDIR, said, told)
            try:
                found = os.stat(placed, follow_symlinks=False)
            except FileNotFoundError:
                try:
                    os.mkdir(placed, 0o777)
                except FileExistsError:
                    # Another download was first to make the folder.
                    pass
                # Looked at again without following a link: what the other
                # call put there is not known.
                found = os.stat(placed, follow_symlinks=False)
            if not stat.S_ISDIR(found.st_mode):
                raise NotADirectoryError(errno.ENOTDIR, said, told)
            return
        try:
            below = os.open(part, manifest._DIR_FLAGS, dir_fd=folder)
        except FileNotFoundError:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o777, dir_fd=folder)
            below = os.open(part, manifest._DIR_FLAGS, dir_fd=folder)
        os.close(below)
    except OSError as error:
        if error.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise _placed(error, os.path.join(root.given, above)) from None
        raise NotADirectoryError(errno.ENOTDIR, said, told) from None
    finally:
        if isinstance(folder, int):
            os.close(folder)


def make_folders(
    root: manifest.Root, entries: Sequence[manifest.Entry], *, _ident: str | None = None
) -> None:
    """Makes the folders under the folder `root` that the paths of `entries`
    need and that are not there yet. Each is made through the handle of the
    folder above it, where handles can be used, and no link is followed: a
    link is never taken for the folder it points to. A folder that is there
    is kept.

    Raises:
        `NotADirectoryError`: A file or a link is in the place of a folder
            of a path; the path in the folder is named.
        [`errors.FileTransferError`]: With `_ident`, `ENOSPC` or `EDQUOT`
            says that a folder of the path has no room left.
        `OSError`: The folder `root` cannot be opened, or a folder cannot be
            made in it for another reason.
    """
    made: set[str] = set()
    for place, entry in enumerate(entries):
        parts = entry.path.split("/")[:-1]
        for depth, part in enumerate(parts, start=1):
            relative = "/".join(parts[:depth])
            if relative not in made:
                try:
                    _folder_made(root, "/".join(parts[: depth - 1]), part, relative)
                except OSError as error:
                    if _ident is not None and error.errno in NO_ROOM:
                        raise _no_room_at(entry.path, place, _ident, root) from None
                    raise
                made.add(relative)


def _linked(folder: int | str, source: str, target: str) -> None:
    """Makes `target` a second name of the file `source` in the open folder
    `folder`: the file that `source` names is not replaced."""
    giving = _through(folder)
    os.link(
        _held(folder, source),
        _held(folder, target),
        src_dir_fd=giving.get("dir_fd"),
        dst_dir_fd=giving.get("dir_fd"),
    )


def keep_file(link: FileLink, written: _Written, root: manifest.Root, ident: str) -> bool:
    """Gives the file that [`_receive_file`] left as `written` the real name of
    the file of `link`, in the folder of its path under `root`: `True` when the
    file was put under its name, and `False` when the same file was there
    already and is kept. The temporary file is removed in both cases, and in
    each ending with an error, when it is still the file that was written.
    After a rename that worked, the temporary name is no longer the name of
    this call: a file that appears under it is left as it is.

    The temporary file is opened again first, through the handle of its folder
    and without following a link, and `fstat` shows that it is still the file
    that was written. Then it is given its real name with a link. Where the
    system cannot make a link, the real name is looked at first and the
    temporary file is renamed when nothing is there: a file that appears there
    between the two is replaced.

    Raises:
        `FileExistsError`: A file that is not the same, a link or a folder is
            in the place of the file; the path in the folder is on it.
        [`errors.FileTransferError`]: The temporary file is no longer the file
            that was written, or the folder has no room left to give it its
            final name (`ENOSPC` or `EDQUOT`).
        `OSError`: The folder of the path cannot be opened, or the system
            refuses the name for another reason; the path in the folder is on it.
    """
    entry = manifest.Entry(link.path, link.size, link.sha256)
    name = link.path.rpartition("/")[2]
    folder = _folder_of(root, written.where)
    renamed = False
    try:
        _still_written(link, written, folder, ident)
        try:
            try:
                _linked(folder, written.name, name)
            except OSError as error:
                if error.errno in (errno.EEXIST, errno.EISDIR):
                    if not _kept_if_same(root, folder, link.path, entry):
                        raise _exists(root, link.path, "Another file is there already") from None
                    return False
                if error.errno not in _NO_LINK:
                    raise
                if _kept_if_same(root, folder, link.path, entry):
                    return False
                giving = _through(folder)
                os.rename(
                    _held(folder, written.name),
                    _held(folder, name),
                    src_dir_fd=giving.get("dir_fd"),
                    dst_dir_fd=giving.get("dir_fd"),
                )
                renamed = True
            return True
        except OSError as error:
            if error.errno in NO_ROOM:
                raise _no_room(link, ident, root) from None
            raise _placed(error, os.path.join(root.given, written.where)) from None
        finally:
            if not renamed:
                _removed(folder, written.name)
    finally:
        if isinstance(folder, int):
            os.close(folder)


def _still_written(link: FileLink, written: _Written, folder: int | str, ident: str) -> None:
    """Shows, before the file `written` is given its real name, that the file
    of its temporary name is still the one that was written: it is opened
    again through the handle of its folder, without following a link, and
    `fstat` gives the same device and the same inode. The file is not removed
    when it is not, as it is then not the file of this call."""
    if not isinstance(folder, int) and _is_link(os.path.join(folder, written.name)):
        raise _received(link, ident, "the temporary file made for it is a link or a junction.")
    try:
        again = os.open(_held(folder, written.name), manifest._FILE_FLAGS, **_through(folder))
    except OSError as error:
        raise _received(
            link, ident, "the temporary file made for it could not be opened again."
        ) from error
    with os.fdopen(again, "rb") as held:
        found = os.fstat(held.fileno())
    if (found.st_dev, found.st_ino) != written.written:
        raise _received(
            link, ident, "the temporary file made for it is no longer the file that was written."
        )


def held_names(root: manifest.Root, entries: Sequence[manifest.Entry]) -> None:
    """Shows that the system can hold the name of every path of `entries`
    under the folder `root`, where the folders of the paths are there
    ([`make_folders`]) and nothing is written yet: the name of each file is
    looked at in its folder, through the handle of it where handles can be
    used, without following a link.

    Raises:
        [`errors.FileTransferError`]: The system cannot hold the name of a
            path, as one that is too long for it. The first such path in the
            order of the files is named.
        `FileExistsError`: A link is in the place of a file.
    """
    for place, entry in enumerate(entries):
        above, _, name = entry.path.rpartition("/")
        folder = _folder_of(root, above)
        try:
            os.stat(_held(folder, name), follow_symlinks=False, **_through(folder))
        except FileNotFoundError:
            continue
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise _exists(root, entry.path, "A link is in its place") from None
            reason = error.strerror or type(error).__name__
            raise FileTransferError(
                f"The path {manifest.shown(entry.path)} cannot be held by this system: "
                f"{reason[0].lower() + reason[1:]}. Nothing was written.",
                entry.path,
                place,
            ) from None
        finally:
            if isinstance(folder, int):
                os.close(folder)


def _by_cases(entries: Sequence[manifest.Entry]) -> dict[str, tuple[int, str, str]]:
    """For each folder that holds two paths of `entries` which differ by case
    only, the place of the first file and the two paths: the key is the path
    of that folder in the folder of the download (an empty text for paths
    that differ in their first part). Two paths differ by case only when they
    are the same after case folding ([`str.casefold`]) and are not the same
    text, as `A/x` and `a/y`, or `eins/ß` and `EINS/ss`. The path of a file
    is compared with the path of every other file in its folder, and the path
    of each folder of the way to it with every other such path in the same
    folder: `A/x` and `a/y` differ in the root, `A/x` and `A/X` in the folder
    `A`. The place is that of the first file whose path holds the first of
    the two."""
    pairs: dict[str, tuple[int, str, str]] = {}
    firsts: dict[tuple[str, str], tuple[int, str]] = {}
    for place, entry in enumerate(entries):
        parts = entry.path.split("/")
        for depth in range(1, len(parts) + 1):
            path = "/".join(parts[:depth])
            folder = "/".join(parts[: depth - 1])
            first = firsts.setdefault((folder, path.casefold()), (place, path))
            if first[1] != path:
                pairs.setdefault(folder, (first[0], first[1], path))
    return pairs


def _untried(first: str, second: str, place: int) -> FileTransferError:
    """The error that ends the download where the try of two paths that differ
    by case only cannot be made, because a file is there already under the
    name of the try: that file is not named as taken out, and nothing was
    written."""
    return FileTransferError(
        f"The paths {manifest.shown(first)} and {manifest.shown(second)} differ by case only, "
        "and whether this folder tells them apart could not be tried: a file is there already "
        "under a name of the try. Nothing was written.",
        first,
        place,
    )


def case_apart(root: manifest.Root, ident: str, entries: Sequence[manifest.Entry]) -> None:
    """Shows that each folder of the ways of the paths of the files of
    `entries` tells apart the paths that differ by case only, where nothing is
    written yet: those of the files and those of the folders of their ways.
    Two such paths are refused only where the folder that holds them really
    cannot tell them apart: it is tried once for each such folder, before any
    file of the set is written, with a file made in that folder under a name
    of the form [`TEMPORARY`] written with small letters and asked for again
    with capital letters. A file the try made is removed after it; a file
    that is there under such a name already is left as it is, and the try is
    not made. The folders of the ways are made before, by [`make_folders`].

    Raises:
        [`errors.FileTransferError`]: Two paths of the set, of files or of
            folders of their ways, differ by case only and the folder that
            holds them does not tell them apart, or the try could not be made
            there. The first of the two paths is named, and nothing was
            written.
        `OSError`: A folder cannot be opened, or no file can be made in it.
    """
    for where, (place, first, second) in _by_cases(entries).items():
        _tried(root, where, ident, place, first, second)


def _tried(
    root: manifest.Root, where: str, ident: str, place: int, first: str, second: str
) -> None:
    """Makes the try of two paths which differ by case only once, in the
    folder at the path `where` in the folder of the download. Raises
    [`errors.FileTransferError`] where that folder does not tell the two
    names apart, and where a file is there already under a name of the try,
    which is left as it is."""
    random = secrets.token_hex(8)
    while not set(random) & set("abcdef"):
        random = secrets.token_hex(8)
    small = TEMPORARY.format(ident=ident, place=0, random=random)
    capital = TEMPORARY.format(ident=ident, place=0, random=random).upper()
    folder = _folder_of(root, where)
    # Only a file this call made is taken out at the end. One that was there
    # under such a name already is left as it is, and the download does not
    # go on with it.
    made: list[str] = []
    try:
        try:
            handle = os.open(_held(folder, small), _NEW_FILE_FLAGS, NEW_FILE, **_through(folder))
        except FileExistsError:
            raise _untried(first, second, place) from None
        made.append(small)
        os.close(handle)
        try:
            again = os.open(_held(folder, capital), _NEW_FILE_FLAGS, NEW_FILE, **_through(folder))
        except FileExistsError:
            raise FileTransferError(
                f"The paths {manifest.shown(first)} and {manifest.shown(second)} differ by "
                "case only, and this folder does not tell them apart. Nothing was written.",
                first,
                place,
            ) from None
        made.append(capital)
        os.close(again)
    except OSError as error:
        raise _placed(error, root.given if not where else os.path.join(root.given, where)) from None
    finally:
        for name in made:
            _removed(folder, name)
        if isinstance(folder, int):
            os.close(folder)


def free_bytes(root: manifest.Root) -> int | None:
    """How many bytes the system says may still be written in the folder
    `root`, through its handle where one is open, else by its path. `None`
    when the system says nothing, as where it has no such number: the
    download then goes on. A quota that gives less room than this number is
    not seen here."""
    try:
        found = os.fstatvfs(root.handle) if root.handle is not None else os.statvfs(root.path)
    except AttributeError, OSError, TypeError:
        return None
    return found.f_bavail * found.f_frsize


def check_space(root: manifest.Root, wanted: int) -> None:
    """Ends a download before its first byte when the folder `root` has less
    room free than the `wanted` bytes of the files still to download, where
    the system says how much is free ([`free_bytes`]).

    Raises [`errors.FileTransferError`]: It names the folder as it was given
        and both numbers; no file is named. Nothing was written."""
    free = free_bytes(root)
    if free is not None and free < wanted:
        raise FileTransferError(
            f"The folder {manifest.shown(root.given)} has {_size_text(free)} free, and the "
            f"files still to download are {_size_text(wanted)}. Nothing was written.",
            None,
            None,
            again=True,
        )


def tell_download_stopped(ident: str, *, command: str | None = None) -> None:
    """Write one line to `sys.stderr` when Ctrl+C ends the download of the
    file set `ident`: how the download is taken up again."""
    if command is None:
        _tell(
            f"nest: the download of the file set {ident} stopped before it ended. Take it "
            f'up again with nest.download_files("{ident}", the same folder): '
            "the files that are whole are kept."
        )
    else:
        _tell(
            f"nest: the download of the file set {ident} stopped before it ended. "
            "The files that are whole are kept. Take it up again as follows"
        )
        _tell(command)
