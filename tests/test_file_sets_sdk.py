"""The errors of the SDK on file sets and the frame of its calls, as the SDK meets
them on a stand-in Controller."""

import ast
import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import traceback
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest import mock
from uuid import UUID

import grpc
import pytest
from file_set_servicer import FileSetServicer
from test_file_set_rpc import LIMITS, PRINCIPAL, SET, URL, links, page, record, sets, view
from test_project_limits_rpc import _serve

import nest
from nest import client, db, file_objects, file_set_calls, file_set_rpc
from nest import config as nest_config
from nest.authz.file_sets import MissingFile
from nest.authz.policy import Decision
from nest.authz.service import AccessDeniedError
from nest.db import DatabaseError
from nest.errors import (
    AUTHORIZATION_METADATA,
    ERROR_KIND_METADATA,
    INFRASTRUCTURE_ERRORS,
    PROJECT_METADATA,
    AuthenticationRequiredError,
    ControllerRefusalError,
    DatabaseUnavailableError,
    FileSetBusyError,
    FileSetError,
    FileSetFilesError,
    FileSetHashError,
    FileSetLimitError,
    FileSetNotFoundError,
    FileSetStateError,
    FileSetUnavailableError,
    FileSetUnknownError,
    RemoteAccessDeniedError,
    RpcTimeoutError,
    UnsupportedFeatureError,
)
from nest.file_objects import Link
from nest.file_set_calls import (
    LABEL_CHARACTERS,
    PACE_BURST,
    PACE_CALLS_A_SECOND,
    _Act,
    _failed,
)
from nest.file_set_rpc import (
    COUNT_METADATA,
    DATABASE_MESSAGE,
    LIST_AFTER_MESSAGE,
    PLACES_METADATA,
    START_AGAIN_METADATA,
    STORE_OFF_MESSAGE,
)
from nest.manifest import PAGE_BYTES
from nest.proto import execution_pb2, execution_pb2_grpc

NOT_FOUND = "No file set with that ID"
PROJECT_ID = UUID("00000000-0000-4000-8000-000000000002")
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


CONTROLLER_MODULES = (
    "nest.db",
    "nest.authz",
    "nest.admission",
    "nest.audit",
    "nest.archive",
    "nest.backends",
    "psycopg",
)
"""The modules of the Controller and the driver of its database, with the modules
below each. `import nest` loads none of them: they need not be where the SDK runs."""


def loaded_of_the_controller(what):
    """The modules of `CONTROLLER_MODULES`, each with its modules below, that a fresh
    process loads for `import <what>`."""
    asked = (
        "import json, sys, " + what + "; "
        "print(json.dumps(sorted(m for m in sys.modules if any(m == n or "
        "m.startswith(n + '.') for n in " + json.dumps(CONTROLLER_MODULES) + "))))"
    )
    loaded = subprocess.run(
        [sys.executable, "-c", asked], check=False, capture_output=True, text=True, timeout=120
    )

    assert (loaded.returncode, loaded.stderr) == (0, "")
    return json.loads(loaded.stdout)


def test_a_fresh_import_of_nest_loads_no_module_of_the_controller():
    """`import nest` is how a script that uses the SDK starts: it loads neither the
    modules of the Controller nor the driver of its database. Those need not be where
    the SDK runs, and they are loaded by the code that needs them."""
    assert loaded_of_the_controller("nest, nest.file_set_calls") == []


def test_a_fresh_import_of_the_manifest_loads_no_module_of_the_controller():
    """The SDK reads a manifest on the client, so `nest.manifest` loads no module of the
    Controller either: the one it needed for a key is read inside the function that
    makes a key."""
    assert loaded_of_the_controller("nest.manifest") == []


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


CALLS = (
    "CreateFileSet",
    "GetFileSet",
    "PutFileSetPage",
    "GetFileSetUploadLinks",
    "GetFileSetMissingFiles",
    "SealFileSet",
    "ListFileSets",
    "GetFileSetPages",
    "GetFileSetFiles",
    "GetFileSetDownloadLinks",
    "SetFileSetKept",
    "GetProjectFileDays",
    "DeleteFileSet",
)


class Refusing(FileSetServicer):
    """A stand-in Controller that ends the calls of a test as the test says. `endings`
    gives, by the name of a call of the protocol, how its first calls end, in order: a
    status, a message and the trailers. A call with no ending left goes on to the
    stand-in. `requests` holds every request that came, by the name of its call."""

    def __init__(self) -> None:
        super().__init__()
        self.endings: dict[str, list[tuple]] = {}
        self.requests: list[tuple[str, object]] = []

    def __getattribute__(self, name):
        if name not in CALLS:
            return super().__getattribute__(name)

        def served(request, context):
            endings = object.__getattribute__(self, "endings").get(name, [])
            object.__getattribute__(self, "requests").append((name, request))
            done = sum(asked == name for asked, _ in object.__getattribute__(self, "requests"))
            if done <= len(endings):
                status, message, trailers = endings[done - 1]
                if trailers:
                    context.set_trailing_metadata(trailers)
                context.abort(status, message)
            return getattr(FileSetServicer, name)(self, request, context)

        return served


@pytest.fixture
def refusing():
    """A stand-in Controller that ends calls as a test says; it answers the rest."""
    yield from _serve(Refusing())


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


def refused(act, name, request):
    """The error the SDK raises for a call the Controller ended."""
    with pytest.raises(Exception) as raised:
        act.send(name, request)
    assert act.config.address not in str(raised.value)
    return raised.value


STATE_PAGE = "A file set that is uploading takes no page"
LIMIT_SAID = "The limit of the Project is reached: {}"
BUSY_SAID = "Another file set is being checked; try again later."
ON_THE_WIRE = [
    (db.FileSetNotFoundError(NOT_FOUND), FileSetNotFoundError, "NOT_FOUND", "not_found", NOT_FOUND),
    (
        db.FileSetStateError(STATE_PAGE),
        FileSetStateError,
        "FAILED_PRECONDITION",
        "state",
        STATE_PAGE,
    ),
    (
        db.FileSetLimitError("limit"),
        FileSetLimitError,
        "FAILED_PRECONDITION",
        "limit",
        LIMIT_SAID.format("limit"),
    ),
    (
        db.FileSetLimitError("sets"),
        FileSetLimitError,
        "FAILED_PRECONDITION",
        "sets",
        LIMIT_SAID.format("sets"),
    ),
    (
        db.FileSetHashError(HASH),
        FileSetHashError,
        "FAILED_PRECONDITION",
        "manifest_hash",
        HASH,
    ),
    (file_objects.FileSetBusyError(), FileSetBusyError, "UNAVAILABLE", "busy", BUSY_SAID),
    (
        file_objects.FileSetStoreUnavailableError("no answer"),
        FileSetUnavailableError,
        "UNAVAILABLE",
        "file_store",
        LATER,
    ),
    (
        DatabaseError("The database does not answer"),
        DatabaseUnavailableError,
        "UNAVAILABLE",
        "database_unavailable",
        DATABASE_MESSAGE,
    ),
]


@pytest.mark.parametrize(("sent", "cls", "status", "kind", "message"), ON_THE_WIRE)
def test_a_call_the_controller_ends_raises_the_error_of_its_row(
    controller, sent, cls, status, kind, message
):
    controller.service.raises["get"] = sent

    with _Act() as act:
        error = refused(act, "GetFileSet", execution_pb2.GetFileSetRequest(file_set_id=str(SET)))

    assert type(error) is cls
    if cls is not DatabaseUnavailableError:
        assert (error.reason, error.status) == (kind, status)
    assert str(error) == message
    # The call that ended is not chained to the error the SDK raises.
    assert (error.__context__, error.__cause__) == (None, None)
    for word in ("grpc", "http", "nest-", "s3", "bucket", "arn:", "://"):
        assert word not in str(error).lower(), word
    for name in WIRE_NAMES:
        assert name not in str(error), name


@pytest.fixture
def older():
    """A Controller that predates the calls on file sets."""
    yield from _serve(execution_pb2_grpc.ExecutionServiceServicer())


@pytest.fixture
def store_off():
    """A Controller that has the file store off."""
    yield from _serve(FileSetServicer(objects=None))


def sealed():
    return execution_pb2.SealFileSetRequest(file_set_id=str(SET), manifest_sha256="a" * 64)


@pytest.mark.parametrize(
    "fault",
    [
        file_objects.FileSetFilesError("missing", (9, 0, 4), count=3),
        file_objects.FileSetFilesError("size", (2,), count=1, start_again=True),
        file_objects.FileSetFilesError("page", (2,)),
        file_objects.FileSetFilesError("place", count=1),
        file_objects.FileSetFilesError("unknown", (5,), start_again=True),
    ],
    ids=["missing", "size", "page", "place", "unknown"],
)
def test_a_file_fault_comes_to_the_sdk_with_its_three_trailers(controller, fault):
    controller.service.raises["seal"] = fault

    with _Act() as act:
        error = refused(act, "SealFileSet", sealed())

    assert type(error) is FileSetFilesError
    assert (error.reason, error.status) == (fault.reason, "FAILED_PRECONDITION")
    assert (error.count, error.places, error.start_again) == (
        fault.count,
        fault.places,
        fault.start_again,
    )
    assert str(error) == str(fault)


MANIFEST_TEXT = "The manifest of the file set breaks a rule over its pages: it has no page."
START_AGAIN_TEXT = "Sending again does not help: delete the file set and start a new one."


def test_a_manifest_that_breaks_a_rule_over_its_pages_comes_to_the_sdk(controller):
    """The Controller answers a seal with `FAILED_PRECONDITION`, the kind `manifest`
    and `nest-file-set-start-again: true`. The SDK raises `FileSetFilesError` with
    the reason `manifest`, which says to start again and names no file and no
    place. The text of the fault is that of the check of the file store, which
    names the rule broken over the pages."""
    fault = file_objects.FileSetFilesError("manifest", start_again=True, rule="no_page")
    assert str(fault) == MANIFEST_TEXT + " " + START_AGAIN_TEXT
    controller.service.raises["seal"] = fault

    with _Act() as act:
        error = refused(act, "SealFileSet", sealed())

    assert type(error) is FileSetFilesError
    assert (error.reason, error.status) == ("manifest", "FAILED_PRECONDITION")
    assert (error.start_again, error.count, error.places) == (True, 0, ())
    assert str(error) == str(fault)


class Ended(grpc.RpcError):
    """A call that ended, as the SDK gets it from gRPC: a status, a message, trailers."""

    def __init__(self, status, details="", trailers=()):
        self._status, self._details, self._trailers = status, details, trailers

    def code(self):
        return self._status

    def details(self):
        return self._details

    def trailing_metadata(self):
        return self._trailers


KIND = (ERROR_KIND_METADATA, "missing")
COUNT_TRAILER = ("nest-file-set-count", "3")
PLACES_TRAILER = ("nest-file-set-places", "1,2,4")


def the_fault(*trailers):
    """The error of the SDK for a file fault whose wire answer holds `trailers`."""
    with _Act() as act:
        return _failed(
            Ended(
                grpc.StatusCode.FAILED_PRECONDITION,
                MISSING,
                (KIND, *trailers),
            ),
            act,
            900.0,
        )


def test_the_names_of_the_three_trailers_are_those_of_the_controller():
    assert (file_set_calls._COUNT, file_set_calls._PLACES, file_set_calls._START_AGAIN) == (
        COUNT_METADATA,
        PLACES_METADATA,
        START_AGAIN_METADATA,
    )


def test_a_file_fault_whose_trailers_are_absent_holds_nothing():
    error = the_fault()

    assert (error.count, error.places, error.start_again) == (0, (), False)
    assert str(error) == MISSING


@pytest.mark.parametrize(
    ("trailers", "held"),
    [
        (
            (COUNT_TRAILER, PLACES_TRAILER, ("nest-file-set-start-again", "true")),
            (3, (1, 2, 4), True),
        ),
        ((("nest-file-set-count", "three"),), (0, (), False)),
        ((("nest-file-set-count", "-1"), ("nest-file-set-start-again", "false")), (0, (), False)),
        ((("nest-file-set-places", "1,x"),), (0, (), False)),
        ((("nest-file-set-places", "1,,4"),), (0, (), False)),
        ((("nest-file-set-start-again", "yes"),), (0, (), False)),
        ((("nest-file-set-places", ""), ("nest-file-set-count", "1")), (1, (), False)),
    ],
)
def test_a_trailer_that_holds_another_text_counts_as_absent(trailers, held):
    error = the_fault(*trailers)

    assert (error.count, error.places, error.start_again) == held


def test_a_controller_with_the_file_store_off_says_to_ask_the_operator(store_off):
    with _Act() as act:
        error = refused(act, "CreateFileSet", execution_pb2.CreateFileSetRequest(kind="inputs"))

    assert type(error) is FileSetUnavailableError
    assert (error.reason, error.status) == ("file_store_off", "UNAVAILABLE")
    assert str(error) == STORE_OFF_MESSAGE
    assert store_off.service.calls == []


def test_a_controller_that_predates_the_calls_is_named_as_one_to_update(older):
    with _Act() as act:
        error = refused(act, "GetFileSet", execution_pb2.GetFileSetRequest(file_set_id=str(SET)))

    assert type(error) is UnsupportedFeatureError
    assert error.features == ("file_sets",)
    assert str(error) == NO_FILE_SETS


@pytest.mark.parametrize("kind", ["role", "scope", "browser_only"])
def test_one_who_may_not_do_the_act_sees_the_message_of_the_controller(controller, kind):
    controller.service.raises["get"] = AccessDeniedError("file_set.keep", Decision(False, kind))

    with _Act() as act:
        error = refused(act, "GetFileSet", execution_pb2.GetFileSetRequest(file_set_id=str(SET)))

    assert type(error) is RemoteAccessDeniedError
    assert str(error) == f"Not allowed to file_set.keep: {kind} [{kind}]"


def test_a_field_over_its_bound_is_a_refusal_of_the_client_with_no_kind(controller):
    with _Act() as act:
        error = refused(act, "GetFileSet", execution_pb2.GetFileSetRequest(file_set_id="no ID"))

    assert type(error) is ControllerRefusalError
    assert (error.status, error.reason) == ("INVALID_ARGUMENT", None)
    assert error.message == file_set_calls._UNNAMED.format(status="INVALID_ARGUMENT")


def test_one_who_must_sign_in_gets_the_error_the_sdk_has_today(controller):
    with _Act() as act:
        error = _failed(Ended(grpc.StatusCode.UNAUTHENTICATED), act, 900.0)

    assert type(error) is AuthenticationRequiredError
    assert "nest login" in str(error)


def test_a_call_that_lost_its_connection_is_told_as_the_sdk_tells_it_today(controller):
    lost = Ended(grpc.StatusCode.UNAVAILABLE, "failed to connect to all addresses")

    with _Act() as act:
        error = _failed(lost, act, 900.0)

    assert isinstance(error, ConnectionError)
    assert not isinstance(error, FileSetError)


def test_a_call_with_no_kind_the_sdk_has_no_rule_for_gets_a_text_of_its_own(controller):
    """The Controller ends the call with `INTERNAL` and names no kind: the message of
    the wire does not reach the error, and the call that ended is not chained."""
    inside = Ended(grpc.StatusCode.INTERNAL, "a signed link and a bearer")

    with _Act() as act:
        error = _failed(inside, act, 900.0)

    assert type(error) is ControllerRefusalError
    assert (error.status, error.reason) == ("INTERNAL", None)
    assert str(error) == file_set_calls._UNNAMED.format(status="INTERNAL")
    assert "signed link" not in repr(error)


@pytest.fixture(autouse=True)
def rate_of_the_process(monkeypatch):
    """The rate of the calls is one for the process; a test starts with a fresh one, as
    an act started with a fresh rate before the rate was shared."""
    monkeypatch.setattr(file_set_calls, "_rate", file_set_calls._Rate())


class Clock:
    """The clock of the pacing as a test moves it: a wait moves the clock and takes no
    real second. It keeps when each call was sent."""

    def __init__(self):
        self.now = 0.0
        self.waits = []
        self.sent_at = []
        self.calls = []
        """Each call of a seal as it was sent: the moment and the seconds it was given."""

    def read(self):
        return self.now

    def wait(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


def test_a_hundred_calls_are_paced_after_the_first_twenty(controller, monkeypatch):
    controller.service.answers["get"] = view()
    clock = Clock()
    monkeypatch.setattr(file_set_calls, "_now", clock.read)
    monkeypatch.setattr(file_set_calls, "_sleep", clock.wait)
    asked = execution_pb2.GetFileSetRequest(file_set_id=str(SET))

    with _Act() as act:
        for _ in range(100):
            act.send("GetFileSet", asked)
            clock.sent_at.append(clock.now)

    assert len(controller.service.calls) == 100
    # Twenty calls at once, then twenty by five seconds: four waits in all, and the
    # hundredth call is sent twenty seconds after the first.
    assert clock.waits == [5.0, 5.0, 5.0, 5.0]
    assert clock.now == 20.0
    assert all(later - earlier >= 5.0 for earlier, later in zip(clock.sent_at, clock.sent_at[20:]))


def test_the_first_twenty_calls_wait_for_nothing_with_the_clock_of_the_machine(
    controller, monkeypatch
):
    controller.service.answers["get"] = view()
    waits = []
    monkeypatch.setattr(file_set_calls, "_sleep", waits.append)
    asked = execution_pb2.GetFileSetRequest(file_set_id=str(SET))

    with _Act() as act:
        for _ in range(20):
            act.send("GetFileSet", asked)

        assert waits == []
        act.send("GetFileSet", asked)

    assert len(waits) == 1
    assert 0 < waits[0] <= PACE_BURST / PACE_CALLS_A_SECOND


TOO_MANY = "Too many calls from your Nest account; nothing was run. Retry in 1 seconds."
RATE_LIMITED = (
    grpc.StatusCode.RESOURCE_EXHAUSTED,
    TOO_MANY,
    ((ERROR_KIND_METADATA, "rate_limited"), ("retry-after", "1")),
)
UNMARKED = (grpc.StatusCode.RESOURCE_EXHAUSTED, "too many requests", ())
ASKED = execution_pb2.GetFileSetRequest(file_set_id=str(SET))


def asked(refusing, name="GetFileSet"):
    return [request for asked_name, request in refusing.requests if asked_name == name]


def waits_of(monkeypatch):
    waits = []
    monkeypatch.setattr(file_set_calls, "_sleep", waits.append)
    return waits


def test_a_refusal_by_the_rate_is_asked_again_after_the_time_it_names(refusing, monkeypatch):
    refusing.endings["GetFileSet"] = [RATE_LIMITED]
    refusing.service.answers["get"] = view()
    waits = waits_of(monkeypatch)

    with _Act() as act:
        answer = act.send("GetFileSet", ASKED)

    assert answer.file_set_id == str(SET)
    # One wait, of at least the second the Controller named and less than the first
    # pause of the pollers doubled.
    assert len(waits) == 1 and 1 <= waits[0] < 2


def test_nine_refusals_by_the_rate_in_a_row_raise_the_refusal(refusing, monkeypatch):
    refusing.endings["GetFileSet"] = [RATE_LIMITED] * 9
    waits = waits_of(monkeypatch)

    with _Act() as act:
        error = refused(act, "GetFileSet", ASKED)

    assert type(error) is ControllerRefusalError
    assert (error.status, error.message) == ("RESOURCE_EXHAUSTED", TOO_MANY)
    assert len(asked(refusing)) == 9
    # Eight waits: doubled each time from 2 seconds, at most 60, never less than
    # the second the Controller named.
    ceilings = [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]
    assert len(waits) == 8
    assert all(1 <= wait <= ceiling for wait, ceiling in zip(waits, ceilings))


def test_a_refusal_by_the_rate_over_what_a_poller_waits_is_not_asked_again(refusing, monkeypatch):
    far = (
        RATE_LIMITED[0],
        TOO_MANY,
        ((ERROR_KIND_METADATA, "rate_limited"), ("retry-after", "400")),
    )
    refusing.endings["GetFileSet"] = [far]
    waits = waits_of(monkeypatch)

    with _Act() as act:
        error = refused(act, "GetFileSet", ASKED)

    assert type(error) is ControllerRefusalError
    assert (len(asked(refusing)), waits) == (1, [])


def test_a_refusal_with_no_kind_is_asked_again_after_two_four_and_eight_seconds(
    refusing, monkeypatch
):
    refusing.endings["GetFileSet"] = [UNMARKED] * 3
    refusing.service.answers["get"] = view()
    waits = waits_of(monkeypatch)

    with _Act() as act:
        answer = act.send("GetFileSet", ASKED)

    assert answer.file_set_id == str(SET)
    assert (len(asked(refusing)), waits) == (4, [2, 4, 8])


def test_four_refusals_with_no_kind_in_a_row_raise_the_refusal(refusing, monkeypatch):
    refusing.endings["GetFileSet"] = [UNMARKED] * 4
    waits = waits_of(monkeypatch)

    with _Act() as act:
        error = refused(act, "GetFileSet", ASKED)

    assert type(error) is ControllerRefusalError
    # A refusal with no kind: the message of the wire is not passed on.
    assert (error.status, error.reason) == ("RESOURCE_EXHAUSTED", None)
    assert error.message == file_set_calls._UNNAMED.format(status="RESOURCE_EXHAUSTED")
    assert (len(asked(refusing)), waits) == (4, [2, 4, 8])


CEILINGS = [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]
TRIES = [
    (RATE_LIMITED, 9, "at most as many as a poller waits"),
    (UNMARKED, 4, "at most three times, 2, 4 and 8 seconds apart"),
]
"""A refusal by the rate, which a poller bears nine times in a row before it gives
up, and a refusal with no kind, which the SDK bears four times."""


@pytest.mark.parametrize(("refusal", "given", "said"), TRIES)
def test_a_call_after_a_refusal_was_answered_or_raised_gets_all_its_tries_again(
    refusing, monkeypatch, refusal, given, said
):
    """The refusals are counted for one call and by that call alone, for each kind.
    One call refused as often as the SDK bears ({said}) raises; the call made after
    it, in the same act, refused one time less, is answered and has waited as long
    again; a third, refused as often as the first, raises again at the same refusal.
    The three are calls of one act, so a count kept by an act is seen as well."""
    waits = waits_of(monkeypatch)
    name = "GetProjectFileDays"
    request = execution_pb2.GetProjectFileDaysRequest()

    def make(act, refused):
        # The stand-in ends the call by the count of all its calls, so the refusals
        # of a call follow those of the calls before it. The places of the rate
        # start again, so that no wait is one of the pacing.
        file_set_calls._rate._sent.clear()
        refusing.endings[name] = [refusal] * (len(asked(refusing, name)) + refused)
        return act.send(name, request)

    refusing.service.answers["days"] = 7
    with _Act() as act:
        with pytest.raises(ControllerRefusalError):
            make(act, given)
        answered = file_set_calls.ProjectFileDays._read(make(act, given - 1))
        with pytest.raises(ControllerRefusalError):
            make(act, given)
    assert answered == file_set_calls.ProjectFileDays(7, True)

    # Each call has all its tries again: as many calls again, each after its wait.
    again = given - 1
    assert len(asked(refusing, name)) == 3 * given
    assert len(waits) == 3 * again
    for start in range(0, len(waits), again):
        assert all(1 <= wait <= ceiling for wait, ceiling in zip(waits[start:], CEILINGS))
    if refusal is UNMARKED:
        assert waits == [2, 4, 8] * 3


def test_public_calls_made_one_by_one_are_paced_after_the_first_twenty(controller, monkeypatch):
    """The rate is one for the process, not one for an act. A user makes fifty calls in
    a plain loop of the three public calls, and each call opens its own act: twenty go
    at once, then twenty by five seconds, which is four calls a second."""
    controller.service.answers["get"] = view()
    controller.service.answers["list"] = sets(1)
    controller.service.answers["held_bytes"] = 0
    controller.service.answers["days"] = 7
    clock = Clock()
    monkeypatch.setattr(file_set_calls, "_now", clock.read)
    monkeypatch.setattr(file_set_calls, "_sleep", clock.wait)
    calls = (
        lambda: nest.file_set(str(SET)),
        lambda: nest.file_sets(),
        nest.project_file_days,
    )

    for number in range(50):
        calls[number % 3]()
        clock.sent_at.append(clock.now)

    # Fifty calls of the protocol; the bytes held are read in the act of each first page.
    assert sum(name != "held_bytes" for name, *_ in controller.service.calls) == 50
    assert clock.waits == [PACE_BURST / PACE_CALLS_A_SECOND] * 2
    assert clock.now == 2 * PACE_BURST / PACE_CALLS_A_SECOND
    # Any twenty calls made one after another span five seconds.
    assert all(
        later - earlier >= PACE_BURST / PACE_CALLS_A_SECOND
        for earlier, later in zip(clock.sent_at, clock.sent_at[PACE_BURST:])
    )


def test_the_listing_page_by_page_is_paced_after_its_first_twenty_pages(controller, monkeypatch):
    """A user lists a Project page by page with `after`; each page is a call of its own
    and opens its own act. The pages are made small here, so that a page holds one file
    set: fifty pages are asked for, and the fiftieth is empty and the last."""
    listed = mock.Mock(side_effect=[sets(1)] * 49 + [[]])
    monkeypatch.setattr(controller.service, "list", listed)
    monkeypatch.setattr(file_set_rpc, "LIST_ROWS", 1)
    controller.service.answers["held_bytes"] = 0
    clock = Clock()
    monkeypatch.setattr(file_set_calls, "_now", clock.read)
    monkeypatch.setattr(file_set_calls, "_sleep", clock.wait)
    pages, after = 0, None

    while True:
        found = nest.file_sets(after=after)
        pages += 1
        if found.next_after is None:
            break
        after = found.next_after

    assert (pages, found.file_sets) == (50, ())
    assert clock.waits == [PACE_BURST / PACE_CALLS_A_SECOND] * 2
    assert [called.kwargs["after"] for called in listed.call_args_list] == [None] + [SET] * 49


def test_a_public_call_refused_by_the_rate_is_asked_again_after_the_time_it_names(
    refusing, monkeypatch
):
    """A call a user makes is sent again after a refusal by the rate, as a call of an
    act is: once the Controller named a second, and the same call again."""
    refusing.endings["ListFileSets"] = [RATE_LIMITED]
    refusing.service.answers["list"] = []
    refusing.service.answers["held_bytes"] = 0
    waits = waits_of(monkeypatch)

    found = nest.file_sets()

    assert (found.file_sets, len(asked(refusing, "ListFileSets"))) == ((), 2)
    assert len(waits) == 1 and 1 <= waits[0] < 2


def test_a_public_call_refused_with_no_kind_is_asked_again_two_four_eight_seconds_apart(
    refusing, monkeypatch
):
    """A call a user makes that the gateway or gRPC refuses, with no kind, is sent again
    after 2, 4 and 8 seconds, as a call of an act is."""
    refusing.endings["GetProjectFileDays"] = [UNMARKED] * 3
    refusing.service.answers["days"] = 7
    waits = waits_of(monkeypatch)

    found = nest.project_file_days()

    assert found == file_set_calls.ProjectFileDays(7, True)
    assert (len(asked(refusing, "GetProjectFileDays")), waits) == (4, [2, 4, 8])


def ids_of_the_request(monkeypatch, seen):
    """Stands in for one call of the stand-in and keeps the ID of the request that
    each of its calls carries."""
    read = FileSetServicer.GetFileSet

    def get(self, request, context):
        metadata = dict(context.invocation_metadata())
        seen.append(metadata["x-nest-request-id"])
        return read(self, request, context)

    monkeypatch.setattr(FileSetServicer, "GetFileSet", get)


def test_the_calls_of_one_act_carry_one_request_id_and_another_act_another(refusing, monkeypatch):
    """The request ID of the Controller's log is one for all the calls of an act, and
    another for another act. It is 32 hex letters, never the `-` of no request."""
    refusing.service.answers["get"] = view()
    seen = []
    ids_of_the_request(monkeypatch, seen)
    asked = execution_pb2.GetFileSetRequest(file_set_id=str(SET))

    with _Act() as act:
        act.send("GetFileSet", asked)
        act.send("GetFileSet", asked)
    nest.file_set(str(SET))

    ids = seen
    assert len(ids) == 3
    assert all(re.fullmatch("[0-9a-f]{32}", asked_id) for asked_id in ids)
    assert ids[0] == ids[1] != ids[2]


class Places(deque):
    """The moments of the rate of a test: each one a call takes is kept here as well,
    and the thread that took it is told its moment."""

    def __init__(self):
        super().__init__(maxlen=PACE_BURST)
        self.taken = []
        self.local = threading.local()

    def append(self, moment):
        self.taken.append(moment)
        self.local.moment = moment
        super().append(moment)


def test_the_wait_of_the_pace_is_taken_outside_the_lock(controller, monkeypatch):
    """A call takes its place under the lock of the rate and waits for it outside: a
    thread that waits does not hold up the calls of the other threads."""
    controller.service.answers["get"] = view()
    held = []
    monkeypatch.setattr(
        file_set_calls,
        "_sleep",
        lambda seconds: held.append(file_set_calls._rate._lock.locked()),
    )
    asked = execution_pb2.GetFileSetRequest(file_set_id=str(SET))

    with _Act() as act:
        for _ in range(PACE_BURST + 1):
            act.send("GetFileSet", asked)

    # One wait, for the call after the first twenty, and the lock was free then.
    assert held == [False]


def test_calls_from_several_threads_take_places_of_one_rate(controller, monkeypatch):
    """Four threads make calls together after twenty calls were made at once: every
    call is noted once, any twenty calls noted one after another span five seconds, and
    the waits of the threads overlap instead of following one another. The four threads
    ask for their first place before any of them waits."""
    controller.service.answers["get"] = view()
    places = Places()
    monkeypatch.setattr(file_set_calls._rate, "_sent", places)
    clock = Clock()
    monkeypatch.setattr(file_set_calls, "_now", clock.read)
    gate = threading.Barrier(4)

    def wait(seconds):
        if not hasattr(places.local, "waited"):
            places.local.waited = True
            gate.wait(timeout=60)
        # A wait ends when the moment of its call comes, wherever the clock stands.
        clock.now = max(clock.now, getattr(places.local, "moment", clock.now + seconds))
        clock.waits.append(seconds)

    monkeypatch.setattr(file_set_calls, "_sleep", wait)
    asked = execution_pb2.GetFileSetRequest(file_set_id=str(SET))
    with _Act() as act:
        for _ in range(PACE_BURST):
            act.send("GetFileSet", asked)
    errors = []

    def run():
        try:
            for _ in range(15):
                nest.file_set(str(SET))
        except Exception as error:  # noqa: BLE001 - the fault of the thread is the result
            errors.append(error)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert [thread.is_alive() for thread in threads] == [False] * 4
    assert errors == []
    assert len(controller.service.calls) == 80 == len(places.taken)
    moments = sorted(places.taken)
    # Twenty at once, then twenty more every five seconds: four groups in all.
    assert [moments[number] for number in (0, 20, 40, 60, 79)] == [0.0, 5.0, 10.0, 15.0, 15.0]
    assert all(
        later - earlier >= PACE_BURST / PACE_CALLS_A_SECOND
        for earlier, later in zip(moments, moments[PACE_BURST:])
    )
    assert clock.now == 15.0


OTHER_ENDINGS = [
    ((grpc.StatusCode.UNAVAILABLE, "overloaded", ()), ConnectionError),
    ((grpc.StatusCode.DEADLINE_EXCEEDED, "Deadline Exceeded", ()), RpcTimeoutError),
    (
        (
            grpc.StatusCode.FAILED_PRECONDITION,
            f"{STATE_PAGE} [state]",
            ((ERROR_KIND_METADATA, "state"),),
        ),
        FileSetStateError,
    ),
]


@pytest.mark.parametrize(("ending", "cls"), OTHER_ENDINGS)
def test_a_call_that_ends_another_way_is_not_asked_again(refusing, monkeypatch, ending, cls):
    refusing.endings["GetFileSet"] = [ending]
    waits = waits_of(monkeypatch)

    with _Act() as act, pytest.raises(cls):
        act.send("GetFileSet", ASKED)

    assert (len(asked(refusing)), waits) == (1, [])


class Listing(Refusing):
    """A stand-in Controller that also answers the listing of the Projects, as
    `endings` says: one Project a User may run in, or the refusal of a test. `tokens`
    holds what each listing of a test carried as its sign-in."""

    def ListEligibleProjects(self, request, context):
        endings = self.endings.get("ListEligibleProjects", [])
        carried = dict(context.invocation_metadata() or ())
        self.tokens.append(carried.get(client.AUTHORIZATION_METADATA))
        self.requests.append(("ListEligibleProjects", request))
        done = sum(name == "ListEligibleProjects" for name, _ in self.requests)
        if done <= len(endings):
            status, message, trailers = endings[done - 1]
            if trailers:
                context.set_trailing_metadata(trailers)
            context.abort(status, message)
        return execution_pb2.ListEligibleProjectsResponse(
            projects_required=True,
            projects=[execution_pb2.EligibleProject(id=str(PROJECT_ID), name="one", role="member")],
        )


@pytest.fixture
def listing(monkeypatch):
    """A stand-in Controller that lists one Project, and a session that is signed in,
    with no `NEST_PROJECT_ID`: the SDK asks for the Projects before each public call."""
    session = SimpleNamespace(access_token="a-token-of-the-test", user_id=PRINCIPAL)
    serve = contextlib.contextmanager(_serve)
    with serve(Listing()) as stand_in:
        stand_in.tokens = []
        monkeypatch.setattr(client, "_session", lambda config, interactive: session)
        monkeypatch.delenv("NEST_PROJECT_ID")
        monkeypatch.setenv("NEST_AUTH_URL", "https://nest.example.test")
        yield stand_in


def signed_in(monkeypatch, sessions):
    """The session of a test as the SDK reads it: `sessions` in order, one for each
    read, and the last one for every read after them."""
    keeping = list(sessions)

    def read(config, *, interactive):
        return keeping.pop(0) if len(keeping) > 1 else keeping[0]

    monkeypatch.setattr(client, "_session", read)


A_SESSION = SimpleNamespace(access_token="a-token-of-the-test", user_id=PRINCIPAL)
ANOTHER = SimpleNamespace(access_token="another-token-of-the-test", user_id=UUID(int=1))
CHANGED = "The Nest session that sent this call ended or changed; progress stops"


@pytest.mark.parametrize("then", [ANOTHER, None], ids=["another user", "no session"])
def test_an_act_whose_sign_in_changed_sends_nothing(refusing, monkeypatch, then):
    """The session is A when the act begins and another one, or none, when a call is
    sent: the act stops and no call reaches the stand-in."""
    signed_in(monkeypatch, [A_SESSION, then])
    asked = execution_pb2.GetFileSetRequest(file_set_id=str(SET))

    with _Act() as act, pytest.raises(AuthenticationRequiredError) as raised:
        act.send("GetFileSet", asked)

    assert type(raised.value) is AuthenticationRequiredError
    assert str(raised.value) == CHANGED
    assert (refusing.requests, refusing.service.calls) == ([], [])


def test_the_act_goes_on_with_the_same_user_whose_token_was_made_again(refusing, monkeypatch):
    """The act keeps the User it began with. The token of that User lives 15 minutes,
    so it is read again before each call, and the call is sent with the token as it
    stands then."""
    anew = SimpleNamespace(access_token="a-token-made-again", user_id=PRINCIPAL)
    signed_in(monkeypatch, [A_SESSION, anew])
    refusing.service.answers["get"] = view()
    sent = []
    with _Act() as act:
        real = act.stub.GetFileSet

        def send(request, timeout=None, metadata=None):
            sent.append(dict(metadata or ())[AUTHORIZATION_METADATA])
            return real(request, timeout=timeout, metadata=metadata)

        act.stub.GetFileSet = send
        act.send("GetFileSet", execution_pb2.GetFileSetRequest(file_set_id=str(SET)))

    assert sent == ["Bearer a-token-made-again"]
    assert len(asked(refusing, "GetFileSet")) == 1


def test_the_listing_refused_by_the_rate_is_asked_again_and_the_call_is_answered(
    listing, monkeypatch
):
    """A Controller that refuses `ListEligibleProjects` once for its rate, then
    answers: the SDK waits and sends the listing again, and `nest.file_set` answers."""
    listing.endings["ListEligibleProjects"] = [RATE_LIMITED]
    listing.service.answers["get"] = view()
    waits = waits_of(monkeypatch)
    named = []
    read = FileSetServicer.GetFileSet

    def get(self, request, context):
        named.append(dict(context.invocation_metadata()).get(PROJECT_METADATA))
        return read(self, request, context)

    monkeypatch.setattr(FileSetServicer, "GetFileSet", get)
    found = nest.file_set(str(SET))

    assert found == a_set()
    # The call names the Project that the listing answered.
    assert named == [str(PROJECT_ID)]
    assert len(asked(listing, "ListEligibleProjects")) == 2
    assert len(waits) == 1 and 1 <= waits[0] < 2
    # The stand-in names the Project of the set, not the one of the call's metadata.
    assert listing.service.calls == [("get", (PRINCIPAL, str(SET)), {})]


def test_the_listings_of_a_loop_of_public_calls_are_in_the_count_of_the_rate(listing, monkeypatch):
    """Without `NEST_PROJECT_ID`, each public call lists the Projects first: both
    calls take a place in the rate, so fifty calls in a plain loop make a hundred
    places, twenty at once and twenty more every five seconds."""
    listing.service.answers["get"] = view()
    listing.service.answers["list"] = sets(1)
    listing.service.answers["held_bytes"] = 0
    listing.service.answers["days"] = 7
    places = Places()
    monkeypatch.setattr(file_set_calls._rate, "_sent", places)
    clock = Clock()
    monkeypatch.setattr(file_set_calls, "_now", clock.read)
    monkeypatch.setattr(file_set_calls, "_sleep", clock.wait)
    calls = (lambda: nest.file_set(str(SET)), lambda: nest.file_sets(), nest.project_file_days)

    for number in range(50):
        calls[number % 3]()

    moments = sorted(places.taken)
    # Fifty acts of the stand-in; the bytes held are read in the act of each first page.
    made = sum(name != "held_bytes" for name, *_ in listing.service.calls)
    assert (len(places.taken), made) == (100, 50)
    assert clock.waits == [PACE_BURST / PACE_CALLS_A_SECOND] * 4
    assert [moments[number] for number in (0, 20, 40, 60, 80)] == [0.0, 5.0, 10.0, 15.0, 20.0]
    assert all(
        later - earlier >= PACE_BURST / PACE_CALLS_A_SECOND
        for earlier, later in zip(moments, moments[PACE_BURST:])
    )


MADE = datetime(2026, 12, 1, tzinfo=UTC)
A_LINK = "https://files.example.test/a/b/c?X-Amz-Signature=7f" + "0" * 8


def test_a_file_set_is_read_from_the_answer_of_the_protocol_and_answers_a_dict():
    answer = execution_pb2.FileSet(
        file_set_id=str(SET),
        project_id=str(PROJECT_ID),
        kind="inputs",
        state="uploading",
        created_at=MADE.isoformat(),
        label="faces of the test",
    )

    found = file_set_calls.FileSet._read(answer)

    assert found == file_set_calls.FileSet(
        str(SET), str(PROJECT_ID), "inputs", "uploading", 0, 0, 0, 0, MADE, "faces of the test"
    )
    assert found.as_dict() == {
        "file_set_id": str(SET),
        "project_id": str(PROJECT_ID),
        "kind": "inputs",
        "state": "uploading",
        "files": 0,
        "bytes": 0,
        "pages": 0,
        "manifest_bytes": 0,
        "created_at": MADE,
        "label": "faces of the test",
        "manifest_sha256": None,
        "kept": None,
        "expires_at": None,
    }
    answer.ClearField("label")

    assert file_set_calls.FileSet._read(answer).label is None


def test_file_set_metadata_is_read_and_an_old_controller_leaves_it_unknown():
    expires = datetime(2026, 12, 31, tzinfo=UTC)
    answer = execution_pb2.FileSet(
        created_at=MADE.isoformat(),
        manifest_sha256="a" * 64,
        kept=False,
        expires_at=expires.isoformat(),
    )

    found = file_set_calls.FileSet._read(answer)

    assert (found.manifest_sha256, found.kept, found.expires_at) == ("a" * 64, False, expires)
    answer.ClearField("kept")
    assert file_set_calls.FileSet._read(answer).kept is None


def test_a_link_holds_its_link_and_its_headers_out_of_the_text_that_dumps_it():
    answer = execution_pb2.FileLink(place=3, path="a/b.bin", size=10, sha256="0" * 64, url=A_LINK)
    answer.headers["x-amz-tag"] = "tag of the test"

    link = file_set_calls.FileLink._read(answer)

    assert (link.place, link.path, link.size, link.sha256) == (3, "a/b.bin", 10, "0" * 64)
    assert (link.url, link.headers) == (A_LINK, {"x-amz-tag": "tag of the test"})
    assert A_LINK not in repr(link) and "X-Amz-Signature" not in repr(link)
    assert not hasattr(link, "as_dict")


def test_a_record_the_days_and_a_page_answer_a_dict():
    record = file_set_calls.FileRecord(3, "a/b.bin", 10, "0" * 64)
    days = file_set_calls.ProjectFileDays(7, True)
    page = file_set_calls.FileSetPage((), None, 0)

    assert record.as_dict() == {"place": 3, "path": "a/b.bin", "size": 10, "sha256": "0" * 64}
    assert days.as_dict() == {"retention_days": 7, "own": True}
    assert page.as_dict() == {"file_sets": (), "next_after": None, "held_bytes": 0}
    assert (
        file_set_calls.FileRecord._read(
            execution_pb2.FileRecord(place=3, path="a/b.bin", size=10, sha256="0" * 64)
        )
        == record
    )


CHECKS = [
    ("_id", "no ID", "file_set_id is not a valid UUID"),
    ("_hash", "A" * 64, "The hash of a manifest is 64 lowercase hex letters."),
    ("_hash", "a" * 63, "The hash of a manifest is 64 lowercase hex letters."),
    ("_number", -1, "The number of a page is a whole number from 0 to 999."),
    ("_number", 1000, "The number of a page is a whole number from 0 to 999."),
    ("_after", -1, "after is the place of a file in the file set, from 0."),
    ("_label", "x" * 201, "A label has at most 200 characters."),
    ("_page", b"x" * (1024 * 1024 + 1), "A page of the manifest is over 1048576 bytes."),
]


@pytest.mark.parametrize(("check", "given", "said"), CHECKS)
def test_a_field_over_its_bound_is_refused_with_a_value_error(check, given, said):
    with pytest.raises(ValueError, match=re.escape(said)):
        getattr(file_set_calls, check)(given)


@pytest.mark.parametrize(
    ("check", "given", "answer"),
    [
        ("_id", str(SET), str(SET)),
        ("_hash", "a" * 64, "a" * 64),
        ("_number", 0, 0),
        ("_number", 999, 999),
        ("_after", 0, 0),
        ("_label", "", ""),
    ],
)
def test_a_field_within_its_bounds_is_given_to_the_call_as_it_is(check, given, answer):
    assert getattr(file_set_calls, check)(given) == answer


def a_set(ident=SET, label="faces of the test"):
    """A file set of the Project of the test, as the SDK answers it."""
    return file_set_calls.FileSet(
        str(ident), str(PROJECT_ID), "inputs", "uploading", 0, 0, 0, 0, MADE, label
    )


def a_record(place, path, size=100):
    return file_set_calls.FileRecord(place, path, size, f"{place:064x}")


def test_get_sends_the_set_and_answers_it_as_the_sdk_gives_it(refusing):
    refusing.service.answers["get"] = view()

    with _Act() as act:
        found = file_set_calls.get(act, str(SET))

    assert found == a_set()
    assert refusing.requests == [
        ("GetFileSet", execution_pb2.GetFileSetRequest(file_set_id=str(SET)))
    ]


def test_pages_sends_the_set_and_answers_the_hash_of_each_page(refusing):
    refusing.service.answers["pages"] = [page("a" * 64), page("b" * 64)]

    with _Act() as act:
        found = file_set_calls.pages(act, str(SET))

    assert found == ("a" * 64, "b" * 64)
    assert refusing.requests == [
        ("GetFileSetPages", execution_pb2.GetFileSetPagesRequest(file_set_id=str(SET)))
    ]


def test_missing_sends_the_set_and_the_page_and_answers_the_records(refusing):
    refusing.service.answers["missing"] = [
        MissingFile(0, "folder/one", 100, f"{0:064x}"),
        MissingFile(3, "b", 103, f"{3:064x}"),
    ]

    with _Act() as act:
        found = file_set_calls.missing(act, str(SET), 7)

    assert found == (a_record(0, "folder/one", 100), a_record(3, "b", 103))
    assert refusing.requests == [
        (
            "GetFileSetMissingFiles",
            execution_pb2.GetFileSetMissingFilesRequest(file_set_id=str(SET), number=7),
        )
    ]


def test_files_sends_the_set_and_the_page_and_answers_the_records_and_the_page_after(
    refusing,
):
    refusing.service.answers["manifest_page"] = [record(3), record(4)]
    refusing.service.answers["pages"] = [page(), page(), page()]

    with _Act() as act:
        found, after = file_set_calls.files(act, str(SET), 1)

    assert found == (a_record(3, "faces/of/the/test", 1), a_record(4, "faces/of/the/test", 1))
    assert after == 2
    assert refusing.requests == [
        ("GetFileSetFiles", execution_pb2.GetFileSetFilesRequest(file_set_id=str(SET), number=1))
    ]


def test_the_last_page_of_the_files_answers_no_page_after(refusing):
    refusing.service.answers["manifest_page"] = [record(0)]
    refusing.service.answers["pages"] = [page(), page()]

    with _Act() as act:
        _, after = file_set_calls.files(act, str(SET), 1)

    assert after is None


def test_list_sends_nothing_and_answers_a_page_with_the_bytes_held(refusing):
    refusing.service.answers["list"] = sets(2, label="names of a test")
    refusing.service.answers["held_bytes"] = 4096
    later = UUID(int=SET.int + 1)

    with _Act() as act:
        found = file_set_calls.list(act)

    assert found.file_sets == (a_set(label="names of a test"), a_set(later, "names of a test"))
    assert (found.next_after, found.held_bytes) == (None, 4096)
    assert refusing.requests == [("ListFileSets", execution_pb2.ListFileSetsRequest())]
    project = UUID(os.environ["NEST_PROJECT_ID"])
    assert refusing.service.calls == [
        ("list", (PRINCIPAL, project), {"after": None}),
        ("held_bytes", (PRINCIPAL, project), {}),
    ]


def test_list_sends_the_last_set_of_the_page_before_and_reads_the_bytes_no_more(refusing):
    refusing.service.answers["list"] = []
    later = UUID(int=SET.int + 1)

    with _Act() as act:
        found = file_set_calls.list(act, after=str(later))

    assert (found.file_sets, found.next_after, found.held_bytes) == ((), None, None)
    assert refusing.requests == [
        ("ListFileSets", execution_pb2.ListFileSetsRequest(after=str(later)))
    ]
    project = UUID(os.environ["NEST_PROJECT_ID"])
    assert refusing.service.calls == [("list", (PRINCIPAL, project), {"after": later})]


@pytest.mark.parametrize("own, answer", [(None, (LIMITS.retention_days, False)), (7, (7, True))])
def test_days_sends_an_empty_request_and_answers_the_days_that_apply(refusing, own, answer):
    """A Project that set no days of its own gets the days of the deployment."""
    refusing.service.answers["days"] = own

    with _Act() as act:
        found = file_set_calls.days(act)

    assert found == file_set_calls.ProjectFileDays(*answer)
    assert refusing.requests == [("GetProjectFileDays", execution_pb2.GetProjectFileDaysRequest())]


NOT_SENT = [
    (file_set_calls.get, ("no ID",), {}, "file_set_id is not a valid UUID"),
    (file_set_calls.pages, (None,), {}, "file_set_id is not a valid UUID"),
    (
        file_set_calls.missing,
        (str(SET), 1_000),
        {},
        "The number of a page is a whole number from 0 to 999.",
    ),
    (
        file_set_calls.files,
        (str(SET), True),
        {},
        "The number of a page is a whole number from 0 to 999.",
    ),
    (
        file_set_calls.files,
        (str(SET), -1),
        {},
        "The number of a page is a whole number from 0 to 999.",
    ),
    (file_set_calls.list, (), {"after": "no ID"}, LIST_AFTER_MESSAGE),
]


@pytest.mark.parametrize(("call", "args", "kwargs", "said"), NOT_SENT)
def test_a_field_of_a_call_that_reads_over_its_bound_sends_nothing(
    refusing, call, args, kwargs, said
):
    with _Act() as act, pytest.raises(ValueError) as raised:
        call(act, *args, **kwargs)

    assert str(raised.value) == said
    assert (refusing.requests, refusing.service.calls) == ([], [])


A_PAGE = b'{"files": [{"path": "faces/of/the/test", "size": 1, "sha256": "' + b"0" * 64 + b'"}]}'


@pytest.mark.parametrize("label", ["", "names of a test"])
def test_create_sends_the_kind_the_label_and_the_project_and_answers_the_set(refusing, label):
    refusing.service.answers["create"] = view(label=label)

    with _Act() as act:
        made = file_set_calls.create(act, label=label)

    assert made == a_set(label=label)
    assert refusing.requests == [
        ("CreateFileSet", execution_pb2.CreateFileSetRequest(kind="inputs", label=label))
    ]
    project = UUID(os.environ["NEST_PROJECT_ID"])
    assert refusing.service.calls == [
        ("create", (PRINCIPAL, project, "inputs"), {"limits": LIMITS, "label": label})
    ]


def test_put_page_sends_the_set_and_the_page_and_answers_the_set(refusing):
    refusing.service.answers["put_page"] = view()

    with _Act() as act:
        found = file_set_calls.put_page(act, str(SET), A_PAGE)

    assert found == a_set()
    assert refusing.requests == [
        ("PutFileSetPage", execution_pb2.PutFileSetPageRequest(file_set_id=str(SET), data=A_PAGE))
    ]
    assert refusing.service.calls == [("put_page", (PRINCIPAL, SET, A_PAGE), {"limits": LIMITS})]


def a_link(place):
    """The link the stand-in answers at `place`, as the SDK answers it."""
    link = links(place + 1)[-1]
    return file_set_calls.FileLink(
        link.place, link.path, link.size, link.sha256, link.url, link.headers
    )


class Reader(logging.Handler):
    """A handler of a test: it keeps what a logger gives it."""

    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def test_no_link_reaches_the_log_while_a_call_answers_links(refusing):
    refusing.service.answers["upload_links"] = links(2)
    refusing.service.answers["download_links"] = links(1)
    log = logging.getLogger("nest")
    reader = Reader()
    level = log.level
    log.addHandler(reader)
    log.setLevel(logging.DEBUG)
    try:
        with _Act() as act:
            up, _ = file_set_calls.upload_links(act, str(SET), 0)
            down, _ = file_set_calls.download_links(act, str(SET), 0)
    finally:
        log.removeHandler(reader)
        log.setLevel(level)

    assert (len(up), len(down)) == (2, 1)
    assert reader.records, "the stand-in logs its calls, so the handler was reached"
    held = "\n".join(
        f"{record.name} {record.getMessage()} {record.args!r}" for record in reader.records
    )
    for link in (*up, *down):
        for word in (link.url, link.path, link.headers["x-amz-tag"], "signature", "marker"):
            assert word not in held
    assert A_LINK not in repr(up)


def test_upload_links_sends_the_set_the_page_and_the_place_and_answers_the_links(refusing):
    refusing.service.answers["upload_links"] = links(3)

    with _Act() as act:
        found, after = file_set_calls.upload_links(act, str(SET), 2, after=1)

    assert found == (a_link(1), a_link(2))
    assert after is None
    assert refusing.requests == [
        (
            "GetFileSetUploadLinks",
            execution_pb2.GetFileSetUploadLinksRequest(file_set_id=str(SET), number=2, after=1),
        )
    ]


def test_download_links_sends_the_set_the_page_and_the_place_and_answers_the_links(
    refusing,
):
    refusing.service.answers["download_links"] = links(1)

    with _Act() as act:
        found, after = file_set_calls.download_links(act, str(SET), 0)

    assert (found, after) == ((a_link(0),), None)
    assert refusing.requests == [
        (
            "GetFileSetDownloadLinks",
            execution_pb2.GetFileSetDownloadLinksRequest(file_set_id=str(SET), number=0, after=0),
        )
    ]


def test_the_rest_of_the_links_is_asked_for_from_the_place_the_answer_names(refusing):
    wide = [Link(place, "a", 1, "0" * 64, URL, {"x-big": "x" * (64 * 1024)}) for place in range(60)]
    refusing.service.answers["upload_links"] = wide

    with _Act() as act:
        first, after = file_set_calls.upload_links(act, str(SET), 0)
        assert after is not None
        rest, end = file_set_calls.upload_links(act, str(SET), 0, after=after)

    assert 0 < len(first) < 60 and after == len(first)
    assert [link.place for link in rest] == list(range(len(first), 60))
    assert end is None
    last = execution_pb2.GetFileSetUploadLinksRequest(file_set_id=str(SET), number=0, after=after)
    assert refusing.requests[-1] == ("GetFileSetUploadLinks", last)


@pytest.mark.parametrize("kept", [False, True])
def test_set_kept_sends_the_set_and_the_mark_and_answers_the_set(refusing, kept):
    refusing.service.answers["set_kept"] = view()

    with _Act() as act:
        found = file_set_calls.set_kept(act, str(SET), kept)

    assert found == a_set()
    assert refusing.requests == [
        ("SetFileSetKept", execution_pb2.SetFileSetKeptRequest(file_set_id=str(SET), kept=kept))
    ]
    assert refusing.service.calls == [("set_kept", (PRINCIPAL, SET, kept), {"limits": LIMITS})]


def test_delete_sends_the_set_and_answers_it_as_it_stands_after(refusing):
    refusing.service.answers["request_deletion"] = view()

    with _Act() as act:
        found = file_set_calls.delete(act, str(SET))

    assert found == a_set()
    assert refusing.requests == [
        ("DeleteFileSet", execution_pb2.DeleteFileSetRequest(file_set_id=str(SET)))
    ]
    assert refusing.service.calls == [
        ("request_deletion", (PRINCIPAL, SET), {"remove_names": False})
    ]


def test_delete_with_the_names_sends_the_mark(refusing):
    refusing.service.answers["request_deletion"] = view()

    with _Act() as act:
        found = file_set_calls.delete(act, str(SET), remove_names=True)

    assert found == a_set()
    assert refusing.requests == [
        (
            "DeleteFileSet",
            execution_pb2.DeleteFileSetRequest(file_set_id=str(SET), remove_names=True),
        )
    ]
    assert refusing.service.calls == [
        ("request_deletion", (PRINCIPAL, SET), {"remove_names": True})
    ]


THE_WRITES = [
    (
        file_set_calls.create,
        (),
        {},
        "CreateFileSet",
        file_set_calls.CREATED_OR_NOT.format(named=file_set_calls.NAMED_BY_NO_LABEL),
    ),
    (
        file_set_calls.put_page,
        (str(SET), b"{}"),
        {},
        "PutFileSetPage",
        file_set_calls.PAGE_OR_NOT.format(file_set_id=str(SET)),
    ),
    (
        file_set_calls.set_kept,
        (str(SET), True),
        {},
        "SetFileSetKept",
        file_set_calls.KEPT_OR_NOT.format(file_set_id=str(SET)),
    ),
    (
        file_set_calls.delete,
        (str(SET),),
        {},
        "DeleteFileSet",
        file_set_calls.GONE_OR_NOT.format(file_set_id=str(SET), names=""),
    ),
]
NO_CONNECTION_MADE = "failed to connect to all addresses"
"""The words of gRPC that say no connection was made. They say so only with the
status `UNAVAILABLE`."""


LOST_WAYS = [
    ((grpc.StatusCode.UNAVAILABLE, "overloaded", ()), "UNAVAILABLE"),
    (UNMARKED, "RESOURCE_EXHAUSTED"),
    ((grpc.StatusCode.DEADLINE_EXCEEDED, "Deadline Exceeded", ()), "DEADLINE_EXCEEDED"),
    (
        (grpc.StatusCode.INTERNAL, "The Controller could not finish the call.", ()),
        "INTERNAL",
    ),
    ((grpc.StatusCode.ABORTED, "aborted", ()), "ABORTED"),
    # The words of gRPC for a connection that was never made, on a status that is
    # not `UNAVAILABLE`: they do not say then that nothing was sent.
    ((grpc.StatusCode.DEADLINE_EXCEEDED, NO_CONNECTION_MADE, ()), "DEADLINE_EXCEEDED"),
    ((grpc.StatusCode.INTERNAL, NO_CONNECTION_MADE, ()), "INTERNAL"),
    ((grpc.StatusCode.ABORTED, NO_CONNECTION_MADE, ()), "ABORTED"),
]
"""Five ways a call can end that do not say whether the Controller ran it: its
answer is lost, it is refused with no kind, it comes to its deadline, or the
Controller could not finish the call (`INTERNAL`, `ABORTED`). The last three hold
the words gRPC uses for a connection that was never made, on a status that is not
`UNAVAILABLE`: they say nothing there, so the outcome is not known."""


STORE_OFF = (
    grpc.StatusCode.UNAVAILABLE,
    STORE_OFF_MESSAGE,
    ((ERROR_KIND_METADATA, "file_store_off"),),
)


@pytest.mark.parametrize(
    ("endings", "cls", "sent", "said"),
    [
        (
            [(grpc.StatusCode.UNAVAILABLE, BUSY_SAID, ((ERROR_KIND_METADATA, "busy"),))],
            FileSetBusyError,
            1,
            BUSY_SAID,
        ),
        ([STORE_OFF], FileSetUnavailableError, 1, STORE_OFF_MESSAGE),
        ([RATE_LIMITED] * 9, ControllerRefusalError, 9, f"{TOO_MANY} [rate_limited]"),
    ],
)
def test_a_write_the_controller_refused_before_it_ran_keeps_its_error(
    refusing, monkeypatch, endings, cls, sent, said
):
    """An answer that says the Controller ran nothing keeps its error: the kind of
    the Controller, or a refusal for its rate the SDK bears no longer."""
    refusing.endings["PutFileSetPage"] = endings
    waits = waits_of(monkeypatch)

    with _Act() as act, pytest.raises(cls) as raised:
        file_set_calls.put_page(act, str(SET), b"{}")

    assert type(raised.value) is cls and str(raised.value) == said
    assert len(asked(refusing, "PutFileSetPage")) == sent
    assert len(waits) == sent - 1


@pytest.mark.parametrize(("write", "args", "kwargs", "name", "said"), THE_WRITES)
def test_a_write_refused_by_the_rate_is_sent_again(
    refusing, monkeypatch, write, args, kwargs, name, said
):
    """A refusal with the kind `rate_limited` came before the Controller ran the
    call: the SDK waits and sends the same call again, as it does for a read."""
    refusing.endings[name] = [RATE_LIMITED]
    for act_name in ("create", "put_page", "set_kept", "request_deletion"):
        refusing.service.answers[act_name] = view()
    waits = waits_of(monkeypatch)

    with _Act() as act:
        found = write(act, *args, **kwargs)

    assert found == a_set()
    assert len(asked(refusing, name)) == 2
    assert len(waits) == 1 and 1 <= waits[0] < 2


@pytest.mark.parametrize(("ending", "status"), LOST_WAYS)
@pytest.mark.parametrize(("write", "args", "kwargs", "name", "said"), THE_WRITES)
def test_a_write_whose_outcome_is_not_known_is_sent_once_and_raises_that(
    refusing, monkeypatch, write, args, kwargs, name, said, ending, status
):
    """The Controller may have run a call that changes something when its answer is
    lost or unclear. The SDK sends that call once, and raises `FileSetUnknownError`:
    its text is written by the SDK, names the change and the read that answers it,
    and holds nothing of the call that ended."""
    refusing.endings[name] = [ending]
    waits = waits_of(monkeypatch)

    with _Act() as act, pytest.raises(FileSetUnknownError) as raised:
        write(act, *args, **kwargs)

    error = raised.value
    assert (type(error), error.reason, error.status) == (FileSetUnknownError, None, status)
    assert str(error) == said
    assert said.startswith("Nest cannot say whether")
    assert (len(asked(refusing, name)), waits) == (1, [])
    assert (error.__context__, error.__cause__) == (None, None)


_NAMED = "RATE_LIMITED_KIND|ORIGIN_KIND|HPC_AUTHORITY_REASON|FILE_SETS_UNAVAILABLE"
"""Four names modules give a kind they send, each set in one line of its module."""


def _text(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _name(node):
    return node.id if isinstance(node, ast.Name) else getattr(node, "attr", "")


def _constants(tree):
    """The strings a module gives a name at its top."""
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            pairs = [(target, node.value) for target in node.targets]
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            pairs = [(node.target, node.value)]
        else:
            continue
        for target, value in pairs:
            if isinstance(target, ast.Name) and _text(value):
                out[target.id] = value.value
    return out


def _beside_key(tree, key):
    """The strings written as the value beside `key` in a pair of a tuple."""
    found = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Tuple, ast.List))
            and len(node.elts) == 2
            and _name(node.elts[0]) == key
            and _text(node.elts[1])
        ):
            found.add(_text(node.elts[1]))
    return found


def _kinds_the_controller_names(source):
    """Every kind the Controller sends in `nest-error-kind` on a call on file sets,
    or on the listing of Projects before it, read from the text of its modules under
    `source`: none of them is loaded for that. They are the kinds of its refusals on
    file sets (`file_set_rpc.py`), the file faults (`file_objects.py`) and the limits
    of a Project (`db/file_sets.py`), the reasons of a right (`authz`), and the four
    a module names in `_NAMED`."""
    found = set()
    for path in sorted(source.rglob("*.py")):
        source_text = path.read_text()
        tree = ast.parse(source_text)
        found |= set(re.findall(rf'^(?:{_NAMED}) = "([a-z_]+)"$', source_text, re.MULTILINE))
        if "authz" in path.parts:
            found |= set(re.findall(r'_deny\("([a-z_]+)"\)', source_text))
            found |= set(re.findall(r'Decision\(False, "([a-z_]+)"\)', source_text))
        if path.name == "file_set_rpc.py":
            found |= _beside_key(tree, "ERROR_KIND_METADATA")
            names = _constants(tree)
            for node in ast.walk(tree):
                called = isinstance(node, ast.Call) and _name(node.func) == "_refused"
                if called and len(node.args) > 3:
                    given = node.args[3]
                    found |= {_text(given), names.get(_name(given))} - {None}
        if path.name == "file_objects.py" or (
            path.name == "file_sets.py" and path.parent.name == "db"
        ):
            for node in ast.walk(tree):
                names_of = ("FileSetFilesError", "FileSetLimitError")
                if isinstance(node, ast.Call) and _name(node.func) in names_of:
                    found |= {_text(node.args[0])} - {None}
    return found


def test_the_kinds_the_sdk_lists_are_what_a_call_on_file_sets_can_send():
    """The SDK lists the kinds the Controller can send on a call on file sets, or on
    the listing of Projects before it, and loads none of its modules for that: this
    reads the text of those sources alone. A kind added to another call later
    changes nothing here: the Controller already sends kinds that are not in the
    list."""
    source = Path(file_set_calls.__file__).parent
    controller = (source / "controller.py").read_text()

    assert file_set_calls.CONTROLLER_KINDS == _kinds_the_controller_names(source)
    others = _beside_key(ast.parse(controller), "ERROR_KIND_METADATA")
    assert len(others) > 10 and others - file_set_calls.CONTROLLER_KINDS


@pytest.mark.parametrize(
    ("kind", "status"),
    [
        ("platform_unavailable", grpc.StatusCode.FAILED_PRECONDITION),
        ("session_unavailable", grpc.StatusCode.INTERNAL),
        ("a_kind_of_no_controller", grpc.StatusCode.FAILED_PRECONDITION),
    ],
)
def test_a_call_on_file_sets_ending_with_a_kind_outside_the_list_gets_the_fixed_text(
    refusing, kind, status
):
    """The kind is one another call of the protocol sends, one of the state of the
    Controller that no call on file sets meets, or one no Controller sends. In each
    case the message is not passed on: the error has the text Nest writes, with
    the name of the status, and no reason."""
    refusing.endings["GetFileSet"] = [
        (status, "see https://store.example.test/a?sig=abc123", ((ERROR_KIND_METADATA, kind),))
    ]

    with _Act() as act, pytest.raises(ControllerRefusalError) as raised:
        act.read("GetFileSet", ASKED)

    error = raised.value
    assert (error.status, error.reason) == (status.name, None)
    assert str(error) == file_set_calls._UNNAMED.format(status=status.name)
    assert "store.example.test" not in "".join(traceback.format_exception(error))
    assert len(asked(refusing, "GetFileSet")) == 1


@pytest.mark.parametrize(
    ("status", "kind", "cls"),
    [
        (
            grpc.StatusCode.PERMISSION_DENIED,
            "origin_not_allowed",
            RemoteAccessDeniedError,
        ),
        (
            grpc.StatusCode.PERMISSION_DENIED,
            "noninteractive_auth_unavailable",
            RemoteAccessDeniedError,
        ),
        (grpc.StatusCode.UNAVAILABLE, "database_unavailable", DatabaseUnavailableError),
    ],
)
def test_the_kinds_a_call_meets_before_the_service_of_file_sets_come_through(
    refusing, status, kind, cls
):
    """The guard, the sign-in and the database end a call on file sets before the
    service of the file sets runs. Each kind they send is in the list, so the
    message of the Controller comes through, once."""
    said = "This call was refused before the service of file sets ran."
    refusing.endings["GetFileSet"] = [(status, said, ((ERROR_KIND_METADATA, kind),))]

    with _Act() as act, pytest.raises(cls) as raised:
        act.read("GetFileSet", ASKED)

    assert type(raised.value) is cls and str(raised.value).count(said) == 1


HELD_ON_THE_WIRE = [
    ("a signed link", "see https://store.example.test/a?X-Amz-Signature=abc123", ()),
    ("a bearer", "Authorization: Bearer abc.def.ghi", ()),
    (
        "a trailer",
        "refused",
        (("nest-file-set-places", "https://store.example.test/a?sig=abc123"),),
    ),
]
"""Three things a call that ends may carry and the SDK must not pass on."""


@pytest.mark.parametrize(
    ("status", "cls"),
    [
        (grpc.StatusCode.UNAVAILABLE, ConnectionError),
        (grpc.StatusCode.INVALID_ARGUMENT, ControllerRefusalError),
        (grpc.StatusCode.INTERNAL, ControllerRefusalError),
        (grpc.StatusCode.PERMISSION_DENIED, RemoteAccessDeniedError),
        (grpc.StatusCode.NOT_FOUND, RemoteAccessDeniedError),
    ],
)
@pytest.mark.parametrize(("what", "details", "trailers"), HELD_ON_THE_WIRE)
def test_nothing_of_a_call_with_no_kind_reaches_the_error(
    refusing, status, cls, what, details, trailers
):
    """A call ends with no kind and with a signed link or a bearer in its message,
    or a signed link in a trailer. None of it is in the text, the representation or
    the traceback of the error, and the call that ended is not chained to it."""
    refusing.endings["GetFileSet"] = [(status, details, trailers)]

    with pytest.raises(cls) as raised, _Act() as act:
        act.read("GetFileSet", ASKED)

    error = raised.value
    for written in (str(error), repr(error), "".join(traceback.format_exception(error))):
        assert "store.example.test" not in written
        assert "abc.def.ghi" not in written
        assert "abc123" not in written
    assert (error.__context__, error.__cause__) == (None, None)
    assert status.name in str(error)


DATABASE_OFF = ((ERROR_KIND_METADATA, "database_unavailable"),)
FILE_SETS_OFF = ((ERROR_KIND_METADATA, "file_sets_unavailable"),)


@pytest.mark.parametrize(
    ("ending", "cls", "said"),
    [
        (
            (grpc.StatusCode.UNAVAILABLE, file_set_rpc.DATABASE_MESSAGE, DATABASE_OFF),
            DatabaseUnavailableError,
            file_set_rpc.DATABASE_MESSAGE,
        ),
        (
            (grpc.StatusCode.FAILED_PRECONDITION, "a set is asked for", FILE_SETS_OFF),
            ControllerRefusalError,
            "a set is asked for [file_sets_unavailable]",
        ),
    ],
)
def test_a_message_with_a_kind_the_sdk_has_no_row_for_comes_through(
    refusing, monkeypatch, ending, cls, said
):
    """The Controller names its kind in the trailer and the SDK has no row for that
    status and kind. The message of the Controller comes through with its own class,
    or with the class of a refusal, whose reason is the kind."""
    refusing.endings["PutFileSetPage"] = [ending]
    waits = waits_of(monkeypatch)

    with _Act() as act, pytest.raises(cls) as raised:
        file_set_calls.put_page(act, str(SET), b"{}")

    assert type(raised.value) is cls and str(raised.value) == said
    assert getattr(raised.value, "reason", None) in (None, "file_sets_unavailable")
    assert (len(asked(refusing, "PutFileSetPage")), waits) == (1, [])


def test_a_message_with_a_kind_no_controller_names_is_not_passed_on(refusing):
    """The trailer names a kind the Controller never sends. The message is not
    passed on, and the kind is not the reason of the error."""
    not_named = (
        grpc.StatusCode.FAILED_PRECONDITION,
        "see https://store.example.test/a?sig=abc123",
        ((ERROR_KIND_METADATA, "a_kind_of_no_controller"),),
    )
    refusing.endings["GetFileSet"] = [not_named]

    with pytest.raises(ControllerRefusalError) as raised, _Act() as act:
        act.read("GetFileSet", ASKED)

    error = raised.value
    assert (error.status, error.reason) == ("FAILED_PRECONDITION", None)
    assert str(error) == file_set_calls._UNNAMED.format(status="FAILED_PRECONDITION")
    assert "store.example.test" not in "".join(traceback.format_exception(error))


@pytest.mark.parametrize(
    ("status", "cls"),
    [
        (grpc.StatusCode.UNAVAILABLE, ConnectionError),
        (grpc.StatusCode.INVALID_ARGUMENT, ControllerRefusalError),
    ],
)
def test_nothing_of_a_listing_that_ended_badly_reaches_its_error(listing, status, cls):
    """The listing of Projects an act makes first is a call on file sets. When it
    ends with no kind, and a bearer or a signed link in its message, none of it is
    in the error, and the call that ended is not chained to it."""
    listing.endings["ListEligibleProjects"] = [
        (status, "Authorization: Bearer abc.def.ghi https://store.example.test/a?sig=abc123", ())
    ]

    with pytest.raises(cls) as raised, _Act():
        pass

    error = raised.value
    for written in (str(error), repr(error), "".join(traceback.format_exception(error))):
        assert "store.example.test" not in written
        assert "abc.def.ghi" not in written
        assert "abc123" not in written
    assert (error.__context__, error.__cause__) == (None, None)


@pytest.mark.parametrize(
    ("label", "named"),
    [
        ("names of a test", file_set_calls.NAMED_BY.format(label="names of a test")),
        ("a {label}", file_set_calls.NAMED_BY.format(label="a {label}")),
        ("", "with no name"),
    ],
)
def test_the_text_of_a_creation_whose_outcome_is_not_known_names_the_label(
    refusing, monkeypatch, label, named
):
    """Another sender may make a newer set in the same Project, so the text says
    which set to look for by the label the SDK asked for, or by its having no
    name."""
    refusing.endings["CreateFileSet"] = [LOST]

    with _Act() as act, pytest.raises(FileSetUnknownError) as raised:
        file_set_calls.create(act, label=label)

    said = file_set_calls.CREATED_OR_NOT.format(named=named)
    assert str(raised.value) == said
    assert label in said or named in said
    assert "a set that is new there " + named in said


@pytest.mark.parametrize(
    ("kind", "again"),
    [("rate_limited", True), (None, True), ("limit_waiting_runs", False), ("invalid", False)],
)
def test_a_read_is_sent_again_only_after_a_refusal_for_the_rate_or_with_no_kind(
    refusing, monkeypatch, kind, again
):
    """A read is sent again after a refusal for the rate of the Controller, with the
    status `RESOURCE_EXHAUSTED` and the kind `rate_limited`, and after one with no
    kind. A refusal with any other kind ends the call: the Controller says why, and
    sending the same call again changes nothing."""
    trailers = () if kind is None else ((ERROR_KIND_METADATA, kind),)
    refusing.endings["GetFileSet"] = [(grpc.StatusCode.RESOURCE_EXHAUSTED, "Refused.", trailers)]
    refusing.service.answers["get"] = view()
    waits = waits_of(monkeypatch)
    caught = None

    with _Act() as act:
        try:
            act.read("GetFileSet", ASKED)
        except Exception as error:  # noqa: BLE001 - what ends the call is not at issue
            caught = error

    if again:
        assert caught is None and len(waits) == 1
    else:
        assert type(caught) is ControllerRefusalError and waits == []
    assert len(asked(refusing, "GetFileSet")) == (2 if again else 1)


@pytest.mark.parametrize("marked", [0, 1])
def test_a_kind_no_row_of_the_sdk_names_ends_its_message_once(refusing, marked):
    """A kind the Controller names, with a status and a kind that no row names,
    gives a refusal whose reason is the kind. The Controller ends its message with
    the kind in brackets (`marked`) or without: the error names the kind once."""
    kind = "file_sets_unavailable"
    said = "This Controller has no database, so it takes no call on file sets."
    sent = f"{said} [{kind}]" if marked else said
    trailers = ((ERROR_KIND_METADATA, kind),)
    refusing.endings["GetFileSet"] = [(grpc.StatusCode.INTERNAL, sent, trailers)]

    with _Act() as act, pytest.raises(ControllerRefusalError) as raised:
        act.read("GetFileSet", ASKED)

    assert (raised.value.status, raised.value.reason, str(raised.value)) == (
        "INTERNAL",
        kind,
        f"{said} [{kind}]",
    )


def test_a_listing_always_refused_for_its_rate_raises_the_refusal_at_the_ninth_try(
    listing, monkeypatch
):
    """`ListEligibleProjects` is refused with the kind `rate_limited` on every try.
    As a call of `send` is, the listing is sent at most nine times in a row: then
    the refusal is raised, `ControllerRefusalError` with the message of the
    Controller and the kind as its reason, and no call on the file set is sent."""
    listing.endings["ListEligibleProjects"] = [RATE_LIMITED] * 9
    waits = waits_of(monkeypatch)

    with pytest.raises(ControllerRefusalError) as raised:
        nest.file_set(str(SET))

    error = raised.value
    said = ("RESOURCE_EXHAUSTED", TOO_MANY, "rate_limited")
    assert (type(error), error.status, error.message, error.reason) == (
        ControllerRefusalError,
        *said,
    )
    assert len(asked(listing, "ListEligibleProjects")) == 9
    assert len(waits) == 8 and listing.service.calls == []


def test_a_listing_always_refused_with_no_kind_raises_the_refusal_at_the_fourth_try(
    listing, monkeypatch
):
    """`ListEligibleProjects` is refused with `RESOURCE_EXHAUSTED` and no kind on
    every try. As a call of `send` is, the listing is sent at most four times: then
    the refusal is raised, with the text Nest writes as no kind came, and no call
    on the file set is sent."""
    listing.endings["ListEligibleProjects"] = [UNMARKED] * 4
    waits = waits_of(monkeypatch)

    with pytest.raises(ControllerRefusalError) as raised:
        nest.file_set(str(SET))

    error = raised.value
    assert (type(error), error.status, error.reason) == (
        ControllerRefusalError,
        "RESOURCE_EXHAUSTED",
        None,
    )
    assert error.message == file_set_calls._UNNAMED.format(status="RESOURCE_EXHAUSTED")
    assert len(asked(listing, "ListEligibleProjects")) == 4
    assert waits == [2, 4, 8] and listing.service.calls == []


LISTING_CHANGED = "The Nest session that began this act ended or changed; no Project is listed"


@pytest.mark.parametrize("then", [ANOTHER, None], ids=["another user", "no session"])
def test_a_listing_is_not_sent_when_the_sign_in_changed_before_it(listing, monkeypatch, then):
    """The session is A when the act begins and another one, or none, before the
    listing of the Projects is sent: the listing is not sent, and the error says
    why. No call on the file set is sent."""
    signed_in(monkeypatch, [A_SESSION, then])

    with pytest.raises(AuthenticationRequiredError) as raised:
        nest.file_set(str(SET))

    assert type(raised.value) is AuthenticationRequiredError
    assert str(raised.value) == LISTING_CHANGED
    assert (listing.requests, listing.service.calls) == ([], [])


@pytest.mark.parametrize("then", [ANOTHER, None], ids=["another user", "no session"])
def test_a_listing_made_again_is_not_sent_when_the_sign_in_changed_after_a_refusal(
    listing, monkeypatch, then
):
    """The listing is refused once for its rate, and the session is another one, or
    none, before it is sent again: nothing is sent then, and the error says why."""
    signed_in(monkeypatch, [A_SESSION, A_SESSION, then])
    listing.endings["ListEligibleProjects"] = [RATE_LIMITED] * 2

    with pytest.raises(AuthenticationRequiredError) as raised:
        nest.file_set(str(SET))

    assert type(raised.value) is AuthenticationRequiredError
    assert str(raised.value) == LISTING_CHANGED
    assert len(asked(listing, "ListEligibleProjects")) == 1
    assert listing.service.calls == []


def test_the_listing_is_sent_with_the_token_as_it_stands_then(listing, monkeypatch):
    """The token of the session was made new between the beginning of the act and
    the listing: the listing carries the token as it stands then."""
    anew = SimpleNamespace(access_token="a-token-made-again", user_id=PRINCIPAL)
    signed_in(monkeypatch, [A_SESSION, anew])
    listing.service.answers["get"] = view()

    nest.file_set(str(SET))

    assert listing.tokens == ["Bearer a-token-made-again"]
    assert len(asked(listing, "ListEligibleProjects")) == 1


def timed_call(act, clock, name, *, slow=0):
    """Stands in for the call `name` on the act and keeps each call: when it was sent
    and the seconds it was given. The call number `slow` (from 1) takes 9 seconds on
    the clock of the test, after it was sent."""
    real = getattr(act.stub, name)

    def send(request, timeout=None, metadata=None):
        clock.calls.append((clock.now, timeout))
        if len(clock.calls) == slow:
            clock.now += 9.0
        return real(request, timeout=timeout, metadata=metadata)

    setattr(act.stub, name, send)


def test_the_wait_after_a_slow_call_is_cut_to_what_is_left_to_the_end(refusing, monkeypatch):
    """The case of the review: 10 seconds are left when a call of an act with an end
    is sent. The call takes 9 seconds and is refused with no kind, and the SDK would
    wait 8 seconds. What is left is read again right before that wait: the wait is cut
    to the second that is left, and no call is sent after the end."""
    refusing.endings["GetFileSet"] = [UNMARKED] * 3
    clock = Clock()
    monkeypatch.setattr(file_set_calls, "_now", clock.read)
    monkeypatch.setattr(file_set_calls, "_sleep", clock.wait)

    with _Act() as act:
        act.end = 16.0
        timed_call(act, clock, "GetFileSet", slow=3)
        with pytest.raises(file_set_calls._Ended):
            act.send("GetFileSet", ASKED)

    assert clock.calls == [(0.0, 16.0), (2.0, 14.0), (6.0, 10.0)]
    assert clock.waits == [2, 4, 1]
    assert clock.now == 16.0
    assert len(asked(refusing)) == 3


def test_the_time_a_new_token_takes_is_taken_off_what_a_call_may_take(controller, monkeypatch):
    """The session is read again right before a call is sent, and making its token new
    takes 7 seconds. What is left is read after that, so the call gets only the 3
    seconds left to the end, not the 10 that were left before."""
    controller.service.answers["get"] = view()
    clock = Clock()
    monkeypatch.setattr(file_set_calls, "_now", clock.read)
    monkeypatch.setattr(file_set_calls, "_sleep", clock.wait)
    real = client.poll_metadata

    def refreshed(config, metadata, session):
        clock.now += 7.0
        return real(config, metadata, session)

    monkeypatch.setattr(client, "poll_metadata", refreshed)

    with _Act() as act:
        act.end = 10.0
        timed_call(act, clock, "GetFileSet")
        act.send("GetFileSet", ASKED)

    assert clock.calls == [(7.0, 3.0)]
    assert len(controller.service.calls) == 1


def test_no_call_is_sent_when_a_new_token_takes_all_the_time_left_to_the_end(
    controller, monkeypatch
):
    """The session is read again right before a call is sent, and making its token
    new takes all the 10 seconds left to the end. What is left is read after that,
    so the act ends there and the call is not sent."""
    controller.service.answers["get"] = view()
    clock = Clock()
    monkeypatch.setattr(file_set_calls, "_now", clock.read)
    monkeypatch.setattr(file_set_calls, "_sleep", clock.wait)
    real = client.poll_metadata

    def refreshed(config, metadata, session):
        clock.now += 10.0
        return real(config, metadata, session)

    monkeypatch.setattr(client, "poll_metadata", refreshed)

    with _Act() as act:
        act.end = 10.0
        timed_call(act, clock, "GetFileSet")
        with pytest.raises(file_set_calls._Ended):
            act.send("GetFileSet", ASKED)

    assert clock.calls == []
    assert len(controller.service.calls) == 0


NO_PROOF = "The answer of that read is no proof of what this call did."
NAMES_GONE_OR_NOT = " The state of a file set does not say whether its names are gone."
THE_TEXTS = [
    (
        file_set_calls.CREATED_OR_NOT.format(named=file_set_calls.NAMED_BY_NO_LABEL),
        ("with no name", "`nest.file_sets()`"),
    ),
    (
        file_set_calls.CREATED_OR_NOT.format(
            named=file_set_calls.NAMED_BY.format(label="inputs of a test")
        ),
        (
            "with the label inputs of a test",
            "another sender may have made a set with that label",
            "`nest.file_sets()`",
        ),
    ),
    (
        file_set_calls.PAGE_OR_NOT.format(file_set_id=str(SET)),
        (f"`nest.file_set({str(SET)!r})`", "its `pages` says"),
    ),
    (
        file_set_calls.KEPT_OR_NOT.format(file_set_id=str(SET)),
        (
            f"`nest.file_set({str(SET)!r})`",
            "its `kept` says",
            "Someone else may have changed it since",
        ),
    ),
    (
        file_set_calls.GONE_OR_NOT.format(file_set_id=str(SET), names=""),
        (f"`nest.file_set({str(SET)!r})`", "its state says whether the deletion was asked for"),
    ),
]


@pytest.mark.parametrize(("text", "sentences"), THE_TEXTS)
def test_a_text_for_an_outcome_that_is_not_known_names_a_read_and_says_it_is_no_proof(
    text, sentences
):
    """Each text names the read to look with, says that its answer is no proof of what
    the call did, and asks for no call to be made again."""
    for sentence in sentences:
        assert sentence in text, sentence
    # A text that names a read says that its answer is no proof; a text that names
    # no read says that too.
    assert (NO_PROOF in text) == ("`nest." in text)
    assert "again" not in text.lower()
    assert NAMES_GONE_OR_NOT not in text


def test_the_text_for_a_mark_whose_outcome_is_not_known_names_a_read():
    """The read of a file set now shows `kept`, but is no proof of the call's outcome."""
    text = file_set_calls.KEPT_OR_NOT.format(file_set_id=str(SET))

    assert f"`nest.file_set({str(SET)!r})`" in text
    assert NO_PROOF in text


@pytest.mark.parametrize("names", [False, True])
def test_the_text_of_a_deletion_whose_outcome_is_not_known_says_it_for_the_names(refusing, names):
    """With `remove_names`, the text says that the state of a file set does not say
    whether its names are gone; without it, the text has no such sentence."""
    refusing.endings["DeleteFileSet"] = [LOST]
    said = NAMES_GONE_OR_NOT if names else ""

    with _Act() as act, pytest.raises(FileSetUnknownError) as raised:
        file_set_calls.delete(act, str(SET), remove_names=names)

    assert str(raised.value) == file_set_calls.GONE_OR_NOT.format(file_set_id=str(SET), names=said)
    assert (NAMES_GONE_OR_NOT in str(raised.value)) is names


A_BEARER = "a-bearer-of-the-test"
A_SIGNED_LINK = "https://files.example.test/a?X-Amz-Signature=a-signature-of-the-test"
WITH_SECRETS = f"failed to connect to all addresses; bearer {A_BEARER} {A_SIGNED_LINK}"
THE_PHASES = [
    ("failed to connect to all addresses; SSL handshake failed", "the TLS handshake failed"),
    (
        "failed to connect to all addresses; socket closed",
        "the server accepted the connection, then closed it before the call was sent",
    ),
    ("failed to connect to all addresses; connection refused", "no connection could be opened"),
    ("failed to connect to all addresses", "no connection could be established"),
    ("SSL handshake failed", "a TLS error ended the connection"),
    ("socket closed", "the connection was closed"),
    ("connection timed out", "the connection timed out"),
    ("dns resolution failed", "the connection was lost"),
]


@pytest.mark.parametrize(("details", "phase"), THE_PHASES, ids=[p for _, p in THE_PHASES])
def test_a_lost_connection_is_told_with_the_words_of_its_phase(controller, details, phase):
    """gRPC's details say in which phase the connection failed. The error carries the
    words Nest writes for that phase and the name of the status; the details
    themselves never reach it."""
    with _Act() as act:
        error = _failed(Ended(grpc.StatusCode.UNAVAILABLE, details), act, 900.0)

    assert type(error) is ConnectionError
    assert f"): {phase} (UNAVAILABLE)." in str(error)
    assert "no details" not in str(error)
    assert "UNAVAILABLE" in str(error)


A_GATEWAY = "gateway.example.test:443"
THE_TLS_LINE = "a TLS error ended the connection (UNAVAILABLE)."


def test_the_text_of_a_lost_connection_is_the_one_of_the_hosted_profile(controller):
    """With the hosted connection profile, the first line names Cerulean-hosted Nest
    over verified TLS and the checks are those of the hosted path: the profile
    decides, whatever the address."""
    with _Act(nest_config.ClientConfig(tls=True, profile="hosted")) as act:
        error = _failed(Ended(grpc.StatusCode.UNAVAILABLE, "SSL handshake failed"), act, 900.0)
        first = str(error).split("\n")[0]

    assert first.startswith("Cannot connect to Cerulean-hosted Nest at ")
    assert first.endswith(f" over verified TLS: {THE_TLS_LINE}")
    assert "  - `nest auth status --check`" in str(error)
    # The ending of the hosted text, not the one of a private Controller.
    assert "To use another Controller, set NEST_CONTROLLER_ADDRESS" in str(error)
    assert "This address comes from NEST_CONTROLLER_ADDRESS." not in str(error)


def test_the_text_of_a_lost_connection_is_the_one_of_a_gateway_over_tls(controller, monkeypatch):
    """A name that is not the hosted profile but is a public gateway of a hosted
    deployment, with TLS on: the text is the hosted one, as a gateway serves
    verified TLS alone. Without TLS it would be the one of a private Controller."""
    deployment = nest_config.HostedDeployment(
        name="of the test", origins=(), tls_addresses=(A_GATEWAY,)
    )
    monkeypatch.setattr(nest_config, "HOSTED_DEPLOYMENTS", (deployment,))

    with _Act(nest_config.ClientConfig(address=A_GATEWAY, tls=True)) as act:
        error = _failed(Ended(grpc.StatusCode.UNAVAILABLE, "SSL handshake failed"), act, 900.0)

    first = str(error).split("\n")[0]
    assert first == (
        f"Cannot connect to Cerulean-hosted Nest (of the test) at {A_GATEWAY} over "
        f"verified TLS: {THE_TLS_LINE}"
    )
    assert "This address comes from NEST_CONTROLLER_ADDRESS." in str(error)


@pytest.mark.parametrize(("write", "args", "kwargs", "name", "said"), THE_WRITES)
def test_a_write_that_was_never_sent_raises_the_error_of_a_lost_connection(
    refusing, monkeypatch, write, args, kwargs, name, said
):
    """gRPC says no connection was made, so nothing of the write reached the
    Controller: the error is `ConnectionError`, not `FileSetUnknownError`."""
    refusing.endings[name] = [(grpc.StatusCode.UNAVAILABLE, WITH_SECRETS, ())]
    waits = waits_of(monkeypatch)

    with _Act() as act, pytest.raises(ConnectionError) as raised:
        write(act, *args, **kwargs)

    error = raised.value
    assert type(error) is ConnectionError and not isinstance(error, FileSetUnknownError)
    assert "so this call did not reach the Controller." in str(error)
    assert "): no connection could be established (UNAVAILABLE)." in str(error)
    assert (len(asked(refusing, name)), waits) == (1, [])


@pytest.mark.parametrize("change", [False, True], ids=["a read", "a write"])
def test_a_bearer_or_a_signed_link_in_the_details_of_a_lost_connection_reaches_no_error(
    refusing, change
):
    """The details of gRPC hold a bearer and a signed link: they are in no `str`, no
    `repr` and no traceback of the error, on a read and on a write."""
    lost = (grpc.StatusCode.UNAVAILABLE, WITH_SECRETS, ())
    refusing.endings["CreateFileSet" if change else "GetFileSet"] = [lost]
    refusing.service.answers["get"] = view()

    with _Act() as act, pytest.raises(ConnectionError) as raised:
        if change:
            file_set_calls.create(act)
        else:
            act.send("GetFileSet", ASKED)

    error = raised.value
    for text in (str(error), repr(error), "".join(traceback.format_exception(error))):
        assert A_BEARER not in text and A_SIGNED_LINK not in text
    assert ("did not reach the Controller" in str(error)) is change


THE_RAW = "bearer a-bearer-of-the-test"
UNCHAINED = [
    ("ListEligibleProjects", (grpc.StatusCode.INTERNAL, THE_RAW, ()), ControllerRefusalError),
    ("GetFileSet", (grpc.StatusCode.INTERNAL, THE_RAW, ()), ControllerRefusalError),
    (
        "GetFileSet",
        (grpc.StatusCode.NOT_FOUND, "gone", ((ERROR_KIND_METADATA, "not_found"),)),
        FileSetNotFoundError,
    ),
    ("GetFileSet", (grpc.StatusCode.UNAVAILABLE, "overloaded", ()), ConnectionError),
    ("CreateFileSet", (grpc.StatusCode.UNAVAILABLE, "overloaded", ()), FileSetUnknownError),
    (
        "CreateFileSet",
        (grpc.StatusCode.UNAVAILABLE, f"failed to connect to all addresses; {THE_RAW}", ()),
        ConnectionError,
    ),
]


@pytest.mark.parametrize(("name", "ending", "cls"), UNCHAINED)
def test_no_error_of_the_wire_is_the_context_of_an_error(listing, name, ending, cls):
    """An error the SDK raises for a call on file sets or for the listing of Projects
    holds nothing of the raw error: not as its context, not as its cause, and so in
    no traceback."""
    listing.endings[name] = [ending]
    listing.service.answers["get"] = view()

    with pytest.raises(cls) as raised:
        if name == "ListEligibleProjects":
            nest.file_set(str(SET))
        else:
            with _Act() as act:
                if name == "CreateFileSet":
                    file_set_calls.create(act)
                else:
                    act.send(name, ASKED)

    error = raised.value
    assert (error.__context__, error.__cause__) == (None, None)
    assert error.__suppress_context__ is False
    written = (str(error), repr(error), "".join(traceback.format_exception(error)))
    assert all(THE_RAW not in text for text in written)


@pytest.mark.parametrize(
    ("call", "given"), [(file_set_calls._id, "no ID"), (file_set_calls._list_after, "no ID")]
)
def test_the_error_of_a_field_over_its_bound_holds_no_error_of_parsing(call, given):
    """A field that is no UUID raises `ValueError` outside the block that handled the
    error of the parsing, so that error is not its context."""
    with pytest.raises(ValueError) as raised:
        call(given)

    error = raised.value
    assert (error.__context__, error.__cause__) == (None, None)
    assert "badly formed" not in "".join(traceback.format_exception(error))


THE_CANARIES = (
    "https://store.example.test/a?sig=abc123",
    "a-bearer-of-the-test",
    "a-job-of-the-test",
)
OUTSIDE_THE_LIST = [
    (grpc.StatusCode.DEADLINE_EXCEEDED, "session_unavailable", RpcTimeoutError),
    (grpc.StatusCode.UNAUTHENTICATED, "ssh_error", AuthenticationRequiredError),
]


@pytest.mark.parametrize(("status", "kind", "cls"), OUTSIDE_THE_LIST)
@pytest.mark.parametrize("change", [False, True], ids=["a read", "a write"])
def test_the_hint_of_a_sign_in_or_a_timeout_carries_nothing_of_the_wire(
    refusing, change, status, kind, cls
):
    """A call ends `UNAUTHENTICATED` or `DEADLINE_EXCEEDED` with a kind outside
    `CONTROLLER_KINDS`, a signed link and a bearer in its details, and a trailer
    more. A read gets the hint Nest writes for that status, a write that came to
    its deadline its error of an outcome not known, and a write that was refused
    the same hint; none of them carries anything of the wire."""
    said = f"{THE_CANARIES[0]} bearer {THE_CANARIES[1]}"
    trailers = ((ERROR_KIND_METADATA, kind), (client.JOB_ID_METADATA, THE_CANARIES[2]))
    if change and status is grpc.StatusCode.DEADLINE_EXCEEDED:
        # A write that came to its deadline has an outcome that is not known.
        cls = FileSetUnknownError
    refusing.endings["CreateFileSet" if change else "GetFileSet"] = [(status, said, trailers)]
    refusing.service.answers["get"] = view()

    with _Act() as act, pytest.raises(cls) as raised:
        if change:
            file_set_calls.create(act)
        else:
            act.read("GetFileSet", ASKED)

    error = raised.value
    assert type(error) is cls
    for text in (str(error), repr(error), "".join(traceback.format_exception(error))):
        for canary in THE_CANARIES:
            assert canary not in text, canary


@pytest.mark.parametrize("kind", [kind for _, kind, _ in OUTSIDE_THE_LIST])
def test_a_kind_outside_the_list_is_one_of_the_infrastructure_errors(kind):
    """Why the kinds of `OUTSIDE_THE_LIST` were chosen: `client._controller_error`
    answers a kind of the infrastructure errors with the raw message before it looks
    at the status, so such a kind is the one that could carry the wire into a hint."""
    assert kind in INFRASTRUCTURE_ERRORS
    assert kind not in file_set_calls.CONTROLLER_KINDS


@pytest.mark.parametrize(("status", "kind", "cls"), OUTSIDE_THE_LIST)
def test_the_hint_of_a_sign_in_or_a_timeout_on_the_listing_carries_nothing_of_the_wire(
    listing, status, kind, cls
):
    """The call that lists the Projects ends `UNAUTHENTICATED` or `DEADLINE_EXCEEDED`
    with a kind outside `CONTROLLER_KINDS`, a signed link and a bearer in its
    details, and a trailer more. Its error is the hint Nest writes for that status,
    and nothing of the wire is in it."""
    listing.endings["ListEligibleProjects"] = [
        (
            status,
            f"{THE_CANARIES[0]} bearer {THE_CANARIES[1]}",
            ((ERROR_KIND_METADATA, kind), (client.JOB_ID_METADATA, THE_CANARIES[2])),
        )
    ]

    with pytest.raises(cls) as raised:
        nest.file_set(str(SET))

    error = raised.value
    assert type(error) is cls
    for text in (str(error), repr(error), "".join(traceback.format_exception(error))):
        for canary in THE_CANARIES:
            assert canary not in text, canary


def deadlines(act, name, given):
    """Stands in for the call `name` on the act and keeps the deadline each of its
    calls was given."""
    real = getattr(act.stub, name)

    def send(request, timeout=None, metadata=None):
        given.append(timeout)
        return real(request, timeout=timeout, metadata=metadata)

    setattr(act.stub, name, send)


READS = [
    (file_set_calls.get, (str(SET),), "GetFileSet"),
    (file_set_calls.list, (), "ListFileSets"),
    (file_set_calls.days, (), "GetProjectFileDays"),
]
THE_READS = (
    (lambda: nest.file_set(str(SET)), "GetFileSet"),
    (nest.file_sets, "ListFileSets"),
    (nest.project_file_days, "GetProjectFileDays"),
)


THE_TIMEOUT_END = (
    "did not reply to {call} within 30 seconds. That request submits nothing, so it is "
    "safe to try again."
)
"""The end of the text of a timeout: the name of the call comes before it."""


@pytest.mark.parametrize(("call", "name"), THE_READS)
def test_the_timeout_of_a_read_names_its_call(refusing, call, name):
    """A read that came to its deadline says which call did not answer, in the
    words `rpc_context` names a call with, and that it is safe to try again."""
    refusing.endings[name] = [(grpc.StatusCode.DEADLINE_EXCEEDED, "Deadline Exceeded", ())]

    with pytest.raises(RpcTimeoutError) as raised:
        call()

    address = os.environ["NEST_CONTROLLER_ADDRESS"]
    assert str(raised.value) == (
        f"Nest Controller at {address} "
        + THE_TIMEOUT_END.format(call=f"the file set call ({name})")
    )


def test_the_timeout_of_the_listing_of_projects_names_its_call(listing):
    """The call that lists the Projects before a call on file sets came to its
    deadline: its error says which call did not answer, as a read does."""
    listing.endings["ListEligibleProjects"] = [
        (grpc.StatusCode.DEADLINE_EXCEEDED, "Deadline Exceeded", ())
    ]

    with pytest.raises(RpcTimeoutError) as raised:
        nest.file_set(str(SET))

    address = os.environ["NEST_CONTROLLER_ADDRESS"]
    assert str(raised.value) == (
        f"Nest Controller at {address} "
        + THE_TIMEOUT_END.format(call="the Project listing (ListEligibleProjects)")
    )


@pytest.mark.parametrize(("read", "args", "name"), READS)
def test_a_read_waits_30_seconds_at_most_for_one_call(refusing, read, args, name):
    """With the `rpc_timeout` by default, which is longer, one call that reads is
    given 30 seconds."""
    refusing.service.answers["get"] = view()
    refusing.service.answers["list"] = []
    refusing.service.answers["held_bytes"] = 0
    refusing.service.answers["days"] = 7
    given = []

    with _Act() as act:
        deadlines(act, name, given)
        read(act, *args)

    assert given == [30.0]


@pytest.mark.parametrize(("seconds", "waited"), [(None, 30), ("7", 7), ("600", 30)])
@pytest.mark.parametrize(("call", "name"), THE_READS)
def test_the_deadline_of_a_read_is_30_seconds_or_the_one_of_the_config(
    refusing, monkeypatch, call, name, seconds, waited
):
    """A read waits 30 seconds for one call, or the seconds of `NEST_RPC_TIMEOUT`
    when those are shorter. The error of the deadline names that number."""
    if seconds is not None:
        monkeypatch.setenv("NEST_RPC_TIMEOUT", seconds)
    refusing.service.answers["list"] = []
    refusing.service.answers["held_bytes"] = 0
    for called in ("GetFileSet", "ListFileSets", "GetProjectFileDays"):
        refusing.endings[called] = [DEADLINE]

    with pytest.raises(RpcTimeoutError) as raised:
        call()

    assert type(raised.value) is RpcTimeoutError
    assert f"did not reply to the file set call ({name}) within {waited} seconds" in str(
        raised.value
    )
    assert len(asked(refusing, name)) == 1


CHANGES_NOT_SENT = [
    (file_set_calls.create, (), {"label": "a\nb"}, "A label has no control character."),
    (file_set_calls.create, (), {"label": "a\x7fb"}, "A label has no control character."),
    (
        file_set_calls.create,
        (),
        {"label": "x" * (LABEL_CHARACTERS + 1)},
        "A label has at most 200 characters.",
    ),
    (file_set_calls.create, (), {"label": None}, "A label has at most 200 characters."),
    (
        file_set_calls.put_page,
        (str(SET), b"x" * (PAGE_BYTES + 1)),
        {},
        "A page of the manifest is over 1048576 bytes.",
    ),
    (
        file_set_calls.put_page,
        (str(SET), "text"),
        {},
        "A page of the manifest is over 1048576 bytes.",
    ),
    (
        file_set_calls.upload_links,
        (str(SET), 1_000),
        {},
        "The number of a page is a whole number from 0 to 999.",
    ),
    (
        file_set_calls.download_links,
        (str(SET), 0),
        {"after": -1},
        "after is the place of a file in the file set, from 0.",
    ),
    (file_set_calls.set_kept, (str(SET), 1), {}, "kept is True or False."),
    (file_set_calls.delete, ("no ID",), {}, "file_set_id is not a valid UUID"),
    (file_set_calls.delete, (str(SET),), {"remove_names": "yes"}, "remove_names is True or False."),
]


@pytest.mark.parametrize(("call", "args", "kwargs", "said"), CHANGES_NOT_SENT)
def test_a_field_of_a_call_that_changes_over_its_bound_sends_nothing(
    refusing, call, args, kwargs, said
):
    with _Act() as act, pytest.raises(ValueError) as raised:
        call(act, *args, **kwargs)

    assert str(raised.value) == said
    assert (refusing.requests, refusing.service.calls) == ([], [])


LOST = (grpc.StatusCode.UNAVAILABLE, "overloaded", ())
BUSY = (grpc.StatusCode.UNAVAILABLE, BUSY_SAID, ((ERROR_KIND_METADATA, "busy"),))
DEADLINE = (grpc.StatusCode.DEADLINE_EXCEEDED, "Deadline Exceeded", ())
SEALED = execution_pb2.SealFileSetRequest(file_set_id=str(SET), manifest_sha256="a" * 64)
A_HASH = "a" * 64


def seal_clock(monkeypatch):
    """The clock of a seal as a test moves it: no real second passes."""
    clock = Clock()
    monkeypatch.setattr(file_set_calls, "_now", clock.read)
    monkeypatch.setattr(file_set_calls, "_sleep", clock.wait)
    return clock


def timed(act, clock):
    """Stands in for the call of a seal on the act and keeps the deadline it was
    given: a call that ends with a deadline took the seconds it was given."""
    real = act.stub.SealFileSet

    def send(request, timeout=None, metadata=None):
        clock.sent_at.append(timeout)
        clock.calls.append((clock.now, timeout))
        try:
            return real(request, timeout=timeout, metadata=metadata)
        except grpc.RpcError as exc:
            if cast(grpc.Call, exc).code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                clock.now += timeout
            raise

    act.stub.SealFileSet = send


@pytest.mark.parametrize("kept", [False, True])
def test_a_seal_sends_the_set_the_hash_and_the_mark_with_a_deadline_of_300_seconds(
    refusing, monkeypatch, kept
):
    refusing.service.answers["seal"] = view()
    clock = seal_clock(monkeypatch)
    wanted = execution_pb2.SealFileSetRequest(
        file_set_id=str(SET), manifest_sha256=A_HASH, kept=kept
    )

    with _Act() as act:
        timed(act, clock)
        found = file_set_calls.seal(act, str(SET), A_HASH, kept=kept)

    assert found == a_set()
    assert (clock.sent_at, clock.waits) == ([300.0], [])
    assert refusing.requests == [("SealFileSet", wanted)]
    assert refusing.service.calls == [
        ("seal", (PRINCIPAL, SET, A_HASH), {"limits": LIMITS, "kept": kept})
    ]


@pytest.mark.parametrize(
    ("endings", "waits"),
    [
        ([LOST], [2]),
        ([DEADLINE], [2]),
        ([BUSY], [2]),
        ([LOST, BUSY, DEADLINE, BUSY], [2, 4, 8, 16]),
    ],
)
def test_the_same_seal_is_asked_again_after_a_lost_answer_a_deadline_and_a_busy_gate(
    refusing, monkeypatch, endings, waits
):
    refusing.endings["SealFileSet"] = endings
    refusing.service.answers["seal"] = view()
    clock = seal_clock(monkeypatch)

    with _Act() as act:
        timed(act, clock)
        found = file_set_calls.seal(act, str(SET), A_HASH)

    assert found == a_set()
    sent = asked(refusing, "SealFileSet")
    assert len(sent) == len(endings) + 1
    assert all(request == SEALED for request in sent)
    assert clock.waits == waits


def test_a_call_of_an_act_with_an_end_is_not_sent_when_its_wait_would_pass_it(
    controller, monkeypatch
):
    """An act that has an end sends no call when the wait for a place in the rate
    is as long as what is left: the wait is cut to what is left, and the error
    that says the act ended is raised for the caller of the act."""
    controller.service.answers["get"] = view()
    clock = Clock()
    monkeypatch.setattr(file_set_calls, "_now", clock.read)
    monkeypatch.setattr(file_set_calls, "_sleep", clock.wait)

    with _Act() as act:
        for _ in range(file_set_calls.PACE_BURST):
            act.send("GetFileSet", ASKED)
        act.end = 3.0
        with pytest.raises(file_set_calls._Ended):
            act.send("GetFileSet", ASKED)

    assert (clock.waits, clock.now) == ([3], 3.0)
    assert len(controller.service.calls) == file_set_calls.PACE_BURST


def test_the_wait_for_a_place_in_the_rate_and_the_waits_of_a_seal_stay_in_its_time(
    refusing, monkeypatch
):
    """The rate of the process is full when the seal begins, so its first call
    waits for a place; then calls end with their deadline. The last call is sent
    before the 20 minutes end, and its deadline ends with them."""
    refusing.service.answers["get"] = view()
    refusing.endings["SealFileSet"] = [DEADLINE] * 4
    clock = seal_clock(monkeypatch)

    with _Act() as act:
        for _ in range(file_set_calls.PACE_BURST):
            act.send("GetFileSet", ASKED)
        timed(act, clock)
        with pytest.raises(FileSetStateError):
            file_set_calls.seal(act, str(SET), A_HASH)

    assert clock.calls == [(5, 300.0), (307, 300.0), (611, 300.0), (919, 281.0)]
    assert clock.waits == [5, 2, 4, 8]
    assert clock.now == file_set_calls.SEAL_PATIENCE


def test_a_wait_the_controller_asks_for_inside_a_seal_stays_in_its_20_minutes(
    refusing, monkeypatch
):
    """A refusal with the kind `rate_limited` and a `retry-after` of 300 seconds,
    again and again: each wait is cut to what is left of the 20 minutes, and no
    call is sent, and none ends, after them."""
    long_wait = (
        RATE_LIMITED[0],
        TOO_MANY,
        ((ERROR_KIND_METADATA, "rate_limited"), ("retry-after", "300")),
    )
    refusing.endings["SealFileSet"] = [long_wait] * 9
    clock = seal_clock(monkeypatch)

    with _Act() as act:
        timed(act, clock)
        with pytest.raises(FileSetStateError):
            file_set_calls.seal(act, str(SET), A_HASH)

    end = file_set_calls.SEAL_PATIENCE
    assert 2 <= len(clock.calls) <= 4
    assert all(at <= end and at + given <= end for at, given in clock.calls)
    assert 300 <= clock.waits[0] <= 450
    assert clock.now == end


def test_no_call_of_a_seal_ends_after_its_20_minutes(refusing, monkeypatch):
    """The case of the review: three calls end with their deadline, then a refusal
    with no kind is answered at 914 seconds and the SDK waits 2 seconds for it. The
    call sent after that wait gets only what is left then, not the 286 seconds that
    were left before it."""
    refusing.endings["SealFileSet"] = [DEADLINE] * 3 + [UNMARKED, DEADLINE]
    clock = seal_clock(monkeypatch)

    with _Act() as act:
        timed(act, clock)
        with pytest.raises(FileSetStateError) as raised:
            file_set_calls.seal(act, str(SET), A_HASH)

    assert clock.calls == [(0, 300.0), (302, 300.0), (606, 300.0), (914, 286.0), (916, 284.0)]
    assert clock.waits == [2, 4, 8, 2]
    assert clock.now == file_set_calls.SEAL_PATIENCE
    assert all(at + given <= clock.now for at, given in clock.calls)
    assert str(raised.value) == file_set_calls.SEAL_UNSURE.format(file_set_id=str(SET))


def test_an_act_goes_on_after_its_seal_ended(controller, monkeypatch):
    """The end of a seal binds the calls of the seal alone. A call made later in the
    same act, after the 20 minutes of the seal, is sent as any call is."""
    controller.service.answers["get"] = view()
    controller.service.answers["seal"] = view()
    clock = Clock()
    monkeypatch.setattr(file_set_calls, "_now", clock.read)
    monkeypatch.setattr(file_set_calls, "_sleep", clock.wait)

    with _Act() as act:
        file_set_calls.seal(act, str(SET), A_HASH)
        clock.now += file_set_calls.SEAL_PATIENCE + 1
        found = file_set_calls.get(act, str(SET))

    assert found == a_set()
    assert act.end is None
    assert [name for name, _, _ in controller.service.calls] == ["seal", "get"]


def test_no_answer_to_the_same_seal_in_20_minutes_raises_the_error(refusing, monkeypatch):
    refusing.endings["SealFileSet"] = [DEADLINE] * 9
    clock = seal_clock(monkeypatch)

    with _Act() as act:
        timed(act, clock)
        with pytest.raises(FileSetStateError) as raised:
            file_set_calls.seal(act, str(SET), A_HASH)

    # Four calls with a deadline, each given what is left of the 20 minutes.
    assert clock.sent_at == [300.0, 300.0, 300.0, 286.0]
    assert clock.waits == [2, 4, 8]
    assert clock.now == 1200
    assert len(asked(refusing, "SealFileSet")) == 4
    assert str(raised.value) == file_set_calls.SEAL_UNSURE.format(file_set_id=str(SET))


def test_no_answer_to_the_same_seal_from_a_busy_gate_in_20_minutes_raises_the_error(
    refusing, monkeypatch
):
    refusing.endings["SealFileSet"] = [BUSY] * 60
    clock = seal_clock(monkeypatch)

    with _Act() as act:
        timed(act, clock)
        with pytest.raises(FileSetStateError):
            file_set_calls.seal(act, str(SET), A_HASH)

    # 2, 4, 8 and 16 seconds, then 30 seconds each time: 39 more waits make 20 minutes.
    assert len(clock.waits) == 43
    assert clock.waits[:5] == [2, 4, 8, 16, 30]
    assert (clock.now, len(asked(refusing, "SealFileSet"))) == (1200, 43)


def test_the_error_after_20_minutes_says_what_may_be_and_how_to_look_and_to_go_on():
    text = file_set_calls.SEAL_UNSURE.format(file_set_id=str(SET))

    assert "may still be sealed" in text
    assert f"`nest.file_set({str(SET)!r})`" in text
    assert f"`nest files upload DIR --resume {SET}`" in text
    assert text == text.format(file_set_id=str(SET))
    for word in ("grpc", "http", "nest-", "s3", "bucket", "arn:", "://"):
        assert word not in text.lower(), word
    assert (file_set_calls.SEAL_PATIENCE, file_set_calls.SEAL_DEADLINE) == (1200.0, 300.0)


ONLY_A_KIND = [
    (grpc.StatusCode.FAILED_PRECONDITION, 1, "file_sets_unavailable"),
    (grpc.StatusCode.INVALID_ARGUMENT, 1, "manifest"),
    (grpc.StatusCode.INVALID_ARGUMENT, 1, "file_too_large"),
    (grpc.StatusCode.RESOURCE_EXHAUSTED, 9, "rate_limited"),
]


@pytest.mark.parametrize(("status", "sent", "kind"), ONLY_A_KIND)
def test_a_refusal_whose_message_ends_with_no_reason_takes_its_kind_as_reason(
    refusing, monkeypatch, status, sent, kind
):
    """The Controller names the kind in its trailer alone. A refusal the SDK has
    no row for keeps its class, and that kind is the reason of the error."""
    said = "The page sent is over what a file set takes."
    refusing.endings["PutFileSetPage"] = [(status, said, ((ERROR_KIND_METADATA, kind),))] * sent
    waits = waits_of(monkeypatch)
    page = execution_pb2.PutFileSetPageRequest(file_set_id=str(SET), data=b"{}")

    with _Act() as act:
        error = refused(act, "PutFileSetPage", page)

    assert type(error) is ControllerRefusalError
    assert (error.status, error.message, error.reason) == (status.name, said, kind)
    assert str(error) == f"{said} [{kind}]"
    assert len(waits) == sent - 1
    assert len(asked(refusing, "PutFileSetPage")) == sent


def test_a_seal_the_controller_refuses_is_not_asked_again(refusing, monkeypatch):
    refused_state = (
        grpc.StatusCode.FAILED_PRECONDITION,
        STATE_PAGE,
        ((ERROR_KIND_METADATA, "state"),),
    )
    refusing.endings["SealFileSet"] = [refused_state]
    clock = seal_clock(monkeypatch)

    with _Act() as act, pytest.raises(FileSetStateError) as raised:
        file_set_calls.seal(act, str(SET), A_HASH)

    assert str(raised.value) == STATE_PAGE
    assert (len(asked(refusing, "SealFileSet")), clock.waits) == (1, [])


@pytest.mark.parametrize(
    ("args", "kwargs", "said"),
    [
        ((str(SET), "A" * 64), {}, "The hash of a manifest is 64 lowercase hex letters."),
        ((str(SET), "a" * 63), {}, "The hash of a manifest is 64 lowercase hex letters."),
        (("no ID", "a" * 64), {}, "file_set_id is not a valid UUID"),
        ((str(SET), "a" * 64), {"kept": 1}, "kept is True or False."),
    ],
)
def test_a_field_of_a_seal_over_its_bound_sends_nothing(refusing, args, kwargs, said):
    with _Act() as act, pytest.raises(ValueError) as raised:
        file_set_calls.seal(act, *args, **kwargs)

    assert str(raised.value) == said
    assert (refusing.requests, refusing.service.calls) == ([], [])


THE_NAMES = ("file_set", "file_sets", "project_file_days")


def test_nest_exports_the_three_names_a_user_calls_on_file_sets():
    for name in THE_NAMES:
        assert name in nest.__all__
        assert getattr(nest, name) is getattr(file_set_calls, name)
    assert "file_set_calls" not in nest.__all__


def test_file_set_names_the_project_of_the_call_and_answers_the_set(refusing):
    refusing.service.answers["get"] = view()

    found = nest.file_set(str(SET))

    assert found == a_set()
    assert refusing.requests == [
        ("GetFileSet", execution_pb2.GetFileSetRequest(file_set_id=str(SET)))
    ]
    assert refusing.service.calls == [("get", (PRINCIPAL, str(SET)), {})]


def test_file_sets_names_the_project_of_the_call_and_answers_the_page(refusing):
    refusing.service.answers["list"] = sets(2)
    refusing.service.answers["held_bytes"] = 4096
    project = UUID(os.environ["NEST_PROJECT_ID"])

    found = nest.file_sets()

    assert found.held_bytes == 4096
    assert [set_.file_set_id for set_ in found.file_sets] == [str(SET), str(UUID(int=SET.int + 1))]
    assert refusing.requests == [("ListFileSets", execution_pb2.ListFileSetsRequest())]
    assert refusing.service.calls == [
        ("list", (PRINCIPAL, project), {"after": None}),
        ("held_bytes", (PRINCIPAL, project), {}),
    ]


def test_file_sets_names_the_set_before_the_page_it_asks_for(refusing):
    refusing.service.answers["list"] = []
    later = str(UUID(int=SET.int + 1))

    found = nest.file_sets(after=later)

    assert (found.file_sets, found.held_bytes) == ((), None)
    assert refusing.requests == [("ListFileSets", execution_pb2.ListFileSetsRequest(after=later))]


def test_project_file_days_names_the_project_of_the_call_and_answers_the_days(refusing):
    refusing.service.answers["days"] = 7
    project = UUID(os.environ["NEST_PROJECT_ID"])

    found = nest.project_file_days()

    assert found == file_set_calls.ProjectFileDays(7, True)
    assert refusing.requests == [("GetProjectFileDays", execution_pb2.GetProjectFileDaysRequest())]
    assert refusing.service.calls == [("days", (PRINCIPAL, project), {})]


class Kept:
    """A channel of a test: it notes that it was closed and gives the rest to the
    channel it holds."""

    def __init__(self, channel):
        self.channel = channel
        self.closed = 0

    def close(self):
        self.closed += 1
        self.channel.close()

    def __getattr__(self, name):
        return getattr(self.channel, name)


def test_a_call_of_each_name_opens_one_channel_and_closes_it(refusing, monkeypatch):
    refusing.service.answers["get"] = view()
    refusing.service.answers["list"] = []
    refusing.service.answers["days"] = None
    refusing.service.answers["held_bytes"] = 0
    opened = []
    real = client._channel
    monkeypatch.setattr(
        client, "_channel", lambda config: opened.append(Kept(real(config))) or opened[-1]
    )

    nest.file_set(str(SET))
    nest.file_sets()
    nest.project_file_days()

    assert len(opened) == 3
    assert [channel.closed for channel in opened] == [1, 1, 1]
    assert [name for name, _ in refusing.requests] == [
        "GetFileSet",
        "ListFileSets",
        "GetProjectFileDays",
    ]


def test_a_name_with_a_field_over_its_bound_sends_nothing_and_opens_no_channel(
    refusing, monkeypatch
):
    opened = []
    monkeypatch.setattr(client, "_channel", lambda config: opened.append(config))

    with pytest.raises(ValueError):
        nest.file_set("no ID")
    with pytest.raises(ValueError):
        nest.file_sets(after="no ID")

    assert (opened, refusing.requests) == ([], [])
