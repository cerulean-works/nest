"""The errors of the SDK on file sets, made as the SDK makes them from what the
Controller answers. That each row on the wire gives its own error is read by
another file."""

from nest.errors import FileSetError, FileSetNotFoundError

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
