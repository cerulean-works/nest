"""The stand-in Controller for the calls on file sets (#527, PR 4b-2) as the SDK meets it: a
server of gRPC at the address of loopback, no session, no database, no bucket.

A call is read on the wire: the answer the stand-in was told to give, and the trailers of a
refusal, with the three of a file fault at a seal. What a call gives the service, and what it
refuses before the service is asked, is read in `test_file_set_rpc.py`, with no server.
"""

import os
from typing import cast

import grpc
import pytest
from file_set_servicer import FileSetServicer
from test_file_set_rpc import MARKER, PROJECT, SET, page, view
from test_project_limits_rpc import _serve

from nest.authz.policy import Decision
from nest.authz.service import AccessDeniedError
from nest.db import FileSetNotFoundError
from nest.errors import ERROR_KIND_METADATA
from nest.file_objects import FileSetFilesError, FileSetStoreUnavailableError
from nest.file_set_rpc import (
    COUNT_METADATA,
    FILE_STORE,
    FILE_STORE_OFF,
    PLACES_METADATA,
    START_AGAIN_METADATA,
    STORE_OFF_MESSAGE,
)
from nest.proto import execution_pb2, execution_pb2_grpc

PROJECT_METADATA = (("x-nest-project-id", str(PROJECT)),)


def refused(stub, name, request):
    """`(<error>, <trailers>)` of a call the stand-in Controller refused. The trailers are
    read into a dict, by their key."""
    with pytest.raises(grpc.RpcError) as raised:
        getattr(stub, name)(request, metadata=PROJECT_METADATA)
    error = cast(grpc.Call, raised.value)
    return error, dict(error.trailing_metadata() or ())


@pytest.fixture
def controller():
    """A stand-in Controller with the file store on."""
    yield from _serve(FileSetServicer())


@pytest.fixture
def stub():
    """The stub of the protocol on a channel to the Controller of the test. It is asked
    for after a fixture of a Controller, which sets `NEST_CONTROLLER_ADDRESS`."""
    port = os.environ["NEST_CONTROLLER_ADDRESS"].partition(":")[2]
    with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
        yield execution_pb2_grpc.ExecutionServiceStub(channel)


def test_a_call_answers_what_the_stand_in_was_told_to_answer(controller, stub):
    service = controller.service
    service.answers["create"] = view(label=MARKER)
    service.answers["pages"] = [page("a" * 64), page("b" * 64)]
    service.answers["days"] = 7
    made = execution_pb2.CreateFileSetRequest(kind="inputs", label=MARKER)
    hashes = execution_pb2.GetFileSetPagesRequest(file_set_id=str(SET))

    answer = stub.CreateFileSet(made, metadata=PROJECT_METADATA)
    pages = stub.GetFileSetPages(hashes, metadata=PROJECT_METADATA)
    days = stub.GetProjectFileDays(
        execution_pb2.GetProjectFileDaysRequest(), metadata=PROJECT_METADATA
    )

    assert (answer.label, answer.state, answer.file_set_id) == (MARKER, "uploading", str(SET))
    assert list(pages.page_sha256) == ["a" * 64, "b" * 64]
    assert (days.retention_days, days.own) == (7, True)
    assert [asked[0] for asked in service.calls] == ["create", "pages", "days"]


@pytest.mark.parametrize(
    ("name", "act", "sent", "error", "status", "kind"),
    [
        (
            "GetFileSet",
            "get",
            execution_pb2.GetFileSetRequest(file_set_id=str(SET)),
            FileSetNotFoundError("There is no file set with that ID for the caller"),
            "NOT_FOUND",
            "not_found",
        ),
        (
            "SetFileSetKept",
            "set_kept",
            execution_pb2.SetFileSetKeptRequest(file_set_id=str(SET), kept=True),
            AccessDeniedError("file_set.keep", Decision(False, "scope")),
            "PERMISSION_DENIED",
            "scope",
        ),
    ],
)
def test_a_refusal_reaches_the_client_with_its_status_its_message_and_its_kind(
    controller, stub, name, act, sent, error, status, kind
):
    controller.service.raises[act] = error

    answer, trailers = refused(stub, name, sent)

    assert answer.code() == getattr(grpc.StatusCode, status)
    assert answer.details() == str(error)
    assert trailers == {ERROR_KIND_METADATA: kind}


@pytest.mark.parametrize(
    ("fault", "kind", "places", "count", "start_again"),
    [
        (FileSetFilesError("missing", (9, 0, 4), count=3), "missing", "0,4,9", "3", "false"),
        (FileSetFilesError("size", (2,), count=1, start_again=True), "size", "2", "1", "true"),
    ],
)
def test_the_three_trailers_of_a_file_fault_at_a_seal_reach_the_client(
    controller, stub, fault, kind, places, count, start_again
):
    controller.service.raises["seal"] = fault
    request = execution_pb2.SealFileSetRequest(file_set_id=str(SET), manifest_sha256="a" * 64)

    answer, trailers = refused(stub, "SealFileSet", request)

    assert answer.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert answer.details() == str(fault)
    assert trailers == {
        ERROR_KIND_METADATA: kind,
        PLACES_METADATA: places,
        COUNT_METADATA: count,
        START_AGAIN_METADATA: start_again,
    }


@pytest.fixture
def older():
    """A Controller that predates the calls: the servicer of the protocol with nothing added."""
    yield from _serve(execution_pb2_grpc.ExecutionServiceServicer())


@pytest.fixture
def store_off():
    """A Controller that has the file store off."""
    yield from _serve(FileSetServicer(objects=None))


@pytest.mark.parametrize(
    ("name", "sent"),
    [
        ("CreateFileSet", execution_pb2.CreateFileSetRequest(kind="inputs")),
        ("ListFileSets", execution_pb2.ListFileSetsRequest()),
        ("DeleteFileSet", execution_pb2.DeleteFileSetRequest(file_set_id=str(SET))),
    ],
)
def test_a_controller_that_predates_the_calls_answers_unimplemented(older, stub, name, sent):
    answer, trailers = refused(stub, name, sent)

    assert answer.code() == grpc.StatusCode.UNIMPLEMENTED
    assert trailers == {}


def test_a_controller_with_the_file_store_off_makes_no_file_set(store_off, stub):
    request = execution_pb2.CreateFileSetRequest(kind="inputs")

    answer, trailers = refused(stub, "CreateFileSet", request)

    assert (answer.code(), answer.details()) == (
        grpc.StatusCode.UNAVAILABLE,
        STORE_OFF_MESSAGE,
    )
    assert trailers == {ERROR_KIND_METADATA: FILE_STORE_OFF}
    assert store_off.service.calls == []


def test_a_store_that_did_not_answer_refuses_the_call_the_same_way(controller, stub):
    controller.service.raises["put_page"] = FileSetStoreUnavailableError("no answer")
    request = execution_pb2.PutFileSetPageRequest(file_set_id=str(SET), data=b"page")

    answer, trailers = refused(stub, "PutFileSetPage", request)

    assert (answer.code(), answer.details()) == (
        grpc.StatusCode.UNAVAILABLE,
        "unavailable, try again",
    )
    assert trailers == {ERROR_KIND_METADATA: FILE_STORE}
