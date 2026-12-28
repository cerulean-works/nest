"""The errors of the SDK on file sets, made as the SDK makes them from what the
Controller answers. That each row on the wire gives its own error is read by
another file."""

import pytest

from nest.errors import (
    FileSetError,
    FileSetHashError,
    FileSetLimitError,
    FileSetNotFoundError,
    FileSetStateError,
)

NOT_FOUND = "No file set with that ID"


def test_a_file_set_that_is_not_there_raises_the_error_under_the_base():
    error = FileSetNotFoundError(NOT_FOUND, "not_found", "NOT_FOUND")
    assert isinstance(error, FileSetError)
    assert isinstance(error, RuntimeError)
    assert error.reason == "not_found"
    assert error.status == "NOT_FOUND"


def test_the_text_is_the_message_of_the_controller_and_nothing_more():
    error = FileSetNotFoundError(NOT_FOUND, "not_found", "NOT_FOUND")
    assert str(error) == NOT_FOUND
    assert error.args == (NOT_FOUND,)


def test_the_error_holds_none_where_no_kind_and_no_status_are_given():
    error = FileSetNotFoundError(NOT_FOUND)
    assert error.reason is None
    assert error.status is None


STATE = "A file set that is uploading gives no file list and no download link"
LIMIT = "The limit of the Project is reached: {}"
HASH = (
    "The hash the sender expects is not the hash of the 2 pages the Controller accepted; "
    "the file set is not sealed and stays open"
)


@pytest.mark.parametrize(
    ("cls", "reason", "message"),
    [
        (FileSetStateError, "state", STATE),
        (FileSetLimitError, "limit", LIMIT.format("limit")),
        (FileSetLimitError, "sets", LIMIT.format("sets")),
        (FileSetHashError, "manifest_hash", HASH),
    ],
)
def test_a_refusal_by_the_state_a_limit_or_the_hash_comes_as_its_own_error(cls, reason, message):
    error = cls(message, reason, "FAILED_PRECONDITION")
    assert type(error) is cls
    assert isinstance(error, FileSetError)
    assert (error.reason, error.status) == (reason, "FAILED_PRECONDITION")
    assert str(error) == message
