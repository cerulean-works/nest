"""The sending of a folder on the machine of the user (#527, PR 4b-2b): the errors
of a folder, the walk of the folder, `exclude`, and the line told before the
first call. No store and no server of gRPC is needed: what goes through a link
is in `tests/test_file_transfer_store.py`."""

from nest import errors


def test_the_error_of_a_folder_that_is_no_manifest_is_a_value_error():
    assert errors.InvalidManifestError.__bases__ == (ValueError,)


def test_the_error_of_a_file_that_changed_is_a_value_error():
    assert errors.FileChangedError.__bases__ == (ValueError,)
