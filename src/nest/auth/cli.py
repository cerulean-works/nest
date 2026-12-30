"""
Browser-approved CLI sign-in, following the OAuth 2.0 device authorization grant
(RFC 8628).

1. The CLI posts to `/auth/cli/start` and receives a secret device code, a short
   user code and the approval URL.
2. The User opens the approval URL in a browser where they are signed in to Nest
   with Google, checks that the page shows the code their terminal shows, and
   approves.
3. The CLI polls `/auth/cli/token` with the device code and receives a CLI session:
   a scoped, short-lived access token and a rotating refresh secret.

Nest sessions identify a User to Nest only. They are never NCHC SSH passwords,
one-time codes or keys, and are never sent to an HPC login node.
"""

from __future__ import annotations

import secrets
import threading
import unicodedata
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from .. import signals
from .._logging import get_logger
from ..config import CLI_SCOPES, DEFAULT_CLI_SCOPE, SessionPolicy
from ..db import (
    CLILoginRequest,
    CLILoginStore,
    CLIPoll,
    Database,
    DecidingSessionNotActiveError,
    TooManyPendingCLILoginsError,
    UserCodeCollisionError,
    UserNotActiveError,
    delete_expired_login_flows,
    hash_token,
)

logger = get_logger("nest.auth.cli")

CLI_LOGIN_TTL = 600.0
"""Seconds a CLI sign-in waits for approval and redemption."""

CLI_POLL_INTERVAL = 5.0
"""Least seconds between two polls with one device code (RFC 8628 `interval`)."""

MAX_PENDING_CLI_LOGINS = 10_000
"""Most pending CLI sign-ins kept at once; above it the oldest one makes room."""

MAX_WAITING_STARTS = 20
"""Most starts that wait for their turn in one Controller process."""

START_WAIT = 5.0
"""Seconds a start waits for its turn."""

CLEAN_UP_INTERVAL = 60.0
"""Seconds between two deletions of expired sign-ins."""

USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"
"""Letters of a user code: no vowels, so codes spell no words, and none that are
easily confused. Eight of them carry about 34.6 bits."""

USER_CODE_LENGTH = 8


class CLISignInError(Exception):
    """
    A CLI sign-in request was refused.

    Attributes:
        reason (`str`): `invalid_scope`, `invalid_request` or `busy`.
        status (`int`): HTTP status for the response.
    """

    def __init__(self, reason: str, status: int, message: str):
        super().__init__(message)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class CLISignInStart:
    """
    A started CLI sign-in.

    Attributes:
        device_code (`str`): Secret the CLI polls with. Never log or show it.
        user_code (`str`): Code shown to the User, such as `BCDF-GHJK`.
        request ([`db.CLILoginRequest`]): The stored request.
    """

    device_code: str
    user_code: str
    request: CLILoginRequest


@dataclass(frozen=True)
class CLITokens:
    """
    A CLI session issued after approval. Never log the secrets.

    Attributes:
        poll ([`db.CLIPoll`]): The redemption, with the new session.
        access_token (`str`): Short-lived bearer token.
        refresh_token (`str`): Rotating refresh secret.
    """

    poll: CLIPoll
    access_token: str
    refresh_token: str


def new_user_code() -> str:
    """Returns a random user code, formatted `XXXX-XXXX`."""
    code = "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(USER_CODE_LENGTH))
    return f"{code[:4]}-{code[4:]}"


def normalize_user_code(raw: str | None) -> str | None:
    """
    Returns a user code in its stored form (eight letters, uppercase, no dash), or
    `None` when `raw` cannot be one. Spaces, dashes and case are ignored, since
    people retype codes.
    """
    if not raw or len(raw) > 32:
        return None
    code = "".join(ch for ch in raw.upper() if ch not in "- \t")
    if len(code) != USER_CODE_LENGTH or any(ch not in USER_CODE_ALPHABET for ch in code):
        return None
    return code


def format_user_code(code: str) -> str:
    """Returns a normalized user code as `XXXX-XXXX`."""
    return f"{code[:4]}-{code[4:]}"


def normalize_scope(raw: object) -> str:
    """
    Returns the canonical form of a requested scope: known scopes, deduplicated,
    sorted and space-separated. A missing scope asks for [`config.DEFAULT_CLI_SCOPE`].

    Raises:
        [`auth.CLISignInError`]: `invalid_scope` for an unknown or malformed scope.
    """
    if raw is None:
        raw = DEFAULT_CLI_SCOPE
    if not isinstance(raw, str) or len(raw) > 512:
        raise CLISignInError("invalid_scope", 400, "The scope must be a string")
    scopes = set(raw.split())
    unknown = scopes - set(CLI_SCOPES)
    if not scopes or unknown:
        raise CLISignInError(
            "invalid_scope", 400, f"Scopes must be some of {', '.join(sorted(CLI_SCOPES))}"
        )
    return " ".join(sorted(scopes))


def clean_client_name(raw: object) -> str:
    """
    Returns a displayable client label: printable characters only, whitespace
    collapsed, at most 64 characters. Anything unusable becomes `unnamed client`.
    """
    if not isinstance(raw, str):
        return "unnamed client"
    kept = "".join(
        ch if not unicodedata.category(ch).startswith(("C", "Z")) else " " for ch in raw[:256]
    )
    name = " ".join(kept.split())[:64].strip()
    return name or "unnamed client"


class _Turns:
    """One holder at a time, with a bounded number of waiters and a bounded wait."""

    def __init__(self, waiting: int, wait: float):
        self.wait = wait
        self._places = threading.BoundedSemaphore(waiting + 1)
        self._turn = threading.Lock()

    @contextmanager
    def take(self) -> Generator[bool]:
        """Yields whether the caller has its turn."""
        if not self._places.acquire(blocking=False):
            yield False
            return
        try:
            if not self._turn.acquire(timeout=self.wait):
                yield False
                return
            try:
                yield True
            finally:
                self._turn.release()
        finally:
            self._places.release()


class CLISignIn:
    """
    Runs browser-approved CLI sign-ins for the auth listener.

    Args:
        database ([`db.Database`]): Open database with the current schema.
        sessions ([`config.SessionPolicy`]): Session lifetimes, shared with browser
            sessions.
        poll_interval (`float`): Seconds the CLI is told to wait between polls.
        waiting_starts (`int`): Most starts that wait for their turn.
        start_wait (`float`): Seconds a start waits for its turn.
    """

    def __init__(
        self,
        database: Database,
        sessions: SessionPolicy,
        *,
        poll_interval: float = CLI_POLL_INTERVAL,
        waiting_starts: int = MAX_WAITING_STARTS,
        start_wait: float = START_WAIT,
    ):
        self.store = CLILoginStore(database)
        self.sessions = sessions
        self.poll_interval = poll_interval
        # Starts are serialized in the database anyway. Taking turns here first means
        # that only one of them holds a database connection while the others wait.
        self._turns = _Turns(waiting_starts, start_wait)

    def start(self, *, scope: object = None, client_name: object = None) -> CLISignInStart:
        """
        Stores a pending CLI sign-in. One start runs at a time in a process.

        Raises:
            [`auth.CLISignInError`]: `invalid_scope`, or `busy` when too many starts
                are waiting or this one waited too long.
        """
        canonical = normalize_scope(scope)
        name = clean_client_name(client_name)
        with self._turns.take() as mine:
            started = self._store(canonical, name) if mine else None
        if started is None:
            logger.warning("CLI sign-in not started reason=busy")
            signals.emit("cli_start", outcome="busy")
            raise CLISignInError("busy", 503, "Too many sign-ins are in progress. Try again later.")
        return started

    def _store(self, scope: str, client_name: str) -> CLISignInStart | None:
        """Stores the sign-in under fresh codes; `None` when it could not be stored."""
        device_code = secrets.token_urlsafe(32)
        for _ in range(5):
            user_code = new_user_code()
            try:
                request = self.store.create(
                    device_code_hash=hash_token(device_code),
                    user_code_hash=hash_token(normalize_user_code(user_code) or ""),
                    scope=scope,
                    client_name=client_name,
                    ttl_seconds=CLI_LOGIN_TTL,
                    max_pending=MAX_PENDING_CLI_LOGINS,
                )
            except UserCodeCollisionError:
                continue
            except TooManyPendingCLILoginsError:
                return None
            return CLISignInStart(device_code=device_code, user_code=user_code, request=request)
        return None

    def find(self, user_code: str | None) -> CLILoginRequest | None:
        """Returns the pending request for a user code as typed, or `None`."""
        code = normalize_user_code(user_code)
        return self.store.find_pending(hash_token(code)) if code else None

    def decide(
        self, request: CLILoginRequest, *, approve: bool, user_id, session_id
    ) -> CLILoginRequest | None:
        """
        Approves or denies a request; `None` when it is no longer pending.

        Raises:
            [`db.DecidingSessionNotActiveError`]: If the browser session making the
                decision has ended since it was authenticated, or the User is
                disabled. Nothing is changed.
        """
        try:
            return self.store.decide(
                request.id, approve=approve, user_id=user_id, session_id=session_id
            )
        except UserNotActiveError:
            raise DecidingSessionNotActiveError("The User is disabled") from None

    def redeem(self, device_code: object) -> CLITokens:
        """Answers a poll; [`auth.CLITokens.poll`] says whether a session was issued."""
        refresh, access = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        code_hash = hash_token(device_code) if isinstance(device_code, str) else b""
        poll = self.store.redeem(
            code_hash,
            refresh_hash=hash_token(refresh),
            access_hash=hash_token(access),
            # Some slack: network delays can bring two polls a little closer together.
            poll_interval=self.poll_interval * 0.8,
            refresh_ttl=self.sessions.refresh_ttl,
            access_ttl=self.sessions.access_token_ttl,
            max_lifetime=self.sessions.max_lifetime,
        )
        return CLITokens(poll=poll, access_token=access, refresh_token=refresh)


class SignInCleaner:
    """
    Deletes expired sign-ins on a daemon thread, whether or not new ones start.

    Args:
        database ([`db.Database`]): Open database.
        interval (`float`, *optional*): Seconds between two passes.
    """

    def __init__(self, database: Database, *, interval: float = CLEAN_UP_INTERVAL):
        self.database = database
        self.interval = interval
        self.requests = CLILoginStore(database)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="nest-sign-in-cleanup", daemon=True)

    def run_once(self) -> int:
        """Deletes what has expired; returns how many rows."""
        return self.requests.delete_expired() + delete_expired_login_flows(self.database)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                deleted = self.run_once()
            except Exception:
                # The thread must outlive a pass that failed; the next one tries again.
                logger.exception("Sign-in clean-up failed")
                continue
            if deleted:
                logger.info("Expired sign-ins deleted rows=%s", deleted)

    def start(self) -> SignInCleaner:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=10)


def expires_in(moment: datetime, now: datetime) -> int:
    """Whole seconds from `now` until `moment`, at least 0."""
    return max(0, int((moment - now).total_seconds()))
