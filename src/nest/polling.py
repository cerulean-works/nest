"""
Pacing for the SDK's status polls (#462).

Both pollers that read `GetExecution` in a loop, a blocking call's progress line
([`progress.Progress`]) and [`execution.Execution.wait`], use [`polling.Pacer`]:

- every pause is jittered, so many executions watched by one process (or by many
  processes started together) do not poll back to back, which a Controller's
  token-bucket rate limit refuses even when the average rate is low;
- a refusal with `nest-error-kind: rate_limited` is retried after an exponential,
  jittered pause that is never shorter than the Controller's `retry-after`, up to
  [`polling.MAX_REFUSALS`] times in a row; the poll that follows a success starts
  the count again.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable

import grpc

from .errors import ERROR_KIND_METADATA

__all__ = [
    "BACKOFF_BASE",
    "BACKOFF_CAP",
    "JITTER",
    "MAX_REFUSALS",
    "MAX_RETRY_AFTER",
    "Pacer",
    "is_rate_limited",
    "retry_after",
]

JITTER = 0.2
"""A routine pause is stretched or shrunk by up to this fraction, at random."""

BACKOFF_BASE = 2.0
"""Seconds of the first pause after a `rate_limited` refusal, before jitter."""

BACKOFF_CAP = 60.0
"""Longest pause after a refusal, before the Controller's `retry-after` is applied."""

MAX_RETRY_AFTER = 300.0
"""Longest `retry-after` a poller waits out, in seconds. The Controller sends about
60 at most; a larger or non-finite hint from a proxy is not waited out, and not
retried sooner either: the refusal is raised."""

MAX_REFUSALS = 8
"""Consecutive `rate_limited` refusals after which a poller gives up."""


def _trailing(exc: BaseException) -> dict[str, str]:
    """The trailing metadata of an RPC error, from the error itself or the one it wraps."""
    for candidate in (exc, getattr(exc, "original", None)):
        trailing = getattr(candidate, "trailing_metadata", None)
        if callable(trailing):
            try:
                return {str(key): str(value) for key, value in trailing() or ()}
            except TypeError, ValueError:
                return {}
    return {}


def is_rate_limited(exc: BaseException) -> bool:
    """Whether `exc` is the Controller's `rate_limited` refusal (`RESOURCE_EXHAUSTED`)."""
    code = getattr(exc, "code", None)
    if not isinstance(exc, grpc.RpcError) or not callable(code):
        return False
    return code() == grpc.StatusCode.RESOURCE_EXHAUSTED and (
        _trailing(exc).get(ERROR_KIND_METADATA) == "rate_limited"
    )


def retry_after(exc: BaseException) -> float:
    """
    Seconds the refusal's `retry-after` asks for. `0` when it names none, a negative
    one, or one that is not a number (the backoff alone applies); `inf` when it
    asks for more than [`polling.MAX_RETRY_AFTER`] or is not finite, which a poller
    does not wait out ([`polling.Pacer.after_refusal`]).
    """
    raw = _trailing(exc).get("retry-after", "").strip()
    try:
        seconds = float(raw)
    except OverflowError:
        return math.inf
    except ValueError:
        return 0.0
    if math.isnan(seconds) or seconds > MAX_RETRY_AFTER:
        return math.inf
    return max(seconds, 0.0)


class Pacer:
    """
    The pause before a poller's next poll.

    Args:
        rng (`random.Random`, *optional*): Source of jitter, for tests.
        max_refusals (`int`): Consecutive refusals tolerated.
    """

    def __init__(
        self, rng: Callable[[], float] | None = None, max_refusals: int = MAX_REFUSALS
    ) -> None:
        self._random = rng or random.random
        self.max_refusals = max_refusals
        self.refusals = 0

    def jittered(self, seconds: float) -> float:
        """`seconds`, scaled by a random factor within `1 ± JITTER`."""
        return seconds * (1.0 - JITTER + 2.0 * JITTER * self._random())

    def after_poll(self, interval: float) -> float:
        """The pause after a poll the Controller answered: `interval`, jittered."""
        self.refusals = 0
        return self.jittered(interval)

    def after_refusal(self, exc: BaseException) -> float | None:
        """
        The pause before retrying after a `rate_limited` refusal `exc`: exponential
        in the refusals so far, jittered over its upper half. A `retry-after` is a
        floor with extra non-negative jitter of up to half of it on top, so pollers
        refused together neither retry early nor come back in lockstep. `None`
        once `max_refusals` came in a row, or at once for a `retry-after` above
        [`polling.MAX_RETRY_AFTER`] (or not finite): retrying sooner than asked
        would be early, and an unbounded sleep is never taken.
        """
        self.refusals += 1
        floor = retry_after(exc)
        if self.refusals > self.max_refusals or floor > MAX_RETRY_AFTER:
            return None
        ceiling = min(BACKOFF_BASE * 2 ** (self.refusals - 1), BACKOFF_CAP)
        pause = ceiling / 2 + self._random() * ceiling / 2
        return max(pause, floor + self._random() * floor / 2)
