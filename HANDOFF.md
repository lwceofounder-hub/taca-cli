# taca-cli — session handoff

Write-up of where the project stands right now (saved for resuming work later).
Last updated: 2026-12-27 (read § "Session resume point" first).

## What taca-cli is

Claude-Code-style agentic coding CLI (Python), backed by local models through an
OpenAI-compatible API. Default model `gpt-oss:20b` via Ollama
(`http://localhost:11434/v1`, actually a llama.cpp `llama-server` behind it).
Cloud OpenAI-compatible APIs also work: set the base URL with `/base-url <url>`
and the key with `/api <key>`; on a cloud URL with no usable key, switching
models with `/model` asks for the key right at the prompt. An expired/invalid
key surfaces on the first HTTP 401/403: the task pauses with a hint to paste a
new key (`/api <key>`) and `/continue` (history kept, resumable). `/reset`
restores every setting to its defaults.

## Readability pass on the agent log (2026-12-26, all verified)

- Tool results no longer print raw JSON: per-shape one-line summaries —
  `read_file` → `⏺ path · lines X–Y of N — full result went to the model`
  (short reads still print their numbered lines, no JSON wrapper), `grep_search`
  → `⏺ N matches in M files (· truncated)`, `list_dir` → `path · N entries` +
  first six names, tool errors → one red `⏺ error — reason` line (the old fall
  back dumped `{…}` and collapsed long results to `⏺ 51 lines; }` — the last
  line of a JSON dump, always `}`).
- `stripped echoed [TOOL_CALLS] noise` went to the debug log only (it fired on
  nearly every turn as a dim on-screen line).
- Final answers re-render as rich Markdown: the stream prints raw text; on
  completion taca retracts the streamed copy (`_stream_log_mark` →
  `truncate_to`) and re-printed through rich Markdown (see below for the
  crop fix that landed after 8f04c2f). REPL-only (mark is None in tests).
  Falls back to plain print if Markdown rendering raises.

## Session resume point — 2026-12-27 (LATEST: evening, read this first)

Live on main (through 8749a36 + README; suite green with --forked, installed
snapshot updated to match). The DesignPatternsWithJava project is FINALIZED
in the user's workspace: 23/23 patterns (Behavioral 11 incl. mediator),
121 files with per-pattern tests, 0 compile errors, Main runs demos + single
dispatch (nemotron-bolt-full live run did it; completion audit filled the
missing Mediator). User's cloud setup: Vultr Inference
(https://api.vultrinference.com/v1, model glm-5.3-flash — key verified 200;
earlier NVIDIA z-ai key hangs server-side).

LEFT OPEN (resume here):
1. **In-process suite order quirk** — test_task_run_audits_missing_planned_
   items passes isolated + --forked (71/71 green) but fails in the full
   in-process run: some earlier test in test_agent.py leaks state (suspect a
   non-reverted module patch). Bisect repeatedly hit tooling pitfalls
   (-p no:cacheprovider produced silent empty runs; @/tmp-file pytest args
   are NOT pytest syntax). A pytest -v --collect-only sweep with plain
   node-id args + proper exit-code reads is the way in.
2. **Windows installer (install.ps1)** — NOT built; user will say when.
3. User conventions encoded (all pushed): namespace io.github.<user> every
   stack; TACA-says comments; taxonomy plan→place→audit; complete
   .gitignore, no git init; /uninstall; banner credentials REMOVED
   (never show base_url/key in UI — user's standing rule); prompt-stack
   recall; /context to 1M; cli auto-clear + HH-mm-ssss-cli-history.txt
   transcript; cloud silent-wedge fail-fast; base-url invoke-suffix strip.

## Session resume point — 2026-12-27 (after 8f04c2f)

Pushed through **8f04c2f**. The following fixes are DONE and suite-verified
(166 green) but **uncommitted / unpushed** (awaiting the user's yes):

1. **Reasoning-dot line breaks** — the `·`-every-256-chars progress dots no
   longer glue onto the next line: `_consume_stream` breaks the line when
   content first arrives, and again at end-of-turn when a tool-call-only
   turn printed dots (live nemotron showed `····⏺ grep_search…`).
2. **Honest read_file ranges** — `tools/fs.py read_file` truncates at a
   line boundary, sets `end_line` to the served line, returns
   `truncated: true` + a note; agent summary shows `lines X–Y of N ·
   truncated` (before: every `start_line`-only read claimed `3000–37095`).
3. **Cold-start race → APIConnectionError ×5, fixed inline** —
   `_ensure_context` no longer spawns a background thread. INLINE:
   `_ensure_context_now` reads `/api/ps`; if unreachable → trust config;
   if the model is NOT resident → synchronous cold load at num_ctx
   (native `/api/chat`, timeout 600) BEFORE the user's request; else the
   old verify/bounce path. Root cause: the background resize raced the
   user's v1 request, saw a default-ctx resident instance, force-unloaded
   it mid-request → 5 × APIConnectionError → give-up (live nemotron-bolt
   12GB). `_native_base()`/`_ps_models()` helpers added; `_ensure_context`
   still instant for FakeClient/cloud. test_auth_rejected_401 no-ops
   `_ensure_context` (its `_C` client isn't FakeClient).
4. **Markdown crop fix ("some texts are not done yet")** — under the log
   console's `soft_wrap=True`, rich Markdown list/table machinery CROPS
   long lines at the width (reproduced: cut at col ~105 mid-word). New
   `Agent._print_markdown(safe)`: hard-wrapping `Console` over the same
   log sink, width = live `shutil.get_terminal_size()` (clamped 40–220).
   The finished-answer path calls it (retract first, unchanged).
5. **TEST-SUITE LEAK into real config — fixed, never again** —
   tests/test_settings.py cases that save config had no `TACA_HOME`
   isolation, so pytest wrote the test placeholder
   `http://my.server:8000/v1` into the user's REAL `~/.taca/config.json`
   repeatedly. The user was furious and rightly blamed taca/assistant.
   Now: `_isolated_taca_home` autouse fixture isolates EVERY settings
   test; full-suite runs are checksum-guarded
   (`shasum ~/.taca/config.json` before/after — verified UNCHANGED).
   NEVER edit the user's `~/.taca/config.json` by hand: the running
   session holds values in memory and re-saves over any manual edit.
6. **Nemotron 500 "expected 'call:' prefix" killed the task — fixed**
   (live session 2026-12-27, user's re-run of the DesignPatterns ask):
   the llama.cpp nemotron tool-call parser raises 500
   `expected 'call:' prefix` when the model skips the literal `call:`
   header inside its tool-call wrapper. The APIStatusError-500 branch's
   keyword list did not match it → final else → `_api_failed` →
   "Reply stream lost mid-task" (one 500 killed a 5-minute task).
   Fix: module-level `_TOOL_PARSE_ERROR_TOKENS` + `_is_tool_parse_error()`
   shared by BOTH the 500 branch and the generic mid-stream exception
   branch (also gained `invalid tool call arguments` — seen in run logs —
   and `prediction aborted` now treated as parse-error in the 500 branch
   too); `_tool_parse_nudge` gained a `'call:'` branch telling the model
   to emit ONE clean tool call with no prose.
7. **create_project result + system prompt now anchor paths to the
   project folder** — same live session: after `create_project`, the
   model assumed the tool base "moved into" the project, `mkdir -p
   src/...` landed in the WORKSPACE root → a tree of stray EMPTY folders
   next to the project (files themselves were written correctly). Now
   `create_project`'s result carries a `note` (paths stay
   WORKSPACE-relative, prefix every project path with `<project>/`,
   `cd <project> && ...` in shell, write_file makes parents — never
   `mkdir -p` for source dirs), and SYSTEM_PROMPT_TEMPLATE gained a
   PATH ANCHORING bullet with the same rules. Tests:
   `test_nemotron_call_prefix_500_retries_instead_of_dying`,
   `test_result_note_anchors_path_to_project_prefix`.
8. **User's standing code conventions, ALL stacks (2026-12-27)** — asked
   for on nemotron + DesignPatterns runs, user's exact words in quotes:
   a) NAMESPACE: source under the reverse-domain namespace
   ("io.github.ayechanaungthwin, that's src/io/github/ayechanaungthwin").
   `scaffold.code_namespace()` (TACA_CODE_NAMESPACE env override, else
   io.github.<osuser>) + `code_author()`; templates bake it in: java →
   src/<ns-as-dirs>/Main.java + package + run cmd as `// TACA says:`
   comment ({name} resolved inside _java_steps — java skips .format for
   raw-brace safety), csharp* → `<RootNamespace>{ns}.{pkg}</RootNamespace>`
   + namespace lines; node-ts → scoped `"name": "@<handle>/<npmname>"`
   (lowercased via npm_name()), rust/python → author metadata;
   SYSTEM_PROMPT NAMESPACE RULE maps go (`github.com/<user>/<project>`
   module), vue/node, ruby, arduino, C, python too.
   b) TACA SAYS: ALL comments the model writes in code files are
   `TACA says:` comments — `// TACA says: <what>` single-line
   (`# TACA says:` where the line comment is `#`), `/* TACA says: ... */`
   multiline, `<!-- TACA says: -->` for markup (vue/xml/html). No bare
   comments without the prefix; commands still never live as code —
   run_shell runs them, and the `_rejects_shell_as_code` refusal message
   (fs.py) teaches the convention.
   c) TAXONOMY LOCK (the `designpatterns/iter/` bug — iterator landed as a
   sibling of Behavioral instead of inside it): user-prescribed folder
   taxonomies must be restated first, every file inside exactly one
   prescribed category, placement verified once before done (strays moved
   with mv + package/import fixups). Prompt rule.
   d) GITIGNORE FIRST: create_project now writes a COMPLETE curated
   .gitignore (OS/editor junk, .env*, logs, dependency caches +
   per-stack artifacts) before anything else — the per-template
   .gitignore keys were REMOVED from all step dicts (single source);
   hand-built stacks (go/vue/ruby/arduino) get a prompt rule to make a
   full-covering .gitignore one of their first steps.
   Tests: test_java_main_lives_in_code_namespace_with_package,
   test_code_namespace_env_override, test_csharp_templates_carry_the_namespace,
   test_node_package_uses_scoped_name, test_rust_crate_carries_author_metadata,
   test_python_pyproject_carries_author_metadata,
   test_gitignore_covers_full_structure,
   test_system_prompt_carries_namespace_and_taca_says_rules.
9. **Placeholder documents — fixed (user hit 2026-12-27)** — asked for a
   500-word Korean essay in GeneralAungSan.txt, nemotron wrote the
   one-line stub "(Essay content in Korean, approximately 500 words, about
   General Aung San)", admitted it in prose, and the verify gate passed
   ("no project → builds not applicable"). New `write_file` guard
   `_rejects_stub_document` (fs.py): (a) binary document formats
   (.doc/.docx/.odt/.pdf/...) always refused — text writes are corrupt
   files; guidance → .txt/.md; (b) text docs (.txt/.md/.rst/.tex/.csv/
   .srt): empty content refused (mirrors the code-file empty guard), and
   stub shapes refused — parenthetical first line
   `\((essay|article|content|summary|description|…)` at any length, or
   short (<400) content with stub hints ("placeholder",
   "approximately", "…goes here") / a word-count pattern ("500 words")
   or a description parenthetical. Refusal message tells the model to
   compose the REAL text in the same call and that a placeholder is not
   a completion. SYSTEM_PROMPT gained "NO PLACEHOLDER DOCUMENTS"
   (never describe-instead-of-contain; if the ask is beyond the model,
   SAY so instead of writing a stub). Tests:
   test_placeholder_document_refused, test_real_document_content_still_writes,
   test_binary_document_formats_refused.
10. **/uninstall slash command (2026-12-27, pushed)** — uninstall the entire
    taca-cli from inside the running app, two-step confirmed:
    `/uninstall` (no arg) shows what would be removed and asks to retype;
    `/uninstall confirm` removes the install dir (located from
    sys.executable → .venv parent), the ~/.local/bin/taca symlink (target
    compared BEFORE deletion), and every markered PATH block from the rc
    files; `/uninstall confirm all` additionally removes ~/.taca (config,
    sessions, logs). Returns True so the app exits (its own venv is gone).
    SAFETY: a checkout having .git (dev tree, e.g. Documents/Projects/
    taca-cli running editable) is REFUSED — /uninstall never deletes a
    git repository. Tests in test_cli.py (fake-install layout, block
    stripping, full flow, dev-checkout refusal, no-confirm noop).

Open next steps:
- ~~Installer PATH wiring~~ — DONE 2026-12-27, commit 86cbbcd: fresh Macs
  left `taca` uncallable (~/.local/bin is not on a default PATH and the
  installer only warned). install.sh now appends an idempotent markered
  PATH block to the rc file (zsh/bash/fish/sh), uninstall removes it,
  re-runs don't duplicate it. Verified e2e via the real curl-pipe into an
  isolated fake HOME: fresh interactive zsh resolves `taca 0.1.0`.
- install.ps1 for Windows (user asked about `curl | bash` on Windows;
  WSL works as-is but native Windows breaks on the `.venv/bin/` layout +
  symlink). DO NOT build until the user asks explicitly.
- ~~commit + push items 1–5~~ — DONE (user's explicit yes; see the commit
  this file rides with / the commit following 364de40).
- Consider a default `end_line` window for read_file (nemotron walks files
  ~700 lines at a time via repeated `start_line`-only reads).
- Leftover screen sessions `fs-dbg2` / `fs-final` run the INSTALLED taca
  (`$HOME/.local/bin/taca`) in /tmp/taca-live — not started by the current
  session owner; kill at will if stale.
- Live-verify the cold-start load on nemotron when the user re-runs a task.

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
- Repetition-loop aborts (`API 500: prediction aborted, token repeat limit
  reached`) join the nudge-and-retry family in BOTH the status-500 and
  mid-stream paths, with a dedicated loop-breaking nudge (do NOT repeat;
  next undone step, one new call) — a prior pause on this cost an
  interactive session its momentum.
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
- **Mid-size instant-EOS wall (run-20261224-112554.log)**: a 12.4k-char
  (~5k real tokens, well under the window) request returned empty across
  fresh reloads — content-induced EOS, not overflow. Mixed with streams that
  die mid-generation (~60s) and get discarded. Fixes: `_consume_stream`
  salvages partial replies when a live stream dies (the partial text becomes
  the turn, continuation nudges take over — 30-60s of work is no longer
  thrown away); empty retries mutate the request progressively (tool
  **Partial-stream salvage also keeps streamed TOOL CALLS**: run #2's log
  showed 60s attempts where the model streamed only a write_file call's XML
  and the stream cut — the salvage guard (text<20 chars → raise) threw the
  call away and re-asked, forever. Now fragments are returned too; a broken
  wrapper trips the downstream nudge, a valid one executes.
  results compressed to cap/2, /4, min 600 chars per streak step — same
  content in → same EOS out, different content can unstick it); give-up
  bounce capped at ONE (a reload doesn't cure content-induced EOS).
- **Context-window trust** (the real reason "8k walls" appeared at ~4k-token
  prompts): the resize only applies at LOAD time — a resident instance that
  won the load race silently keeps the server default (4096) while taca
  budgets for 8192 (`/api/show` says the GGUF supports 1M). Now taca reads
  the truth from `/api/ps` after the ensure; on a mismatch it unloads and
  cold-reloads with num_ctx until `/api/ps` confirms (6 tries), and all
  budget math (`prompt_token_budget`, transcript cap) uses the VERIFIED
  window (`_effective_num_ctx`), not the config. Tests never hit the live
  server (FakeClient short-circuits `_ensure_context_now`).
- **Budget ratio corrected to 2.6 chars/token** (was 3): at ×3, an
  18.5k-char history budgeted as 6.2k tokens but really packs ~7.1k + ~1.5k
  tool schemas + 640 headroom ≈ 8.9k > 8192 — the 12-18k zone where replies
   kept dying. Compaction now triggers earlier and everything fits. Empty
  retries skeletonize tool results to 280-char heads at streak ≥4.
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
- **Completeness contract line**: every task request is followed by a fixed
  user-message contract ("You are a senior software engineer. Always write
  complete, fully implemented, runnable code… never truncate… never leave
  functions unimplemented") — per user requirement, added after every prompt
  the agent runs. Verify-gate upgrades: only a real `run_shell` build with
  exit 0 satisfies verification (scan_errors does NOT count); the plan guard
  catches prose plans with/without code fences ("I'll…", "Next step…");
  devstral's tool support was verified via direct API probe.
- **/init → TACA.md** (taca's CLAUDE.md): `/init` runs a full agent task
  (`INIT_TASK_PROMPT`: map_project → manifests → entry files → write_file
  TACA.md with Build & test / Architecture / Conventions & gotchas, ≤120
  lines). The workspace TACA.md auto-loads into the system prompt at boot
  (`_taca_md_notes`, mtime-tracked so /init's write applies without a
  restart; capped ~4k chars) — future sessions boot knowing the project.
- Map-churn fix: the ledger prompt now distills any map_project output into
  A|repo| records (≤15) so compaction never throws the map away; the system
  prompt says run map_project ONCE per task, never to re-orient. Plus a
  tool-level guard (`_map_handler`): re-running map_project with the same
  map STILL in the live history returns a ~100-char stub
  (`unchanged_note`, matched by a hash fingerprint that survives JSON
  escaping); after a compaction drops the map, the full map runs again.
- **Resilience**: retries (connection/stream/empty/in-band Glimmer parse errors,
  with a context-nudge so retries aren't identical); watchdog
  (`taca_cli/watchdog.py`) + SIGTERM/SIGHUP handlers unload the model even on
  `kill -9`; unload-on-exit default.
- **User-constraint persistence + read-shortcut guard**: ledgers carry `C|`
  constraint records (e.g. `C|skip=README,CLAUDE`) and the system prompt says
  never to open excluded files and to explore with map_project/grep/read_file
  — plus a hard guard: `run_shell` commands built purely of file readers or
  ≥2 read-only recon programs (`read_shortcut_note` in tools/shell.py) are
  refused with a redirect to the code tools; real work runs normally.
- **Budget floor**: `prompt_token_budget` never drops below system-prompt
  tokens + 600 — below that, `_enforce_budget` re-compacts a
  system+ledger history every turn and the loop churns into compact/fallback
  storms (found via a tiny-num_ctx test).
- **Speed + accuracy at bigger windows**: the model stays hot between
  responses (`unload_on_idle` off, keep_alive 30 min — the per-ask
  reload was the dominant latency, and the reload window is where empty
  turns came from); retry sleeps halved (nudged retries are non-identical);
  context length itself doesn't slow generation (only prefill scales, and
  prefix caching makes per-turn prefill a small delta). Accuracy at long
  contexts: the Glimmer GGUF trains at 4096 → 8k is mild extrapolation,
  more is worse ("lost in the middle") — so state is pinned to the
  attention edge: `_ledger_pin` re-states goal + C-constraints + next
  steps at the END of each request (transient, removed after; ~150
  chars, cache-friendly).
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
  `white on red`, headers/context dim — **new-file bodies render plain** (no
  green bg; green means edits only, per user preference; counts still +N) and
  the tool-parse nudge gains a dedicated case for **truncated tool-call JSON**
  ("unexpected end of JSON input", gpt-oss family) → instructs a SHORTER
  split payload instead of a re-echo — via `Agent._diff_block` (handles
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

## Java pieces REVERTED (2026-12-25/26, user request — "revert it all about java")

The CalculatorSwing investigation's JAVA-ONLY additions were removed from
taca-cli; the generic fixes that came out of the same session STAY:
- REMOVED: scan_errors javac toolchain (parse_javac/`_javac_usable`,
  `java-build` markers, mvn runner), `setup_toolchain('java')` tool +
  its ToolSpec/imports, the java sentence in the verify prompt line, the
  `_TEMPLATE_NOTES` scaffold note, and their tests.
- KEPT (generic, from those commits): the fs "shell-commands-as-code" write
  guard + its tests, empty-code-write refusal, one-project-per-task rule,
  fence-to-fence markdown recovery pairing, run_shell $HOME-toolchain PATH
  shim, MISSING TOOLCHAIN RULE (web_search wording), num_ctx-32k test update.
- The CalculatorSwing artifacts (repaired src/Main.java, README) live in the
  java project itself and are NOT reverted. A REAL JDK is now installed at
  `~/jdk-17/jdk-17.0.13+11/Contents/Home/bin/javac` — found via the run_shell
  PATH shim (the /usr/bin/javac stub still exists and still exits 1).

## 2026-12-26 session — /launch, Esc×3 pause, CPR-junk scrub, tool-crash fixes

1. **/launch** (`tools/launch.py` + `run_launch_cmd` in cli.py): deterministic
   build+run of the current project — NO model in the loop (models misread
   "compile and launch for me"). Detects the project by manifest
   (pom/build.gradle/package.json/Cargo/pyproject/setup.py, loose
   main/app/run.py, or manifest-less `src/*.java` with a `static void main`
   class; nested subprojects are picked by newest mtime; subprojects don't
   misclassify the workspace root — java depth ≤2 check). Builds (maven
   package / gradle build / npm [install+]build / cargo build --release /
   dotnet build / javac chunked into bin/ / py_compile), then runs DETACHED
   (`start_new_session`, log → `~/.taca/launch/<project>.log`, stdin devnull).
   Sleeps 1.5s and reports "exited immediately + log tail" instead of a lying
   launch. Wired: `/launch` in INSTANT_SLASH (own parallel thread, safe
   mid-task/mid-approval), SLASH_COMMANDS + /help, completer, prompt rule
   ("RUN/START/LAUNCH/TEST → tell the user to type /launch"). Verified live:
   real JDK compiles the Swing-less java fixture, `java -cp bin Main` runs
   detached, log captured.
2. **Esc×3 pauses** the running task (cli.py escape handler, tap-state in
   `state["esc_taps"]`): Esc×2 clears the field (unchanged), Esc×3 within
   ~1.0s pauses — denys a pending approval or sets `cancel_requested`; a
   cancelled task now sets `awaiting_continue` (agent.py run() finally) and
   prints "⏸ Task paused — /continue resumes", so pause is resumable. Ctrl+C
   single-press text updated to "pausing…". Status line now advertises
   "Esc×3 pauses" (busy) and "/launch runs the app" (idle).
3. **CPR-junk scrub** (cli.py `scrub_leaked_sequences`, wired into
   `input_buffer.on_text_changed`): full-screen apps CPR-query the terminal
   every render; under taca's 0.4s `_poke` invalidation the reply tail can
   race past the waiter and type "24;80R" (user-confirmed) into the prompt
   box. The scrubber removes a tail matching `N;MR` or SGR-mouse
   `<a;b;cM` the moment it lands; normal text untouched (tests).
4. **Tool-crash fixes** (this session's first commit): approval diff-preview
   is best-effort (was: `write_file(old_string=…)` raised TypeError BEFORE
   any prompt and killed the task mid-build); tool-shape confusion
   (write_file+old_string / edit_file+content) intercepted pre-approval with
   an edit_file/write_file redirect; ONE PROJECT PER TASK tightened
   (half-built-by-a-dead-task projects get continued, never re-scaffolded).

## Machine note

- A REAL JDK is now installed (`~/jdk-17/jdk-17.0.13+11/…/Home/bin/javac`,
  found by the PATH shim). Maven IS present too, in the user's workspace
  (`./maven3/bin/mvn` relative to the DesignPatternsWithJava workspace — the
  2026-12-26 live run did `./maven3/bin/mvn -q clean package` exit 0); maven
  is NOT on the global PATH but taca model runs find it when the model points
  at `./maven3/bin/mvn`.

## Latest commit-by-commit (resume from 41eb498 → a49d5d7, 2026-12-26)

1. **dfde0ba — /auto outside-workspace ALWAYS asks**: run_shell writes whose
   targets escape the workspace no longer refuse silently to the model —
   they escalate to the real approval prompt EVERY time ("always" grants that
   command only). Toolchain caches (~/.npm, ~/.nuget, Library/Caches, …)
   stay auto-allowed. CRITICAL fix riding along: the destructive-ask/else
   block used to OVERWRITE the escalated result with plain execution (even a
   user DENIAL ran the command!) — the block is now guarded by the
   escalation flag. Tests: deny-pauses-nothing-written, approve-runs-once.
2. **41eb498 — harmony/reasoning models (gpt-oss) fixed**: taca's config now
   runs `gpt-oss-full:latest` (num_ctx 32768, `~/.taca/config.json`). gpt-oss
   streams the whole reply into `delta.reasoning`/`message.reasoning` with
   content "" — every attempt looked empty. Now: reasoning deltas tracked
   (`_last_think_chars`, `_think_capable`, `_consume_stream/_consume_nonstream`),
   reasoning-only cut streams still raise into the ladder (never salvaged as
   content); reasoning-only empty turns get the targeted "answer NOW" nudge;
   no-tools escape uses max_tokens=900 for thinking models (140 otherwise);
   dim `·` markers show thinking live. Poison evidence was
   logs/poison-143028.json; repro: trivial non-stream request returns
   reasoning-only.
3. **d1a7b4d — session prompt memory** (user rule: "the whole context of each
   prompt must be remembered; /clear releases it"):
   - `_absorb_user_constraints`: requirement-style lines from EVERY user
     prompt kept verbatim (`user_constraints`, ≤12) — pinned at the attention
     edge every turn via `_ledger_pin` (works BEFORE any ledger exists), and
     re-embedded into every compaction ledger as `C|user-requirement:` plus
     the prose fallback ("USER REQUIREMENTS (standing)").
   - `user_prompts`: every ask verbatim (≤20×4k) → compaction adds `P|user-ask:`
     digests (half the ledger cap) + fallback lists recent asks.
   - Both persist in session save/load + named snapshots; /clear wipes them.
4. **a49d5d7 — refusal guard + suppression**: "I'm sorry, but I can't complete
   … in a single response" no longer ends a mid-task run (new REFUSAL GUARD
   in run()'s no-tool branch, ≤3 pushes: "take the NEXT single step, one tool
   call"). The streamed refusal text is HIDDEN from the display: the log
   sink (`LogSink.truncate_to`, `sink.log` ref) + agent `_log_mark`/
   `_log_retract` + `_stream_log_mark` (first content char of each reply,
   stream and non-stream) roll the log back to the mark and print
   "(refusal suppressed — continuing step-by-step)". Text stays in the model
   context.
5. **/command <shell>** (INSTANT_SLASH, parallel thread like /launch): direct
   shell escape via run_shell with the toolchain PATH shim (java -version
   verified live: Temurin 17.0.13). Output + exit code to the log.
6. **Input-field styling**: `SlashFirstTokenLexer` (subclasses
   prompt_toolkit.lexers.Lexer — a duck-typed lexer crashes BufferControl
   with AttributeError: no invalidation_hash) colors the leading slash
   token orange (#ffa500 bold), rest normal white; repl-style `slash-cmd`.
   Also `scrub_leaked_sequences`: CPR reply tails ("24;80R", user-confirmed)
   and SGR mouse tails are scrubbed on_text_changed.
7. Suite state: 159 tests green (`PYTHONPATH=src .venv/bin/python -m
   pytest`). Next open ideas: `reasoning_effort: low`/`think:false` for
   gpt-oss turns if stalls persist; the CPR leak could also be fixed at the
   source (PT renderer) someday — the scrubber is the pragmatic stopgap.

11. **Prescribed-taxonomy enforcement — plan → place → per-write check
    (2026-12-27, pushed)** — the GoF run dropped 10 BEHAVIORAL patterns
    into creational/ (no path was invalid, so nothing flagged it: the
    model just reused its first folder prefix across a batch). Now:
    - `_parse_taxonomy` (agent.py): mechanically extracts ANY prescribed
      folder taxonomy from the task prompt ('into N main folders: A, B,
      and C' — Capitalized names only; works for arch-layers, go, vue,
      whatever; GoF-agnostic). Trailing 'and X' handled ('Handlers,
      Services, and Repositories' → 3 names).
    - task_taxonomy rides with the task (run() sets it; /continue keeps
      it; a fresh non-taxonomic ask clears it) and injects a
      separation-of-concerns PLAN directive (restate item→folder mapping
      BEFORE the first write; check dir↔content on every write).
    - Generic stamp layer: EVERY write_file/edit_file result carries a
      `taxonomy` line — prescribed folders + the folder the file actually
      landed in (or a 'NONE of them' warning) → drift is visible per write
      and the model self-corrects. ANY stack/language.
    - Audit layer (dormant unless the taxonomy IS the canonical GoF trio):
      `_taxonomy_violation` hard-REFUSES a known GoF pattern written into
      the wrong category before any approval/execution (creational/
      observer → 'observer is a BEHAVIORAL GoF pattern …').
    Tests: parse (arbitrary names, guards), violation (trio-only audit,
    dormant for other taxonomies), run() set/clear + plan injection,
    stamp/violation on _execute_tool_call. Suite 188 green.
12. **Stale-install incident (2026-12-27 17:47 run)** — the user's taca ran
    the INSTALLED snapshot (my 13:55 installer test repointed ~/.local/bin
    before the taxonomy commits existed) → old binary, no gate → behavioral
    patterns landed in Creational again. Both fixed + documented:
    installed snapshot updated from main (taxonomy gate verified loading),
    symlink convention noted — after dev commits always run
    `bash install.sh update` so the running binary matches main.
    The model itself relocates pre-existing stray patterns on the next run
    (ONE PROJECT PER TASK + taxonomy verify step: mv + package fixups).
13. **CLI auto-clear + per-session transcript (2026-12-27, pushed)** — the
    on-screen log re-renders on every keystroke and got heavy; now at
    250k chars the screen clears itself with the notice
    "Clear text automatically to lightweight in cli." — and NOTHING is
    lost: every console line streams (ANSI-stripped) to
    ~/.taca/history/HH-mm-ssss-cli-history.txt (PC local time in the
    per-session name), written live, closed via atexit. Module-level
    cli_log_write/cli_hist_filename/_open_cli_history in cli.py; LogSink
    delegates. The old 800k cut (which silently dropped text) is gone.
    NOTE: one order-dependent suite quirk remains —
    test_task_run_audits_missing_planned_items passes in isolation and
    forked but fails in the full in-process run (some earlier test leaks
    state); bisect sweeps kept hitting the -p no:cacheprovider +
    @/tmp-args pitfalls; rerun with pytest-forked (installed) if it bites.
14. **Prompt-stack recall (↑/↓, 2026-12-27, pushed)** — every submitted
    prompt (tasks, /commands too) lands in _PROMPT_STACK (newest last,
    exact-repeat collapses, 200 cap); ↑/↓ in the input field rewrite the
    field: ↑ walks back (caret at end), ↓ forward, past newest returns the
    draft the field held; empty stack → default caret arrows. Approvals
    keep their own ↑/↓ menu (filter). push_prompt_stack /
    prompt_stack_nav module-level; on_accept records; 20 cli tests green.
15. **Windows installer crash fixed (2026-12-27, taca-cli.ps1)** — two bugs hit
    on a real PS 5.1 install: (a) the version probe
    `-c 'print("%d.%d" % (...))'` died with a Python SyntaxError because
    PS 5.1 strips embedded double quotes when building a native command line;
    replaced with a quote-free payload
    (`-c 'import platform; print(platform.python_version())'`) — verified: no
    native-call payload in the file carries embedded `"` anymore.
    (b) pip self-upgrade ran through the `pip.exe` shim, which pip 25+ refuses
    ("ERROR: To modify pip, please run: python.exe -m pip install ...") and the
    script printed "[+] pip upgraded" without checking $LASTEXITCODE; now it
    drives pip via the venv's `python.exe -m pip` (POSIX: `bin/python`) and
    degrades to a warning if the self-upgrade fails. Also: README's Windows
    section now states `irm | iex` is PowerShell-only (cmd.exe users hit
    "'irm' is not recognized") and documents the curl +
    `powershell -ExecutionPolicy Bypass -File` path. install.sh was never
    affected (bash quoting keeps the quotes intact). Note: install.sh was
    accidentally overwritten twice by chat-snippet extraction during this
    fix and was restored verbatim, then verified with a full sandboxed
    end-to-end install (isolated HOME, exit 0, "Installed taca 0.1.0").
16. **cmd.exe bootstrap (2026-12-27, taca-cli.cmd, pushed 331df22)** — new
    root-level batch file for shells with no irm/iex: it fetches
    taca-cli.ps1 itself (curl.exe first, TLS 1.2 Invoke-WebRequest
    fallback for pre-1803 Windows), prefers a sibling taca-cli.ps1 in repo
    checkouts, runs it with `-NoProfile -ExecutionPolicy Bypass` (run-
    scoped, policy untouched) and propagates its exit code. Stored CRLF +
    ASCII-only so cmd parses it deterministically. README Windows section
    documents `taca-cli.cmd [update|uninstall|help]`. Full pytest suite
    re-verified green (forked, 222 tests, exit 0) after these changes.
17. **Yes/no questions were triggering tools + Windows-updates parity
    (2026-12-28, uncommitted)** — user complaint in the live 19:15 session:
    queued "have you pushed to git?" (answer-only ask) got the
    task-continuation combined framing (_COMBINED_NOTE: "treat it as part
    of the current effort") → the model answered AND then edit_file'd
    HANDOFF.md + queued `git add && commit && git push origin main` on its
    own. Fixes, mirrored by tests (suite 229 green, --forked):
    a) `_is_informational_question(agent.py)` — conservative detector:
       '?'-terminated, ≤240 chars, NO whole-word work verb
       (make/create/write/edit/fix/add/install/build/run/delete/commit/
       push/...). Word-boundary matching keeps noun/past forms out ("have
       you pushed?" still detects; "can you run the tests?" does not).
    b) run() sets `task_question` per ask; question asks inject the
       ANSWER-ONLY directive message (ZERO tool calls, don't check, don't
       back the answer); a queued/combo question is framed with the new
       _QUESTION_COMBINED_NOTE (question ABOUT the effort, not part OF it).
    c) Tool-loop guard: in answer-only mode write_file/edit_file/
       create_project/run_shell calls are REFUSED before execution or any
       approval dialog — tool result = refusal redirect ("give the direct
       answer as plain text; if an action is truly needed, END your reply
       and tell the user to request it as work"); dim on-screen line
       `answer-only ask — <tool> refused`. Read-only tools (read_file/
       grep/list_dir/map_project) still allowed.
    d) SYSTEM_PROMPT gained "QUESTIONS ARE NOT TASKS" (answer in ONE short
       reply, ZERO tool calls).
    Tests: test_informational_question_detection,
    test_answer_only_ask_refuses_write_tools, test_work_ask_still_executes_tools,
    test_combined_question_gets_question_framing,
    test_system_prompt_carries_answer_only_rule (+ roles update in
    test_tool_loop_reads_file_and_finishes).
    Windows parity (user rule 2026-12-28: "whenever the taca-cli for mac is
    updated, it gets update in ps file, too"): REAL bug found —
    taca-cli.ps1's Install-Taca never cleared a previous $InstallDir, so
    `update` was a pip NO-OP on Windows (old venv survives → "taca-cli
    0.1.0 already satisfied" → new code never copied; install.sh rm -rf's
    first, so Mac updates worked). Now ps1 clears the previous install
    after the fetch+python pick succeed (running taca locking the venv →
    clean Die "close every taca session"). NEW tests/test_installers.py =
    parity tripwire: PARITY_MARKERS assert install.sh and taca-cli.ps1
    agree on repo/modes/py39 handling/constraints matrix/PATH marker/
    ollama guidance/one-liner/TACA-says, and both update modes clear the
    stale install — every future installer change must land in BOTH twins
    in the same commit or the suite fails.
18. **Windows boot crash: signal.SIGHUP (2026-12-28, user-reported)** — real
    Windows run died in cli main() before the REPL:
    "AttributeError: module 'signal' has no attribute 'SIGHUP'" at
    _install_death_handlers — the tuple (signal.SIGTERM, signal.SIGHUP) was
    evaluated BEFORE the try that caught AttributeError. Fixes:
    a) cli.py death handlers now getattr each signal name at loop time
       (SIGTERM/SIGHUP; missing names skipped — Windows has SIGTERM only).
    b) _start_unload_watchdog's subprocess.Popen no longer uses
       start_new_session=True unconditionally (POSIX-only): on os.name=='nt'
       it spawns with CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS.
    c) watchdog._parent_alive: on Windows uses OpenProcess(0x1000) +
       GetExitCodeProcess (STILL_ACTIVE!=259) instead of os.kill(pid, 0)
       (undocumented existence probe there); POSIX path unchanged.
    d) NEW tests/test_windows_boot.py = tripwire (no bare POSIX-signal
       tuple, platform-gated spawn/liveness) + local sanity for the
       handler install. Suite 233 green (--forked), config checksum clean.
    CONFIRMED (2026-12-28, user's real Windows box): after e9946a0 the
    downloaded installer works — `taca` boots on native Windows.
19. **Typed-while-working joins the live context (no queue) + completer
    completes the command word only (2026-12-28, pushed)** — user rules:
    "if it's not using /queue-prompt, the prompt should not be in queue but
    directly added to the text conversation and context", and "when we use
    slash command and press tab, only complete the command not the rest
    placeholder text like <url>, [clear|poll]":
    a) Agent._absorb_queued(): at EVERY turn boundary of the running task
       the input queue is drained — plain text is appended into the live
       conversation (question asks get _QUESTION_COMBINED_NOTE framing,
       everything else _COMBINED_NOTE; wording made injection-accurate:
       "(the user typed this while the task was running)") + user
       constraint/prompt memories absorb it; slash items are requeued in
       insertion order for the chain to execute after the task. On-screen
       dim line `↳ N queued input(s) added to the running task's
       context`. run_task_chain docstring updated; cli "queued — continues
       the running task's context" status line for plain typing now reads
       "(added to the running task's context on its next step)" (the
       /queue-prompt line keeps the queue wording — that IS a queue).
    b) SlashCompleter: inserts ONLY the bare command word (never the
       placeholder sigils; trailing space kept when the command takes an
       argument so /model <TAB> argument completion still fires); menu
       display still shows the full signature.
    Tests: test_absorb_queued_adds_text_to_live_context,
    test_absorb_queued_non_question_uses_combined_framing,
    test_absorb_queued_keeps_insertion_order_of_slash_items,
    test_completer_inserts_only_the_command_word,
    test_completer_arg_completion_still_works (+ monotonic-fresh cache fix:
    "at: 0.0" only looks fresh under 20s of uptime — order-dependent
    failure found in the full-suite run).
    4 existing queue tests rewritten to the new contract:
    test_queued_messages_join_the_live_context_NOT_a_second_task,
    test_chain_keeps_queue_when_paused (only slash stays queued; plain text
    already absorbed), test_queued_input_runs_combined_with_finished_task
    (now lands in the FIRST request wire), test_combined_queue_stops_when_
    model_asks_back (both plain items absorbed; question-only reply still
    freezes the chain).
