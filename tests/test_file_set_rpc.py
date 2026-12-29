"""The calls of the file sets on gRPC (#527, PRs 4b-1a and 4b-1b), no server, no database.

`ExecutionService` is called as the tests of its other calls do, with a stand-in of the
context of gRPC, a stand-in of the access check and a stand-in of the service
(`file_set_service_standin.py`). What a call answers on the wire, and what it gives the
service, is read here; the rights and the acts themselves are tested against the database
in `tests/test_file_set_access.py`, in CI only.
"""

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from uuid import UUID

import grpc
import psycopg
import pytest
from file_set_service_standin import FileSetServiceStandIn
from test_controller import controller_at_free_port

from nest import file_set_rpc
from nest.authz import FileSetService, FileSetView, Principal
from nest.authz.execution import ExecutionAccess, ServicePrincipalCall, UnauthenticatedError
from nest.authz.file_sets import FileRecord, MissingFile
from nest.authz.policy import Decision
from nest.authz.service import AccessDeniedError
from nest.authz.workload import (
    HPC_AUTHORITY_REASON,
    ServiceCaller,
    ServiceDeniedError,
)
from nest.config import DEFAULT_GRPC_MAX_MESSAGE_BYTES
from nest.controller import ExecutionService
from nest.db import (
    DatabaseError,
    FileLimits,
    FileSetHashError,
    FileSetLimitError,
    FileSetNotFoundError,
    FileSetStateError,
)
from nest.db.file_sets import LIST_ROWS, Page
from nest.errors import ERROR_KIND_METADATA
from nest.file_objects import (
    FileSetBusyError,
    FileSetFilesError,
    FileSetStoreUnavailableError,
    FileSetTooLargeError,
    Link,
)
from nest.file_set_rpc import (
    AFTER_MESSAGE,
    AUTHENTICATION_OFF,
    COUNT_METADATA,
    DATABASE_MESSAGE,
    FAILED_MESSAGE,
    FILE_SETS_UNAVAILABLE,
    FILE_STORE,
    FILE_STORE_OFF,
    MANIFEST_MESSAGE,
    NO_DATABASE,
    NUMBER_MESSAGE,
    PLACES_METADATA,
    START_AGAIN_METADATA,
    STORE_OFF_MESSAGE,
    FileSetRpc,
)
from nest.manifest import PAGE_FILES, SET_PAGES, InvalidManifest
from nest.proto import execution_pb2

USER = UUID("00000000-0000-4000-8000-000000000001")
PROJECT = UUID("00000000-0000-4000-8000-000000000002")
SET = UUID("00000000-0000-4000-8000-000000000003")
PROJECT_METADATA = (("x-nest-project-id", str(PROJECT)),)
MARKER = "marker-of-a-test-527"
PRINCIPAL = Principal(USER, "cli", frozenset({"jobs:run"}))
LIMITS = FileLimits(project_bytes=10**9, retention_days=30)
REFUSED = AccessDeniedError("file_set.create", Decision(False, "scope"))


class _Aborted(Exception):
    """What a context raises when a call aborts, as the context of gRPC does."""


class _Context:
    """The parts of a gRPC context that a call of a file set reads and writes."""

    def __init__(self, metadata=PROJECT_METADATA):
        self._metadata = tuple(metadata)
        self.trailers = ()
        self.status = None
        self._details = None

    def invocation_metadata(self):
        return self._metadata

    def set_trailing_metadata(self, trailers):
        self.trailers = tuple(trailers)

    def abort(self, code, details):
        self.status, self._details = code, details
        raise _Aborted

    def code(self):
        return self.status

    def details(self):
        return self._details


class _Access:
    """The parts of the access check that a call of a file set uses: who calls, and
    the Project read from the metadata as the check reads it."""

    project_of = staticmethod(ExecutionAccess.project_of)

    def __init__(self, caller=PRINCIPAL):
        self.caller = caller
        self.asked = []

    def authenticate(self, metadata, rpc):
        self.asked.append(rpc)
        if isinstance(self.caller, Exception):
            raise self.caller
        return self.caller

    def refuse_service(self, caller, rpc, metadata):
        raise ServiceDeniedError("run.read", "noninteractive_auth_unavailable")


def call(name, request, *, metadata=PROJECT_METADATA, service=None, caller=PRINCIPAL):
    """`ExecutionService.<name>(request)` on the stand-in of the service. Answers the
    message, `None` when the call aborted, with the context and the stand-in."""
    context = _Context(metadata)
    stand_in = FileSetServiceStandIn() if service is None else service
    servicer = ExecutionService(
        access=cast(ExecutionAccess, _Access(caller)),
        file_sets=FileSetRpc(cast(FileSetService, stand_in), LIMITS),
    )
    try:
        answer = getattr(servicer, name)(request, context)
    except _Aborted:
        answer = None
    return answer, context, stand_in


def _links_request(ident):
    return execution_pb2.GetFileSetUploadLinksRequest(file_set_id=ident, number=0)


def _missing_request(ident):
    return execution_pb2.GetFileSetMissingFilesRequest(file_set_id=ident, number=0)


def view(*, label="faces of the test"):
    """A file set as the service answers it."""
    return FileSetView(
        SET, PROJECT, "inputs", "uploading", 0, 0, 0, 0, datetime(2026, 12, 1, tzinfo=UTC), label
    )


def test_create_hands_the_project_the_kind_the_label_and_the_limits_to_the_service():
    service = FileSetServiceStandIn()
    service.answers["create"] = view(label=MARKER)
    request = execution_pb2.CreateFileSetRequest(kind="inputs", label=MARKER)

    answer, context, service = call("CreateFileSet", request, service=service)

    assert context.status is None
    assert service.calls == [
        ("create", (PRINCIPAL, PROJECT, "inputs"), {"limits": LIMITS, "label": MARKER})
    ]
    assert answer == execution_pb2.FileSet(
        file_set_id=str(SET),
        project_id=str(PROJECT),
        kind="inputs",
        state="uploading",
        created_at="2026-12-01T00:00:00+00:00",
        label=MARKER,
    )


def test_a_file_set_is_answered_with_no_label_when_the_caller_may_not_read_it():
    service = FileSetServiceStandIn()
    service.answers["create"] = view(label=None)

    answer, context, _ = call(
        "CreateFileSet", execution_pb2.CreateFileSetRequest(kind="inputs"), service=service
    )

    assert context.status is None
    assert answer.HasField("label") is False


@pytest.mark.parametrize(
    "error, status, kind",
    [
        (
            FileSetNotFoundError("No Project with that ID that is not deleted"),
            "NOT_FOUND",
            "not_found",
        ),
        (REFUSED, "PERMISSION_DENIED", "scope"),
        (FileSetLimitError("sets"), "FAILED_PRECONDITION", "sets"),
    ],
)
def test_a_refusal_of_the_service_ends_the_call_with_its_status_and_reason(error, status, kind):
    service = FileSetServiceStandIn()
    service.raises["create"] = error
    request = execution_pb2.CreateFileSetRequest(kind="inputs")

    answer, context, _ = call("CreateFileSet", request, service=service)

    assert answer is None
    assert context.status == getattr(grpc.StatusCode, status)
    assert context.details() == str(error)
    assert context.trailers == ((ERROR_KIND_METADATA, kind),)


@pytest.mark.parametrize("kind", ["artifacts", "", "INPUTS"])
def test_only_a_file_set_of_inputs_is_made_and_nothing_is_asked_of_the_service(kind):
    answer, context, service = call("CreateFileSet", execution_pb2.CreateFileSetRequest(kind=kind))

    assert (answer, context.status) == (None, grpc.StatusCode.INVALID_ARGUMENT)
    assert context.details() == (
        "Only a file set of inputs is made through a caller: a file set of artifacts is made "
        "by the Controller for a run"
    )
    assert service.calls == []


@pytest.mark.parametrize("length, refused", [(200, False), (201, True)])
def test_a_label_holds_at_most_200_characters(length, refused):
    service = FileSetServiceStandIn()
    service.answers["create"] = view()
    request = execution_pb2.CreateFileSetRequest(kind="inputs", label="x" * length)

    answer, context, service = call("CreateFileSet", request, service=service)

    if refused:
        assert (answer, context.status) == (None, grpc.StatusCode.INVALID_ARGUMENT)
        assert context.details() == "A label has at most 200 characters"
        assert service.calls == []
    else:
        assert (answer is not None, context.status) == (True, None)
        assert service.calls[0][2] == {"limits": LIMITS, "label": "x" * 200}


@pytest.mark.parametrize("label", ["a\x00b", "a\nb", "a\x1bb"], ids=["NUL", "newline", "ESC"])
def test_a_label_with_a_control_character_is_refused_before_the_service_is_asked(label):
    """The set is that of a path in a manifest. The label is refused here with a
    sentence of its own: asked later, the database would refuse a NUL as an error."""
    service = FileSetServiceStandIn()
    request = execution_pb2.CreateFileSetRequest(kind="inputs", label=label)

    answer, context, service = call("CreateFileSet", request, service=service)

    assert (answer, context.status) == (None, grpc.StatusCode.INVALID_ARGUMENT)
    assert context.details() == "A label has no control character."
    assert service.calls == []


@pytest.mark.parametrize(
    "metadata, message",
    [
        ((), "Name the Project to run in with NEST_PROJECT_ID (x-nest-project-id metadata)"),
        (
            PROJECT_METADATA * 2,
            "Name the Project to run in with NEST_PROJECT_ID (x-nest-project-id metadata)",
        ),
        ((("x-nest-project-id", "not-an-id"),), "NEST_PROJECT_ID is not a valid Project ID"),
    ],
)
def test_the_project_is_named_once_in_the_metadata_before_the_service_is_asked(metadata, message):
    answer, context, service = call(
        "CreateFileSet", execution_pb2.CreateFileSetRequest(kind="inputs"), metadata=metadata
    )

    assert (answer, context.status) == (None, grpc.StatusCode.INVALID_ARGUMENT)
    assert context.details() == message
    assert service.calls == []


def test_a_database_that_does_not_answer_ends_the_call_with_no_text_of_the_database():
    service = FileSetServiceStandIn()
    service.raises["create"] = DatabaseError("SELECT " + MARKER)
    request = execution_pb2.CreateFileSetRequest(kind="inputs")

    answer, context, _ = call("CreateFileSet", request, service=service)

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.UNAVAILABLE,
        DATABASE_MESSAGE,
    )
    assert context.trailers == ((ERROR_KIND_METADATA, "database_unavailable"),)


def test_a_controller_with_the_file_store_off_makes_no_file_set():
    service = FileSetServiceStandIn(objects=None)
    request = execution_pb2.CreateFileSetRequest(kind="inputs")

    answer, context, service = call("CreateFileSet", request, service=service)

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.UNAVAILABLE,
        STORE_OFF_MESSAGE,
    )
    assert context.trailers == ((ERROR_KIND_METADATA, FILE_STORE_OFF),)
    assert service.calls == []


def test_get_answers_the_file_set_as_the_caller_may_see_it():
    service = FileSetServiceStandIn()
    service.answers["get"] = view(label=None)
    request = execution_pb2.GetFileSetRequest(file_set_id=str(SET))

    answer, context, service = call("GetFileSet", request, metadata=(), service=service)

    assert context.status is None
    assert service.calls == [("get", (PRINCIPAL, str(SET)), {})]
    assert (answer.file_set_id, answer.project_id) == (str(SET), str(PROJECT))
    assert answer.HasField("label") is False


@pytest.mark.parametrize(
    "error, status, kind",
    [
        (FileSetNotFoundError("No file set with that ID"), "NOT_FOUND", "not_found"),
        (REFUSED, "PERMISSION_DENIED", "scope"),
    ],
)
def test_get_ends_on_a_refusal_of_the_service_with_its_status_and_reason(error, status, kind):
    service = FileSetServiceStandIn()
    service.raises["get"] = error
    request = execution_pb2.GetFileSetRequest(file_set_id=str(SET))

    answer, context, _ = call("GetFileSet", request, service=service)

    assert answer is None
    assert context.status == getattr(grpc.StatusCode, status)
    assert context.details() == str(error)
    assert context.trailers == ((ERROR_KIND_METADATA, kind),)


def test_an_id_that_is_not_a_uuid_ends_get_before_the_service_is_asked():
    answer, context, service = call(
        "GetFileSet", execution_pb2.GetFileSetRequest(file_set_id=MARKER)
    )

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.INVALID_ARGUMENT,
        "file_set_id is not a valid UUID",
    )
    assert service.calls == []


CALLS = [
    (
        "CreateFileSet",
        "create",
        lambda: execution_pb2.CreateFileSetRequest(kind="inputs", label=MARKER),
    ),
    ("GetFileSet", "get", lambda: execution_pb2.GetFileSetRequest(file_set_id=str(SET))),
    (
        "PutFileSetPage",
        "put_page",
        lambda: execution_pb2.PutFileSetPageRequest(file_set_id=str(SET), data=b"p"),
    ),
    ("GetFileSetUploadLinks", "upload_links", lambda: _links_request(str(SET))),
    ("GetFileSetMissingFiles", "missing", lambda: _missing_request(str(SET))),
    ("ListFileSets", "list", lambda: _list_request()),
    ("GetFileSetPages", "pages", lambda: _pages_request()),
    ("GetFileSetFiles", "manifest_page", lambda: _files_request()),
    ("GetFileSetDownloadLinks", "download_links", lambda: _download_request()),
    ("SetFileSetKept", "set_kept", lambda: _kept_request(True)),
    ("GetProjectFileDays", "days", lambda: execution_pb2.GetProjectFileDaysRequest()),
    ("DeleteFileSet", "request_deletion", lambda: _delete_request()),
    (
        "SealFileSet",
        "seal",
        lambda: execution_pb2.SealFileSetRequest(file_set_id=str(SET), manifest_sha256="a" * 64),
    ),
]
"""The thirteen calls of a sender: the name of the call, the act of the service it runs and a
request of it that reaches the service."""


@pytest.mark.parametrize("name, act, make", CALLS)
def test_a_call_with_no_session_ends_before_the_service_is_asked(name, act, make):
    answer, context, service = call(name, make(), caller=UnauthenticatedError("missing_token"))

    assert (answer, context.status) == (None, grpc.StatusCode.UNAUTHENTICATED)
    assert context.details() == (
        "This Controller needs a Nest session: run `nest login`, or set NEST_AUTH_URL so the "
        "SDK can sign in"
    )
    assert service.calls == []


@pytest.mark.parametrize("name, act, make", CALLS)
def test_a_service_principal_is_refused_before_the_service_is_asked(name, act, make):
    caller = ServicePrincipalCall(cast(ServiceCaller, SimpleNamespace(service_principal_id=USER)))

    answer, context, service = call(name, make(), caller=caller)

    assert (answer, context.status) == (None, grpc.StatusCode.PERMISSION_DENIED)
    assert context.trailers == ((ERROR_KIND_METADATA, HPC_AUTHORITY_REASON),)
    assert service.calls == []


@pytest.mark.parametrize("name, act, make", CALLS)
@pytest.mark.parametrize(
    "database, sentence",
    [(False, NO_DATABASE), (True, AUTHENTICATION_OFF)],
    ids=["no database", "authentication off"],
)
def test_a_controller_with_no_database_or_with_authentication_off_takes_no_call(
    name, act, make, database, sentence
):
    """The check stands in the handler of the call, before any part of the request
    is read: no service is asked in either setup."""
    context = _Context(PROJECT_METADATA)
    stand_in = FileSetServiceStandIn()
    servicer = ExecutionService(
        access=None if database else cast(ExecutionAccess, _Access()),
        file_sets=FileSetRpc(cast(FileSetService, stand_in), LIMITS) if database else None,
    )

    with pytest.raises(_Aborted):
        getattr(servicer, name)(make(), context)

    assert (context.status, context.details()) == (grpc.StatusCode.FAILED_PRECONDITION, sentence)
    assert context.trailers == ((ERROR_KIND_METADATA, FILE_SETS_UNAVAILABLE),)
    assert stand_in.calls == []


def test_a_controller_started_with_no_database_refuses_every_call_on_the_wire():
    """A real Controller, started as the tests that need no database start it. Every
    call of `CALLS` is refused through gRPC: its status, its message and its kind
    reach the client."""
    with controller_at_free_port(NEST_CONTROLLER_AUTH="none") as (_, stub, _):
        for name, act, make in CALLS:
            with pytest.raises(grpc.RpcError) as caught:
                getattr(stub, name)(make(), timeout=10)

            # `pytest.raises` says no more than `RpcError`; a call has these three.
            error = cast(grpc.Call, caught.value)
            assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
            assert error.details() == NO_DATABASE
            assert dict(error.trailing_metadata()) == {ERROR_KIND_METADATA: FILE_SETS_UNAVAILABLE}


# The calls that ask the file store once the service has the right and the state of the
# file set. `CreateFileSet` is refused before the service when the store is off, and
# never asks the store otherwise. The six others raise `FileSetStoreUnavailableError`
# from the store itself, here through the stand-in of the service.
STORE_ACTS = (
    "put_page",
    "upload_links",
    "missing",
    "manifest_page",
    "download_links",
    "seal",
)
STORE_CALLS = [row for row in CALLS if row[1] in STORE_ACTS]
assert [row[1] for row in STORE_CALLS] == list(STORE_ACTS)
NO_STORE = "no file store is set for this Controller"


@pytest.mark.parametrize("name, act, make", STORE_CALLS)
def test_a_call_that_needs_the_store_answers_file_store_off_where_the_store_is_off(name, act, make):
    """The Commander ruled: the kind `file_store_off`, and the SDK says to ask the
    operator. The service raises its error of the store that is off; neither its text
    nor the text of the call before it is given."""
    service = FileSetServiceStandIn(objects=None)
    service.raises[act] = FileSetStoreUnavailableError(f"{NO_STORE} {MARKER}")
    # `GetFileSetFiles` reads the pages of the manifest before the store is asked.
    service.answers["pages"] = [page()]

    answer, context, service = call(name, make(), service=service)

    assert (answer, context.status) == (None, grpc.StatusCode.UNAVAILABLE)
    assert context.details() == STORE_OFF_MESSAGE
    assert MARKER not in context.details()
    assert context.trailers == ((ERROR_KIND_METADATA, FILE_STORE_OFF),)
    assert service.calls[-1][0] == act


@pytest.mark.parametrize("name, act, make", STORE_CALLS)
def test_a_call_that_needs_the_store_answers_file_store_when_the_store_does_not_answer(
    name, act, make
):
    """A store that is set and cannot be reached keeps the kind `file_store` and
    "unavailable, try again": the caller can ask again, and the text of the store is
    not given."""
    service = FileSetServiceStandIn()
    service.raises[act] = FileSetStoreUnavailableError(f"HTTP 503 {MARKER}")
    service.answers["pages"] = [page()]

    answer, context, service = call(name, make(), service=service)

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.UNAVAILABLE,
        "unavailable, try again",
    )
    assert context.trailers == ((ERROR_KIND_METADATA, FILE_STORE),)
    assert service.calls[-1][0] == act


class _Kept(logging.Handler):
    """A handler that keeps every record it gets, on the logger of Nest itself."""

    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def test_no_line_of_the_log_holds_what_the_call_took_or_answered(caplog):
    """Each call of a sender answers with the marker in what it took or answered, ends on
    an error of the store whose text holds the marker, and is refused."""
    answers = {
        "create": view(label=MARKER),
        "get": view(label=MARKER),
        "put_page": view(label=MARKER),
        "upload_links": links(2),
        "missing": [MissingFile(0, MARKER, 1, "0" * 64)],
        "seal": view(label=MARKER),
        "list": [view(label=MARKER)],
        "pages": [page(MARKER)],
        "manifest_page": [FileRecord(0, MARKER, 1, "0" * 64)],
        "download_links": links(2),
        "set_kept": view(label=MARKER),
        "days": 7,
        "request_deletion": view(label=MARKER),
    }
    # The page refused is the case to watch: the text of the service names the file.
    failures = {
        "put_page": InvalidManifest(f"The size of the file {MARKER} is not a number."),
        "seal": FileSetStoreUnavailableError(f"HTTP 503 of {MARKER}"),
    }
    ends = []
    logger, kept = logging.getLogger("nest"), _Kept()
    logger.addHandler(kept)
    try:
        with caplog.at_level(logging.INFO, logger="nest"):
            for name, act, make in CALLS:
                service = FileSetServiceStandIn()
                service.answers[act] = answers[act]
                service.answers["held_bytes"] = 0
                service.answers["pages"] = [page()]
                answered, _, _ = call(name, make(), service=service)
                service.raises[act] = failures.get(
                    act, FileSetStoreUnavailableError(f"HTTP 503 of {MARKER}")
                )
                _, context, _ = call(name, make(), service=service)
                service.raises[act] = REFUSED
                refused, refused_context, _ = call(name, make(), service=service)
                ends.append((answered is not None, context.status, refused_context.status))
    finally:
        logger.removeHandler(kept)

    unavailable, refused = grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.PERMISSION_DENIED
    assert ends == [
        (True, unavailable if act != "put_page" else grpc.StatusCode.INVALID_ARGUMENT, refused)
        for _, act, _ in CALLS
    ]
    assert kept.records, "the calls write lines of the log"
    named = [record.getMessage() for record in kept.records if MARKER in record.getMessage()]
    assert named == []


ANSWERS = {
    "create": lambda: view(label=MARKER),
    "get": lambda: view(label=MARKER),
    "put_page": lambda: view(label=MARKER),
    "upload_links": lambda: links(2),
    "missing": lambda: [MissingFile(0, MARKER, 1, "0" * 64)],
    "seal": lambda: view(label=MARKER),
    "list": lambda: [view(label=MARKER)],
    "pages": lambda: [page(MARKER)],
    "manifest_page": lambda: [FileRecord(0, MARKER, 1, "0" * 64)],
    "download_links": lambda: links(2),
    "set_kept": lambda: view(label=MARKER),
    "days": lambda: 7,
    "request_deletion": lambda: view(label=MARKER),
}
"""What the service answers to each act, with the marker in it."""


def _held(caplog, name, make, service):
    """Makes the call with every record of the loggers of Nest kept as it would be
    written, traceback included. Answers the call and every line that was written."""
    logger, kept = logging.getLogger("nest"), _Kept()
    logger.addHandler(kept)
    try:
        with caplog.at_level(logging.DEBUG, logger="nest"):
            answer, context, _ = call(name, make(), service=service)
    finally:
        logger.removeHandler(kept)
    return answer, context, [kept.format(record) for record in kept.records]


@pytest.mark.parametrize("name, act, make", CALLS)
def test_an_unexpected_error_of_the_service_ends_the_call_with_one_fixed_sentence(
    name, act, make, caplog
):
    """An error outside those a call ends on by itself: the answer is one fixed
    sentence, and the log has the type of the error. Neither holds the text of the
    error, in a message or in a traceback; here the text holds a link with the marker."""
    service = FileSetServiceStandIn()
    service.raises[act] = RuntimeError(f"https://store.invalid/{MARKER}?sig={MARKER}")
    # The records of a page are read after the pages of the manifest.
    service.answers.setdefault("pages", [page()])

    answer, context, written = _held(caplog, name, make, service)

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.INTERNAL,
        FAILED_MESSAGE,
    )
    assert context.trailers == ()
    assert any("error=RuntimeError" in line for line in written), written
    assert [line for line in written if MARKER in line] == []
    assert [line for line in caplog.text.splitlines() if MARKER in line] == []


@pytest.mark.parametrize("name, act, make", CALLS)
def test_an_error_made_while_the_answer_is_built_ends_the_call_the_same_way(
    name, act, make, monkeypatch, caplog
):
    """The same when the service answers and the answer cannot be built."""
    service = FileSetServiceStandIn()
    service.answers[act] = ANSWERS[act]()
    # The list asks for the bytes the file sets hold with its first page, and the
    # records of a page are read after the pages of the manifest.
    service.answers["held_bytes"] = 0
    service.answers.setdefault("pages", [page()])

    def breaking(*arguments):
        raise RuntimeError(f"a key of the object store: {MARKER}")

    for name_of_the_builder in (
        "_answer",
        "_cut",
        "_files",
        "_fill",
        "_record",
        "_listed",
        "_hashes",
        "_records",
        "_days",
    ):
        monkeypatch.setattr(file_set_rpc, name_of_the_builder, breaking)
    answer, context, written = _held(caplog, name, make, service)

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.INTERNAL,
        FAILED_MESSAGE,
    )
    assert any("error=RuntimeError" in line for line in written), written
    assert [line for line in written if MARKER in line] == []
    assert [line for line in caplog.text.splitlines() if MARKER in line] == []


# PutFileSetPage ---------------------------------------------------------------------------

PAGE = b"page of the test"
PAGE_MESSAGE = "A page of the manifest is over 1048576 bytes."


def test_put_page_hands_the_page_and_the_limits_to_the_service():
    service = FileSetServiceStandIn()
    service.answers["put_page"] = view()
    request = execution_pb2.PutFileSetPageRequest(file_set_id=str(SET), data=PAGE)

    answer, context, service = call("PutFileSetPage", request, service=service)

    assert context.status is None
    assert service.calls == [("put_page", (PRINCIPAL, SET, PAGE), {"limits": LIMITS})]
    assert (answer.file_set_id, answer.state, answer.pages) == (str(SET), "uploading", 0)
    assert answer.label == "faces of the test"


def test_a_page_over_one_mib_is_refused_before_the_service_is_asked():
    service = FileSetServiceStandIn()
    request = execution_pb2.PutFileSetPageRequest(file_set_id=str(SET), data=b"x" * 2**20 + b"x")

    answer, context, service = call("PutFileSetPage", request, service=service)

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.INVALID_ARGUMENT,
        PAGE_MESSAGE,
    )
    assert context.trailers == ((ERROR_KIND_METADATA, "manifest"),)
    assert service.calls == []


def test_an_id_that_is_not_a_uuid_ends_put_page_before_the_service_is_asked():
    service = FileSetServiceStandIn()
    service.answers["put_page"] = view()
    request = execution_pb2.PutFileSetPageRequest(file_set_id="not an ID", data=PAGE)

    answer, context, service = call("PutFileSetPage", request, service=service)

    assert (answer, context.status) == (None, grpc.StatusCode.INVALID_ARGUMENT)
    assert service.calls == []


@pytest.mark.parametrize(
    "error, status, kind, text",
    [
        (FileSetNotFoundError("No file set with that ID"), "NOT_FOUND", "not_found", None),
        (REFUSED, "PERMISSION_DENIED", "scope", None),
        (
            FileSetStateError("A file set that is ready takes no page"),
            "FAILED_PRECONDITION",
            "state",
            None,
        ),
        (FileSetLimitError("limit"), "FAILED_PRECONDITION", "limit", None),
        (
            InvalidManifest(f"The size of the file {MARKER} is not a number of bytes."),
            "INVALID_ARGUMENT",
            "manifest",
            MANIFEST_MESSAGE,
        ),
        (FileSetTooLargeError(), "INVALID_ARGUMENT", "file_too_large", None),
        (
            FileSetStoreUnavailableError(f"HTTP 503 {MARKER}"),
            "UNAVAILABLE",
            "file_store",
            "unavailable, try again",
        ),
    ],
)
def test_put_page_ends_on_an_error_of_the_service_with_its_status_and_kind(
    error, status, kind, text
):
    """The text is the one of the service, or a fixed one where that of the service names
    a file, a bucket or a link."""
    service = FileSetServiceStandIn()
    service.raises["put_page"] = error
    request = execution_pb2.PutFileSetPageRequest(file_set_id=str(SET), data=PAGE)

    answer, context, _ = call("PutFileSetPage", request, service=service)

    assert answer is None
    assert context.status == getattr(grpc.StatusCode, status)
    assert context.details() == (str(error) if text is None else text)
    assert MARKER not in context.details()
    assert context.trailers == ((ERROR_KIND_METADATA, kind),)


# GetFileSetUploadLinks ---------------------------------------------------------------------

URL = "https://store.invalid/link?signature=" + MARKER


def links(count: int) -> list[Link]:
    """`count` links of a page, at the places 0 to `count - 1`, with a marker in each."""
    return [
        Link(place, f"folder/{MARKER}-{place}", 100 + place, "0" * 64, URL, {"x-amz-tag": MARKER})
        for place in range(count)
    ]


def test_upload_links_hands_the_set_and_the_page_to_the_service_and_answers_the_links():
    service = FileSetServiceStandIn()
    service.answers["upload_links"] = links(2)
    request = execution_pb2.GetFileSetUploadLinksRequest(file_set_id=str(SET), number=3)

    answer, context, service = call("GetFileSetUploadLinks", request, service=service)

    assert context.status is None
    assert service.calls == [("upload_links", (PRINCIPAL, SET, 3), {})]
    assert not answer.HasField("next_after")
    assert [
        (link.place, link.path, link.size, link.sha256, link.headers) for link in answer.links
    ] == [
        (0, f"folder/{MARKER}-0", 100, "0" * 64, {"x-amz-tag": MARKER}),
        (1, f"folder/{MARKER}-1", 101, "0" * 64, {"x-amz-tag": MARKER}),
    ]


def test_upload_links_after_a_place_is_not_given_and_no_link_is_made_twice():
    service = FileSetServiceStandIn()
    service.answers["upload_links"] = links(4)
    request = execution_pb2.GetFileSetUploadLinksRequest(file_set_id=str(SET), number=0, after=2)

    answer, _, _ = call("GetFileSetUploadLinks", request, service=service)

    assert [link.place for link in answer.links] == [2, 3]
    assert not answer.HasField("next_after")


@pytest.mark.parametrize("number, after", [(-1, 0), (1000, 0), (0, -1)])
def test_a_number_or_a_place_outside_its_range_ends_links_before_the_service_is_asked(
    number, after
):
    service = FileSetServiceStandIn()
    service.answers["upload_links"] = links(1)
    request = execution_pb2.GetFileSetUploadLinksRequest(
        file_set_id=str(SET), number=number, after=after
    )

    answer, context, service = call("GetFileSetUploadLinks", request, service=service)

    assert (answer, context.status) == (None, grpc.StatusCode.INVALID_ARGUMENT)
    assert context.trailers == ()
    assert service.calls == []


def _size(count: int) -> int:
    """The size of an answer of `count` links of the test, as gRPC encodes it. The
    links are not at the place 0: a field that is 0 is not encoded."""
    piece = execution_pb2.FileSetLinks()
    for link in links(count + 1)[1:]:
        made = piece.links.add(
            place=link.place, path=link.path, size=link.size, sha256=link.sha256, url=link.url
        )
        made.headers.update(link.headers)
    return piece.ByteSize()


def test_the_links_of_a_page_are_answered_in_pieces_that_stay_under_the_bound(monkeypatch):
    """The bound is made small here, so that a piece holds two links. On a store the cut
    comes at `ANSWER_BYTES` only: every link of a page fits in one answer there."""
    monkeypatch.setattr(file_set_rpc, "ANSWER_BYTES", _size(2) + 1)
    service = FileSetServiceStandIn()
    service.answers["upload_links"] = links(5)
    pieces, after = [], 0

    while after is not None:
        request = execution_pb2.GetFileSetUploadLinksRequest(
            file_set_id=str(SET), number=0, after=after
        )
        answer, context, _ = call("GetFileSetUploadLinks", request, service=service)
        assert context.status is None
        pieces.append([link.place for link in answer.links])
        after = answer.next_after if answer.HasField("next_after") else None

    assert pieces == [[0, 1], [2, 3], [4]]
    assert service.calls == [("upload_links", (PRINCIPAL, SET, 0), {})] * 3


def _pieces(service) -> list[list[int]]:
    """The places of the links of every piece of one page, as a caller asks for
    them one after the other."""
    pieces, after = [], 0
    while after is not None:
        request = execution_pb2.GetFileSetUploadLinksRequest(
            file_set_id=str(SET), number=0, after=after
        )
        answer, context, _ = call("GetFileSetUploadLinks", request, service=service)
        assert context.status is None
        pieces.append([link.place for link in answer.links])
        after = answer.next_after if answer.HasField("next_after") else None
    return pieces


def test_the_sizes_of_the_single_links_add_up_to_the_size_of_the_whole_answer():
    """What each link adds to an answer, counted alone, is what it costs in the
    list: their sum is the size of the whole answer. So the answer is never
    measured as a whole while it grows, which took time that grew with the
    square of the number of its links."""
    answer = execution_pb2.FileSetLinks()
    used = 0
    for link in links(1000):
        used += file_set_rpc._link_added(answer, link)

    assert used == answer.ByteSize()
    assert len(answer.links) == 1000
    assert answer.links[999].path == f"folder/{MARKER}-999"


def _first(count: int) -> int:
    """The size of an answer of the first `count` links of the test, the one at
    the place 0 among them, as gRPC encodes it."""
    piece = execution_pb2.FileSetLinks()
    for link in links(count):
        made = piece.links.add(
            place=link.place, path=link.path, size=link.size, sha256=link.sha256, url=link.url
        )
        made.headers.update(link.headers)
    return piece.ByteSize()


@pytest.mark.parametrize(
    "bound, pieces",
    [
        (_first(3) - 1, [[0, 1], [2, 3], [4]]),
        (_first(3), [[0, 1, 2], [3, 4]]),
        (_first(3) + 1, [[0, 1, 2], [3, 4]]),
    ],
)
def test_the_cut_comes_where_the_whole_answer_goes_over_the_bound(monkeypatch, bound, pieces):
    """The sizes of the single links are added up, where the size of the whole
    answer was measured after each link. The cut is the same: a byte under the
    size of the first three links cuts after two, and a byte more does not."""
    monkeypatch.setattr(file_set_rpc, "ANSWER_BYTES", bound)
    service = FileSetServiceStandIn()
    service.answers["upload_links"] = links(5)

    assert _pieces(service) == pieces


@pytest.mark.parametrize(
    "error, status, kind, text",
    [
        (FileSetNotFoundError("No file set with that ID"), "NOT_FOUND", "not_found", None),
        (REFUSED, "PERMISSION_DENIED", "scope", None),
        (
            FileSetStateError("A file set that is ready is given no upload link"),
            "FAILED_PRECONDITION",
            "state",
            None,
        ),
        (
            FileSetStoreUnavailableError(f"HTTP 503 of {MARKER}"),
            "UNAVAILABLE",
            "file_store",
            "unavailable, try again",
        ),
    ],
)
def test_upload_links_ends_on_an_error_of_the_service_with_its_status_and_kind(
    error, status, kind, text
):
    """The store that did not answer answers the ruled words: neither the name of the
    bucket nor the text of the service is given. A Controller with the store off is
    read in the tests of the calls that need the store, by `objects`."""
    service = FileSetServiceStandIn()
    service.raises["upload_links"] = error
    request = execution_pb2.GetFileSetUploadLinksRequest(file_set_id=str(SET), number=0)

    answer, context, _ = call("GetFileSetUploadLinks", request, service=service)

    assert answer is None
    assert context.status == getattr(grpc.StatusCode, status)
    assert context.details() == (str(error) if text is None else text)
    assert MARKER not in context.details()
    assert context.trailers == ((ERROR_KIND_METADATA, kind),)


def test_a_link_is_given_even_when_it_is_alone_over_the_bound(monkeypatch):
    """The rest is asked for by a place that moves on: a link that is alone over the
    bound is given too, or a caller would ask for the same piece without end."""
    monkeypatch.setattr(file_set_rpc, "ANSWER_BYTES", 1)
    service = FileSetServiceStandIn()
    service.answers["upload_links"] = links(1)
    request = execution_pb2.GetFileSetUploadLinksRequest(file_set_id=str(SET), number=0)

    answer, context, _ = call("GetFileSetUploadLinks", request, service=service)

    assert (context.status, [link.place for link in answer.links]) == (None, [0])
    assert not answer.HasField("next_after")


# GetFileSetMissingFiles ---------------------------------------------------------------------


def test_missing_hands_the_set_and_the_page_to_the_service_and_answers_the_files():
    service = FileSetServiceStandIn()
    service.answers["missing"] = [
        MissingFile(0, f"folder/{MARKER}", 10, "1" * 64),
        MissingFile(3, "b", 0, "2" * 64),
    ]
    request = execution_pb2.GetFileSetMissingFilesRequest(file_set_id=str(SET), number=7)

    answer, context, service = call("GetFileSetMissingFiles", request, service=service)

    assert context.status is None
    assert service.calls == [("missing", (PRINCIPAL, SET, 7), {})]
    assert [(file.place, file.path, file.size, file.sha256) for file in answer.files] == [
        (0, f"folder/{MARKER}", 10, "1" * 64),
        (3, "b", 0, "2" * 64),
    ]


def test_missing_answers_no_file_when_the_store_holds_every_file_of_the_page():
    service = FileSetServiceStandIn()
    service.answers["missing"] = []
    request = execution_pb2.GetFileSetMissingFilesRequest(file_set_id=str(SET), number=0)

    answer, context, _ = call("GetFileSetMissingFiles", request, service=service)

    assert (context.status, len(answer.files)) == (None, 0)


@pytest.mark.parametrize("number", [-1, 1000])
def test_a_number_of_a_page_outside_its_range_ends_missing_before_the_service_is_asked(number):
    service = FileSetServiceStandIn()
    request = execution_pb2.GetFileSetMissingFilesRequest(file_set_id=str(SET), number=number)

    answer, context, service = call("GetFileSetMissingFiles", request, service=service)

    assert (answer, context.status) == (None, grpc.StatusCode.INVALID_ARGUMENT)
    assert service.calls == []


@pytest.mark.parametrize(
    "error, status, kind",
    [
        (FileSetNotFoundError("No file set with that ID"), "NOT_FOUND", "not_found"),
        (REFUSED, "PERMISSION_DENIED", "scope"),
        (
            FileSetStateError("A file set that is ready lists no missing file"),
            "FAILED_PRECONDITION",
            "state",
        ),
    ],
)
def test_missing_ends_on_an_error_of_the_service_with_its_status_and_kind(error, status, kind):
    service = FileSetServiceStandIn()
    service.raises["missing"] = error
    request = execution_pb2.GetFileSetMissingFilesRequest(file_set_id=str(SET), number=0)

    answer, context, _ = call("GetFileSetMissingFiles", request, service=service)

    assert (answer, context.status) == (None, getattr(grpc.StatusCode, status))
    assert context.trailers == ((ERROR_KIND_METADATA, kind),)


# ListFileSets -------------------------------------------------------------------------------

OTHER = UUID("00000000-0000-4000-8000-000000000004")
LIST_MESSAGE = "after is the file_set_id of the last file set of the page before."


def _list_request(after=""):
    return execution_pb2.ListFileSetsRequest(after=after)


def sets(count, *, label=""):
    """`count` file sets of the Project, newest first, with a label of at most 200
    characters."""
    return [
        FileSetView(
            UUID(int=SET.int + number),
            PROJECT,
            "inputs",
            "uploading",
            0,
            0,
            0,
            0,
            datetime(2026, 12, 1, tzinfo=UTC),
            label,
        )
        for number in range(count)
    ]


def test_list_hands_the_project_and_the_page_before_to_the_service_and_answers_the_bytes():
    service = FileSetServiceStandIn()
    service.answers["list"] = sets(2, label=MARKER)
    service.answers["held_bytes"] = 4096

    answer, context, service = call("ListFileSets", _list_request(), service=service)

    assert context.status is None
    assert service.calls == [
        ("list", (PRINCIPAL, PROJECT), {"after": None}),
        ("held_bytes", (PRINCIPAL, PROJECT), {}),
    ]
    assert [found.file_set_id for found in answer.file_sets] == [str(found.id) for found in sets(2)]
    assert [found.label for found in answer.file_sets] == [MARKER, MARKER]
    assert (answer.HasField("next_after"), answer.held_bytes) == (False, 4096)


def test_list_hands_the_page_after_to_the_service_and_answers_no_bytes():
    service = FileSetServiceStandIn()
    service.answers["list"] = []

    answer, context, service = call("ListFileSets", _list_request(str(OTHER)), service=service)

    assert (context.status, service.calls) == (
        None,
        [("list", (PRINCIPAL, PROJECT), {"after": OTHER})],
    )
    assert (len(answer.file_sets), answer.HasField("next_after")) == (0, False)
    assert answer.HasField("held_bytes") is False


@pytest.mark.parametrize("after", [MARKER, "0000000g-000b-400c-800d-00000000000e", "0" * 36])
def test_an_after_that_is_not_a_uuid_ends_the_list_before_the_service_is_asked(after):
    answer, context, service = call("ListFileSets", _list_request(after))

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.INVALID_ARGUMENT,
        LIST_MESSAGE,
    )
    assert (context.trailers, service.calls) == ((), [])


@pytest.mark.parametrize("more", [0, 2])
def test_a_page_that_is_full_names_its_last_file_set_and_holds_no_more_than_list_rows(more):
    """The page is full when the service answers `LIST_ROWS` file sets or more; the
    ones over `LIST_ROWS` are not answered."""
    service = FileSetServiceStandIn()
    service.answers["list"] = sets(LIST_ROWS + more)
    service.answers["held_bytes"] = 4096

    answer, context, service = call("ListFileSets", _list_request(), service=service)

    assert context.status is None
    assert len(answer.file_sets) == LIST_ROWS
    assert answer.next_after == str(UUID(int=SET.int + LIST_ROWS - 1))
    assert answer.held_bytes == 4096


def test_the_largest_page_stays_under_the_bound_of_a_message():
    """100 file sets whose labels are as long as a label may be."""
    service = FileSetServiceStandIn()
    service.answers["list"] = sets(LIST_ROWS, label="x" * 200)
    service.answers["held_bytes"] = 0

    answer, context, _ = call("ListFileSets", _list_request(), service=service)

    assert context.status is None
    assert len(answer.file_sets) == LIST_ROWS
    assert all(found.label == "x" * 200 for found in answer.file_sets)
    assert answer.ByteSize() < DEFAULT_GRPC_MAX_MESSAGE_BYTES


@pytest.mark.parametrize(
    "act, error, status, kind, text",
    [
        ("list", FileSetNotFoundError("No Project with that ID"), "NOT_FOUND", "not_found", None),
        ("list", REFUSED, "PERMISSION_DENIED", "scope", None),
        (
            "list",
            FileSetStoreUnavailableError("HTTP 503"),
            "UNAVAILABLE",
            "file_store",
            "unavailable, try again",
        ),
        (
            "held_bytes",
            DatabaseError("SELECT " + MARKER),
            "UNAVAILABLE",
            "database_unavailable",
            DATABASE_MESSAGE,
        ),
    ],
)
def test_list_ends_on_an_error_of_the_service_with_its_status_and_kind(
    act, error, status, kind, text
):
    """The bytes of the Project are asked after the page: an error of either act ends the
    call, and no file set is answered."""
    service = FileSetServiceStandIn()
    service.answers["list"] = sets(2)
    service.raises[act] = error

    answer, context, _ = call("ListFileSets", _list_request(), service=service)

    assert answer is None
    assert context.status == getattr(grpc.StatusCode, status)
    assert context.details() == (str(error) if text is None else text)
    assert context.trailers == ((ERROR_KIND_METADATA, kind),)


def _pages_request(ident=str(SET)):
    return execution_pb2.GetFileSetPagesRequest(file_set_id=ident)


def page(sha256="a" * 64):
    """A page of a manifest the Controller accepted."""
    return Page(0, sha256, 1, 4, 4, datetime(2026, 12, 1, tzinfo=UTC))


def test_pages_hands_the_set_to_the_service_and_answers_the_hash_of_each_page():
    service = FileSetServiceStandIn()
    hashes = ["a", "b", "c", "d"]
    service.answers["pages"] = [page(sha256 * 64) for sha256 in hashes]

    answer, context, service = call("GetFileSetPages", _pages_request(), service=service)

    assert context.status is None
    assert service.calls == [("pages", (PRINCIPAL, SET), {})]
    assert list(answer.page_sha256) == [sha256 * 64 for sha256 in hashes]


def test_an_id_that_is_not_a_uuid_ends_pages_before_the_service_is_asked():
    answer, context, service = call("GetFileSetPages", _pages_request(MARKER))

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.INVALID_ARGUMENT,
        "file_set_id is not a valid UUID",
    )
    assert service.calls == []


def test_no_more_than_set_pages_are_answered_and_the_largest_answer_stays_under_the_bound():
    """1,000 hashes of 64 characters, about 66 KB: under the bound of a message."""
    service = FileSetServiceStandIn()
    service.answers["pages"] = [page(f"{number:064x}") for number in range(SET_PAGES + 1)]

    answer, context, _ = call("GetFileSetPages", _pages_request(), service=service)

    assert context.status is None
    assert len(answer.page_sha256) == SET_PAGES
    assert answer.page_sha256[0] == "0" * 64
    assert answer.ByteSize() < DEFAULT_GRPC_MAX_MESSAGE_BYTES


@pytest.mark.parametrize(
    "error, status, kind, text",
    [
        (FileSetNotFoundError("No file set with that ID"), "NOT_FOUND", "not_found", None),
        (REFUSED, "PERMISSION_DENIED", "scope", None),
        (
            FileSetStoreUnavailableError("HTTP 503"),
            "UNAVAILABLE",
            "file_store",
            "unavailable, try again",
        ),
        (
            DatabaseError("SELECT " + MARKER),
            "UNAVAILABLE",
            "database_unavailable",
            DATABASE_MESSAGE,
        ),
    ],
)
def test_pages_ends_on_an_error_of_the_service_with_its_status_and_kind(error, status, kind, text):
    service = FileSetServiceStandIn()
    service.raises["pages"] = error

    answer, context, _ = call("GetFileSetPages", _pages_request(), service=service)

    assert answer is None
    assert context.status == getattr(grpc.StatusCode, status)
    assert context.details() == (str(error) if text is None else text)
    assert context.trailers == ((ERROR_KIND_METADATA, kind),)


def _files_request(ident=str(SET), number=0):
    return execution_pb2.GetFileSetFilesRequest(file_set_id=ident, number=number)


def record(place):
    """The record of a file of a page of the manifest."""
    return FileRecord(place, "faces/of/the/test", 1, f"{place:064x}")


def test_files_hands_the_set_and_the_page_to_the_service_and_names_the_page_after():
    """The number of the page after comes from the read of the pages, which comes
    first; the records come from manifest_page."""
    service = FileSetServiceStandIn()
    service.answers["manifest_page"] = [record(3), record(4)]
    service.answers["pages"] = [page(), page(), page()]

    answer, context, service = call("GetFileSetFiles", _files_request(number=1), service=service)

    assert context.status is None
    assert service.calls == [
        ("pages", (PRINCIPAL, SET), {}),
        ("manifest_page", (PRINCIPAL, SET, 1), {}),
    ]
    assert [(found.place, found.path, found.sha256) for found in answer.files] == [
        (3, "faces/of/the/test", f"{3:064x}"),
        (4, "faces/of/the/test", f"{4:064x}"),
    ]
    assert answer.next_number == 2


def test_the_last_page_is_answered_with_no_number_after():
    service = FileSetServiceStandIn()
    service.answers["manifest_page"] = [record(2)]
    service.answers["pages"] = [page(), page(), page()]

    answer, context, _ = call("GetFileSetFiles", _files_request(number=2), service=service)

    assert (context.status, [found.place for found in answer.files]) == (None, [2])
    assert answer.HasField("next_number") is False


@pytest.mark.parametrize(
    "ident, number, text",
    [
        (MARKER, 0, "file_set_id is not a valid UUID"),
        (str(SET), -1, NUMBER_MESSAGE),
        (str(SET), SET_PAGES, NUMBER_MESSAGE),
    ],
)
def test_a_request_outside_its_limits_ends_files_before_the_service_is_asked(ident, number, text):
    answer, context, service = call("GetFileSetFiles", _files_request(ident, number))

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.INVALID_ARGUMENT,
        text,
    )
    assert (context.trailers, service.calls) == ((), [])


def test_no_more_than_page_files_are_answered_and_the_largest_answer_stays_under_the_bound():
    """1,000 records: under the 1 MiB of the page they come from."""
    service = FileSetServiceStandIn()
    service.answers["manifest_page"] = [record(number) for number in range(PAGE_FILES + 1)]
    service.answers["pages"] = [page()]

    answer, context, _ = call("GetFileSetFiles", _files_request(), service=service)

    assert context.status is None
    assert len(answer.files) == PAGE_FILES
    assert answer.ByteSize() < DEFAULT_GRPC_MAX_MESSAGE_BYTES


FILE_ERRORS = [
    (
        "manifest_page",
        FileSetNotFoundError("No file set with that ID"),
        "NOT_FOUND",
        "not_found",
        None,
    ),
    ("manifest_page", REFUSED, "PERMISSION_DENIED", "scope", None),
    (
        "manifest_page",
        FileSetStateError("A file set that is uploading is not ready"),
        "FAILED_PRECONDITION",
        "state",
        None,
    ),
    (
        "manifest_page",
        FileSetStoreUnavailableError("HTTP 503"),
        "UNAVAILABLE",
        "file_store",
        "unavailable, try again",
    ),
    (
        "pages",
        DatabaseError("SELECT " + MARKER),
        "UNAVAILABLE",
        "database_unavailable",
        DATABASE_MESSAGE,
    ),
]


@pytest.mark.parametrize("act, error, status, kind, text", FILE_ERRORS)
def test_files_ends_on_an_error_of_the_service_with_its_status_and_kind(
    act, error, status, kind, text
):
    """An error of either read ends the call; no record is answered."""
    service = FileSetServiceStandIn()
    service.answers["manifest_page"] = [record(0)]
    service.answers["pages"] = [page()]
    service.raises[act] = error

    answer, context, _ = call("GetFileSetFiles", _files_request(), service=service)

    assert answer is None
    assert context.status == getattr(grpc.StatusCode, status)
    assert context.details() == (str(error) if text is None else text)
    assert context.trailers == ((ERROR_KIND_METADATA, kind),)
    assert [name for name, _, _ in service.calls] == (
        ["pages"] if act == "pages" else ["pages", "manifest_page"]
    )


def test_no_event_of_a_read_stands_when_the_read_of_the_pages_fails():
    """`manifest_page` records the event `file_set.listed`. It is not asked when the
    pages could not be read: the stand-in keeps what it was asked."""
    service = FileSetServiceStandIn()
    service.answers["manifest_page"] = [record(0)]
    service.raises["pages"] = DatabaseError("SELECT " + MARKER)

    answer, context, service = call("GetFileSetFiles", _files_request(), service=service)

    assert (answer, context.status) == (None, grpc.StatusCode.UNAVAILABLE)
    assert service.calls == [("pages", (PRINCIPAL, SET), {})]


def _download_request(number=0, after=0):
    return execution_pb2.GetFileSetDownloadLinksRequest(
        file_set_id=str(SET), number=number, after=after
    )


def _kept_request(kept):
    return execution_pb2.SetFileSetKeptRequest(file_set_id=str(SET), kept=kept)


def test_download_links_hands_the_set_and_the_page_to_the_service_and_answers_from_after():
    service = FileSetServiceStandIn()
    service.answers["download_links"] = links(4)

    answer, context, service = call(
        "GetFileSetDownloadLinks", _download_request(1, 2), service=service
    )

    assert context.status is None
    assert service.calls == [("download_links", (PRINCIPAL, SET, 1), {})]
    assert [(link.place, link.url, link.headers["x-amz-tag"]) for link in answer.links] == [
        (2, URL, MARKER),
        (3, URL, MARKER),
    ]
    assert answer.HasField("next_after") is False


def test_the_links_of_a_download_are_answered_in_pieces_that_stay_under_the_bound(monkeypatch):
    """The bound is made small here, so that a piece holds two links, as for the links of
    an upload."""
    monkeypatch.setattr(file_set_rpc, "ANSWER_BYTES", _size(2) + 1)
    service = FileSetServiceStandIn()
    service.answers["download_links"] = links(5)
    pieces, after = [], 0

    while after is not None:
        answer, context, _ = call(
            "GetFileSetDownloadLinks", _download_request(0, after), service=service
        )
        assert context.status is None
        pieces.append([link.place for link in answer.links])
        after = answer.next_after if answer.HasField("next_after") else None

    assert pieces == [[0, 1], [2, 3], [4]]


@pytest.mark.parametrize(
    "number, after, text",
    [(-1, 0, NUMBER_MESSAGE), (SET_PAGES, 0, NUMBER_MESSAGE), (0, -1, AFTER_MESSAGE)],
)
def test_a_request_outside_its_limits_ends_download_links_before_the_service_is_asked(
    number, after, text
):
    answer, context, service = call("GetFileSetDownloadLinks", _download_request(number, after))

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.INVALID_ARGUMENT,
        text,
    )
    assert (context.trailers, service.calls) == ((), [])


DOWNLOAD_ERRORS = [
    (FileSetNotFoundError("No file set with that ID"), "NOT_FOUND", "not_found", None),
    (REFUSED, "PERMISSION_DENIED", "scope", None),
    (
        FileSetStateError("A file set that is uploading is not ready"),
        "FAILED_PRECONDITION",
        "state",
        None,
    ),
    (
        FileSetStoreUnavailableError("HTTP 503"),
        "UNAVAILABLE",
        "file_store",
        "unavailable, try again",
    ),
    (
        DatabaseError("SELECT " + MARKER),
        "UNAVAILABLE",
        "database_unavailable",
        DATABASE_MESSAGE,
    ),
]


@pytest.mark.parametrize("error, status, kind, text", DOWNLOAD_ERRORS)
def test_download_links_ends_on_an_error_of_the_service_with_its_status_and_kind(
    error, status, kind, text
):
    service = FileSetServiceStandIn()
    service.raises["download_links"] = error

    answer, context, _ = call("GetFileSetDownloadLinks", _download_request(), service=service)

    assert answer is None
    assert context.status == getattr(grpc.StatusCode, status)
    assert context.details() == (str(error) if text is None else text)
    assert context.trailers == ((ERROR_KIND_METADATA, kind),)


@pytest.mark.parametrize("kept", [False, True])
def test_set_kept_hands_the_set_and_the_mark_to_the_service_and_answers_the_set(kept):
    service = FileSetServiceStandIn()
    service.answers["set_kept"] = view(label=MARKER)

    answer, context, service = call("SetFileSetKept", _kept_request(kept), service=service)

    assert context.status is None
    assert service.calls == [("set_kept", (PRINCIPAL, SET, kept), {"limits": LIMITS})]
    assert (answer.file_set_id, answer.label) == (str(SET), MARKER)


def test_an_id_that_is_not_a_uuid_ends_set_kept_before_the_service_is_asked():
    request = execution_pb2.SetFileSetKeptRequest(file_set_id=MARKER, kept=True)

    answer, context, service = call("SetFileSetKept", request)

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.INVALID_ARGUMENT,
        "file_set_id is not a valid UUID",
    )
    assert service.calls == []


@pytest.mark.parametrize(
    "error, status, kind, text",
    [
        (FileSetNotFoundError("No file set with that ID"), "NOT_FOUND", "not_found", None),
        (REFUSED, "PERMISSION_DENIED", "scope", None),
        (
            FileSetStateError("A file set that is uploading is not ready"),
            "FAILED_PRECONDITION",
            "state",
            None,
        ),
        (
            DatabaseError("SELECT " + MARKER),
            "UNAVAILABLE",
            "database_unavailable",
            DATABASE_MESSAGE,
        ),
    ],
)
def test_set_kept_ends_on_an_error_of_the_service_with_its_status_and_kind(
    error, status, kind, text
):
    service = FileSetServiceStandIn()
    service.raises["set_kept"] = error

    answer, context, _ = call("SetFileSetKept", _kept_request(True), service=service)

    assert answer is None
    assert context.status == getattr(grpc.StatusCode, status)
    assert context.details() == (str(error) if text is None else text)
    assert context.trailers == ((ERROR_KIND_METADATA, kind),)


_DAYS_REQUEST = execution_pb2.GetProjectFileDaysRequest()


@pytest.mark.parametrize("own, answer", [(None, (LIMITS.retention_days, False)), (7, (7, True))])
def test_days_hands_the_project_to_the_service_and_answers_the_days_that_apply(own, answer):
    """A Project that set no days of its own gets the days of the deployment."""
    service = FileSetServiceStandIn()
    service.answers["days"] = own

    found, context, service = call("GetProjectFileDays", _DAYS_REQUEST, service=service)

    assert context.status is None
    assert service.calls == [("days", (PRINCIPAL, PROJECT), {})]
    assert (found.retention_days, found.own) == answer


@pytest.mark.parametrize("metadata", [(), PROJECT_METADATA * 2])
def test_the_project_is_named_once_in_the_metadata_before_the_days_are_read(metadata):
    answer, context, service = call("GetProjectFileDays", _DAYS_REQUEST, metadata=metadata)

    assert (answer, context.status) == (None, grpc.StatusCode.INVALID_ARGUMENT)
    assert service.calls == []


@pytest.mark.parametrize(
    "error, status, kind, text",
    [
        (FileSetNotFoundError("No Project with that ID"), "NOT_FOUND", "not_found", None),
        (REFUSED, "PERMISSION_DENIED", "scope", None),
        (
            DatabaseError("SELECT " + MARKER),
            "UNAVAILABLE",
            "database_unavailable",
            DATABASE_MESSAGE,
        ),
    ],
)
def test_days_ends_on_an_error_of_the_service_with_its_status_and_kind(error, status, kind, text):
    service = FileSetServiceStandIn()
    service.raises["days"] = error

    answer, context, _ = call("GetProjectFileDays", _DAYS_REQUEST, service=service)

    assert answer is None
    assert context.status == getattr(grpc.StatusCode, status)
    assert context.details() == (str(error) if text is None else text)
    assert context.trailers == ((ERROR_KIND_METADATA, kind),)


def _delete_request(remove_names=False):
    return execution_pb2.DeleteFileSetRequest(file_set_id=str(SET), remove_names=remove_names)


def test_delete_hands_the_set_to_the_service_and_answers_the_set():
    service = FileSetServiceStandIn()
    service.answers["request_deletion"] = view(label=MARKER)

    answer, context, service = call("DeleteFileSet", _delete_request(), service=service)

    assert context.status is None
    assert service.calls == [("request_deletion", (PRINCIPAL, SET), {"remove_names": False})]
    assert (answer.file_set_id, answer.label) == (str(SET), MARKER)


def test_delete_with_the_names_asks_the_names_first_then_the_deletion_with_them():
    """On a set that is neither `deleting` nor `deleted`, the store refuses to remove
    the names alone: the deletion is then asked with the names."""
    service = FileSetServiceStandIn()
    service.raises["remove_names"] = FileSetStateError("this one is ready")
    service.answers["request_deletion"] = view()

    answer, context, service = call("DeleteFileSet", _delete_request(True), service=service)

    assert (context.status, answer.file_set_id) == (None, str(SET))
    assert service.calls == [
        ("remove_names", (PRINCIPAL, SET), {}),
        ("request_deletion", (PRINCIPAL, SET), {"remove_names": True}),
    ]


def test_delete_with_the_names_on_a_set_that_is_deleting_or_deleted_asks_the_names_only():
    """The names go in the first act there: the deletion is not asked again."""
    service = FileSetServiceStandIn()
    service.answers["remove_names"] = view(label=None)
    service.raises["request_deletion"] = AssertionError("the deletion is not asked again")

    answer, context, service = call("DeleteFileSet", _delete_request(True), service=service)

    assert context.status is None
    assert service.calls == [("remove_names", (PRINCIPAL, SET), {})]
    assert (answer.file_set_id, answer.HasField("label")) == (str(SET), False)


NOT_THE_STATE = [
    (FileSetNotFoundError("No file set with that ID"), "NOT_FOUND", "not_found", None),
    (REFUSED, "PERMISSION_DENIED", "scope", None),
    (
        DatabaseError("SELECT " + MARKER),
        "UNAVAILABLE",
        "database_unavailable",
        DATABASE_MESSAGE,
    ),
]


@pytest.mark.parametrize("error, status, kind, text", NOT_THE_STATE)
def test_no_deletion_is_asked_after_another_error_of_the_names(error, status, kind, text):
    """Only the state error of the store, which says that the set is neither `deleting`
    nor `deleted`, is followed by the deletion. Any other error ends the call."""
    service = FileSetServiceStandIn()
    service.raises["remove_names"] = error
    service.answers["request_deletion"] = view()

    answer, context, service = call("DeleteFileSet", _delete_request(True), service=service)

    assert answer is None
    assert (context.status, context.trailers) == (
        getattr(grpc.StatusCode, status),
        ((ERROR_KIND_METADATA, kind),),
    )
    assert context.details() == (str(error) if text is None else text)
    assert service.calls == [("remove_names", (PRINCIPAL, SET), {})]


def test_an_id_that_is_not_a_uuid_ends_delete_before_the_service_is_asked():
    answer, context, service = call(
        "DeleteFileSet", execution_pb2.DeleteFileSetRequest(file_set_id=MARKER, remove_names=True)
    )

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.INVALID_ARGUMENT,
        "file_set_id is not a valid UUID",
    )
    assert service.calls == []


@pytest.mark.parametrize(
    "error, status, kind, text",
    [
        (FileSetNotFoundError("No file set with that ID"), "NOT_FOUND", "not_found", None),
        (REFUSED, "PERMISSION_DENIED", "scope", None),
        (
            FileSetStateError("A file set that is deleted is not deleted again"),
            "FAILED_PRECONDITION",
            "state",
            None,
        ),
        (
            DatabaseError("SELECT " + MARKER),
            "UNAVAILABLE",
            "database_unavailable",
            DATABASE_MESSAGE,
        ),
    ],
)
def test_delete_ends_on_an_error_of_the_service_with_its_status_and_kind(error, status, kind, text):
    """Without the flag, and also when the deletion is asked after the names: the
    call ends on the error of the deletion."""
    service = FileSetServiceStandIn()
    service.raises["remove_names"] = FileSetStateError("this one is ready")
    service.raises["request_deletion"] = error

    for flag in (False, True):
        answer, context, service = call("DeleteFileSet", _delete_request(flag), service=service)

        assert answer is None
        assert context.status == getattr(grpc.StatusCode, status)
        assert context.details() == (str(error) if text is None else text)
        assert context.trailers == ((ERROR_KIND_METADATA, kind),)
        assert service.calls[-1][0] == "request_deletion"


# SealFileSet --------------------------------------------------------------------------------


HASH = "a" * 64


@pytest.mark.parametrize("kept", [False, True])
def test_seal_hands_the_set_the_hash_and_the_mark_to_the_service(kept):
    service = FileSetServiceStandIn()
    service.answers["seal"] = view()
    request = execution_pb2.SealFileSetRequest(
        file_set_id=str(SET), manifest_sha256=HASH, kept=kept
    )

    answer, context, service = call("SealFileSet", request, service=service)

    assert context.status is None
    assert service.calls == [("seal", (PRINCIPAL, SET, HASH), {"limits": LIMITS, "kept": kept})]
    assert (answer.file_set_id, answer.label) == (str(SET), "faces of the test")


@pytest.mark.parametrize("hash", ["", "a" * 63, "A" * 64, "g" * 64, "a" * 65])
def test_a_hash_that_is_not_64_lowercase_hex_letters_ends_the_seal_before_the_service_is_asked(
    hash,
):
    service = FileSetServiceStandIn()
    service.answers["seal"] = view()
    request = execution_pb2.SealFileSetRequest(file_set_id=str(SET), manifest_sha256=hash)

    answer, context, service = call("SealFileSet", request, service=service)

    assert (answer, context.status) == (None, grpc.StatusCode.INVALID_ARGUMENT)
    assert service.calls == []


@pytest.mark.parametrize(
    "error, status, kind, text",
    [
        (FileSetNotFoundError("No file set with that ID"), "NOT_FOUND", "not_found", None),
        (REFUSED, "PERMISSION_DENIED", "scope", None),
        (
            FileSetStateError("A file set that is ready is sealed already"),
            "FAILED_PRECONDITION",
            "state",
            None,
        ),
        (
            FileSetHashError("The hash is not the hash of the pages accepted"),
            "FAILED_PRECONDITION",
            "manifest_hash",
            None,
        ),
        (FileSetFilesError("size", [3, 4], count=2), "FAILED_PRECONDITION", "size", None),
        (
            FileSetFilesError("manifest", start_again=True, rule="path_order"),
            "FAILED_PRECONDITION",
            "manifest",
            None,
        ),
        (
            FileSetFilesError("page", [1], start_again=True),
            "FAILED_PRECONDITION",
            "page",
            None,
        ),
        (FileSetBusyError(), "UNAVAILABLE", "busy", None),
        (
            FileSetStoreUnavailableError("HTTP 503"),
            "UNAVAILABLE",
            "file_store",
            "unavailable, try again",
        ),
    ],
)
def test_seal_ends_on_an_error_of_the_service_with_its_status_and_kind(error, status, kind, text):
    """The error of the files says how many files and their first places, and never a
    path: its text is given as the service wrote it."""
    service = FileSetServiceStandIn()
    service.raises["seal"] = error
    request = execution_pb2.SealFileSetRequest(file_set_id=str(SET), manifest_sha256=HASH)

    answer, context, _ = call("SealFileSet", request, service=service)

    assert answer is None
    assert context.status == getattr(grpc.StatusCode, status)
    assert context.details() == (str(error) if text is None else text)
    # A fault of the files answers its three trailers too (the next tests).
    assert context.trailers[:1] == ((ERROR_KIND_METADATA, kind),)
    assert len(context.trailers) == (4 if isinstance(error, FileSetFilesError) else 1)


# The trailers of a file fault -------------------------------------------------------------

FAULTS = [
    (
        FileSetFilesError("missing", [3, 4, 9], count=7),
        ((PLACES_METADATA, "3,4,9"), (COUNT_METADATA, "7"), (START_AGAIN_METADATA, "false")),
    ),
    (
        FileSetFilesError("unknown", [12], start_again=True),
        ((PLACES_METADATA, "12"), (COUNT_METADATA, "1"), (START_AGAIN_METADATA, "true")),
    ),
    (
        FileSetFilesError("place", start_again=True, count=1),
        ((PLACES_METADATA, ""), (COUNT_METADATA, "1"), (START_AGAIN_METADATA, "true")),
    ),
    (
        FileSetFilesError("size", [3, 4], count=2, start_again=True),
        ((PLACES_METADATA, "3,4"), (COUNT_METADATA, "2"), (START_AGAIN_METADATA, "true")),
    ),
    (
        FileSetFilesError("page", [1], start_again=True),
        ((PLACES_METADATA, "1"), (COUNT_METADATA, "1"), (START_AGAIN_METADATA, "true")),
    ),
    (
        FileSetFilesError("manifest", start_again=True, rule="path_order"),
        ((PLACES_METADATA, ""), (COUNT_METADATA, "0"), (START_AGAIN_METADATA, "true")),
    ),
]


@pytest.mark.parametrize("error, trailers", FAULTS)
def test_a_file_fault_answers_its_three_trailers_with_the_kind_of_the_fault(error, trailers):
    """The places are the first five at most, the count is what the fault says, and the
    last says whether sending the files again can help."""
    service = FileSetServiceStandIn()
    service.raises["seal"] = error
    request = execution_pb2.SealFileSetRequest(file_set_id=str(SET), manifest_sha256=HASH)

    answer, context, _ = call("SealFileSet", request, service=service)

    assert answer is None
    assert context.trailers == ((ERROR_KIND_METADATA, error.reason),) + trailers
    assert all(value.isascii() and value.isprintable() for _, value in context.trailers)


@pytest.mark.parametrize(
    "error",
    [
        FileSetFilesError("page", [1], start_again=True),
        FileSetFilesError("size", [3, 4], count=2, start_again=True),
        FileSetFilesError("unknown", [12], start_again=True),
        FileSetFilesError("place", start_again=True, count=1),
        FileSetFilesError("manifest", start_again=True, rule="path_order"),
    ],
    ids=["page", "size", "unknown", "place", "manifest"],
)
def test_the_five_faults_that_say_to_start_again_are_answered_as_they_are(error):
    """A page that is gone, a file of another size, an object the manifest does not list,
    an object that is not at a place and a manifest that breaks a rule over its pages: no
    file is to be sent again. The kind is the reason, the trailer says to start again and
    the text is the text of the fault, which never names a path. The warning of the
    Controller is written by the file store before the call answers."""
    service = FileSetServiceStandIn()
    service.raises["seal"] = error
    request = execution_pb2.SealFileSetRequest(file_set_id=str(SET), manifest_sha256=HASH)

    answer, context, _ = call("SealFileSet", request, service=service)

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.FAILED_PRECONDITION,
        str(error),
    )
    assert context.trailers == (
        (ERROR_KIND_METADATA, error.reason),
        (PLACES_METADATA, ",".join(map(str, error.places))),
        (COUNT_METADATA, str(error.count)),
        (START_AGAIN_METADATA, "true"),
    )
    assert str(error).endswith("delete the file set and start a new one.")


@pytest.mark.parametrize(
    "error, said",
    [
        (
            FileSetFilesError("manifest", start_again=True, rule="path_order"),
            (
                "The manifest of the file set breaks a rule over its pages: the paths are "
                "not in order over its pages, or one is in it twice."
            ),
        ),
        (
            FileSetFilesError("place", start_again=True, count=1),
            "The file store holds at least one object of the file set that is not at a place.",
        ),
    ],
    ids=["manifest", "place"],
)
def test_the_text_names_the_rule_of_a_manifest_and_says_at_least_one_for_a_place(error, said):
    """The rule that a manifest breaks over its pages is named in the text, with no file
    and no place; an object that is not at a place is one at least, as the listing of
    the store stops at the first key that is not a place."""
    service = FileSetServiceStandIn()
    service.raises["seal"] = error
    request = execution_pb2.SealFileSetRequest(file_set_id=str(SET), manifest_sha256=HASH)

    answer, context, _ = call("SealFileSet", request, service=service)

    assert (answer, context.details().startswith(said)) == (None, True)
    assert context.trailers[1:3] == (
        (PLACES_METADATA, ",".join(map(str, error.places))),
        (COUNT_METADATA, str(error.count)),
    )


@pytest.mark.parametrize(
    "error",
    [
        FileSetNotFoundError("No file set with that ID"),
        REFUSED,
        FileSetStateError("A file set that is ready is sealed already"),
        FileSetHashError("another hash"),
        FileSetBusyError(),
        FileSetStoreUnavailableError("HTTP 503"),
    ],
)
def test_a_call_that_ends_on_another_error_has_no_trailer_of_a_file_fault(error):
    service = FileSetServiceStandIn()
    service.raises["seal"] = error
    request = execution_pb2.SealFileSetRequest(file_set_id=str(SET), manifest_sha256=HASH)

    answer, context, _ = call("SealFileSet", request, service=service)

    assert (answer, [key for key, _ in context.trailers]) == (None, [ERROR_KIND_METADATA])


# What stood untested in the first review of #559 -------------------------------------------


def test_a_page_of_long_links_is_cut_at_three_mib():
    """The bound is 3 MiB as gRPC encodes the answer, on a store whose links are long.
    A page of links over that bound together, and under 30 MiB, is cut: one call
    answers a part of it, under the bound, and names where to ask again."""
    wide = [
        Link(place, f"folder/{place}", 1, "0" * 64, URL + "x" * 4000, {}) for place in range(1000)
    ]
    whole = execution_pb2.FileSetLinks()
    size = sum(file_set_rpc._link_added(whole, link) for link in wide)
    assert 3 * 1024 * 1024 < size < 30 * 1024 * 1024, size
    service = FileSetServiceStandIn()
    service.answers["upload_links"] = wide
    request = execution_pb2.GetFileSetUploadLinksRequest(file_set_id=str(SET), number=0)

    answer, context, _ = call("GetFileSetUploadLinks", request, service=service)

    assert context.status is None
    assert 0 < len(answer.links) < 1000
    assert answer.next_after == len(answer.links)
    assert answer.ByteSize() <= 3 * 1024 * 1024


def test_a_page_of_exactly_one_mib_is_taken_and_one_byte_more_is_refused():
    """A page of 1 MiB is the most a call takes, and it is handed to the service. One
    byte more is refused before the service is asked."""
    service = FileSetServiceStandIn()
    service.answers["put_page"] = view()
    page = b"x" * 2**20

    answer, context, service = call(
        "PutFileSetPage",
        execution_pb2.PutFileSetPageRequest(file_set_id=str(SET), data=page),
        service=service,
    )

    assert (answer is not None, context.status) == (True, None)
    assert service.calls == [("put_page", (PRINCIPAL, SET, page), {"limits": LIMITS})]
    answer, context, service = call(
        "PutFileSetPage",
        execution_pb2.PutFileSetPageRequest(file_set_id=str(SET), data=page + b"x"),
        service=service,
    )
    assert (answer, context.status) == (None, grpc.StatusCode.INVALID_ARGUMENT)
    assert len(service.calls) == 1


def test_the_last_page_of_a_set_is_asked_for_and_the_one_after_it_is_refused():
    """A number of a page runs from 0 to 999: the last of them reaches the service,
    and 1000 is refused before the service is asked."""
    service = FileSetServiceStandIn()
    service.answers["upload_links"] = links(1)
    service.answers["missing"] = []
    asked = []

    for name, make in (
        (
            "GetFileSetUploadLinks",
            lambda number: execution_pb2.GetFileSetUploadLinksRequest(
                file_set_id=str(SET), number=number
            ),
        ),
        (
            "GetFileSetMissingFiles",
            lambda number: execution_pb2.GetFileSetMissingFilesRequest(
                file_set_id=str(SET), number=number
            ),
        ),
    ):
        for number in (999, 1000):
            answer, context, _ = call(name, make(number), service=service)
            asked.append((answer is not None, context.status))
    assert (
        asked
        == [
            (True, None),
            (False, grpc.StatusCode.INVALID_ARGUMENT),
        ]
        * 2
    )
    assert service.calls == [
        ("upload_links", (PRINCIPAL, SET, 999), {}),
        ("missing", (PRINCIPAL, SET, 999), {}),
    ]


def test_an_error_of_the_driver_of_the_database_ends_the_call_as_its_database():
    """An error of `psycopg` that is not a `DatabaseError`, as one raised by a cursor
    and not through the helper of the transaction, ends the call as the database of
    the Controller being unavailable: its fixed sentence, and no text of the error."""
    service = FileSetServiceStandIn()
    service.raises["get"] = psycopg.OperationalError(f"the connection was closed: {MARKER}")
    request = execution_pb2.GetFileSetRequest(file_set_id=str(SET))

    answer, context, _ = call("GetFileSet", request, service=service)

    assert (answer, context.status, context.details()) == (
        None,
        grpc.StatusCode.UNAVAILABLE,
        DATABASE_MESSAGE,
    )
    assert context.trailers == ((ERROR_KIND_METADATA, "database_unavailable"),)


def test_a_label_that_is_empty_is_answered_as_present_and_empty():
    """The maker of a file set that has no label learns that they may read its names:
    `label` is in the answer, and empty. Only a caller who may not read the names of
    a set gets no `label` at all."""
    service = FileSetServiceStandIn()
    service.answers["create"] = view(label="")

    answer, context, _ = call(
        "CreateFileSet", execution_pb2.CreateFileSetRequest(kind="inputs"), service=service
    )

    assert (context.status, answer.HasField("label"), answer.label) == (None, True, "")
