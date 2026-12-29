"""The calls of the file sets of #527 on gRPC, each one act of `authz.FileSetService`.

[`controller.ExecutionService`] authenticates the caller and hands a call over here. A
call takes what its message holds and nothing else from the caller, asks the service, and
answers as the protocol says. The service is given as it is built, so a test gives a
stand-in of it (`tests/file_set_service_standin.py`).

Nothing of a request or of an answer reaches a logger or the text of an exception: the
lines here name a call and its status only.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from typing import TYPE_CHECKING, NoReturn, TypeVar
from uuid import UUID

import grpc
import psycopg

from ._logging import get_logger
from .authz import AccessDeniedError, FileSetView, Principal
from .authz.execution import ExecutionAccess, ProjectRequiredError
from .authz.file_sets import FileRecord, MissingFile
from .db import (
    DatabaseError,
    FileLimits,
    FileSetHashError,
    FileSetLimitError,
    FileSetNotFoundError,
    FileSetStateError,
)
from .db.file_sets import LIST_ROWS, Page
from .errors import ERROR_KIND_METADATA
from .file_objects import (
    FileSetBusyError,
    FileSetFilesError,
    FileSetStoreUnavailableError,
    FileSetTooLargeError,
    Link,
)
from .manifest import PAGE_BYTES, PAGE_FILES, SET_PAGES, InvalidManifest, has_control
from .proto import execution_pb2

if TYPE_CHECKING:
    from .authz import FileSetService

logger = get_logger("nest.file_sets")

LABEL_CHARACTERS = 200
"""The most characters a label of a file set holds (`db.FileSetStore.create`). A
label holds no control character, the set of [`manifest.has_control`]."""

LABEL_CONTROL_MESSAGE = "A label has no control character."

ANSWER_BYTES = 3 * 1024 * 1024
"""The most a list of links answers, measured as gRPC encodes it. The rest is answered to a
second call with `after`. The gateway allows 4 MiB by message."""

_HEX = re.compile("[0-9a-f]{64}")

PAGE_MESSAGE = f"A page of the manifest is over {PAGE_BYTES} bytes."
NUMBER_MESSAGE = f"The number of a page is a whole number from 0 to {SET_PAGES - 1}."
HASH_MESSAGE = "The hash of a manifest is 64 lowercase hex letters."
AFTER_MESSAGE = "after is the place of a file in the file set, from 0."
LIST_AFTER_MESSAGE = "after is the file_set_id of the last file set of the page before."

MANIFEST_MESSAGE = (
    "The page sent is not one the Controller takes: it is not in the exact form of a page "
    "of the manifest, or it names a file that is refused."
)
"""What a caller is told of a page that is refused. The text of the service names the file
of the page that is refused, and no file name reaches a log: the status is logged."""

FILE_STORE = "file_store"
"""The kind of an answer for a file store that is set for this Controller and cannot be
reached or refuses: the caller can ask again later."""

FILE_STORE_OFF = "file_store_off"
"""The kind of an answer for a Controller that has the file store off. The Commander
ruled: the kind `file_store_off`, and the SDK says to ask the operator."""

_UNAVAILABLE = "unavailable, try again"
"""The ruled words for a file store that cannot be reached or that refuses."""

STORE_OFF_MESSAGE = "This Controller has the file store off. Ask the operator to turn it on."
"""What a caller is told on a Controller that has the file store off."""

FILE_SETS_UNAVAILABLE = "file_sets_unavailable"
"""The kind of a call on file sets that this Controller takes in no setup: it has no
database, or authentication is off. The Commander ruled on #559 that it is one kind
for both setups, with `FAILED_PRECONDITION`; `file_store_off` stays for a Controller
that has the file store off."""

NO_DATABASE = (
    "This Controller has no database, so it takes no call on file sets. Ask the "
    "operator of this Controller."
)
AUTHENTICATION_OFF = (
    "Authentication is off on this Controller, so it takes no call on file sets. Ask "
    "the operator of this Controller."
)
"""What a call on file sets says when it ends with `FILE_SETS_UNAVAILABLE`: one
sentence for each of the two setups, naming what the Controller lacks."""

DATABASE_MESSAGE = (
    "The Controller database is unavailable, so the call was not run. Try again later."
)

PLACES_METADATA = "nest-file-set-places"
COUNT_METADATA = "nest-file-set-count"
START_AGAIN_METADATA = "nest-file-set-start-again"
"""The trailers of a file fault: the first places it concerns, how many files, and whether
sending the files again can help. ASCII and short, as the plan of #527 says."""

NOT_FOUND = "not_found"
"""The kind of an answer that there is no such file set for the caller."""

STATE = "state"
MANIFEST_HASH = "manifest_hash"
MANIFEST = "manifest"
FILE_TOO_LARGE = "file_too_large"
BUSY = "busy"
"""The kinds of the refusals of a page or of a seal, as the table of the errors of the plan
of #527 names them."""

_ENDED = (
    DatabaseError,
    psycopg.Error,
    FileSetStoreUnavailableError,
    FileSetNotFoundError,
    AccessDeniedError,
    FileSetLimitError,
    FileSetStateError,
    FileSetHashError,
    FileSetFilesError,
    FileSetBusyError,
    FileSetTooLargeError,
    InvalidManifest,
)
"""What a call ends on by itself. Any other error, from the service or made while the
answer is built, ends the call with `INTERNAL` and `FAILED_MESSAGE`
([`FileSetRpc._answered`])."""

T = TypeVar("T")


def _refused(
    context: grpc.ServicerContext,
    status: grpc.StatusCode,
    message: str,
    kind: str | None = None,
    more: tuple[tuple[str, str], ...] = (),
) -> NoReturn:
    """Ends a call that was refused, with the reason in `nest-error-kind` when there is one
    and the trailers of `more` after it."""
    trailers = (((ERROR_KIND_METADATA, kind),) if kind is not None else ()) + more
    if trailers:
        context.set_trailing_metadata(trailers)
    context.abort(status, message)
    raise AssertionError("context.abort raises")


def _store_off(context: grpc.ServicerContext) -> NoReturn:
    """Ends a call that needs the file store on a Controller that has it off."""
    _refused(context, grpc.StatusCode.UNAVAILABLE, STORE_OFF_MESSAGE, FILE_STORE_OFF)


def _set_id(context: grpc.ServicerContext, text: str) -> UUID:
    """The ID of the file set of a request, checked before the service is asked."""
    try:
        return UUID(text)
    except ValueError:
        _refused(context, grpc.StatusCode.INVALID_ARGUMENT, "file_set_id is not a valid UUID")
        raise AssertionError("context.abort raises") from None


def _after_id(context: grpc.ServicerContext, text: str) -> UUID | None:
    """The ID of the last file set of the page before a list, checked before the
    service is asked; `None` asks for the first page."""
    if not text:
        return None
    try:
        return UUID(text)
    except ValueError:
        _refused(context, grpc.StatusCode.INVALID_ARGUMENT, LIST_AFTER_MESSAGE)
        raise AssertionError("context.abort raises") from None


def _link(made: execution_pb2.FileLink, link: Link) -> None:
    """One link of the store as the protocol carries it: the record of the file, the link
    and the headers signed with it. They go into the answer and nowhere else."""
    made.place, made.path, made.size, made.sha256, made.url = (
        link.place,
        link.path,
        link.size,
        link.sha256,
        link.url,
    )
    made.headers.update(link.headers)


def _link_added(answer: execution_pb2.FileSetLinks, link: Link) -> int:
    """Puts `link` at the end of `answer` and answers how many bytes it added to
    the answer as gRPC encodes it: the link, with the bytes its entry in the list
    costs. The size of the whole answer is the sum of what its links added, so
    the answer is measured once by link and never as a whole while it grows."""
    one = execution_pb2.FileSetLinks()
    _link(one.links.add(), link)
    answer.links.append(one.links[0])
    return one.ByteSize()


def _answer(view: FileSetView) -> execution_pb2.FileSet:
    """A file set as the protocol carries it."""
    return _fill(execution_pb2.FileSet(), view)


def _fill(made: execution_pb2.FileSet, view: FileSetView) -> execution_pb2.FileSet:
    """Puts a file set as its caller may see it into `made`. `label` is absent for
    a caller who may not read the names of the set: it is never an empty string that
    looks like one."""
    made.file_set_id = str(view.id)
    made.project_id = str(view.project_id)
    made.kind = view.kind
    made.state = view.state
    made.files = view.files
    made.bytes = view.bytes
    made.pages = view.pages
    made.manifest_bytes = view.manifest_bytes
    made.created_at = view.created_at.isoformat()
    if view.label is not None:
        made.label = view.label
    return made


FAILED_MESSAGE = "The Controller could not finish the call. Try again later."
"""What a call ends with when an error outside `_ENDED` comes from the service or is
made while its answer is built. The log of the Controller then has the type of the
error and never its text, which may hold a link, a key or a path."""


def _cut(links: Iterable[Link], after: int) -> execution_pb2.FileSetLinks:
    """The links from the place `after` on, as many as answer under `ANSWER_BYTES`. The
    rest is asked for again with `next_after`, the place of the first link not given.
    A link that is alone over the bound is answered alone, as it is the first."""
    answer = execution_pb2.FileSetLinks()
    used = 0
    for link in links:
        if link.place < after:
            continue
        used += _link_added(answer, link)
        if used > ANSWER_BYTES and len(answer.links) > 1:
            answer.links.pop()
            answer.next_after = link.place
            break
    return answer


def _files(absent: Iterable[MissingFile]) -> execution_pb2.FileSetFiles:
    """The files of a page that are not in the file store, as the protocol carries them."""
    answer = execution_pb2.FileSetFiles()
    for record in absent:
        made = answer.files.add()
        made.place, made.path, made.size, made.sha256 = (
            record.place,
            record.path,
            record.size,
            record.sha256,
        )
    return answer


def _record(made: execution_pb2.FileRecord, record: FileRecord | MissingFile) -> None:
    """One file as the protocol carries it: its place in the file set, its path, its
    size and its SHA-256."""
    made.place, made.path, made.size, made.sha256 = (
        record.place,
        record.path,
        record.size,
        record.sha256,
    )


def _listed(found: Sequence[FileSetView], held: int | None) -> execution_pb2.FileSetList:
    """The file sets of one page, as each caller may see them. A page that is full
    names its last file set in `next_after`. The bytes the file sets of the Project
    hold together (`held`) come with the first page only."""
    answer = execution_pb2.FileSetList()
    for view in found[:LIST_ROWS]:
        _fill(answer.file_sets.add(), view)
    if len(found) >= LIST_ROWS:
        answer.next_after = answer.file_sets[-1].file_set_id
    if held is not None:
        answer.held_bytes = held
    return answer


def _hashes(found: Sequence[Page]) -> execution_pb2.FileSetPages:
    """The hash of each page of a manifest, by number of page. The answer holds no path."""
    answer = execution_pb2.FileSetPages()
    for page in found[:SET_PAGES]:
        answer.page_sha256.append(page.sha256)
    return answer


def _records(
    pages: Sequence[Page], found: Sequence[FileRecord], number: int
) -> execution_pb2.FileSetFilesPage:
    """The records of page `number` of a file list, each with the place of its file
    in the set, and the number of the page after, which is absent when this page is
    the last."""
    answer = execution_pb2.FileSetFilesPage()
    for record in found[:PAGE_FILES]:
        _record(answer.files.add(), record)
    if number + 1 < len(pages):
        answer.next_number = number + 1
    return answer


def _days(own: int | None, limits: FileLimits) -> execution_pb2.ProjectFileDays:
    """The days that apply to a file set of a Project that is not kept: those the
    Project set (`own`), or else those of the deployment."""
    return execution_pb2.ProjectFileDays(
        retention_days=limits.retention_days if own is None else own, own=own is not None
    )


def _deleted(
    service: FileSetService, principal: Principal, ident: UUID, remove_names: bool
) -> FileSetView:
    """Asks the service for the deletion of a file set, with the names or without
    them. When the store refuses to remove the names alone, because the file set is
    neither `deleting` nor `deleted`, the deletion is asked with the names. No other
    error is caught."""
    if not remove_names:
        return service.request_deletion(principal, ident)
    try:
        return service.remove_names(principal, ident)
    except FileSetStateError:
        return service.request_deletion(principal, ident, remove_names=True)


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

    def _page_number(self, context: grpc.ServicerContext, number: int) -> None:
        """The number of a page that a request names, checked before the service is asked."""
        if not 0 <= number < SET_PAGES:
            _refused(context, grpc.StatusCode.INVALID_ARGUMENT, NUMBER_MESSAGE)

    def _answered(self, context: grpc.ServicerContext, rpc: str, run: Callable[[], T]) -> T:
        """Asks the service and builds the answer of a call: what is left once every
        field of its request was checked and refused, if wrong, before this point.

        An error in `_ENDED` ends the call as `_failed` says. Any other error, from
        the service or made while the answer was built, ends the call with `INTERNAL`
        and `FAILED_MESSAGE`. The log gets the type of that error and never its text.
        """
        try:
            return run()
        except _ENDED as exc:
            ended: Exception | None = exc
        except Exception as exc:  # noqa: BLE001 - any other error ends the call with INTERNAL
            logger.error("File set call failed method=%s error=%s", rpc, type(exc).__name__)
            ended = None
        if ended is None:
            # Outside the two blocks above: an abort raises too.
            _refused(context, grpc.StatusCode.INTERNAL, FAILED_MESSAGE)
        self._failed(context, ended)
        raise AssertionError("_failed ends the call")

    def _failed(self, context: grpc.ServicerContext, exc: Exception) -> NoReturn:
        """Ends a call that the service refused or could not finish. The text of the
        answer is one the service wrote, or one written here: never a key nor a link."""
        if isinstance(exc, (DatabaseError, psycopg.Error)):
            context.set_trailing_metadata(((ERROR_KIND_METADATA, "database_unavailable"),))
            context.abort(grpc.StatusCode.UNAVAILABLE, DATABASE_MESSAGE)
        elif isinstance(exc, FileSetStoreUnavailableError):
            # The service raises this before it asks the bucket when this Controller
            # has no file store; a store that is set did not answer otherwise.
            if self.service.objects is None:
                _store_off(context)
            _refused(context, grpc.StatusCode.UNAVAILABLE, _UNAVAILABLE, FILE_STORE)
        elif isinstance(exc, FileSetNotFoundError):
            _refused(context, grpc.StatusCode.NOT_FOUND, str(exc), NOT_FOUND)
        elif isinstance(exc, AccessDeniedError):
            _refused(context, grpc.StatusCode.PERMISSION_DENIED, str(exc), exc.reason)
        elif isinstance(exc, FileSetLimitError):
            _refused(context, grpc.StatusCode.FAILED_PRECONDITION, str(exc), exc.reason)
        elif isinstance(exc, FileSetStateError):
            _refused(context, grpc.StatusCode.FAILED_PRECONDITION, str(exc), STATE)
        elif isinstance(exc, FileSetHashError):
            _refused(context, grpc.StatusCode.FAILED_PRECONDITION, str(exc), MANIFEST_HASH)
        elif isinstance(exc, FileSetFilesError):
            _refused(
                context,
                grpc.StatusCode.FAILED_PRECONDITION,
                str(exc),
                exc.reason,
                (
                    (PLACES_METADATA, ",".join(map(str, exc.places))),
                    (COUNT_METADATA, str(exc.count)),
                    (START_AGAIN_METADATA, "true" if exc.start_again else "false"),
                ),
            )
        elif isinstance(exc, InvalidManifest):
            # The text of the service names a file of the page; the status is logged.
            _refused(context, grpc.StatusCode.INVALID_ARGUMENT, MANIFEST_MESSAGE, MANIFEST)
        elif isinstance(exc, FileSetTooLargeError):
            _refused(context, grpc.StatusCode.INVALID_ARGUMENT, str(exc), FILE_TOO_LARGE)
        elif isinstance(exc, FileSetBusyError):
            _refused(context, grpc.StatusCode.UNAVAILABLE, str(exc), BUSY)
        raise exc

    def create(
        self, principal: Principal, request: execution_pb2.CreateFileSetRequest, context
    ) -> execution_pb2.FileSet:
        """`CreateFileSet`: a file set of inputs in the Project the metadata names. A
        Controller with the file store off makes none, as the set could not receive a file."""
        if self.service.objects is None:
            _store_off(context)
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
        if has_control(request.label):
            _refused(context, grpc.StatusCode.INVALID_ARGUMENT, LABEL_CONTROL_MESSAGE)
        project_id = self._project_of(context)
        made = self._answered(
            context,
            "CreateFileSet",
            lambda: _answer(
                self.service.create(
                    principal, project_id, request.kind, limits=self.limits, label=request.label
                )
            ),
        )
        logger.info(
            "File set made file_set_id=%s project_id=%s kind=%s",
            made.file_set_id,
            made.project_id,
            made.kind,
        )
        return made

    def put_page(
        self, principal: Principal, request: execution_pb2.PutFileSetPageRequest, context
    ) -> execution_pb2.FileSet:
        """`PutFileSetPage`: the next page of the manifest of a file set. The file set is
        answered as it stands after the page was accepted."""
        if len(request.data) > PAGE_BYTES:
            _refused(context, grpc.StatusCode.INVALID_ARGUMENT, PAGE_MESSAGE, MANIFEST)
        ident = _set_id(context, request.file_set_id)
        found = self._answered(
            context,
            "PutFileSetPage",
            lambda: _answer(
                self.service.put_page(principal, ident, request.data, limits=self.limits)
            ),
        )
        logger.info("Page accepted file_set_id=%s pages=%d", ident, found.pages)
        return found

    def upload_links(
        self, principal: Principal, request: execution_pb2.GetFileSetUploadLinksRequest, context
    ) -> execution_pb2.FileSetLinks:
        """`GetFileSetUploadLinks`: the links of a page from the place `after` on, as many
        as answer under `ANSWER_BYTES`. The rest is asked for with the `next_after` given."""
        ident = _set_id(context, request.file_set_id)
        self._page_number(context, request.number)
        if request.after < 0:
            _refused(context, grpc.StatusCode.INVALID_ARGUMENT, AFTER_MESSAGE)
        answer = self._answered(
            context,
            "GetFileSetUploadLinks",
            lambda: _cut(
                self.service.upload_links(principal, ident, request.number), request.after
            ),
        )
        logger.info(
            "Links given file_set_id=%s page=%d links=%d",
            ident,
            request.number,
            len(answer.links),
        )
        return answer

    def missing(
        self, principal: Principal, request: execution_pb2.GetFileSetMissingFilesRequest, context
    ) -> execution_pb2.FileSetFiles:
        """`GetFileSetMissingFiles`: the files of a page that are not in the file store
        with the size of their record."""
        ident = _set_id(context, request.file_set_id)
        self._page_number(context, request.number)
        answer = self._answered(
            context,
            "GetFileSetMissingFiles",
            lambda: _files(self.service.missing(principal, ident, request.number)),
        )
        logger.info(
            "Files missing file_set_id=%s page=%d files=%d",
            ident,
            request.number,
            len(answer.files),
        )
        return answer

    def seal(
        self, principal: Principal, request: execution_pb2.SealFileSetRequest, context
    ) -> execution_pb2.FileSet:
        """`SealFileSet`: seals a file set with the hash of its manifest, kept or not. The
        file set is answered as it stands: sealed, or as it was when the seal was refused."""
        ident = _set_id(context, request.file_set_id)
        if not _HEX.fullmatch(request.manifest_sha256):
            _refused(context, grpc.StatusCode.INVALID_ARGUMENT, HASH_MESSAGE)
        sealed = self._answered(
            context,
            "SealFileSet",
            lambda: _answer(
                self.service.seal(
                    principal,
                    ident,
                    request.manifest_sha256,
                    limits=self.limits,
                    kept=request.kept,
                )
            ),
        )
        logger.info("File set sealed file_set_id=%s kept=%s", ident, request.kept)
        return sealed

    def get(
        self, principal: Principal, request: execution_pb2.GetFileSetRequest, context
    ) -> execution_pb2.FileSet:
        """`GetFileSet`: a file set as its caller may see it."""
        _set_id(context, request.file_set_id)
        found = self._answered(
            context, "GetFileSet", lambda: _answer(self.service.get(principal, request.file_set_id))
        )
        logger.info("File set read file_set_id=%s", found.file_set_id)
        return found

    def list(
        self, principal: Principal, request: execution_pb2.ListFileSetsRequest, context
    ) -> execution_pb2.FileSetList:
        """`ListFileSets`: the file sets of the Project, newest first, at most
        `LIST_ROWS` at a time. A page that is full names its last file set in
        `next_after`. The bytes the file sets of the Project hold together come with
        the first page only."""
        after = _after_id(context, request.after)
        project_id = self._project_of(context)
        answer = self._answered(
            context,
            "ListFileSets",
            lambda: _listed(
                self.service.list(principal, project_id, after=after),
                None if after is not None else self.service.held_bytes(principal, project_id),
            ),
        )
        logger.info(
            "File sets listed project_id=%s file_sets=%d", project_id, len(answer.file_sets)
        )
        return answer

    def pages(
        self, principal: Principal, request: execution_pb2.GetFileSetPagesRequest, context
    ) -> execution_pb2.FileSetPages:
        """`GetFileSetPages`: the hash of each page of the manifest the Controller
        accepted, by number of page. The answer holds no path."""
        ident = _set_id(context, request.file_set_id)
        answer = self._answered(
            context, "GetFileSetPages", lambda: _hashes(self.service.pages(principal, ident))
        )
        logger.info("File set pages read file_set_id=%s pages=%d", ident, len(answer.page_sha256))
        return answer

    def files(
        self, principal: Principal, request: execution_pb2.GetFileSetFilesRequest, context
    ) -> execution_pb2.FileSetFilesPage:
        """`GetFileSetFiles`: the records of page `number` of the manifest of a file
        set that is ready, each with the place of its file in the set. The number of
        the page after comes from one read of the pages, under the same right,
        which writes no event. The pages are read first: the records are read only
        when that read ended well, so no event of a read stands with an error for
        its answer. The number is absent when this page is the last. The largest
        answer measured is 91,870 bytes, for 1,000 records of a path of 17
        characters; a page of paths of 1,024 bytes is over its 1 MiB and is not
        accepted, so the answer stays under the size of a message of the gateway.
        """
        ident = _set_id(context, request.file_set_id)
        self._page_number(context, request.number)
        # The pages are read first, as the two reads are made in the order of the
        # arguments.
        answer = self._answered(
            context,
            "GetFileSetFiles",
            lambda: _records(
                self.service.pages(principal, ident),
                self.service.manifest_page(principal, ident, request.number),
                request.number,
            ),
        )
        logger.info(
            "Files listed file_set_id=%s page=%d files=%d", ident, request.number, len(answer.files)
        )
        return answer

    def download_links(
        self, principal: Principal, request: execution_pb2.GetFileSetDownloadLinksRequest, context
    ) -> execution_pb2.FileSetLinks:
        """`GetFileSetDownloadLinks`: one link to download a file for each record of
        page `number` of a file set that is ready, from the place `after` on, as many
        as answer under `ANSWER_BYTES`. The links are counted in the line of the log
        and are written nowhere."""
        ident = _set_id(context, request.file_set_id)
        self._page_number(context, request.number)
        if request.after < 0:
            _refused(context, grpc.StatusCode.INVALID_ARGUMENT, AFTER_MESSAGE)
        answer = self._answered(
            context,
            "GetFileSetDownloadLinks",
            lambda: _cut(
                self.service.download_links(principal, ident, request.number), request.after
            ),
        )
        logger.info(
            "Links to download given file_set_id=%s page=%d links=%d",
            ident,
            request.number,
            len(answer.links),
        )
        return answer

    def set_kept(
        self, principal: Principal, request: execution_pb2.SetFileSetKeptRequest, context
    ) -> execution_pb2.FileSet:
        """`SetFileSetKept`: marks a file set that is ready kept, so that it does not
        expire, or not kept. Answers the file set as it stands after."""
        ident = _set_id(context, request.file_set_id)
        answer = self._answered(
            context,
            "SetFileSetKept",
            lambda: _answer(
                self.service.set_kept(principal, ident, request.kept, limits=self.limits)
            ),
        )
        logger.info("File set kept changed file_set_id=%s kept=%s", ident, request.kept)
        return answer

    def days(
        self, principal: Principal, request: execution_pb2.GetProjectFileDaysRequest, context
    ) -> execution_pb2.ProjectFileDays:
        """`GetProjectFileDays`: the days that apply to a file set of the Project
        that is not kept: those the Project set, or else those of the deployment."""
        project_id = self._project_of(context)
        answer = self._answered(
            context,
            "GetProjectFileDays",
            lambda: _days(self.service.days(principal, project_id), self.limits),
        )
        logger.info("File days read project_id=%s", project_id)
        return answer

    def delete(
        self, principal: Principal, request: execution_pb2.DeleteFileSetRequest, context
    ) -> execution_pb2.FileSet:
        """`DeleteFileSet`: asks for the deletion of a file set and answers it as it
        stands after. With `remove_names`, the names go with the deletion: the names
        are removed first. When the store refuses because the file set is neither
        `deleting` nor `deleted`, the deletion is asked with the names."""
        ident = _set_id(context, request.file_set_id)
        answer = self._answered(
            context,
            "DeleteFileSet",
            lambda: _answer(_deleted(self.service, principal, ident, request.remove_names)),
        )
        logger.info(
            "File set deletion asked file_set_id=%s remove_names=%s", ident, request.remove_names
        )
        return answer
