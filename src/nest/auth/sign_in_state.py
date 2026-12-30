"""
The OAuth `state` of a browser sign-in, signed by the Controller.

A `state` carries its start time, a digest of the browser's sign-in cookie secret
and an HMAC-SHA256 tag over both, so a sign-in needs no row in the database between
the redirect to the provider and the callback. The key is derived from the
provider's client secret under a label of its own: every replica of a deployment
has the same key, and there is no other setting to keep.

A `state` works at most once in one Controller process, which remembers the ones it
has seen until they expire. Another replica, or the same one after a restart, does
not know them; the provider accepts an authorization code only once, wherever the
callback arrives.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Literal

__all__ = ["MAX_USED_STATES", "SignInStates"]

MAX_USED_STATES = 50_000
"""Most used states one process remembers; above it the oldest one is forgotten."""

_KEY_LABEL = b"nest google sign-in state v1"
_TIME_BYTES = 5
_DIGEST_BYTES = 16
_CLAIM_BYTES = _TIME_BYTES + _DIGEST_BYTES
_STATE_BYTES = _CLAIM_BYTES + hashlib.sha256().digest_size


def _digest(binding: str) -> bytes:
    return hashlib.sha256(binding.encode()).digest()[:_DIGEST_BYTES]


class SignInStates:
    """
    Issues and redeems sign-in states.

    Args:
        secret (`Callable[[], str]`): Returns the current client secret, never empty.
            A `state` issued before the secret changed is unknown afterwards.
        ttl (`float`): Seconds a `state` is usable.
        skew (`float`): Seconds another replica's clock may be ahead of this one's.
        max_used (`int`, *optional*): Most used states to remember.
        clock (`Callable[[], float]`, *optional*): Unix time, for tests.
    """

    def __init__(
        self,
        secret: Callable[[], str],
        *,
        ttl: float,
        skew: float,
        max_used: int = MAX_USED_STATES,
        clock: Callable[[], float] = time.time,
    ):
        self._secret = secret
        self.ttl = ttl
        self.skew = skew
        self.max_used = max_used
        self.clock = clock
        # Claim -> when the state expires.
        self._used: OrderedDict[bytes, float] = OrderedDict()
        self._lock = threading.Lock()

    def _tag(self, claim: bytes) -> bytes:
        key = hmac.digest(self._secret().encode(), _KEY_LABEL, "sha256")
        return hmac.digest(key, claim, "sha256")

    def issue(self, binding: str) -> str:
        """Returns a new `state` for the browser whose sign-in cookie secret is `binding`."""
        claim = int(self.clock()).to_bytes(_TIME_BYTES, "big") + _digest(binding)
        return base64.urlsafe_b64encode(claim + self._tag(claim)).rstrip(b"=").decode()

    def redeem(self, state: str, binding: str | None) -> Literal["ok", "unknown", "expired"]:
        """
        Uses up `state` for the browser that presents the cookie secret `binding`.

        A `state` this Controller issued is used up whichever browser brings it.

        Returns:
            `str`: `ok`; `expired` for this browser's own `state` after its time; or
            `unknown` for anything else: not issued here, used before, from a time
            to come, or another browser's.
        """
        try:
            raw = base64.b64decode(state + "=" * (-len(state) % 4), altchars=b"-_", validate=True)
        except ValueError:
            return "unknown"
        claim, tag = raw[:_CLAIM_BYTES], raw[_CLAIM_BYTES:]
        if len(raw) != _STATE_BYTES or not hmac.compare_digest(tag, self._tag(claim)):
            return "unknown"
        started = int.from_bytes(claim[:_TIME_BYTES], "big")
        now = self.clock()
        if started > now + self.skew:
            return "unknown"
        expires = started + self.ttl
        expired = now >= expires
        if not expired and not self._use(claim, expires, now):
            return "unknown"
        if not binding or not hmac.compare_digest(claim[_TIME_BYTES:], _digest(binding)):
            return "unknown"
        return "expired" if expired else "ok"

    def _use(self, claim: bytes, expires: float, now: float) -> bool:
        """Records the first use of a claim; `False` when it was used before."""
        with self._lock:
            while self._used and next(iter(self._used.values())) <= now:
                self._used.popitem(last=False)
            if claim in self._used:
                return False
            if len(self._used) >= self.max_used:
                self._used.popitem(last=False)
            self._used[claim] = expires
            return True

    def __len__(self) -> int:
        """How many used states are remembered."""
        with self._lock:
            return len(self._used)
