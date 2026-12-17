"""Drives the full-screen UI headless (Textual run_test) against the fake model server."""

import asyncio
import copy
import importlib.util
import json
import shutil
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("textual")

from autofix.agent import Agent, make_client  # noqa: E402
from autofix.config import DEFAULTS  # noqa: E402
from autofix.policy import Policy  # noqa: E402
from autofix.prompt import build_system_prompt  # noqa: E402
from autofix.reports import AGENT_FILES, PIPELINE_STAGES  # noqa: E402
from autofix.repl import Repl  # noqa: E402
from autofix.session import Session  # noqa: E402
from autofix.tools import Toolbox  # noqa: E402
from autofix.tui import AutofixApp  # noqa: E402
from autofix.ui import UI  # noqa: E402

DEV = Path(__file__).resolve().parent.parent / "dev"
spec = importlib.util.spec_from_file_location("fake_model_server", DEV / "fake_model_server.py")
fake = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fake)


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), fake.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()


def make_app(tmp_path, server_url, mode="ask"):
    root = tmp_path / "demo"
    shutil.copytree(DEV / "demo_project", root)
    cfg = copy.deepcopy(DEFAULTS)
    cfg["model"].update(base_url=server_url, name=fake.MODEL)
    cfg["permissions"]["mode"] = mode
    ui = UI(interactive=False)
    policy = Policy(root, cfg)
    session = Session(root)
    tb = Toolbox(root, cfg, policy, session, ui)
    agent = Agent(make_client(cfg), cfg, tb, session, ui, build_system_prompt(root, cfg, policy.mode))
    app = AutofixApp(agent=agent, repl=Repl(agent, policy, session, cfg, ui), policy=policy, session=session,
                     cfg=cfg, root=root, version="test", startup=[])
    return app, root


async def _wait(cond, seconds=20):
    for _ in range(seconds * 20):
        if cond():
            return
        await asyncio.sleep(0.05)
    raise TimeoutError


def log_text(app) -> str:
    return "\n".join("".join(seg.text for seg in line) for line in app.log_widget.lines)


async def submit(app, pilot, text):
    app.query_one("#input").value = text
    await pilot.press("enter")


def test_full_flow_diff_and_double_undo(tmp_path, server):
    app, root = make_app(tmp_path, server)
    original = (root / "app" / "auth.py").read_bytes()

    async def run():
        async with app.run_test(size=(120, 40)) as pilot:
            await submit(app, pilot, "fix the empty password bug")
            for expected in ("apply? ❯", "create? ❯"):  # approve the edit, then the new test file
                await _wait(lambda: app.pending_answer is not None)
                assert str(app.query_one("#prompt-label").render()) == expected
                await submit(app, pilot, "y")
            await _wait(lambda: not app.busy)
            # Every stage in the full 9-stage timeline finishes completed
            for st in PIPELINE_STAGES:
                assert app.stage_state[st] == "done", f"{st} was {app.stage_state[st]}"
            assert app.budget["turn"] == 6
            assert "Password is required" in (root / "app" / "auth.py").read_text()
            assert (root / "tests" / "test_auth_password.py").exists()

            # Right-side AGENT DOCS (.md) list contains all 9 generated .md reports and opens on select
            docs_list = app.query_one("#agent-docs")
            assert docs_list.option_count == len(AGENT_FILES)
            docs_list.focus()
            docs_list.highlighted = 4  # 05-critic.md
            await pilot.press("enter")
            await pilot.pause(0.1)

            text = log_text(app)
            assert "Critic Agent Report" in text
            assert "DENIED: '.env' is a protected file" in text  # the nosy read in the script
            assert "python -m pytest -q → exit code 0" in text
            assert "Fixed:" in text and "<think>" not in text

            await submit(app, pilot, "/diff")
            await _wait(lambda: not app.busy)
            text = log_text(app)
            assert "+    if not password or not password.strip():" in text
            assert "+def test_empty_password_rejected():" in text

            for _ in range(2):
                await submit(app, pilot, "/undo")
                await _wait(lambda: not app.busy)
            assert (root / "app" / "auth.py").read_bytes() == original
            assert not (root / "tests" / "test_auth_password.py").exists()

    asyncio.run(run())


def test_git_status_panel_in_tui(tmp_path, server):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    app, root = make_app(tmp_path, server)
    subprocess = __import__("subprocess")
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.name", "Tester"], cwd=root, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

    async def run():
        async with app.run_test(size=(120, 44)) as pilot:
            git_text = str(app.query_one("#git-status").render())
            assert "main" in git_text and "clean" in git_text
            assert "Git: main (clean)" in str(app.query_one("#header").render())

            # Edit a file -> sidebar & header update to show dirty count
            await submit(app, pilot, "fix the empty password bug")
            for _ in range(2):
                await _wait(lambda: app.pending_answer is not None)
                await submit(app, pilot, "y")
            await _wait(lambda: not app.busy)
            git_text = str(app.query_one("#git-status").render())
            assert "Branch:  main" in git_text
            assert "mod" in git_text and "new" in git_text
            assert "Tracked: 7 files" in git_text
            assert "Git: main (" in str(app.query_one("#header").render()) and "changed)" in str(app.query_one("#header").render())

    asyncio.run(run())


def test_feedback_instead_of_yes_rejects_and_is_logged(tmp_path, server):
    app, root = make_app(tmp_path, server)
    original = (root / "app" / "auth.py").read_bytes()

    async def run():
        async with app.run_test(size=(120, 40)) as pilot:
            await submit(app, pilot, "fix the empty password bug")
            await _wait(lambda: app.pending_answer is not None)
            await submit(app, pilot, "use a constant for the error message")
            await _wait(lambda: not app.busy)
            assert app.stage_state["Approval"] == "failed"
            assert "use a constant for the error message" in " ".join(log_text(app).split())

    asyncio.run(run())


def test_git_status_panel_in_tui(tmp_path, server):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    app, root = make_app(tmp_path, server)
    subprocess = __import__("subprocess")
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.name", "Tester"], cwd=root, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

    async def run():
        async with app.run_test(size=(120, 44)) as pilot:
            git_text = str(app.query_one("#git-status").render())
            assert "main" in git_text and "clean" in git_text
            assert "Git: main (clean)" in str(app.query_one("#header").render())

            # Edit a file -> sidebar & header update to show dirty count
            await submit(app, pilot, "fix the empty password bug")
            for _ in range(2):
                await _wait(lambda: app.pending_answer is not None)
                await submit(app, pilot, "y")
            await _wait(lambda: not app.busy)
            git_text = str(app.query_one("#git-status").render())
            assert "Branch:  main" in git_text
            assert "mod" in git_text and "new" in git_text
            assert "Tracked: 7 files" in git_text
            assert "Git: main (" in str(app.query_one("#header").render()) and "changed)" in str(app.query_one("#header").render())

    asyncio.run(run())
    assert (root / "app" / "auth.py").read_bytes() == original
    events = [json.loads(l) for l in app.session.log_path.read_text(encoding="utf-8").splitlines()]
    decisions = [e for e in events if e["type"] == "decision"]
    assert decisions == [{**decisions[0], "tool": "edit_file", "target": "app/auth.py", "approved": False,
                          "feedback": "use a constant for the error message"}]


def test_escape_cancels_and_next_request_works(tmp_path, server):
    app, root = make_app(tmp_path, server)

    async def run():
        async with app.run_test(size=(120, 40)) as pilot:
            await submit(app, pilot, "slow request please")
            await _wait(lambda: app.busy and app.activity)
            await asyncio.sleep(0.3)
            await pilot.press("escape")
            await _wait(lambda: not app.busy, seconds=5)  # far less than the server's 30 s
            assert len(app.agent.messages) == 1  # rolled back to just the system prompt
            assert "cancelled" in log_text(app)

            await submit(app, pilot, "what is in this project?")
            await _wait(lambda: not app.busy)
            assert "This is the fake model server" in log_text(app)

    asyncio.run(run())


def test_git_status_panel_in_tui(tmp_path, server):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    app, root = make_app(tmp_path, server)
    subprocess = __import__("subprocess")
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.name", "Tester"], cwd=root, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

    async def run():
        async with app.run_test(size=(120, 44)) as pilot:
            git_text = str(app.query_one("#git-status").render())
            assert "main" in git_text and "clean" in git_text
            assert "Git: main (clean)" in str(app.query_one("#header").render())

            # Edit a file -> sidebar & header update to show dirty count
            await submit(app, pilot, "fix the empty password bug")
            for _ in range(2):
                await _wait(lambda: app.pending_answer is not None)
                await submit(app, pilot, "y")
            await _wait(lambda: not app.busy)
            git_text = str(app.query_one("#git-status").render())
            assert "Branch:  main" in git_text
            assert "mod" in git_text and "new" in git_text
            assert "Tracked: 7 files" in git_text
            assert "Git: main (" in str(app.query_one("#header").render()) and "changed)" in str(app.query_one("#header").render())

    asyncio.run(run())


def test_escape_during_question_answers_no(tmp_path, server):
    app, root = make_app(tmp_path, server)

    async def run():
        async with app.run_test(size=(120, 40)) as pilot:
            await submit(app, pilot, "fix the empty password bug")
            await _wait(lambda: app.pending_answer is not None)
            await pilot.press("escape")
            await _wait(lambda: not app.busy)
            assert "Password is required" not in (root / "app" / "auth.py").read_text()
            assert "OK, I did not apply that change." in log_text(app)

    asyncio.run(run())


def test_git_status_panel_in_tui(tmp_path, server):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    app, root = make_app(tmp_path, server)
    subprocess = __import__("subprocess")
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "config", "user.name", "Tester"], cwd=root, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "-c", "safe.directory=*", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

    async def run():
        async with app.run_test(size=(120, 44)) as pilot:
            git_text = str(app.query_one("#git-status").render())
            assert "main" in git_text and "clean" in git_text
            assert "Git: main (clean)" in str(app.query_one("#header").render())

            # Edit a file -> sidebar & header update to show dirty count
            await submit(app, pilot, "fix the empty password bug")
            for _ in range(2):
                await _wait(lambda: app.pending_answer is not None)
                await submit(app, pilot, "y")
            await _wait(lambda: not app.busy)
            git_text = str(app.query_one("#git-status").render())
            assert "Branch:  main" in git_text
            assert "mod" in git_text and "new" in git_text
            assert "Tracked: 7 files" in git_text
            assert "Git: main (" in str(app.query_one("#header").render()) and "changed)" in str(app.query_one("#header").render())

    asyncio.run(run())
