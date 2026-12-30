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
    # Google sign-in callback (browser, Console and the first half of `nest login`), and a
    # start that was refused.
    "sign_in": {"outcome": ("ok", "failed"), "reason": SIGN_IN_REASONS},
    # A `nest login` that could not start at once: `replaced` when the oldest waiting
    # one made room for it, `busy` when it was refused.
    "cli_start": {"outcome": ("replaced", "busy")},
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
    # The run archive (#431 Phase 2): an attempt `archived`, a try that will be
    # retried (`retry`), one that stopped retrying (`failed`), or one refused for
    # its logs' provenance (`refused`).
    "archive": {"outcome": ("archived", "retry", "failed", "refused")},
    # The verified sweep: an attempt's cluster copies deleted (`swept`), refused
    # for good on a mismatch (`refused`), or a try left due (`retry`).
    "sweep": {"outcome": ("swept", "refused", "retry")},
    # input.pkl of a final attempt: deleted, already gone (`missing`), refused for
    # good because it was not a plain file in the attempt's directory (`refused`),
    # or a try that failed and stays due (`retry`).
    "input_delete": {"outcome": ("deleted", "missing", "refused", "retry")},
    # Environment GC: an environment removed, a stale runtime of one removed, one of
    # them moved away and not put back (`stranded`), or a pass that failed before it
    # finished (`failed`).
    "env_gc": {"outcome": ("removed", "runtime_removed", "stranded", "failed")},
    # The wheel store's cleanup, one line per pass and outcome: it `removed` something,
    # `put_back` files that a run needed again, `kept` files aside that it could neither
    # delete nor put back, or `failed` before it finished.
    "wheel_store_gc": {"outcome": ("removed", "put_back", "kept", "failed")},
    # A disk check of the served Platform's work file systems: the fullest one's
    # level against NEST_DISK_HIGH_PERCENT and NEST_DISK_CRITICAL_PERCENT, or
    # `unknown` when the login node did not answer.
    "disk": {"level": ("ok", "high", "critical", "unknown")},
    # The batched observation of live attempts' Slurm states (#462): one line per
    # Slurm command it ran. A `_failed` command could not be run or Slurm refused
    # it, so every attempt it alone could see was left as it was.
    "slurm_command": {"command": ("squeue", "squeue_failed", "sacct", "sacct_failed")},
    # The same pass, one line per pass that asked Slurm: `observed` is how many
    # attempts Slurm reported a state for (none, 1 to 9, 10 or more) and `changed`
    # how many of them that moved (`some`: one or more). A `failed` pass had a
    # command that failed or an answer it could not apply.
    "observe": {
        "outcome": ("ok", "failed"),
        "observed": ("none", "few", "many"),
        "changed": ("none", "some"),
    },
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
