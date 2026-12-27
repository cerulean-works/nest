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
import json
import os
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import IO, Any
from uuid import UUID

from . import file_lock
from ._logging import get_logger, register_secret
from .config import DEFAULT_CLI_SCOPE, CLIAuthConfig, load_cli_auth_config

logger = get_logger("nest.login")

CREDENTIALS_KIND = "nest-cli-session"
"""Marks a credentials file as holding a Nest session, never HPC credentials."""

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
    """Nest's sign-in service could not be reached."""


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


class CredentialStore:
    """
    Keeps CLI sessions in a JSON file readable only by its owner, at most one per
    Nest sign-in origin, so signing in to one Nest never replaces, revokes or
    discloses the session of another.

    The file is written atomically with mode `0600` in a directory created with
    mode `0700`. A file that other users can read or write is refused. A file
    written by an earlier Nest, holding a single session, is still read.

    Args:
        path (`str`): Absolute path of the credentials file.
    """

    def __init__(self, path: str):
        self.path = path
        self.replace_limit = REPLACE_LIMIT

    def _entries(self) -> dict[str, dict[str, Any]]:
        """
        The stored sessions' records by origin; empty when there is no file or it
        cannot be parsed.

        Raises:
            [`login.CredentialsFileError`]: If the file is accessible to other users.
        """
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = file_lock.retry_open_file(lambda: os.open(self.path, flags), READ_LIMIT)
        except FileNotFoundError:
            return {}
        except OSError as exc:
            if file_lock.WINDOWS and isinstance(exc, PermissionError):
                # In use, not unsafe: login and logout must not delete it for this.
                raise CredentialsBusyError(
                    f"Cannot read the Nest credentials file {self.path}: another program has it "
                    "open. Try again, or end that program."
                ) from None
            raise CredentialsFileError(
                f"Cannot read the Nest credentials file {self.path}: {exc.strerror}"
            ) from None
        with os.fdopen(fd) as handle:
            info = os.fstat(handle.fileno())
            if os.name == "posix" and (info.st_mode & 0o077 or info.st_uid != os.getuid()):
                raise CredentialsFileError(
                    f"The Nest credentials file {self.path} is accessible to other users; "
                    "remove it with 'nest logout --local' and sign in again"
                )
            try:
                data = json.loads(handle.read(_MAX_RESPONSE_BYTES))
            except ValueError, UnicodeDecodeError:
                logger.warning("Ignoring an unreadable Nest credentials file")
                return {}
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
        returned.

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

    def _write(self, entries: Mapping[str, Mapping[str, Any]]) -> None:
        if not entries:
            self.clear()
            return
        directory = os.path.dirname(self.path)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        # mkstemp creates the file with mode 0600.
        fd, temporary = tempfile.mkstemp(prefix=".credentials-", dir=directory)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(
                    {
                        "kind": CREDENTIALS_KIND,
                        "version": CREDENTIALS_FILE_VERSION,
                        "sessions": [entries[url] for url in sorted(entries)],
                    },
                    handle,
                    indent=2,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            self._change(lambda: os.replace(temporary, self.path))
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)
            raise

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
    def locked(self, *, required: bool = True) -> Generator[None]:
        """
        Holds an exclusive lock beside the file, so concurrent Nest commands refresh
        one at a time. Without it, two refreshes of one secret would look like a
        replayed secret and end the session. On Windows the wait is limited to
        [`file_lock.WINDOWS_WAIT_LIMIT`].

        Args:
            required (`bool`): Refuse a system without file locks. Otherwise go on
                without one there, for uses that never refresh.

        Raises:
            [`login.CredentialsBusyError`]: If the lock cannot be had.
        """
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(file_lock.hold(self.path + ".lock", wait=True))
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
            yield


class AuthClient:
    """
    Talks to Nest's CLI sign-in routes over HTTPS (`http://` only for localhost).

    Args:
        auth_url (`str`): Nest origin, such as `https://nest.example.com`.
        timeout (`float`): Seconds for each request.
    """

    def __init__(self, auth_url: str, *, timeout: float = 30.0):
        self.auth_url = auth_url
        self.timeout = timeout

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
            response = urllib.request.urlopen(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        except (OSError, ValueError) as exc:
            raise NestUnavailableError(
                f"Cannot reach Nest at {self.auth_url}: {type(exc).__name__}"
            ) from None
        with response:
            raw = response.read(_MAX_RESPONSE_BYTES)
            status = int(response.status or 0)
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if status >= 500:
            raise NestUnavailableError(f"Nest at {self.auth_url} is unavailable (HTTP {status})")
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
                previous = store.load(config.url)
            except CredentialsFileError:
                previous = None
                store.clear()
            store.save(session)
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
    logger.info("Signed in to Nest user_id=%s session_id=%s", session.user_id, session.session_id)
    return session


def _refresh(client: AuthClient, session: NestSession) -> NestSession | None:
    """Rotates the session; `None` when Nest refuses it (expired or revoked)."""
    status, answer = client.request(REFRESH_PATH, {"refresh_token": session.refresh_token})
    if status != 200:
        return None
    return NestSession.from_response(session.auth_url, answer)


_unsaved: dict[tuple[str, str], tuple[UUID, NestSession]] = {}
"""Refreshed sessions this process could not store, by credentials file and origin,
each with the ID of the stored session it replaced, whose secret must not be sent again."""


def _load_current(store: CredentialStore, auth_url: str) -> NestSession | None:
    """The stored session, or this process's unsaved successor of exactly that one."""
    session = store.load(auth_url)
    replaced, successor = _unsaved.get((store.path, auth_url), (None, None))
    if session is not None and session.session_id == replaced:
        return successor
    _unsaved.pop((store.path, auth_url), None)
    return session


def has_unsaved_login() -> bool:
    """Whether this process still holds a refreshed session that it could not store,
    for the command line, which shows no log messages."""
    return bool(_unsaved)


def _save_refreshed(store: CredentialStore, stored: UUID, refreshed: NestSession) -> None:
    """Stores a refreshed session, or keeps it for this process when the file cannot
    be replaced. `stored` is the ID of the session the file holds. Warns once."""
    key = (store.path, refreshed.auth_url)
    try:
        store.save(refreshed)
    except CredentialsBusyError as exc:
        known, _unsaved[key] = key in _unsaved, (stored, refreshed)
        if known:
            return
        logger.warning(
            "The renewed Nest login could not be saved, so you may have to run nest login again. %s",
            exc,
        )
    else:
        _unsaved.pop(key, None)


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
        [`login.NotSignedInError`]: If not signed in and `interactive` is `False`.
        [`login.CredentialsBusyError`]: If the session must be refreshed and the
            credentials file cannot be locked.
        [`login.AuthError`]: If signing in fails.
    """
    config = config or load_cli_auth_config()
    store = CredentialStore(config.credentials_file)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(store.locked())
        except CredentialsBusyError:
            # Never refresh without the lock, but a usable access token needs none.
            session = _load_current(store, config.url)
            if session is not None and session.access_usable():
                return session
            raise
        # Read under the lock: another command may have just refreshed.
        session = _load_current(store, config.url)
        pending = _unsaved.get((store.path, config.url))
        if session is not None and session.access_usable():
            if pending is not None:
                # Try again, without another wait on every call.
                store.replace_limit = 0
                _save_refreshed(store, pending[0], session)
            return session
        if session is not None and session.refreshable():
            refreshed = _refresh(AuthClient(config.url), session)
            if refreshed is not None:
                _save_refreshed(store, pending[0] if pending else session.session_id, refreshed)
                return refreshed
            logger.info("The stored Nest session has ended")
        if session is not None:
            # Left in place when the file is in use: Nest refuses it, whoever sends it.
            with contextlib.suppress(CredentialsBusyError):
                store.remove(config.url)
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
    """

    removed: bool
    revoked: bool | None
    busy: bool = False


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
        busy = False
        try:
            stack.enter_context(store.locked(required=False))
        except CredentialsBusyError:
            # Changing the file without the lock could undo another command's refresh.
            # Revoking needs no lock: any secret of the sign-in, rotated or not, ends it.
            busy = True
        unsafe = False
        try:
            session = store.load(config.url)
        except CredentialsFileError:
            # Not trusted, so its sessions are not sent anywhere; deleting it is
            # the advertised way out.
            session, unsafe = None, True
        revoked = None
        if session is not None and revoke:
            try:
                status, answer = AuthClient(config.url).request(
                    LOGOUT_PATH, {"refresh_token": session.refresh_token}
                )
                if status == 200 and isinstance(answer.get("signed_out"), bool):
                    revoked = answer["signed_out"]
            except NestUnavailableError:
                revoked = None
        removed = False
        if not busy:
            try:
                removed = store.clear() if unsafe else store.remove(config.url)
            except CredentialsBusyError:
                busy = True
    if session is not None:
        logger.info("Signed out of Nest session_id=%s", session.session_id)
    return LogoutResult(removed, revoked, busy=busy and (session is not None or unsafe))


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
    session = store.load(config.url)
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
