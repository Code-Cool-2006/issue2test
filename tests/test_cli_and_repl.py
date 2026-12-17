"""CLI, server autostart, piped/plain mode, and slash command tests."""

from __future__ import annotations

import copy
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from autofix.agent import Agent
from autofix.cli import cmd_init
from autofix.config import DEFAULTS, find_project_root, load_config
from autofix.policy import Policy
from autofix.prompt import build_system_prompt
from autofix.repl import Repl
from autofix.session import Session
from autofix.tools import Toolbox
from autofix.ui import UI

ROOT = Path(__file__).resolve().parent.parent
DEV = ROOT / "dev"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_init_and_find_project_root(tmp_path):
    ui = UI(interactive=False)
    assert cmd_init(tmp_path, ui) == 0
    assert (tmp_path / ".autofix" / "AUTOFIX.md").is_file()
    assert (tmp_path / ".autofix" / "config.toml").is_file()
    assert (tmp_path / ".autofix" / "docs" / "README.md").is_file()
    assert (tmp_path / "autofix.bat").is_file()
    gi = (tmp_path / ".gitignore").read_text(encoding="utf-8")
    for entry in (".autofix/sessions/", ".autofix/backups/", ".autofix/reports/", ".autofix/server.log"):
        assert entry in gi

    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    assert find_project_root(sub) == (tmp_path.resolve(), True)
    cfg = load_config(tmp_path)
    assert cfg["server"]["autostart"] is True


def test_autostart_and_piped_plain_flow(tmp_path):
    demo = tmp_path / "demo"
    shutil.copytree(DEV / "demo_project", demo)
    cmd_init(demo, UI(interactive=False))

    port = _free_port()
    py = Path(sys.executable).as_posix()
    srv_script = (DEV / "fake_model_server.py").as_posix()
    launch = f'"{py}" "{srv_script}" {port}'
    cfg_text = f"""
[model]
base_url = "http://127.0.0.1:{port}/v1"
name = "qwen3-4b"

[server]
autostart = true
windows = '{launch}'
macos = '{launch}'
linux = '{launch}'
startup_timeout_sec = 20
stop_on_exit = true
"""
    (demo / ".autofix" / "config.toml").write_text(cfg_text.strip() + "\n", encoding="utf-8")

    stdin_script = "\n".join([
        "fix the empty password bug",
        "y",
        "y",
        "/diff",
        "/undo",
        "/undo",
        "/exit",
        "",
    ])
    res = subprocess.run(
        [sys.executable, "-m", "autofix", "--plain"],
        cwd=demo,
        input=stdin_script,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert res.returncode == 0, res.stdout + "\n" + res.stderr
    assert "launching in background" in res.stdout
    assert "using 'fake-qwen'" in res.stdout
    assert "Fixed:" in res.stdout
    assert "changes this session" in res.stdout
    assert "removed new file tests/test_auth_password.py" in res.stdout
    assert "restored app/auth.py" in res.stdout
    assert "Password is required" not in (demo / "app" / "auth.py").read_text(encoding="utf-8")
    assert not (demo / "tests" / "test_auth_password.py").exists()


@pytest.mark.skipif(not shutil.which("git"), reason="git not installed")
def test_commit_stages_only_session_files(tmp_path):
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.name", "Tester"], cwd=tmp_path, check=True)
    (tmp_path / "tracked.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("y = 1\n", encoding="utf-8")
    subprocess.run(["git", "-c", "safe.directory=*", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    # Unrelated dirty file that must NOT be committed by /commit
    (tmp_path / "other.py").write_text("y = 2\n", encoding="utf-8")

    answers = ["y", "y"]

    class ConfirmUI(UI):
        def confirm(self, question):
            return (answers.pop(0) == "y", "")

    cfg = copy.deepcopy(DEFAULTS)
    ui = ConfirmUI(interactive=False)
    policy = Policy(tmp_path, cfg)
    session = Session(tmp_path)
    tb = Toolbox(tmp_path, cfg, policy, session, ui)
    dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
    agent = Agent(dummy_client, cfg, tb, session, ui, build_system_prompt(tmp_path, cfg, policy.mode))
    repl = Repl(agent, policy, session, cfg, ui)

    assert tb.run("edit_file", {"path": "tracked.py", "old": "x = 1", "new": "x = 99"}).startswith("OK")
    repl.slash('/commit "update tracked"')

    committed = subprocess.run(
        ["git", "-c", "safe.directory=*", "show", "--name-only", "--pretty=format:", "HEAD"],
        cwd=tmp_path, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    assert committed == ["tracked.py"]
    status = subprocess.run(["git", "-c", "safe.directory=*", "status", "--porcelain"], cwd=tmp_path, capture_output=True, text=True).stdout
    assert "other.py" in status
