"""CLI-level UI helpers: escaped-sequence scrubbing, /command direct shell,
slash-command input coloring."""

from io import StringIO
from types import SimpleNamespace

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from rich.console import Console

from taca_cli.cli import (
    REPL_STYLE,
    SlashCompleter,
    SlashFirstTokenLexer,
    run_command_cmd,
    scrub_leaked_sequences,
)


def _completions_for(text):
    from prompt_toolkit.document import Document as _Doc
    comp = SlashCompleter(agent_getter=lambda: None)
    doc = _Doc(text, len(text))
    got = list(comp.get_completions(doc, SimpleNamespace()))
    # display is FormattedText — compare its plain string form
    for c in got:
        c._display_str = "".join(s for _, s in c.display)
    return got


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


# ---------------- /uninstall ----------------

def _fake_install(tmp_path):
    """Lay out what curl|bash leaves: <install>/.venv/bin/python + launcher
    symlink + a markered PATH block in a fake rc file."""
    from taca_cli import cli as cl
    home = tmp_path / "home"
    install = tmp_path / ".local" / "share" / "taca-cli"
    (install / ".venv" / "bin").mkdir(parents=True)
    (install / ".venv" / "bin" / "python").write_text("")
    rc = home / ".zshrc"
    rc.parent.mkdir(parents=True)
    rc.write_text('export PATH="/usr/bin"\n'
                  "# >>> taca-cli >>>\n"
                  'export PATH="' + str(home / ".local" / "bin") + ':$PATH"\n'
                  "# <<< taca-cli <<<\n")
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "taca").symlink_to(install / ".venv" / "bin" / "taca")
    return cl, home, install, bin_dir, rc


def test_find_install_dir_resolves_the_venv_parent(tmp_path):
    from taca_cli.cli import _find_install_dir
    _, _, install, _, _ = _fake_install(tmp_path)
    fake_exe = install / ".venv" / "bin" / "python"
    assert _find_install_dir(str(fake_exe)) == install


def test_remove_taca_path_block_strips_only_the_block(tmp_path, monkeypatch):
    import pathlib
    from taca_cli.cli import _remove_taca_path_block
    _, home, _install, _bin, rc = _fake_install(tmp_path)
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: home))
    changed = _remove_taca_path_block()
    assert rc in changed
    text = rc.read_text()
    assert "taca-cli >>>" not in text
    assert 'export PATH="/usr/bin"' in text          # user's own line survives
    assert _remove_taca_path_block() == []           # idempotent


def test_uninstall_full_flow_removes_all_installer_artifacts(tmp_path, monkeypatch):
    import pathlib
    from rich.console import Console
    from io import StringIO
    from taca_cli import cli as cl
    cl_mod, home, install, bin_dir, rc = _fake_install(tmp_path)
    monkeypatch.setenv("TACA_BIN_DIR", str(bin_dir))
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(cl_mod, "_find_install_dir", lambda exe: install)
    buf = StringIO()
    console = Console(file=buf, force_terminal=True, width=100)

    # step 1: no 'confirm' → nothing removed, instructions shown
    assert cl_mod._uninstall_taca(console, "") is False
    assert install.exists() and (bin_dir / "taca").is_symlink()

    # step 2: confirm → app dir + symlink + PATH block gone, ~/.taca kept
    home_taca = home / ".taca"
    home_taca.mkdir()
    (home_taca / "config.json").write_text("{}")
    assert cl_mod._uninstall_taca(console, "confirm") is True   # True → exit app
    assert not install.exists()
    assert not (bin_dir / "taca").exists()
    assert "taca-cli >>>" not in rc.read_text()
    assert home_taca.exists()

    # step 3: confirm all → ~/.taca gone too
    _, _, install2, bin_dir2, _ = _fake_install(tmp_path / "second")
    monkeypatch.setenv("TACA_BIN_DIR", str(bin_dir2))
    monkeypatch.setattr(cl_mod, "_find_install_dir", lambda exe: install2)
    assert cl_mod._uninstall_taca(console, "confirm all") is True
    assert not (home / ".taca").exists()


def test_uninstall_refuses_a_dev_checkout(tmp_path, monkeypatch):
    """The dev checkout (Documents/Projects/taca-cli, has .git) may NEVER be
    rm -rf'd by /uninstall — a repo is the user's property."""
    import pathlib
    from io import StringIO
    from rich.console import Console
    from taca_cli import cli as cl
    dev = tmp_path / "src"  # fake dev checkout: <src>/.venv/bin/python + .git
    (dev / ".venv" / "bin").mkdir(parents=True)
    (dev / ".venv" / "bin" / "python").write_text("")
    (dev / ".git").mkdir()
    (dev / "install.sh").write_text("#!/usr/bin/env bash\n")
    monkeypatch.setattr(cl, "_find_install_dir", lambda exe: dev)
    console = Console(file=StringIO(), force_terminal=True, width=100)
    assert cl._do_uninstall(console) is False
    assert dev.exists()                      # the source tree is untouched


def test_queue_slash_clear_poll_show(tmp_path):
    """'queue' works from _handle_slash: bare shows, clear drops all, poll
    discards the NEWEST first (LIFO)."""
    from collections import deque
    from rich.console import Console
    from taca_cli import cli as cl
    agent = SimpleNamespace(console=None, _queue=deque(["first", "second", "third"]))

    console = Console(file=StringIO(), force_terminal=True, width=200)
    agent.console = console
    assert cl._handle_slash(agent, SimpleNamespace(), "/queue", console=console) is False
    show = Ansi_scrub(console.file.getvalue())
    assert "Queue (3)" in show and "third" in show
    assert list(agent._queue) == ["first", "second", "third"]  # show never mutates

    console = Console(file=StringIO(), force_terminal=True, width=200)
    agent.console = console
    assert cl._handle_slash(agent, SimpleNamespace(), "/queue poll", console=console) is False
    poll = Ansi_scrub(console.file.getvalue())
    assert "third" in poll                       # LIFO: newest popped first
    assert list(agent._queue) == ["first", "second"]

    console = Console(file=StringIO(), force_terminal=True, width=200)
    agent.console = console
    assert cl._handle_slash(agent, SimpleNamespace(), "/queue clear", console=console) is False
    assert list(agent._queue) == []
    clear = Ansi_scrub(console.file.getvalue())
    assert "2 queued message(s) discarded" in clear

    # empty queue: poll/clear stay safe, no crash
    assert cl._handle_slash(agent, SimpleNamespace(), "/queue poll", console=console) is False
    assert cl._handle_slash(agent, SimpleNamespace(), "/queue clear", console=console) is False


def test_queue_slash_is_instant():
    """The queue command applies mid-task and mid-approval (never queued
    behind the task it manipulates)."""
    from taca_cli.cli import INSTANT_SLASH
    assert "/queue" in INSTANT_SLASH


def test_handle_slash_uninstall_noop_without_confirm():
    from io import StringIO
    from types import SimpleNamespace
    from rich.console import Console
    from taca_cli import cli as cl
    console = Console(file=StringIO(), force_terminal=True, width=400)
    agent = SimpleNamespace(console=console)
    assert cl._handle_slash(agent, SimpleNamespace(), "/uninstall",
                            console=console) is False
    out = Ansi_scrub(console.file.getvalue())
    assert "uninstall confirm" in out


def Ansi_scrub(text):
    """Visible text of rich output (the highlighter decorates /tokens)."""
    import re
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def test_cli_history_streams_and_autoclears(tmp_path, monkeypatch):
    """The CLI log streams to ~/.taca/history/HH-mm-ssss-cli-history.txt (PC
    local time in the name) and clears itself to stay lightweight — a notice
    replaces the heavy text and NOTHING is lost (transcript holds all)."""
    import datetime as _dt
    from taca_cli import cli as cl
    monkeypatch.setenv("TACA_HOME", str(tmp_path / "taca"))
    log = {"text": "", "bias": 0}
    state = {"history_handle": None}

    now = _dt.datetime(2026, 12, 27, 14, 30, 5, 123000)
    assert cl.cli_hist_filename(now) == "14-30-0512-cli-history.txt"

    # below threshold: streams to the transcript, keeps the screen text
    def _fake_open(home, now=None):
        f_dir = tmp_path / "taca" / "history"
        f_dir.mkdir(parents=True, exist_ok=True)
        return (f_dir / "14-30-0512-cli-history.txt").open("a", encoding="utf-8")
    monkeypatch.setattr(cl, "_open_cli_history", _fake_open)
    cl.cli_log_write(log, state, "hello line\n")
    assert "hello line" in log["text"]

    # cross the threshold: screen clears with the notice, transcript keeps ALL
    cl.cli_log_write(log, state, "x" * 250_500)
    assert log["text"].startswith("Clear text automatically to lightweight in cli.")
    hist = tmp_path / "taca" / "history" / "14-30-0512-cli-history.txt"
    content = hist.read_text()
    assert "hello line" in content and "x" * 50 in content          # big line kept
    assert "\x1b[" not in content                                   # ANSI-free
    assert "clear text automatically to lightweight in cli." in content

    # writes after the clear land in the transcript too
    cl.cli_log_write(log, state, "after clear\n")
    assert "after clear" in hist.read_text()


def test_prompt_stack_push_and_nav(tmp_path):
    """↑/↓ rewrite the prompt field from the recall stack (newest last),
    ↓ past the newest returns the draft the field held, repeats collapse."""
    from types import SimpleNamespace
    from taca_cli import cli as cl

    cl._PROMPT_STACK.clear()
    cl.push_prompt_stack("run the tests")
    cl.push_prompt_stack("fix the model")
    cl.push_prompt_stack("fix the model")   # repeat: no duplicate
    assert cl._PROMPT_STACK == ["run the tests", "fix the model"]

    buf = SimpleNamespace(text="", cursor_position=0)
    nav = {"idx": None, "draft": ""}
    buf.text = "draft in progress"
    cl.prompt_stack_nav(buf, "up", nav)                    # newest
    assert buf.text == "fix the model" and buf.cursor_position == len(buf.text)
    cl.prompt_stack_nav(buf, "up", nav)                    # older
    assert buf.text == "run the tests"
    cl.prompt_stack_nav(buf, "up", nav)                    # oldest — stays
    assert buf.text == "run the tests"
    cl.prompt_stack_nav(buf, "down", nav)                  # newer
    assert buf.text == "fix the model"
    cl.prompt_stack_nav(buf, "down", nav)                  # past newest — draft
    assert buf.text == "draft in progress" and nav["idx"] is None

    # empty stack: arrows do nothing (default caret behavior untouched)
    cl._PROMPT_STACK.clear()
    buf.text = "unchanged"
    cl.prompt_stack_nav(buf, "up", nav)
    assert buf.text == "unchanged"


# -- slash completer: complete ONLY the command word (user 2026-12-28:
# no placeholder text like <url>, [clear|poll] inserted with the TAB)

def test_completer_inserts_only_the_command_word():
    for typed, insert, display in [
        ("/base", "/base-url ", "/base-url <url>"),
        ("/mod", "/model ", "/model <name>"),
        ("/cle", "/clear", "/clear"),
        ("/in", "/init", "/init"),
    ]:
        got = _completions_for(typed)
        assert got, typed
        matching = [c for c in got if c._display_str == display]
        assert matching, f"{typed}: {[c._display_str for c in got]}"
        c = matching[0]
        assert "<" not in c.text and "[" not in c.text  # no placeholder sigils
        assert c.text == insert


def test_completer_arg_completion_still_works():
    # '/model ' (trailing space) still offers server model names
    import time as _time
    from types import SimpleNamespace as _NS
    comp = SlashCompleter(agent_getter=lambda: None)
    comp._models = {"names": ["glm-5.3-flash"], "at": _time.monotonic()}  # fresh cache
    doc = _SimpleDoc()
    got = list(comp.get_completions(doc, _NS()))
    assert any(c.text == "glm-5.3-flash" for c in got), got


class _SimpleDoc:
    text_before_cursor = "/model "
