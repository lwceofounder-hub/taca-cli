"""Persistent configuration for taca, stored at ~/.taca/config.json."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields
from pathlib import Path

from . import DEFAULT_BASE_URL, DEFAULT_MODEL

APPROVAL_MODES = ("ask", "auto")


def config_dir() -> Path:
    return Path(os.environ.get("TACA_HOME", Path.home() / ".taca")).expanduser()


def config_path() -> Path:
    return config_dir() / "config.json"


@dataclass
class TacaConfig:
    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_BASE_URL
    api_key: str = field(default_factory=lambda: os.environ.get("TACA_API_KEY", "not-needed"))
    approval_mode: str = "ask"
    max_turns: int = 20
    max_auto_continues: int = 3  # fresh turn budgets auto-granted per task before it pauses on the budget
    max_context_chars: int = 60_000  # ~16k tokens; fits 24GB VRAM alongside a 30B q4 model
    auto_compact: bool = True  # summarize history at 75% of the context budget
    system_prompt: str = ""
    unload_on_exit: bool = True  # release the model from Ollama RAM when the CLI exits
    unload_on_idle: bool = False  # also release after every completed response
    debug_log: bool = True  # per-run diagnostic file in ~/.taca/logs/ — disable when done testing
    num_ctx: int = 32768  # Ollama context window (tokens) — default 32k, verified against the server at load
    context_output_headroom_tokens: int = 640  # reserved for generation within num_ctx
    tool_result_history_chars: int = 4_000  # tool results in history get compressed to this
    compact_ledger_chars: int = 1600  # auto-compact resumes from a CTXL ledger at most this big
    keep_alive_seconds: int = 300  # unload after this many idle seconds (0 = never)
    autosave_session: bool = True  # keep the conversation per-workspace, resume next launch

    def save(self, path: Path | str | None = None) -> None:
        """Persist the current configuration to ~/.taca/config.json."""
        from dataclasses import asdict
        path = Path(path) if path else config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def from_file(cls, path: Path | str | None = None) -> "TacaConfig":
        path = Path(path) if path else config_path()
        cfg = cls()
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                return cfg
            if isinstance(data, dict):
                known = {f.name for f in fields(cls)}
                for key, value in data.items():
                    if key in known:
                        setattr(cfg, key, value)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if self.approval_mode not in APPROVAL_MODES:
            self.approval_mode = "ask"
        try:
            self.max_turns = max(1, int(self.max_turns))
        except (TypeError, ValueError):
            self.max_turns = 20
        try:
            self.max_auto_continues = max(0, int(self.max_auto_continues))
        except (TypeError, ValueError):
            self.max_auto_continues = 3
        try:
            self.compact_ledger_chars = max(300, int(self.compact_ledger_chars))
        except (TypeError, ValueError):
            self.compact_ledger_chars = 1600
        try:
            self.max_context_chars = max(10_000, int(self.max_context_chars))
        except (TypeError, ValueError):
            self.max_context_chars = 160_000

    def save(self, path: Path | str | None = None) -> None:
        path = Path(path) if path else config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({f.name: getattr(self, f.name) for f in fields(self)}, indent=2) + "\n",
            encoding="utf-8",
        )
