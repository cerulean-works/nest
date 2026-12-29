"""Progress of a blocking remote call on stderr (#289).

[`progress.Progress`] is driven with a fake clock and fake `ExecutionStatus`
answers for exact rendering: plain lines off a terminal, one updating spinner line
on a terminal, nothing with `off`, and every phase transition (environment cache
hit, build, queue, run, failure). A fake Controller over real local gRPC then
checks the whole client: `Execute` admits the call, `GetExecution` is polled with
the call's metadata, and progress reaches stderr only, never stdout.
"""

import io
import itertools
import os
import socket
import tempfile
import threading
import time
from concurrent import futures
from pathlib import Path
from typing import Any

import cloudpickle
import grpc
import pytest

from nest import client as client_module
from nest import polling as polling_module
from nest import progress as progress_module
from nest.client import execute_remote, poll_metadata, source_setting
from nest.config import load_client_config
from nest.errors import (
    EXECUTION_ID_METADATA,
    AuthenticationRequiredError,
    RemoteExecutionError,
    ResultLoadError,
)
from nest.login import NestUnavailableError
from nest.progress import BUILD_LINE, Progress, duration, run_url
from nest.proto import execution_pb2, execution_pb2_grpc
from nest.remote import Resources

EXECUTION_ID = "4795d3a88c544e069e0be05db9626b03"
PROJECT = "0b7f1c52-5d1e-4f43-9a35-0d2f3c1e9a77"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Terminal(io.StringIO):
    encoding = "utf-8"

    def isatty(self) -> bool:
        return True


def status(state, stage="", job=0, terminal=False, download=None):
    return execution_pb2.ExecutionStatus(
        execution_id=EXECUTION_ID,
        state=state,
        stage=stage,
        slurm_job_id=job,
        terminal=terminal,
        package_download=download,
    )


def downloading(**fields):
    """A status while the run waits for its packages."""
    download = execution_pb2.PackageDownload(phase="downloading", **fields) if fields else None
    return status("PREPARING", "downloading_packages", download=download)


def plain(clock=None, stream=None):
    stream = stream if stream is not None else io.StringIO()
    return Progress("plain", stream, clock=clock or Clock(), environ={}), stream


def lines(stream) -> list[str]:
    return stream.getvalue().splitlines()


def test_durations_are_short_and_readable():
    assert [duration(s) for s in (-1, 0, 45.9, 60, 72, 3599, 3600, 7500)] == [
        "0s",
        "0s",
        "45s",
        "1m 00s",
        "1m 12s",
        "59m 59s",
        "1h 00m",
        "2h 05m",
    ]


def test_the_console_link_needs_the_origin_and_the_project():
    assert run_url("https://nest.example/", PROJECT, EXECUTION_ID) == (
        f"https://nest.example/console/#/projects/{PROJECT}/executions/{EXECUTION_ID}"
    )
    assert run_url(None, PROJECT, EXECUTION_ID) is None
    assert run_url("https://nest.example", None, EXECUTION_ID) is None


def test_a_first_run_reports_every_phase_once_in_plain_lines():
    clock = Clock()
    progress, stream = plain(clock)
    progress.start()
    clock.advance(1)
    progress.accepted(EXECUTION_ID)
    assert progress.observe(status("PREPARING", "preparing")) is False
    assert progress.observe(status("PREPARING", "environment_build")) is True
    clock.advance(182)
    # The same phase again, and a stale answer from before it, change nothing.
    assert progress.observe(status("PREPARING", "environment_build")) is False
    assert progress.observe(status("PREPARING", "preparing")) is False
    assert progress.observe(status("PREPARING", "staging")) is True
    clock.advance(5)
    progress.observe(status("QUEUED", job=12345))
    clock.advance(30)
    progress.observe(status("RUNNING", job=12345))
    clock.advance(53)
    progress.finished()
    progress.close()
    assert lines(stream) == [
        f"nest: Submitted to Nest (execution {EXECUTION_ID})",
        f"nest: {BUILD_LINE}",
        "nest: Environment built (about 3m 02s)",
        "nest: Queued on Slurm (job 12345)",
        "nest: Running (job 12345)",
        "nest: Finished in 4m 31s",
    ]
    assert "\x1b" not in stream.getvalue() and "\r" not in stream.getvalue()


def test_without_a_build_record_a_cache_hit_is_only_reported_ready():
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID)
    progress.observe(status("PREPARING", "preparing"))
    progress.observe(status("PREPARING", "staging"))
    progress.observe(status("QUEUED", job=7))
    progress.finished()
    assert lines(stream)[1:] == [
        "nest: Environment ready",
        "nest: Queued on Slurm (job 7)",
        "nest: Finished in 0s",
    ]


def test_a_build_seen_only_before_the_queue_still_reports_its_duration():
    clock = Clock()
    progress, stream = plain(clock)
    progress.start()
    progress.accepted(EXECUTION_ID)
    progress.observe(status("PREPARING", "environment_build"))
    clock.advance(70)
    progress.observe(status("RUNNING", job=9))
    assert lines(stream)[2:] == ["nest: Environment built (about 1m 10s)", "nest: Running (job 9)"]


def built(source="build", state="succeeded", started="", finished=""):
    return execution_pb2.EnvironmentBuild(
        source=source,
        state=state,
        queued_at="2026-12-10T04:00:00+00:00",
        started_at=started,
        finished_at=finished,
    )


def recorded(state, build, stage="", job=0):
    answer = status(state, stage, job)
    answer.environment_build.CopyFrom(build)
    return answer


@pytest.mark.parametrize("stage", ["preparing", "staging"])
def test_a_recorded_cache_hit_is_said_to_be_cached_once(stage):
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID)
    hit = built(source="cache_hit")
    # A cache hit is recorded while the stage is still "preparing".
    progress.observe(recorded("PREPARING", hit, stage))
    progress.observe(recorded("PREPARING", hit, stage))
    progress.observe(recorded("QUEUED", hit, job=7))
    assert lines(stream)[1:] == [
        "nest: Environment ready (cached)",
        "nest: Queued on Slurm (job 7)",
    ]


@pytest.mark.parametrize("state", ["QUEUED", "RUNNING"])
def test_a_cache_hit_is_reported_when_the_first_poll_finds_the_job(state):
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID)
    progress.observe(recorded(state, built(source="cache_hit"), job=7))
    assert lines(stream)[1] == "nest: Environment ready (cached)"


def test_a_build_reports_the_recorded_duration_not_the_polled_one():
    clock = Clock()
    progress, stream = plain(clock)
    progress.start()
    progress.accepted(EXECUTION_ID)
    running = built(state="running", started="2026-12-10T04:01:00+00:00")
    progress.observe(recorded("PREPARING", running, "environment_build"))
    clock.advance(600)
    done = built(started="2026-12-10T04:01:00+00:00", finished="2026-12-10T04:04:02.5+00:00")
    progress.observe(recorded("PREPARING", done, "environment_build"))
    progress.observe(recorded("PREPARING", done, "staging"))
    progress.observe(recorded("QUEUED", done, job=1))
    assert lines(stream)[2:] == [
        "nest: Environment built in 3m 02s",
        "nest: Queued on Slurm (job 1)",
    ]


def test_a_build_never_seen_running_gets_no_duration():
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID)
    done = built(finished="2026-12-10T04:04:00+00:00")
    progress.observe(recorded("QUEUED", done, job=1))
    assert lines(stream)[1] == "nest: Environment built"


def test_an_unfinished_build_record_falls_back_to_what_the_polls_saw():
    clock = Clock()
    progress, stream = plain(clock)
    progress.start()
    progress.accepted(EXECUTION_ID)
    # The Controller lost the record's last write: nothing is claimed from it.
    stale = built(state="running", started="2026-12-10T04:01:00+00:00")
    progress.observe(recorded("PREPARING", stale, "environment_build"))
    clock.advance(70)
    progress.observe(recorded("PREPARING", stale, "staging"))
    assert lines(stream)[2:] == ["nest: Environment built (about 1m 10s)"]


def test_a_controller_without_stages_goes_from_preparing_to_the_queue():
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID)
    progress.observe(status("PREPARING"))
    progress.observe(status("QUEUED", job=3))
    assert lines(stream)[1:] == ["nest: Queued on Slurm (job 3)"]


def test_a_download_is_one_line_and_never_comes_back_after_the_build():
    clock = Clock()
    progress, stream = plain(clock)
    progress.start()
    progress.accepted(EXECUTION_ID)
    size = {"files": 4, "bytes": 1_200_000_000}
    # Whether the phase changed, which decides how soon the next poll comes.
    assert progress.observe(downloading(**size, bytes_done=312_000_000)) is True
    assert progress.observe(downloading(**size, bytes_done=900_000_000)) is False
    assert progress._text == "Downloading packages (900 MB of 1.2 GB)"
    # The run waits for its build. A stage that this SDK doesn't know reads the same.
    assert progress.observe(status("PREPARING", "preparing")) is True
    assert progress._text == "Preparing"
    assert progress.observe(status("PREPARING", "future_stage")) is False
    clock.advance(10)
    assert progress.observe(status("PREPARING", "environment_build")) is True
    clock.advance(182)
    assert progress.observe(downloading(**size)) is False
    assert progress.observe(status("QUEUED", job=12345)) is True
    assert progress.observe(downloading(**size)) is False
    progress.finished()
    assert lines(stream)[1:] == [
        "nest: Downloading packages (312 MB of 1.2 GB)",
        f"nest: {BUILD_LINE}",
        "nest: Environment built (about 3m 02s)",
        "nest: Queued on Slurm (job 12345)",
        "nest: Finished in 3m 12s",
    ]


def test_a_failure_during_a_download_names_the_phase():
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID)
    progress.observe(downloading())  # Without the message, the stage still names it.
    progress.failed(RuntimeError("disk full"))
    assert lines(stream)[1] == "nest: Downloading packages"
    assert lines(stream)[-1].startswith("nest: Failed while downloading packages after 0s.")


def test_on_a_terminal_the_spinner_follows_the_download(monkeypatch):
    monkeypatch.setattr(progress_module, "_owner", [None])
    monkeypatch.setattr(progress_module, "_waiting", [])
    stream = Terminal()
    progress = Progress("auto", stream, environ={"TERM": "xterm"})
    progress.start()
    progress.accepted(EXECUTION_ID)
    for done in (2, 12):
        progress.observe(downloading(files=40, files_done=done))
        for _ in range(100):
            if f"Downloading packages ({done} of 40 files)" in stream.getvalue():
                break
            threading.Event().wait(0.05)
        assert f"Downloading packages ({done} of 40 files)" in stream.getvalue()
    progress.finished()
    progress.close()


def test_final_and_unknown_states_are_left_to_the_call_itself():
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID)
    for state in ("SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN"):
        assert progress.observe(status(state, terminal=True)) is False
    assert len(lines(stream)) == 1


def test_a_failure_names_its_phase_and_the_console_page():
    clock = Clock()
    progress, stream = plain(clock)
    progress.start()
    url = run_url("https://nest.example", PROJECT, EXECUTION_ID)
    progress.accepted(EXECUTION_ID, url)
    progress.observe(status("QUEUED", job=12345))
    clock.advance(12)
    progress.failed(ConnectionError("gone"))
    # Late answers and a second ending print nothing.
    progress.observe(status("RUNNING", job=12345))
    progress.finished()
    progress.close()
    assert lines(stream)[-1] == (
        "nest: Failed while queued on Slurm after 12s. Error: ConnectionError: gone. "
        f"Execution {EXECUTION_ID}. See {url}"
    )
    assert len(lines(stream)) == 3


def test_a_failure_without_a_console_points_at_the_cli():
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID)
    progress.observe(status("PREPARING", "environment_build"))
    progress.failed(RuntimeError("build failed"))
    assert lines(stream)[-1] == (
        "nest: Failed while building the Python environment after 0s. "
        "Error: RuntimeError: build failed. "
        f"See `nest execution status {EXECUTION_ID}`."
    )


def test_a_remote_exception_and_an_interrupt_are_named_as_such():
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID)
    progress.observe(status("RUNNING", job=1))
    progress.failed(RemoteExecutionError("builtins.ValueError", "boom", "Traceback"))
    assert lines(stream)[-1].startswith("nest: The remote function raised after 0s.")
    progress.start()
    progress.failed(KeyboardInterrupt())
    # Before admission no phase is known: an older Controller may wait for hours.
    assert lines(stream)[-1] == "nest: Interrupted after 0s."


def test_a_call_that_was_never_sent_prints_nothing():
    progress, stream = plain()
    progress.failed(ValueError("bad setting"))
    progress.finished()
    progress.close()
    assert stream.getvalue() == ""


def test_off_writes_nothing_and_never_polls():
    stream = Terminal()
    polled = []
    progress = Progress("off", stream, environ={})
    progress.start()
    progress.accepted(EXECUTION_ID, poll=lambda: polled.append(1))
    progress.observe(status("RUNNING", job=1))
    progress.finished()
    progress.close()
    assert stream.getvalue() == ""
    assert polled == []
    assert progress.tty is False


def test_auto_draws_one_updating_line_on_a_terminal():
    stream = Terminal()
    progress = Progress("auto", stream, environ={"TERM": "xterm"})
    assert progress.tty is True
    progress.start()
    progress.accepted(EXECUTION_ID)
    progress.observe(status("QUEUED", job=5))
    deadline = threading.Event()
    for _ in range(50):
        if "Queued on Slurm (job 5)  " in stream.getvalue():
            break
        deadline.wait(0.05)
    progress.finished()
    progress.close()
    output = stream.getvalue()
    assert "\r\x1b[2K" in output
    assert any(frame in output for frame in progress_module._SPINNER)
    # The spinner line shows the phase and the elapsed time.
    assert "Queued on Slurm (job 5)  0s" in output
    # Phase lines stay; the spinner line is cleared before each and at the end.
    printed = [part.split("\r\x1b[2K")[-1] for part in output.split("\n")[:-1]]
    assert printed == [
        f"nest: Submitted to Nest (execution {EXECUTION_ID})",
        "nest: Queued on Slurm (job 5)",
        "nest: Finished in 0s",
    ]
    assert output.endswith("nest: Finished in 0s\n")


@pytest.mark.parametrize(
    ("mode", "stream", "environ"),
    [
        ("auto", io.StringIO(), {"TERM": "xterm"}),
        ("auto", Terminal(), {"TERM": "dumb"}),
        ("plain", Terminal(), {"TERM": "xterm"}),
    ],
)
def test_plain_lines_off_a_terminal_or_on_request(mode, stream, environ):
    progress = Progress(mode, stream, environ=environ)
    progress.start()
    progress.accepted(EXECUTION_ID)
    threading.Event().wait(0.25)
    progress.finished()
    progress.close()
    assert progress.tty is False
    assert "\x1b" not in stream.getvalue() and "\r" not in stream.getvalue()
    assert lines(stream) == [
        f"nest: Submitted to Nest (execution {EXECUTION_ID})",
        "nest: Finished in 0s",
    ]


def test_a_broken_stream_silences_progress():
    stream = io.StringIO()
    stream.close()
    progress = Progress("plain", stream, environ={})
    progress.start()
    progress.accepted(EXECUTION_ID)
    progress.finished()
    assert progress.enabled is False


def test_an_ascii_terminal_gets_an_ascii_spinner():
    stream = Terminal()
    stream.encoding = "ascii"  # type: ignore[misc]
    assert progress_module._spinner(stream) == progress_module._ASCII_SPINNER


class Polls:
    """Answers polls from a script; an exception in it is raised."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.count = 0
        self.done = threading.Event()

    def __call__(self):
        self.count += 1
        if not self.answers:
            self.done.set()
            raise _Rpc(grpc.StatusCode.UNAVAILABLE)
        answer = self.answers.pop(0)
        if not self.answers:
            self.done.set()
        if isinstance(answer, BaseException):
            raise answer
        return answer


class _Rpc(grpc.RpcError, grpc.Call):
    def __init__(self, code):
        self._code = code

    def code(self):
        return self._code

    def details(self):
        return ""

    def initial_metadata(self):
        return ()

    def trailing_metadata(self):
        return ()

    def is_active(self):
        return False

    def time_remaining(self):
        return None

    def cancel(self):
        return False

    def add_callback(self, callback):
        return False


@pytest.fixture
def fast_polls(monkeypatch):
    monkeypatch.setattr(progress_module, "FIRST_POLL", 0.01)
    monkeypatch.setattr(progress_module, "MAX_POLL", 0.02)
    monkeypatch.setattr(progress_module, "PROCESS_GAP", 0.0)


def test_polling_reports_phases_retries_outages_and_stops_at_the_end(fast_polls):
    polls = Polls(
        status("PREPARING", "environment_build"),
        _Rpc(grpc.StatusCode.UNAVAILABLE),
        status("QUEUED", job=8),
        status("SUCCEEDED", job=8, terminal=True),
        status("RUNNING", job=8),
    )
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID, poll=polls)
    assert polls.done.wait(1) is False  # the poller stopped at the final state
    progress.finished()
    progress.close()
    assert polls.count == 4
    assert lines(stream)[1:] == [
        f"nest: {BUILD_LINE}",
        "nest: Environment built (about 0s)",
        "nest: Queued on Slurm (job 8)",
        "nest: Finished in 0s",
    ]


@pytest.mark.parametrize(
    "code",
    [
        grpc.StatusCode.UNIMPLEMENTED,
        grpc.StatusCode.FAILED_PRECONDITION,
        grpc.StatusCode.PERMISSION_DENIED,
        grpc.StatusCode.NOT_FOUND,
        grpc.StatusCode.RESOURCE_EXHAUSTED,
        grpc.StatusCode.UNAUTHENTICATED,
    ],
)
def test_a_refused_poll_stops_polling_without_affecting_the_call(fast_polls, code):
    polls = Polls(_Rpc(code), status("RUNNING", job=1))
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID, poll=polls)
    threading.Event().wait(0.2)
    progress.finished()
    assert polls.count == 1
    assert lines(stream)[1:] == ["nest: Finished in 0s"]


def test_a_poll_that_cannot_renew_the_login_does_not_affect_the_call(fast_polls):
    polls = Polls(status("QUEUED", job=4), NestUnavailableError("no answer", in_doubt=True))
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID, poll=polls)
    poller = next(t for t in progress._threads if t.name == "nest-progress-poller")
    deadline = time.monotonic() + 30
    while not progress._lost and poller.is_alive() and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    try:
        assert progress._lost, (progress._lost, poller.is_alive(), polls.count)
        assert progress._text == "Waiting (last seen: queued on Slurm)"
        progress.finished()
        assert polls.count == 2
        assert lines(stream)[1:] == ["nest: Queued on Slurm (job 4)", "nest: Finished in 0s"]
    finally:
        progress.close()


def test_a_failure_after_polling_stopped_names_only_the_last_phase_seen(fast_polls):
    # Polling followed the call into the queue, then lost it (an ended session).
    polls = Polls(status("QUEUED", job=4), _Rpc(grpc.StatusCode.UNAUTHENTICATED))
    clock = Clock()
    progress, stream = plain(clock)
    progress.start()
    progress.accepted(EXECUTION_ID, poll=polls)
    poller = next(t for t in progress._threads if t.name == "nest-progress-poller")
    deadline = time.monotonic() + 30
    while not progress._lost and poller.is_alive() and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    try:
        assert progress._lost, (progress._lost, poller.is_alive(), polls.count)
        assert progress._text == "Waiting (last seen: queued on Slurm)"
        clock.advance(3720)
        progress.failed(ConnectionError("gone"))
        assert lines(stream)[-1] == (
            "nest: Failed after 1h 02m (last seen: queued on Slurm). "
            "Error: ConnectionError: gone. "
            f"See `nest execution status {EXECUTION_ID}`."
        )
    finally:
        progress.close()


def test_polling_ends_once_the_call_runs(fast_polls):
    polls = Polls(status("QUEUED", job=2), status("RUNNING", job=2), status("RUNNING", job=2))
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID, poll=polls)
    threading.Event().wait(0.2)
    progress.finished()
    assert polls.count == 2
    assert lines(stream)[-2] == "nest: Running (job 2)"


# #316: a call with an environment still shows its worker job queued and running.

BUILT = built(started="2026-12-10T04:01:00+00:00", finished="2026-12-10T04:01:30+00:00")
BUILDING = built(state="running", started="2026-12-10T04:01:00+00:00")
CACHED = built(source="cache_hit")


def environment_call(answers, finish=True):
    polls = Polls(*answers)
    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID, poll=polls)
    assert polls.done.wait(2)
    threading.Event().wait(0.1)
    if finish:
        progress.finished()
    progress.close()
    return polls, lines(stream)[1:]


def test_a_built_environment_then_the_worker_queued_running_and_finished(fast_polls):
    _, shown = environment_call(
        [
            recorded("PREPARING", BUILDING, "environment_build"),
            recorded("PREPARING", BUILT, "staging"),
            recorded("QUEUED", BUILT, job=21),
            recorded("RUNNING", BUILT, job=21),
        ]
    )
    assert shown == [
        f"nest: {BUILD_LINE}",
        "nest: Environment built in 30s",
        "nest: Queued on Slurm (job 21)",
        "nest: Running (job 21)",
        "nest: Finished in 0s",
    ]


def test_a_cached_environment_then_the_worker_queued_running_and_finished(fast_polls):
    _, shown = environment_call(
        [
            recorded("PREPARING", CACHED, "preparing"),
            recorded("QUEUED", CACHED, job=22),
            recorded("RUNNING", CACHED, job=22),
        ]
    )
    assert shown == [
        "nest: Environment ready (cached)",
        "nest: Queued on Slurm (job 22)",
        "nest: Running (job 22)",
        "nest: Finished in 0s",
    ]


def test_first_seeing_how_the_environment_became_ready_is_a_change():
    progress, _ = plain()
    progress.start()
    progress.accepted(EXECUTION_ID)
    # The cache hit is recorded while the call is still preparing: the next poll
    # comes FIRST_POLL later, not backed off, since the worker job follows at once.
    assert progress.observe(recorded("PREPARING", CACHED, "preparing")) is True
    assert progress.observe(recorded("PREPARING", CACHED, "preparing")) is False


def test_polls_never_back_off_past_build_poll_while_building(fast_polls, monkeypatch):
    # Backing off to MAX_POLL during a long build would miss a short worker job.
    monkeypatch.setattr(progress_module, "MAX_POLL", 60.0)
    monkeypatch.setattr(progress_module, "BUILD_POLL", 0.02)
    building = [recorded("PREPARING", BUILDING, "environment_build")] * 30
    polls, shown = environment_call([*building, recorded("RUNNING", BUILT, job=24)])
    assert polls.count == 31
    assert shown[-2:] == ["nest: Running (job 24)", "nest: Finished in 0s"]


@pytest.mark.parametrize("build", [BUILT, CACHED], ids=["built", "cached"])
def test_a_worker_job_that_ended_between_polls_is_still_named(fast_polls, build):
    first = (
        recorded("PREPARING", BUILDING, "environment_build")
        if build is BUILT
        else recorded("PREPARING", CACHED, "preparing")
    )
    done = recorded("SUCCEEDED", build, job=23)
    done.terminal = True
    _, shown = environment_call([first, done])
    ready = (
        "nest: Environment built in 30s" if build is BUILT else "nest: Environment ready (cached)"
    )
    assert shown[-3:] == [ready, "nest: Ran on Slurm (job 23)", "nest: Finished in 0s"]


def test_a_build_job_is_never_named_as_the_worker(fast_polls):
    # A Controller older than #298 records a failed build's job as the attempt's.
    failed = recorded("FAILED", built(state="failed", started="2026-12-10T04:01:00+00:00"), job=25)
    failed.environment_build.slurm_job_id = 25
    failed.terminal = True
    _, shown = environment_call(
        [recorded("PREPARING", BUILDING, "environment_build"), failed], finish=False
    )
    assert not any("job 25" in line for line in shown)


def test_without_a_build_record_a_failure_while_building_names_no_job(fast_polls):
    # A Controller with stages but no build record, older than #298, records a
    # failed build's job as the attempt's (#317 review).
    failed = status("FAILED", job=27, terminal=True)
    _, shown = environment_call([status("PREPARING", "environment_build"), failed], finish=False)
    assert not any("job 27" in line for line in shown)
    # One that succeeded did run a worker job, whatever the Controller records.
    done = status("SUCCEEDED", job=28, terminal=True)
    _, shown = environment_call([status("PREPARING", "environment_build"), done])
    assert shown[-2:] == ["nest: Ran on Slurm (job 28)", "nest: Finished in 0s"]


def test_a_job_seen_queued_is_not_named_again_when_it_ends(fast_polls):
    done = recorded("SUCCEEDED", CACHED, job=26)
    done.terminal = True
    _, shown = environment_call([recorded("QUEUED", CACHED, job=26), done])
    assert shown == [
        "nest: Environment ready (cached)",
        "nest: Queued on Slurm (job 26)",
        "nest: Finished in 0s",
    ]


def test_concurrent_calls_share_one_poll_slot_per_process(fast_polls, monkeypatch):
    monkeypatch.setattr(progress_module, "PROCESS_GAP", 0.1)
    monkeypatch.setattr(progress_module, "_last_poll", [float("-inf")])
    times: list[float] = []
    lock = threading.Lock()

    def poll():
        with lock:
            times.append(time.monotonic())
        return status("PREPARING")

    reporters = [plain()[0] for _ in range(3)]
    for progress in reporters:
        progress.start()
        progress.accepted(EXECUTION_ID, poll=poll)
    threading.Event().wait(0.55)
    for progress in reporters:
        progress.finished()
    times.sort()
    gaps = [later - earlier for earlier, later in itertools.pairwise(times)]
    assert len(times) >= 3
    assert min(gaps) >= 0.09
    # Three waiting calls poll no more often than one would.
    assert len(times) <= 7


def test_no_poll_runs_after_the_call_ended(fast_polls):
    polls = Polls(*(status("PREPARING") for _ in range(1000)))
    progress, _ = plain()
    progress.start()
    progress.accepted(EXECUTION_ID, poll=polls)
    threading.Event().wait(0.05)
    progress.finished()
    progress.close()
    count = polls.count
    threading.Event().wait(0.1)
    assert polls.count == count


class _FakeSession:
    def __init__(self, token, user_id):
        self.access_token, self.user_id = token, user_id


def _Session(token, user_id="u1") -> Any:
    """A stored session's two fields a poll reads."""
    return _FakeSession(token, user_id)


def test_each_poll_carries_the_sessions_current_access_token(monkeypatch):
    sent = (("x-nest-request-id", "r1"), ("x-nest-project-id", PROJECT))
    sent += (("authorization", "Bearer old"),)
    config = load_client_config({"NEST_PROFILE": "local"})
    current = [_Session("refreshed")]
    monkeypatch.setattr(client_module, "_session", lambda config, interactive: current[0])
    # The call outlived its token: the poll sends the refreshed one, nothing else changes.
    assert poll_metadata(config, sent, _Session("old")) == (
        ("x-nest-request-id", "r1"),
        ("x-nest-project-id", PROJECT),
        ("authorization", "Bearer refreshed"),
    )
    # A call without a session polls with its own metadata, and reads no session.
    current[0] = None
    assert poll_metadata(config, sent[:2], None) == sent[:2]
    # Signed out, or now another User: no poll is sent with someone else's token.
    with pytest.raises(AuthenticationRequiredError):
        poll_metadata(config, sent, _Session("old"))
    current[0] = _Session("other", user_id="u2")
    with pytest.raises(AuthenticationRequiredError):
        poll_metadata(config, sent, _Session("old"))
    # A CI service credential has no User and is refreshed the same way.
    current[0] = _Session("svc2", user_id=None)
    assert poll_metadata(config, sent, _Session("svc1", user_id=None))[-1] == (
        "authorization",
        "Bearer svc2",
    )


def test_the_progress_setting_is_validated(monkeypatch):
    monkeypatch.delenv("NEST_PROGRESS", raising=False)
    assert load_client_config({"NEST_PROFILE": "local"}).progress == "auto"
    for value, mode in (("plain", "plain"), ("OFF", "off"), ("auto", "auto")):
        config = load_client_config({"NEST_PROFILE": "local", "NEST_PROGRESS": value})
        assert config.progress == mode
    with pytest.raises(ValueError, match="NEST_PROGRESS must be one of auto, plain, off"):
        load_client_config({"NEST_PROFILE": "local", "NEST_PROGRESS": "verbose"})


class FakeController(execution_pb2_grpc.ExecutionServiceServicer):
    """Admits `Execute`, then walks `GetExecution` through the phases."""

    def __init__(self):
        self.result = cloudpickle.dumps(42)
        self.answers = [
            status("PREPARING", "environment_build"),
            status("PREPARING", "staging"),
            status("QUEUED", job=12345),
            status("RUNNING", job=12345),
        ]
        # Answered once `Execute` returned, as the execution's final status.
        self.final: Any = None
        self.returned = threading.Event()
        # Ends `Execute` with this status after admission, instead of a reply.
        self.abort: grpc.StatusCode | None = None
        self.polled = threading.Event()
        self.metadata: list[dict[str, str]] = []
        self.refs: list[str] = []

    def Execute(self, request, context):
        context.send_initial_metadata(((EXECUTION_ID_METADATA, EXECUTION_ID),))
        self.polled.wait(10)
        # The last answer reaches the client before the call ends.
        threading.Event().wait(0.2)
        context.set_trailing_metadata(((EXECUTION_ID_METADATA, EXECUTION_ID),))
        if self.abort is not None:
            context.abort(self.abort, "connection lost")
        self.returned.set()
        return execution_pb2.ExecuteResponse(result=self.result)

    def GetExecution(self, request, context):
        self.refs.append(request.execution_id)
        self.metadata.append(dict(context.invocation_metadata()))
        if self.final is not None and self.returned.is_set():
            return self.final
        if not self.answers:
            context.abort(grpc.StatusCode.UNAVAILABLE, "no more answers")
        answer = self.answers.pop(0)
        if not self.answers:
            self.polled.set()
        return answer


@pytest.fixture
def controller(monkeypatch, fast_polls):
    for name in ("NEST_PROFILE", "NEST_AUTH_URL", "NEST_CONTROLLER_TLS", "NEST_PROGRESS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NEST_PROJECT_ID", PROJECT)
    fake = FakeController()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    execution_pb2_grpc.add_ExecutionServiceServicer_to_server(fake, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", f"127.0.0.1:{port}")
    yield fake
    fake.polled.set()
    server.stop(0).wait()


def call(environment=True):
    """Calls through `execute_remote`, sending a project's environment unless told not to."""
    with source_setting(False), tempfile.TemporaryDirectory() as directory:
        project = Path(directory) if environment else None
        if project is not None:
            (project / "pyproject.toml").write_text(
                '[project]\nname = "x"\nversion = "0"\nrequires-python = ">=3.12"\n'
            )
            (project / "uv.lock").write_text('version = 1\nrequires-python = ">=3.12"\n')
        return execute_remote(lambda: 0, Resources(), project)


def test_a_remote_call_reports_progress_on_stderr_only(controller, capfd):
    assert call() == 42
    out, err = capfd.readouterr()
    assert out == ""
    assert err.splitlines() == [
        f"nest: Submitted to Nest (execution {EXECUTION_ID})",
        f"nest: {BUILD_LINE}",
        "nest: Environment built (about 0s)",
        "nest: Queued on Slurm (job 12345)",
        "nest: Running (job 12345)",
        "nest: Finished in 0s",
    ]
    # Polling ended once the call was running.
    assert controller.refs == [EXECUTION_ID] * 4
    # Polled in the call's own Project, under its request ID.
    for metadata in controller.metadata:
        assert metadata["x-nest-project-id"] == PROJECT
        assert metadata["x-nest-request-id"]


@pytest.mark.parametrize("cached", [False, True])
def test_a_remote_call_with_an_environment_reports_its_worker_job(controller, capfd, cached):
    # #316: the build or cache hit, then the worker job queued and running.
    build = CACHED if cached else BUILT
    controller.answers = (
        [recorded("PREPARING", CACHED, "preparing")]
        if cached
        else [
            recorded("PREPARING", BUILDING, "environment_build"),
            recorded("PREPARING", BUILT, "staging"),
        ]
    ) + [recorded("QUEUED", build, job=31), recorded("RUNNING", build, job=31)]
    assert call() == 42
    out, err = capfd.readouterr()
    assert out == ""
    ready = (
        ["nest: Environment ready (cached)"]
        if cached
        else [f"nest: {BUILD_LINE}", "nest: Environment built in 30s"]
    )
    assert err.splitlines() == [
        f"nest: Submitted to Nest (execution {EXECUTION_ID})",
        *ready,
        "nest: Queued on Slurm (job 31)",
        "nest: Running (job 31)",
        "nest: Finished in 0s",
    ]


def test_a_remote_exception_reports_where_it_failed(controller, capfd):
    controller.result = cloudpickle.dumps(
        {
            "__nest_remote_error_v1__": True,
            "type": "builtins.ValueError",
            "message": "boom",
            "traceback": "Traceback (most recent call last):\nValueError: boom\n",
        }
    )
    with pytest.raises(RemoteExecutionError):
        call()
    out, err = capfd.readouterr()
    assert out == ""
    assert err.splitlines()[-1] == (
        f"nest: The remote function raised after 0s. See `nest execution status {EXECUTION_ID}`."
    )


# #320: a result that cannot be loaded here is not blamed on a remote phase.

# Unpickling it imports a module this Python lacks, like a `torch` type would.
UNLOADABLE = b"\x80\x04cnest_missing_320.version\nTorchVersion\n."
UNLOADED = (
    "nest: The remote call succeeded after 0s, but its result could not be loaded here. "
    f"See `nest execution status {EXECUTION_ID}`."
)


def test_a_result_that_cannot_be_loaded_says_the_remote_call_succeeded(controller, capfd):
    # The worker built the environment, then ran and returned between two polls.
    controller.result = UNLOADABLE
    controller.answers = [recorded("PREPARING", BUILDING, "environment_build")]
    controller.final = recorded("SUCCEEDED", BUILT, job=41)
    controller.final.terminal = True
    with pytest.raises(ResultLoadError) as raised:
        call()
    error = raised.value
    assert error.module == "nest_missing_320"
    assert isinstance(error.__cause__, ModuleNotFoundError)
    assert getattr(error, "execution_id", None) == EXECUTION_ID
    message = str(error)
    assert message.startswith("The remote call succeeded, but its result could not be loaded")
    assert "No module named 'nest_missing_320'" in message
    assert "return plain Python types" in message
    assert "provides 'nest_missing_320' here" in message
    assert "building" not in message and "build" not in message
    out, err = capfd.readouterr()
    assert out == ""
    # The phases the polls missed come first, then how the call ended.
    assert err.splitlines() == [
        f"nest: Submitted to Nest (execution {EXECUTION_ID})",
        f"nest: {BUILD_LINE}",
        "nest: Environment built in 30s",
        "nest: Ran on Slurm (job 41)",
        UNLOADED,
    ]
    assert "building" not in err


def test_a_transport_failure_is_not_a_result_load_failure(controller, capfd):
    # The same call losing its connection instead: no result arrived, so nothing
    # says the remote call succeeded, and no catch-up poll names a worker job.
    controller.result = UNLOADABLE
    controller.answers = [recorded("PREPARING", BUILDING, "environment_build")]
    controller.final = recorded("SUCCEEDED", BUILT, job=45)
    controller.final.terminal = True
    controller.abort = grpc.StatusCode.UNAVAILABLE
    with pytest.raises(Exception) as raised:
        call()
    assert not isinstance(raised.value, (ResultLoadError, RemoteExecutionError))
    assert "result could not be loaded" not in str(raised.value)
    out, err = capfd.readouterr()
    assert out == ""
    assert "succeeded" not in err
    assert "job 45" not in err


def test_a_failing_catch_up_never_replaces_the_calls_error(controller, capfd):
    controller.result = UNLOADABLE
    controller.answers = [recorded("PREPARING", BUILDING, "environment_build")]
    # Not an ExecutionStatus: reporting it raises inside the catch-up.
    controller.final = execution_pb2.ExecuteResponse()
    with pytest.raises(ResultLoadError):
        call()
    out, err = capfd.readouterr()
    assert out == ""
    assert err.splitlines()[-1] == UNLOADED


def _caught_up(answer, *, seen=None, lost=False):
    """A call last seen building (or `seen`) whose worker returned before a poll saw it."""
    polls = Polls(answer)
    progress, stream = plain()
    progress.start()
    # FIRST_POLL is 5 s: the poller thread never polls during the test.
    progress.accepted(EXECUTION_ID, poll=polls)
    progress.observe(seen or recorded("PREPARING", BUILDING, "environment_build"))
    if lost:
        progress._lose()
    progress.catch_up()
    progress.failed(ResultLoadError(ModuleNotFoundError("No module named 'x'", name="x")))
    progress.close()
    return polls.count, lines(stream)[1:]


def test_progress_catches_up_with_the_final_state_before_the_error(monkeypatch):
    monkeypatch.setattr(progress_module, "PROCESS_GAP", 0.0)
    done = recorded("SUCCEEDED", BUILT, job=42)
    done.terminal = True
    count, shown = _caught_up(done)
    assert count == 1
    assert shown == [
        f"nest: {BUILD_LINE}",
        "nest: Environment built in 30s",
        "nest: Ran on Slurm (job 42)",
        UNLOADED,
    ]
    # A status that is not final yet is reported like any poll.
    count, shown = _caught_up(recorded("RUNNING", BUILT, job=43))
    assert shown[1:3] == ["nest: Environment built in 30s", "nest: Running (job 43)"]


def test_catching_up_polls_only_while_the_worker_job_is_unseen(monkeypatch):
    monkeypatch.setattr(progress_module, "PROCESS_GAP", 0.0)
    done = recorded("SUCCEEDED", CACHED, job=44)
    done.terminal = True
    # Already seen queued: nothing to catch up with.
    count, shown = _caught_up(done, seen=recorded("QUEUED", CACHED, job=44))
    assert count == 0
    assert shown[-2] == "nest: Queued on Slurm (job 44)"
    # Polling was refused (rate limit, session): no poll is sent again.
    count, _ = _caught_up(done, lost=True)
    assert count == 0
    # A poll that fails leaves progress as it was, and the call still ends.
    count, shown = _caught_up(_Rpc(grpc.StatusCode.UNAVAILABLE))
    assert count == 1
    assert shown == [
        f"nest: {BUILD_LINE}",
        UNLOADED,
    ]


def test_off_sends_no_poll_and_prints_nothing(controller, capfd, monkeypatch):
    monkeypatch.setenv("NEST_PROGRESS", "off")
    controller.polled.set()
    assert call() == 42
    assert capfd.readouterr() == ("", "")
    assert controller.refs == []


def test_an_unreachable_controller_prints_no_progress(monkeypatch, capfd):
    for name in ("NEST_PROFILE", "NEST_AUTH_URL", "NEST_CONTROLLER_TLS", "NEST_PROGRESS"):
        monkeypatch.delenv(name, raising=False)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", f"127.0.0.1:{port}")
    monkeypatch.setenv("NEST_RPC_TIMEOUT", "5")
    with pytest.raises(ConnectionError) as caught:
        call()
    out, err = capfd.readouterr()
    assert out == ""
    assert err.splitlines() == [
        "nest: Failed after 0s; no execution ID was received. "
        "Error: ConnectionError: " + caught.value.args[0].splitlines()[0].rstrip(".") + "."
    ]


def test_the_stage_field_keeps_its_number_beside_accounting():
    # Field numbers are wire format: `stage` (#289) must never reuse #271's 22.
    status = execution_pb2.ExecutionStatus
    assert (status.ACCOUNTING_FIELD_NUMBER, status.STAGE_FIELD_NUMBER) == (22, 23)


def test_concurrent_calls_share_one_spinner_line(monkeypatch):
    monkeypatch.setattr(progress_module, "_owner", [None])
    monkeypatch.setattr(progress_module, "_waiting", [])
    stream = Terminal()
    first = Progress("auto", stream, environ={"TERM": "xterm"})
    second = Progress("auto", stream, environ={"TERM": "xterm"})
    first.start()
    second.start()
    first.accepted("a" * 32)
    second.accepted("b" * 32)
    threading.Event().wait(0.3)
    second.observe(status("QUEUED", job=2))
    second.finished()
    second.close()
    threading.Event().wait(0.2)
    first.finished()
    first.close()
    assert progress_module._owner[0] is None
    output = stream.getvalue()
    # Only the first call ever draws a spinner frame.
    frames = [part for part in output.split("\r\x1b[2K") if part[:1] in progress_module._SPINNER]
    assert frames and all("Preparing" in part for part in frames)
    # Every phase line ends up on a line of its own, never in a spinner line.
    printed = [part.split("\r\x1b[2K")[-1] for part in output.split("\n")[:-1]]
    assert printed == [
        f"nest: Submitted to Nest (execution {'a' * 32})",
        f"nest: Submitted to Nest (execution {'b' * 32})",
        "nest: Queued on Slurm (job 2)",
        "nest: Finished in 0s",
        "nest: Finished in 0s",
    ]
    assert output.endswith("nest: Finished in 0s\n")


def test_the_spinner_line_fits_the_terminal(monkeypatch):
    monkeypatch.setattr(progress_module, "_owner", [None])
    monkeypatch.setattr(progress_module, "_columns", lambda stream: 30)
    stream = Terminal()
    progress = Progress("auto", stream, environ={"TERM": "xterm"})
    progress.start()
    progress.accepted(EXECUTION_ID)
    progress.observe(status("PREPARING", "environment_build"))
    threading.Event().wait(0.3)
    progress.close()
    frames = [
        part
        for part in stream.getvalue().split("\r\x1b[2K")
        if part[:1] in progress_module._SPINNER
    ]
    assert frames
    assert all(len(part) < 30 for part in frames)
    assert any(
        part.startswith(tuple(progress_module._SPINNER)) and "..." in part for part in frames
    )


def test_the_next_waiting_call_takes_the_spinner_over(monkeypatch):
    monkeypatch.setattr(progress_module, "_owner", [None])
    monkeypatch.setattr(progress_module, "_waiting", [])
    stream = Terminal()
    first = Progress("auto", stream, environ={"TERM": "xterm"})
    second = Progress("auto", stream, environ={"TERM": "xterm"})
    first.start()
    second.start()
    first.accepted("a" * 32)
    second.accepted("b" * 32)
    second.observe(status("QUEUED", job=2))
    threading.Event().wait(0.3)
    first.finished()
    first.close()
    assert progress_module._owner[0] is second
    handed_over = len(stream.getvalue())
    threading.Event().wait(0.3)
    # The waiting call now draws its own phase and elapsed time.
    later = stream.getvalue()[handed_over:].split("\r\x1b[2K")
    frames = [part for part in later if part and part[0] in progress_module._SPINNER]
    assert frames and all("Queued on Slurm (job 2)" in part for part in frames)
    second.finished()
    second.close()
    # Cleanup: nobody owns the line, nobody waits, and no spinner thread is left.
    assert progress_module._owner[0] is None
    assert progress_module._waiting == []
    assert not [t for t in first._threads + second._threads if t.is_alive()]
    assert stream.getvalue().endswith("nest: Finished in 0s\n")


def test_a_call_that_ended_never_takes_the_spinner_over(monkeypatch):
    monkeypatch.setattr(progress_module, "_owner", [None])
    monkeypatch.setattr(progress_module, "_waiting", [])
    stream = Terminal()
    first = Progress("auto", stream, environ={"TERM": "xterm"})
    second = Progress("auto", stream, environ={"TERM": "xterm"})
    other_stream = Progress("auto", Terminal(), environ={"TERM": "xterm"})
    first.start()
    second.start()
    other_stream.start()
    second.finished()
    second.close()
    first.finished()
    first.close()
    # The only call left writes to another terminal, so the line stays free.
    assert progress_module._owner[0] is None
    assert progress_module._waiting == [other_stream]
    other_stream.close()
    assert progress_module._waiting == []


def test_the_width_comes_from_the_terminal_behind_stderr(monkeypatch):
    class Narrow(Terminal):
        def fileno(self) -> int:
            return 99

    def size(fd):
        if fd != 99:
            raise OSError("not a terminal")
        return os.terminal_size((24, 10))

    monkeypatch.setattr(progress_module.os, "get_terminal_size", size)
    monkeypatch.setenv("COLUMNS", "80")
    assert progress_module._columns(Narrow()) == 24
    # A stream without a file descriptor falls back to `COLUMNS` (or 80).
    assert progress_module._columns(io.StringIO()) == 80


def test_an_ascii_stream_gets_every_line_in_ascii():
    stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    progress = Progress("plain", stream, environ={})
    progress.start()
    progress.accepted(EXECUTION_ID)
    progress.observe(status("PREPARING", "environment_build"))
    progress.finished()
    stream.flush()
    text = stream.buffer.getvalue().decode("ascii")
    assert progress.enabled is True
    assert "nest: Building Python environment... (first run for this lockfile" in text
    assert text.splitlines()[-1] == "nest: Finished in 0s"


def test_a_call_without_an_environment_never_reports_one():
    progress, stream = plain()
    progress.start(environment=False)
    progress.accepted(EXECUTION_ID)
    progress.observe(status("PREPARING", "staging"))
    progress.observe(recorded("QUEUED", built(source="cache_hit"), job=7))
    progress.finished()
    assert not any("Environment" in line for line in lines(stream))
    assert "nest: Queued on Slurm (job 7)" in lines(stream)


def test_a_remote_call_without_an_environment_reports_no_environment(controller, capfd):
    controller.answers = [
        status("PREPARING", "staging"),
        status("QUEUED", job=31),
        status("RUNNING", job=31),
    ]
    assert call(environment=False) == 42
    _, err = capfd.readouterr()
    assert "Environment" not in err
    assert "nest: Queued on Slurm (job 31)" in err.splitlines()


def test_a_failure_without_an_execution_id_says_so_and_gives_the_reason():
    progress, stream = plain()
    progress.start()
    progress.failed(ValueError("submit refused.\nsecond line"))
    assert lines(stream)[-1] == (
        "nest: Failed after 0s; no execution ID was received. Error: ValueError: submit refused."
    )


def test_a_failure_with_an_id_and_a_console_names_id_kind_and_reason():
    progress, stream = plain()
    progress.start()
    url = run_url("https://nest.example", PROJECT, EXECUTION_ID)
    progress.accepted(EXECUTION_ID, url)
    progress.failed(RuntimeError(""))
    assert lines(stream)[-1] == (
        f"nest: Failed while preparing after 0s. Error: RuntimeError. Execution {EXECUTION_ID}. "
        f"See {url}"
    )


class _Limited(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.RESOURCE_EXHAUSTED

    def details(self):
        return "rate limit exceeded"

    def trailing_metadata(self):
        return (("nest-error-kind", "rate_limited"), ("retry-after", "60"))


def test_catch_up_waits_out_an_active_rate_limit_backoff(fast_polls):
    polls = Polls(_Limited(), status("SUCCEEDED", job=9, terminal=True))
    progress, _ = plain()
    progress.start()
    progress.accepted(EXECUTION_ID, poll=polls)
    progress.observe(recorded("PREPARING", BUILDING, "environment_build"))
    poller = next(t for t in progress._threads if t.name == "nest-progress-poller")
    deadline = time.monotonic() + 30
    while polls.count < 1 and poller.is_alive() and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    assert polls.count == 1, (polls.count, poller.is_alive())
    deadline = time.monotonic() + 30
    while (
        progress._not_before <= time.monotonic()
        and poller.is_alive()
        and time.monotonic() < deadline
    ):
        threading.Event().wait(0.01)
    assert progress._not_before > time.monotonic(), (progress._not_before, poller.is_alive())
    progress.catch_up()
    assert polls.count == 1  # skipped: no GetExecution before the backoff ends
    progress.failed(ResultLoadError(ModuleNotFoundError("No module named 'x'", name="x")))
    progress.close()
    assert polls.count == 1


def test_polling_gives_up_after_bounded_rate_limit_refusals(fast_polls, monkeypatch):
    monkeypatch.setattr(polling_module, "BACKOFF_BASE", 0.001)
    monkeypatch.setattr(polling_module, "BACKOFF_CAP", 0.002)
    polls = Polls(*(_Limited() for _ in range(50)))
    monkeypatch.setattr(polling_module, "retry_after", lambda exc: 0.0)
    progress, _ = plain()
    progress.start()
    progress.accepted(EXECUTION_ID, poll=polls)
    poller = next(t for t in progress._threads if t.name == "nest-progress-poller")
    deadline = time.monotonic() + 30
    while not progress._lost and poller.is_alive() and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    assert progress._lost, (progress._lost, poller.is_alive(), polls.count)
    assert polls.count == polling_module.MAX_REFUSALS + 1
    progress.close()


def _watch_catch_up(progress, catching=None, gate=None):
    """
    Sets `held` once a catch-up's dispatch check found a poll in flight. Records only
    the `catching` thread's slot takes (with the polls then in flight); any other
    thread's slot acquisition waits for `gate`, so the test sets the interleaving.
    """
    held, log = threading.Event(), []
    real_dispatch, real_turn = progress._dispatch, progress._turn

    def dispatch(*, catch_up, take=True):
        answer = real_dispatch(catch_up=catch_up, take=take)
        if catch_up and answer is not None and answer > 0:
            held.set()
        return answer

    def turn(stop):
        if threading.current_thread() is catching:
            with progress._lock:
                log.append(progress._inflight)
        elif gate is not None:
            gate.wait(5)
        return real_turn(stop)

    progress._dispatch = dispatch
    progress._turn = turn
    return held, log


def test_catch_up_waits_for_a_poll_in_flight_and_sends_no_second_request_if_it_is_refused(
    fast_polls,
):
    """The poller is inside GetExecution (it may yet be refused): no second request."""
    entered, release = threading.Event(), threading.Event()
    count = [0]

    def poll():
        count[0] += 1
        entered.set()
        release.wait(5)
        raise _Limited()

    progress, _ = plain()
    progress.start()
    progress.accepted(EXECUTION_ID, poll=poll)
    progress.observe(recorded("PREPARING", BUILDING, "environment_build"))
    assert entered.wait(5)
    held, _ = _watch_catch_up(progress)
    catching = threading.Thread(target=progress.catch_up)  # while the first RPC is outstanding
    catching.start()
    assert held.wait(5)  # the catch-up saw the poll in flight; only now is it answered
    assert count[0] == 1
    release.set()
    catching.join(5)
    assert not catching.is_alive()
    assert count[0] == 1  # the refusal's backoff ended the catch-up without a request
    progress.failed(ResultLoadError(ModuleNotFoundError("No module named 'x'", name="x")))
    progress.close()
    assert count[0] == 1


def test_catch_up_polls_again_once_the_poll_in_flight_was_answered_too_early(fast_polls):
    """#470: that poll saw the call before the worker returned, so only a catch-up sees the end."""
    entered, release = threading.Event(), threading.Event()
    final = recorded("SUCCEEDED", BUILT, job=41)
    final.terminal = True
    catching = threading.Thread(target=lambda: progress.catch_up())
    calls, running, overlapped = [], [0], []

    def poll():
        running[0] += 1
        if running[0] > 1:
            overlapped.append(True)
        try:
            calls.append(threading.current_thread() is catching)
            if len(calls) == 1:
                entered.set()
                release.wait(5)
            if threading.current_thread() is catching:
                return final
            return recorded("PREPARING", BUILDING, "environment_build")
        finally:
            running[0] -= 1

    progress, stream = plain()
    progress.start()
    progress.accepted(EXECUTION_ID, poll=poll)
    assert entered.wait(5)
    # The background poller's next slot waits until the catch-up is done.
    gate = threading.Event()
    held, log = _watch_catch_up(progress, catching, gate)
    catching.start()
    assert held.wait(5)
    assert calls == [False]
    release.set()
    catching.join(5)
    assert not catching.is_alive()
    # The poll in flight, then the catch-up's own request that saw the end.
    assert calls == [False, True]
    assert not overlapped
    # Its one slot was taken after the poll in flight had ended, not reserved before.
    assert log == [0]
    gate.set()
    progress.failed(ResultLoadError(ModuleNotFoundError("No module named 'x'", name="x")))
    progress.close()
    assert lines(stream)[1:4] == [
        f"nest: {BUILD_LINE}",
        "nest: Environment built in 30s",
        "nest: Ran on Slurm (job 41)",
    ]


def test_catch_up_rechecks_the_backoff_after_waiting_for_its_poll_slot(fast_polls, monkeypatch):
    """A refusal that lands while catch_up waits in `_turn` still holds the request back."""
    polls = Polls(status("SUCCEEDED", job=9, terminal=True))
    progress, _ = plain()
    progress.start()
    progress.accepted(EXECUTION_ID, poll=polls)
    progress.observe(recorded("PREPARING", BUILDING, "environment_build"))
    progress._halt()  # no poller thread: only the catch-up path under test
    progress._stop.clear()
    real_turn = progress._turn

    def refused_meanwhile(stop):
        with progress._lock:
            progress._not_before = time.monotonic() + 60
        return real_turn(stop)

    monkeypatch.setattr(progress, "_turn", refused_meanwhile)
    progress.catch_up()
    assert polls.count == 0
    assert progress._inflight == 0


def _watched(poll):
    """A started call last seen building, whose background poller has not polled yet."""
    progress, _ = plain()
    progress.start()
    # FIRST_POLL is 5 s here: the background thread never polls during the test.
    progress.accepted(EXECUTION_ID, poll=poll)
    progress.observe(recorded("PREPARING", BUILDING, "environment_build"))
    return progress


def test_background_poll_waits_while_a_catch_up_is_in_flight(monkeypatch):
    monkeypatch.setattr(progress_module, "PROCESS_GAP", 0.0)
    entered, release = threading.Event(), threading.Event()
    count = [0]

    def poll():
        count[0] += 1
        entered.set()
        release.wait(5)
        return status("SUCCEEDED", job=9, terminal=True)

    progress = _watched(poll)
    catching = threading.Thread(target=progress.catch_up)
    catching.start()
    assert entered.wait(5)
    # The reverse interleaving: the poller's turn comes while the catch-up RPC is out.
    held = progress._dispatch(catch_up=False)
    assert held is not None and held > 0
    assert count[0] == 1
    release.set()
    catching.join(5)
    assert progress._inflight == 0
    progress.finished()
    progress.close()


def test_a_refused_catch_up_holds_the_background_poller_back(monkeypatch):
    monkeypatch.setattr(progress_module, "PROCESS_GAP", 0.0)
    polls = Polls(_Limited())  # retry-after 60
    progress = _watched(polls)
    progress.catch_up()
    assert polls.count == 1 and progress._inflight == 0
    # The refusal was recorded before the mark was released: the poller's slot at
    # t=5 finds the backoff, not a free path.
    held = progress._dispatch(catch_up=False)
    assert held is not None and 50 < held <= 60
    assert progress._dispatch(catch_up=True) is not None
    assert polls.count == 1
    progress.close()


def test_a_catch_up_refused_beyond_the_waiting_budget_loses_polling(monkeypatch):
    monkeypatch.setattr(progress_module, "PROCESS_GAP", 0.0)

    class _Far(_Limited):
        def trailing_metadata(self):
            return (("nest-error-kind", "rate_limited"), ("retry-after", "86400"))

    progress = _watched(Polls(_Far()))
    progress.catch_up()
    assert progress._lost
    assert progress._dispatch(catch_up=False) == 0.0  # the background poller ends
    progress.close()
