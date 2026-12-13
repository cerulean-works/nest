"""#365: an empty `error_message` never leaves a dangling colon or claims it was withheld."""

from __future__ import annotations

from nest.cli import error_text
from nest.execution import NO_MESSAGE_SHOWN


def test_a_visible_message_follows_the_kind():
    assert error_text("remote_application_error", "boom") == "remote_application_error: boom"


def test_an_empty_message_is_noted_without_a_colon_or_a_claim_it_was_withheld():
    # A withheld message and a failure that never had one (Slurm TIMEOUT) look alike.
    for empty in (None, ""):
        text = error_text("slurm_job_failed", empty)
        assert text == f"slurm_job_failed ({NO_MESSAGE_SHOWN})"
        assert not text.endswith(":")
    assert "none was recorded" in NO_MESSAGE_SHOWN
    assert "submitter and Project admins" in NO_MESSAGE_SHOWN
