"""Connection-settings commands: /base-url, /api, /reset, /model's automatic
API-key ask on cloud base_urls, and the 401 pause behavior."""

import threading
from io import StringIO

import pytest
from rich.console import Console

from taca_cli.agent import Agent
from taca_cli.cli import _handle_slash
from taca_cli.config import TacaConfig


@pytest.fixture(autouse=True)
def _isolated_taca_home(tmp_path, monkeypatch):
    """EVERY test here saves config (set_base_url/set_api_key/set_model/…
    all persist) — they must never touch the user's real ~/.taca:
    this fixture once wrote 'my.server:8000' into the live config."""
    monkeypatch.setenv("TACA_HOME", str(tmp_path / "taca-home"))


def _agent(tmp_path, base_url=TacaConfig().base_url, api_key=None):
    """Agent with a plain console; list_models hits a refused local port in
    tests (connection refused → returns [] instantly, no hang) unless
    stubbed via _stub_models."""
    cfg = TacaConfig()
    cfg.base_url = base_url
    if api_key is not None:
        cfg.api_key = api_key
    buf_console = Console(file=StringIO(), width=100)
    agent = Agent(cfg, buf_console, workspace=tmp_path)
    return agent


def _out(agent):
    return agent.console.file.getvalue()


def _stub_models(agent, ids):
    """Replace client.models.list() with a canned /v1/models answer."""
    class _R:
        data = [type("X", (), {"id": i})() for i in ids]
    class _M:
        list = lambda self: _R()  # noqa: E731
    class _C:
        models = _M()
    agent.client = _C()


# -- /base-url ----------------------------------------------------------------

def test_set_base_url_rebuilds_client_and_cloud_hint(tmp_path):
    agent = _agent(tmp_path)
    _stub_models(agent, ["m1"])
    agent.set_base_url("https://api.openai.com/v1")
    assert agent.config.base_url == "https://api.openai.com/v1"
    assert str(agent.client.base_url).rstrip("/") == "https://api.openai.com/v1"
    assert agent._is_cloud_url()
    out = _out(agent)
    assert "base_url set to https://api.openai.com/v1" in out


def test_set_base_url_schemes_missing_gets_http(tmp_path):
    agent = _agent(tmp_path)
    _stub_models(agent, ["m1"])
    agent.set_base_url("my.server:8000/v1")
    assert agent.config.base_url == "http://my.server:8000/v1"


def test_set_base_url_bare_prints_current(tmp_path):
    agent = _agent(tmp_path, api_key="sk-test-0000123456")
    agent.set_base_url("")
    out = _out(agent)
    assert str(agent.config.base_url) in out


def test_is_cloud_url_detection(tmp_path):
    agent = _agent(tmp_path)
    for url in ("http://localhost:11434/v1", "http://127.0.0.1:8080/v1",
                "http://0.0.0.0:1", "http://[::1]:1/v1"):
        agent.config.base_url = url
        assert not agent._is_cloud_url(), url
    for url in ("https://api.openai.com/v1", "https://api.groq.com/openai/v1"):
        agent.config.base_url = url
        assert agent._is_cloud_url(), url


# -- /api ---------------------------------------------------------------------

def test_set_api_key_saves_and_rebuilds_and_masks(tmp_path, monkeypatch):
    monkeypatch.setenv("TACA_HOME", str(tmp_path))
    agent = _agent(tmp_path)
    _stub_models(agent, ["m1"])
    agent.set_api_key("sk-cloud-abcdef123456")
    assert agent.config.api_key == "sk-cloud-abcdef123456"
    assert agent.client.api_key == "sk-cloud-abcdef123456"
    out = _out(agent)
    assert "sk-c…3456" in out           # masked in the confirmation
    assert "sk-cloud-abcdef123456" not in out
    assert TacaConfig.from_file().api_key == "sk-cloud-abcdef123456"


def test_set_api_key_bare_shows_usage(tmp_path):
    agent = _agent(tmp_path, api_key="not-needed")
    agent.set_api_key("")
    out = _out(agent)
    assert "Usage: /api" in out


# -- /reset -------------------------------------------------------------------

def test_reset_settings_restores_defaults_in_place(tmp_path, monkeypatch):
    monkeypatch.setenv("TACA_HOME", str(tmp_path))
    agent = _agent(tmp_path)
    _stub_models(agent, ["m1"])
    agent.set_base_url("https://api.example.com/v1")
    agent.set_api_key("sk-xyz")
    agent.config.max_turns = 99
    agent.config.unload_on_exit = False
    agent.model = "custom-cloud-model"
    _out(agent)

    agent.reset_settings()

    defaults = TacaConfig()
    assert agent.config.base_url == defaults.base_url
    assert agent.config.max_turns == 20
    assert agent.config.unload_on_exit is True
    assert agent.model == agent.config.model == defaults.model
    assert agent.approval == "ask"
    # config.json holds the defaults after reset
    assert TacaConfig.from_file().max_turns == 20


# -- /model on a cloud URL asks for a key --------------------------------------

def test_model_switch_to_cloud_asks_and_saves_key(tmp_path, monkeypatch):
    monkeypatch.setenv("TACA_HOME", str(tmp_path))
    agent = _agent(tmp_path, base_url="https://api.example.com/v1",
                   api_key="not-needed")
    _stub_models(agent, ["cloud-big"])

    def worker():
        agent.set_model("cloud-big")
    t = threading.Thread(target=worker, daemon=True)
    t.start()
    # the worker parks at the pending API-key ask
    for _ in range(200):
        pending = agent._approval_pending
        if pending is not None and pending.get("kind") == "apikey":
            break
        import time
        time.sleep(0.01)
    assert agent._approval_pending is not None
    assert agent._approval_pending.get("kind") == "apikey"
    assert agent.model != "cloud-big"  # not switched yet
    agent.resolve_api_key("sk-live-9999aaaabbbb")
    t.join(5)
    _out(agent)
    assert agent.model == "cloud-big"
    assert agent.config.api_key == "sk-live-9999aaaabbbb"


def test_slash_routing_base_url_api_reset(tmp_path, monkeypatch):
    monkeypatch.setenv("TACA_HOME", str(tmp_path))
    agent = _agent(tmp_path)
    cfg = agent.config
    _stub_models(agent, ["m1"])
    assert not _handle_slash(agent, cfg, "/base-url https://api.example.com/v1")
    assert agent.config.base_url == "https://api.example.com/v1"
    assert not _handle_slash(agent, cfg, "/api sk-routed-1111")
    assert agent.config.api_key == "sk-routed-1111"
    assert not _handle_slash(agent, cfg, "/reset")
    assert agent.config.base_url == TacaConfig().base_url
    assert agent.config.api_key == TacaConfig().api_key


def test_model_switch_cloud_key_skip_stays_switched_with_hint(tmp_path, monkeypatch):
    monkeypatch.setenv("TACA_HOME", str(tmp_path))
    agent = _agent(tmp_path, base_url="https://api.example.com/v1",
                   api_key="not-needed")
    _stub_models(agent, ["cloud-big"])

    def worker():
        agent.set_model("cloud-big")
    t = threading.Thread(target=worker, daemon=True)
    t.start()
    for _ in range(200):
        if (agent._approval_pending or {}).get("kind") == "apikey":
            break
        import time
        time.sleep(0.01)
    agent.resolve_api_key("")   # bare Enter = skip
    t.join(5)
    assert agent.model == "cloud-big"          # switch still happened
    assert agent.config.api_key == "not-needed"  # key untouched
    out = _out(agent)
    assert "may be rejected" in out


def test_resolve_api_key_ignores_approval_pending(tmp_path):
    agent = _agent(tmp_path)
    agent._approval_pending = {"answer": None, "instruction": None}
    agent._approval_pending["event"] = threading.Event()
    assert not agent.resolve_api_key("sk-1")  # wrong kind → not resolved


def test_deny_pending_resolves_key_ask(tmp_path):
    agent = _agent(tmp_path)
    result = {}

    def worker():
        result["key"] = agent._ask_api_key("some-cloud-model")
    t = threading.Thread(target=worker, daemon=True)
    t.start()
    for _ in range(200):
        if (agent._approval_pending or {}).get("kind") == "apikey":
            break
        import time
        time.sleep(0.01)
    agent.deny_pending()   # /exit path: must not hang the worker
    t.join(5)
    assert result["key"] is None


# -- 401 handling --------------------------------------------------------------

def test_auth_rejected_401_pauses_task(tmp_path, monkeypatch):
    import httpx
    import openai
    monkeypatch.setenv("TACA_HOME", str(tmp_path))
    agent = _agent(tmp_path, api_key="bad-key")
    agent.messages = [{"role": "system", "content": "sys"}]

    class _Resp:
        status_code = 401
        headers = {}
        request = httpx.Request("POST", "https://api.example.com/v1/chat")
        def __str__(self):
            return "401 Unauthorized"
    def _raise(**kwargs):
        raise openai.APIStatusError(
            "401 invalid api key", response=_Resp(), body=None)
    class _C:
        chat = type("Chat", (), {"completions": type("Comp", (), {
            "create": staticmethod(_raise)})()})()
    agent.client = _C()
    agent.ensure_system()
    agent._ensure_context = lambda: None  # inline ensure would hit real Ollama

    def worker():
        agent.run("do a thing")
    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(10)
    assert not t.is_alive()
    out = _out(agent)
    assert "API key rejected" in out
    assert "/api" in out
    # nothing destructive happened to the history in the task's first turn
    assert any(m.get("role") == "user" for m in agent.messages)
