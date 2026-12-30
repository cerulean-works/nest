"""`nest.download_files` (#527, PR 4b-2c): every file of a set that is ready is
read into a folder under its path, over the stand-in of the service and of the
store and with the real opener. The files that are whole are kept when the
download is taken up again, two downloads of one set may write one folder at
the same time, and the room free in the folder, the rights of new files, Ctrl+C
and the errors name what they should."""

import errno
import os
import stat
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from test_file_list import telling_apart_or_not, telling_apart_or_not_by_folder
from test_file_transfer import as_windows  # noqa: F401 (fixtures)
from test_file_transfer_store import folder, served, store  # noqa: F401 (fixtures)

import nest
from nest import file_set_calls, file_transfer, manifest
from nest.errors import FileSetBusyError, FileSetNotFoundError, FileTransferError
from nest.file_set_calls import FileSet

FILES = (("a.bin", b"faces"), ("b/c.txt", b"of the test"), ("d/e/f.bin", bytes(range(256))))
"""The files of the set sent, by path and bytes; their places are in this order."""
SORTED = sorted(FILES)
BYTES = sum(len(body) for _, body in FILES)


def sent(tmp_path) -> FileSet:
    """A file set on the stand-in of the service with the files of `FILES`."""
    return nest.send_files(folder(tmp_path, *FILES))


def files_in(where) -> list[tuple[str, bytes]]:
    """The files under the folder `where`, by path and bytes."""
    return sorted(
        (str(found.relative_to(where)), found.read_bytes())
        for found in where.rglob("*")
        if found.is_file()
    )


def nothing(where) -> list[str]:
    """The paths under `where` of every file in it: the files of the set are
    the only ones a download leaves, and no temporary file."""
    return sorted(str(found.relative_to(where)) for found in where.rglob("*") if found.is_file())


def told(monkeypatch) -> tuple[dict[str, int], None]:
    """Make the SDK send each request with a new opener that counts what it is
    asked for, by method: what the store was asked for. The opener of the SDK
    is one object for the whole process, so the counting part is never added
    to it."""
    asked: dict[str, int] = {"GET": 0}
    real = file_transfer._opener

    class Counting(urllib.request.BaseHandler):
        def http_request(self, request):
            asked[request.get_method()] = asked.get(request.get_method(), 0) + 1
            return request

    def opener():
        ask = real.__wrapped__()
        ask.add_handler(Counting())
        return ask

    monkeypatch.setattr(file_transfer, "_opener", opener)
    return asked, None


def test_the_whole_of_a_set_is_read_into_a_folder_that_is_not_there(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """The folder is not there and is made with the folders above it. Each file
    is under its path with the bytes of the set, no temporary file is left, the
    store is asked with GET and for no compression, and the file set is
    answered as it was read."""
    made = sent(tmp_path)
    out = tmp_path / "new" / "deeper"
    asking_for, _ = told(monkeypatch)

    got = nest.download_files(made.file_set_id, out)

    assert (got.file_set_id, got.state, got.files) == (made.file_set_id, "ready", 3)
    assert files_in(out) == SORTED
    assert asking_for == {"GET": 3}
    names = [name for name, _ in served.requests]
    names = names[names.index("SealFileSet") + 1 :]
    assert (names[0], names[-1], names.count("GetFileSetDownloadLinks")) == (
        "GetFileSet",
        "GetFileSetDownloadLinks",
        1,
    )
    assert "SealFileSet" not in names and "PutFileSetPage" not in names


def test_a_second_call_into_the_same_folder_writes_nothing(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """Every file is there already and is the same file: it is kept, the store
    is asked for nothing, the files are not touched, and the answer is the
    same."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    nest.download_files(made.file_set_id, out)
    before = {path: os.stat(out / path, follow_symlinks=False) for path, _ in files_in(out)}
    asking_for, _ = told(monkeypatch)

    again = nest.download_files(made.file_set_id, out)

    assert (again.file_set_id, again.state) == (made.file_set_id, "ready")
    assert asking_for == {"GET": 0}
    assert files_in(out) == SORTED
    for path, _ in files_in(out):
        after = os.stat(out / path, follow_symlinks=False)
        assert (after.st_ino, after.st_mtime_ns) == (before[path].st_ino, before[path].st_mtime_ns)


def test_two_downloads_of_one_set_into_one_folder_at_the_same_time(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
):
    """Two calls, each in its own thread, write one folder at the same time.
    Both end well, the folder holds the files of the set and no temporary file.
    The test holds no order of the two and waits for no time: it only reads
    the folder once both calls ended."""
    made = sent(tmp_path)
    out = tmp_path / "out"

    def download(_):
        return nest.download_files(made.file_set_id, out)

    with ThreadPoolExecutor(max_workers=2) as pool:
        got = list(pool.map(download, range(2)))

    assert [got_one.state for got_one in got] == ["ready", "ready"]
    assert {got_one.file_set_id for got_one in got} == {made.file_set_id}
    assert nothing(out) == [path for path, _ in SORTED]
    assert files_in(out) == SORTED


def test_a_full_disk_ends_with_an_error_that_names_the_folder(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """A write that fails for want of space ends the download with
    `FileTransferError`: it names the file and the folder as it was given and
    carries the ID of the set. The temporary file is taken away, and no file
    is under its name. The files are read one at a time here, so the first is
    the one whose write fails."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    real = os.write

    def full(fd, block):
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as held:
        held.setattr(os, "write", full)
        with pytest.raises(FileTransferError) as filled:
            nest.download_files(made.file_set_id, out, jobs=1)

    error = filled.value
    assert str(error).startswith("The file a.bin (at place 0) could not be received: the folder ")
    assert str(error).endswith(
        "has no space left. The ID of the file set is " + made.file_set_id + "."
    )
    assert (error.path, error.place, error.file_set_id) == ("a.bin", 0, made.file_set_id)
    assert os.fsdecode(os.fspath(out)) in str(error)
    assert nothing(out) == []
    assert real is os.write


class Room:
    """What the system says of the room in a folder, as `statvfs` tells it."""

    def __init__(self, free: int) -> None:
        self.f_bavail, self.f_frsize = free, 1


def saying(monkeypatch, answer) -> None:
    """A stand-in of what reads the room free in a folder: it answers `answer`
    when that is a number, and nothing when it is an error."""

    def read(given):
        if isinstance(answer, BaseException):
            raise answer
        return Room(answer)

    if manifest.BY_HANDLE:
        monkeypatch.setattr(os, "fstatvfs", read)
    else:
        monkeypatch.setattr(os, "statvfs", read)


def test_too_little_room_known_before_the_first_byte_ends_before_anything_is_written(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """The system says that less is free in the folder than the files still to
    download need: the download ends with `FileTransferError` that names the
    folder as it was given and both numbers, names no file and carries the ID
    of the set. No file is written."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    saying(monkeypatch, BYTES - 1)

    with pytest.raises(FileTransferError) as filled:
        nest.download_files(made.file_set_id, out)

    error = filled.value
    assert str(error) == (
        f"The folder {manifest.shown(os.fsdecode(out))} has {BYTES - 1} bytes free, and "
        f"the files still to download are {BYTES} bytes. Nothing was written. The ID of the "
        f"file set is {made.file_set_id}."
    )
    assert (error.path, error.place, error.file_set_id) == (None, None, made.file_set_id)
    assert nothing(out) == []


def test_a_file_that_is_there_already_is_not_counted_and_no_number_lets_it_go_on(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """A file that is there already and is the same is left out of the count of
    the bytes still to download: the room free is enough for the others then.
    Where the system says nothing of the room, the download goes on."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    nest.download_files(made.file_set_id, out)
    (out / "b/c.txt").unlink()
    (out / "d/e/f.bin").unlink()
    saying(monkeypatch, BYTES - len(b"faces"))

    got = nest.download_files(made.file_set_id, out)

    assert files_in(out) == SORTED
    (out / "b/c.txt").unlink()
    saying(monkeypatch, OSError(errno.ENOSYS, "the system has no such number"))

    again = nest.download_files(made.file_set_id, out)

    assert (got.state, again.state) == ("ready", "ready")
    assert files_in(out) == SORTED


@pytest.mark.parametrize("kept", [True, False], ids=["the same file", "another file"])
def test_a_file_that_is_there_is_kept_or_refused(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    kept,
):
    """A file that is there already is kept when it is the same file and is not
    asked for again. When it is another file, the download ends with
    `FileExistsError` that names the path in the folder and carries the ID of
    the set as `file_set_id`, as an error of the system keeps its own text.
    It ends the download before any file is written, and nothing of the user
    is replaced."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    (out / "b").mkdir(parents=True)
    there = out / "b/c.txt"
    there.write_bytes(b"of the test" if kept else b"of another test")
    asking_for, _ = told(monkeypatch)

    if kept:
        assert nest.download_files(made.file_set_id, out).state == "ready"
    else:
        with pytest.raises(FileExistsError) as there_already:
            nest.download_files(made.file_set_id, out)
        assert there_already.value.filename == str(there)
        assert str(there_already.value) == (
            "[Errno 17] It is not the same file as the one of the file set: " + repr(str(there))
        )
        assert vars(there_already.value)["file_set_id"] == made.file_set_id
        assert "The ID of the file set" not in str(there_already.value)
        assert asking_for == {"GET": 0}

    assert asking_for == {"GET": 2 if kept else 0}
    if kept:
        assert files_in(out) == SORTED
    else:
        assert files_in(out) == [("b/c.txt", b"of another test")]


def interrupting(monkeypatch) -> list[str]:
    """Make the reading of a file stop at once and raise `KeyboardInterrupt`
    from the thread that reads, as Ctrl+C in it: the file is not read and its
    temporary file is taken away. The paths of the files the reading began are
    noted."""
    real = file_transfer._receive_file
    began: list[str] = []

    def interrupted(link, entries, root, ident, *, opener=None, stop=None):
        began.append(link.path)
        try:
            real(link, entries, root, ident, opener=opener, stop=lambda: True)
        except file_transfer._Stopped:
            pass
        raise KeyboardInterrupt

    monkeypatch.setattr(file_transfer, "_receive_file", interrupted)
    return began


def test_ctrl_c_while_a_file_is_read_drops_the_others_and_leaves_no_temporary_file(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    capsys,
):
    """Ctrl+C ends the download with `KeyboardInterrupt`: the file being read
    stops, its temporary file is removed, and the files not started are not
    written. One line on stderr names the file set and says how to take the
    download up again."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    began = interrupting(monkeypatch)
    capsys.readouterr()

    with pytest.raises(KeyboardInterrupt):
        nest.download_files(made.file_set_id, out, jobs=1)

    assert began == ["a.bin"]
    assert nothing(out) == []
    told_on = capsys.readouterr().err
    assert told_on == (
        f"nest: the download of the file set {made.file_set_id} stopped before it ended. Take it "
        f'up again with nest.download_files("{made.file_set_id}", the same folder): the files '
        "that are whole are kept.\n"
    )


def test_ctrl_c_before_the_first_byte_prints_the_line_and_writes_nothing(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    capsys,
):
    """Ctrl+C in the thread of the caller before any file is asked for: the
    download ends with `KeyboardInterrupt`, nothing is written and the line
    on stderr names the file set."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    real = file_transfer.check_space

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(file_transfer, "check_space", interrupt)

    with pytest.raises(KeyboardInterrupt):
        nest.download_files(made.file_set_id, out)

    assert nothing(out) == []
    assert made.file_set_id in capsys.readouterr().err
    monkeypatch.setattr(file_transfer, "check_space", real)
    assert real is file_transfer.check_space


def test_a_new_file_has_no_right_to_be_run_and_the_rights_the_umask_leaves(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """A new file is made with no right to be run and with the rights the umask
    leaves of those the user may have; the same holds for a folder made. The
    umask of the test is set for this and put back."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    before = os.umask(0o077)
    try:
        nest.download_files(made.file_set_id, out)
        found = os.stat(out / "a.bin", follow_symlinks=False)
        made_folder = os.stat(out / "b", follow_symlinks=False)
    finally:
        os.umask(before)

    assert stat.S_ISREG(found.st_mode) and not found.st_mode & 0o111
    assert stat.S_IMODE(found.st_mode) == 0o600
    assert stat.S_IMODE(made_folder.st_mode) == 0o700


def test_the_errors_after_the_check_of_the_id_carry_it_and_name_it(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
):
    """An error after the ID was checked carries it as `file_set_id` and names
    it at the end of its text: a set that is not there, and a folder that is a
    file. Nothing is written."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    missing = "00000000-0000-4000-8000-000000000042"

    with pytest.raises(FileSetNotFoundError) as gone:
        nest.download_files(missing, out)

    assert vars(gone.value)["file_set_id"] == missing
    assert str(gone.value).endswith(f"The ID of the file set is {missing}.")
    (tmp_path / "file").write_bytes(b"")
    with pytest.raises(ValueError) as no_folder:
        nest.download_files(made.file_set_id, tmp_path / "file")

    assert vars(no_folder.value)["file_set_id"] == made.file_set_id
    assert str(no_folder.value).endswith(f"The ID of the file set is {made.file_set_id}.")
    assert not out.exists()


@pytest.mark.parametrize(
    ("given", "wrong", "said"),
    [
        ({"file_set_id": "not an ID"}, ValueError, "file_set_id is not a valid UUID"),
        ({"jobs": 0}, ValueError, "jobs is from 1 to"),
        ({"jobs": True}, TypeError, "jobs is a whole number"),
        ({"jobs": "4"}, TypeError, "jobs is a whole number"),
    ],
    ids=["no UUID", "no job", "a boolean", "text for jobs"],
)
def test_an_argument_that_is_wrong_ends_the_download_before_any_call(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    given,
    wrong,
    said,
):
    """A wrong `file_set_id` or `jobs` ends the download before any call is
    made, with an error that names no file set."""
    made = sent(tmp_path)
    asked = len(served.requests)
    arguments = {"file_set_id": made.file_set_id, "jobs": 4} | given

    with pytest.raises(wrong, match=said) as ended:
        nest.download_files(arguments["file_set_id"], tmp_path / "out", jobs=arguments["jobs"])

    assert not hasattr(ended.value, "file_set_id")
    assert len(served.requests) == asked
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("refused", [1, 3], ids=["once", "three times"])
def test_a_link_the_store_refused_is_asked_for_again_and_the_third_ends_the_download(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    refused,
):
    """The store refuses the first link of each round. One refusal: a new
    round asks for its links again and the download ends well. Three: the
    download ends with `FileSetBusyError` that names the file, and the ID of
    the set is on it."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    store.refuse_links = refused * len(FILES)

    if refused == 1:
        assert nest.download_files(made.file_set_id, out).state == "ready"
        assert store.refuse_links == 0
        assert files_in(out) == SORTED
    else:
        with pytest.raises(FileSetBusyError) as busy:
            nest.download_files(made.file_set_id, out, jobs=1)
        assert str(busy.value).startswith(
            "The link of the file a.bin (place 0) was refused 3 times by the file store; "
        )
        assert busy.value.file_set_id == made.file_set_id
        assert nothing(out) == []
    rounds = [name for name, _ in served.requests].count("GetFileSetDownloadLinks")
    assert rounds == 2 if refused == 1 else 3


def test_a_busy_error_without_an_id_of_a_file_set_has_none_and_one_of_a_download_has_it(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
):
    """A busy error made as the answer of the Controller makes it, with its
    message, its kind and its status and without an ID of a file set, has
    `file_set_id` `None`; before, it had no such attribute. One that ends a
    download keeps the ID of the file set."""
    answered = FileSetBusyError("Another seal is being checked.", "busy", "UNAVAILABLE")
    assert answered.file_set_id is None
    made = sent(tmp_path)
    out = tmp_path / "out"
    store.refuse_links = 3 * len(FILES)

    with pytest.raises(FileSetBusyError) as busy:
        nest.download_files(made.file_set_id, out, jobs=1)

    assert busy.value.file_set_id == made.file_set_id
    assert nothing(out) == []


def test_the_path_on_an_error_is_the_one_in_a_folder_given_by_a_relative_path(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """A download into a folder given by a relative path, `out`, where
    another file is in the place of a file of the set, ends with
    `FileExistsError`. The path on the error is the path of that file in
    the folder as it was given, once: `out/b/c.txt`, not the path resolved
    by the SDK and not the folder given twice."""
    made = sent(tmp_path)
    monkeypatch.chdir(tmp_path)
    there = os.path.join("out", "b", "c.txt")
    os.makedirs(os.path.dirname(there))
    with open(there, "wb") as held:
        held.write(b"of another test")

    with pytest.raises(FileExistsError) as refused:
        nest.download_files(made.file_set_id, "out")

    assert refused.value.filename == there
    assert str(refused.value) == (
        "[Errno 17] It is not the same file as the one of the file set: " + repr(there)
    )
    assert refused.value.filename.count(os.path.join("out", "b")) == 1


def test_each_page_is_asked_for_its_links_in_the_order_of_the_pages(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """A set whose manifest has two pages: the links of each page are asked
    for in the order of the pages, and the files of both pages are under their
    paths."""
    made = nest.send_files(
        folder(tmp_path, *((f"many/{number:05}.txt", b"x") for number in range(1001))), jobs=16
    )
    out = tmp_path / "out"
    asked = []
    real = file_set_calls.download_links

    def noting(act, ident, number, *, after=0):
        asked.append(number)
        return real(act, ident, number, after=after)

    monkeypatch.setattr(file_set_calls, "download_links", noting)

    nest.download_files(made.file_set_id, out, jobs=16)

    assert asked == [0, 1]
    assert len(files_in(out)) == 1001
    assert nothing(out) == sorted(f"many/{number:05}.txt" for number in range(1001))


def listings(without_handles, out) -> list[str]:
    """The folders under and with `out` that were listed, from what the fixture
    without handles noted: once for each listing, in their order."""
    _, listed = without_handles
    return [name for name in listed if name == str(out) or name.startswith(str(out) + os.sep)]


def test_a_folder_is_listed_once_for_a_page_of_many_files_in_it(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    as_windows,  # noqa: F811
):
    """Every folder of the paths of the set is listed once for the sweep: not
    once for each file in it. A page of many files in one folder makes one
    listing of that folder, and a folder that no path names is not listed."""
    files = (("top.bin", b"at the top"), ("b/c.txt", b"of the test"))
    files += tuple((f"many/f{number:02}.bin", b"x") for number in range(30))
    made = nest.send_files(folder(tmp_path, *files))
    out = tmp_path / "out"

    nest.download_files(made.file_set_id, out)

    assert listings(as_windows, out) == [str(out), str(out / "b"), str(out / "many")]
    assert files_in(out) == sorted(files)


def test_a_folder_is_listed_once_for_the_pages_with_files_in_it(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    as_windows,  # noqa: F811
):
    """A folder with files in more than one page is listed once: the sweep
    is made once for each folder before the first file is read, not once for
    a page. The set has 1001 files in one folder, which are two pages."""
    many = tuple((f"many/{number:05}.txt", b"x") for number in range(1001))
    made = nest.send_files(folder(tmp_path, *many), jobs=16)
    out = tmp_path / "out"

    nest.download_files(made.file_set_id, out, jobs=16)

    assert listings(as_windows, out) == [str(out / "many")]
    assert len(files_in(out)) == 1001


@pytest.mark.parametrize("without_handles", [False, True], ids=["with handles", "by path"])
def test_an_old_temporary_file_is_taken_out_before_the_first_file_is_read(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    request,
    without_handles,
):
    """In every folder of the paths, a regular file with a temporary name of
    this file set that is more than a day old is taken out before the first
    file is read. A younger one and one of another file set are left as they
    are. Each folder is swept once in the call. The age is read with the
    clock of the module, which the test steps. The sweep is made through the
    handles of the folders and, as on Windows, by the path of each file in
    its folder."""
    if without_handles:
        opened, _ = request.getfixturevalue("as_windows")
    clock = file_transfer._now
    monkeypatch.setattr(file_transfer, "_now", lambda: clock() + 2 * 3600)
    made = sent(tmp_path)
    out = tmp_path / "out"
    held = out / "b"
    held.mkdir(parents=True)
    events: list[str] = []
    swept, answered = file_transfer._swept, file_transfer._answered

    def sweep(folder, ident):
        events.append("swept")
        swept(folder, ident)

    def answer(*given, **named):
        events.append("read")
        return answered(*given, **named)

    monkeypatch.setattr(file_transfer, "_swept", sweep)
    monkeypatch.setattr(file_transfer, "_answered", answer)
    now = clock()
    age = now - 23 * 3600

    def earlier(ident: str, random: str, changed: float) -> Path:
        """A temporary file of the file set `ident` for the file of place 1, as
        an earlier call left it, last changed at `changed`."""
        left_behind = held / file_transfer.TEMPORARY.format(ident=ident, place=1, random=random)
        left_behind.write_bytes(b"of an earlier call")
        os.utime(left_behind, (changed, changed))
        return left_behind

    old = earlier(made.file_set_id, "0123456789abcdef", age)
    young = earlier(made.file_set_id, "fedcba9876543210", now)
    other = earlier("00000000-0000-4000-8000-000000000009", "0123456789abcdef", age)

    nest.download_files(made.file_set_id, out)

    assert not old.exists()
    assert young.read_bytes() == other.read_bytes() == b"of an earlier call"
    assert nothing(out) == sorted(
        [path for path, _ in FILES] + [str(young.relative_to(out)), str(other.relative_to(out))]
    )
    assert events.count("swept") == 3
    if without_handles:
        assert opened and not any(opened)
    assert "swept" not in events[events.index("read") :]


def test_no_room_told_at_the_close_of_a_file_ends_the_download_and_no_file_is_there(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """A close of the file read that says the quota of the user is exceeded
    ends the download with `FileTransferError`, as a write that fails for want
    of space: it names the file and the folder and carries the ID of the set.
    The temporary file is removed and the file never gets its real name: no
    file of the set is in the folder. The files are read one at a time, so the
    first is the one whose close fails."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    real = os.close

    def closing(fd: int) -> None:
        """`os.close` of a system that closes a file and then says that the
        quota is exceeded; a folder is closed as it is."""
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return real(fd)
        real(fd)
        raise OSError(errno.EDQUOT, "Disk quota exceeded")

    with monkeypatch.context() as held:
        held.setattr(os, "close", closing)
        with pytest.raises(FileTransferError) as filled:
            nest.download_files(made.file_set_id, out, jobs=1)

    error = filled.value
    assert str(error).startswith("The file a.bin (at place 0) could not be received: the folder ")
    assert str(error).endswith(
        "has no space left. The ID of the file set is " + made.file_set_id + "."
    )
    assert (error.path, error.place, error.file_set_id) == ("a.bin", 0, made.file_set_id)
    assert nothing(out) == []


@pytest.mark.parametrize(
    ("given", "wrong", "said"),
    [
        (17, TypeError, "The folder is given as text or as a path, not as int."),
        (None, TypeError, "The folder is given as text or as a path, not as NoneType."),
        ("", ValueError, "The folder is named by an empty text."),
        (b"", ValueError, "The folder is named by an empty text."),
    ],
    ids=["a number", "nothing", "empty text", "empty bytes"],
)
def test_a_folder_that_is_no_path_or_an_empty_name_ends_the_download_before_any_call(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    given,
    wrong,
    said,
):
    """A `directory` that is no path or that is an empty text ends the
    download before any call is made, as the other arguments do: the error
    names no file set, and no folder is made. Before, the type and the name
    of the folder were checked only after the list of the files was read."""
    made = sent(tmp_path)
    asked = len(served.requests)

    with pytest.raises(wrong, match=said) as ended:
        nest.download_files(made.file_set_id, given)

    assert not hasattr(ended.value, "file_set_id")
    assert len(served.requests) == asked
    assert sorted(name.name for name in tmp_path.iterdir()) == ["folder"]


@pytest.mark.parametrize(
    ("path", "part"),
    [
        ("a:b/c.txt", "a:b"),
        ("out/C:x", "C:x"),
        ('name<"tag">/file', 'name<"tag">'),
        ("where|either?either*", "where|either?either*"),
        ("back\\slash", "back\\slash"),
        ("a\x01b", "a\x01b"),
        ("NUL", "NUL"),
        ("nul.txt", "nul.txt"),
        ("aux.tar.gz", "aux.tar.gz"),
        ("data/com1", "com1"),
        ("LPT9.txt", "LPT9.txt"),
        ("COM¹", "COM¹"),
        ("folder/PRN/x.bin", "PRN"),
        ("name.", "name."),
        ("name ", "name "),
        ("", ""),
        ("a//b", ""),
    ],
)
def test_a_name_windows_cannot_hold_is_found_by_the_rules_of_windows(path, part, monkeypatch):
    """Each part of a path is read with the rules of Windows: a forbidden
    character or a control character, a drive as its colon, a reserved name
    in any case and with an ending, and a dot or a space at its end. The
    first such part is the answer. The function asks nothing
    of the system: it answers the same on Linux and on macOS."""
    asked = []
    real_stat, real_open = os.stat, os.open

    def noting(call):
        """A stand-in of a call on the system that notes that it was asked."""
        return lambda *given, **named: (asked.append(1), call(*given, **named))[1]

    monkeypatch.setattr(os, "stat", noting(real_stat))
    monkeypatch.setattr(os, "open", noting(real_open))
    assert file_transfer.WINDOWS is False

    found = file_transfer.unheld_on_windows(path)

    assert found == part
    assert asked == []


@pytest.mark.parametrize(
    "path",
    [
        "a.bin",
        "data/deeper/notes.txt",
        "COM10",
        "COM0",
        "LPT10",
        "console",
        "auxiliary",
        "NULx",
        "NULx.txt",
        "x.NUL",
        "a..b",
        ".hidden",
        "ends-with-dash-",
        "über/日本語.txt",
    ],
)
def test_a_name_windows_can_hold_is_not_refused(path):
    """A name Windows holds is left alone: a number over 9 after COM or LPT
    is no device, a name that only begins like one, an ending after the name
    that makes another name, any letter and a name that starts with a dot."""
    assert file_transfer.unheld_on_windows(path) is None


def test_a_space_at_the_end_of_the_stem_does_not_hide_a_reserved_name():
    """Windows reads no space at the end of the stem as part of a name, so
    `NUL .txt` is the device `NUL`, as a name alone or in a folder. Before,
    the stem was compared with the reserved names as it stood, and `NUL `
    was not one of them."""
    assert file_transfer.unheld_on_windows("NUL .txt") == "NUL .txt"
    assert file_transfer.unheld_on_windows("out/NUL  .txt") == "NUL  .txt"


def test_the_names_of_the_console_input_and_output_are_kept_by_windows():
    """`CONIN$` and `CONOUT$`, the input and the output of the console, are
    names Windows keeps for devices, as a name alone or in a folder. Before,
    they were not among the reserved names."""
    assert file_transfer.unheld_on_windows("CONIN$") == "CONIN$"
    assert file_transfer.unheld_on_windows("out/CONOUT$") == "CONOUT$"


def test_on_windows_a_path_windows_cannot_hold_ends_the_download_before_a_folder_is_made(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """Where the system is Windows, a path of the set with a name Windows
    cannot hold ends the download with `FileTransferError` before the first
    folder is made: the error names the path, its name and the place, and
    carries the ID of the set. The system of the test is made to answer that
    it is Windows. With the answer of this system, Linux here, the same set
    is downloaded and each name is made as it is."""
    files = (("ok/a.txt", b"one"), ("data/NUL.bin", b"two"), ("z.txt", b"three"))
    made = nest.send_files(folder(tmp_path, *files))
    out = tmp_path / "out"

    with monkeypatch.context() as held:
        held.setattr(file_transfer, "WINDOWS", True)
        with pytest.raises(FileTransferError) as refused:
            nest.download_files(made.file_set_id, out)

    error = refused.value
    assert str(error).startswith(
        "The path data/NUL.bin (at place 0) has the name NUL.bin, which Windows cannot hold: "
    )
    assert (error.path, error.place, error.file_set_id) == ("data/NUL.bin", 0, made.file_set_id)
    assert not out.exists()
    assert file_transfer.WINDOWS is False

    nest.download_files(made.file_set_id, out)

    assert files_in(out) == sorted(files)


@pytest.mark.parametrize("told_apart", [True, False], ids=["told apart", "not told apart"])
def test_two_paths_that_differ_by_case_only_end_the_download_where_they_cannot_be_told_apart(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    told_apart,
):
    """A set with two paths that differ by case only, `A/x` and `a/y`, is
    downloaded into a folder that tells two such names apart, or does not, as
    one on Windows or on macOS (a stand-in of what the system answers). Where
    it does not, the download ends before anything is written with
    `FileTransferError` that names the first of the two paths, with its place
    and the ID of the file set, and no file is asked for. Where it does, both
    files are written under their paths."""
    made = nest.send_files(folder(tmp_path / "sent", ("A/x", b"faces"), ("a/y", b"of the test")))
    out = tmp_path / "out"
    asking_for, _ = told(monkeypatch)
    telling_apart_or_not(monkeypatch, told_apart)

    if told_apart:
        assert nest.download_files(made.file_set_id, out).state == "ready"
        assert files_in(out) == [("A/x", b"faces"), ("a/y", b"of the test")]
    else:
        with pytest.raises(FileTransferError) as refused:
            nest.download_files(made.file_set_id, out)
        assert str(refused.value) == (
            "The paths A and a differ by case only, and this folder does not tell them apart. "
            f"Nothing was written. The ID of the file set is {made.file_set_id}."
        )
        assert (refused.value.path, refused.value.place) == ("A", 0)
        assert vars(refused.value)["file_set_id"] == made.file_set_id
        assert asking_for == {"GET": 0}
        assert files_in(out) == []


@pytest.mark.parametrize(
    ("paths", "first", "second"),
    [(("A/x.txt", "a/y.txt"), "A", "a"), (("sub/A.txt", "sub/a.txt"), "sub/A.txt", "sub/a.txt")],
)
def test_a_file_under_the_name_of_the_try_of_the_case_is_left_as_it_is(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    paths,
    first,
    second,
):
    """A file is there already under the name that the try of two paths which
    differ by case only would make, as a temporary file of another download
    may be, in the folder of the two paths: the root, or a folder of the way.
    The download ends with `FileTransferError` that names the two paths and
    says that the try could not be made. No file was written and none was
    asked for, and the file that was there is left as it was. Before, it was
    taken out at the end of a try that had not made it."""
    sent = nest.send_files(folder(tmp_path, (paths[0], b"faces"), (paths[1], b"of the test")))
    out = tmp_path / "out"
    (out / os.path.dirname(first)).mkdir(parents=True)
    name = file_transfer.TEMPORARY.format(
        ident=sent.file_set_id, place=0, random="0123456789abcdef"
    )
    (out / os.path.dirname(first) / name).write_bytes(b"of another call")
    monkeypatch.setattr(file_transfer.secrets, "token_hex", lambda width: "0123456789abcdef")
    asking_for, _ = told(monkeypatch)

    with pytest.raises(FileTransferError) as refused:
        nest.download_files(sent.file_set_id, out)

    assert str(refused.value) == (
        f"The paths {first} and {second} differ by case only, and whether this folder "
        "tells them apart could not be tried: a file is there already under a name of the try. "
        f"Nothing was written. The ID of the file set is {sent.file_set_id}."
    )
    assert (refused.value.path, refused.value.place) == (first, 0)
    assert asking_for == {"GET": 0}
    assert files_in(out) == [(os.path.join(os.path.dirname(first), name), b"of another call")]


def test_the_case_of_a_folder_of_the_way_is_tried_in_that_folder(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    as_windows,  # noqa: F811
):
    """Two files, `sub/A` and `sub/a`, differ by case only in a folder of
    their way which does not tell them apart, while the root of the download
    does: a stand-in answers for each folder as such a system would, by
    path. The try is made in the folder `sub` only. The download ends with
    `FileTransferError` naming the two paths before any file is written, no
    file is asked for, no file is left, and the root is not asked. Before,
    the only try was made in the root, which tells them apart, and both
    files were written into a folder that cannot tell them apart."""
    sent = nest.send_files(folder(tmp_path, ("sub/A", b"faces"), ("sub/a", b"of the test")))
    out = tmp_path / "out"
    asking_for, _ = told(monkeypatch)
    asked = telling_apart_or_not_by_folder(monkeypatch, lambda fold: fold == str(out))

    with pytest.raises(FileTransferError) as refused:
        nest.download_files(sent.file_set_id, out)

    assert str(refused.value) == (
        "The paths sub/A and sub/a differ by case only, and this folder does not tell them "
        f"apart. Nothing was written. The ID of the file set is {sent.file_set_id}."
    )
    assert (refused.value.path, refused.value.place) == ("sub/A", 0)
    assert asking_for == {"GET": 0}
    assert asked == [str(out / "sub")] * 2
    assert files_in(out) == []


@pytest.mark.parametrize(
    ("telling", "pair", "asked_for"),
    [
        ({"": True, "d": True}, None, [".", ".", "d", "d"]),
        ({"": False, "d": True}, ("A", "a"), [".", "."]),
        ({"": True, "d": False}, ("d/E", "d/e"), [".", ".", "d", "d"]),
    ],
    ids=["both tell them apart", "the root does not", "the folder of the way does not"],
)
def test_two_pairs_in_two_folders_are_tried_once_each_in_their_folder(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    as_windows,  # noqa: F811
    telling,
    pair,
    asked_for,
):
    """Two pairs of paths that differ by case only are in two folders: `d/E`
    and `d/e` in the folder `d` of their way, and `A/x` and `a/y` in the
    root of the download. Each folder is tried once, in that folder only.
    Where it does not tell the two apart, the download ends with
    `FileTransferError` naming that pair before any file is written and no
    file is left; where both folders tell them apart, the four files are
    written. A stand-in answers for each folder as such a system would, by
    path."""
    sent = nest.send_files(
        folder(
            tmp_path,
            ("d/E", b"faces"),
            ("d/e", b"of the test"),
            ("A/x", b"third"),
            ("a/y", b"fourth"),
        )
    )
    out = tmp_path / "out"
    asking_for, _ = told(monkeypatch)
    apart = {str(out / fold) if fold else str(out): yes for fold, yes in telling.items()}
    # The folders of the files tell their names apart: they are not in question.
    asked = telling_apart_or_not_by_folder(monkeypatch, lambda fold: apart.get(fold, True))

    if pair is None:
        assert nest.download_files(sent.file_set_id, out).state == "ready"
        assert files_in(out) == [
            ("A/x", b"third"),
            ("a/y", b"fourth"),
            ("d/E", b"faces"),
            ("d/e", b"of the test"),
        ]
    else:
        with pytest.raises(FileTransferError) as refused:
            nest.download_files(sent.file_set_id, out)
        assert refused.value.path == pair[0]
        assert asking_for == {"GET": 0}
        assert files_in(out) == []
    # The list is sorted by path: the pair of the root is tried before the other.
    asked_of = [os.path.relpath(fold, out) for fold in asked]
    assert asked_of == asked_for or (pair is None and asked_of[: len(asked_for)] == asked_for)


def without_no_follow(monkeypatch) -> None:
    """Takes `O_NOFOLLOW` out of the flags of an open of a file, as on
    Windows, where the system has no such flag: an open by path follows a
    link."""
    monkeypatch.setattr(
        manifest, "_FILE_FLAGS", manifest._FILE_FLAGS & ~getattr(os, "O_NOFOLLOW", 0)
    )


@pytest.mark.parametrize("standing", ["the same bytes", "other bytes", "nowhere", "a junction"])
def test_a_link_or_a_junction_in_the_place_of_a_file_is_refused_by_path(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    as_windows,  # noqa: F811
    standing,
):
    """Where no handle can be used and an open by path follows a link, as on
    Windows: a link in the place of a file of the set, to a file with the
    same bytes, to one with other bytes or to nothing, is refused before it
    is read, and so is a junction in its place (a stand-in answers for
    `os.path.isjunction`, as Linux has none). The download ends with
    `FileExistsError` which names the path in the folder once, before any
    file is written and before any file is asked for. The link and what it
    points to are left as they were. Before, a link to a file with the same
    bytes was read and counted as the file of the set."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    asking_for, _ = told(monkeypatch)
    without_no_follow(monkeypatch)
    place = out / "a.bin"
    target = tmp_path / "target"
    if standing == "a junction":
        place.write_bytes(FILES[0][1])
        real = os.path.isjunction
        monkeypatch.setattr(
            os.path,
            "isjunction",
            lambda path: os.fspath(path) == str(place) or real(path),
        )
    else:
        if standing != "nowhere":
            target.write_bytes(FILES[0][1] if standing == "the same bytes" else b"of another")
        place.symlink_to(target)

    with pytest.raises(FileExistsError) as refused:
        nest.download_files(made.file_set_id, out)

    assert refused.value.filename == str(place)
    assert str(refused.value) == "[Errno 17] A link or a junction is in its place: " + repr(
        str(place)
    )
    assert asking_for == {"GET": 0}
    # No byte was written and no file was taken out: the link, or the file
    # the stand-in speaks of as a junction, is the only thing there.
    assert [found.name for found in out.iterdir() if found.is_symlink() or found.is_file()] == (
        ["a.bin"]
    )
    if standing in ("the same bytes", "other bytes"):
        assert (os.readlink(place), target.read_bytes()) == (
            str(target),
            FILES[0][1] if standing == "the same bytes" else b"of another",
        )
    else:
        assert not target.exists()


@pytest.mark.parametrize("way", ["d", "d/e"])
@pytest.mark.parametrize("over", ["a folder", "nothing"])
def test_a_junction_in_the_place_of_a_folder_of_the_way_is_refused_by_path(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    as_windows,  # noqa: F811
    way,
    over,
):
    """Where no handle can be used, as on Windows: a junction in the place of a
    folder of the way of a file of the set, over a folder or over nothing, is
    refused (a stand-in answers for `os.path.isjunction`, as Linux has none).
    The download ends with `NotADirectoryError` which names the path in the
    folder once, before the folder is made or swept and before any file is
    written or asked for; nothing is left in the folder of the download.
    Before, the junction was taken for the folder of the way."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    asking_for, _ = told(monkeypatch)
    named = out / way
    if over == "a folder":
        named.mkdir(parents=True)
    real = os.path.isjunction
    monkeypatch.setattr(
        os.path, "isjunction", lambda path: os.fspath(path) == str(named) or real(path)
    )

    with pytest.raises(NotADirectoryError) as refused:
        nest.download_files(made.file_set_id, out)

    assert (refused.value.errno, refused.value.filename) == (errno.ENOTDIR, str(named))
    assert str(refused.value) == (
        f"[Errno 20] The folder {way} is a junction, which is not followed.: " + repr(str(named))
    )
    assert asking_for == {"GET": 0}
    assert [found for found in out.rglob("*") if found.is_file()] == []
    assert os.listdir(named) == [] if over == "a folder" else not named.exists()


def test_a_link_with_the_temporary_name_of_a_file_is_refused_by_path(
    tmp_path,
    monkeypatch,
    as_windows,  # noqa: F811
):
    """Where no handle can be used: before a file that was read whole gets its
    real name, a link or a junction with the name of its temporary file is
    refused. The file ends with `FileTransferError` which says so; the link
    is not opened, and it and what it points to are left as they were."""
    where = tmp_path / "out"
    (where / "b").mkdir(parents=True)
    target = tmp_path / "target"
    target.write_bytes(b"of the user")
    name = file_transfer.TEMPORARY.format(
        ident="00000000-0000-4000-8000-000000000009", place=0, random="0123456789abcdef"
    )
    (where / "b" / name).symlink_to(target)
    written = file_transfer._Written("b", name, (1, 2))
    link = file_set_calls.FileLink(0, "b/c.txt", 5, "0" * 64, "https://x.invalid", {})

    with pytest.raises(FileTransferError) as refused:
        file_transfer._still_written(
            link, written, str(where / "b"), "00000000-0000-4000-8000-000000000009"
        )

    assert "the temporary file made for it is a link or a junction" in str(refused.value)
    assert (os.readlink(where / "b" / name), target.read_bytes()) == (str(target), b"of the user")


def refusing(monkeypatch, call: str, names: str, said: int) -> None:
    """Stands in the call `call` of the system, one of `os.open`, `os.link`
    and `os.rename`, by one that answers the error `said` for what `names`
    names and lets each other call go on: "a folder" is the folder `inner`
    opened through the handle of its folder, "a temporary name" is a file
    made through the handle of a folder under a name of the temporary form,
    and "each call" is every call. The error is made as the system makes it,
    with the names given to the call on it."""
    real = getattr(os, call)

    def asked(first: str, named: dict) -> bool:
        if names == "each call":
            return True
        if names == "a folder":
            return first == "inner" and "dir_fd" in named
        return "dir_fd" in named and file_transfer._OLD.fullmatch(first) is not None

    def standing_in(first, *args, **named):
        if asked(first, named):
            error = OSError(said, os.strerror(said), first)
            error.filename2 = args[0] if call in ("link", "rename") else None
            raise error
        return real(first, *args, **named)

    monkeypatch.setattr(os, call, standing_in)


@pytest.mark.parametrize(
    ("case", "path", "calls", "said"),
    [
        ("a folder is opened", "data/inner/x.txt", (("open", "a folder"),), errno.EACCES),
        ("a file is made", "data/x.txt", (("open", "a temporary name"),), errno.EACCES),
        ("a link is made", "data/x.txt", (("link", "each call"),), errno.EROFS),
        (
            "a file is renamed",
            "data/x.txt",
            (("link", "each call"), ("rename", "each call")),
            errno.EACCES,
        ),
        (
            "a file is made to tell two names apart",
            "A/x.txt",
            (("open", "a temporary name"),),
            errno.EACCES,
        ),
    ],
)
def test_an_error_of_the_system_on_a_name_names_the_path_in_the_folder(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    case,
    path,
    calls,
    said,
):
    """An error of the system on a call made through the handle of a folder
    names only the last part of a path or the temporary name of a file, as a
    `PermissionError` does. The path in the folder, as the folder was given,
    is put on it in place, as on the other errors of a download: where a
    folder of the way is opened, where the file is made, where a link is made
    or the file is renamed, and where a file is made to tell two names apart.
    The download ends and no file is left. Before, the error named `inner` or
    the temporary name alone."""
    alike = case == "a file is made to tell two names apart"
    files = ((path, b"faces"),) + ((("a/y.txt", b"of the test"),) if alike else ())
    made = nest.send_files(folder(tmp_path, *files))
    out = tmp_path / "out"
    for call, names in calls:
        refusing(monkeypatch, call, names, said)

    with pytest.raises(OSError) as refused:
        nest.download_files(made.file_set_id, out)

    error = refused.value
    assert error.errno == said
    if case == "a folder is opened":
        assert (error.filename, error.filename2) == (str(out / "data/inner"), None)
    else:
        found = file_transfer._OLD.fullmatch(os.path.basename(error.filename))
        where = str(out) if alike else str(out / "data")
        assert os.path.dirname(error.filename) == where
        assert found is not None and found["place"] == "0"
        named = str(out / "data/x.txt") if calls[0][0] == "link" else None
        assert error.filename2 == named
    assert files_in(out) == []


def test_a_name_the_system_cannot_hold_ends_the_download_before_anything_is_written(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """The system cannot hold the name of one file of the set, as one that is
    too long for it (said by a stand-in of what the system answers to a look at
    a file, without following a link). The download ends before anything is
    written with `FileTransferError` that names the path and its place, with
    the ID of the file set, and no file is asked for. The name is looked at
    in its folder, through the handle of the folder."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    asking_for, _ = told(monkeypatch)
    real = os.stat
    seen = []

    def looking(name, *args, **named):
        if named.get("follow_symlinks") is False and str(name).endswith("c.txt"):
            seen.append(str(name))
            raise OSError(errno.ENAMETOOLONG, "File name too long", str(name))
        return real(name, *args, **named)

    monkeypatch.setattr(os, "stat", looking)

    with pytest.raises(FileTransferError) as refused:
        nest.download_files(made.file_set_id, out)

    assert str(refused.value) == (
        "The path b/c.txt cannot be held by this system: file name too long. Nothing was written. "
        f"The ID of the file set is {made.file_set_id}."
    )
    assert (refused.value.path, refused.value.place) == ("b/c.txt", 1)
    assert vars(refused.value)["file_set_id"] == made.file_set_id
    assert seen == ["c.txt"]
    assert asking_for == {"GET": 0}
    assert files_in(out) == []


@pytest.mark.parametrize("in_folder", [False, True], ids=["the file", "a folder of the way"])
def test_a_path_in_the_form_of_a_temporary_file_of_its_own_set_ends_the_download(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    in_folder,
):
    """A path of the set has a part with the form of a temporary file of the file set
    itself: the file, or a folder of its way. The download ends before the first folder
    is made, with `FileTransferError` that names the path, the part (which holds the ID
    of the set) and the place and carries the ID of the set as its attribute: the sweep
    of a later download would take a finished file under that name out as one that an
    earlier call left. The paths are changed on the way from the service by a stand-in of
    the call that reads them. A part in the form of a temporary file of another file set
    is not refused."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    asking_for, _ = told(monkeypatch)
    listed = file_set_calls._listed
    own = file_transfer.TEMPORARY.format(ident=made.file_set_id, place=1, random="0123456789abcdef")

    def renamed(entry):
        if entry.path != "b/c.txt":
            return entry
        path = f"b/{own}/c.txt" if in_folder else f"b/{own}"
        return manifest.Entry(path, entry.size, entry.sha256)

    def pages(act, ident):
        return tuple(tuple(renamed(entry) for entry in page) for page in listed(act, ident))

    monkeypatch.setattr(file_set_calls, "_listed", pages)

    with pytest.raises(FileTransferError) as refused:
        nest.download_files(made.file_set_id, out)

    path = f"b/{own}/c.txt" if in_folder else f"b/{own}"
    assert str(refused.value) == (
        f"The path {manifest.shown(path)} (at place 1) has the name {manifest.shown(own)}, which "
        "is the form of a temporary file of this file set: a later download would take a file "
        "under it out as one that an earlier call left. Nothing was written."
    )
    assert (refused.value.path, refused.value.place) == (path, 1)
    assert vars(refused.value)["file_set_id"] == made.file_set_id
    assert asking_for == {"GET": 0}
    assert not out.exists()

    # The form of a temporary file of another file set is not one of this set.
    other = file_transfer.TEMPORARY.format(
        ident="00000000-0000-4000-8000-000000000009", place=1, random="0123456789abcdef"
    )
    file_transfer.refuse_own_temporary(
        (manifest.Entry(f"b/{other}", 3, "0" * 64), manifest.Entry("b/c.txt", 3, "0" * 64)),
        made.file_set_id,
    )


@pytest.mark.parametrize(
    "written",
    ["{%s}".__mod__, "urn:uuid:%s".__mod__],
    ids=["in braces", "as a URN"],
)
def test_the_id_of_a_set_given_in_another_way_names_its_temporary_files_in_the_small_form(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    written,
):
    """The ID of a file set is accepted as it is written in braces or as a URN,
    and it is used in one form: the small letters
    and the short form that `str` gives of a UUID. Each temporary file made by the
    download has a name of the temporary form with the ID in that form, so
    a later download of the set, which asks for it in any way of writing,
    tells its leftover files from those of other sets. The set is
    downloaded whole."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    created, names = file_transfer._created, []

    def making(*given, **named):
        name, held = created(*given, **named)
        names.append(name)
        return name, held

    monkeypatch.setattr(file_transfer, "_created", making)

    assert nest.download_files(written(made.file_set_id), out).state == "ready"

    assert files_in(out) == SORTED
    assert names and all(
        file_transfer.own_temporary(name, made.file_set_id) == name for name in names
    )


def test_the_root_is_closed_when_the_download_ends_however_it_ends(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """The folder of the download is opened once as the root, and its handle
    is closed when the download ends with an error and when it ends well: no
    handle is left open. The closing is seen by a stand-in of the method
    that closes the root, which says whether the handle was open."""
    made = sent(tmp_path)
    out = tmp_path / "out"
    (out / "b").mkdir(parents=True)
    (out / "b/c.txt").write_bytes(b"of another test")
    closed = []
    real = manifest.Root.close

    def closing(root):
        closed.append(not root.closed)
        real(root)

    monkeypatch.setattr(manifest.Root, "close", closing)

    with pytest.raises(FileExistsError):
        nest.download_files(made.file_set_id, out)
    (out / "b/c.txt").write_bytes(b"of the test")

    assert nest.download_files(made.file_set_id, out).state == "ready"

    assert closed == [True, True]
    assert files_in(out) == SORTED


def test_a_link_and_a_folder_with_a_temporary_name_are_left_by_the_sweep_by_path(
    tmp_path, request, monkeypatch
):
    """Where no folder can be opened, as on Windows, and each file of the
    sweep is taken out by its path: a regular file with a temporary name of
    this file set, more than a day old, is taken out of the folder of the
    download. A link with such a name, which points to a file outside the
    folder that is more than a day old too, and a folder with such a name
    are left, and the file the link points to is left too: the sweep reads
    the link itself, not its file."""
    request.getfixturevalue("as_windows")
    taken = []
    real = os.unlink

    def unlinking(name, **named):
        taken.append(named.get("dir_fd"))
        return real(name, **named)

    monkeypatch.setattr(os, "unlink", unlinking)
    ident = "00000000-0000-4000-8000-000000000009"
    where = tmp_path / "out"
    where.mkdir()
    root = file_transfer.open_root(where)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    age = file_transfer._now() - 3 * file_transfer.DAY
    os.utime(outside, (age, age))

    def temporary(place: int, random: str) -> Path:
        return where / file_transfer.TEMPORARY.format(ident=ident, place=place, random=random)

    old = temporary(1, "0123456789abcdef")
    link = temporary(2, "fedcba9876543210")
    folder = temporary(3, "aaaaaaaaaaaaaaaa")
    old.write_bytes(b"of an earlier call")
    link.symlink_to(outside)
    folder.mkdir()
    for named in (old, link, folder):
        os.utime(named, (age, age), follow_symlinks=False)

    file_transfer.sweep_folders(root, (manifest.Entry("a.txt", 0, "0" * 64),), ident)

    assert not old.exists()
    assert link.is_symlink() and outside.read_bytes() == b"outside"
    assert folder.is_dir()
    assert taken == [None]


def test_a_junction_that_appears_after_the_folders_were_made_ends_the_sweep(
    tmp_path,
    monkeypatch,
    as_windows,  # noqa: F811
):
    """Where no handle can be used, as on Windows: the folders of the ways
    were made, and a junction is in the place of a folder of the way when
    the sweep comes (a stand-in answers for `os.path.isjunction`, as Linux
    has none). `sweep_folders` ends with `NotADirectoryError` that names
    the folder, and the old temporary file that is there is left in place.
    Before, only the making of the folders refused a junction."""
    walked = file_transfer.walk(folder(tmp_path, *FILES))
    out = tmp_path / "out"
    out.mkdir()
    root = file_transfer.open_root(out)
    file_transfer.make_folders(root, walked.entries)
    old = out / "d" / ".nest-00000000-0000-4000-8000-000000000000-2-0123456789abcdef.part"
    old.write_bytes(b"of an earlier call")
    before = file_transfer._now() - 2 * file_transfer.DAY
    os.utime(old, (before, before))
    named = out / "d"
    real = os.path.isjunction
    monkeypatch.setattr(
        os.path, "isjunction", lambda path: os.fspath(path) == str(named) or real(path)
    )

    with pytest.raises(NotADirectoryError) as refused:
        file_transfer.sweep_folders(root, walked.entries, "00000000-0000-4000-8000-000000000000")

    assert (refused.value.errno, refused.value.filename) == (errno.ENOTDIR, str(named))
    assert str(refused.value) == (
        "[Errno 20] The folder d is a junction, which is not followed.: " + repr(str(named))
    )
    assert old.read_bytes() == b"of an earlier call"


@pytest.mark.parametrize("ending", [".part", ".PART"], ids=["the small name", "the capital name"])
def test_a_close_that_fails_after_the_create_of_a_name_of_the_case_takes_the_file_out(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    ending,
):
    """The try of two paths which differ by case only made a file under one
    of its two names, and the close of that file fails. The file that was
    made is taken out: nothing of the try is left in the folder, and the
    download ends with the error of the system before any file is asked
    for."""
    made = nest.send_files(folder(tmp_path, ("A/x", b"faces"), ("a/y", b"of the test")))
    out = tmp_path / "out"
    asking_for, _ = told(monkeypatch)
    real_open, real_close, of_name = os.open, os.close, []

    def opening(path, flags, *args, **kwargs):
        handle = real_open(path, flags, *args, **kwargs)
        if os.path.basename(os.fsdecode(path)).endswith(ending):
            of_name.append(handle)
        return handle

    def closing(handle):
        real_close(handle)
        if handle in of_name:
            raise OSError(errno.EIO, "Told at the close")

    monkeypatch.setattr(os, "open", opening)
    monkeypatch.setattr(os, "close", closing)

    with pytest.raises(OSError) as failed:
        nest.download_files(made.file_set_id, out)

    assert failed.value.errno == errno.EIO
    assert asking_for == {"GET": 0}
    assert files_in(out) == []


@pytest.mark.parametrize(
    ("paths", "first", "second"),
    [(("A/x.txt", "a/y.txt"), "A", "a"), (("sub/A.txt", "sub/a.txt"), "sub/A.txt", "sub/a.txt")],
)
def test_a_file_under_the_capital_name_of_the_try_of_the_case_is_left_as_it_is(
    served,  # noqa: F811
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    paths,
    first,
    second,
):
    """A file is there already under the capital name that the try of two
    paths which differ by case only would make, and under no other: the
    download ends with `FileTransferError`. No file was written and none
    was asked for, and the file that was there is left as it was."""
    sent = nest.send_files(folder(tmp_path, (paths[0], b"faces"), (paths[1], b"of the test")))
    out = tmp_path / "out"
    (out / os.path.dirname(first)).mkdir(parents=True)
    name = file_transfer.TEMPORARY.format(
        ident=sent.file_set_id, place=0, random="0123456789abcdef"
    ).upper()
    (out / os.path.dirname(first) / name).write_bytes(b"of another call")
    monkeypatch.setattr(file_transfer.secrets, "token_hex", lambda width: "0123456789abcdef")
    asking_for, _ = told(monkeypatch)

    with pytest.raises(FileTransferError) as refused:
        nest.download_files(sent.file_set_id, out)

    assert (refused.value.path, refused.value.place) == (first, 0)
    assert asking_for == {"GET": 0}
    assert files_in(out) == [(os.path.join(os.path.dirname(first), name), b"of another call")]
