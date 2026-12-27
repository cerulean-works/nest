"""
Nest sign-in for the command line and the SDK.

A CLI session is approved in a browser: [`login.login`] starts a sign-in at the
Nest auth URL (`--url`, else `NEST_AUTH_URL`, else the Cerulean-hosted
[`config.HOSTED_AUTH_URL`]), shows a short code and an approval link, and waits
while the User approves it in a browser where they are signed in to Nest with
Google. The session is kept in a credentials file readable only by its owner
(`NEST_CLI_CREDENTIALS_FILE`), separately for each sign-in origin, and is
refreshed as it nears expiry.

`nest login` is optional: [`login.ensure_session`] returns a valid session and,
when there is none, runs the same browser approval inline, so a command such as
`nest platforms list` can sign the User in the first time it needs to.

A Nest session identifies a User to Nest only. It is not an NCHC SSH password,
one-time code or key, and Nest never sends it to an HPC login node; HPC
credentials are configured separately.
"""

from __future__ import annotations

import contextlib
import functools
import http.client
import json
import math
import os
import re
import signal
import socket
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable, Generator, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from types import FrameType
from typing import IO, Any
from uuid import UUID

from . import file_lock
from ._logging import get_logger, register_secret
from .config import DEFAULT_CLI_SCOPE, CLIAuthConfig, load_cli_auth_config

logger = get_logger("nest.login")

CREDENTIALS_KIND = "nest-cli-session"
"""Marks a credentials file as holding a Nest session, never HPC credentials."""

RENEWED_KIND = "nest-cli-renewed-session"
"""Marks a file that holds one renewed session, beside the credentials file."""

CREDENTIALS_VERSION = 1
"""Version of one stored session's record."""

CREDENTIALS_FILE_VERSION = 2
"""Version of a credentials file holding a list of records, one per sign-in origin."""

START_PATH = "/auth/cli/start"
TOKEN_PATH = "/auth/cli/token"
SESSION_PATH = "/auth/cli/session"
REFRESH_PATH = "/auth/cli/refresh"
LOGOUT_PATH = "/auth/cli/logout"

ACCESS_MARGIN = timedelta(seconds=30)
"""An access token this close to expiry is refreshed before use."""

REPLACE_LIMIT = 10.0
"""Seconds to retry replacing the credentials file on Windows while another program
has it open. A refreshed secret exists only in memory until then."""

READ_LIMIT = 2.0
"""Seconds to retry opening the credentials file on Windows while it is replaced."""

_MAX_RESPONSE_BYTES = 64 * 1024


class AuthError(Exception):
    """A Nest sign-in failed. The message never contains a token or code."""


class NotSignedInError(AuthError):
    """There is no usable Nest session and an interactive sign-in was not allowed."""


class SessionRefusedError(AuthError):
    """Nest no longer accepts the stored session, for example because it was revoked."""


class LoginDeniedError(AuthError):
    """The CLI sign-in was denied in the browser."""


class LoginExpiredError(AuthError):
    """The CLI sign-in was not approved in time."""


class NestUnavailableError(AuthError):
    """Nest's sign-in service could not be reached, or gave no usable answer.

    Attributes:
        status (`int | None`): The HTTP status, when there was an answer.
        in_doubt (`bool`): Whether Nest may have done what was asked: the request was
            sent, but no complete answer came, or a redirect did.
    """

    def __init__(self, message: str, *, status: int | None = None, in_doubt: bool = False):
        super().__init__(message)
        self.status = status
        self.in_doubt = in_doubt


class CredentialsFileError(AuthError):
    """The credentials file is unsafe or unreadable."""


class CredentialsBusyError(AuthError):
    """The credentials file cannot be locked or changed now, because another program
    is using it or the system offers no file lock."""


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("missing time")
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("naive time")
    return moment


@dataclass(frozen=True)
class NestSession:
    """
    A CLI session. Its secrets are left out of `repr()`; never log them.

    Attributes:
        auth_url (`str`): The Nest origin that issued it.
        user_id (`UUID`): The signed-in Nest User.
        session_id (`UUID`): The current refresh session.
        scope (`str`): Space-separated scopes, such as `jobs:run projects:read`.
        access_token (`str`): Short-lived bearer token.
        refresh_token (`str`): Rotating refresh secret.
        access_expires_at, refresh_expires_at, session_expires_at (`datetime`):
            When the access token, the refresh secret and the whole sign-in end.
    """

    auth_url: str
    user_id: UUID
    session_id: UUID
    scope: str
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    access_expires_at: datetime
    refresh_expires_at: datetime
    session_expires_at: datetime

    @property
    def scopes(self) -> frozenset[str]:
        """The session's scopes as a set."""
        return frozenset(self.scope.split())

    def access_usable(self, now: datetime | None = None) -> bool:
        """Whether the access token is good for at least [`login.ACCESS_MARGIN`]."""
        now = now or datetime.now(UTC)
        return self.access_expires_at - ACCESS_MARGIN > now

    def refreshable(self, now: datetime | None = None) -> bool:
        """Whether the refresh secret has not expired."""
        now = now or datetime.now(UTC)
        return self.refresh_expires_at > now and self.session_expires_at > now

    @classmethod
    def from_response(cls, auth_url: str, payload: Mapping[str, Any]) -> NestSession:
        """Builds a session from a token or refresh response."""
        try:
            session = cls(
                auth_url=auth_url,
                user_id=UUID(str(payload["user_id"])),
                session_id=UUID(str(payload["session_id"])),
                scope=str(payload.get("scope") or ""),
                access_token=_secret(payload["access_token"]),
                refresh_token=_secret(payload["refresh_token"]),
                access_expires_at=_parse_time(payload["access_expires_at"]),
                refresh_expires_at=_parse_time(payload["refresh_expires_at"]),
                session_expires_at=_parse_time(payload["session_expires_at"]),
            )
        except KeyError, TypeError, ValueError:
            raise AuthError("Nest answered the sign-in with an unexpected response") from None
        register_secret(session.access_token)
        register_secret(session.refresh_token)
        return session

    def to_json(self) -> dict[str, object]:
        """The credentials file's contents."""
        return {
            "kind": CREDENTIALS_KIND,
            "version": CREDENTIALS_VERSION,
            "auth_url": self.auth_url,
            "user_id": str(self.user_id),
            "session_id": str(self.session_id),
            "scope": self.scope,
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "access_expires_at": self.access_expires_at.isoformat(),
            "refresh_expires_at": self.refresh_expires_at.isoformat(),
            "session_expires_at": self.session_expires_at.isoformat(),
        }


def _secret(value: object) -> str:
    if not isinstance(value, str) or not 16 <= len(value) <= 512:
        raise ValueError("bad secret")
    return value


@dataclass(frozen=True)
class NewestSession:
    """
    What [`login.CredentialStore.newest`] found.

    Attributes:
        session (`NestSession | None`): The newest session that can be read.
        files (`list[str]`): The files of renewed sessions from the stored session on.
        problem (`AuthError | None`): Why the last of `files` cannot be read. The
            secret of `session` was used then, and must not be sent to refresh it.
    """

    session: NestSession | None
    files: list[str]
    problem: AuthError | None


class CredentialStore:
    """
    Keeps CLI sessions in a JSON file readable only by its owner, at most one per
    Nest sign-in origin, so signing in to one Nest never replaces, revokes or
    discloses the session of another.

    The file is written atomically with mode `0600` in a directory created with
    mode `0700`. A file that other users can read or write is refused. A file
    written by an earlier Nest, holding a single session, is still read.

    Windows cannot replace the file while another program has it open. A session
    renewed then goes into a file of its own, `<path>.next-<ID of the session it
    replaces>`, so the used secret is never sent again. The same is tried when writing
    the file fails for another reason, on every system. These files form a chain from
    the session in the credentials file to the newest one. They are written, read and
    deleted only under the lock.

    Args:
        path (`str`): Absolute path of the credentials file.
    """

    def __init__(self, path: str):
        self.path = path
        self.replace_limit = REPLACE_LIMIT
        self.read_limit = READ_LIMIT
        self._temporary: list[str] = []

    @contextlib.contextmanager
    def without_waiting(self) -> Generator[None]:
        """Tries everything once, also while another program has a file open."""
        limits = self.replace_limit, self.read_limit
        self.replace_limit = self.read_limit = 0.0
        try:
            yield
        finally:
            self.replace_limit, self.read_limit = limits

    def _read(self, path: str) -> object:
        """
        The JSON value in the file `path`, or `None` when it holds none.

        Raises:
            `FileNotFoundError`: If there is no such file.
            [`login.CredentialsFileError`]: If the file is accessible to other users.
        """
        try:
            # Non-blocking, so a FIFO in its place cannot hang the command.
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = file_lock.retry_open_file(lambda: os.open(path, flags), self.read_limit)
        except FileNotFoundError:
            raise
        except OSError as exc:
            if file_lock.WINDOWS and isinstance(exc, PermissionError):
                # In use, not unsafe: login and logout must not delete it for this.
                raise CredentialsBusyError(
                    f"Cannot read the Nest credentials file {path}: another program has it "
                    "open. Try again, or end that program."
                ) from None
            raise CredentialsFileError(
                f"Cannot read the Nest credentials file {path}: {exc.strerror}"
            ) from None
        with os.fdopen(fd) as handle:
            info = os.fstat(handle.fileno())
            if os.name == "posix" and (info.st_mode & 0o077 or info.st_uid != os.getuid()):
                raise CredentialsFileError(
                    f"The Nest credentials file {path} is accessible to other users; "
                    "remove it with 'nest logout --local' and sign in again"
                )
            try:
                return json.loads(handle.read(_MAX_RESPONSE_BYTES))
            except ValueError, RecursionError:
                return None

    def _entries(self) -> dict[str, dict[str, Any]]:
        """
        The stored sessions' records by origin; empty when there is no file or it
        cannot be parsed.

        Raises:
            [`login.CredentialsFileError`]: If the file is accessible to other users.
        """
        try:
            data = self._read(self.path)
        except FileNotFoundError:
            return {}
        if data is None:
            logger.warning("Ignoring an unreadable Nest credentials file")
        if not isinstance(data, dict) or data.get("kind") != CREDENTIALS_KIND:
            return {}
        if data.get("version") == CREDENTIALS_VERSION:
            records = [data]
        elif data.get("version") == CREDENTIALS_FILE_VERSION and isinstance(
            data.get("sessions"), list
        ):
            records = data["sessions"]
        else:
            return {}
        entries: dict[str, dict[str, Any]] = {}
        for record in records:
            if (
                isinstance(record, dict)
                and record.get("kind") == CREDENTIALS_KIND
                and record.get("version") == CREDENTIALS_VERSION
                and isinstance(record.get("auth_url"), str)
            ):
                entries[record["auth_url"]] = record
        return entries

    def load(self, auth_url: str) -> NestSession | None:
        """
        Returns the stored session for `auth_url`, or `None` when there is none
        for that Nest or it cannot be parsed. Sessions of other Nests are never
        returned. Reads the credentials file only, which needs no lock.

        Raises:
            [`login.CredentialsFileError`]: If the file is accessible to other users.
        """
        record = self._entries().get(auth_url)
        if record is None:
            return None
        try:
            return NestSession.from_response(auth_url, record)
        except AuthError:
            logger.warning("Ignoring an unreadable Nest credentials file")
            return None

    def _next_path(self, replaces: UUID) -> str:
        return f"{self.path}.next-{replaces}"

    def _read_next(self, path: str, before: NestSession) -> NestSession:
        """The session in the file `path`, if it is the one that replaced `before`."""
        data = self._read(path)
        if (
            not isinstance(data, dict)
            or data.get("kind") != RENEWED_KIND
            or data.get("version") != 1
            or data.get("auth_url") != before.auth_url
            or data.get("replaces") != str(before.session_id)
            or not isinstance(data.get("session"), dict)
        ):
            raise ValueError("not the session that replaced this one")
        return NestSession.from_response(before.auth_url, data["session"])

    def newest(self, auth_url: str) -> NewestSession:
        """
        Follows the files of renewed sessions from the stored session of `auth_url` to
        the newest one. Needs the lock.

        Raises:
            [`login.CredentialsFileError`]: If the credentials file is accessible to
                other users. A file of a renewed session never raises.
        """
        session = self.load(auth_url)
        files: list[str] = []
        seen: set[UUID] = set()
        problem: AuthError | None = None
        while session is not None:
            seen.add(session.session_id)
            path = self._next_path(session.session_id)
            try:
                following = self._read_next(path, session)
                if following.session_id in seen:
                    raise ValueError("a loop")
            except FileNotFoundError:
                break
            except CredentialsBusyError as exc:
                problem = exc
            except AuthError, OSError, ValueError:
                problem = NotSignedInError(
                    f"The renewed Nest login in {path} cannot be read; run nest login"
                )
            files.append(path)
            if problem is not None:
                break
            session = following
        return NewestSession(session, files, problem)

    def peek(self, auth_url: str) -> NestSession | None:
        """
        The newest session of `auth_url`, for showing it: without waiting for the lock.
        While another command has it, the one in the credentials file.
        """
        session = self.load(auth_url)
        if session is None or not os.path.lexists(self._next_path(session.session_id)):
            return session
        with (
            contextlib.suppress(OSError, AuthError, file_lock.LockUnavailableError),
            file_lock.hold(self.path + ".lock", wait=False),
        ):
            return self.newest(auth_url).session
        return session

    def renewed_files(self) -> list[str]:
        """The files of renewed sessions that exist, whatever they hold."""
        directory, name = os.path.split(self.path)
        with contextlib.suppress(OSError):
            return sorted(
                os.path.join(directory, entry)
                for entry in os.listdir(directory)
                if entry.startswith(name + ".next-")
            )
        return []

    def clean(self, *, ended: str | None = None, limit: float = 0.0) -> list[str]:
        """
        Deletes the files of renewed sessions that no stored session leads to, and
        those of the origin `ended`. Needs the lock. Never raises `OSError`.

        Args:
            ended (`str`, *optional*): Origin whose login has ended.
            limit (`float`): Seconds to retry on Windows while a file is open.

        Returns:
            `list[str]`: The files that could not be deleted or told from leftovers.
        """
        files = self.renewed_files()
        if not files:
            return []
        keep: set[str] = set()
        try:
            for auth_url in self._entries():
                if auth_url != ended:
                    newest = self.newest(auth_url)
                    keep.update(newest.files)
                    if isinstance(newest.problem, CredentialsBusyError):
                        # The files after it cannot be told from leftovers now.
                        return [path for path in files if path not in keep]
        except CredentialsBusyError, CredentialsFileError:
            return files
        left = []
        for path in files:
            if path in keep:
                continue
            try:
                file_lock.retry_open_file(lambda path=path: os.unlink(path), limit)
            except FileNotFoundError:
                pass
            except OSError:
                left.append(path)
        return left

    def save_next(self, replaces: UUID, session: NestSession) -> bool:
        """
        Stores `session` in a file of its own, as the one that replaced the session
        `replaces`. Needs the lock. When that fails, leaves an empty file if it can,
        which stops every command from sending the used secret, and returns `False`.
        So does an interrupt, which goes on.
        """
        path = self._next_path(replaces)
        try:
            self._write_file(
                path,
                {
                    "kind": RENEWED_KIND,
                    "version": 1,
                    "auth_url": session.auth_url,
                    "replaces": str(replaces),
                    "session": session.to_json(),
                },
            )
        except BaseException as exc:
            with contextlib.suppress(OSError):
                os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            if isinstance(exc, OSError | CredentialsBusyError):
                return False
            raise
        return True

    def _write(self, entries: Mapping[str, Mapping[str, Any]]) -> None:
        if not entries:
            self.clear()
            return
        self._write_file(
            self.path,
            {
                "kind": CREDENTIALS_KIND,
                "version": CREDENTIALS_FILE_VERSION,
                "sessions": [entries[url] for url in sorted(entries)],
            },
        )

    def _write_file(self, path: str, content: Mapping[str, Any]) -> None:
        """Writes a new private file, then gives it the name `path` once it is complete."""
        directory = os.path.dirname(path)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        # mkstemp creates the file with mode 0600.
        fd, temporary = tempfile.mkstemp(prefix=self._temporary_prefix(), dir=directory)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(content, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            self._change(lambda: os.replace(temporary, path))
        except BaseException:
            self._delete_temporary(temporary, self.read_limit)
            raise

    def _temporary_prefix(self) -> str:
        # Names the credentials file: another one in the same directory has its own
        # lock, so its unfinished files must be told from the leftovers of this one.
        return f".{os.path.basename(self.path)}.tmp-"

    def temporary_files(self) -> list[str]:
        """
        The unfinished files for this credentials file: regular files of this user,
        named exactly as [`login.CredentialStore`] names them. Under the lock, those
        that commands left when they were killed.
        """
        directory = os.path.dirname(self.path)
        # The part that `tempfile.mkstemp` adds.
        name = re.compile(re.escape(self._temporary_prefix()) + "[a-z0-9_]{8}")
        found = []
        with contextlib.suppress(OSError):
            for entry in sorted(os.listdir(directory)):
                if not name.fullmatch(entry):
                    continue
                path = os.path.join(directory, entry)
                with contextlib.suppress(OSError):
                    info = os.lstat(path)
                    if stat.S_ISREG(info.st_mode) and (
                        os.name != "posix" or info.st_uid == os.getuid()
                    ):
                        found.append(path)
        return found

    def clean_temporary(self, *, limit: float = 0.0) -> list[str]:
        """
        Deletes the unfinished files that killed commands left. They may hold a
        secret, but nothing ever reads them. Needs the lock: without it, another
        command may be writing one. Returns those that could not be deleted.
        """
        left = []
        for path in self.temporary_files():
            try:
                file_lock.retry_open_file(lambda path=path: os.unlink(path), limit)
            except FileNotFoundError:
                pass
            except OSError:
                left.append(path)
        return left

    def _delete_temporary(self, path: str, limit: float) -> None:
        """Deletes an unfinished file, or leaves that to the end of the lock."""
        try:
            file_lock.retry_open_file(lambda: os.unlink(path), limit)
        except FileNotFoundError:
            pass
        except OSError:
            self._temporary.append(path)

    def _change(self, action: Callable[[], None]) -> None:
        """Replaces or deletes the file, waiting on Windows until no one has it open."""
        try:
            file_lock.retry_open_file(action, self.replace_limit)
        except PermissionError:
            if not file_lock.WINDOWS:
                raise
            raise CredentialsBusyError(
                f"Cannot change the Nest credentials file {self.path}: another program has it open"
            ) from None

    def save(self, session: NestSession) -> None:
        """Stores `session` atomically, replacing only the session of its origin."""
        entries = self._entries()
        entries[session.auth_url] = session.to_json()
        self._write(entries)

    def remove(self, auth_url: str) -> bool:
        """
        Deletes the stored session of `auth_url`, keeping those of other Nests.
        Returns whether there was one.

        Raises:
            [`login.CredentialsFileError`]: If the file is accessible to other users.
        """
        entries = self._entries()
        if entries.pop(auth_url, None) is None:
            return False
        self._write(entries)
        return True

    def clear(self) -> bool:
        """Deletes the whole file, with every Nest's session. Returns whether there was one."""
        try:
            self._change(lambda: os.unlink(self.path))
        except FileNotFoundError:
            return False
        return True

    @contextlib.contextmanager
    def locked(self, *, required: bool = True) -> Generator[bool]:
        """
        Holds an exclusive lock beside the file, so concurrent Nest commands refresh
        one at a time. Without it, two refreshes of one secret would look like a
        replayed secret and end the session. On Windows the wait is limited to
        [`file_lock.WINDOWS_WAIT_LIMIT`]. First deletes leftover files of renewed
        sessions and, with the lock, unfinished files. Yields whether it has the lock.

        Args:
            required (`bool`): Refuse a system without file locks. Otherwise go on
                without one there, for uses that never refresh.

        Raises:
            [`login.CredentialsBusyError`]: If the lock cannot be had.
        """
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        held = False
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(file_lock.hold(self.path + ".lock", wait=True))
                held = True
            except file_lock.LockTimeoutError:
                raise CredentialsBusyError(
                    "Another Nest command has been using the stored login for "
                    f"{file_lock.WINDOWS_WAIT_LIMIT:g} seconds. Try again, or end that command."
                ) from None
            except file_lock.LockUnavailableError:
                if required:
                    raise CredentialsBusyError(
                        "This system cannot lock the stored Nest login, so it cannot be "
                        "renewed safely; run nest login"
                    ) from None
            self.clean()
            if held:
                self.clean_temporary()
            try:
                yield held
            finally:
                temporary, self._temporary = self._temporary, []
                for path in temporary:
                    self._delete_temporary(path, READ_LIMIT)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Makes a redirect an answer like any other status."""

    def http_error_302(self, req: Any, fp: Any, code: Any, msg: Any, headers: Any) -> None:
        return None  # Not handled here, so it is raised as an `HTTPError`.

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _redirect_origin(auth_url: str, location: str | None) -> str | None:
    """The scheme, host and port that a redirect of `auth_url` names, and nothing else
    of it: the rest can hold secrets. `None` when it names no usable ones."""
    if not location:
        return None
    with contextlib.suppress(ValueError):
        target = urllib.parse.urlsplit(urllib.parse.urljoin(auth_url, location))
        host = target.hostname or ""
        if target.scheme in ("http", "https") and re.fullmatch(r"[A-Za-z0-9.:_-]{1,253}", host):
            host = f"[{host}]" if ":" in host else host
            return f"{target.scheme}://{host}" + (f":{target.port}" if target.port else "")
    return None


def _never_sent(error: Exception) -> bool:
    """Whether a request failed before it was sent: no connection could be made.
    `urllib` wraps the errors of connecting and sending, not those of the answer."""
    return isinstance(error, urllib.error.URLError) and not isinstance(
        error.reason, ConnectionResetError | ConnectionAbortedError | BrokenPipeError
    )


@functools.cache
def _opener() -> urllib.request.OpenerDirector:
    """What `urllib.request.urlopen` uses, with the same proxy and TLS settings, but
    without following redirects."""
    return urllib.request.build_opener(_NoRedirect)


class AuthClient:
    """
    Talks to Nest's CLI sign-in routes over HTTPS (`http://` only for localhost).
    Follows no redirect, so only Nest's own answer counts.

    Args:
        auth_url (`str`): Nest origin, such as `https://nest.example.com`.
        timeout (`float`): Seconds for each request.
    """

    def __init__(self, auth_url: str, *, timeout: float = 30.0):
        self.auth_url = auth_url
        self.timeout = timeout
        self.on_answer: Callable[[], None] = lambda: None
        """Called as soon as Nest answers a request, before the answer is read."""
        self.retry_after: str | None = None
        """The `Retry-After` header of the last answer."""
        self.is_json = False
        """Whether the last answer said that it is JSON."""

    def request(
        self,
        path: str,
        payload: Mapping[str, object] | None = None,
        *,
        bearer: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Sends a JSON `POST` (or a `GET` without `payload`) and returns status and body."""
        headers = {"Accept": "application/json", "User-Agent": "nest-cli"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        if bearer is not None:
            headers["Authorization"] = f"Bearer {bearer}"
        request = urllib.request.Request(
            self.auth_url + path,
            data=data,
            method="POST" if payload is not None else "GET",
            headers=headers,
        )
        try:
            response = _opener().open(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise NestUnavailableError(
                f"Cannot reach Nest at {self.auth_url}: {type(exc).__name__}",
                in_doubt=not _never_sent(exc),
            ) from None
        self.on_answer()
        with response:
            status = int(response.status or 0)
            if 300 <= status < 400:
                origin = _redirect_origin(self.auth_url, response.headers.get("Location"))
                raise NestUnavailableError(
                    f"The Nest address {self.auth_url} answered with a redirect"
                    + (f" to {origin}" if origin else "")
                    + f" (HTTP {status}), which is not followed. Check the configured address",
                    status=status,
                    in_doubt=True,
                )
            try:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
                # What `Content-Length` promised but the bounded read did not get, which
                # raises nothing. A broken chunked answer does raise.
                if getattr(response, "length", None) or len(raw) > _MAX_RESPONSE_BYTES:
                    raise http.client.IncompleteRead(raw)
            except (OSError, http.client.HTTPException) as exc:
                raise NestUnavailableError(
                    f"The answer of Nest at {self.auth_url} broke off: {type(exc).__name__}",
                    status=status,
                    in_doubt=True,
                ) from None
            self.retry_after = response.headers.get("Retry-After")
            self.is_json = response.headers.get_content_type() == "application/json"
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if status >= 500:
            raise NestUnavailableError(
                f"Nest at {self.auth_url} is unavailable (HTTP {status})", status=status
            )
        return status, body


def _can_open_browser() -> bool:
    """Whether a graphical browser is likely: never take over the terminal with a
    text browser on a login node."""
    if sys.platform in ("darwin", "win32"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def default_client_name() -> str:
    """The label shown on the approval page: this machine's host name."""
    return f"nest CLI on {socket.gethostname() or 'an unnamed host'}"[:64]


def login(
    config: CLIAuthConfig | None = None,
    *,
    scope: str = DEFAULT_CLI_SCOPE,
    open_browser: bool = True,
    client_name: str | None = None,
    out: IO[str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    opener: Callable[[str], object] | None = None,
) -> NestSession:
    """
    Signs in through the browser and stores the new session.

    Shows an approval link and a code on `out` (standard error by default), opens
    the link in a browser when one is available, and waits until the User
    approves or denies it. A session stored before is revoked once the new one is
    saved.

    Args:
        config ([`config.CLIAuthConfig`], *optional*): Defaults to the environment.
        scope (`str`): Scopes to ask for.
        open_browser (`bool`): Try to open the link in a browser.
        client_name (`str`, *optional*): Label shown on the approval page.
        out (`IO[str]`, *optional*): Where to write instructions.
        sleep, opener: Replaced in tests.

    Raises:
        [`login.LoginDeniedError`], [`login.LoginExpiredError`],
        [`login.NestUnavailableError`] or [`login.AuthError`].
    """
    config = config or load_cli_auth_config()
    out = out or sys.stderr
    client = AuthClient(config.url)
    status, started = client.request(
        START_PATH, {"scope": scope, "client_name": client_name or default_client_name()}
    )
    if status != 200:
        raise AuthError(
            f"Nest refused to start a sign-in: {started.get('error') or f'HTTP {status}'}"
        )
    try:
        device_code = _secret(started["device_code"])
        user_code = str(started["user_code"])
        link = str(started["verification_uri_complete"])
        expires = float(started["expires_in"])
        interval = max(1.0, float(started.get("interval", 5)))
    except KeyError, TypeError, ValueError:
        raise AuthError("Nest answered the sign-in with an unexpected response") from None
    register_secret(device_code)
    if not link.startswith(config.url + "/"):
        raise AuthError("Nest sent an approval link for another site; not opening it")

    if config.url_source == "hosted default":
        print(
            f"Signing in to Cerulean-hosted Nest at {config.url} "
            "(set NEST_AUTH_URL or pass --url for another Nest).",
            file=out,
        )
    print("To sign in to Nest, open this link in a browser:", file=out)
    print(f"\n    {link}\n", file=out)
    print(f"and check that it shows the code {user_code}.", file=out)
    print("Nest will never ask for your NCHC password or one-time code there.", file=out)
    if open_browser and _can_open_browser():
        with contextlib.suppress(Exception):
            (opener or webbrowser.open)(link)
    print("Waiting for approval...", file=out, flush=True)

    deadline = time.monotonic() + expires
    while True:
        sleep(interval)
        if time.monotonic() > deadline:
            raise LoginExpiredError("The sign-in was not approved in time; run nest login again")
        status, answer = client.request(TOKEN_PATH, {"device_code": device_code})
        if status == 200:
            break
        error = answer.get("error")
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 5
            continue
        if error == "access_denied":
            raise LoginDeniedError("The sign-in was denied in the browser")
        if error == "expired_token":
            raise LoginExpiredError("The sign-in was not approved in time; run nest login again")
        raise AuthError(f"Nest refused the sign-in: {error or f'HTTP {status}'}")

    session = NestSession.from_response(config.url, answer)
    store = CredentialStore(config.credentials_file)
    try:
        with store.locked(required=False):
            try:
                previous = store.newest(config.url).session
            except CredentialsFileError:
                previous = None
                store.clear()
            store.save(session)
            left = store.clean(limit=READ_LIMIT)
    except CredentialsBusyError:
        # It cannot be stored, so no one could use or end it later.
        with contextlib.suppress(AuthError):
            client.request(LOGOUT_PATH, {"refresh_token": session.refresh_token})
        raise
    if previous is not None and previous.session_id != session.session_id:
        with contextlib.suppress(AuthError):
            client.request(LOGOUT_PATH, {"refresh_token": previous.refresh_token})
    if previous is not None and previous.user_id != session.user_id:
        print(
            f"Replaced the session for user {previous.user_id} on {config.url}.",
            file=out,
            flush=True,
        )
    print("Signed in to Nest.", file=out, flush=True)
    if left:
        print(not_deleted(left), file=out, flush=True)
    logger.info("Signed in to Nest user_id=%s session_id=%s", session.user_id, session.session_id)
    return session


def not_deleted(files: Iterable[str]) -> str:
    """Tells the User which files of renewed sessions are left."""
    return (
        f"nest: could not delete {', '.join(files)}, which holds a login secret. "
        "Delete it yourself if it is still there after the next Nest command."
    )


def _when(retry_after: str | None) -> str:
    """When to try again, from a `Retry-After` header: seconds or an HTTP date. Rounded
    up, so never too early."""
    value = (retry_after or "").strip()
    seconds = None
    if re.fullmatch(r"[0-9]+", value):
        seconds = int(value[:15])  # Enough for any real one.
    elif value:
        with contextlib.suppress(ValueError, OverflowError):
            moment = parsedate_to_datetime(value)
            if moment.tzinfo is not None:
                seconds = math.ceil((moment - datetime.now(UTC)).total_seconds())
    if seconds is None or seconds < 2:
        return "shortly"
    for unit, size, limit in (("seconds", 1, 120), ("minutes", 60, 7200), ("hours", 3600, 172800)):
        if seconds < limit:
            return f"in {math.ceil(seconds / size)} {unit}"
    return f"in {math.ceil(seconds / 86400)} days"


def _refresh(client: AuthClient, session: NestSession) -> NestSession | None:
    """
    Rotates the session; `None` when Nest itself refuses it (expired or revoked).

    Raises:
        [`login.NestUnavailableError`]: On any other answer, such as one from a proxy
            or a rate limit. It says nothing about the login, which may go on.
    """
    status, answer = client.request(REFRESH_PATH, {"refresh_token": session.refresh_token})
    if status == 401 and client.is_json and answer.get("error") == "unauthenticated":
        return None
    if status == 200:
        with contextlib.suppress(AuthError):
            return NestSession.from_response(session.auth_url, answer)
    detail = f"HTTP {status}, without a session" if status == 200 else f"HTTP {status}"
    raise NestUnavailableError(
        f"Nest at {session.auth_url} could not renew the login ({detail}); "
        f"try again {_when(client.retry_after if status == 429 else None)}",
        status=status,
    )


_not_renewed: dict[tuple[str, str], UUID] = {}
"""Sessions this process could not renew, by credentials file and origin. Their secret
may be used, so it is not sent again while the access token lasts."""

_in_doubt: dict[tuple[str, str], UUID] = {}
"""Sessions whose refresh this process sent without getting a complete answer, by
credentials file and origin. Nest may have used their secret, so this process never sends
it again. After a complete answer from something else, or without a connection, it may."""


_unsaved: dict[tuple[str, str], tuple[UUID, NestSession]] = {}
"""Refreshed sessions this process could not store anywhere, by credentials file and
origin, each with the ID of the newest stored session, whose secret was used."""


def _unsaved_after(store: CredentialStore, stored: NestSession | None) -> NestSession | None:
    """This process's unsaved successor of exactly the session `stored`."""
    if stored is None:
        return None
    replaced, successor = _unsaved.get((store.path, stored.auth_url), (None, None))
    return successor if stored.session_id == replaced else None


def has_unsaved_login() -> bool:
    """Whether this process still holds a refreshed session that it could not store,
    for the command line, which shows no log messages."""
    return bool(_unsaved)


@contextlib.contextmanager
def _interrupts_held() -> Generator[Callable[[], None]]:
    """
    Yields a function. A Ctrl-C after it is called takes effect at the end of the
    block. Before that, and in threads other than the main one, which never get a
    Ctrl-C, nothing changes.
    """
    previous = signal.getsignal(signal.SIGINT)
    if threading.current_thread() is not threading.main_thread() or not callable(previous):
        yield lambda: None
        return
    holding = False
    held: list[tuple[int, FrameType | None]] = []

    def hold() -> None:
        nonlocal holding
        holding = True

    def handle(number: int, frame: FrameType | None) -> None:
        if holding:
            held.append((number, frame))
        else:
            previous(number, frame)

    signal.signal(signal.SIGINT, handle)
    try:
        yield hold
    finally:
        signal.signal(signal.SIGINT, previous)
        if held:
            previous(*held[0])


def _save_at_once(store: CredentialStore, stored: UUID, refreshed: NestSession) -> bool:
    """
    Stores a refreshed session, whose secret exists only here, without any wait or
    output: in the credentials file, else in a file of its own, else in this process.
    `stored` is the ID of the newest session stored so far. Returns whether the
    credentials file has it.
    """
    key = (store.path, refreshed.auth_url)
    with store.without_waiting():
        try:
            store.save(refreshed)
        except BaseException as exc:
            _unsaved[key] = (stored, refreshed)
            if store.save_next(stored, refreshed):
                del _unsaved[key]
            if not isinstance(exc, OSError | CredentialsBusyError):
                raise
            return False
    _unsaved.pop(key, None)
    return True


def _finish_saving(
    store: CredentialStore, stored: UUID, refreshed: NestSession, *, saved: bool, warn: bool
) -> None:
    """
    After [`login._save_at_once`], which returned `saved`: moves the session to the
    credentials file, now waiting for a program that has it open, and deletes the files
    it no longer needs. With `warn`, logs when it is stored nowhere.
    """
    key = (store.path, refreshed.auth_url)
    try:
        if not saved:
            store.save(refreshed)
    except (OSError, CredentialsBusyError) as exc:
        if key not in _unsaved:
            return  # It has a file of its own.
        if store.save_next(stored, refreshed):
            del _unsaved[key]
        elif warn:
            logger.warning(
                "The renewed Nest login could not be saved, so the next program may need a new "
                "sign-in (nest login). %s",
                exc,
            )
    else:
        _unsaved.pop(key, None)
        store.clean()


def ensure_session(
    config: CLIAuthConfig | None = None,
    *,
    interactive: bool = True,
    **login_options: Any,
) -> NestSession:
    """
    Returns a usable Nest session: the stored one, refreshed when its access token
    is about to expire, or, when there is none, a new one from [`login.login`],
    so no prior `nest login` is needed.

    Args:
        config ([`config.CLIAuthConfig`], *optional*): Defaults to the environment.
        interactive (`bool`): Sign in through the browser when needed. When `False`,
            raise [`login.NotSignedInError`] instead.
        **login_options: Passed to [`login.login`].

    Raises:
        [`login.NotSignedInError`]: If not signed in and `interactive` is `False`, or
            if the session must be refreshed and the file with its newest secret is
            damaged.
        [`login.CredentialsBusyError`]: If the session must be refreshed and the
            credentials file cannot be locked.
        [`login.NestUnavailableError`]: If the access token has expired and Nest gives
            no usable answer to the refresh. The stored session stays.
        [`login.AuthError`]: If signing in fails.
    """
    config = config or load_cli_auth_config()
    store = CredentialStore(config.credentials_file)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(store.locked())
        except CredentialsBusyError:
            # Never refresh without the lock, but a usable access token needs none.
            session = store.load(config.url)
            session = _unsaved_after(store, session) or session
            if session is not None and session.access_usable():
                return session
            raise
        # Read under the lock: another command may have just refreshed.
        newest = store.newest(config.url)
        unsaved = _unsaved_after(store, newest.session)
        if unsaved is None and newest.problem is None:
            _unsaved.pop((store.path, config.url), None)
        session = unsaved or newest.session
        problem = None if unsaved else newest.problem
        if session is not None and session.access_usable():
            # Try to store it again, without another wait on every call.
            with store.without_waiting(), contextlib.suppress(OSError, CredentialsBusyError):
                if unsaved is not None and newest.session is not None:
                    stored = newest.session.session_id
                    saved = _save_at_once(store, stored, unsaved)
                    _finish_saving(store, stored, unsaved, saved=saved, warn=False)
                elif newest.files and problem is None:
                    store.save(session)
                    store.clean()
            return session
        if session is not None and newest.session is not None and session.refreshable():
            if problem is not None:
                raise problem
            key = (store.path, config.url)
            unexpired = session.access_expires_at > datetime.now(UTC)
            # Such a token is inside `ACCESS_MARGIN` and can end during the next request.
            # Nest then refuses that request only, which is better than failing now.
            if unexpired and _not_renewed.get(key) == session.session_id:
                return session
            if _in_doubt.get(key) == session.session_id:
                raise NestUnavailableError(
                    f"The last attempt to renew the login at {config.url} got no complete "
                    "answer, so this program doesn't repeat it. Run the command again",
                    in_doubt=True,
                )
            client = AuthClient(config.url)
            stored, saved = newest.session.session_id, False
            try:
                with _interrupts_held() as client.on_answer:
                    _in_doubt[key] = session.session_id  # Also after a Ctrl-C.
                    refreshed = _refresh(client, session)
                    del _in_doubt[key]
                    if refreshed is not None:
                        saved = _save_at_once(store, stored, refreshed)
            except NestUnavailableError as exc:
                if not exc.in_doubt:
                    _in_doubt.pop(key, None)
                if session.access_expires_at <= datetime.now(UTC):
                    raise
                _not_renewed[key] = session.session_id
                return session
            if refreshed is not None:
                _finish_saving(store, stored, refreshed, saved=saved, warn=unsaved is None)
                return refreshed
            logger.info("The stored Nest session has ended")
        if session is not None:
            # Left in place when the file is in use: Nest refuses it, whoever sends it.
            with contextlib.suppress(CredentialsBusyError):
                store.remove(config.url)
                store.clean()
    if not interactive:
        raise NotSignedInError("Not signed in to Nest; run nest login")
    return login(config, **login_options)


@dataclass(frozen=True)
class LogoutResult:
    """
    What [`login.logout`] did.

    Attributes:
        removed (`bool`): Whether a stored session was deleted.
        revoked (`bool | None`): Whether Nest ended it; `False` when Nest does not know
            it, so it is worthless too; `None` when not asked or Nest could not be
            reached or refused to answer.
        busy (`bool`): Whether the session is still stored, because another program
            was using the credentials file (Windows only).
        left (`tuple[str, ...]`): Files beside the credentials file that may still
            hold a renewed session, because they could not be deleted: its own files
            and unfinished ones.
        http_status (`int | None`): The HTTP status of Nest's answer, when it did not
            say whether the session has ended.
    """

    removed: bool
    revoked: bool | None
    busy: bool = False
    left: tuple[str, ...] = ()
    http_status: int | None = None


def logout(config: CLIAuthConfig | None = None, *, revoke: bool = True) -> LogoutResult:
    """
    Revokes the stored session of `config.url` at Nest (unless `revoke` is `False`)
    and deletes it, keeping the sessions of other Nests.

    The local session is deleted even when Nest cannot be reached, so signing out
    always ends it on this machine. A credentials file that other users can access
    is deleted whole, unread. When another program keeps the file in use on Windows,
    the session is still revoked, but stays in the file (`busy`).
    """
    config = config or load_cli_auth_config()
    store = CredentialStore(config.credentials_file)
    with contextlib.ExitStack() as stack:
        busy = locked = False
        try:
            locked = stack.enter_context(store.locked(required=False))
        except CredentialsBusyError:
            # Changing the file without the lock could undo another command's refresh.
            # Revoking needs no lock: any secret of the sign-in, rotated or not, ends it.
            busy = True
        unsafe = False
        try:
            session = store.load(config.url) if busy else store.newest(config.url).session
        except CredentialsFileError:
            # Not trusted, so its sessions are not sent anywhere; deleting it is
            # the advertised way out.
            session, unsafe = None, True
        revoked = http_status = None
        if session is not None and revoke:
            try:
                status, answer = AuthClient(config.url).request(
                    LOGOUT_PATH, {"refresh_token": session.refresh_token}
                )
                if status == 200 and isinstance(answer.get("signed_out"), bool):
                    revoked = answer["signed_out"]
                else:
                    http_status = status
            except NestUnavailableError as exc:
                http_status = exc.status
        removed = False
        if busy:
            # Unfinished files are not named: the other command may be writing one.
            left = store.renewed_files()
        else:
            try:
                removed = store.clear() if unsafe else store.remove(config.url)
            except CredentialsBusyError:
                busy = True
            if busy and revoked is None:
                # The login goes on, and needs its newest secret.
                left = store.renewed_files()
            else:
                left = store.clean(ended=config.url, limit=READ_LIMIT)
            left += store.clean_temporary(limit=READ_LIMIT) if locked else store.temporary_files()
    if session is not None:
        logger.info("Signed out of Nest session_id=%s", session.session_id)
    busy = busy and (session is not None or unsafe)
    return LogoutResult(removed, revoked, busy=busy, left=tuple(left), http_status=http_status)


def status(config: CLIAuthConfig | None = None, *, check: bool = False) -> dict[str, object]:
    """
    Describes the stored session without its secrets.

    Args:
        check (`bool`): Also ask Nest whether the session is still accepted,
            refreshing it first when its access token has expired.

    Returns:
        `dict`: `signed_in`, `auth_url`, `auth_url_source` (one of
            [`config.AUTH_URL_SOURCES`]), `credentials_file`, and for a stored
            session `user_id`, `session_id`, `scope` and the expiries; with `check`,
            `accepted` too.
    """
    config = config or load_cli_auth_config()
    store = CredentialStore(config.credentials_file)
    session = store.peek(config.url)
    info: dict[str, object] = {
        "signed_in": session is not None and session.refreshable(),
        "auth_url": config.url,
        "auth_url_source": config.url_source,
        "credentials_file": config.credentials_file,
    }
    if session is None:
        return info
    if check:
        try:
            session = ensure_session(config, interactive=False)
            code, _ = AuthClient(config.url).request(SESSION_PATH, bearer=session.access_token)
            info["accepted"] = code == 200
        except NotSignedInError:
            info["accepted"] = False
        info["signed_in"] = info["accepted"]
    info.update(
        {
            "user_id": str(session.user_id),
            "session_id": str(session.session_id),
            "scope": session.scope,
            "access_expires_at": session.access_expires_at.isoformat(),
            "refresh_expires_at": session.refresh_expires_at.isoformat(),
            "session_expires_at": session.session_expires_at.isoformat(),
        }
    )
    return info
