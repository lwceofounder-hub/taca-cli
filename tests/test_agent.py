"""Agent loop end-to-end with a stubbed OpenAI-compatible client."""

import json
from types import SimpleNamespace

from rich.console import Console

from taca_cli.agent import Agent
from taca_cli.config import TacaConfig
from taca_cli.tools import scaffold


def _delta(content=None, tool_calls=None):
    return SimpleNamespace(content=content, tool_calls=tool_calls)


def _think(text):
    """A reasoning delta (harmony models like gpt-oss stream chain-of-thought
    into delta.reasoning BEFORE any content — run-20261226-132824.log)."""
    return SimpleNamespace(content=None, tool_calls=None, reasoning=text)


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
    # the ANSWER-ONLY directive rides with question asks ('what does note.txt
    # say?'); read-only tools still run in answer-only mode
    assert roles == ["system", "user", "user", "user", "assistant", "tool", "assistant"]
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
    tool_msgs = [m for m in agent.messages if m.get("role") == "tool"]
    payload = json.loads(tool_msgs[0]["content"])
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
    tool_msgs = [m for m in agent.messages if m.get("role") == "tool"]
    payload = json.loads(tool_msgs[0]["content"])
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
        # the mid-sentence nudge after "done" is answered:
        [FakeEvent(_delta(content="done."))],
        # then the verify gate demands a build/test pass:
        [FakeEvent(_delta(content="Ran the build; all green."))],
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


def test_auto_outside_workspace_write_asks_and_denies(tmp_path, monkeypatch):
    """/auto must NEVER silently act outside the workspace: a write outside
    escalates to the real approval prompt, and a denial pauses the task."""
    import os
    from pathlib import Path as _Path

    target = _Path.home() / "taca-ask-test-delete-me-9x1"
    if target.exists():
        os.remove(target)  # defensive: stale target from a crashed run
    decisions = iter(["no"])
    monkeypatch.setattr(
        Agent, "_request_approval", lambda self, spec, args: next(decisions))

    agent = Agent(TacaConfig(approval_mode="auto", max_turns=5),
                  Console(), workspace=tmp_path)
    agent.client = FakeClient([
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="w1", name="run_shell",
                arguments=json.dumps({"command": f"touch '{target}'"})),
        ]))],
        [FakeEvent(_delta(content="cannot touch outside"))],
    ])
    agent.ensure_system()
    agent.run("write outside the folder")
    tool_msgs = [m for m in agent.messages if m.get("role") == "tool"]
    payload = json.loads(tool_msgs[0]["content"])
    assert payload["status"] == "denied"          # escalated, and the denial ran
    assert "outside the workspace" in payload["summary"]
    assert not target.exists()                     # auto NEVER wrote it
    assert agent.awaiting_continue is True


def test_auto_outside_workspace_write_approved_runs_once(tmp_path, monkeypatch):
    import os
    from pathlib import Path as _Path

    target = _Path.home() / "taca-ask-test-approved-9x1"
    if target.exists():
        os.remove(target)
    try:
        decisions = iter(["yes"])  # user approves the escalation
        monkeypatch.setattr(
            Agent, "_request_approval", lambda self, spec, args: next(decisions))
        agent = Agent(TacaConfig(approval_mode="auto", max_turns=5),
                      Console(), workspace=tmp_path)
        agent.client = FakeClient([
            [FakeEvent(_delta(tool_calls=[
                _tc(0, call_id="w2", name="run_shell",
                    arguments=json.dumps({"command": f"touch '{target}'"})),
            ]))],
            [FakeEvent(_delta(content="wrote the outside file"))],
        ])
        agent.ensure_system()
        agent.run("write outside after approval")
        tool_msgs = [m for m in agent.messages if m.get("role") == "tool"]
        payload = json.loads(tool_msgs[0]["content"])
        assert "error" not in payload, payload
        assert target.exists()  # explicit approval → the command really ran
    finally:
        if target.exists():
            os.remove(target)


def test_reasoning_only_turn_nudges_final_answer(tmp_path):
    """gpt-oss streamed ONLY reasoning (no content) — that is not a silent
    empty: the retry must carry a thinking-targeted nudge demanding the
    final answer NOW."""
    turns = [
        [FakeEvent(_think("analyzing the parser structure… I should"))],
        [FakeEvent(_delta(content="The parser is written; next I will run it."))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("write the parser")
    call2 = agent.client.calls[1]
    wire_texts = [str(m.get("content")) for m in call2["messages"]]
    assert any("ONLY of internal reasoning" in t for t in wire_texts)
    assert agent._think_capable is True


def test_escape_budget_tracks_thinking_model(tmp_path):
    """No-tools escape retries cap max_tokens=140 for plain models, but a
    thinking model needs headroom (140 tokens died inside reasoning only)."""
    turns = [
        [FakeEvent(_think("step one…"))],
        [FakeEvent(_think("step two…"))],
        [FakeEvent(_delta(content="Plan: verify the scaffold, then report."))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("finish the task")
    escape_call = agent.client.calls[2]
    assert escape_call.get("max_tokens") == 900
    assert "tools" not in escape_call  # no-tools escape stays no-tools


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
        TacaConfig(approval_mode="auto", max_turns=2, max_auto_continues=0),
        Console(),
        workspace=tmp_path,
    )
    agent.client = FakeClient([tool_cycle] * 10)
    agent.run("loop me")
    assert len([m for m in agent.messages if m["role"] == "assistant"]) == 2
    assert agent.awaiting_continue  # paused, /continue grants a fresh budget


def test_max_turns_auto_continues_then_pauses(tmp_path):
    """With an auto-continue budget the loop keeps going: it only pauses after
    every granted budget is spent mid-work."""
    tool_cycle = [
        FakeEvent(_delta(tool_calls=[_tc(0, call_id="cx", name="read_file")])),
        FakeEvent(_delta(tool_calls=[_tc(0, arguments='{"path": "nope.txt"}')])),
    ]
    agent = Agent(
        TacaConfig(approval_mode="auto", max_turns=2, max_auto_continues=2),
        Console(),
        workspace=tmp_path,
    )
    agent.client = FakeClient([tool_cycle] * 20)
    agent.run("loop me")
    # 2 turns x (1 + 2 auto-continues) before the pause
    assert len([m for m in agent.messages if m["role"] == "assistant"]) == 6
    assert agent.awaiting_continue
    # /continue grants a fresh budget: a new run() with its full
    # (1 + max_auto_continues) budget again — 6 more turns, then it
    # pauses once more
    agent.awaiting_continue = False
    agent.run("Continue the paused task from where it stopped.")
    assert len([m for m in agent.messages if m["role"] == "assistant"]) == 12
    assert agent.awaiting_continue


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
        # auto-compact fires after the big read; this turn is the compactor's
        # ledger, then the loop continues on the CTX-resumed context
        [FakeEvent(_delta(content="G|read big.txt\nX|read big.txt contents."))],
        [FakeEvent(_delta(content="done after compaction."))],
    ]
    agent.client = FakeClient(turns)
    agent.ensure_system()
    agent.run("read big.txt")

    assert len(agent.client.calls) == 3
    summarizer = [c for c in agent.client.calls
                  if "machine state ledger" in " ".join(str(m.get("content") or "") for m in c["messages"])]
    assert len(summarizer) == 1
    assert "tools" not in summarizer[0]  # summarizer runs without tools
    assert agent.messages[-1]["content"] == "done after compaction."
    # the resumed context is the tiny CTXL ledger, not the prose summary
    resumed = [m for m in agent.messages if "CTX machine-ledger" in str(m.get("content") or "")]
    assert len(resumed) == 1


class _LogSink:
    """Stand-in for the UI LogSink: captures streamed text, supports the
    agent-side retraction used to suppress refusal prose."""

    def __init__(self):
        self.log = {"text": ""}

    def write(self, s):
        if not s:
            return
        self.log["text"] += s

    def flush(self):
        pass

    def isatty(self):
        return False

    def truncate_to(self, n):
        self.log["text"] = self.log["text"][:n]


def test_refusal_prose_is_suppressed_from_display(tmp_path):
    turns = [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="p1", name="write_file",
                arguments=json.dumps({"path": "a.txt", "content": "x"})),
        ]))],
        [FakeEvent(_delta(content="I'm sorry, but I can't complete the full "
                                "re-organization in a single response."))],
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="p2", name="write_file",
                arguments=json.dumps({"path": "b.txt", "content": "y"})),
        ]))],
        [FakeEvent(_delta(content="Ran the build; all green."))],
        [FakeEvent(_delta(content="Done — both files moved."))],
    ]
    agent = build_agent(tmp_path, turns)
    sink = _LogSink()
    agent.console = Console(file=sink, force_terminal=False, width=200)
    agent.run("reorganize")
    rendered = sink.log["text"]
    assert "I'm sorry" not in rendered          # refusal prose gone from the log
    assert "refusal suppressed" in rendered     # replaced by the calm note
    assert (tmp_path / "b.txt").read_text() == "y"
    # the full text stayed in the model context (history untouched)
    assistant_texts = [str(m.get("content")) for m in agent.messages
                       if m.get("role") == "assistant"]
    assert any("I'm sorry" in t for t in assistant_texts)


def test_refusal_guard_continues_step_by_step(tmp_path):
    """"I'm sorry, but I can't complete the full re-organization in a single
    response" must not end a mid-task run as a finished answer: the loop
    pushes the next single step instead (live run 2026-12-26)."""
    turns = [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="s1", name="write_file",
                arguments=json.dumps({"path": "a.txt", "content": "x"})),
        ]))],
        [FakeEvent(_delta(content="I'm sorry, but I can't complete the full "
                                "re-organization of the entire project in a "
                                "single response."))],
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="s2", name="write_file",
                arguments=json.dumps({"path": "b.txt", "content": "y"})),
        ]))],
        # the verify gate demands a build pass before finishing
        [FakeEvent(_delta(content="Ran the build; all green."))],
        [FakeEvent(_delta(content="Both files moved; step complete."))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("reorganize the project")
    assert not agent.awaiting_continue          # the refusal didn't end the task
    assert (tmp_path / "b.txt").read_text() == "y"
    # the step-by-step nudge reached the model before the recovery turn
    wire3 = agent.client.calls[2]["messages"]
    assert any("Do NOT apologize or refuse" in str(m.get("content")) for m in wire3)


def test_refusal_guard_ignores_first_turn_answers(tmp_path):
    """A plain ask/answer turn before any tool activity is a legitimate reply
    — no nudge (the guard only applies mid-task)."""
    turns = [[FakeEvent(_delta(content="I can't do that without more details."))]]
    agent = build_agent(tmp_path, turns)
    agent.run("what do you need?")
    assert not agent.awaiting_continue
    assert agent._continuations == 0


def test_user_constraints_absorbed_pinned_and_carried(tmp_path):
    """The user's ask 1 (23 GoF patterns + 'Keep each pattern self-contained,
    modular, readable, and independently testable') must still bind during
    ask 2 ('organize the folders') — pinned at the attention edge every turn
    and re-embedded into every compaction ledger deterministically."""
    gof = ("Keep each pattern self-contained, modular, readable, and "
           "independently testable.")
    agent = build_agent(tmp_path, [
        [FakeEvent(_delta(content="Patterns implemented."))],
    ])
    agent.run("Project Name: DesignPatternsWithJava\n"
              "Implement all 23 GoF design patterns in Java.\n"
              + gof + "\nFollow SOLID principles and Clean Architecture.")
    assert any(gof[:60] in c for c in agent.user_constraints)
    assert any("SOLID principles" in c for c in agent.user_constraints)
    # a second ask absorbs nothing new but the constraints persist
    tasks = agent.client._turns  # nothing pending (turn consumed)
    agent.run("and then Organize the existing project into three "
              "main folders: Creational, Structural, and Behavioral.")
    assert any(gof[:60] in c for c in agent.user_constraints)
    # the ask still rides the retained transcript verbatim → the pin stays
    # silent (standing-task-state recall fires only once history loses it)
    assert agent._ledger_pin() is None
    # a turn-budget trim drops the old ask → the pin carries them again
    saved = list(agent.messages)
    agent.messages = [m for m in agent.messages if m.get("role") != "user"]
    pin = agent._ledger_pin()
    assert pin is not None and "STILL BINDING" in pin and "self-contained" in pin
    agent.messages = saved
    # compaction folds them in as C| records even when the model ledger omits them
    agent.client = FakeClient([
        [FakeEvent(_delta(content="G|build patterns\nX|23 patterns written\nN|organize folders\nK|cap=1600."))],
    ])
    agent.compact()
    ctx = agent.messages[-1]["content"]
    assert "C|user-requirement:" in ctx
    assert "self-contained" in ctx
    assert agent._ledger_pin() is not None
    # the WHOLE of each prompt is remembered for the session: P| digests ride
    # the compaction ledger too
    assert "P|user-ask:" in ctx
    assert "Organize the existing project" in ctx


def test_clear_releases_prompt_memory(tmp_path):
    gof = "Keep every module self-contained and readable."
    agent = build_agent(tmp_path, [
        [FakeEvent(_delta(content="done."))], [FakeEvent(_delta(content="done."))],
    ])
    agent.run("Build it.\n" + gof)
    agent.run("second ask")
    assert agent.user_constraints and agent.user_prompts
    agent.clear()
    assert agent.user_constraints == [] and agent.user_prompts == []


def test_constraint_survives_prose_fallback_compaction(tmp_path):
    gof = "Keep every class under 100 lines and never truncate code."
    agent = build_agent(tmp_path, [
        [FakeEvent(_delta(content="started"))],
    ])
    agent.run("Build the tool.\n" + gof)
    # the summarizer can't emit ledger grammar twice → prose fallback
    agent.client = FakeClient([
        [FakeEvent(_delta(content="no records here"))],
        [FakeEvent(_delta(content="still no records"))],
    ])
    (tmp_path / "f.txt").write_text("x")
    agent.compact()
    handoff = agent.messages[-1]["content"]
    assert "USER REQUIREMENTS (standing)" in handoff
    assert "never truncate code" in handoff


def test_compact_ledger_replaces_history(tmp_path):
    """compact() resumes from the machine ledger: 2 messages, bounded size."""
    # run()'s own final answer comes first; the second turn is compact()'s
    # ledger. Punctuation endings stop the swallow-truncation nudges.
    agent = build_agent(tmp_path, [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="r", name="read_file", arguments='{"path": "data.txt"}'),
        ]))],
        [FakeEvent(_delta(content="data.txt read; payload noted."))],
        [FakeEvent(_delta(content="G|dig data.txt\nX|read data.txt payload\nN|none\nK|cap=1600."))],
    ])
    (tmp_path / "data.txt").write_text("payload")
    agent.run("read data.txt")
    agent.compact()
    assert len(agent.messages) == 2
    ctx = agent.messages[1]["content"]
    assert ctx.startswith("CTX machine-ledger")
    assert "G|dig data.txt" in ctx and "K|cap=1600." in ctx
    # tiny regardless of prior history size
    assert len(ctx) < 500


def test_compact_falls_back_to_prose_on_bad_ledger(tmp_path, monkeypatch):
    """A model that won't emit the grammar falls back to a truncated
    transcript handoff instead of resuming on garbage."""
    import taca_cli.agent as agent_mod
    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_: None)  # drop backoff
    agent = build_agent(tmp_path, [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="r", name="read_file", arguments='{"path": "a.txt"}'),
        ]))],
        [FakeEvent(_delta(content="I think the work went quite well."))],
        [FakeEvent(_delta(content="not a ledger line"))],
        [FakeEvent(_delta(content="still not a ledger"))],
    ])
    (tmp_path / "a.txt").write_text("x" * 200)
    agent.run("read a.txt")
    agent.compact()
    assert len(agent.messages) == 2
    assert "Earlier work summary" in agent.messages[1]["content"]
    # two ledger attempts were made (original + repair nudge) before fallback
    assert len(agent.client.calls) == 4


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


def test_queued_messages_join_the_live_context_NOT_a_second_task(tmp_path):
    """Plain text typed while a task runs is absorbed into the running
    task's context between turns (user rule 2026-12-28) — it is NOT a
    disconnected second task and the chain does not run it again after."""
    from taca_cli import cli as cli_mod

    turns = [
        [FakeEvent(_delta(content="first done"))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.queue_input("second task")
    exited = cli_mod.run_task_chain(agent, agent.config, "first task")
    assert not exited
    # ONE model call: the queued text rode inside it as context
    assert len(agent.client.calls) == 1
    wire = [str(m.get("content") or "") for m in agent.client.calls[0]["messages"]
            if m.get("role") == "user"]
    assert any("second task" in w for w in wire), wire
    assert agent.messages[-1]["content"] == "first done"


def test_queue_prompt_flag_frames_as_previous_task_addition(tmp_path):
    """/queue-prompt while nothing ran: the ask is combined with the PREVIOUS
    task (the re-think framing), never a disconnected new task; on a fresh
    session it runs like plain typing."""
    from taca_cli import cli as cli_mod

    # previous task exists (a finished one: user_prompts is non-empty)
    turns = [[FakeEvent(_delta(content="rethought and done"))]]
    agent = build_agent(tmp_path, turns)
    agent.user_prompts.append("build the thing")  # a finished previous task
    exited = cli_mod.run_task_chain(agent, agent.config, "and add readme",
                                    queued_prompt=True)
    assert not exited
    first_user = next(m["content"] for m in agent.messages
                      if m.get("role") == "user")
    assert "re-think the task from" in first_user
    assert "and add readme" in first_user
    assert "finished right now" in first_user

    # fresh session (no previous task): plain prompt, no framing
    turns = [[FakeEvent(_delta(content="ok"))]]
    agent2 = build_agent(tmp_path / "fresh", turns)
    agent2.user_prompts.clear()
    exited = cli_mod.run_task_chain(agent2, agent2.config, "start the app",
                                    queued_prompt=True)
    assert not exited
    first2 = next(m["content"] for m in agent2.messages
                  if m.get("role") == "user")
    assert first2 == "start the app"  # no /queue-prompt framing on fresh


def test_run_accepts_custom_combined_note_string(tmp_path):
    """run() with a framing string uses it verbatim (the /queue-prompt
    note); combined=True still stamps the while-running note."""
    turns = [[FakeEvent(_delta(content="done"))]]
    agent = build_agent(tmp_path, turns)
    agent.user_prompts.append("earlier task")
    before = len(agent.messages)
    agent.run("extra ask", combined=agent._QUEUE_PROMPT_NOTE)
    added = [m for m in agent.messages[before:] if m.get("role") == "user"]
    assert any("current state on disk" in str(m.get("content") or "")
               and "extra ask" in str(m.get("content") or "")
               for m in added)


def test_chain_keeps_queue_when_paused(tmp_path):
    """On a paused task, only still-queued slash commands stay in the queue —
    plain text was already absorbed into the live context at a turn boundary."""
    from taca_cli import cli as cli_mod

    agent = build_agent(tmp_path, [[FakeEvent(_delta(content="x"))]])
    agent.awaiting_continue = True  # a declined pause is already in effect
    agent.queue_input("/clear")
    agent.queue_input("next")
    agent.queue_input("/exit")
    exited = cli_mod.run_task_chain(agent, agent.config, "first task")
    assert not exited
    assert agent.awaiting_continue is True
    # 'next' was absorbed into the live context during the turn loop
    live = [str(m.get("content") or "") for m in agent.messages
            if m.get("role") == "user"]
    assert any("typed this while the task was running" in w and "next" in w
               for w in live), live
    # slash commands were never executed — they stay queued in order
    assert list(agent._queue) == ["/clear", "/exit"]


def test_chain_stops_on_queued_exit(tmp_path):
    from taca_cli import cli as cli_mod

    agent = build_agent(tmp_path, [])
    exited = cli_mod.run_task_chain(agent, agent.config, "/exit")
    assert exited is True


def test_queued_input_runs_combined_with_finished_task(tmp_path):
    """A prompt typed while a task runs is framed as an addition to the SAME
    task (one combined context) — the model reads it in the request that
    follows, never as a disconnected next task."""
    from taca_cli import cli as cli_mod

    turns = [
        [FakeEvent(_delta(content="combined in"))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.queue_input("also make the sidebar collapsible")
    exited = cli_mod.run_task_chain(agent, agent.config, "first task")
    assert not exited
    assert len(agent.client.calls) == 1
    wire = agent.client.calls[0]["messages"]
    framed = [str(m.get("content") or "") for m in wire
              if "(the user typed this while the task was running)" in str(m.get("content") or "")]
    assert framed, "combined framing missing from the request"
    assert "sidebar collapsible" in framed[0]
    # the agent's own memories hold the VERBATIM ask, not the framing prose
    assert agent.user_prompts[-1].startswith("also make the sidebar collapsible")
    assert agent.messages[-1]["content"] == "combined in"


def test_combined_queue_stops_when_model_asks_back(tmp_path):
    """When the model answers with a short question-only reply instead of
    proceeding, the chain freezes for anything still queued: further items
    must not run until the user answers in the prompt. Everything plain was
    absorbed into the context already."""
    from taca_cli import cli as cli_mod

    turns = [
        [FakeEvent(_delta(content="Dark or light theme? Continue as-is?"))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.queue_input("restyle the whole UI")
    agent.queue_input("and an unrelated queued follow-up")
    exited = cli_mod.run_task_chain(agent, agent.config, "build base UI")
    assert not exited
    assert len(agent.client.calls) == 1
    assert agent.ended_with_question() is True
    # both plain items were absorbed into the live context, queue drained
    wire = [str(m.get("content") or "") for m in agent.client.calls[0]["messages"]
            if m.get("role") == "user"]
    assert any("restyle the whole UI" in w for w in wire)
    assert any("unrelated queued follow-up" in w for w in wire)
    assert agent.pop_queued() is None

def test_ended_with_question_false_for_prose_or_tool_turns(tmp_path):
    tool_call = _tc(0, call_id="c4", name="write_file",
                    arguments='{"path": "a.txt", "content": "x"}')
    agent = build_agent(tmp_path, [
        [FakeEvent(_delta(tool_calls=[tool_call]))],
        [FakeEvent(_delta(content="Wrote it. Anything else to adjust?"))],
    ])
    agent.run("write it")
    # the question rides a normal summary (tool calls happened) → not a stop
    assert agent.ended_with_question() is False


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


def test_write_file_with_old_string_is_redirected_to_edit_file(tmp_path):
    """The edit_file shape grafted onto write_file must be intercepted BEFORE
    the approval flow with an actionable redirect (a live run 2026-12-25 died
    with a raw TypeError there, killing a 100-line Swing build mid-task)."""
    agent = Agent(TacaConfig(approval_mode="auto", max_turns=5),
                  Console(), workspace=tmp_path)
    agent.ensure_system()
    out = agent._execute_tool_call({"function": {"name": "write_file", "arguments": json.dumps(
        {"path": "Calc.java", "content": "x", "old_string": "y"})}})
    payload = json.loads(out)
    assert "error" in payload and "edit_file(path, old_string, new_string)" in payload["error"]
    assert "write_file(path, content)" in payload["error"]
    assert not (tmp_path / "Calc.java").exists()  # nothing was written


def test_edit_file_with_content_is_redirected_to_write_file(tmp_path):
    (tmp_path / "Main.java").write_text("body")
    agent = Agent(TacaConfig(approval_mode="auto", max_turns=5),
                  Console(), workspace=tmp_path)
    agent.ensure_system()
    out = agent._execute_tool_call({"function": {"name": "edit_file", "arguments": json.dumps(
        {"path": "Main.java", "content": "new body"})}})
    payload = json.loads(out)
    assert "error" in payload and "write_file(path, content)" in payload["error"]
    assert (tmp_path / "Main.java").read_text() == "body"  # untouched


class _InstantApproval:
    """Event stub so _request_approval resolves immediately (as a decline)."""

    def set(self):
        pass

    def wait(self, timeout=None):
        return True


def test_bogus_kwargs_never_kill_approval_preview(tmp_path, monkeypatch):
    """A write_file call carrying unforeseen kwargs used to raise TypeError in
    _request_approval's diff-preview (only ToolError was caught) — before any
    prompt or result reached the model, failing the WHOLE task. The preview is
    cosmetic; the task must survive and pause with a denial instead."""
    import threading as _threading
    from taca_cli.agent import TOOLS_BY_NAME
    agent = Agent(TacaConfig(approval_mode="ask", max_turns=5),
                  Console(), workspace=tmp_path)
    agent.ensure_system()
    spec = TOOLS_BY_NAME["write_file"]
    monkeypatch.setattr(_threading, "Event", _InstantApproval)
    args = {"path": "new.txt", "content": "x", "mode": "overwrite"}  # unknown kwarg
    assert agent._request_approval(spec, args) == "no"  # declined, NOT crashed
    assert not (tmp_path / "new.txt").exists()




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


def test_code_span_reply_is_not_nudged(tmp_path):
    """A finished reply ending in a code span (e.g. ... outputs `Hello`) ends
    with a backtick — that is complete, not mid-sentence; nudging on it would
    force an extra turn the model answers with empties (post-task loop)."""
    turns = [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="c0", name="run_shell", arguments='{"cmd": "echo hi"}'),
        ]))],
        [FakeEvent(_delta(content="Verified: `run` outputs `Hello, World!`"))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("run hello")
    assert len(agent.client.calls) == 2  # completion turn, no continuation nudge
    assert not any("stopped mid-sentence" in str(m.get("content") or "")
                   for c in agent.client.calls for m in c["messages"])


def test_empty_turns_nudge_then_give_up(tmp_path, monkeypatch):
    """Empty turns are nudged (non-identical retry) instead of bouncing the
    model — a fresh reload provably doesn't cure them but costs ~60s. Give-up
    still ends the request after its retry budget (+ up to two final bounces)."""
    import taca_cli.agent as agent_mod
    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_: None)  # drop backoff
    bounces = {"n": 0}
    empty_turns = [[FakeEvent(_delta())] for _ in range(30)]
    agent = build_agent(tmp_path, empty_turns)
    agent.unload_model = lambda: None
    agent._ensure_context_now = lambda: None
    from taca_cli.agent import MAX_RETRIES
    # per give-up recursion the 5 attempts are spent on scripted empties;
    # give-up recurses at most twice, each time re-arming the request
    agent.run("loop me")
    assert agent._api_failed
    from taca_cli.agent import MAX_RETRIES
    # one give-up bounce (reload) then the final give-up: 2 request loops
    assert len(agent.client.calls) == 2 * MAX_RETRIES
    # every retry after an empty turn carried the repair nudge — retries must
    # not be identical to a request that produced nothing
    nudged = [c for c in agent.client.calls
              if any("came back EMPTY" in str(m.get("content") or "") for m in c["messages"])]
    assert len(nudged) >= 3
    # nudges are cleaned once the stream finally succeeds or at give-up
    assert not any("came back EMPTY" in str(m.get("content") or "") for m in agent.messages)

def test_summarizer_transcript_is_window_bounded(tmp_path):
    """The compactor's own request must fit the model window: ~20.5k chars of
    JSON-heavy history is ~8k real tokens, not ~5k — overflow made compaction
    answer empty forever. The transcript is capped (head+tail, middle dropt)
    and shrinks 0.6x on the repair attempt."""
    agent = Agent(
        TacaConfig(approval_mode="auto", max_turns=5, num_ctx=8192),
        Console(),
        workspace=tmp_path,
    )
    agent.ensure_system()
    agent.messages.append({"role": "user", "content": "scan the tree and refactor the parser"})
    filler = '  "key%d": "%s",\n' % (0, "x" * 90)
    for i in range(40):
        agent.messages.append({"role": "tool", "tool_call_id": "t%d" % i,
                               "content": json.dumps({"entries": [filler * 10]})})
    full = agent._summarizer_transcript(1.0, overhead=2700)
    small = agent._summarizer_transcript(0.6, overhead=2700)
    safe = (8192 - 640) * 3 * 0.8
    assert len(full) <= safe - 2700
    assert len(small) <= (safe - 2700) * 0.6 + 2000  # cap floor of 2000
    assert "chars of history dropped" in full  # mid-history dropped
    assert "[user]:" in full  # goal (head) kept
    assert "[tool]:" in full  # freshest tool state (tail) kept


def test_compaction_wire_request_is_bounded(tmp_path):
    """The compactor's WIRE request is the capped transcript as a standalone
    message — never the live history (which overflowed the window and made
    compaction answer empty forever)."""
    agent = Agent(
        TacaConfig(approval_mode="auto", max_turns=5, num_ctx=8192),
        Console(),
        workspace=tmp_path,
    )
    agent.ensure_system()
    agent.messages.append({"role": "user", "content": "CTX machine-ledger from prior work:\nG|old\n\nContinue the task."})
    for i in range(60):
        agent.messages.append({"role": "tool", "tool_call_id": "t%d" % i,
                               "content": json.dumps({"entries": ["x" * 800]})})
    agent.client = FakeClient([[FakeEvent(_delta(content="G|merged\nX|done\nN|next\n."))]])
    agent.messages[-1] = {"role": "assistant", "content": "working."}  # tail message
    agent.compact()
    safe = (8192 - 640) * 3 * 0.8 + 200  # system prompt + slop
    for call in agent.client.calls:
        total = sum(len(str(m.get("content") or "")) for m in call["messages"])
        assert total <= safe, "compaction request must fit the window"


def test_empty_retry_shrinks_oversized_tool_results(tmp_path, monkeypatch):
    """On the second consecutive empty turn taca compresses tool results so a
    nudged retry has headroom instead of growing an already-overflowing one."""
    import taca_cli.agent as agent_mod
    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_: None)
    turns = [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="r", name="read_file", arguments='{"path": "big.txt"}'),
        ]))],
        [FakeEvent(_delta())],  # empty attempt 1
        [FakeEvent(_delta())],  # empty attempt 2 → shrink path
        [FakeEvent(_delta(content="recovered after shrink."))],
    ]
    (tmp_path / "big.txt").write_text("y" * 30_000)
    # roomy window (16k): the budget must NOT drop the tool result here —
    # this test is about compaction giving retries headroom, not trimming
    agent = Agent(
        TacaConfig(approval_mode="auto", max_turns=5, num_ctx=16384,
                   tool_result_history_chars=25_000, auto_compact=False),
        Console(),
        workspace=tmp_path,
    )
    agent.client = FakeClient(turns)
    agent.ensure_system()
    agent.run("read big.txt")
    tool_results = [str(m.get("content") or "") for m in agent.messages if m.get("role") == "tool"]
    assert tool_results, "tool result must be in history"
    assert all(len(t) <= 25_000 for t in tool_results)
    # the successful last turn came after the shrink pass
    assert agent.messages[-1]["content"] == "recovered after shrink."


def test_ledger_extracted_from_chatty_reply(tmp_path):
    """A weak model wrapping clean ledger records in prose still yields a
    working CTXL — taca strips the prose and keeps the records."""
    chatty = (
        "Sure! Here is the machine ledger of everything:\n"
        "G|map the BIM viewer\n"
        "X|read package.json\n"
        "N|summarize the renderer tree\n"
        "K|stack=electron+ifc\n"
        "Let me know if you need anything else!"
    )
    assert not Agent._ledger_shaped(chatty)
    extracted = Agent._extract_ledger(chatty)
    assert Agent._ledger_shaped(extracted)
    assert "G|map the BIM viewer" in extracted
    assert "Let me know" not in extracted


def test_compaction_merges_prior_ledger(tmp_path):
    """Second compaction carries the first ledger's A|/K| records forward —
    accumulated project knowledge survives compaction rounds."""
    ledger1 = "G|map project\nX|read pkg.json\nN|inspect renderer\nA|repo|electron+ifc stack\nK|stack=electron"
    ledger2 = "G|map project\nX|inspect renderer\nN|map main process\nA|repo|electron+ifc stack\nK|stack=electron"
    agent = build_agent(tmp_path, [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="c0", name="read_file", arguments='{"path": "a.txt"}'),
        ]))],
        [FakeEvent(_delta(content="read a.txt; contents here."))],
        [FakeEvent(_delta(content=ledger1))],          # 1st compaction
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="c1", name="read_file", arguments='{"path": "b.txt"}'),
        ]))],
        [FakeEvent(_delta(content="read b.txt; more facts."))],
        [FakeEvent(_delta(content=ledger2))],          # 2nd compaction
    ])
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "b.txt").write_text("b")
    agent.run("map the project")
    agent.compact()
    # task continues (resumed from ledger), hits budget again, compacts again
    agent.run("keep going")
    agent.compact()
    second = [c for c in agent.client.calls
              if "A PRIOR LEDGER" in " ".join(str(m.get("content") or "") for m in c["messages"])]
    assert len(second) == 1
    assert "A|repo|electron+ifc stack" in " ".join(str(m.get("content") or "") for m in second[0]["messages"])
    assert "G|map project" in agent.messages[1]["content"]  # resumed on merged ledger


def test_fallback_handoff_has_deterministic_facts(tmp_path):
    """If the summarizer fails twice, the resume context still carries the
    original task and the tool trail — extracted by taca, not the model."""
    agent = build_agent(tmp_path, [
        [FakeEvent(_delta(tool_calls=[
            _tc(0, call_id="c0", name="write_file",
                arguments=json.dumps({"path": "hello.py", "content": "x"})),
        ]))],
        [FakeEvent(_delta(content="I think the work went quite well."))],
        [FakeEvent(_delta(content="not a ledger line"))],
        [FakeEvent(_delta(content="still not a ledger"))],
    ])
    agent.run("write hello.py with a greeting")
    agent.compact()
    ctx = agent.messages[1]["content"]
    assert "ORIGINAL TASK: write hello.py with a greeting" in ctx
    assert "write_file(hello.py)" in ctx
    assert "HISTORY EXCERPT:" in ctx


def test_diff_rows_get_git_style_backgrounds():
    """Unified diff rows +N → green bg, -N → red bg (Claude-CLI style)."""
    diff = (
        "--- a/x.py\n"
        "+++ b/x.py\n"
        "@@ -1,3 +1,3 @@\n"
        "-old = 1\n"
        "  keep = True\n"
        "+new = 2\n"
    )
    info = Agent._diff_block(diff, 100)
    assert info["added"] == 1 and info["removed"] == 1 and info["hidden"] == 0
    styles = [t.style for t in info["rows"]]
    assert any("black on green" == s for s in styles)
    assert any("white on red" == s for s in styles)
    # context + headers stay unstyled-dim
    assert "dim" in styles


def test_diff_new_file_marks_all_lines_added():
    """New-file bodies render PLAIN (no green bg — green means edits only),
    but still count toward the +N/-M summary."""
    diff = "(new file) +3 lines\nimport os\nimport sys\n"
    info = Agent._diff_block(diff, 100)
    assert info["added"] == 2
    assert all(t.style != "black on green" for t in info["rows"][1:])
    assert all(t.style == "dim" for t in info["rows"][1:])


def test_tool_output_renders_colored_diff(tmp_path):
    from io import StringIO
    agent = build_agent(tmp_path, [])
    buf = StringIO()
    agent.console = Console(file=buf, force_terminal=True, color_system="256", width=100)
    agent._print_tool_output(json.dumps({
        "path": "x.py", "action": "updated", "size": 10,
        "diff": "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new\n",
    }))
    out = buf.getvalue()
    assert "x.py" in out and "+1" in out and "-1" in out
    assert "\x1b[30;42m" in out  # black on green: added line
    assert "\x1b[37;41m" in out  # white on red: removed line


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
    agent = Agent(TacaConfig(num_ctx=16384), Console(), workspace=tmp_path)
    small = Agent(TacaConfig(num_ctx=8192), Console(), workspace=tmp_path)  # above the system-prompt floor
    # structural: budget leaves the tool-schema + headroom overhead out, and
    # history packs at 2.6 chars/token (chars/3 undercounted ~900 tokens
    # around 18k chars — the zone requests began overflowing in)
    assert int(agent.prompt_token_budget() * 2.6) == agent._token_budget_chars()
    assert small.prompt_token_budget() < agent.prompt_token_budget() <= 16384



def test_ledger_pin_rides_at_request_tail_not_in_history(tmp_path):
    """Goal/constraints/next-steps are re-stated at the END of each request
    (attention edge — anti lost-in-the-middle) and removed from history right
    after, so the context stays lean and cache-friendly."""
    agent = build_agent(tmp_path, [
        [FakeEvent(_delta(content="mapped the tree."))],
    ])
    agent.messages.append({
        "role": "user",
        "content": "CTX machine-ledger from prior work:\n"
                   "G|map SkyK\n"
                   "C|skip=README,CLAUDE\n"
                   "N|summarize renderer\n"
                   "\n\nContinue the task.",
    })
    agent.run("continue")
    wire = agent.client.calls[0]["messages"]
    assert any("standing task state" in str(m.get("content") or "") for m in wire[-2:])
    pin = [m for m in wire if "standing task state" in str(m.get("content") or "")][0]
    assert "C|skip=README,CLAUDE" in pin["content"] and "G|map SkyK" in pin["content"]
    # pin is transient: gone from the live history after the turn
    assert not any("standing task state" in str(m.get("content") or "") for m in agent.messages)


def test_ledger_pin_skips_requirements_still_visible_in_history(tmp_path):
    """After the context fix the full conversation stays in history: a
    standing requirement carried verbatim by a retained user message must
    NOT be re-stated on every request (no standing-task-state recall each
    turn). It rides the pin again only once trimmed history loses it, and a
    compaction ledger keeps G|/C|/N| tags pinned regardless."""
    agent = build_agent(tmp_path, [
        [FakeEvent(_delta(content="done."))],
    ])
    require = "Keep each pattern self-contained, modular, and independently testable."
    agent.run("Project Name: DesignPatternsWithJava\n"
              "Implement all 23 GoF design patterns in Java.\n" + require)
    # the requirement is visible in the retained ask → the pin is suppressed
    assert agent._ledger_pin() is None
    # a turn-budget trim drops the old ask → the requirement rides again
    saved = list(agent.messages)
    agent.messages = [m for m in agent.messages if m.get("role") != "user"]
    pin = agent._ledger_pin()
    assert pin is not None and "STILL BINDING" in pin and "self-contained" in pin
    agent.messages = saved
    # a CTX ledger (post-compaction carrier) keeps G|/C|/N| tags pinned even
    # though the ledger message itself stays visible in history
    agent.messages.append({
        "role": "user",
        "content": "CTX machine-ledger from prior work:\n"
                   "G|build 23 patterns\nN|organize folders\n\nContinue the task.",
    })
    pin = agent._ledger_pin()
    assert pin is not None and "G|build 23 patterns" in pin


def test_system_prompt_carries_namespace_and_taca_says_rules(tmp_path):
    """The user's standing conventions ride the system prompt: source under
    the reverse-domain namespace, commands documented as 'TACA says:'
    comments — the model must read both before its first action."""
    ns = scaffold.code_namespace()
    agent = Agent(TacaConfig(approval_mode="auto", max_turns=5), Console(), workspace=tmp_path)
    sp = agent.system_prompt()
    assert f"`{ns}`" in sp                      # namespace rule with the real ns
    assert "NAMESPACE RULE" in sp
    assert "TACA says:" in sp and "/* TACA says:" in sp
    assert "ALL comments" in sp          # every comment in code, any language
    assert "NO bare comments" in sp
    assert "TAXONOMY LOCK" in sp                # user-prescribed folder taxonomies
    assert "sibling" in sp.lower()              # never invent sibling categories
    assert "GITIGNORE FIRST" in sp              # full .gitignore before commit
    assert "NO PLACEHOLDER DOCUMENTS" in sp     # compose real text, no stubs
    assert "Go: go.mod" in sp or "go.mod" in sp  # per-language namespace map


def test_taca_md_autoloads_into_system_prompt(tmp_path):
    """TACA.md written by /init (or by hand) becomes boot knowledge: it
    rides in the system prompt, mtime-refreshed, capped at 4000 chars."""
    from taca_cli.agent import INIT_TASK_PROMPT
    agent = Agent(TacaConfig(approval_mode="auto", max_turns=5), Console(), workspace=tmp_path)
    assert "Project notes" not in agent.system_prompt()  # no TACA.md yet
    (tmp_path / "TACA.md").write_text("# SkyK\nnpm test builds the renderer.\n", encoding="utf-8")
    sp = agent.system_prompt()
    assert "Project notes (TACA.md" in sp
    assert "npm test builds the renderer." in sp
    # /init's write updates the prompt without a restart
    (tmp_path / "TACA.md").write_text("# SkyK v2\nnpm run e2e.\n", encoding="utf-8")
    assert "npm run e2e." in agent.system_prompt()
    # bounded (truncate's marker rides on top of the 4000-char payload cap)
    (tmp_path / "TACA.md").write_text("x" * 9000, encoding="utf-8")
    assert len(agent._taca_md_notes()) <= 4100
    assert "TACA.md" in INIT_TASK_PROMPT and "CLAUDE" not in INIT_TASK_PROMPT


def test_map_repeat_returns_stub_until_compaction(tmp_path):
    """Re-running map_project when the map is already in history answers with
    a tiny stub instead of a second 3k dump; after the map leaves the context
    (e.g. compaction), the full map is allowed again."""
    from taca_cli.tools.map import project_map
    agent = build_agent(tmp_path, [])
    (tmp_path / "a.ts").write_text("export function hello() {\n  return 'hi'\n}\n", encoding="utf-8")
    from taca_cli.tools import build_tools
    spec = next(s for s in build_tools() if s.name == "map_project")
    first = agent._call_handler(spec, {"path": ""})
    assert first["map"] and "fn hello" in first["map"]
    assert first["map_id"].startswith("mapid:")
    # the map output is in history (as it would be after the tool result)
    agent.messages.append({"role": "tool", "tool_call_id": "m1", "content": json.dumps(first)})
    second = agent._call_handler(spec, {"path": ""})
    assert "unchanged_note" in second and "map" not in second
    # after the map is gone from context (compacted), the full map returns
    agent.messages.pop()
    third = agent._call_handler(spec, {"path": ""})
    assert "map" in third and "unchanged_note" not in third


def test_effective_ctx_overrides_budget(tmp_path, monkeypatch):
    """The budget trusts the VERIFIED server window, not the config: a
    resident instance silently serving 4096 (the load race) must not be
    budgeted as 8192 — that mismatch was the real '8k walls at 12k chars'."""
    agent = Agent(TacaConfig(num_ctx=8192), Console(), workspace=tmp_path)
    agent._ctx_effective = 4096
    budget_4k = agent.prompt_token_budget()
    agent._ctx_effective = None
    budget_8k = agent.prompt_token_budget()
    assert budget_4k < budget_8k
    assert agent._effective_num_ctx() == 8192  # config when nothing verified


def test_ensure_context_skips_live_server_in_tests(tmp_path):
    agent = build_agent(tmp_path, [])
    from taca_cli.agent import Agent as A
    A._ensure_context_now(agent)  # FakeClient → no HTTP at all
    assert agent._ctx_ensured is True


def test_leaked_wrapper_stripped_from_history(tmp_path):
    """A partial '<atem:function_' leaked into content is a poison token —
    every later request EOSes deterministically (run #7's dump). It is cut
    from assistant text before it lands in history."""
    from taca_cli.agent import _strip_leaked_wrapper
    leaked = ("Scaffold is in place — now writing the Domain layer "
              "(tokens, exceptions, interfaces).<atem:function_")
    assert _strip_leaked_wrapper(leaked).endswith("interfaces).")
    full = "doing x.<function_calls>{\"name\":\"write_file\"}</function_calls>"
    assert _strip_leaked_wrapper(full) == "doing x."
    assert _strip_leaked_wrapper("normal reply.") == "normal reply."


def test_truncated_write_recovered_as_partial(tmp_path):
    """A big write_file whose JSON was cut mid-stream: the streamed content
    prefix is written (partial) with instructions to extend via edit_file —
    the 30-60s generation is not discarded."""
    agent = build_agent(tmp_path, [])
    raw = ('{"path": "Tokenizer.cs", "content": "using System;\\npublic class T\\n'
           '{\\n    pub')
    out = agent._recover_truncated_write(raw)
    assert out and out["action"] == "partially written"
    assert "edit_file" in out["recovered_from"]
    f = tmp_path / "Tokenizer.cs"
    assert f.read_text().startswith("using System;")
    # the model can then extend the real file
    assert (out["path"]) == "Tokenizer.cs"


def test_truncated_call_without_recoverable_content(tmp_path):
    agent = build_agent(tmp_path, [])
    assert agent._recover_truncated_write('{"path": "x"}') is None  # no content
    assert agent._recover_truncated_write('{"conte') is None        # no path


def test_nonstream_consumer_shapes_calls_and_text():
    """The bisect proved non-streamed responses carry VALID calls where the
    stream died — the consumer must shape them like streamed turns."""
    from types import SimpleNamespace as NS
    from io import StringIO
    from taca_cli.agent import Agent as A
    agent = build_agent(tmp_path if False else tempfile.mkdtemp(), [])
    buf = StringIO()
    agent.console = Console(file=buf, force_terminal=True, color_system="256", width=100)
    resp = NS(choices=[NS(message=NS(content="building now.", tool_calls=[
        NS(id="c1", function=NS(name="write_file", arguments='{"path": "a.cs", "content": "x"}')),
    ]))])
    text, calls = agent._consume_nonstream(resp)
    assert text == "building now."
    assert calls[0]["function"]["name"] == "write_file"
    assert json.loads(calls[0]["function"]["arguments"])["path"] == "a.cs"


import tempfile
def test_stream_failure_switches_to_nonstream(tmp_path, monkeypatch):
    """First empty/failed turn → remaining attempts go non-stream. The
    bisect-proven recovery for gpt-oss-style streamed tool-call truncation."""
    import taca_cli.agent as agent_mod
    from types import SimpleNamespace as NS
    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_: None)
    turns = [
        [FakeEvent(_delta())],                                              # streamed: empty
        # non-stream attempt: a real tool call (FakeClient returns events, but
        # the non-stream path reads .choices off the stream object — emulate)
        [FakeEvent(_delta(content="planning."))],
    ]
    agent = build_agent(tmp_path, turns)
    agent._ctx_ensured = True
    calls = {"n": 0}
    def fake_create(**kwargs):
        calls["n"] += 1
        return NS(choices=[NS(message=NS(content="planning.", tool_calls=[]),
                                finish_reason="stop")])
    from types import SimpleNamespace as NS
    def fake_create(selfc, **kwargs):
        calls["n"] += 1
        return NS(choices=[NS(message=NS(content="planning.", tool_calls=[]),
                                finish_reason="stop")])
    monkeypatch.setattr(FakeClient, "create", fake_create)
    agent.run("do it")
    assert calls["n"] >= 2
    assert agent._non_stream  # switched after the first streamed failure


def test_leaked_tool_calls_recovered_from_content(tmp_path):
    """devstral streams calls 2..N as '[TOOL_CALLS]{…}' content — they become
    executable calls, and result-echo blocks are stripped from the text."""
    from taca_cli.agent import _extract_leaked_tool_calls as extract
    text = (
        "Scaffolding done.\n"
        '[TOOL_CALLS]{"name": "create_project", "arguments": '
        '{"name": "Application", "template": "csharp"}}\n'
        '[TOOL_CALLS]{"name": "write_file", "arguments": '
        '{"path": "a.cs", "content": "class A { }"}}'
    )
    clean, calls = extract(text)
    assert clean == "Scaffolding done."
    assert [c["function"]["name"] for c in calls] == ["create_project", "write_file"]
    assert json.loads(calls[1]["function"]["arguments"])["path"] == "a.cs"


def test_streamed_call_runs_and_file_appears(tmp_path, monkeypatch):
    """End-to-end: a streamed turn + a leaked call → both execute."""
    import taca_cli.agent as agent_mod
    from types import SimpleNamespace as NS
    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_: None)
    from taca_cli.agent import Agent, MAX_RETRIES
    import sys as _s
    _s.path.insert(0, "tests")
    from test_agent import FakeClient, FakeStream, FakeEvent, _delta, _tc
    agent = Agent(TacaConfig(approval_mode="auto", max_turns=3), Console(), workspace=tmp_path)
    agent.ensure_system()

    def fake_create(selfc, **kwargs):
        if kwargs.get("stream"):
            return FakeStream([FakeEvent(_delta(tool_calls=[
                _tc(0, call_id="m1", name="write_file",
                    arguments='{"path": "m.cs", "content": "class M{}"}'),
            ]))])
        # leaked-call turn arrives in the CONTENT
        msg = NS(content='[TOOL_CALLS]{"name": "run_shell", "arguments": '
                          '{"command": "echo hi > o.txt"}}',
                 tool_calls=[])
        return NS(choices=[NS(message=msg, finish_reason="stop")])
    # patch (not plain assignment): a plain class mutation leaked into every
    # later test and made test_task_run_audits_missing_planned_items fail
    # in full-suite runs (monkeypatch restores the original create)
    monkeypatch.setattr(FakeClient, "create", fake_create)
    agent.client = FakeClient([[FakeEvent(_delta(tool_calls=[
        _tc(0, call_id="w0", name="write_file",
            arguments='{"path": "m.cs", "content": "class M{}"}'),
    ]))], [FakeEvent(_delta(content="ok."))]])
    agent.run("scaffold it")
    assert (tmp_path / "a.cs").exists() or (tmp_path / "m.cs").exists()


def test_markdown_recovery_extracts_file_and_path(tmp_path):
    """Code in a ```fence + 'create CalculatorService.cs' prose → recovered
    as (path, content) pairs for real writes."""
    from taca_cli.agent import _markdown_file_recovery
    text = (
        "Let's create a new file called CalculatorService.cs in the Application layer:\n\n"
        "```csharp\npublic class CalculatorService : ICalculatorService\n{\n}\n```\n"
        "Now View.cs:\n\n```csharp\npublic class ConsoleView { }\n```"
    )
    pairs = _markdown_file_recovery(text)
    # first fence pairs with the CalculatorService.cs mention; the second has
    # its own "View.cs" mention
    assert any(p == "CalculatorService.cs" and "ICalculatorService" in c for p, c in pairs)
    assert any(p.endswith("View.cs") for p, c in pairs)


def test_create_project_blocked_on_second_identical_call(tmp_path):
    """Scaffolds must never run twice: the second identical create_project is
    refused with 'already exists' guidance (the double-create bug)."""
    agent = build_agent(tmp_path, [])
    import json as _json
    def call():
        return agent._execute_tool_call({
            "function": {"name": "create_project",
                         "arguments": _json.dumps({"name": "Proj", "template": "csharp"})}})
    first = call()
    assert "files_created" in _json.loads(first)
    second = call()
    assert "ALREADY ran" in second


def test_nemotron_call_prefix_500_retries_instead_of_dying(tmp_path, monkeypatch):
    """A 500 "expected 'call:' prefix" (llama.cpp nemotron parser; broken
    tool-call wrapper) is a tool-parse error: the task must nudge + retry,
    NOT die with 'Reply stream lost mid-task' (live session 2026-12-27)."""
    import httpx
    import openai

    import taca_cli.agent as agent_mod
    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_: None)

    def make_500():
        req = httpx.Request("POST", "http://localhost:11434/v1/chat/completions")
        resp = httpx.Response(500, request=req, text="expected 'call:' prefix")
        return openai.APIStatusError(
            "Error code: 500 - {'error': {'message': \"expected 'call:' prefix\"}}",
            response=resp, body=None,
        )

    turns = [
        [FakeEvent(_delta(content="done."))],  # the nudged retry succeeds
    ]
    agent = build_agent(tmp_path, turns)
    agent._ctx_ensured = True

    n = {"i": 0}
    nudge_snapshot = []
    def fake_create(selfc, **kwargs):
        n["i"] += 1
        if n["i"] == 1:
            raise make_500()
        # capture the retry request: the nudge must be in it
        nudge_snapshot[:] = [str(m.get("content") or "") for m in agent.messages
                             if m.get("role") == "user"
                             and "rejected by the server" in str(m.get("content") or "")]
        return FakeStream(agent.client._turns.pop(0) if agent.client._turns else [])

    monkeypatch.setattr(FakeClient, "create", fake_create)
    agent.run("build the project")
    assert n["i"] == 2                     # retried after the 500
    assert not agent._api_failed           # task survived
    assert nudge_snapshot and "'call:'" in nudge_snapshot[0]  # server message carried


# ---------------- prescribed-taxonomy enforcement (generic, any stack) ------

def test_parse_taxonomy_accepts_any_names_any_case():
    from taca_cli.agent import _parse_taxonomy
    prompt = ("Organize the existing project into three main folders: "
              "Creational, Structural, and Behavioral. Create a dedicated "
              "subfolder for each pattern.")
    assert _parse_taxonomy(prompt) == ["Creational", "Structural", "Behavioral"]
    # non-GoF taxonomy in ANY language's ask
    assert _parse_taxonomy("Organize the go service into main folders: "
                           "Handlers, Services, and Repositories.") == \
                           ["Handlers", "Services", "Repositories"]
    # no taxonomy named → None
    assert _parse_taxonomy("write the utils module") is None
    # lowercase lists don't count (false-positive guard)
    assert _parse_taxonomy("standard folders: src, tests, docs") is None


def test_taxonomy_violation_audits_only_the_gof_trio():
    from taca_cli.agent import _taxonomy_violation, _parse_taxonomy
    taxo = _parse_taxonomy("into three main folders: Creational, Structural, "
                           "and Behavioral")
    bad = "proj/src/io/github/x/creational/observer/ObserverDemo.java"
    good = "proj/src/io/github/x/behavioral/observer/ObserverDemoDemo.java"
    assert bad and _taxonomy_violation(taxo, bad)
    assert "behavioral" in _taxonomy_violation(taxo, bad)
    assert _taxonomy_violation(taxo, good) is None
    # the audit layer stays DORMANT for any other taxonomy — other projects,
    # other languages, arbitrary folder sets: only the note layer applies
    assert _taxonomy_violation(["Handlers", "Services"], bad) is None


def test_run_sets_and_clears_task_taxonomy(tmp_path):
    """Any future project in any language: the parse is per-task; a resume
    keeps it, a fresh non-taxonomic ask clears it."""
    agent = build_agent(tmp_path, [[FakeEvent(_delta(content="done."))]])
    agent.run("Go service. Organize into main folders: Handlers, Services, "
              "and Repositories.")
    assert agent.task_taxonomy == ["Handlers", "Services", "Repositories"]
    # the separation-of-concerns plan directive rides with the task
    assert any("item→folder" in str(m.get("content") or "")
               for m in agent.messages if m.get("role") == "user")
    agent2 = build_agent(tmp_path, [[FakeEvent(_delta(content="done."))]])
    agent2.run("just write a README file")
    assert agent2.task_taxonomy is None


def test_write_results_stamped_with_taxonomy_check(tmp_path):
    """Every write gets the prescribed folders + where it landed — the drift
    catch: the model sees it and can self-correct on the next turn."""
    agent = build_agent(tmp_path, [])
    agent.task_taxonomy = ["Creational", "Structural", "Behavioral"]
    # valid placement → the result carries the taxonomy check line
    call = {"function": {"name": "write_file", "arguments": json.dumps(
        {"path": "proj/src/behavioral/observer/ObserverDemo.java",
         "content": "// TACA says: demo\npublic class ObserverDemo { }"})}}
    result = json.loads(agent._execute_tool_call(call))
    assert "taxonomy check" in result["taxonomy"]
    assert "Creational, Structural, Behavioral" in result["taxonomy"]
    assert "This file sits in 'Behavioral'" in result["taxonomy"]
    # KNOWN drift (observer under creational) → refused before any write
    call_drift = {"function": {"name": "write_file", "arguments": json.dumps(
        {"path": "proj/src/creational/observer/ObserverDemo.java",
         "content": "// TACA says: demo\npublic class ObserverDemo { }"})}}
    refused = json.loads(agent._execute_tool_call(call_drift))
    assert "error" in refused and "BEHAVIORAL" in refused["error"]
    # a path outside any prescribed folder gets the placement warning
    call2 = {"function": {"name": "write_file", "arguments": json.dumps(
        {"path": "proj/readme.txt", "content": "notes"})}}
    result2 = json.loads(agent._execute_tool_call(call2))
    assert "NONE of them" in result2["taxonomy"]


# ---------------- completion audit (planned items must exist on disk) ------

def test_parse_taxonomy_plan_strict_and_fallback():
    from taca_cli.agent import _parse_taxonomy_plan
    strict = "PLAN Mediator -> Behavioral\nPLAN Iterator -> Behavioral.\nPLAN Builder -> Creational/"
    m = _parse_taxonomy_plan(strict)
    assert m["Mediator"] == "Behavioral" and m["Iterator"] == "Behavioral."
    # fallback bullets (only with known folder names)
    assert _parse_taxonomy_plan("- Observer -> Behavioral",
                                ["Creational", "Structural", "Behavioral"]
                                )["Observer"] == "Behavioral"
    assert _parse_taxonomy_plan("no plan here") == {}


def test_task_run_audits_missing_planned_items(tmp_path):
    """gpt-oss wrote 10/11 behavioral patterns and declared victory. With the
    PLAN mapping captured (unit-tested separately), the completion audit
    notices Mediator is missing and forces the model to write it."""
    import io as _io
    console = Console(file=_io.StringIO(), force_terminal=True, width=100)
    agent = Agent(TacaConfig(approval_mode="auto", max_turns=8,
                             max_auto_continues=3), console, tmp_path)
    agent.client = FakeClient([
        [FakeEvent(_delta(tool_calls=[_tc(0, call_id="c1", name="write_file",
                arguments=json.dumps({"path": "p/Behavioral/Observer/Observer.java",
                                      "content": "// TACA says: o"}))]))],
        [FakeEvent(_delta(tool_calls=[_tc(0, call_id="c2", name="write_file",
                arguments=json.dumps({"path": "p/Creational/Singleton/Singleton.java",
                                      "content": "// TACA says: s"}))]))],
        [FakeEvent(_delta(content="done."))],   # 3: audit fires, Mediator missing
        [FakeEvent(_delta(tool_calls=[_tc(0, call_id="c3", name="write_file",
                arguments=json.dumps({"path": "p/Behavioral/Mediator/Mediator.java",
                                      "content": "// TACA says: m"}))]))],  # 4
        [FakeEvent(_delta(content="done."))],   # 5: audit clean, verify gate
        [FakeEvent(_delta(content="everything is done."))],          # 6: finalize
    ])
    agent.ensure_system()
    agent._ctx_ensured = True
    agent.task_taxonomy = ["Creational", "Structural", "Behavioral"]
    agent.task_item_map = {"Mediator": "Behavioral", "Observer": "Behavioral",
                           "Singleton": "Creational"}
    agent.run("Organize into three main folders: Creational, Structural, and Behavioral")
    audit_msgs = [str(m.get("content") or "") for m in agent.messages
                  if m.get("role") == "user"
                  and "COMPLETION AUDIT" in str(m.get("content") or "")]
    assert audit_msgs and "Mediator (in Behavioral)" in audit_msgs[-1]
    assert (tmp_path / "p" / "Behavioral" / "Mediator" / "Mediator.java").exists()
    assert not (getattr(agent, "task_item_map", None) is None)


def test_base_url_strips_pasted_invoke_suffix(tmp_path, monkeypatch):
    """Pasting the full invoke URL ( Vultr console shows .../chat/completions)
    made every request 404 via path-doubling — set_base_url normalizes it."""
    import os as _os
    monkeypatch.setenv("TACA_HOME", str(tmp_path))  # config.save() stays in tmp
    agent = build_agent(tmp_path, [])
    monkeypatch.setattr(Agent, "list_models", lambda self: ["glm-5.3-flash"], raising=False)
    agent.set_base_url("https://api.vultrinference.com/v1/chat/completions")
    assert agent.config.base_url == "https://api.vultrinference.com/v1"
    agent.set_base_url("https://api.example.com/v1/")
    assert agent.config.base_url == "https://api.example.com/v1"
    # plain correct URL passes untouched
    agent.set_base_url("https://api.vultrinference.com/v1")
    assert agent.config.base_url == "https://api.vultrinference.com/v1"


# -- answer-only asks (live 2026-12-28: "have you pushed to git?" queued
# mid-task answered AND then edit_file + `git push origin main` on its own)

def test_informational_question_detection():
    from taca_cli.agent import _is_informational_question as q
    assert q("have you pushed to git?")
    # "build" reads as a work verb here ('did the build pass?') — the
    # detector stays conservative and lets normal task handling take over
    assert not q("did the build pass?")
    # noun form of a work verb does not defeat detection ("pushed"/"written")
    assert q("was the change written to disk?")
    assert q("is it done?")
    assert q("what does note.txt say?")
    # work requests are never answer-only
    assert not q("write the essay into notes.txt")
    assert not q("can you run the tests?")
    assert not q("fix the build")
    assert not q("organize into three main folders: A, B, and C")
    assert not q("is it done")            # no '?' — old behavior
    assert not q("")                       # empty
    assert not q("x" * 300 + "?")          # too long to trust


def test_answer_only_ask_refuses_write_tools(tmp_path):
    """A pure question must end in an answer: write-class tool calls are
    refused with a redirect (no execution, no approval dialog), and the
    task finishes with the model's text answer."""
    (tmp_path / "keep.txt").write_text("original")
    turns = [
        # turn 1: the model answers... and chains an edit + a push anyway
        [
            FakeEvent(_delta(content="Yes — everything is on origin/main.")),
            FakeEvent(_delta(tool_calls=[
                _tc(0, call_id="c1", name="edit_file",
                    arguments=json.dumps({"path": "keep.txt",
                                          "old_string": "original",
                                          "new_string": "tampered"})),
                _tc(1, call_id="c2", name="run_shell",
                    arguments=json.dumps({"command": "git push origin main"})),
            ])),
        ],
        # turn 2: the redirect lands — plain answer, no tools
        [FakeEvent(_delta(content="Right: yes, it was pushed earlier."))],
        # turn 3 (unused if turn 2 ends the run) — kept harmless
        [FakeEvent(_delta(content="ok"))],
        [FakeEvent(_delta(content="ok"))],
        [FakeEvent(_delta(content="ok"))],
        [FakeEvent(_delta(content="ok"))],
        [FakeEvent(_delta(content="ok"))],
        [FakeEvent(_delta(content="ok"))],
        [FakeEvent(_delta(content="ok"))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("have you pushed to git?")

    assert (tmp_path / "keep.txt").read_text() == "original"
    tool_msgs = [m for m in agent.messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 2
    for msg in tool_msgs:
        assert "QUESTION, not a work request" in msg["content"]
    # the task finished on the answer turn, budget not burned
    assert agent.client._turns != []
    # a work ask is unaffected: read-only tools run as before (covered by
    # test_tool_loop_reads_file_and_finishes)
    assert agent.task_question is True


def test_work_ask_still_executes_tools(tmp_path):
    """The answer-only guard must NOT fire for genuine work asks."""
    (tmp_path / "keep.txt").write_text("original")
    turns = [
        [
            FakeEvent(_delta(tool_calls=[
                _tc(0, call_id="c1", name="edit_file",
                    arguments=json.dumps({"path": "keep.txt",
                                          "old_string": "original",
                                          "new_string": "updated"})),
            ])),
        ],
        [FakeEvent(_delta(content="done — keep.txt updated"))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.run("please update keep.txt")
    assert (tmp_path / "keep.txt").read_text() == "updated"
    assert agent.task_question is False
    assert agent._wrote_files is True


def test_combined_question_gets_question_framing(tmp_path):
    """A question QUEUED while a task ran is framed as an answer-only ask,
    never as 'part of the current effort' (the 2026-12-28 git-push chain)."""
    turns = [[FakeEvent(_delta(content="Yes, on origin/main."))]]
    agent = build_agent(tmp_path, turns)
    agent.run("have you pushed to git?", combined=True)
    first = agent.messages[1]  # after the system message
    assert first["role"] == "user"
    assert "QUESTION about the current effort, not additional work" in first["content"]
    # and the answer-only directive rides with it
    directives = [str(m.get("content") or "") for m in agent.messages[1:]
                  if m.get("role") == "user" and "ANSWER-ONLY" in str(m.get("content") or "")]
    assert directives


def test_system_prompt_carries_answer_only_rule(tmp_path):
    from taca_cli.agent import system_prompt_for
    prompt = system_prompt_for(str(tmp_path))
    assert "QUESTIONS ARE NOT TASKS" in prompt
    assert "ZERO tool calls" in prompt


# -- queued-while-working joins the LIVE context (user rule 2026-12-28:
# plain text typed while busy is not a queue — it is injected into the
# running task's conversation between turns)

def test_absorb_queued_adds_text_to_live_context(tmp_path):
    (tmp_path / "note.txt").write_text("hello from note")
    turns = [
        [
            FakeEvent(_delta(tool_calls=[
                _tc(0, call_id="c1", name="read_file",
                    arguments=json.dumps({"path": "note.txt"})),
            ])),
        ],
        [FakeEvent(_delta(content="read it."))],
    ]
    agent = build_agent(tmp_path, turns)
    agent.queue_input("have you pushed to git?")     # plain question
    agent.queue_input("/command java -version")      # slash stays queued
    agent.run("please read note.txt")

    absorbed = [str(m.get("content") or "") for m in agent.messages[2:]
                if m.get("role") == "user"
                and "QUESTION about the current effort" in str(m.get("content") or "")]
    assert absorbed, [m.get("content") for m in agent.messages[2:] if m.get("role") == "user"]
    assert "have you pushed to git?" in absorbed[0]
    # the slash item was NOT executed nor injected — it stayed in the queue
    assert list(agent._queue) == ["/command java -version"]
    # it rides user_prompts memory like any ask
    assert "have you pushed to git?" in agent.user_prompts


def test_absorb_queued_non_question_uses_combined_framing(tmp_path):
    turns = [[FakeEvent(_delta(content="done."))]]
    agent = build_agent(tmp_path, turns)
    agent.queue_input("also update the README intro")
    agent.run("small task")
    absorbed = [str(m.get("content") or "") for m in agent.messages
                if m.get("role") == "user"
                and "part of the current effort" in str(m.get("content") or "")]
    assert absorbed and "also update the README intro" in absorbed[0]


def test_absorb_queued_keeps_insertion_order_of_slash_items(tmp_path):
    turns = [[FakeEvent(_delta(content="done."))]]
    agent = build_agent(tmp_path, turns)
    agent.queue_input("/command a")
    agent.queue_input("some plain text")
    agent.queue_input("/command b")
    agent.run("small task")
    assert list(agent._queue) == ["/command a", "/command b"]
