"""Tests for multi-agent Markdown reports, consolidated PR documentation, and GitHub CLI (`gh`) PR creation."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from autofix.agent import Agent
from autofix.cli import cmd_init
from autofix.config import DEFAULTS
from autofix.github_pr import create_pull_request, write_pr_documentation
from autofix.policy import Policy
from autofix.prompt import build_system_prompt
from autofix.repl import Repl
from autofix.reports import AGENT_FILES, PIPELINE_STAGES
from autofix.session import Session
from autofix.tools import Toolbox
from autofix.ui import UI


class AutoApproveUI(UI):
    def __init__(self, answers=("y", "y", "y")):
        super().__init__(interactive=False)
        self._answers = list(answers)
        self.shown_md: list[tuple[str, str]] = []

    def confirm(self, question: str):
        ans = self._answers.pop(0) if self._answers else "y"
        return (ans == "y", "" if ans in ("y", "n") else ans)

    def show_markdown(self, title: str, content: str) -> None:
        self.shown_md.append((title, content))


def test_bat_file_created_only_inside_project_folder(tmp_path):
    outer = tmp_path / "workspace"
    proj = outer / "my_app"
    proj.mkdir(parents=True)

    cmd_init(proj, UI(interactive=False))

    bat = proj / "autofix.bat"
    assert bat.is_file()
    bat_text = bat.read_text(encoding="utf-8")
    assert 'cd /d "%~dp0"' in bat_text
    assert "-m autofix %*" in bat_text
    # No .bat file leaked into parent/outer folders
    assert not list(outer.glob("*.bat"))
    assert not list(tmp_path.glob("*.bat"))


def test_agent_md_reports_and_pr_markdown_include_all_agents_and_changed_lines(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "auth.py").write_text(
        "def validate(user, pwd):\n    if not user:\n        return False\n    return True\n",
        encoding="utf-8",
    )

    cfg = copy.deepcopy(DEFAULTS)
    ui = AutoApproveUI(["y", "y"])
    policy = Policy(tmp_path, cfg)
    session = Session(tmp_path, meta={"model": "qwen3-4b", "base_url": "http://127.0.0.1:8080/v1"})
    tb = Toolbox(tmp_path, cfg, policy, session, ui)

    session.reports.record_intake("reject empty passwords", policy.mode, False, [])
    assert "validate" in tb.run("read_file", {"path": "app/auth.py"})
    assert tb.run(
        "edit_file",
        {
            "path": "app/auth.py",
            "old": "    if not user:\n        return False",
            "new": "    if not user:\n        return False\n    if not pwd:\n        return False",
        },
    ).startswith("OK")
    assert tb.run(
        "write_file",
        {"path": "tests/test_auth.py", "content": "from app.auth import validate\n\ndef test_pwd():\n    assert not validate('u', '')\n"},
    ).startswith("OK")
    assert "exit code 0" in tb.run("run_command", {"cmd": "python -m pytest -q"})

    ok, _ = session.reports.finalize_turn(session, final_answer="Fixed empty password check and added test.")
    assert ok is True

    # Every pipeline stage + PR report produced its own .md file
    created_names = [p.name for _, p in session.reports.list_md_files()]
    for fname in AGENT_FILES.values():
        assert fname in created_names

    doc_path, title = write_pr_documentation(tmp_path, session, title="Fix blank password validation")
    assert doc_path.is_file()
    pr_md = doc_path.read_text(encoding="utf-8")

    # 1) Contains all files changed AND exact code lines changed with line numbers
    assert "# Fix blank password validation" in pr_md
    assert "| `app/auth.py` | modified |" in pr_md
    assert "| `tests/test_auth.py` | created |" in pr_md
    assert "+ L   4:     if not pwd:" in pr_md
    assert "+ L   5:         return False" in pr_md
    assert "+ L   1: from app.auth import validate" in pr_md

    # 2) Contains all .md files created by the other agents (both index and embedded contents)
    for stage in PIPELINE_STAGES:
        fname = AGENT_FILES[stage]
        assert fname in pr_md, f"missing {fname} in PR markdown"
        assert f"### {stage} Agent (`{fname}`)" in pr_md


@pytest.mark.skipif(not shutil.which("git"), reason="git not installed")
def test_github_cli_pr_creation_end_to_end(tmp_path):
    remote = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    repo.mkdir()

    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.name", "Dev"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "remote", "add", "origin", str(remote)], cwd=repo, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "remote.origin.receivepack", "git -c safe.directory=* receive-pack"], cwd=repo, check=True)

    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "unrelated.txt").write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "-c", "safe.directory=*", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "-c", "safe.directory=*", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)

    # Dirty unrelated file that must NOT be included in the PR commit
    (repo / "unrelated.txt").write_text("dirty-local-work\n", encoding="utf-8")

    # Create a fake `gh` CLI executable that logs arguments and verifies `--body-file`
    gh_log = tmp_path / "gh_invocations.json"
    gh_py = tmp_path / "fake_gh.py"
    gh_py.write_text(
        f"""import json, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ["auth", "status"]:
    print("Logged in to github.com as tester")
    sys.exit(0)
if args[:2] == ["pr", "create"]:
    idx = args.index("--body-file")
    body = Path(args[idx + 1]).read_text(encoding="utf-8")
    Path({str(gh_log)!r}).write_text(json.dumps({{"args": args, "body": body}}), encoding="utf-8")
    print("https://github.com/example/repo/pull/42")
    sys.exit(0)
sys.exit(1)
""",
        encoding="utf-8",
    )
    if os.name == "nt":
        gh_cmd = tmp_path / "fake_gh.cmd"
        gh_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{gh_py}" %*\r\n', encoding="utf-8")
    else:
        gh_cmd = tmp_path / "fake_gh.sh"
        gh_cmd.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{gh_py}" "$@"\n', encoding="utf-8")
        gh_cmd.chmod(0o755)

    cfg = copy.deepcopy(DEFAULTS)
    ui = AutoApproveUI(["y", "y"])
    policy = Policy(repo, cfg)
    session = Session(repo, meta={"model": "qwen3-4b", "base_url": "http://127.0.0.1:8080/v1"})
    tb = Toolbox(repo, cfg, policy, session, ui)
    dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
    agent = Agent(dummy_client, cfg, tb, session, ui, build_system_prompt(repo, cfg, policy.mode))
    repl = Repl(agent, policy, session, cfg, ui)

    session.reports.record_intake("fix add() subtraction bug", policy.mode, False, [])
    tb.run("read_file", {"path": "calc.py"})
    assert tb.run("edit_file", {"path": "calc.py", "old": "return a - b", "new": "return a + b"}).startswith("OK")
    session.reports.finalize_turn(session, final_answer="Fixed add().")

    # Test `/md` viewer command
    repl.slash("/md critic")
    assert ui.shown_md and "Python AST syntax valid" in ui.shown_md[-1][1]

    # Run PR creation via `gh`
    res = create_pull_request(repo, session, ui, rest='"Fix add() arithmetic bug" --base main', gh_bin=str(gh_cmd))
    assert res["ok"] is True
    assert res["url"] == "https://github.com/example/repo/pull/42"
    assert res["branch"].startswith("autofix/fix-add-arithmetic-bug-")

    # Verify committed files in HEAD: calc.py + .autofix/docs/pr-<id>.md ONLY (not unrelated.txt!)
    committed = subprocess.run(
        ["git", "-c", "safe.directory=*", "show", "--name-only", "--pretty=format:", "HEAD"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    assert sorted(committed) == sorted(["calc.py", res["doc"]])

    recorded = json.loads(gh_log.read_text(encoding="utf-8"))
    assert "--base" in recorded["args"] and "main" in recorded["args"]
    assert "+ L   2:     return a + b" in recorded["body"]
    assert "01-intake.md" in recorded["body"] and "09-validator.md" in recorded["body"]

    # Verify every background git/gh step was surfaced and logged
    events = [json.loads(l) for l in session.log_path.read_text(encoding="utf-8").splitlines()]
    git_cmds = [e["cmd"] for e in events if e.get("type") == "git_step"]
    assert any(c.startswith("git checkout -b autofix/") for c in git_cmds)
    assert any(c.startswith("git add -A -- calc.py") for c in git_cmds)
    assert any(c.startswith('git commit -m "Fix add() arithmetic bug"') for c in git_cmds)
    assert any(c.startswith("git push -u origin autofix/") for c in git_cmds)
    assert any("pr create --title" in c for c in git_cmds)


def test_agent_calls_create_pr_tool_on_its_own(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    remote = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    repo.mkdir()

    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.name", "Dev"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "remote", "add", "origin", str(remote)], cwd=repo, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "remote.origin.receivepack", "git -c safe.directory=* receive-pack"], cwd=repo, check=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-c", "safe.directory=*", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "-c", "safe.directory=*", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)

    gh_py = tmp_path / "fake_gh.py"
    gh_py.write_text(
        "import sys\n"
        "if sys.argv[1:3] == ['auth', 'status']: sys.exit(0)\n"
        "if sys.argv[1:3] == ['pr', 'create']:\n"
        "    print('https://github.com/example/repo/pull/99'); sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        gh_cmd = tmp_path / "gh.cmd"
        gh_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{gh_py}" %*\r\n', encoding="utf-8")
    else:
        gh_cmd = tmp_path / "gh"
        gh_cmd.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{gh_py}" "$@"\n', encoding="utf-8")
        gh_cmd.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))

    def call(name, args):
        return SimpleNamespace(id=f"c_{name}", function=SimpleNamespace(name=name, arguments=json.dumps(args)))

    script = [
        [call("edit_file", {"path": "app.py", "old": "x = 1", "new": "x = 2"})],
        [call("create_pr", {"title": "Update x to 2", "base": "main"})],
        "Opened PR #99 with full documentation.",
    ]

    class ScriptClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **k: SimpleNamespace(
                choices=[SimpleNamespace(message=(
                    SimpleNamespace(content=item, tool_calls=None) if isinstance(item := script.pop(0), str)
                    else SimpleNamespace(content=None, tool_calls=item)
                ))], usage=None)))

    cfg = copy.deepcopy(DEFAULTS)
    cfg["permissions"]["mode"] = "auto"
    ui = AutoApproveUI([])
    policy = Policy(repo, cfg)
    session = Session(repo, meta={"model": "qwen3-4b", "base_url": "http://127.0.0.1:8080/v1"})
    tb = Toolbox(repo, cfg, policy, session, ui)
    agent = Agent(ScriptClient(), cfg, tb, session, ui, build_system_prompt(repo, cfg, policy.mode))

    agent.turn("update x to 2 and open a PR")
    tool_msgs = [m["content"] for m in agent.messages if m["role"] == "tool"]
    assert any("PR created at https://github.com/example/repo/pull/99" in m for m in tool_msgs)
    assert "create_pr(" in build_system_prompt(repo, cfg, policy.mode)


def test_pr_picks_up_existing_uncommitted_git_changes_without_session_edits(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    remote = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    repo.mkdir()

    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.name", "Dev"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "remote", "add", "origin", str(remote)], cwd=repo, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "remote.origin.receivepack", "git -c safe.directory=* receive-pack"], cwd=repo, check=True)
    (repo / "feature.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "-c", "safe.directory=*", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "-c", "safe.directory=*", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)

    # Pre-existing uncommitted changes made outside the current autofix session
    (repo / "feature.py").write_text("def greet(name='world'):\n    return f'hi {name}'\n", encoding="utf-8")
    (repo / "notes.md").write_text("# Notes\n", encoding="utf-8")

    gh_py = tmp_path / "fake_gh.py"
    gh_py.write_text(
        "import sys\n"
        "if sys.argv[1:3] == ['auth', 'status']: sys.exit(0)\n"
        "if sys.argv[1:3] == ['pr', 'create']: print('https://github.com/example/repo/pull/101'); sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    gh_cmd = tmp_path / ("fake_gh.cmd" if os.name == "nt" else "fake_gh.sh")
    if os.name == "nt":
        gh_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{gh_py}" %*\r\n', encoding="utf-8")
    else:
        gh_cmd.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{gh_py}" "$@"\n', encoding="utf-8")
        gh_cmd.chmod(0o755)

    cfg = copy.deepcopy(DEFAULTS)
    ui = AutoApproveUI(["y"])
    policy = Policy(repo, cfg)
    session = Session(repo, meta={"model": "qwen3-4b", "base_url": "http://127.0.0.1:8080/v1"})
    res = create_pull_request(repo, session, ui, rest='"Ship pre-existing git changes"', gh_bin=str(gh_cmd))
    assert res["ok"] is True
    assert res["url"] == "https://github.com/example/repo/pull/101"
    pr_md = (repo / res["doc"]).read_text(encoding="utf-8")
    assert "| `feature.py` | modified |" in pr_md
    assert "| `notes.md` | created |" in pr_md
    assert "+ L   1: def greet(name='world'):" in pr_md
