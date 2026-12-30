"""The frame of the SDK for the calls on file sets and its lower calls (#527, PR 4b-2a).

A send or a download makes hundreds of calls, so an act on the file sets of a Project
opens one channel and keeps one session for the whole act. Before each call the session
is read again, as `client.poll_metadata` reads it before a poll: an access token lives
15 minutes and is refreshed when needed. On a terminal the act signs in first when the
Controller needs a session and none is stored, as `execution._connected` does.

Nothing of a request or of an answer reaches a logger or the text of an error,
and no link reaches a log.

Each lower call takes an open act first. Every call checks its fields before anything
is sent and answers `ValueError` then. A caller that has no act of its own opens one for
its call, as `nest.usage.project_limits` opens a channel for one call.
"""

from __future__ import annotations

import builtins
import contextlib
import dataclasses
import os
import random
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from threading import Event, Lock
from typing import TYPE_CHECKING, Any, Self, cast
from uuid import UUID

import grpc

from . import client, manifest
from ._logging import request_context
from .errors import (
    _FAILED_RPC_ATTRIBUTE,
    ERROR_KIND_METADATA,
    AuthenticationRequiredError,
    ControllerRefusalError,
    FileSetBusyError,
    FileSetError,
    FileSetFilesError,
    FileSetHashError,
    FileSetLimitError,
    FileSetNotFoundError,
    FileSetStateError,
    FileSetUnavailableError,
    FileSetUnknownError,
    FileTransferError,
    RemoteAccessDeniedError,
    RpcTimeoutError,
    UnsupportedFeatureError,
    _connection_phase,
    failed_rpc,
    never_sent,
    rpc_context,
)
from .manifest import PAGE_BYTES, SET_PAGES, has_control
from .polling import Pacer, is_rate_limited
from .project_selection import is_interactive, select_project
from .proto import execution_pb2, execution_pb2_grpc

if TYPE_CHECKING:
    from .config import ClientConfig

_NO_FILE_SETS = "This Nest Controller has no file sets. Ask the operator to update it."
"""What the SDK says to a Controller that predates the calls on file sets."""

_COUNT = "nest-file-set-count"
_PLACES = "nest-file-set-places"
_START_AGAIN = "nest-file-set-start-again"
"""The three trailers of a file fault, named as the Controller names them. A test reads
that the names are the same; the SDK does not import the module of the Controller."""

_ROWS: dict[tuple[str, str | None], type[FileSetError]] = {
    ("NOT_FOUND", "not_found"): FileSetNotFoundError,
    ("FAILED_PRECONDITION", "state"): FileSetStateError,
    ("FAILED_PRECONDITION", "limit"): FileSetLimitError,
    ("FAILED_PRECONDITION", "sets"): FileSetLimitError,
    ("FAILED_PRECONDITION", "manifest_hash"): FileSetHashError,
    ("UNAVAILABLE", "busy"): FileSetBusyError,
    ("UNAVAILABLE", "file_store"): FileSetUnavailableError,
    ("UNAVAILABLE", "file_store_off"): FileSetUnavailableError,
}
"""The class the SDK raises for the status and the kind a call ended with."""

_ACCESS_KINDS = frozenset({"role", "scope", "browser_only"})
"""The kinds of a refusal by a right on a file set."""

_CONTROLLER_KINDS_ON_FILE_SETS = frozenset(
    {
        "busy",
        "file_sets_unavailable",
        "file_store",
        "file_store_off",
        "file_too_large",
        "limit",
        "manifest",
        "manifest_hash",
        "not_found",
        "sets",
        "state",
    }
)
"""The kinds the Controller names on its calls on file sets, beyond the file faults
in [`_FILE_FAULTS`] and the reasons of a right, which the table of the protocol page
names too."""

_KINDS_OF_RIGHTS = frozenset(
    {
        "browser_only",
        "invalid_role",
        "member_not_found",
        "not_a_member",
        "not_found",
        "not_own_run",
        "not_project_admin",
        "owner_by_transfer_only",
        "owner_only",
        "owner_protected",
        "platform_admin_required",
        "platform_not_authorized",
        "provider_denied",
        "role",
        "scope",
        "unknown_action",
    }
)
"""The reasons the authorizer of the Controller names when it refuses a right, as
`nest.authz.policy` writes them."""

_FILE_FAULTS = frozenset({"missing", "size", "page", "place", "unknown", "manifest"})
"""The kinds of a file fault, which answers `FileSetFilesError` with its trailers."""

_KINDS_BEFORE_THE_SERVICE = frozenset(
    {
        "database_unavailable",
        "noninteractive_auth_unavailable",
        "origin_not_allowed",
        "rate_limited",
    }
)
"""The kinds a call on file sets, or the listing of Projects before it, meets before
the service of the file sets runs: the rate of the guard (`rate_limited`) and its
check of the origin (`origin_not_allowed`), the database the sign-in and the listing
read (`database_unavailable`), and a service principal, which is refused with
`noninteractive_auth_unavailable`. The other kinds of the state of the Controller
come from a submission, which no call on file sets makes."""

CONTROLLER_KINDS = (
    _CONTROLLER_KINDS_ON_FILE_SETS | _FILE_FAULTS | _KINDS_OF_RIGHTS | _KINDS_BEFORE_THE_SERVICE
)
"""Every kind the Controller names in its trailer on a call on file sets, or on the
listing of Projects before it. A message comes through only with one of them: with
no kind, or another kind, the error has a text the SDK writes. A kind another call
of the protocol sends is not in it, so a test need not change for one."""


LABEL_CHARACTERS = 200
"""The most characters the name of a file set holds."""

_HEX = "0123456789abcdef"
"""The letters of a hash as the Controller takes it: lowercase."""

PACE_BURST = 20
"""How many calls the SDK sends in a process before its calls are paced."""

PACE_CALLS_A_SECOND = 4
"""How many calls a second the SDK makes on average after its first `PACE_BURST`
calls: it sends `PACE_BURST` calls at once, then `PACE_BURST` more at once every
`PACE_BURST / PACE_CALLS_A_SECOND` seconds. The rate is one for the process, as
`_Rate` says."""

UNMARKED_TRIES = 3
"""How many times a call refused with `RESOURCE_EXHAUSTED` and no kind of the Controller
is sent again. Such a refusal comes from the gateway or from gRPC, which name no time to
wait: the SDK waits 2, 4 and 8 seconds."""

SEAL_DEADLINE = 300.0
"""The deadline of one call of a seal, in seconds, as the ruling on the SDK names it."""

READ_DEADLINE = 30.0
"""The deadline of one call that only reads a file set, the file sets of a Project or
the days of a Project, in seconds, as the ruling on the SDK names it. The
`rpc_timeout` of the config is used instead when it is shorter."""

SEAL_PATIENCE = 1200.0
"""How long in all, in seconds, the SDK asks for the same seal again from its first
call, as the ruling on the SDK names it."""

SEAL_FIRST_WAIT = 2.0
"""The first wait before the same seal is asked again, in seconds; it doubles each
time, up to `SEAL_WAIT_CAP`."""

SEAL_WAIT_CAP = 30.0
"""The longest wait before the same seal is asked again, in seconds."""

_now = time.monotonic
_sleep = time.sleep
"""The clock and the wait of the pacing, by one name each, so that a test moves them."""


@dataclass(frozen=True)
class FileSet:
    """A file set of a Project as its caller may see it.

    Attributes:
        file_set_id (`str`): The ID of the file set.
        project_id (`str`): The Project it belongs to.
        kind (`str`): `inputs` or `artifacts`.
        state (`str`): `uploading`, `collecting`, `ready`, `pending`, `failed`,
            `deleting` or `deleted`.
        files (`int`): How many files the set holds.
        bytes (`int`): How many bytes they hold together.
        pages (`int`): How many pages of the manifest were accepted.
        manifest_bytes (`int`): The bytes of the pages of the manifest.
        created_at (`datetime`): When the file set was made, by the clock of the
            Controller.
        label (`str | None`): The name the caller gave the set; `None` when the
            caller may not read the names of the file set.
        manifest_sha256 (`str | None`): The hash of the manifest once sealed;
            `None` when it is not sealed or the caller may not read names.
        kept (`bool | None`): Whether the set is kept; `None` when the Controller
            predates that field.
        expires_at (`datetime | None`): When an unkept set expires, if it has
            an expiry.
    """

    file_set_id: str
    project_id: str
    kind: str
    state: str
    files: int
    bytes: int
    pages: int
    manifest_bytes: int
    created_at: datetime
    label: str | None
    manifest_sha256: str | None = None
    kept: bool | None = None
    expires_at: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def _read(cls, answer: Any) -> FileSet:
        """The file set of an answer of the protocol."""
        return cls(
            file_set_id=answer.file_set_id,
            project_id=answer.project_id,
            kind=answer.kind,
            state=answer.state,
            files=answer.files,
            bytes=answer.bytes,
            pages=answer.pages,
            manifest_bytes=answer.manifest_bytes,
            created_at=datetime.fromisoformat(answer.created_at),
            label=answer.label if answer.HasField("label") else None,
            manifest_sha256=(
                answer.manifest_sha256 if answer.HasField("manifest_sha256") else None
            ),
            kept=answer.kept if answer.HasField("kept") else None,
            expires_at=(
                datetime.fromisoformat(answer.expires_at) if answer.HasField("expires_at") else None
            ),
        )


@dataclass(frozen=True)
class FileRecord:
    """One file of a page of the manifest, with its place in the file set.

    Attributes:
        place (`int`): Where the file has in the file set.
        path (`str`): Its path in the folder of the sender.
        size (`int`): Its size in bytes.
        sha256 (`str`): The SHA-256 of its content, as 64 lowercase hex letters.
    """

    place: int
    path: str
    size: int
    sha256: str

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def _read(cls, answer: Any) -> FileRecord:
        """The file of a record of the protocol."""
        return cls(answer.place, answer.path, answer.size, answer.sha256)


@dataclass(frozen=True)
class FileLink:
    """A file of a file set with the link to send it or to read it. For an upload,
    `headers` are signed with the link and are sent with it.

    The link and the headers are left out of the text that `repr` writes, and the
    class has no `as_dict`: no line that dumps a value writes a link.

    Attributes:
        place (`int`): Where the file has in the file set.
        path (`str`): Its path in the folder of the sender.
        size (`int`): Its size in bytes.
        sha256 (`str`): The SHA-256 of its content.
        url (`str`): The link, which ends after a time.
        headers (`dict[str, str]`): The headers signed with the link.
    """

    place: int
    path: str
    size: int
    sha256: str
    url: str = field(repr=False)
    headers: dict[str, str] = field(repr=False)

    @classmethod
    def _read(cls, answer: Any) -> FileLink:
        """The file of a link of the protocol."""
        return cls(
            answer.place,
            answer.path,
            answer.size,
            answer.sha256,
            answer.url,
            dict(answer.headers),
        )


@dataclass(frozen=True)
class ProjectFileDays:
    """The days a file set of the Project that is not kept is kept.

    Attributes:
        retention_days (`int`): The days that apply.
        own (`bool`): Whether the Project set its own days.
    """

    retention_days: int
    own: bool

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def _read(cls, answer: Any) -> ProjectFileDays:
        return cls(retention_days=answer.retention_days, own=answer.own)


@dataclass(frozen=True)
class FileSetPage:
    """One page of the file sets of a Project, newest first.

    Attributes:
        file_sets (`tuple[FileSet, ...]`): The sets of the page.
        next_after (`str | None`): The ID of the last file set of the page, to
            ask for the page after it; `None` when this page is the last.
        held_bytes (`int | None`): The bytes the file sets of the Project hold
            together, with the first page alone.
    """

    file_sets: tuple[FileSet, ...]
    next_after: str | None
    held_bytes: int | None

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def _read(cls, answer: Any) -> FileSetPage:
        return cls(
            file_sets=tuple(FileSet._read(found) for found in answer.file_sets),
            next_after=answer.next_after if answer.HasField("next_after") else None,
            held_bytes=answer.held_bytes if answer.HasField("held_bytes") else None,
        )


def _id(text: str) -> str:
    """`text` as the ID of a file set, in the small letters and the short form
    that `str` gives of a UUID however it was written: the names of the
    temporary files of a download are made from it. `ValueError` when it is no
    UUID; nothing was sent then."""
    try:
        found = UUID(text)
    except TypeError, ValueError, AttributeError:
        pass
    else:
        return str(found)
    # Raised outside the block of the `except`, so that the error handled there is
    # not the context of this one.
    raise ValueError("file_set_id is not a valid UUID")


def _hash(text: str) -> str:
    """`text` as the hash of a manifest: 64 lowercase hex letters, or `ValueError`."""
    if not isinstance(text, str) or len(text) != 64 or any(c not in _HEX for c in text):
        raise ValueError("The hash of a manifest is 64 lowercase hex letters.")
    return text


def _number(number: int) -> int:
    """`number` as the number of a page, from 0 to [`manifest.SET_PAGES`] minus
    one, or `ValueError`."""
    if not isinstance(number, int) or isinstance(number, bool) or not 0 <= number < SET_PAGES:
        raise ValueError(f"The number of a page is a whole number from 0 to {SET_PAGES - 1}.")
    return number


def _after(after: int) -> int:
    """`after` as the place of the first link wanted, from 0, or `ValueError`."""
    if not isinstance(after, int) or isinstance(after, bool) or after < 0:
        raise ValueError("after is the place of a file in the file set, from 0.")
    return after


def _label(text: str) -> str:
    """`text` as the name of a file set: at most 200 characters and no control
    character, as the Controller refuses both, or `ValueError`."""
    if not isinstance(text, str) or len(text) > LABEL_CHARACTERS:
        raise ValueError(f"A label has at most {LABEL_CHARACTERS} characters.")
    if has_control(text):
        raise ValueError("A label has no control character.")
    return text


def _page(data: bytes) -> bytes:
    """`data` as one page of the manifest: at most [`manifest.PAGE_BYTES`], or
    `ValueError`."""
    if not isinstance(data, bytes) or len(data) > PAGE_BYTES:
        raise ValueError(f"A page of the manifest is over {PAGE_BYTES} bytes.")
    return data


class _Rate:
    """The rate of the calls of the SDK in this process: when its last `PACE_BURST`
    calls may be sent. One for every act, as a user may make a hundred calls one by one
    and each opens its own act: a rate held by one act would hold for its calls alone.

    It holds nothing else. How often a call that was refused is sent again is counted
    by that call alone, as `_Tries` says: a refusal that was raised cannot reach a call
    made later, and threads cannot use up one another's tries."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sent: deque[float] = deque(maxlen=PACE_BURST)
        """When the last `PACE_BURST` calls may be sent, oldest first."""

    def pace(self) -> float:
        """Notes a call under the lock and answers how many seconds to wait before it is
        sent: none, or the time to `PACE_BURST / PACE_CALLS_A_SECOND` seconds after the
        oldest of the last `PACE_BURST` calls. The caller takes the wait outside the
        lock, so a thread that waits holds up no other thread; as every call is noted
        under the lock, no two calls take one place."""
        with self._lock:
            now = moment = _now()
            if self._sent.maxlen == len(self._sent):
                moment = max(now, self._sent[0] + PACE_BURST / PACE_CALLS_A_SECOND)
            self._sent.append(moment)
        return moment - now


class _Tries:
    """The refusals of one call of the protocol, in a row. One for every call sent, so
    each starts at zero: the refusals of a call answered or raised before count for
    nothing, in the thread that made them and in any other."""

    def __init__(self) -> None:
        self._pacer = Pacer()
        """Counts the refusals with the kind `rate_limited`, in a row."""
        self._unmarked = 0
        """The refusals with `RESOURCE_EXHAUSTED` and no kind, in a row."""

    def again(self, exc: grpc.RpcError) -> float | None:
        """How long to wait before the same call is sent again, or `None` when it is not
        sent again. A call refused with `RESOURCE_EXHAUSTED` did nothing: the limit of
        the Controller, of its gateway or of gRPC refused it before the act. With the
        kind `rate_limited` the SDK waits as the pollers do, for at most
        [`polling.MAX_REFUSALS`] refusals in a row. With no kind it waits 2, 4 and 8
        seconds, for at most [`UNMARKED_TRIES`]. A call that ended another way is not
        sent again: one with any other kind says why, and the same call again changes
        nothing."""
        if cast(grpc.Call, exc).code() != grpc.StatusCode.RESOURCE_EXHAUSTED:
            return None
        if is_rate_limited(exc):
            return self._pacer.after_refusal(exc)
        trailers = dict(cast(grpc.Call, exc).trailing_metadata() or ())
        if ERROR_KIND_METADATA in trailers:
            return None
        self._unmarked += 1
        return 2.0**self._unmarked if self._unmarked <= UNMARKED_TRIES else None


_rate = _Rate()
"""The rate of the calls of the SDK in this process, shared by every act."""


_LISTING_CHANGED = "The Nest session that began this act ended or changed; no Project is listed"


class _Ended(Exception):
    """A call of an act that has an end was not sent: nothing was left to that end.
    Only the act's own caller catches it."""


class _Act:
    """One channel and one session for a whole act on the file sets of a Project. The
    rate of its calls is [`_rate`], that of the process."""

    end: float | None = None
    """When the calls of this act are to end, in seconds on the clock of [`_now`], or
    `None` when they have no end. In an act that has one, [`_Act.send`] caps every
    wait by what is left to it, sends no call when nothing is left and raises
    [`_Ended`], and gives each call no more seconds than are left to it."""

    def __init__(self, config: ClientConfig | None = None) -> None:
        from .config import load_client_config

        self.config = config if config is not None else load_client_config()

    def __enter__(self) -> Self:
        self.session = client._session(self.config, interactive=is_interactive())
        # What the act closes at its end, in the order opposite to the one it opened
        # it in, and at its start when the act could not begin.
        self._open = contextlib.ExitStack()
        self._open.enter_context(request_context())
        self.channel = client._channel(self.config)
        self._open.callback(self.channel.close)
        try:
            self.stub = execution_pb2_grpc.ExecutionServiceStub(self.channel)
            token = self.session.access_token if self.session is not None else None
            self.metadata = client.call_metadata(self.config, token, self._project())
        except BaseException:
            self._open.close()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        self._open.close()

    def _token(self) -> str | None:
        """The token of the session as it stands now, for the listing of the Projects.
        `None` when the act has no session. `AuthenticationRequiredError` when the
        session ended or is another User's now: nothing is sent then, as for a call
        that [`client.poll_metadata`] finds without its session."""
        if self.session is None:
            return None
        current = client._session(self.config, interactive=False)
        if current is None or current.user_id != self.session.user_id:
            raise AuthenticationRequiredError(_LISTING_CHANGED)
        return current.access_token

    def _project(self) -> str | None:
        """The Project the calls of the act name, or `None` when no Project is chosen
        here: `NEST_PROJECT_ID` is set, or there is no session. Else the Controller is
        asked for its Projects, as `client.session_metadata` asks. That call is a call
        like those of `send`: it takes a place in the rate of the process, and it is
        sent again after a refusal for the rate, with the same bounds. Before each of
        its calls the session is read again: nothing is sent after it changed or
        ended, and the call carries the token as it stands then."""
        if self.config.project_id is not None or self.session is None:
            return None
        tries = _Tries()
        while True:
            wait = _rate.pace()
            if wait > 0:
                _sleep(wait)
            try:
                choice = select_project(
                    self.config,
                    self.channel,
                    self._token(),
                    self.session.user_id,
                    interactive=is_interactive(),
                )
            except grpc.RpcError as exc:
                wait = tries.again(exc)
                if wait is not None:
                    _sleep(wait)
                    continue
                error = _failed(exc, self, self.config.rpc_timeout)
            else:
                return choice.project_id if choice is not None else None
            # Raised outside the block of the `except`, so that the error handled
            # there is not the context of this one.
            raise error

    def read(self, name: str, request: Any) -> Any:
        """One call that only reads, sent as `send` sends it, with the deadline of a
        read: [`READ_DEADLINE`] seconds, or less when the `rpc_timeout` of the config
        is shorter. The call submits nothing, so it is safe to make it again."""
        return self.send(name, request, timeout=min(READ_DEADLINE, self.config.rpc_timeout))

    def _left(self) -> float | None:
        """The seconds left to the end of this act, `0.0` when nothing is left, or
        `None` when the act has no end."""
        if self.end is None:
            return None
        return max(0.0, self.end - _now())

    def _pause(self, wait: float) -> None:
        """Sleeps `wait` seconds before a call is sent again. What is left to the end
        of this act is read right before the sleep, never taken from before a call
        that took time: the sleep is cut to what is left. [`_Ended`] when nothing is
        left, then or when the sleep used up the rest: no sleep is taken then."""
        left = self._left()
        if left == 0.0:
            raise _Ended
        _sleep(wait if left is None else min(wait, left))
        if self._left() == 0.0:
            raise _Ended

    def change(self, name: str, request: Any, unknown: str) -> Any:
        """One call that changes something, sent as `send` sends it. `unknown` is what
        the error says when the call ended and the SDK cannot say whether the
        Controller made the change."""
        return self.send(name, request, unknown=unknown)

    def send(
        self, name: str, request: Any, *, timeout: float | None = None, unknown: str | None = None
    ) -> Any:
        """One call of the protocol `name`, with the session as it stands when it is
        sent. The answer is the message of the protocol as it came.

        A call that changes something (`unknown`) is sent again only after a refusal
        with the kind `rate_limited`, which came before the Controller ran it. When
        such a call ends another lost or unclear way, [`_unclear`], the error is
        `FileSetUnknownError` with the text `unknown`: the raw error is left out, so
        that nothing from the wire reaches the one who catches it."""
        limit = self.config.rpc_timeout if timeout is None else timeout
        tries = _Tries()
        while True:
            left = self._left()
            if left == 0.0:
                raise _Ended
            wait = _rate.pace()
            if wait > 0:
                self._pause(wait)
            metadata = client.poll_metadata(self.config, self.metadata, self.session)
            # Read after the session was read again: making its token new takes time.
            left = self._left()
            if left == 0.0:
                raise _Ended
            deadline = limit if left is None else min(limit, left)
            try:
                # The error of a call is handled outside the block of `rpc_context`, so
                # that block names the call on it: a read that came to its deadline then
                # says which call that was.
                with rpc_context(f"the file set call ({name})", deadline):
                    answer = getattr(self.stub, name)(request, timeout=deadline, metadata=metadata)
            except grpc.RpcError as exc:
                wait = tries.again(exc) if unknown is None or is_rate_limited(exc) else None
                if wait is None:
                    # A write that was never sent reached the Controller not: it
                    # says so as a lost connection, not as an outcome not known.
                    # That is read only with `UNAVAILABLE`: on another status the
                    # words of gRPC for a connection never made say nothing.
                    lost = unknown is not None and _unclear(exc)
                    call = cast(grpc.Call, exc)
                    unsent = call.code() == grpc.StatusCode.UNAVAILABLE and never_sent(
                        call.details()
                    )
                    if lost and unsent:
                        error = _failed(exc, self, deadline, unknown)
                    elif lost:
                        status = cast(grpc.Call, exc).code().name
                        error = FileSetUnknownError(unknown, status=status)
                    else:
                        error = _failed(exc, self, deadline, unknown)
                    break
                self._pause(wait)
                continue
            else:
                return answer
        # Raised outside the block of the `except`, so that the error handled there
        # is not the context of this one.
        raise error


_REFUSED_BEFORE = frozenset(
    {
        grpc.StatusCode.ALREADY_EXISTS,
        grpc.StatusCode.FAILED_PRECONDITION,
        grpc.StatusCode.INVALID_ARGUMENT,
        grpc.StatusCode.NOT_FOUND,
        grpc.StatusCode.OUT_OF_RANGE,
        grpc.StatusCode.PERMISSION_DENIED,
        grpc.StatusCode.UNAUTHENTICATED,
        grpc.StatusCode.UNIMPLEMENTED,
    }
)
"""The statuses with which the Controller refuses a call before anything ran."""

_SURE_KINDS = frozenset({"busy", "file_store", "file_store_off", "database_unavailable"})
"""The kinds of an `UNAVAILABLE` answer of the Controller on a call that changes
something. Each says that nothing was changed: the Controller names its kind, and
its text says that the call was not run."""


def _unclear(exc: grpc.RpcError) -> bool:
    """Whether a call that changes something ended in `exc` in a way that does not
    say whether the Controller made the change: a deadline, a connection that
    failed, a refusal with no kind that came from the gateway or from gRPC, or a
    status the SDK has no row for. An answer of the Controller that names its kind,
    and a status that refuses the call before anything ran, say that nothing was
    changed."""
    call = cast(grpc.Call, exc)
    status = call.code()
    if status == grpc.StatusCode.UNAVAILABLE:
        trailers = dict(call.trailing_metadata() or ())
        return trailers.get(ERROR_KIND_METADATA) not in _SURE_KINDS
    if status == grpc.StatusCode.RESOURCE_EXHAUSTED:
        return not is_rate_limited(exc)
    return status not in _REFUSED_BEFORE


def _is_whole(text: str) -> bool:
    """Whether `text` is a whole number as the Controller sends one."""
    return text.isdecimal() and len(text) <= 18


def _file_fault(message: str, kind: str, name: str, trailers: dict[str, str]) -> FileSetFilesError:
    """The error of a file fault with its three trailers. A trailer that is absent, or
    that holds another text than the Controller sends, counts as absent. One part that
    is not a whole number makes the trailer of the places count as absent as a whole."""
    listed = (trailers.get(_PLACES) or "").split(",")
    count = trailers.get(_COUNT) or ""
    return FileSetFilesError(
        message,
        kind,
        name,
        count=int(count) if _is_whole(count) else 0,
        places=tuple(int(part) for part in listed) if all(_is_whole(p) for p in listed) else (),
        start_again=trailers.get(_START_AGAIN) == "true",
    )


_UNNAMED = (
    "Nest Controller ended this call with {status} and no kind that Nest knows, so "
    "its message is not passed on."
)
"""What the SDK says of a call that ended with no kind the Controller names. Nothing
of the call that ended is kept: neither its message nor its trailers."""


class _StatusOnly(grpc.RpcError):
    """A call that ended, as far as the hint of a sign-in or of a timeout reads it:
    its status, and the name and the deadline of its RPC. It has no trailer and no
    details, so that hint is Nest's own text and nothing of the wire reaches it."""

    def __init__(self, exc: grpc.RpcError) -> None:
        self._status = cast(grpc.Call, exc).code()
        failed = failed_rpc(exc)
        if failed is not None:
            setattr(self, _FAILED_RPC_ATTRIBUTE, failed)

    def code(self) -> grpc.StatusCode:
        return self._status

    def trailing_metadata(self) -> tuple[tuple[str, str], ...]:
        return ()

    def details(self) -> str:
        return ""


_NONE_SENT = "failed to connect to all addresses"
"""The words of gRPC that say no connection was made. Given to `errors.connection_error`
as the details, they make it write its sentence for a call that reached nothing."""

_NO_DETAILS = "(UNAVAILABLE: no details)."
"""How the first line of the text of `errors.connection_error` ends when no details
were given to it."""


def _connection_error(exc: grpc.RpcError, act: _Act, unknown: str | None) -> ConnectionError:
    """The error for a call that ended `UNAVAILABLE` with no kind the Controller names:
    the words Nest writes for this kind of address and for the phase of the connection
    that gRPC's details name. The details themselves never reach the error. A call
    that changes something (`unknown`) which was never sent is said to have reached
    the Controller not."""
    call = cast(grpc.Call, exc)
    phase, sent_none = _connection_phase(call.details())

    def said(details: str | None, submits: bool) -> tuple[str, ...]:
        """The lines of the text Nest writes for this address, as `details` name the
        phase and `submits` says whether a call that changes something is told apart."""
        return tuple(
            str(
                client.connection_error(
                    act.config.address,
                    details,
                    hosted_profile=act.config.profile == "hosted",
                    tls=act.config.tls,
                    submits=submits,
                )
            ).split("\n")
        )

    lines = said(None, False)
    if phase is not None:
        # After what ends the line, as `errors.connection_error` writes it: no space
        # before the colon.
        lines = (
            lines[0].replace(f" {_NO_DETAILS}", f": {phase} (UNAVAILABLE)."),
            *lines[1:],
        )
    if unknown is not None and sent_none:
        lines = (*lines[:1], said(_NONE_SENT, True)[1], *lines[2:])
    return ConnectionError("\n".join(lines))


def _unnamed(
    exc: grpc.RpcError, act: _Act, deadline: float, unknown: str | None = None
) -> Exception:
    """The error for a call that ended in `exc` with no kind the Controller names, or
    another kind: a text the SDK writes, with the name of the status. The hints Nest
    writes itself for a sign-in, a timeout and a connection stay, as they hold nothing
    from the wire; the call that ended is not kept with the error. For a sign-in
    and for a timeout the hint is made from the status alone ([`_StatusOnly`]), so a
    kind outside [`CONTROLLER_KINDS`], the details and the other trailers reach it
    not. A call that changes something (`unknown`) that ended `UNAVAILABLE` and was
    never sent raises [`_connection_error`]."""
    status = cast(grpc.Call, exc).code()
    if status in (grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.DEADLINE_EXCEEDED):
        return cast(
            Exception,
            client._controller_error(
                _StatusOnly(exc),
                act.config.address,
                deadline,
                auth_url=act.config.auth_url,
                hosted=act.config.profile == "hosted",
                tls=act.config.tls,
                submits=False,
            ),
        )
    if status == grpc.StatusCode.UNAVAILABLE:
        return _connection_error(exc, act, unknown)
    if status in (grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.NOT_FOUND):
        return RemoteAccessDeniedError(
            f"Nest Controller at {act.config.address} refused the call: {status.name}. "
            "Check NEST_PROJECT_ID and your role in that Project."
        )
    return ControllerRefusalError(status.name, _UNNAMED.format(status=status.name))


def _failed(
    exc: grpc.RpcError, act: _Act, deadline: float, unknown: str | None = None
) -> Exception:
    """The error of the SDK for a call on a file set that ended in `exc`: the class of
    its row for its status and its kind, with the message of the Controller. A status and
    a kind that no row names give the error the SDK has today for a call that submits
    nothing, and a refusal with a status of the client gives `ControllerRefusalError`,
    whose reason is the kind of the trailer when the message ends with no reason.

    The message of the Controller comes through only with a kind it names,
    [`CONTROLLER_KINDS`]. With no kind, or another kind, the error is [`_unnamed`].

    Returns:
        `Exception`: The error to raise. It holds nothing of the call that ended.
    """
    call = cast(grpc.Call, exc)
    trailers = dict(call.trailing_metadata() or ())
    status = call.code()
    name, kind = status.name, trailers.get(ERROR_KIND_METADATA)
    if status == grpc.StatusCode.UNIMPLEMENTED:
        return UnsupportedFeatureError(_NO_FILE_SETS, ("file_sets",))
    if kind not in CONTROLLER_KINDS:
        return _unnamed(exc, act, deadline, unknown)
    message = call.details() or ""
    if (
        isinstance(kind, str)
        and status == grpc.StatusCode.FAILED_PRECONDITION
        and kind in _FILE_FAULTS
    ):
        return _file_fault(message, kind, name, trailers)
    error = _ROWS.get((name, kind))
    if error is not None:
        return error(message, kind, name)
    if status == grpc.StatusCode.PERMISSION_DENIED and kind in _ACCESS_KINDS:
        return RemoteAccessDeniedError(f"{message} [{kind}]")
    if status in client._REFUSAL_STATUSES:
        error = client._refusal(call, status)
        if error.reason is None:
            # The kind of the trailer stands in for the reason at the end of the
            # message, which the Controller did not send.
            return ControllerRefusalError(status.name, error.message, kind)
        # The call that ended is not kept with the error.
        return ControllerRefusalError(status.name, error.message, error.reason)
    error = client._controller_error(
        exc,
        act.config.address,
        deadline,
        auth_url=act.config.auth_url,
        hosted=act.config.profile == "hosted",
        tls=act.config.tls,
        submits=False,
    )
    if error is not None:
        return error
    # A kind the Controller names, with a status the SDK has no error for. Its message
    # may end with the kind, as the error of a refusal does: it is left off then.
    details = message.removesuffix(f" [{kind}]").rstrip() if isinstance(kind, str) else message
    return ControllerRefusalError(status.name, details, kind)


_LIST_AFTER = "after is the file_set_id of the last file set of the page before."
"""What the Controller answers to an `after` that is no ID of a file set."""


def _list_after(after: str) -> str:
    """`after` as the ID of the last file set of the page before, or `ValueError`."""
    try:
        UUID(after)
    except TypeError, ValueError, AttributeError:
        pass
    else:
        return after
    # Raised outside the block of the `except`, so that the error handled there is
    # not the context of this one.
    raise ValueError(_LIST_AFTER)


def get(act: _Act, file_set_id: str) -> FileSet:
    """The file set `file_set_id` as its caller may see it. Nothing is sent when
    `file_set_id` is no UUID (`ValueError`)."""
    asked = execution_pb2.GetFileSetRequest(file_set_id=str(_id(file_set_id)))
    return FileSet._read(act.read("GetFileSet", asked))


def pages(act: _Act, file_set_id: str) -> tuple[str, ...]:
    """The hash of each page of the manifest the Controller accepted, by number of
    page. Nothing is sent when a field is over its bound (`ValueError`)."""
    asked = execution_pb2.GetFileSetPagesRequest(file_set_id=str(_id(file_set_id)))
    return tuple(act.send("GetFileSetPages", asked).page_sha256)


def missing(act: _Act, file_set_id: str, number: int) -> tuple[FileRecord, ...]:
    """The records of the files of the page `number` that are not in the file store
    with the size of their record. Nothing is sent when a field is over its bound
    (`ValueError`)."""
    asked = execution_pb2.GetFileSetMissingFilesRequest(
        file_set_id=str(_id(file_set_id)), number=_number(number)
    )
    answer = act.send("GetFileSetMissingFiles", asked)
    return tuple(FileRecord._read(record) for record in answer.files)


def list(act: _Act, *, after: str | None = None) -> FileSetPage:
    """The file sets of the Project, newest first, at most 100 at a time: a full page
    names its last file set in `next_after`. Nothing is sent when `after` is no ID
    (`ValueError`)."""
    asked = execution_pb2.ListFileSetsRequest()
    if after is not None:
        asked.after = str(_list_after(after))
    return FileSetPage._read(act.read("ListFileSets", asked))


def days(act: _Act) -> ProjectFileDays:
    """The days a file set of the Project that is not kept is kept."""
    return ProjectFileDays._read(
        act.read("GetProjectFileDays", execution_pb2.GetProjectFileDaysRequest())
    )


def files(act: _Act, file_set_id: str, number: int) -> tuple[tuple[FileRecord, ...], int | None]:
    """The records of the page `number` of the manifest of a set that is ready, and
    the number of the page after it, or `None` when this page is the last. Nothing
    is sent when a field is over its bound (`ValueError`)."""
    asked = execution_pb2.GetFileSetFilesRequest(
        file_set_id=str(_id(file_set_id)), number=_number(number)
    )
    answer = act.send("GetFileSetFiles", asked)
    after = answer.next_number if answer.HasField("next_number") else None
    return tuple(FileRecord._read(record) for record in answer.files), after


def _not_listed(text: str, path: str | None = None, place: int | None = None) -> FileTransferError:
    """The error that ends a download before anything is written because the
    files of the file set, as the Controller lists them, are not the ones of
    the manifest that it accepted."""
    return FileTransferError(
        f"The files of the file set, as the Controller lists them, are not those of the "
        f"manifest that it accepted: {text} Nothing was written.",
        path,
        place,
    )


def listed(act: _Act, file_set_id: str) -> tuple[manifest.Entry, ...]:
    """Every file of the file set `file_set_id`, in the order of their places,
    read and checked before the first byte of a download of it is written.

    Every page of the files is read ([`files`]) until no page follows. A file
    that is in parts ends the reading at its page. Each page is built again
    from its records as [`manifest.page`] writes it, and its SHA-256 is
    compared with the hash of that page in the answer of [`pages`], in the
    order of the pages. The pages are then checked as a whole manifest is
    ([`manifest.check_manifest`]). Each link to download a file is compared
    with the result by its place, its path, its size and its SHA-256 before it
    is used.

    Raises:
        `errors.FileTransferError`: A file of the set is in parts, which
            cannot be downloaded yet; a page built again from its records is
            not the page whose hash the Controller accepted; the answer holds
            another number of pages than the hashes do; or the records are
            not those of a manifest. The path of the file is named.
        `ValueError`: The ID of the file set is not a UUID; nothing is sent.
        The errors of the calls: a file set that is not there or is not ready.
    """
    try:
        return sum(_listed(act, file_set_id), ())
    except FileTransferError as error:
        _names(error, file_set_id)
        raise


def _listed(act: _Act, file_set_id: str) -> tuple[tuple[manifest.Entry, ...], ...]:
    """The work of [`listed`], for the file set whose ID [`listed`] puts on
    each of its errors: the files of each page, by page, as a download asks
    for its links page by page."""
    hashes = pages(act, file_set_id)
    whole = []  # the pages, as bytes
    found = []  # the files of each page
    number = 0
    while True:
        records, after = files(act, file_set_id, number)
        for record in records:
            if record.size > manifest.PART_BYTES:
                raise _not_listed(
                    f"the file {manifest.shown(record.path)} is in parts, and a file in "
                    "parts cannot be downloaded yet.",
                    record.path,
                    record.place,
                )
        page = [manifest.Entry(record.path, record.size, record.sha256) for record in records]
        data = manifest.page(page, number)
        if number >= len(hashes) or manifest.page_hash(data) != hashes[number]:
            raise _not_listed(f"page {number} is not the page whose hash it accepted.")
        whole.append(data)
        found.append(tuple(page))
        if after is None:
            break
        if after != number + 1:
            raise _not_listed(f"page {after} comes where page {number + 1} is due.")
        number = after
    if len(whole) != len(hashes):
        raise _not_listed(
            f"it accepted {len(hashes)} page{'' if len(hashes) == 1 else 's'} and lists "
            f"the files of {len(whole)}."
        )
    try:
        manifest.check_manifest(whole)
    except manifest.InvalidManifest as refused:
        raise _not_listed(f"{refused} This is not a manifest.") from None
    return tuple(found)


def _flag(name: str, value: object) -> bool:
    """`value` as a flag named `name`, or `ValueError`."""
    if not isinstance(value, bool):
        raise ValueError(f"{name} is True or False.")  # noqa: TRY004
    return value


def create(act: _Act, *, label: str = "") -> FileSet:
    """A new file set of inputs in the Project of the act, in the state
    `uploading`, named `label`. Nothing is sent when a field is over its bound
    (`ValueError`). When the call ends and the SDK cannot say whether the set was
    made, `FileSetUnknownError` names a read to look with first."""
    asked = execution_pb2.CreateFileSetRequest(kind="inputs", label=_label(label))
    named = NAMED_BY.format(label=label) if label else NAMED_BY_NO_LABEL
    return FileSet._read(act.change("CreateFileSet", asked, CREATED_OR_NOT.format(named=named)))


CREATED_OR_NOT = (
    "Nest cannot say whether the file set was made: the call that makes it ended "
    "without an answer that says. Read the file sets of the Project with "
    "`nest.file_sets()` and look for a set that is new there {named}. The answer of "
    "that read is no proof of what this call did."
)
"""What the SDK says when it cannot say whether a file set was made. Made twice,
there are two file sets."""

NAMED_BY = (
    "with the label {label}; the label is a way to find the set, as another sender "
    "may have made a set with that label"
)
NAMED_BY_NO_LABEL = "with no name"
"""How the text above says which set to look for. The SDK names the label it asked
for, as another sender may have made a newer set in the same Project."""


def put_page(act: _Act, file_set_id: str, data: bytes) -> FileSet:
    """The next page of the manifest of the file set, `data`; the file set is
    answered as it stands after the page was accepted. Nothing is sent when a field
    is over its bound (`ValueError`). When the call ends and the SDK cannot say
    whether the page was put, `FileSetUnknownError` names a read to look with
    first."""
    asked = execution_pb2.PutFileSetPageRequest(file_set_id=str(_id(file_set_id)), data=_page(data))
    return FileSet._read(
        act.change("PutFileSetPage", asked, PAGE_OR_NOT.format(file_set_id=str(_id(file_set_id))))
    )


PAGE_OR_NOT = (
    "Nest cannot say whether the page was added to the manifest of the file set "
    "{file_set_id}: the call that sends it ended without an answer that says. Read "
    "the set with `nest.file_set({file_set_id!r})`: its `pages` says how many pages of "
    "its manifest were accepted. The answer of that read is no proof of what this "
    "call did."
)
"""What the SDK says when it cannot say whether a page was accepted."""


def _links(answer: Any) -> tuple[tuple[FileLink, ...], int | None]:
    """The links of an answer of the protocol and the place to ask the rest from,
    or `None` when the answer holds the last of them."""
    after = answer.next_after if answer.HasField("next_after") else None
    return tuple(FileLink._read(link) for link in answer.links), after


def upload_links(
    act: _Act, file_set_id: str, number: int, *, after: int = 0
) -> tuple[tuple[FileLink, ...], int | None]:
    """Links to upload the files of the page `number` from the place `after` on, and
    the place to ask the rest of the page from, or `None` when these are the last.
    Nothing is sent when a field is over its bound (`ValueError`)."""
    asked = execution_pb2.GetFileSetUploadLinksRequest(
        file_set_id=str(_id(file_set_id)), number=_number(number), after=_after(after)
    )
    return _links(act.send("GetFileSetUploadLinks", asked))


def download_links(
    act: _Act, file_set_id: str, number: int, *, after: int = 0
) -> tuple[tuple[FileLink, ...], int | None]:
    """Links to download the files of the page `number` of a set that is ready,
    from the place `after` on, and the place to ask the rest from, or `None` when
    these are the last. Nothing is sent when a field is over its bound
    (`ValueError`)."""
    asked = execution_pb2.GetFileSetDownloadLinksRequest(
        file_set_id=str(_id(file_set_id)), number=_number(number), after=_after(after)
    )
    return _links(act.send("GetFileSetDownloadLinks", asked))


def set_kept(act: _Act, file_set_id: str, kept: bool) -> FileSet:
    """Marks a file set that is ready kept, so that it does not expire, or not
    kept; the file set is answered as it stands after. Nothing is sent when a
    field is over its bound (`ValueError`). When the call ends and the SDK cannot
    say whether the mark was set, `FileSetUnknownError` names a read to look with
    first."""
    asked = execution_pb2.SetFileSetKeptRequest(
        file_set_id=str(_id(file_set_id)), kept=_flag("kept", kept)
    )
    return FileSet._read(
        act.change("SetFileSetKept", asked, KEPT_OR_NOT.format(file_set_id=str(_id(file_set_id))))
    )


KEPT_OR_NOT = (
    "Nest cannot say whether the file set {file_set_id} was marked kept or not kept: "
    "the call that marks it ended without an answer that says. Read the set with "
    "`nest.file_set({file_set_id!r})`: its `kept` says whether it is marked kept. The "
    "answer of that read is no proof of what this call did. Someone else may have "
    "changed it since."
)
"""What the SDK says when it cannot say whether the mark `kept` was changed."""


def delete(act: _Act, file_set_id: str, *, remove_names: bool = False) -> FileSet:
    """Asks for the deletion of the file set and answers it as it stands after.
    With `remove_names`, the names of the set go with its deletion. Nothing is
    sent when a field is over its bound (`ValueError`). When the call ends and the
    SDK cannot say whether the deletion was asked for, `FileSetUnknownError` names
    a read to look with first."""
    asked = execution_pb2.DeleteFileSetRequest(
        file_set_id=str(_id(file_set_id)), remove_names=_flag("remove_names", remove_names)
    )
    names = NAMES_OR_NOT if remove_names else ""
    gone = GONE_OR_NOT.format(file_set_id=str(_id(file_set_id)), names=names)
    return FileSet._read(act.change("DeleteFileSet", asked, gone))


GONE_OR_NOT = (
    "Nest cannot say whether the deletion of the file set {file_set_id} was asked for: "
    "the call that asks for it ended without an answer that says. Read the set with "
    "`nest.file_set({file_set_id!r})`: its state says whether the deletion was asked "
    "for. The answer of that read is no proof of what this call did.{names}"
)
"""What the SDK says when it cannot say whether a deletion was asked for."""

NAMES_OR_NOT = " The state of a file set does not say whether its names are gone."
"""The sentence the text above adds when the names were to go with the set."""


SEAL_UNSURE = (
    "The seal of the file set {file_set_id} got no answer in 20 minutes, so the set may "
    "still be sealed. Read it with `nest.file_set({file_set_id!r})`: its state is `ready` "
    "when it is sealed. To go on from what was sent, run `nest files upload DIR --resume "
    "{file_set_id}`."
)
"""What the SDK says when the same seal got no answer in `SEAL_PATIENCE` seconds."""


def seal(act: _Act, file_set_id: str, manifest_sha256: str, *, kept: bool = False) -> FileSet:
    """Seals the file set whose manifest has the hash `manifest_sha256`, kept when
    `kept` is true, and answers the set ready. One call has [`SEAL_DEADLINE`]
    seconds. After a lost answer, a deadline or a busy gate the same seal is asked
    again: the Controller answers it with the set sealed. After [`SEAL_PATIENCE`]
    seconds in all, `FileSetStateError` says that the set may still be sealed. Nothing
    is sent when a field is over its bound (`ValueError`). The [`SEAL_PATIENCE`]
    seconds bind the seal as [`_Act.end`] says: no wait of it goes past them, and
    no call is sent or ends after them. The end is taken off the act when the seal
    ends, and the act has the end it had before, so the calls made after it in
    the same act are sent as any call is."""
    asked = execution_pb2.SealFileSetRequest(
        file_set_id=str(_id(file_set_id)),
        manifest_sha256=_hash(manifest_sha256),
        kept=_flag("kept", kept),
    )
    begun = _now()
    before, end = act.end, begun + SEAL_PATIENCE
    done = 0
    try:
        while True:
            act.end = end
            try:
                return FileSet._read(act.send("SealFileSet", asked, timeout=SEAL_DEADLINE))
            except FileSetBusyError, RpcTimeoutError, ConnectionError, _Ended:
                pass
            left = end - _now()
            if left <= 0:
                raise FileSetStateError(SEAL_UNSURE.format(file_set_id=str(file_set_id)))
            done += 1
            _sleep(min(2.0 ** (done - 1) * SEAL_FIRST_WAIT, SEAL_WAIT_CAP, left))
    finally:
        # The end binds the calls of this seal alone, not those the caller makes next.
        act.end = before


def file_set(file_set_id: str) -> FileSet:
    """The file set `file_set_id` of your Project, as you may see it.

    Args:
        file_set_id (`str`): The ID of the file set.

    Returns:
        `FileSet`: The file set.

    Raises:
        `ValueError`: If `file_set_id` is no UUID; nothing was sent then.
        [`errors.FileSetNotFoundError`]: If there is no such file set for you.
        [`errors.UnsupportedFeatureError`]: If the Controller predates the
            calls on file sets.
        [`errors.AuthenticationRequiredError`]: If the Controller requires a
            Nest session and none was accepted.
        `ConnectionError`: If the Controller cannot be reached.
    """
    ident = _id(file_set_id)
    with _Act() as act:
        return get(act, ident)


def file_sets(*, after: str | None = None) -> FileSetPage:
    """The file sets of your Project, newest first, 100 at a time.

    Args:
        after (`str`, *optional*): The ID of the last file set of the page
            before; the first page comes when it is not given.

    Returns:
        `FileSetPage`: The page. A full page names its last file set in
        `next_after`, to ask for the page after it.

    Raises:
        `ValueError`: If `after` is no ID of a file set; nothing was sent then.
        [`errors.UnsupportedFeatureError`]: If the Controller predates the
            calls on file sets.
        [`errors.AuthenticationRequiredError`]: If the Controller requires a
            Nest session and none was accepted.
        `ConnectionError`: If the Controller cannot be reached.
    """
    before = None if after is None else _list_after(after)
    with _Act() as act:
        return list(act, after=before)


def project_file_days() -> ProjectFileDays:
    """How many days a file set of your Project that is not kept stays: what
    the Project set, or what the deployment sets when the Project set nothing.

    Returns:
        `ProjectFileDays`: The days and whether the Project set its own.

    Raises:
        [`errors.UnsupportedFeatureError`]: If the Controller predates the
            calls on file sets.
        [`errors.AuthenticationRequiredError`]: If the Controller requires a
            Nest session and none was accepted.
        `ConnectionError`: If the Controller cannot be reached.
    """
    with _Act() as act:
        return days(act)


LARGEST_JOBS = 16
"""The most files a send of a folder sends at once."""

LINK_TRIES = 3
"""How many links of one file a send tries: the store may refuse a link that ran
out, and the file then gets a new one, at most so many in all. Only a refusal
that comes soon after the link was given counts, as [`LINK_COUNTED_SECONDS`]
says."""

LINK_COUNTED_SECONDS = 30.0
"""How many seconds may lie between the giving of a link and the beginning of
the request that uses it for the refusal of that link to count as one of the
[`LINK_TRIES`] tries. A link whose request began later may have run out while
its file waited: its refusal is not counted, and the file gets a new link in a
new round."""


EMPTY_ROUNDS = 3
"""How many rounds in a row over one page that store no file of it and count
no refusal end the send of that page, as [`_no_store`] says."""


def _no_store(number: int) -> FileSetBusyError:
    """The error that ends the send of page `number` when [`EMPTY_ROUNDS`]
    rounds in a row stored no file of it: each link of it ran out before its
    file was sent, or the store refused it, and no refusal counted."""
    return FileSetBusyError(
        f"The file store stored no file of page {number} in {EMPTY_ROUNDS} rounds in a"
        " row, and no refusal of a link counted: the links run out before their files"
        " are sent, or the store refuses them. Ask again later."
    )


def _no_bytes(number: int) -> FileSetBusyError:
    """The error that ends the download of page `number` when [`EMPTY_ROUNDS`]
    rounds in a row gave no byte of a file of it: each link of it ran out before
    its file was read, or the store refused it, and no refusal counted. It is
    [`_no_store`] with the words of a download."""
    return FileSetBusyError(
        f"The file store gave no byte of a file of page {number} in {EMPTY_ROUNDS} rounds in"
        " a row, and no refusal of a link counted: the links run out before their files"
        " are read, or the store refuses them. Ask again later."
    )


FILE_TRIES = 3
"""How many tries a file gets in all through its link when a try may be mended
by the next ([`file_transfer._Again`]): the store could not be reached or
timed out, the connection broke, the answer was shorter than the size of the
file, or the store answered 429, 500, 502, 503 or 504. Each try begins from
the start of the file. A refusal of a link is counted by [`LINK_TRIES`], not
here."""

PAUSES = (1.0, 4.0)
"""About how many seconds lie between two tries of a file: about a second
before the second try and about four before the third."""

_WAITING = (0.5, 1.5)
"""Between which two numbers the random part of a pause scales [`PAUSES`]."""


def _pause(number: int) -> float:
    """How many seconds to wait before the try number `number` (2 or 3) of a
    file: about [`PAUSES`], each with a random part of at most its half, so that
    the files that waited together do not ask again all at once."""
    return PAUSES[number - 2] * random.uniform(*_WAITING)


def _halt(stopped: Event, seconds: float) -> bool:
    """Waits `seconds`, or less when `stopped` is set meanwhile, and says
    whether it is set then. A test stands this in, so that it takes no
    time."""
    return stopped.wait(seconds)


def _tried(error: Exception) -> Exception:
    """The error of a file after its last try: the error of that try, whose
    text says in a last sentence how many tries were made in all."""
    error.args = (f"{error.args[0]} It was tried {FILE_TRIES} times.",)
    return error


def _whole(name: str, value: object) -> int:
    """`value` as a whole number named `name`, or `TypeError`."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} is a whole number.")
    return value


def _text(name: str, value: object) -> str:
    """`value` as text named `name`, or `TypeError`."""
    if not isinstance(value, str):
        raise TypeError(f"{name} is text.")
    return value


LOST_ANSWERS = 5
"""How many answers of one page may be lost in a row before the send ends with
[`PAGE_LOST`]."""

PAGE_LOST = (
    "Nest cannot say whether page {number} of the manifest of the file set {file_set_id} "
    "was added: the answers of {count} calls that send it in a row were lost. Send the "
    'folder again with file_set_id="{file_set_id}" to take the send up again.'
)
"""What the SDK says when the answers of [`LOST_ANSWERS`] calls that put one
page in a row were lost."""


def _put_pages(act: _Act, ident: str, made: Sequence[bytes], first: int) -> None:
    """Puts the pages of a manifest in the file set from `first` on, one by one.
    When the answer of a call was lost, the pages the Controller accepted are
    read, the SDK waits as it does after a refusal with no kind, and a page is
    sent again only when it was not accepted. After [`LOST_ANSWERS`] answers of
    one page lost in a row, the send ends with `FileSetUnknownError`, which
    names the file set. A page the Controller accepted starts the count again.
    The pages accepted are compared with those of the folder after each lost
    answer, before anything more is sent: a page that is not one of the folder,
    as one another sender put into the file set, ends the send with
    `FileChangedError`.
    The error is raised outside the block that holds the calls that ended: the
    last of their errors is not the cause of it."""
    number = first
    lost = 0
    error: FileSetUnknownError | None = None
    while number < len(made) and error is None:
        page = number
        try:
            put_page(act, ident, made[page])
        except ConnectionError, FileSetUnknownError:
            lost += 1
            if lost == LOST_ANSWERS:
                error = FileSetUnknownError(
                    PAGE_LOST.format(number=page, file_set_id=ident, count=LOST_ANSWERS)
                )
                continue
            # A page whose answer was lost is not known to be in the file set: the
            # pages the Controller accepted are read before any page is sent again,
            # and they are compared with those of the folder before anything more
            # is sent: one that was accepted meanwhile may be another sender's.
            from . import file_transfer

            accepted = pages(act, ident)
            file_transfer.compare_pages(made, accepted)
            number = max(page, len(accepted))
            act._pause(2.0**lost)
            lost = 0 if number != page else lost
        else:
            lost = 0
            number = page + 1
    if error is not None:
        raise error


OnFile = Callable[[FileLink, Callable[[], bool]], None]
"""What is done on one file of a page: given its link and a function that says
whether the round stopped. An upload sends the file from its folder; a download
writes it into its folder."""


def _sent(
    links: Iterable[FileLink],
    done: manifest.Root | Path | OnFile,
    jobs: int,
    tries: dict[int, int],
    entries: Sequence[manifest.Entry],
    issued: dict[int, float],
) -> tuple[FileLink, ...]:
    """Sends the files of `links` from `done`, at most `jobs` at a time, and
    answers the links of the files that were not stored: those whose link the
    store refused and those that did not start. The third refusal of a file
    that counts, any other error, and Ctrl+C in the thread of the caller end
    the round: the files of the round that have not started are then dropped,
    the files being sent stop at their next read and nothing of them is kept
    by the store, and the error is raised then. After the first refusal that
    does not count no more file of the round starts: its link may have run out
    while its file waited, and so may the links of the files that wait still.
    The files being sent go on, and a file that waits between two of its tries
    makes its next try then, through its link. Nothing of a dropped file
    reaches the store. A link that is not the link of the
    file at its place in `entries`, the files of the folder as they were
    walked, ends the send before any file is opened.

    What is done on a file is one try. A try that the next may mend, which
    ends with [`file_transfer._Again`], is made again through the same link
    and from the start of the file, [`FILE_TRIES`] tries in all, with a pause
    of [`_pause`] before each of the next; the time each try began is what
    [`counts`] reads, so a refusal of a link that comes late does not count.
    After the last try the error of that one is raised, as [`_tried`] makes
    it. A refusal of a link is not such a try: it is `FileSetBusyError`,
    raised as it is, and it ends the tries of the file in that round. The
    error of a try that is not to be made again ends the file at once.

    `issued` says when the link of each place was given, on the clock of
    [`_now`]. A refusal counts towards [`LINK_TRIES`] only when the request
    began less than [`LINK_COUNTED_SECONDS`] after that: a link whose file
    waited longer may have run out, and its refusal sends the file to a new
    round with a new link.
    The gate to start files of the round is closed by the worker that sees
    the first refusal that does not count, in its own `except` and before
    its error reaches the thread of the caller: no file starts after that
    refusal, whatever the thread of the caller does then. One lock holds
    while a file is checked against the gate and begun, and while the gate
    is closed.

    `done` is the folder the files of an upload are sent from, or what is
    done on one file of another way, as a download gives it: its link
    and a function that says whether the round stopped. A file counts
    as stored when what was done on it ended well.
    """
    from . import file_transfer

    for link in links:
        file_transfer.checked(link, entries)
    began: dict[int, float] = {}
    failure: Exception | None = None
    stored: set[int] = set()
    stopped = Event()
    no_start = Event()
    """The gate to start files: closed after the first refusal that does not
    count. It is read, and closed, with `gate` held."""
    gate = Lock()
    last = {place for place, count in tries.items() if count == LINK_TRIES - 1}

    if callable(done):
        action = done
    else:

        def sending(link: FileLink, stop: Callable[[], bool]) -> None:
            """The action of an upload: the file is sent from `done`."""
            file_transfer._send_file(link, done, stop=stop)

        action = sending

    def counts(place: int) -> bool:
        """Whether a refusal of the link of `place` counts: its request began
        soon after the link was given."""
        return began[place] - issued.get(place, began[place]) < LINK_COUNTED_SECONDS

    def send(link: FileLink) -> None:
        """Does the action on one file, unless the round stopped, or the
        gate to start files was closed, before it began. A try that the
        next may mend is tried again through the same link, from the start
        of the file, [`FILE_TRIES`] tries in all, with [`_pause`] before
        each of the next: the time the last try began is what [`counts`]
        reads. A round that stops, as another file failed or Ctrl+C came,
        ends a pause at once, and the file is not one that was sent. After
        the last try the error of that one is raised, as [`_tried`] makes
        it, and the round is stopped first, as after any other error."""
        with gate:
            if stopped.is_set() or no_start.is_set():
                return
        error: Exception | None = None
        for number in range(1, FILE_TRIES + 1):
            if number > 1 and _halt(stopped, _pause(number)):
                return
            with gate:
                if stopped.is_set() or (number == 1 and no_start.is_set()):
                    return
                began[link.place] = _now()
            try:
                action(link, stopped.is_set)
                stored.add(link.place)
                return
            except file_transfer._Again as again:
                # Nothing is printed and no other file is told: the next try
                # may mend it.
                error = again.error
            except file_transfer._Stopped:
                # The round stopped, as another file failed or Ctrl+C came: the error
                # of that ends the send, and this file is not one that was sent.
                return
            except FileSetBusyError:
                # A link refused once more ends the send: no other file is to start.
                if not counts(link.place):
                    # A refusal that does not count does not end the send, but
                    # closes the gate: the link may have run out while its file
                    # waited, and so may the links of the files that wait still.
                    with gate:
                        no_start.set()
                elif link.place in last:
                    stopped.set()
                raise
            except BaseException:
                stopped.set()
                raise
        assert error is not None
        # As after any other error of a file: no other file starts while the
        # thread of the caller does not yet have the error.
        stopped.set()
        raise _tried(error)

    sent: dict[Future[None], FileLink] = {}
    pool = ThreadPoolExecutor(max_workers=jobs)
    try:
        sent = {pool.submit(send, link): link for link in links}
        for future in as_completed(sent):
            if future.cancelled():
                continue
            link = sent[future]
            try:
                future.result()
            except FileSetBusyError:
                if not counts(link.place):
                    # The link may have run out while its file waited: the refusal
                    # is not one of the tries of the file. The worker that saw it
                    # closed the gate to start files already: the files that wait
                    # got their links at the same time and start no more. What
                    # did not start is dropped here.
                    for other in sent:
                        other.cancel()
                    continue
                tries[link.place] = tries.get(link.place, 0) + 1
                if tries[link.place] == LINK_TRIES:
                    failure = failure or file_transfer._refused(link, LINK_TRIES)
            except (OSError, ValueError) as error:
                failure = failure or error
            if failure is not None:
                stopped.set()
                for other in sent:
                    other.cancel()
    except BaseException:
        # The error of the thread of the caller, as Ctrl+C: the files that have
        # not started are dropped, and the files being sent stop at their next
        # read.
        stopped.set()
        for other in sent:
            other.cancel()
        raise
    finally:
        # The pool ends here, and not in a `with`: its end waits for the files
        # being sent, which stop only once the round is told to stop.
        pool.shutdown(wait=True, cancel_futures=True)
    if failure is not None:
        raise failure
    return tuple(link for link in links if link.place not in stored)


def _files_sent(
    act: _Act,
    ident: str,
    number: int,
    absent: Iterable[FileRecord],
    done: manifest.Root | Path | OnFile,
    jobs: int,
    entries: Sequence[manifest.Entry],
    *,
    ask: Callable[..., tuple[tuple[FileLink, ...], int | None]] | None = None,
) -> None:
    """Does on the files of page `number` that `absent` names what `done`
    says, through the links `ask` asks for, which are a link for every
    file of the page. Given a folder, the files are sent to the store
    from it: that is a send of a folder. The links are checked against
    `entries`, the files of the page as they were listed, before anything
    is done on a file.

    A round is one pass over the files still waiting on the page, from the
    first of them on, over each answer of the links. Every needed link of an
    answer is used before the next answer is asked for. The pass ends after
    the first answer after which a file was refused, whether that refusal
    counts or not. The files that wait still got their links at the same
    time and waited as long or longer, so they are likely to be refused for
    the same reason. Going on with them after a refusal only spends time, and
    a send in which nothing is refused gains nothing by going on. A file
    whose link the store refused, and one that did not
    start, waits for the next round, which asks for new links from the
    first file waiting on. A refusal that comes
    soon after its link was given counts towards [`LINK_TRIES`]. When
    [`EMPTY_ROUNDS`] rounds in a row store no file and count no refusal, the
    send ends: a page whose links run out before its files are sent would
    else be asked for without end.

    `ask` is the call that asks for the links of the page, from a place
    on: `upload_links` when it is left out, `download_links` for a
    download."""
    if ask is None:
        ask = upload_links
    waiting = {record.place for record in absent}
    tries: dict[int, int] = {}
    issued: dict[int, float] = {}
    empty = 0
    while True:
        kept = counted = 0
        links, after = ask(act, ident, number, after=min(waiting))
        while True:
            for link in links:
                issued[link.place] = _now()
            before = sum(tries.values())
            needed = [link for link in links if link.place in waiting]
            again = _sent(needed, done, jobs, tries, entries, issued)
            waiting -= {link.place for link in needed} - {link.place for link in again}
            kept += len(needed) - len(again)
            counted += sum(tries.values()) - before
            if after is None or again:
                # The last answer of the page, or one after a refusal that does
                # not count: no more file starts with the links of that answer.
                break
            links, after = ask(act, ident, number, after=after)
        if not waiting:
            return
        empty = empty + 1 if not kept and not counted else 0
        if empty == EMPTY_ROUNDS:
            # The words of the error follow the way the links were asked for.
            raise (_no_store if ask is upload_links else _no_bytes)(number)


def _finished(
    act: _Act,
    ident: str,
    made: Sequence[bytes],
    first: int,
    root: manifest.Root | Path,
    jobs: int,
    entries: Sequence[manifest.Entry],
) -> FileSet:
    """Puts the pages of `made` in the file set from `first` on, sends the files
    the store has not got, page by page, and seals the set. A page is asked for
    its links only when it has a file missing."""
    _put_pages(act, ident, made, first)
    for number in range(len(made)):
        absent = missing(act, ident, number)
        if absent:
            _files_sent(act, ident, number, absent, root, jobs, entries)
    whole = manifest.manifest_hash(manifest.page_hash(data) for data in made)
    return seal(act, ident, whole)


def _names(error: Exception, ident: str) -> None:
    """Makes an error that ends a send name the file set `ident` of that send:
    the attribute `file_set_id` is its ID, and a last sentence names it when
    the text of the error is one text that does not name it already. The text
    of an error of the system, which is not one text, is left as it is."""
    vars(error)["file_set_id"] = ident
    first = error.args[0] if error.args else None
    if isinstance(first, str) and ident not in first:
        error.args = (f"{first} The ID of the file set is {ident}.", *error.args[1:])


def send_files(
    directory,
    *,
    label: str = "",
    file_set_id: str | None = None,
    jobs: int = 4,
    exclude=(),
    _command: Callable[[str], str] | None = None,
) -> FileSet:
    """Sends the folder `directory` as a file set of inputs of your Project and
    answers the set, in the state `ready`. With `file_set_id`, the file set that
    was not sealed is taken up again: only the pages it did not accept and the
    files it has not got are sent. Once the file set was made, one line on
    stderr says its ID and how a send that ends before the seal is taken up
    again. For a new set it says how many files and bytes are sent; for a
    non-ready resume those counts describe the whole folder, not necessarily
    the files sent again. An error
    that ends the send after the file set was made, or was given, has its ID
    as `file_set_id` and names it in its last sentence. A file set that is
    `ready` already is answered as it was read: no page is put, no file is
    sent and the seal is not asked. A folder that is not the one of every page
    of that set ends the send with [`errors.FileChangedError`].

    A file whose try the next may mend is tried again through the same
    link and from its start, [`FILE_TRIES`] tries in all, after pauses of
    about [`PAUSES`] seconds: when the file store could not be reached, the
    wait ran out of time, the connection broke in the middle, or the
    store answered one of [`file_transfer.AGAIN`]. A refused link (401 or
    403) waits for a new link in a new round, and every other error ends
    the send with the error of that one try; after the last try that error
    says how many tries were made, and Ctrl+C, or an error of another
    file, ends the wait between two tries at once.

    Args:
        directory: The folder, as text, as bytes or as a path object. It may
            be a link: the folder is opened once, before the walk, as it was
            given, with the links on its way followed, and the files are read
            through that one handle. No link inside it is sent. The handle
            stays open until the send ends.
        label (`str`, *optional*): The name of a new file set. It is not given
            with `file_set_id`: the send ends with `ValueError` before any call.
        file_set_id (`str`, *optional*): The file set to take up again.
        jobs (`int`, *optional*): How many files are sent at once, from 1 to
            [`LARGEST_JOBS`].
        exclude: Patterns on the paths of the files; a file is left out when its
            path, or the path of a folder of its path, matches one.

    Returns:
        `FileSet`: The file set, ready.

    Raises:
        `TypeError`: If `label`, `file_set_id`, `jobs` or `exclude` is of a wrong
            type; nothing was sent then.
        `ValueError`: If a field is over its bound, `directory` is no folder, no
            file is left to send, or the folder has changed since the pages the
            file set accepted. Nothing was sent to the store then. Also when a
            file changed while the files were sent: the send ends before the
            seal, and the files sent before and those being sent then stay in
            the file store; send the folder as a new file set.
        `KeyboardInterrupt`: When Ctrl+C ends the send. The files being sent
            stop at their next block and the files of that round that have not
            started are not sent; the set is not sealed.
        [`errors.FileSetError`]: If the Controller refused a call; the class
            says which. [`errors.FileSetBusyError`] also ends the send when the
            file store refused the link of a file three times.
        [`errors.FileTransferError`]: If a file could not be read during its
            send, or its link is one that no request can be made for; if the
            file store answered a status that neither takes the file nor says
            to ask again; or when each of the tries of a file could not be
            reached, ran out of time, broke off or got a status that says to
            ask again: the text then says how many tries were made.
        `ConnectionError`: If the Controller cannot be reached.
    """

    from . import file_transfer  # here: that module takes `FileLink` from this one

    name = _label(_text("label", label))
    taken = None if file_set_id is None else _id(_text("file_set_id", file_set_id))
    if name and taken is not None:
        # A file set taken up again has its name already: no second name is kept.
        raise ValueError("label names a new file set, so it is not given with file_set_id.")
    count = _whole("jobs", jobs)
    if not 1 <= count <= LARGEST_JOBS:
        raise ValueError(f"jobs is from 1 to {LARGEST_JOBS}.")
    # The root is opened once, here, and its handle is kept for the walk and
    # the upload: it is closed when the send ends, however it ends.
    try:
        opened = file_transfer.open_root(directory)
        try:
            walked = file_transfer.walk(opened, exclude=exclude)
        except BaseException:
            opened.close()
            raise
    except Exception as error:
        # An error before any call ends a send of a set given too: it names
        # that set already.
        if taken is not None:
            _names(error, taken)
        raise
    root = walked.root
    # The file set of the send: the one given, or `None` until a new one is
    # made; and whether it is ready already. An error of the first read of a
    # set taken up again names that set already.
    known: str | None = taken
    ready = False
    try:
        with _Act() as act:
            if taken is None:
                made = create(act, label=name)
                known = made.file_set_id
                command = None if _command is None else _command(known)
                file_transfer.tell(walked, known, command=command)
                return _finished(act, known, walked.pages, 0, root, count, walked.entries)
            found = get(act, taken)
            ready = found.state == "ready"
            accepted = pages(act, taken)
            file_transfer.compare_pages(walked.pages, accepted, whole=ready)
            if ready:
                # The set that was read is the answer: every page of the folder
                # is one the set accepted, and it has them all. No page is put,
                # no file is sent and the seal is not asked.
                return found
            command = None if _command is None else _command(taken)
            file_transfer.tell(walked, taken, command=command, resume=True)
            return _finished(act, taken, walked.pages, len(accepted), root, count, walked.entries)
    except KeyboardInterrupt:
        # A set that is ready already is not one to take up again.
        if known is not None and not ready:
            command = None if _command is None else _command(known)
            file_transfer.tell_stopped(known, command=command)
        raise
    except Exception as error:
        if known is not None:
            _names(error, known)
        raise
    finally:
        opened.close()


def _made(directory) -> None:
    """Makes the folder `directory`, and the folders above it, where it is not
    there, with the usual rights of the user as the umask leaves them. What is
    there already is left as it is. The errors that name the folder as it was
    given are made when it is opened after ([`file_transfer.open_root`])."""
    with contextlib.suppress(OSError, TypeError):
        os.makedirs(directory, exist_ok=True)


def _taking(
    root: manifest.Root,
    entries: Sequence[manifest.Entry],
    ident: str,
    published: Callable[[bool], None] | None = None,
) -> OnFile:
    """What is done on one file in a download: it is read through its link into
    the folder `root` ([`file_transfer._receive_file`]) and put under its real
    name ([`file_transfer.keep_file`]). `entries` is the list of every file of
    the set, by place in the set, as every link names its file by that place.
    A try that the next may mend raises [`file_transfer._Again`], which the
    loop of the tries in [`_sent`] handles; a download makes a new temporary
    file for each try. `published` receives the one publication result."""

    def take(link: FileLink, stop: Callable[[], bool]) -> None:
        from . import file_transfer

        written = file_transfer._receive_file(link, entries, root, ident, stop=stop)
        made = file_transfer.keep_file(link, written, root, ident)
        if published is not None:
            published(made)

    return take


def _missing(page: Sequence[manifest.Entry], first: int, kept: set[int]) -> tuple[FileRecord, ...]:
    """The records of the files of `page` that are not kept as those there
    already, with their place in the set. `first` is the place of the first
    file of the page in the file set."""
    return tuple(
        FileRecord(first + place, entry.path, entry.size, entry.sha256)
        for place, entry in enumerate(page)
        if first + place not in kept
    )


def download_files(
    file_set_id: str,
    directory,
    *,
    jobs: int = 4,
    _command: Callable[[str], str] | None = None,
    _counts: builtins.list[int] | None = None,
) -> FileSet:
    """Downloads the files of the file set `file_set_id`, which is `ready`,
    into the folder `directory` under their paths, and answers the file set
    as it was read. A file that is there already and is the same file is kept
    and counts as done; anything else in its place ends the download with
    `FileExistsError`, and nothing of the user is replaced.

    The arguments are checked first, before anything is asked: `file_set_id`,
    `directory` (its type and that it is not an empty text) and `jobs`. Then
    the file set is read and the list of its files is read and checked before
    anything is written. On Windows, a path with a name Windows cannot hold ends the
    download there too. The folder is made where it is not there, with the folders
    above it. The folders of the paths are made, and each of them is swept once
    before the first file is read: temporary files that an earlier call of this set
    left there, more than a day old, are taken out. Every name is looked at, and two
    paths that differ by case only, of files or of folders of their ways, are
    refused where the folder that holds them cannot tell them apart; each such
    folder is asked itself. The room free in the folder is
    compared with the bytes still to download where the system says how much is
    free; a quota is not seen by that. Then each page is asked for its links and its
    files are read, at most `jobs` at a time, each into a temporary file that is
    given its real name when it is whole. A new file has no right to be run and the
    rights the umask of the user leaves.

    A file whose try the next may mend is tried again through the same
    link and from its start, [`FILE_TRIES`] tries in all, each in a new
    temporary file and after pauses of about [`PAUSES`] seconds: when the
    file store could not be reached, the wait ran out of time, the connection
    broke in the middle, the answer came shorter than the size of the file,
    or the store answered one of [`file_transfer.AGAIN`]. A refused link (401
    or 403) waits for a new link in a new round, and every other error ends
    the download with the error of that one try; after the last try that
    error says how many tries were made, and Ctrl+C, or an error of another
    file, ends the wait between two tries at once.

    An error after the arguments were checked carries the ID of the file set
    as `file_set_id` and names it in its last sentence. No link and no text
    of the store is in any error.

    Args:
        file_set_id (`str`): The file set to download, by its ID.
        directory: The folder the files are written into, as text, as bytes
            or as a path object. It is made where it is not there.
        jobs (`int`, *optional*): How many files are read at once, from 1 to
            [`LARGEST_JOBS`].

    Returns:
        `FileSet`: The file set, as it was read before the download.

    Raises:
        `TypeError`: If `file_set_id`, `directory` or `jobs` is of a wrong type;
            nothing was asked then.
        `ValueError`: If `file_set_id` is no UUID, `directory` is an empty
            text or `jobs` is out of its bounds; nothing was asked then. Also
            when `directory` is not a folder and cannot be made.
        `KeyboardInterrupt`: When Ctrl+C ends the download. The files that are
            whole are kept, and one line on stderr says how to take the
            download up again: call this again with the same ID and folder.
        `FileExistsError`: A file that is not the same is in the place of a
            file of the set, or the place of a folder of a path is taken by a
            file; the path in the folder is on it.
        [`errors.FileTransferError`]: The system cannot hold a name of a path,
            or, on Windows, a name of a path is one Windows does not allow; a
            name of a path has the form of a temporary file of this file set;
            a subfolder cannot be made for want of room (`ENOSPC` or `EDQUOT`);
            the free room of the folder is less than the bytes still to
            download; a file of the set is in parts; the list of the files is
            not the manifest the Controller accepted; a link is one that no
            request can be made for; the store answered a status that neither
            gives the file nor says to ask again,
            the answer is not the file, or each of the tries of a file
            could not be reached, ran out of time, broke off, came shorter
            than the size of the file or got a status that says to ask
            again: the text then says how many tries were made.
        [`errors.FileSetError`]: If the Controller refused a call; the class
            says which. [`errors.FileSetBusyError`] also ends the download
            when the file store refused the link of a file three times.
        `ConnectionError`: If the Controller cannot be reached.
    """
    from . import file_transfer  # here: that module takes `FileLink` from this one

    ident = _id(_text("file_set_id", file_set_id))
    count = _whole("jobs", jobs)
    if not 1 <= count <= LARGEST_JOBS:
        raise ValueError(f"jobs is from 1 to {LARGEST_JOBS}.")
    # The folder is checked before anything is asked: its type and its name.
    file_transfer.named_folder(directory)
    # The root is opened once the list was read, and its handle is kept for
    # the download: it is closed when the download ends, however it ends.
    opened = None
    try:
        with _Act() as act:
            found = get(act, ident)
            pages = _listed(act, ident)
            entries = sum(pages, ())
            file_transfer.refuse_unheld_on_windows(entries)
            file_transfer.refuse_own_temporary(entries, ident)
            _made(directory)
            opened = file_transfer.open_root(directory)
            file_transfer.make_folders(opened, entries, _ident=ident)
            file_transfer.sweep_folders(opened, entries, ident)
            file_transfer.held_names(opened, entries)
            file_transfer.case_apart(opened, ident, entries)
            kept = file_transfer.files_there(opened, entries)
            if _counts is not None:
                _counts.extend((0, len(kept)))
            counting = Lock()

            def published(made: bool) -> None:
                if _counts is not None:
                    with counting:
                        _counts[0 if made else 1] += 1

            file_transfer.check_space(
                opened, sum(entry.size for place, entry in enumerate(entries) if place not in kept)
            )
            for number, page in enumerate(pages):
                absent = _missing(page, sum(len(before) for before in pages[:number]), kept)
                if absent:
                    _files_sent(
                        act,
                        ident,
                        number,
                        absent,
                        _taking(opened, entries, ident, published),
                        count,
                        entries,
                        ask=download_links,
                    )
        return found
    except KeyboardInterrupt:
        command = None if _command is None else _command(ident)
        file_transfer.tell_download_stopped(ident, command=command)
        raise
    except Exception as error:
        _names(error, ident)
        raise
    finally:
        if opened is not None:
            opened.close()
