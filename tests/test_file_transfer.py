"""The sending of a folder on the machine of the user (#527, PR 4b-2b): the errors
of a folder, the walk of the folder, `exclude`, and the line told before the
first call. No store and no server of gRPC is needed: what goes through a link
is in `tests/test_file_transfer_store.py`."""

from nest import errors


def test_the_error_of_a_folder_that_is_no_manifest_is_a_value_error():
    assert errors.InvalidManifestError.__bases__ == (ValueError,)


def test_the_error_of_a_file_that_changed_is_a_value_error():
    assert errors.FileChangedError.__bases__ == (ValueError,)


def test_the_error_of_a_file_that_could_not_be_sent_is_an_os_error():
    error = errors.FileTransferError("said", "a/file", 7, 503)

    assert errors.FileTransferError.__bases__ == (OSError,)
    assert (str(error), error.path, error.place, error.status) == ("said", "a/file", 7, 503)
    assert errors.FileTransferError("said", "a/file", 7).status is None
