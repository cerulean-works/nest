"""One file sent through its link (#527, PR 4b-2b): the stand-in of the file
store and the client of the bucket, as `tests/test_file_objects.py` uses them.
A link is made as the Controller makes one, for one file."""

import hashlib
import http.client
import os
import socket
import urllib.error
import urllib.request
from collections.abc import Callable
from functools import partial
from typing import IO, Self, cast
from urllib.parse import urlsplit

import pytest
from file_store_standin import LOOPBACK, FileStore
from file_transfer_service_standin import TransferServicer
from test_project_limits_rpc import _serve

from nest import file_set_calls, file_transfer, files, manifest
from nest.errors import (
    FileChangedError,
    FileSetBusyError,
    FileSetFilesError,
    FileTransferError,
    InvalidManifestError,
)
from nest.file_set_calls import FileLink, _Act
from nest.files import FileBucketClient

BUCKET = "nest-files-test"
SET = "00000000-0000-4000-8000-000000000000"
BLOCK = file_transfer.BLOCK


@pytest.fixture
def store():
    with FileStore(bucket=BUCKET, access_key_id="testing", secret_access_key="secret") as held:
        yield held


def link_for(store: FileStore, body: bytes, name: str = "a.bin", place: int = 0) -> FileLink:
    """The link of one file, made as the Controller makes one for a file set."""
    bucket = FileBucketClient(
        bucket=BUCKET,
        region="us-east-1",
        access_key_id="testing",
        secret_access_key="secret",
        endpoint_url=store.endpoint_url,
        path_style=True,
        link_seconds=900,
    )
    url, headers = bucket.upload_link(
        manifest.object_key(SET, place), size=len(body), sha256=hashlib.sha256(body).hexdigest()
    )
    return FileLink(place, name, len(body), hashlib.sha256(body).hexdigest(), url, headers)


def body_of(count: int) -> bytes:
    """`count` bytes that are not all alike and differ from those of any other
    `count`."""
    return hashlib.shake_256(b"%d" % count).digest(count)


def versions_at(store: FileStore, link: FileLink) -> list[bytes]:
    """The bodies the store holds at the place of the link."""
    key = manifest.object_key(SET, link.place)
    return [version["body"] for version in store.versions if version["key"] == key]


class _Seeing(urllib.request.HTTPHandler):
    """An opener that keeps what it was asked to send, then sends it as usual."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[urllib.request.Request] = []

    def http_open(self, req):
        self.asked.append(req)
        return super().http_open(req)


def test_the_bytes_of_the_open_file_are_sent_as_they_are_with_the_length_of_the_link(
    store, tmp_path
):
    body = body_of(2 * BLOCK + 1000)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)
    seeing = _Seeing()

    assert file_transfer.send_file(link, where, opener=urllib.request.build_opener(seeing)) == (
        len(body),
        hashlib.sha256(body).hexdigest(),
    )

    asked = seeing.asked
    assert len(asked) == 1
    assert asked[0].get_method() == "PUT" and asked[0].full_url == link.url
    # The length is the one the link signs, and no encoding by blocks is added.
    assert asked[0].get_header("Content-length") == link.headers["content-length"]
    assert asked[0].get_header("Transfer-encoding") is None
    assert versions_at(store, link) == [body]


def test_the_store_refuses_a_body_shorter_than_its_length_and_holds_nothing(store, tmp_path):
    """What a file changed while it is sent leaves: all but its last block. The
    length the link signs is sent with fewer bytes, and the link is closed."""
    body = body_of(10)
    link = link_for(store, body)
    url = urlsplit(link.url)
    connection = http.client.HTTPConnection(LOOPBACK, url.port, timeout=10)
    connection.request("PUT", f"{url.path}?{url.query}", body=body[:5], headers=link.headers)

    # The one that sends closes its end, as the SDK does when its check fails.
    connection.sock.shutdown(socket.SHUT_WR)
    assert connection.getresponse().status == 400
    connection.close()
    assert versions_at(store, link) == []


def test_a_file_that_is_not_the_one_of_its_link_is_refused_before_any_byte_is_sent(store, tmp_path):
    where = tmp_path / "a.bin"
    where.write_bytes(body_of(100))
    link = link_for(store, body_of(101))

    with pytest.raises(FileChangedError, match="^The file a.bin changed while the folder was sent"):
        file_transfer.send_file(link, where)

    assert store.made == 0 and store.versions == []


def test_a_file_of_the_same_size_and_other_bytes_ends_with_no_object_in_the_store(store, tmp_path):
    body = body_of(BLOCK // 2)
    where = tmp_path / "a.bin"
    where.write_bytes(body_of(len(body) + 1))
    link = link_for(store, body)

    with pytest.raises(FileChangedError, match="changed while the folder was sent"):
        file_transfer.send_file(link, where)

    assert versions_at(store, link) == []


def test_an_empty_file_is_sent_as_no_byte_and_the_store_holds_it(store, tmp_path):
    where = tmp_path / "empty"
    where.write_bytes(b"")
    link = link_for(store, b"", name="empty", place=3)

    assert file_transfer.send_file(link, where) == (0, hashlib.sha256(b"").hexdigest())
    assert versions_at(store, link) == [b""]


def parts_of(link: FileLink) -> list[str]:
    """The link and every part of it that tells something: the link itself, its
    host, its query, and the values of its headers that are long enough to tell."""
    url = urlsplit(link.url)
    return [link.url, url.netloc, url.query] + [
        value for value in link.headers.values() if len(value) > 12
    ]


def test_a_link_that_the_store_refused_ends_with_an_error_that_holds_no_part_of_it(store, tmp_path):
    body = body_of(10)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)
    store.refuse_links = 1

    with pytest.raises(FileSetBusyError) as refused:
        file_transfer.send_file(link, where)

    error = refused.value
    assert str(error) == (
        "The link of the file a.bin (place 0) was refused once by the file store; ask again later."
    )
    assert vars(error) == {"reason": None, "status": None}
    shown = " ".join(repr(value) for value in (vars(error), error.args, str(error), repr(error)))
    for part in parts_of(link):
        assert part not in shown
    assert error.__cause__ is None and error.__context__ is None
    assert versions_at(store, link) == [] and store.refuse_links == 0


class _Down(urllib.request.HTTPHandler):
    """An opener that cannot reach the store."""

    def http_open(self, req):
        raise urllib.error.URLError(OSError("refused"))


def test_another_status_of_the_store_is_an_os_error_that_names_the_file(store, tmp_path):
    body = body_of(10)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body, place=7)
    store.redirect = 507

    with pytest.raises(FileTransferError) as failed:
        file_transfer.send_file(link, where)

    error = failed.value
    assert str(error) == (
        "The file a.bin (place 7) could not be sent: the file store answered HTTP 507."
    )
    assert (error.path, error.place, error.status) == ("a.bin", 7, 507)
    for part in parts_of(link):
        assert part not in " ".join(repr(value) for value in (vars(error), error.args, repr(error)))


def test_a_store_that_cannot_be_reached_is_an_os_error_that_names_the_file(store, tmp_path):
    body = body_of(10)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)

    with pytest.raises(FileTransferError) as failed:
        file_transfer.send_file(link, where, opener=urllib.request.build_opener(_Down()))

    error = failed.value
    assert str(error) == (
        "The file a.bin (place 0) could not be sent: the file store could not be reached."
    )
    assert (error.path, error.place, error.status) == ("a.bin", 0, None)
    assert error.__cause__ is None and error.__context__ is None


@pytest.mark.parametrize("kind", ["link", "fifo", "missing"])
def test_what_cannot_be_opened_as_a_regular_file_is_refused_and_nothing_is_sent(
    store, tmp_path, kind
):
    where = tmp_path / "a.bin"
    body = body_of(10)
    link = link_for(store, body)
    if kind == "link":
        target = tmp_path / "other"
        target.write_bytes(body)
        where.symlink_to(target)
        said = "The path a.bin is a symbolic link, which is not sent."
    elif kind == "fifo":
        os.mkfifo(where)
        said = "The path a.bin is not a regular file."
    else:
        said = "The file a.bin could not be read: no such file or directory."

    with pytest.raises(InvalidManifestError) as refused:
        file_transfer.send_file(link, where)

    assert str(refused.value) == said
    assert store.made == 0 and store.versions == []


def test_the_time_one_call_may_take_is_the_one_of_the_controller():
    assert file_transfer.SEND_SECONDS == files.SEND_SECONDS == 30.0


class _Keeping:
    """An opener of a test that stands for a store which takes anything: it
    reads the body the SDK gives it, block by block, keeps every byte, and
    looks at no length and no checksum. `change` is called after the first
    block was read."""

    status = 200

    def __init__(self) -> None:
        self.kept = b""
        self.change: Callable[[], None] | None = None
        self.length: str | None = None
        """The length the request says its body has."""

    def open(self, request: urllib.request.Request, timeout: float) -> _Keeping:
        self.length = request.get_header("Content-length")
        body = cast(IO[bytes], request.data)
        self.kept = body.read(BLOCK)
        if self.change is not None:
            self.change()
        while True:
            more = body.read(BLOCK)
            if not more:
                return self
            self.kept += more

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def test_a_store_that_takes_anything_keeps_the_bytes_of_a_file_that_did_not_change(store, tmp_path):
    body = body_of(2 * BLOCK + 1000)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    keeping = _Keeping()

    file_transfer.send_file(
        link_for(store, body), where, opener=cast(urllib.request.OpenerDirector, keeping)
    )

    assert keeping.kept == body
    assert keeping.length == str(len(body))


def test_a_file_changed_while_it_is_sent_leaves_no_whole_object_in_a_store_that_takes_anything(
    store, tmp_path
):
    body = body_of(3 * BLOCK)
    other = b"\x00" * len(body)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    keeping = _Keeping()
    keeping.change = partial(where.write_bytes, other)

    with pytest.raises(FileChangedError, match="changed while the folder was sent"):
        file_transfer.send_file(
            link_for(store, body), where, opener=cast(urllib.request.OpenerDirector, keeping)
        )

    # The store got all but the last block: neither the file nor what it became.
    assert len(keeping.kept) < len(body) and keeping.kept not in (body, other)


def test_what_send_file_answers_when_the_store_refuses_before_it_reads_the_body(store, tmp_path):
    """A store that answers the refusal of a link at once and closes, with the
    body of 40 MiB not read: the SDK still reads its answer."""
    body = body_of(40)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)
    store.refuse_unread = 1

    with pytest.raises(FileSetBusyError) as refused:
        file_transfer.send_file(link, where)

    assert str(refused.value) == (
        "The link of the file a.bin (place 0) was refused once by the file store; ask again later."
    )
    for part in parts_of(link):
        assert part not in repr(vars(refused.value)) + str(refused.value) + repr(refused.value)
    assert (store.refuse_unread, store.made) == (0, 0)
    assert versions_at(store, link) == []


@pytest.fixture
def served(store):
    """A stand-in Controller that keeps one file set, over the stand-in of the
    store of the test."""
    yield from _serve(TransferServicer(store))


IDENT = "00000000-0000-4000-8000-000000000003"
"""The ID of the one file set the stand-in of the service keeps."""


def set_with(served, walked: file_transfer.Walked) -> tuple[str, tuple[str, ...]]:
    """A new file set on the stand-in with the pages of `walked` in it: its ID
    and the hash of each of its pages."""
    with _Act() as act:
        made = file_set_calls.create(act)
        for data in walked.pages:
            file_set_calls.put_page(act, made.file_set_id, data)
    return made.file_set_id, tuple(served.service.hashes)


def test_the_stand_in_answers_the_files_missing_of_a_page_and_a_link_for_each(served, tmp_path):
    (tmp_path / "a.bin").write_bytes(b"faces")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "c.txt").write_bytes(b"of the test")
    walked = file_transfer.walk(tmp_path)

    ident, hashes = set_with(served, walked)

    assert (ident, hashes) == (IDENT, tuple(manifest.page_hash(data) for data in walked.pages))
    with _Act() as act:
        absent = file_set_calls.missing(act, ident, 0)
        links, after = file_set_calls.upload_links(act, ident, 0)
    assert [(miss.place, miss.path) for miss in absent] == [(0, "a.bin"), (1, "b/c.txt")]
    assert [(link.place, link.path) for link in links] == [(0, "a.bin"), (1, "b/c.txt")]
    assert after is None
    assert [name for name, _, _ in served.service.calls] == [
        "create",
        "put_page",
        "missing",
        "upload_links",
    ]


def test_the_stand_in_seals_a_set_whose_files_the_store_holds(served, tmp_path):
    (tmp_path / "a.bin").write_bytes(b"faces")
    walked = file_transfer.walk(tmp_path)
    ident, hashes = set_with(served, walked)

    with _Act() as act:
        links, _ = file_set_calls.upload_links(act, ident, 0)
        file_transfer.send_file(links[0], tmp_path / "a.bin")
        sealed = file_set_calls.seal(act, ident, manifest.manifest_hash(hashes))

    assert (sealed.file_set_id, sealed.state, sealed.files) == (IDENT, "ready", 1)
    assert [name for name, _, _ in served.service.calls][-1] == "seal"


def test_the_stand_in_refuses_a_seal_while_a_file_is_missing(served, tmp_path):
    (tmp_path / "a.bin").write_bytes(b"faces")
    walked = file_transfer.walk(tmp_path)
    ident, hashes = set_with(served, walked)

    with _Act() as act, pytest.raises(FileSetFilesError) as fault:
        file_set_calls.seal(act, ident, manifest.manifest_hash(hashes))

    said = fault.value
    assert (said.reason, said.places, said.start_again) == ("missing", (0,), False)
    assert served.service.state == "uploading"
