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
        last pass stopped.

        Returns:
            `tuple[int, bool]`: How many sessions were deleted, and whether more
            may be waiting: an ended login a batch left, or a pass that deleted
            sessions and stopped at its limit.
        """
        deleted, pending = 0, False
        for _ in range(self.batches):
            result = self.sessions.clean_up(after=self._after)
            deleted += result.deleted
            pending = result.pending
            self._after = result.after
            if result.after is None:
                return deleted, pending
        return deleted, pending or deleted > 0

    def _run(self) -> None:
        while not self._stop.wait(self._wait):
            try:
                deleted, more = self.run_once()
            except DatabaseError as exc:
                logger.error("Session clean-up pass failed: %s", exc)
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
