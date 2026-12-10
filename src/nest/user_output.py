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

This module needs only the standard library: `user_runner.py` loads it from the
bootstrap directory inside the user's own interpreter.
"""

from __future__ import annotations

import os
import sys
import traceback
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

USER_OUTPUT_FILE = "user.out"
"""File name of the user function's output, beside the process's `output.pkl`."""


@contextmanager
def captured(directory: Path) -> Generator[None]:
    """
    Sends file descriptors 1 and 2 to `directory/user.out`, created afresh, while
    the block runs, then restores them. `sys.stdout` is line buffered meanwhile so
    its lines interleave with stderr's in the order written. An exception raised
    by the block is written there with its traceback, then propagates.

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
        except Exception:
            # As an uncaught exception would end a plain program: on its stderr.
            traceback.print_exc()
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
