"""CLI-level UI helpers: escaped-sequence scrubbing of the input field."""

from prompt_toolkit.buffer import Buffer

from taca_cli.cli import scrub_leaked_sequences


def _field_with(text):
    buf = Buffer()
    buf.on_text_changed += scrub_leaked_sequences
    buf.text = text  # simulates the paste/leak landing in the field
    return buf


def test_cpr_reply_tail_is_scrubbed():
    """A leaked terminal CPR reply ('24;80R') typed into the field is junk."""
    buf = _field_with("24;80R")
    assert buf.document.text == ""


def test_cpr_tail_appended_to_real_typing_is_removed():
    buf = _field_with("hi24;80R")
    assert buf.document.text == "hi"


def test_sgr_mouse_tail_is_scrubbed():
    buf = _field_with("<64;10;20M")
    assert buf.document.text == ""


def test_normal_text_is_never_touched():
    for text in ("hello /launch", "x=24;80", "run 2 tests R", "24;80R1"):
        assert _field_with(text).document.text == text
