"""The frame of the SDK for the calls on file sets (#527, PR 4b-2a).

A send or a download makes hundreds of calls, so an act on the file sets of a Project
opens one channel and keeps one session for the whole act. Before each call the session
is read again, as `client.poll_metadata` reads it before a poll: an access token lives
15 minutes and is refreshed when needed. On a terminal the act signs in first when the
Controller needs a session and none is stored, as `execution._connected` does.

Nothing of a request or of an answer reaches a logger or the text of an error.
"""

from __future__ import annotations

import time
from collections import deque
from typing import TYPE_CHECKING, Any, Self, cast

import grpc

from . import client
from .errors import (
    ERROR_KIND_METADATA,
    FileSetBusyError,
    FileSetError,
    FileSetFilesError,
    FileSetHashError,
    FileSetLimitError,
    FileSetNotFoundError,
    FileSetStateError,
    FileSetUnavailableError,
    RemoteAccessDeniedError,
    UnsupportedFeatureError,
    rpc_context,
)
from .project_selection import is_interactive
from .proto import execution_pb2_grpc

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

_FILE_FAULTS = frozenset({"missing", "size", "page", "place", "unknown"})
"""The kinds of a file fault, which answers `FileSetFilesError` with its trailers."""

PACE_BURST = 20
"""How many calls an act sends before its calls are paced."""

PACE_CALLS_A_SECOND = 4
"""How many calls an act makes in a second after the first `PACE_BURST`."""

_now = time.monotonic
_sleep = time.sleep
"""The clock and the wait of the pacing, by one name each, so that a test moves them."""


class _Act:
    """One channel and one session for a whole act on the file sets of a Project."""

    def __init__(self, config: ClientConfig | None = None) -> None:
        from .config import load_client_config

        self.config = config if config is not None else load_client_config()
        self._sent: deque[float] = deque(maxlen=PACE_BURST)
        """When the last `PACE_BURST` calls were sent, oldest first."""

    def _pace(self) -> None:
        """Waits before a call when the act sent `PACE_BURST` calls in less time than
        they take at `PACE_CALLS_A_SECOND`; then notes the call."""
        if self._sent.maxlen == len(self._sent):
            wait = self._sent[0] + PACE_BURST / PACE_CALLS_A_SECOND - _now()
            if wait > 0:
                _sleep(wait)
        self._sent.append(_now())

    def __enter__(self) -> Self:
        self.metadata = client.session_metadata(self.config, interactive=is_interactive())
        self.session = client._session(self.config, interactive=False)
        self.channel = client._channel(self.config)
        self.stub = execution_pb2_grpc.ExecutionServiceStub(self.channel)
        return self

    def __exit__(self, *_: object) -> None:
        self.channel.close()

    def send(self, name: str, request: Any, *, timeout: float | None = None) -> Any:
        """One call of the protocol `name`, with the session as it stands when it is
        sent. The answer is the message of the protocol as it came."""
        deadline = self.config.rpc_timeout if timeout is None else timeout
        self._pace()
        metadata = client.poll_metadata(self.config, self.metadata, self.session)
        with rpc_context(f"the file set call ({name})", deadline):
            try:
                return getattr(self.stub, name)(request, timeout=deadline, metadata=metadata)
            except grpc.RpcError as exc:
                error = _failed(exc, self, deadline)
                if error is None:
                    raise
                raise error from exc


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


def _failed(exc: grpc.RpcError, act: _Act, deadline: float) -> Exception | None:
    """The error of the SDK for a call on a file set that ended in `exc`: the class of
    its row for its status and its kind, with the message of the Controller. A status and
    a kind that no row names give the error the SDK has today for a call that submits
    nothing, and a refusal with a status of the client gives `ControllerRefusalError`.

    Returns:
        `Exception | None`: The error to raise, or `None` to raise `exc` again.
    """
    call = cast(grpc.Call, exc)
    trailers = dict(call.trailing_metadata() or ())
    status = call.code()
    name, kind = status.name, trailers.get(ERROR_KIND_METADATA)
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
    if status == grpc.StatusCode.UNIMPLEMENTED:
        return UnsupportedFeatureError(_NO_FILE_SETS, ("file_sets",))
    if status in client._REFUSAL_STATUSES:
        return client._refusal(call, status)
    return client._controller_error(
        exc,
        act.config.address,
        deadline,
        auth_url=act.config.auth_url,
        hosted=act.config.profile == "hosted",
        tls=act.config.tls,
        submits=False,
    )
