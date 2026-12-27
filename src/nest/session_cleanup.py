"""Clean-up of the sessions of ended logins (#508).

Every refresh of a login adds a `user_sessions` row, and rows were never deleted.
With `NEST_AUTH_SESSION_CLEANUP_INTERVAL` set, one daemon thread per Controller
([`session_cleanup.SessionCleaner`]) deletes the sessions of the logins that have
ended: none of their sessions can be refreshed any more, because every one of
them is revoked or has expired. A login that can still be refreshed keeps every
session, so a refresh secret that was rotated away is still detected as reused.

Each batch ([`db.SessionStore.clean_up`]) is one short transaction that looks at
at most 128 logins, reads the sessions only of the logins it deletes (at most
1,000, unless one login alone has more) and locks each login as a refresh or a
sign-out does, so a sign-in never waits for more than one batch. A pass is at
most [`session_cleanup.BATCHES_PER_PASS`] batches and goes on where the last
stopped, so it never starts over at the first login, whatever the table holds.
While sessions may still be waiting, the next pass starts after
[`session_cleanup.BACKLOG_PAUSE`] seconds, so the first one on a deployment with
many ended logins does not take long; otherwise it starts after the interval.

A batch that fails, for example on a login too large for a statement timeout, is
rolled back as a whole and its error is logged. The walk goes past the first
login of that batch and goes on, so the logins behind it are served, and that
login is tried again when the walk comes back to it.
"""

from __future__ import annotations

import threading
from uuid import UUID

from ._logging import get_logger
from .db.connection import Database, DatabaseError
from .db.sessions import SessionStore

__all__ = ["BACKLOG_PAUSE", "BATCHES_PER_PASS", "SessionCleaner"]

logger = get_logger("nest.session_cleanup")

BATCHES_PER_PASS = 20
"""Most clean-up batches one pass runs."""
BACKLOG_PAUSE = 1.0
"""Seconds before the next pass while the last one still found ended logins."""


class SessionCleaner:
    """
    Deletes the sessions of ended logins on a daemon thread. See the module
    documentation.

    Args:
        database ([`db.Database`]): Open database.
        interval (`float`): Seconds between passes.
        batches (`int`, *optional*): Most batches one pass runs.
    """

    def __init__(self, database: Database, *, interval: float, batches: int = BATCHES_PER_PASS):
        if interval <= 0:
            raise ValueError("interval must be positive")
        if batches < 1:
            raise ValueError("batches must be positive")
        self.database = database
        self.interval = interval
        self.batches = batches
        self.sessions = SessionStore(database)
        self._after: UUID | None = None
        self._wait = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="nest-session-cleanup", daemon=True)

    def run_once(self) -> tuple[int, bool]:
        """
        Runs one pass of at most `batches` clean-up batches, going on where the
        last pass stopped. A batch that fails is logged, and the pass goes on
        past the first login of that batch.

        Returns:
            `tuple[int, bool]`: How many sessions were deleted, and whether more
            may be waiting: an ended login a batch left, or a pass that deleted
            sessions and stopped at its limit. A login whose batch failed is not
            one: the next pass tries it again when the walk comes back to it.

        Raises:
            `DatabaseError`: When the first login after a failed batch could not be
                found; the pass stops there and is tried again after the interval.
        """
        deleted, failed, pending = 0, 0, False
        for _ in range(self.batches):
            try:
                result = self.sessions.clean_up(after=self._after)
            except DatabaseError as exc:
                # A batch that fails every time must not hold back the logins
                # behind it: the walk goes past the first login of that batch,
                # which the next sweep of the table tries again. The batch is one
                # transaction, so it deleted nothing.
                following = self.sessions.next_login(self._after)
                failed += 1
                if failed == 1:
                    logger.error("Session clean-up batch failed: %s", exc)
                if following is None:
                    break  # past the last login: the next pass starts at the first
                self._after = following
                continue
            deleted += result.deleted
            pending = result.pending
            self._after = result.after
            if result.after is None:
                # The last login: what a batch left undeleted is a backlog, deleted
                # sessions alone are not.
                return deleted, pending
        if failed > 1:
            logger.error("Session clean-up: %s batches failed in one pass", failed)
        return deleted, pending or deleted > 0

    def _run(self) -> None:
        while not self._stop.wait(self._wait):
            try:
                deleted, more = self.run_once()
            except Exception:
                # The thread must outlive one bad pass, whatever raised in it: the
                # pass is logged and the next one starts after the interval.
                logger.exception("Session clean-up pass failed")
                self._wait = self.interval
                continue
            if deleted:
                logger.info("Sessions of ended logins deleted sessions=%s", deleted)
            self._wait = BACKLOG_PAUSE if more else self.interval

    def start(self) -> SessionCleaner:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
