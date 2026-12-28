"""The errors of the SDK on file sets, made as the SDK makes them from what the
Controller answers. That each row on the wire gives its own error is read by
another file."""

import os
from unittest import mock
from uuid import UUID

import grpc
import pytest
from file_set_servicer import FileSetServicer
from test_file_set_rpc import LIMITS, PRINCIPAL, SET, view
from test_project_limits_rpc import _serve

from nest import client
from nest.errors import (
    FileSetBusyError,
    FileSetError,
    FileSetFilesError,
    FileSetHashError,
    FileSetLimitError,
    FileSetNotFoundError,
    FileSetStateError,
    FileSetUnavailableError,
    UnsupportedFeatureError,
)
from nest.file_set_calls import _Act
from nest.file_set_rpc import STORE_OFF_MESSAGE
from nest.proto import execution_pb2

NOT_FOUND = "No file set with that ID"
WIRE_NAMES = tuple(code.name for code in grpc.StatusCode)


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


SIZE = "2 files in the file store have another size than their record: at places 0 and 3."
PAGE = "Page 2 in the file store is not the page that was accepted."
PLACE = "1 object of the file set that is not at a place."
UNKNOWN = "1 object at a place the manifest does not list: at place 5."
NO_FILE_SETS = "This Nest Controller has no file sets. Ask the operator to update it."
ROWS = [
    (FileSetNotFoundError, "not_found", "NOT_FOUND", NOT_FOUND),
    (FileSetStateError, "state", "FAILED_PRECONDITION", STATE),
    (FileSetLimitError, "limit", "FAILED_PRECONDITION", LIMIT.format("limit")),
    (FileSetLimitError, "sets", "FAILED_PRECONDITION", LIMIT.format("sets")),
    (FileSetHashError, "manifest_hash", "FAILED_PRECONDITION", HASH),
    (FileSetFilesError, "missing", "FAILED_PRECONDITION", MISSING),
    (FileSetFilesError, "size", "FAILED_PRECONDITION", SIZE),
    (FileSetFilesError, "page", "FAILED_PRECONDITION", PAGE),
    (FileSetFilesError, "place", "FAILED_PRECONDITION", PLACE),
    (FileSetFilesError, "unknown", "FAILED_PRECONDITION", UNKNOWN),
    (FileSetBusyError, "busy", "UNAVAILABLE", LATER),
    (FileSetUnavailableError, "file_store", "UNAVAILABLE", LATER),
    (FileSetUnavailableError, "file_store_off", "UNAVAILABLE", STORE_OFF_MESSAGE),
]


@pytest.mark.parametrize(("cls", "reason", "status", "message"), ROWS)
def test_the_text_of_every_error_shows_no_status_no_key_and_no_bucket(cls, reason, status, message):
    text = str(cls(message, reason, status))
    assert text == message
    lowered = text.lower()
    for word in ("grpc", "http", "nest-", "s3", "bucket", "arn:", "://"):
        assert word not in lowered, word
    # The name of a status as the wire writes it. The Controller's own text
    # "unavailable, try again" has that word in small letters by design.
    for name in WIRE_NAMES:
        assert name not in text, name


def test_a_controller_without_the_file_sets_is_named_by_the_error_of_a_missing_feature():
    error = UnsupportedFeatureError(NO_FILE_SETS, ("file_sets",))
    assert error.features == ("file_sets",)
    assert str(error) == NO_FILE_SETS


@pytest.fixture
def controller():
    """A stand-in Controller with the file store on, served as in `test_file_set_servicer.py`."""
    yield from _serve(FileSetServicer())


def test_an_act_opens_one_channel_and_reads_the_session_again_before_each_call(
    controller, monkeypatch
):
    controller.service.answers["get"] = view()
    opened = mock.Mock(side_effect=client._channel)
    read = mock.Mock(side_effect=client.poll_metadata)
    monkeypatch.setattr(client, "_channel", opened)
    monkeypatch.setattr(client, "poll_metadata", read)

    with _Act() as act:
        first = act.send("GetFileSet", execution_pb2.GetFileSetRequest(file_set_id=str(SET)))
        second = act.send("GetFileSet", execution_pb2.GetFileSetRequest(file_set_id=str(SET)))

    assert (first.file_set_id, second.label) == (str(SET), view().label)
    assert (opened.call_count, read.call_count) == (1, 2)
    assert [asked[0] for asked in controller.service.calls] == ["get", "get"]


def test_the_channel_is_closed_when_the_act_ends(controller, monkeypatch):
    channel = mock.Mock()

    monkeypatch.setattr(client, "_channel", lambda config: channel)

    with _Act():
        pass

    channel.close.assert_called_once_with()


def test_each_call_names_the_project_of_the_act_in_its_metadata(controller):
    controller.service.answers["create"] = view()
    made = execution_pb2.CreateFileSetRequest(kind="inputs")

    with _Act() as act:
        answer = act.send("CreateFileSet", made)

    assert answer.state == "uploading"
    assert controller.service.calls == [
        (
            "create",
            (PRINCIPAL, UUID(os.environ["NEST_PROJECT_ID"]), "inputs"),
            {"limits": LIMITS, "label": ""},
        )
    ]
