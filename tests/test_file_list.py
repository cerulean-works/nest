"""The list of every file of a set, read and checked before the first byte of
a download is written (#527, PR 4b-2c): every page is built again from its
records and compared with the hash the Controller accepted, the pages are
checked as one manifest, and a file in parts is refused by name. The names of
the files are looked at before anything is written too: where the system
cannot hold one, and where two differ by case only."""

import errno
import hashlib
import os
import re
from collections.abc import Callable

import pytest
from test_file_receive import SET, left, out_folder
from test_file_transfer import as_windows  # noqa: F401 (fixtures)
from test_file_transfer_store import folder, served, store  # noqa: F401 (fixtures)

import nest
from nest import file_set_calls, file_transfer, manifest
from nest.errors import FileTransferError
from nest.file_set_calls import FileLink, _Act
from nest.proto import execution_pb2

ANOTHER = "0" * 64
"""A hash of 64 hex letters that no page of these tests has."""


def kept(path: str, body: bytes = b"") -> manifest.Entry:
    """The entry of a file of `body` bytes under `path`."""
    return manifest.Entry(path, len(body), hashlib.sha256(body).hexdigest())


class AsAnswered(_Act):
    """An `_Act` that answers the calls that read the pages and the files of a
    file set with what the test gives, as the wire carries them. The pages are
    built from their files as the manifest writes them; their hashes are those
    the test gives, else the hashes of those pages. Nothing leaves the test."""

    def __init__(self, pages, hashes=None, after=None):
        self.pages = pages
        self.hashes = hashes if hashes is not None else own(pages)
        self.after = after if after is not None else {}

    def send(self, name, request, **kwargs):
        del kwargs
        if name == "GetFileSetPages":
            return execution_pb2.FileSetPages(page_sha256=self.hashes)
        assert name == "GetFileSetFiles"
        number = request.number
        place = sum(len(page) for page in self.pages[:number])
        answer = execution_pb2.FileSetFilesPage(
            files=[
                execution_pb2.FileRecord(
                    place=place + offset, path=entry.path, size=entry.size, sha256=entry.sha256
                )
                for offset, entry in enumerate(self.pages[number])
            ]
        )
        if self.after.get(number, number + 1) < len(self.pages):
            answer.next_number = self.after.get(number, number + 1)
        return answer


def own(pages) -> list[str]:
    """The hashes of the pages built from the files of each, as they are."""
    return [manifest.page_hash(manifest.page(page, number)) for number, page in enumerate(pages)]


def test_the_list_of_a_ready_set_is_the_manifest_that_was_sent(served, store, tmp_path):  # noqa: F811
    """Over the stand-in of the service, with the real calls of the Controller:
    the list of every file of a set that is ready is its manifest as it was
    sent, by place. The hashes of the pages are read before the files."""
    where = folder(tmp_path, ("a.bin", b"faces"), ("b/c.txt", b"of the test"))
    walked = file_transfer.walk(where)
    sent = nest.send_files(where)

    with _Act() as act:
        listed = file_set_calls.listed(act, sent.file_set_id)

    assert listed == tuple(walked.entries)
    assert [name for name, _, _ in served.service.calls][-2:] == ["pages", "manifest_page"]


def test_every_page_is_read_until_no_page_follows():
    """A set whose manifest has two pages: every page is read until no page
    follows, each is compared with its own hash, and the files of both pages
    come in the order of their places."""
    many = [kept(f"many/{number:05}.txt", b"x" * number) for number in range(1001)]
    assert len(list(manifest.pages(many))) == 2

    listed = file_set_calls.listed(AsAnswered([many[:1000], many[1000:]]), SET)

    assert listed == tuple(many)


@pytest.mark.parametrize(
    "pages, hashes, after, words",
    [
        ([[kept("a.txt")]], [ANOTHER], None, "page 0 is not the page whose hash it accepted."),
        (
            [[kept("a.txt")]],
            "one more",
            None,
            "it accepted 2 pages and lists the files of 1.",
        ),
        (
            [[kept("a.txt")], [kept("b.txt")]],
            "one fewer",
            None,
            "page 1 is not the page whose hash it accepted.",
        ),
        (
            [[kept("a.txt")], [kept("b.txt")], [kept("c.txt")]],
            None,
            {0: 2},
            "page 2 comes where page 1 is due.",
        ),
        ([[kept("a.txt"), kept("a.txt")]], None, None, "is in the manifest twice."),
        ([[kept("a"), kept("a/b")]], None, None, "is a file and also a folder"),
        (
            [[kept("/above/the/root"), kept("a.txt")]],
            None,
            None,
            "does not lead from the root of the file set.",
        ),
        ([[kept("")]], None, None, "A path in a manifest is empty."),
        ([[kept("big.bin", b"x")]], None, None, "is in parts, and a file in parts cannot be"),
    ],
)
def test_a_list_that_is_not_the_manifest_accepted_ends_before_anything_is_written(
    pages, hashes, after, words
):
    """A page that is not the one whose hash was accepted, another number of
    pages, a page out of order, a path twice, a file that is also a folder, a
    path above the root and a file in parts end with `FileTransferError`
    before anything is written: the text names what is wrong and says so, and
    the error carries the ID of the file set."""
    if hashes == "one more":
        hashes = own(pages) + [ANOTHER]
    elif hashes == "one fewer":
        hashes = own(pages)[:-1]
    elif hashes is None:
        hashes = own(pages)
    if words.startswith("is in parts"):
        pages[0][0] = manifest.Entry("big.bin", manifest.PART_BYTES + 1, ANOTHER)
        hashes = own(pages)

    with pytest.raises(FileTransferError, match=re.escape(words)) as failed:
        file_set_calls.listed(AsAnswered(pages, hashes, after), SET)

    error = failed.value
    assert "Nothing was written." in str(error)
    assert error.file_set_id == SET
    if words.startswith("is in parts"):
        assert (error.path, error.place) == ("big.bin", 0)


def test_a_link_whose_place_is_outside_the_list_is_never_asked(store, tmp_path):  # noqa: F811
    """A link whose place is outside the list of the files is refused before
    the store is asked for it, as one whose path is not that of the list."""
    from test_file_receive import BODY, NAMED, entries

    link = FileLink(5, NAMED, len(BODY), hashlib.sha256(BODY).hexdigest(), "https://x.invalid", {})
    where, root = out_folder(tmp_path)

    with pytest.raises(FileTransferError, match="is not the link of the file"):
        file_transfer._receive_file(link, entries(), root, SET)

    assert not list(where.rglob("*.part"))


@pytest.mark.parametrize("told_apart", [True, False])
def test_two_paths_that_differ_by_case_only_are_refused_only_where_the_folder_cannot_tell_them_apart(
    tmp_path, monkeypatch, told_apart
):
    """Two files whose paths differ by case only are tried once with a
    temporary file, which is then removed: where the folder tells the two
    names apart nothing is refused and no file is left; where it does not,
    the download ends with `FileTransferError` naming the two paths, and no
    file is left either."""
    made: set[str] = set()
    real = os.open

    def opening(name, flags, *more, **named):
        """`os.open` as on a folder that does not tell two names apart by their
        case: a name is asked for again in another case, it is there already."""
        if not told_apart and flags & os.O_CREAT and str(name).lower() in made:
            raise FileExistsError(errno.EEXIST, "File exists", name)
        opened = real(name, flags, *more, **named)
        if flags & os.O_CREAT:
            made.add(str(name).lower())
        return opened

    monkeypatch.setattr(os, "open", opening)
    where, root = out_folder(tmp_path)
    files = (kept("A.txt"), kept("a.txt"), kept("b/B.txt"))

    if told_apart:
        file_transfer.case_apart(root, SET, files)
    else:
        with pytest.raises(FileTransferError, match="does not tell them apart") as failed:
            file_transfer.case_apart(root, SET, files)
        assert (failed.value.path, failed.value.place) == ("A.txt", 0)
    assert (os.listdir(where), os.listdir(where / "b")) == (["b"], ["c"])


def test_a_name_the_system_cannot_hold_ends_before_anything_is_written(tmp_path, monkeypatch):
    """A path whose name the system cannot hold, as one too long for it, ends
    the download before anything is written with `FileTransferError`: the
    first such path in the order of the files is named, with its place."""
    real = os.stat
    asked = []

    def stating(name, *more, **named):
        """`os.stat` on a system that cannot hold the names of the two long
        files; the names are noted as they are asked."""
        asked.append(str(name))
        if name in ("long.bin", "longer.bin"):
            raise OSError(errno.ENAMETOOLONG, "File name too long", name)
        return real(name, *more, **named)

    monkeypatch.setattr(os, "stat", stating)
    _, root = out_folder(tmp_path)
    files = (kept("a.txt"), kept("b/long.bin"), kept("b/longer.bin"), kept("c.txt"))

    with pytest.raises(FileTransferError) as failed:
        file_transfer.held_names(root, files)

    error = failed.value
    assert str(error).startswith(
        "The path b/long.bin cannot be held by this system: file name too long."
    )
    assert "Nothing was written." in str(error)
    assert (error.path, error.place) == ("b/long.bin", 1)
    assert "longer.bin" not in asked


def test_a_set_is_read_whole_and_a_second_time_each_file_is_kept(served, store, tmp_path):  # noqa: F811
    """Over the stand-in of the service, with the real calls of the Controller
    and the real opener: the list is read, the names are looked at, the
    folders are made, and each file is read through its link and put under its
    real name. A second time, the same files are found there already; each one
    read again is kept, and the folder holds what was sent."""
    where = folder(tmp_path, ("a.bin", b"faces"), ("b/c.txt", b"of the test"))
    sent = nest.send_files(where)
    sent_files = sorted(
        (str(found.relative_to(where)), found.read_bytes())
        for found in where.rglob("*")
        if found.is_file()
    )
    out, root = out_folder(tmp_path)
    answers = []

    for _ in range(2):
        with _Act() as act:
            listed = file_set_calls.listed(act, sent.file_set_id)
            file_transfer.make_folders(root, listed)
            file_transfer.held_names(root, listed)
            answers.append(file_transfer.files_there(root, listed))
            file_transfer.case_apart(root, sent.file_set_id, listed)
            links, after = file_set_calls.download_links(act, sent.file_set_id, 0)
            assert (after, [link.place for link in links]) == (None, [0, 1])
            for link in links:
                written = file_transfer._receive_file(link, listed, root, sent.file_set_id)
                answers.append(file_transfer.keep_file(link, written, root, sent.file_set_id))

    assert answers == [set(), True, True, {0, 1}, False, False]
    found = sorted(
        (str(found.relative_to(out)), found.read_bytes())
        for found in out.rglob("*")
        if found.is_file()
    )
    assert found == sent_files


def test_without_a_handle_a_name_is_looked_at_in_the_folder_of_the_download(
    tmp_path,
    monkeypatch,
    as_windows,  # noqa: F811
):
    """Where no handle can be used, as on Windows, the name of a file is looked
    at by its path in the folder of the download, never as a bare name in the
    current folder of the process. A stand-in of `os.stat` tells of a link in
    the place of the file under that path only: the download ends before
    anything is written with `FileExistsError` that names the path."""
    opened, _ = as_windows
    where, root = out_folder(tmp_path)
    asked: list[str] = []
    real = os.stat

    def stating(name, *more, **named):
        """`os.stat` that tells of a link in its place for the one path under
        the folder of the download, and answers the system otherwise."""
        asked.append(os.fsdecode(os.fspath(name)))
        if asked[-1] == str(where / "b/c/a.bin"):
            raise OSError(errno.ELOOP, "Too many levels of symbolic links", asked[-1])
        return real(name, *more, **named)

    monkeypatch.setattr(os, "stat", stating)
    with pytest.raises(FileExistsError) as failed:
        file_transfer.held_names(root, (kept("a.bin"), kept("b/c/a.bin")))

    asked = [name for name in asked if name not in (str(where), str(where / "b/c"))]
    assert asked == [str(where / "a.bin"), str(where / "b/c/a.bin")]
    assert (failed.value.errno, failed.value.filename) == (
        errno.EEXIST,
        str(where / "b/c/a.bin"),
    )
    assert "A link is in its place" in str(failed.value)
    assert opened == []


def test_without_a_handle_the_names_are_looked_at_whatever_the_current_folder_is(
    tmp_path,
    monkeypatch,
    as_windows,  # noqa: F811
):
    """Where no handle can be used: with the current folder of the process in
    another folder, which holds a file under the name of a file of the set,
    that file is not taken for one in the folder of the download. The names
    asked of the system are the paths under the folder of the download. The
    current folder of the process is put back after the look."""
    opened, _ = as_windows
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "a.bin").write_bytes(b"of the user")
    where, root = out_folder(tmp_path)
    asked: list[str] = []
    real = os.stat

    def stating(name, *more, **named):
        asked.append(os.fsdecode(os.fspath(name)))
        return real(name, *more, **named)

    monkeypatch.setattr(os, "stat", stating)
    before = os.getcwd()
    try:
        os.chdir(other)
        file_transfer.held_names(root, (kept("a.bin"), kept("b/c/a.bin")))
    finally:
        os.chdir(before)

    asked = [name for name in asked if name not in (str(where), str(where / "b/c"))]
    assert asked == [str(where / "a.bin"), str(where / "b/c/a.bin")]
    assert (other / "a.bin").read_bytes() == b"of the user"
    assert os.getcwd() == before
    assert opened == []


def telling_apart_or_not(monkeypatch, told_apart: bool) -> list[str]:
    """Makes `os.open` answer as on a folder that tells two names apart by
    their case when `told_apart` is true, and as one that does not else: a
    name asked for again in another case is there already. Answers the names
    made so far."""
    made: list[str] = []
    real = os.open

    def opening(name, flags, *more, **named):
        if not told_apart and flags & os.O_CREAT and str(name).lower() in made:
            raise FileExistsError(errno.EEXIST, "File exists", name)
        opened = real(name, flags, *more, **named)
        if flags & os.O_CREAT:
            made.append(str(name).lower())
        return opened

    monkeypatch.setattr(os, "open", opening)
    return made


def test_the_case_of_a_folder_of_the_way_is_tried_through_its_handle(tmp_path, monkeypatch):
    """By handle, as where handles can be used: `sub/A` and `sub/a` differ by
    case only in the folder `sub` of their way, which is made before the
    try. The try is made through the handle of the folder `sub`, not through
    that of the root of the download. Where that folder does not tell them
    apart (a stand-in), `FileTransferError` names the two paths with the
    place of the first file, and no file is left in either folder. The root
    is not asked. Before, the only try was made in the root."""
    made = telling_apart_or_not(monkeypatch, False)
    inner = os.open
    held: list[int] = []

    def opening(name, flags, *more, **named):
        if flags & os.O_CREAT and named.get("dir_fd") is not None:
            held.append(os.fstat(named["dir_fd"]).st_ino)
        return inner(name, flags, *more, **named)

    monkeypatch.setattr(os, "open", opening)
    where, root = out_folder(tmp_path)
    files = (kept("sub/A", b"one"), kept("sub/a", b"two"))
    file_transfer.make_folders(root, files)

    with pytest.raises(FileTransferError, match="does not tell them apart") as failed:
        file_transfer.case_apart(root, SET, files)

    assert (failed.value.path, failed.value.place) == ("sub/A", 0)
    assert len(made) == 1
    # Both names of the try are asked in that folder, and nowhere else.
    assert held == [os.stat(where / "sub").st_ino] * 2
    # `out_folder` made the folder `b` already; `sub` holds no file of the try.
    assert (sorted(os.listdir(where)), os.listdir(where / "sub")) == (["b", "sub"], [])


def telling_apart_or_not_by_folder(monkeypatch, told_apart: Callable[[str], bool]) -> list[str]:
    """Makes `os.open` answer, by path as where no handle can be used, as on
    folders that tell two names apart by their case where `told_apart` says so
    of the folder of the name, and as on ones that do not else: a name asked
    for again in another case is there already. Answers the folder of every
    name asked for with a new file, in order."""
    made: set[tuple[str, str]] = set()
    asked: list[str] = []
    real = os.open

    def opening(name, flags, *more, **named):
        if not flags & os.O_CREAT:
            return real(name, flags, *more, **named)
        name = os.fspath(name)
        # A folder given with a separator at its end is the same folder.
        fold = os.path.normpath(os.path.dirname(name))
        asked.append(fold)
        key = (fold, os.path.basename(name).lower())
        if not told_apart(fold) and key in made:
            raise FileExistsError(errno.EEXIST, "File exists", name)
        opened = real(name, flags, *more, **named)
        made.add(key)
        return opened

    monkeypatch.setattr(os, "open", opening)
    return asked


@pytest.mark.parametrize("told_apart", [True, False])
@pytest.mark.parametrize(
    ("paths", "first", "second"),
    [(("A/x", "a/y", "b/z"), "A", "a"), (("b/w", "B", "c.txt"), "b", "B")],
    ids=["two folders", "a folder and a file"],
)
def test_the_paths_of_the_folders_of_a_way_are_told_apart_as_those_of_files(
    tmp_path, monkeypatch, told_apart, paths, first, second
):
    """Two paths that differ by case only in the name of a folder, as `A/x`
    and `a/y`, are found as two files whose names differ by case only are: a
    system that ignores the case would put both in one folder. They are tried
    once with a temporary file made in the folder of the download, which is
    then removed: where the folder tells the names apart nothing is refused
    and no file is left; where it does not, the download ends with
    `FileTransferError` naming the two paths that differ, with the place of
    the first file, and no file is left either. A file and a folder whose
    names differ by case only are found the same way."""
    made = telling_apart_or_not(monkeypatch, told_apart)
    where, root = out_folder(tmp_path)
    files = tuple(kept(path) for path in paths)

    if told_apart:
        file_transfer.case_apart(root, SET, files)
    else:
        with pytest.raises(FileTransferError, match="does not tell them apart") as failed:
            file_transfer.case_apart(root, SET, files)
        assert str(failed.value).startswith(f"The paths {first} and {second} differ by case only, ")
        assert (failed.value.path, failed.value.place) == (first, 0)
    assert len(made) == (2 if told_apart else 1)
    assert (os.listdir(where), os.listdir(where / "b")) == (["b"], ["c"])


def test_two_paths_that_are_the_same_after_case_folding_end_where_they_cannot_be_told_apart(
    tmp_path, monkeypatch
):
    """Two paths that are the same after case folding but not after each letter
    was changed to its small one, as `Straße/one.txt` and `STRASSE/two.txt`,
    are found as two paths that differ by case only. In a folder that does not
    tell two such names apart the download ends with `FileTransferError`
    naming the first two folders of their ways that differ by case only, with
    the place of the first file, and no file is left."""
    made = telling_apart_or_not(monkeypatch, False)
    where, root = out_folder(tmp_path)
    files = (kept("Straße/one.txt", b"one"), kept("STRASSE/two.txt", b"two"))

    with pytest.raises(FileTransferError) as failed:
        file_transfer.case_apart(root, SET, files)

    assert str(failed.value).startswith("The paths Straße and STRASSE differ by case only, ")
    assert (failed.value.path, failed.value.place) == ("Straße", 0)
    assert len(made) == 1
    assert left(where) == []
