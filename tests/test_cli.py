"""CLI-level UI helpers: escaped-sequence scrubbing, /command direct shell,
slash-command input coloring."""

from io import StringIO
from types import SimpleNamespace

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from rich.console import Console

from taca_cli.cli import (
    REPL_STYLE,
    SlashFirstTokenLexer,
    run_command_cmd,
    scrub_leaked_sequences,
)


def test_slash_token_orange_rest_plain():
    lex = SlashFirstTokenLexer()
    frags = lex.lex_document(Document("/command java -version"))(0)
    assert frags == [("class:slash-cmd", "/command"), ("", " java -version")]


def test_slash_token_alone_orange():
    lex = SlashFirstTokenLexer()
    assert lex.lex_document(Document("/launch"))(0) == [("class:slash-cmd", "/launch")]


def test_plain_text_gets_no_slash_style():
    lex = SlashFirstTokenLexer()
    assert lex.lex_document(Document("hello there"))(0) == [("", "hello there")]


def test_lexer_satisfies_buffercontrol_contract():
    """prompt_toolkit's BufferControl calls invalidation_hash() on any lexer
    it is given; a duck-typed lexer crashed taca at first render."""
    from prompt_toolkit.lexers import Lexer
    assert isinstance(SlashFirstTokenLexer(), Lexer)
    assert SlashFirstTokenLexer().invalidation_hash() is not None


def test_slash_style_registered_in_repl_style():
    rules = dict(REPL_STYLE.style_rules)
    assert "#ffa500" in rules.get("slash-cmd", "")


def test_run_command_cmd_prints_output_and_exit(tmp_path):
    """`/command <shell>` runs without the model — stdout, stderr and exit
    code all land in the log console."""
    sio = StringIO()
    console = Console(file=sio, force_terminal=False, width=200)
    agent_stub = SimpleNamespace(workspace=tmp_path)
    run_command_cmd(agent_stub, "echo hello-direct", console)
    out = sio.getvalue()
    assert "hello-direct" in out
    assert "exit 0" in out


def test_run_command_cmd_reports_failure(tmp_path):
    sio = StringIO()
    console = Console(file=sio, force_terminal=False, width=200)
    agent_stub = SimpleNamespace(workspace=tmp_path)
    run_command_cmd(agent_stub, "command-that-does-not-exist-zzz", console)
    out = sio.getvalue()
    assert "exit" in out  # non-zero exit is reported, task is not touched


def test_scrub_never_fires_on_plain_text(tmp_path):
    sio = StringIO()
    console = Console(file=sio, force_terminal=False, width=200)
    run_command_cmd(SimpleNamespace(workspace=tmp_path), "echo ok", console)
    assert "scrub" not in sio.getvalue()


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
