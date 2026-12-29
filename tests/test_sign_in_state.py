"""The signed OAuth `state` of a browser sign-in. No database, no listener."""

import base64
import hashlib
import hmac
import threading

import pytest

from nest.auth import SignInStates
from nest.auth import sign_in_state as module

SECRET = "a-client-secret"
NOW = 1_800_000_000.0


class Clock:
    def __init__(self, now: float = NOW):
        self.now = now

    def __call__(self) -> float:
        return self.now


def states(clock: Clock | None = None, *, secret: str = SECRET, max_used: int = 100):
    return SignInStates(lambda: secret, ttl=600, skew=60, max_used=max_used, clock=clock or Clock())


def raw(state: str) -> bytearray:
    return bytearray(base64.urlsafe_b64decode(state + "=" * (-len(state) % 4)))


def text(data: bytes | bytearray) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def test_the_browser_that_started_redeems_it_once():
    own = states()
    state = own.issue("cookie")
    assert own.redeem(state, "cookie") == "ok"
    assert own.redeem(state, "cookie") == "unknown"
    assert own.redeem(own.issue("cookie-2"), "cookie-2") == "ok"


def test_every_replica_accepts_it():
    assert states().redeem(states().issue("cookie"), "cookie") == "ok"


def test_it_needs_the_same_client_secret():
    assert states(secret="another").redeem(states().issue("cookie"), "cookie") == "unknown"


def test_the_key_has_a_label_of_its_own():
    state = raw(states().issue("cookie"))
    claim, tag = bytes(state[:21]), bytes(state[21:])
    key = hmac.digest(SECRET.encode(), b"nest google sign-in state v1", "sha256")
    assert tag == hmac.digest(key, claim, "sha256")
    assert tag != hmac.digest(SECRET.encode(), claim, "sha256")


@pytest.mark.parametrize("byte", [0, 4, 5, 20, 21, 52], ids=str)
def test_no_part_of_it_can_be_changed(byte):
    own = states()
    changed = raw(own.issue("cookie"))
    changed[byte] ^= 1
    assert own.redeem(text(changed), "cookie") == "unknown"


def test_a_digest_of_another_cookie_needs_a_new_tag():
    own = states()
    changed = raw(own.issue("cookie"))
    changed[5:21] = hashlib.sha256(b"other").digest()[:16]
    assert own.redeem(text(changed), "other") == "unknown"


@pytest.mark.parametrize("cookie", ["other", "", None])
def test_another_browser_cannot_redeem_it_and_uses_it_up(cookie):
    own = states()
    state = own.issue("cookie")
    assert own.redeem(state, cookie) == "unknown"
    assert own.redeem(state, "cookie") == "unknown"


def test_it_expires_after_ten_minutes():
    clock = Clock()
    own = states(clock)
    first, second = own.issue("first"), own.issue("second")
    clock.now = NOW + 599
    assert own.redeem(first, "first") == "ok"
    clock.now = NOW + 600
    assert own.redeem(second, "second") == "expired"
    assert own.redeem(second, "other") == "unknown"


def test_a_time_to_come_is_refused_beyond_the_clock_difference():
    ahead = states(Clock(NOW + 61))
    assert states().redeem(ahead.issue("cookie"), "cookie") == "unknown"
    ahead = states(Clock(NOW + 60))
    assert states().redeem(ahead.issue("cookie"), "cookie") == "ok"


@pytest.mark.parametrize(
    "state", ["", "x", "é", "A" * 43, "A" * 71, "A" * 71 + "\n", "A" * 5000], ids=repr
)
def test_anything_else_is_unknown(state):
    assert states().redeem(state, "cookie") == "unknown"


def test_another_spelling_of_a_used_state_is_still_used():
    own = states()
    state = own.issue("cookie")
    assert own.redeem(state, "cookie") == "ok"
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    spellings = [state[:-1] + last for last in alphabet if raw(state[:-1] + last) == raw(state)]
    assert len(spellings) > 1
    for spelling in spellings:
        assert own.redeem(spelling, "cookie") == "unknown"
    assert own.redeem(state + "=", "cookie") == "unknown"


def test_used_states_are_dropped_after_ten_minutes():
    clock = Clock()
    own = states(clock)
    for n in range(5):
        assert own.redeem(own.issue(f"cookie-{n}"), f"cookie-{n}") == "ok"
    clock.now = NOW + 599
    own.redeem(own.issue("later"), "later")
    assert len(own) == 6
    clock.now = NOW + 600
    own.redeem(own.issue("last"), "last")
    assert len(own) == 2


def test_the_number_of_used_states_is_bounded():
    own = states(max_used=3)
    issued = [own.issue(f"cookie-{n}") for n in range(5)]
    for n, state in enumerate(issued):
        assert own.redeem(state, f"cookie-{n}") == "ok"
        assert len(own) <= 3
    # The newest ones are still known.
    for n in (2, 3, 4):
        assert own.redeem(issued[n], f"cookie-{n}") == "unknown"
    assert module.MAX_USED_STATES == 50_000


def test_one_of_several_callbacks_at_once_redeems_it():
    own = states()
    state = own.issue("cookie")
    barrier, results = threading.Barrier(8), []

    def redeem():
        barrier.wait()
        results.append(own.redeem(state, "cookie"))

    threads = [threading.Thread(target=redeem) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted(results) == ["ok"] + ["unknown"] * 7


def test_both_comparisons_take_constant_time(monkeypatch):
    compared = []

    def compare(a, b):
        compared.append(len(a))
        return hmac_compare(a, b)

    hmac_compare = hmac.compare_digest
    monkeypatch.setattr(module.hmac, "compare_digest", compare)
    own = states()
    assert own.redeem(own.issue("cookie"), "cookie") == "ok"
    assert compared == [32, 16]
