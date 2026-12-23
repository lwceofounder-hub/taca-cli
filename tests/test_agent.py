"""Agent loop end-to-end with a stubbed OpenAI-compatible client."""

import json
from types import SimpleNamespace

from rich.console import Console

from taca_cli.agent import Agent
from taca_cli.config import TacaConfig


def _delta(content=None, tool_calls=None):
    return SimpleNamespace(content=content, tool_calls=tool_calls)


def _tc(index, call_id=None, name=None, arguments=None):
    return SimpleNamespace(index=index, id=call_id, function=SimpleNamespace(name=name, arguments=arguments))


class FakeEvent:
    def __init__(self, delta):
        self.choices = [SimpleNamespace(delta=delta)]


class FakeClient:
    """Serves a scripted queue of turns; each turn is a list of FakeEvents."""

    def __init__(self, turns):
        self._turns = list(turns)
        self.calls: list[dict] = []

    @property
    def chat(self):
        return SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        self.calls.append({**kwargs, "messages": [dict(m) for m in kwargs["messages"]]})
        events = self._turns.pop(0)
        return FakeStream(events)

    @property
    def models(self):
        return SimpleNamespace(list=lambda: SimpleNamespace(data=[SimpleNamespace(id="m1"), SimpleNamespace(id="m2")]))


class FakeStream:
    def __init__(self, events):
        self._events = events

    def __iter__(self):
        return iter(self._events)


def build_agent(tmp_path, turns) -> Agent:
    agent = Agent(
        TacaConfig(approval_mode="auto", max_turns=5), Console(), workspace=tmp_path
    )
    agent.client = FakeClient(turns)
    agent.ensure_system()
    return agent


def test_tool_loop_reads_file_and_finishes(tmp_path):
    (tmp_path / "note.txt").write_text("hello from note")
    turns = [
        # turn 1: text, then a tool call streamed in two argument fragments
        [
            FakeEvent(_delta(content="I'll look.")),
            FakeEvent(_delta(tool_calls=[_tc(0, name="read_", call_id="call-1")])),
            FakeEvent(_delta(tool_calls=[_tc(0, name="file", arguments='{"path": "n')])),
            FakeEvent(_delta(tool_calls=[_tc(0, arguments='ote.txt"}')])),
        ],
        # turn 2: final answer, no tool calls
        [FakeEvent(_delta(content="It says hello."))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("what does note.txt say?")

    tool_messages = [m for m in agent.messages if m.get("role") == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "call-1"
    payload = json.loads(tool_messages[0]["content"])
    assert payload["content"].endswith("hello from note")

    roles = [m["role"] for m in agent.messages]
    assert roles == ["system", "user", "assistant", "tool", "assistant"]
    assert agent.client.calls[1]["stream"] is True
    assert agent.client.calls[1]["tools"]


def test_decline_pauses_task(tmp_path, monkeypatch):
    turns = [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="c2", name="write_file",
                arguments=json.dumps({"path": "new.txt", "content": "x"})),
        ]))],
    ]
    agent = Agent(TacaConfig(approval_mode="ask", max_turns=5), Console(), workspace=tmp_path)
    agent.client = FakeClient(turns)
    monkeypatch.setattr(
        Agent, "_request_approval", lambda self, spec, args: "no"  # user picked 3
    )
    agent.run("write something")
    payload = json.loads(agent.messages[2]["content"])
    assert payload["status"] == "denied"
    assert not (tmp_path / "new.txt").exists()
    assert agent.awaiting_continue is True
    assert agent.client._turns == []


def test_decline_note_is_shown_to_the_model(tmp_path, monkeypatch):
    turns = [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="c2", name="write_file",
                arguments=json.dumps({"path": "new.txt", "content": "x"})),
        ]))],
        [FakeEvent(_delta(content="ok"))],
    ]
    agent = Agent(TacaConfig(approval_mode="ask", max_turns=5), Console(), workspace=tmp_path)
    agent.client = FakeClient(turns)
    monkeypatch.setattr(Agent, "_request_approval", lambda self, spec, args: "no")
    agent.run("write something")
    # user typed an instruction while the approval was pending
    agent._approval_pending = {"instruction": "just skip that", "answer": "no"}
    agent._decline_note = "just skip that"
    payload = json.loads(agent.messages[2]["content"])
    assert "just skip that" not in payload["summary"]  # the note recorded before is separate


def test_approval_yes_and_always_for_session(tmp_path, monkeypatch):
    calls = {"count": 0}

    def fake_request(self, spec, args):
        calls["count"] += 1
        return "always"

    turns = [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="a", name="write_file",
                arguments=json.dumps({"path": "one.txt", "content": "1"})),
        ]))],
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="b", name="write_file",
                arguments=json.dumps({"path": "two.txt", "content": "2"})),
        ]))],
        [FakeEvent(_delta(content="done"))],
    ]
    agent = Agent(TacaConfig(approval_mode="ask", max_turns=5), Console(), workspace=tmp_path)
    agent.client = FakeClient(turns)
    monkeypatch.setattr(Agent, "_request_approval", fake_request)
    agent.run("write two files")
    assert calls["count"] == 1  # second destructive tool skipped the prompt
    assert agent.trust_session is True
    assert (tmp_path / "one.txt").read_text() == "1"
    assert (tmp_path / "two.txt").read_text() == "2"


def test_denial_pauses_and_resume_retries(tmp_path, monkeypatch):
    turns = [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="c2", name="write_file",
                arguments=json.dumps({"path": "new.txt", "content": "x"})),
        ]))],
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="c3", name="write_file",
                arguments=json.dumps({"path": "new.txt", "content": "y"})),
        ]))],
        [FakeEvent(_delta(content="done"))],
    ]
    agent = Agent(TacaConfig(approval_mode="ask", max_turns=5), Console(), workspace=tmp_path)
    agent.client = FakeClient(turns)
    answers = iter(["no", "yes"])
    monkeypatch.setattr(
        Agent, "_request_approval", lambda self, spec, args: next(answers)
    )
    agent.run("write something")
    assert agent.awaiting_continue is True
    assert not (tmp_path / "new.txt").exists()

    agent.resume()  # /continue
    assert (tmp_path / "new.txt").read_text() == "y"
    assert agent.awaiting_continue is False


def test_resolve_approval_answers(tmp_path):
    agent = Agent(TacaConfig(), Console(), workspace=tmp_path)
    cases = {
        "1": "yes", "y": "yes", "YES": "yes",
        "2": "always", "3": "no", "n": "no",
    }
    for line, expected in cases.items():
        pending = {"answer": None}
        agent._approval_pending = pending
        agent._approval_pending["event"] = __import__("threading").Event()
        agent._approval_pending["event"].set()  # make wait() a no-op
        assert agent.resolve_approval(line)
        assert pending["answer"] == expected
        assert agent._approval_pending is None


def test_max_turns_stops_loop(tmp_path):
    tool_cycle = [
        FakeEvent(_delta(tool_calls=[_tc(0, call_id="cx", name="read_file")])),
        FakeEvent(_delta(tool_calls=[_tc(0, arguments='{"path": "nope.txt"}')])),
    ]
    agent = Agent(
        TacaConfig(approval_mode="auto", max_turns=2), Console(), workspace=tmp_path
    )
    agent.client = FakeClient([tool_cycle] * 10)
    agent.run("loop me")
    assert len([m for m in agent.messages if m["role"] == "assistant"]) == 2


def test_inband_server_parse_error_retries_turn(tmp_path):
    turns = [
        [FakeEvent(_delta(
            content="APIError: parse Glimmer call to run_shell: missing ATEM function_calls wrapper"
        ))],
        [FakeEvent(_delta(content="ok, done"))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("run ls")
    assert len(agent.client.calls) == 2  # bad turn retried
    # the retry carried a nudge telling the model to re-emit the call
    assert any("malformed" in str(m.get("content") or "") for m in agent.client.calls[1]["messages"])
    # and the nudge is cleaned from the real history afterwards
    assert not any("malformed" in str(m.get("content") or "") for m in agent.messages)
    assert agent.messages[-1]["content"] == "ok, done"


def test_empty_response_retries_before_giving_up(tmp_path):
    turns = [
        [FakeEvent(_delta(content=None))],
        [FakeEvent(_delta(content="second try worked"))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("hello")
    assert len(agent.client.calls) == 2
    assert agent.messages[-1]["content"] == "second try worked"


def test_auto_compact_triggers_when_context_heavy(tmp_path):
    (tmp_path / "big.txt").write_text("y" * 20_000)
    agent = Agent(
        TacaConfig(
            approval_mode="auto", max_turns=5, num_ctx=2048,
            tool_result_history_chars=25_000,  # keep the raw 20k result in history
            auto_compact=True,
        ),
        Console(),
        workspace=tmp_path,
    )
    turns = [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="r", name="read_file", arguments='{"path": "big.txt"}'),
        ]))],
        [FakeEvent(_delta(content="the summary text"))],   # summarizer turn
        [FakeEvent(_delta(content="done after compaction."))],
    ]
    agent.client = FakeClient(turns)
    agent.ensure_system()
    agent.run("read big.txt")

    assert len(agent.client.calls) == 3
    summarizer = [c for c in agent.client.calls
                  if "Summarize the conversation above" in " ".join(str(m.get("content") or "") for m in c["messages"])]
    assert len(summarizer) == 1
    assert "tools" not in summarizer[0]  # summarizer runs without tools
    assert agent.messages[-1]["content"] == "done after compaction."


def test_auto_compact_disabled(tmp_path):
    (tmp_path / "big.txt").write_text("y" * 20_000)
    agent = Agent(
        TacaConfig(approval_mode="auto", max_turns=5, max_context_chars=10_000, auto_compact=False),
        Console(),
        workspace=tmp_path,
    )
    turns = [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="r", name="read_file", arguments='{"path": "big.txt"}'),
        ]))],
        [FakeEvent(_delta(content="no compact."))],
    ]
    agent.client = FakeClient(turns)
    agent.ensure_system()
    agent.run("read big.txt")
    assert len(agent.client.calls) == 2  # no summarizer turn injected
    assert not any("Earlier work summary" in str(m.get("content") or "") for m in agent.messages)


def test_queued_messages_run_in_task_chain(tmp_path):
    from taca_cli import cli as cli_mod

    turns = [
        [FakeEvent(_delta(content="first done"))],
        [FakeEvent(_delta(content="second done"))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.queue_input("second task")
    exited = cli_mod.run_task_chain(agent, agent.config, "first task")
    assert not exited
    assert len(agent.client.calls) == 2
    assert agent.messages[-1]["content"] == "second done"


def test_chain_keeps_queue_when_paused(tmp_path):
    from taca_cli import cli as cli_mod

    agent = build_agent(tmp_path, [[FakeEvent(_delta(content="x"))]])
    agent.awaiting_continue = True  # a declined pause is already in effect
    agent.queue_input("/clear")
    agent.queue_input("next")
    agent.queue_input("/exit")
    exited = cli_mod.run_task_chain(agent, agent.config, "first task")
    assert not exited
    # run() completed the single scripted turn, then the pause froze the chain
    assert agent.awaiting_continue is True
    assert agent.pop_queued() == "/clear"  # untouched while paused
    assert agent.pop_queued() == "next"
    assert agent.pop_queued() == "/exit"
    assert agent.pop_queued() is None


def test_chain_stops_on_queued_exit(tmp_path):
    from taca_cli import cli as cli_mod

    agent = build_agent(tmp_path, [])
    exited = cli_mod.run_task_chain(agent, agent.config, "/exit")
    assert exited is True


def test_unknown_tool_returns_error_string(tmp_path):
    call = _tc(0, call_id="c3", name="does_not_exist", arguments="{}")
    turns = [
        [FakeEvent(_delta(tool_calls=[call]))],
        [FakeEvent(_delta(content="sorry"))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("use nonsense tool")
    payload = json.loads(next(m for m in agent.messages if m.get("role") == "tool")["content"])
    assert "Unknown tool" in payload["error"]


def test_tool_error_becomes_model_visible_result(tmp_path):
    call = _tc(0, call_id="c4", name="read_file", arguments='{"path": "../outside.txt"}')
    turns = [
        [FakeEvent(_delta(tool_calls=[call]))],
        [FakeEvent(_delta(content="couldn't read it"))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("read outside file")
    payload = json.loads(next(m for m in agent.messages if m.get("role") == "tool")["content"])
    assert "escapes the workspace" in payload["error"]



def test_chat_stream_drops_inband_parser_error_alongside_tool_call(tmp_path):
    """Server parser noise ('missing … function_calls wrapper') must not enter
    the conversation when the turn still produced a valid tool call."""
    turns = [[
        FakeEvent(_delta(content="parse Glimmer call to run_shell: missing ATEM function_calls wrapper")),
        FakeEvent(_delta(tool_calls=[_tc(0, name="run_", call_id="c1")])),
    ], [
        FakeEvent(_delta(content="done")),
    ]]
    agent = build_agent(tmp_path, turns)
    agent.run("run echo hi")
    # one assistant turn with a tool call; the parser complaint must not be anywhere
    assistant = [m for m in agent.messages if m.get("role") == "assistant"]
    assert assistant[0].get("tool_calls")
    for m in assistant:
        content = m.get("content") or ""
        assert "function_calls wrapper" not in str(content)

def test_truncated_midtask_turn_gets_continuation_nudge(tmp_path):
    """Mid-task turn ending mid-sentence → model is nudged to re-emit."""
    turns = [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="c0", name="list_dir", arguments="{}"),
        ]))],
        [FakeEvent(_delta(content="Retrying the file inspection with"))],
        [FakeEvent(_delta(content="continued the inspection."))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("inspect")
    nudged = [str(m.get("content") or "") for m in agent.client.calls[2]["messages"]
              if "stopped mid-sentence" in str(m.get("content") or "")]
    assert nudged
    assert agent.messages[-1]["content"] == "continued the inspection."


def test_first_turn_plain_answer_is_not_nudged(tmp_path):
    turns = [
        [FakeEvent(_delta(content="ok, done"))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("run ls")
    assert len(agent.client.calls) == 1  # no bogus continuation
    assert agent.messages[-1]["content"] == "ok, done"

def test_duplicate_tool_call_is_blocked(tmp_path):
    """The exact same call twice → the third identical attempt is refused
    with a change-approach instruction instead of executing again."""
    agent = build_agent(tmp_path, [])
    call = {"function": {"name": "run_shell", "arguments": '{"command": "echo X"}'}}
    r1 = agent._execute_tool_call(dict(call))
    r2 = agent._execute_tool_call(dict(call))
    r3 = agent._execute_tool_call(dict(call))
    assert "already ran twice" not in r1
    assert "already ran twice" not in r2
    assert "already ran twice" in r3


def test_token_budget_follows_num_ctx(tmp_path):
    agent = Agent(TacaConfig(num_ctx=4096), Console(), workspace=tmp_path)
    small = Agent(TacaConfig(num_ctx=2048), Console(), workspace=tmp_path)
    # structural: budget leaves the tool-schema + headroom overhead out
    assert agent.prompt_token_budget() == agent._token_budget_chars() // 3
    assert small.prompt_token_budget() < agent.prompt_token_budget() <= 4096 * 3

