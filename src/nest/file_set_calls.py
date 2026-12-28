"""The frame of the SDK for the calls on file sets (#527, PR 4b-2a).

A send or a download makes hundreds of calls, so an act on the file sets of a Project
opens one channel and keeps one session for the whole act. Before each call the session
is read again, as `client.poll_metadata` reads it before a poll: an access token lives
15 minutes and is refreshed when needed. On a terminal the act signs in first when the
Controller needs a session and none is stored, as `execution._connected` does.

Nothing of a request or of an answer reaches a logger or the text of an error.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Self

from . import client
from .errors import rpc_context
from .project_selection import is_interactive
from .proto import execution_pb2_grpc

if TYPE_CHECKING:
    from .config import ClientConfig


class _Act:
    """One channel and one session for a whole act on the file sets of a Project."""

    def __init__(self, config: ClientConfig | None = None) -> None:
        from .config import load_client_config

        self.config = config if config is not None else load_client_config()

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
        metadata = client.poll_metadata(self.config, self.metadata, self.session)
        with rpc_context(f"the file set call ({name})", deadline):
            return getattr(self.stub, name)(request, timeout=deadline, metadata=metadata)
