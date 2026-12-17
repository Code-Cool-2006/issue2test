"""Tests for the zero-dependency project graph mapper (`autofix.graph`)."""

from __future__ import annotations

import copy
from types import SimpleNamespace

from autofix.agent import Agent
from autofix.config import DEFAULTS
from autofix.graph import build_project_graph, write_project_graph_doc
from autofix.policy import Policy
from autofix.prompt import build_system_prompt
from autofix.repl import Repl
from autofix.session import Session
from autofix.tools import Toolbox
from autofix.ui import UI


def test_python_and_js_graph_symbols_and_edges(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "core.py").write_text(
        "class Engine:\n    def run(self):\n        pass\n\ndef helper():\n    return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "app" / "main.py").write_text(
        "from .core import Engine, helper\n\ndef start():\n    return Engine()\n",
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "utils.js").write_text(
        "function formatTime(s) { return s; }\nconst cleanText = (t) => t.trim();\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "index.js").write_text(
        "const { formatTime } = require('./utils.js');\nfunction init() { return formatTime(1); }\n",
        encoding="utf-8",
    )
    # Must be excluded by graph scanner
    (tmp_path / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "index.js").write_text("function ignoreMe() {}\n", encoding="utf-8")

    policy = Policy(tmp_path, copy.deepcopy(DEFAULTS))
    g = build_project_graph(tmp_path, policy=policy)

    assert g["stats"]["modules"] == 5  # __init__.py, core.py, main.py, utils.js, index.js
    assert ("app/main.py", "app/core.py") in g["edges"]
    assert ("src/index.js", "src/utils.js") in g["edges"]
    assert "Engine[run]" in g["nodes"]["app/core.py"]["symbols"]
    assert "helper()" in g["nodes"]["app/core.py"]["symbols"]
    assert "formatTime()" in g["nodes"]["src/utils.js"]["symbols"]
    assert "cleanText()" in g["nodes"]["src/utils.js"]["symbols"]
    assert ".env" not in g["full_markdown"]
    assert "node_modules" not in g["full_markdown"]


def test_graph_respects_prompt_budget_cap(tmp_path):
    (tmp_path / "pkg").mkdir()
    for i in range(40):
        (tmp_path / "pkg" / f"mod_{i:02d}.py").write_text(
            f"def func_{i}_alpha(): pass\ndef func_{i}_beta(): pass\n", encoding="utf-8"
        )
    g = build_project_graph(tmp_path, max_prompt_chars=600)
    assert len(g["prompt_map"]) <= 720  # 600 cap + final '... more code files' line
    assert "more code files" in g["prompt_map"]


def test_system_prompt_and_slash_graph_command(tmp_path):
    (tmp_path / ".autofix" / "docs").mkdir(parents=True)
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    cfg = copy.deepcopy(DEFAULTS)
    prompt = build_system_prompt(tmp_path, cfg, "ask")
    assert "# Project graph" in prompt
    assert "calc.py" in prompt and "add()" in prompt
    assert (tmp_path / ".autofix" / "docs" / "project-graph.md").is_file()

    class CaptureUI(UI):
        def __init__(self):
            super().__init__(interactive=False)
            self.md = []

        def show_markdown(self, title, content):
            self.md.append((title, content))

    ui = CaptureUI()
    policy = Policy(tmp_path, cfg)
    session = Session(tmp_path)
    tb = Toolbox(tmp_path, cfg, policy, session, ui)
    dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
    agent = Agent(dummy_client, cfg, tb, session, ui, prompt)
    repl = Repl(agent, policy, session, cfg, ui)

    repl.slash("/graph")
    assert ui.md and "calc.py" in ui.md[-1][1] and "add()" in ui.md[-1][1]
