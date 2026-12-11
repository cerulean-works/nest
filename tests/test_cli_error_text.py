"""#365: a withheld `error_message` never leaves a dangling colon."""

from __future__ import annotations

from nest.cli import error_text
from nest.execution import MESSAGE_HIDDEN


def test_a_visible_message_follows_the_kind():
    assert error_text("remote_application_error", "boom") == "remote_application_error: boom"


def test_a_withheld_message_is_named_without_a_colon():
    for withheld in (None, ""):
        text = error_text("remote_application_error", withheld)
        assert text == (
            "remote_application_error (message hidden: visible to the submitter and Project admins)"
        )
        assert not text.endswith(":")
    assert MESSAGE_HIDDEN in text
