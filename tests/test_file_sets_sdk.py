"""The errors of the SDK on file sets, made as the SDK makes them from what the
Controller answers. That each row on the wire gives its own error is read by
another file."""

import pytest

from nest.errors import (
    FileSetBusyError,
    FileSetError,
    FileSetFilesError,
    FileSetHashError,
    FileSetLimitError,
    FileSetNotFoundError,
    FileSetStateError,
    FileSetUnavailableError,
)
from nest.file_set_rpc import STORE_OFF_MESSAGE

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


MISSING = "3 files of the manifest are not in the file store: at places 1, 2 and 4."
LATER = "unavailable, try again"


def test_a_file_fault_holds_how_many_files_which_places_and_whether_to_start_again():
    error = FileSetFilesError(
        MISSING, "missing", "FAILED_PRECONDITION", count=3, places=[1, 2, 4], start_again=True
    )
    assert isinstance(error, FileSetError)
    assert (error.reason, error.status) == ("missing", "FAILED_PRECONDITION")
    assert (error.count, error.places, error.start_again) == (3, (1, 2, 4), True)
    assert str(error) == MISSING


def test_a_file_fault_holds_nothing_of_a_trailer_the_controller_did_not_send():
    error = FileSetFilesError("Page 2 in the file store is not the page that was accepted.", "page")
    assert (error.count, error.places, error.start_again) == (0, (), False)


def test_the_places_of_a_file_fault_are_a_tuple_whatever_was_given():
    error = FileSetFilesError(MISSING, "missing", "FAILED_PRECONDITION", count=2, places=(3, 7))
    error_again = FileSetFilesError(
        MISSING, "missing", "FAILED_PRECONDITION", count=2, places=iter((3, 7))
    )
    assert error.places == error_again.places == (3, 7)


@pytest.mark.parametrize(
    ("cls", "reason", "message"),
    [
        (FileSetBusyError, "busy", LATER),
        (FileSetUnavailableError, "file_store", LATER),
        (FileSetUnavailableError, "file_store_off", STORE_OFF_MESSAGE),
    ],
)
def test_a_controller_that_cannot_answer_now_raises_its_own_error(cls, reason, message):
    error = cls(message, reason, "UNAVAILABLE")
    assert type(error) is cls
    assert isinstance(error, FileSetError)
    assert (error.reason, error.status) == (reason, "UNAVAILABLE")
    assert str(error) == message


def test_a_controller_with_the_file_store_off_and_one_whose_store_does_not_answer_differ():
    off = FileSetUnavailableError(STORE_OFF_MESSAGE, "file_store_off", "UNAVAILABLE")
    kept = FileSetUnavailableError(LATER, "file_store", "UNAVAILABLE")
    assert (off.reason, kept.reason) == ("file_store_off", "file_store")
    assert str(off) == STORE_OFF_MESSAGE
    assert str(kept) == LATER
