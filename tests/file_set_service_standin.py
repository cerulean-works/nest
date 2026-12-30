"""
A stand-in for `nest.authz.FileSetService` in the tests of the calls of the file
sets on gRPC (#527, PR 4b-1a).

Why it exists: every act of the service runs SQL of PostgreSQL through a cursor,
so a test of a call that needs no server and no database gives
`nest.file_set_rpc.FileSetRpc` this class instead. It has the methods of the acts
that the calls of PR 4b-1a reach, under the names and the arguments of the class.

How a test sets it: `answers` says what an act answers, by its name; `raises` says
what it raises. The stand-in keeps every call it got in `calls`: the name of the
act, its arguments and its keyword arguments, which a test then reads.

`objects` is `None` for a Controller that has the file store off, as the
attribute of the service is; anything else stands for the rules of the bucket.
What it is not: a check of any right. The right of the caller is decided in the
service and tested there (`tests/test_file_set_access.py`, which needs the
database).
"""

from __future__ import annotations

from typing import Any


class FileSetServiceStandIn:
    """The acts of `nest.authz.FileSetService` as a test sets them."""

    def __init__(self, *, objects: Any = "on") -> None:
        self.objects = objects
        self.answers: dict[str, Any] = {}
        self.raises: dict[str, BaseException] = {}
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def _asked(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """Answers what a test set for the act `name`, or raises it."""
        self.calls.append((name, args, kwargs))
        if name in self.raises:
            raise self.raises[name]
        if name not in self.answers:
            raise AssertionError(f"no answer is set for the act {name}")
        return self.answers[name]

    def create(
        self, principal: Any, project_id: Any, kind: str, *, limits: Any, label: str = ""
    ) -> Any:
        return self._asked("create", principal, project_id, kind, limits=limits, label=label)

    def get(self, principal: Any, file_set_id: Any) -> Any:
        return self._asked("get", principal, file_set_id)

    def pages(self, principal: Any, file_set_id: Any) -> Any:
        return self._asked("pages", principal, file_set_id)

    def manifest_page(self, principal: Any, file_set_id: Any, number: Any) -> Any:
        return self._asked("manifest_page", principal, file_set_id, number)

    def list(self, principal: Any, project_id: Any, *, after: Any = None) -> Any:
        return self._asked("list", principal, project_id, after=after)

    def held_bytes(self, principal: Any, project_id: Any) -> Any:
        return self._asked("held_bytes", principal, project_id)

    def days(self, principal: Any, project_id: Any) -> Any:
        return self._asked("days", principal, project_id)

    def remove_names(self, principal: Any, file_set_id: Any) -> Any:
        return self._asked("remove_names", principal, file_set_id)

    def request_deletion(
        self, principal: Any, file_set_id: Any, *, remove_names: bool = False
    ) -> Any:
        return self._asked("request_deletion", principal, file_set_id, remove_names=remove_names)

    def put_page(self, principal: Any, file_set_id: Any, data: bytes, *, limits: Any) -> Any:
        return self._asked("put_page", principal, file_set_id, data, limits=limits)

    def upload_links(self, principal: Any, file_set_id: Any, number: int) -> Any:
        return self._asked("upload_links", principal, file_set_id, number)

    def missing(self, principal: Any, file_set_id: Any, number: int) -> Any:
        return self._asked("missing", principal, file_set_id, number)

    def download_links(self, principal: Any, file_set_id: Any, number: Any) -> Any:
        return self._asked("download_links", principal, file_set_id, number)

    def set_kept(self, principal: Any, file_set_id: Any, kept: Any, *, limits: Any) -> Any:
        return self._asked("set_kept", principal, file_set_id, kept, limits=limits)

    def seal(
        self,
        principal: Any,
        file_set_id: Any,
        manifest_sha256: str,
        *,
        limits: Any,
        kept: bool = False,
    ) -> Any:
        return self._asked(
            "seal", principal, file_set_id, manifest_sha256, limits=limits, kept=kept
        )
