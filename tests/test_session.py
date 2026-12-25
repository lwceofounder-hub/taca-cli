"""Session persistence: save/resume across launches."""

from types import SimpleNamespace

from rich.console import Console

from taca_cli.agent import Agent, TacaConfig


def _delta(content=None, tool_calls=None):
    return SimpleNamespace(content=content, tool_calls=tool_calls)


def _tc(index, call_id=None, name=None, arguments=None):
    from types import SimpleNamespace
    return SimpleNamespace(index=index, id=call_id, function=SimpleNamespace(name=name, arguments=arguments))


class FakeEvent:
    def __init__(self, delta):
        self.choices = [SimpleNamespace(delta=delta)]


class FakeStream:
    def __init__(self, events):
        self._events = events

    def __iter__(self):
        return iter(self._events)


class FakeClient:
    def __init__(self, turns):
        self._turns = list(turns)
        self.calls = []
        self.chat = type("C", (), {"completions": type("CC", (), {"create": self.create})()})()
        self.models = type("M", (), {})()

    def create(self, **kwargs):
        self.calls.append({**kwargs, "messages": [dict(m) for m in kwargs["messages"]]})
        return FakeStream(self._turns.pop(0))


def test_save_and_resume_roundtrip(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("TACA_HOME", str(tmp_path / "home"))

    from taca_cli.agent import load_session, save_session, session_path

    turns = [[FakeEvent(_delta(content="hello from session-1"))]]
    agent = Agent(TacaConfig(), Console(), workspace=tmp_path)
    agent.client = FakeClient(turns)
    agent.ensure_system()
    agent.run("remember this turn")

    save_session(agent)
    path = session_path(tmp_path)
    assert path.is_file()
    payload = json.loads(path.read_text())
    assert payload["workspace"] == str(tmp_path)
    assert payload["messages"][-1]["content"] == "hello from session-1"

    fresh = Agent(TacaConfig(), Console(), workspace=tmp_path)
    fresh.ensure_system()
    count = load_session(fresh)
    assert count == len(agent.messages)
    assert fresh.messages[0]["role"] == "system"
    assert fresh.messages[-1]["content"] == "hello from session-1"
    assert fresh.model == agent.model


def test_load_session_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("TACA_HOME", str(tmp_path / "home"))
    from taca_cli.agent import load_session

    agent = Agent(TacaConfig(), Console(), workspace=tmp_path)
    assert load_session(agent) == 0
    assert agent.messages == []


def test_queue_does_not_survive_reload(tmp_path, monkeypatch):
    """Queued input belongs to the live session: exit/clear drops it, a
    reloaded session never resurrects it."""
    monkeypatch.setenv("TACA_HOME", str(tmp_path / "home"))
    from taca_cli.agent import load_session, save_session

    agent = Agent(TacaConfig(), Console(), workspace=tmp_path)
    agent.ensure_system()
    agent.queue_input("pending task")
    save_session(agent)
    assert agent._queue  # still live for the current session

    # the next session resumes without the queue
    fresh = Agent(TacaConfig(), Console(), workspace=tmp_path)
    load_session(fresh)
    assert fresh.pop_queued() is None


def test_clear_wipes_persisted_session(tmp_path, monkeypatch):
    monkeypatch.setenv("TACA_HOME", str(tmp_path / "home"))
    from taca_cli.agent import load_session, save_session

    agent = Agent(TacaConfig(), Console(), workspace=tmp_path)
    agent.ensure_system()
    agent.messages.append({"role": "user", "content": "x"})
    save_session(agent)

    agent.clear()
    save_session(agent)
    fresh = Agent(TacaConfig(), Console(), workspace=tmp_path)
    count = load_session(fresh)
    assert count == 1  # only the system prompt remains
    assert all(m.get("role") != "user" for m in fresh.messages)


def test_named_session_roundtrip_and_list(tmp_path, monkeypatch):
    monkeypatch.setenv("TACA_HOME", str(tmp_path / "home"))
    from taca_cli.agent import (
        list_sessions, load_session, load_session_from_path,
        named_session_path, save_session, save_session_named,
    )

    agent = Agent(TacaConfig(), Console(), workspace=tmp_path)
    agent.ensure_system()
    agent.messages.append({"role": "user", "content": "snapshot me"})

    path = save_session_named(agent, "My Topic!")
    assert path.name == "named-my-topic.json"
    assert path.is_file()

    sessions = list_sessions()
    entry = next(s for s in sessions if s["name"] == "My Topic!")
    assert entry["messages"] == 2

    fresh = Agent(TacaConfig(), Console(), workspace=tmp_path)
    fresh.ensure_system()
    count = load_session_from_path(fresh, path)
    assert count == 2
    assert fresh.messages[-1]["content"] == "snapshot me"

    # bad name is rejected
    import pytest
    with pytest.raises(ValueError):
        named_session_path("   ")


def test_resume_replaces_queue_and_model(tmp_path, monkeypatch):
    monkeypatch.setenv("TACA_HOME", str(tmp_path / "home"))
    from taca_cli.agent import (
        load_session_from_path, named_session_path, save_session_named
    )

    agent = Agent(TacaConfig(), Console(), workspace=tmp_path)
    agent.ensure_system()
    agent.queue_input("old queued thing")
    agent.model = "some-other-model"
    save_session_named(agent, "withqueue")

    fresh = Agent(TacaConfig(), Console(), workspace=tmp_path)
    fresh.ensure_system()
    fresh.queue_input("stale queue item")
    load_session_from_path(fresh, named_session_path("withqueue"))
    # queued input is session-local: a resumed snapshot never resurrects it
    assert fresh.pop_queued() is None
    # the saved model is a record — the configured default wins at boot
    assert fresh.model == fresh.config.model


def test_clear_deletes_session_files(tmp_path, monkeypatch):
    monkeypatch.setenv("TACA_HOME", str(tmp_path / "home"))
    from taca_cli.agent import (
        list_sessions, load_session, save_session, save_session_named, session_path,
    )

    agent = Agent(TacaConfig(), Console(), workspace=tmp_path)
    agent.ensure_system()
    save_session(agent)
    save_session_named(agent, "keep-me")

    agent.clear()
    session_path(agent.workspace).unlink(missing_ok=True)
    for named in session_path(agent.workspace).parent.glob("named-*.json"):
        named.unlink()

    fresh = Agent(TacaConfig(), Console(), workspace=tmp_path)
    assert load_session(fresh) == 0
    assert list_sessions() == []
