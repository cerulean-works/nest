"""The rules of the file store for the files of one file set (`nest.file_objects`),
with the stand-in of the bucket on the loopback address. No database is used: the
hashes of the pages accepted are given to the module as the store holds them."""

import gc
import hashlib
import logging
import sys
import threading
import traceback
import urllib.request
import weakref
from contextlib import nullcontext
from unittest import mock

import botocore.exceptions
import pytest
from file_store_standin import FileStore

from nest import manifest
from nest.file_objects import (
    FIRST_PLACES,
    LARGEST_FILE_BYTES,
    FileSetBusyError,
    FileSetFilesError,
    FileSetObjects,
    FileSetStoreUnavailableError,
    FileSetTooLargeError,
    SealGate,
    check_page,
)
from nest.files import FileBucketClient

BUCKET = "nest-files-test"
SET = "00000000-0000-4000-8000-000000000000"
ZERO = "0" * 64
OTHER = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def store():
    with FileStore(bucket=BUCKET, access_key_id="testing", secret_access_key="secret") as held:
        yield held


def objects(store, gate: SealGate | None = None) -> FileSetObjects:
    return FileSetObjects(
        FileBucketClient(
            bucket=BUCKET,
            region="us-east-1",
            access_key_id="testing",
            secret_access_key="secret",
            endpoint_url=store.endpoint_url,
            path_style=True,
            link_seconds=900,
        ),
        gate=gate,
    )


def body_of(path: str) -> bytes:
    """The bytes of the file at `path` in a test: the path itself."""
    return f"contents of {path}".encode()


def entry_of(path: str) -> manifest.Entry:
    body = body_of(path)
    return manifest.Entry(path, len(body), hashlib.sha256(body).hexdigest())


def page_of(number: int, *paths: str) -> bytes:
    return manifest.page([entry_of(path) for path in paths], number)


def send(link) -> None:
    """The user's machine sends a file through an upload link and its headers."""
    body = body_of(link.path)
    request = urllib.request.Request(link.url, data=body, headers=link.headers, method="PUT")
    with urllib.request.urlopen(request, timeout=30) as answer:
        assert answer.status == 200


@pytest.fixture
def full(store):
    """A set of two pages and three files, all sent: the pages, their hashes and
    the objects."""
    made = objects(store)
    pages = [page_of(0, "a.txt", "b.txt"), page_of(1, "c.txt")]
    hashes = []
    for number, data in enumerate(pages):
        assert made.put_page(SET, number, data) is True
        hashes.append(manifest.page_hash(data))
    placed = [(0, entry_of("a.txt")), (1, entry_of("b.txt")), (2, entry_of("c.txt"))]
    for link in made.upload_links(SET, placed):
        send(link)
    return made, pages, hashes


def test_the_largest_file_is_64_mib_until_multipart_comes():
    assert LARGEST_FILE_BYTES == 64 * 1024 * 1024 == manifest.PART_BYTES
    at_limit = manifest.Entry("big.bin", LARGEST_FILE_BYTES, ZERO)
    assert check_page(manifest.page([at_limit], 4)) == ([at_limit], 4)
    # A larger file has parts, and no link of this PR sends a part.
    over = manifest.Entry(
        "bigger.bin",
        LARGEST_FILE_BYTES + 1,
        ZERO,
        manifest.PART_BYTES,
        (ZERO, "1" * 64),
    )
    with pytest.raises(FileSetTooLargeError, match="over 64 MiB; larger files come later"):
        check_page(manifest.page([entry_of("a.txt"), over], 0))
    with pytest.raises(manifest.InvalidManifest):
        check_page(b"not a page")


def test_a_page_is_written_with_its_hash_in_its_key_and_read_back(store):
    made = objects(store)
    data = page_of(0, "a.txt")
    sha256 = manifest.page_hash(data)
    assert made.put_page(SET, 0, data) is True
    assert store.keys() == [f"sets/{SET}/pages/0-{sha256}"]
    # The same page again is not written twice, and other bytes with the same number
    # do not stand in the way: the hash is in the key.
    assert made.put_page(SET, 0, data) is False
    other = page_of(0, "b.txt")
    assert made.put_page(SET, 0, other) is True
    assert made.page(SET, 0, sha256) == data
    assert made.page(SET, 0, manifest.page_hash(other)) == other
    # A page that is not in the store is never an empty page: the store says that
    # there is no object at the key, and the read says to start again.
    with pytest.raises(FileSetFilesError) as refused:
        made.page(SET, 0, manifest.page_hash(page_of(0, "c.txt")))
    assert (refused.value.reason, refused.value.start_again) == ("page", True)
    with pytest.raises(ValueError):
        made.put_page("with space", 0, data)
    with pytest.raises(ValueError):
        made.put_page(SET, manifest.SET_PAGES, data)


def test_links_are_signed_for_the_key_the_size_and_the_hash_of_each_file(store):
    made = objects(store)
    links = made.upload_links(SET, [(0, entry_of("a.txt")), (5, entry_of("b.txt"))])
    assert [(link.place, link.path, link.size, link.sha256) for link in links] == [
        (0, "a.txt", len(body_of("a.txt")), entry_of("a.txt").sha256),
        (5, "b.txt", len(body_of("b.txt")), entry_of("b.txt").sha256),
    ]
    assert all(link.headers for link in links)
    for link in links:
        send(link)
        key = f"sets/{SET}/files/{link.place:0{manifest.PLACE_DIGITS}d}"
        assert made.bucket.get(key) == body_of(link.path)
    reads = made.download_links(SET, [(5, entry_of("b.txt"))])
    with urllib.request.urlopen(reads[0].url, timeout=30) as answer:
        assert answer.read() == body_of("b.txt")
    assert reads[0].headers == {} and reads[0].place == 5


def test_the_check_at_a_seal_finds_every_file_of_the_pages_at_its_place(full):
    made, _pages, hashes = full
    assert made.check(SET, hashes) == 3


def test_the_listing_of_another_set_or_of_a_page_is_not_in_the_check(full):
    made, _pages, hashes = full
    sha256 = hashlib.sha256(b"x").hexdigest()
    made.bucket.put(f"sets/{OTHER}/files/000000", b"x", sha256=sha256)
    made.bucket.put(f"sets/{SET}/pages/9-{ZERO}", b"x", sha256=sha256)
    assert made.check(SET, hashes) == 3
    assert made.listed(SET) == {
        place: len(body_of(path)) for place, path in enumerate(("a.txt", "b.txt", "c.txt"))
    }


def test_the_listing_asks_the_store_for_one_range_of_places(full, store):
    """A listing of the places from `first` to `last` asks the store for that
    range of keys only; one with no range asks for every key of the prefix."""
    made, _pages, _hashes = full
    prefix = f"sets/{SET}/files/"
    store.put(f"{prefix}000020", b"late")
    sizes = {place: len(body_of(path)) for place, path in enumerate(("a.txt", "b.txt", "c.txt"))}
    store.listings.clear()
    assert made.listed(SET, 1, 3) == {1: sizes[1], 2: sizes[2]}
    assert made.listed(SET, 0, 1) == {0: sizes[0]}
    assert made.listed(SET, 3) == {20: 4}
    assert made.listed(SET) == sizes | {20: 4}
    assert store.listings == [
        (prefix, f"{prefix}000000"),
        (prefix, ""),
        (prefix, f"{prefix}000002"),
        (prefix, ""),
    ]


@pytest.mark.parametrize(
    "key",
    [
        "3",
        "0000000000",
        "000003.png",
        "000003/x",
        "00000\u0661",
        "\u0661\u0660\u0660\u0660\u0660\u0660",
    ],
)
def test_a_key_that_is_not_a_place_of_six_digits_is_refused(full, store, key):
    """The listing refuses a key under the prefix of the files whose text after
    the prefix is not a place written with six ASCII digits. The check of a seal
    reads that listing, so the seal is refused too."""
    made, _pages, hashes = full
    store._store(f"sets/{SET}/files/{key}", b"x")
    with pytest.raises(FileSetFilesError, match="not at a place"):
        made.listed(SET)
    with pytest.raises(FileSetFilesError, match="not at a place"):
        made.check(SET, hashes)


def _missing(store, made, hashes):
    store._delete(f"sets/{SET}/files/000001", "null")


def _size(store, made, hashes):
    store._store(f"sets/{SET}/files/000002", b"short")


def _unknown(store, made, hashes):
    store.put(f"sets/{SET}/files/000003", b"more")


def _place(store, made, hashes):
    store.put(f"sets/{SET}/files/none", b"more")


def _page(store, made, hashes):
    store._store(f"sets/{SET}/pages/0-{hashes[0]}", b"other bytes")


START_AGAIN = " Sending again does not help: delete the file set and start a new one."


@pytest.mark.parametrize(
    "change, reason, places, count, said, start_again",
    [
        (
            _missing,
            "missing",
            (1,),
            1,
            (
                "1 file of the manifest is not in the file store: at place 1. Send it and ask "
                "for the seal again; the list of the files missing gives the rest."
            ),
            False,
        ),
        (
            _size,
            "size",
            (2,),
            1,
            "1 file in the file store has another size than its record: at place 2." + START_AGAIN,
            True,
        ),
        (
            _unknown,
            "unknown",
            (3,),
            1,
            "1 object at a place the manifest does not list: at place 3." + START_AGAIN,
            True,
        ),
        (
            _place,
            "place",
            (),
            1,
            "The file store holds at least one object of the file set that is not at a place."
            + START_AGAIN,
            True,
        ),
        (
            _page,
            "page",
            (0,),
            1,
            "Page 0 in the file store is not the page that was accepted." + START_AGAIN,
            True,
        ),
    ],
)
def test_a_seal_is_refused_when_the_files_are_not_those_of_the_pages(
    full, store, change, reason, places, count, said, start_again
):
    made, _pages, hashes = full
    assert made.check(SET, hashes) == 3
    change(store, made, hashes)
    with pytest.raises(FileSetFilesError) as refused:
        made.check(SET, hashes)
    error = refused.value
    assert (error.reason, error.places, error.count, error.start_again) == (
        reason,
        places,
        count,
        start_again,
    )
    assert error.place == (places[0] if places else 0)
    assert str(error) == said
    for hidden in (BUCKET, "sets/", "http://", "X-Amz"):
        assert hidden not in str(error)


def test_the_error_says_how_many_files_are_wrong_and_the_first_places_only(store):
    """Nine files are missing: the error says nine and names the first
    `FIRST_PLACES`, never the whole list. `missing` on each page gives the rest."""
    lone = manifest.page([entry_of(f"{number}.txt") for number in range(9)], 0)
    made = objects(store)
    assert made.put_page(OTHER, 0, lone) is True
    with pytest.raises(FileSetFilesError) as refused:
        made.check(OTHER, [manifest.page_hash(lone)])
    error = refused.value
    assert (error.reason, error.count, error.places) == ("missing", 9, (0, 1, 2, 3, 4))
    assert error.places == tuple(range(FIRST_PLACES))
    assert str(error) == (
        "9 files of the manifest are not in the file store: at places 0, 1, 2, 3 and 4. "
        "Send them and ask for the seal again; the list of the files missing gives the rest."
    )
    assert not error.start_again


@pytest.mark.parametrize("change", [_size, _unknown, _page, _place])
def test_one_warning_with_the_id_of_the_set_is_logged_when_sending_again_cannot_help(
    full, store, change, caplog
):
    """A page that is not the page accepted, a file of another size than its
    record, an object the manifest does not have or an object that is not at a
    place: one warning of the Controller, with the ID of the set and nothing
    else. No warning for a file that is missing."""
    made, _pages, hashes = full
    change(store, made, hashes)
    with (
        caplog.at_level(logging.WARNING, logger="nest.file_objects"),
        pytest.raises(FileSetFilesError) as refused,
    ):
        made.check(SET, hashes)
    assert refused.value.start_again
    [line] = caplog.records
    assert line.name == "nest.file_objects"
    assert line.getMessage() == (
        f"File set {SET}: the file store does not hold the manifest of the set; "
        "the set is to be deleted and a new one started"
    )
    for hidden in (BUCKET, "sets/", "http://", "X-Amz"):
        assert hidden not in line.getMessage()


def test_the_listing_refuses_a_key_that_is_not_a_place_and_does_not_say_to_start_again(
    full, store, caplog
):
    """An object under the files of the set whose key is not a place is refused
    where the listing reads it. Asked alone, as for the files that are missing,
    the refusal does not say to delete the set and to start a new one, and the
    Controller logs no warning for it. The check of a seal answers the same
    fault with `start_again` true."""
    made, _pages, hashes = full
    _place(store, made, hashes)
    with (
        caplog.at_level(logging.WARNING, logger="nest.file_objects"),
        pytest.raises(FileSetFilesError) as refused,
    ):
        made.listed(SET)
    error = refused.value
    assert (error.reason, error.count, error.start_again) == ("place", 1, False)
    assert str(error) == (
        "The file store holds at least one object of the file set that is not at a place."
    )
    assert caplog.records == []


def test_a_file_of_another_size_is_named_before_the_files_that_are_missing(full, store):
    """A link of upload never replaces an object, so a file of another size
    cannot be sent again: the set cannot be sealed. With files missing as well,
    the error is for the size and says nothing about sending a file again."""
    made, _pages, hashes = full
    store._delete(f"sets/{SET}/files/000000", "null")
    store._store(f"sets/{SET}/files/000002", b"short")
    with pytest.raises(FileSetFilesError) as refused:
        made.check(SET, hashes)
    error = refused.value
    assert (error.reason, error.count, error.places, error.start_again) == (
        "size",
        1,
        (2,),
        True,
    )
    assert str(error) == (
        "1 file in the file store has another size than its record: at place 2." + START_AGAIN
    )
    assert "ask for the seal again" not in str(error)
    # The file that was missing is sent: the seal still cannot pass.
    store.put(f"sets/{SET}/files/000000", body_of("a.txt"))
    with pytest.raises(FileSetFilesError) as refused:
        made.check(SET, hashes)
    assert refused.value.reason == "size"


def test_the_pages_and_the_parsed_manifest_are_freed_before_the_check_answers(full, monkeypatch):
    """The pages are freed before the objects are listed, and no entry of the
    parsed manifest stays alive once the check has answered: the transaction that
    seals the set, which comes after, holds none of it. A page is bytes, which no
    weak reference can watch: the count of its references is compared with that of
    bytes the test alone holds."""

    class Keeping:
        """The bucket of a check: it keeps every page it hands out and counts the
        references of each while it lists the objects."""

        def __init__(self, real):
            self.real = real
            self.handed: list = []
            self.alone = [bytes(range(60, 70)), bytes(range(70, 80))]
            self.held_while_listed: list = []

        def get(self, key):
            data = self.real.get(key)
            self.handed.append(data)
            return data

        def list_objects(self, prefix, **bounds):
            self.held_while_listed = [sys.getrefcount(page) for page in self.handed]
            return self.real.list_objects(prefix, **bounds)

        def __getattr__(self, name):
            return getattr(self.real, name)

    made, _pages, hashes = full
    keeping = Keeping(made.bucket)
    check = FileSetObjects(keeping, gate=SealGate())
    entries: list = []
    real = manifest.check_manifest

    def parsing(pages):
        parsed = real(pages)
        entries.extend(weakref.ref(entry) for entry in parsed)
        return real(pages)

    monkeypatch.setattr(manifest, "check_manifest", parsing)
    assert check.check(SET, hashes) == 3
    assert len(keeping.handed) == 2 and len(entries) == 3
    assert keeping.held_while_listed == [sys.getrefcount(page) for page in keeping.alone]
    gc.collect()
    assert [held() for held in entries] == [None, None, None]


def test_a_store_that_refuses_or_cannot_be_reached_says_unavailable_and_nothing_changes(
    full, store
):
    made, _pages, hashes = full
    for status in (403, 503):
        store.refusal = status
        with pytest.raises(FileSetStoreUnavailableError, match=f"HTTP {status}") as refused:
            made.check(SET, hashes)
        assert "nest-files-test" not in str(refused.value) and "sets/" not in str(refused.value)
        store.refusal = None
    assert made.check(SET, hashes) == 3
    store.refusal = 503
    with pytest.raises(FileSetStoreUnavailableError):
        made.listed(SET)
    with pytest.raises(FileSetStoreUnavailableError):
        made.put_page(SET, 9, page_of(9))
    store.refusal = None
    assert made.listed(SET) == {
        place: len(body_of(path)) for place, path in enumerate(("a.txt", "b.txt", "c.txt"))
    }


def test_a_failure_while_a_link_is_signed_says_unavailable_and_tells_nothing(full):
    """An error of the SDK while a link is signed answers "unavailable, try
    again" for both kinds of link, as the other calls do. The text holds neither
    the report of the SDK nor a key: a report may name the parameters."""
    made, _pages, _hashes = full
    placed = [(0, entry_of("a.txt"))]
    key = f"sets/{SET}/files/000000"
    report = f"bad parameter for {key}: a made-up secret"

    def broken(*_args, **_kwargs):
        raise botocore.exceptions.ParamValidationError(report=report)

    with mock.patch.object(made.bucket._client, "generate_presigned_url", broken):
        acts = (lambda: made.upload_links(SET, placed), lambda: made.download_links(SET, placed))
        for act in acts:
            with pytest.raises(FileSetStoreUnavailableError) as refused:
                act()
            assert not isinstance(refused.value, botocore.exceptions.BotoCoreError)
            assert str(refused.value) == (
                "The file store is not available now (ParamValidationError); try again later."
            )
            assert report not in str(refused.value)
    assert len(made.upload_links(SET, placed)) == len(made.download_links(SET, placed)) == 1


def chain(error: BaseException) -> list[BaseException]:
    """Every exception joined to `error`, as a cause or as the exception handled
    when it was raised, and those joined to them: each one once."""
    seen: list[BaseException] = []
    todo: list[BaseException | None] = [error]
    while todo:
        one = todo.pop()
        if one is None or any(one is other for other in seen):
            continue
        seen.append(one)
        todo += [one.__cause__, one.__context__]
    return seen


def test_nothing_the_store_answered_stays_in_the_chain_of_an_error(full, store):
    """When the store refuses or the SDK fails, the error the caller gets has no
    exception of the SDK in its chain and no text the store or the SDK chose:
    not as a cause, not as the exception that was handled when it was raised,
    and not further back. Such a text may hold a key or a parameter."""
    made, _pages, hashes = full
    placed = [(0, entry_of("a.txt"))]
    acts = {
        "page written": lambda: made.put_page(SET, 9, page_of(9)),
        "page read": lambda: made.page(SET, 0, hashes[0]),
        "upload links": lambda: made.upload_links(SET, placed),
        "download links": lambda: made.download_links(SET, placed),
        "listing": lambda: made.listed(SET),
        "check": lambda: made.check(SET, hashes),
    }
    # The signing of a link asks nothing of the store, so a refusal cannot
    # reach it; the SDK fails there in the second part of the test.
    asks_store = ("page written", "page read", "listing", "check")
    seen = ("The request is refused", "AccessDenied", "SlowDown", BUCKET, f"sets/{SET}/")
    for status in (403, 503):
        store.refusal = status
        for name in asks_store:
            with pytest.raises(FileSetStoreUnavailableError) as refused:
                acts[name]()
            joined = chain(refused.value)
            assert [type(one).__name__ for one in joined] == [
                "FileSetStoreUnavailableError",
                "StoreFailed",
            ], name
            for one in joined:
                for text in seen:
                    assert text not in str(one), (name, text)
    store.refusal = None
    canary = "a made-up secret of the store 0123456789abcdef"

    def broken(*_args, **_kwargs):
        answer = {"Error": {"Code": "AccessDenied", "Message": f"{canary} at sets/x/files/0"}}
        raise botocore.exceptions.ClientError(answer, "GetObject")

    for call, names in (
        ("generate_presigned_url", ("upload links", "download links")),
        ("get_object", ("page read", "check")),
        ("put_object", ("page written",)),
    ):
        with mock.patch.object(made.bucket._client, call, broken):
            for name in names:
                with pytest.raises(FileSetStoreUnavailableError) as refused:
                    acts[name]()
                for one in chain(refused.value):
                    assert canary not in str(one), name
                    assert not isinstance(one, botocore.exceptions.BotoCoreError), name


class _HeldBucket:
    """The bucket of a test, where the read of an object waits until the test
    lets it go."""

    def __init__(self, real: FileBucketClient):
        self.real = real
        self.reading = threading.Event()
        self.go = threading.Event()

    def get(self, key: str) -> bytes:
        self.reading.set()
        assert self.go.wait(30)
        return self.real.get(key)

    def __getattr__(self, name: str):
        return getattr(self.real, name)


def test_two_checks_do_not_run_side_by_side_and_the_gate_is_given_back(full, store):
    made, _pages, hashes = full
    gate = SealGate()
    held = _HeldBucket(made.bucket)
    slow = FileSetObjects(held, gate=gate)
    answers: list[object] = []
    first = threading.Thread(target=lambda: answers.append(slow.check(SET, hashes)))
    first.start()
    try:
        assert held.reading.wait(30)
        other = FileSetObjects(made.bucket, gate=gate)
        with pytest.raises(FileSetBusyError, match="Another file set is being checked"):
            other.check(SET, hashes)
        assert gate.taken
    finally:
        held.go.set()
        first.join(30)
    assert answers == [3]
    assert not gate.taken
    assert other.check(SET, hashes) == 3


class _HeldListing:
    """The bucket of a test, where the listing of the objects waits until the
    test lets it go. A read of an object answers at once."""

    def __init__(self, real: FileBucketClient):
        self.real = real
        self.listing = threading.Event()
        self.go = threading.Event()

    def list_objects(self, prefix: str, **bounds):
        self.listing.set()
        assert self.go.wait(30)
        return self.real.list_objects(prefix, **bounds)

    def __getattr__(self, name: str):
        return getattr(self.real, name)


def test_the_gate_is_held_while_the_objects_are_listed(full, store):
    """The listing of the objects is part of the check: a second check that
    comes while the first lists finds the gate taken."""
    made, _pages, hashes = full
    gate = SealGate()
    held = _HeldListing(made.bucket)
    slow = FileSetObjects(held, gate=gate)
    answers: list[object] = []
    first = threading.Thread(target=lambda: answers.append(slow.check(SET, hashes)))
    first.start()
    try:
        assert held.listing.wait(30)
        assert gate.taken
        other = FileSetObjects(made.bucket, gate=gate)
        with pytest.raises(FileSetBusyError, match="Another file set is being checked"):
            other.check(SET, hashes)
        assert gate.taken
    finally:
        held.go.set()
        first.join(30)
    assert answers == [3]
    assert not gate.taken
    assert other.check(SET, hashes) == 3


def test_the_gate_is_given_back_when_the_check_fails(full, store):
    made, _pages, hashes = full
    gate = SealGate()
    made = FileSetObjects(made.bucket, gate=gate)
    lone = manifest.page([entry_of("a.txt")], 1)
    assert made.put_page(SET, 1, lone) is True
    wrong = [hashes[0], manifest.page_hash(lone)]
    with pytest.raises(FileSetFilesError, match="breaks a rule over its pages") as refused:
        made.check(SET, wrong)
    assert (refused.value.reason, refused.value.rule, refused.value.start_again) == (
        "manifest",
        "path_order",
        True,
    )
    assert not gate.taken
    store._store(f"sets/{SET}/pages/0-{hashes[0]}", b"other bytes")
    with pytest.raises(
        FileSetFilesError, match="Page 0 in the file store is not the page that was accepted"
    ):
        made.check(SET, hashes)
    assert not gate.taken
    store.refusal = 503
    with pytest.raises(FileSetStoreUnavailableError):
        made.check(SET, hashes)
    assert not gate.taken


def frames_of(error: BaseException) -> list:
    """Every frame in the tracebacks of `error` and of every error joined to it."""
    frames = []
    for one in chain(error):
        frames += [frame for frame, _number in traceback.walk_tb(one.__traceback__)]
    return frames


CHANGES = {"missing": _missing, "size": _size, "unknown": _unknown, "place": _place, "page": _page}
"""The fault of the store by the reason it gives."""


def _lone(made, hashes) -> list[str]:
    """The hashes of a manifest with one page more than `hashes` names: that
    page was accepted after the others and breaks the order of the paths."""
    lone = manifest.page([entry_of("a.txt")], len(hashes))
    assert made.put_page(SET, len(hashes), lone) is True
    return [*hashes, manifest.page_hash(lone)]


def _mended(store, pages) -> None:
    """Puts the set back as the fixture made it, after any fault of a test: the
    store holds the two pages and the three files of the set, and nothing else."""
    store.versions[:] = []
    for number, data in enumerate(pages):
        store._store(f"sets/{SET}/pages/{number}-{manifest.page_hash(data)}", data)
    for place, path in enumerate(("a.txt", "b.txt", "c.txt")):
        store._store(f"sets/{SET}/files/{place:06d}", body_of(path))
    store.refusal = None


@pytest.mark.parametrize(
    "fault",
    ["missing", "size", "unknown", "place", "page", "manifest", "unavailable"],
)
def test_a_check_that_failed_keeps_no_large_value_once_the_gate_is_let_go(
    full, store, monkeypatch, fault
):
    """The gate is let go only after the check that failed has dropped its
    pages, its parsed manifest and the sizes it listed: `check` drops its own
    names, and the frames of the traceback of its error, and of every error
    joined to it, are cleared. A second check runs while the error of the first
    is still held, and nothing of the first check stays alive with it."""
    made, data_pages, hashes = full
    gate = SealGate()
    checked = FileSetObjects(made.bucket, gate=gate)
    refs: list = []
    parsing = manifest.check_manifest

    def parsed(pages):
        found = parsing(pages)
        refs.extend(weakref.ref(entry) for entry in found)
        return found

    monkeypatch.setattr(manifest, "check_manifest", parsed)
    wrong = hashes
    if fault == "manifest":
        wrong = _lone(made, hashes)
    elif fault == "unavailable":
        store.refusal = 503
    else:
        CHANGES[fault](store, made, hashes)
    refused = FileSetStoreUnavailableError if fault == "unavailable" else FileSetFilesError
    with pytest.raises(refused) as caught:
        checked.check(SET, wrong)
    kept = caught.value
    assert not gate.taken
    if fault != "unavailable":
        assert isinstance(kept, FileSetFilesError) and kept.reason == fault
    large = {"pages", "entries", "found"}
    # No frame holds anything under those names: an empty list or mapping, or nothing.
    for frame in frames_of(kept):
        assert all(not frame.f_locals.get(name) for name in large), frame.f_code.co_name
    gc.collect()
    assert [held() for held in refs] == [None] * len(refs)
    parsed_first = fault in ("missing", "size", "unknown", "place")
    assert len(refs) == (3 if parsed_first else 0)
    # The second check runs while the error of the first is still held.
    _mended(store, data_pages)
    assert checked.check(SET, hashes) == 3
    assert kept is not None


def test_the_listing_stops_at_the_first_key_that_is_not_a_place(full, store, caplog):
    """Two objects of the set are under keys that are not a place. The listing
    stops at the first of them, so the error counts one and its text says "at
    least one". Alone it says nothing about starting again; at the check of a
    seal it says to start again, with one warning."""
    made, _pages, hashes = full
    store.put(f"sets/{SET}/files/none", b"more")
    store.put(f"sets/{SET}/files/zz", b"more")
    acts = ((lambda: made.listed(SET), False), (lambda: made.check(SET, hashes), True))
    for act, again in acts:
        with pytest.raises(FileSetFilesError) as refused:
            act()
        error = refused.value
        assert (error.reason, error.count, error.places, error.start_again) == (
            "place",
            1,
            (),
            again,
        )
        assert str(error).startswith(
            "The file store holds at least one object of the file set that is not at a place."
        )
    caplog.clear()
    with (
        caplog.at_level(logging.WARNING, logger="nest.file_objects"),
        pytest.raises(FileSetFilesError),
    ):
        made.check(SET, hashes)
    [line] = caplog.records
    assert line.getMessage().count(SET) == 1


@pytest.mark.parametrize(
    "change, reason, said",
    [
        (_unknown, "unknown", "1 object at a place the manifest does not list"),
        (_place, "place", "holds at least one object of the file set that is not at a place"),
    ],
)
def test_an_extra_object_is_named_before_the_files_that_are_missing(
    full, store, change, reason, said
):
    """With a file missing and an object too many, the error is for the object:
    the set cannot be sealed, so nobody is told to send a file to it. An object
    the manifest does not list is named before the file that is missing, and an
    object that is not at a place is named by the listing before either."""
    made, _pages, hashes = full
    _missing(store, made, hashes)
    change(store, made, hashes)
    with pytest.raises(FileSetFilesError) as refused:
        made.check(SET, hashes)
    error = refused.value
    assert (error.reason, error.start_again) == (reason, True)
    assert said in str(error)
    assert "ask for the seal again" not in str(error)
    assert START_AGAIN in str(error)


class _Pages:
    """A bucket of a test that holds pages alone and no object of a file: a page
    is under the key of its hash. The check finds no file, so only the rules of
    the manifest are looked at."""

    def __init__(self, pages: dict[str, bytes]):
        self.pages = pages

    def get(self, key: str) -> bytes:
        return self.pages[key]

    def list_objects(self, prefix: str, **bounds) -> list[tuple[str, int]]:
        return []


def _held(*pages: bytes) -> tuple[_Pages, list[str]]:
    """The bucket that holds `pages`, each under its key as the store made it,
    and their hashes. The rule of the number of pages is not looked at here: no
    key can be made for a page past the last one the store takes."""
    held = {
        manifest.page_key(SET, number, manifest.page_hash(data)): data
        for number, data in enumerate(pages)
    }
    return _Pages(held), [manifest.page_hash(data) for data in pages]


SAID_MANIFEST = "The manifest of the file set breaks a rule over its pages: "
SAID_NORMAL = (
    "two paths are the same after Unicode normalization, or one path is both a file and a folder"
)


@pytest.mark.parametrize(
    "rule, said, pages, limits",
    [
        (
            "bytes",
            "its pages are together larger than a file set takes",
            (page_of(0, "a.txt"), page_of(1, "b.txt")),
            mock.patch.object(manifest, "SET_MANIFEST_BYTES", 1),
        ),
        (
            "page_number",
            "a page stands where another page is due",
            (page_of(0, "a.txt"), page_of(0, "b.txt")),
            None,
        ),
        (
            "path_order",
            "the paths are not in order over its pages, or one is in it twice",
            (page_of(0, "b.txt"), page_of(1, "a.txt")),
            None,
        ),
        (
            "path_order",
            "the paths are not in order over its pages, or one is in it twice",
            (page_of(0, "a.txt"), page_of(1, "a.txt")),
            None,
        ),
        (
            "files",
            "it has more files than a file set takes",
            (page_of(0, "a.txt", "b.txt"),),
            mock.patch.object(manifest, "SET_FILES", 1),
        ),
        ("no_page", "it has no page", (), None),
        (
            "empty_page",
            "a page with no record stands with other pages",
            (page_of(0, "a.txt"), page_of(1)),
            None,
        ),
        ("normalization", SAID_NORMAL, (page_of(0, "e\u0301.txt"), page_of(1, "é.txt")), None),
        ("normalization", SAID_NORMAL, (page_of(0, "a"), page_of(1, "a/b.txt")), None),
        (
            "form",
            "a page is not in the form the Controller accepts",
            (b'{"files": [], "page": 0, "version": 1}',),
            None,
        ),
    ],
)
def test_a_manifest_that_breaks_a_rule_over_its_pages_says_to_start_again(
    rule, said, pages, limits, caplog
):
    """Each page was accepted alone, but together the pages break a rule of the
    manifest. The check of a seal refuses it as one that says to start again:
    the reason is `manifest`, `rule` says which kind of rule is broken, the text
    names no path, and the Controller logs one warning with the ID of the set.
    `put_page` is not changed: it still checks one page alone."""
    held, hashes = _held(*pages)
    made = FileSetObjects(held, gate=SealGate())
    with (
        limits or nullcontext(),
        caplog.at_level(logging.WARNING, logger="nest.file_objects"),
        pytest.raises(FileSetFilesError) as refused,
    ):
        made.check(SET, hashes)
    error = refused.value
    assert (error.reason, error.rule, error.start_again, error.count, error.places) == (
        "manifest",
        rule,
        True,
        0,
        (),
    )
    assert str(error) == SAID_MANIFEST + said + "." + START_AGAIN
    for hidden in ("a.txt", "b.txt", "c.txt", "a/b", "é", "e\u0301", "sets/"):
        assert hidden not in str(error)
    [line] = caplog.records
    assert line.getMessage().count(SET) == 1
    assert made.gate.taken is False


def test_a_page_that_is_not_in_the_store_says_to_start_again(full, store, caplog):
    """The store says that there is no object at the key of a page that was
    accepted: sending again cannot help, so the reason is `page` and the error
    says to start again, with one warning. The check of a seal answers the
    same."""
    made, _pages, hashes = full
    store._delete(f"sets/{SET}/pages/0-{hashes[0]}", "null")
    with (
        caplog.at_level(logging.WARNING, logger="nest.file_objects"),
        pytest.raises(FileSetFilesError) as refused,
    ):
        made.page(SET, 0, hashes[0])
    error = refused.value
    assert (error.reason, error.place, error.start_again) == ("page", 0, True)
    assert START_AGAIN in str(error)
    [line] = caplog.records
    assert line.getMessage().count(SET) == 1
    with pytest.raises(FileSetFilesError, match="Page 0") as refused:
        made.check(SET, hashes)
    assert refused.value.start_again


def test_a_bucket_that_is_not_there_is_not_a_page_that_is_gone(store, caplog):
    """A bucket that does not exist answers with the same status as a key that
    is not there. It is no answer about the key: the store is "not available",
    and the Controller logs no warning. Nobody is to delete a set over a wrong
    setting of the store."""
    elsewhere = FileBucketClient(
        bucket="nest-files-no-such-bucket",
        region="us-east-1",
        access_key_id="testing",
        secret_access_key="secret",
        endpoint_url=store.endpoint_url,
        path_style=True,
        link_seconds=900,
    )
    made = FileSetObjects(elsewhere)
    with (
        caplog.at_level(logging.WARNING, logger="nest.file_objects"),
        pytest.raises(FileSetStoreUnavailableError, match="HTTP 404") as refused,
    ):
        made.page(SET, 0, ZERO)
    assert "not available now" in str(refused.value)
    assert "delete the file set" not in str(refused.value)
    assert caplog.records == []
