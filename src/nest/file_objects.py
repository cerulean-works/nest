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

The errors say what went wrong and never a bucket name, a key, a path or a link.
"""

from __future__ import annotations

import threading
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from . import manifest
from .files import StoreFailed

__all__ = [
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


class FileSetFilesError(ValueError):
    """The objects of a set in the store are not those of its pages. `reason` says
    which: `page` (a page read is not the page that was accepted), `missing` (a
    file is not in the store), `size` (a file has another size than its record),
    `unknown` (an object is at a place the manifest does not list) or `place`
    (an object is not at a place at all). `place` is the place it speaks of."""

    def __init__(self, reason: str, place: int = 0):
        self.reason = reason
        self.place = place
        super().__init__(_SAYS[reason].format(place=place))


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


_SAYS = {
    "page": "Page {place} in the file store is not the page that was accepted.",
    "missing": "A file of the manifest is not in the file store: the one at place {place}.",
    "size": "A file in the file store has another size than its record: the one at place {place}.",
    "unknown": "The file store holds an object at place {place}, which the manifest does not list.",
    "place": "The file store holds an object of the file set that is not at a place.",
}


class SealGate:
    """One check of a whole manifest at a time for the Controller.

    The check of the largest manifest takes memory and time, so two must not run
    side by side. The gate is taken without waiting: a caller that finds it taken
    gets [`FileSetBusyError`]. It is given back on every way out, errors included.

    No caller runs the check before PR 4a-2. The PR that calls it says which
    thread it runs on: no thread of its own if the check runs in a worker thread
    of the server's pool and never on a thread that serves other requests.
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
        `sha256`, the hash of the page that was accepted."""
        try:
            data = self.bucket.get(manifest.page_key(set_id, number, sha256))
        except StoreFailed as exc:
            raise self._unavailable(exc) from None
        if manifest.page_hash(data) != sha256:
            raise FileSetFilesError("page", number)
        return data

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
        manifest cannot name.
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
                raise FileSetFilesError("place")
            sizes[int(tail)] = size
        return sizes

    def check(self, set_id: str, page_hashes: Sequence[str]) -> int:
        """The check of the files at a seal; answers how many files the set has.

        Under the gate, every page is read from the store and must hash to the
        hash of the page that was accepted, and [`manifest.check_manifest`] runs
        over the pages. Then the objects of the set are listed: every file of the
        manifest must be in the store with the size of its record, and no other
        object may be there. The gate is held until the check has ended: while
        the objects are listed and compared, the records of the manifest are
        still in memory, so a second check must not keep its own then.

        Raises:
            `FileSetBusyError`: Another check runs in this Controller.
            `FileSetFilesError`: A page or the files are not those of the pages.
            `FileSetStoreUnavailableError`: The store did not answer.
            `manifest.InvalidManifest`: As `manifest.check_manifest`.
        """
        with self.gate.held():
            pages = [self.page(set_id, number, sha) for number, sha in enumerate(page_hashes)]
            entries = manifest.check_manifest(pages)
            # The list of the pages is let go of before the objects are listed:
            # one check holds at most one parsed manifest while it runs.
            del pages
            found = self.listed(set_id)
            for place, entry in enumerate(entries):
                if place not in found:
                    raise FileSetFilesError("missing", place)
                if found[place] != entry.size:
                    raise FileSetFilesError("size", place)
            for place in sorted(found):
                if place >= len(entries):
                    raise FileSetFilesError("unknown", place)
            return len(entries)
