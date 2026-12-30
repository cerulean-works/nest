"""The sending of a folder on the machine of the user (#527, PR 4b-2b): the errors
of a folder, the walk of the folder, `exclude`, and the line told before the
first call. No store and no server of gRPC is needed: what goes through a link
is in `tests/test_file_transfer_store.py`."""

import errno
import hashlib
import os
import resource
import socket
import stat
from pathlib import Path

import pytest

import nest
from nest import errors, file_objects, file_transfer, manifest


def test_the_error_of_a_folder_that_is_no_manifest_is_a_value_error():
    assert errors.InvalidManifestError.__bases__ == (ValueError,)


def test_the_error_of_a_file_that_changed_is_a_value_error():
    assert errors.FileChangedError.__bases__ == (ValueError,)


def test_the_error_of_a_file_that_could_not_be_sent_is_an_os_error():
    error = errors.FileTransferError("said", "a/file", 7, 503)

    assert errors.FileTransferError.__bases__ == (OSError,)
    assert (str(error), error.path, error.place, error.status) == ("said", "a/file", 7, 503)
    assert errors.FileTransferError("said", "a/file", 7).status is None


def tree(root, *paths):
    """Files under the folder `root` of a test, by their path; a path that ends
    with `/` is a folder with no file in it. The bytes of a file are its path."""
    for path in paths:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.endswith("/"):
            target.mkdir()
        else:
            target.write_bytes(path.encode("utf-8"))
    return root


def contents(walked):
    """What a walk holds: the path and the bytes of each file, in order."""
    return [(entry.path, entry.path.encode("utf-8")) for entry in walked.entries]


def test_every_regular_file_under_the_folder_is_walked_under_its_path(tmp_path):
    root = tree(
        tmp_path / "folder",
        "a.txt",
        "a/b",
        "docs/deep/x.bin",
        "docs/readme.md",
        "docs/.hidden/y",
        ".env",
        ".git/config",
        "a.b/z",
        "empty/",
    )

    walked = file_transfer.walk(root)

    assert contents(walked) == [
        (".env", b".env"),
        (".git/config", b".git/config"),
        ("a.b/z", b"a.b/z"),
        ("a.txt", b"a.txt"),
        ("a/b", b"a/b"),
        ("docs/.hidden/y", b"docs/.hidden/y"),
        ("docs/deep/x.bin", b"docs/deep/x.bin"),
        ("docs/readme.md", b"docs/readme.md"),
    ]
    # .env by its name; .git/config and docs/.hidden/y by a folder of their path.
    assert (walked.dotted, walked.size) == (
        3,
        sum(len(path) for path, _ in contents(walked)),
    )
    assert walked.pages == tuple(manifest.pages(walked.entries))
    assert [entry.sha256 for entry in walked.entries] == [
        hashlib.sha256(body).hexdigest() for _, body in contents(walked)
    ]


def test_a_folder_given_as_a_link_is_followed_once_and_its_files_keep_their_paths(
    tmp_path, monkeypatch
):
    """The folder is opened once, as it was given: the link on its way is
    followed at that opening and nowhere else. The files keep their paths from
    the folder given, and nothing resolves the path that was given."""
    real = tree(tmp_path / "real", "a.txt", "inner/b.txt")
    given = tmp_path / "given"
    given.symlink_to(real, target_is_directory=True)
    resolved, opened = [], []
    realpath, real_open = os.path.realpath, os.open

    def counting(path, *args, **kwargs):
        resolved.append(os.fspath(path))
        return realpath(path, *args, **kwargs)

    def opening(name, *args, **kwargs):
        if os.fspath(name) == os.fspath(given):
            opened.append(name)
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", counting)
    monkeypatch.setattr(os, "open", opening)

    walked = file_transfer.walk(given)

    assert [entry.path for entry in walked.entries] == ["a.txt", "inner/b.txt"]
    assert not any(str(real) in entry.path for entry in walked.entries)
    # The folder given was opened once, by the path given, and nothing resolved it.
    assert opened == [given] and resolved == []
    assert walked.root.path == given


def test_a_link_to_what_is_not_a_folder_is_not_a_folder(tmp_path):
    target = tmp_path / "file.txt"
    target.write_bytes(b"file.txt")
    given = tmp_path / "given"
    given.symlink_to(target)

    with pytest.raises(ValueError) as refused:
        file_transfer.walk(given)

    assert str(refused.value) == f"The folder {given} is not a folder."


@pytest.mark.parametrize("what", ["file", "missing", "empty"])
def test_what_is_no_folder_and_a_folder_with_no_file_answer_value_error(tmp_path, what):
    root = tree(tmp_path / "folder", "a.txt")
    empty = tmp_path / "empty"
    empty.mkdir()
    given = {"file": root / "a.txt", "missing": root / "missing", "empty": empty}[what]
    said = "holds no file to send." if what == "empty" else "is not a folder."

    with pytest.raises(ValueError) as refused:
        file_transfer.walk(given)

    assert str(refused.value) == f"The folder {given} {said}"


def test_a_link_inside_the_folder_is_not_followed_and_is_named_by_its_path(tmp_path):
    root = tree(tmp_path / "folder", "a.txt")
    outside = tree(tmp_path / "outside", "secret.txt")
    (root / "link").symlink_to(outside / "secret.txt")
    (root / "to-folder").symlink_to(outside, target_is_directory=True)

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)

    assert str(refused.value) == "The path link is a symbolic link, which is not sent."


def test_what_is_not_a_regular_file_is_refused_by_its_path(tmp_path):
    root = tree(tmp_path / "folder", "a.txt", "inner/b.txt")
    os.mkfifo(root / "inner" / "pipe")

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)

    assert str(refused.value) == "The path inner/pipe is not a regular file."


def test_a_file_over_the_limit_of_a_file_set_is_refused_before_it_is_hashed(tmp_path, monkeypatch):
    root = tree(tmp_path / "folder", "a.txt")
    with open(root / "big.bin", "wb") as big:
        big.truncate(file_objects.LARGEST_FILE_BYTES + 1)
    hashed: list[str] = []
    real = manifest.hash_file

    def noting(path, relative):
        hashed.append(relative)
        return real(path, relative)

    monkeypatch.setattr(manifest, "hash_file", noting)

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)

    assert str(refused.value) == "The file big.bin is over 64 MiB."
    assert hashed == ["a.txt"]


def test_a_file_that_cannot_be_read_is_refused_by_its_path(tmp_path, monkeypatch):
    root = tree(tmp_path / "folder", "a.txt")
    real = manifest.hash_file

    def refusing(path, relative):
        if relative == "a.txt":
            raise PermissionError(13, "Permission denied", "more of the system's text")
        return real(path, relative)

    monkeypatch.setattr(manifest, "hash_file", refusing)

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root / ".." / "folder")

    assert str(refused.value) == "The file a.txt could not be read: permission denied."


def test_a_folder_that_cannot_be_read_is_refused_by_its_path(tmp_path, monkeypatch):
    root = tree(tmp_path / "folder", "a.txt", "inner/b.txt")
    real = manifest.open_folder

    def refusing(where, relative):
        if relative == "inner":
            raise PermissionError(13, "Permission denied")
        return real(where, relative)

    monkeypatch.setattr(manifest, "open_folder", refusing)

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)

    assert str(refused.value) == "The folder inner could not be read: permission denied."


def test_a_path_the_manifest_takes_not_is_refused(tmp_path):
    root = tree(tmp_path / "folder", "a\\b")

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)

    assert str(refused.value) == "The path a\\b does not lead from the root of the file set."


def test_a_file_that_changed_while_it_was_hashed_is_refused_by_its_path(tmp_path, monkeypatch):
    root = tree(tmp_path / "folder", "a.txt")
    said = "The file a.txt changed while it was read."

    def refusing(path, relative):
        raise manifest.ManifestRefused(said)

    monkeypatch.setattr(manifest, "hash_file", refusing)

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)

    assert str(refused.value) == said
    assert refused.value.__cause__ is None


def paths(walked):
    """The paths of the files a walk holds, in order."""
    return [entry.path for entry in walked.entries]


PATTERN_TREE = (
    ".git/config",
    ".git/HEAD",
    "a.txt",
    "docs/.git/config",
    "docs/readme.md",
    "docs/__pycache__/y.cpython-312.pyc",
    "__pycache__/x.cpython-312.pyc",
    "a.log",
    "logs/b/debug.log",
    "a.JPG",
    "data/2024-01.csv",
    "data/2025-06.csv",
)
EVERY_PATH = sorted(PATTERN_TREE)


@pytest.mark.parametrize(
    ("pattern", "gone"),
    [
        ("*.log", ["a.log", "logs/b/debug.log"]),
        ("a.txt", ["a.txt"]),
        (".git", [".git/HEAD", ".git/config"]),
        ("*/.git", ["docs/.git/config"]),
        ("__pycache__", ["__pycache__/x.cpython-312.pyc"]),
        ("*/__pycache__", ["docs/__pycache__/y.cpython-312.pyc"]),
        ("data/2024-*", ["data/2024-01.csv"]),
        ("docs/*", ["docs/.git/config", "docs/__pycache__/y.cpython-312.pyc", "docs/readme.md"]),
    ],
)
def test_a_pattern_leaves_out_the_paths_it_matches_on_the_whole_path(tmp_path, pattern, gone):
    walked = file_transfer.walk(tree(tmp_path / "folder", *PATTERN_TREE), exclude=[pattern])

    assert paths(walked) == [path for path in EVERY_PATH if path not in gone]
    assert [entry.path for entry in manifest.check_manifest(walked.pages)] == paths(walked)
    # Each pattern is matched once against each path it comes near: `docs/*`
    # also matches the folder `docs/.git` and `docs/__pycache__`.


def test_more_than_one_pattern_is_given_and_each_one_leaves_its_own_paths_out(tmp_path):
    walked = file_transfer.walk(
        tree(tmp_path / "folder", *PATTERN_TREE), exclude=("*.log", ".git", "data")
    )

    assert paths(walked) == [
        "__pycache__/x.cpython-312.pyc",
        "a.JPG",
        "a.txt",
        "docs/.git/config",
        "docs/__pycache__/y.cpython-312.pyc",
        "docs/readme.md",
    ]


def test_what_a_pattern_leaves_out_is_never_opened(tmp_path, monkeypatch):
    root = tree(tmp_path / "folder", "a.txt", "logs/b/debug.log")
    (root / "logs" / "b" / "debug.log").write_bytes(b"x" * (file_objects.LARGEST_FILE_BYTES + 1))
    os.symlink(root / "a.txt", root / "logs" / "link")
    hashed = []
    real = file_transfer._file

    def kept(path, entry, root):
        hashed.append(path)
        return real(path, entry, root)

    monkeypatch.setattr(file_transfer, "_file", kept)

    walked = file_transfer.walk(root, exclude=["logs"])

    assert paths(walked) == ["a.txt"]
    assert hashed == ["a.txt"]


def test_a_pattern_that_matches_no_file_is_refused_by_its_text(tmp_path):
    root = tree(tmp_path / "folder", "a.log", "a.txt")

    with pytest.raises(ValueError) as refused:
        file_transfer.walk(root, exclude=["*.log", "*.tmp"])

    assert str(refused.value) == 'The pattern "*.tmp" of exclude matches no file in the folder.'


@pytest.mark.parametrize("pattern", ["*", "a*", "a.txt"])
def test_exclude_that_takes_every_file_is_refused_before_any_file_is_hashed(
    tmp_path, monkeypatch, pattern
):
    def no_hash(path, relative):
        raise AssertionError(f"{relative} was hashed though exclude took every file.")

    monkeypatch.setattr(file_transfer, "_file", no_hash)
    shown = str(tmp_path / "folder")
    root = tree(tmp_path / "folder", "a.txt", "empty/")

    with pytest.raises(ValueError) as refused:
        file_transfer.walk(root, exclude=[pattern])

    assert str(refused.value) == (
        f"exclude took every file of the folder {shown}, so there is no file to send."
    )


def test_a_folder_that_holds_no_file_says_so_before_any_pattern_is_named(tmp_path):
    root = tree(tmp_path / "folder", "empty/")
    shown = str(tmp_path / "folder")

    with pytest.raises(ValueError) as refused:
        file_transfer.walk(root, exclude=["*.log"])

    assert str(refused.value) == f"The folder {shown} holds no file to send."


def test_the_handle_of_the_root_is_closed_after_a_walk_that_failed(tmp_path, monkeypatch):
    """A walk that fails leaves no handle of the root open: not in a walk alone,
    not in a send, and not when Ctrl+C ends the walk of a send."""
    root = tree(tmp_path / "folder", "a.txt")
    (root / "link").symlink_to(root / "a.txt")
    real = file_transfer.open_root
    kept = []

    def opening(directory):
        found = real(directory)
        kept.append((found, found.handle))
        return found

    monkeypatch.setattr(file_transfer, "open_root", opening)
    link = "link is a symbolic link"

    with pytest.raises(errors.InvalidManifestError, match=link):
        file_transfer.walk(root)
    with pytest.raises(errors.InvalidManifestError, match=link):
        nest.send_files(root)

    def interrupted(directory, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(file_transfer, "walk", interrupted)
    with pytest.raises(KeyboardInterrupt):
        nest.send_files(root)

    assert len(kept) == 3
    for kept_root, handle in kept:
        assert kept_root.closed
        # The handle itself is closed: the system no longer knows it.
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(handle)


def test_the_root_is_opened_once_as_given_with_the_links_on_its_way_followed(tmp_path, monkeypatch):
    """The folder of the root is opened once, by the path given and with
    `O_DIRECTORY` and `O_CLOEXEC`: a link on the way of that path is followed
    at the opening, as `O_NOFOLLOW` is not set. The handle is closed when a
    walk alone ends."""
    root = tree(tmp_path / "folder", "a.txt")
    given = tmp_path / "given"
    given.symlink_to(root, target_is_directory=True)
    flags = []
    real = os.open

    def opening(name, given_flags, *args, **kwargs):
        if os.fspath(name) == os.fspath(given):
            flags.append(given_flags)
        return real(name, given_flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)

    walked = file_transfer.walk(given)

    assert [entry.path for entry in walked.entries] == ["a.txt"]
    assert len(flags) == 1
    following = os.O_DIRECTORY | os.O_CLOEXEC
    assert flags[0] & following == following and not flags[0] & os.O_NOFOLLOW
    assert walked.root.closed


def test_bytes_are_seen_on_a_socket_whose_handle_is_a_high_number():
    """`select.select` takes no handle from 1024 on: the check for bytes
    waiting is asked through `selectors`, which takes a handle of any number.
    A handle is given to the socket only under the soft limit of open files,
    which is 1024 on some systems: the test raises that limit while it runs
    and puts it back, or is skipped where the hard limit is too low."""
    ours, theirs = socket.socketpair()
    try:
        for number in range(1024, 1100):
            try:
                os.fstat(number)
            except OSError:
                break
        else:
            raise AssertionError("no free handle from 1024 on")
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard != resource.RLIM_INFINITY and hard <= number:
            pytest.skip(f"the hard limit of open files is {hard}, too low for this test")
        lifted = soft != resource.RLIM_INFINITY and soft <= number
        if lifted:
            # 1100 is the first handle the test does not use.
            wanted = 1100 if hard == resource.RLIM_INFINITY else min(hard, 1100)
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        try:
            copied = os.dup2(ours.fileno(), number, inheritable=False)
            with socket.socket(fileno=copied) as handle:
                assert not file_transfer._waiting(handle)
                theirs.send(b"x")
                assert file_transfer._waiting(handle)
        finally:
            if lifted:
                resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        assert resource.getrlimit(resource.RLIMIT_NOFILE) == (soft, hard)
    finally:
        ours.close()
        theirs.close()


def test_an_error_of_a_folder_sent_as_a_relative_path_names_it_as_given(tmp_path, monkeypatch):
    """`nest.send_files` walks the resolved folder. The error of a folder that
    holds no file names the folder as it was given, not its resolved path."""
    tree(tmp_path / "real", "empty/")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ValueError) as refused:
        nest.send_files("real")

    assert str(refused.value) == "The folder real holds no file to send."


def test_an_error_of_a_folder_sent_through_a_link_names_the_link_as_given(tmp_path):
    """The folder given is a link to the folder that is walked: the error names
    the link, not the folder it points to."""
    real = tree(tmp_path / "real", "empty/")
    (tmp_path / "given").symlink_to(real, target_is_directory=True)

    with pytest.raises(ValueError) as refused:
        nest.send_files(tmp_path / "given")

    assert str(refused.value) == f"The folder {tmp_path / 'given'} holds no file to send."


def test_a_folder_that_cannot_be_read_ends_a_send_with_its_error(tmp_path):
    """The folder given cannot be read: the send ends with the error of the
    folder, which names the folder as it was given, before anything is sent."""
    root = tree(tmp_path / "folder", "a.txt")
    root.chmod(0o000)
    try:
        with pytest.raises(errors.InvalidManifestError) as refused:
            nest.send_files(root)
    finally:
        root.chmod(0o700)
    assert str(refused.value) == f"The folder {root} could not be read: permission denied."


def test_a_folder_changed_into_a_link_before_it_is_opened_is_followed_at_that_opening(
    tmp_path, monkeypatch
):
    """After the send began and before the folder was opened, the folder is
    changed into a link to a folder outside. What the path leads to at the
    moment of the one opening is the folder the caller named: the link is
    followed there, and the files of the folder it points to are walked, with
    no error."""
    root = tree(tmp_path / "folder", "a.txt")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "other.txt").write_bytes(b"outside")
    real = os.open

    def opening(name, *args, **kwargs):
        if os.fspath(name) == os.fspath(root):
            root.rename(tmp_path / "moved")
            root.symlink_to(outside, target_is_directory=True)
        return real(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)
    opened = file_transfer.open_root(root)
    try:
        walked = file_transfer.walk(opened)
    finally:
        opened.close()

    assert [entry.path for entry in walked.entries] == ["other.txt"]
    assert walked.entries[0].sha256 == hashlib.sha256(b"outside").hexdigest()


def test_a_pattern_that_names_a_link_saves_the_walk_from_that_link(tmp_path):
    root = tree(tmp_path / "folder", "a.txt", "skip/b.txt")
    os.symlink(root / "a.txt", root / "skip" / "link")

    with pytest.raises(errors.InvalidManifestError, match="skip/link is a symbolic link"):
        file_transfer.walk(root)
    assert paths(file_transfer.walk(root, exclude=["*/link"])) == ["a.txt", "skip/b.txt"]


def test_the_count_of_dotted_files_counts_the_files_that_are_sent(tmp_path):
    root = tree(tmp_path / "folder", ".env", ".git/config", "a.txt", "docs/.hidden/y")

    assert file_transfer.walk(root).dotted == 3
    assert file_transfer.walk(root, exclude=[".env"]).dotted == 2
    assert file_transfer.walk(root, exclude=[".git", "docs/.hidden/y"]).dotted == 1


def test_exclude_given_as_one_text_is_refused(tmp_path):
    root = tree(tmp_path / "folder", "a.txt")

    with pytest.raises(TypeError) as refused:
        file_transfer.walk(root, exclude="*.log")

    assert str(refused.value) == (
        "exclude takes its patterns in a list or a tuple, not as text alone."
    )


@pytest.mark.parametrize("patterns", [["*.log", 3], (None,)])
def test_a_pattern_that_is_not_text_is_refused(tmp_path, patterns):
    root = tree(tmp_path / "folder", "a.txt")

    with pytest.raises(TypeError, match="Every pattern of exclude is text."):
        file_transfer.walk(root, exclude=patterns)


@pytest.mark.parametrize(
    ("size", "text"),
    [
        (0, "0 bytes"),
        (1, "1 byte"),
        (912, "912 bytes"),
        (1024, "1 KiB"),
        (18 * 1024, "18 KiB"),
        (1536, "1.5 KiB"),
        (10 * 1024, "10 KiB"),
        (4 * 1024**3, "4 GiB"),
        (int(4.1 * 1024**3), "4.1 GiB"),
        (1024**4, "1 TiB"),
    ],
)
def test_a_number_of_bytes_is_told_as_a_whole_number_with_its_unit(size, text):
    assert file_transfer._size_text(size) == text


TOLD = "00000000-0000-4000-8000-000000000003"
"""The ID of the file set in the lines told by the tests of the line."""


def _told(count: str, dotted: str = "") -> str:
    """The line told once the file set `TOLD` was made, with its sentence on
    the files left out when `dotted` says how many."""
    return (
        f"nest: sending {count} as the file set {TOLD}.{dotted} A send that ends "
        f'before the seal is taken up again with file_set_id="{TOLD}".\n'
    )


def test_the_line_is_written_once_to_stderr_with_its_second_sentence(tmp_path, capfd):
    root = tree(tmp_path / "folder", ".env", "a.txt", "docs/.hidden/y")
    file_transfer.tell(file_transfer.walk(root), TOLD)

    out, err = capfd.readouterr()
    assert out == ""
    assert err == _told(
        "3 files (23 bytes)",
        " 2 of them have a name, or are in a folder, that starts with a dot;"
        " exclude= leaves them out.",
    )


def test_the_line_leaves_out_its_second_sentence_when_no_file_starts_with_a_dot(tmp_path, capfd):
    root = tree(tmp_path / "folder", "a.txt", "docs/readme.md")

    file_transfer.tell(file_transfer.walk(root, exclude=["docs"]), TOLD)
    file_transfer.tell(file_transfer.walk(root), TOLD)

    _, err = capfd.readouterr()
    assert err == _told("1 file (5 bytes)") + _told("2 files (19 bytes)")


def test_the_count_and_the_bytes_of_the_line_are_those_of_the_files_sent(capfd):
    total = int(4.1 * 1024**3)
    each = total // 2401
    entries = (manifest.Entry("file-0", total - each * 2400, "0" * 64),) + tuple(
        manifest.Entry(f"file-{n}", each, "0" * 64) for n in range(1, 2401)
    )
    root = manifest.Root(Path("."), ".")
    root.close()
    walked = file_transfer.Walked(entries, (b"",), 9, root)

    assert walked.size == total
    file_transfer.tell(walked, TOLD)

    _, err = capfd.readouterr()
    assert err == _told(
        "2,401 files (4.1 GiB)",
        " 9 of them have a name, or are in a folder, that starts with a dot;"
        " exclude= leaves them out.",
    )


def hashes_of(walked):
    """The hashes of the pages of a walk, as the Controller accepts them."""
    return [manifest.page_hash(data) for data in walked.pages]


def folder_of_many(tmp_path, count):
    """A folder with `count` files, named by their number."""
    return tree(tmp_path / "folder", *(f"f{number:03}" for number in range(count)))


def test_pages_that_are_those_accepted_raise_nothing(tmp_path):
    walked = file_transfer.walk(folder_of_many(tmp_path, 2 * manifest.PAGE_FILES))

    file_transfer.compare_pages(walked.pages, hashes_of(walked))
    # The pages the Controller did not accept yet are not compared.
    file_transfer.compare_pages(walked.pages, hashes_of(walked)[:1])
    file_transfer.compare_pages(walked.pages, ())


def test_a_page_that_is_not_the_one_accepted_names_its_first_file(tmp_path):
    root = folder_of_many(tmp_path, 3 * manifest.PAGE_FILES)
    accepted = hashes_of(file_transfer.walk(root))
    pages = file_transfer.walk(root).pages
    first = manifest.check_page(pages[2])[0].path
    (root / first).write_bytes(b"other bytes")

    with pytest.raises(errors.FileChangedError) as changed:
        file_transfer.compare_pages(file_transfer.walk(root).pages, accepted)

    assert str(changed.value) == (
        "The folder is not the one of page 2 that the file set accepted: "
        f"{first} is the first file of that page in the folder as it is now. "
        "Send the folder again as a new file set."
    )


def test_a_folder_with_fewer_pages_than_were_accepted_names_no_file(tmp_path):
    root = folder_of_many(tmp_path, 3 * manifest.PAGE_FILES)
    accepted = hashes_of(file_transfer.walk(root))
    kept = manifest.check_page(file_transfer.walk(root).pages[0])
    for entry in manifest.check_manifest(file_transfer.walk(root).pages)[len(kept) :]:
        (root / entry.path).unlink()
    walked = file_transfer.walk(root)

    assert len(walked.pages) < len(accepted)
    with pytest.raises(errors.FileChangedError) as changed:
        file_transfer.compare_pages(walked.pages, accepted)

    assert str(changed.value) == (
        "The folder is not the one of every page the file set accepted: it has 1 page "
        "now and the file set accepted 3. Send the folder again as a new file set."
    )


def test_the_first_page_that_differs_is_the_one_named(tmp_path):
    root = folder_of_many(tmp_path, 3 * manifest.PAGE_FILES)
    accepted = hashes_of(file_transfer.walk(root))
    pages = file_transfer.walk(root).pages
    for number in (2, 1):
        (root / manifest.check_page(pages[number])[0].path).write_bytes(b"other bytes")
    first = manifest.check_page(pages[1])[0].path

    with pytest.raises(errors.FileChangedError) as changed:
        file_transfer.compare_pages(file_transfer.walk(root).pages, accepted)

    assert str(changed.value) == (
        "The folder is not the one of page 1 that the file set accepted: "
        f"{first} is the first file of that page in the folder as it is now. "
        "Send the folder again as a new file set."
    )


def test_a_folder_that_is_left_out_is_not_opened(tmp_path, monkeypatch):
    """A folder whose path matches a pattern of `exclude` is not opened: a
    stand-in of `manifest.open_folder` notes each folder the walk asks for and
    refuses that one as a folder that cannot be read. It is not asked for and
    the walk goes on. The same folder, when nothing is left out, is asked for
    and ends the walk with the error of a folder that cannot be read."""
    root = tmp_path / "folder"
    (root / "kept").mkdir(parents=True)
    (root / "kept" / "a.txt").write_text("a")
    (root / "locked").mkdir()
    (root / "locked" / "b.txt").write_text("b")
    asked = []
    real = manifest.open_folder

    def noting(where, relative):
        asked.append(relative)
        if relative == "locked":
            raise PermissionError(13, "Permission denied")
        return real(where, relative)

    monkeypatch.setattr(manifest, "open_folder", noting)

    walked = file_transfer.walk(root, exclude=("locked",))

    assert [entry.path for entry in walked.entries] == ["kept/a.txt"]
    assert asked == ["", "kept"]
    assert walked.dotted == 0

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)

    assert str(refused.value) == "The folder locked could not be read: permission denied."


@pytest.mark.parametrize("as_what", ["link", "file"], ids=["a link", "a file"])
def test_a_folder_changed_into_a_link_or_a_file_after_it_was_listed_ends_the_walk(
    tmp_path, monkeypatch, as_what
):
    """A folder is changed after the walk listed it, before its files are
    hashed: into a link to a folder outside, or into a file. The file of the
    same name in the folder outside is not hashed. The error names the folder
    in the folder and nothing of the place the link points to."""
    root = tree(tmp_path / "folder", "a.txt", "data/notes.txt")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.txt").write_bytes(b"outside")
    real = manifest.hash_file

    def hashing(where, relative):
        if relative == "data/notes.txt":
            (root / "data" / "notes.txt").unlink()
            (root / "data").rmdir()
            if as_what == "link":
                (root / "data").symlink_to(outside, target_is_directory=True)
            else:
                (root / "data").write_bytes(b"now a file")
        return real(where, relative)

    monkeypatch.setattr(manifest, "hash_file", hashing)

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)

    # A file in the place of the folder is told as what the opening of the
    # folder says: the walk saw its file, and names the folder.
    said = "The folder data is a symbolic link, which is not sent."
    if as_what == "file":
        said = "The path data is not a folder."
    assert str(refused.value) == said


def _swapped(root: Path, outside: Path, monkeypatch, when: str) -> list[str]:
    """Changes the folder `data` under `root` into a link to `outside` when the
    walk opens `data` through a handle of `root`: before the handle is taken
    (`when` is "before") or right after it (`after`). Answers the files the
    walk goes on to hash, by their paths."""
    hashed, swapped = [], []
    real, real_hash = os.open, manifest.hash_file

    def swap() -> None:
        # The real folder is moved, not removed: a handle taken before says
        # what it holds.
        (root / "data").rename(root / "moved")
        (root / "data").symlink_to(outside, target_is_directory=True)

    def opening(name, *args, **kwargs):
        under = name == "data" and kwargs.get("dir_fd") is not None
        if under and when == "before" and not swapped:
            swap()
            swapped.append(True)
        handle = real(name, *args, **kwargs)
        if under and when == "after" and not swapped:
            swap()
            swapped.append(True)
        return handle

    def hashing(where, relative):
        hashed.append(relative)
        return real_hash(where, relative)

    monkeypatch.setattr(os, "open", opening)
    monkeypatch.setattr(manifest, "hash_file", hashing)
    return hashed


def test_a_folder_changed_into_a_link_just_before_it_is_listed_ends_the_walk(tmp_path, monkeypatch):
    """After the root was listed and before the walk took the handle of `data`,
    the folder is changed into a link to a folder outside. The folder is
    opened through a handle of the root, which refuses a link: the walk ends
    naming the folder in the folder, and no file of the place the link points
    to is hashed."""
    root = tree(tmp_path / "folder", "a.txt", "data/notes.txt")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "other.txt").write_bytes(b"outside")
    hashed = _swapped(root, outside, monkeypatch, "before")

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)

    assert str(refused.value) == "The folder data is a symbolic link, which is not sent."
    assert hashed == ["a.txt"]


def test_a_folder_changed_into_a_link_after_its_handle_was_taken_ends_the_walk(
    tmp_path, monkeypatch
):
    """Right after the walk took the handle of `data`, the folder is changed
    into a link to a folder outside. The folder is listed through the handle
    that was taken, which is still the handle of the real folder: its own
    files are the ones the walk goes on to hash. The hashing opens the folder
    again from the root and refuses the link: the walk ends naming the folder
    in the folder, and no file of the place the link points to is hashed."""
    root = tree(tmp_path / "folder", "a.txt", "data/notes.txt")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "other.txt").write_bytes(b"outside")
    hashed = _swapped(root, outside, monkeypatch, "after")

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)

    assert str(refused.value) == "The folder data is a symbolic link, which is not sent."
    assert hashed == ["a.txt", "data/notes.txt"]


@pytest.fixture
def as_windows(monkeypatch) -> tuple[list[bool], list[str]]:
    """Stands in `os.open` and `os.scandir` as they are on Windows, where a
    folder cannot be opened and `os.scandir` takes no handle: `os.open` of a
    folder fails, and `os.scandir` of a number fails. Answers what the files
    were opened through (`dir_fd` given or not) and the names of the folders
    that were listed."""
    # No handle is used at all there, as with a folder on Windows.
    monkeypatch.setattr(manifest, "BY_HANDLE", False)
    opened: list[bool] = []
    listed: list[str] = []
    real_open, real_scandir = os.open, os.scandir

    def opening(name, *args, **kwargs):
        try:
            is_folder = stat.S_ISDIR(os.stat(name).st_mode)
        except FileNotFoundError:
            is_folder = False
        if is_folder:
            raise PermissionError(errno.EACCES, "Opening a folder is not allowed")
        opened.append(kwargs.get("dir_fd") is not None)
        return real_open(name, *args, **kwargs)

    def listing(target):
        if isinstance(target, int):
            raise TypeError("scandir: illegal argument type")
        listed.append(os.fsdecode(os.fspath(target)))
        return real_scandir(target)

    monkeypatch.setattr(os, "open", opening)
    monkeypatch.setattr(os, "scandir", listing)
    return opened, listed


def test_the_walk_lists_each_folder_by_its_path_where_no_handle_can_be_used(tmp_path, as_windows):
    """As on Windows: a folder cannot be opened, and `os.scandir` takes no
    handle. Each folder is listed by its path, no folder is opened and no handle
    is given, and the walk ends with the same files."""
    opened, listed = as_windows
    root = tree(tmp_path / "folder", "a.txt", "data/notes.txt", "data/more/c.txt")

    assert paths(file_transfer.walk(root)) == ["a.txt", "data/more/c.txt", "data/notes.txt"]
    assert opened and not any(opened)
    assert listed == [str(root), f"{root}/data", f"{root}/data/more"]


def test_an_empty_folder_and_a_folder_with_a_link_end_the_walk_by_path(
    tmp_path, monkeypatch, as_windows
):
    """By path, as on Windows: a folder with no file still ends the walk with its
    error, and a folder that holds a link, or a link in the place of a folder,
    ends it naming that path. The same for a folder changed into a link after
    the folder above it was listed."""
    empty = tree(tmp_path / "empty", "data/")
    with pytest.raises(ValueError) as refused:
        file_transfer.walk(empty)
    assert str(refused.value) == f"The folder {empty} holds no file to send."

    root = tree(tmp_path / "folder", "a.txt")
    (root / "target").write_bytes(b"target")
    (root / "link").symlink_to(root / "target")
    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)
    assert str(refused.value) == "The path link is a symbolic link, which is not sent."

    (root / "link").unlink()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "data").symlink_to(outside, target_is_directory=True)
    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)
    assert str(refused.value) == "The path data is a symbolic link, which is not sent."

    # The folder is a real folder when the root is listed, and is changed into
    # a link before it is opened: the walk ends naming the folder.
    (root / "data").unlink()
    (root / "data").mkdir()
    (root / "data" / "notes.txt").write_bytes(b"notes")
    real, swapped = manifest.hash_file, []

    def hashing(where, relative):
        if not swapped:
            (root / "data").rename(root / "moved")
            (root / "data").symlink_to(outside, target_is_directory=True)
            swapped.append(True)
        return real(where, relative)

    monkeypatch.setattr(manifest, "hash_file", hashing)
    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)
    assert str(refused.value) == "The folder data is a symbolic link, which is not sent."
    assert swapped == [True]


def test_a_link_whose_name_holds_a_line_break_is_named_in_an_escaped_form(tmp_path):
    """The name of a link that holds a line break comes into the error as an
    escape: the error stays one line and names the path."""
    root = tmp_path / "folder"
    root.mkdir()
    os.symlink("target", root / "a\nb")

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(root)

    assert str(refused.value) == ("The path a\\x0ab is a symbolic link, which is not sent.")


def test_a_loop_of_links_given_as_the_folder_is_no_folder(tmp_path):
    """The path given leads through links to itself: nothing is opened and the
    folder is no folder, as one that is missing or that is a file."""
    root = tmp_path / "folder"
    root.mkdir()
    loop = tmp_path / "loop"
    loop.symlink_to(tmp_path / "step")
    (tmp_path / "step").symlink_to(loop)

    with pytest.raises(ValueError) as refused:
        file_transfer.walk(loop)

    assert str(refused.value) == f"The folder {loop} is not a folder."


@pytest.mark.parametrize("empty", ["", b""], ids=["text", "bytes"])
def test_a_folder_given_as_an_empty_text_is_no_folder_before_anything_is_opened(
    tmp_path, monkeypatch, empty
):
    """An empty text names no folder: the send ends with `ValueError` before
    anything is opened. It does not walk the folder the caller is in."""
    monkeypatch.chdir(tmp_path)
    tree(tmp_path, "a.txt")
    opened = []
    real = os.open

    def opening(name, *args, **kwargs):
        opened.append(name)
        return real(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)

    with pytest.raises(ValueError) as refused:
        nest.send_files(empty)

    assert str(refused.value) == "The folder to send is named by an empty text."
    assert opened == []


def test_a_root_that_is_closed_raises_and_nothing_is_opened_by_its_path(tmp_path, monkeypatch):
    """The root of a send is used through its handle only. One that is closed
    has none: a walk and a hashing under it end with an error, and nothing
    under the folder is opened by its path instead."""
    root = tree(tmp_path / "folder", "a.txt")
    opened = []
    real = os.open

    def opening(name, *args, **kwargs):
        opened.append(os.fspath(name))
        return real(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)
    kept = file_transfer.open_root(root)
    assert opened == [os.fspath(root)]
    kept.close()

    with pytest.raises(errors.InvalidManifestError) as refused:
        file_transfer.walk(kept)

    assert (
        str(refused.value)
        == f"The folder {root} could not be read: the handle of the root is closed."
    )
    with pytest.raises(manifest.ManifestRefused, match="handle of the root is closed"):
        manifest.hash_file(kept, "a.txt")
    assert opened == [os.fspath(root)]


NAMED = {"\n": "\\x0a", "\x07": "\\x07", "\x1b": "\\x1b", "\x7f": "\\x7f"}


def escaped(path) -> str:
    """The path as an error names it: each control character of it as an escape."""
    told = str(path)
    for raw, code in NAMED.items():
        told = told.replace(raw, code)
    return told


@pytest.mark.parametrize(
    "name", ["a\nb", "a\x07b\x1bc\x7f"], ids=["line break", "bell, escape, del"]
)
def test_the_name_of_the_folder_is_escaped_in_the_errors_that_name_it_as_given(tmp_path, name):
    """The name of the folder holds a control character. Each error of the walk
    and of the send that names the folder as it was given writes it in an
    escaped form: the error stays one line and changes no terminal."""
    root = tree(tmp_path / name, "a.txt")
    empty = tree(tmp_path / (name + "-empty"), "empty/")
    missing = tmp_path / (name + "-missing")

    for folder, said in [
        (empty, "holds no file to send."),
        (missing, "is not a folder."),
        (root / "a.txt", "is not a folder."),
    ]:
        with pytest.raises(ValueError) as refused:
            file_transfer.walk(folder)
        assert str(refused.value) == f"The folder {escaped(folder)} {said}"

    with pytest.raises(ValueError) as refused:
        file_transfer.walk(root, exclude=["*"])
    assert str(refused.value) == (
        f"exclude took every file of the folder {escaped(root)}, so there is no file to send."
    )


@pytest.mark.parametrize(
    "name", ["a\nb", "a\x07b\x1bc\x7f"], ids=["line break", "bell, escape, del"]
)
def test_the_name_of_the_folder_is_escaped_in_the_errors_that_name_it_by_path(
    tmp_path, as_windows, name
):
    """As on Windows, where no handle can be used: the folder is resolved by
    its path, and the errors that name it as it was given write its name in
    the same escaped form as where a handle is used."""
    root = tree(tmp_path / name, "a.txt")
    empty = tree(tmp_path / (name + "-empty"), "empty/")
    missing = tmp_path / (name + "-missing")

    for folder, said in [
        (empty, "holds no file to send."),
        (missing, "is not a folder."),
        (root / "a.txt", "is not a folder."),
    ]:
        with pytest.raises(ValueError) as refused:
            file_transfer.walk(folder)
        assert str(refused.value) == f"The folder {escaped(folder)} {said}"

    closed = tree(tmp_path / (name + "-closed"), "a.txt")
    closed.chmod(0o000)
    try:
        with pytest.raises(errors.InvalidManifestError) as refused:
            nest.send_files(closed)
    finally:
        closed.chmod(0o700)
    assert str(refused.value) == (
        f"The folder {escaped(closed)} could not be read: permission denied."
    )


class AsPath:
    """A path object whose `__fspath__` answers what it was made with."""

    def __init__(self, path: bytes) -> None:
        self.path = path

    def __fspath__(self) -> bytes:
        return self.path


def test_a_folder_given_as_bytes_is_opened_by_that_path(tmp_path):
    """The folder is given as bytes, or by a path object that answers bytes:
    the system functions take both, and so does the SDK. The folder is walked
    as when it is given as text, and an error names it as text."""
    root = tree(tmp_path / "folder", "a.txt")
    raw = os.fsencode(root)
    for given, missing in [(raw, raw + b"/missing"), (AsPath(raw), AsPath(raw + b"/missing"))]:
        walked = file_transfer.walk(given)

        assert [entry.path for entry in walked.entries] == ["a.txt"]
        assert (walked.root.path, walked.root.given) == (root, str(root))
        assert walked.root.closed
        with pytest.raises(ValueError) as refused:
            file_transfer.walk(missing)
        assert str(refused.value) == f"The folder {root / 'missing'} is not a folder."


def test_a_folder_given_as_bytes_is_reached_by_its_path_where_no_handle_can_be_used(
    tmp_path, as_windows
):
    """As on Windows: no folder is opened, and the files are reached by their
    paths under the folder resolved once. A folder given as bytes, or by a path
    object that answers bytes, is walked as when it is given as text, and an
    error names it as text."""
    opened, _ = as_windows
    root = tree(tmp_path / "folder", "a.txt")
    raw = os.fsencode(root)
    for given, missing in [(raw, raw + b"/missing"), (AsPath(raw), AsPath(raw + b"/missing"))]:
        walked = file_transfer.walk(given)

        assert [entry.path for entry in walked.entries] == ["a.txt"]
        assert (walked.root.path, walked.root.given) == (root, str(root))
        assert opened and not any(opened)
        with pytest.raises(ValueError) as refused:
            file_transfer.walk(missing)
        assert str(refused.value) == f"The folder {root / 'missing'} is not a folder."


def test_a_folder_whose_name_is_a_byte_that_is_not_utf_8_is_walked_when_given_as_bytes(tmp_path):
    """The name of the folder holds a byte that is no UTF-8, so the folder has
    no name as text that the system tells apart from another. Given as bytes,
    it is opened by that name; an error names it with that byte escaped."""
    root = tmp_path / "folder"
    root.mkdir()
    named = os.fsencode(root) + b"/bad\xff name"
    os.mkdir(named)
    with open(named + b"/a.txt", "wb") as source:
        source.write(b"a.txt")

    walked = file_transfer.walk(named)

    assert [entry.path for entry in walked.entries] == ["a.txt"]
    with pytest.raises(ValueError) as refused:
        file_transfer.walk(named + b"/missing")
    assert str(refused.value) == f"The folder {root}/bad\\udcff name/missing is not a folder."


def test_a_folder_given_as_something_that_is_no_path_is_a_type_error_before_anything_is_opened(
    tmp_path, monkeypatch
):
    """What is no text, no bytes and no path object names no folder: the send
    ends with `TypeError` before anything is opened. It does not say that a
    number or `None` is no folder."""
    opened = []
    real = os.open

    def opening(name, *args, **kwargs):
        opened.append(name)
        return real(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)

    for given in (123, None, ["folder"], object()):
        with pytest.raises(TypeError) as refused:
            nest.send_files(given)
        assert str(refused.value).startswith("The folder is given as text or as a path, not as")
    assert opened == []
