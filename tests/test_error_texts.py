"""The text of a failure depends on its kind (`nest/error_texts.py`).

The stored rows here have the full error. Every reader is asked for them: `GetExecution` by ID and by key, `ListExecutions`, a repeated `SubmitExecution`,
`CancelExecution`, and the Console's run page and listing. Then each place that answers a
call with an error is made to fail, and the log must have the full message with the ID the
caller got.
"""

import contextlib
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import uuid
from ipaddress import ip_network
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import cloudpickle
import grpc
import pytest
from test_console_executions import _ConsoleExecutionsBase
from test_cpu_only_platforms import CPU_SHAPE, _backend, _completed
from test_detached import payload
from test_public_api_security import serve
from test_registry_admission import browser
from test_service_execution import _ServiceBase

from nest import compute_network, error_texts, errors
from nest.backends import slurm as slurm_module
from nest.backends.slurm import (
    BATCH_COMMAND_LIMIT,
    SlurmBackend,
    SlurmJobInfo,
    batch_command_bytes,
    is_wait_message,
    shown_reason,
    shown_state,
    submission_tag,
)
from nest.backends.transport import ControllerSSHTransport, LocalOpenSSHTransport
from nest.config import JobShapePolicy, RpcPolicy
from nest.controller import ExecutionService
from nest.db.connection import DatabaseError
from nest.db.executions import Attempt
from nest.detached import caller_texts
from nest.error_texts import OWN_TEXT, Submitted, call_text, stored_text, submitted
from nest.package_errors import _STATUS as PACKAGE_KINDS
from nest.proto import execution_pb2, execution_pb2_grpc

HOST = "login7.cluster.internal.example"
SHORT = "login7"
USER = "svc-carrot"
PATH = "/work/svc-carrot/nest/runs"
CANARIES = (HOST, SHORT, USER, PATH, "carrot", "cluster.internal")
RAW = (
    f"SSH to {USER}@{HOST} failed:\n{USER}@{SHORT}: Permission denied (publickey).\n"
    f"bash: {PATH}/job.sh: No such file"
)
ID = "0123456789abcdef" * 2
PYPROJECT = b'[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.10"\n'

RAW_KINDS = (
    "ssh_error",
    "ssh_timeout",
    "remote_command_error",
    "submission_unknown",
    "worker_bundle_unavailable",
    "session_unavailable",
    "infrastructure_error",
    "database_unavailable",
    "environment_build_unknown",
    "reconciled_not_submitted",
    "controller_interrupted",
    "internal",
    "a_kind_from_a_later_version",
    None,
)


def no_canary(value) -> None:
    text = value if isinstance(value, str) else str(value)
    for canary in CANARIES:
        assert canary not in text, (canary, text)


def attempt(**fields):
    """An attempt as the reading functions use it."""
    row = {
        "execution_id": ID,
        "status": "failed",
        "slurm_job_id": None,
        "error_kind": "ssh_error",
        "error_message": RAW,
        "sbatch_fence": None,
        "worker_sbatch_at": None,
        "worker_protocol": None,
        "build_log_in_attempt": False,
        **fields,
    }
    return cast(Attempt, SimpleNamespace(**row))


# The texts, without a database.


@pytest.mark.parametrize("kind", RAW_KINDS)
@pytest.mark.parametrize("fence", [None, "armed", "passed"])
@pytest.mark.parametrize("job", [None, 41])
@pytest.mark.parametrize("status", ["failed", "unknown", "submitted", "running"])
def test_a_stored_failure_is_read_as_the_text_of_its_kind(kind, fence, job, status):
    row = attempt(error_kind=kind, sbatch_fence=fence, slurm_job_id=job, status=status)
    for execution_kind in ("execution", "batch"):
        text = stored_text(row, execution_kind)
        no_canary(text)
        assert text.endswith(f" Execution ID: {ID}.")
        if job is not None:
            assert "Try again later" not in text
            assert "Nothing was submitted" not in text and "The run was not" not in text


def test_a_row_without_a_message_stays_without_one():
    assert stored_text(attempt(error_message=None), "execution") == ""


def test_every_kind_is_either_nests_own_or_fixed():
    """A new error class has to be put in one of the two groups."""

    def below(cls):
        for sub in cls.__subclasses__():
            yield sub
            yield from below(sub)

    fixed = set(error_texts._FIXED) | {"submission_unknown"}
    assert not fixed & OWN_TEXT
    assert set(PACKAGE_KINDS) <= OWN_TEXT
    not_sent = {"timeout", "rpc_timeout"}  # A base class, and the SDK's own.
    kinds = {c.kind for c in below(errors.InfrastructureError) if c.__module__ == "nest.errors"}
    assert kinds - not_sent <= fixed | OWN_TEXT


@pytest.mark.parametrize(
    ("fields", "execution_kind", "expected"),
    [
        ({"sbatch_fence": "armed"}, "execution", Submitted.NOTHING),
        ({"sbatch_fence": "armed"}, "batch", Submitted.NOTHING),
        ({"sbatch_fence": "armed", "worker_protocol": 6}, "execution", Submitted.NOTHING),
        ({"sbatch_fence": "passed"}, "execution", Submitted.BUILD_ONLY),
        # A batch job's fence is passed for its own sbatch.
        ({"sbatch_fence": "passed"}, "batch", Submitted.UNCERTAIN),
        (
            {"sbatch_fence": "passed", "worker_sbatch_at": "then", "build_log_in_attempt": True},
            "execution",
            Submitted.UNCERTAIN,
        ),
        # Without the time of the worker's sbatch: it may have run.
        ({"sbatch_fence": "passed", "worker_protocol": 6}, "execution", Submitted.UNCERTAIN),
        (
            {"sbatch_fence": "passed", "worker_protocol": 6, "build_log_in_attempt": True},
            "execution",
            Submitted.BUILD_ONLY,
        ),
        # Without a fence.
        ({}, "execution", Submitted.UNCERTAIN),
        ({"sbatch_fence": "armed", "slurm_job_id": 3}, "execution", Submitted.UNCERTAIN),
    ],
)
def test_what_a_record_proves_about_the_submission(fields, execution_kind, expected):
    assert submitted(attempt(**fields), execution_kind) is expected


@pytest.mark.parametrize(
    ("fields", "text"),
    [
        (
            {"sbatch_fence": "armed"},
            (
                "Nest could not connect to the Platform's login node. Nothing was submitted. "
                "Try again later."
            ),
        ),
        (
            {"sbatch_fence": "passed"},
            (
                "Nest could not connect to the Platform's login node. The run was not submitted. "
                "Try again later."
            ),
        ),
        ({}, "Nest could not connect to the Platform's login node. Ask your operator."),
        (
            {"error_kind": "remote_command_error", "slurm_job_id": 9},
            (
                "A command on the Platform's login node failed. Ask your operator. Slurm job 9 was "
                "submitted: check it before you run the call again."
            ),
        ),
        (
            {"error_kind": "database_unavailable"},
            "Nest's database did not answer. The run was not submitted. Try again later.",
        ),
        (
            {"error_kind": "worker_bundle_unavailable", "sbatch_fence": "armed"},
            (
                "Nest's worker files on this Platform could not be used. Nothing was submitted. "
                "Ask your operator."
            ),
        ),
        (
            {"error_kind": "submission_unknown", "status": "submitted", "slurm_job_id": 9},
            "The submission was unconfirmed at first; the run was matched to Slurm job 9.",
        ),
        (
            {"error_kind": "controller_interrupted", "status": "running", "slurm_job_id": 9},
            "The submission was unconfirmed at first; the run was matched to Slurm job 9.",
        ),
        (
            # An attempt with its build's job.
            {"error_kind": "environment_build_unknown", "status": "unknown", "slurm_job_id": 9},
            (
                "The environment build may still be running, so the run was not submitted. "
                "Your operator has to confirm that the build has ended."
            ),
        ),
        (
            {"error_kind": "reconciled_not_submitted"},
            "An operator confirmed that the job was never submitted.",
        ),
        (
            {
                "error_kind": "environment_build_unknown",
                "error_message": f"environment build job 77 may still be running (ssh_error: {RAW})",
            },
            (
                "The environment build (Slurm job 77) may still be running, so the run was not "
                "submitted. Your operator has to confirm that the build has ended."
            ),
        ),
        (
            {
                "error_kind": "environment_build_unknown",
                "error_message": f"an environment build may still be running ({RAW}: job 5)",
            },
            (
                "The environment build may still be running, so the run was not submitted. "
                "Your operator has to confirm that the build has ended."
            ),
        ),
    ],
)
def test_the_text_of_a_stored_failure(fields, text):
    assert stored_text(attempt(**fields), "execution") == f"{text} Execution ID: {ID}."


def test_nests_own_texts_are_shown_and_nothing_after_them():
    blocked = f"{BLOCKED} Cancelling it failed, so it may still be queued"
    shown = stored_text(
        attempt(error_kind="job_blocked", error_message=f"{blocked}: {RAW}"), "execution"
    )
    assert shown == f"{blocked}."
    stored = f"The Platform runs containers with '{PATH}/bin/run' (CONTAINER_EXECUTABLE), but"
    shown = stored_text(
        attempt(error_kind="worker_protocol_unsupported", error_message=stored), "execution"
    )
    no_canary(shown)
    assert "CONTAINER_EXECUTABLE" in shown
    own = "Slurm job 5 exceeded its Slurm time limit: TIMEOUT"
    row = attempt(error_kind="execution_timeout", error_message=own)
    assert stored_text(row, "execution") == own


def test_a_failed_cancellation_of_a_blocked_job_keeps_its_error_in_the_log(caplog):
    backend = mock.Mock()
    backend.config.cancel_blocked = True
    backend.cancel.side_effect = errors.SSHError(RAW)
    info = SlurmJobInfo(job_id=5, state="PENDING", reason="Licenses")
    with caplog.at_level(logging.ERROR, logger="nest"):
        error = SlurmBackend._blocked(backend, "Slurm job", info, 3.0)
    no_canary(error)
    assert str(error).endswith(f"{error_texts.CANCEL_FAILED}.")
    assert HOST in caplog.text


REFUSED = "sbatch: error: Batch job submission failed: "
INVALID_QOS = "Slurm refused the job: Invalid qos specification. The run was not submitted."
UNEXPLAINED = "The submission failed. Ask your operator."


@pytest.mark.parametrize(
    ("output", "text"),
    [
        (f"{REFUSED}Invalid qos specification", INVALID_QOS),
        (f"{REFUSED}Invalid qos specification \r\n{RAW}", INVALID_QOS),
        (f"Welcome to {HOST}\n{REFUSED}Invalid qos specification", INVALID_QOS),
        (
            (
                f"sbatch: error: QOSMaxCpuPerJobLimit\n{REFUSED}Invalid qos specification\n"
                f"sbatch: error: {SHORT} says no\n{REFUSED}Invalid qos specification"
            ),
            (
                "Slurm refused the job: QOSMaxCpuPerJobLimit; Invalid qos specification. "
                "The run was not submitted."
            ),
        ),
        # Only a whole sentence counts.
        (f"{REFUSED}Invalid qos specification on {SHORT}", UNEXPLAINED),
        (f"{REFUSED}{SHORT}: Invalid qos specification", UNEXPLAINED),
        (f"{REFUSED}invalid QOS specification", UNEXPLAINED),
        (f"{SHORT}: {REFUSED}Invalid qos specification", None),
        # Slurm may have the job after these, whatever else is there.
        (
            f"{REFUSED}Socket timed out on send/recv operation\n{REFUSED}Invalid qos specification",
            error_texts._NO_ANSWER_TEXT,
        ),
        (f"{REFUSED}Unexpected message received", error_texts._NO_ANSWER_TEXT),
        (f"{REFUSED}Message receive failure", error_texts._NO_ANSWER_TEXT),
        (
            f"{REFUSED}Unable to contact slurm controller (connect failure)",
            error_texts._NO_ANSWER_TEXT,
        ),
        (f"bash: {PATH}/tool: No such file", None),
    ],
)
def test_why_slurm_refused_a_job_is_only_said_in_its_own_known_sentences(output, text):
    message = f"Remote command failed:\n{output}"
    fallback = "A command on the Platform's login node failed. Ask your operator."
    expected = text or fallback
    row = attempt(error_kind="remote_command_error", error_message=message, status="failed")
    # The kind of a CPU-only Platform (#460) is only set for an sbatch that ran.
    refused = attempt(error_kind="slurm_submission_refused", error_message=message, status="failed")
    for kind in ("execution", "batch"):
        assert stored_text(row, kind) == f"{expected} Execution ID: {ID}."
        assert stored_text(refused, kind) == f"{text or UNEXPLAINED} Execution ID: {ID}."
    error = errors.RemoteCommandError(message)
    assert call_text(error, ID, state=Submitted.UNCERTAIN) == f"{expected} Request ID: {ID}."
    # A command of a call that submits nothing isn't sbatch.
    assert call_text(error, ID) == f"{fallback} Request ID: {ID}."


DIRECTORY = "The batch job's directory could not be opened."
FAILED = "A command on the Platform's login node failed. Ask your operator."
NOT_OPENED = "The batch script could not be opened. The run was not submitted."
EMPTY = "The batch script is empty. The run was not submitted."
DIRECTIVE = (
    "The batch script has an option that sbatch does not accept; check its #SBATCH lines. "
    "The run was not submitted."
)


@pytest.mark.parametrize(
    ("output", "text"),
    [
        (f"bash: line 1: cd: {PATH}: No such file or directory", DIRECTORY),
        (f"bash: line 1: cd: {PATH}: Permission denied\r", DIRECTORY),
        (f"zsh:cd:1: no such file or directory: {PATH}", DIRECTORY),
        (f"sh: 1: cd: can't cd to {PATH}", DIRECTORY),
        (f"/bin/ksh: cd: {PATH}: [No such file or directory]", DIRECTORY),
        (f"sbatch: error: Unable to open file {PATH}/job.sh", NOT_OPENED),
        ("sbatch: error: Batch script is empty!", EMPTY),
        ("sbatch: error: Batch script contains only whitespace!", EMPTY),
        (
            (
                "sbatch: error: This does not look like a batch script.  The first\n"
                "sbatch: error: line must start with #! followed by the path to an interpreter."
            ),
            (
                "The batch script must start with a line such as #!/bin/sh. The run was not "
                "submitted."
            ),
        ),
        (f"sbatch: unrecognized option '--{SHORT}'\nTry \"sbatch --help\"", DIRECTIVE),
        ("sbatch: option '--time' requires an argument", DIRECTIVE),
        ("sbatch: invalid option -- 'y'", DIRECTIVE),
        # This names the text of the script, not an option Nest can point to.
        (f"sbatch: error: Invalid directive found in batch script: {SHORT}", UNEXPLAINED),
        # Slurm's own sentence says more.
        (
            (
                "sbatch: error: Invalid --time specification\n"
                "sbatch: option '--time' requires an argument"
            ),
            "Slurm refused the job: Invalid --time specification. The run was not submitted.",
        ),
        # A line of a login script says nothing about the directory once sbatch ran.
        (f"bash: line 1: cd: {PATH}: No such file\n{REFUSED}{SHORT}", UNEXPLAINED),
        (
            f"bash: line 1: cd: {PATH}: No such file\nbash: line 1: sbatch: command not found",
            "A command on the Platform's login node failed. Ask your operator.",
        ),
        (
            f"sbatch: error: Unable to open file x\n{REFUSED}Message receive failure",
            error_texts._NO_ANSWER_TEXT,
        ),
    ],
)
def test_what_a_caller_can_correct_in_a_batch_job(output, text):
    message = f"Remote command failed:\n{output}"
    if text == DIRECTORY:
        message = f"{error_texts.BEFORE_SBATCH}{message}"
    row = attempt(error_kind="remote_command_error", error_message=message)
    assert stored_text(row, "batch") == f"{text} Execution ID: {ID}."
    # Nest chooses the directory and script of a function's run.
    shown = stored_text(row, "execution")
    no_canary(shown)
    assert "batch" not in shown
    error = errors.RemoteCommandError(message)
    said = call_text(error, ID, state=Submitted.UNCERTAIN, batch=True)
    assert said == f"{text} Request ID: {ID}."
    error.before_sbatch = True
    said = call_text(error, ID, state=Submitted.UNCERTAIN, batch=True)
    assert ("Nothing was submitted." in said) == (text in (DIRECTORY, FAILED))


def _ended(result) -> errors.InfrastructureError:
    """What a batch job's submission raises after this result of SSH."""
    slurm = _backend()
    with (
        mock.patch.object(slurm.transport, "_process", return_value=result),
        pytest.raises(errors.InfrastructureError) as caught,
    ):
        slurm.submit("/w", "job.sbatch")
    return caught.value


@pytest.mark.parametrize("started", [False, True])
def test_a_directory_is_only_named_when_sbatch_was_not_reached(started):
    # A login script's own `cd` prints the same line.
    line = f"bash: line 1: cd: {PATH}: No such file or directory\n".encode()
    error = _ended(_completed(1, stdout=b"nest-sbatch-started\n" * started, stderr=line))
    row = attempt(error_kind=error.kind, error_message=str(error))
    said = call_text(error, ID, state=Submitted.UNCERTAIN, batch=True)
    for text in (said, stored_text(row, "batch")):
        no_canary(text)
        assert (DIRECTORY in text) is not started


def test_a_script_option_that_sbatch_ends_with_255_for_leaves_the_outcome_open():
    line = f"sbatch: error: Invalid directive found in batch script: {SHORT}\n".encode()
    error = _ended(_completed(255, stdout=b"nest-sbatch-started\n", stderr=line))
    assert error.kind == "submission_unknown"
    said = call_text(error, ID, state=Submitted.UNCERTAIN, batch=True)
    assert said == f"{error_texts._SUBMISSION_UNKNOWN} Request ID: {ID}."


def _signalled(argv, number, printed):
    """Runs a child in place of `ssh`, ends it with a signal and returns its result."""
    with subprocess.Popen(
        ["/bin/sh", "-c", "echo ready; exec sleep 60"], stdout=subprocess.PIPE
    ) as child:
        assert child.stdout is not None and child.stdout.readline() == b"ready\n"
        child.send_signal(number)
        child.wait(timeout=30)
    assert child.returncode == -number
    return subprocess.CompletedProcess(argv, child.returncode, printed, b"")


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGKILL])
@pytest.mark.parametrize("printed", [b"", b"nest-sbatch-started\n"])
def test_a_signal_that_ends_ssh_leaves_the_outcome_open(number, printed):
    error = _ended(_signalled(["ssh"], number, printed))
    assert error.kind == "submission_unknown"
    assert f"Signal {int(number)} ended SSH" in str(error)


PEER = "10.0.0.7 port 22"


@pytest.mark.parametrize(
    "lines",
    [
        f"ssh: connect to host {HOST} port 22: Connection refused",
        f"ssh: Could not resolve hostname {HOST}: Name or service not known",
        "kex_exchange_identification: read: Connection reset by peer",
        f"kex_exchange_identification: Connection closed by remote host\r\nConnection closed by {PEER}",
        f"kex_exchange_identification: read: Connection reset by peer\r\nConnection reset by {PEER}",
        f"banner exchange: Connection to {PEER}: Broken pipe",
        "Connection timed out during banner exchange",
        f"Connection timed out during banner exchange\r\nConnection to {PEER} timed out",
        f"Unable to negotiate with {PEER}: no matching host key type found. Their offer: ssh-dss",
        "Host key verification failed.",
        f"Welcome\n{USER}@{HOST}: Permission denied (publickey,gssapi-with-mic).",
        f"Received disconnect from {PEER}:2: Too many authentication failures",
        (
            f"Received disconnect from {PEER}:2: Too many authentication failures\r\n"
            f"Disconnected from {PEER}"
        ),
        (
            "/etc/ssh/ssh_config: line 3: Bad configuration option: x\r\n"
            "/etc/ssh/ssh_config: terminating, 1 bad configuration options"
        ),
        # Without its control socket, or with a server that isn't SSH.
        "Connection closed by UNKNOWN port 65535",
        (
            "kex_exchange_identification: No SSH version received in first 1024 lines from "
            f"server\r\nbanner exchange: Connection to {PEER}: invalid format"
        ),
        # Through a SOCKS proxy, with `nc` as the ProxyCommand.
        *(
            f"{line}\nConnection closed by UNKNOWN port 65535"
            for line in (
                "nc: connection failed, SOCKSv5 error: General SOCKS server failure",
                "nc: connection failed, SOCKSv5 error: Host unreachable",
                "nc: authentication method negotiation failed",
                "nc: read failed (0/3): Broken pipe",
                "nc: read failed (0/4): Broken pipe",
                "nc: read failed (2/6): Connection reset by peer",
                "nc: read failed (0/18): Broken pipe",
                f'nc: getaddrinfo for host "{SHORT}" port 1055: Name or service not known',
            )
        ),
    ],
)
def test_ssh_that_never_had_a_session_is_a_failed_connection(lines):
    alone = lines == "Connection closed by UNKNOWN port 65535"
    for before in ("", "" if alone else "Welcome\r\n"):
        stderr = f"{before}{lines}\r\n".encode()
        assert _ended(_completed(255, stdout=b"", stderr=stderr)).kind == "ssh_error"
        reached = _completed(255, stdout=b"nest-sbatch-started\n", stderr=stderr)
        assert _ended(reached).kind == "submission_unknown"


def test_the_real_ssh_without_its_control_socket_is_a_failed_connection(tmp_path):
    if shutil.which("ssh") is None:
        pytest.skip("needs ssh")
    known_hosts = tmp_path / "known_hosts"
    known_hosts.touch()
    transport = LocalOpenSSHTransport(
        "127.0.0.1", "nobody", str(known_hosts), has_terminal=lambda: True
    )
    try:
        slurm = SlurmBackend(_backend().config, transport)
        with pytest.raises(errors.SSHError):
            slurm.submit("/w", "job.sbatch")
    finally:
        os.rmdir(transport.control_dir)


def _socks_server(server, reply):
    """Answers one SOCKS5 client: with a method, then `reply`; at once if `reply` is `None`."""
    client, _ = server.accept()
    with client:
        client.settimeout(20)
        if reply is not None:
            assert client.recv(3) == b"\x05\x01\x00"
            client.sendall(b"\x05\x00" if reply != b"no method" else b"\x05\xff")
            if reply != b"no method":
                assert client.recv(300)[:3] == b"\x05\x01\x00"
                client.sendall(reply)
        with contextlib.suppress(ConnectionError):
            client.shutdown(socket.SHUT_WR)
            while client.recv(300):
                pass


@pytest.mark.parametrize(
    ("reply", "printed"),
    [
        (b"\x05\x01\x00\x01" + bytes(6), "SOCKSv5 error: General SOCKS server failure"),
        (b"\x05\x05\x00\x01" + bytes(6), "SOCKSv5 error: Connection refused"),
        (b"no method", "nc: authentication method negotiation failed"),
        (None, "nc: read failed (0/3)"),
        (b"", "nc: read failed (0/4)"),
        (b"\x05\x00\x00\x01", "nc: read failed (0/6)"),
        (b"\x05\x00\x00\x04", "nc: read failed (0/18)"),
        ("no proxy", ""),
    ],
    ids=["failure", "refused", "method", "greeting", "answer", "ipv4", "ipv6", "no proxy"],
)
def test_the_real_ssh_through_a_proxy_that_gives_no_connection(tmp_path, reply, printed):
    nc = shutil.which("nc")
    if shutil.which("ssh") is None or nc is None or not os.path.realpath(nc).endswith("openbsd"):
        pytest.skip("needs ssh and netcat-openbsd")
    slurm = _backend()
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        if reply == "no proxy":
            server.close()
        else:
            threading.Thread(target=_socks_server, args=(server, reply), daemon=True).start()
        config = tmp_path / "config"
        config.write_text(
            f"Host hpc\n  HostName 127.0.0.1\n  UserKnownHostsFile {tmp_path}/known_hosts\n"
            f"  ProxyCommand {nc} -X 5 -x 127.0.0.1:{port} %h %p\n"
        )
        argv = ["ssh", "-F", str(config), "-o", "BatchMode=yes", "hpc"]
        with (
            mock.patch.object(slurm.transport, "ssh_argv", return_value=argv),
            pytest.raises(errors.SSHError) as caught,
        ):
            slurm.submit("/w", "job.sbatch")
    assert printed in str(caught.value)


@pytest.mark.parametrize(
    "lines",
    [
        "",  # A control socket whose master ended.
        "mux_client_request_session: read from master failed: Broken pipe",
        f"Connection to {HOST} closed by remote host.",
        f"Timeout, server {HOST} not responding.",
        f"Read from remote host {HOST}: Connection reset by peer",
        "client_loop: send disconnect: Broken pipe",
        f"client_loop: ssh_packet_write_poll: Connection to {PEER}: Broken pipe",
        # A login can end with these too.
        f"Connection reset by {PEER}",
        f"Connection closed by {PEER}",
        f"Connection to {PEER} timed out",
        f"Disconnected from {PEER}",
        f"Received disconnect from {PEER}:11: shutting down\r\nDisconnected from {PEER}",
        f"ssh_dispatch_run_fatal: Connection to {PEER}: message authentication code incorrect",
        # What a login script printed before the session was lost.
        f"{USER}@{SHORT}: Permission denied (publickey).\nConnection reset by {PEER}",
        f"ssh: connect to host {SHORT} port 22: No route to host\nTimeout, server {HOST} not responding.",
        f"tool: ssh: connect to host {SHORT} port 22: No route to host",
        "Welcome\nConnection closed by UNKNOWN port 65535",
        # `nc` can print these while it passes data on.
        "nc: polling error: Bad address\nConnection closed by UNKNOWN port 65535",
        "nc: write failed (0/2): Broken pipe\nConnection closed by UNKNOWN port 65535",
        "nc: Write Error!: Broken pipe\nConnection closed by UNKNOWN port 65535",
        # Another program, another place, or another end.
        "tool: connection failed, SOCKSv5 error: x\nConnection closed by UNKNOWN port 65535",
        "tool: nc: read failed (0/3): x\nConnection closed by UNKNOWN port 65535",
        "nc: read failed (0/3): x\nWelcome\nConnection closed by UNKNOWN port 65535",
        "nc: read failed (0/3): x\nConnection closed by UNKNOWN port 65535\nWelcome",
        "nc: read failed (0/3): x",
        f"nc: read failed (0/3): x\nConnection closed by {PEER}",
        (
            "mux_client_request_session: read from master failed: Broken pipe\r\n"
            "nc: read failed (0/3): x\nConnection closed by UNKNOWN port 65535"
        ),
        f"ssh: connect to host {HOST} port 22: Connection refused\r\nConnection closed by {PEER}",
        f"ssh: connect to host {HOST} port 22: Connection refused\r\nWelcome",
        # The master ended while it opened the session, and a connection of its own failed.
        (
            "mux_client_request_session: read from master failed: Broken pipe\r\n"
            f"ssh: connect to host {HOST} port 22: Connection refused"
        ),
    ],
)
def test_ssh_that_may_have_had_a_session_leaves_the_outcome_open(lines):
    error = _ended(_completed(255, stdout=b"", stderr=f"{lines}\r\n".encode()))
    assert error.kind == "submission_unknown"


@pytest.mark.parametrize("started", [False, True])
def test_whether_sbatch_ran_is_read_from_the_command(started):
    slurm = _backend()
    out = b"Welcome\n" + (b"nest-sbatch-started\n" if started else b"")
    failed = _completed(1, stdout=out, stderr=RAW.encode())
    with (
        mock.patch.object(slurm.transport, "_process", return_value=failed),
        pytest.raises(errors.RemoteCommandError) as caught,
    ):
        slurm.submit("/w", "job.sbatch")
    assert caught.value.before_sbatch is not started
    text = "A command on the Platform's login node failed. {}Ask your operator."
    for batch, claim in ((True, "Nothing was submitted. "), (False, "The run was not submitted. ")):
        said = call_text(caught.value, ID, state=Submitted.UNCERTAIN, batch=batch)
        assert said == f"{text.format('' if started else claim)} Request ID: {ID}."


STATES = ("PENDING", "COMPLETED", "TIMEOUT", "NODE_FAIL", "OUT_OF_MEMORY", "CANCELLED+")
REASONS = (
    "Priority",
    "(Resources)",
    "QOSMaxGRESPerUser",
    "AssocGrpCPUMinutesLimit",
    "Nodes required for job are DOWN, DRAINED or reserved for jobs in higher priority partitions",
)


def test_the_form_of_a_state_and_a_reason():
    for state in (*STATES, "CANCELLED by 1234"):
        assert shown_state(state) == state
    for state in ("", RAW, f"FAILED {SHORT}", f"CANCELLED by {USER}", "FAILED\n", "failed"):
        assert shown_state(state) == "UNKNOWN"
    for reason in REASONS:
        assert shown_reason(reason) == reason
    assert shown_reason(f"ReqNodeNotAvail, UnavailableNodes:{SHORT}") == "ReqNodeNotAvail"
    for reason in (RAW, f"held by {USER}", f"Priority, {SHORT}", "Priority\n", f"({HOST})"):
        assert shown_reason(reason) == "unknown"


def _wait(*infos, timeout=1000.0, **config):
    """What a wait does with these answers of Slurm, five seconds apart."""
    slurm = _backend(poll_interval=5, **config)
    clock = iter(range(0, 100_000, 5))
    with (
        mock.patch.object(slurm, "job_info", side_effect=infos) as asked,
        mock.patch.object(slurm, "_with_details", side_effect=lambda info: info),
        mock.patch("nest.backends.slurm.time.sleep"),
        mock.patch("nest.backends.slurm.time.monotonic", side_effect=lambda: next(clock)),
    ):
        try:
            slurm._wait_job(5, label="Slurm job", timeout=timeout, poll_interval=5)
        except errors.InfrastructureError as error:
            return error, asked.call_count
    return None, asked.call_count


def test_a_state_without_the_usual_form_ends_no_wait():
    odd = SlurmJobInfo(job_id=5, state=f"slurm_load_jobs error: {HOST}")
    pending = SlurmJobInfo(job_id=5, state="PENDING", reason=f"held by {USER}")
    done = SlurmJobInfo(job_id=5, state="COMPLETED")
    assert _wait(odd, pending, odd, done) == (None, 4)


@pytest.mark.parametrize(
    ("state", "kind", "recorded"),
    [
        ("FAILED", "slurm_job_failed", "FAILED"),
        ("CANCELLED by 1234", "slurm_job_failed", "CANCELLED"),
        ("CANCELLED+", "slurm_job_failed", "CANCELLED+"),
        ("NODE_FAIL", "slurm_job_failed", "NODE_FAIL"),
        ("OUT_OF_MEMORY", "slurm_job_failed", "OUT_OF_MEMORY"),
        (f"FAILED {SHORT}", "slurm_job_failed", "FAILED"),
        ("TIMEOUT", "execution_timeout", None),
        (f"TIMEOUT {SHORT}", "execution_timeout", None),
    ],
)
def test_a_wait_ends_with_the_state_slurm_gave(state, kind, recorded):
    error, asked = _wait(SlurmJobInfo(job_id=5, state=state))
    assert error is not None and (error.kind, asked) == (kind, 1)
    assert getattr(error, "slurm_state", None) == recorded
    no_canary(error)
    assert str(error).endswith("UNKNOWN" if SHORT in state else state)


@pytest.mark.parametrize(
    ("reason", "shown"),
    [
        (f"held by {USER}", "unknown"),
        (f"ReqNodeNotAvail, UnavailableNodes:{SHORT}", "ReqNodeNotAvail"),
        ("(Resources)", "(Resources)"),
    ],
)
def test_the_reason_in_a_queue_timeout(reason, shown):
    info = SlurmJobInfo(
        job_id=5, state="PENDING", reason=reason, partition="cpu", account=f"x {USER}"
    )
    error, _ = _wait(*[info] * 9, timeout=20.0)
    assert isinstance(error, errors.QueueTimeoutError) and error.pending_reason == shown
    no_canary(error)
    assert f"Pending reason: {shown} (partition=cpu)." in str(error)
    assert f"Pending reasons seen: {shown}." in str(error)


def test_a_limit_ends_a_wait_whatever_its_reason_looks_like():
    info = SlurmJobInfo(job_id=5, state="PENDING", reason=f"QOSMaxPerJob {SHORT}")
    error, _ = _wait(*[info] * 9, blocked_timeout=10.0)
    assert isinstance(error, errors.JobBlockedError) and error.pending_reason == "unknown"
    no_canary(error)


OPERATOR_ENDS = (
    slurm_module.OPERATOR_SIDE_BUILD_REASON,
    slurm_module.BUILD_NODE_FAILED_REASON,
    f": {compute_network.OFFLINE_BUILD_MESSAGE}{compute_network.OFFLINE_BUILD_REASON}",
)


def _wait_messages():
    """Every message a wait ends with, as `(kind, message)`."""
    infos = [
        SlurmJobInfo(job_id=5, state="PENDING", reason=reason, **fields)
        for reason in (
            *REASONS,
            *slurm_module._BLOCKED_REASONS,
            "AssocGrpGRES",
            f"held by {USER}",
            f"ReqNodeNotAvail, UnavailableNodes:{SHORT}",
        )
        for fields in (
            {},
            {"partition": "cpu", "qos": "normal", "account": "a", "requested": "cpu=1,mem=1G"},
            {"partition": "cpu", "account": f"x {USER}"},
            {"qos": "normal"},
        )
    ]
    infos.append(SlurmJobInfo(job_id=5, state="PENDING"))
    infos.append(SlurmJobInfo(job_id=5, state=RAW))
    for info in infos:
        yield _wait(*[info] * 9, timeout=20.0)[0]
        for state in (*STATES[2:], "CANCELLED by 1234"):
            yield _wait(info, SlurmJobInfo(job_id=5, state=state))[0]
        if info.pending_category in ("limit", "blocked"):
            limits = {"blocked_timeout": 10.0, "limit_timeout": 10.0}
            for cancel, failure in ((False, None), (True, None), (True, errors.SSHError(RAW))):
                with mock.patch.object(SlurmBackend, "cancel", side_effect=failure):
                    yield _wait(*[info] * 9, cancel_blocked=cancel, **limits)[0]
    running = SlurmJobInfo(job_id=5, state="RUNNING")
    for timeout in (0.0, 7.5):
        yield _wait(*[running] * 9, timeout=timeout)[0]


def test_every_message_of_a_wait_is_shown_as_it_was_recorded():
    seen = set()
    for error in _wait_messages():
        assert error is not None
        kind, message = error.kind, str(error)
        seen.add(kind)
        row = attempt(error_kind=kind, error_message=message, slurm_job_id=5)
        assert is_wait_message(kind, message), message
        assert stored_text(row, "execution") == message
    assert seen == set(error_texts._WAIT_ENDED)
    assert is_wait_message("queue_timeout", f"{QUEUED} {KEPT}".replace("20", "1e+06"))
    for end in OPERATOR_ENDS:
        assert is_wait_message("slurm_job_failed", f"Environment build 7 failed: FAILED{end}")


HINT = "The job is waiting in the queue (Priority); this is normal congestion."
QUEUED = "Slurm job 5 did not start within 20 seconds. Last state: PENDING."
KEPT = "The job was not cancelled."
BLOCKED = (
    "Slurm job 5 stopped waiting after 10 seconds pending for a reason it cannot outwait: "
    "JobHeldUser. Pending reason: JobHeldUser. The job is held; release it with "
    "`scontrol release 5` or cancel it."
)


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("slurm_job_failed", f"Slurm job 5 failed: FAILED {SHORT}"),
        ("slurm_job_failed", f"{SHORT}: Slurm job 5 failed: FAILED"),
        ("slurm_job_failed", f"Slurm job 5 failed: FAILED Pending reasons seen: {RAW}."),
        ("slurm_job_failed", f"Slurm job 5 failed: FAILED\n{RAW}"),
        ("slurm_job_failed", "Slurm job 5 failed: FAILED\n"),
        ("execution_timeout", f"Slurm job 5 exceeded its Slurm time limit: TIMEOUT {SHORT}"),
        (
            "execution_timeout",
            f"Slurm job 5 did not finish within 9 seconds. Last state: {RAW}. {KEPT}",
        ),
        ("queue_timeout", f"{QUEUED} Pending reason: {RAW}. {HINT} {KEPT}"),
        ("queue_timeout", f"{QUEUED} Pending reason: Priority (partition={USER} x). {HINT} {KEPT}"),
        # The advice has to be the one for the reason and the partition.
        ("queue_timeout", f"{QUEUED} Pending reason: Priority. Ask {USER}. {KEPT}"),
        ("queue_timeout", f"{QUEUED} Pending reason: unknown. Ask {USER}. {KEPT}"),
        (
            "queue_timeout",
            f"{QUEUED} Pending reason: ReqNodeNotAvail, UnavailableNodes:{SHORT}. {HINT} {KEPT}",
        ),
        ("queue_timeout", f"{QUEUED} {KEPT} {RAW}"),
        ("job_blocked", f"{BLOCKED} {RAW}"),
        (
            "job_blocked",
            f"{BLOCKED} The job was not cancelled; cancel it with `scancel 6` or fix the cause.",
        ),
        (
            "job_blocked",
            f"{BLOCKED.replace('JobHeldUser. P', f'{RAW}. P')} {error_texts.CANCEL_FAILED}: {RAW}",
        ),
    ],
)
def test_another_form_of_a_waits_message_gets_the_fixed_text(kind, message):
    cause = error_texts._WAIT_ENDED[kind][0]
    row = attempt(error_kind=kind, error_message=message, slurm_job_id=5)
    check = "Slurm job 5 was submitted: check it before you run the call again."
    assert stored_text(row, "execution") == f"{cause} {check} Execution ID: {ID}."
    row = attempt(error_kind=kind, error_message=message, sbatch_fence="passed")
    assert stored_text(row, "execution") == (
        f"{cause} The run was not submitted. Execution ID: {ID}."
    )


def test_the_reason_of_a_failed_build():
    for end in ("", *OPERATOR_ENDS):
        reason = f"Environment build 7 failed: FAILED{end}"
        assert error_texts.build_reason(reason) == reason
        assert error_texts.build_reason(f"{reason} {RAW}") == "The environment build failed."
    assert error_texts.build_reason("") == "" and error_texts.build_reason(None) is None


def test_a_sentence_is_either_a_refusal_or_no_answer():
    assert not error_texts.REFUSALS & error_texts._NO_ANSWER
    for sentence in error_texts.REFUSALS:
        assert sentence == sentence.strip() and "\n" not in sentence


class _LaterError(errors.InfrastructureError):
    kind = "a_kind_from_a_later_version"


@pytest.mark.parametrize("error", [_LaterError(RAW), ValueError(RAW)])
def test_a_call_that_failed_with_a_kind_without_a_text(error):
    assert call_text(error, ID) == (
        "Nest could not complete the request because of an internal error. Ask your operator. "
        f"Request ID: {ID}."
    )


def test_who_reads_a_run_is_only_looked_up_when_the_texts_differ():
    operator = mock.Mock(return_value=True)
    shown = execution_pb2.ExecutionStatus(execution_id=ID, state="RUNNING")
    assert caller_texts(shown, attempt(error_message=None), "execution", operator) == shown
    operator.assert_not_called()
    failed = execution_pb2.ExecutionStatus(execution_id=ID, error_message=RAW)
    assert caller_texts(failed, attempt(), "execution", operator) == failed
    operator.assert_called_once_with()


def test_a_call_that_submits_nothing_says_nothing_about_a_submission():
    text = call_text(errors.SSHError(RAW), ID)
    assert text == (
        f"Nest could not connect to the Platform's login node. Try again later. Request ID: {ID}."
    )


# Stored rows, through every reader.


class StoredTextTests(_ConsoleExecutionsBase):
    def setUp(self):
        super().setUp()
        self.operator = self.identities.create_user(display_name="operator").id
        self.identities.grant_platform_role(self.operator, "platform_admin")
        self.key = uuid.uuid4().hex
        # It failed before any sbatch, so its row may have any of the kinds.
        with mock.patch.object(SlurmBackend, "submit_payload", side_effect=errors.SSHError(RAW)):
            self.execution_id = self.submit_detached(self.key).execution_id
            self.idle()

    def store(self, kind, message=RAW, **fields):
        """Stores a failure in the run's row."""
        columns = {
            "error_kind": kind,
            "error_message": message,
            "sbatch_fence": None,
            **fields,
        }
        names = ", ".join(f"{name} = %s" for name in columns)
        self.sql("ALTER TABLE execution_attempts DISABLE TRIGGER USER")
        self.sql(
            f"UPDATE execution_attempts SET {names} WHERE execution_id = %s",
            *columns.values(),
            self.execution_id,
        )
        self.sql("ALTER TABLE execution_attempts ENABLE TRIGGER USER")

    def rpcs(self, token) -> dict:
        """The run's status as each RPC of its submitter returns it."""
        ref = execution_pb2.ExecutionRef(idempotency_key=self.key)
        listing = self.stub.ListExecutions(
            execution_pb2.ListExecutionsRequest(), timeout=30, metadata=self.metadata(token)
        )
        return {
            "get": self.get(self.execution_id, token),
            "key": self.stub.GetExecution(ref, timeout=30, metadata=self.metadata(token)),
            "repeat": self.submit_detached(self.key, token=token),
            "cancel": self.cancel(self.execution_id, token).execution,
            "list": listing.executions[0].status,
        }

    def test_every_reader_gets_the_text_of_the_kind(self):
        token = self.token(self.member)
        for kind in RAW_KINDS:
            with self.subTest(kind=kind):
                self.store(kind)
                for name, status in self.rpcs(token).items():
                    no_canary(status)
                    self.assertEqual(status.error_kind, kind or "", name)
                    self.assertIn(f"Execution ID: {self.execution_id}.", status.error_message)
                for user in (self.member, self.owner, self.admin):
                    page = self.ok("GET", self.path(self.execution_id), user)
                    no_canary(json.dumps(page))
                    shown = page["execution"]["error_message"]
                    self.assertEqual(shown, status.error_message)
                    self.assertEqual(page["attempts"][0]["error_message"], shown)
                    self.assertEqual(page["execution"]["error_kind"], kind)
                    no_canary(json.dumps(self.ok("GET", self.path(), user)))

    def test_a_builds_reason_loses_the_platforms_settings(self):
        reason = (
            f"{error_texts.BUILD_NOT_READY}; the build ran on ENV_BUILD_PARTITION '{SHORT}', "
            f"whose nodes must have the same work directory {PATH}"
        )
        self.store("infrastructure_error", reason, sbatch_fence="passed", sbatch_started_at="now")
        [row] = self.attempts()
        self.sql(
            "INSERT INTO attempt_environment_builds "
            "(attempt_id, environment_id, source, state, failure_reason, finished_at) "
            "VALUES (%s, %s, 'build', 'failed', %s, now())",
            row["id"],
            "e" * 64,
            reason,
        )
        status = self.get(self.execution_id, self.token(self.member))
        page = self.ok("GET", self.path(self.execution_id), self.member)
        no_canary(status)
        no_canary(json.dumps(page))
        self.assertIn("could not use its result", status.environment_build.failure_reason)
        build = page["attempts"][0]["environment_build"]
        self.assertEqual(build["failure_reason"], status.environment_build.failure_reason)
        # An administrator who reads the output has all of it.
        self.projects.add_member(browser(self.owner), self.project, self.operator, "admin")
        status = self.get(self.execution_id, self.token(self.operator))
        self.assertEqual(status.environment_build.failure_reason, reason)

    def test_who_keeps_the_stored_text(self):
        self.store("ssh_error")
        self.projects.add_member(browser(self.owner), self.project, self.operator, "admin")

        def reads(user) -> set:
            status = self.get(self.execution_id, self.token(user))
            page = self.ok("GET", self.path(self.execution_id), user)
            self.assertEqual(status.error_kind, "ssh_error")
            return {
                status.error_message,
                page["execution"]["error_message"],
                page["attempts"][0]["error_message"],
            }

        self.assertEqual(reads(self.operator), {RAW})
        for user in (self.admin, self.owner, self.member):
            [text] = reads(user)
            no_canary(text)
        # Only the run's page and GetExecution have it.
        listing = self.stub.ListExecutions(
            execution_pb2.ListExecutionsRequest(),
            timeout=30,
            metadata=self.metadata(self.token(self.operator)),
        )
        no_canary(listing)
        no_canary(json.dumps(self.ok("GET", self.path(), self.operator)))
        # The role is read at each request.
        self.identities.revoke_platform_role(self.operator, "platform_admin")
        [text] = reads(self.operator)
        no_canary(text)

    def test_an_administrator_without_the_projects_output_reads_nothing_of_it(self):
        self.store("ssh_error")
        refused = self.refused(lambda: self.get(self.execution_id, self.token(self.operator)))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        status, _ = self.api("GET", self.path(self.execution_id), self.operator)
        self.assertEqual(status, 404)
        self.projects.add_member(browser(self.owner), self.project, self.operator, "viewer")
        self.assertEqual(self.get(self.execution_id, self.token(self.operator)).error_message, "")
        page = self.ok("GET", self.path(self.execution_id), self.operator)
        self.assertIsNone(page["execution"]["error_message"])
        self.assertIsNone(page["attempts"][0]["error_message"])

    def test_the_failure_hint_still_reads_the_stored_text(self):
        reason = "Environment build 7 failed: FAILED (compute network: none)"
        self.store("slurm_job_failed", reason)
        with mock.patch(
            "nest.auth.executions_api.failure_hint", side_effect=lambda _, k, m: f"{k}|{m}"
        ):
            page = self.ok("GET", self.path(self.execution_id), self.member)
        self.assertEqual(page["execution"]["failure_hint"], f"slurm_job_failed|{reason}")


class ServicePrincipalTests(_ServiceBase):
    def test_a_service_principal_gets_the_text_of_the_kind(self):
        with mock.patch.object(SlurmBackend, "submit_payload", side_effect=errors.SSHError(RAW)):
            execution_id = self.submit_ci().execution_id
            self.idle()
        status = self.get(execution_id, self.svc)
        self.assertEqual((status.state, status.error_kind), ("FAILED", "ssh_error"))
        self.assertIn("Nothing was submitted.", status.error_message)
        no_canary(status)


# The places that answer a call with an error.


class SenderTests(_ConsoleExecutionsBase):
    def failing(self, name, error):
        patcher = mock.patch.object(SlurmBackend, name, autospec=True, side_effect=error)
        patcher.start()
        self.addCleanup(patcher.stop)
        return patcher

    def answer(self, call, *, full: str = RAW) -> grpc.Call:
        """The refused call. Its text has no canary, and the log has `full` in a line with
        the request ID the text names."""
        with self.assertLogs("nest", "WARNING") as logs:
            error = self.refused(call)
        details = error.details() or ""
        no_canary(details)
        found = re.search(r" Request ID: ([0-9a-f]{32})\.$", details)
        assert found is not None, details
        lines = [r for r in logs.records if getattr(r, "request_id", None) == found[1]]
        texts = [logging.Formatter().format(record) for record in lines]
        self.assertTrue(any(full in text for text in texts), texts)
        return error

    def kind(self, error: grpc.Call) -> str | None:
        return dict(error.trailing_metadata() or ()).get(errors.ERROR_KIND_METADATA)

    def with_environment(self, **metadata):
        request = execution_pb2.ExecuteRequest(payload=payload())
        request.environment.CopyFrom(
            execution_pb2.EnvironmentFiles(pyproject_toml=PYPROJECT, uv_lock=b"version = 1\n")
        )
        return self.stub.Execute(request, timeout=30, metadata=self.metadata(**metadata))

    def test_each_kind_of_a_blocking_call(self):
        cases = [
            (errors.SSHError(RAW), grpc.StatusCode.UNAVAILABLE),
            (errors.SSHTimeoutError(RAW), grpc.StatusCode.DEADLINE_EXCEEDED),
            (errors.RemoteCommandError(RAW), grpc.StatusCode.INTERNAL),
            (errors.WorkerBundleError(RAW), grpc.StatusCode.FAILED_PRECONDITION),
            (errors.SubmissionUnknownError(RAW), grpc.StatusCode.UNKNOWN),
            (
                errors.SessionUnavailableError(RAW, interactive_required=False, operation="x"),
                grpc.StatusCode.FAILED_PRECONDITION,
            ),
            (errors.InfrastructureError(RAW), grpc.StatusCode.INTERNAL),
        ]
        for error, code in cases:
            with self.subTest(kind=error.kind):
                patcher = self.failing("submit_payload", error)
                answer = self.answer(lambda: self.execute())
                patcher.stop()
                self.assertEqual((answer.code(), self.kind(answer)), (code, error.kind))
                details = answer.details() or ""
                self.assertEqual(
                    "Nothing was submitted." in details, error.kind != "submission_unknown"
                )
                self.assertEqual(
                    "To reconnect, log in from an interactive terminal" in details,
                    error.kind == "session_unavailable",
                )
                [row] = self.sql("SELECT * FROM execution_attempts ORDER BY id DESC LIMIT 1")
                self.assertEqual(row["error_message"], RAW)  # The record keeps it.

    def test_an_error_without_a_kind(self):
        for error in (ValueError(RAW), RuntimeError(RAW), KeyError(RAW)):
            with self.subTest(error=type(error).__name__):
                patcher = self.failing("submit_payload", error)
                answer = self.answer(lambda: self.execute(), full=SHORT)
                patcher.stop()
                caught = not isinstance(error, KeyError)
                self.assertEqual(
                    answer.code(), grpc.StatusCode.INTERNAL if caught else grpc.StatusCode.UNKNOWN
                )
                self.assertIsNone(self.kind(answer))
                self.assertIn("internal error", answer.details() or "")

    def test_a_failure_after_the_submission_names_the_job(self):
        self.failing("wait_result", errors.SSHTimeoutError(RAW))
        answer = self.answer(lambda: self.execute())
        [worker] = self.sbatch_calls()
        details = answer.details() or ""
        self.assertIn(f"Slurm job {worker['job_id']} was submitted: check it", details)
        self.assertNotIn("Try again later", details)
        self.assertNotIn("Nothing was submitted", details)

    def test_a_failure_after_a_build_says_only_the_run_was_not_submitted(self):
        self.failing("submit_payload", errors.SSHError(RAW))
        details = self.answer(self.with_environment).details() or ""
        self.assertIn("The run was not submitted. Try again later.", details)
        self.assertNotIn("Nothing was submitted", details)

    def test_a_build_that_may_still_run(self):
        self.failing("wait_environment", errors.SSHTimeoutError(RAW))
        answer = self.answer(self.with_environment)
        self.assertEqual(self.kind(answer), "ssh_timeout")
        [build] = self.sbatch_calls()
        text = f"The environment build (Slurm job {build['job_id']}) may still be running"
        self.assertIn(text, answer.details() or "")
        [row] = self.attempts()
        status = self.get(row["execution_id"])
        self.assertEqual(status.error_kind, "environment_build_unknown")
        self.assertIn(text, status.error_message)
        no_canary(status)

    def test_a_batch_job_whose_sbatch_may_have_run_claims_nothing(self):
        self.failing("submit", errors.RemoteCommandError(RAW))
        answer = self.answer(lambda: self.submit())
        self.assertEqual(answer.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertNotIn("submitted", answer.details() or "")
        [row] = self.attempts()
        self.assertNotIn("submitted", self.get(row["execution_id"]).error_message)

    def submit_with(self, **fields: Any):
        """`SubmitJob` with `fields` changed, on a project's usual script."""
        request = dict[str, Any](workdir=self.batch_dir(), script="hello.sbatch") | fields
        return self.stub.SubmitJob(
            execution_pb2.SubmitJobRequest(**request), timeout=30, metadata=self.metadata()
        )

    def test_a_batch_job_with_a_value_no_command_can_have_is_refused_first(self):
        long = "x" * (BATCH_COMMAND_LIMIT + 1)
        for name in ("workdir", "script", "account", "partition", "time", "script_args"):
            for value, text in ((long, "too long together"), ("a\0b", "NUL bytes")):
                with self.subTest(name=name, text=text):
                    field = [value] if name == "script_args" else value
                    error = self.refused(lambda f=field, n=name: self.submit_with(**{n: f}))
                    self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)
                    self.assertIn(text, error.details() or "")
        self.assertEqual(self.sql("SELECT 1 FROM executions"), [])
        self.assertEqual(
            self.sql("SELECT 1 FROM security_audit_events WHERE event = 'run.submit'"), []
        )
        self.assert_nothing_sent()

    def test_the_longest_command_is_measured_as_it_is_sent(self):
        workdir = self.batch_dir()
        used = batch_command_bytes(workdir, "hello.sbatch", (), ("", "", ""))
        # Each quote takes five bytes in the command; an argument also has a space and two
        # quotes around it.
        room = BATCH_COMMAND_LIMIT - used - 3
        fits = "'" * (room // 5) + "x" * (room % 5)
        self.assertEqual(
            batch_command_bytes(workdir, "hello.sbatch", (fits,), ("", "", "")),
            BATCH_COMMAND_LIMIT,
        )
        self.submit_with(script_args=[fits])
        [job] = self.sbatch_calls()
        self.assertEqual(job["args"], [fits])
        error = self.refused(lambda: self.submit_with(script_args=[f"{fits}x"]))
        self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)

    def test_a_query_of_a_job(self):
        self.submit()
        [row] = self.attempts()
        request = execution_pb2.JobStatusRequest(job_id=row["slurm_job_id"])
        for error in (errors.SSHError(RAW), OSError(RAW)):
            with self.subTest(error=type(error).__name__):
                patcher = self.failing("status", error)
                answer = self.answer(
                    lambda: self.stub.GetJobStatus(request, timeout=30, metadata=self.metadata())
                )
                patcher.stop()
                known = isinstance(error, errors.SSHError)
                self.assertEqual(
                    answer.code(),
                    grpc.StatusCode.UNAVAILABLE if known else grpc.StatusCode.INTERNAL,
                )
                self.assertEqual(self.kind(answer), "ssh_error" if known else None)
                self.assertNotIn("submitted", answer.details() or "")

    def test_a_job_state_without_the_usual_form_settles_nothing(self):
        execution_id = self.submit_detached().execution_id
        self.idle()
        [row] = self.attempts()
        self.sql("UPDATE execution_attempts SET status = 'submitted' WHERE id = %s", row["id"])
        before = self.attempts()
        request = execution_pb2.JobStatusRequest(job_id=row["slurm_job_id"])

        def status(state):
            with mock.patch.object(SlurmBackend, "status", return_value=state):
                return self.stub.GetJobStatus(request, timeout=30, metadata=self.metadata()).state

        with self.assertLogs("nest", "WARNING") as logs:
            self.assertEqual(status(f"slurm_load_jobs error: {HOST}"), "UNKNOWN")
        self.assertIn(HOST, "\n".join(logs.output))
        self.assertEqual(self.attempts(), before)
        self.assertEqual(status("CANCELLED by 1234"), "CANCELLED by 1234")
        self.assertEqual(self.attempts()[0]["status"], "cancelled")
        self.assertIsNotNone(execution_id)

    def test_a_job_state_is_recorded_as_slurm_gave_it(self):
        self.submit_detached()
        self.idle()
        [row] = self.attempts()
        self.sql("UPDATE execution_attempts SET status = 'submitted' WHERE id = %s", row["id"])
        request = execution_pb2.JobStatusRequest(job_id=row["slurm_job_id"])
        with (
            mock.patch.object(SlurmBackend, "status", return_value=f"FAILED {SHORT}"),
            self.assertLogs("nest", "WARNING"),
        ):
            reply = self.stub.GetJobStatus(request, timeout=30, metadata=self.metadata())
        self.assertEqual(reply.state, "UNKNOWN")
        [row] = self.attempts()
        self.assertEqual((row["status"], row["slurm_state"]), ("failed", "FAILED"))

    def test_a_batch_job_the_caller_can_correct(self):
        missing = f"{PATH}/missing"
        answer = self.answer(lambda: self.submit_with(workdir=missing), full=missing)
        self.assertEqual(answer.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(self.kind(answer), "remote_command_error")
        self.assertIn(f"{DIRECTORY} Nothing was submitted. Req", answer.details() or "")
        self.assertEqual(self.sbatch_calls(), [])
        [row] = self.attempts()
        self.assertIn(f"{DIRECTORY} Exec", self.get(row["execution_id"]).error_message)

    def test_a_script_the_caller_can_correct(self):
        full = f"sbatch: error: Unable to open file {PATH}/hello.sbatch"
        self.failing("submit", errors.RemoteCommandError(f"Remote command failed:\n{full}"))
        answer = self.answer(lambda: self.submit(), full=full)
        self.assertEqual(answer.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn(f"{NOT_OPENED} Request ID", answer.details() or "")

    def test_a_signal_that_ends_ssh_leaves_every_submission_open(self):
        real = ControllerSSHTransport._process
        reached = []

        def process(transport, command, *args, **kwargs):
            if "nest-sbatch-started" not in command:
                return real(transport, command, *args, **kwargs)
            reached.append(command)
            return _signalled(["ssh"], signal.SIGKILL, b"")

        calls = {"worker": self.execute, "batch": self.submit, "build": self.with_environment}
        with mock.patch.object(ControllerSSHTransport, "_process", process):
            for name, call in calls.items():
                with self.subTest(name):
                    reached.clear()
                    answer = self.answer(call, full="Signal 9 ended SSH")
                    self.assertEqual(answer.code(), grpc.StatusCode.UNKNOWN)
                    self.assertEqual(self.kind(answer), "submission_unknown")
                    self.assertEqual(len(reached), 1)
                    row = self.sql("SELECT * FROM execution_attempts ORDER BY id DESC LIMIT 1")[0]
                    self.assertEqual(row["status"], "unknown")

    def test_a_database_that_cannot_be_asked_before_a_submission(self):
        with mock.patch.object(self.admission, "admit", side_effect=DatabaseError(RAW)):
            error = self.refused(lambda: self.execute())
        self.assertIn("Nothing was submitted; retry later.", error.details() or "")
        execution_id = self.submit_detached().execution_id
        self.idle()
        with mock.patch.object(
            self.admission.registry, "execution_owner", side_effect=DatabaseError(RAW)
        ):
            error = self.refused(lambda: self.get(execution_id))
        self.assertEqual(self.kind(error), "database_unavailable")
        self.assertNotIn("submitted", error.details() or "")

    def test_a_detached_run_on_a_stopping_controller(self):
        with mock.patch.object(self.runner, "run", side_effect=RuntimeError("shutdown")):
            error = self.refused(lambda: self.submit_detached())
        self.assertEqual(error.code(), grpc.StatusCode.UNAVAILABLE)
        [row] = self.attempts()
        self.assertEqual(
            (row["status"], row["error_kind"]), ("failed", "interrupted_before_sbatch")
        )
        self.assertEqual(
            self.get(row["execution_id"]).error_message,
            "The Controller is stopping; nothing was submitted",
        )

    def test_a_caller_who_leaves_during_the_build_gets_no_claim_about_it(self):
        ready = SlurmBackend.prepare_environment_bytes

        def prepare(slurm, *args, **kwargs):
            found = ready(slurm, *args, **kwargs)
            patcher = mock.patch("nest.controller._still_wanted", return_value=False)
            patcher.start()
            self.addCleanup(patcher.stop)
            return found

        self.failing("prepare_environment_bytes", prepare)
        error = self.refused(self.with_environment)
        self.assertEqual(self.kind(error), "client_gone")
        self.assertIn("the run was not submitted", error.details() or "")

    def test_a_cancellation_claims_what_the_record_shows(self):
        def cancel(slurm, *args, **kwargs):
            [*_, row] = self.attempts()
            self.sql(
                "UPDATE execution_attempts SET cancel_requested_at = now() WHERE id = %s", row["id"]
            )
            kwargs["before_submit"]()

        self.failing("submit_payload", cancel)
        error = self.refused(self.with_environment)
        self.assertIn("sbatch; the run was not submitted", error.details() or "")
        error = self.refused(lambda: self.execute())
        self.assertIn("sbatch; nothing was submitted", error.details() or "")

    def test_a_result_that_cannot_be_read(self):
        execution_id = self.submit_detached().execution_id
        self.idle()
        self.get(execution_id)
        self.failing("download_result", errors.RemoteCommandError(RAW))
        answer = self.answer(lambda: self.result(execution_id))
        self.assertEqual(self.kind(answer), "remote_command_error")

    def test_a_detached_runs_error_is_in_the_log_with_its_execution_id(self):
        for error in (errors.SSHError(RAW), ValueError(RAW), errors.WorkerBundleError(RAW)):
            with self.subTest(error=type(error).__name__):
                patcher = self.failing("submit_payload", error)
                with self.assertLogs("nest", "WARNING") as logs:
                    execution_id = self.submit_detached().execution_id
                    self.idle()
                patcher.stop()
                lines = [r.getMessage() for r in logs.records]
                self.assertTrue(any(RAW in m and execution_id in m for m in lines), lines)
                status = self.get(execution_id)
                no_canary(status)
                self.assertIn(f"Execution ID: {execution_id}.", status.error_message)

    def test_a_blocking_calls_error_is_in_the_log_with_its_execution_id(self):
        """The run's page names that ID, not the call's."""
        self.failing("submit_payload", ValueError(RAW))
        with self.assertLogs("nest", "WARNING") as logs:
            self.refused(lambda: self.execute())
        [row] = self.attempts()
        lines = [r.getMessage() for r in logs.records]
        self.assertTrue(any(RAW in m and row["execution_id"] in m for m in lines), lines)

    def test_a_record_that_cannot_be_read_claims_nothing(self):
        self.failing("submit_payload", errors.SSHError(RAW))
        for unread in (mock.Mock(side_effect=DatabaseError("gone")), mock.Mock(return_value=None)):
            with (
                self.subTest(unread=unread),
                mock.patch.object(self.admission.registry, "get_attempt", unread),
            ):
                details = self.answer(lambda: self.execute()).details() or ""
                self.assertIn("login node. Ask your operator. Request ID: ", details)

    def test_a_database_error_stays_in_the_log(self):
        with (
            mock.patch.object(
                self.admission.registry, "pass_sbatch_fence", side_effect=DatabaseError(RAW)
            ),
            self.assertLogs("nest", "ERROR") as logs,
        ):
            error = self.refused(lambda: self.execute())
        self.assertEqual(self.kind(error), "database_unavailable")
        no_canary(error.details())
        self.assertIn("the run was not submitted", error.details() or "")
        self.assertIn(HOST, "\n".join(logs.output))


@pytest.mark.parametrize("shape", [JobShapePolicy(), CPU_SHAPE], ids=["gpus", "cpu-only"])
def test_the_longest_accepted_command_fits_one_argument(shape):
    """`ssh` gets the whole command as one argument, at most 128 KiB with its end on Linux."""
    slurm = _backend(shape=shape)
    options = ("a" * 200, "p" * 200, "1-00:00:00")
    used = batch_command_bytes("/w", "job.sbatch", ("",), options)
    args = ("x" * (BATCH_COMMAND_LIMIT - used + 2),)
    assert batch_command_bytes("/w", "job.sbatch", args, options) == BATCH_COMMAND_LIMIT
    with mock.patch.object(slurm.transport, "_process", return_value=_completed()) as run:
        slurm.submit(
            "/w",
            "job.sbatch",
            gpu=0,
            cpu=64,
            account=options[0],
            partition=options[1],
            time=options[2],
            script_args=args,
            comment=submission_tag("0" * 32, 1),
            script_bytes=b"#!/bin/sh\n" if shape.no_gpus else None,
        )
    command = run.call_args.args[0].encode()
    assert BATCH_COMMAND_LIMIT < len(command) < 104 * 1024
    assert subprocess.run(["true", command], check=False).returncode == 0


class _Servicer(execution_pb2_grpc.ExecutionServiceServicer):
    """Not wrapped by the Controller, so only the listener sees its error."""

    def Execute(self, request, context):
        raise OSError(RAW)


@pytest.fixture
def refused_by():
    """Calls `Execute` on a listener with `service`; returns the refusal."""
    started = []

    def call(service=None, guard=None, metadata=(), request=b""):
        address, server = serve(RpcPolicy(), service, guard)
        started.append(server)
        with grpc.insecure_channel(address) as channel:
            stub = execution_pb2_grpc.ExecutionServiceStub(channel)
            message = execution_pb2.ExecuteRequest(payload=request)
            with pytest.raises(grpc.RpcError) as caught:
                stub.Execute(message, timeout=30, metadata=metadata)
        return cast(grpc.Call, caught.value)

    yield call
    for server in started:
        server.stop(None)


class _Loads:
    """Raises `error` when the Controller unpickles it."""

    def __init__(self, name, message="gone"):
        self.name, self.message = name, message

    def __reduce__(self):
        return (_missing, (self.name, self.message))


def _missing(name, message):
    raise ModuleNotFoundError(message, name=name)


class _Needs:
    """Raises `error` when the Controller unpickles it."""

    def __init__(self, error, message, fields):
        self.arguments = (error, message, fields)

    def __reduce__(self):
        return (_raise, self.arguments)


def _raise(error, message, fields):
    raise error(message, **fields)


@pytest.mark.parametrize(
    ("error", "fields", "needs"),
    [
        (AttributeError, {"name": "Model.fit"}, "'Model.fit'"),
        (AttributeError, {}, "something"),
        (AttributeError, {"name": PATH}, "something"),
        (ImportError, {"name": "torch", "name_from": "compile"}, "'compile'"),
        (ImportError, {"name": "torch", "path": PATH}, "'torch'"),
        (ImportError, {"name": "torch", "name_from": PATH}, "something"),
    ],
)
def test_the_local_executor_says_what_a_call_needs(refused_by, error, fields, needs):
    request = cloudpickle.dumps(_Needs(error, RAW, fields))
    refusal = refused_by(ExecutionService(executor="local"), request=request)
    assert refusal.code() == grpc.StatusCode.UNKNOWN
    assert refusal.details() == (
        f"The call needs {needs}, which this Controller's Python does not have; nothing was run"
    )


# Without the Execution Registry.


def _legacy(slurm):
    """The status and text of an `Execute` with an environment on `slurm`."""
    context = mock.Mock()
    context.invocation_metadata.return_value = ()
    context.abort.side_effect = _Aborted
    request = execution_pb2.ExecuteRequest(payload=b"x")
    request.environment.CopyFrom(
        execution_pb2.EnvironmentFiles(pyproject_toml=PYPROJECT, uv_lock=b"version = 1\n")
    )
    with pytest.raises(_Aborted):
        ExecutionService(slurm, executor="slurm").Execute(request, context)
    status, details = context.abort.call_args_list[0].args
    return status, re.sub(r"Request ID: [0-9a-f]{32}\.$", "", details).strip()


BUILD_RUNS = (
    "The environment build (Slurm job 77) may still be running, so the run was not submitted. "
    "Your operator has to confirm that the build has ended."
)


@pytest.mark.parametrize(
    ("method", "error", "status", "text"),
    [
        ("job_info", errors.SSHError(RAW), grpc.StatusCode.UNAVAILABLE, BUILD_RUNS),
        ("job_info", errors.RemoteCommandError(RAW), grpc.StatusCode.INTERNAL, BUILD_RUNS),
        ("job_info", ValueError(RAW), grpc.StatusCode.INTERNAL, BUILD_RUNS),
        (
            "build_environment",
            errors.SSHError(RAW),
            grpc.StatusCode.UNAVAILABLE,
            (
                "Nest could not connect to the Platform's login node. The run was not submitted. "
                "Try again later."
            ),
        ),
        (
            "wait_environment",
            errors.QueueTimeoutError("Slurm job 77 did not start.", job_id=77),
            grpc.StatusCode.DEADLINE_EXCEEDED,
            "Slurm job 77 did not start.",
        ),
        (
            "submit_payload",
            errors.SSHError(RAW),
            grpc.StatusCode.UNAVAILABLE,
            (
                "Nest could not connect to the Platform's login node. The run was not submitted. "
                "Try again later."
            ),
        ),
    ],
)
def test_a_build_without_the_registry(method, error, status, text):
    slurm = _backend()
    steps = {
        "stage_environment_bytes": mock.Mock(return_value="/nest/environments/" + "b" * 64),
        "environment_ready": mock.Mock(side_effect=[False, True]),
        "build_environment": mock.Mock(return_value=77),
        "job_info": mock.Mock(return_value=SlurmJobInfo(job_id=77, state="COMPLETED")),
        method: mock.Mock(side_effect=error),
    }
    with mock.patch.multiple(slurm, **steps):
        assert _legacy(slurm) == (status, text)


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("torch.nn", True),
        (None, False),
        (PATH, False),
        (HOST.replace(".", "-"), False),
        ("a" * 257, False),
    ],
)
def test_the_local_executor_names_a_missing_module(refused_by, name, shown):
    error = refused_by(
        ExecutionService(executor="local"), request=cloudpickle.dumps(_Loads(name, RAW))
    )
    assert error.code() == grpc.StatusCode.UNKNOWN
    details = error.details() or ""
    no_canary(details)
    if shown:
        assert "needs the module 'torch.nn'" in details
    else:
        assert "The call needs something, which" in details


class _Aborted(Exception):
    pass


def test_a_batch_script_without_the_registry():
    slurm = _backend()
    refused = errors.RemoteCommandError(
        f"Remote command failed:\nsbatch: error: Unable to open file {PATH}/job.sbatch"
    )
    context = mock.Mock()
    context.invocation_metadata.return_value = ()
    context.abort.side_effect = _Aborted
    request = execution_pb2.SubmitJobRequest(workdir="/w", script="job.sbatch")
    with (
        mock.patch.object(slurm, "read_batch_script", return_value=b"#!/bin/sh\n"),
        mock.patch.object(slurm, "submit", side_effect=refused),
        pytest.raises(_Aborted),
    ):
        ExecutionService(slurm, executor="slurm").SubmitJob(request, context)
    status, details = context.abort.call_args_list[0].args
    assert status == grpc.StatusCode.FAILED_PRECONDITION
    assert details.startswith(f"{NOT_OPENED} Request ID: ")


def test_the_controllers_wrapper_answers_an_error_nobody_caught(caplog):
    """With the ID of the call's own log lines, before the listener sees it."""
    context = mock.Mock()
    context.invocation_metadata.return_value = (("x-nest-request-id", ID),)
    context.code.return_value = None
    context.abort.side_effect = _Aborted
    with (
        caplog.at_level(logging.ERROR, logger="nest"),
        mock.patch("nest.controller.cloudpickle.loads", side_effect=OSError(RAW)),
        pytest.raises(_Aborted),
    ):
        ExecutionService(executor="local").Execute(execution_pb2.ExecuteRequest(), context)
    [(status, details)] = [call.args for call in context.abort.call_args_list]
    assert status == grpc.StatusCode.UNKNOWN
    assert details == call_text(OSError(RAW), ID)
    assert HOST in caplog.text


def test_an_error_outside_the_controllers_wrapper_has_no_text_of_its_own(refused_by, caplog):
    with caplog.at_level(logging.ERROR, logger="nest"):
        error = refused_by(_Servicer(), metadata=(("x-nest-request-id", ID),))
    assert error.code() == grpc.StatusCode.UNKNOWN
    no_canary(error.details())
    assert (error.details() or "").endswith(f"Request ID: {ID}.")
    assert any(getattr(r, "request_id", None) == ID and r.exc_info for r in caplog.records)
    assert HOST in caplog.text


def test_an_error_of_the_listeners_own_checks(refused_by, caplog):
    with (
        caplog.at_level(logging.ERROR, logger="nest"),
        mock.patch("nest.rpc_guard.client_address", side_effect=OSError(RAW)),
    ):
        error = refused_by()
    assert error.code() == grpc.StatusCode.UNKNOWN
    no_canary(error.details())
    assert HOST in caplog.text


def test_the_listener_still_answers_its_own_refusals(refused_by):
    with mock.patch("nest.rpc_guard._within", return_value=False):
        address, server = serve(RpcPolicy(allowed_peers=(ip_network("10.0.0.0/8"),)), _Servicer())
        try:
            with grpc.insecure_channel(address) as channel, pytest.raises(grpc.RpcError) as caught:
                execution_pb2_grpc.ExecutionServiceStub(channel).Execute(
                    execution_pb2.ExecuteRequest(), timeout=30
                )
        finally:
            server.stop(None)
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.PERMISSION_DENIED
    assert "gateway" in (error.details() or "")
