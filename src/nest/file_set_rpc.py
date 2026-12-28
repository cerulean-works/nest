"""The calls of the file sets of #527 on gRPC, each one act of `authz.FileSetService`.

[`controller.ExecutionService`] authenticates the caller and hands a call over here. A
call takes what its message holds and nothing else from the caller, asks the service, and
answers as the protocol says. The service is given as it is built, so a test gives a
stand-in of it (`tests/file_set_service_standin.py`).

Nothing of a request or of an answer reaches a logger or the text of an exception: the
lines here name a call and its status only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NoReturn
from uuid import UUID

import grpc
import psycopg

from ._logging import get_logger
from .authz import AccessDeniedError, FileSetView, Principal
from .authz.execution import ExecutionAccess, ProjectRequiredError
from .db import DatabaseError, FileLimits, FileSetLimitError, FileSetNotFoundError
from .errors import ERROR_KIND_METADATA
from .file_objects import FileSetStoreUnavailableError
from .proto import execution_pb2

if TYPE_CHECKING:
    from .authz import FileSetService

logger = get_logger("nest.file_sets")

LABEL_CHARACTERS = 200
"""The most characters a label of a file set holds (`db.FileSetStore.create`)."""

FILE_STORE = "file_store"
"""The kind of an answer for a file store that is off on this Controller or did not
answer: one kind, as the plan of #527 says, and the caller can do nothing about either."""

DATABASE_MESSAGE = (
    "The Controller database is unavailable, so the call was not run. Try again later."
)

NOT_FOUND = "not_found"
"""The kind of an answer that there is no such file set for the caller."""

_UNAVAILABLE = "unavailable, try again"
"""The ruled words for a failure of the file store."""

_ENDED = (
    DatabaseError,
    psycopg.Error,
    FileSetStoreUnavailableError,
    FileSetNotFoundError,
    AccessDeniedError,
    FileSetLimitError,
)
"""What a call ends on by itself; any other exception leaves it as it is."""


def _refused(
    context: grpc.ServicerContext, status: grpc.StatusCode, message: str, kind: str | None = None
) -> NoReturn:
    """Ends a call that was refused, with the reason in `nest-error-kind` when there is one."""
    if kind is not None:
        context.set_trailing_metadata(((ERROR_KIND_METADATA, kind),))
    context.abort(status, message)
    raise AssertionError("context.abort raises")


def _answer(view: FileSetView) -> execution_pb2.FileSet:
    """A file set as the protocol carries it. `label` is absent for a caller who may
    not read the names of the set: it is never an empty string that looks like one."""
    made = execution_pb2.FileSet(
        file_set_id=str(view.id),
        project_id=str(view.project_id),
        kind=view.kind,
        state=view.state,
        files=view.files,
        bytes=view.bytes,
        pages=view.pages,
        manifest_bytes=view.manifest_bytes,
        created_at=view.created_at.isoformat(),
    )
    if view.label is not None:
        made.label = view.label
    return made


class FileSetRpc:
    """The calls of the file sets of the protocol, each on one act of the service.

    Args:
        service ([`authz.FileSetService`]): The service whose acts the calls run.
        limits ([`db.FileLimits`]): What a Project may hold, from the settings of the
            deployment.
    """

    def __init__(self, service: FileSetService, limits: FileLimits):
        self.service = service
        self.limits = limits

    def _project_of(self, context: grpc.ServicerContext) -> UUID:
        """The Project named once in the metadata of the call."""
        try:
            return ExecutionAccess.project_of(context.invocation_metadata())
        except ProjectRequiredError as exc:
            _refused(context, grpc.StatusCode.INVALID_ARGUMENT, str(exc))
            raise AssertionError("context.abort raises") from None

    @staticmethod
    def _failed(context: grpc.ServicerContext, exc: Exception) -> NoReturn:
        """Ends a call that the service refused or could not finish. The text of the
        answer is one the service wrote, or one written here: never a key nor a link."""
        if isinstance(exc, (DatabaseError, psycopg.Error)):
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "database_unavailable"),))
            context.abort(grpc.StatusCode.UNAVAILABLE, DATABASE_MESSAGE)
        elif isinstance(exc, FileSetStoreUnavailableError):
            _refused(context, grpc.StatusCode.UNAVAILABLE, _UNAVAILABLE, FILE_STORE)
        elif isinstance(exc, FileSetNotFoundError):
            _refused(context, grpc.StatusCode.NOT_FOUND, str(exc), NOT_FOUND)
        elif isinstance(exc, AccessDeniedError):
            _refused(context, grpc.StatusCode.PERMISSION_DENIED, str(exc), exc.reason)
        elif isinstance(exc, FileSetLimitError):
            _refused(context, grpc.StatusCode.FAILED_PRECONDITION, str(exc), exc.reason)
        raise exc

    def create(
        self, principal: Principal, request: execution_pb2.CreateFileSetRequest, context
    ) -> execution_pb2.FileSet:
        """`CreateFileSet`: a file set of inputs in the Project the metadata names. A
        Controller with the file store off makes none, as the set could not receive a file."""
        if self.service.objects is None:
            _refused(context, grpc.StatusCode.UNAVAILABLE, _UNAVAILABLE, FILE_STORE)
        if request.kind != "inputs":
            _refused(
                context,
                grpc.StatusCode.INVALID_ARGUMENT,
                "Only a file set of inputs is made through a caller: a file set of artifacts "
                "is made by the Controller for a run",
            )
        if len(request.label) > LABEL_CHARACTERS:
            _refused(
                context,
                grpc.StatusCode.INVALID_ARGUMENT,
                f"A label has at most {LABEL_CHARACTERS} characters",
            )
        project_id = self._project_of(context)
        try:
            made = self.service.create(
                principal, project_id, request.kind, limits=self.limits, label=request.label
            )
        except _ENDED as exc:
            self._failed(context, exc)
        logger.info(
            "File set made file_set_id=%s project_id=%s kind=%s",
            made.id,
            made.project_id,
            made.kind,
        )
        return _answer(made)

    def get(
        self, principal: Principal, request: execution_pb2.GetFileSetRequest, context
    ) -> execution_pb2.FileSet:
        """`GetFileSet`: a file set as its caller may see it."""
        try:
            UUID(request.file_set_id)
        except ValueError:
            _refused(context, grpc.StatusCode.INVALID_ARGUMENT, "file_set_id is not a valid UUID")
        try:
            found = self.service.get(principal, request.file_set_id)
        except _ENDED as exc:
            self._failed(context, exc)
        logger.info("File set read file_set_id=%s", found.id)
        return _answer(found)
