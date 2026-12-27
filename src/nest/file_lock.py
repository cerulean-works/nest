"""
An exclusive lock between processes on this machine, held on a file of its own.

POSIX systems use `flock`, Windows `msvcrt.locking`. Either ends when its holder
does, however that happens, so a killed command never blocks the next one. On
Windows other handles cannot read a locked byte: lock a separate `.lock` file,
never the file it protects.
"""

from __future__ import annotations

import contextlib
import errno
import importlib
import os
import time
from collections.abc import Callable, Generator
from typing import Any, cast

try:
    import fcntl
except ImportError:  # pragma: no cover - not on Windows
    fcntl = None

msvcrt: Any = None
with contextlib.suppress(ImportError):  # Windows only
    msvcrt = cast(Any, importlib.import_module("msvcrt"))

WINDOWS_WAIT_LIMIT = 120.0
"""Seconds [`file_lock.hold`] waits on Windows, where no wait is without a limit."""

WINDOWS_POLL_INTERVAL = 0.1
WINDOWS = os.name == "nt"

_BUSY = (errno.EACCES, errno.EAGAIN, errno.EDEADLK)


class LockTimeoutError(Exception):
    """Another process kept the lock for the whole wait."""


class LockUnavailableError(Exception):
    """This system offers no file lock."""


@contextlib.contextmanager
def hold(path: str, *, wait: bool, follow_symlinks: bool = True) -> Generator[None]:
    """
    Holds the exclusive lock of the file `path`, created with mode `0600`.

    Args:
        path (`str`): The lock file. Its directory must exist.
        wait (`bool`): Wait for another holder: without a limit on POSIX, for
            [`file_lock.WINDOWS_WAIT_LIMIT`] on Windows. Otherwise try once.
        follow_symlinks (`bool`): Whether `path` may be a symbolic link.

    Raises:
        `BlockingIOError`: If another process has the lock and `wait` is `False`.
        [`file_lock.LockTimeoutError`]: If it kept the lock for the whole wait.
        [`file_lock.LockUnavailableError`]: If the system has no file lock.
        `OSError`: If the file cannot be opened or locked.
    """
    if fcntl is None and msvcrt is None:
        raise LockUnavailableError("This system offers no file lock")
    nofollow = 0 if follow_symlinks else getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | nofollow, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
            return
        _lock_windows(fd, wait)
        try:
            yield
        finally:
            # Closing would end it too, but only at some later time.
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def retry_open_file[T](action: Callable[[], T], limit: float) -> T:
    """
    Runs `action`, which opens, replaces or deletes a file. Windows refuses that with
    `PermissionError` while another program has the file open or is replacing it, so
    there it is tried again for `limit` seconds. Elsewhere it runs once.
    """
    deadline = time.monotonic() + limit
    while True:
        try:
            return action()
        except PermissionError:
            if not WINDOWS or time.monotonic() >= deadline:
                raise
        time.sleep(WINDOWS_POLL_INTERVAL)


def _lock_windows(fd: int, wait: bool) -> None:
    """Locks the file's first byte, which need not exist. The file position stays 0."""
    deadline = time.monotonic() + WINDOWS_WAIT_LIMIT
    while True:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in _BUSY:
                raise
            if not wait:
                raise BlockingIOError(exc.errno, "Another process has the lock") from None
        if time.monotonic() >= deadline:
            raise LockTimeoutError("Another process kept the lock")
        time.sleep(WINDOWS_POLL_INTERVAL)
