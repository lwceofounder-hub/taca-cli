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


def test_queue_roundtrips(tmp_path, monkeypatch):
    monkeypatch.setenv("TACA_HOME", str(tmp_path / "home"))
    from taca_cli.agent import load_session, save_session

    agent = Agent(TacaConfig(), Console(), workspace=tmp_path)
    agent.ensure_system()
    agent.queue_input("pending task")
    save_session(agent)

    fresh = Agent(TacaConfig(), Console(), workspace=tmp_path)
    load_session(fresh)
    assert fresh.pop_queued() == "pending task"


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
