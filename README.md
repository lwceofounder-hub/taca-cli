# taca-cli

`taca` is a Claude-Code-style agentic coding CLI that runs a local model through any OpenAI-compatible API server — Ollama (default), LM Studio, vLLM — and lets it explore and edit your project with a small, jailed tool set.

## Install

### macOS / Linux

One-liner (downloads `install.sh` from GitHub and runs it — installs to `~/.local/share/taca-cli`, symlinks the `taca` command into `~/.local/bin`):

```bash
curl -fsSL https://raw.githubusercontent.com/lwceofounder-hub/taca-cli/main/install.sh | bash
```

Or with wget, or `bash install.sh` after cloning:

```bash
wget -qO- https://raw.githubusercontent.com/lwceofounder-hub/taca-cli/main/install.sh | bash
```

The script handles everything: fetches the latest source from GitHub, creates an isolated `.venv`, installs the package, and puts `taca` on your `PATH`. Requirements: Python **3.9+** (3.11+ recommended) and either `git` or `curl`/`wget`.

```bash
bash install.sh            # first install / reinstall
bash install.sh update     # re-fetch the latest code from GitHub
bash install.sh uninstall  # remove everything it installed
```

Then follow the **Setup** section below to pull the model.

### Windows (PowerShell)

`taca-cli.ps1` in the repo root is the PowerShell twin of `install.sh` — same
flow (fetch → venv → pip → PATH), Windows-native. Run the one-liner in
**PowerShell** (`Win` key → type `powershell` → Enter). It will NOT work in
cmd.exe: `irm` and `iex` are PowerShell cmdlets, and cmd reports
`'irm' is not recognized as an internal or external command`. In cmd, use
curl instead (Windows 10+ ships it) to download the script, then run it from
PowerShell:

```powershell
irm https://raw.githubusercontent.com/lwceofounder-hub/taca-cli/main/taca-cli.ps1 | iex
```

Or download first, then run (same switches as the bash installer):

```powershell
irm https://raw.githubusercontent.com/lwceofounder-hub/taca-cli/main/taca-cli.ps1 -OutFile taca-cli.ps1
.\taca-cli.ps1            # first install / reinstall
.\taca-cli.ps1 update     # re-fetch the latest code from GitHub
.\taca-cli.ps1 uninstall  # remove everything it installed
.\taca-cli.ps1 -Help      # usage
```

```cmd
curl -fsSL https://raw.githubusercontent.com/lwceofounder-hub/taca-cli/main/taca-cli.ps1 -o taca-cli.ps1
powershell -ExecutionPolicy Bypass -File taca-cli.ps1
```

From cmd.exe you can also run `taca-cli.cmd` (same folder) — it downloads the
PowerShell installer itself (curl, with an `Invoke-WebRequest` fallback) and
runs it with `-ExecutionPolicy Bypass`, so no PowerShell knowledge is needed:
`taca-cli.cmd`, `taca-cli.cmd update`, `taca-cli.cmd uninstall`, `taca-cli.cmd help`.

What it does on Windows: picks a Python ≥ 3.9 (`py` launcher, then `python`),
builds `%LOCALAPPDATA%\taca-cli\.venv`, pip-installs the package (with the
`constraints/py39.txt` pin on 3.9), writes `taca.cmd` + `taca.ps1` shims into
`<install dir>\bin`, registers that dir on your **User PATH** (new terminals
resolve `taca` in cmd, PowerShell and Windows Terminal) and wires the same dir
into your PowerShell profile for the current shell. Requirements: Python
**3.9+** and either `git` or `curl`/`tar` (all three ship with Windows 10+ /
Git for Windows). If `irm … | iex` is blocked by execution policy, use the
download-and-run variant above (`Get-ExecutionPolicy -Scope CurrentUser` →
`RemoteSigned` also fixes it permanently).

> `taca` works the same on Windows: `cd my-project; taca` in PowerShell or cmd.
> Config still lives in `~/.taca/config.json`.

## Tools

| Tool | What it does |
| --- | --- |
| `read_file` | read a file (optionally a line range); oversized reads are cut at a line boundary and the result reports the exact lines served (`truncated: true`+`end_line`), so the log's `lines X–Y of N` stays truthful |
| `grep_search` | regex search across files, optional glob filter |
| `list_dir` | list a directory |
| `map_project` | compact symbol index of the workspace (signatures only) — the one call that answers "what is this project / where does X live" on big repos |
| `write_file` | create/overwrite a file (shows a unified diff first) |
| `edit_file` | exact-string replacement (shows a unified diff first) |
| `create_project` | scaffold `python-cli`, `fastapi`, `node-ts`, `rust`, `java`, `csharp` (console), `csharp-lib` (class library), or `csharp-xunit` — each with a complete stack-aware `.gitignore` (OS/editor junk, env/log files, dependency caches, build artifacts) and source namespaced under `io.github.<user>` (Java: `src/<ns>/...`, C#: namespaced, npm-scoped for Node/Vue, author metadata for Rust/Python). **Never runs `git init`** — the user drives git |
| `scan_errors` | run available toolchains (`ruff`/`mypy`, `tsc --noEmit`, `cargo check`, `go vet`, Python compile) and normalize diagnostics to `file:line:col: message` |
| `run_shell` | run a shell command with its cwd jailed to the workspace; installed toolchains (e.g. `~/.dotnet*`) are auto-exposed, approval panels show a plain-English summary of what the command does plus the files it writes |
| `web_search` / `fetch_url` | search (`ddgs`; or Tavily/Brave via `TAVILY_API_KEY` / `BRAVE_API_KEY`) and read a URL |
| `taca-cli.ps1` (Windows installer) | repo root — the PowerShell twin of `install.sh` (see Install) |

All paths are jailed to the current workspace — traversal (`../`) and symlink escapes are rejected.

## Setup

Requires Python **3.9+** and [Ollama](https://ollama.com) (or another OpenAI-compatible server):

```bash
ollama pull gpt-oss:20b
pip install -e '.[dev]'      # or: pipx install -e .
```

Then create the **senior-engineer "full" variant** — its baked-in system
prompt (plus `num_ctx 32768`, `num_predict -1`, `temperature 0.2`)
dramatically improves implementation completeness in taca tasks:

```bash
cat << 'EOF' > ~/Modelfile.gpt-oss
FROM gpt-oss:20b
PARAMETER num_ctx 32768
PARAMETER num_predict -1
PARAMETER temperature 0.2
SYSTEM """You are a senior software engineer. Always write complete, fully implemented, runnable code for every file, class, and function requested. Never write interfaces only, skeleton code, ellipses, placeholders, or '// TODO' comments. Output the entire working implementation from start to finish."""
EOF
ollama create gpt-oss-full -f ~/Modelfile.gpt-oss
```

Point taca at it — in `~/.taca/config.json` set `"model":
"gpt-oss-full:latest"`, or run `/model gpt-oss-full` inside taca.

The stock 20B model (`gpt-oss:20b`) is the default — `ollama pull gpt-oss:20b`
is all you need for a first run.

## Usage

Interactive REPL:

```bash
cd my-project && taca
```

One-shot mode:

```bash
taca "fix the failing build in tests/"
cat error.log | taca "diagnose this"
```

Example session:

```
› list the tests and run them, then fix whatever fails
⏺ list_dir()
⏺ run_shell(command='python -m pytest -q')
⏺ read_file(path='tests/test_util.py')
⏺ edit_file(path='src/util.py')            ← shows the diff, asks for approval
⏺ run_shell(command='python -m pytest -q')  ← green
```

Configuration lives in `~/.taca/config.json`:

```json
{
  "model": "gpt-oss-full:latest",
  "base_url": "http://localhost:11434/v1",
  "api_key": "not-needed",
  "approval_mode": "ask",
  "num_ctx": 32768,
  "max_turns": 20,
  "max_context_chars": 60000,
  "auto_compact": true,
  "unload_on_exit": true
}
```

`api_key` defaults to `not-needed` (local Ollama doesn't ask for one) and
else falls back to the `TACA_API_KEY` environment variable. For cloud models
set it with `/api <key>` — the saved value is only ever displayed masked.

CLI flags: `--model/-m`, `--base-url`, `--yes` (auto-approve everything), `--max-turns`, `--workspace/-C`.

REPL commands:

- `/model [name]` · `/models` — switch model, list what the server offers.
  On a cloud (non-local) base URL with no API key saved, taca asks for the
  key right at the prompt; switch still works, with a warning
- `/base-url <url>` — show or change the API base URL (e.g. point taca at
  `https://api.openai.com/v1`); no scheme means `http://`
- `/api <key>` — set the API key used with cloud base URLs (saved to
  `~/.taca/config.json`, only ever shown masked). An expired key is caught
  on the first 401/403: the task pauses with a hint to paste a new key and
  `/continue`
- `/reset` — reset ALL settings to their defaults (model, base URL, API key,
  budgets, …)
- `/auto` · `/ask` — toggle confirmation for destructive actions
- `/continue` — resume a paused task (after you declined an action with `3. No`)
- `/unload` — ask Ollama to free the model's RAM right now
- `/compact` — summarize history to reclaim context · `/clear` — wipe the
  conversation AND the on-screen log
- `/init` — analyze the project and write `TACA.md` (auto-loads each boot,
  so future sessions boot already knowing the build commands and structure)
- `/launch` — deterministic build + detached run of the current project's
  app (manifest-based; the live log lands in `~/.taca/launch/<project>.log`)
- `/command <shell>` — run a shell command directly, no model involved
  (e.g. `/command java -version`), safe to type mid-task
- `/queue` — show the prompts queued behind the running task · `/queue clear`
  discard them all · `/queue poll` discard one at a time, newest first
  (LIFO) — all three apply instantly, even mid-task or mid-approval
- `/queue-prompt <prompt>` — add a prompt to the running task's queue;
  when nothing is running the ask can't be queued anywhere, so it runs
  immediately combined with the previous finished task — the model
  re-thinks from what is done right now and continues only what's left
- `/session <name>` — save the conversation now (with a name → named
  snapshot; without → overwrites the autosave)
- `/context <8k|16k|32k|64k>` — set the model context window
- `/turn <n>` — tool-turn budget per task · `/resume [name]` — resume the
  latest saved session (no name), a named one, or `list` to browse
- `/tools` — list tools · `/exit` — quit (conversation + paused-task state
  autosave, resumable with `/continue` after a relaunch)
- `/about` — who built taca: the creator's photo (crisp half-block art),
  `Created by - Mr. Aye Chan Aung Thwin. (ACAT - TACA)` and two link buttons (`Github`,
  `Buy me a coffee`) · terminals with OSC 8 (iTerm2, VS Code, Warp…) make
  them clickable; Apple Terminal can't — there (and everywhere) type
  `/about github` or `/about coffee` to open a link directly · or the
  standalone `/github` and `/coffee` slash commands
- Keyboard: `Esc Esc` resets the prompt box · `/model <TAB>` completes
  server model names · drag the log to copy (Alt+M switches to native
  selection) · **↑/↓ rewrite the prompt field from your submitted-prompt
  stack** (newest first; past the newest, your draft returns; repeats collapse)

Approval model: in the default `ask` mode, every write, edit, scaffold, and shell command shows a preview (diff, or the command) and opens an arrow-key menu:

```
? write_file — allow this action? (1-3/arrows, Enter confirms)
» 1) Yes
  2) Yes, don't ask again this session   ← /ask clears it again
  3) No                                  ← pauses the task
```

```
⣾ working… 00:00:12                    ← status line above the field while working
? write_file — allow this action?      ← destructive tools ask at the prompt
❯ 1. Yes                               ← ↑/↓ switch, Enter commits (default: Yes)
  2. Yes, don't ask again this session
  3. No                                ← or just type an instruction instead
› (input field, always at the bottom — editable, wrapping, /-autocomplete)
```

Typing while a task works queues the message (`✓ queued: …`) and continues the running task's context with it — one combined effort, not a disconnected follow-up. When the addition is ambiguous or would change direction, taca stops and asks you back (`❓ taca stops to ask`) before anything queued behind it runs; `/exit` (or Ctrl+D) always quits instantly, whatever is running. `--yes` or `/auto` skips confirmations entirely.

While a task runs, a `⣽ working… 00:01:23` footer counts elapsed time live, and each finished task prints its total as `⏱ 00:01:23`.

**Lightweight UI, complete transcript** — the on-screen log re-renders on
every keystroke; past 250k characters it clears itself with the notice
`Clear text automatically to lightweight in cli.` while every line streams
(ANSI-free) to the per-session transcript
`~/.taca/history/HH-mm-ssss-cli-history.txt` (PC local time in the name) —
so a crash mid-task still leaves the whole session on disk. Base URLs and
API keys are never shown in the UI (they live only in `~/.taca/config.json`)
.

**Reliability during long tasks** — taca keeps the model moving instead of freezing:
- model calls carry a 90s timeout; a wedged server trips a **non-streaming
  fallback** (the same request returns valid tool calls without streaming)
- a failed/paused task keeps its work and is resumable — `/continue` in the
  session, or even after a full exit+relaunch (paused-task state is saved)
- streamed tool calls that the server's parser truncates are recovered as
  real calls, and code pasted as markdown with a filename is **written as
  the file** it was meant to be
- scaffolds are single-shot (`create_project` refuses an identical repeat)
  and the agent never answers with interface-only skeletons: it must run a
  real passing build (`dotnet test`, `npm test`, …) before it may say "done"

**Context management:** cold starts are race-free — when the model isn't resident yet, taca loads it ONCE at the requested `num_ctx` (synchronously, before the first ask) instead of racing the user's own request against a background resize; that race used to bounce every connection with APIConnectionError on big models. taca verifies the context window the server ACTUALLY serves (`/api/ps` — force-reloading with the requested `num_ctx` if a resident instance was loaded smaller) and budgets from that truth. When history passes ~55% of the budget it is compacted automatically into a dense machine ledger (goal, done/next steps, file facts, user constraints) instead of a prose summary — the ledger merges forward across compaction rounds, so project knowledge accumulates. `/compact` runs it on demand; `auto_compact: false` turns it off. Every task prompt carries a senior-engineer completeness contract, and a verified passing build is required before the model may claim a task done.
