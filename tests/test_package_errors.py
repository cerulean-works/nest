"""What a user is told when packages can't be provided (#435): `package_errors.py`."""

from __future__ import annotations

import ast
import re
from dataclasses import replace
from pathlib import Path

import grpc
import pytest
from test_wheel_store import _wheel

from nest import package_download, package_errors, shared_preparation
from nest.client import _REFUSAL_STATUSES
from nest.errors import INFRASTRUCTURE_ERRORS
from nest.package_errors import (
    PackageError,
    build_error,
    check_error,
    outcome_error,
    waiting_full_error,
)
from nest.shared_preparation import Check, LimitReached, Outcome
from nest.wheel_selection import _MESSAGES as SELECTION_MESSAGES
from nest.wheel_selection import Refusal

WHEEL = _wheel()
PACKAGE = f"{WHEEL.name} {WHEEL.version}"
STRANGER = "f" * 64  # A hash that isn't in the run's lock.


def _error(reason: str, *wheels: str, **fields) -> PackageError:
    outcome = Outcome("failed", reason, wheels, **fields)
    return outcome_error(outcome, (WHEEL,), download_timeout=7200)


@pytest.mark.parametrize(
    ("reason", "kind", "message"),
    [
        (
            "store_unusable",
            "package_store_unusable",
            "This Platform's package store can't be used. Contact your operator.",
        ),
        (
            "store_full",
            "package_store_full",
            "The Platform's package store is full. Ask your operator.",
        ),
        ("store_busy", "package_store_busy", "The package store is busy. Run it again."),
        (
            "wrong_size",
            "package_download_failed",
            f"The size of {PACKAGE} in uv.lock is wrong. Lock the project again.",
        ),
        (
            "too_large",
            "package_download_failed",
            f"{PACKAGE} is larger than this Platform accepts. Ask your operator.",
        ),
        (
            "no_progress",
            "package_download_failed",
            "Couldn't download packages. Run it again to continue where it stopped.",
        ),
        (
            "check_timeout",
            "package_download_failed",
            "Checking a downloaded package takes too long on this Platform. Ask your operator.",
        ),
        (
            "build_failed",
            "package_download_failed",
            "Building the shared environment failed. Run it again.",
        ),
        (
            "download_timeout",
            "package_download_timeout",
            (
                "Downloading the packages took longer than 2 hours. The downloaded files are "
                "kept: run it again to continue."
            ),
        ),
        (
            "no_answer",
            "package_download_timeout",
            (
                "The cluster didn't answer in time, so Nest couldn't prepare the packages. "
                "Nothing was submitted: try again later."
            ),
        ),
        (
            "build_wait_timeout",
            "package_download_timeout",
            (
                "The packages are ready, but this Platform is busy building other environments. "
                "Run it again."
            ),
        ),
    ],
)
def test_the_agreed_messages(reason, kind, message):
    error = _error(reason, WHEEL.sha256)
    assert (error.kind, str(error)) == (kind, message)


def _reasons() -> set[str]:
    """Every reason the two modules can end a wait with, read from their source."""
    found = set()
    for module, call, place in (
        (package_download, "DownloadFailed", 0),
        (shared_preparation, "Outcome", 1),
    ):
        for node in ast.walk(ast.parse(Path(module.__file__).read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == call:
                for argument in node.args[place : place + 1]:
                    found |= {
                        part.value
                        for part in ast.walk(argument)
                        if isinstance(part, ast.Constant) and isinstance(part.value, str)
                    }
    return found


def test_every_reason_has_its_own_message():
    reasons = _reasons()
    assert {"check_timeout", "slot_timeout", "database", "too_large"} <= reasons
    assert reasons - {"slot_timeout", "unsupported"} == set(package_errors._MESSAGES)
    messages = {str(_error(reason)) for reason in reasons - {"unsupported"}}
    assert len(messages) == len(reasons) - 1


def test_a_package_is_named_from_the_runs_own_lock_only():
    for reason in ("damaged", "wrong_size", "too_large", "refused"):
        assert PACKAGE in str(_error(reason, WHEEL.sha256))
        for unknown in ((STRANGER,), ()):
            text = str(_error(reason, *unknown))
            assert "a package" in text.lower() and STRANGER not in text
            assert WHEEL.name not in text
            assert text[0].isupper()


def test_several_packages_that_are_too_large():
    other = replace(WHEEL, name="other", version="2.0", sha256="e" * 64)
    outcome = Outcome("failed", "too_large", (other.sha256, WHEEL.sha256))
    error = outcome_error(outcome, (WHEEL, other), download_timeout=7200)
    assert str(error) == (
        f"These packages are larger than this Platform accepts: {PACKAGE}, other 2.0. "
        "Ask your operator."
    )


def test_an_unknown_reason_is_not_shown():
    error = _error("canary {packages}")
    assert (error.kind, str(error)) == ("package_download_failed", str(_error("internal")))
    for state in ("ready", "build", "lost", "closed"):
        with pytest.raises(ValueError):
            outcome_error(Outcome(state), (), download_timeout=1)


def test_a_refusal_is_the_same_before_and_after_admission():
    unsupported = Check(
        "unsupported", (Refusal("demo", "1.0", "no_wheel"), Refusal("x", None, "git"))
    )
    before, after = check_error(unsupported), _error("unsupported", check=unsupported)
    assert before is not None
    assert str(before) == (
        "Nest can't install these packages on this Platform: demo 1.0 has no usable wheel; "
        "x comes from Git."
    )
    assert (before.kind, str(before)) == (after.kind, str(after))
    assert before.kind == "unsupported_packages"

    for limit, text in (
        (LimitReached("user", 2), "You already have 2 package downloads running"),
        (LimitReached("user", 1), "You already have 1 package download running"),
        (LimitReached("platform", 4), "This Platform is already running 4 package downloads"),
    ):
        before = check_error(Check("limit", limit=limit))
        after = _error("slot_timeout", limit=limit)
        assert before is not None
        assert str(before) == f"{text}; nothing was submitted, retry shortly" == str(after)
        assert before.kind == after.kind == "limit_package_downloads"
    assert str(_error("slot_timeout")).endswith("; nothing was submitted, retry shortly")


def test_a_lock_that_could_not_be_read_has_the_selections_message():
    for reason in set(SELECTION_MESSAGES) - {"unsupported"}:
        error = check_error(Check("unsupported", (), reason))
        assert error is not None and str(error) == SELECTION_MESSAGES[reason]
    for state in ("ready", "download", "no_answer", "closed"):
        assert check_error(Check(state)) is None


@pytest.mark.parametrize(
    ("exit_code", "kind", "words"),
    [
        ((6, 0), "package_download_failed", "damaged. Run it again: Nest checks and replaces it."),
        ((7, 0), "package_store_unusable", "from its compute nodes. Contact your operator"),
        ((8, 0), "package_store_full", "package store is full. Ask your operator."),
    ],
)
def test_the_run_that_built_learns_what_its_own_build_said(exit_code, kind, words):
    error = build_error(exit_code, job_id=9, execution_id="exec-1")
    assert error is not None
    assert (error.kind, error.job_id) == (kind, 9) and words in str(error)
    assert ("exec-1" in str(error)) == (exit_code == (7, 0))


@pytest.mark.parametrize("exit_code", [None, (0, 0), (1, 0), (4, 0), (5, 0), (6, 9), (0, 6)])
def test_other_ends_of_a_build_keep_their_own_error(exit_code):
    assert build_error(exit_code, job_id=9, execution_id="exec-1") is None


def test_an_older_sdk_shows_every_message():
    """It keeps the Controller's text only for these statuses, and has no class for the
    kinds. A text never ends with `[...]`, which it would take for the reason."""
    assert set(package_errors._STATUS.values()) <= _REFUSAL_STATUSES
    assert not set(package_errors._STATUS) & set(INFRASTRUCTURE_ERRORS)
    errors = [_error(reason, WHEEL.sha256) for reason in _reasons() - {"unsupported"}]
    errors.append(waiting_full_error())
    for error in errors:
        assert error.code() is error.status is package_errors._STATUS[error.kind]
        assert not re.search(r"[\[\]{}]", str(error))
    assert waiting_full_error().kind == "limit_waiting_runs"
    # The class of one error doesn't change with another's status.
    assert PackageError("limit_waiting_runs", "x").code() is grpc.StatusCode.RESOURCE_EXHAUSTED
    assert PackageError("unsupported_packages", "x").code() is grpc.StatusCode.FAILED_PRECONDITION


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (3600, "1 hour"),
        (7200.0, "2 hours"),
        (5400, "90 minutes"),
        (60, "1 minute"),
        (61, "61 seconds"),
        (1, "1 second"),
        (0.5, "0.5 seconds"),
    ],
)
def test_the_time_limit_in_words(seconds, text):
    outcome = Outcome("failed", "download_timeout")
    assert f"longer than {text}." in str(outcome_error(outcome, (), download_timeout=seconds))
