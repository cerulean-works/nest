"""SDK poll pacing (#462): jitter, rate-limit backoff, and 20 executions under 60 calls a minute."""

from __future__ import annotations

import heapq
import math
import random
from typing import cast
from unittest import mock

import grpc
import pytest

from nest import execution as execution_module
from nest.client import _refusal
from nest.polling import (
    BACKOFF_CAP,
    JITTER,
    MAX_REFUSALS,
    MAX_RETRY_AFTER,
    Pacer,
    is_rate_limited,
    retry_after,
)
from nest.rpc_guard import TokenBuckets


class _Limited(grpc.RpcError):
    def __init__(self, wait: float = 1.0, kind: str | None = "rate_limited"):
        self._wait, self._kind = wait, kind

    def code(self):
        return grpc.StatusCode.RESOURCE_EXHAUSTED

    def details(self):
        return "rate limit exceeded"

    def trailing_metadata(self):
        meta = [("retry-after", str(max(1, round(self._wait))))]
        return ((("nest-error-kind", self._kind),) if self._kind else ()) + tuple(meta)


def test_jitter_stays_within_bounds_and_spreads_pollers():
    pacer = Pacer()
    pauses = [pacer.after_poll(10.0) for _ in range(200)]
    assert all(10 * (1 - JITTER) <= p <= 10 * (1 + JITTER) for p in pauses)
    assert len({round(p, 3) for p in pauses}) > 100
    assert Pacer(rng=lambda: 0.0).jittered(10) == pytest.approx(8.0)
    assert Pacer(rng=lambda: 1.0).jittered(10) == pytest.approx(12.0)


def test_backoff_grows_exponentially_with_jitter_and_honors_retry_after():
    pacer = Pacer(rng=lambda: 1.0)  # top of every jitter range
    pauses = [pacer.after_refusal(_Limited(1.0)) for _ in range(MAX_REFUSALS)]
    assert pauses[:5] == [2.0, 4.0, 8.0, 16.0, 32.0]
    assert pauses[-1] == BACKOFF_CAP
    low = Pacer(rng=lambda: 0.0)  # bottom: half the ceiling
    assert low.after_refusal(_Limited(1.0)) == 1.0
    assert low.after_refusal(_Limited(1.0)) == 2.0
    assert Pacer(rng=lambda: 0.0).after_refusal(_Limited(45.0)) == 45.0


def test_backoff_is_bounded_and_a_answered_poll_resets_it():
    pacer = Pacer()
    for _ in range(MAX_REFUSALS):
        assert pacer.after_refusal(_Limited()) is not None
    assert pacer.after_refusal(_Limited()) is None
    pacer = Pacer()
    for _ in range(MAX_REFUSALS):
        pacer.after_refusal(_Limited())
    pacer.after_poll(5.0)
    assert pacer.after_refusal(_Limited()) is not None


def test_only_the_rate_limited_kind_is_retried():
    assert is_rate_limited(_Limited())
    assert not is_rate_limited(_Limited(kind=None))  # e.g. the concurrent-RPC cap
    assert not is_rate_limited(_Limited(kind="origin_not_allowed"))
    assert not is_rate_limited(RuntimeError("x"))
    assert retry_after(_Limited(7.0)) == 7.0
    assert retry_after(RuntimeError("x")) == 0.0


def test_retry_after_is_clamped_and_non_finite_values_are_ignored():
    class _Raw(_Limited):
        def __init__(self, raw):
            super().__init__()
            self.raw = raw

        def trailing_metadata(self):
            return (("nest-error-kind", "rate_limited"), ("retry-after", self.raw))

    for huge in ("86400", "301", "9" * 400, "1e308", "1e999", "inf", "nan", "Infinity"):
        assert retry_after(_Raw(huge)) == math.inf, huge
        # Never an early retry and never a sleep: the refusal is raised.
        assert Pacer().after_refusal(_Raw(huge)) is None, huge
    for none in ("-5", "-inf", "soon", ""):
        assert retry_after(_Raw(none)) == 0.0, none
        assert Pacer().after_refusal(_Raw(none)) is not None, none
    assert retry_after(_Raw("300")) == MAX_RETRY_AFTER
    pause = Pacer().after_refusal(_Raw("300"))
    assert pause is not None and MAX_RETRY_AFTER <= pause <= MAX_RETRY_AFTER * 1.5


def test_wait_raises_instead_of_retrying_sooner_than_an_over_cap_hint(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(execution_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(execution_module.time, "sleep", clock.sleep)
    calls = []

    class _Far(_Limited):
        def trailing_metadata(self):
            return (("nest-error-kind", "rate_limited"), ("retry-after", "86400"))

    def status(self):
        calls.append(clock.now)
        raise _Far()

    monkeypatch.setattr(execution_module.Execution, "status", status)
    with pytest.raises(_Far):
        execution_module.Execution("a" * 32).wait()
    assert calls == [0.0] and clock.slept == []  # one request, no premature retry


def test_retry_after_floor_gets_non_negative_jitter_and_never_retries_early():
    """Waiters refused together with a dominating floor come back at different times."""
    rng = random.Random(7)
    retries = []
    for _ in range(30):
        pacer = Pacer(rng=rng.random)
        run = [p for _ in range(MAX_REFUSALS) if (p := pacer.after_refusal(_Limited(60.0)))]
        assert len(run) == MAX_REFUSALS
        assert all(60.0 <= p <= 90.0 for p in run)  # floor .. floor + 50%
        assert pacer.after_refusal(_Limited(60.0)) is None  # still bounded
        retries.append(run[0])
    assert len({round(p, 3) for p in retries}) == 30
    assert max(retries) - min(retries) > 10


def test_the_sdk_refusal_wrapper_is_recognised():
    wrapped = _refusal(cast(grpc.Call, _Limited(3.0)), grpc.StatusCode.RESOURCE_EXHAUSTED)
    assert is_rate_limited(wrapped)
    assert retry_after(wrapped) == 3.0


class _Clock:
    """Virtual time for `Execution.wait`: `sleep` advances it."""

    def __init__(self):
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def _status(state):
    return mock.Mock(terminal=state in ("SUCCEEDED", "FAILED"), state=state)


def test_wait_retries_a_rate_limited_read_instead_of_ending(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(execution_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(execution_module.time, "sleep", clock.sleep)
    answers = [_Limited(), _Limited(), _status("RUNNING"), _Limited(), _status("SUCCEEDED")]

    def status(self):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(execution_module.Execution, "status", status)
    done = execution_module.Execution("a" * 32).wait()
    assert done.state == "SUCCEEDED" and not answers
    assert len(clock.slept) == 4 and all(p > 0 for p in clock.slept)


def test_wait_gives_up_after_bounded_refusals_and_raises_the_refusal(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(execution_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(execution_module.time, "sleep", clock.sleep)
    calls = []

    def status(self):
        calls.append(1)
        raise _Limited()

    monkeypatch.setattr(execution_module.Execution, "status", status)
    with pytest.raises(_Limited):
        execution_module.Execution("a" * 32).wait()
    assert len(calls) == MAX_REFUSALS + 1


def test_wait_does_not_retry_other_errors(monkeypatch):
    monkeypatch.setattr(
        execution_module.Execution, "status", mock.Mock(side_effect=_Limited(kind=None))
    )
    with pytest.raises(_Limited):
        execution_module.Execution("a" * 32).wait()


def _simulate(watchers: int, limit: int, burst: int | None, seed: int):
    """
    `watchers` pollers, each mirroring `Execution.wait` (5 s first pause growing by
    1.5x to 30 s) with a real [`TokenBuckets`] in front, on a virtual clock. Each
    execution finishes at a different time. Returns (finished-at, gave-up, calls).
    """
    rng = random.Random(seed)
    now = [0.0]
    buckets = TokenBuckets(limit, burst=burst, clock=lambda: now[0])
    finish = {i: 40.0 + 12.0 * i for i in range(watchers)}
    pacers = [Pacer(rng=rng.random) for _ in range(watchers)]
    intervals = [5.0] * watchers
    queue = [(0.0, i) for i in range(watchers)]  # all start at the same instant
    heapq.heapify(queue)
    observed: dict[int, float] = {}
    gave_up: list[int] = []
    calls = 0
    while queue:
        now[0], i = heapq.heappop(queue)
        calls += 1
        wait = buckets.allow("user")
        if wait is not None:
            pause = pacers[i].after_refusal(_Limited(wait))
            if pause is None:
                gave_up.append(i)
                continue
            heapq.heappush(queue, (now[0] + pause, i))
            continue
        if now[0] >= finish[i]:
            observed[i] = now[0]
            continue
        pause = pacers[i].after_poll(intervals[i])
        intervals[i] = min(intervals[i] * 1.5, 30.0)
        heapq.heappush(queue, (now[0] + pause, i))
    return observed, gave_up, calls, finish


@pytest.mark.parametrize("seed", range(10))
def test_twenty_executions_under_60_a_minute_lose_no_progress(seed):
    observed, gave_up, _calls, finish = _simulate(20, limit=60, burst=None, seed=seed)
    assert not gave_up
    assert sorted(observed) == list(range(20))
    # Each completion is seen within a bounded lag of finishing.
    assert max(observed[i] - finish[i] for i in observed) < 120


def test_without_jitter_or_backoff_the_same_pollers_lose_progress():
    """The pre-#462 behaviour, for contrast: a refusal ends the poll."""
    now = [0.0]
    buckets = TokenBuckets(60, clock=lambda: now[0])
    refused = sum(buckets.allow("user") is not None for _ in range(20))  # back to back
    assert refused == 14  # the 6-token burst serves 6 of 20


def test_result_retries_the_read_after_a_terminal_poll_used_the_last_token(monkeypatch):
    """With burst=1 the terminal GetExecution consumes the only token; the result read waits."""
    clock = _Clock()
    monkeypatch.setattr(execution_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(execution_module.time, "sleep", clock.sleep)
    buckets = TokenBuckets(60, burst=1, clock=clock.monotonic)
    reads = []

    def status(self):
        assert buckets.allow("user") is None  # the terminal poll takes the token
        return mock.Mock(terminal=True, state="SUCCEEDED", error_kind="")

    def connected(config, call, **kwargs):
        wait = buckets.allow("user")
        reads.append(clock.now)
        if wait is not None:
            raise _Limited(wait)
        return mock.Mock(result=b"42")

    monkeypatch.setattr(execution_module.Execution, "status", status)
    monkeypatch.setattr(execution_module, "_connected", connected)
    monkeypatch.setattr(execution_module, "load_client_config", mock.Mock())
    monkeypatch.setattr(execution_module, "_decode_remote_result", lambda raw: raw)
    assert execution_module.Execution("a" * 32).result() == b"42"
    assert len(reads) >= 2 and reads[-1] >= 1.0  # waited for a token, no early retry


def test_result_does_not_retry_other_refusals_or_past_the_deadline(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(execution_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(execution_module.time, "sleep", clock.sleep)
    monkeypatch.setattr(
        execution_module.Execution,
        "wait",
        lambda self, timeout=None, poll_interval=5.0: mock.Mock(
            terminal=True, state="SUCCEEDED", error_kind=""
        ),
    )
    monkeypatch.setattr(execution_module, "load_client_config", mock.Mock())
    calls = []

    def capped(config, call, **kwargs):
        calls.append(1)
        raise _Limited(kind=None)  # the concurrent-RPC cap

    monkeypatch.setattr(execution_module, "_connected", capped)
    with pytest.raises(_Limited):
        execution_module.Execution("a" * 32).result()
    assert len(calls) == 1

    calls.clear()
    monkeypatch.setattr(
        execution_module,
        "_connected",
        lambda *a, **k: calls.append(1) or (_ for _ in ()).throw(_Limited(30.0)),
    )
    with pytest.raises(_Limited):
        execution_module.Execution("a" * 32).result(timeout=5.0)
    assert len(calls) == 1 and clock.slept == []  # the backoff would pass the deadline
