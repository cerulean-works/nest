"""
The user function's own output, kept apart from the worker job's log (#287).

The worker job's Slurm output file (`worker-<job>.out`) holds the platform's own
lines: container and staging steps, bundle checks, GPU and protocol messages. The
user function's stdout and stderr go instead to [`user_output.USER_OUTPUT_FILE`] in
the directory of the process's result: the attempt directory of a single process,
`ranks/<rank>/` for a rank of a distributed call. Both streams share one file
descriptor, so their lines keep the order they were written in.

Only the call itself is captured: from just before the function runs until it
returns or raises. Unpickling, result publication and Nest's own log lines stay
in the worker log. File descriptors 1 and 2 are redirected, so output of C
extensions and child processes the function starts is captured too.

An exception the function raises is shown to its user (in this file and in the
remote error record the SDK raises) by [`user_output.format_exception`]: without
the worker's own frames and with no path of the HPC host (#327). The worker log
names only its type, never its message or traceback (#430).

This module needs only the standard library: `user_runner.py` loads it from the
bootstrap directory inside the user's own interpreter.
"""

from __future__ import annotations

import os
import re
import sys
import traceback
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from pathlib import Path

USER_OUTPUT_FILE = "user.out"
"""File name of the user function's output, beside the process's `output.pkl`."""


@contextmanager
def captured(
    directory: Path, *, source_dir: Path | None = None, internal: Iterable[str] = ()
) -> Generator[None]:
    """
    Sends file descriptors 1 and 2 to `directory/user.out`, created afresh, while
    the block runs, then restores them. `sys.stdout` is line buffered meanwhile so
    its lines interleave with stderr's in the order written. An exception raised
    by the block is written there with its traceback, as
    [`user_output.format_exception`] shows it (`source_dir` and `internal` are
    passed on), then propagates.

    A symbolic link at the path is never followed (`O_NOFOLLOW`).

    Raises:
        `OSError`: If the file cannot be created; nothing is redirected then.
    """
    for stream in (sys.stdout, sys.stderr):
        _flush(stream)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    target = os.open(directory / USER_OUTPUT_FILE, flags, 0o640)
    saved: list[int] = []
    line_buffering = getattr(sys.stdout, "line_buffering", None)
    try:
        saved = [os.dup(1), os.dup(2)]
        os.dup2(target, 1)
        os.dup2(target, 2)
        _line_buffering(True)
        try:
            yield
        except BaseException as exc:
            # As an uncaught exception would end a plain program: on its stderr.
            # `sys.exit("...")` too, so its message reaches the output, never the
            # worker log once the descriptors are restored (#430).
            text = format_exception(exc, source_dir=source_dir, internal=(__file__, *internal))
            print(text, end="", file=sys.stderr)
            raise
    finally:
        for stream in (sys.stdout, sys.stderr):
            _flush(stream)
        if line_buffering is not None:
            _line_buffering(line_buffering)
        for fd, original in zip((1, 2), saved, strict=False):
            os.dup2(original, fd)
        for fd in (*saved, target):
            os.close(fd)


def format_exception(
    exc: BaseException, *, source_dir: Path | None = None, internal: Iterable[str] = ()
) -> str:
    """
    The traceback of `exc` as its user sees it (#327).

    - The leading frames of the files or directories in `internal` (the worker's
      own, which called the function) are left out, in `exc` and every exception
      chained to it.
    - A file of the caller's source project shows its path relative to the project:
      one extracted in `source_dir`, or one named by the caller's own path (a
      function an older SDK pickled by value keeps the file name it had on the
      caller's machine) whose project-relative tail exists in `source_dir`; its
      lines are read there. A relative name (the SDK names a function's file so
      since #327, see `code_files`) is shown as it is, with lines only from that
      exact file in `source_dir`.
    - Another file below a `sys.path` directory (the standard library, an
      environment's packages) shows its path relative to that directory; any other
      file only its name. Names such as `<string>` are kept.

    Never raises: if the traceback cannot be formatted so, only the exception's
    last line is returned.
    """
    try:
        paths = _Paths(source_dir)
        skip = [os.path.realpath(f) for f in internal]
        top = traceback.TracebackException.from_exception(exc, lookup_lines=False)
        pending, seen = [top], set()
        while pending:
            te = pending.pop()
            if id(te) in seen:
                continue
            seen.add(id(te))
            stack = te.stack
            while stack and not stack[0].filename.startswith("<"):
                path = os.path.realpath(stack[0].filename)
                if not any(path == s or _below(path, s) for s in skip):
                    break
                del stack[0]
            for frame in stack:
                shown, readable = paths.display(frame.filename)
                # Reads the frame's lines where the file is, before renaming it: the
                # name shown could find another file of that name.
                frame.filename = readable or frame.filename
                _ = frame.line
                frame.filename = shown
            if isinstance(getattr(te, "filename", None), str):  # A SyntaxError's file.
                te.filename = paths.display(te.filename)[0]
            pending.extend(e for e in (te.__cause__, te.__context__) if e is not None)
            pending.extend(te.exceptions or ())
        return "".join(top.format())
    except Exception:  # noqa: BLE001 - The exception itself must still be reported.
        return "".join(traceback.format_exception_only(exc))


_SEPARATORS = re.compile(r"[\\/]+")
_HOST_PATH = re.compile(r"(?:[A-Za-z]:)?[\\/]")
"""An absolute path, POSIX or Windows: a caller's (older SDK) or this host's."""


class _Paths:
    """Shows a file's path without the HPC host's directories; see `format_exception`."""

    def __init__(self, source_dir: Path | None) -> None:
        source = os.path.realpath(source_dir) if source_dir is not None else None
        self.source = source if source is not None and os.path.isdir(source) else None
        roots = {os.path.realpath(p) for p in sys.path if p and os.path.isabs(p)}
        # The deepest directory first: a package's own directory before its parent.
        self.roots = sorted(roots, key=len, reverse=True)

    def display(self, filename: str) -> tuple[str, str | None]:
        """The path shown for `filename`, and where its lines can be read, if anywhere."""
        if not filename or filename.startswith("<"):
            return filename, None
        parts = [p for p in _SEPARATORS.split(filename) if p]
        if not parts:
            return filename, None
        if not _HOST_PATH.match(filename):
            # Already relative to the caller's project (#327): only that file is its.
            return "/".join(parts), self._exact(parts)
        if os.path.isabs(filename) and os.path.exists(filename):
            path = os.path.realpath(filename)
            for root in (self.source, *self.roots):
                if root is not None and _below(path, root):
                    return Path(os.path.relpath(path, root)).as_posix(), path
        else:
            path = None
        # The caller's own path, from an older SDK, not this host's: find its tail in
        # the project.
        found = self._in_source(parts)
        if found is not None:
            return found
        return parts[-1], path

    def _exact(self, parts: list[str]) -> str | None:
        if self.source is None or any(p in (".", "..") for p in parts):
            return None
        candidate = os.path.join(self.source, *parts)
        if os.path.isfile(candidate) and _below(os.path.realpath(candidate), self.source):
            return candidate
        return None

    def _in_source(self, parts: list[str]) -> tuple[str, str] | None:
        if self.source is None:
            return None
        for start in range(len(parts)):
            tail = parts[start:]
            if any(p in (".", "..") for p in tail):
                continue
            candidate = os.path.join(self.source, *tail)
            if os.path.isfile(candidate) and _below(os.path.realpath(candidate), self.source):
                return "/".join(tail), candidate
        return None


def _below(path: str, root: str) -> bool:
    return path != root and path.startswith(root.rstrip(os.sep) + os.sep)


def _flush(stream) -> None:
    try:
        if stream is not None:
            stream.flush()
    except OSError, ValueError:
        pass


def _line_buffering(enabled: bool) -> None:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is None:
        return
    try:
        reconfigure(line_buffering=enabled)
    except OSError, ValueError:
        pass
