"""One file read through its download link (#527, PR 4b-2c): the file is made
in the folder of its path under a name of the temporary form, no byte more
than its size is written, and it is taken away again when the reading does not
end well. The stand-in of the store answers over a real socket, and the link
is made as the Controller makes one."""

import dataclasses
import datetime
import errno
import hashlib
import os
import re
import socket
import stat
import threading
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest
from file_store_standin import FileStore
from file_transfer_service_standin import client_of
from test_file_transfer import as_windows  # noqa: F401 (fixtures)

from nest import file_transfer, manifest
from nest.errors import FileTransferError
from nest.file_set_calls import FileLink

SET = "00000000-0000-4000-8000-000000000007"
"""The ID of the file set of every link; no file set is made for them."""

BODY = hashlib.shake_256(b"of the test").digest(file_transfer.BLOCK + 5000)
"""The bytes of the file: more than one block of the reading."""

NAMED = "b/c/a.bin"
FORM = re.compile(rf"\.nest-{SET}-2-[0-9a-f]{{16}}\.part")


BUCKET = "nest-files-test"


@pytest.fixture
def store():
    """The stand-in of the store, as `tests/test_file_transfer_store.py` has
    it: it answers over a real socket of the loopback."""
    with FileStore(bucket=BUCKET, access_key_id="testing", secret_access_key="secret") as held:
        yield held


def entries() -> tuple[manifest.Entry, ...]:
    """The files of the page as the store has them: the file of `BODY` is at
    place 2, after two others that are never asked for."""
    small = b"a.txt"
    return (
        manifest.Entry("a.txt", len(small), hashlib.sha256(small).hexdigest()),
        manifest.Entry("b.txt", 0, hashlib.sha256(b"").hexdigest()),
        manifest.Entry(NAMED, len(BODY), hashlib.sha256(BODY).hexdigest()),
    )


def link_for(store: FileStore, held: bytes | None = None, body: bytes = BODY) -> FileLink:
    """The download link of the object at place 2, for a file of `body` bytes,
    made as the Controller makes one. The store holds `held` at the key of the
    object when `held` is given, else the file itself."""
    store.put(manifest.object_key(SET, 2), body if held is None else held)
    url = client_of(store).download_link(manifest.object_key(SET, 2))
    return FileLink(2, NAMED, len(body), hashlib.sha256(body).hexdigest(), url, {})


def out_folder(tmp_path: Path) -> tuple[Path, manifest.Root]:
    """An empty folder for the files of the set, with the folder of the path of
    the file made in it, and its root."""
    where = tmp_path / "out"
    (where / "b/c").mkdir(parents=True)
    return where, file_transfer.open_root(where)


def left(where: Path) -> list[str]:
    """The paths under the root `where` of everything in it that is not a
    folder."""
    return sorted(str(p.relative_to(where)) for p in where.rglob("*") if not p.is_dir())


def take_error(call) -> FileTransferError:
    """The `FileTransferError` that `call` raises."""
    with pytest.raises(FileTransferError) as caught:
        call()
    return caught.value


class Noting(urllib.request.BaseHandler):
    """A part of an opener that notes the method and the headers of every
    request before it is sent."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, str]]] = []

    def http_request(self, request):
        self.asked.append((request.get_method(), dict(request.header_items())))
        return request


def asking() -> tuple[urllib.request.OpenerDirector, Noting]:
    """The opener of the SDK, with a part that notes each request."""
    noting = Noting()
    ask = file_transfer._opener()
    ask.add_handler(noting)
    return ask, noting


@contextmanager
def cut_link() -> Generator[str]:
    """A link to a server on the loopback that answers one request with the
    head of an answer of 200 in parts (chunked) and closes the connection
    before the last part of it, so that the answer cannot be read to its end."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]

        def serving() -> None:
            with server.accept()[0] as connection:
                connection.recv(65536)
                connection.sendall(
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nfaces\r\n"
                )

        serving_thread = threading.Thread(target=serving, daemon=True)
        serving_thread.start()
        try:
            yield f"http://127.0.0.1:{port}/of/the/test"
        finally:
            serving_thread.join(timeout=10)


@pytest.mark.parametrize("way", ["with handles", "without handles"])
def test_the_file_is_read_whole_under_a_temporary_name(store, tmp_path, request, way):
    """The file is made in the folder of its path, under a name of the
    temporary form of this set and this place, and not under its real name.
    It is a regular file that holds just the bytes of the file and that no one
    can run. What is returned names the folder, the name and the file itself.
    The store is asked with GET and for no compression. The same holds where
    no folder can be opened, as on Windows."""
    opened = request.getfixturevalue("as_windows")[0] if way == "without handles" else None
    link = link_for(store)
    where, root = out_folder(tmp_path)
    ask, noting = asking()

    written = file_transfer.receive_file(link, entries(), root, SET, opener=ask)

    assert written.where == "b/c"
    assert FORM.fullmatch(written.name)
    kept = where / "b/c" / written.name
    found = os.lstat(kept)
    assert left(where) == [f"b/c/{written.name}"]
    assert stat.S_ISREG(found.st_mode) and not found.st_mode & 0o111
    assert kept.read_bytes() == BODY
    assert written.written == (found.st_dev, found.st_ino)
    assert [(method, headers.get("Accept-encoding")) for method, headers in noting.asked] == [
        ("GET", "identity")
    ]
    assert opened is None or (opened and not any(opened))


@pytest.mark.parametrize(
    ("held", "words"),
    [
        (BODY[:-5], "the file store sent 5 bytes fewer than the size of the file."),
        (b"", f"the file store sent {len(BODY)} bytes fewer than the size of the file."),
        (BODY + b"more!", "the file store sent more bytes than the size of the file."),
        (
            BODY[:-1] + bytes([BODY[-1] ^ 1]),
            "the bytes the file store sent have another SHA-256 than the file.",
        ),
    ],
)
def test_an_answer_that_is_not_the_file_ends_with_an_error_and_no_file(
    store, tmp_path, held, words
):
    """An answer shorter than the size of the file, an empty one, one longer
    and one of another SHA-256 end with `FileTransferError`: it names the file
    and its place, says what the store sent, holds no status and carries the ID
    of the file set. The file made in the folder is removed, and nothing is
    written under the real name."""
    link = link_for(store, held)
    where, root = out_folder(tmp_path)

    error = take_error(lambda: file_transfer.receive_file(link, entries(), root, SET))

    text = str(error)
    assert f"{manifest.shown(NAMED)} (at place 2) could not be received: {words}" in text
    assert (error.path, error.place, error.status, error.file_set_id) == (NAMED, 2, None, SET)
    assert link.url not in text
    assert left(where) == []


def test_no_byte_over_the_size_of_the_file_is_written(store, tmp_path, monkeypatch):
    """When the store sends more bytes than the size of the file, the file
    that was made holds just that many bytes when it is taken away."""
    link = link_for(store, BODY + b"more!")
    where, root = out_folder(tmp_path)
    taken: list[bytes] = []
    real = file_transfer._removed

    def removing(folder, name):
        taken.append((where / "b/c" / name).read_bytes())
        real(folder, name)

    monkeypatch.setattr(file_transfer, "_removed", removing)

    with pytest.raises(FileTransferError, match="more bytes than the size of the file"):
        file_transfer.receive_file(link, entries(), root, SET)

    assert taken == [BODY[: file_transfer.BLOCK]]
    assert left(where) == []


def test_an_old_link_and_a_refusing_store_end_with_the_status(store, tmp_path):
    """A link that is too old is refused by the store with 403, and a store
    that refuses its objects answers 503. Each ends with `FileTransferError`
    that carries the status, names the file and its place, and holds no word
    of the store. No file is left in the folder."""
    where, root = out_folder(tmp_path)
    link = link_for(store)
    real = store.now
    store.now = lambda: real() + datetime.timedelta(days=2)

    old = take_error(lambda: file_transfer.receive_file(link, entries(), root, SET))

    store.now = real
    store.refusal = 503
    refused = take_error(lambda: file_transfer.receive_file(link, entries(), root, SET))

    assert (old.status, refused.status) == (403, 503)
    for error in (old, refused):
        text = str(error)
        words = f"(at place 2) could not be received: the file store answered HTTP {error.status}."
        assert words in text
        assert "refused" not in text
        assert (error.path, error.file_set_id) == (NAMED, SET)
    assert left(where) == []


def test_a_store_that_cannot_be_reached_ends_with_an_error(store, tmp_path):
    """A link to a port where nothing listens ends with `FileTransferError`
    that says the store could not be reached, holds no status and no part of
    the link. No file is left in the folder."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    link = dataclasses.replace(link_for(store), url=f"http://127.0.0.1:{port}/of/the/test")
    where, root = out_folder(tmp_path)

    error = take_error(lambda: file_transfer.receive_file(link, entries(), root, SET))

    assert "(at place 2) could not be received: the file store could not be reached." in str(error)
    assert (error.path, error.status, error.file_set_id) == (NAMED, None, SET)
    assert left(where) == []


def test_an_answer_that_cannot_be_read_to_its_end_ends_with_an_error(store, tmp_path):
    """A store whose answer cannot be read to its end, as when the connection
    closes before the last part of it, ends with `FileTransferError` that says
    so and holds none of the bytes that came. No file is left in the folder."""
    with cut_link() as url:
        link = dataclasses.replace(link_for(store), url=url)
        where, root = out_folder(tmp_path)

        error = take_error(lambda: file_transfer.receive_file(link, entries(), root, SET))

    words = "(at place 2) could not be received: the answer of the file store could not be read."
    assert words in str(error)
    assert "faces" not in str(error)
    assert (error.path, error.status, error.file_set_id) == (NAMED, None, SET)
    assert left(where) == []


def test_a_reading_that_is_stopped_ends_with_stopped_and_no_file(store, tmp_path):
    """When `stop` says so, the reading ends with `_Stopped`, and the file made
    in the folder is removed."""
    link = link_for(store)
    where, root = out_folder(tmp_path)

    with pytest.raises(file_transfer._Stopped):
        file_transfer.receive_file(link, entries(), root, SET, stop=lambda: True)

    assert left(where) == []


def test_ctrl_c_while_the_link_is_read_ends_with_it_and_no_file(store, tmp_path):
    """A `KeyboardInterrupt` that comes while the link is read is the ending
    of the call, and the file made in the folder is removed."""
    link = link_for(store)
    where, root = out_folder(tmp_path)
    asks: list[int] = []

    def stopping() -> bool:
        asks.append(1)
        if len(asks) == 2:
            raise KeyboardInterrupt
        return False

    with pytest.raises(KeyboardInterrupt):
        file_transfer.receive_file(link, entries(), root, SET, stop=stopping)

    assert len(asks) == 2
    assert left(where) == []


def test_a_file_that_cannot_be_written_ends_with_the_error_of_the_system(
    store, tmp_path, monkeypatch
):
    """When the bytes cannot be written to the file, as when the folder has no
    space left, the error of the system is raised as it is, and the file made
    in the folder is removed."""
    link = link_for(store)
    where, root = out_folder(tmp_path)

    def failing(out: int, block: bytes) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(file_transfer, "_write", failing)

    with pytest.raises(OSError) as caught:
        file_transfer.receive_file(link, entries(), root, SET)

    assert caught.value.errno == errno.ENOSPC
    assert left(where) == []


def test_a_link_that_is_not_one_of_the_list_is_never_asked(store, tmp_path):
    """A link whose path is not that of the file at its place in the list is
    refused before the store is asked for it, and no file is made."""
    link = dataclasses.replace(link_for(store), path="b/c/another.bin")
    where, root = out_folder(tmp_path)
    ask, noting = asking()

    error = take_error(lambda: file_transfer.receive_file(link, entries(), root, SET, opener=ask))

    assert "is not the link of the file" in str(error)
    assert (noting.asked, left(where)) == ([], [])


def test_no_free_temporary_name_ends_with_an_error_and_the_file_there_stays(
    store, tmp_path, monkeypatch
):
    """When every name tried in the folder is taken, the call ends with
    `FileTransferError`; the store is not asked, the files that are there stay
    as they are, and nothing is written to them."""
    monkeypatch.setattr(file_transfer.secrets, "token_hex", lambda count: "0123456789abcdef")
    link = link_for(store)
    where, root = out_folder(tmp_path)
    taken = where / "b/c" / f".nest-{SET}-2-0123456789abcdef.part"
    taken.write_bytes(b"of another call")
    ask, noting = asking()

    error = take_error(lambda: file_transfer.receive_file(link, entries(), root, SET, opener=ask))

    assert "no temporary name was free in the folder of its path" in str(error)
    assert taken.read_bytes() == b"of another call"
    assert (noting.asked, left(where)) == ([], [f"b/c/{taken.name}"])
