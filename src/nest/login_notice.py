"""
Says once a day when a stored Nest login is about to end.

The `nest` command line prints one line on standard error when the stored Nest
login used by a command ends within [`login_notice.WARNING_WINDOW`], at most once
every [`login_notice.WARNING_INTERVAL`] per sign-in origin. The SDK, used as a
library, never does. The notice needs no network request; it remembers only when
each origin was last warned, in a small file beside the credentials file, with no
token, User ID or session ID.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import IO

from .config import CLIAuthConfig
from .login import CredentialStore

try:
    import fcntl
except ImportError:  # pragma: no cover - not on Windows
    fcntl = None

WARNING_WINDOW = timedelta(days=3)
"""A login ending within this much time is about to end."""

WARNING_INTERVAL = timedelta(days=1)
"""At most one notice per sign-in origin in this much time."""

NOTICES_KIND = "nest-cli-notices"
"""Marks a notices file as holding Nest CLI notice times, never credentials."""

NOTICES_VERSION = 1
"""Version of the notices file's content."""

CLOCK_TOLERANCE = timedelta(minutes=1)
"""A last notice this little in the future is another command's from just now, whose
clock reading was later; one further ahead means the clock moved back."""

_MAX_NOTICES_BYTES = 64 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def remaining_text(left: timedelta) -> str:
    """
    How long a login has left, rounded down: "in 3 days", "in 23 hours",
    "in 1 hour" or "in less than an hour".
    """
    if left >= timedelta(days=1):
        days = left // timedelta(days=1)
        return f"in {days} day" if days == 1 else f"in {days} days"
    if left >= timedelta(hours=1):
        hours = left // timedelta(hours=1)
        return f"in {hours} hour" if hours == 1 else f"in {hours} hours"
    return "in less than an hour"


def _parse_time(value: object) -> datetime | None:
    """An aware time from `value`, or `None` when it is malformed or has no offset."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


class NoticeStore:
    """
    Remembers when each Nest sign-in origin was last warned that its login is
    ending, in a JSON file readable only by its owner.

    A missing, damaged, oversized, symlinked or wrongly typed file counts as never
    warned and is replaced. The directory is never created.

    Args:
        path (`str`): Absolute path of the notices file, normally
            `<credentials_file>.notices.json`.
    """

    def __init__(self, path: str):
        self.path = path

    def _read(self) -> dict[str, str]:
        """The stored warning times by origin; empty when the file is missing or unusable."""
        try:
            # Non-blocking, so a FIFO in its place cannot hang the command.
            fd = os.open(self.path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        except OSError:
            return {}
        try:
            with os.fdopen(fd, "rb") as handle:
                raw = handle.read(_MAX_NOTICES_BYTES + 1)
            if len(raw) > _MAX_NOTICES_BYTES:
                return {}
            data = json.loads(raw.decode("utf-8"))
        except OSError, ValueError, RecursionError:
            return {}
        if (
            not isinstance(data, dict)
            or data.get("kind") != NOTICES_KIND
            or data.get("version") != NOTICES_VERSION
        ):
            return {}
        warned = data.get("warned_at")
        if not isinstance(warned, dict):
            return {}
        entries: dict[str, str] = {}
        for origin, value in warned.items():
            if isinstance(origin, str) and isinstance(value, str):
                entries[origin] = value
        return entries

    def _write(self, entries: dict[str, str]) -> None:
        directory = os.path.dirname(self.path)
        # mkstemp creates the file with mode 0600.
        fd, temporary = tempfile.mkstemp(prefix=".notices-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "kind": NOTICES_KIND,
                        "version": NOTICES_VERSION,
                        "warned_at": entries,
                    },
                    handle,
                    indent=2,
                    sort_keys=True,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)
            raise

    def claim(self, auth_url: str, now: datetime) -> bool:
        """
        Returns whether this caller should warn about `auth_url`, recording `now`
        for it when so. `False` when another process holds the lock, when the
        origin was warned less than [`login_notice.WARNING_INTERVAL`] ago, or when
        the file cannot be written. Never raises `OSError`.
        """
        try:
            return self._claim(auth_url, now)
        except OSError:
            return False

    def release(self, auth_url: str, now: datetime) -> None:
        """Takes back the claim made at `now`, whose warning could not be shown. Best
        effort: never raises `OSError`."""
        with contextlib.suppress(OSError), self._locked():
            entries = self._read()
            if entries.get(auth_url) == now.isoformat():
                del entries[auth_url]
                self._write(entries)

    @contextlib.contextmanager
    def _locked(self) -> Generator[None]:
        """Holds the notices lock; `BlockingIOError` when another command has it."""
        lock_fd = os.open(self.path + ".lock", os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(lock_fd)

    def _claim(self, auth_url: str, now: datetime) -> bool:
        if not os.path.dirname(self.path):
            return False
        with self._locked():
            entries: dict[str, str] = {}
            for origin, value in self._read().items():
                moment = _parse_time(value)
                if (
                    moment is None
                    or moment - now > CLOCK_TOLERANCE
                    or now - moment > WARNING_INTERVAL
                ):
                    continue
                if origin == auth_url:
                    if now - moment < WARNING_INTERVAL:
                        return False
                    continue
                entries[origin] = value
            entries[auth_url] = now.isoformat()
            self._write(entries)
            return True


def _store(config: CLIAuthConfig) -> NoticeStore:
    return NoticeStore(config.credentials_file + ".notices.json")


def _write_line(stream: IO[str], line: str) -> None:
    """
    Writes `line` straight to the stream's file descriptor. Text left in a buffer
    after a failed write would fail again when Python exits, and change the exit
    status. A stream without a descriptor is written to as usual.
    """
    try:
        fd = stream.fileno()
    except io.UnsupportedOperation:
        stream.write(line + "\n")
        stream.flush()
        return
    os.write(fd, (line + os.linesep).encode("utf-8", "backslashreplace"))


def show_login_warning(config: CLIAuthConfig, stream: IO[str] | None) -> None:
    """
    Writes [`login_notice.login_warning`] to `stream` when one is due. Without a
    usable stream (`sys.stderr` is `None` when it is closed) nothing is written
    anywhere, and the warning stays due.
    """
    if stream is None:
        return
    now = datetime.now(UTC)
    warning = login_warning(config, now)
    if warning is None:
        return
    try:
        _write_line(stream, warning)
    except OSError, ValueError:
        _store(config).release(config.url, now)


def login_warning(config: CLIAuthConfig, now: datetime | None = None) -> str | None:
    """
    The one-line notice that the stored login of `config.url` ends soon, or `None`
    when there is no usable login, it does not end within
    [`login_notice.WARNING_WINDOW`], or one was already shown less than
    [`login_notice.WARNING_INTERVAL`] ago.

    Never contacts Nest and never changes the exit status of anything.
    """
    now = now or datetime.now(UTC)
    session = CredentialStore(config.credentials_file).load(config.url)
    if session is None or not session.refreshable(now):
        return None
    left = session.session_expires_at - now
    if left > WARNING_WINDOW:
        return None
    if not _store(config).claim(config.url, now):
        return None
    command = f"nest login --url {config.url}" if config.url_source == "--url" else "nest login"
    return f"Your Nest login ends {remaining_text(left)}. Run {command} to sign in again."
