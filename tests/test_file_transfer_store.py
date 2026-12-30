"""One file sent through its link (#527, PR 4b-2b): the stand-in of the file
store and the client of the bucket, as `tests/test_file_objects.py` uses them.
A link is made as the Controller makes one, for one file."""

import contextlib
import dataclasses
import errno
import hashlib
import http.client
import json
import logging
import os
import pickle
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Barrier, Event, Timer
from types import SimpleNamespace
from typing import IO, Self, cast
from urllib.parse import urlsplit

import grpc
import pytest
from file_store_standin import LOOPBACK, FileStore
from file_transfer_service_standin import TransferServicer
from test_file_set_rpc import LIMITS
from test_project_limits_rpc import _serve

import nest
from nest import file_set_calls, file_transfer, files, manifest
from nest.errors import (
    FileChangedError,
    FileSetBusyError,
    FileSetFilesError,
    FileSetNotFoundError,
    FileSetUnknownError,
    FileTransferError,
    InvalidManifestError,
    RemoteAccessDeniedError,
)
from nest.file_set_calls import FileLink, FileRecord, _Act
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

    assert file_transfer._send_file(
        link, where.parent, opener=urllib.request.build_opener(seeing)
    ) == (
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

    with pytest.raises(
        FileChangedError, match="^The file a.bin changed while the folder was sent"
    ) as changed:
        file_transfer._send_file(link, where.parent)

    # A folder that changed is sent as a new file set: one that did not change
    # is taken up again with its ID.
    assert str(changed.value) == (
        "The file a.bin changed while the folder was sent. Send the folder as a new file set."
    )
    assert store.made == 0 and store.versions == []


def test_a_file_of_the_same_size_and_other_bytes_ends_with_no_object_in_the_store(store, tmp_path):
    body = body_of(BLOCK // 2)
    where = tmp_path / "a.bin"
    where.write_bytes(body_of(len(body) + 1))
    link = link_for(store, body)

    with pytest.raises(FileChangedError, match="changed while the folder was sent"):
        file_transfer._send_file(link, where.parent)

    assert versions_at(store, link) == []


def test_an_empty_file_is_sent_as_no_byte_and_the_store_holds_it(store, tmp_path):
    where = tmp_path / "empty"
    where.write_bytes(b"")
    link = link_for(store, b"", name="empty", place=3)

    assert file_transfer._send_file(link, where.parent) == (0, hashlib.sha256(b"").hexdigest())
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
        file_transfer._send_file(link, where.parent)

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
        file_transfer._send_file(link, where.parent)

    error = failed.value
    assert str(error) == (
        "The file a.bin (place 7) could not be sent: the file store answered HTTP 507."
    )
    assert (error.path, error.place, error.status) == ("a.bin", 7, 507)
    for part in parts_of(link):
        assert part not in " ".join(repr(value) for value in (vars(error), error.args, repr(error)))


@pytest.mark.parametrize("where_to", ["a closed port", "a name that does not resolve"])
def test_a_store_that_nothing_can_connect_to_gives_the_error_of_the_sdk_with_the_real_opener(
    store, tmp_path, where_to
):
    """No connection to the store can be made, with the real opener: the port
    of the link is closed, or its name does not resolve. The send ends with the
    error of the SDK, which names the file and keeps no raw error of the
    connection behind it."""
    body = body_of(10)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    if where_to == "a closed port":
        # A port of this machine that the test shows to be closed.
        held = socket.socket()
        held.bind((LOOPBACK, 0))
        port = held.getsockname()[1]
        held.close()
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection((LOOPBACK, port), timeout=5)
        url = f"http://{LOOPBACK}:{port}/nowhere"
    else:
        url = "http://no-such-host.invalid/nowhere"
    link = dataclasses.replace(link_for(store, body), url=url)

    with ending() as failed:
        file_transfer._send_file(link, where.parent)

    error = failed.value
    assert str(error) == (
        "The file a.bin (place 0) could not be sent: the file store could not be reached."
    )
    assert (error.path, error.place, error.status) == ("a.bin", 0, None)
    assert error.__cause__ is None and error.__context__ is None
    assert store.made == 0


def test_a_store_that_cannot_be_reached_is_an_os_error_that_names_the_file(store, tmp_path):
    body = body_of(10)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)

    with ending() as failed:
        file_transfer._send_file(link, where.parent, opener=urllib.request.build_opener(_Down()))

    error = failed.value
    assert str(error) == (
        "The file a.bin (place 0) could not be sent: the file store could not be reached."
    )
    assert (error.path, error.place, error.status) == ("a.bin", 0, None)
    assert error.__cause__ is None and error.__context__ is None


STORE_SAID = b"STORE-CANARY-6d1e4b\r\n"
"""What the store wrote in the place of a status line."""


def _answered(said: bytes) -> socket.socket:
    """One end of a pair of sockets, with `said` waiting to be read at its other
    end, which is closed: what reads it gets that and then the end."""
    mine, theirs = socket.socketpair()
    with theirs:
        theirs.sendall(said)
    return mine


class _Garbled(urllib.request.HTTPHandler):
    """An opener whose answer of the store is no HTTP answer: a status line that
    holds text of the store."""

    def http_open(self, req):
        answer = http.client.HTTPResponse(_answered(STORE_SAID))
        answer.begin()
        return answer


@contextlib.contextmanager
def ending():
    """As `pytest.raises(FileTransferError) as failed`, for one try of a
    file ([`file_transfer._send_file`]): `failed.value` is the error that
    ends the file when its tries are over. A try that the next may mend ends
    with `_Again`, which holds that error."""
    found = SimpleNamespace(value=None)
    try:
        yield found
    except file_transfer._Again as again:
        found.value = again.error
    except FileTransferError as error:
        found.value = error
    if found.value is None:
        raise AssertionError("DID NOT RAISE FileTransferError or _Again")


def everything_of(error: BaseException) -> str:
    """All that a user can read of `error`: its text, its arguments, its
    attributes, its repr and its traceback, as text."""
    said = [str(error), repr(error), repr(error.args), repr(vars(error))]
    return "\n".join([*said, "".join(traceback.format_exception(error))])


def test_an_answer_of_the_store_that_is_no_http_answer_names_the_file_and_nothing_else(
    store, tmp_path
):
    """The answer of the store ends where its status line should begin. Its error
    is neither of `urllib` nor of the system, and holds the text of the store."""
    body = body_of(10)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)

    with ending() as failed:
        file_transfer._send_file(link, where.parent, opener=urllib.request.build_opener(_Garbled()))

    error = failed.value
    assert str(error) == (
        "The file a.bin (place 0) could not be sent: the file store could not be reached."
    )
    assert (error.path, error.place, error.status) == ("a.bin", 0, None)
    shown = everything_of(error)
    assert STORE_SAID.strip() not in shown.encode()
    for part in parts_of(link):
        assert part not in shown
    assert error.__cause__ is None and error.__context__ is None
    assert store.made == 0


def test_a_link_that_urllib_refuses_names_the_file_and_nothing_else(store, tmp_path):
    """A link with no scheme is refused before any byte is sent, as a link that
    no request can be made for. Its error names the file, says that no request
    was made and holds no part of the link."""
    body = body_of(10)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = dataclasses.replace(link_for(store, body), url="canary-in-the-link")

    with pytest.raises(FileTransferError) as failed:
        file_transfer._send_file(link, where.parent)

    error = failed.value
    assert str(error) == (
        "The file a.bin (place 0) could not be sent: its link is one that no request can be "
        "made for, so no request was made."
    )
    assert (error.path, error.place, error.status) == ("a.bin", 0, None)
    shown = everything_of(error)
    assert "canary-in-the-link" not in shown
    assert error.__cause__ is None and error.__context__ is None
    assert store.made == 0


def test_a_header_with_a_line_break_names_the_file_and_nothing_else(store, tmp_path):
    """A header of the link that holds a line break is refused when the request
    is built, before any byte is sent, as a link that no request can be made
    for. Its error holds the value of the header."""
    body = body_of(10)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)
    headers = {**link.headers, "x-nest-canary": "canary\nin-the-header"}

    with pytest.raises(FileTransferError) as failed:
        file_transfer._send_file(dataclasses.replace(link, headers=headers), where.parent)

    error = failed.value
    assert str(error) == (
        "The file a.bin (place 0) could not be sent: its link is one that no request can be "
        "made for, so no request was made."
    )
    assert (error.path, error.place, error.status) == ("a.bin", 0, None)
    assert "canary" not in everything_of(error)
    assert "in-the-header" not in everything_of(error)
    assert error.__cause__ is None and error.__context__ is None
    assert store.made == 0


def test_a_file_whose_round_stops_ends_between_two_reads_and_the_store_holds_nothing(
    store, tmp_path
):
    """The round says stop after 300 reads of the body: about two blocks of the
    three went to the store. The body stops there, and the store keeps nothing
    of what it got: a body shorter than the length of its link is refused."""
    body = body_of(3 * BLOCK)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)
    reads = []

    def stop():
        reads.append(1)
        return len(reads) == 300

    with pytest.raises(file_transfer._Stopped):
        file_transfer._send_file(link, where.parent, stop=stop)

    assert len(reads) == 300
    assert versions_at(store, link) == [] and store.made == 0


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
        file_transfer._send_file(link, where.parent)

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

    file_transfer._send_file(
        link_for(store, body), where.parent, opener=cast(urllib.request.OpenerDirector, keeping)
    )

    assert keeping.kept == body
    assert keeping.length == str(len(body))


class _Taking:
    """An opener of a test that answers that the file was taken without reading
    one byte of the body."""

    status = 204

    def open(self, request: urllib.request.Request, timeout: float) -> _Taking:
        return self

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def test_an_opener_that_answers_the_file_taken_without_the_body_is_no_send(store, tmp_path):
    """The ways of the SDK itself cannot reach the guard that says a 2xx answer
    is no send when the body was not sent whole: a 2xx read after the body broke
    off ends as "could not be reached", and the ordinary answer comes after the
    body was read to its end. An opener of a caller that answers without
    reading the body reaches it: the file does not count as sent."""
    body = body_of(BLOCK)
    where = tmp_path / "a.bin"
    where.write_bytes(body)

    with pytest.raises(FileTransferError) as failed:
        file_transfer._send_file(
            link_for(store, body),
            where.parent,
            opener=cast(urllib.request.OpenerDirector, _Taking()),
        )

    assert str(failed.value) == (
        "The file a.bin (place 0) could not be sent: the file store answered HTTP 204 before "
        "the whole file was sent."
    )
    assert (failed.value.path, failed.value.place, failed.value.status) == ("a.bin", 0, 204)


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
        file_transfer._send_file(
            link_for(store, body), where.parent, opener=cast(urllib.request.OpenerDirector, keeping)
        )

    # The store got all but the last block: neither the file nor what it became.
    assert len(keeping.kept) < len(body) and keeping.kept not in (body, other)


def test_a_block_already_sent_that_is_written_again_with_the_same_bytes_ends_the_send(
    store, tmp_path
):
    """A block that the store got already is written again after the first block
    was read, with the same bytes: the file has the size and the SHA-256 of its
    link still, and only its times moved. The send ends before the last block:
    `fstat` says that the file is no longer the one that was opened.

    The times of a file move in steps, which are as long as the clock of the
    file system makes them, and a file written again within one step keeps its
    times. So the time of the file is moved for certain after it was written
    again: the change is seen on any file system."""
    body = body_of(3 * BLOCK)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    opened = where.stat().st_mtime_ns
    keeping = _Keeping()
    later = opened + 1_000_000_000

    def write_again() -> None:
        where.write_bytes(body)
        os.utime(where, ns=(later, later))

    keeping.change = write_again

    with pytest.raises(FileChangedError, match="a.bin changed while the folder was sent"):
        file_transfer._send_file(
            link_for(store, body), where.parent, opener=cast(urllib.request.OpenerDirector, keeping)
        )

    # The file has its size and its bytes still; only its time of modification moved.
    assert where.read_bytes() == body and where.stat().st_mtime_ns == later

    # What the store got is the file itself, but its last block is held back.
    assert 0 < len(keeping.kept) < len(body)
    assert keeping.kept == body[: len(keeping.kept)]


def test_what_send_file_answers_when_the_store_refuses_before_it_reads_the_body(store, tmp_path):
    """A store that answers the refusal of a link at once and closes, with the
    body of 40 MiB not read: the socket breaks while the body is sent, and the
    SDK still reads the answer."""
    body = body_of(40 * 1024 * 1024)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)
    store.refuse_unread = 1

    with pytest.raises(FileSetBusyError) as refused:
        file_transfer._send_file(link, where.parent)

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
        file_transfer._send_file(links[0], tmp_path)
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


class Clock:
    """The clock of the pacing as a test moves it: a wait moves the clock and
    takes no real second."""

    def __init__(self) -> None:
        self.now = 0.0
        self.waits: list[float] = []

    def read(self) -> float:
        return self.now

    def wait(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


def names_of(served) -> list[str]:
    """The calls the stand-in got, by name, in their order."""
    return [name for name, _ in served.requests]


def held_bodies(store) -> list[bytes]:
    """The bytes the store holds for the files of the set, sorted."""
    return sorted(
        version["body"]
        for version in store.versions
        if version["key"].startswith(f"sets/{IDENT}/files/")
    )


def folder(tmp_path, *files: tuple[str, bytes]) -> Path:
    """A folder under `tmp_path` with the files given, each by its path and its bytes."""
    for path, body in files:
        where = tmp_path / "folder" / path
        where.parent.mkdir(parents=True, exist_ok=True)
        where.write_bytes(body)
    return tmp_path / "folder"


def test_a_folder_is_sent_to_a_file_set_that_is_ready(store, served, tmp_path, capsys):
    where = folder(tmp_path, ("a.bin", b"faces"), ("b/c.txt", b"of the test"), ("a.txt", b""))

    sent = file_set_calls.send_files(where, label="a test")

    said = (sent.file_set_id, sent.state, sent.files, sent.label)
    assert said == (IDENT, "ready", 3, "a test")
    assert names_of(served) == [
        "CreateFileSet",
        "PutFileSetPage",
        "GetFileSetMissingFiles",
        "GetFileSetUploadLinks",
        "SealFileSet",
    ]
    assert held_bodies(store) == sorted([b"", b"faces", b"of the test"])
    assert capsys.readouterr().err == (
        f"nest: sending 3 files (16 bytes) as the file set {IDENT}. A send that ends before "
        f'the seal is taken up again with file_set_id="{IDENT}".\n'
    )


def _sealing(served, monkeypatch, before: Callable[[], None]) -> None:
    """Puts `before` before the seal of the stand-in: it runs when the seal is
    asked, before the check of the seal is made."""
    real = served.rpc.seal

    def seal(*args, **kwargs):
        before()
        return real(*args, **kwargs)

    monkeypatch.setattr(served.rpc, "seal", seal)


def test_a_manifest_that_breaks_a_rule_over_its_pages_at_the_seal_asks_to_start_again(
    store, served, tmp_path, monkeypatch
):
    """The files were sent and the seal found that the manifest breaks a rule over
    its pages: the send ends with `FileSetFilesError` whose reason is `manifest`
    and which says to start again. The seal is asked once, and the set stays in
    the state `uploading`: sending again does not help."""
    where = folder(tmp_path, ("a.bin", b"faces"))

    def before():
        # No manifest of two bytes can be under a bound of one byte: the rule
        # over the pages is broken when the seal checks the manifest.
        monkeypatch.setattr(manifest, "SET_MANIFEST_BYTES", 1)

    _sealing(served, monkeypatch, before)
    with pytest.raises(FileSetFilesError) as fault:
        file_set_calls.send_files(where)

    error = fault.value
    assert (error.reason, error.start_again) == ("manifest", True)
    assert str(error) == (
        "The manifest of the file set breaks a rule over its pages: its pages are "
        "together larger than a file set takes. Sending again does not help: delete "
        f"the file set and start a new one. The ID of the file set is {IDENT}."
    )
    assert names_of(served).count("SealFileSet") == 1
    assert served.service.state == "uploading"
    assert held_bodies(store) == [b"faces"]


def test_a_page_object_gone_at_the_seal_asks_to_start_again(
    store, served, tmp_path, monkeypatch, caplog
):
    """The object of a page is gone from the store when the seal is asked: the send
    ends with `FileSetFilesError` whose reason is `page` and which says to start
    again, with one warning on the logger of the file objects. The seal is asked
    once."""
    where = folder(tmp_path, ("a.bin", b"faces"))

    def before():
        store._delete(f"sets/{IDENT}/pages/0-{served.service.hashes[0]}", "null")

    _sealing(served, monkeypatch, before)
    with (
        caplog.at_level(logging.WARNING, logger="nest.file_objects"),
        pytest.raises(FileSetFilesError) as fault,
    ):
        file_set_calls.send_files(where)

    error = fault.value
    assert (error.reason, error.places, error.start_again) == ("page", (0,), True)
    assert str(error) == (
        "Page 0 in the file store is not the page that was accepted. Sending again "
        f"does not help: delete the file set and start a new one. "
        f"The ID of the file set is {IDENT}."
    )
    assert names_of(served).count("SealFileSet") == 1
    assert served.service.state == "uploading"
    [line] = caplog.records
    assert line.getMessage().count(IDENT) == 1


def test_a_file_missing_at_the_seal_ends_the_send_and_a_send_taken_up_again_seals_the_set(
    store, served, tmp_path, monkeypatch
):
    """One file did not reach the store and the seal found it missing: the send
    ends with `FileSetFilesError` whose reason is `missing`, which says to send
    the file and to ask for the seal again. The seal is asked once. A send that
    takes the set up again sends that file alone and seals the set."""
    where = folder(tmp_path, ("a.bin", b"faces"), ("b/c.txt", b"of the test"))
    real = file_transfer._send_file

    def sent(link, path, **kwargs):
        # The store has not got the second file when the seal is asked.
        return None if link.path == "b/c.txt" else real(link, path, **kwargs)

    monkeypatch.setattr(file_transfer, "_send_file", sent)
    with pytest.raises(FileSetFilesError) as fault:
        file_set_calls.send_files(where)

    error = fault.value
    assert (error.reason, error.places, error.start_again) == ("missing", (1,), False)
    assert str(error).startswith(
        "1 file of the manifest is not in the file store: at place 1. "
        "Send it and ask for the seal again;"
    )
    assert names_of(served).count("SealFileSet") == 1
    assert served.service.state == "uploading"
    assert held_bodies(store) == [b"faces"]
    monkeypatch.setattr(file_transfer, "_send_file", real)
    sealed = file_set_calls.send_files(where, file_set_id=IDENT)

    assert (sealed.file_set_id, sealed.state, sealed.files) == (IDENT, "ready", 2)
    assert names_of(served)[-5:] == [
        "GetFileSet",
        "GetFileSetPages",
        "GetFileSetMissingFiles",
        "GetFileSetUploadLinks",
        "SealFileSet",
    ]
    assert held_bodies(store) == sorted([b"faces", b"of the test"])


def test_the_files_are_sent_from_the_folder_that_was_opened_once_as_given(
    store, served, tmp_path, monkeypatch
):
    """The folder is opened once, as it was given, and nothing resolves its
    path. When the link that was given is made to point elsewhere after the
    walk, the files are still read from the folder that was opened."""
    real = folder(tmp_path, ("a.bin", b"faces"))
    other = tmp_path / "other"
    other.mkdir()
    (other / "a.bin").write_bytes(b"other")
    given = tmp_path / "given"
    given.symlink_to(real, target_is_directory=True)
    walk = file_transfer.walk

    def walked_then_moved(*args, **kwargs):
        answer = walk(*args, **kwargs)
        given.unlink()
        given.symlink_to(other, target_is_directory=True)
        return answer

    realpath = os.path.realpath
    resolved = []

    def counted(*args, **kwargs):
        resolved.append(args[0])
        return realpath(*args, **kwargs)

    monkeypatch.setattr(file_transfer, "walk", walked_then_moved)
    monkeypatch.setattr(os.path, "realpath", counted)

    sent = file_set_calls.send_files(given)

    assert (sent.state, sent.files) == ("ready", 1)
    assert resolved == []
    assert held_bodies(store) == [b"faces"]


def test_a_folder_changed_into_a_link_between_the_walk_and_the_upload_sends_nothing(
    store, served, tmp_path, monkeypatch
):
    """A folder of the walked folder is changed into a link to a folder outside
    after the walk and before the upload. The file of the same name in the
    folder outside is not sent: the file is opened through a handle of the
    walked folder. The error names the folder in the folder and nothing of the
    place the link points to."""
    where = folder(tmp_path, ("a.bin", b"faces"), ("data/notes.txt", b"inside"))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.txt").write_bytes(b"outside")
    real = file_transfer._send_file
    swapped: list[str] = []

    def sending(link, root, **kwargs):
        swapped.append(link.path)
        if len(swapped) == 1:
            (where / "data" / "notes.txt").unlink()
            (where / "data").rmdir()
            (where / "data").symlink_to(outside, target_is_directory=True)
        return real(link, root, **kwargs)

    monkeypatch.setattr(file_transfer, "_send_file", sending)

    with pytest.raises(InvalidManifestError) as refused:
        file_set_calls.send_files(where, jobs=1)

    # The file before it in the order was sent; the file behind the link was not.
    assert swapped == ["a.bin", "data/notes.txt"]
    said = str(refused.value)
    assert said.startswith(
        "The folder data is a symbolic link, which is not sent. The ID of the file set is "
    )
    assert "outside" not in said and "inside" not in said
    assert held_bodies(store) == [b"faces"]
    assert "SealFileSet" not in names_of(served)


LOST = (grpc.StatusCode.UNAVAILABLE, "connection reset")
"""How a call ends when the connection to the Controller was lost."""


@pytest.mark.parametrize(
    ("given", "wrong", "said"),
    [
        ({"label": 1}, TypeError, "label is text."),
        ({"file_set_id": 1}, TypeError, "file_set_id is text."),
        ({"jobs": "4"}, TypeError, "jobs is a whole number."),
        ({"jobs": True}, TypeError, "jobs is a whole number."),
        ({"jobs": 0}, ValueError, "jobs is from 1 to 16."),
        ({"jobs": 17}, ValueError, "jobs is from 1 to 16."),
        ({"file_set_id": "no ID"}, ValueError, "file_set_id is not a valid UUID"),
        ({"label": "x" * 201}, ValueError, "at most 200"),
    ],
)
def test_an_argument_that_is_wrong_ends_the_send_before_any_call(
    served, tmp_path, given, wrong, said
):
    where = folder(tmp_path, ("a.bin", b"faces"))

    with pytest.raises(wrong, match=said):
        file_set_calls.send_files(where, **given)

    assert served.requests == []


def test_a_link_refused_twice_is_taken_at_its_third_try(store, served, tmp_path):
    where = folder(tmp_path, ("a.bin", b"faces"))
    store.refuse_links = 2

    sent = file_set_calls.send_files(where)

    assert (sent.state, sent.files) == ("ready", 1)
    assert held_bodies(store) == [b"faces"]
    assert names_of(served).count("GetFileSetUploadLinks") == 3


def test_a_link_refused_three_times_ends_the_send_and_the_seal_is_not_asked(
    store, served, tmp_path
):
    where = folder(tmp_path, ("a.bin", b"faces"))
    store.refuse_links = 3

    with pytest.raises(FileSetBusyError) as refused:
        file_set_calls.send_files(where)

    assert str(refused.value) == (
        "The link of the file a.bin (place 0) was refused 3 times by the file store; "
        f"ask again later. The ID of the file set is {IDENT}."
    )
    assert vars(refused.value)["file_set_id"] == IDENT
    assert names_of(served).count("GetFileSetUploadLinks") == 3
    assert "SealFileSet" not in names_of(served)
    assert held_bodies(store) == []


def test_a_label_given_with_a_file_set_id_is_refused_before_any_call(store, served, tmp_path):
    """`label` names a new file set. Given with `file_set_id`, it ends the
    send with `ValueError` before the folder is walked and before any call."""
    where = folder(tmp_path, ("a.bin", b"faces"))

    with pytest.raises(ValueError) as refused:
        file_set_calls.send_files(where, label="a name", file_set_id=IDENT)

    assert str(refused.value) == (
        "label names a new file set, so it is not given with file_set_id."
    )
    assert not hasattr(refused.value, "file_set_id")
    assert names_of(served) == []


def test_an_error_before_the_file_set_was_made_names_no_file_set(store, served, tmp_path):
    """A pattern of `exclude` that matches no file ends the send before any
    call: the error has no `file_set_id` and names none."""
    where = folder(tmp_path, ("a.bin", b"faces"))

    with pytest.raises(ValueError) as refused:
        file_set_calls.send_files(where, exclude=("*.none",))

    assert str(refused.value) == 'The pattern "*.none" of exclude matches no file in the folder.'
    assert not hasattr(refused.value, "file_set_id")
    assert names_of(served) == []


GONE = (grpc.StatusCode.NOT_FOUND, "There is no such file set.", "not_found")
"""How the service ends the read of a file set that is not there."""

FIRST_READS = [
    ("GetFileSet", GONE, FileSetNotFoundError),
    (
        "GetFileSet",
        (grpc.StatusCode.PERMISSION_DENIED, "said the service"),
        RemoteAccessDeniedError,
    ),
    ("GetFileSetPages", GONE, FileSetNotFoundError),
    ("GetFileSetPages", LOST, ConnectionError),
]
"""The first reads of a file set taken up again that can end the send, each
with how it ends in the test below."""


@pytest.mark.parametrize(
    "call, ending, wrong",
    FIRST_READS,
    ids=["no such set", "set refused", "no pages of a set", "pages lost"],
)
def test_an_error_of_the_first_read_of_a_file_set_taken_up_again_names_that_set(
    store, served, tmp_path, call, ending, wrong
):
    """With `file_set_id` given, an error of the first read of that file set
    ends the send before any page is put. The ID is set as soon as it is
    given: the error names the file set, in `file_set_id` and at the end
    of its text."""
    where = folder(tmp_path, ("a.bin", b"faces"))
    served.endings[call] = [ending]

    with pytest.raises(wrong) as refused:
        file_set_calls.send_files(where, file_set_id=IDENT)

    assert vars(refused.value)["file_set_id"] == IDENT
    assert str(refused.value).endswith(f"The ID of the file set is {IDENT}.")
    assert names_of(served)[-1] == call and "PutFileSetPage" not in names_of(served)


def test_the_error_of_a_file_that_could_not_be_sent_keeps_its_fields_through_a_copy(
    store, served, tmp_path, monkeypatch
):
    """The error ends a send in a worker process too, where it comes back as
    a copy: the copy keeps the text, `path`, `place`, `status` and
    `file_set_id`. The store answers 503 to each of the three tries of the
    file, which wait no second here."""
    where = folder(tmp_path, ("a.bin", b"faces"))
    monkeypatch.setattr(file_set_calls, "_halt", lambda stopped, seconds: stopped.is_set())
    store.then(status=503, times=3)

    with pytest.raises(FileTransferError) as refused:
        file_set_calls.send_files(where)

    error = refused.value
    copy = pickle.loads(pickle.dumps(error))

    assert type(copy) is FileTransferError
    assert (
        str(copy)
        == str(error)
        == (
            f"The file a.bin (place 0) could not be sent: the file store answered HTTP 503. "
            f"It was tried 3 times. The ID of the file set is {IDENT}."
        )
    )
    assert (copy.path, copy.place, copy.status, copy.file_set_id) == ("a.bin", 0, 503, IDENT)
    assert vars(copy) == vars(error)


def test_a_real_failed_send_receiving_503_has_structured_retryability(
    store, served, tmp_path, monkeypatch
):
    where = folder(tmp_path, ("a.bin", b"faces"))
    monkeypatch.setattr(file_set_calls, "_halt", lambda stopped, seconds: stopped.is_set())
    store.then(status=503, times=3)

    with pytest.raises(FileTransferError) as refused:
        file_set_calls.send_files(where)

    error = refused.value
    assert (error.again, error.status, error.path, error.place) == (True, 503, "a.bin", 0)
    assert store.link_requests == ["PUT"] * 3
    assert "It was tried 3 times." in str(error)


@pytest.mark.parametrize("wrong", ["a link in the folder", "no folder"])
def test_an_error_of_the_walk_names_the_file_set_given(store, served, tmp_path, wrong):
    """With `file_set_id` given, an error of the walk, and one of the folder
    given, ends the send before any call: both have the ID of that set as
    `file_set_id` and name it in their last sentence."""
    where = folder(tmp_path, ("a.bin", b"faces"))
    if wrong == "a link in the folder":
        ended = InvalidManifestError
        (where / "link").symlink_to(where / "a.bin")
    else:
        ended = ValueError
        where = where / "a.bin"

    with pytest.raises(ended) as refused:
        file_set_calls.send_files(where, file_set_id=IDENT)

    assert vars(refused.value)["file_set_id"] == IDENT
    assert str(refused.value).endswith(f"The ID of the file set is {IDENT}.")
    assert names_of(served) == []


def test_no_line_is_on_stderr_before_the_file_set_is_made(store, served, tmp_path, capsys):
    """The one line on stderr comes once the file set is made. A send that
    ends before the first call, and one whose first call fails, write nothing
    there."""
    where = folder(tmp_path, ("a.bin", b"faces"))

    with pytest.raises(ValueError):
        file_set_calls.send_files(where, exclude=("*.none",))

    assert capsys.readouterr().err == ""

    served.endings["CreateFileSet"] = [(grpc.StatusCode.PERMISSION_DENIED, "said the service")]

    with pytest.raises(RemoteAccessDeniedError):
        file_set_calls.send_files(where)

    assert capsys.readouterr().err == ""
    assert names_of(served) == ["CreateFileSet"]


def test_the_files_of_a_round_that_have_not_started_are_dropped_when_the_round_failed(
    store, served, tmp_path, monkeypatch
):
    """The first file of the round ends it with an error. The files after it
    have not started: they are not sent, nothing of them is in the store, and
    the seal is not asked."""
    where = folder(tmp_path, *((f"f{number}", b"f") for number in range(4)))
    real = file_transfer._send_file
    tried = []

    def first_changed(link, path, **kwargs):
        tried.append(link.path.rsplit("/", 1)[-1])
        if link.path.rsplit("/", 1)[-1] == "f0":
            raise FileChangedError("The file f0 changed while the folder was sent.")
        return real(link, path, **kwargs)

    monkeypatch.setattr(file_transfer, "_send_file", first_changed)

    with pytest.raises(FileChangedError, match="f0 changed"):
        file_set_calls.send_files(where, jobs=1)

    assert tried == ["f0"]
    assert held_bodies(store) == []
    assert names_of(served)[-1] == "GetFileSetUploadLinks"


def test_a_file_changed_after_its_links_were_asked_ends_the_send_before_the_seal(
    store, served, tmp_path, monkeypatch
):
    where = folder(tmp_path, ("a.bin", b"faces"))
    real = file_set_calls.upload_links

    def asked_then_changed(*args, **kwargs):
        answer = real(*args, **kwargs)
        (where / "a.bin").write_bytes(b"other")
        return answer

    monkeypatch.setattr(file_set_calls, "upload_links", asked_then_changed)

    with pytest.raises(FileChangedError, match="a.bin changed while the folder was sent"):
        file_set_calls.send_files(where)

    assert "SealFileSet" not in names_of(served)
    assert held_bodies(store) == []


def test_the_file_being_sent_when_the_round_failed_stops_and_a_send_taken_up_again_sends_all(
    store, served, tmp_path, monkeypatch
):
    """Two files are sent at a time. The first ends the round with an error
    while the second waits to be read: that one stops before any of it is
    read, the two others have not started and are dropped, and nothing is in
    the store. A send that takes the set up again sends the four files and
    seals the set."""
    where = folder(tmp_path, *((f"f{number}", b"f") for number in range(4)))
    real = file_transfer._send_file
    started, let_go = Event(), Event()

    def one_fails_and_one_waits(link, path, **kwargs):
        if link.path.rsplit("/", 1)[-1] == "f0":
            # The second file is being sent when the first fails.
            assert started.wait(30)
            # The second file goes on a third of a second later: the round is
            # stopped by then, whatever the order of the two threads.
            Timer(0.3, let_go.set).start()
            raise FileChangedError("The file f0 changed while the folder was sent.")
        if link.path.rsplit("/", 1)[-1] == "f1":
            started.set()
            assert let_go.wait(30)
        return real(link, path, **kwargs)

    monkeypatch.setattr(file_transfer, "_send_file", one_fails_and_one_waits)

    with pytest.raises(FileChangedError, match="f0 changed"):
        file_set_calls.send_files(where, jobs=2)

    assert held_bodies(store) == []
    assert "SealFileSet" not in names_of(served)

    monkeypatch.setattr(file_transfer, "_send_file", real)
    sent = file_set_calls.send_files(where, file_set_id=IDENT)

    assert (sent.state, sent.files) == ("ready", 4)
    assert held_bodies(store) == [b"f"] * 4


NEVER_SENT = (grpc.StatusCode.UNAVAILABLE, "failed to connect to all addresses")
"""The ending of a call for which gRPC made no connection: nothing reached the
Controller."""


@pytest.mark.parametrize("ending", [LOST, NEVER_SENT], ids=["a lost answer", "a call never sent"])
def test_a_page_whose_call_was_lost_or_never_sent_is_sent_again_when_it_was_not_accepted(
    served, tmp_path, ending
):
    """The page is sent again after the pages accepted were read, when its call
    ended without saying whether the Controller took it: with a lost answer,
    which raises `FileSetUnknownError`, and with a call for which no connection
    was made, which raises `ConnectionError`."""
    where = folder(tmp_path, ("a.bin", b"faces"))
    served.endings["PutFileSetPage"] = [ending]

    sent = file_set_calls.send_files(where)

    assert sent.state == "ready"
    assert names_of(served) == [
        "CreateFileSet",
        "PutFileSetPage",
        "GetFileSetPages",
        "PutFileSetPage",
        "GetFileSetMissingFiles",
        "GetFileSetUploadLinks",
        "SealFileSet",
    ]


def test_a_page_the_controller_accepted_is_not_sent_again_when_its_answer_was_lost(
    served, tmp_path
):
    where = folder(tmp_path, ("a.bin", b"faces"))
    served.late["PutFileSetPage"] = [LOST]

    sent = file_set_calls.send_files(where)

    assert sent.state == "ready"
    assert names_of(served) == [
        "CreateFileSet",
        "PutFileSetPage",
        "GetFileSetPages",
        "GetFileSetMissingFiles",
        "GetFileSetUploadLinks",
        "SealFileSet",
    ]


def test_a_file_set_is_not_made_again_when_no_page_can_be_sent_after_a_lost_answer(
    served, tmp_path
):
    where = folder(tmp_path, ("a.bin", b"faces"))
    served.endings["PutFileSetPage"] = [LOST]
    served.endings["GetFileSetPages"] = [LOST]

    with pytest.raises(ConnectionError):
        file_set_calls.send_files(where)

    assert names_of(served) == ["CreateFileSet", "PutFileSetPage", "GetFileSetPages"]


@pytest.mark.parametrize("ending", [LOST, NEVER_SENT], ids=["a lost answer", "a call never sent"])
def test_five_answers_of_one_page_lost_in_a_row_end_the_send(served, tmp_path, monkeypatch, ending):
    """The answer of the page is lost five times in a row: the fifth ends the
    send with `FileSetUnknownError`, which names the file set and the page. The
    error of the last call is neither its cause nor its context. Before it the
    SDK waits as after a refusal with no kind: 2, 4, 8 and 16 seconds. The
    seal is not asked."""
    where = folder(tmp_path, ("a.bin", b"faces"))
    served.endings["PutFileSetPage"] = [ending] * 5
    waits = []
    monkeypatch.setattr(file_set_calls, "_sleep", waits.append)

    with pytest.raises(FileSetUnknownError) as unknown:
        file_set_calls.send_files(where)

    assert str(unknown.value) == (
        "Nest cannot say whether page 0 of the manifest of the file set "
        f"{IDENT} was added: the answers of 5 calls that send it in a row were lost. "
        f'Send the folder again with file_set_id="{IDENT}" to take the send up again.'
    )
    assert unknown.value.__cause__ is None and unknown.value.__context__ is None
    # A call that was never sent has waits of the SDK's own before it, each
    # shorter than 2 seconds.
    assert [wait for wait in waits if wait >= 2.0] == [2.0, 4.0, 8.0, 16.0]
    assert waits == [2.0, 4.0, 8.0, 16.0] or ending == NEVER_SENT
    assert names_of(served) == [
        "CreateFileSet",
        *["PutFileSetPage", "GetFileSetPages"] * 4,
        "PutFileSetPage",
    ]
    assert served.service.state == "uploading"


@pytest.mark.parametrize("lost", [1, 2, 4])
def test_a_page_taken_after_lost_answers_starts_the_count_again(served, monkeypatch, lost):
    """Three pages in a row each lose `lost` answers and are taken by the call
    after. More answers were lost than five, but never five for one page in a
    row: all four pages are put and no error is raised. The pages and the
    puts are stand-ins that take what the loop gives them."""
    entry = manifest.Entry("a.bin", 5, hashlib.sha256(b"faces").hexdigest())
    made = [manifest.page([entry], number) for number in range(4)]
    taken: set[int] = set()
    tries: dict[int, int] = {}

    def put(act, ident, data):
        number = made.index(data)
        tries[number] = tries.get(number, 0) + 1
        if number < 3 and tries[number] <= lost:
            raise FileSetUnknownError("The answer of the call was lost.")
        taken.add(number)

    def pages_of(act, ident):
        return tuple(manifest.page_hash(made[number]) for number in sorted(taken))

    waits = []
    monkeypatch.setattr(file_set_calls, "put_page", put)
    monkeypatch.setattr(file_set_calls, "pages", pages_of)
    monkeypatch.setattr(file_set_calls, "_sleep", waits.append)

    with _Act() as act:
        file_set_calls._put_pages(act, IDENT, made, 0)

    assert taken == {0, 1, 2, 3}
    assert tries == {0: lost + 1, 1: lost + 1, 2: lost + 1, 3: 1}
    assert waits == [2.0, 4.0, 8.0, 16.0][:lost] * 3


def test_lost_answers_of_pages_that_were_taken_all_the_same_do_not_add_up(monkeypatch):
    """Six pages in a row each lose the answer of their only call, and each was
    taken all the same, as the pages read after the lost answer say. More
    answers were lost than five, but never two for one page: no page is sent
    again, no error is raised and the SDK waits two seconds after each lost
    answer, never four or more. The puts and the pages read are stand-ins."""
    entry = manifest.Entry("a.bin", 5, hashlib.sha256(b"faces").hexdigest())
    made = [manifest.page([entry], number) for number in range(6)]
    taken: set[int] = set()
    tries: dict[int, int] = {}

    def put(act, ident, data):
        number = made.index(data)
        tries[number] = tries.get(number, 0) + 1
        taken.add(number)
        raise FileSetUnknownError("The answer of the call was lost.")

    def pages_of(act, ident):
        return tuple(manifest.page_hash(made[number]) for number in sorted(taken))

    waits = []
    monkeypatch.setattr(file_set_calls, "put_page", put)
    monkeypatch.setattr(file_set_calls, "pages", pages_of)
    monkeypatch.setattr(file_set_calls, "_sleep", waits.append)

    with _Act() as act:
        file_set_calls._put_pages(act, IDENT, made, 0)

    assert taken == set(range(6))
    assert tries == {number: 1 for number in range(6)}
    assert waits == [2.0] * 6


@pytest.mark.parametrize("jobs", [2, 4])
def test_the_files_are_sent_at_most_jobs_at_a_time(store, served, tmp_path, monkeypatch, jobs):
    where = folder(tmp_path, *((f"f{number}", b"f") for number in range(2 * jobs)))
    real = file_transfer._send_file
    inside = Barrier(jobs)

    def together(link, path, **kwargs):
        # The send waits until `jobs` files are being sent at the same time.
        inside.wait(timeout=30)
        return real(link, path, **kwargs)

    monkeypatch.setattr(file_transfer, "_send_file", together)

    assert file_set_calls.send_files(where, jobs=jobs).state == "ready"

    assert held_bodies(store) == [b"f"] * (2 * jobs)


class _NoObjects:
    """The objects of a file set for a test where no file is sent: every page is
    new, and the check at a seal passes over any pages."""

    def put_page(self, set_id: str, number: int, data: bytes) -> bool:
        return True

    def listed(self, set_id: str, first: int = 0, last: int | None = None) -> dict[int, int]:
        return {}

    def check(self, set_id: str, hashes: list[str]) -> int:
        return 0


def test_a_hundred_pages_are_sent_in_202_calls_paced_after_the_first_twenty(
    served, tmp_path, monkeypatch
):
    """No file is sent and the store is not asked in this test. A page holds two
    files, so that a hundred pages stay small; the objects of the stand-in answer
    that every page is new and that the check at a seal passes; the SDK is told
    that no file is missing. So a send makes one call by page for its files
    missing and asks for no link."""

    monkeypatch.setattr(manifest, "PAGE_FILES", 2)
    where = folder(tmp_path, *((f"f{number:03}", b"f") for number in range(200)))
    monkeypatch.setattr(served.service, "objects_kept", _NoObjects())
    real = file_set_calls.missing

    def nothing_missing(act, ident, number):
        real(act, ident, number)
        return ()

    monkeypatch.setattr(file_set_calls, "missing", nothing_missing)
    clock = Clock()
    monkeypatch.setattr(file_set_calls, "_now", clock.read)
    monkeypatch.setattr(file_set_calls, "_sleep", clock.wait)
    # The rate is one for the process, and its last places are moments of the real
    # clock of the tests before this one: this test starts with no place taken.
    monkeypatch.setattr(file_set_calls._rate, "_sent", deque(maxlen=file_set_calls.PACE_BURST))

    assert file_set_calls.send_files(where).state == "ready"

    # A set made, a page put and its missing files asked for a hundred times each,
    # and the seal: 202 calls, 182 of them after the first twenty, in windows of
    # twenty calls and five seconds.
    assert len(served.requests) == 202
    assert "GetFileSetUploadLinks" not in names_of(served)
    assert clock.waits == [5.0] * 10


def two_pages(store, served, tmp_path, monkeypatch) -> Path:
    """A folder of four pages of two files whose first send ended at the links
    of its second page: its pages are accepted and the files of its first page
    are in the store."""
    monkeypatch.setattr(manifest, "PAGE_FILES", 2)
    where = folder(tmp_path, *((f"f{number:03}", b"f") for number in range(8)))
    served.endings["GetFileSetUploadLinks"] = [None, LOST]

    with pytest.raises(ConnectionError):
        file_set_calls.send_files(where)

    assert held_bodies(store) == [b"f"] * 2
    return where


def test_a_set_taken_up_again_sends_the_pages_after_and_the_files_missing(
    store, served, tmp_path, monkeypatch
):
    where = two_pages(store, served, tmp_path, monkeypatch)
    for number in range(8, 12):
        (where / f"f{number:03}").write_bytes(b"f")
    before = len(served.requests)

    sent = file_set_calls.send_files(where, file_set_id=IDENT)

    again = names_of(served)[before:]
    assert (sent.file_set_id, sent.state, sent.files) == (IDENT, "ready", 12)
    assert again[:3] == ["GetFileSet", "GetFileSetPages", "PutFileSetPage"]
    assert "CreateFileSet" not in again
    # The pages 4 and 5 are put, and only the five pages with a file missing are
    # asked for their links: the files of page 0 were sent before.
    assert again.count("PutFileSetPage") == 2
    assert again.count("GetFileSetMissingFiles") == 6
    assert again.count("GetFileSetUploadLinks") == 5
    assert again[-1] == "SealFileSet"
    assert held_bodies(store) == [b"f"] * 12


def test_the_comparison_ends_a_send_that_takes_a_set_up_again_before_any_page_is_sent(
    store, served, tmp_path, monkeypatch
):
    where = two_pages(store, served, tmp_path, monkeypatch)
    (where / "f002").write_bytes(b"other")
    before = len(served.requests)

    with pytest.raises(FileChangedError) as changed:
        file_set_calls.send_files(where, file_set_id=IDENT)

    assert str(changed.value) == (
        "The folder is not the one of page 1 that the file set accepted: f002 is the first "
        "file of that page in the folder as it is now. Send the folder again as a new file set. "
        f"The ID of the file set is {IDENT}."
    )
    assert vars(changed.value)["file_set_id"] == IDENT
    assert names_of(served)[before:] == ["GetFileSet", "GetFileSetPages"]
    assert held_bodies(store) == [b"f"] * 2


def test_a_folder_above_the_root_swapped_before_the_upload_changes_nothing_that_is_sent(
    store, served, tmp_path, monkeypatch
):
    """The folder is given as `a/folder`. After its walk and before the first
    file is sent, `a` is moved away and a link to another folder takes its
    place, where `folder` holds a file of the same name and another content.
    The root was opened once, before the walk, and its handle is kept: the
    file sent is the one that was walked. The send ends ready and the store
    holds the bytes of that file."""
    above = tmp_path / "a"
    where = above / "folder"
    where.mkdir(parents=True)
    (where / "a.bin").write_bytes(b"faces")
    other = tmp_path / "b" / "folder"
    other.mkdir(parents=True)
    (other / "a.bin").write_bytes(b"other")
    real = file_transfer._send_file

    def send(link, root, **kwargs):
        if not above.is_symlink():
            above.rename(tmp_path / "moved")
            above.symlink_to(tmp_path / "b", target_is_directory=True)
        return real(link, root, **kwargs)

    monkeypatch.setattr(file_transfer, "_send_file", send)

    sent = file_set_calls.send_files(where)

    assert (sent.state, sent.files) == ("ready", 1)
    assert held_bodies(store) == [b"faces"]


def test_a_set_that_is_ready_is_answered_as_it_was_read_when_its_folder_is_sent_again(
    store, served, tmp_path
):
    """The set is ready and every page of the folder is one it accepted: the set
    that was read is the answer. No page is put, no file is sent and the seal
    is not asked."""
    where = folder(tmp_path, ("a.bin", b"faces"))
    assert file_set_calls.send_files(where).state == "ready"
    before = len(served.requests)

    sent = file_set_calls.send_files(where, file_set_id=IDENT)

    assert (sent.file_set_id, sent.state) == (IDENT, "ready")
    assert names_of(served)[before:] == ["GetFileSet", "GetFileSetPages"]
    assert held_bodies(store) == [b"faces"]
    assert served.service.state == "ready"


def test_a_folder_with_more_pages_than_a_ready_set_accepted_ends_with_file_changed(
    store, served, tmp_path, monkeypatch
):
    """The set is ready, and the pages read say it accepted none while the
    folder has one: the pages of the folder and those the set accepted differ
    in their number, so no page is put and the send ends with `FileChangedError`,
    which names the set."""
    where = folder(tmp_path, ("a.bin", b"faces"))
    assert file_set_calls.send_files(where).state == "ready"
    before = len(served.requests)
    monkeypatch.setattr(file_set_calls, "pages", lambda act, ident: ())

    with pytest.raises(FileChangedError) as changed:
        file_set_calls.send_files(where, file_set_id=IDENT)

    assert str(changed.value) == (
        "The folder is not the one of every page the file set accepted: it has 1 page "
        f"now and the file set accepted 0. Send the folder again as a new file set. "
        f"The ID of the file set is {IDENT}."
    )
    assert vars(changed.value)["file_set_id"] == IDENT
    # The pages are a stand-in here: the call for them does not reach the service.
    assert names_of(served)[before:] == ["GetFileSet"]


def test_ctrl_c_on_a_set_that_is_ready_prints_no_line_to_take_it_up_again(
    store, served, tmp_path, monkeypatch, capfd
):
    """The set is ready and is sent again with its ID. Ctrl+C comes after the
    SDK read that the set is ready: the send ends, and the line that says how
    to take a send up again is not printed, as there is nothing to take up.
    That line is printed when Ctrl+C comes before the set was read: the SDK
    knows nothing of the set then."""
    where = folder(tmp_path, ("a.bin", b"faces"))
    assert file_set_calls.send_files(where).state == "ready"
    real = file_transfer.compare_pages

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(file_transfer, "compare_pages", interrupt)
    with pytest.raises(KeyboardInterrupt):
        file_set_calls.send_files(where, file_set_id=IDENT)
    assert "Take it up again" not in capfd.readouterr().err

    monkeypatch.setattr(file_transfer, "compare_pages", real)
    monkeypatch.setattr(file_set_calls, "get", interrupt)
    with pytest.raises(KeyboardInterrupt):
        file_set_calls.send_files(where, file_set_id=IDENT)
    assert capfd.readouterr().err.endswith(
        f"nest: the send of the file set {IDENT} stopped before the seal. "
        f'Take it up again with file_set_id="{IDENT}".\n'
    )


def test_a_file_that_starts_not_after_a_refusal_that_does_not_count_is_sent_in_the_next_round(
    store, served, tmp_path, monkeypatch
):
    """Three files, one at a time. In the first round the link of the first file
    ran out before its request began, and the store refuses it: that refusal
    does not count, and no more file of the round starts. The second file is
    asked to start only after that: it starts not, and it is not taken for a
    file that was stored. The next round sends the three files."""
    names = ("a.bin", "b.bin", "c.bin")
    where = folder(tmp_path, *((name, name.encode()) for name in names))
    moved, began, gate = [0.0], [], Event()
    monkeypatch.setattr(file_set_calls, "_now", lambda: time.monotonic() + moved[0])
    monkeypatch.setattr(file_set_calls, "_sleep", lambda seconds: None)
    monkeypatch.setattr(file_set_calls._rate, "pace", lambda: 0.0)
    real_round, real_send = file_set_calls._sent, file_transfer._send_file

    def round_of(links, root, jobs, tries, entries, issued):
        if not moved[0]:
            # The links of the first round run out before their files begin.
            moved[0] += file_set_calls.LINK_COUNTED_SECONDS + 1.0
            store.refuse_links += 1
        return real_round(links, root, jobs, tries, entries, issued)

    def noted(link, path, **kwargs):
        began.append(link.place)
        return real_send(link, path, **kwargs)

    class Held(ThreadPoolExecutor):
        """A pool of the first round in which the file of place 1 starts only
        when the round asks to cancel it, which it does after the refusal that
        does not count; that file is not cancelled then."""

        rounds = 0

        def __init__(self, max_workers):
            super().__init__(max_workers)
            Held.rounds += 1
            self.first = Held.rounds == 1

        def submit(self, fn, /, *args, **kwargs):
            if not self.first or args[0].place != 1:
                return super().submit(fn, *args, **kwargs)

            def start():
                gate.wait(5)
                return fn(*args, **kwargs)

            def cancel():
                gate.set()
                return False

            future = super().submit(start)
            future.cancel = cancel
            return future

    monkeypatch.setattr(file_set_calls, "_sent", round_of)
    monkeypatch.setattr(file_transfer, "_send_file", noted)
    monkeypatch.setattr(file_set_calls, "ThreadPoolExecutor", Held)

    sent = file_set_calls.send_files(where, jobs=1)

    assert (sent.state, sent.files) == ("ready", 3)
    assert held_bodies(store) == sorted(name.encode() for name in names)
    assert names_of(served).count("GetFileSetUploadLinks") == 2
    # The second file began only in the second round.
    assert began == [0, 0, 1, 2]
    assert gate.is_set()


def test_no_file_starts_after_a_refusal_that_does_not_count_while_the_caller_waits(
    store, served, tmp_path, monkeypatch
):
    """Three files, one at a time. The store refuses the link of the first file,
    and that refusal does not count. The thread of the caller gets the answer
    of that file only after the two tasks that wait ended: the worker that saw
    the refusal closes the gate to start files itself, so the other two files
    of that round start not."""
    WAIT_SECONDS = 30.0
    """How long the caller waits for the two tasks that wait; then the test fails."""
    names = ("a.bin", "b.bin", "c.bin")
    where = folder(tmp_path, *((name, name.encode()) for name in names))
    moved, began, let_go, given = [0.0], [], Event(), [0]
    monkeypatch.setattr(file_set_calls, "_now", lambda: time.monotonic() + moved[0])
    monkeypatch.setattr(file_set_calls, "_sleep", lambda seconds: None)
    monkeypatch.setattr(file_set_calls._rate, "pace", lambda: 0.0)
    real_done, real_round, real_send = (
        file_set_calls.as_completed,
        file_set_calls._sent,
        file_transfer._send_file,
    )

    def round_of(links, root, jobs, tries, entries, issued):
        if not moved[0]:
            # The links of the first round run out before their files begin.
            moved[0] += file_set_calls.LINK_COUNTED_SECONDS + 1.0
            store.refuse_links += 1
        return real_round(links, root, jobs, tries, entries, issued)

    def noted(link, path, **kwargs):
        began.append((link.path, not let_go.is_set()))
        return real_send(link, path, **kwargs)

    def held(futures):
        """`as_completed` of the first round: the first future goes to the caller
        only after the two tasks that wait ended. Until then the caller cannot
        drop a file or close the gate itself."""
        done = real_done(futures)
        given[0] += 1
        first = next(done)
        if given[0] == 1 and not let_go.wait(WAIT_SECONDS):
            raise AssertionError(
                f"The two tasks that wait did not end in {WAIT_SECONDS:g} seconds."
            )
        yield first
        yield from done

    class Ended(ThreadPoolExecutor):
        """A pool of the first round that counts the tasks after the first file:
        the caller is let go when both ended."""

        rounds, ended = 0, 0

        def __init__(self, max_workers):
            super().__init__(max_workers)
            Ended.rounds += 1
            self.first = Ended.rounds == 1

        def submit(self, fn, /, *args, **kwargs):
            if not self.first or args[0].place == 0:
                return super().submit(fn, *args, **kwargs)

            def ended():
                try:
                    return fn(*args, **kwargs)
                finally:
                    Ended.ended += 1
                    if Ended.ended == 2:
                        let_go.set()

            return super().submit(ended)

    monkeypatch.setattr(file_set_calls, "_sent", round_of)
    monkeypatch.setattr(file_transfer, "_send_file", noted)
    monkeypatch.setattr(file_set_calls, "ThreadPoolExecutor", Ended)
    monkeypatch.setattr(file_set_calls, "as_completed", held)

    sent = file_set_calls.send_files(where, jobs=1)

    assert (sent.state, sent.files) == ("ready", 3)
    # Only the first file began while the caller was held back, after its
    # refusal; the three files began again in the next round.
    assert began == [(names[0], True), *((name, False) for name in names)]
    assert given == [2]
    assert held_bodies(store) == sorted(name.encode() for name in names)


def test_the_lock_holds_the_gate_from_its_check_to_the_beginning_of_a_file(
    store, tmp_path, monkeypatch
):
    """Two files, sent by two workers. The first file began and is being sent.
    The worker of the second file then checks the gate and is about to note
    that the file began. Only then does the first file refuse: a refusal that
    does not count, and the worker that sees it closes the gate. One lock
    holds from the check to the note and around the closing, so the gate is
    not closed in between: the second file began before the gate was closed,
    and it is sent."""
    where = folder(tmp_path, ("a.bin", b"faces"), ("b.bin", b"other"))
    walked = file_transfer.walk(where)
    links = [
        link_for(store, body, name, place)
        for place, (name, body) in enumerate([("a.bin", b"faces"), ("b.bin", b"other")])
    ]
    # The links ran out before their files began: no refusal counts.
    issued = {place: file_set_calls._now() - 31.0 for place in (0, 1)}
    inside, checking, closed = Event(), Event(), Event()
    seen, asked = [], []
    real_now, real_send = file_set_calls._now, file_transfer._send_file

    class Noted(Event):
        """An event of the round that tells when it was set."""

        def set(self) -> None:
            closed.set()
            super().set()

    class Second(ThreadPoolExecutor):
        """A pool whose task of the second file starts only when the first file
        is being sent."""

        def submit(self, fn, /, *args, **kwargs):
            if args[0].place != 1:
                return super().submit(fn, *args, **kwargs)

            def after():
                assert inside.wait(5.0)
                return fn(*args, **kwargs)

            return super().submit(after)

    def now() -> float:
        # Called when a file is noted as begun, with the lock of the gate held.
        # The call of the first file passes. That of the second file lets the
        # first refuse from here, and waits to see whether the gate can be
        # closed meanwhile.
        if not inside.is_set():
            return real_now()
        checking.set()
        seen.append(closed.wait(1.0))
        return real_now()

    def send(link, path, **kwargs):
        asked.append(link.path)
        if link.place == 0:
            inside.set()
            assert checking.wait(5.0)
            raise file_transfer._refused(link, 1)
        return real_send(link, path, **kwargs)

    monkeypatch.setattr(file_set_calls, "_now", now)
    monkeypatch.setattr(file_transfer, "_send_file", send)
    monkeypatch.setattr(file_set_calls, "Event", Noted)
    monkeypatch.setattr(file_set_calls, "ThreadPoolExecutor", Second)

    again = file_set_calls._sent(links, where, 2, {}, walked.entries, issued)

    assert again == (links[0],)
    assert sorted(asked) == ["a.bin", "b.bin"]
    assert (seen, closed.is_set()) == ([False], True)


def test_the_third_refusal_that_counts_stops_the_round_before_the_caller_knows(
    store, tmp_path, monkeypatch
):
    """Two files, one at a time. The store refused the first file twice before;
    its third refusal that counts ends the send. The worker that sees it stops
    the round itself, before the thread of the caller reads that answer: the
    second file, which waits in the queue, does not start. The caller gets its
    first answer only after the task of the second file ended."""
    where = folder(tmp_path, ("a.bin", b"faces"), ("b.bin", b"other"))
    walked = file_transfer.walk(where)
    links = [
        link_for(store, body, name, place)
        for place, (name, body) in enumerate([("a.bin", b"faces"), ("b.bin", b"other")])
    ]
    issued = {place: file_set_calls._now() for place in (0, 1)}
    tries = {0: file_set_calls.LINK_TRIES - 1}
    ended, asked = Event(), []
    real_done, real_send = file_set_calls.as_completed, file_transfer._send_file

    def held(futures):
        """`as_completed` of the round: the caller gets the first future only
        after the task of the second file ended."""
        done = real_done(futures)
        first = next(done)
        assert ended.wait(5.0), "The task of the second file did not end."
        yield first
        yield from done

    def send(link, path, **kwargs):
        asked.append(link.path)
        return real_send(link, path, **kwargs)

    class Ended(ThreadPoolExecutor):
        """A pool that tells when the task of the second file ended."""

        def submit(self, fn, /, *args, **kwargs):
            if args[0].place != 1:
                return super().submit(fn, *args, **kwargs)

            def ended_task():
                try:
                    return fn(*args, **kwargs)
                finally:
                    ended.set()

            return super().submit(ended_task)

    monkeypatch.setattr(file_transfer, "_send_file", send)
    monkeypatch.setattr(file_set_calls, "as_completed", held)
    monkeypatch.setattr(file_set_calls, "ThreadPoolExecutor", Ended)
    store.refuse_links = 1

    with pytest.raises(FileSetBusyError, match="a.bin .* refused 3 times"):
        file_set_calls._sent(links, where, 1, tries, walked.entries, issued)

    assert asked == ["a.bin"]


class Asked:
    """The call that asks for the links of a page, for a test: the links of
    `links` from the place `after` on, and where each ask began, with the
    number of the page it names."""

    def __init__(self, links):
        self.links = links
        self.after = []

    def __call__(self, act, ident, number, *, after=0):
        del act, ident
        self.after.append((number, after))
        return tuple(link for link in self.links if link.place >= after), None


def test_the_loop_takes_the_action_on_a_file(tmp_path):
    """A second action goes through the way of a page, in the place of the
    folder of a send, as a download gives one. No store is here: no link is
    made by one, no file is sent and none is written. One file at a time, so
    the files are taken in the order of the page.

    1. Each link of the files that wait is handed to the action, with a
       function that says whether the round stopped.
    2. A file whose action ends with `FileSetBusyError` waits for the next
       round: the links are asked for from its place on, and the file is
       handed to the action again.
    3. An action that ends with an error of the system ends the page with
       that error.
    4. A file whose action ends with `FileSetBusyError` three times ends the
       page with the error of a link that was refused three times.
    """
    where = folder(tmp_path, ("a.bin", b"faces"), ("b.bin", b"other"), ("c.bin", b"third"))
    walked = file_transfer.walk(where)
    links = [
        FileLink(place, entry.path, entry.size, entry.sha256, "https://store.invalid/link", {})
        for place, entry in enumerate(walked.entries)
    ]
    absent = tuple(
        FileRecord(place, entry.path, entry.size, entry.sha256)
        for place, entry in enumerate(walked.entries)
    )

    def page(asked, action):
        """The way over the page with `action` on each file. No call leaves
        the test: `asked` stands in for the call that asks for the links."""
        return file_set_calls._files_sent(
            file_set_calls._Act(), SET, 0, absent, action, 1, walked.entries, ask=asked
        )

    seen: list[tuple[int, bool]] = []
    refused: list[int] = []

    def once(link, stopped):
        """Notes each call, and ends with `FileSetBusyError` on the second
        file the first time it is handed to it."""
        seen.append((link.place, stopped()))
        if link.place == 1 and not refused:
            refused.append(link.place)
            raise FileSetBusyError("The store is busy.")

    asked = Asked(links)
    page(asked, once)

    assert seen == [(0, False), (1, False), (2, False), (1, False)]
    assert asked.after == [(0, 0), (0, 1)]

    def no_space(link, stopped):
        del link, stopped
        raise OSError(errno.ENOSPC, "No space left on device")

    with pytest.raises(OSError, match="No space left on device") as failed:
        page(Asked(links), no_space)
    assert failed.value.errno == errno.ENOSPC

    def busy(link, stopped):
        del link, stopped
        raise FileSetBusyError("The store is busy.")

    asked = Asked(links)
    with pytest.raises(FileSetBusyError, match="a.bin .* refused 3 times"):
        page(asked, busy)
    assert asked.after == [(0, 0), (0, 0), (0, 0)]


def test_nest_send_files_sends_a_folder_and_is_the_call_of_the_module(store, served, tmp_path):
    where = folder(tmp_path, ("a.bin", b"faces"))

    sent = nest.send_files(where)

    assert nest.send_files is file_set_calls.send_files
    assert "send_files" in nest.__all__
    assert (sent.file_set_id, sent.state) == (IDENT, "ready")
    assert held_bodies(store) == [b"faces"]


@pytest.mark.parametrize("end", ["the seal", "an error", "Ctrl+C"])
def test_the_handle_of_the_root_is_closed_at_each_end_of_the_send(
    store, served, tmp_path, monkeypatch, end
):
    """One handle of the root is opened before the walk and kept while the files
    are sent. It is closed when the send ends: after the seal, when an error
    ends the send before the file set is made, and on Ctrl+C."""
    where = folder(tmp_path, ("a.bin", b"faces"))
    kept = []
    real = file_transfer.walk

    def walk(directory, **kwargs):
        walked = real(directory, **kwargs)
        kept.append((walked.root, walked.root.handle))
        return walked

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(file_transfer, "walk", walk)
    if end == "an error":
        served.endings["CreateFileSet"] = [NEVER_SENT]
    if end == "Ctrl+C":
        monkeypatch.setattr(file_set_calls, "seal", interrupt)

    if end == "the seal":
        assert file_set_calls.send_files(where).state == "ready"
    else:
        ended = ConnectionError if end == "an error" else KeyboardInterrupt
        with pytest.raises(ended):
            file_set_calls.send_files(where)

    assert len(kept) == 1
    root, handle = kept[0]
    assert root.closed
    if handle is not None:
        with pytest.raises(OSError) as gone:
            os.fstat(handle)
        assert gone.value.errno == errno.EBADF


CHILD_HEAD = '''"""The child of the test of Ctrl+C: it sends a folder of large files and tells
what was left. The 300th read of each of the two bodies being read waits for a
file the test makes, so that the interrupt falls in the middle of two files,
and every read after that file is slow, so that the send does not end before
the interrupt is handled."""
import contextlib
import json
import os
import signal
import sys
import time
from pathlib import Path

from file_store_standin import FileStore
from file_transfer_service_standin import TransferServicer
from test_project_limits_rpc import _serve

from nest import file_set_calls, file_transfer

folder, marker, gate = sys.argv[1:4]
serve = contextlib.contextmanager(_serve)
started, slow, waiting, bodies = [], [], [], {}
real_read, real_send = file_transfer._Body.read, file_transfer._send_file

# A pytest started with SIGINT ignored hands that on to this process, and
# Python keeps the signal ignored then. The handler of Python is set again,
# so that SIGINT ends the send wherever it is handled.
signal.signal(signal.SIGINT, signal.default_int_handler)

'''
CHILD = (
    CHILD_HEAD
    + """def read(self, size=-1):
    read = bodies.get(self._link.path, 0) + 1
    bodies[self._link.path] = read
    # The 300th read of each of the two bodies waits for the file the test
    # makes; the marker says that both wait.
    if read == 300 and not slow:
        waiting.append(1)
        if len(waiting) == 2:
            Path(marker).touch()
        until = time.monotonic() + 60
        while not os.path.exists(gate) and time.monotonic() < until:
            time.sleep(0.01)
        slow.append(1)
    if slow:
        time.sleep(0.02)
    return real_read(self, size)


def send(link, path, **kwargs):
    started.append(link.path.rsplit("/", 1)[-1])
    return real_send(link, path, **kwargs)


file_transfer._Body.read = read
file_transfer._send_file = send
store = FileStore(bucket="nest-files-test", access_key_id="testing", secret_access_key="secret")
with store, serve(TransferServicer(store)) as served:
    try:
        file_set_calls.send_files(folder, jobs=2)
        ended = "ready"
    except KeyboardInterrupt:
        ended = "KeyboardInterrupt"
    files = sorted(
        version["key"].rsplit("/", 1)[-1]
        for version in store.versions
        if "/files/" in version["key"]
    )
    print(
        json.dumps(
            {"ended": ended, "files": files, "state": served.service.state, "started": started}
        )
    )
"""
)

SIGINT_TEST_TIMEOUT = 90
"""How long the child of the test of Ctrl+C may take to tell that a body is
being read, and how long it may take to end after that."""


def _child_sending(where: Path, marker: Path, gate: Path) -> subprocess.Popen:
    """A child process that sends the folder `where`, two files at a time, with
    the stand-ins of the tests. The 300th read of each of the two bodies
    being read waits for the file `gate`, and the first of them makes the
    file `marker` once both wait; the reads after that are slow."""
    script = where.parent / "child.py"
    script.write_text(CHILD)
    return subprocess.Popen(
        [sys.executable, str(script), str(where), str(marker), str(gate)],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _sigint_then_go(child: subprocess.Popen, marker: Path, gate: Path) -> tuple[str, str]:
    """Waits until the child reads the middle of two files, sends SIGINT to
    it through the handle the test started, then makes the file the child
    waits for. Answers what the child wrote to stdout and to stderr. A child
    that does not end is stopped by the test, which started it."""
    try:
        until = time.monotonic() + SIGINT_TEST_TIMEOUT
        while not marker.exists() and child.poll() is None and time.monotonic() < until:
            time.sleep(0.05)
        assert marker.exists(), "the child did not come to the middle of a file"
        # The signal goes to that child alone.
        child.send_signal(signal.SIGINT)
        gate.touch()
        return child.communicate(timeout=SIGINT_TEST_TIMEOUT)
    finally:
        if child.poll() is None:
            child.send_signal(signal.SIGTERM)
            child.communicate(timeout=30)


def test_ctrl_c_ends_the_send_of_a_child_that_got_sigint_while_files_were_sent(tmp_path):
    """A child process sends six files of four blocks, two at a time, and the
    test sends SIGINT to it while two are being read. The child ends on
    `KeyboardInterrupt`: the two files are not in the store, the four that did
    not start were not sent, and stderr says how to take the send up again.
    A send too fast for the interrupt cannot end here: both bodies wait for
    the file the test makes after its signal, and each read after it waits
    20 ms, longer than the interrupt takes to be handled."""
    where = tmp_path / "folder"
    where.mkdir()
    for number in range(6):
        (where / f"f{number}").write_bytes(bytes([number]) * (4 * BLOCK))
    marker, gate = tmp_path / "waiting", tmp_path / "go"

    child = _child_sending(where, marker, gate)
    out, err = _sigint_then_go(child, marker, gate)
    left = json.loads(out)

    assert child.returncode == 0 and left["ended"] == "KeyboardInterrupt", err
    assert left["files"] == [] and left["state"] == "uploading"
    assert sorted(left["started"]) == ["f0", "f1"]
    assert (
        f"nest: sending 6 files (24 MiB) as the file set {IDENT}. A send that ends before "
        f'the seal is taken up again with file_set_id="{IDENT}".' in err
    )
    assert (
        f'nest: the send of the file set {IDENT} stopped before the seal. Take it up again with file_set_id="{IDENT}".'
        in err
    )


def test_a_closed_stderr_does_not_stop_the_send(store, served, tmp_path, monkeypatch):
    """The lines are told to a stream that is closed: nothing is written, and
    the send goes on to its seal."""
    where = folder(tmp_path, ("a.bin", b"faces"))
    with open(os.devnull) as stream:
        stream.close()
    monkeypatch.setattr(sys, "stderr", stream)

    sent = file_set_calls.send_files(where)

    assert (sent.file_set_id, sent.state) == (IDENT, "ready")
    assert held_bodies(store) == [b"faces"]


NOT_OF_THE_WALK = {
    "another place": {"place": 1},
    "another path": {"path": "../outside.bin"},
    "another size": {"size": 99},
    "another SHA-256": {"sha256": "00" * 32},
}
"""How a link the Controller gives may differ from the file of the walk."""


@pytest.mark.parametrize("changed", list(NOT_OF_THE_WALK))
def test_a_link_that_is_not_one_of_the_walk_ends_the_send_before_a_file_is_opened(
    store, served, tmp_path, monkeypatch, changed
):
    """The Controller gives a link that is not the link of the file at its place
    in the walk. The send ends before any file is opened, and nothing reaches
    the store."""
    where = folder(tmp_path, ("a.bin", b"faces"), ("b.bin", b"other bytes"))
    real, opened = file_set_calls.upload_links, []
    real_open = file_transfer._opened

    def asked_wrong(*args, **kwargs):
        links, after = real(*args, **kwargs)
        wrong = dataclasses.replace(links[0], **NOT_OF_THE_WALK[changed])
        return (wrong,), after

    def seen_open(*args, **kwargs):
        opened.append(args[0])
        return real_open(*args, **kwargs)

    monkeypatch.setattr(file_set_calls, "upload_links", asked_wrong)
    monkeypatch.setattr(file_transfer, "_opened", seen_open)
    first = FileLink(0, "a.bin", 5, hashlib.sha256(b"faces").hexdigest(), "never-shown", {})

    with pytest.raises(FileTransferError) as refused:
        file_set_calls.send_files(where)

    told = dataclasses.replace(first, **NOT_OF_THE_WALK[changed])
    expected = (
        f"The link of the file {told.path} (place {told.place}) is not the link of the file at "
        "that place in the folder as it was walked; nothing was sent through it."
    )
    assert str(refused.value).startswith(expected)
    assert (refused.value.path, refused.value.place, refused.value.status) == (
        told.path,
        told.place,
        None,
    )
    assert opened == []
    assert held_bodies(store) == []
    assert names_of(served)[-1] == "GetFileSetUploadLinks"


def half_sent(store, served, tmp_path, monkeypatch) -> Path:
    """A folder of four files in one page whose first send ended after two of
    them were sent: the set is `uploading` and the store has the files at the
    places 0 and 1."""
    where = folder(tmp_path, *((f"f{number}", b"faces") for number in range(4)))
    real = file_transfer._send_file

    def noted(link, path, **kwargs):
        if link.place == 2:
            raise ConnectionError("The connection to the Controller was lost.")
        return real(link, path, **kwargs)

    monkeypatch.setattr(file_transfer, "_send_file", noted)
    with pytest.raises(ConnectionError):
        file_set_calls.send_files(where, jobs=1)
    monkeypatch.setattr(file_transfer, "_send_file", real)
    assert held_bodies(store) == [b"faces"] * 2
    return where


def test_a_page_half_sent_is_taken_up_and_only_its_missing_files_are_sent(
    store, served, tmp_path, monkeypatch
):
    """The service gives a link for every record of the page, also for a file the
    store has got. When the send is taken up again, only the files that the
    answer of the files missing names are sent."""
    where = half_sent(store, served, tmp_path, monkeypatch)
    real, sent = file_transfer._send_file, []

    def noted(link, path, **kwargs):
        sent.append(link.place)
        return real(link, path, **kwargs)

    monkeypatch.setattr(file_transfer, "_send_file", noted)
    with _Act() as act:
        absent = file_set_calls.missing(act, IDENT, 0)
        links, after = file_set_calls.upload_links(act, IDENT, 0)

    assert [record.place for record in absent] == [2, 3]
    assert [link.place for link in links] == [0, 1, 2, 3] and after is None

    sent_set = file_set_calls.send_files(where, file_set_id=IDENT)

    assert (sent_set.state, sent_set.files) == ("ready", 4)
    assert sorted(sent) == [2, 3]
    assert held_bodies(store) == [b"faces"] * 4


def test_a_link_of_a_file_the_store_has_got_is_answered_412_and_counts_as_sent(
    store, served, tmp_path, monkeypatch
):
    """The answer of the files missing names a file the store has got already,
    as one may that was read before the file arrived. Its link is sent: the
    store answers 412, the file counts as sent and the set is sealed."""
    where = half_sent(store, served, tmp_path, monkeypatch)
    real, made = file_set_calls.missing, store.made
    every = (
        FileRecord(place, f"f{place}", 5, hashlib.sha256(b"faces").hexdigest())
        for place in range(4)
    )

    def stale(act, ident, number):
        return real(act, ident, number) or tuple(every)

    monkeypatch.setattr(file_set_calls, "missing", stale)
    sent_set = file_set_calls.send_files(where, file_set_id=IDENT, jobs=1)

    assert (sent_set.state, sent_set.files) == ("ready", 4)
    # Two objects more were made: the two files the store had were not stored again.
    assert store.made == made + 2
    assert held_bodies(store) == [b"faces"] * 4


@pytest.mark.parametrize("held", [0.0, 3.0], ids=["closed at once", "held open"])
def test_an_answer_that_the_file_was_taken_after_the_body_broke_off_is_no_answer(
    store, tmp_path, monkeypatch, held
):
    """The store answers 200 after it read the first block of a large file. It
    closes the connection at once, so that the body breaks off while it is
    sent, or holds the connection open without reading on until the call ran
    out of time, one second here. The body broke off, so the store is not
    known to hold the file: the answer that the file was taken, read after
    that, is no answer. The call ends as one the store could not be reached,
    and the file is not taken as sent."""
    monkeypatch.setattr(file_transfer, "SEND_SECONDS", 1.0)
    body = body_of(40 * 1024 * 1024)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)
    store.early = (200, BLOCK, held)

    with ending() as refused:
        file_transfer._send_file(link, where.parent)

    assert str(refused.value) == (
        "The file a.bin (place 0) could not be sent: the file store could not be reached."
    )
    assert (refused.value.status, store.made) == (None, 0)
    assert versions_at(store, link) == []


@pytest.mark.parametrize("status", [200, 201, 204])
def test_an_answer_of_201_or_204_after_the_body_broke_off_is_no_answer(
    store, tmp_path, monkeypatch, status
):
    """The store answers 200, 201 or 204 after it read the first block of a
    large file, and closes the connection at once, so that the body breaks off
    while it is sent. Each answer that says the file was taken, whatever its
    status, is no answer after that: the call ends as one the store could not
    be reached, and the file is not taken as sent."""
    monkeypatch.setattr(file_transfer, "SEND_SECONDS", 1.0)
    body = body_of(40 * 1024 * 1024)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)
    store.early = (status, BLOCK, 0.0)

    with ending() as refused:
        file_transfer._send_file(link, where.parent)

    assert str(refused.value) == (
        "The file a.bin (place 0) could not be sent: the file store could not be reached."
    )
    assert (refused.value.status, store.made) == (None, 0)
    assert versions_at(store, link) == []


def test_a_file_handed_over_before_the_store_answered_counts_as_sent(store, tmp_path):
    """What the SDK cannot tell: a file small enough to be handed over in its
    whole before the store answered is sent, as far as the SDK sees. The store
    answered 200 without reading the body and closed the connection; it holds
    nothing, and the seal of the file set finds the file missing."""
    body = body_of(6)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)
    store.early = (200, 0, 0.0)

    assert file_transfer._send_file(link, where.parent) == (len(body), link.sha256)
    assert (store.made, versions_at(store, link)) == (0, [])


def test_an_answer_the_store_gave_while_the_body_waited_is_read_once_the_call_timed_out(
    store, tmp_path, monkeypatch
):
    """The store answers 403 at once and then neither reads the body on nor
    closes the connection. The body waits until the call runs out of time,
    here after one second. The answer that is there already is read then:
    the send ends as one the store refused, not as one the store could not
    be reached."""
    monkeypatch.setattr(file_transfer, "SEND_SECONDS", 1.0)
    body = body_of(40 * 1024 * 1024)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)
    store.early = (403, 0, 3.0)

    with pytest.raises(FileSetBusyError) as refused:
        file_transfer._send_file(link, where.parent)

    assert str(refused.value) == (
        "The link of the file a.bin (place 0) was refused once by the file store; ask again later."
    )
    assert (store.made, store.early) == (0, None)


@pytest.mark.parametrize("held", [0.0, 3.0], ids=["closed at once", "held open"])
def test_a_refusal_read_after_the_body_broke_off_ends_the_call_as_before(
    store, tmp_path, monkeypatch, held
):
    """The store answers 403 after it read nothing of a large body, and closes
    the connection at once, or holds it open without reading on until the
    call ran out of time, one second here. The answer is read in both cases:
    the call ends as one the store refused, as before, and the file gets a
    new link."""
    monkeypatch.setattr(file_transfer, "SEND_SECONDS", 1.0)
    body = body_of(40 * 1024 * 1024)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)
    store.early = (403, 0, held)

    with pytest.raises(FileSetBusyError) as refused:
        file_transfer._send_file(link, where.parent)

    assert str(refused.value) == (
        "The link of the file a.bin (place 0) was refused once by the file store; ask again later."
    )
    assert (store.made, store.early) == (0, None)


@pytest.mark.skipif(not ssl.HAS_TLSv1_3, reason="this Python has no TLS 1.3")
@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl makes no certificate")
def test_a_store_that_answers_nothing_over_tls_ends_the_call_near_the_limit(tmp_path, monkeypatch):
    """Over TLS 1.3 the store holds the upload up: it reads nothing of the body
    and answers nothing. The body runs out of time after `SEND_SECONDS`, three
    seconds here. Bytes wait on the connection that are no answer: each read
    of the look for an answer ends after `LOOK_SECONDS`, so the call ends
    near four seconds and not at twice the limit. A store that kept sending
    such bytes would keep the look going."""
    monkeypatch.setattr(file_transfer, "SEND_SECONDS", 3.0)
    keys = tmp_path / "tls"
    keys.mkdir()
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-days",
            "2",
            "-subj",
            "/CN=test",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(keys / "key"),
            "-out",
            str(keys / "cert"),
        ],
        check=True,
        capture_output=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(keys / "cert", keys / "key")
    # The SDK of the test trusts the certificate of the store.
    monkeypatch.setattr(
        file_transfer._EarlyAnswerSecure, "_given", ssl.create_default_context(cafile=keys / "cert")
    )
    store = FileStore(bucket=BUCKET, access_key_id="testing", secret_access_key="secret")
    store.start(context)
    try:
        body = body_of(40 * 1024 * 1024)
        where = tmp_path / "a.bin"
        where.write_bytes(body)
        link = link_for(store, body)
        store.silent = 8.0
        began = time.monotonic()
        with ending() as failed:
            file_transfer._send_file(link, where.parent)
        held = time.monotonic() - began
    finally:
        store.stop()
    assert str(failed.value) == (
        "The file a.bin (place 0) could not be sent: the file store could not be reached."
    )
    assert (
        file_transfer.SEND_SECONDS
        <= held
        < file_transfer.SEND_SECONDS + 2 * file_transfer.LOOK_SECONDS
    )


def test_send_file_answers_the_size_and_the_sha256_of_a_link_the_store_answers_412(store, tmp_path):
    """A file is sent through its link, and then again through a new link for
    the same file: the store answers 412 and the send answers as after a send."""
    body = body_of(BLOCK + 10)
    where = tmp_path / "a.bin"
    where.write_bytes(body)
    link = link_for(store, body)

    assert file_transfer._send_file(link, where.parent) == (len(body), link.sha256)
    again = link_for(store, body)

    assert file_transfer._send_file(again, where.parent) == (len(body), again.sha256)
    assert versions_at(store, link) == [body]


def test_a_page_of_another_sender_accepted_after_a_lost_answer_ends_the_send(
    store, served, tmp_path, monkeypatch
):
    """The call that puts a page was never sent, and meanwhile another sender
    put a page of another folder into the file set. After the lost answer the
    pages accepted are read and compared with the folder: the send ends with
    `FileChangedError` before any page or file is sent again."""
    where = folder(tmp_path, ("a.bin", b"faces"))
    other = tmp_path / "other"
    other.mkdir()
    (other / "z.bin").write_bytes(b"elsewhere")
    other_page = file_transfer.walk(other).pages[0]
    real = file_set_calls.pages
    served.endings["PutFileSetPage"] = [NEVER_SENT]

    def read_after_another(act, ident):
        if not served.service.hashes:
            served.service.put_page(None, ident, other_page, limits=LIMITS)
        return real(act, ident)

    monkeypatch.setattr(file_set_calls, "pages", read_after_another)

    with pytest.raises(FileChangedError) as changed:
        file_set_calls.send_files(where)

    assert str(changed.value) == (
        "The folder is not the one of page 0 that the file set accepted: a.bin is the "
        "first file of that page in the folder as it is now. Send the folder again as a "
        f"new file set. The ID of the file set is {IDENT}."
    )
    assert names_of(served) == ["CreateFileSet", "PutFileSetPage", "GetFileSetPages"]
    assert served.service.state == "uploading"
    assert held_bodies(store) == []


STEPS = [
    file_set_calls.LINK_COUNTED_SECONDS - 1.0,
    file_set_calls.LINK_COUNTED_SECONDS,
]
"""How many seconds one request of a file takes in the test below, by the
clock of the SDK."""


@pytest.mark.parametrize("step", STEPS, ids=["29 seconds", "30 seconds"])
def test_a_refusal_counts_only_when_its_request_began_soon_after_the_link(
    store, served, tmp_path, monkeypatch, step
):
    """Two files are sent one at a time, `x.bin` before `z.bin`. Each request
    of `x.bin` takes `step` seconds, by the clock of the SDK, and the store
    refuses five requests: both files twice, then `z.bin` once more. A refusal
    counts towards the three tries only when its request began less than
    thirty seconds after the link was given. `x.bin` begins each request at
    once, so its two count. `z.bin` waits for `x.bin`: at twenty-nine seconds
    its third refusal counts and ends the send; at thirty it does not count,
    and a fourth link sends the file. Each round asks for its links once, for
    every file that waits."""
    where = folder(tmp_path, ("x.bin", b"faces"), ("z.bin", b"other"))
    moved, asked = [0.0], []
    monkeypatch.setattr(file_set_calls, "_now", lambda: time.monotonic() + moved[0])
    monkeypatch.setattr(file_set_calls, "_sleep", lambda seconds: None)
    real = file_transfer._send_file
    slow, refused = "x.bin", ["x.bin", "z.bin", "x.bin", "z.bin", "", "z.bin", ""]
    """The file whose requests are long, and which request the store refuses, in
    order; an empty name is one it takes."""

    def took(link, path, **kwargs):
        store.refuse_links += link.path.rsplit("/", 1)[-1] == refused[len(asked)]
        asked.append(link.path.rsplit("/", 1)[-1])
        try:
            return real(link, path, **kwargs)
        finally:
            if link.path.rsplit("/", 1)[-1] == slow:
                moved[0] += step

    monkeypatch.setattr(file_transfer, "_send_file", took)
    if step < file_set_calls.LINK_COUNTED_SECONDS:
        with pytest.raises(FileSetBusyError, match="z.bin .* refused 3 times"):
            file_set_calls.send_files(where, jobs=1)

        assert asked == ["x.bin", "z.bin"] * 3
        assert held_bodies(store) == [b"faces"]
        # One ask for the links of each of the three rounds: the first is the
        # ask for the page.
        assert names_of(served).count("GetFileSetUploadLinks") == 3
    else:
        sent = file_set_calls.send_files(where, jobs=1)

        assert (sent.state, sent.files) == ("ready", 2)
        assert asked == ["x.bin", "z.bin", "x.bin", "z.bin", "x.bin", "z.bin", "z.bin"]
        assert held_bodies(store) == [b"faces", b"other"]
        # One ask for the links of each of the four rounds.
        assert names_of(served).count("GetFileSetUploadLinks") == 4


def test_a_store_that_refuses_for_ever_ends_the_send_on_a_page_of_a_thousand_files(
    store, served, tmp_path, monkeypatch
):
    """A page of a thousand files, and the store refuses every link. The clock
    of the SDK moves thirty-one seconds on after the links of an answer were
    given and before its files are sent, so each request begins after its link
    ran out: no refusal counts. Each round starts a few files, all refused,
    and stores nothing. Three rounds in a row like that end the send with
    `FileSetBusyError`: the page is not asked for its links without end, no
    file is stored and the seal is not asked."""
    where = folder(tmp_path, *((f"f{number:04}", b"f") for number in range(1000)))
    moved, asked = [0.0], []
    monkeypatch.setattr(file_set_calls, "_now", lambda: time.monotonic() + moved[0])
    monkeypatch.setattr(file_set_calls, "_sleep", lambda seconds: None)
    # The pacing of the calls notes the moved clock: it takes no wait here.
    monkeypatch.setattr(file_set_calls._rate, "pace", lambda: 0.0)
    real_send = file_transfer._send_file
    real_sent = file_set_calls._sent

    def sent(*args, **kwargs):
        moved[0] += file_set_calls.LINK_COUNTED_SECONDS + 1.0
        return real_sent(*args, **kwargs)

    def noted(link, path, **kwargs):
        asked.append(link.place)
        return real_send(link, path, **kwargs)

    monkeypatch.setattr(file_set_calls, "_sent", sent)
    monkeypatch.setattr(file_transfer, "_send_file", noted)
    store.refuse_links = 10_000

    with pytest.raises(FileSetBusyError) as refused:
        file_set_calls.send_files(where, jobs=4)

    assert str(refused.value) == (
        "The file store stored no file of page 0 in 3 rounds in a row, and no refusal of a "
        "link counted: the links run out before their files are sent, or the store refuses "
        f"them. Ask again later. The ID of the file set is {IDENT}."
    )
    assert vars(refused.value)["file_set_id"] == IDENT
    assert names_of(served).count("GetFileSetUploadLinks") == 3
    assert "SealFileSet" not in names_of(served)
    # Each round ends at its first refusal that does not count, and only the
    # files that began by then are asked: a few in each round.
    assert len(asked) < 40
    assert held_bodies(store) == []


def test_a_slow_page_whose_links_run_out_while_their_files_wait_is_sent_to_its_end(
    store, served, tmp_path, monkeypatch
):
    """A hundred and thirty files are sent one at a time, and each request
    takes one second by the clock of the SDK. A link runs out thirty seconds
    after it was given, and the store refuses it. In each round the first
    thirty files are sent; the next one is refused, and that refusal does not
    count: no more file starts with the links of that answer. The next round
    asks for links from the first file that waits, and sends the next thirty.
    Five rounds send the page to its end, with five asks for links. Every
    round stores files and counts no refusal, and the send goes on: the bound
    ends a send only after rounds in a row that stored no file. A page of
    seventy files would end in its third round, before the bound could end
    it, and would not show a bound that counts a round that stored files."""
    where = folder(tmp_path, *((f"f{number:03}", b"f") for number in range(130)))
    moved, given, asked = [0.0], {}, []
    monkeypatch.setattr(file_set_calls, "_now", lambda: time.monotonic() + moved[0])
    monkeypatch.setattr(file_set_calls, "_sleep", lambda seconds: None)
    # The pacing of the calls notes the moved clock: it takes no wait here.
    monkeypatch.setattr(file_set_calls._rate, "pace", lambda: 0.0)
    real, real_send = file_set_calls.upload_links, file_transfer._send_file

    def links(act, ident, number, *, after=0):
        answer = real(act, ident, number, after=after)
        asked.append(after)
        for link in answer[0]:
            given[link.place] = moved[0]
        return answer

    began, refused = [], 0

    def noted(link, path, **kwargs):
        nonlocal refused
        late = moved[0] - given[link.place] >= file_set_calls.LINK_COUNTED_SECONDS
        store.refuse_links += late
        refused += late
        began.append(link.place)
        try:
            return real_send(link, path, **kwargs)
        finally:
            moved[0] += 1.0

    monkeypatch.setattr(file_set_calls, "upload_links", links)
    monkeypatch.setattr(file_transfer, "_send_file", noted)

    sent = file_set_calls.send_files(where, jobs=1)

    assert (sent.state, sent.files) == ("ready", 130)
    assert held_bodies(store) == [b"f"] * 130
    # Each round asks from the first file that waits: one ask for the page,
    # then one from the place 30, one from 60 and one from 90.
    assert asked == [0, 30, 60, 90, 120]
    # Every file was asked for once. Some more began in each round before the
    # round was told that it starts no more file; their links had run out
    # too, and each of them was refused.
    assert 130 < len(began) < 150
    assert refused == len(began) - 130
    assert store.refuse_links == 0


def test_rounds_that_store_no_file_but_count_a_refusal_do_not_end_the_send(
    store, served, tmp_path, monkeypatch
):
    """Three rounds in a row over the page store no file, and each of them
    counts one refusal of a link; the fourth round sends both files. The send
    goes on to its end: a round that counted a refusal is no empty round for
    the bound, which ends a send only after rounds in a row that stored no
    file and counted no refusal. A bound on the stored files alone would end
    the send after the third round. A stand-in of `_sent` answers the three
    empty rounds; the last round is the real one."""
    where = folder(tmp_path, ("a.bin", b"f"), ("z.bin", b"f"))
    real_sent = file_set_calls._sent
    rounds = []

    def round_of(links, root, jobs, tries, entries, issued):
        rounds.append(len(links))
        if len(rounds) <= file_set_calls.EMPTY_ROUNDS:
            # The refusal of another file counts in each empty round.
            place = len(rounds) % len(links)
            tries[place] = tries.get(place, 0) + 1
            return tuple(links)
        return real_sent(links, root, jobs, tries, entries, issued)

    monkeypatch.setattr(file_set_calls, "_sent", round_of)

    sent = file_set_calls.send_files(where, jobs=1)

    assert (sent.state, sent.files) == ("ready", 2)
    assert held_bodies(store) == [b"f"] * 2
    # One ask for the links of each round.
    assert rounds == [2] * 4
    assert names_of(served).count("GetFileSetUploadLinks") == 4


def test_empty_rounds_that_are_not_in_a_row_do_not_end_the_send(
    store, served, tmp_path, monkeypatch
):
    """Three rounds over the page store no file and count no refusal, each
    after a round that was not empty and before one: the second, the fourth
    and the sixth round each send one file, and the send goes on to its end.
    The bound ends a send only after empty rounds in a row: a bound that
    counted empty rounds not in a row would end the send in the fifth round.
    A stand-in of `_sent` answers the three empty rounds; the other rounds
    are real, over one file each."""
    where = folder(tmp_path, ("a.bin", b"f"), ("b.bin", b"f"), ("c.bin", b"f"))
    real_sent = file_set_calls._sent
    rounds = []

    def round_of(links, root, jobs, tries, entries, issued):
        rounds.append(len(links))
        if len(rounds) % 2:
            return tuple(links)
        return real_sent(links[:1], root, jobs, tries, entries, issued) + tuple(links[1:])

    monkeypatch.setattr(file_set_calls, "_sent", round_of)

    sent = file_set_calls.send_files(where, jobs=1)

    assert (sent.state, sent.files) == ("ready", 3)
    assert held_bodies(store) == [b"f"] * 3
    # One ask for the links of each round.
    assert rounds == [3, 3, 2, 2, 1, 1]
    assert names_of(served).count("GetFileSetUploadLinks") == 6


def test_a_large_file_whose_link_the_store_refused_gets_a_new_link(store, served, tmp_path):
    """A file of 8 MiB. The store refuses its link before it reads the body
    and closes the connection: the SDK reads that refusal while the body is
    still being sent, asks for a new link, as after any other refusal of a
    link, and sends the file through it."""
    body = body_of(8 * 1024 * 1024)
    where = folder(tmp_path, ("a.bin", body))
    store.refuse_unread = 1

    sent = file_set_calls.send_files(where)

    assert (sent.state, sent.files, sent.bytes) == ("ready", 1, len(body))
    assert names_of(served).count("GetFileSetUploadLinks") == 2
    assert store.refuse_unread == 0
    assert held_bodies(store) == [body]
