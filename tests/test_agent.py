"""Agent loop tests with a scripted fake client (no server, no GPU)."""

import copy
import json
from types import SimpleNamespace

import pytest

from autofix.agent import TRIMMED, Agent
from autofix.config import DEFAULTS
from autofix.policy import Policy
from autofix.session import Session
from autofix.tools import Toolbox


class FakeUI:
    def __init__(self, answers=()):
        self.answers = list(answers)
        self.answers_given = []
        self.warnings = []
        self.final = None
        self.on_tool = None

    def confirm(self, q):
        a = self.answers.pop(0) if self.answers else "n"
        return (a == "y", "" if a in ("y", "n") else a)

    def answer(self, text):
        self.final = text

    def warn(self, msg):
        self.warnings.append(msg)

    def tool_end(self, name, result):
        if self.on_tool:
            self.on_tool(name, result)

    def __getattr__(self, name):
        if name == "thinking":
            from contextlib import nullcontext
            return lambda *a, **k: nullcontext()
        return lambda *a, **k: None


def call(name, args, raw=None):
    return SimpleNamespace(id=f"c_{name}", function=SimpleNamespace(name=name, arguments=raw or json.dumps(args)))


class FakeClient:
    """Returns scripted assistant messages; records the messages it was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.sent = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.sent.append(copy.deepcopy(kw["messages"]))
        item = self.script.pop(0) if self.script else "done"
        if isinstance(item, str):
            msg = SimpleNamespace(content=item, tool_calls=None)
        else:
            msg = SimpleNamespace(content=None, tool_calls=item)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)


@pytest.fixture
def project(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / ".env").write_text("SECRET=1\n")
    return tmp_path


def make(project, script, answers=(), **limits):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["limits"].update(limits)
    ui = FakeUI(answers)
    policy = Policy(project, cfg)
    session = Session(project)
    tb = Toolbox(project, cfg, policy, session, ui)
    client = FakeClient(script)
    return Agent(client, cfg, tb, session, ui, "system"), client, ui


def tool_results(agent):
    return [m["content"] for m in agent.messages if m["role"] == "tool"]


def test_bad_json_and_unknown_tool_go_back_as_errors(project):
    agent, client, ui = make(project, [[call("read_file", None, raw="{not json")], [call("rm_rf", {})], "ok"])
    agent.turn("hi")
    res = tool_results(agent)
    assert res[0].startswith("ERROR: could not parse") and res[1].startswith("ERROR: unknown tool")
    assert ui.final == "ok"


def test_repeated_call_is_stopped(project):
    same = [call("read_file", {"path": "a.py"})]
    agent, *_ = make(project, [same, same, same, "fine"])
    agent.turn("read it")
    res = tool_results(agent)
    assert res[0].startswith("a.py") and res[1].startswith("a.py")
    assert "already made this exact call" in res[2]


def test_turn_cap(project):
    script = [[call("read_file", {"path": "a.py", "start": i})] for i in range(1, 10)]
    agent, client, ui = make(project, script, max_turns_per_request=3)
    agent.turn("loop")
    assert len(client.sent) == 3 and any("turn limit" in w for w in ui.warnings)


def test_retry_cap(project):
    fail = [[call("run_command", {"cmd": f"python -m pytest missing_{i}.py"})] for i in range(1, 9)]
    agent, client, ui = make(project, fail, max_retries=1)
    agent.turn("run")
    assert len(client.sent) == 2 and any("still failing" in w for w in ui.warnings)


def test_text_tool_call_with_bad_json_is_an_error_not_a_crash(project):
    agent, *_ = make(project, ["<tool_call>{oops}</tool_call>", "ok"])
    agent.turn("hi")
    assert tool_results(agent)[0].startswith("ERROR")


def test_think_stripped_from_answer(project):
    agent, _, ui = make(project, ["<think>secret plan</think>Answer."])
    agent.turn("hi")
    assert ui.final == "Answer." and "secret plan" not in agent.messages[-1]["content"]


def test_cancel_rolls_back_conversation(project):
    agent, client, ui = make(project, [[call("read_file", {"path": "a.py"})], "never"])
    ui.on_tool = lambda *a: agent.cancel()
    agent.turn("first")
    assert agent.messages == [{"role": "system", "content": "system"}]
    assert any("cancelled" in w for w in ui.warnings)
    # the next request still works
    client.script = ["second answer"]
    agent.turn("second")
    assert ui.final == "second answer"
    log = agent.session.log_path.read_text(encoding="utf-8")
    assert '"type": "cancelled"' in log


def test_context_guard_trims_old_tool_outputs(project):
    agent, *_ = make(project, ["ok"])
    agent.cfg["model"].update(context=4000, max_tokens=500)
    agent.messages += [{"role": "tool", "tool_call_id": str(i), "content": "x" * 4000} for i in range(6)]
    agent.messages += [{"role": "user", "content": "hi"}] * 6
    agent._guard_context()
    assert agent.messages[1]["content"] == TRIMMED
    assert agent.estimated_tokens() < 0.8 * 4000


def test_context_guard_auto_clears_and_retrieves_history_when_still_full(project):
    agent, *_ = make(project, ["ok"])
    agent.cfg["model"].update(context=2000, max_tokens=400)
    # Seed session log with prior user request and assistant reply
    prior_user = {"role": "user", "content": "fix the parser edge case"}
    prior_asst = {"role": "assistant", "content": "Fixed parser.py to handle empty lists."}
    agent.session.log(prior_user)
    agent.session.log(prior_asst)
    # Fill messages with bulky assistant/user turns (not trimmable tool outputs) past 80% of 1600
    for i in range(6):
        agent.messages.append({"role": "user", "content": f"step {i} " + ("word " * 220)})
        agent.messages.append({"role": "assistant", "content": f"done {i} " + ("word " * 220)})

    before_tokens = agent.estimated_tokens()
    agent._guard_context(current_request="now run tests")
    after_tokens = agent.estimated_tokens()

    assert after_tokens < before_tokens
    assert after_tokens < 1600
    assert any("Restored session history" in m.get("content", "") for m in agent.messages)
    assert any("fix the parser edge case" in m.get("content", "") for m in agent.messages)
    assert agent.messages[-1] == {"role": "user", "content": "now run tests"}
    log = agent.session.log_path.read_text(encoding="utf-8")
    assert '"type": "auto_clear"' in log


def test_model_error_does_not_crash(project):
    agent, client, ui = make(project, [])

    def boom(**kw):
        raise ConnectionError("server gone")
    client.chat.completions.create = boom
    agent.turn("hi")
    assert agent.messages == [{"role": "system", "content": "system"}]
