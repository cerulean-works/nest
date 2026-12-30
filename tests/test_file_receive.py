"""One file read through its download link (#527, PR 4b-2c): the file is made
in the folder of its path under a name of the temporary form, no byte more
than its size is written, and it is taken away again when the reading does not
end well. It is then put under its real name, which nothing else may hold
unless it is the same file. The stand-in of the store answers over a real
socket, and the link is made as the Controller makes one."""

import dataclasses
import datetime
import email.message
import errno
import hashlib
import os
import re
import socket
import stat
import threading
import urllib.error
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest
from file_store_standin import FileStore
from file_transfer_service_standin import client_of
from test_file_transfer import as_windows  # noqa: F401 (fixtures)

from nest import file_set_calls, file_transfer, manifest
from nest.errors import FileSetBusyError, FileTransferError
from nest.file_set_calls import FileLink, FileRecord, _Act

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
    (where / "b/c").mkdir(parents=True, exist_ok=True)
    return where, file_transfer.open_root(where)


def left(where: Path) -> list[str]:
    """The paths under the root `where` of everything in it that is not a
    folder."""
    return sorted(str(p.relative_to(where)) for p in where.rglob("*") if not p.is_dir())


def take_error(call) -> FileTransferError:
    """The `FileTransferError` that `call` raises. A try of a file that the
    next may mend ([`file_transfer._Again`]) raises that one, which holds
    the error that ends the file when its tries are over."""
    with pytest.raises((FileTransferError, file_transfer._Again)) as caught:
        call()
    again = caught.value
    return again.error if isinstance(again, file_transfer._Again) else again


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

    written = file_transfer._receive_file(link, entries(), root, SET, opener=ask)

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

    error = take_error(lambda: file_transfer._receive_file(link, entries(), root, SET))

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
        file_transfer._receive_file(link, entries(), root, SET)

    assert taken == [BODY[: file_transfer.BLOCK]]
    assert left(where) == []


def test_an_old_link_and_a_refusing_store(store, tmp_path):
    """A link that ran out is refused by the store with 403: that ends as the
    refusal of a link to upload does, with `FileSetBusyError` that names the
    file and its place, carries the ID of the set and holds no word of the
    store. A store that refuses its objects answers 503, which ends with
    `FileTransferError` that carries the status. No file is left in the
    folder in either case."""
    where, root = out_folder(tmp_path)
    link = link_for(store)
    real = store.now
    store.now = lambda: real() + datetime.timedelta(days=2)

    with pytest.raises(FileSetBusyError) as old:
        file_transfer._receive_file(link, entries(), root, SET)

    store.now = real
    store.refusal = 503
    refused = take_error(lambda: file_transfer._receive_file(link, entries(), root, SET))

    assert str(old.value) == (
        f"The link of the file {NAMED} (place 2) was refused once by the file store; "
        "ask again later."
    )
    assert old.value.file_set_id == SET
    assert link.url not in repr(vars(old.value)) + str(old.value)
    assert refused.status == 503
    assert "(at place 2) could not be received: the file store answered HTTP 503." in str(refused)
    assert (refused.path, refused.file_set_id) == (NAMED, SET)
    assert left(where) == []


def test_a_link_refused_once_ends_with_busy_and_the_next_link_is_answered(store, tmp_path):
    """The store refuses one link and then answers it: the first reading ends
    with `FileSetBusyError`, with no file left in the folder, and the next one
    reads the file whole under its temporary name."""
    where, root = out_folder(tmp_path)
    link = link_for(store)
    store.refuse_links = 1

    with pytest.raises(FileSetBusyError) as refused:
        file_transfer._receive_file(link, entries(), root, SET)

    assert str(refused.value).startswith(f"The link of the file {NAMED} (place 2) was refused once")
    assert left(where) == []
    written = file_transfer._receive_file(link, entries(), root, SET)
    assert left(where) == [f"b/c/{written.name}"]
    assert (where / "b/c" / written.name).read_bytes() == BODY
    assert store.refuse_links == 0


def test_a_store_that_cannot_be_reached_ends_with_an_error(store, tmp_path):
    """A link to a port where nothing listens ends with `FileTransferError`
    that says the store could not be reached, holds no status and no part of
    the link. No file is left in the folder."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    link = dataclasses.replace(link_for(store), url=f"http://127.0.0.1:{port}/of/the/test")
    where, root = out_folder(tmp_path)

    error = take_error(lambda: file_transfer._receive_file(link, entries(), root, SET))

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

        error = take_error(lambda: file_transfer._receive_file(link, entries(), root, SET))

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
        file_transfer._receive_file(link, entries(), root, SET, stop=lambda: True)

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
        file_transfer._receive_file(link, entries(), root, SET, stop=stopping)

    assert len(asks) == 2
    assert left(where) == []


def test_a_file_that_cannot_be_written_for_want_of_room_ends_with_the_error_of_the_sdk(
    store, tmp_path, monkeypatch
):
    """When the bytes cannot be written to the file for want of room in the
    folder, the ending is `FileTransferError`: it names the file and the
    folder as it was given, carries the ID of the set and no status, and the
    file made in the folder is removed. Any other error of a write, as a
    folder that cannot be written, is raised as it is."""
    link = link_for(store)
    where, root = out_folder(tmp_path)

    def failing(out: int, block: bytes) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(file_transfer, "_write", failing)

    error = take_error(lambda: file_transfer._receive_file(link, entries(), root, SET))

    assert str(error) == (
        f"The file {NAMED} (at place 2) could not be received: the folder "
        f"{manifest.shown(root.given)} has no space left."
    )
    assert (error.path, error.place, error.status, error.file_set_id) == (NAMED, 2, None, SET)
    assert left(where) == []

    def read_only(out: int, block: bytes) -> None:
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(file_transfer, "_write", read_only)

    with pytest.raises(OSError) as caught:
        file_transfer._receive_file(link, entries(), root, SET)

    assert caught.value.errno == errno.EROFS
    assert left(where) == []


def test_a_link_that_is_not_one_of_the_list_is_never_asked(store, tmp_path):
    """A link whose path is not that of the file at its place in the list is
    refused before the store is asked for it, and no file is made."""
    link = dataclasses.replace(link_for(store), path="b/c/another.bin")
    where, root = out_folder(tmp_path)
    ask, noting = asking()

    error = take_error(lambda: file_transfer._receive_file(link, entries(), root, SET, opener=ask))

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

    error = take_error(lambda: file_transfer._receive_file(link, entries(), root, SET, opener=ask))

    assert "no temporary name was free in the folder of its path" in str(error)
    assert taken.read_bytes() == b"of another call"
    assert (noting.asked, left(where)) == ([], [f"b/c/{taken.name}"])


def received(store, tmp_path):
    """The file of `BODY` read through its link into the folder made for it:
    the link, the folder of the files, its root and what the reading left."""
    link = link_for(store)
    where, root = out_folder(tmp_path)
    return link, where, root, file_transfer._receive_file(link, entries(), root, SET)


def real(where: Path, named: str = NAMED) -> Path:
    """The path under the folder `where` at which the file of the set is kept."""
    return where / named


def of_file(path: Path) -> tuple[int, int]:
    """The device and the inode of what is at `path`: they say which file it is."""
    found = os.lstat(path)
    return found.st_dev, found.st_ino


@pytest.mark.parametrize("way", ["with handles", "without handles"])
def test_the_file_is_put_under_its_real_name_and_the_temporary_name_is_taken_away(
    store, tmp_path, request, way
):
    """The file that was read is put under its real name: it is the same file
    (the same device and inode), and the temporary name is taken away. Nothing
    else is in the folder. The same holds where no folder can be opened, as
    on Windows."""
    opened = request.getfixturevalue("as_windows")[0] if way == "without handles" else None
    link, where, root, written = received(store, tmp_path)

    assert file_transfer.keep_file(link, written, root, SET) is True

    kept = real(where)
    assert left(where) == [NAMED]
    assert kept.read_bytes() == BODY
    assert of_file(kept) == written.written
    assert opened is None or (opened and not any(opened))


def test_the_same_file_that_is_there_already_is_kept(store, tmp_path):
    """The same file is in the place of the real name before the name is
    given: it is kept and not replaced by the file just read, and `False`
    says so. The temporary file is taken away."""
    link, where, root, written = received(store, tmp_path)
    there = real(where)
    there.write_bytes(BODY)
    before = of_file(there)

    assert file_transfer.keep_file(link, written, root, SET) is False

    assert before != written.written
    assert left(where) == [NAMED]
    assert (there.read_bytes(), of_file(there)) == (BODY, before)


@pytest.mark.parametrize(
    "there", ["a file of the same size and another SHA-256", "a shorter file", "a link", "a folder"]
)
def test_anything_else_in_the_place_of_the_file_is_not_replaced(store, tmp_path, there):
    """A file of another SHA-256, a shorter file, a link or a folder that is in
    the place of the real name when it is given ends with `FileExistsError`,
    which names the path in the folder. What is there stays as it was, the
    temporary file is taken away, and nothing is written under the real name."""
    link, where, root, written = received(store, tmp_path)
    kept = real(where)
    other = where / "other.txt"
    if there == "a link":
        other.write_bytes(b"of another file")
        kept.symlink_to(other.name)
    elif there == "a folder":
        kept.mkdir()
        (kept / "inner.txt").write_bytes(b"in the folder")
    else:
        kept.write_bytes(b"face" if there == "a shorter file" else b"facex")
    if kept.is_symlink():
        before = os.readlink(kept)
    elif kept.is_dir():
        before = "a folder"
    else:
        before = (kept.read_bytes(), of_file(kept))

    with pytest.raises(FileExistsError) as failed:
        file_transfer.keep_file(link, written, root, SET)

    told = os.path.join(root.given, NAMED)
    assert (failed.value.errno, failed.value.filename) == (errno.EEXIST, told)
    assert manifest.shown(told) in str(failed.value)
    assert os.listdir(where / "b/c") == ["a.bin"]
    if before == "a folder":
        assert kept.is_dir() and (kept / "inner.txt").read_bytes() == b"in the folder"
    elif isinstance(before, str):
        assert kept.is_symlink() and os.readlink(kept) == before == "other.txt"
    else:
        assert (kept.read_bytes(), of_file(kept)) == before


SMALL = b"faces"


def one_file(path: str = "a.txt", body: bytes = SMALL) -> tuple[manifest.Entry, ...]:
    """The files of a page with one file, `body` under its path."""
    return (manifest.Entry(path, len(body), hashlib.sha256(body).hexdigest()),)


@pytest.mark.parametrize(
    "there, answer",
    [
        ("the same file", {0}),
        ("no file", set()),
        ("a file of another size", FileExistsError),
        ("a file of another SHA-256", FileExistsError),
        ("a link", FileExistsError),
        ("a folder", FileExistsError),
    ],
)
def test_the_files_there_already_are_found_or_refused_before_anything_is_written(
    tmp_path, there, answer
):
    """Before the first byte is written, each file of the list is looked for
    under the root: the same file is found by its place; no file is found too;
    a file of another size or of another SHA-256, a link or a folder in its
    place ends with `FileExistsError`, which names the path in the folder, and
    nothing there is changed."""
    where = tmp_path / "out"
    where.mkdir()
    kept = where / "a.txt"
    if there == "a link":
        (tmp_path / "target.txt").write_bytes(SMALL)
        kept.symlink_to("../target.txt")
    elif there == "a folder":
        kept.mkdir()
    elif there == "a file of another size":
        kept.write_bytes(b"face")
    elif there == "a file of another SHA-256":
        kept.write_bytes(b"facex")
    elif there == "the same file":
        kept.write_bytes(SMALL)
    was = sorted(os.listdir(where))
    root = file_transfer.open_root(where)

    if answer is FileExistsError:
        with pytest.raises(FileExistsError) as failed:
            file_transfer.files_there(root, one_file())
        told = os.path.join(root.given, "a.txt")
        assert (failed.value.errno, failed.value.filename) == (errno.EEXIST, told)
        assert manifest.shown(told) in str(failed.value)
    else:
        assert file_transfer.files_there(root, one_file()) == answer

    assert sorted(os.listdir(where)) == was


def test_a_folder_of_the_size_of_the_file_in_the_place_of_the_file_is_not_the_file(
    tmp_path,
):
    """A folder whose size is the size of the file of the list, in the place of
    that file, is not taken for a file that could be the same: it ends with
    `FileExistsError`, which names the path in the folder, and is not read."""
    where = tmp_path / "out"
    where.mkdir()
    kept = where / "a.txt"
    kept.mkdir()
    size = os.stat(kept).st_size
    root = file_transfer.open_root(where)

    with pytest.raises(FileExistsError) as failed:
        file_transfer.files_there(root, one_file("a.txt", b"x" * size))

    assert failed.value.filename == os.path.join(root.given, "a.txt")


OTHER_SET = "00000000-0000-4000-8000-000000000009"


def test_an_old_temporary_file_of_the_same_set_is_taken_out_and_all_others_are_left(
    store, tmp_path, monkeypatch
):
    """Before a file is read, the sweep of every folder of the paths takes out
    of the folder where the file is read a regular file with a temporary name
    of this file set that is more than a day old. A younger one, one of another
    file set, one of another form, a link and a folder with such a name are
    left as they are, also a link that points to a file more than a day old:
    the sweep reads the link itself, not its file. The age is read with the
    clock of the module, which the test steps."""
    clock = file_transfer._now
    now = clock()
    monkeypatch.setattr(file_transfer, "_now", lambda: clock() + 2 * 3600)
    link = link_for(store)
    where, root = out_folder(tmp_path)
    held = where / "b/c"

    def earlier(name: str, changed: float) -> Path:
        """A file an earlier call left, last changed at `changed`."""
        left_behind = held / name
        left_behind.write_bytes(b"of an earlier call")
        os.utime(left_behind, (changed, changed))
        return left_behind

    old_time = now - 23 * 3600
    old = earlier(f".nest-{SET}-2-0123456789abcdef.part", old_time)
    young = earlier(f".nest-{SET}-2-fedcba9876543210.part", now)
    others = [
        earlier(f".nest-{OTHER_SET}-2-0123456789abcdef.part", old_time),
        earlier(f".nest-{SET}-2-01.part", old_time),
        earlier(f".nest-{SET}-2-0123456789abcdef.part.bak", old_time),
        earlier(f".nest-{SET}-2-ABCDEF0123456789.part", old_time),
        earlier(f"prefix.nest-{SET}-2-0123456789abcdef.part", old_time),
    ]
    link_named = held / f".nest-{SET}-3-aaaaaaaaaaaaaaaa.part"
    link_named.symlink_to(others[0].name)
    folder_named = held / f".nest-{SET}-3-bbbbbbbbbbbbbbbb.part"
    folder_named.mkdir()
    for named in (link_named, folder_named):
        os.utime(named, (old_time, old_time), follow_symlinks=False)

    file_transfer.sweep_folders(root, entries(), SET)
    written = file_transfer._receive_file(link, entries(), root, SET)

    assert not old.exists()
    assert young.read_bytes() == b"of an earlier call"
    assert all(other.read_bytes() == b"of an earlier call" for other in others)
    assert link_named.is_symlink() and os.readlink(link_named) == others[0].name
    assert folder_named.is_dir()
    assert held / written.name in held.iterdir()


def test_where_no_link_can_be_made_the_real_name_is_looked_at_and_the_file_renamed(
    store, tmp_path, monkeypatch
):
    """Where the system cannot make a link, the real name is looked at and the
    temporary file is renamed to it when nothing is there. The same file there
    already is kept, and another file there ends with `FileExistsError` that
    names the path and leaves the file as it is."""
    asked = []

    def no_link(*given, **named):
        del given, named
        asked.append(1)
        raise OSError(errno.EPERM, "A link cannot be made here")

    monkeypatch.setattr(os, "link", no_link)
    link, where, root, written = received(store, tmp_path)

    assert file_transfer.keep_file(link, written, root, SET) is True

    kept = real(where)
    assert (kept.read_bytes(), of_file(kept)) == (BODY, written.written)
    assert left(where) == [NAMED]
    link, where, root, written = received(store, tmp_path)
    real(where).write_bytes(BODY)

    assert file_transfer.keep_file(link, written, root, SET) is False

    link, where, root, written = received(store, tmp_path)
    real(where).write_bytes(b"other")
    with pytest.raises(FileExistsError) as failed:
        file_transfer.keep_file(link, written, root, SET)
    assert failed.value.filename == os.path.join(root.given, NAMED)
    assert real(where).read_bytes() == b"other"
    assert left(where) == [NAMED]
    assert len(asked) == 3


@pytest.mark.parametrize("change", ["replaced by another file", "taken away"])
def test_a_temporary_file_that_is_no_longer_the_one_written_gets_no_real_name(
    store, tmp_path, change
):
    """Before the real name is given, the temporary file is opened again and
    shown to be the file that was written. When another file is put under its
    name, or the file is taken away, the call ends with `FileTransferError`:
    the file that is there now stays as it is, and nothing is written under
    the real name."""
    link, where, root, written = received(store, tmp_path)
    temporary = where / "b/c" / written.name
    if change == "replaced by another file":
        other = where / "other.txt"
        other.write_bytes(b"of someone else")
        other.rename(temporary)
        words = "is no longer the file that was written"
    else:
        temporary.unlink()
        words = "could not be opened again"

    with pytest.raises(FileTransferError, match=words):
        file_transfer.keep_file(link, written, root, SET)

    assert not real(where).exists()
    assert temporary.exists() == (change == "replaced by another file")
    if temporary.exists():
        assert temporary.read_bytes() == b"of someone else"


def test_a_folder_where_a_file_is_wanted_ends_with_file_exists_error(tmp_path):
    """A folder in the place of a file of the set ends with `FileExistsError`
    before anything is written: the error names the path in the folder, and
    the folder is left as it is."""
    where, root = out_folder(tmp_path)
    real(where).mkdir()
    (real(where) / "inner.txt").write_bytes(b"in the folder")

    with pytest.raises(FileExistsError) as failed:
        file_transfer.files_there(root, entries())

    told = os.path.join(root.given, NAMED)
    assert (failed.value.errno, failed.value.filename) == (errno.EEXIST, told)
    assert manifest.shown(told) in str(failed.value)
    assert (real(where) / "inner.txt").read_bytes() == b"in the folder"


def files_under(path: str, body: bytes = SMALL) -> tuple[manifest.Entry, ...]:
    """The files of a page with one file under the folder `path`."""
    return one_file(f"{path}/a.txt", body)


@pytest.mark.parametrize("way", ["with handles", "without handles"])
def test_the_folders_of_the_paths_are_made_and_the_folders_there_are_kept(tmp_path, request, way):
    """The folders that the paths of the files need and that are not there are
    made under the root, each one in the folder above it; a folder that is
    there already is kept as it is. The same holds where no folder can be
    opened, as on Windows."""
    opened = request.getfixturevalue("as_windows")[0] if way == "without handles" else None
    where = tmp_path / "out"
    where.mkdir()
    (where / "there").mkdir()
    before = of_file(where / "there")
    root = file_transfer.open_root(where)

    file_transfer.make_folders(root, files_under("there") + files_under("x/y/z"))

    found = sorted(str(found.relative_to(where)) for found in where.rglob("*"))
    assert found == ["there", "x", "x/y", "x/y/z"]
    assert of_file(where / "there") == before
    assert opened is None or not any(opened)


@pytest.mark.parametrize("way", ["with handles", "without handles"])
@pytest.mark.parametrize("what", ["a file", "a link"])
def test_a_file_or_a_link_where_a_folder_is_wanted_ends_before_anything_is_made(
    tmp_path, request, what, way
):
    """A file, or a link to a folder, in the place of a folder of a path ends
    before anything is made with `NotADirectoryError`, which names the path in
    the folder. The link is not followed: nothing is made where it points. The
    same holds where no folder can be opened, as on Windows."""
    if way == "without handles":
        request.getfixturevalue("as_windows")
    where = tmp_path / "out"
    where.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    if what == "a link":
        (where / "a.txt").symlink_to(target)
    else:
        (where / "a.txt").write_bytes(b"a file")
    root = file_transfer.open_root(where)

    with pytest.raises(NotADirectoryError) as failed:
        file_transfer.make_folders(root, files_under("a.txt") + files_under("c"))

    told = os.path.join(root.given, "a.txt")
    assert (failed.value.errno, failed.value.filename) == (errno.ENOTDIR, told)
    assert manifest.shown(told) in str(failed.value)
    assert sorted(os.listdir(where)) == ["a.txt"]
    assert os.listdir(target) == []


def test_a_folder_that_another_download_made_first_is_kept_where_no_handle_can_be_used(
    tmp_path, request, monkeypatch
):
    """Where no folder can be opened, as on Windows: another download makes a
    folder of the way between the look that found nothing and the making of
    it. The download that comes second does not end with the error of the
    system for a file that is there: the folder is looked at again and kept,
    and the folders under it are made. No handle is used."""
    opened = request.getfixturevalue("as_windows")[0]
    where = tmp_path / "out"
    where.mkdir()
    root = file_transfer.open_root(where)
    real = os.mkdir
    made = []

    def making(name, *args, **named):
        real(name, *args, **named)
        made.append(name)
        # Another call made the folder first: the making by the download
        # then ends with the error of the system.
        return real(name, *args, **named)

    monkeypatch.setattr(os, "mkdir", making)

    file_transfer.make_folders(root, files_under("x/y/z"))

    assert made == [os.path.join(where, part) for part in ("x", "x/y", "x/y/z")]
    found = sorted(str(found.relative_to(where)) for found in where.rglob("*"))
    assert found == ["x", "x/y", "x/y/z"]
    assert not any(opened)


def test_a_link_put_where_a_folder_is_wanted_between_a_look_and_the_making_is_not_followed(
    tmp_path, request, monkeypatch
):
    """Where no folder can be opened: between the look that found nothing and
    the making of a folder of the way, a link to a folder is put where the
    folder is wanted, as another call could do. The download does not follow
    the link: it ends with `NotADirectoryError`, which names the path, and
    nothing is made in the folder the link points to."""
    opened = request.getfixturevalue("as_windows")[0]
    where = tmp_path / "out"
    where.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    root = file_transfer.open_root(where)
    made = []

    def making(name, *args, **named):
        os.symlink(target, name)
        made.append(name)

    monkeypatch.setattr(os, "mkdir", making)

    with pytest.raises(NotADirectoryError) as failed:
        file_transfer.make_folders(root, files_under("x/y/z"))

    told = os.path.join(root.given, "x")
    assert (failed.value.errno, failed.value.filename) == (errno.ENOTDIR, told)
    assert str(failed.value) == (
        "[Errno 20] A file, a link or a junction is there where a folder of a path is wanted: "
        + repr(told)
    )
    assert made == [os.path.join(where, "x")]
    assert (os.listdir(where), os.listdir(target)) == (["x"], [])
    assert not any(opened)


def test_a_folder_of_the_way_that_is_a_link_names_its_path_and_the_words_of_a_download(
    tmp_path,
):
    """A folder of the way of a file is a link, put there after the folders of
    the paths were made. The download ends with `NotADirectoryError` whose
    name of the file is the path of the folder in the folder given, and
    whose text is one of a download: the link is not followed. The text of
    the manifest, which says that the link is not sent, is not used."""
    where = tmp_path / "out"
    where.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    root = file_transfer.open_root(where)

    (where / "b").symlink_to(target, target_is_directory=True)

    with pytest.raises(NotADirectoryError) as failed:
        file_transfer.files_there(root, one_file("b/c.txt", SMALL))

    told = os.path.join(where, "b")
    assert (failed.value.errno, failed.value.filename) == (errno.ENOTDIR, told)
    assert str(failed.value) == (
        "[Errno 20] The folder b is a symbolic link, which is not followed.: " + repr(told)
    )
    assert os.listdir(target) == []


def test_a_folder_that_another_download_made_first_is_kept_through_the_handles(
    tmp_path, monkeypatch
):
    """Through the handles of the folders: another download makes a folder of
    the way between the look that found nothing and the making of it. The
    download that comes second does not end with the error of the system for
    a file that is there: the folder is opened through the handle of the
    folder above it and kept, and the folders under it are made the same
    way."""
    where = tmp_path / "out"
    where.mkdir()
    root = file_transfer.open_root(where)
    real = os.mkdir
    made = []

    def making(name, *args, **named):
        real(name, *args, **named)
        made.append(named.get("dir_fd") is not None)
        return real(name, *args, **named)

    monkeypatch.setattr(os, "mkdir", making)

    file_transfer.make_folders(root, files_under("x/y/z"))

    assert made == [True, True, True]
    found = sorted(str(found.relative_to(where)) for found in where.rglob("*"))
    assert found == ["x", "x/y", "x/y/z"]


def test_a_link_put_where_a_folder_is_wanted_is_not_followed_through_the_handles(
    tmp_path, monkeypatch
):
    """Through the handles of the folders: between the look that found nothing
    and the making of a folder of the way, a link to a folder is put where the
    folder is wanted. The download does not follow the link: it ends with
    `NotADirectoryError`, which names the path, and nothing is made in the
    folder the link points to."""
    where = tmp_path / "out"
    where.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    root = file_transfer.open_root(where)
    made = []

    def making(name, *args, **named):
        os.symlink(target, name, dir_fd=named["dir_fd"])
        made.append(name)

    monkeypatch.setattr(os, "mkdir", making)

    with pytest.raises(NotADirectoryError) as failed:
        file_transfer.make_folders(root, files_under("x/y/z"))

    told = os.path.join(root.given, "x")
    assert (failed.value.errno, failed.value.filename) == (errno.ENOTDIR, told)
    assert made == ["x"]
    assert (os.listdir(where), os.listdir(target)) == (["x"], [])


def Record(place: int) -> FileRecord:
    """The record of the file of the page, at its place in the page."""
    return FileRecord(place, NAMED, len(BODY), hashlib.sha256(BODY).hexdigest())


def taking(root: manifest.Root):
    """The action on one file of a download under the folder `root`: the file
    is read through its link and put under its real name."""

    def take(link: FileLink, stop) -> None:
        written = file_transfer._receive_file(link, entries(), root, SET, stop=stop)
        file_transfer.keep_file(link, written, root, SET)

    return take


def asked(store, link: FileLink):
    """A stand-in of the call that asks for the links of a page: it notes each
    asking and answers the one link of the file every time."""
    places = []

    def ask(act, ident, number, *, after=0):
        del act, ident, number
        places.append(after)
        return (link,), None

    return places, ask


def test_a_link_refused_once_is_taken_in_the_next_round_of_a_download(store, tmp_path):
    """The store refuses the first link and answers the next: the round that
    was refused ends, a new round asks for its links from the first file
    waiting on, and the file is put under its name then."""
    where, root = out_folder(tmp_path)
    link = dataclasses.replace(link_for(store), place=2)
    store.refuse_links = 1
    places, ask = asked(store, link)

    file_set_calls._files_sent(_Act(), SET, 0, [Record(2)], taking(root), 4, entries(), ask=ask)

    assert places == [2, 2]
    assert left(where) == [NAMED]
    assert real(where).read_bytes() == BODY
    assert store.refuse_links == 0


def test_a_link_refused_three_times_over_the_rounds_of_a_download_ends_it(store, tmp_path):
    """Each of three rounds has its link refused soon after it was given: the
    third ends the download with the error of an upload, which names the file
    and its place. No file is left in the folder."""
    where, root = out_folder(tmp_path)
    link = dataclasses.replace(link_for(store), place=2)
    store.refuse_links = 3
    places, ask = asked(store, link)

    with pytest.raises(FileSetBusyError) as refused:
        file_set_calls._files_sent(_Act(), SET, 0, [Record(2)], taking(root), 4, entries(), ask=ask)

    assert str(refused.value) == (
        f"The link of the file {NAMED} (place 2) was refused 3 times by the file store; "
        "ask again later."
    )
    assert places == [2, 2, 2]
    assert left(where) == []
    assert store.refuse_links == 0


def giving_as_it_is() -> urllib.request.OpenerDirector:
    """An opener that gives the answer of the store as it is, also one with
    a status that the opener of the SDK raises instead."""
    ask = urllib.request.OpenerDirector()
    ask.add_handler(urllib.request.HTTPHandler())
    return ask


def test_a_refusal_that_an_opener_gives_as_an_answer_ends_with_busy(store, tmp_path):
    """The store answers 403 and an opener gives that answer as it is, without
    raising: the reading ends with `FileSetBusyError` all the same, and no
    file is left in the folder."""
    where, root = out_folder(tmp_path)
    link = link_for(store)
    store.refuse_links = 1

    with pytest.raises(FileSetBusyError) as refused:
        file_transfer._receive_file(link, entries(), root, SET, opener=giving_as_it_is())

    assert str(refused.value).startswith(
        f"The link of the file {NAMED} (place 2) was refused once by the file store"
    )
    assert left(where) == []


def test_without_a_handle_the_sweep_stays_in_the_folder_of_the_download(
    tmp_path,
    monkeypatch,
    as_windows,  # noqa: F811
):
    """Where no handle can be used, as on Windows, the sweep of a folder takes
    out of that folder, by the path of a file in it, the temporary files of the
    file set that are more than a day old. A file of the same name and age in
    another folder, where the process has its current folder, is left as it is.
    The age is read with the clock of the module, which the test steps."""
    opened, _ = as_windows
    clock = file_transfer._now
    monkeypatch.setattr(file_transfer, "_now", lambda: clock() + 2 * 3600)
    now = clock()
    other = tmp_path / "elsewhere"
    other.mkdir()
    where = tmp_path / "out"
    held = where / "b/c"
    held.mkdir(parents=True)
    name = f".nest-{SET}-2-0123456789abcdef.part"

    def earlier(folder: Path, named: str, changed: float) -> Path:
        """A file an earlier call left in `folder`, last changed at `changed`."""
        left_behind = folder / named
        left_behind.write_bytes(b"of an earlier call")
        os.utime(left_behind, (changed, changed))
        return left_behind

    old = earlier(held, name, now - 23 * 3600)
    young = earlier(held, f".nest-{SET}-2-fedcba9876543210.part", now)
    elsewhere = earlier(other, name, now - 23 * 3600)
    before = os.getcwd()
    try:
        os.chdir(other)
        file_transfer._swept(held, SET)
    finally:
        os.chdir(before)

    assert not old.exists()
    assert young.read_bytes() == b"of an earlier call"
    assert elsewhere.read_bytes() == b"of an earlier call"
    assert os.listdir(held) == [young.name]
    assert opened == []


def test_a_quota_that_is_full_ends_as_a_folder_without_room(store, tmp_path, monkeypatch):
    """A write that fails because the quota of the user is full (`EDQUOT`) ends
    as one that fails for want of space: `FileTransferError` that names the
    file and the folder, with the ID of the set, and the file made in the
    folder is removed."""
    link = link_for(store)
    where, root = out_folder(tmp_path)

    def over_quota(out: int, block: bytes) -> None:
        raise OSError(errno.EDQUOT, "Disk quota exceeded")

    monkeypatch.setattr(file_transfer, "_write", over_quota)

    error = take_error(lambda: file_transfer._receive_file(link, entries(), root, SET))

    assert str(error) == (
        f"The file {NAMED} (at place 2) could not be received: the folder "
        f"{manifest.shown(root.given)} has no space left."
    )
    assert (error.path, error.place, error.status, error.file_set_id) == (NAMED, 2, None, SET)
    assert left(where) == []


def test_what_the_system_tells_at_the_close_of_the_file_ends_the_read(store, tmp_path, monkeypatch):
    """Some systems tell only at the close of a file that it could not be
    written. A close that says the device is full (`ENOSPC`) or that the quota
    is exceeded (`EDQUOT`) ends as a write that says so: `FileTransferError`
    that names the file and the folder. Another error of the close is raised
    as it is. In each case the temporary file is removed, and the file never
    gets its real name."""
    link = link_for(store)
    where, root = out_folder(tmp_path)
    real = os.close
    told = {"errno": None}

    def closing(fd: int) -> None:
        """`os.close` of a system that closes the file and then tells of an
        error; it is told for a file only, not for a folder."""
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return real(fd)
        real(fd)
        raise OSError(told["errno"], "Told at the close")

    monkeypatch.setattr(os, "close", closing)
    expected = (
        f"The file {NAMED} (at place 2) could not be received: the folder "
        f"{manifest.shown(root.given)} has no space left."
    )
    for said in errno.ENOSPC, errno.EDQUOT:
        told["errno"] = said
        error = take_error(lambda: file_transfer._receive_file(link, entries(), root, SET))
        assert (str(error), error.file_set_id) == (expected, SET)
        assert left(where) == []
    told["errno"] = errno.EIO
    with pytest.raises(OSError) as caught:
        file_transfer._receive_file(link, entries(), root, SET)
    assert caught.value.errno == errno.EIO
    assert left(where) == []


def test_a_close_that_fails_after_a_write_that_failed_keeps_the_error_of_the_write(
    store, tmp_path, monkeypatch
):
    """A write that fails and a close of the file that fails too, as where the
    device is full: the error raised is that of the write, not that of the
    close, and the file made in the folder is taken out. Before, the error of
    the close was raised in the place of the error of the write and the file
    stayed in the folder."""
    link = link_for(store)
    where, root = out_folder(tmp_path)
    real = os.close

    def writing(out: int, block: bytes) -> None:
        raise OSError(errno.EIO, "Input/output error")

    def closing(fd: int) -> None:
        """`os.close` of a system that closes the file and then tells that the
        device is full; it is told for a file only, not for a folder."""
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return real(fd)
        real(fd)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(file_transfer, "_write", writing)
    monkeypatch.setattr(os, "close", closing)

    with pytest.raises(OSError) as failed:
        file_transfer._receive_file(link, entries(), root, SET)

    assert failed.value.errno == errno.EIO
    assert (failed.value.__context__, failed.value.__cause__) == (None, None)
    assert left(where) == []


def test_a_file_is_not_closed_a_second_time_after_a_close_that_failed(store, tmp_path, monkeypatch):
    """After a close of the file that failed, the file is not closed again:
    not after a read that ended well, and not after a write that failed: the
    handle was let go even where the close failed. A stand-in of `os.close`
    notes each call first, also a second one on a handle that is closed
    already. Each of the two reads is counted alone."""
    link = link_for(store)
    real, calls = os.close, []

    def closing(fd: int) -> None:
        """`os.close` of a system that closes the file and then tells of an
        error, for a file only. A call on a handle that is closed already is
        noted and answers `EBADF`, as the system does."""
        try:
            regular = stat.S_ISREG(os.fstat(fd).st_mode)
        except OSError:
            calls[-1].append(fd)
            raise OSError(errno.EBADF, os.strerror(errno.EBADF)) from None
        if not regular:
            return real(fd)
        calls[-1].append(fd)
        real(fd)
        raise OSError(errno.EIO, "Told at the close")

    def failing(out: int, block: bytes) -> None:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "close", closing)
    for reading in range(2):
        calls.append([])
        if reading:
            monkeypatch.setattr(file_transfer, "_write", failing)
        root = out_folder(tmp_path / str(reading))[1]
        with pytest.raises(OSError) as caught:
            file_transfer._receive_file(link, entries(), root, SET)

        assert caught.value.errno == errno.EIO
        assert len(calls[reading]) == 1


def failing_close(monkeypatch, number: int) -> list[int]:
    """Closes each regular file, then reports `number`; notes every file call."""
    real, calls = os.close, []

    def closing(fd: int) -> None:
        try:
            regular = stat.S_ISREG(os.fstat(fd).st_mode)
        except OSError:
            calls.append(fd)
            raise
        if not regular:
            return real(fd)
        calls.append(fd)
        real(fd)
        raise OSError(number, os.strerror(number))

    monkeypatch.setattr(os, "close", closing)
    return calls


@pytest.mark.parametrize("answer", ["short", "broken"])
@pytest.mark.parametrize(
    "number, ended",
    [(errno.ENOSPC, FileTransferError), (errno.EIO, OSError)],
    ids=["no room", "another local error"],
)
def test_a_close_error_ends_a_download_whose_try_would_be_repeated(
    store, tmp_path, monkeypatch, answer, number, ended
):
    """A short or broken answer could be tried again, but the close also
    fails. Its local error ends the file, with no room mapped as today; the
    temporary file is removed and its handle is not closed twice."""
    link = link_for(store)
    where, root = out_folder(tmp_path)
    if answer == "short":
        store.then(short=2)
    else:
        store.then(drop="read")
    calls = failing_close(monkeypatch, number)

    with pytest.raises(ended) as caught:
        file_transfer._receive_file(link, entries(), root, SET)

    if ended is FileTransferError:
        assert "has no space left" in str(caught.value)
        assert caught.value.file_set_id == SET
    else:
        assert caught.value.errno == number
    assert left(where) == []
    assert len(calls) == 1


@pytest.mark.parametrize(
    "primary",
    [OSError(errno.EIO, "Input/output error"), KeyboardInterrupt()],
    ids=["a terminal error", "an interruption"],
)
def test_a_close_error_does_not_replace_a_terminal_error_or_interrupt(
    store, tmp_path, monkeypatch, primary
):
    """A close that says no room follows a terminal write error or Ctrl+C.
    The first error stays the one raised, and cleanup still closes just once."""
    link = link_for(store)
    where, root = out_folder(tmp_path)

    def failing(out: int, block: bytes) -> None:
        raise primary

    monkeypatch.setattr(file_transfer, "_write", failing)
    calls = failing_close(monkeypatch, errno.ENOSPC)

    with pytest.raises(type(primary)) as caught:
        file_transfer._receive_file(link, entries(), root, SET)

    assert caught.value is primary
    assert left(where) == []
    assert len(calls) == 1


class Answering(urllib.request.BaseHandler):
    """A part of an opener that answers each request with an error of HTTP
    as `urllib` raises one: it holds the link it was asked for and the
    headers of the answer."""

    handler_order = 100

    def __init__(self, code: int) -> None:
        self.code = code

    def http_open(self, request):
        raise urllib.error.HTTPError(
            request.full_url,
            self.code,
            "Answered",
            email.message.Message(),
            None,
        )


def test_no_error_of_a_read_keeps_the_link_behind_it(store, tmp_path):
    """An error of `urllib` holds the link of the file, in `url` and in its
    text. No error of the SDK that ends a read keeps it: each is made outside
    the block that handles the error of `urllib`, so neither `__context__`
    nor `__cause__` is another error, and the link is in no error. This holds
    for a link the store refused with 403, for a status of 500, for a
    redirect to another address and for a store that cannot be reached.
    No file is left in the folder."""
    where, root = out_folder(tmp_path)
    link = link_for(store)
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    found = []
    for code in (403, 500, 302):
        ask = file_transfer._opener.__wrapped__()
        ask.add_handler(Answering(code))
        ended = FileSetBusyError if code == 403 else (FileTransferError, file_transfer._Again)
        with pytest.raises(ended) as caught:
            file_transfer._receive_file(link, entries(), root, SET, opener=ask)
        found.append(
            caught.value.error if isinstance(caught.value, file_transfer._Again) else caught.value
        )
    elsewhere = dataclasses.replace(link, url=f"http://127.0.0.1:{port}/of/the/test")
    found.append(take_error(lambda: file_transfer._receive_file(elsewhere, entries(), root, SET)))

    for error in found:
        assert (error.__cause__, error.__context__) == (None, None)
        assert link.url not in str(error) + repr(vars(error))
        assert not hasattr(error, "url")
    assert [getattr(error, "status", None) for error in found] == [None, 500, 302, None]
    assert left(where) == []


def test_a_link_that_is_not_http_or_https_is_refused_before_any_request(store, tmp_path):
    """A link whose scheme is not `http` or `https`, as `file:`, `data:` or
    one with no scheme, and a link with no host or a port that is no
    number, ends the read before any request is made with
    `FileTransferError` that names the file and holds neither the link nor
    its text: before, the link was in the `ValueError` of `urllib`. No file
    is left in the folder."""
    where, root = out_folder(tmp_path)
    link = link_for(store)
    asked = []

    class Refusing(urllib.request.BaseHandler):
        handler_order = 100

        def http_open(self, request):
            del request
            asked.append(1)
            raise AssertionError("a request was made")

    ask = file_transfer._opener.__wrapped__()
    ask.add_handler(Refusing())
    for url in (
        "file:///etc/hosts",
        "data:text/plain,faces",
        "of/the/test",
        "http://[::1",
        "http:///of/the/test",
        "http://of.the.test:port/of/the/link",
    ):
        link_now = dataclasses.replace(link, url=url)

        def reading(given=link_now):
            return file_transfer._receive_file(given, entries(), root, SET, opener=ask)

        error = take_error(reading)

        assert str(error).endswith(
            "could not be received: its link is one that no request can be made for, "
            "so no request was made."
        )
        assert (error.path, error.status, error.file_set_id) == (NAMED, None, SET)
        assert url not in str(error) + repr(vars(error))
    assert asked == []
    assert left(where) == []


def test_a_file_that_is_there_is_read_no_further_than_its_size_and_one_byte(tmp_path, monkeypatch):
    """A file that is there already is compared with the file of the set by
    reading no more than its size and one byte more: the byte more says that
    the file is longer than its size, and none is read beyond it. A file of
    one block and a few bytes is read in one block, then in the bytes that
    are left and one more, then in one byte that says that the file is at
    its end. The file is the same file."""
    where, root = out_folder(tmp_path)
    body = b"x" * (file_transfer.BLOCK + 5)
    (where / "a.txt").write_bytes(body)
    asked = []
    real = os.fdopen

    class Reading:
        """The file opened through its handle, which notes how many bytes
        each reading asks for."""

        def __init__(self, held):
            self.held = held

        def __enter__(self):
            return self

        def __exit__(self, *given):
            return self.held.__exit__(*given)

        def read(self, limit=-1):
            asked.append(limit)
            return self.held.read(limit)

    def opening(handle, *args, **named):
        return Reading(real(handle, *args, **named))

    monkeypatch.setattr(os, "fdopen", opening)

    assert file_transfer.files_there(root, one_file("a.txt", body)) == {0}

    assert asked == [file_transfer.BLOCK, 6, 1]


@pytest.mark.parametrize("said", [errno.EMFILE, errno.ENFILE], ids=["EMFILE", "ENFILE"])
def test_that_no_more_file_can_be_opened_is_not_said_as_another_file(tmp_path, monkeypatch, said):
    """The system says that the process has too many open files (`EMFILE`), or
    that the system has (`ENFILE`), when the file that is there already is
    opened to compare it with the file of the set. That error of the system
    ends the lookup as it is, with the path of the file in the folder on
    it: it is not said as if another file were in the place of the file
    of the set."""
    where, root = out_folder(tmp_path)
    (where / "a.txt").write_bytes(SMALL)
    real = os.open

    def opening(name, flags, *args, **named):
        if flags == manifest._FILE_FLAGS:
            raise OSError(said, os.strerror(said), name)

        return real(name, flags, *args, **named)

    monkeypatch.setattr(os, "open", opening)

    with pytest.raises(OSError) as failed:
        file_transfer.files_there(root, one_file("a.txt"))

    assert failed.value.errno == said
    assert failed.value.filename == str(where / "a.txt")


@pytest.mark.parametrize("way", ["with handles", "without handles"])
def test_where_no_link_can_be_made_a_file_under_the_temporary_name_after_the_rename_is_left(
    store, tmp_path, monkeypatch, request, way
):
    """Where the system cannot make a link, the temporary file is renamed to
    the real name. A file that another call puts under the temporary name
    after that rename is left as it is: the name is no longer the name of
    this call. Before, the way out of the call took that file away."""
    opened = request.getfixturevalue("as_windows")[0] if way == "without handles" else None

    def no_link(*given, **named):
        del given, named
        raise OSError(errno.EPERM, "A link cannot be made here")

    monkeypatch.setattr(os, "link", no_link)
    link, where, root, written = received(store, tmp_path)
    real_rename = os.rename

    def renaming(*given, **named):
        real_rename(*given, **named)
        (where / "b/c" / written.name).write_bytes(b"of another call")

    monkeypatch.setattr(os, "rename", renaming)

    assert file_transfer.keep_file(link, written, root, SET) is True

    kept = real(where)
    assert (kept.read_bytes(), of_file(kept)) == (BODY, written.written)
    assert (where / "b/c" / written.name).read_bytes() == b"of another call"
    assert sorted(found.name for found in (where / "b/c").iterdir()) == sorted(
        [NAMED.rpartition("/")[2], written.name]
    )
    assert opened is None or not any(opened)
