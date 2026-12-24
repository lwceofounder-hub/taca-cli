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
  `›` caret column inside the box. Banner streams into the log. The pinned
  banner shows model · approval · **turns `<n>(<max_auto_continues> auto)`** ·
  **ctx `<num_ctx>`** (`/turn`, `/context` update it live; re-rendered on
  every paint, verified via `/tmp/taca-banner-probe.py`).
- **Installer**: `install.sh` (fetch latest `main` from
  `github.com/lwceofounder-hub/taca-cli`, venv, pip install
  `--ignore-requires-python` + `constraints/py39.txt` on Python <3.10,
  symlink `~/.local/bin/taca`; `update`/`uninstall` subcommands) — README has
  the `curl | bash` one-liner. **Verified end-to-end live** (clean install on
  this 3.9 Mac → `taca 0.1.0` boots). Note: latest transitive deps
  (typer ≥0.29, prompt_toolkit 3.0.53, pydantic 2.14, later anyio) need 3.10+
  at runtime — that's what `constraints/py39.txt` pins; bump it only from a
  proven matrix. `~/.local/bin/taca` currently symlinks to the dev `.venv`'s
  `bin/taca` (editable install → live `src/`; code edits take effect on the
  next taca launch, no reinstall needed).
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
- **Esc×2 clears the prompt box** (double-tap within ~0.6s): non-eager
  `"escape"` binding + `app.timeoutlen=0.4` — Alt+M keeps working because the
  processor still disambiguates escape-sequences; lone Esc only arms. Status
  line advertises `Esc×2 clears`. Verified live via `/tmp/taca-esc-probe.py`
  and the isolated PT harness `/tmp/pt-esc-min.py` (non-eager escape + eager
  `escape,m` coexistence).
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
  "Compacting conversation" progress bar; `/compact` manual. Compaction now
  emits the **CTX machine ledger** (CTXL) instead of prose: single-tag records
  `G|goal X|done N|next A|path|fact E|path|err|+ or ! K|name=value`, bounded
  by `compact_ledger_chars` (default 1600), so the resumed context is ~200
  chars of legend + the ledger no matter how much history there was (state,
  not prose → scales to huge codebases; file contents are never kept — tools
  re-read on demand). Two attempts (repair nudge) then fallback to the old
  8k prose truncation. Tests: `test_compact_ledger_replaces_history`,
  `test_compact_falls_back_to_prose_on_bad_ledger`, the heavy auto-compact
  test. Still needs one live check against the real model (the ledger-shape
  pass rate of the prompt above) — the earlier "server returning empty
  responses" report was a bad probe (native `/api/generate` silently no-ops
  `messages` payloads); `/v1/chat/completions` was healthy throughout.
- Empty-response recovery: **nudge, don't bounce**. Live evidence
  (run-20261223-214927.log): an attempt came back empty 60s AFTER a fresh
  reload — unloading/reloading costs ~60s and provably cures nothing, so the
  empty path now appends a repair nudge ("your reply came back EMPTY…") and
  retries with backoff; nudges are cleaned on success (same `_nudge_index`
  machinery as the parse-error family). Give-up still does its one final
  clean bounce. Mid-task continuation nudges now treat a trailing code span
  (backtick) as a complete reply — finished reports end with backticks and
  nudging them forced pointless empty-prone turns.
- **Empty-turn root cause (verified from run-20261223-221335.log)**: the
  *compaction call itself* overflowed the model window — a ~20.5k-char
  JSON-heavy transcript is ~8k real tokens (~2.6 chars/token for code/JSON,
  NOT chars÷4), which does not fit num_ctx 8192 minus headroom → llama.cpp
  serves an instant empty response, deterministically, and reloads or nudges
  only made it worse (nudges grow the request). Fixes: compactor transcripts
  are window-capped (`_summarizer_transcript` ≈ (num_ctx−headroom)×3×0.8
  chars, head+tail kept, middle dropped; repair attempt shrinks to 0.6×);
  empty retries ≥2 also run `_compress_tool_results()` so nudged retries
  shrink instead of grow; perf log now estimates tokens @2.6/tok.
- **Compaction wire-request fix** (run-20261224-091835.log): the first
  transcript cap never actually applied — the compactor's wire request was
  built from the FULL live history plus the ledger prompt (19941+1022 =
  20963 chars ≈ 8k real tokens > window 8192 → deterministic empties), and
  the ledger-prompt/prior overhead rode on top of the cap. Now the entire
  summarize request is a standalone bounded message (capped transcript +
  prior ledger + prompt, overhead subtracted inside the cap) sent via
  `_chat_stream(messages=…)`, never the live history.
- **Big-project persistence** ("can't tell what it is"): compaction now
  (a) extracts ledger records out of chatty replies (`_extract_ledger`) so a
  weak model's prose wrapper doesn't force the 8k prose fallback, (b) the
  prose fallback itself carries deterministic facts taca extracts without the
  model (`_fallback_handoff`: original task + tool trail + excerpt — a bare
  truncated transcript read as "no prior context" to the model), and (c) each
  compaction receives the PRIOR ledger (`_prior_ledger`/`_ledger_request`)
  with instructions to carry A|/K| records forward — project knowledge
  accumulates across compaction rounds instead of being rediscovered.
- **Resilience**: retries (connection/stream/empty/in-band Glimmer parse errors,
  with a context-nudge so retries aren't identical); watchdog
  (`taca_cli/watchdog.py`) + SIGTERM/SIGHUP handlers unload the model even on
  `kill -9`; unload-on-exit default.
- Context management: `_trim` (hard cap) + `_repair_tool_pairs` (no orphan tool
  results after trimming).
- Tools: read/grep/list/**map_project**/write/edit (jailed paths), scaffold
  (python-cli, fastapi, node-ts, rust, **java** — folder named after project +
  git init), scan_errors (ruff/mypy/python-compile; tsc/cargo/go vet),
  run_shell, web.
- **map_project**: regression-based symbol index of the workspace
  (`tools/map.py`) — signatures only, no bodies; skips build trees + tooling
  dirs (`.claude` etc.), caps output at 6k chars, ranks `src/`-family dirs
  first, ~0.04s on the real SkyK repo (34 files, ~1.2k tokens). System prompt
  tells the agent to run it FIRST on large codebases; rendered readably, not
  as dim JSON.
- **Diff display** (Claude-CLI style): write/edit results and approval
  previews render colored diffs — added lines `black on green`, removed
  `white on red`, headers/context dim — via `Agent._diff_block` (handles
  unified diffs and new-file bodies; counts in the tool line / preview panel
  title; output caps at `_DIFF_SHOWN`=60 rows, preview 150). Verified by unit
  tests on the ANSI codes; prompt_toolkit's ANSI parser honors `bg:` so the
  log paints them.
- Slash commands: /help /btw /model /models /auto /ask /continue /compact
  /session /resume /unload /clear /tools /exit (/quit alias).
  Prompt-embedded `?` selector.
- **Sessions**: per-workspace autosave unchanged + named snapshots
  (`/session <name>` → `~/.taca/sessions/named-<name>.json`), `/resume`
  (list, then resume by number or name into the live session; refuses while
  busy), `--resume <name>` CLI flag loads a snapshot at boot (wins over the
  autosave). `/clear` wipes the conversation, the on-screen log (banner +
  history, via the `agent.ui_reset` hook the UI installs), this workspace's
  autosave + all named snapshots.
- **Turn budget**: `max_turns` (default 20, `/turn <n>`) is per fresh budget;
  when a task burns it while still mid-work (tool calls kept coming),
  `max_auto_continues` (default 3, config) grants extra budgets automatically
  with a dim status line, and only after those are spent does it pause with
  the `/continue` message — `/continue` then always grants one more full
  budget. Covered by `tests/test_agent.py::test_max_turns_stops_loop` +
  `...auto_continues_then_pauses`; `/clear` wipe verified live via a pty
  probe (`/tmp/taca-clear-probe.py`).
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
