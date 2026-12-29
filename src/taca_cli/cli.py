"""taca CLI: interactive REPL plus one-shot mode.

Claude-Code-style interaction: prompt_toolkit owns a live input field at the
bottom for the whole session (with autocomplete and wrapping); the agent runs
in a worker thread and streams above the field; approvals are answered right
at the prompt (1 / 2 / 3 or an instruction); anything typed while working is
queued and runs afterwards.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

import typer
from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.styles import Style as PromptStyle
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

from . import __version__
from .agent import (
    Agent, list_sessions, load_session, load_session_from_path,
    named_session_path, save_session, save_session_named, session_path,
)
from .config import TacaConfig, config_path
from .tools.base import truncate

app = typer.Typer(
    name="taca",
    help="Agentic coding assistant backed by local models (OpenAI-compatible API).",
    add_completion=False,
)
console = Console()

# --- CLI log: session transcript + automatic light-weight clear -------------
_LOG_AUTOCLEAR_CHARS = 250_000


def cli_hist_filename(now) -> str:
    """Per-session transcript name, PC local time: HH-mm-ssss-cli-history.txt
    (hour, minute, seconds + 2 fraction digits)."""
    from datetime import datetime as _dt
    if not isinstance(now, _dt):
        now = _dt.now()
    return "%02d-%02d-%02d%02d-cli-history.txt" % (
        now.hour, now.minute, now.second, now.microsecond // 10000)


_CLI_HISTORY_DIR = "history"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")


def _open_cli_history(taca_home, now=None):
    """Open the session transcript file (and label its header)."""
    from datetime import datetime as _dt
    d = Path(taca_home) / _CLI_HISTORY_DIR
    d.mkdir(parents=True, exist_ok=True)
    if now is None:
        now = _dt.now()
    f = (d / cli_hist_filename(now)).open("a", encoding="utf-8")
    f.write("taca-cli session transcript — started %s\n"
            % now.strftime("%Y-%m-%d %H:%M:%S"))
    f.flush()
    import atexit as _atexit
    _atexit.register(f.close)
    return f


def cli_log_write(log: dict, state: dict, s: str) -> None:
    """Every console line lands here: it streams to the per-session history
    file and keeps the on-screen log light. Past the auto-clear size the
    screen clears itself with the notice line — NOTHING is lost, the
    transcript already holds it all."""
    s = s or ""
    if s:
        if state.get("history_handle") is None:
            state["history_handle"] = _open_cli_history(
                os.environ.get("TACA_HOME", Path.home() / ".taca"))
        try:
            state["history_handle"].write(_ANSI_RE.sub("", s).replace("\x00", ""))
            state["history_handle"].flush()
        except OSError:
            state["history_handle"] = None  # disk hiccup: keep the CLI alive
    if len(log["text"] + s) > _LOG_AUTOCLEAR_CHARS:
        # the text got heavy: clear it to stay lightweight
        _history_f = state.get("history_handle")
        if _history_f:
            try:
                _history_f.write("--- clear text automatically to lightweight in "
                                 "cli. (%s) ---\n" % time.strftime("%H:%M:%S"))
                _history_f.flush()
            except OSError:
                state["history_handle"] = None
        log["text"] = ("Clear text automatically to lightweight in cli. "
                       "(history is safe in ~/.taca/history/)\n")
    else:
        log["text"] = log["text"] + s


# --- prompt-stack recall (↑/↓ rewrite the prompt field) ---------------------
_PROMPT_STACK = []          # submitted prompts, newest last


def push_prompt_stack(text: str) -> None:
    """Record a submitted prompt in the recall stack (newest last); an exact
    repeat adds nothing."""
    t = (text or "").strip()
    if not t:
        return
    if _PROMPT_STACK and _PROMPT_STACK[-1] == t:
        return
    _PROMPT_STACK.append(t)
    if len(_PROMPT_STACK) > 200:
        _PROMPT_STACK.pop(0)


def prompt_stack_nav(buffer, key: str, nav: dict) -> None:
    """↑ walks back through the stack (caret jumps to the end of what it
    recalls), ↓ forward; past the newest entry the field returns to the
    draft it held before navigating. Empty stack: arrows keep their
    default caret behavior."""
    if not _PROMPT_STACK:
        return
    idx = nav.get("idx")
    if key == "up":
        if idx is None:
            nav["draft"] = buffer.text
            idx = len(_PROMPT_STACK)
        if idx <= 0:
            return                    # already showing the oldest — stay
        idx -= 1
        nav["idx"] = idx
        buffer.text = _PROMPT_STACK[idx]
    else:  # down
        if idx is None:
            return                    # not navigating — leave the draft
        idx += 1
        if idx >= len(_PROMPT_STACK):
            nav["idx"] = None         # past the newest — back to the draft
            buffer.text = nav.get("draft", buffer.text)
        else:
            nav["idx"] = idx
            buffer.text = _PROMPT_STACK[idx]
    buffer.cursor_position = len(buffer.text)


SLASH_COMMANDS = {
    "/help": "show all commands",
    "/btw <question>": "ask a side question; answer stays out of the task's context",
    "/model <name>": "show or switch the model",
    "/models": "list models from the server",
    "/base-url <url>": "show or change the API base URL (cloud models)",
    "/api <key>": "set the API key for cloud base URLs (saved to config)",
    "/reset": "reset ALL settings to defaults (model, base URL, API key, …)",
    "/auto": "enable auto-approval of destructive actions",
    "/ask": "require confirmation again",
    "/queue [clear|poll]": "show queued messages · clear drops all · poll discards one (newest first)",
    "/queue-prompt <prompt>": "add a prompt to the running task's queue; when nothing is running it combines with the previous task (re-thinks from the finished state)",
    "/continue": "resume a paused task (declined action or used turn budget)",
    "/init": "analyze the project and write TACA.md (auto-loads each boot)",
    "/launch": "build + run the current project's app (detached, log: ~/.taca/launch/)",
    "/command <shell>": "run a shell command directly (no model), e.g. /command java -version",
    "/compact": "summarize history to reclaim context",
    "/context <8k|16k|...|1M>": "set the model context window (8k–1M)",
    "/turn <n>": "set the per-task tool-turn budget (default 20)",
    "/session <name>": "save the session now (with a name → named snapshot)",
    "/resume [name]": "resume the latest session (no name), a named one, or `list`",
    "/unload": "ask Ollama to free the model's RAM now",
    "/uninstall": "uninstall the entire taca-cli (then: /uninstall confirm[ all])",
    "/clear": "wipe the conversation AND the on-screen log",
    "/tools": "list tools",
    "/about": "who built taca — creator, photo, links (/about github|coffee opens one)",
    "/github": "open the creator's github page",
    "/coffee": "show the Buy me a coffee QR to scan (· /coffee link opens it)",
    "/exit": "quit (Ctrl+D also works)",
}
# Slash commands that may block (model calls); they run in the worker too.
WORKER_SLASH = {"/continue", "/compact", "/init", "/model", "/models"}
# Slash commands that are safe to apply the instant they're typed, even while
# a task runs or an approval is pending (they don't touch the conversation).
INSTANT_SLASH = {"/auto", "/ask", "/help", "/tools", "/launch", "/command",
                 "/base-url", "/api", "/reset", "/about", "/github", "/coffee",
                 "/queue"}


class SlashCompleter(Completer):
    """Claude-Code-style popup: typing a slash prefix lists matching commands.
    After "/model " it completes (and shows) the server's available model
    names — fetched from Ollama with a short TTL cache so tab presses stay
    instant; the fetch itself is threaded and non-blocking."""

    def __init__(self, agent_getter=None):
        self._agent_getter = agent_getter or (lambda: None)
        self._models = {"names": None, "at": 0.0}

    def _list_models(self):
        import time as _time
        now = _time.monotonic()
        if self._models["names"] is not None and now - self._models["at"] < 20:
            return self._models["names"]
        agent = self._agent_getter()
        if agent is None:
            return []
        # fully non-blocking: if the cache is stale, fire a background fetch
        # and answer with whatever we have NOW — a wedged server must never
        # stall typing (a 2s wait per keystroke froze the input completely)
        import threading as _t
        if not self._models.get("fetching"):
            self._models["fetching"] = True
            def fetch():
                try:
                    names = agent.list_models() or []
                    if names:
                        self._models = {"names": names, "at": _time.monotonic(),
                                        "fetching": False}
                    else:
                        self._models["fetching"] = False
                except Exception:
                    self._models["fetching"] = False
            _t.Thread(target=fetch, daemon=True).start()
        return self._models.get("names") or []

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if not text.startswith("/"):
            return
        # argument completion: /model <TAB> lists the server's models
        import re as _re
        arg_m = _re.match(r"(/models?)(\s+)(\S*)$", text)
        if arg_m:
            prefix = arg_m.group(3)
            names = self._list_models()
            for n in names:
                if n.startswith(prefix) or prefix.lower() in n.lower():
                    yield Completion(n, start_position=-len(prefix), display=n)
            return
        for cmd, desc in SLASH_COMMANDS.items():
            word = cmd.split()[0]
            if word.startswith(text):
                # complete ONLY the command word — never the placeholder
                # sigil text (<url>, [clear|poll], …) with it (user rule
                # 2026-12-28). A trailing space when the command takes an
                # argument keeps argument completion (e.g. /model <TAB>)
                # firing right after the insert.
                insert = word + " " if " " in cmd else word
                yield Completion(
                    insert,
                    start_position=-len(text),
                    display=cmd,
                    display_meta=desc,
                )


# High-contrast autocomplete styling: the highlighted suggestion is bold
# black-on-cyan in every terminal (prompt_toolkit's default is too subtle).
REPL_STYLE = PromptStyle.from_dict({
    "completion-menu": "bg:#1e1e1e",
    "completion-menu.completion": "fg:#e5e5e5 bg:#1e1e1e",
    "completion-menu.completion.current": "fg:#000000 bg:cyan bold",
    "completion-menu.meta.completion": "fg:#909090 bg:#1e1e1e",
    "completion-menu.meta.completion.current": "fg:#000000 bg:cyan",
    "status-idle": "fg:#808080",
    "status-busy": "fg:#ffd787",
    "queued": "fg:#d7af87",
    "queued-item": "fg:#b8b8b8",
    "border": "fg:#6a6a6a",
    "caret": "fg:#e5e5e5 bold",
    "scrollbar.background": "bg:#3a3a3a",
    "scrollbar.button": "bg:#7a7a7a",
    "scrollbar.arrow": "fg:#7a7a7a",
    "approval-hint": "fg:ansiyellow",
    "approval-selected": "fg:#000000 bg:cyan bold",
    "approval": "fg:#e5e5e5",
    "slash-cmd": "fg:#ffa500 bold",
})

# Slash commands colorize in the input field: the leading "/command" token
# paints orange, everything after the first space stays the normal white.
class SlashFirstTokenLexer(Lexer):
    """prompt_toolkit Lexer for the input field (see REPL_STYLE.slash-cmd).
    Subtypes prompt_toolkit.lexer.Lexer — BufferControl calls
    invalidation_hash() on any lexer and a plain duck-typed class crashes
    (AttributeError at first render)."""

    def lex_document(self, document):
        lines = document.lines

        def get_line(lineno):
            line = lines[lineno]
            if not line.startswith("/"):
                return [("", line)]
            parts = line.split(" ", 1)
            frags = [("class:slash-cmd", parts[0])]
            if len(parts) > 1:
                frags.append(("", " " + parts[1]))
            return frags

        return get_line


# Animated speaker logo in front of echoed prompts: the marker is written into
# the log as plain text and swapped for the current frame at render time, so
# every prompt keeps pulsing while taca is active.
SPKR_FRAMES = ("🔈", "🔉", "🔊", "🔉")
SPKR_MARKER = "SPKRLOGO"

APPROVAL_CHOICES = ("1. Yes", "2. Yes, don't ask again this session", "3. No")

# Cursor-position reports (ESC[row;colR) race the renderer: full-screen apps
# re-query the terminal on every redraw, and under taca's constant
# invalidation the reply tail can slip past the CPR waiter into the vt100
# parser — typing "24;80R" into the field (user-reported). A fragment like
# that is ALWAYS junk; scrub it the moment it lands in the input buffer.
_JUNK_TAILS = (
    re.compile(r"[0-9]{1,4};[0-9]{1,4}R$"),                 # "24;80R"
    re.compile(r"<[0-9]{1,4};[0-9]{1,4};[0-9]{1,4}[Mm]$"),  # SGR mouse tail
)


def scrub_leaked_sequences(buffer) -> None:
    try:
        text = buffer.document.text
        if not text:
            return
        for pat in _JUNK_TAILS:
            m = pat.search(text)
            if m and m.end() == len(text):
                buffer.text = text[:m.start()] + text[m.end():]
                return
    except Exception:
        pass
SPINNER_FRAMES = ("⛏️", "⛏️", "⛏️⛏️", "⛏️", "⛏️⛏️", "⛏️", "🪨", "⛏️⛏️", "⛏️", "💎")


@app.command()
def main(
    prompt: list[str] = typer.Argument(
        None,
        help="One-shot task (e.g. `taca \"fix build\"`). Omit for the interactive REPL.",
    ),
    model: str = typer.Option(None, "--model", "-m", help="Model name (overrides config)."),
    base_url: str = typer.Option(None, "--base-url", help="OpenAI-compatible API base URL."),
    yes: bool = typer.Option(
        False, "--yes", "-y", "--auto", help="Auto-approve destructive actions (no confirmation)."
    ),
    max_turns: int = typer.Option(None, "--max-turns", help="Max agent turns per request."),
    workspace: Path = typer.Option(
        None, "--workspace", "-C", help="Working directory to jail tools into (default: cwd)."
    ),
    version: bool = typer.Option(False, "--version", help="Print version and exit."),
    new_session: bool = typer.Option(
        False, "--new", help="Start with a fresh conversation (don't resume the saved one)."
    ),
    resume_name: str = typer.Option(
        None, "--resume", "-r",
        help="Resume a named snapshot made with /session <name> (wins over the autosave).",
    ),
) -> None:
    if version:
        console.print(f"taca {__version__}")
        raise typer.Exit()

    config = TacaConfig.from_file()
    if model:
        config.model = model
    if base_url:
        config.base_url = base_url
    if yes:
        config.approval_mode = "auto"
    if max_turns:
        config.max_turns = max_turns
    config.validate()

    try:
        workdir = (workspace or Path.cwd()).resolve()
    except FileNotFoundError:
        # The shell's directory was deleted; recover instead of crashing out.
        workdir = Path.home().resolve()
        console.print(
            "[yellow]The current directory no longer exists — starting taca in "
            f"{workdir} instead. `cd` to your project and ask again if needed.[/yellow]"
        )
    if not workdir.is_dir():
        console.print(f"[red]Workspace is not a directory: {workdir}[/red]")
        raise typer.Exit(1)

    agent = Agent(config, console, workspace=workdir)
    from .debuglog import boot_info, set_enabled
    set_enabled(config.debug_log)
    boot_info(version=__version__, model=config.model, workspace=str(workdir),
              approval=config.approval_mode, exit_code_path="n/a")
    agent.ensure_system()
    _start_unload_watchdog(agent, config)
    _install_death_handlers(agent)

    first_message = " ".join(prompt) if prompt else ""
    if not first_message and not sys.stdin.isatty():
        first_message = sys.stdin.read().strip()  # piped input: one-shot mode

    # --resume <name>: restore a named snapshot before anything else runs.
    if resume_name:
        from .agent import load_session_from_path, named_session_path
        try:
            snapshot = named_session_path(resume_name)
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        if not snapshot.is_file():
            console.print(f"[red]No saved session named '{resume_name}' ({snapshot}).[/red] "
                          "Save one with /session <name>.")
            raise typer.Exit(1)
        count = load_session_from_path(agent, snapshot)
        console.print(f"[green]Resumed '{resume_name}' — {count} messages in context.[/green]")

    if first_message:
        try:
            run_task_chain(agent, config, first_message)
        except KeyboardInterrupt:
            console.print("\n[yellow]Interrupted.[/yellow]")
        _exit_unload(agent, config)
        return

    _repl(agent, config, new_session=new_session, resume_loaded=bool(resume_name))


def run_btw(agent: Agent, config: TacaConfig, question: str, client=None) -> None:
    """Answer a quick side question in a throwaway context.

    Runs in its own thread while the agent works; the answer never enters the
    main conversation, so the running task is not interrupted or confused.
    """
    from openai import OpenAI

    console = agent.console
    client = client or OpenAI(base_url=config.base_url, api_key=config.api_key, timeout=180)
    console.print(f"[cyan]⏺ btw[/cyan] {escape(truncate(question, 120))}")
    try:
        messages = [
            {
                "role": "system",
                "content": "You answer quick side questions briefly and practically "
                           "(a few sentences at most). You have no tools and no memory "
                           "of any ongoing task.",
            },
            {"role": "user", "content": question},
        ]
        stream = client.chat.completions.create(model=agent.model, messages=messages, stream=True)
        parts = []
        for event in stream:
            if not event.choices:
                continue
            delta = event.choices[0].delta
            if delta is not None and delta.content:
                parts.append(delta.content)
                console.print(delta.content, end="", highlight=False, markup=False, soft_wrap=True)
        console.print()
        console.print("[dim]⏺ btw done — answer kept out of the main context[/dim]")
    except Exception as exc:
        console.print(f"[red]btw failed: {escape(type(exc).__name__)}: {escape(truncate(str(exc), 200))}[/red]")


def run_launch_cmd(agent: Agent, console) -> None:
    """/launch: build + run the current project's app, entirely without the
    model (models misread 'compile and launch for me' and improvise; a
    GUI app would also block any tool-based run forever — here everything
    logs to ~/.taca/launch/<project>.log and the app runs detached)."""
    console.print("[cyan]🚀 /launch[/cyan] — locating, building and running "
                  "the current project…")
    try:
        from .tools.launch import launch_project
        result = launch_project(agent.workspace)
    except Exception as exc:
        from .agent import _error_trace
        _error_trace("/launch crashed: %r" % (exc,))
        console.print(f"[red]/launch internal error: "
                      f"{escape(type(exc).__name__)}: {escape(truncate(str(exc), 200))}[/red]")
        return
    if result.get("error"):
        console.print(f"[red]× /launch failed — {escape(truncate(str(result['error']), 700))}[/red]")
        return
    console.print(f"[green]✔ [/green][bold]{escape(str(result['project']))}[/bold]"
                  f"[green] ({escape(str(result['kind']))}) launched — "
                  f"pid {result['pid']}[/green]")
    console.print(f"[dim]  app log: {escape(str(result['log']))} — "
                  f"`tail -f {escape(str(result['log']))}` to watch[/dim]")
    console.print(f"[dim]  stop it: kill {result['pid']}  (GUI apps open their own window)[/dim]")


def run_command_cmd(agent: Agent, command: str, console) -> None:
    """/command <shell>: run a shell command DIRECTLY in the workspace — no
    model, no approval round-trip (the user typed it themselves). Uses the
    run_shell toolchain PATH shim, so e.g. /command java -version works even
    though PATH alone would hit the macOS stub."""
    console.print(f"[cyan]$[/cyan] {escape(command)}")
    try:
        from .tools.shell import run_shell
        result = run_shell(agent.workspace, command, timeout=300)
    except Exception as exc:
        console.print(f"[red]/command failed: {escape(type(exc).__name__)}: "
                      f"{escape(truncate(str(exc), 200))}[/red]")
        return
    out = (result.get("stdout") or "").strip()
    err = (result.get("stderr") or "").strip()
    if out:
        console.print(out, markup=False, highlight=False)
    if err:
        console.print(err, markup=False, highlight=False)
    note = " · timed out" if result.get("timed_out") else ""
    console.print(f"[dim]exit {result['exit_code']}{note}[/dim]")


def run_task_chain(agent: Agent, config: TacaConfig, text: str, console=None,
                   queued_prompt: bool = False) -> bool:
    """Run a task, then everything still queued behind it. True => tell caller to exit.

    Slash commands typed while the task ran are executed inline after it;
    paused tasks (declined actions) freeze the chain and leave the remaining
    queue untouched. Plain text typed while the task ran is NOT queued to
    run after — the agent absorbs it into the live context between turns
    (user rule 2026-12-28), so what reaches this drain afterwards is mostly
    slash commands. When the model needs the user to settle an ambiguity it
    stops to ask first (like Claude Code), freezing the rest until the
    answer lands.

    queued_prompt=True: the first item came from /queue-prompt while nothing
    was running — combine it with the previous task (the model re-thinks
    from what is finished) instead of starting a disconnected new task.
    """
    console = console or agent.console
    exit_flag = False
    ran_task = False  # a task already finished in this chain (adds context)
    try:
        while text:
            if text.startswith("/"):
                exit_flag = _handle_slash(agent, config, text, console=console)
                if exit_flag:
                    break
                if agent._approval_pending is not None:
                    break  # waiting for the user at the prompt
                text = agent.pop_queued()
                continue
            if not agent.busy:
                if queued_prompt:
                    queued_prompt = False
                    # a previous task must exist for the re-think framing;
                    # a fresh session just runs the prompt like plain typing
                    agent.run(text, combined=(agent._QUEUE_PROMPT_NOTE
                                              if agent.user_prompts else False))
                else:
                    agent.run(text, combined=ran_task)
                _idle_unload(agent, config)
            ran_task = True
            if agent.awaiting_continue:
                text = None  # paused: keep the queue for /continue
                break
            if agent.ended_with_question():
                # the model asked instead of guessing: the answer must land
                # before the next queued item runs
                console.print(
                    "[yellow]❓ taca stops to ask — reply in the prompt; "
                    "items queued behind this stay in the queue.[/yellow]"
                )
                break
            text = agent.pop_queued()
    except Exception as exc:
        from .agent import _error_trace
        _error_trace("task failed: %s: %s" % (type(exc).__name__, exc))
        console.print(f"[red]Task failed: {escape(type(exc).__name__)}: {escape(truncate(str(exc), 300))}[/red]")
        _idle_unload(agent, config)
    if config.autosave_session:
        save_session(agent)
    return exit_flag


def _repl(agent: Agent, config: TacaConfig, new_session: bool = False,
          resume_loaded: bool = False) -> None:
    """Claude-Code-style full-screen interface.

    Structurally pinned layout inside an Application: the agent log
    (auto-scrolling, page-scrollable) fills the space, the status line and the
    input field sit at the very bottom edge of the terminal — resize-proof.
    """
    from prompt_toolkit.application import Application
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.formatted_text import ANSI, to_formatted_text
    from prompt_toolkit.filters import has_completions
    from prompt_toolkit.utils import get_cwidth
    from prompt_toolkit.layout import HSplit, VSplit, Window, FormattedTextControl, Layout
    from prompt_toolkit.layout.controls import BufferControl
    from prompt_toolkit.layout.menus import CompletionsMenu
    from prompt_toolkit.layout.margins import ScrollbarMargin
    from prompt_toolkit.layout.dimension import Dimension as D
    from prompt_toolkit.filters import Condition

    real_console = console
    try:
        cols = os.get_terminal_size().columns
    except OSError:
        cols = 80

    log = {"text": "", "bias": 0}
    state = {"thread": None, "exit": False, "last_ctrlc": 0.0, "last_esc": 0.0,
             "esc_taps": 0, "fresh": new_session}
    app_state = {"mouse_on": True}  # mouse captured: wheel scrolls log, drag copies
    stack_nav_state = {"idx": None, "draft": ""}  # ↑/↓ prompt recall state


    class LogSink:
        """file-like sink: everything rich prints lands in the agent log."""

        def write(self, s):
            cli_log_write(log, state, s)
            if not s:
                return
            # new output arrived: drop any selection highlight and snap back to
            # the newest line so the scroll bar follows the activity
            sel_state["hi"] = None
            log["bias"] = 0
            app.invalidate()

        def truncate_to(self, n: int):
            """Agent-side log retraction: cut the on-screen history back to a
            mark (used to suppress refusal/give-up prose the model streamed;
            it is already in the model context — only the display rolls back)."""
            if n is None or n > len(log["text"]):
                return
            log["text"] = log["text"][:n]
            sel_state["hi"] = None
            app.invalidate()

        def flush(self):
            pass

        def isatty(self):
            return True

    sink = LogSink()
    sink.log = log  # agent-side log retraction (refusal suppression) reads this
    # soft_wrap: rich emits no hard line-wraps, so the log re-wraps live at
    # the CURRENT terminal width — maximizing reflows the history to full
    # width (prompt_toolkit wrap_lines=True does the wrapping per render)
    sink_console = Console(file=sink, force_terminal=True, color_system="256",
                           width=cols, soft_wrap=True)
    agent.console = sink_console

    def ui_reset():
        """Full on-screen wipe for /clear: the log (banner + scrollback)
        empties; the caller's 'cleared' notes land in the fresh log."""
        log["text"] = ""
        log["bias"] = 0
        sel_state["hi"] = None
        app.invalidate()

    agent.ui_reset = ui_reset

    def is_busy() -> bool:
        thread = state["thread"]
        return agent.busy or (thread is not None and thread.is_alive())

    def status_control_text():
        pending = agent._approval_pending
        if pending is not None and pending.get("kind") == "apikey":
            # API-key ask (cloud model /model): free text entry, no menu
            return [("class:approval-hint",
                     "⏸ paste the API key and press Enter — saved to "
                     "~/.taca/config.json (Enter alone skips)\n")]
        if pending is not None:
            out = [("class:approval-hint",
                    "⏸ awaiting approval — ↑/↓ switch · Enter confirms (default Yes) · or type an instruction\n")]
            sel = pending.get("sel")
            sel = 0 if sel is None else max(0, min(sel, len(APPROVAL_CHOICES) - 1))
            for i, choice in enumerate(APPROVAL_CHOICES):
                style = "class:approval-selected" if i == sel else "class:approval"
                marker = "❯ " if i == sel else "  "
                out.append((style, f"{marker}{choice}\n"))
            return out
        if getattr(agent, "_compacting", False):
            # single-line, self-updating progress bar in the status area
            frame = SPINNER_FRAMES[int(time.monotonic() * 10) % len(SPINNER_FRAMES)]
            elapsed = int(time.monotonic() - getattr(agent, "_compacting_started", time.monotonic()))
            out = [("class:status-busy", f"⏳ {getattr(agent, '_compacting_label', 'Compacting conversation')}… {elapsed}s")]
        elif is_busy():
            frame = SPINNER_FRAMES[int(time.monotonic() * 10) % len(SPINNER_FRAMES)]
            out = [("class:status-busy", f"{frame} {agent.working_label()} · Esc×3 pauses")]
        else:
            out = [("class:status-idle", f"⏵ idle — model {agent.model} · /help · Esc×2 clears · /launch runs the app")]
        if sel_state.get("hi"):
            out.append(("", "\n"))
            out.append(("class:queued-item", "📋 selection copied to the system clipboard"))
        # anything queued while working shows right above the input box
        queue = list(agent._queue)
        if queue:
            out.append(("", "\n"))
            out.append(("class:queued", f"queued ({len(queue)}) — continues the running task's context:"))
            for item in queue[-3:]:
                out.append(("class:queued-item", f"\n  • {truncate(item, 96)}"))
            if len(queue) > 3:
                out.append(("class:queued", f"\n  … +{len(queue) - 3} more"))
        return out

    # NOTE: on_accept is referenced by name; it's defined right after and
    # resolved when the accept handler first fires.
    input_buffer = Buffer(
        completer=SlashCompleter(agent_getter=lambda: agent),
        complete_while_typing=True,
        multiline=False,
        accept_handler=lambda buffer: on_accept(buffer),
    )
    input_buffer.on_text_changed += scrub_leaked_sequences

    def on_accept(buffer) -> None:
        user_input = buffer.document.text.strip()
        buffer.reset()
        push_prompt_stack(user_input)
        pending = agent._approval_pending
        if not user_input and pending is None:
            return
        cmd = user_input.split()[0] if user_input else ""
        if cmd in ("/exit", "/quit"):
            if agent._approval_pending is not None:
                agent.deny_pending()
            agent.cancel_requested.set()
            state["exit"] = True
            app.exit()
            return
        if cmd == "/btw":
            parts = user_input.split(maxsplit=1)
            if len(parts) < 2:
                sink_console.print("[yellow]Usage: /btw <question>[/yellow]")
                return
            question = parts[1].strip()
            thread = threading.Thread(
                target=lambda: run_btw(agent, config, question), daemon=True
            )
            thread.start()
            return
        if cmd == "/launch":
            # deterministic build+run, independent of the model loop — applies
            # mid-task / mid-approval too (it never touches the conversation)
            def _launch():
                try:
                    run_launch_cmd(agent, sink_console)
                except Exception as exc:
                    from .agent import _error_trace
                    _error_trace("/launch crashed: %r" % (exc,))
                    sink_console.print(f"[red]/launch internal error: "
                                       f"{escape(type(exc).__name__)}[/red]")
            thread = threading.Thread(target=_launch, daemon=True)
            thread.start()
            return
        if cmd == "/command":
            # direct shell escape — runs in a parallel thread so long builds
            # never freeze the input; applies mid-task / mid-approval too
            parts = user_input.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                sink_console.print("[yellow]Usage: /command <shell command>[/yellow]")
                return
            command = parts[1].strip()
            thread = threading.Thread(
                target=lambda: run_command_cmd(agent, command, sink_console),
                daemon=True,
            )
            thread.start()
            return
        if cmd == "/queue-prompt":
            # add a prompt to the task's queue; when NOTHING is running the
            # ask can't be queued anywhere — run it NOW, framed as an
            # addition to the previous finished task (re-think from the
            # current state), never as a disconnected new task
            parts = user_input.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                sink_console.print("[yellow]Usage: /queue-prompt <prompt>[/yellow]")
                return
            arg = parts[1].strip()
            if is_busy() or agent._approval_pending is not None \
                    or agent.awaiting_continue:
                # mid-task, at the approval menu, or a paused task: the
                # prompt rides the queue and takes the task's context later
                agent.queue_input(arg)
                sink_console.print(
                    f"[cyan]{SPKR_MARKER}[/cyan] {escape(arg)} "
                    "[dim](queued — continues the running task's context)[/dim]"
                )
                return
            sink_console.print(
                f"[cyan]{SPKR_MARKER}[/cyan] {escape(arg)} "
                "[dim](queue-prompt nothing is running — combined with the "
                "previous task; the model re-thinks from what is finished)[/dim]"
            )

            def _queue_prompt_run():
                try:
                    state["exit"] = run_task_chain(agent, config, text=arg,
                                                   console=sink_console,
                                                   queued_prompt=True) or state["exit"]
                except Exception as exc:
                    from .agent import _error_trace
                    _error_trace("worker crashed: %r" % (exc,))
            thread = threading.Thread(target=_queue_prompt_run, daemon=True)
            thread.start()
            return
        if pending is not None:
            if pending.get("kind") == "apikey":
                agent.resolve_api_key(user_input)
                if user_input:
                    sink_console.print("[green]👉 API key saved[/green]")
                else:
                    sink_console.print("[green]👉 skipped — no key entered[/green]")
                return
            if cmd in INSTANT_SLASH:
                # e.g. /auto during a pending approval must flip the mode,
                # not be treated as the denial instruction.
                _handle_slash(agent, config, user_input, console=sink_console)
                if cmd == "/auto" and agent.approval == "auto":
                    agent.resolve_approval("1")  # the current action no longer needs to ask
                return
            if not user_input:
                # bare Enter on the arrow-key menu: commit the selected option
                sel = pending.get("sel")
                choice = APPROVAL_CHOICES[0 if sel is None else sel]
                agent.resolve_approval(choice[0])
                sink_console.print(f"[green]👉 {choice[2:].strip()}[/green]")
                return
            agent.resolve_approval(user_input)
            answer = user_input.strip().lower()
            if answer == "" or answer.startswith("1") or answer in ("y", "yes"):
                sink_console.print("[green]👉 Yes[/green]")
            elif answer.startswith("2") or answer in ("a", "always"):
                sink_console.print("[green]👉 Yes, don't ask again this session[/green]")
            elif answer.startswith("3") or answer in ("n", "no"):
                sink_console.print("[red]👉 No[/red]")
            else:  # a typed instruction doubles as a denial
                sink_console.print(f"[red]👉 {user_input}[/red]")
            return
        if is_busy():
            if cmd in INSTANT_SLASH:
                # apply now (mid-task), instead of waiting in the queue
                if _handle_slash(agent, config, user_input, console=sink_console):
                    state["exit"] = True
                    app.exit()
                return
            agent.queue_input(user_input)
            sink_console.print(
                f"[cyan]{SPKR_MARKER}[/cyan] {escape(user_input)} "
                "[dim](added to the running task's context on its next step)[/dim]"
            )
            return
        if user_input.startswith("/") and cmd not in WORKER_SLASH:
            if _handle_slash(agent, config, user_input, console=sink_console):
                state["exit"] = True
                app.exit()
            return

        sink_console.print(f"[cyan]{SPKR_MARKER}[/cyan] {escape(user_input)}")

        def run():
            try:
                state["exit"] = run_task_chain(agent, config, text=user_input, console=sink_console) or state["exit"]
            except Exception as exc:
                from .agent import _error_trace
                _error_trace("worker crashed: %r" % (exc,))
                sink_console.print(f"[red]Internal error: {escape(type(exc).__name__)}: {escape(str(exc))}[/red]")
                state["exit"] = False
            state["thread"] = None
            app.invalidate()

        thread = threading.Thread(target=run, daemon=True)
        state["thread"] = thread
        thread.start()

    kb = KeyBindings()

    @kb.add("enter", eager=True)
    @kb.add("c-m", eager=True)
    def _(event):
        buffer = event.current_buffer
        comp = buffer.complete_state
        if comp is not None and comp.completions and comp.current_completion is not None:
            buffer.apply_completion(comp.current_completion)
        buffer.validate_and_handle()

    def _approval_menu_open() -> bool:
        # the ↑/↓ menu is for APPROVALS only; an API-key ask keeps the
        # arrows for caret moves in the input field
        p = agent._approval_pending
        return p is not None and p.get("kind") != "apikey"

    @kb.add("up", filter=Condition(_approval_menu_open))
    @kb.add("down", filter=Condition(_approval_menu_open))
    def _(event):
        # switch the highlighted option only — the input field stays untouched
        direction = 1 if event.key_sequence[-1].key == "down" else -1
        pending = agent._approval_pending
        current = pending.get("sel")
        if current is None:
            idx = 0 if direction > 0 else len(APPROVAL_CHOICES) - 1
        else:
            idx = min(len(APPROVAL_CHOICES) - 1, current + 1) if direction > 0 else max(0, current - 1)
        pending["sel"] = idx

    @kb.add("up", filter=Condition(lambda: not _approval_menu_open()))
    @kb.add("down", filter=Condition(lambda: not _approval_menu_open()))
    def _(event):
        # rewrite the prompt from the recall stack: ↑ previous submissions,
        # ↓ forward, past-newest returns the draft the field held
        prompt_stack_nav(event.current_buffer, event.key_sequence[-1].key, stack_nav_state)

    def _row_step() -> int:
        try:
            return max(1, os.get_terminal_size().lines - 3)
        except OSError:
            return 20

    @kb.add("escape", "m", eager=True)
    def _(event):
        app_state["mouse_on"] = not app_state["mouse_on"]
        if app_state["mouse_on"]:
            sink_console.print(
                "[dim]🖱 mouse mode ON — the wheel scrolls the log now; "
                "Alt+M back to text selection[/dim]"
            )
        else:
            sink_console.print(
                "[green]🖱 mouse mode OFF — drag to select and copy (Alt+M turns wheel-scrolling on)[/green]"
            )
        app.invalidate()

    @kb.add("pageup")
    def _(event):
        log["bias"] += _row_step()
        app.invalidate()

    @kb.add("pagedown")
    def _(event):
        log["bias"] = max(0, log["bias"] - _row_step())
        app.invalidate()

    @kb.add("end")
    def _(event):
        log["bias"] = 0
        app.invalidate()

    @kb.add("up", eager=True, filter=Condition(lambda: agent._approval_pending is None))
    @kb.add("down", eager=True, filter=Condition(lambda: agent._approval_pending is None))
    def _(event):
        # Terminals that translate the wheel into arrow keys (mouse reporting
        # off, selection mode) scroll the log through these same arrow keys.
        key = event.key_sequence[-1].key
        if key == "up":
            log["bias"] += 4
        else:
            log["bias"] = max(0, log["bias"] - 4)
        app.invalidate()

    @kb.add("escape")
    def _(event):
        # Esc×2 clears the prompt box; Esc×3 pauses the running task
        # (/continue resumes it). NOT eager: Alt+M shares the escape prefix,
        # so the processor waits briefly for a continuation before firing a
        # lone Esc here. Window: all taps within ~1.0s of the first.
        now = time.monotonic()
        if now - state["last_esc"] >= 1.0:
            state["last_esc"] = now  # tap 1: arm only
            state["esc_taps"] = 0
            return
        if state.get("esc_taps", 0) == 0:
            state["esc_taps"] = 1  # tap 2: clear the field, arm the pause tap
            buf = event.current_buffer
            if buf.document.text:
                buf.reset()
                app.invalidate()
        else:
            state["esc_taps"] = 0  # tap 3: pause
            state["last_esc"] = 0.0
            if agent._approval_pending is not None:
                agent.deny_pending()  # task pauses (declined), /continue resumes
                sink_console.print("[yellow]⏸ approval denied — /continue resumes the task[/yellow]")
            elif is_busy():
                agent.cancel_requested.set()  # pause after the current step
                sink_console.print("[yellow]⏸ pausing after the current step — /continue resumes the task[/yellow]")
            else:
                sink_console.print("[dim]nothing to pause[/dim]")

    @kb.add("c-c")
    def _(event):
        now = time.monotonic()
        if is_busy() or agent._approval_pending is not None:
            agent.cancel_requested.set()
            if agent._approval_pending is not None:
                agent.deny_pending()
            if now - state["last_ctrlc"] < 1.5:
                state["exit"] = True
                app.exit()
                return
            state["last_ctrlc"] = now
            sink_console.print("[dim]⏸ pausing after the current step — /continue resumes · Ctrl+C again to force-exit[/dim]")
            return
        state["exit"] = True
        app.exit()

    @kb.add("c-d", filter=Condition(lambda: not input_buffer.document.text.strip()))
    def _(event):
        if is_busy() or agent._approval_pending is not None:
            agent.cancel_requested.set()
            if agent._approval_pending is not None:
                agent.deny_pending()
            sink_console.print("[yellow]Task still running — Ctrl+C again to force-exit.[/yellow]")
            return
        state["exit"] = True
        app.exit()

    def _log_formatted():
        """Log text, with the echoed-prompt speaker marker swapped for the
        currently animating frame (the 0.4s poke invalidation drives it)."""
        t = _render_text()
        if not t:
            return ""
        hi = sel_state.get("hi")
        if hi:
            try:
                _frags = list(to_formatted_text(ANSI(t)))
                return _apply_selection(_frags, hi)
            except Exception as exc:
                _mouse_trace("apply FAILED %r" % (exc,))
                pass
        return ANSI(t)

    def _render_text() -> str:
        """The log text exactly as _log_formatted will render it (marker swapped)."""
        t = log["text"]
        if SPKR_MARKER in t:
            frame = SPKR_FRAMES[int(time.monotonic() * 3) % len(SPKR_FRAMES)]
            t = t.replace(SPKR_MARKER, frame)
        return t

    _line_cache = {"sig": None, "n": 0}

    def _content_lines() -> int:
        """Number of content lines the renderer will split out of the text —
        computed through the same to_formatted_text pipeline it uses."""
        t = _render_text()
        if not t:
            return 0
        sig = (len(t), t[-48:] if t else "")
        if _line_cache["sig"] != sig:
            try:
                joined = "".join(f[1] for f in to_formatted_text(ANSI(t)))
            except Exception:
                joined = t
            _line_cache["sig"] = sig
            _line_cache["n"] = joined.count("\n") + 1
        return _line_cache["n"]

    def _log_cursor():
        """Scroll drives off the logical cursor position: anchored to the last
        line for auto-scroll; PgUp moves the anchor up by the bias amount.
        Clamped to the rendered content so the renderer can never look up an
        out-of-range line."""
        n = _content_lines()
        if n <= 0:
            return Point(x=0, y=0)
        last = n - 1
        y = max(0, last - log["bias"]) if log["bias"] > 0 else last
        return Point(x=0, y=min(y, last))

    class _AutoHideScrollbar(ScrollbarMargin):
        """Scrollbar on the right edge, hidden while the log fits on screen."""

        def create_margin(self, window_render_info, width, height):
            if window_render_info.content_height <= window_render_info.window_height:
                return []
            return super().create_margin(window_render_info, width, height)

    class _ClampedText(FormattedTextControl):
        """cursor clamped to the line count of the content *this call*
        produced — stale anchors must never index past rendered lines."""

        def create_content(self, width, height):
            content = super().create_content(width, height)
            try:
                if content.line_count <= content.cursor_position.y:
                    content.cursor_position = Point(
                        x=0, y=max(0, content.line_count - 1)
                    )
            except Exception:
                pass
            return content

    _log_control = _ClampedText(
        text=_log_formatted, show_cursor=False, get_cursor_position=_log_cursor
    )

    def _force_repaint():
        """prompt_toolkit's diff-based repaint misses style-only changes
        (the selection highlight); clearing the previous screen forces the
        next draw to repaint everything."""
        try:
            app.renderer._last_screen = None
        except Exception:
            pass
        app.invalidate()

    sel_state = {"start": None, "hi": None, "anchor": None, "last_full": (0, 0)}

    def _mouse_trace(event_label, mouse_event=None):
        """Record every mouse event we receive in the per-run debug file so a
        failing drag on real hardware can be diagnosed afterwards."""
        from .debuglog import dlog
        if mouse_event is not None:
            dlog("mouse", "%s %s btn=%s pos=(%d,%d)" % (
                event_label, mouse_event.event_type.name, mouse_event.button,
                mouse_event.position.x, mouse_event.position.y))
        else:
            dlog("mouse", event_label)

    def _strip_ansi(text: str) -> str:
        import re as _re
        return _re.sub(
            r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][0-9A-B]?", "", text
        )

    def _selection_lines() -> list:
        """Log text the way it is rendered: speaker marker swapped, no ANSI."""
        return _strip_ansi(_render_text()).split("\n")

    def _apply_selection(frags, span):
        """Re-render formatted-text fragments with the selected span inverted.
        Cells are display columns; wide chars are covered if they overlap."""
        (y1, x1), (y2, x2) = span
        plain = bool(x2) or y1 != y2

        def selected(line, col, width=1):
            if line < y1 or line > y2:
                return False
            if y1 == y2:
                return x1 <= col <= x2
            if line == y1:
                return col >= x1
            if line == y2:
                return col <= x2
            return True

        out = []
        line, col = 0, 0
        for frag in frags:
            style, text = frag[0], frag[1]
            rest = frag[2:]
            cur_style, buf = style, ""
            for ch in text:
                if ch == "\n":
                    if buf:
                        out.append((cur_style, buf, *rest))
                        buf = ""
                    out.append((style, "\n", *rest))
                    line += 1
                    col = 0
                    cur_style = style
                    continue
                width = get_cwidth(ch) or 1
                want = selected(line, col, width) or (width > 1 and selected(line, col + width - 1))
                seg_style = (style + " reverse") if want else style
                if seg_style != cur_style:
                    if buf:
                        out.append((cur_style, buf, *rest))
                    cur_style, buf = seg_style, ch
                else:
                    buf += ch
                col += width
            if buf:
                out.append((cur_style, buf, *rest))
        return out


    def _copy_to_clipboard(text: str) -> bool:
        """System clipboard for the drag selection (pbcopy on macOS, xclip or
        wl-copy on Linux)."""
        import subprocess
        for cmd in (["pbcopy"], ["xclip", "-selection", "clipboard"], ["wl-copy"]):
            try:
                subprocess.run(cmd, input=text.encode("utf-8"), check=True, timeout=5)
                return True
            except (OSError, subprocess.SubprocessError):
                continue
        return False

    def _selection_text(a, b) -> str:
        """Extract the dragged region from the log (content line/col coords).

        The mouse position maps to the *rendered* text (no ANSI escapes, no
        speaker marker), so slicing must happen on that same plain text —
        otherwise styled lines get truncated."""
        (y1, x1), (y2, x2) = sorted([a, b])
        lines = _selection_lines()
        if y1 >= len(lines):
            return ""
        y2 = min(y2, len(lines) - 1)
        y1 = min(y1, y2)
        x1 = max(0, min(x1, len(lines[y1])))
        x2 = max(0, min(x2, len(lines[y2])))
        if y1 == y2:
            # inclusive end: the character under the release cell is kept,
            # and releasing past the end of a line keeps the last character
            return lines[y1][x1:x2 + 1]
        mid = lines[y1 + 1:y2]
        tail = lines[y2][:x2 + 1]
        return "\n".join([lines[y1][x1:], *mid, tail])

    def _log_mouse(mouse_event):
        """Mouse wheel scrolls the log; a left drag copies the selection to
        the clipboard. Capturing the mouse also stops the terminal from
        scrolling its own scrollback above the pinned banner."""
        from prompt_toolkit.mouse_events import MouseEventType, MouseButton
        _mouse_trace("log", mouse_event)
        et = mouse_event.event_type
        if et == MouseEventType.SCROLL_UP:
            log["bias"] += 5
        elif et == MouseEventType.SCROLL_DOWN:
            log["bias"] = max(0, log["bias"] - 5)
        elif et == MouseEventType.MOUSE_DOWN and mouse_event.button == MouseButton.LEFT:
            sel_state["anchor"] = None
            sel_state["start"] = (mouse_event.position.y, mouse_event.position.x)
        elif et == MouseEventType.MOUSE_MOVE and sel_state["start"] is not None:
            if sel_state["start"] == (mouse_event.position.y, mouse_event.position.x):
                return None  # pointer hasn't left the press cell yet
            sel_state["hi"] = None   # highlight clears when a new drag moves
            # Blank cells (empty lines, padding) have no position data and
            # arrive as a fake (0,0) — ignore them so the highlight can't
            # collapse while sweeping across empty area.
            if mouse_event.position == Point(0, 0) and sel_state["start"] != (0, 0):
                return None
            # live highlight while the drag is in progress (1003h any-motion
            # tracking is enabled by prompt_toolkit)
            if sel_state.get("anchor") == "bottom":
                sel_state["hi"] = tuple(sorted([
                    (mouse_event.position.y, mouse_event.position.x),
                    sel_state["last_full"]]))
            else:
                sel_state["hi"] = tuple(sorted([
                    sel_state["start"],
                    (mouse_event.position.y, mouse_event.position.x)]))
            _force_repaint()
            return None
        elif et == MouseEventType.MOUSE_UP and sel_state["start"] is not None:
            pos = (mouse_event.position.y, mouse_event.position.x)
            if pos == Point(0, 0) and sel_state["start"] != (0, 0):
                # released over blank area — finish with the last real span
                _finish_selection()
            elif sel_state.get("anchor") == "bottom":
                sel_state["hi"] = tuple(sorted([pos, sel_state["last_full"]]))
                _finish_selection(sel_state["hi"])
            elif sel_state.get("anchor") == "top":
                sel_state["hi"] = tuple(sorted([(0, 0), pos]))
                _finish_selection(sel_state["hi"])
            else:
                span = tuple(sorted([sel_state["start"], pos])) if pos != sel_state["start"] else None
                _finish_selection(span)
            return None
        else:
            return NotImplemented
        app.invalidate()
        return None

    def _finish_selection(_span=None):
        """Complete a drag: copy silently, keep the region highlighted.
        `_span` given by an in-log release; otherwise use the last motion
        position (releases that land in a neighbouring window)."""
        if _span is None:
            _span = sel_state.get("hi")
        elif _span == sel_state.get("hi"):
            pass
        start = sel_state["start"]
        sel_state["start"] = None
        if start is None or not _span or _span[0] == _span[1]:
            sel_state["hi"] = None
            return
        data = _selection_text(_span[0], _span[1])
        _mouse_trace("finish len=%d" % len(data))
        if data.strip():
            # copy silently — nothing goes into the log; the highlight is
            # the feedback (⌘C/Ctrl+C from a native selection also works
            # via Alt+M mode).
            _copy_to_clipboard(data)
            sel_state["hi"] = _span
            _force_repaint()
        else:
            sel_state["hi"] = None

    def _outside_mouse(mouse_event):
        """A drag released over a neighbouring window (banner, caret, etc.)
        still completes the selection."""
        from prompt_toolkit.mouse_events import MouseEventType
        if mouse_event.event_type == MouseEventType.MOUSE_UP and sel_state["start"] is not None:
            _finish_selection()
        return None

    def _banner_mouse(mouse_event):
        """Banner anchors a selection at the very top of the log: a drag that
        *starts* on the banner (its edge is right above the first log line)
        still selects from the first character down into the log."""
        from prompt_toolkit.mouse_events import MouseEventType, MouseButton
        _mouse_trace("banner", mouse_event)
        et = mouse_event.event_type
        if et == MouseEventType.MOUSE_DOWN and mouse_event.button == MouseButton.LEFT:
            sel_state["hi"] = None
            sel_state["anchor"] = "top"
            sel_state["start"] = (0, 0)
        elif et == MouseEventType.MOUSE_UP:
            _finish_selection()
        return None

    def _status_mouse(mouse_event):
        """Status line anchors a selection at the very end of the log, so a
        drag that *starts* below the last line reaches the full stop."""
        from prompt_toolkit.mouse_events import MouseEventType, MouseButton
        _mouse_trace("status", mouse_event)
        et = mouse_event.event_type
        if et == MouseEventType.MOUSE_DOWN and mouse_event.button == MouseButton.LEFT:
            sel_state["hi"] = None
            sel_state["anchor"] = "bottom"
            sel_state["start"] = (0, 0)  # placeholder; span driven by last_full
            lines = _selection_lines()
            last = max(0, len(lines) - 2)  # ignore the trailing empty line
            sel_state["last_full"] = (last, len(lines[last]))
        elif et == MouseEventType.MOUSE_UP:
            _finish_selection()
        return None

    _log_control.mouse_handler = _log_mouse


    log_window = Window(
        content=_log_control,
        wrap_lines=True,
        right_margins=[_AutoHideScrollbar(display_arrows=True)],
    )
    _status_control = FormattedTextControl(text=status_control_text, show_cursor=False)
    _status_control.mouse_handler = _status_mouse
    status_window = Window(
        content=_status_control,
        dont_extend_height=True,  # pinned: never grows, so no drift with log size
    )

    def _box_row(left: str, right: str) -> VSplit:
        """One-row horizontal rule with rounded corners (top: ╭─╮, bottom: ╰─╯)."""
        return VSplit([
            Window(char=left if left else " ", style="class:border", width=D.exact(1), height=D.exact(1)),
            Window(char="─", style="class:border", width=D(weight=1), height=D.exact(1)),
            Window(char=right if right else " ", style="class:border", width=D.exact(1), height=D.exact(1)),
        ])

    input_window = Window(
        content=BufferControl(buffer=input_buffer, lexer=SlashFirstTokenLexer()),
        wrap_lines=True,
        width=D(weight=1),
        height=D(min=1),
    )
    caret_window = Window(
        content=FormattedTextControl(text=[("class:caret", "›")], show_cursor=False),
        width=D.exact(2),
    )

    def _input_row_height() -> int:
        """Box height = how many lines the typed text actually wraps to."""
        try:
            content = input_window.content.create_content(
                width=max(4, cols - 5), height=8
            )
            return max(1, min(content.line_count, 8))
        except Exception:
            return 1

    # Claude-style input box: side rails share the row's full height, so they
    # stay continuous when long input soft-wraps to extra lines.
    input_row = VSplit(
        [
            Window(char="│", style="class:border", width=D.exact(1)),
            Window(char=" ", width=D.exact(1)),
            caret_window,
            input_window,
            Window(char="│", style="class:border", width=D.exact(1)),
        ],
        # exact height each pass: grows with wrapped input, absorbs nothing else
        height=lambda: _input_row_height(),
    )
    def _banner_text():
        """The taca banner, pinned at the top: re-rendered live so it also
        reflows on terminal resize. It is NOT part of the scrolling log."""
        import io

        try:
            width = app.output.get_size().columns
        except Exception:
            width = cols
        def _ctx_label(n):
            if n >= 1048576 and n % 1048576 == 0:
                return "%dM" % (n // 1048576)
            if n % 1024 == 0:
                return "%dk" % (n // 1024)
            return str(n)

        turns = agent.config.max_turns
        extra = int(getattr(agent.config, "max_auto_continues", 0) or 0)
        buf = io.StringIO()
        Console(file=buf, force_terminal=True, color_system="256", width=max(20, width)).print(
            Panel(
                "[bold magenta]Taca CLI[/bold magenta] [dim]" + __version__ + "[/dim]\n"
                f"model [cyan]{agent.model}[/cyan] · approval [magenta]{agent.approval}[/magenta] · "
                f"turns [cyan]{turns}({extra} auto)[/cyan] · ctx [cyan]{_ctx_label(agent.config.num_ctx)}[/cyan] · "
                f"workspace [cyan]{agent.workspace}[/cyan]\n"
                "[dim]/help for commands · type freely while working (it queues) · "
            "wheel/PgUp/PgDn scroll · drag = copy · Alt+M = native select[/dim]",
                border_style="magenta",
                title="taca",
            )
        )
        return ANSI(buf.getvalue() + "\n")  # one blank spacer line under the banner

    _banner_control = FormattedTextControl(text=_banner_text, show_cursor=False)
    _banner_control.mouse_handler = _banner_mouse
    top_window = Window(
        content=_banner_control,
        dont_extend_height=True,
    )

    layout = HSplit([
        top_window,   # pinned banner at the very top
        log_window,   # scrollable space between the banner and the input box
        status_window,  # working/approval/queued hints sit right above the box
        # Claude-style: typing '/' pops the command list right above the box
        CompletionsMenu(max_height=6, scroll_offset=1, extra_filter=has_completions),
        _box_row("╭", "╮"),
        input_row,
        _box_row("╰", "╯"),
    ])
    app = Application(
        layout=Layout(layout), key_bindings=kb, style=REPL_STYLE, full_screen=True,
        # mouse reporting on: the wheel scrolls the log instead of the terminal
        # dragging the whole alternate screen into its scrollback. Alt+M toggles
        # it off for text selection/copy.
        mouse_support=Condition(lambda: app_state["mouse_on"]),
    )
    # how long a lone Esc waits for a continuation (Alt+M) before firing —
    # also bounds the Esc-Esc double-press detection below
    app.timeoutlen = 0.4

    # finalize drags released over the input box / caret columns
    _input_orig_mouse = input_window.content.mouse_handler
    def _input_mouse(mouse_event):
        from prompt_toolkit.mouse_events import MouseEventType as _MET
        try:
            return _input_orig_mouse(mouse_event)
        finally:
            if mouse_event.event_type == _MET.MOUSE_UP and sel_state["start"] is not None:
                _finish_selection()
    input_window.content.mouse_handler = _input_mouse
    caret_window.content.mouse_handler = _outside_mouse

    def _poke():
        """Invalidate the UI every 0.4s; must survive app teardown and any
        transient error, or the spinner/status freezes mid-task."""
        from .debuglog import dlog
        while True:
            try:
                app.invalidate()
            except Exception as exc:
                dlog("poke", "invalidate failed: %r" % (exc,))
            time.sleep(0.4)

    threading.Thread(target=_poke, daemon=True).start()

    # A /resume <name> via the --resume flag already replaced the context in
    # main(); don't clobber it with the workspace autosave here.
    if config.autosave_session and not state.get("fresh") and not resume_loaded:
        resumed = load_session(agent)
        if resumed > 1:
            sink_console.print(
                f"[green]resumed last session — {resumed} messages "
                f"({session_path(agent.workspace)})[/green]\n"
                "[dim]/clear starts over; model restored to the saved one.[/dim]"
            )
    app.run()  # returns when the exit flag is set

    # alt-screen is restored by prompt_toolkit; final chatter on the real console
    if config.autosave_session:
        save_session(agent)
    if agent.cancel_requested.is_set() and agent._approval_pending is not None:
        agent.deny_pending()
    _exit_unload(agent, config)
    if state["exit"]:
        real_console.print("[dim]bye.[/dim]")
    from .debuglog import shutdown_info
    shutdown_info(cancelled=bool(agent.cancel_requested.is_set()))


def _handle_slash(agent: Agent, config: TacaConfig, line: str, console=None) -> bool:  # returns True to exit
    console = console or agent.console
    parts = line.split(maxsplit=1)
    command, argument = parts[0].lower(), (parts[1].strip() if len(parts) > 1 else "")

    if command == "/queue":
        # queue ops are instant and safe mid-task / mid-approval: they only
        # touch the pending-queue deque, never the conversation
        sub = argument.strip().lower()
        if sub in ("clear", "c"):
            n = len(agent._queue)
            agent._queue.clear()
            console.print(
                f"[green]Queue cleared — {n} queued message(s) discarded.[/green]"
                if n else "[cyan]Queue is already empty.[/cyan]")
        elif sub == "poll":
            if agent._queue:
                item = str(agent._queue.pop())  # LIFO: the newest queued first
                left = len(agent._queue)
                console.print(f"[green]Popped newest queued message:[/green] "
                              f"{escape(item)}")
                console.print(f"[dim]{left} message(s) still queued.[/dim]"
                              if left else "[dim]Queue is now empty.[/dim]")
            else:
                console.print("[cyan]Queue is empty — nothing to poll.[/cyan]")
        else:
            if agent._queue:
                console.print(f"[cyan]Queue ({len(agent._queue)}):[/cyan]")
                # newest first — the order /queue poll pops them
                for i, item in enumerate(reversed(agent._queue), 1):
                    console.print(f"  {i}. {escape(str(item))}")
            else:
                console.print("[cyan]Queue is empty.[/cyan]")
            console.print("[dim]Usage: /queue clear — drop all · "
                          "/queue poll — discard one (newest first)[/dim]")
        return False

    if command == "/turn":
        value = argument.strip()
        if value.isdigit():
            n = max(1, min(500, int(value)))
            agent.config.max_turns = n
            config.save()
            console.print(f"[green]Turn budget set to {n} "
                          "(tool round-trips per task) — saved.[/green]")
        else:
            console.print(f"[cyan]current turns: {config.max_turns}[/cyan] — use /turn <n>")
        return False
    if command == "/context":
        parse = (argument.strip().lower() or "")
        sizes = {"8k": 8192, "16k": 16384, "32k": 32768, "64k": 65536,
                 "128k": 131072, "256k": 262144, "512k": 524288,
                 "1m": 1048576}
        if parse in sizes:
            agent.set_context(sizes[parse])
            config.save()
            console.print(f"[dim]saved to {config_path()} [/dim]" if False else "[dim]saved to ~/.taca/config.json[/dim]")
        elif not parse:
            console.print(f"[cyan]current context: {config.num_ctx} tokens[/cyan] — choose with /context 8k|16k|32k|64k|128k|256k|512k|1M")
        elif parse.isdigit():
            agent.set_context(int(parse))
            config.save()
        else:
            console.print(f"[red]Unknown size '{escape(parse)}'[/red] — use /context 8k|16k|32k|64k|128k|256k|512k|1M")
        return False
    if command == "/github":
        from .about import open_link
        console.print("[green]Opening the creator's github…[/green]")
        console.print("[dim]%s[/dim]" % open_link("github"))
        return False
    if command == "/coffee":
        # TACA says: the QR card lands in the terminal FIRST, then the browser;
        # TACA says: `/coffee link` skips the art and opens the page directly
        from .about import open_coffee, open_link, print_coffee
        if argument.strip().lower() in ("link", "open", "url", "browser"):
            console.print("[green]Opening the creator's Buy me a coffee…[/green]")
            console.print("[dim]%s[/dim]" % open_coffee())
            return False
        if print_coffee(console):
            console.print("[dim]scan the QR above · %s[/dim]" % open_link("coffee"))
            return False
        console.print("[green]Opening the creator's Buy me a coffee…[/green]")
        console.print("[dim]%s[/dim]" % open_link("coffee"))
        return False
    if command == "/about":
        from .about import open_link, print_about
        arg = argument.strip().lower()
        if arg in ("github", "gh", "site"):
            console.print("[green]Opening %s…[/green]" % "github")
            console.print("[dim]%s[/dim]" % open_link(arg))
        elif arg in ("coffee", "buymeacoffee", "bmc"):
            console.print("[green]Opening buy me a coffee…[/green]")
            console.print("[dim]%s[/dim]" % open_link(arg))
        elif arg:
            console.print("[red]Unknown link '%s'[/red] — /about github or /about coffee"
                          % escape(arg))
        else:
            print_about(console)
        return False
    if command in ("/exit", "/quit"):
        console.print("[dim]bye.[/dim]")
        return True
    if command == "/compact":
        if agent.busy:
            console.print("[yellow]Busy — compaction queued instead of run now.[/yellow]")
            agent.compact()
        else:
            agent.compact()
        _idle_unload(agent, config)
    elif command == "/init":
        from .agent import INIT_TASK_PROMPT
        console.print("[dim]Analyzing the codebase → TACA.md (build commands, "
                      "architecture, conventions). This is a full agent task; "
                      "approve the write when asked.[/dim]")
        agent.run(INIT_TASK_PROMPT)
        _idle_unload(agent, config)
    elif command == "/session":
        if argument:
            try:
                path = save_session_named(agent, argument)
                console.print(f"[green]Snapshot saved as '{argument}' → {path}[/green]")
            except ValueError as exc:
                console.print(f"[red]{exc}[/red]")
        else:
            console.print(f"[green]Session saved → {session_path(agent.workspace)}[/green]")
        save_session(agent)  # keep the workspace autosave current too
    elif command == "/resume":
        from pathlib import Path as _Path

        if agent.busy or agent._approval_pending is not None:
            console.print("[yellow]Finish or cancel the current task before resuming another session.[/yellow]")
        elif not argument:
            # no argument: resume the LATEST saved session that is not this
            # workspace's own autosave slot; `list` keeps the listing view
            sessions = list_sessions()
            current = session_path(agent.workspace)
            others = [x for x in sessions if x["path"] != current]
            if argument.lower() == "" and others:
                from .agent import load_session_from_path
                count = load_session_from_path(agent, others[0]["path"])
                if count > 0:
                    console.print(f"[green]Resumed latest session '{_Path(others[0]['path']).stem}' — "
                                  f"{count} messages. (/resume list to browse)[/green]")
                else:
                    console.print("[red]Could not load the latest session.[/red]")
            elif not sessions or not others:
                console.print("[yellow]No other saved sessions — /session <name> creates one. "
                              "(this workspace autosaves itself on exit)[/yellow]")
            else:
                console.print("[cyan]Saved sessions:[/cyan]")
                for i, sess in enumerate(sessions, 1):
                    label = sess["name"] or sess["workspace"]
                    marker = " ←live" if _Path(sess["path"]) == current else ""
                    console.print(
                        f"  {i}. [cyan]{label}[/cyan][dim] · {sess['saved_at'][:16]} "
                        f"· {sess['messages']} msgs{marker}[/dim]"
                    )
                console.print("[dim]resume with: /resume <number> or /resume <name>[/dim]")
        else:
            target = None
            if argument.isdigit():
                sessions = list_sessions()
                if 1 <= int(argument) <= len(sessions):
                    target = sessions[int(argument) - 1]["path"]
            if target is None:
                try:
                    candidate = named_session_path(argument)
                except ValueError:
                    console.print(f"[red]Bad session name: {argument}[/red]")
                    candidate = None
                if candidate is not None and candidate.is_file():
                    target = candidate
            if target is None:
                console.print(f"[red]No saved session matches '{argument}'.[/red] Try /resume (list).")
            else:
                count = load_session_from_path(agent, target)
                if count <= 0:
                    console.print(f"[red]Could not resume {escape(str(target))}[/red]")
                else:
                    console.print(
                        f"[green]Resumed '{_Path(target).stem}' — {count} messages now in "
                        "context. The live session autosaves on exit overwrites the "
                        "workspace slot; named snapshots stay until re-saved.[/green]"
                    )
    elif command == "/clear":
        # wipe the on-screen history too (banner + scrollback); the
        # "cleared" notes below land in the fresh log
        getattr(agent, "ui_reset", lambda: None)()
        agent.clear()
        removed = []
        path = session_path(agent.workspace)
        if path.is_file():
            path.unlink()
            removed.append("this workspace's autosave")
        try:
            for named in path.parent.glob("named-*.json"):
                named.unlink()
                removed.append("named snapshots")
        except (OSError, ValueError):
            pass
        if removed:
            console.print(
                "[dim]" + ", ".join(sorted(set(removed))) + " removed — nothing of the "
                "current session resumes next start.[/dim]"
            )
        if config.autosave_session:
            save_session(agent)  # persists the emptiness so /clear sticks
    elif command in ("/model", "/models"):
        if command == "/models" or not argument:
            models = agent.list_models()
            if models:
                for name in models:
                    marker = "→" if name == agent.model else " "
                    console.print(f"  {marker} [cyan]{name}[/cyan]")
            agent.console.print(f"current: [cyan]{agent.model}[/cyan]")
        else:
            agent.set_model(argument)
    elif command == "/auto":
        agent.approval = "auto"
        console.print("[yellow]Auto-approval ON — destructive actions run without confirmation.[/yellow]")
    elif command == "/base-url":
        agent.set_base_url(argument)
    elif command == "/api":
        agent.set_api_key(argument)
    elif command == "/reset":
        agent.reset_settings()
    elif command == "/ask":
        agent.approval = "ask"
        agent.trust_session = False
        console.print("[green]Confirmations back on — every destructive action will ask.[/green]")
    elif command == "/continue":
        agent.resume()
        _idle_unload(agent, config)
    elif command == "/unload":
        agent.unload_model()
        console.print(f"[green]Asked {agent.model} to release its RAM (Ollama).[/green]")
    elif command == "/uninstall":
        return _uninstall_taca(console, argument)
    elif command == "/tools":
        from .tools import TOOLS_BY_NAME

        for name, spec in TOOLS_BY_NAME.items():
            flag = " [yellow](approval)[/yellow]" if spec.destructive else ""
            console.print(f"  [cyan]{name}[/cyan]{flag} [dim]— {spec.description}[/dim]")
    elif command == "/help":
        _print_help(console)
    else:
        console.print(f"[red]Unknown command {command}.[/red] Try /help.")
    return False


def _uninstall_rc_candidates() -> list:
    home = Path.home()
    return [home / ".zshrc", home / ".zprofile", home / ".bashrc",
            home / ".bash_profile", home / ".profile",
            home / ".config" / "fish" / "config.fish"]


def _remove_taca_path_block() -> list:
    """Remove the installer's markered PATH block from every rc file. Returns
    the files that changed."""
    changed = []
    for rc in _uninstall_rc_candidates():
        if not rc.is_file():
            continue
        lines = rc.read_text(encoding="utf-8", errors="replace").splitlines()
        out, skip = [], False
        removed = False
        for ln in lines:
            if "# >>> taca-cli >>>" in ln:
                skip, removed = True, True
                continue
            if "# <<< taca-cli <<<" in ln:
                skip = False
                continue
            if not skip:
                out.append(ln)
        if removed:
            rc.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")
            changed.append(rc)
    return changed


def _find_install_dir(exe_path) -> Path | None:
    """The taca install directory, from the running python: the venv root's
    parent (…/<install>/.venv/bin/python). None when not a venv install.

    NEVER .resolve() the executable: on macOS the venv python is a symlink
    into Python3.framework, and resolving it dissolves the .venv directory
    that marks the install root — /uninstall then always reported "running
    outside a .venv" even for a healthy install. Match on the raw path
    first, and only fall back to the resolved one."""
    exe = Path(exe_path)
    for candidate in (exe.absolute(), exe.resolve()):
        for parent in candidate.parents:
            if parent.name == ".venv":
                return parent.parent
            # stop before walking into site-packages of a foreign prefix
            if parent.name == "site-packages":
                break
    return None


def _do_uninstall(console) -> bool:
    """Physically remove the installation: app dir, launcher symlink, rc PATH
    block. `~/.taca` (config/sessions) is NOT touched here."""
    import os as _os
    import sys as _sys
    install_dir = _find_install_dir(_sys.executable)
    if install_dir is None:
        console.print(
            "[red]/uninstall could not locate an install directory "
            "(running outside a .venv?).[/red] "
            "Remove it manually: bash install.sh uninstall (from the source, "
            "with TACA_INSTALL_DIR set to your install path).")
        return False
    if (install_dir / ".git").exists():
        # a dev/source checkout running via its own .venv (editable install):
        # deleting a repo is the user's decision, never this command's
        console.print(
            f"[yellow]{install_dir} is a SOURCE/DEV checkout (it has .git) — "
            "/uninstall refuses to delete a git repository. Use it from an "
            "installed taca (curl|bash install), or run "
            "`bash install.sh uninstall` from the checkout yourself to keep "
            "the source.[/yellow]")
        return False
    if not install_dir.exists():
        console.print(f"[yellow]Install directory already gone: {install_dir}[/yellow]")
    # the launcher symlink must be judged BEFORE the target disappears
    links = []
    bin_dir = Path(_os.environ.get("TACA_BIN_DIR", str(Path.home() / ".local/bin")))
    link = bin_dir / "taca"
    if link.is_symlink():
        try:
            inside = _find_install_dir(_os.readlink(str(link)).replace("bin/taca", "bin/python"))
        except OSError:
            inside = None
        # compare resolved: the link string and sys.executable can sit under
        # differently-realized paths (macOS /tmp -> /private/tmp) for the SAME
        # directory - string equality would keep the symlink alive
        if inside is not None and inside.resolve() == install_dir.resolve():
            links.append(link)
    for rc in _remove_taca_path_block():
        console.print(f"[green]Removed the taca PATH block from {rc}[/green]")
    import shutil as _shutil
    for link in links:
        link.unlink()
        console.print(f"[green]Removed {link}[/green]")
    _shutil.rmtree(install_dir, ignore_errors=False)
    console.print(f"[green]Removed {install_dir}[/green]")
    return True


def _uninstall_taca(console, argument: str) -> bool:
    """Slash /uninstall: the two-step confirmation guards rm -rf."""
    low = (argument or "").strip().lower()
    if low not in ("confirm", "confirm all"):
        console.print("[yellow]/uninstall removes EVERYTHING taca installed:[/yellow]")
        console.print("  · the app directory (venv + code)")
        console.print("  · the launcher symlink (~/.local/bin/taca)")
        console.print("  · the PATH block added to your shell rc files")
        console.print("  · with `all`: ALSO ~/.taca (config, sessions, logs)")
        console.print('[dim]Nothing is removed yet — retype:[/dim] '
                      '[bold]/uninstall confirm[/bold]   '
                      '(or [bold]/uninstall confirm all[/bold] to include ~/.taca)')
        return False
    wipe_home = (low == "confirm all")
    if not _do_uninstall(console):
        return False
    home = Path.home() / ".taca"
    if wipe_home:
        if home.exists():
            import shutil as _shutil
            _shutil.rmtree(home, ignore_errors=True)
            console.print("[green]Removed ~/.taca (config, sessions, logs).[/green]")
    else:
        # ASCII only in these two prints: they are emitted AFTER the venv was
        # deleted, and rich lazily imports its vendored unicode tables from
        # the now-missing site-packages on the first wide glyph (em-dash is
        # enough) - a crash printed after a successful uninstall.
        console.print(f"[dim]Kept {home} (config & saved sessions) - "
                      "delete manually if wanted, or /uninstall confirm all.[/dim]")
    console.print("[green]taca-cli uninstalled. Goodbye.[/green]")
    # our own venv is gone — leave the running process cleanly
    return True


def _exit_unload(agent: Agent, config: TacaConfig) -> None:
    """Ask Ollama to release the model when the CLI leaves."""
    if config.unload_on_exit:
        agent.unload_model()


def _idle_unload(agent: Agent, config: TacaConfig) -> None:
    """Release the model after every response (opt-in via config)."""
    if config.unload_on_idle:
        agent.unload_model()


def _start_unload_watchdog(agent: Agent, config: TacaConfig) -> None:
    """Companion process: unloads the model even if taca dies unexpectedly."""
    if not config.unload_on_exit:
        return
    src_dir = Path(__import__("taca_cli").__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": str(src_dir)}
    if os.name == "nt":
        # TACA says: start_new_session is POSIX-only — on Windows spawn fully
        # detached instead (DETACHED_PROCESS + a new process group is the twin
        # semantics: the watchdog survives the console closing).
        creation = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        creation = 0
    with open(os.devnull, "wb") as devnull:
        subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            [sys.executable, "-m", "taca_cli.watchdog", str(os.getpid()), agent.model, config.base_url],
            env=env,
            stdout=devnull,
            stderr=devnull,
            creationflags=creation,
            start_new_session=(os.name != "nt"),
        )


def _install_death_handlers(agent: Agent) -> None:
    """kill/closing the terminal still frees the model (SIGKILL covered by watchdog)."""

    def handler(signum, frame):
        agent.unload_model()
        os._exit(0)

    # TACA says: SIGHUP exists on POSIX only — Windows has just SIGTERM
    # (live 2026-12-28 Windows crash: `taca` died in main() with
    # "module 'signal' has no attribute 'SIGHUP'" because the tuple was
    # evaluated BEFORE the try below). getattr each name at loop time so a
    # missing signal is skipped, never a crash at startup.
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, handler)
        except (OSError, ValueError):
            pass


def _print_help(console=None) -> None:
    console = console or agent.console
    lines = "\n".join(
        f"  [cyan]{cmd}[/cyan]  [dim]{desc}[/dim]" for cmd, desc in SLASH_COMMANDS.items()
    )
    console.print(Panel(lines, border_style="magenta", title="commands"))


if __name__ == "__main__":
    app()
