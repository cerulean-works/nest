"""
File sets of #527, part 4a: the rules of the file store for the files of one set.

[`FileSetObjects`] takes a client of the bucket ([`files.FileBucketClient`]) and
knows no database. The service ([`authz.FileSetService`]) checks the rights and
the locks, and records the events; this module writes and reads the objects:

- a page of the manifest, at `sets/<ID>/pages/<number>-<sha256>`. The Controller
  writes it itself, outside any transaction, before the row of the page is
  accepted;
- a file, at `sets/<ID>/files/<place>`. The user's machine sends it through a
  link that is signed for that key, its size and its SHA-256. The Controller
  never reads a file;
- the listing of these objects at a seal, compared with the pages.

The Commander ruled on PR 4a-2 of #527: the error of a failed check "says what is
wrong, how many files it concerns, and the first few by their place in the set,
never the whole list; `missing` gives the rest. It holds no key and no bucket
name." And: "If a page in the bucket isn't the page that was accepted, or there is an
object the manifest doesn't have, sending again doesn't help: the error then says to
delete the set and start a new one, and the Controller logs a warning with the ID of
the set." The warning holds that ID and nothing else.

The errors say what went wrong and never a bucket name, a key, a path or a link.
"""

from __future__ import annotations

import threading
import traceback
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from . import manifest
from ._logging import get_logger
from .files import StoreFailed

logger = get_logger(__name__)

__all__ = [
    "FIRST_PLACES",
    "LARGEST_FILE_BYTES",
    "FileSetBusyError",
    "FileSetFilesError",
    "FileSetObjects",
    "FileSetStoreUnavailableError",
    "FileSetTooLargeError",
    "Link",
    "SealGate",
    "check_page",
]

LARGEST_FILE_BYTES = 64 * 1024 * 1024
"""The largest file a set takes until multipart comes (PR 5 of #527): 64 MiB. A
larger file has parts in the manifest, and a page that lists one is refused."""

_MIB = 1024 * 1024
FIRST_PLACES = 5
"""How many places a [`FileSetFilesError`] names: the first of those it concerns."""
_START_AGAIN = " Sending again does not help: delete the file set and start a new one."


class FileSetFilesError(ValueError):
    """The objects of a set in the store are not those of its pages. `reason` says
    which: `page` (a page read is not the page that was accepted, or the store
    has no object for a page that was accepted), `missing` (a file is not in the
    store), `size` (a file has another size than its record), `unknown` (an
    object is at a place the manifest does not list), `place` (an object is not
    at a place at all) or `manifest` (the pages break a rule that holds over all
    of them; `rule` says which kind). With files missing and a file of another
    size, or an object the manifest does not list, or one that is not at a
    place, the error is for that other fault: the set cannot be sealed, so
    nobody is told to send a file to it.

    The error says how many files it concerns (`count`) and the first of them by
    their place (`places`, at most [`FIRST_PLACES`]; `place` is the first, and for
    `page` the number of the page). For `place` the count is 1 and the text says
    "at least one": the listing stops at the first such key. For `manifest` no
    file is named and no path is either. It never holds the whole list, a key or
    a bucket name. `start_again` is true when sending again cannot help: the set
    is to be deleted and a new one started. At the check of a seal ([`check`])
    it is true for every reason but `missing`. The listing alone ([`listed`])
    refuses an object that is not at a place without it: no seal is asked
    there, so nothing is to be started again."""

    def __init__(
        self,
        reason: str,
        places: Sequence[int] = (),
        *,
        count: int | None = None,
        start_again: bool = False,
        rule: str | None = None,
    ):
        ordered = sorted(places)
        self.reason = reason
        self.places = tuple(ordered[:FIRST_PLACES])
        self.place = self.places[0] if self.places else 0
        self.count = len(ordered) if count is None else count
        self.start_again = start_again
        self.rule = rule
        super().__init__(
            _says(reason, ordered, self.count, rule) + (_START_AGAIN if start_again else "")
        )


class FileSetTooLargeError(ValueError):
    """A file of the page is over `LARGEST_FILE_BYTES`. Larger files come later."""

    def __init__(self):
        super().__init__(
            f"A file is over {LARGEST_FILE_BYTES // _MIB} MiB; larger files come later."
        )


class FileSetBusyError(Exception):
    """The check of another seal runs in this Controller. Ask again later."""

    def __init__(self):
        super().__init__("Another file set is being checked; try again later.")


class FileSetStoreUnavailableError(Exception):
    """The file store did not answer what was asked: it could not be reached,
    refused the call or answered a wrong way. No state changed. The text says
    what the error was and never a bucket name, a key or a link."""

    def __init__(self, described: str):
        super().__init__(f"The file store is not available now ({described}); try again later.")


def _at(places: list[int]) -> str:
    """The first places of a list, as a text: never more than [`FIRST_PLACES`]."""
    first = places[:FIRST_PLACES]
    if len(first) == 1:
        return f"at place {first[0]}"
    return f"at places {', '.join(map(str, first[:-1]))} and {first[-1]}"


_MANIFEST_RULES = {
    "pages": "it has more pages than a file set takes",
    "bytes": "its pages are together larger than a file set takes",
    "page_number": "a page stands where another page is due",
    "path_order": "the paths are not in order over its pages, or one is in it twice",
    "files": "it has more files than a file set takes",
    "no_page": "it has no page",
    "empty_page": "a page with no record stands with other pages",
    "normalization": (
        "two paths are the same after Unicode normalization, or one path is "
        "both a file and a folder"
    ),
    "form": "a page is not in the form the Controller accepts",
}
"""The kinds of rule a manifest can break over its pages, as the error names them
to a caller: one for each rule of [`manifest.check_manifest`], and one for a
page alone. None names a path."""


def _says(reason: str, places: list[int], count: int, rule: str | None = None) -> str:
    """What a [`FileSetFilesError`] says: the fault, how many files or objects it
    concerns and the first of them by their place."""
    one = count == 1
    if reason == "page":
        return f"Page {places[0]} in the file store is not the page that was accepted."
    if reason == "place":
        # The listing stops at the first key of another form: there may be more.
        return "The file store holds at least one object of the file set that is not at a place."
    if reason == "manifest":
        return (
            "The manifest of the file set breaks a rule over its pages: "
            f"{_MANIFEST_RULES[rule or 'form']}."
        )
    said = {
        "missing": (
            f"{_counted('file', count).capitalize()} of the manifest "
            f"{'is' if one else 'are'} not in the file store: {_at(places)}. "
            f"Send {'it' if one else 'them'} and ask for the seal again; the list of "
            "the files missing gives the rest."
        ),
        "size": (
            f"{_counted('file', count).capitalize()} in the file store "
            f"{'has' if one else 'have'} another size than {'its' if one else 'their'} "
            f"record: {_at(places)}."
        ),
        "unknown": (
            f"{_counted('object', count).capitalize()} at "
            f"{'a place' if one else 'places'} the manifest does not list: {_at(places)}."
        ),
    }[reason]
    return said


def _counted(thing: str, count: int) -> str:
    """`1 file`, `2 files`, `1 object`, `2 objects`."""
    return f"1 {thing}" if count == 1 else f"{count} {thing}s"


class SealGate:
    """One check of a whole manifest at a time for the Controller.

    The check of the largest manifest takes memory and time, so two must not run
    side by side. The gate is taken without waiting: a caller that finds it taken
    gets [`FileSetBusyError`]. It is given back on every way out, errors included.

    The check runs on the thread that serves the call, under the gate. The
    Commander ruled on PR 4a-2 of #527: "on the thread that serves the call, under
    the gate", and "at most one of the four `nest-rpc` threads is busy with a
    check, and a second seal gets "try again" at once." So a seal of a large set
    can hold one thread of the server for a while.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()

    @property
    def taken(self) -> bool:
        """Whether a check runs now."""
        return self._lock.locked()

    @contextmanager
    def held(self) -> Generator[None]:
        """Holds the gate for the block; `FileSetBusyError` when it is taken."""
        if not self._lock.acquire(blocking=False):
            raise FileSetBusyError()
        try:
            yield
        finally:
            self._lock.release()


SEAL_GATE = SealGate()
"""The gate of the Controller: one for every file set."""


def check_page(data: bytes) -> tuple[list[manifest.Entry], int]:
    """The entries and the number of a page a caller sends: as
    [`manifest.check_page`], and a file over `LARGEST_FILE_BYTES` is refused with
    [`FileSetTooLargeError`]. Such a file has parts in its record, which no link
    of this PR can send."""
    entries, number = manifest.read_page(data)
    for entry in entries:
        if entry.parts or entry.part_size is not None:
            raise FileSetTooLargeError()
    return entries, number


@dataclass(frozen=True)
class Link:
    """A link to one file of a set, with what the record of the file says: its
    place, its path, its size and its SHA-256. For an upload, `headers` are the
    headers signed with the link and sent with it. A link is never logged or put
    on a command line."""

    place: int
    path: str
    size: int
    sha256: str
    url: str
    headers: dict[str, str]


class FileSetObjects:
    """The objects of file sets in the bucket: pages, files and their listing.

    Args:
        bucket: A [`files.FileBucketClient`].
        gate: The [`SealGate`] of the checks at a seal; the Controller's
            ([`SEAL_GATE`]) when unset.
    """

    def __init__(self, bucket: Any, gate: SealGate | None = None):
        self.bucket = bucket
        self.gate = gate or SEAL_GATE

    @staticmethod
    def _unavailable(exc: StoreFailed) -> FileSetStoreUnavailableError:
        return FileSetStoreUnavailableError(str(exc))

    def put_page(self, set_id: str, number: int, data: bytes) -> bool:
        """Writes page `number` of the manifest of the file set `set_id` to the
        store, with the SHA-256 of its bytes in the key.

        Returns:
            `bool`: Whether the page was written. `False` when a page with that
            number and those bytes is in the store already: an object at the key
            is never replaced.
        """
        sha256 = manifest.page_hash(data)
        try:
            return self.bucket.put(manifest.page_key(set_id, number, sha256), data, sha256=sha256)
        except StoreFailed as exc:
            raise self._unavailable(exc) from None

    def page(self, set_id: str, number: int, sha256: str) -> bytes:
        """The bytes of page `number` as the store holds them. They must hash to
        `sha256`, the hash of the page that was accepted.

        Raises [`FileSetFilesError`] with the reason `page`, which says to start
        again, when the page is not the one that was accepted or when the store
        says it has no object for the key. Only that answer of the store counts:
        a bucket that does not exist answers with the same status, and is
        "not available" ([`FileSetStoreUnavailableError`]) as any other refusal."""
        try:
            data = self.bucket.get(manifest.page_key(set_id, number, sha256))
        except StoreFailed as exc:
            if exc.key_is_missing:
                raise self._start_again(
                    FileSetFilesError("page", [number], start_again=True), set_id
                ) from None
            raise self._unavailable(exc) from None
        if manifest.page_hash(data) != sha256:
            raise self._start_again(FileSetFilesError("page", [number], start_again=True), set_id)
        return data

    def _start_again(self, error: FileSetFilesError, set_id: str) -> FileSetFilesError:
        """Logs a warning for an error whose set is to be deleted and started
        again, and answers the error to raise. The warning holds the ID of the
        set and nothing else: no key, no path and no link."""
        logger.warning(
            "File set %s: the file store does not hold the manifest of the set; "
            "the set is to be deleted and a new one started",
            set_id,
        )
        return error

    def upload_links(self, set_id: str, placed: Sequence[tuple[int, manifest.Entry]]) -> list[Link]:
        """A link for each file, at its place: signed for the key, the size and
        the SHA-256 of the file, with "don't overwrite". The entries were checked
        by [`check_page`], so each file has one part of at most
        `LARGEST_FILE_BYTES`. A link that the store could not sign makes the
        whole call one that says the store is not available."""
        made = []
        for place, entry in placed:
            try:
                url, headers = self.bucket.upload_link(
                    manifest.object_key(set_id, place), size=entry.size, sha256=entry.sha256
                )
            except StoreFailed as exc:
                raise self._unavailable(exc) from None
            made.append(Link(place, entry.path, entry.size, entry.sha256, url, headers))
        return made

    def download_links(
        self, set_id: str, placed: Sequence[tuple[int, manifest.Entry]]
    ) -> list[Link]:
        """A link for each file, at its place, signed for its key only. A link
        that the store could not sign makes the whole call one that says the
        store is not available."""
        made = []
        for place, entry in placed:
            try:
                url = self.bucket.download_link(manifest.object_key(set_id, place))
            except StoreFailed as exc:
                raise self._unavailable(exc) from None
            made.append(Link(place, entry.path, entry.size, entry.sha256, url, {}))
        return made

    def listed(self, set_id: str, first: int = 0, last: int | None = None) -> dict[int, int]:
        """The size of the object at each place of the file set, over every page
        of the listing under `sets/<ID>/files/`.

        Args:
            set_id (`str`): The file set.
            first (`int`, *optional*): The first place listed; 0 when unset.
            last (`int`, *optional*): The place after the last one listed. Every
                place is listed when unset.

        The store has a start to its listing and no end: it is asked for the
        keys from the first place of the range, and the reading stops at the
        first key after the range. A key of another form than a place of six
        digits is refused where it is read: no object may be there that the
        manifest cannot name. The listing stops at that first key, so the error
        counts one object and says "at least one". The error says to start
        again only at the check of a seal ([`check`]).
        """
        prefix = f"sets/{set_id}/files/"
        start = prefix + f"{first - 1:0{manifest.PLACE_DIGITS}d}" if first else None
        stop = None if last is None else prefix + f"{last:0{manifest.PLACE_DIGITS}d}"
        try:
            listed = self.bucket.list_objects(prefix, start_after=start, stop_at=stop)
        except StoreFailed as exc:
            raise self._unavailable(exc) from None
        sizes: dict[int, int] = {}
        for key, size in listed:
            tail = key[len(prefix) :]
            if len(tail) != manifest.PLACE_DIGITS or not (tail.isascii() and tail.isdigit()):
                raise FileSetFilesError("place", count=1)
            sizes[int(tail)] = size
        return sizes

    def check(self, set_id: str, page_hashes: Sequence[str]) -> int:
        """The check of the files at a seal; answers how many files the set has.

        Under the gate, every page is read from the store and must hash to the
        hash of the page that was accepted, [`manifest.check_manifest`] runs over
        the pages, and the objects of the set are listed: every file of the
        manifest must be in the store with the size of its record, and no other
        object may be there. The gate is held until the check has ended, and the
        large values of a check that failed are let go of before: its own by
        `check` itself, and those in the frames of the traceback of its error,
        and of every error joined to it. So a second check that runs while
        the error of the first is still held has the memory to itself.

        Raises:
            `FileSetBusyError`: Another check runs in this Controller.
            `FileSetFilesError`: A page or the files are not those of the pages.
                It says how many files are wrong and the first of them. For a page
                that is not the page accepted or that is not in the store, for a
                file of another size than its record, for an object the manifest
                does not list, for an object that is not at a place and for a
                manifest that breaks a rule over its pages, it says to delete
                the set and to start a new one, and the Controller logs a warning.
                Every one of those is named before the files that are missing.
            `FileSetStoreUnavailableError`: The store did not answer.
        """
        # This frame is still running when the check fails, so `_cleared` cannot
        # empty it: its own large values are dropped here, before the gate is let go.
        pages: list[bytes] = []
        entries: list[manifest.Entry] = []
        found: dict[int, int] = {}
        with self.gate.held():
            try:
                pages = [self.page(set_id, number, sha) for number, sha in enumerate(page_hashes)]
                try:
                    entries = manifest.check_manifest(pages)
                except manifest.InvalidManifest as broken:
                    # The pages were each accepted alone; a rule that holds over all
                    # of them is broken, and the pages accepted never change.
                    raise self._start_again(
                        FileSetFilesError("manifest", start_again=True, rule=broken.rule or "form"),
                        set_id,
                    ) from None
                # The list of the pages is let go of before the objects are listed:
                # one check holds at most one parsed manifest while it runs.
                pages = []
                try:
                    found = self.listed(set_id)
                except FileSetFilesError as error:
                    # An object that is not at a place: at a seal, sending again
                    # cannot help, as for the other findings below. The listing
                    # alone answers the error as it is.
                    raise self._start_again(
                        FileSetFilesError(
                            error.reason, error.places, count=error.count, start_again=True
                        ),
                        set_id,
                    ) from None
                return self._compared(set_id, entries, found)
            except BaseException as error:
                _cleared(error)
                raise
            finally:
                pages, entries, found = [], [], {}

    def _compared(self, set_id: str, entries: list[manifest.Entry], found: dict[int, int]) -> int:
        """The objects of the set in the store against the entries of the manifest;
        answers how many files the set has.

        Every reason that says to start again is named before the files that are
        missing: the set cannot be sealed then, so nobody is told to send a file
        to it. `place` was answered by the listing before.

        Raises [`FileSetFilesError`]: As `check`.
        """
        sized = [
            place
            for place, entry in enumerate(entries)
            if place in found and found[place] != entry.size
        ]
        if sized:
            raise self._start_again(FileSetFilesError("size", sized, start_again=True), set_id)
        unknown = [place for place in sorted(found) if place >= len(entries)]
        if unknown:
            raise self._start_again(FileSetFilesError("unknown", unknown, start_again=True), set_id)
        missing = [place for place in range(len(entries)) if place not in found]
        if missing:
            raise FileSetFilesError("missing", missing)
        return len(entries)


def _cleared(error: BaseException) -> None:
    """Clears the local variables of every frame in the traceback of `error` and
    of every error joined to it, as its cause or as the exception that was being
    handled when it was raised (`from None` hides that one and keeps it). A frame
    that still runs cannot be cleared and keeps its names."""
    seen: list[BaseException] = []
    todo: list[BaseException | None] = [error]
    while todo:
        one = todo.pop()
        if one is None or any(one is other for other in seen):
            continue
        seen.append(one)
        if one.__traceback__ is not None:
            traceback.clear_frames(one.__traceback__)
        todo += [one.__cause__, one.__context__]
