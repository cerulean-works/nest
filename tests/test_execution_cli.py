"""`Execution.status()` exit codes, `Execution.logs()` and `nest execution status|logs`
against a scripted in-process Controller: JSON output and CI exit statuses."""

import base64
import io
import json
import os
import tempfile
import uuid
from concurrent import futures
from typing import Any
from unittest import mock

import grpc
import pytest

from nest import cli
from nest.execution import Execution
from nest.proto import execution_pb2, execution_pb2_grpc

EXECUTION_ID = uuid.uuid4().hex


def status(state, **fields):
    terminal = state in ("SUCCEEDED", "FAILED", "CANCELLED")
    return execution_pb2.ExecutionStatus(
        execution_id=EXECUTION_ID,
        state=state,
        acknowledgement="CONFIRMED",
        terminal=terminal,
        slurm_job_id=7,
        platform="nano",
        **fields,
    )


class Controller(execution_pb2_grpc.ExecutionServiceServicer):
    def __init__(self):
        self.states = [status("SUCCEEDED", exit_code_known=True, outcome="returned")]
        self.log = b""
        self.terminal_after = 0
        self.live_state = "RUNNING"
        self.log_requests = []
        self.streams = []
        self.legacy = False
        self.refuse = None

    def GetExecution(self, request, context):
        if self.refuse is not None:
            context.abort(self.refuse, "Execution not found")
        assert request.execution_id == EXECUTION_ID
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def GetExecutionLog(self, request, context):
        if self.refuse is not None:
            context.abort(self.refuse, "Execution not found")
        offset = request.offset if request.HasField("offset") else None
        self.log_requests.append((offset, request.limit))
        self.streams.append((request.stream, request.rank if request.HasField("rank") else None))
        limit = request.limit or 65536
        start = max(len(self.log) - limit, 0) if offset is None else offset
        data = self.log[start : start + limit]
        terminal = len(self.log_requests) > self.terminal_after
        return execution_pb2.ExecutionLog(
            execution_id=EXECUTION_ID,
            exists=bool(self.log),
            data=data,
            offset=start,
            next_offset=start + len(data),
            size=len(self.log),
            slurm_job_id=7,
            state="SUCCEEDED" if terminal else self.live_state,
            terminal=terminal,
            stream="" if self.legacy else (request.stream or "output"),
            source=getattr(self, "source", ""),
        )


@pytest.fixture
def controller():
    servicer = Controller()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    execution_pb2_grpc.add_ExecutionServiceServicer_to_server(servicer, server)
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
        with (
            mock.patch.dict(os.environ, environ, clear=True),
            mock.patch("nest.execution.time.sleep"),
            mock.patch("time.sleep"),
        ):
            yield servicer
    server.stop(None)


def run(capsys, *argv):
    code = cli.main(["execution", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def test_status_exposes_exit_code_signal_and_outcome(controller):
    controller.states = [
        status("FAILED", exit_code_known=True, exit_code=0, exit_signal=9, error_kind="x")
    ]
    seen = Execution.attach(EXECUTION_ID).status()
    assert (seen.exit_code, seen.exit_signal, seen.outcome) == (0, 9, None)
    assert not seen.succeeded
    controller.states = [status("RUNNING")]
    running = Execution.attach(EXECUTION_ID).status()
    # Unknown is None, never a fabricated 0.
    assert (running.exit_code, running.exit_signal) == (None, None)


def test_logs_returns_a_bounded_window_with_a_cursor(controller):
    controller.log = b"line 1\nline 2\n"
    job = Execution.attach(EXECUTION_ID)
    tail = job.logs()
    assert (tail.text, tail.offset, tail.next_offset, tail.size) == ("line 1\nline 2\n", 0, 14, 14)
    assert tail.complete
    part = job.logs(5, offset=7)
    assert (part.data, part.next_offset) == (b"line ", 12)
    assert controller.log_requests == [(None, 65536), (7, 5)]
    bad: list[dict[str, Any]] = [
        {"tail": 0},
        {"tail": 1024 * 1024 + 1},
        {"offset": -1},
        {"tail": "64"},
    ]
    for kwargs in bad:
        with pytest.raises(ValueError):
            job.logs(**kwargs)
    assert len(controller.log_requests) == 2


def test_logs_read_the_output_by_default_and_the_worker_log_on_request(controller, capsys):
    controller.log = b"printed\n"
    job = Execution.attach(EXECUTION_ID)
    assert job.logs().stream == "output"
    assert job.logs(rank=2).text == "printed\n"
    assert job.logs(stream="worker").stream == "worker"
    assert controller.streams == [("output", None), ("output", 2), ("worker", None)]
    bad: list[dict[str, Any]] = [
        {"stream": "user.out"},
        {"stream": "worker", "rank": 0},
        {"rank": -1},
        {"rank": 1_000_000},
    ]
    for kwargs in bad:
        with pytest.raises(ValueError):
            job.logs(**kwargs)
    assert len(controller.streams) == 3
    controller.streams.clear()
    code, out, _ = run(capsys, "logs", EXECUTION_ID, "--worker", "--json")
    assert (code, json.loads(out)["stream"]) == (0, "worker")
    assert run(capsys, "logs", EXECUTION_ID, "--rank", "1")[0] == 0
    code, _, err = run(capsys, "logs", EXECUTION_ID, "--worker", "--rank", "1")
    assert code == 2 and "--rank" in err
    assert controller.streams == [("worker", None), ("output", 1)]


def test_an_older_controller_is_never_mislabelled(controller):
    # It ignores stream and rank and answers its only log, the worker job log.
    controller.log = b"combined\n"
    controller.legacy = True
    job = Execution.attach(EXECUTION_ID)
    assert job.logs().stream == "legacy"
    with pytest.raises(RuntimeError, match="predates separate logs"):
        job.logs(stream="worker")
    with pytest.raises(RuntimeError, match="predates separate logs"):
        job.logs(rank=1)


@pytest.mark.parametrize(
    ("state", "fields", "expected"),
    [
        ("SUCCEEDED", {"exit_code_known": True, "outcome": "returned"}, 0),
        ("FAILED", {"exit_code_known": True, "outcome": "raised"}, cli.EXIT_NOT_SUCCEEDED),
        ("FAILED", {"exit_code_known": True, "exit_signal": 15}, cli.EXIT_NOT_SUCCEEDED),
        ("CANCELLED", {"exit_code_known": True, "exit_signal": 9}, cli.EXIT_NOT_SUCCEEDED),
        ("UNKNOWN", {}, cli.EXIT_NOT_SUCCEEDED),
        ("RUNNING", {}, cli.EXIT_NOT_FINAL),
        ("QUEUED", {}, cli.EXIT_NOT_FINAL),
    ],
)
def test_status_json_and_exit_code_for_ci(controller, capsys, state, fields, expected):
    controller.states = [status(state, **fields)]
    code, out, _ = run(capsys, "status", EXECUTION_ID, "--json")
    assert code == expected
    payload = json.loads(out)
    assert payload["execution_id"] == EXECUTION_ID
    assert payload["state"] == state
    assert payload["succeeded"] is (state == "SUCCEEDED")
    known = fields.get("exit_code_known", False)
    assert payload["exit_code"] == (fields.get("exit_code", 0) if known else None)
    assert payload["exit_signal"] == (fields.get("exit_signal", 0) if known else None)
    assert payload["outcome"] == fields.get("outcome")


def test_status_strips_colour_from_a_failed_builds_log_tail(controller, capsys):
    """The Controller keeps SGR for the Console (#381); the SDK, CLI and --json give plain text."""
    coloured = "\x1b[1;31merror\x1b[0m: no solution\n\x1b[2mhint\x1b[22m: relax the pin"
    controller.states = [
        status(
            "FAILED",
            environment_build=execution_pb2.EnvironmentBuild(
                source="build", state="failed", slurm_job_id=41, log_tail=coloured
            ),
        )
    ]
    plain = "error: no solution\nhint: relax the pin"
    assert Execution.attach(EXECUTION_ID).status().build_log_tail == plain
    _, out, _ = run(capsys, "status", EXECUTION_ID)
    assert "\x1b" not in out and "    error: no solution\n    hint: relax the pin" in out
    _, out, _ = run(capsys, "status", EXECUTION_ID, "--json")
    assert json.loads(out)["build_log_tail"] == plain


def test_status_wait_polls_until_final(controller, capsys):
    controller.states = [status("QUEUED"), status("RUNNING"), status("FAILED", outcome="raised")]
    code, out, _ = run(capsys, "status", EXECUTION_ID, "--wait")
    assert code == cli.EXIT_NOT_SUCCEEDED
    assert f"{EXECUTION_ID}  FAILED" in out
    assert "outcome:    raised" in out


def test_status_shows_a_failed_builds_log_tail(controller, capsys):
    tail = "error: no solution for demo==9\nEnvironment build failed; the runtime was not marked ready."
    controller.states = [
        status(
            "FAILED",
            error_kind="slurm_job_failed",
            error_message="Environment build 41 failed: FAILED",
            environment_build=execution_pb2.EnvironmentBuild(
                source="build", state="failed", slurm_job_id=41, log_tail=tail
            ),
        )
    ]
    assert Execution.attach(EXECUTION_ID).status().build_log_tail == tail
    code, out, _ = run(capsys, "status", EXECUTION_ID)
    assert code == cli.EXIT_NOT_SUCCEEDED
    assert "  build log (last lines):\n    error: no solution for demo==9\n" in out
    code, out, _ = run(capsys, "status", EXECUTION_ID, "--json")
    assert json.loads(out)["build_log_tail"] == tail
    controller.states = [status("FAILED", error_kind="x")]
    code, out, _ = run(capsys, "status", EXECUTION_ID)
    assert "build log" not in out


def preflight(
    status="WARN",
    *,
    node_count=2,
    reason="uncorrected ECC errors are reported",
    reason_code="ecc_uncorrected",
):
    nodes = [
        execution_pb2.ExecutionInterconnectNode(
            node=0,
            status=status,
            reason=reason,
            reason_code=reason_code,
            gpu=execution_pb2.ExecutionInterconnectGpu(driver="570.86.15", visible=["0"]),
            ecc=execution_pb2.ExecutionInterconnectEcc(readable=True, uncorrected=1, corrected=0),
            checks={"gpu_visibility": "PASS", "ecc": status},
            nccl_env=["NCCL_DEBUG"],
        ),
        execution_pb2.ExecutionInterconnectNode(
            node=1,
            status="PASS",
            reason="all applicable checks passed",
            reason_code="all_passed",
            gpu=execution_pb2.ExecutionInterconnectGpu(driver="570.86.15", visible=["0"]),
            checks={"gpu_visibility": "PASS"},
        ),
    ]
    return execution_pb2.ExecutionInterconnect(
        status=status,
        reason=reason,
        reason_code=reason_code,
        mode="fail",
        node_count=node_count,
        recorded_at="2026-01-02T03:04:06+00:00",
        nodes=nodes[:node_count],
    )


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _bytes_field(field: int, payload: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(payload)) + payload


def test_status_never_exposes_reserved_legacy_interconnect_wire_fields(controller, capsys):
    # An older Controller may still put the removed fields on the wire under tags
    # now reserved: hostname (node 2), topology (nvlink 4), image path (10),
    # interfaces (node 11) and NCCL values (node 20 map). The SDK and CLI read
    # only known fields and never print any of these canaries.
    node = preflight().nodes[0]
    nvlink = node.nvlink
    nvlink.ParseFromString(nvlink.SerializeToString() + _bytes_field(4, b"CANARY-TOPO"))
    nccl_value = _bytes_field(1, b"NCCL_DEBUG") + _bytes_field(2, b"CANARY-NCCL-VALUE")
    node.ParseFromString(
        node.SerializeToString()
        + _bytes_field(2, b"CANARY-HOST")
        + _bytes_field(11, b"CANARY-IFACE")
        + _bytes_field(20, nccl_value)
    )
    report = preflight()
    report.ParseFromString(
        report.SerializeToString() + _bytes_field(10, b"/CANARY-IMAGE/runtime.sif")
    )
    controller.states = [
        status("SUCCEEDED", exit_code_known=True, outcome="returned", interconnect=report)
    ]
    seen = Execution.attach(EXECUTION_ID).status()
    assert seen.interconnect is not None
    payload = json.dumps(seen.as_dict())
    code, out, _ = run(capsys, "status", EXECUTION_ID)
    assert code == 0
    code, json_out, _ = run(capsys, "status", EXECUTION_ID, "--json")
    assert code == 0
    for text in (payload, out, json_out):
        for canary in ("CANARY", "hostname", "interfaces", "topology", '"image"'):
            assert canary not in text
    assert json.loads(json_out)["interconnect"]["nodes"][0]["nccl_env"] == ["NCCL_DEBUG"]


def _canary_preflight(canary):
    report = preflight()
    report.status = canary
    report.reason = canary
    report.reason_code = canary
    report.mode = canary
    report.recorded_at = canary
    report.started_at = canary
    report.finished_at = canary
    report.platform_id = canary
    report.slurm_job_id = canary
    report.image_sha256 = canary
    report.dropped_values = 0
    node = report.nodes[0]
    node.status = canary
    node.reason = canary
    node.reason_code = canary
    node.started_at = canary
    node.finished_at = canary
    node.devices.append(canary)
    hca = node.hcas.add(name=canary)
    hca.ports.add(port=canary, state=canary, link_layer=canary, rate=canary)
    node.verbs_devices.append(canary)
    node.gpu.driver = canary
    node.gpu.cuda = canary
    node.gpu.visible.append(canary)
    node.gpu.models.append(canary)
    node.gpu.names.append(canary)
    node.libraries.add(name="libnccl.so.2", loaded=True, version=canary)
    node.libraries.add(name="libibverbs.so.1", loaded=True, providers=[canary])
    node.libraries.add(name=canary, loaded=True)
    node.checks[canary] = "PASS"
    node.checks["ecc"] = canary
    node.nccl_env.append(canary)
    return report


def test_status_drops_untrusted_text_in_every_interconnect_field(controller, capsys):
    for canary in (
        "/home/alice/private/runtime.sif",
        "NCCL_DEBUG=INFO",
        "nvidia-smi: GPU 0000:01:00.0 lost /dev/nvidia0",
    ):
        controller.states = [
            status(
                "SUCCEEDED",
                exit_code_known=True,
                outcome="returned",
                interconnect=_canary_preflight(canary),
            )
        ]
        seen = Execution.attach(EXECUTION_ID).status()
        assert seen.interconnect is not None
        assert seen.interconnect["dropped_values"] > 0
        serialized = json.dumps(seen.as_dict())
        code, out, _ = run(capsys, "status", EXECUTION_ID)
        assert code == 0
        code, json_out, _ = run(capsys, "status", EXECUTION_ID, "--json")
        assert code == 0
        for text in (serialized, out, json_out):
            assert canary not in text


def test_status_shows_the_interconnect_preflight_in_text_and_json(controller, capsys):
    controller.states = [
        status(
            "FAILED",
            exit_code_known=True,
            outcome="raised",
            error_kind="remote_application_error",
            interconnect=preflight(),
        )
    ]
    seen = Execution.attach(EXECUTION_ID).status()
    assert seen.interconnect is not None
    assert seen.interconnect["status"] == "WARN"
    assert seen.interconnect["reason_code"] == "ecc_uncorrected"
    assert seen.interconnect["node_count"] == 2
    assert seen.interconnect["nodes"][0]["checks"] == {"gpu_visibility": "PASS", "ecc": "WARN"}
    code, out, _ = run(capsys, "status", EXECUTION_ID)
    assert code == cli.EXIT_NOT_SUCCEEDED
    assert "  interconnect: WARN — uncorrected ECC errors are reported (2 nodes)\n" in out
    code, out, _ = run(capsys, "status", EXECUTION_ID, "--json")
    payload = json.loads(out)
    assert payload["interconnect"]["status"] == "WARN"
    assert payload["interconnect"]["reason"] == "uncorrected ECC errors are reported"
    assert payload["interconnect"]["reason_code"] == "ecc_uncorrected"
    assert payload["interconnect"]["nodes"][0]["reason_code"] == "ecc_uncorrected"
    assert payload["interconnect"]["nodes"][1]["reason_code"] == "all_passed"
    assert payload["interconnect"]["node_count"] == 2
    assert [node["gpu"]["driver"] for node in payload["interconnect"]["nodes"]] == [
        "570.86.15",
        "570.86.15",
    ]
    assert payload["interconnect"]["nodes"][0]["ecc"] == {
        "readable": True,
        "uncorrected": 1,
        "corrected": 0,
    }
    assert payload["interconnect"]["nodes"][0]["nccl_env"] == ["NCCL_DEBUG"]
    serialized = json.dumps(payload)
    for key in ("hostname", "interfaces", "topology", '"image"'):
        assert key not in serialized
    # A skipped preflight is still shown, and a report on one node is singular.
    controller.states = [
        status(
            "SUCCEEDED",
            interconnect=execution_pb2.ExecutionInterconnect(
                status="SKIPPED",
                reason="CPU-only call",
                reason_code="skipped_cpu_only",
                node_count=0,
            ),
        )
    ]
    code, out, _ = run(capsys, "status", EXECUTION_ID)
    assert code == 0
    assert "  interconnect: SKIPPED — CPU-only call (0 nodes)\n" in out
    # An execution without a report prints no interconnect line and JSON null.
    controller.states = [status("SUCCEEDED", exit_code_known=True, outcome="returned")]
    code, out, _ = run(capsys, "status", EXECUTION_ID)
    assert code == 0
    assert "interconnect:" not in out
    code, out, _ = run(capsys, "status", EXECUTION_ID, "--json")
    assert json.loads(out)["interconnect"] is None


def test_status_wait_timeout_is_not_a_pass(controller, capsys):
    controller.states = [status("RUNNING")]
    code, _, err = run(capsys, "status", EXECUTION_ID, "--wait", "--timeout", "0")
    assert code == cli.EXIT_NOT_FINAL
    assert "not cancelled" in err


def test_logs_print_raw_bytes_and_json(controller, capsys, monkeypatch):
    controller.log = b"caf\xc3\xa9 \xff done\n"
    buffer = io.BytesIO()
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(buffer))
    assert cli.main(["execution", "logs", EXECUTION_ID]) == 0
    assert buffer.getvalue() == controller.log  # unchanged, even if not UTF-8
    monkeypatch.undo()
    code, out, _ = run(capsys, "logs", EXECUTION_ID, "--json", "--tail", "4")
    assert code == 0
    payload = json.loads(out)
    assert base64.b64decode(payload["data_base64"]) == controller.log[-4:]
    assert (payload["offset"], payload["next_offset"], payload["size"]) == (
        len(controller.log) - 4,
        len(controller.log),
        len(controller.log),
    )
    assert payload["exists"] is True


def test_logs_say_when_they_are_read_from_the_archive_or_an_excerpt(controller, capsys):
    controller.log = b"done\n"
    code, out, err = run(capsys, "logs", EXECUTION_ID)
    assert (code, out, err) == (0, "done\n", "")  # From the cluster: no note.
    assert json.loads(run(capsys, "logs", EXECUTION_ID, "--json")[1])["source"] == "cluster"
    controller.source = "excerpt"
    code, out, err = run(capsys, "logs", EXECUTION_ID)
    assert out == "done\n"
    assert "masked excerpt" in err
    assert json.loads(run(capsys, "logs", EXECUTION_ID, "--json")[1])["source"] == "excerpt"


def test_logs_follow_reads_from_the_cursor_until_final(controller, capsys):
    controller.log = b"epoch 1\n"
    controller.terminal_after = 2  # final from the third read on
    controller.states = [status("SUCCEEDED", outcome="returned")]
    code, out, _ = run(capsys, "logs", EXECUTION_ID, "--follow", "--json")
    assert code == 0
    lines = [json.loads(line) for line in out.splitlines()]
    assert [line["text"] for line in lines] == ["epoch 1\n", ""]
    assert lines[-1]["terminal"] is True
    # The first read is a tail; every later read continues at the cursor.
    assert controller.log_requests == [(None, 65536), (8, 65536), (8, 65536)]


def test_logs_follow_exit_status_reflects_the_outcome(controller, capsys):
    controller.log = b"Traceback ...\n"
    controller.states = [status("FAILED", outcome="raised")]
    code, out, _ = run(capsys, "logs", EXECUTION_ID, "--follow")
    assert code == cli.EXIT_NOT_SUCCEEDED
    assert "Traceback" in out


def test_logs_follow_stops_on_unknown_once_caught_up(controller, capsys):
    controller.log = b"0123456789"
    controller.terminal_after = 10**6  # never final
    controller.live_state = "UNKNOWN"
    controller.states = [status("UNKNOWN")]
    job = Execution.attach(EXECUTION_ID)
    # Read to the end of an UNKNOWN execution's log: following stops, as wait() does.
    assert job.logs(offset=0).complete
    # Not read to the end yet: keep reading.
    assert not job.logs(4, offset=0).complete
    controller.log_requests.clear()
    code, out, _ = run(capsys, "logs", EXECUTION_ID, "--follow", "--offset", "0", "--tail", "4")
    assert code == cli.EXIT_NOT_SUCCEEDED
    assert out == "0123456789"
    assert controller.log_requests == [(0, 4), (4, 4), (8, 4)]


def test_logs_follow_timeout_is_not_a_pass(controller, capsys):
    controller.log = b"epoch 1\n"
    controller.terminal_after = 10**6  # still RUNNING
    code, out, err = run(capsys, "logs", EXECUTION_ID, "--follow", "--timeout", "0")
    assert code == cli.EXIT_NOT_FINAL
    assert out == "epoch 1\n"
    assert "the execution is RUNNING" in err
    assert len(controller.log_requests) == 1


def test_logs_follow_timeout_holds_while_catching_up(controller, capsys):
    controller.log = b"x" * 40
    controller.terminal_after = 10**6  # still RUNNING, with a backlog to read
    code, out, _ = run(
        capsys, "logs", EXECUTION_ID, "--follow", "--timeout", "0", "--offset", "0", "--tail", "4"
    )
    assert code == cli.EXIT_NOT_FINAL
    assert out == "xxxx"
    assert controller.log_requests == [(0, 4)]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (("status", "not-an-id"), 2),
        (("logs", EXECUTION_ID, "--tail", "0"), 2),
        (("logs", EXECUTION_ID, "--follow", "--timeout", "-1"), 2),
    ],
)
def test_invalid_arguments_exit_2(controller, capsys, argv, expected):
    code, _, err = run(capsys, *argv)
    assert code == expected
    assert err.startswith("nest: ")


@pytest.mark.parametrize("code", [grpc.StatusCode.NOT_FOUND, grpc.StatusCode.PERMISSION_DENIED])
def test_a_refused_execution_is_never_a_pass(controller, capsys, code):
    controller.refuse = code
    for action in ("status", "logs"):
        exit_status, out, err = run(capsys, action, EXECUTION_ID, "--json")
        assert exit_status == 1
        assert out == ""
        assert "refused" in err


def test_an_unreachable_controller_exits_3(controller, capsys, monkeypatch):
    monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", "127.0.0.1:1")
    monkeypatch.setenv("NEST_RPC_TIMEOUT", "2")
    code, _, err = run(capsys, "status", EXECUTION_ID)
    assert code == 3
    assert err.startswith("nest: ")


@pytest.mark.parametrize(
    ("fields", "line"),
    [
        ({}, None),
        (
            {"package_download": execution_pb2.PackageDownload(phase="waiting")},
            "  packages:   Waiting to download packages",
        ),
        (
            {
                "package_download": execution_pb2.PackageDownload(
                    phase="downloading", files=40, files_done=12
                )
            },
            "  packages:   Downloading packages (12 of 40 files)",
        ),
        (
            {"rebuild_notice": execution_pb2.RebuildNotice(environment_id="e" * 64, packages=3)},
            (
                "  notice:     This environment works, but it can't be rebuilt on this Platform: "
                "3 packages have no usable wheel. Only the run's submitter and the Project's Owners "
                "and Admins can see their names."
            ),
        ),
        (
            # Every name, and none that could reach the terminal as something else.
            {
                "rebuild_notice": execution_pb2.RebuildNotice(
                    environment_id="e" * 64,
                    packages=501,
                    names=[*(f"p{i:03d}" for i in range(500)), "a\x1b[31m"],
                )
            },
            "  notice:     This environment works, but it can't be rebuilt on this Platform: "
            + ", ".join(f"p{i:03d}" for i in range(500))
            + " and 1 more have no usable wheel.",
        ),
    ],
)
def test_status_shows_the_packages_of_a_run(controller, capsys, recwarn, fields, line):
    controller.states = [status("SUCCEEDED", **fields)]
    _, out, err = run(capsys, "status", EXECUTION_ID)
    shown = [text for text in out.splitlines() if text.startswith(("  packages:", "  notice:"))]
    assert shown == ([] if line is None else [line])
    # Said once: not as a warning too.
    assert (err, len(recwarn)) == ("", 0)
    _, out, _ = run(capsys, "status", EXECUTION_ID, "--json")
    answer = json.loads(out)
    for field in ("package_download", "rebuild_notice"):
        assert (answer[field] is not None) == (field in fields)
    assert "u001b" not in out
