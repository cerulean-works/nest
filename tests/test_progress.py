"""A blocking `.remote()` call shows its progress on stderr (#289).

The renderer is driven directly with a fake clock: plain lines off a terminal
(no control codes), a live status line on a terminal, nothing with `off`, and the
phase lines of a cache hit, a build, the queue, the run and a failure. A fake
Controller served over real local gRPC then plays a whole call: `Execute` sends
the execution ID and waits while `GetExecution` walks through the phases, and the
client prints them on stderr only, never on stdout.
"""

import io
import threading
from concurrent import futures

import cloudpickle
import grpc
import pytest

from nest import progress as nest_progress
from nest.client import console_run_url, execute_remote, source_setting
from nest.config import ClientConfig, ConfigError, load_client_config
from nest.errors import (
    ERROR_KIND_METADATA,
    EXECUTION_ID_METADATA,
    QueueTimeoutError,
    RemoteExecutionError,
)
from nest.progress import ProgressReporter, format_elapsed
from nest.proto import execution_pb2, execution_pb2_grpc
from nest.remote import Resources

EXECUTION_ID = "4795d3a88c544e069e0be05db9626b03"
RUN_PAGE = f"https://nest.example/console/projects/p/executions/{EXECUTION_ID}"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Terminal(io.StringIO):
    def isatty(self):
        return True


def status(state, stage="", job=0, partition="", terminal=False):
    return execution_pb2.ExecutionStatus(
        execution_id=EXECUTION_ID,
        state=state,
        stage=stage,
        slurm_job_id=job,
        partition=partition,
        terminal=terminal,
    )


def reporter(mode="plain", stream=None, **kwargs):
    kwargs.setdefault("environ", {})
    kwargs.setdefault("has_environment", True)
    clock = kwargs.pop("clock", Clock())
    stream = stream if stream is not None else io.StringIO()
    return ProgressReporter(mode, stream, clock=clock, **kwargs), stream, clock


def walk(progress, clock, steps):
    """Applies `(seconds later, status)` steps, as the progress thread would."""
    for later, seen in steps:
        clock.now += later
        with progress._lock:
            progress.observe(seen)


CACHE_HIT = [
    (1, status("PREPARING", "preparing")),
    (1, status("PREPARING", "staging")),
    (2, status("QUEUED", job=12345, partition="gpu")),
    (30, status("RUNNING", job=12345, partition="gpu")),
]

BUILD = [
    (1, status("PREPARING", "preparing")),
    (2, status("PREPARING", "environment_build")),
    (60, status("PREPARING", "environment_build")),
    (63, status("PREPARING", "staging")),
    (2, status("QUEUED", job=7, partition="")),
    (5, status("RUNNING", job=7)),
]


def test_elapsed_reads_as_people_read_it():
    assert format_elapsed(0) == "0s"
    assert format_elapsed(8.9) == "8s"
    assert format_elapsed(72) == "1m 12s"
    assert format_elapsed(3600 + 180) == "1h 03m"
    assert format_elapsed(-3) == "0s"


def test_plain_lines_of_a_cache_hit():
    progress, stream, clock = reporter()
    progress.begin()
    progress.submitted(EXECUTION_ID)
    walk(progress, clock, CACHE_HIT)
    clock.now += 38
    progress.finish()
    assert stream.getvalue().splitlines() == [
        f"Submitted to Nest (execution {EXECUTION_ID})",
        "Environment ready (cached)",
        "Queued on Slurm (job 12345, partition gpu)",
        "Running on Slurm (job 12345)",
        "Finished in 1m 12s",
    ]
    assert "\r" not in stream.getvalue() and "\x1b" not in stream.getvalue()


def test_plain_lines_of_a_build():
    progress, stream, clock = reporter()
    progress.begin()
    progress.submitted(EXECUTION_ID)
    walk(progress, clock, BUILD)
    progress.finish()
    assert stream.getvalue().splitlines() == [
        f"Submitted to Nest (execution {EXECUTION_ID})",
        "Building Python environment... (first run for this lockfile; this can take a few minutes)",
        "Environment ready (built in 2m 03s)",
        "Queued on Slurm (job 7)",
        "Running on Slurm (job 7)",
        "Finished in 2m 13s",
    ]


def test_no_environment_line_without_environment_files_or_stages():
    # A call that sends no pyproject.toml/uv.lock builds nothing.
    progress, stream, clock = reporter(has_environment=False)
    progress.begin()
    progress.submitted(EXECUTION_ID)
    walk(progress, clock, CACHE_HIT)
    assert "Environment" not in stream.getvalue()
    # A Controller older than ExecutionStatus.stage reports no stage: nothing is claimed.
    progress, stream, clock = reporter()
    progress.begin()
    progress.submitted(EXECUTION_ID)
    walk(progress, clock, [(1, status("PREPARING")), (1, status("QUEUED", job=3))])
    assert stream.getvalue().splitlines()[1:] == ["Queued on Slurm (job 3)"]


def test_unknown_and_final_states_print_nothing_and_running_stops_reading():
    progress, stream, _clock = reporter()
    progress.submitted(EXECUTION_ID)
    with progress._lock:
        assert progress.observe(status("QUEUED", job=1)) is True
        assert progress.observe(status("UNKNOWN")) is True
        assert progress.observe(status("RUNNING", job=1)) is False
        assert progress.observe(status("SUCCEEDED", job=1, terminal=True)) is False
    assert stream.getvalue().splitlines()[1:] == [
        "Queued on Slurm (job 1)",
        "Running on Slurm (job 1)",
    ]


def test_a_failure_names_its_phase_and_the_run_page():
    progress, stream, clock = reporter(console_url=lambda eid: RUN_PAGE)
    progress.begin()
    progress.submitted(EXECUTION_ID)
    walk(progress, clock, [(1, status("QUEUED", job=9))])
    clock.now += 600
    progress.fail(QueueTimeoutError("Slurm job 9 did not start"))
    assert stream.getvalue().splitlines()[-1] == (
        f"Failed while queued on Slurm, after 10m 01s (QueueTimeoutError). Run page: {RUN_PAGE}"
    )


def test_a_failure_without_a_run_page_points_to_the_cli():
    progress, stream, clock = reporter()
    progress.begin()
    progress.submitted(EXECUTION_ID)
    walk(progress, clock, [(1, status("PREPARING", "environment_build"))])
    progress.fail(RuntimeError("build failed"))
    assert stream.getvalue().splitlines()[-1] == (
        "Failed while building the Python environment, after 1s (RuntimeError). "
        f"Details: nest execution status {EXECUTION_ID}"
    )


def test_a_function_that_raised_finished_running():
    progress, stream, clock = reporter()
    progress.begin()
    progress.submitted(EXECUTION_ID)
    clock.now += 5
    progress.fail(RemoteExecutionError("builtins.ValueError", "bad", "Traceback"))
    assert (
        stream.getvalue().splitlines()[-1]
        == "Finished in 5s; the function raised builtins.ValueError"
    )


def test_an_interrupt_says_the_execution_was_not_cancelled():
    progress, stream, clock = reporter()
    progress.begin()
    progress.submitted(EXECUTION_ID)
    walk(progress, clock, [(4, status("RUNNING", job=2))])
    progress.fail(KeyboardInterrupt())
    assert stream.getvalue().splitlines()[-1] == (
        "Stopped waiting while running, after 4s; the execution was not cancelled and may "
        f"still be running. Details: nest execution status {EXECUTION_ID}"
    )


def test_nothing_is_printed_before_the_controller_admits_the_call():
    # Refused before admission (no execution ID): the error alone tells the story.
    progress, stream, _ = reporter()
    progress.begin()
    progress.fail(ConnectionError("unavailable"))
    assert stream.getvalue() == ""


def test_off_prints_nothing():
    progress, stream, clock = reporter("off", stream=Terminal())
    progress.begin()
    progress.submitted(EXECUTION_ID, lambda eid: pytest.fail("off reads no status"))
    walk(progress, clock, BUILD)
    progress.fail(RuntimeError("x"))
    assert stream.getvalue() == ""
    assert progress._thread is None


def test_auto_off_a_terminal_and_on_a_dumb_terminal_prints_plain_lines():
    for stream, environ in ((io.StringIO(), {}), (Terminal(), {"TERM": "dumb"})):
        progress, stream, clock = reporter("auto", stream=stream, environ=environ)
        assert progress.terminal is False
        progress.begin()
        progress.submitted(EXECUTION_ID)
        walk(progress, clock, CACHE_HIT)
        progress.finish()
        assert "\r" not in stream.getvalue() and "\x1b" not in stream.getvalue()
        assert stream.getvalue().splitlines()[-1].startswith("Finished in")


def test_plain_on_a_terminal_prints_plain_lines():
    progress, _stream, _ = reporter("plain", stream=Terminal())
    assert progress.terminal is False


def test_a_terminal_shows_a_live_status_line(monkeypatch):
    monkeypatch.setattr(nest_progress, "SPINNER_INTERVAL", 0.01)
    progress, stream, clock = reporter("auto", stream=Terminal())
    assert progress.terminal is True
    progress.begin()
    progress.submitted(EXECUTION_ID)
    walk(progress, clock, [(3, status("QUEUED", job=5, partition="cpu"))])
    clock.now += 2
    for _ in range(200):
        if "Queued on Slurm... 5s" in stream.getvalue():
            break
        threading.Event().wait(0.01)
    progress.finish()
    output = stream.getvalue()
    # The status line is redrawn in place: carriage return and erase-line.
    assert "\r\x1b[2K" in output
    assert "Queued on Slurm... 5s" in output
    # The phase lines stay, and the last line ends the output with no status line after it.
    lines = [part.rsplit("\x1b[2K", 1)[-1] for part in output.split("\n")]
    assert f"Submitted to Nest (execution {EXECUTION_ID})" in lines
    assert "Queued on Slurm (job 5, partition cpu)" in lines
    assert output.endswith("Finished in 5s\n")
    assert not progress._thread.is_alive()


def test_only_one_call_owns_the_terminal_at_a_time():
    first, _first_stream, _ = reporter("auto", stream=Terminal())
    second, second_stream, _ = reporter("auto", stream=Terminal())
    first.begin()
    second.begin()
    first.submitted(EXECUTION_ID)
    second.submitted("0" * 32)
    try:
        assert first.terminal is True
        assert second.terminal is False
    finally:
        first.finish()
        second.finish()
    assert "\x1b" not in second_stream.getvalue()


def test_status_reads_stop_on_a_refusal_and_keep_on_a_transient_error(monkeypatch):
    monkeypatch.setattr(nest_progress, "PREPARING_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(nest_progress, "QUEUED_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(nest_progress, "PROCESS_READ_GAP", 0.0)

    class Refused(grpc.RpcError):
        def __init__(self, code):
            self._code = code

        def code(self):
            return self._code

    reads = []
    answers = [
        Refused(grpc.StatusCode.UNAVAILABLE),
        status("QUEUED", job=4),
        Refused(grpc.StatusCode.UNIMPLEMENTED),
    ]

    def read(execution_id):
        reads.append(execution_id)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    progress, stream, _ = reporter(clock=nest_progress.time.monotonic)
    progress.begin()
    progress.submitted(EXECUTION_ID, read)
    progress._thread.join(5)
    assert not progress._thread.is_alive()
    assert reads == [EXECUTION_ID] * 3
    assert "Queued on Slurm (job 4)" in stream.getvalue()
    progress.finish()


def test_a_rate_limited_read_stops_reading_and_reads_share_one_process_budget(monkeypatch):
    monkeypatch.setattr(nest_progress, "PREPARING_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(nest_progress, "PROCESS_READ_GAP", 0.0)

    class Limited(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.RESOURCE_EXHAUSTED

    reads = []

    def read(execution_id):
        reads.append(execution_id)
        raise Limited()

    progress, _, _ = reporter(clock=nest_progress.time.monotonic)
    progress.submitted(EXECUTION_ID, read)
    progress._thread.join(5)
    assert reads == [EXECUTION_ID]
    progress.finish()
    # However many calls wait, the process reads at most once per PROCESS_READ_GAP.
    monkeypatch.setattr(nest_progress, "PROCESS_READ_GAP", 60.0)
    monkeypatch.setattr(nest_progress, "_next_read_at", 0.0)
    assert nest_progress._take_read_turn() == 0.0
    assert 59 < nest_progress._take_read_turn() <= 60


def test_a_broken_stderr_never_fails_the_call():
    class Broken(io.StringIO):
        def write(self, text):
            raise OSError("closed")

    progress, _, clock = reporter(stream=Broken())
    progress.begin()
    progress.submitted(EXECUTION_ID)
    walk(progress, clock, CACHE_HIT)
    progress.finish()
    assert progress.enabled is False


def test_nest_progress_setting():
    assert load_client_config({}).progress == "auto"
    assert load_client_config({"NEST_PROGRESS": "PLAIN"}).progress == "plain"
    assert load_client_config({"NEST_PROGRESS": "off"}).progress == "off"
    with pytest.raises(ConfigError, match="NEST_PROGRESS must be one of auto, plain, off"):
        load_client_config({"NEST_PROGRESS": "quiet"})


def test_console_run_url_needs_the_origin_and_the_project():
    config = ClientConfig(auth_url="https://nest.example/")
    assert console_run_url(config, "p", EXECUTION_ID) == RUN_PAGE
    assert console_run_url(config, None, EXECUTION_ID) is None
    assert console_run_url(ClientConfig(), "p", EXECUTION_ID) is None


# A whole call through a fake Controller ------------------------------------


class FakeController(execution_pb2_grpc.ExecutionServiceServicer):
    """`Execute` waits until `GetExecution` has walked through `statuses`."""

    def __init__(self):
        self.statuses = []
        self.walked = threading.Event()
        self.outcome = "result"
        self.reads = 0

    def Execute(self, request, context):
        context.send_initial_metadata(((EXECUTION_ID_METADATA, EXECUTION_ID),))
        self.walked.wait(10)
        if self.outcome == "queue_timeout":
            context.set_trailing_metadata(
                ((ERROR_KIND_METADATA, "queue_timeout"), (EXECUTION_ID_METADATA, EXECUTION_ID))
            )
            context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, "Slurm job 12 did not start")
        context.set_trailing_metadata(((EXECUTION_ID_METADATA, EXECUTION_ID),))
        return execution_pb2.ExecuteResponse(result=cloudpickle.dumps(42))

    def GetExecution(self, request, context):
        assert request.execution_id == EXECUTION_ID
        self.reads += 1
        answer = self.statuses.pop(0) if self.statuses else None
        if not self.statuses:
            self.walked.set()
        if answer is None:
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, "no registry")
        return answer


@pytest.fixture
def fake(monkeypatch):
    for name in ("NEST_PROFILE", "NEST_AUTH_URL", "NEST_PROJECT_ID", "NEST_CONTROLLER_TLS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(nest_progress, "PREPARING_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(nest_progress, "QUEUED_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(nest_progress, "PROCESS_READ_GAP", 0.0)
    controller = FakeController()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    execution_pb2_grpc.add_ExecutionServiceServicer_to_server(controller, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", f"127.0.0.1:{port}")
    yield controller
    controller.walked.set()
    server.stop(0).wait()


def call():
    def compute():
        return 0

    with source_setting(False):
        return execute_remote(compute, Resources(), None)


def test_a_call_prints_its_phases_on_stderr_only(fake, monkeypatch, capsys):
    monkeypatch.setenv("NEST_PROGRESS", "plain")
    fake.statuses = [
        status("PREPARING", "preparing"),
        status("QUEUED", job=12, partition="gpu"),
        status("RUNNING", job=12, partition="gpu"),
    ]
    assert call() == 42
    out, err = capsys.readouterr()
    assert out == ""
    assert err.splitlines()[:3] == [
        f"Submitted to Nest (execution {EXECUTION_ID})",
        "Queued on Slurm (job 12, partition gpu)",
        "Running on Slurm (job 12)",
    ]
    assert err.splitlines()[3].startswith("Finished in ")
    assert len(err.splitlines()) == 4
    # Reading stopped once the call was seen running.
    assert fake.reads == 3


def test_a_failed_call_names_its_phase(fake, monkeypatch, capsys):
    monkeypatch.setenv("NEST_PROGRESS", "plain")
    fake.outcome = "queue_timeout"
    fake.statuses = [status("QUEUED", job=12)]
    with pytest.raises(QueueTimeoutError):
        call()
    out, err = capsys.readouterr()
    assert out == ""
    last = err.splitlines()[-1]
    assert last.startswith("Failed while queued on Slurm, after ")
    assert last.endswith(f"(QueueTimeoutError). Details: nest execution status {EXECUTION_ID}")


def test_a_controller_without_status_reads_still_reports_submit_and_finish(
    fake, monkeypatch, capsys
):
    monkeypatch.setenv("NEST_PROGRESS", "plain")
    fake.statuses = []  # GetExecution answers FAILED_PRECONDITION: reading stops.
    fake.walked.set()
    assert call() == 42
    out, err = capsys.readouterr()
    assert out == ""
    lines = err.splitlines()
    assert lines[0] == f"Submitted to Nest (execution {EXECUTION_ID})"
    assert lines[-1].startswith("Finished in ")


def test_off_keeps_stderr_clean(fake, monkeypatch, capsys):
    monkeypatch.setenv("NEST_PROGRESS", "off")
    fake.walked.set()
    assert call() == 42
    assert capsys.readouterr() == ("", "")
    assert fake.reads == 0
