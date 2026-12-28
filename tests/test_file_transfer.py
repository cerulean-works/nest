"""The sending of a folder on the machine of the user (#527, PR 4b-2b): the errors
of a folder, the walk of the folder, `exclude`, and the line told before the
first call. No store and no server of gRPC is needed: what goes through a link
is in `tests/test_file_transfer_store.py`."""

import hashlib
import os
from pathlib import Path

import pytest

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


def test_a_folder_given_as_a_link_is_followed_once_and_its_files_keep_their_paths(tmp_path):
    real = tree(tmp_path / "real", "a.txt", "inner/b.txt")
    given = tmp_path / "given"
    given.symlink_to(real, target_is_directory=True)

    walked = file_transfer.walk(given)

    assert [entry.path for entry in walked.entries] == ["a.txt", "inner/b.txt"]
    assert not any(str(real) in entry.path for entry in walked.entries)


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
    real = os.scandir

    def refusing(folder):
        if Path(folder) == root / "inner":
            raise PermissionError(13, "Permission denied")
        return real(folder)

    monkeypatch.setattr(os, "scandir", refusing)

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
