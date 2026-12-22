# taca-cli — session handoff

Write-up of where the project stands right now (saved for resuming work later).
Last updated: 2026-12-22.

## What taca-cli is

Claude-Code-style agentic coding CLI (Python), backed by local models through an
OpenAI-compatible API. Default model `muse-glimmer-1.5:30b-q4_K` via Ollama
(`http://localhost:11434/v1`, actually a llama.cpp `llama-server` behind it).

## Current state (all verified live against the user's Ollama)

- **UI**: full-screen `Application` (prompt_toolkit, alternate screen):
  agent log (auto-scrolls, PgUp/PgDn scroll, colors via ANSI-parsed rich output),
  **Claude-style bordered input box** (rounded `╭─╮ / ╰─╯` rules + `│` rails,
  grows only when the input soft-wraps, via `height=lambda: _input_row_height()`)
  + status line **pinned to the bottom edge** — log window takes all leftover
  height, status/input are `dont_extend_height`-pinned (and the status style is
  no longer reverse-video, which used to paint a big white box on entry),
  `›` caret column inside the box. Banner streams into the log.
- **Installer**: `install.sh` (fetch latest `main` from
  `github.com/lwceofounder-hub/taca-cli`, venv, pip install
  `--ignore-requires-python` + `constraints/py39.txt` on Python <3.10,
  symlink `~/.local/bin/taca`; `update`/`uninstall` subcommands) — README has
  the `curl | bash` one-liner. **Verified end-to-end live** (clean install on
  this 3.9 Mac → `taca 0.1.0` boots). Note: latest transitive deps
  (typer ≥0.29, prompt_toolkit 3.0.53, pydantic 2.14, later anyio) need 3.10+
  at runtime — that's what `constraints/py39.txt` pins; bump it only from a
  proven matrix. `~/.local/bin/taca` currently points at the installed copy,
  *not* the dev `.venv`.
- **Approvals**: destructive tools ask at the prompt — options rendered above
  the box with `❯` marker, **↑/↓ switch the selection only (nothing is typed
  into the field)**; Enter on an empty field commits the highlighted option
  (default Yes) or typing an instruction denies with it carried to the model.
  `/auto`, `/ask`, `/help`, `/tools` apply *instantly* even mid-task or
  mid-approval (`INSTANT_SLASH`); `/auto` during a pending approval also
  resolves the current one as Yes.
- **Mouse**: `mouse_support=True` — the wheel scrolls the log
  (`_log_mouse`, ±5 lines/notch) instead of the terminal scrolling its own
  scrollback above the pinned banner.
- **Status area** (sits *above* the input box): spinner+timer while working,
  approval menu when pending, and queued items (`queued (N) — runs after …`)
  right above the box while something is queued.
- **Queued input**: typing while working goes straight into the live field;
  Enter queues it (`✓ queued:`) and `run_task_chain` executes after.
- **`/btw`**: parallel ephemeral side-question (own thread/client, never
  touches main context). Verified live.
- **/exit instant** even mid-task/pending approval (cancel + unload + exit).
- **Session persistence**: per-workspace autosave (`~/.taca/sessions/<hash>.json`,
  `TACA_HOME` override); auto-`load_session` at REPL boot, `--new` to skip,
  saved after each chain/clear/exit. Tests in `tests/test_session.py`.
- **Auto-compact** at 75% of `max_context_chars` (60_000 ≈ 16k tokens) with a
  "Compacting conversation" progress bar; `/compact` manual.
- **Resilience**: retries (connection/stream/empty/in-band Glimmer parse errors,
  with a context-nudge so retries aren't identical); watchdog
  (`taca_cli/watchdog.py`) + SIGTERM/SIGHUP handlers unload the model even on
  `kill -9`; unload-on-exit default.
- Context management: `_trim` (hard cap) + `_repair_tool_pairs` (no orphan tool
  results after trimming).
- Tools: read/grep/list/write/edit (jailed paths), scaffold (python-cli,
  fastapi, node-ts, rust, **java** — folder named after project + git init),
  scan_errors (ruff/mypy/python-compile; tsc/cargo/go vet), run_shell, web.
- Slash commands: /help /btw /model /models /auto /ask /continue /compact
  /session /resume /unload /clear /tools /exit (/quit alias).
  Prompt-embedded `?` selector.
- **Sessions**: per-workspace autosave unchanged + named snapshots
  (`/session <name>` → `~/.taca/sessions/named-<name>.json`), `/resume`
  (list, then resume by number or name into the live session; refuses while
  busy), `--resume <name>` CLI flag loads a snapshot at boot (wins over the
  autosave). `/clear` wipes history + this workspace's autosave + all named
  snapshots.
- **Scroll**: the log's scroll is cursor-anchored — Window.get_vertical_scroll
  is *never consulted* in the wrap path (this was why PgUp/PgDn did nothing);
  `_log_cursor()` anchors the logical cursor to the last line / moves it up by
  the PgUp/PgDn bias. On-screen retention is ~800k chars.

## Known open items / next steps

- **Approval while paused + queue**: when a task pauses on a declined action
  (`awaiting_continue`), later queued items stay in the queue — `/continue`
  resumes, but the queue only drains afterwards; check UX feels right.
- `/compact` while busy: currently *runs* (not queued — it's in WORKER_SLASH
  but chain executes it inline between tasks); revisit if racy.
- Status line second ticks only refresh on output events (plus 0.4s `_poke`
  invalidation thread) — occasionally lags during silent long tool runs.
- `ANSI()` parsing of rich output: if colors ever look wrong in the log,
  consider capturing rich at a lower color depth.
- Machine constraint: **only Python 3.9 on this Mac** (no brew/uv/pyenv);
  code targets 3.11+ in pyproject but is 3.9-compatible at runtime; tests run
  via `.venv` (pytest + typer/rich/openai/prompt_toolkit installed; editable
  install of the package done with `--ignore-requires-python`).
- Verification on this machine: `PYTHONPATH=src .venv/bin/python -m pytest`
  (67 tests green). `taca` console script: `~/.local/bin/taca` symlink
  (`PATH` exported in emptied `~/.zshrc`).
- Test-harness pitfalls (see memory): screen hardcopy mangles `❯`/`…`/`·` and
  alt-screen content; prefer direct-pty probes with a `\x1b[6n` CPR responder;
  always `rm -f` pane files (stale reads) and kill old screen sessions.

## Verification one-liners

```bash
PYTHONPATH=src .venv/bin/python -m pytest          # unit suite (67)
which taca && taca --version                       # entry point live
taca                                                # REPL (full-screen UI)
```
