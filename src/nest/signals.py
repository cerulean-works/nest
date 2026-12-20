"""
Bounded operational signals for the hosted pilot monitor (#114).

Each signal is one INFO line from the `nest.signal` logger:

    signal sign_in outcome=failed reason=exchange_failed

Every value comes from the fixed vocabularies in [`signals.SIGNALS`]; anything else
is written as `other`. The signal's fields never hold a token, code, address,
email, or User, Project, request or execution ID, so `scripts/nest-monitor.py
controller` can count the lines and use the values as metric labels. The log
format's own `request_id=` prefix is on every line; the monitor drops it. The
vocabularies are copied in that script, which runs without Nest installed;
`tests/test_monitoring.py` checks that the two copies match.

`configure_logging` keeps this logger at INFO whatever `NEST_LOG_LEVEL` is, so a
deployment logging only warnings still counts successes as well as failures.
"""

from __future__ import annotations

from ._logging import get_logger

LOGGER_NAME = "nest.signal"

OTHER = "other"

SIGN_IN_REASONS = (
    "none",
    "provider_denied",
    "invalid_state",
    "expired",
    "busy",
    "exchange_failed",
    "provider_unavailable",
    "invalid_token",
    "unverified_email",
    "user_disabled",
    "user_deleted",
)
"""`none` for a sign-in that succeeded, else an [`auth.SIGN_IN_ERRORS`] reason."""

SIGNALS: dict[str, dict[str, tuple[str, ...]]] = {
    # Google sign-in callback (browser, Console and the first half of `nest login`).
    "sign_in": {"outcome": ("ok", "failed"), "reason": SIGN_IN_REASONS},
    # The approval page that finishes `nest login`. `denied` is the User's choice.
    "cli_approval": {
        "outcome": ("approved", "denied", "failed"),
        "reason": (
            "none",
            "not_signed_in",
            "unknown_code",
            "csrf",
            "session_ended",
            "not_waiting",
        ),
    },
    # The hosted pilot approval check behind the Console's Connect page.
    # `unavailable`: the database could not say, so the pilot was not offered.
    "pilot_approval": {"result": ("approved", "not_approved", "unavailable")},
    # An execution attempt reaching a final status. `cause` for a failure:
    # `application` (the remote function raised), `environment_build` (the attempt's
    # recorded environment build failed; see env_build for whose side) or `platform`
    # (anything else: Slurm, the worker, the Controller, a timeout).
    "remote_call": {
        "outcome": ("succeeded", "failed", "cancelled"),
        "cause": ("none", "application", "environment_build", "platform"),
    },
    # An environment build's recorded final state. `side` of a failure: `operator`
    # when its recorded reason is operator-side (#427), otherwise `user`.
    "env_build": {"outcome": ("succeeded", "failed"), "side": ("none", "operator", "user")},
}
"""Each signal's fields and their values; `other` is added to every field."""

_logger = get_logger(LOGGER_NAME)
# Not `nest.signal`: the monitor counts only that logger's lines.
_failures = get_logger("nest.signals")


def line(name: str, **fields: str) -> str:
    """
    The message of signal `name`: fields in [`signals.SIGNALS`] order, each value
    replaced by `other` unless it is in that field's vocabulary.

    Raises:
        `ValueError`: If `name` or a field is not defined (a programming error).
    """
    spec = SIGNALS.get(name)
    if spec is None or set(fields) != set(spec):
        raise ValueError(f"signal {name!r} with fields {sorted(fields)}")
    values = " ".join(
        f"{key}={fields[key] if fields[key] in allowed else OTHER}" for key, allowed in spec.items()
    )
    return f"signal {name} {values}"


def emit(name: str, **fields: str) -> None:
    """
    Writes signal `name`. Never raises: a signal only observes, so a mistake in one
    must not change the outcome it describes (the callers record outcomes first).
    """
    try:
        message = line(name, **fields)
    except ValueError, TypeError:
        _failures.warning("Monitoring signal not written name=%s", name if name in SIGNALS else "?")
        return
    _logger.info("%s", message)


def remote_call_cause(status: str, error_kind: str | None, build_failed: bool) -> str:
    """The `cause` of a final attempt (see [`signals.SIGNALS`])."""
    if status != "failed":
        return "none"
    if error_kind == "remote_application_error":
        return "application"
    if build_failed:
        return "environment_build"
    return "platform"
