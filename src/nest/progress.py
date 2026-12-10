"""
Progress of a blocking remote call, shown on stderr while `.remote()` waits.

A blocking call waits on one `Execute` RPC: admission, maybe an environment build,
the Slurm queue and the run itself, which can take many minutes on a first run.
Once the Controller sends the call's execution ID (in `Execute`'s initial
metadata), a background thread asks `GetExecution` for its state every few seconds
and prints one line each time the phase changes:

```text
Submitted to Nest (execution 4795d3a88c544e069e0be05db9626b03)
Building Python environment... (first run for this lockfile; this can take a few minutes)
Environment ready (built in 2m 03s)
Queued on Slurm (job 12345, partition gpu)
Running on Slurm (job 12345)
Finished in 4m 40s
```

`Execute` itself is unchanged: the progress thread only reads, and a failing
status read never affects the call. Polling stops once the call is seen running,
since the rest comes from `Execute`'s own answer, so it adds Slurm status queries
only while the call prepares or waits in the queue.

`NEST_PROGRESS` chooses how it is shown ([`config.PROGRESS_MODES`]):

- `auto` (the default): on a terminal, the phase lines plus one status line that
  updates in place with a spinner and the elapsed time; anywhere else, such as
  CI or a pipe, plain lines with no control codes.
- `plain`: plain lines, even on a terminal.
- `off`: nothing.

Progress goes only to stderr, never stdout, so the program's own output stays
clean. A Controller that sends no execution ID, or does not answer
`GetExecution`, shows no phases.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import threading
import time
from collections.abc import Callable
from typing import Any, TextIO

import grpc

from .proto import execution_pb2

logger = logging.getLogger(__name__)

PREPARING_POLL_INTERVAL = 5.0
"""Seconds between status reads while the call is being prepared."""

QUEUED_POLL_INTERVAL = 10.0
"""Seconds between status reads while the call waits in the Slurm queue."""

SLOW_POLL_INTERVAL = 30.0
"""Seconds between status reads once the call has waited `SLOW_POLL_AFTER`."""

PROCESS_READ_GAP = 5.0
"""
Fewest seconds between any two status reads of this process, whatever number of
calls wait at once: progress reads share the Controller's per-User and
per-address rate limits (`NEST_GRPC_RATE_LIMIT_PER_USER`, `..._PER_PEER`) with
the calls themselves, so they take at most 12 a minute.
"""

SLOW_POLL_AFTER = 300.0
"""Seconds of waiting after which status reads slow to `SLOW_POLL_INTERVAL`."""

STATUS_READ_TIMEOUT = 10.0
"""Deadline of one `GetExecution`, in seconds."""

SPINNER_INTERVAL = 0.1
"""Seconds between spinner frames on a terminal."""

_SPINNER = "|/-\\"

# A status read with one of these codes is never retried: the Controller does
# not offer it (no registry, too old), or does not let this caller read it.
_FINAL_READ_CODES = frozenset(
    {
        grpc.StatusCode.UNIMPLEMENTED,
        grpc.StatusCode.FAILED_PRECONDITION,
        grpc.StatusCode.PERMISSION_DENIED,
        grpc.StatusCode.UNAUTHENTICATED,
        grpc.StatusCode.NOT_FOUND,
        grpc.StatusCode.INVALID_ARGUMENT,
        # Rate limited: the calls themselves need that budget more.
        grpc.StatusCode.RESOURCE_EXHAUSTED,
    }
)

# What a failure line says the call was doing, by phase.
_DOING = {
    "submitting": "submitting",
    "submitted": "preparing",
    "preparing": "preparing",
    "building": "building the Python environment",
    "environment_ready": "preparing",
    "queued": "queued on Slurm",
    "running": "running",
}

# The short label of the terminal status line, by phase.
_LABEL = {
    "submitting": "Submitting to Nest",
    "submitted": "Preparing",
    "preparing": "Preparing",
    "building": "Building Python environment",
    "environment_ready": "Preparing",
    "queued": "Queued on Slurm",
    "running": "Running",
}

# Only one call at a time may own the terminal's status line; the others print
# plain lines, so concurrent calls never overwrite each other.
_terminal_lock = threading.Lock()
_terminal_owner: object | None = None

# When this process may next read a status (monotonic), shared by every call.
_read_gate = threading.Lock()
_next_read_at = 0.0


def _take_read_turn() -> float:
    """Takes the process's next status read turn: `0` when taken, else seconds to wait."""
    global _next_read_at
    now = time.monotonic()
    with _read_gate:
        if now < _next_read_at:
            return _next_read_at - now
        _next_read_at = now + PROCESS_READ_GAP
        return 0.0


def format_elapsed(seconds: float) -> str:
    """
    A duration as people read it: `"8s"`, `"1m 12s"` or `"2h 03m"`.

    Args:
        seconds (`float`): Nonnegative duration in seconds.
    """
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _wants_terminal(stream: TextIO, environ: Any) -> bool:
    if environ.get("TERM") == "dumb":
        return False
    try:
        return stream.isatty()
    except AttributeError, ValueError, OSError:
        return False


class ProgressReporter:
    """
    Shows a blocking call's phases on `stream` (stderr) as `mode` says.

    The call's thread calls [`progress.ProgressReporter.begin`] when it sends
    `Execute`, [`progress.ProgressReporter.submitted`] once the execution ID
    arrives, and [`progress.ProgressReporter.finish`] or
    [`progress.ProgressReporter.fail`] when it ends. In between, a daemon thread
    reads the execution's state with the `read_status` given to `submitted` and
    animates the terminal status line. Nothing here raises into the call: a write
    or status read that fails stops the progress output, never the call.

    Args:
        mode (`str`): One of [`config.PROGRESS_MODES`].
        stream (`TextIO`, *optional*): Where to write. Defaults to `sys.stderr`.
        console_url (`Callable[[str], str | None]`, *optional*): The Console page
            of an execution ID, named in a failure line; `None` when unknown.
        has_environment (`bool`, *optional*): Whether the call sends environment
            files (`pyproject.toml` and `uv.lock`). Without them nothing is said
            about an environment.
        clock (`Callable[[], float]`, *optional*): Monotonic clock, for tests.
        environ (`Mapping`, *optional*): Environment (`TERM`). Defaults to `os.environ`.
    """

    def __init__(
        self,
        mode: str,
        stream: TextIO | None = None,
        *,
        console_url: Callable[[str], str | None] | None = None,
        has_environment: bool = False,
        clock: Callable[[], float] = time.monotonic,
        environ: Any = None,
    ):
        self.stream = stream if stream is not None else sys.stderr
        environ = os.environ if environ is None else environ
        self.enabled = mode != "off"
        self.terminal = mode == "auto" and _wants_terminal(self.stream, environ)
        self._console_url = console_url
        self._has_environment = has_environment
        self._read_status: Callable[[str], Any] | None = None
        self._clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_at: float | None = None
        self._phase = "submitting"
        self._execution_id: str | None = None
        self._shown = False  # Whether any line or status line was written.
        self._status_line = ""  # The status line on screen, empty when none.
        self._owns_terminal = False
        # Evidence for the environment line: whether the Controller reports
        # stages at all, when a build was first seen, and whether it was reported.
        self._saw_stage = False
        self._build_seen_at: float | None = None
        self._environment_reported = False

    # The call's thread -----------------------------------------------------

    def begin(self) -> None:
        """Marks the moment `Execute` is sent; the elapsed time counts from here."""
        if not self.enabled:
            return
        with self._lock:
            self._started_at = self._clock()
            self._phase = "submitting"

    def submitted(self, execution_id: str, read_status: Callable[[str], Any] | None = None) -> None:
        """
        Reports the execution ID the Controller sent and starts following it.

        Args:
            execution_id (`str`): The call's Nest execution ID.
            read_status (`Callable[[str], ExecutionStatus]`, *optional*): Reads the
                execution's state (`GetExecution`). `None` shows no further phases.
        """
        if not self.enabled:
            return
        with self._lock:
            if self._execution_id is not None:
                return
            if self._started_at is None:
                self._started_at = self._clock()
            self._execution_id = execution_id
            self._phase = "submitted"
            self._line(f"Submitted to Nest (execution {execution_id})")
        # The status line starts only now: before the Controller admitted the
        # call, a sign-in or Project prompt may still be using the terminal.
        if self.terminal:
            self._claim_terminal()
        if self.terminal or read_status is not None:
            self._read_status = read_status
            self._thread = threading.Thread(target=self._follow, name="nest-progress", daemon=True)
            self._thread.start()

    def finish(self) -> None:
        """Reports that the call returned a result."""
        self._end(lambda elapsed: f"Finished in {elapsed}")

    def fail(self, error: BaseException) -> None:
        """
        Reports that the call ended with `error` in the current phase, with the
        Console run page (or the CLI command) to look at.
        """

        def message(elapsed: str) -> str:
            doing = _DOING.get(self._phase, "waiting")
            remote_type = getattr(error, "remote_type", None)
            if isinstance(remote_type, str):
                # The job ran and returned the function's exception.
                return f"Finished in {elapsed}; the function raised {remote_type}"
            if isinstance(error, KeyboardInterrupt):
                text = f"Stopped waiting while {doing}, after {elapsed}"
                if self._execution_id is not None:
                    text += "; the execution was not cancelled and may still be running"
            else:
                text = f"Failed while {doing}, after {elapsed} ({type(error).__name__})"
            return text + self._pointer()

        self._end(message)

    # Internals -------------------------------------------------------------

    def _pointer(self) -> str:
        if self._execution_id is None:
            return ""
        url = None
        if self._console_url is not None:
            try:
                url = self._console_url(self._execution_id)
            except Exception:  # noqa: BLE001 - a pointer never fails the call.
                url = None
        if url:
            return f". Run page: {url}"
        return f". Details: nest execution status {self._execution_id}"

    def _end(self, message: Callable[[str], str]) -> None:
        if not self.enabled:
            return
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            # Briefly, so the spinner stops first; a status read still in flight
            # is never waited for (it prints nothing once stopped).
            thread.join(timeout=2 * SPINNER_INTERVAL)
        with self._lock:
            # The status line goes first, so the last line is never redrawn over.
            self._clear_status()
            self._release_terminal()
            if self._shown and self._started_at is not None:
                self._line(message(format_elapsed(self._clock() - self._started_at)))

    def _claim_terminal(self) -> bool:
        global _terminal_owner
        with _terminal_lock:
            if _terminal_owner is None:
                _terminal_owner = self
                self._owns_terminal = True
        if not self._owns_terminal:
            self.terminal = False
        return self._owns_terminal

    def _release_terminal(self) -> None:
        global _terminal_owner
        if not self._owns_terminal:
            return
        with _terminal_lock:
            if _terminal_owner is self:
                _terminal_owner = None
        self._owns_terminal = False

    def _write(self, text: str) -> None:
        try:
            self.stream.write(text)
            self.stream.flush()
        except OSError, ValueError:
            # A closed or broken stderr: stop showing progress, keep the call.
            self.enabled = False
            self._stop.set()

    def _line(self, text: str) -> None:
        """Writes a permanent line, above the status line on a terminal. Holds `_lock`."""
        if not self.enabled:
            return
        self._shown = True
        if self.terminal and self._status_line:
            self._write("\r\x1b[2K" + text + "\n")
            self._status_line = ""
            self._draw_status(force=True)
        else:
            self._write(text + "\n")

    def _clear_status(self) -> None:
        if self.terminal and self._status_line:
            self._write("\r\x1b[2K")
            self._status_line = ""

    def _draw_status(self, *, force: bool = False) -> None:
        """Redraws the terminal status line. Holds `_lock`."""
        if not (self.enabled and self.terminal and self._owns_terminal):
            return
        if self._started_at is None:
            return
        frame = _SPINNER[int(self._clock() / SPINNER_INTERVAL) % len(_SPINNER)]
        elapsed = format_elapsed(self._clock() - self._started_at)
        text = f"{frame} {_LABEL.get(self._phase, 'Waiting')}... {elapsed}"
        width = shutil.get_terminal_size(fallback=(80, 24)).columns
        text = text[: max(1, width - 1)]
        if text != self._status_line or force:
            self._shown = True
            self._write("\r\x1b[2K" + text)
            self._status_line = text

    def _follow(self) -> None:
        """The progress thread: reads the state, and animates a terminal."""
        next_read = 0.0
        while not self._stop.is_set():
            read_status = self._read_status
            now = self._clock()
            if read_status is not None and self._execution_id is not None and now >= next_read:
                interval = self._poll_once(read_status)
                if interval is None:
                    self._read_status = None
                else:
                    next_read = self._clock() + interval
            if self.terminal:
                with self._lock:
                    if not self._stop.is_set():
                        self._draw_status()
                self._stop.wait(SPINNER_INTERVAL)
            elif self._read_status is None:
                return
            else:
                self._stop.wait(max(0.0, next_read - self._clock()))

    def _poll_once(self, read_status: Callable[[str], Any]) -> float | None:
        """One status read; the seconds to the next, or `None` to stop reading."""
        execution_id = self._execution_id
        assert execution_id is not None
        wait = _take_read_turn()
        if wait > 0:
            return wait
        try:
            status = read_status(execution_id)
        except grpc.RpcError as exc:
            read_code = getattr(exc, "code", None)
            code = read_code() if callable(read_code) else None
            logger.debug("Execution status read failed execution_id=%s code=%s", execution_id, code)
            if code in _FINAL_READ_CODES:
                return None
            return self._interval()
        except Exception as exc:  # noqa: BLE001 - progress never fails the call.
            logger.debug("Execution status read failed execution_id=%s: %r", execution_id, exc)
            return None
        with self._lock:
            if self._stop.is_set():
                return None
            keep_reading = self.observe(status)
        return self._interval() if keep_reading else None

    def _interval(self) -> float:
        started = self._started_at if self._started_at is not None else self._clock()
        if self._clock() - started >= SLOW_POLL_AFTER:
            return SLOW_POLL_INTERVAL
        if self._phase in ("submitted", "preparing", "building", "environment_ready"):
            return PREPARING_POLL_INTERVAL
        return QUEUED_POLL_INTERVAL

    def observe(self, status: execution_pb2.ExecutionStatus) -> bool:
        """
        Applies one `GetExecution` answer and prints the phase lines it implies.
        Holds `_lock`. Returns whether reading the state is still useful.

        A final state is never reported here: the call's own answer says how it
        ended. An `UNKNOWN` state changes nothing.
        """
        state, stage = status.state, status.stage
        if stage:
            self._saw_stage = True
        if state == "PREPARING":
            if stage == "environment_build":
                if self._phase != "building":
                    self._build_seen_at = self._clock()
                    self._phase = "building"
                    self._line(
                        "Building Python environment... (first run for this lockfile; "
                        "this can take a few minutes)"
                    )
            elif stage == "staging":
                self._environment_ready()
                self._phase = "environment_ready"
            elif self._phase == "submitted":
                self._phase = "preparing"
            return True
        if state == "QUEUED":
            self._environment_ready()
            if self._phase != "queued":
                self._phase = "queued"
                details = []
                if status.slurm_job_id:
                    details.append(f"job {status.slurm_job_id}")
                if status.partition:
                    details.append(f"partition {status.partition}")
                suffix = f" ({', '.join(details)})" if details else ""
                self._line(f"Queued on Slurm{suffix}")
            return True
        if state == "RUNNING":
            self._environment_ready()
            if self._phase != "running":
                self._phase = "running"
                job = f" (job {status.slurm_job_id})" if status.slurm_job_id else ""
                self._line(f"Running on Slurm{job}")
            return False
        return not status.terminal

    def _environment_ready(self) -> None:
        """
        Reports the environment once, for a call that sends environment files and
        when the Controller's stages show it: built when a build was seen, else
        cached. Without stages nothing is claimed.
        """
        if self._environment_reported or not (self._has_environment and self._saw_stage):
            return
        self._environment_reported = True
        if self._build_seen_at is not None:
            took = format_elapsed(self._clock() - self._build_seen_at)
            self._line(f"Environment ready (built in {took})")
        else:
            self._line("Environment ready (cached)")
