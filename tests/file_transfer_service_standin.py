"""A stand-in of the service of the Controller that keeps a file set in its
memory, for the tests of a send of a folder (#527, PR 4b-2b).

Why it exists: the acts of a send depend on one another (a page accepted, the
files that are missing, the seal), which the stand-in of one act at a time
(`file_set_service_standin.py`) cannot hold. This one keeps one file set: its
pages accepted, the records of their files and its state. For the acts that need
the file store it calls the real `nest.file_objects.FileSetObjects` over the
store of the test, so the links, the sizes and the faults of the files are those
of the real code.

What it is not: the service. No SQL is made, no right is checked and one set
alone is kept.
"""

from __future__ import annotations

import builtins
from datetime import UTC, datetime
from typing import Any, cast

import grpc
from file_set_service_standin import FileSetServiceStandIn
from file_store_standin import FileStore
from test_file_set_rpc import LIMITS, PRINCIPAL, PROJECT, SET

from nest import file_objects, manifest
from nest.authz import FileSetService, FileSetView
from nest.authz.file_sets import FileRecord, MissingFile

# The classes the service raises, which `FileSetRpc` ends as a refusal.
from nest.db.file_sets import (
    FileSetHashError,
    FileSetNotFoundError,
    FileSetStateError,
    Page,
)
from nest.errors import ERROR_KIND_METADATA
from nest.file_set_rpc import FileSetRpc
from nest.files import FileBucketClient
from nest.proto import execution_pb2_grpc

ACTS = {
    "CreateFileSet": "create",
    "GetFileSet": "get",
    "ListFileSets": "list",
    "PutFileSetPage": "put_page",
    "GetFileSetUploadLinks": "upload_links",
    "GetFileSetMissingFiles": "missing",
    "SealFileSet": "seal",
    "GetFileSetPages": "pages",
    "GetFileSetFiles": "files",
    "GetFileSetDownloadLinks": "download_links",
    "SetFileSetKept": "set_kept",
    "DeleteFileSet": "delete",
    "GetProjectFileDays": "days",
}
"""The act of the service behind each call of the protocol a send or a
download makes; a test may end any of them by itself."""


def client_of(store: FileStore) -> FileBucketClient:
    """The client of the bucket over the stand-in of the store."""
    return FileBucketClient(
        bucket=store.bucket,
        region="us-east-1",
        access_key_id="testing",
        secret_access_key="secret",
        endpoint_url=store.endpoint_url,
        path_style=True,
        link_seconds=900,
    )


# The words of the service (`authz/file_sets.py`) for a call made on a file
# set that is not in the state it asks for.
_NO_UPLOADING = "A file set that is {state} is given no upload link and lists no missing file"
_NO_PAGE = "A file set that is {state} takes no page"
_SEALED_ALREADY = (
    "A file set that is ready is sealed already: the hash or the mark of keeping asked "
    "is not the one it has; delete the set and start a new one"
)
_NO_READY = "gives no file list and no download link"
"""The words of the service (`authz/file_sets.py`) for a call made on a file
set that is not ready."""
_NO_SET = "No file set with that ID"
"""The words of the service for a call made on a file set that is not there."""
_NO_PAGE = "of the manifest was not accepted"
"""The words of the service for a page that the file set has not."""


class TransferService(FileSetServiceStandIn):
    """The service of a send for one file set of inputs, in the memory. It
    refuses the calls the service refuses on a file set that is not `uploading`,
    with the words of the service."""

    def __init__(self, store: FileStore) -> None:
        super().__init__()
        self.objects_kept = file_objects.FileSetObjects(client_of(store))
        self.hashes: builtins.list[str] = []
        self.entries: builtins.list[manifest.Entry] = []
        self.state = "uploading"
        self.label = ""
        self.kept = False
        self.listed: builtins.list[FileSetView] | None = None

    def _kept(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))

    def _view(self) -> FileSetView:
        sizes = sum(entry.size for entry in self.entries)
        return FileSetView(
            SET,
            PROJECT,
            "inputs",
            self.state,
            len(self.entries),
            sizes,
            len(self.hashes),
            sizes,
            datetime(2026, 12, 1, tzinfo=UTC),
            self.label,
            manifest_sha256=(
                manifest.manifest_hash(self.hashes) if self.state == "ready" else None
            ),
            kept=self.kept,
            expires_at=(
                None if self.state != "ready" or self.kept else datetime(2026, 12, 31, tzinfo=UTC)
            ),
        )

    def create(
        self, principal: Any, project_id: Any, kind: str, *, limits: Any, label: str = ""
    ) -> Any:
        self._kept("create", principal, project_id, kind, limits=limits, label=label)
        self.label = label
        return self._view()

    def get(self, principal: Any, file_set_id: Any) -> Any:
        self._kept("get", principal, file_set_id)
        return self._view()

    def list(self, principal: Any, project_id: Any, *, after: Any = None) -> Any:
        self._kept("list", principal, project_id, after=after)
        found = [self._view()] if self.listed is None else self.listed
        first = 0
        if after is not None:
            first = next(number for number, row in enumerate(found) if row.id == after) + 1
        return found[first : first + 100]

    def held_bytes(self, principal: Any, project_id: Any) -> Any:
        self._kept("held_bytes", principal, project_id)
        found = [self._view()] if self.listed is None else self.listed
        return sum(row.bytes + row.manifest_bytes for row in found)

    def pages(self, principal: Any, file_set_id: Any) -> Any:
        self._kept("pages", principal, file_set_id)
        when = datetime(2026, 12, 1, tzinfo=UTC)
        return [Page(number, sha256, 0, 0, 0, when) for number, sha256 in enumerate(self.hashes)]

    def put_page(self, principal: Any, file_set_id: Any, data: bytes, *, limits: Any) -> Any:
        self._kept("put_page", principal, file_set_id, data, limits=limits)
        if self.state != "uploading":
            raise FileSetStateError(_NO_PAGE.format(state=self.state))
        entries, number = file_objects.check_page(data)
        if number != len(self.hashes):
            raise FileSetStateError("A page of the manifest is not the next page of the set.")
        if self.objects_kept.put_page(str(file_set_id), number, data):
            self.hashes.append(manifest.page_hash(data))
            self.entries.extend(entries)
        return self._view()

    def _missing(self, set_id: str, number: int) -> builtins.list[MissingFile]:
        first, last = number * manifest.PAGE_FILES, (number + 1) * manifest.PAGE_FILES
        found = self.objects_kept.listed(set_id, first, last)
        return [
            MissingFile(place, entry.path, entry.size, entry.sha256)
            for place, entry in enumerate(self.entries)
            if first <= place < last and found.get(place) != entry.size
        ]

    def missing(self, principal: Any, file_set_id: Any, number: int) -> Any:
        self._kept("missing", principal, file_set_id, number)
        self._open()
        return self._missing(str(file_set_id), number)

    def upload_links(self, principal: Any, file_set_id: Any, number: int) -> Any:
        self._kept("upload_links", principal, file_set_id, number)
        self._open()
        set_id = str(file_set_id)
        first, last = number * manifest.PAGE_FILES, (number + 1) * manifest.PAGE_FILES
        # As the service does: a link for each record of the page, also for a
        # file that the store has got already. The SDK sends the missing ones.
        placed = [
            (place, entry) for place, entry in enumerate(self.entries) if first <= place < last
        ]
        return self.objects_kept.upload_links(set_id, placed)

    def _ready(self, file_set_id: Any, number: int) -> builtins.list[tuple[int, manifest.Entry]]:
        """What the service reads before it answers the files or the links of
        page `number`, in its order: the set is there, is `ready` and has that
        page; then the records of the page with the place of each file in the
        set, read from the records kept here and not from the bucket.
        """
        if str(file_set_id) != str(SET):
            raise FileSetNotFoundError(_NO_SET)
        if self.state != "ready":
            raise FileSetStateError(f"A file set that is {self.state} {_NO_READY}")
        if not 0 <= number < len(self.hashes):
            raise FileSetStateError(f"Page {number} {_NO_PAGE}")
        first = number * manifest.PAGE_FILES
        return [
            (place, entry)
            for place, entry in enumerate(self.entries)
            if first <= place < first + manifest.PAGE_FILES
        ]

    def manifest_page(self, principal: Any, file_set_id: Any, number: int) -> Any:
        """`manifest_page`: the records of page `number` of a set that is
        ready, each with the place of its file in the set."""
        self._kept("manifest_page", principal, file_set_id, number)
        return [
            FileRecord(place, entry.path, entry.size, entry.sha256)
            for place, entry in self._ready(file_set_id, number)
        ]

    def download_links(self, principal: Any, file_set_id: Any, number: int) -> Any:
        """`download_links`: one link for each record of page `number`, signed for
        its file in the bucket alone."""
        self._kept("download_links", principal, file_set_id, number)
        placed = self._ready(file_set_id, number)
        return self.objects_kept.download_links(str(file_set_id), placed)

    def _open(self) -> None:
        """A call that the service answers only while the file set is `uploading`."""
        if self.state != "uploading":
            raise FileSetStateError(_NO_UPLOADING.format(state=self.state))

    def seal(
        self,
        principal: Any,
        file_set_id: Any,
        manifest_sha256: str,
        *,
        limits: Any,
        kept: bool = False,
    ) -> Any:
        self._kept("seal", principal, file_set_id, manifest_sha256, kept=kept, limits=limits)
        if self.state == "ready":
            # The seal asked again must be the one the file set has.
            if manifest_sha256 != manifest.manifest_hash(self.hashes):
                raise FileSetStateError(_SEALED_ALREADY)
            return self._view()
        if manifest_sha256 != manifest.manifest_hash(self.hashes):
            raise FileSetHashError("The hash is not the hash of the pages accepted.")
        # The error of the files is the one the wire ends on, as in the service.
        self.objects_kept.check(str(file_set_id), self.hashes)
        self.state = "ready"
        self.kept = kept
        return self._view()


class TransferServicer(execution_pb2_grpc.ExecutionServiceServicer):
    """The calls a send makes, served over the stand-in with a state as
    `FileSetServicer` serves them. `endings` gives, by the name of a call, how
    its first calls end, in order: a status and a message, the kind of the
    ending after them when the service sends one in its trailer, or `None` for
    a call that goes on; `late` does the same after the act ran, so what it
    did stands and its answer is lost. `requests` holds every request that
    came, by the name of its call."""

    def __init__(self, store: FileStore) -> None:
        self.service = TransferService(store)
        self.rpc = FileSetRpc(cast(FileSetService, self.service), LIMITS)
        self.endings: dict[
            str, builtins.list[tuple[grpc.StatusCode, str] | tuple[grpc.StatusCode, str, str]]
        ] = {}
        self.late: dict[str, builtins.list[tuple[grpc.StatusCode, str]]] = {}
        self.requests: builtins.list[tuple[str, object]] = []

    def __getattribute__(self, name: str) -> Any:
        if name not in ACTS:
            return super().__getattribute__(name)

        def served(request: Any, context: grpc.ServicerContext) -> Any:
            endings = object.__getattribute__(self, "endings").get(name, [])
            kept = object.__getattribute__(self, "requests")
            kept.append((name, request))
            done = sum(asked == name for asked, _ in kept)
            if done <= len(endings) and endings[done - 1] is not None:
                status, message, kind = (*endings[done - 1], None, None)[:3]
                if kind is not None:
                    # As the service ends a call whose reason is a kind Nest knows.
                    context.set_trailing_metadata(((ERROR_KIND_METADATA, kind),))
                context.abort(status, message)
            rpc = object.__getattribute__(self, "rpc")
            answer = getattr(rpc, ACTS[name])(PRINCIPAL, request, context)
            lost = object.__getattribute__(self, "late").get(name, [])
            if done <= len(lost) and lost[done - 1] is not None:
                context.abort(*lost[done - 1])
            return answer

        return served
