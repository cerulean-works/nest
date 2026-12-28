"""A stand-in Controller for the thirteen calls on file sets (#527, PR 4b-2), for the tests of
the SDK.

`FileSetServicer` is served on a server of gRPC at the address of loopback. Its thirteen
methods give a request to the real `nest.file_set_rpc.FileSetRpc` over the stand-in of the
service (`file_set_service_standin.py`), with the caller of a member. So what the tests of
the SDK meet on the wire is what the Controller sends: the limits of the fields, the kinds of
the refusals, their messages and the trailers, and the links cut in pieces.

A test sets `service.answers` and `service.raises` by the name of an act and reads
`service.calls`, as the tests of the calls do. No right is checked here: the stand-in checks
none. The context of gRPC on the server turns an abort into the status, the message and the
trailers of the answer.

How a test serves it: `yield from _serve(FileSetServicer())` inside a fixture, with
`_serve` from `tests/test_project_limits_rpc.py`.
"""

from __future__ import annotations

from typing import cast

from file_set_service_standin import FileSetServiceStandIn
from test_file_set_rpc import LIMITS, PRINCIPAL

from nest.authz import FileSetService
from nest.file_set_rpc import FileSetRpc
from nest.proto import execution_pb2_grpc


class FileSetServicer(execution_pb2_grpc.ExecutionServiceServicer):
    """The thirteen calls on file sets, served as the Controller serves them."""

    def __init__(self, *, objects: object = "on") -> None:
        self.service = FileSetServiceStandIn(objects=objects)
        self.rpc = FileSetRpc(cast(FileSetService, self.service), LIMITS)

    def CreateFileSet(self, request, context):
        return self.rpc.create(PRINCIPAL, request, context)

    def GetFileSet(self, request, context):
        return self.rpc.get(PRINCIPAL, request, context)

    def PutFileSetPage(self, request, context):
        return self.rpc.put_page(PRINCIPAL, request, context)

    def GetFileSetUploadLinks(self, request, context):
        return self.rpc.upload_links(PRINCIPAL, request, context)

    def GetFileSetMissingFiles(self, request, context):
        return self.rpc.missing(PRINCIPAL, request, context)

    def SealFileSet(self, request, context):
        return self.rpc.seal(PRINCIPAL, request, context)

    def ListFileSets(self, request, context):
        return self.rpc.list(PRINCIPAL, request, context)

    def GetFileSetPages(self, request, context):
        return self.rpc.pages(PRINCIPAL, request, context)

    def GetFileSetFiles(self, request, context):
        return self.rpc.files(PRINCIPAL, request, context)

    def GetFileSetDownloadLinks(self, request, context):
        return self.rpc.download_links(PRINCIPAL, request, context)

    def SetFileSetKept(self, request, context):
        return self.rpc.set_kept(PRINCIPAL, request, context)

    def GetProjectFileDays(self, request, context):
        return self.rpc.days(PRINCIPAL, request, context)

    def DeleteFileSet(self, request, context):
        return self.rpc.delete(PRINCIPAL, request, context)
