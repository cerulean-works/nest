"""A Project-not-found refusal says "Nothing was run." only where work could have started (#373)."""

import os
import tempfile
import uuid
from concurrent import futures
from unittest import mock

import grpc
import pytest

from nest import cli
from nest.config import load_client_config
from nest.errors import RemoteAccessDeniedError
from nest.execution import _connected
from nest.proto import execution_pb2, execution_pb2_grpc

EXECUTION_ID = uuid.uuid4().hex


class _Refusing(execution_pb2_grpc.ExecutionServiceServicer):
    """Answers every RPC the way a Controller does for a Project that is not the caller's."""

    def __getattribute__(self, name):
        if name[:1].isupper():

            def refuse(request, context):
                context.abort(grpc.StatusCode.NOT_FOUND, "Project not found")

            return refuse
        return super().__getattribute__(name)


@pytest.fixture
def refusing():
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    execution_pb2_grpc.add_ExecutionServiceServicer_to_server(_Refusing(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    environ = {k: v for k, v in os.environ.items() if not k.startswith("NEST_")}
    with tempfile.TemporaryDirectory() as home:
        environ.update(
            HOME=home,
            XDG_CONFIG_HOME=home,
            NEST_CONTROLLER_ADDRESS=f"127.0.0.1:{port}",
            NEST_PROJECT_ID=str(uuid.uuid4()),
        )
        with mock.patch.dict(os.environ, environ, clear=True):
            yield
    server.stop(None)


READ_ONLY = [
    ("limits",),
    ("execution", "list"),
    ("execution", "status", EXECUTION_ID),
    ("execution", "logs", EXECUTION_ID),
]


@pytest.mark.parametrize("argv", READ_ONLY, ids=lambda argv: " ".join(argv))
def test_a_read_only_refusal_never_says_nothing_was_run(refusing, capsys, argv):
    code = cli.main(list(argv))
    err = capsys.readouterr().err
    assert code != 0
    assert "Check NEST_PROJECT_ID" in err
    assert "Nothing was run" not in err


def test_a_submit_refusal_still_says_nothing_was_run(refusing):
    config = load_client_config()
    with pytest.raises(RemoteAccessDeniedError) as caught:
        _connected(
            config,
            lambda stub, session: stub.SubmitExecution(execution_pb2.ExecuteRequest()),
            submits=True,
        )
    assert "Nothing was run." in str(caught.value)
