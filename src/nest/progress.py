"""
Progress of a blocking remote call, reported on stderr (#289).

A call through `@nest.remote` waits on one `Execute` RPC for admission, the
environment build, the Slurm queue and the run. While it waits, [`progress.Progress`]
reports each phase the Controller records, so a slow first run is visibly alive:

```text
nest: Submitted to Nest (execution 7d0c…)
nest: Building Python environment… (first run for this lockfile; this can take a few minutes)
nest: Environment built in 3m 02s
nest: Queued on Slurm (job 12345)
nest: Running (job 12345)
nest: Finished in 4m 31s
```

The phases come from polling `GetExecution` for the execution ID the Controller
sends in `Execute`'s initial metadata, 5 seconds after a change (including the
first sight of how the environment became ready) and backing off to every 30
seconds while nothing changes (every 10 seconds while the environment builds, so
the worker job that follows is seen), at most once every 5 seconds per process,
and never again once the call is running. A worker job that queued and finished
between two polls is still named once ("Ran on Slurm (job N)"), and when the
call ends with the function's exception or a result that cannot be loaded here
(#320), one last poll first reports the phases the polls missed. Polls count against the Controller's
rate limits: each pause is jittered, a `rate_limited` refusal is retried a bounded
number of times with exponential, jittered backoff ([`polling.Pacer`], #462), and any
other refusal ends the polls. A
Controller that sends no execution ID, or refuses `GetExecution`, gets no polls;
the call itself is never affected by progress. The environment build shows only on a Controller whose
`ExecutionStatus` carries `stage`; an older one reports "Preparing" until the job
is queued. A stage of `downloading_packages` shows the package download: one line on
a plain stream, and the newest phrase on the updating line.

How the environment became ready comes from the Controller's build record
(`ExecutionStatus.environment_build`, #288): "Environment ready (cached)" only for
a recorded cache hit, and "Environment built in …" with the time the build job
ran, as recorded. A Controller without that record gets "Environment ready", or
"Environment built (about …)" timed by the polls.

`NEST_PROGRESS` ([`config.PROGRESS_MODES`]) chooses the output: `auto` (the
default) draws one updating line with a spinner and the elapsed time when stderr
is a terminal, and prints plain lines without control codes elsewhere (CI, a
pipe); `plain` always prints plain lines; `off` prints nothing and polls nothing.
Progress never writes to stdout.
"""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, TextIO
from urllib.parse import quote

import grpc

from ._logging import get_logger
from .config import CONSOLE_PATH
from .errors import (
    ControllerRefusalError,
    RemoteExecutionError,
    ResultLoadError,
    check_executions_hint,
    is_unconfirmed,
)
from .package_status import download_text
from .polling import BACKOFF_BASE, MAX_RETRY_AFTER, Pacer, is_rate_limited, retry_after

logger = get_logger("nest.progress")

__all__ = ["Progress", "duration", "run_url"]

FIRST_POLL = 5.0
"""Seconds before the first `GetExecution` poll, and after every phase change."""

MAX_POLL = 30.0
"""Most seconds between polls while the phase stays the same."""

PROCESS_GAP = 5.0
"""Fewest seconds between any two polls of this process, however many calls wait at
once: polls count against the Controller's per-User and per-address rate limits
(`NEST_GRPC_RATE_LIMIT_PER_USER`, 300 a minute by default), which the calls
themselves need."""

_gap_lock = threading.Lock()
_last_poll = [float("-inf")]

POLL_BACKOFF = 1.5
"""Factor by which the poll interval grows while the phase stays the same."""

BUILD_POLL = 10.0
"""Most seconds between polls while the environment builds (#316): the worker job
follows the build at once and may be short, so its queue and run are not missed
between polls backed off to `MAX_POLL`."""

POLL_TIMEOUT = 10.0
"""Deadline of one `GetExecution` poll, in seconds."""

FRAME = 0.1
"""Seconds between spinner frames on a terminal."""

_RETRIED = frozenset({grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED})

_TERMINAL = threading.RLock()
"""Held for every write: concurrent calls share stderr."""

_owner: list[Progress | None] = [None]
"""The one call whose spinner line is on the terminal; other calls print their
phase lines above it."""

_waiting: list[Progress] = []
"""Terminal calls that are waiting, in start order; the next one on the same stream
takes the spinner line over when its owner ends."""

_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_ASCII_SPINNER = "|/-\\"
_CLEAR = "\r\x1b[2K"

BUILD_LINE = (
    "Building Python environment… (first run for this lockfile; this can take a few minutes)"
)

# Phases in the order an execution passes them; a poll never moves backwards.
# "packages" shares "preparing"'s rank: after a download the run prepares a build.
_RANK = {
    "submitting": 0,
    "preparing": 1,
    "packages": 1,
    "build": 2,
    "staging": 3,
    "queued": 4,
    "running": 5,
}

_DOING = {
    "submitting": "submitting to Nest",
    "preparing": "preparing",
    "packages": "downloading packages",
    "build": "building the Python environment",
    "staging": "submitting to Slurm",
    "queued": "queued on Slurm",
    "running": "running",
}


def duration(seconds: float) -> str:
    """
    A short human duration, such as `45s`, `1m 12s` or `2h 05m`.

    Args:
        seconds (`float`): Elapsed seconds; negative counts as 0.
    """
    whole = max(0, int(seconds))
    if whole < 60:
        return f"{whole}s"
    minutes, secs = divmod(whole, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


_REASON_LIMIT = 300


def _reason(error: BaseException | None) -> str | None:
    """
    The error kind and the first line of its message, for the closing line; `None`
    for an interrupt, a remote function's own exception (its traceback is raised
    right after) and an error without a message.
    """
    if error is None or isinstance(error, KeyboardInterrupt | RemoteExecutionError):
        return None
    if isinstance(error, ResultLoadError):
        return None
    if (
        isinstance(error, grpc.RpcError)
        and not isinstance(error, ControllerRefusalError)
        and callable(getattr(error, "code", None))
    ):
        # A raw grpc error would print its internal repr: show its status and details.
        call: Any = error
        code = call.code()
        details = (call.details() if callable(getattr(call, "details", None)) else "") or ""
        text = f"{code.name}: {details}".strip().rstrip(":") if code else details
        kind = ""
    else:
        text, kind = str(error).strip(), type(error).__name__
    first = text.splitlines()[0].strip().rstrip(".") if text else ""
    if len(first) > _REASON_LIMIT:
        first = first[: _REASON_LIMIT - 1] + "…"
    if not kind:
        return first or None
    return f"{kind}: {first}" if first else kind


def run_url(auth_url: str | None, project_id: str | None, execution_id: str) -> str | None:
    """
    The Console page of an execution on the Nest origin `auth_url`, or `None` when
    the origin or the Project is unknown (a Controller without session
    authentication has no Console).
    """
    if not auth_url or not project_id:
        return None
    return (
        f"{auth_url.rstrip('/')}{CONSOLE_PATH}/#/projects/{quote(project_id, safe='')}"
        f"/executions/{quote(execution_id, safe='')}"
    )


def _is_terminal(stream: TextIO, environ: Mapping[str, str]) -> bool:
    try:
        return stream.isatty() and environ.get("TERM", "") != "dumb"
    except AttributeError, ValueError, OSError:
        return False


def _encodes(stream: TextIO, text: str) -> bool:
    encoding = getattr(stream, "encoding", None)
    if encoding is None:
        # An in-memory text stream, such as io.StringIO, takes any text.
        return True
    try:
        text.encode(encoding)
    except LookupError, UnicodeEncodeError:
        return False
    return True


def _spinner(stream: TextIO) -> str:
    return _SPINNER if _encodes(stream, _SPINNER) else _ASCII_SPINNER


def _columns(stream: TextIO) -> int:
    """The width of the terminal behind `stream` (stderr), even when stdout is redirected."""
    try:
        return os.get_terminal_size(stream.fileno()).columns
    except AttributeError, ValueError, OSError:
        return shutil.get_terminal_size((80, 24)).columns


def _recorded_line(build: Any) -> str | None:
    """
    The environment line of a finished `EnvironmentBuild` record, or `None` when it
    does not say how the environment became ready. A build never seen running has
    no start time, so it gets no duration.
    """
    if build is None or build.state != "succeeded":
        return None
    if build.source == "cache_hit":
        return "Environment ready (cached)"
    if build.source != "build":
        return None
    try:
        started = datetime.fromisoformat(build.started_at)
        took = datetime.fromisoformat(build.finished_at) - started
        return f"Environment built in {duration(took.total_seconds())}"
    except TypeError, ValueError:
        return "Environment built"


class Progress:
    """
    Reports the phases of one blocking remote call on `stream` (stderr).

    Thread-safe: a poller thread feeds it `GetExecution` answers and, on a
    terminal, a spinner thread redraws the current line, cut to the terminal's
    width. Calls that wait at once share the terminal: the first one draws the
    spinner line, and the others print their phase lines above it; when it ends,
    the next waiting call takes the line over. A stream that
    cannot encode `…` gets `...` and an ASCII spinner. Every method is a no-op
    when the mode is `off`, and writing never raises: a closed or broken stream
    silences progress.

    Args:
        mode (`str`): One of [`config.PROGRESS_MODES`].
        stream (`TextIO`, *optional*): Where to write. Defaults to `sys.stderr`.
        clock (`Callable[[], float]`, *optional*): Monotonic seconds.
        environ (`Mapping[str, str]`, *optional*): Environment, for `TERM`.
            Defaults to `os.environ`.
    """

    def __init__(
        self,
        mode: str,
        stream: TextIO | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        environ: Mapping[str, str] | None = None,
    ):
        self.stream = stream if stream is not None else sys.stderr
        self.enabled = mode != "off"
        self.tty = (
            self.enabled
            and mode == "auto"
            and _is_terminal(self.stream, os.environ if environ is None else environ)
        )
        self._clock = clock
        self._lock = _TERMINAL
        self._unicode = _encodes(self.stream, "…")
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._frames = _spinner(self.stream) if self.tty else ""
        self._frame = 0
        self._drawn = False
        self._started: float | None = None
        self._reset()

    def _reset(self) -> None:
        self._phase = "submitting"
        self._phase_started = self._clock()
        self._text = "Submitting to Nest"
        self._built_since: float | None = None
        # The environment line is printed once per call.
        self._environment_reported = False
        self._execution_id: str | None = None
        self._url: str | None = None
        self._poller: Callable[[], Any] | None = None
        # Monotonic time before which no poll is sent: a `rate_limited` backoff.
        self._not_before = 0.0
        # Polls (the poller thread's or a catch-up) between dispatch and answer.
        self._inflight = 0
        # Polling stopped before the call ran: the phase is only the last one seen.
        self._lost = False

    # Lifecycle, called by the client.

    def start(self, environment: bool = True) -> None:
        """
        The `Execute` call was sent; starts the clock (and the spinner).

        Args:
            environment (`bool`): Whether the call sends an environment. A call
                without one never reports how an environment became ready.
        """
        if not self.enabled:
            return
        self._halt()
        with self._lock:
            self._stop = threading.Event()
            self._started = self._clock()
            self._reset()
            # Marking it reported keeps every environment line from being printed.
            self._environment_reported = not environment
        if self.tty:
            with self._lock:
                if self not in _waiting:
                    _waiting.append(self)
                spins = _owner[0] is None
                if spins:
                    _owner[0] = self
            if spins:
                self._spawn(self._spin, "nest-progress-spinner")

    def accepted(
        self,
        execution_id: str,
        url: str | None = None,
        poll: Callable[[], Any] | None = None,
    ) -> None:
        """
        The Controller admitted the call as `execution_id`.

        Args:
            execution_id (`str`): The execution ID.
            url (`str`, *optional*): Its Console page, shown if it fails.
            poll (`Callable`, *optional*): Returns its current `ExecutionStatus`
                (a `GetExecution` call); polled until the call ends.
        """
        if not self.enabled or self._started is None:
            return
        with self._lock:
            if self._stop.is_set() or self._execution_id is not None:
                return
            self._execution_id, self._url, self._poller = execution_id, url, poll
            self._enter("preparing", "Preparing")
            self._emit(f"Submitted to Nest (execution {execution_id})")
        if poll is not None:
            self._spawn(lambda: self._poll(poll), "nest-progress-poller")

    def observe(self, status: Any) -> bool:
        """
        Reports the phase an `ExecutionStatus` shows, once per change, and once how
        the environment became ready.

        Returns:
            `bool`: Whether the phase changed.
        """
        if not self.enabled:
            return False
        state, stage = status.state, getattr(status, "stage", "")
        # A Controller older than #288 has no record: the field stays unset.
        recorded = (
            _recorded_line(status.environment_build)
            if status.HasField("environment_build")
            else None
        )
        job = status.slurm_job_id
        if state == "PREPARING":
            phase = {
                "downloading_packages": "packages",
                "environment_build": "build",
                "staging": "staging",
            }.get(stage, "preparing")
        elif state == "QUEUED":
            phase = "queued"
        elif state == "RUNNING":
            phase = "running"
        else:
            # A final or unknown state: the Execute call itself reports how it ended.
            return False
        text = ""
        if phase == "packages":
            # A Controller that sends the stage without the progress message.
            text = (
                download_text(status.package_download)
                if status.HasField("package_download")
                else "Downloading packages"
            )
        with self._lock:
            if self._stop.is_set() or _RANK[phase] < _RANK[self._phase]:
                return False
            changed = phase != self._phase
            if changed and self._phase == "build":
                self._built_since = self._phase_started
            # A cache hit is recorded while the stage is still "preparing"; a
            # finished build is reported once the call has moved past it. Either is
            # a change: the worker job follows at once (#316).
            reported = False
            if recorded is not None and _RANK[phase] != _RANK["build"]:
                reported = self._report_environment(recorded)
            if not changed:
                if phase == "packages":
                    # Newer numbers update the spinner text only: a plain stream
                    # gets one line, and a change would make the poller poll faster.
                    self._text = text
                return reported
            if phase == "packages":
                self._emit(text)
                self._enter(phase, text)
            elif phase == "preparing":
                # The download ended and the run now waits for its build.
                self._enter(phase, "Preparing")
            elif phase == "build":
                self._emit(BUILD_LINE)
                self._enter(phase, "Building Python environment")
            elif phase == "staging":
                self._report_environment(self._observed_line())
                self._enter(phase, "Submitting to Slurm")
            else:
                if self._built_since is not None:
                    self._report_environment(self._observed_line())
                label = "Queued on Slurm" if phase == "queued" else "Running"
                text = f"{label} (job {job})" if job else label
                self._emit(text)
                self._enter(phase, text)
            return True

    def _dispatch(self, *, catch_up: bool, take: bool = True) -> float | None:
        """
        The one atomic check both paths (the poller thread and `catch_up`) make
        before a `GetExecution`: `None` when it may go out now, and with `take` the
        in-flight mark is taken in the same step (the caller releases it after
        handling the answer). Otherwise how long to hold off: `0` for good (the
        call ended or polling was lost, or, for a catch-up, the job was already
        seen), the rest of a `rate_limited` backoff, or a short wait while another
        poll is in flight. Never held across the request.
        """
        with self._lock:
            if self._started is None or self._stop.is_set() or self._lost:
                return 0.0
            if catch_up and _RANK[self._phase] >= _RANK["queued"]:
                return 0.0
            backoff = self._not_before - time.monotonic()
            if backoff > 0:
                return backoff
            if self._inflight:
                return FIRST_POLL
            if take:
                self._inflight += 1
            return None

    def _refused(self, exc: BaseException) -> float | None:
        """
        Records a `rate_limited` refusal of a poll (either path) before its in-flight
        mark is released: no poll goes out until the pause ends. `None` when `exc` is
        not one, or when the hint is beyond what is waited out, in which case polling
        is lost.
        """
        if not is_rate_limited(exc):
            return None
        wait = retry_after(exc)
        if wait > MAX_RETRY_AFTER:
            self._lose()
            return None
        pause = max(wait, BACKOFF_BASE)
        with self._lock:
            self._not_before = max(self._not_before, time.monotonic() + pause)
        return pause

    def catch_up(self) -> None:
        """
        The worker ran and returned (the function's exception, or a result that
        cannot be loaded here) before the polls saw its job: polls once more, in
        this process's poll slot, so how the environment became ready and the
        Slurm job are reported before how the call ended (#320). Nothing is polled
        once the job was seen, after polling was refused, or while the polls back
        off from a `rate_limited` refusal, and an error leaves
        progress as it was.
        """
        if not self.enabled or self._poller is None:
            return
        # Called while the call's own error propagates: nothing here may replace it.
        try:
            # A poll in flight may have been answered before the worker returned, so
            # it is waited out, not skipped (#470). Its end is waited for *before*
            # taking the process's poll slot, and the slot is taken afresh each
            # round: one reserved while waiting could be stale by the time the poll
            # ends, and the request would follow another execution's too closely.
            deadline = time.monotonic() + POLL_TIMEOUT
            while True:
                held = self._dispatch(catch_up=True, take=False)
                if held is None:
                    if not self._turn(self._stop):
                        return
                    held = self._dispatch(catch_up=True)  # the atomic check, taking the mark
                    if held is None:
                        break
                if held == 0.0 or self._not_before > time.monotonic():
                    return
                if time.monotonic() >= deadline or self._stop.wait(min(held, FRAME)):
                    return
            try:
                status = self._poller()
            except grpc.RpcError as exc:
                self._refused(exc)  # before the mark is released
                raise
            finally:
                with self._lock:
                    self._inflight -= 1
            # The poller may still answer meanwhile: phases never move backwards and
            # each line is printed once, so the two cannot repeat or reorder one.
            if status.terminal:
                self._ended(status)
            else:
                self.observe(status)
        except Exception:
            logger.debug("Progress catch-up failed", exc_info=True)

    def finished(self) -> None:
        """The call returned its result."""
        self._end(lambda elapsed: f"Finished in {elapsed}")

    def failed(self, error: BaseException | None = None) -> None:
        """
        The call ended with `error`: reports the phase it ended in and where to
        look. Only a phase the polls still followed is named as the one it ended in;
        after polling stopped early it is the last one seen, and before admission
        none is named. Nothing is printed when the call was never sent.
        """

        def line(elapsed: str) -> str:
            ended = "Interrupted" if isinstance(error, KeyboardInterrupt) else "Failed"
            doing = _DOING[self._phase]
            if isinstance(error, RemoteExecutionError):
                message = f"The remote function raised after {elapsed}."
            elif isinstance(error, ResultLoadError):
                # Not a remote phase: only loading the returned value here failed.
                message = (
                    f"The remote call succeeded after {elapsed}, "
                    "but its result could not be loaded here."
                )
            elif self._execution_id is None:
                # No admission seen (or a Controller that never says): no phase is known.
                message = f"{ended} after {elapsed}"
                # Not "before an ID was assigned": a missing header or a malformed reply
                # does not prove the Controller assigned none.
                if not is_unconfirmed(error) and not isinstance(error, KeyboardInterrupt):
                    message += "; no execution ID was received"
                message += "."
            elif self._lost:
                message = f"{ended} after {elapsed} (last seen: {doing})."
            else:
                message = f"{ended} while {doing} after {elapsed}."
            reason = _reason(error)
            if reason is not None:
                message = f"{message} Error: {reason}."
            if self._url is not None:
                # The CLI hint below names the ID itself; a Console link does not.
                return f"{message} Execution {self._execution_id}. See {self._url}"
            if self._execution_id is not None:
                return f"{message} See `nest execution status {self._execution_id}`."
            if is_unconfirmed(error):
                return (
                    f"{message} No execution ID was received, so the Controller may or may not "
                    f"have received the call. {check_executions_hint()}"
                )
            return message

        self._end(line)

    def close(self) -> None:
        """Stops polling and the spinner, and clears the spinner line."""
        if not self.enabled:
            return
        self._halt()
        with self._lock:
            self._release()
            self._flush()

    # Internals.

    def _end(self, line: Callable[[str], str]) -> None:
        if not self.enabled:
            return
        with self._lock:
            if self._started is None or self._stop.is_set():
                return
            self._stop.set()
            self._emit(line(duration(self._clock() - self._started)), redraw=False)
            self._started = None
            self._release()
        self._halt()

    def _enter(self, phase: str, text: str) -> None:
        self._phase, self._text, self._phase_started = phase, text, self._clock()

    def _report_environment(self, text: str) -> bool:
        if self._environment_reported:
            return False
        self._environment_reported = True
        self._emit(text)
        return True

    def _observed_line(self) -> str:
        """The environment line without a build record: only what the polls saw."""
        if self._built_since is None:
            return "Environment ready"
        # Measured from the first poll that saw the build, so it is approximate.
        return f"Environment built (about {duration(self._clock() - self._built_since)})"

    def _spawn(self, target: Callable[[], None], name: str) -> None:
        thread = threading.Thread(target=target, name=name, daemon=True)
        self._threads.append(thread)
        thread.start()

    def _halt(self) -> None:
        self._stop.set()
        current = threading.current_thread()
        for thread in self._threads:
            if thread is not current:
                # A poll in flight ends at its own deadline; it is a daemon thread.
                thread.join(timeout=FRAME * 2)
        self._threads = [thread for thread in self._threads if thread.is_alive()]

    def _turn(self, stop: threading.Event) -> bool:
        """Waits for this process's next poll slot; `False` when stopped meanwhile."""
        while True:
            with _gap_lock:
                wait = _last_poll[0] + PROCESS_GAP - time.monotonic()
                if wait <= 0:
                    _last_poll[0] = time.monotonic()
                    return not stop.is_set()
            if stop.wait(wait):
                return False

    def _poll(self, poll: Callable[[], Any]) -> None:
        stop = self._stop
        interval = FIRST_POLL
        pacer = Pacer()
        pause = pacer.jittered(interval)
        while not stop.wait(pause) and self._turn(stop):
            held = self._dispatch(catch_up=False)
            if held is not None:
                if held == 0.0:
                    return
                pause = held
                continue
            try:
                try:
                    status = poll()
                except grpc.RpcError as exc:
                    code = exc.code() if isinstance(exc, grpc.Call) else None
                    if is_rate_limited(exc):
                        refused = pacer.after_refusal(exc)
                        if refused is None:
                            logger.debug("Progress polling stopped: still rate limited")
                            self._lose()
                            return
                        pause = refused
                        with self._lock:
                            self._not_before = max(self._not_before, time.monotonic() + refused)
                        continue
                    if code not in _RETRIED:
                        logger.debug(
                            "Progress polling stopped status=%s", getattr(code, "name", code)
                        )
                        self._lose()
                        return
                    interval = min(interval * POLL_BACKOFF, MAX_POLL)
                    pause = pacer.jittered(interval)
                    continue
                except Exception:
                    # Progress is advisory: a closed channel or anything else ends it.
                    logger.debug("Progress polling stopped", exc_info=True)
                    self._lose()
                    return
                with self._lock:
                    self._not_before = 0.0
                if status.terminal:
                    self._ended(status)
                    return
                changed = self.observe(status)
                if status.state == "RUNNING":
                    # Nothing is reported after this until the call itself ends.
                    return
                longest = BUILD_POLL if self._phase == "build" else MAX_POLL
                interval = FIRST_POLL if changed else min(interval * POLL_BACKOFF, longest)
                pause = pacer.after_poll(interval)
            finally:
                with self._lock:
                    self._inflight -= 1

    def _ended(self, status: Any) -> None:
        """
        A poll found the call already final, its worker job never seen queued or
        running (a short job, between two polls): says which Slurm job ran it,
        after how the environment became ready, before the call reports how it
        ended (#316). A job ID that is the environment build's own, as a Controller
        older than #298 records for a failed build, is no worker job.
        """
        job = status.slurm_job_id
        if not self.enabled or not job or status.state not in ("SUCCEEDED", "FAILED"):
            return
        build = status.environment_build if status.HasField("environment_build") else None
        if build is not None and build.slurm_job_id == job:
            return
        with self._lock:
            if self._stop.is_set() or _RANK[self._phase] >= _RANK["queued"]:
                return
            if build is None and self._phase == "build" and status.state == "FAILED":
                # Without a build record, a call that failed while last seen building
                # most likely failed in the build, whose job such a Controller
                # records as the attempt's: nothing is claimed about a worker.
                return
            if build is not None:
                recorded = _recorded_line(build)
                if recorded is not None:
                    self._report_environment(recorded)
            elif self._built_since is not None or self._phase == "build":
                if self._phase == "build":
                    self._built_since = self._phase_started
                self._report_environment(self._observed_line())
            text = f"Ran on Slurm (job {job})"
            self._emit(text)
            self._enter("running", text)

    def _lose(self) -> None:
        """Polling stopped before the call ran: say so instead of a stale phase."""
        with self._lock:
            if self._stop.is_set():
                return
            self._lost = True
            self._text = f"Waiting (last seen: {_DOING[self._phase]})"

    def _spin(self) -> None:
        stop = self._stop
        while not stop.wait(FRAME):
            with self._lock:
                if stop.is_set():
                    return
                self._draw()

    def _draw(self) -> None:
        if self._started is None or _owner[0] is not self:
            return
        frame = self._frames[self._frame % len(self._frames)]
        self._frame += 1
        elapsed = duration(self._clock() - self._started)
        # One line only: a wrapped line could not be cleared with a carriage return.
        room = max(0, _columns(self.stream) - len(elapsed) - 5)
        text = self._text if len(self._text) <= room else self._text[: max(0, room - 3)] + "..."
        self._write(f"{_CLEAR}{frame} {text}  {elapsed}")
        self._drawn = True
        self._flush()

    def _clear(self) -> None:
        if self._drawn:
            self._write(_CLEAR)
            self._drawn = False

    def _release(self) -> None:
        """Clears this call's spinner line and hands the terminal to the next waiting call."""
        self._clear()
        if self in _waiting:
            _waiting.remove(self)
        if _owner[0] is not self:
            return
        _owner[0] = None
        for other in _waiting:
            if (
                other.stream is self.stream
                and other._started is not None
                and not other._stop.is_set()
            ):
                _owner[0] = other
                other._spawn(other._spin, "nest-progress-spinner")
                return

    def _emit(self, text: str, *, redraw: bool = True) -> None:
        owner = _owner[0]
        # Another call's spinner on the same terminal: print above it, then redraw it.
        other = owner if owner is not None and owner is not self else None
        if other is not None and other.stream is self.stream:
            other._clear()
        else:
            other = None
        self._clear()
        self._write(f"nest: {text}\n")
        if other is not None:
            other._draw()
        elif owner is self and redraw:
            self._draw()
        else:
            self._flush()

    def _write(self, text: str) -> None:
        if not self.enabled:
            return
        if not self._unicode:
            text = text.replace("…", "...")
            encoding = getattr(self.stream, "encoding", None) or "ascii"
            text = text.encode(encoding, "replace").decode(encoding)
        try:
            self.stream.write(text)
        except OSError, ValueError:
            self.enabled = False

    def _flush(self) -> None:
        if not self.enabled:
            return
        try:
            self.stream.flush()
        except OSError, ValueError:
            self.enabled = False
