"""The agent loop: streaming chat with multi-turn tool calling.

Runs on a worker thread while prompt_toolkit owns the terminal input; every
line the user types lands either at the running-task queue or at an approval
prompt.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path
from typing import Callable

from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI, RateLimitError
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn
from rich.prompt import Confirm
from rich.text import Text

from .config import TacaConfig
from .tools import OPENAI_TOOL_SPECS, TOOLS_BY_NAME
from .tools.base import ToolError, truncate

MAX_RETRIES = 5
MAX_TOOL_RESULT_CHARS = 30_000
RETRYABLE = (APIConnectionError, APITimeoutError, RateLimitError)


def _error_trace(message: str) -> None:
    """Record task failures/give-ups into the per-run debug log file."""
    from .debuglog import dlog
    dlog("error", message)


def _looks_like_server_error(text: str) -> bool:
    """Detect in-band errors some backends stream as assistant content."""
    t = (text or "").strip().lower()
    return t.startswith("apierror") or t.startswith("error:") or "function_calls wrapper" in t


def _fmt_elapsed(seconds: float) -> str:
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


SYSTEM_PROMPT_TEMPLATE = """\
You are Taca, an agentic coding assistant running in the terminal. \
You work on the user's project at {workspace}.

Guidelines:
- Use the provided tools to inspect and modify files. Paths are workspace-relative.
- On a new or large codebase, run `map_project` FIRST — its compact symbol
  index answers "what is this project / where does X live" in one call; use
  `read_file` slices and `grep_search` for the rest instead of many blind
  `list_dir` round-trips.
- New projects always live in a folder named after the project. Prefer the \
`create_project` tool when a template fits; for other stacks, create that \
folder yourself (write paths like `my-project/...`) and never scatter project \
files in the workspace root.
- After changes, verify them (run tests via run_shell, or scan_errors).
- For edits, re-read the target region first and copy `old_string` exactly.
- Keep prose short; let tools do the talking. Stop when the task is done.\
"""


def system_prompt_for(workspace) -> str:
    prompt = SYSTEM_PROMPT_TEMPLATE.format(workspace=workspace)
    return prompt


def session_path(workspace: Path) -> Path:
    """Per-workspace conversation file under ~/.taca/sessions/."""
    key = hashlib.sha1(str(Path(workspace)).encode()).hexdigest()[:12]
    base = Path(__import__("os").environ.get("TACA_HOME", Path.home() / ".taca")).expanduser() / "sessions"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"{key}.json"


def save_session(agent: "Agent") -> None:
    """Persist the conversation so the next taca run can pick up where we left."""
    try:
        payload = {
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "workspace": str(agent.workspace),
            "model": agent.model,
            "messages": agent.messages,
            "queue": [],  # queued input is session-local; never persisted
        }
        session_path(agent.workspace).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass  # best-effort persistence


def _sessions_base() -> Path:
    base = Path(os.environ.get("TACA_HOME", str(Path.home() / ".taca"))).expanduser() / "sessions"
    base.mkdir(parents=True, exist_ok=True)
    return base


def named_session_path(name: str) -> Path:
    """Named snapshot path for /session <name> (shared across workspaces)."""
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-").lower()
    if not safe:
        raise ValueError("Session name needs at least one letter, digit, - or _")
    return _sessions_base() / f"named-{safe}.json"


def save_session_named(agent: "Agent", name: str) -> Path:
    """Explicit /session <name> snapshot of the live conversation."""
    path = named_session_path(name)
    payload = {
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "name": name,
        "workspace": str(agent.workspace),
        "model": agent.model,
        "messages": agent.messages,
        "queue": [],  # session-local
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def list_sessions() -> list[dict]:
    """All saved session files, newest first: workspace autosaves + named."""
    out = []
    base = _sessions_base()
    for p in sorted(base.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        out.append({
            "path": p,
            "name": str(data.get("name") or ""),
            "workspace": str(data.get("workspace") or ""),
            "saved_at": str(data.get("saved_at") or ""),
            "messages": len(data.get("messages") or []),
        })
    return out


def load_session_from_path(agent: "Agent", path) -> int:
    """Restore any saved session file into the live agent; returns msg count."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        messages = data.get("messages") or []
        if not isinstance(messages, list):
            return 0
        agent._queue.clear()  # a resumed session never resurrects queued input
        agent.messages = messages
        if isinstance(data.get("model"), str) and data["model"]:
            agent.model = data["model"]
        agent._repair_tool_pairs()
        agent.ensure_system()
        return len(agent.messages)
    except Exception:
        return 0


def load_session(agent: "Agent") -> int:
    """Restore the saved conversation for this workspace; returns message count."""
    try:
        path = session_path(agent.workspace)
        if not path.is_file():
            return 0
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("workspace") != str(agent.workspace):
            return 0
        messages = data.get("messages") or []
        if not isinstance(messages, list):
            return 0
        agent.messages = messages
        if isinstance(data.get("model"), str) and data["model"]:
            agent.model = data["model"]
        agent._repair_tool_pairs()
        agent.ensure_system()
        return len(agent.messages)
    except Exception:
        return 0


class Agent:
    def __init__(
        self,
        config: TacaConfig,
        console: Console,
        workspace: str | Path | None = None,
    ) -> None:
        self.config = config
        self.console = console
        self.workspace = Path(workspace or Path.cwd()).resolve()
        self.model = config.model
        self.approval = config.approval_mode
        self.messages: list[dict] = []
        self._api_failed = False
        self._denied = False
        self.trust_session = False  # "don't ask again this session"
        self.awaiting_continue = False
        self.busy = False  # a task is executing (written from the worker thread)
        self.cancel_requested = threading.Event()
        self._approval_pending: dict | None = None
        self._decline_note: str | None = None
        self._nudge_index: int | None = None
        self._last_parse_error: str | None = None
        self._ctx_ensured = False
        self._ctx_ensuring = False
        self._compacting = False
        self._compacting_label = ""
        self._compacting_started = 0.0
        self._started_at: float | None = None
        self._queue: deque[str] = deque()
        self.client = OpenAI(base_url=config.base_url, api_key=config.api_key, timeout=600)
        self._last_activity = time.monotonic()
        self._keep_alive_watch()

    # -- status for the prompt toolbar -----------------------------------------

    def working_label(self) -> str:
        """Status line for prompt_toolkit's bottom toolbar."""
        if self._approval_pending is not None:
            return "⏸ awaiting approval — reply 1 / 2 / 3 (or an instruction) and press Enter"
        if self.busy and self._started_at is not None:
            return f"working… {_fmt_elapsed(time.monotonic() - self._started_at)}"
        return ""

    # -- public entry ---------------------------------------------------------

    def run(self, user_input: str) -> None:
        """Run one user request to completion (multi-turn tool loop)."""
        self._denied = False
        self._continuations = 0
        self._saw_tool_turn = False
        self.busy = True
        self._started_at = time.monotonic()
        self.cancel_requested.clear()
        self.messages.append({"role": "user", "content": user_input})
        self._enforce_budget()
        max_turns = self.config.max_turns
        auto_left = max(0, int(getattr(self.config, "max_auto_continues", 3)))
        auto_used = 0
        cancelled = False
        try:
            while True:
                for _turn in range(1, max_turns + 1):
                    if self.cancel_requested.is_set():
                        cancelled = True
                        break
                    self._enforce_budget()
                    text, tool_calls = self._chat_stream()
                    if not tool_calls:
                        if not text:
                            # empty response could be a transient server hiccup;
                            # drop the user message so /continue can retry cleanly
                            self.messages.pop()
                            return
                        self.messages.append({"role": "assistant", "content": text})
                        # A turn that ends mid-sentence (e.g. 'now wiring a testable
                        # "') usually means the engine swallowed its tool call — the
                        # chain would idle with the task unfinished. Nudge the model
                        # to continue and re-emit the call (bounded).
                        probe = text.rstrip()
                        ends = probe[-1:] if probe else ""
                        # Only mid-task: a first turn with no tool call is just the
                        # model asking/answering, not a swallowed tool call.
                        # Backtick = the reply ends with a code span — that is
                        # how completed reports end ("outputs `Hello`"), and
                        # nudging on it forces a pointless turn the model then
                        # often answers with empties.
                        if (ends and ends not in (".", "!", "?", "?", ")", "]", "…", ":", ";", ",", "\n", "`")
                                and getattr(self, "_saw_tool_turn", False)
                                and self._continuations < 2):
                            self._continuations += 1
                            from .debuglog import dlog
                            dlog("agent", "turn looked truncated; nudging continuation %d" % self._continuations)
                            self.messages.append({
                                "role": "user",
                                "content": ("Your reply stopped mid-sentence before issuing the tool "
                                            "call. Do NOT re-read files or repeat earlier tool calls; "
                                            "take the very next unresolved step and issue exactly one "
                                            "new tool call in the proper format."),
                            })
                            continue
                        return
                    self.messages.append({
                        "role": "assistant",
                        "content": text or None,
                        "tool_calls": tool_calls,
                    })
                    self._saw_tool_turn = True
                    for call in tool_calls:
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": self._execute_tool_call(call),
                        })
                    if self._denied:
                        self.awaiting_continue = True
                        self.console.print(
                            "[yellow]Paused — action declined. Reply with an instruction, "
                            "or [bold]/continue[/bold] to resume.[/yellow]"
                        )
                        return
                    self._trim()
                if self.cancel_requested.is_set():
                    cancelled = True
                    break
                # The budget ran out while the model was still issuing tool calls:
                # grant a fresh budget automatically (bounded), and only pause
                # once the auto-continues are spent.
                if auto_left > 0:
                    auto_left -= 1
                    auto_used += 1
                    self.console.print(
                        f"[dim]Turn budget ({max_turns} turns) spent — auto-continuing "
                        f"the task, {auto_left} auto-continues left…[/dim]"
                    )
                    continue
                self.awaiting_continue = True  # /continue grants a fresh budget
                spent = "{d} turns".format(d=max_turns) + (
                    " (+{n} auto-continues)".format(n=auto_used) if auto_used else ""
                )
                self.console.print(
                    f"[yellow]Task paused after {spent} — not a context issue. "
                    "[bold]/continue[/bold] resumes with a fresh turn budget "
                    f"({max_turns} more). Raise max_turns / max_auto_continues in "
                    "~/.taca/config.json for longer tasks.[/yellow]"
                )
                break
        finally:
            self.busy = False
            if not cancelled and not self.cancel_requested.is_set():
                self.console.print(f"[dim]⏱ {_fmt_elapsed(time.monotonic() - self._started_at)}[/dim]")

    # -- model call -----------------------------------------------------------

    _ctx_target_tokens = None  # resolved from config.num_ctx per instance

    def _ensure_context(self) -> None:
        """Ollama serves models with a small default context (4096 tokens):
        long turns truncate the tool-call exactly at its wrapper and taca sees
        'missing function_calls wrapper' forever. The OpenAI-compat endpoint
        ignores options, so resize through the native API once per load."""
        if getattr(self, "_ctx_ensured", False) or getattr(self, "_ctx_ensuring", False):
            return
        self._ctx_ensuring = True
        # run it in the background: the model may need to load, and no point
        # blocking the task request (the server queues it anyway); tests use
        # fake servers and must never block here.
        threading.Thread(target=self._ensure_context_now, daemon=True).start()

    def _ensure_context_now(self) -> None:
        try:
            base = self.config.base_url.rstrip("/")
            if base.endswith("/v1"):
                base = base[: -len("/v1")]
            req = urllib.request.Request(
                base + "/api/chat",
                data=json.dumps({
                    "model": self.model,
                    "messages": [{"role": "user", "content": "ready"}],
                    "stream": False,
                    "options": {"num_ctx": self.config.num_ctx},
                }).encode(),
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=600).read()
            self._ctx_ensured = True
            from .debuglog import dlog
            dlog("agent", "server context ensured at %d tokens" % self.config.num_ctx)
        except Exception as exc:
            from .debuglog import dlog
            dlog("agent", "context resize not supported: %r" % (exc,))
            self._ctx_ensured = True  # non-Ollama servers: don't retry per turn
        finally:
            self._ctx_ensuring = False

    def _chat_stream(
        self, tools: list | None = OPENAI_TOOL_SPECS, quiet: bool = False,
        messages: list[dict] | None = None,
    ) -> tuple[str, list[dict]]:
        self._ensure_context()
        wire = self.messages if messages is None else messages
        kwargs: dict = {"model": self.model, "messages": wire, "stream": True}
        if tools:
            kwargs["tools"] = tools
        last_exc: Exception | None = None
        self._api_failed = False
        self._clear_nudge()
        from .debuglog import dlog
        size = sum(len(str(m.get("content") or "")) for m in wire)
        dlog("perf", "request prompt_len=%d chars (~%d tokens @2.6/tok) turns=%d" % (
            size, size * 3 // 8, len(wire)))
        stream_start = time.monotonic()
        for attempt in range(1, MAX_RETRIES + 1):
            if self.cancel_requested.is_set():
                self._clear_nudge()
                return "", []
            try:
                text, tool_calls = self._consume_stream(
                    self.client.chat.completions.create(**kwargs), quiet=quiet
                )
            except RETRYABLE as exc:
                last_exc = exc
                self.console.print(
                    f"[dim]API error ({type(exc).__name__}); retrying (attempt {attempt}/{MAX_RETRIES})...[/dim]"
                )
                time.sleep(min(2 * attempt, 6))
                continue
            except APIStatusError as exc:
                msg = str(exc)
                if getattr(exc, "status_code", None) == 500 and (
                    "function_calls" in msg.lower() or "wrapper" in msg.lower()
                ):
                    # the engine's tool-call parser choked on the model's call
                    # wrapper; same class as the in-band parse error — nudge and
                    # retry instead of killing the task.
                    self._last_parse_error = msg
                    from .debuglog import dlog
                    dlog("agent", "500 tool-call parse error (attempt %d/%d)" % (attempt, MAX_RETRIES))
                    time.sleep(min(1 * attempt, 3))
                    self._tool_parse_nudge()
                    continue
                self._clear_nudge()
                self.console.print(f"[red]API error {exc.status_code}: {escape(truncate(str(exc), 500))}[/red]")
                self._api_failed = True
                return "", []
            except Exception as exc:  # mid-stream failure (connection reset, parser, ...)
                last_exc = exc
                lowered = str(exc).lower()
                if "function_calls" in lowered or "wrapper" in lowered:
                    # The engine's tool-call parser rejected the model's
                    # encoding; retry the identical request is useless, so
                    # change the context and carry the server's message.
                    self._last_parse_error = str(exc)
                    from .debuglog import dlog
                    dlog("agent", "tool-call encode error (attempt %d): %s" % (attempt, exc))
                    time.sleep(min(1 * attempt, 3))
                    self._tool_parse_nudge()
                    continue
                self.console.print(
                    f"[dim]Stream interrupted ({escape(type(exc).__name__)}); retrying (attempt {attempt}/{MAX_RETRIES})...[/dim]"
                )
                time.sleep(min(2 * attempt, 6))
                continue
            if self.cancel_requested.is_set():
                self._clear_nudge()
                return "", []
            # Some backends deliver parse failures as plain assistant text:
            # empty turns and unparseable tool-call wrappers are worth one retry.
            self._empty_streak = (getattr(self, "_empty_streak", 0) + 1) if not text else 0
            if not tool_calls and (not text or _looks_like_server_error(text)):
                reason = "empty response" if not text else "server tool-call parse error"
                self._last_parse_error = text
                if reason != "empty response":
                    # the engine's tool-call parser (e.g. glimmer) rejected the
                    # model's wrapper; give it a breath, then make the retry
                    # non-identical so the model re-emits a proper wrapper.
                    time.sleep(min(1 * attempt, 3))
                    self._tool_parse_nudge()
                else:
                    # Live evidence (run-20261223-214927.log): fresh reloads do
                    # NOT cure empty turns — an attempt came back empty 60s
                    # after a bounce, so the unload/reload dance costs a minute
                    # and achieves nothing. Nudge instead (the same cure as the
                    # parse family): make the retry non-identical so the model
                    # re-answers. Give-up keeps its one final clean bounce.
                    from .debuglog import dlog
                    dlog("agent", "empty response (attempt %d/%d)" % (attempt, MAX_RETRIES))
                    if self._empty_streak >= 2:
                        # an empty turn can be context overflow in disguise
                        # (the tokenizer packs ~2.6 chars/token, not 4): shrink
                        # the request so the nudged retry has room instead of
                        # growing it further
                        self._compress_tool_results()
                    if self._nudge_index is None:
                        self._empty_nudge()
                    time.sleep(min(2 * attempt, 6))
                self.console.print(
                    f"[dim]Bad turn ({reason}); retrying (attempt {attempt}/{MAX_RETRIES})...[/dim]"
                )
                continue
            dlog("perf", "request completed in %.2fs (attempt %d)" % (time.monotonic() - stream_start, attempt))
            self._last_activity = time.monotonic()
            self._clear_nudge()
            # Mixed turn: the engine's tool-call parser sometimes streams its
            # complaint ("missing … function_calls wrapper") as content while
            # still delivering a valid tool call. Drop the error text — keep
            # the call and the conversation clean.
            if tool_calls and _looks_like_server_error(text):
                self.console.print(
                    f"[dim]server tool-call parser note: {truncate(text, 200)}[/dim]"
                )
                text = ""
            return text, tool_calls
        if (getattr(self, "_giveup_bounces", 0) < 2
                and (_looks_like_server_error(str(last_exc or ""))
                     or "function_calls" in str(last_exc or "")
                     or not last_exc)):
            # the model persisted in emitting broken wrappers; bounce the
            # server once and give it one clean stream with the full retry
            # budget, before surfacing the give-up to the user.
            self._giveup_bounces = getattr(self, "_giveup_bounces", 0) + 1
            dlog("agent", "parse give-up → bouncing model for a final clean retry")
            self.console.print(
                "[dim]parse errors persist — bouncing the model for a final clean retry[/dim]"
            )
            self.unload_model()
            time.sleep(1)
            self._ensure_context_now()
            self._clear_nudge()
            self._empty_streak = 0
            self._nudge_index = None
            return self._chat_stream(tools=tools, quiet=quiet)
        self._clear_nudge()
        _error_trace("giving up after %d attempts: %s | last parse error: %s" % (
            MAX_RETRIES, last_exc or "bad turns", getattr(self, "_last_parse_error", None)))
        self.console.print(f"[red]Giving up after {MAX_RETRIES} attempts: {escape(str(last_exc or 'bad turns'))}[/red]")
        self.console.print(
            "[dim]the model server is likely mid-load or busy — ask again in a moment "
            "(the message was dropped, so just retype it or press ↑ then Enter); "
            "if it keeps failing, /unload frees the model and taca reloads it on the next ask.[/dim]"
        )
        self._api_failed = True
        return "", []

    def _tool_parse_nudge(self) -> None:
        """Tell the model to re-emit its tool call; makes the retry non-identical."""
        if self._nudge_index is not None:
            return
        detail = f' The server said: "{truncate(str(self._last_parse_error), 240)}"' if getattr(self, "_last_parse_error", None) else ""
        self.messages.append({
            "role": "user",
            "content": (
                "Your previous tool call was rejected by the server (missing/malformed "
                "call wrapper)." + detail + " Emit the SAME tool call again, carefully "
                "in the proper function-call format."
            ),
        })
        self._nudge_index = len(self.messages) - 1

    def _empty_nudge(self) -> None:
        """After an empty turn: nudge the model to actually answer. The retry
        must differ from a request that produced nothing (identical repeats
        keep producing nothing)."""
        if self._nudge_index is not None:
            return
        self.messages.append({
            "role": "user",
            "content": (
                "Your previous reply came back EMPTY (no text and no tool call — the "
                "server swallowed it). Do not repeat earlier tool calls when they "
                "already succeeded. Either finish the task with the answer, or take "
                "the very next unresolved step and issue exactly one new tool call "
                "in the proper function-call format."
            ),
        })
        self._nudge_index = len(self.messages) - 1

    def _clear_nudge(self) -> None:
        if self._nudge_index is not None and self._nudge_index < len(self.messages):
            del self.messages[self._nudge_index]
        self._nudge_index = None

    def _consume_stream(self, stream, quiet: bool = False) -> tuple[str, list[dict]]:
        parts: list[str] = []
        fragments: dict[int, dict] = {}
        for event in stream:
            if self.cancel_requested.is_set():
                break
            if not event.choices:
                continue
            delta = event.choices[0].delta
            if delta is None:
                continue
            content = getattr(delta, "content", None)
            if content:
                parts.append(content)
                if not quiet:
                    self.console.print(content, highlight=False, markup=False, end="", soft_wrap=True)
            for tc in getattr(delta, "tool_calls", None) or []:
                index = tc.index if tc.index is not None else 0
                slot = fragments.setdefault(index, {"id": "", "name": "", "arguments": ""})
                if getattr(tc, "id", None):
                    slot["id"] = tc.id
                if getattr(tc.function, "name", None):
                    slot["name"] += tc.function.name
                if getattr(tc.function, "arguments", None):
                    slot["arguments"] += tc.function.arguments
        text = "".join(parts)
        if text and not quiet:
            self.console.print()
        tool_calls = [
            {
                "id": spec["id"] or f"call_{i}",
                "type": "function",
                "function": {"name": spec["name"], "arguments": spec["arguments"] or "{}"},
            }
            for i, (_, spec) in enumerate(sorted(fragments.items(), key=lambda kv: kv[0]))
        ]
        return text, tool_calls

    # -- tools ----------------------------------------------------------------

    def _execute_tool_call(self, call: dict) -> str:
        fn = call["function"]
        name, raw_args = fn["name"], fn["arguments"]
        # duplicate-execution guard: the exact same call more than twice
        # almost always means the model is looping on an error it keeps
        # re-emitting — tell it to change approach instead of running again.
        from collections import deque
        key = (name, (raw_args or "").strip())
        self._recent_calls = getattr(self, "_recent_calls", deque(maxlen=12))
        if list(self._recent_calls).count(key) >= 2:
            self.console.print("[yellow]skipped a repeated tool call — nudging a different approach[/yellow]")
            from .debuglog import dlog
            dlog("tool", "duplicate blocked: %s %s" % (name, truncate(raw_args, 120)))
            return json.dumps({
                "error": "This exact call already ran twice with this result. Do NOT repeat it; "
                         "use a different tool or changed arguments.",
            })
        self._recent_calls.append(key)
        spec = TOOLS_BY_NAME.get(name)
        self.console.print(f"[bold cyan]⏺[/bold cyan] [cyan]{escape(name)}[/cyan]({escape(self._short_args(raw_args))})")
        if spec is None:
            return json.dumps({"error": f"Unknown tool: {name}. Available: {', '.join(TOOLS_BY_NAME)}"})
        try:
            args = json.loads(raw_args) if raw_args else {}
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        except ValueError as exc:
            return json.dumps({"error": f"Malformed tool arguments: {exc}; resend valid JSON arguments."})

        if spec.name == "run_shell" and self.approval == "auto":
            # nobody previews commands in auto mode — enforce workspace-only
            # writes (in ask mode the user explicitly approves the preview).
            from .tools.shell import ensure_workdir_only
            try:
                ensure_workdir_only(self.workspace, json.loads(raw_args or "{}").get("command", ""))
            except ToolError as exc:
                return json.dumps({"error": str(exc)})
            except Exception:
                return json.dumps({"error": "Malformed command for run_shell."})
        if spec.destructive and self.approval == "ask" and not self.trust_session:
            decision = self._request_approval(spec, args)
            if decision == "always":
                self.trust_session = True
                self.console.print(
                    "[yellow]Won't ask again this session — [bold]/ask[/bold] resets it.[/yellow]"
                )
                result = self._call_handler(spec, args)
            elif decision == "yes":
                result = self._call_handler(spec, args)
            else:
                self.console.print("  [yellow]declined — task paused[/yellow]")
                result = {
                    "status": "denied",
                    "summary": "The user declined this action." + (
                        f' User instruction instead: "{self._decline_note}"'
                        if self._decline_note else ""
                    ),
                }
                self._denied = True
        else:
            result = self._call_handler(spec, args)

        rendered = json.dumps(result, indent=2, default=str)
        self._print_tool_output(rendered)
        from .debuglog import dlog
        dlog("tool", "executed %s (%d bytes result)" % (name, len(rendered)))
        return truncate(rendered, self.config.tool_result_history_chars)

    def _request_approval(self, spec, args: dict) -> str:
        """Ask at the prompt; the main thread resolves it from user input."""
        preview = None
        if spec.name in ("edit_file", "write_file"):
            try:
                preview = spec.handler(self.workspace, **{**args, "apply": False}).get("diff")
            except ToolError:
                preview = None
        if preview:
            info = self._diff_block(str(preview), self._DIFF_PREVIEW)
            if info["rows"]:
                from rich.console import Group
                self.console.print(Panel(
                    Group(*info["rows"]),
                    title=f"preview: {spec.name} — [green]+{info['added']}[/green] [red]-{info['removed']}[/red]",
                    border_style="yellow",
                ))
            else:
                self.console.print(
                    Panel(escape(str(preview)) if preview else "(no changes)",
                          title=f"preview: {spec.name}", border_style="yellow")
                )
        else:
            shown = spec.preview_arg(args) if spec.preview_arg else json.dumps(args, default=str)
            self.console.print(f"  [yellow]{escape(str(shown)[:400])}[/yellow]")

        self._decline_note = None
        pending = {"answer": None, "instruction": None}
        self._approval_pending = pending
        pending["event"] = threading.Event()
        self.console.print(
            "[magenta]?[/magenta] "
            f"{spec.name} — allow this action?  "
            "[dim](↑/↓ switch in the input field, Enter = Yes, or type an instruction and press Enter)[/dim]"
        )
        pending["event"].wait()
        self._approval_pending = None
        self._decline_note = pending["instruction"]
        return pending["answer"] or "no"

    def resolve_approval(self, line: str) -> bool:
        """Main thread: answer a pending approval prompt. True if resolved."""
        pending = self._approval_pending
        if pending is None:
            return False
        answer = (line or "").strip().lower()
        if answer == "" or answer.startswith("1") or answer in ("y", "yes"):
            pending["answer"] = "yes"          # Enter commits the default: Yes
        elif answer.startswith("2") or answer in ("a", "always"):
            pending["answer"] = "always"
        elif answer.startswith("3") or answer in ("n", "no"):
            pending["answer"] = "no"
        else:
            pending["answer"] = "no"
            pending["instruction"] = line
        self._approval_pending = None
        pending["event"].set()
        return True

    def deny_pending(self) -> None:
        pending = self._approval_pending
        if pending is not None:
            pending["answer"] = "no"
            pending["event"].set()

    def _call_handler(self, spec, args: dict) -> dict:
        try:
            return spec.handler(self.workspace, **args)
        except ToolError as exc:
            return {"error": str(exc)}
        except (FileNotFoundError, NotADirectoryError) as exc:
            return {"error": str(exc)}
        except TypeError as exc:
            return {"error": f"Bad arguments for {spec.name}: {exc}"}
        except Exception as exc:  # unexpected; keep the loop alive
            return {"error": f"{type(exc).__name__}: {exc}"}

    # -- context management ---------------------------------------------------

    def prompt_token_budget(self) -> int:
        """Max prompt tokens: num_ctx minus output headroom and the token
        cost of the tool-schema block in the chat template. Conservative
        char→token ratio (3.2 chars/token) so JSON/code never undercount."""
        headroom = max(256, int(getattr(self.config, "context_output_headroom_tokens", 1024)))
        tools_chars = len(json.dumps(OPENAI_TOOL_SPECS, default=str))
        tools_tokens = tools_chars // 3
        budget_tokens = max(384, self.config.num_ctx - headroom - tools_tokens)
        return budget_tokens

    def _token_budget_chars(self) -> int:
        return self.prompt_token_budget() * 3

    def _compress_tool_results(self) -> None:
        """Shrink old tool results in history; keep statuses/errors/ids."""
        cap = self.config.tool_result_history_chars
        changed = 0
        for m in self.messages:
            if m.get("role") != "tool":
                continue
            raw = str(m.get("content") or "")
            if len(raw) <= cap:
                continue
            marker = '... [+%d chars trimmed from history; full result retained in the debug log]' % (len(raw) - cap)
            m["content"] = raw[:cap - len(marker)] + marker
            changed += 1
        if changed:
            from .debuglog import dlog
            dlog("budget", "compressed %d tool results to %d chars" % (changed, cap))

    def _enforce_budget(self) -> None:
        """Dynamic token budget: compact (summarize) then, if still over,
        drop the oldest turns; never break a tool-call pair or touch the
        system prompt / the current user request."""
        budget = self._token_budget_chars()
        size = self._size()
        if size <= budget:
            return
        from .debuglog import dlog
        dlog("budget", "prompt %d chars > %d budget — compacting" % (size, budget))
        if self.config.auto_compact:
            self.compact()
        self._compress_tool_results()
        size = self._size()
        if size <= budget:
            return
        dlog("budget", "still %d chars after compaction — dropping oldest turns" % size)
        while self._size() > budget and len(self.messages) > 3:
            self.messages.pop(1)  # keep system prompt at index 0
        self._repair_tool_pairs()

    def _trim(self) -> None:
        budget = max(self.config.max_context_chars, self._token_budget_chars())
        while self._size() > budget and len(self.messages) > 3:
            self.messages.pop(1)  # keep system prompt at index 0
        self._repair_tool_pairs()

    def _repair_tool_pairs(self) -> None:
        """Drop tool results whose assistant tool_calls message was trimmed."""
        tool_call_ids = {
            tc["id"]
            for m in self.messages
            if m.get("role") == "assistant"
            for tc in (m.get("tool_calls") or [])
        }
        self.messages = [
            m
            for m in self.messages
            if m.get("role") != "tool"
            or "tool_call_id" not in m
            or m["tool_call_id"] in tool_call_ids
        ]

    def _size(self) -> int:
        return sum(
            len(str(m.get("content") or "")) + len(json.dumps(m.get("tool_calls") or "", default=str))
            for m in self.messages
        )

    def _maybe_compact(self) -> None:
        """Auto-compaction: summarize history when it nears the context budget."""
        if not self.config.auto_compact:
            return
        budget = self._token_budget_chars()
        if self._size() > int(budget * 0.75):
            self.compact()

    # -- CTXL: machine-only conversation ledger -------------------------------
    # History is compressed into dense single-letter records (state, not
    # prose). Output size depends on TASK STATE, not history volume, so it
    # scales to arbitrarily large tasks/codebases: contents are never kept —
    # the ledger stores paths + pointer facts and the agent re-reads files
    # with its tools when detail is needed again.

    _LEDGER_TAGS = tuple("GXNAEK")

    _LEDGER_PROMPT = (
        "Compress the ENTIRE conversation above into a machine state ledger. "
        "Reply ONLY with ledger records, one per line: tag|data — tags:\n"
        "G|goal (under 40 chars)\n"
        "X|finished step (under 40 chars, verb first)\n"
        "N|next unresolved step (verb first)\n"
        "A|path|fact — a hard fact about a file worth keeping (symbol, key "
        "line, contract); 'A|repo|fact' for a repo-wide fact; path short, "
        "dirs abbreviated (s/t/m.py)\n"
        "E|path|error-token|+ (resolved) or ! (unresolved)\n"
        "K|name=value — a decision, constant or command that still matters\n"
        "Rules: NO prose, NO articles, NO code, NO quotes. Abbreviate "
        "ruthlessly; omit anything re-derivable by reading the file or repo; "
        "merge similar facts; total output under 1200 chars. Facts that save "
        "a future re-read of the same file (key symbols/signatures) are the "
        "only A| records worth keeping.\n"
        "Example:\n"
        "G|wire CTXL compaction\n"
        "X|banner shows turns+ctx\n"
        "X|auto-continue budgets added\n"
        "N|pty-verify ledger compaction\n"
        "A|s/t/a.py@agent|compact() 810;_LEDGER at 830\n"
        "E|tests/t|msg-marker|+\n"
        "K|compact_ledger_chars=1600"
    )

    _CTX_HEADER = (
        "CTX machine-ledger from prior work (G=goal X=done N=next "
        "A|path|=kept file fact E|path|err|+/!=fixed/unresolved K=name=value; "
        "verify file state with tools, re-read for details):\n"
    )

    @classmethod
    def _ledger_shaped(cls, text: str) -> bool:
        """Heuristic: every line starts 'TAG|' with a known tag."""
        lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
        return (
            len(lines) >= 1
            and all(ln.split("|", 1)[0] in cls._LEDGER_TAGS for ln in lines)
            and any(ln.startswith(("G|", "X|", "N|")) for ln in lines)
        )

    def _ledger_request(self, repair: bool = False) -> dict:
        nudge = (
            "\nYour previous reply broke the format. Resend it as ledger "
            "records only (tag|data lines, tags G X N A E K), nothing else."
            if repair else ""
        )
        return {"role": "user", "content": self._LEDGER_PROMPT + nudge}

    @staticmethod
    def _strip_fences(text: str) -> str:
        t = text.strip()
        if t.startswith("```"):
            t = t.lstrip("`").lstrip(" \t\r\n")
            close = t.rfind("```")
            t = t[:close] if close != -1 else t
        return t.strip()

    def _summarizer_transcript(self, factor: float = 1.0, overhead: int = 0) -> str:
        """The transcript fed to the compactor, capped so the ENTIRE summarize
        request always fits the model's context window. Real token density of
        code/JSON history is ~2.6 chars/token — chars÷4 underestimates, and
        the first version of this cap budgeted only the transcript while the
        ledger prompt + prior ledger rode on top (~+1.1k tokens), which still
        overflowed num_ctx 8192 and returned EMPTY forever
        (run-20261224-091835.log). Cap = (num_ctx − headroom) × 3 × 0.8 ×
        factor − overhead; when over, keep the head (the goal) and the tail
        (the freshest state), drop the middle."""
        parts = [
            f"[{m['role']}]: {truncate(str(m.get('content') or self._call_summary(m)), 800)}"
            for m in self.messages
        ]
        headroom = max(256, int(getattr(self.config, "context_output_headroom_tokens", 1024)))
        total = int((self.config.num_ctx - headroom) * 3.0 * 0.8 * factor)
        cap = max(2000, total - max(0, overhead))
        text = "\n".join(parts)
        if len(text) <= cap:
            return text
        head = int(cap * 0.25)
        dropped = len(text) - cap
        return (
            text[:head].rsplit("\n", 1)[0]
            + f"\n…[{dropped:,} chars of history dropped]…\n"
            + text[-(cap - head):].lstrip("\n")
        )

    @classmethod
    def _extract_ledger(cls, text: str) -> str:
        """Weak models often wrap the records in prose ('Sure, here is the'
        state...). Pull every TAG|record line out of any reply; only accept
        when enough real records survive."""
        records = []
        for ln in text.splitlines():
            ln = ln.strip()
            tag = ln.split("|", 1)[0]
            if "|" in ln and tag in cls._LEDGER_TAGS:
                records.append(ln)
        if len(records) >= 2 and any(r.startswith(("G|", "X|", "N|")) for r in records):
            return "\n".join(records)
        return ""

    def _prior_ledger(self) -> str:
        """The CTXL body of the previous compaction, if any. Fed back into the
        summarizer so accumulated project/task facts merge forward instead of
        being rediscovered every compaction round."""
        for m in self.messages:
            content = str(m.get("content") or "")
            if m.get("role") == "user" and self._CTX_HEADER[:12] in content:
                body = content.split(self._CTX_HEADER, 1)[-1]
                return body.rsplit("\n\nContinue", 1)[0].strip()
        return ""

    def _ledger_request(self, repair: bool = False, prior: str = "",
                        transcript: str = "") -> dict:
        nudge = (
            "\nYour previous reply broke the format. Resend it as ledger "
            "records only (tag|data lines, tags G X N A E K), nothing else."
            if repair else ""
        )
        prior_block = (
            "A PRIOR LEDGER follows. Carry its A| (file facts) and K| "
            "(decisions) records forward UNCHANGED; refresh X|/E|/N| to the "
            "current state; add what the new turns learned.\n"
            + prior.strip() + "\n\n"
        ) if prior.strip() else ""
        body = prior_block + self._LEDGER_PROMPT + nudge
        if transcript:
            # the summarize request is a STANDALONE bounded message — the live
            # conversation must never ride along unbounded (it overflowed the
            # model window and the compactor answered empty forever)
            body += "\n\nTRANSCRIPT OF THE CONVERSATION TO COMPRESS:\n" + transcript
        return {"role": "user", "content": body}

    def _fallback_handoff(self, transcript: str) -> str:
        """When the summarizer fails twice, the resume context still needs to
        be actionable. Include facts taca can extract WITHOUT the model: the
        original request, the file trail, and the last activity — a bare
        truncated transcript read as 'no prior context' to the model."""
        first_user = next((str(m.get("content") or "") for m in self.messages
                           if m.get("role") == "user"), "")
        trail: list = []
        for m in self.messages:
            for tc in (m.get("tool_calls") or []):
                fn = tc.get("function", {}).get("name", "?")
                if fn in ("write_file", "edit_file"):
                    try:
                        args = json.loads(tc.get("function", {}).get("arguments") or "{}")
                    except ValueError:
                        args = {}
                    trail.append(f"{fn}({args.get('path', '?')})")
                else:
                    trail.append(fn)
        facts = [
            "FACTS extracted by taca (deterministic, trustworthy):",
            "ORIGINAL TASK: " + truncate(first_user, 300),
            "TOOL TRAIL (early→late): " + (" → ".join(trail[:14]) if trail else "(none)"),
        ]
        return "\n".join(facts) + "\nHISTORY EXCERPT:\n" + truncate(transcript, 6000)

    def compact(self, label: str = "Compacting conversation") -> None:
        """Compress history into the CTXL machine ledger (state, not prose),
        bounded by config.compact_ledger_chars so the resumed context is tiny
        no matter how much history there was. Falls back to a plain-truncation
        handoff if the model can't emit the grammar."""
        if len(self.messages) < 2:
            self.console.print("[dim]Nothing to compact.[/dim]")
            return
        self.ensure_system()
        before = self._size()
        # first attempt gets the full transcript; the repair attempt gets a
        # smaller one (the empty-turn nudges grow the request, and a request
        # that just overflowed must shrink, not grow). The request overhead
        # (ledger prompt + prior ledger + nudge slop) rides on top of the
        # transcript, so the transcript budget is window-safe total MINUS it.
        prior = self._prior_ledger()
        request_overhead = len(prior) + len(self._LEDGER_PROMPT) + 400
        for attempt, factor in ((False, 1.0), (True, 0.6)):
            transcript = self._summarizer_transcript(factor, overhead=request_overhead)
            self._compacting = True
            self._compacting_label = label
            self._compacting_started = time.monotonic()
            try:
                ledger, _ = self._chat_stream(
                    tools=None, quiet=True,
                    messages=[
                        {"role": "system", "content": self.system_prompt()},
                        self._ledger_request(repair=attempt, prior=prior, transcript=transcript),
                    ],
                )
            finally:
                self._compacting = False
            ledger = self._strip_fences(ledger)
            if not self._ledger_shaped(ledger):
                # chatty wrapper prose around clean records is common — strip it
                ledger = self._extract_ledger(ledger)
            if self._ledger_shaped(ledger):
                break
        else:
            handoff = self._fallback_handoff(transcript)
            self.messages = [
                {"role": "system", "content": self.system_prompt()},
                {"role": "user", "content": f"Earlier work summary:\n{handoff}\n\nContinue from here."},
            ]
            self.console.print(
                f"[dim]compacted {before:,} → {len(handoff):,} chars (prose fallback)[/dim]"
            )
            return
        cap = max(300, int(getattr(self.config, "compact_ledger_chars", 1600) or 1600))
        ledger = truncate(ledger, cap).strip()
        self.messages = [
            {"role": "system", "content": self.system_prompt()},
            {"role": "user", "content": self._CTX_HEADER + ledger + "\n\nContinue the task."},
        ]
        from .debuglog import dlog
        dlog("compact", "ledger %d chars" % len(ledger))
        self.console.print(f"[dim]compacted {before:,} → {len(ledger):,} chars (CTX ledger)[/dim]")

    @staticmethod
    def _call_summary(message: dict) -> str:
        calls = message.get("tool_calls") or []
        return (
            f"tool_use({', '.join(c.get('function', {}).get('name', '?') for c in calls)})"
            if calls
            else ""
        )

    # -- queued input ---------------------------------------------------------

    def queue_input(self, text: str) -> None:
        self._queue.append(text)

    def pop_queued(self) -> str | None:
        return self._queue.popleft() if self._queue else None

    # -- model / session management -------------------------------------------

    def system_prompt(self) -> str:
        prompt = SYSTEM_PROMPT_TEMPLATE.format(workspace=self.workspace)
        if self.config.system_prompt:
            prompt += "\n- " + self.config.system_prompt
        return prompt

    def ensure_system(self) -> None:
        if not any(m.get("role") == "system" for m in self.messages):
            self.messages.insert(0, {"role": "system", "content": self.system_prompt()})

    def clear(self) -> None:
        self.messages.clear()
        self.ensure_system()
        self.awaiting_continue = False
        self._denied = False
        self.console.print("[green]Conversation cleared.[/green]")

    def resume(self) -> None:
        """Re-run the paused task after a declined action (/continue)."""
        if not self.awaiting_continue:
            self.console.print("[dim]Nothing to continue — no paused task.[/dim]")
            return
        self.awaiting_continue = False
        self.run("Continue the paused task from where it stopped.")

    def _keep_alive_watch(self) -> None:
        """Unload the model after config.keep_alive_seconds idle (0 = never).
        More granular than unload-on-idle: consecutive tasks stay warm."""
        import threading as _t
        def watch():
            while True:
                time.sleep(15)
                try:
                    limit = self.config.keep_alive_seconds
                    if limit <= 0 or self.busy or self._approval_pending is not None:
                        continue
                    if time.monotonic() - max(getattr(self, "_last_activity", time.monotonic()), 0) > limit:
                        if self._api_model_loaded():
                            from .debuglog import dlog
                            dlog("idle", "unload after %d idle seconds" % limit)
                            self.unload_model()
                except Exception:
                    pass
        t = _t.Thread(target=watch, daemon=True)
        t.start()

    def _api_model_loaded(self) -> bool:
        try:
            base = self.config.base_url.rstrip("/")
            if base.endswith("/v1"):
                base = base[: -len("/v1")]
            with urllib.request.urlopen(base + "/api/ps", timeout=5) as r:
                for m in json.load(r).get("models", []):
                    if str(m.get("name", "")).startswith(self.model.split(":")[0]):
                        return True
        except Exception:
            return False
        return False

    def set_context(self, num_ctx: int) -> None:
        """Change the served context window (applies on the next request)."""
        num_ctx = int(num_ctx)
        if num_ctx < 1024:
            self.console.print("[red]Context must be at least 1024 tokens.[/red]")
            return
        old = self.config.num_ctx
        self.config.num_ctx = num_ctx
        self._ctx_ensured = False  # re-ensure on the next request
        self.console.print(
            f"[green]Context set to {num_ctx} tokens ({num_ctx // 1024}k) — was {old}. "
            "Applies on the next request; larger windows cost more RAM.[/green]"
        )
        from .debuglog import dlog
        dlog("context", f"num_ctx {old} -> {num_ctx}")

    def unload_model(self) -> None:
        self._ctx_ensured = False
        self._ctx_ensuring = False
        self._compacting = False
        self._compacting_label = ""
        self._compacting_started = 0.0
        """Ask an Ollama server to release the model from RAM right away.

        Sends the documented unload call (keep_alive: 0) against the native API.
        Non-Ollama servers (LM Studio, vLLM) 404 this path and are ignored.
        """
        base = self.config.base_url.rstrip("/")
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        try:
            req = urllib.request.Request(
                base + "/api/generate",
                data=json.dumps({"model": self.model, "keep_alive": 0}).encode(),
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass  # unload is best-effort; never disturb the session

    def list_models(self) -> list[str]:
        """Query /v1/models on the configured base_url."""
        try:
            return [m.id for m in self.client.models.list().data]
        except (APIConnectionError, APIStatusError, APITimeoutError) as exc:
            self.console.print(f"[red]Cannot list models: {truncate(str(exc), 300)}[/red]")
            return []

    def set_model(self, model: str | None) -> None:
        if not model:
            models = self.list_models()
            self.console.print(f"Current model: [cyan]{self.model}[/cyan]. Available: {models or '(server unreachable)'}")
            return
        models = self.list_models()
        if models and not any(m == model for m in models):
            partial = ", ".join(m for m in models if model.lower() in m.lower()) or "(no similar)"
            self.console.print(
                f"[yellow]{model!r} not listed by the server; closest: {partial}. Using it anyway.[/yellow]"
            )
        self.model = model
        self.console.print(f"[green]Model set to {self.model}[/green]")

    # -- diff rendering --------------------------------------------------------
    # Claude-CLI-style colored diffs: added lines on a green background,
    # removed lines on a red background, context dim.

    _DIFF_SHOWN = 60     # rows shown in tool output
    _DIFF_PREVIEW = 150  # rows shown in the approval preview panel

    @classmethod
    def _diff_block(cls, diff: str, max_lines: int) -> dict:
        rows: list = []
        added = removed = hidden = 0
        if not diff or not diff.strip():
            return {"rows": rows, "added": 0, "removed": 0, "hidden": 0}
        new_file = not (diff.lstrip().startswith("---") or "@@" in diff[:2000])
        for ln in diff.splitlines():
            if not ln.strip():
                continue
            if len(rows) >= max_lines:
                hidden += 1
                continue
            row = " " + ln[:240]
            if ln.startswith(("---", "+++", "@@")) or (new_file and ln.startswith("(")):
                rows.append(Text(row, "dim"))
            elif not new_file and ln.startswith("-"):
                removed += 1
                rows.append(Text(row, "white on red"))
            elif new_file or ln.startswith("+"):
                added += 1
                rows.append(Text(" " + (ln[1:] if not new_file else ln)[:240], "black on green"))
            else:
                rows.append(Text(row, "dim"))
        return {"rows": rows, "added": added, "removed": removed, "hidden": hidden}

    def _print_file_change(self, data: dict) -> None:
        """⏺ tool summary plus the Claude-style colored diff."""
        from rich.console import Group
        info = self._diff_block(str(data.get("diff") or ""), self._DIFF_SHOWN)
        counts = f"[green]+{info['added']}[/green] [red]-{info['removed']}[/red]"
        self.console.print(f"  ⏺ [cyan]{escape(str(data.get('path') or ''))}[/cyan] "
                           f"[dim]{data.get('action', 'updated')}[/dim] · {counts}")
        if not info["rows"]:
            return
        parts = list(info["rows"])
        if info["hidden"]:
            parts.append(Text(f"  … +{info['hidden']} more lines — full result went to the model", "dim"))
        self.console.print(Group(*parts))

    def _print_tool_output(self, rendered: str) -> None:
        try:
            data = json.loads(rendered)
        except ValueError:
            data = None
        if isinstance(data, dict) and str(data.get("diff") or "").strip():
            self._print_file_change(data)
            return
        if isinstance(data, dict) and str(data.get("map") or "").strip():
            info = data
            counts = f"{info.get('file_count', 0)} files · {info.get('symbol_count', 0)} symbols"
            self.console.print(
                f"  ⏺ map {escape(str(info.get('root') or '.'))} — [cyan]{counts}[/cyan]"
                + ("[dim] · truncated[/dim]" if info.get("files_truncated") else "")
            )
            from rich.console import Group
            rows = [Text(" " + ln, "bright_black" if not ln.startswith("  ") and ln and not ln.endswith(":")
                         else "white" if ln.endswith(":") else "bright_blue")
                    for ln in str(info["map"]).splitlines()]
            self.console.print(Group(*rows))
            return
        lines = rendered.splitlines()
        if len(rendered) > 600:
            last = lines[-1][:180] if lines else ""
            self.console.print(f"  [dim]⏺ {len(lines)} lines; {escape(last)}[/dim]")
        else:
            for line in lines:
                self.console.print(f"  [dim]{escape(line[:240])}[/dim]")

    @staticmethod
    def _short_args(raw_args: str) -> str:
        try:
            args = json.loads(raw_args or "{}")
            if isinstance(args, dict):
                return ", ".join(
                    f"{k}={truncate(str(v).replace(chr(10), ' '), 60)!r}"
                    for k, v in list(args.items())[:3]
                )
        except ValueError:
            pass
        return truncate(raw_args or "", 80)
