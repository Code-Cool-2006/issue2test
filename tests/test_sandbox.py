from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from autofix.gate import check_patch, check_result_json, is_forbidden_path
from autofix.sandbox import _clean_host_env, build_docker_run_cmd, build_image, run_in_sandbox, verify_repo


def _docker_ready() -> bool:
    proc = subprocess.run(["docker", "info"], capture_output=True)
    return proc.returncode == 0


requires_docker = pytest.mark.skipif(not _docker_ready(), reason="Docker daemon is not running")


# --- Unit tests (no Docker daemon required) ---

def test_docker_cmd_hardening(tmp_path: Path) -> None:
    cmd = build_docker_run_cmd(tmp_path, "pytest -q")
    assert "--network=none" in cmd
    assert "--cap-drop=ALL" in cmd
    assert "--security-opt=no-new-privileges" in cmd
    assert "--read-only" in cmd
    assert f"{tmp_path.resolve()}:/workspace:ro" in cmd


def test_clean_host_env_strips_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("AUTOFIX_API_KEY", "sk_secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk_openai")
    env = _clean_host_env()
    assert "GITHUB_TOKEN" not in env
    assert "AUTOFIX_API_KEY" not in env
    assert "OPENAI_API_KEY" not in env


def test_gate_blocks_forbidden_paths_and_oversized_diffs() -> None:
    assert is_forbidden_path(".github/workflows/ci.yml")
    assert is_forbidden_path("CODEOWNERS")
    assert is_forbidden_path(".env")
    assert not is_forbidden_path("src/app.py")

    evil_diff = "--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n+run: env\n"
    assert any("Forbidden path" in v for v in check_patch(evil_diff))

    big_diff = "--- a/app.py\n+++ b/app.py\n" + "".join(f"+x_{i} = {i}\n" for i in range(305))
    assert any("Diff too large" in v for v in check_patch(big_diff))

    good_diff = "--- a/app.py\n+++ b/app.py\n-return a - b\n+return a + b\n"
    assert check_patch(good_diff) == []


def test_gate_result_json(tmp_path: Path) -> None:
    p = tmp_path / "result.json"
    p.write_text(json.dumps({"status": "fixed", "summary": "ok", "test_cmd": "pytest", "files": ["app.py"]}))
    assert check_result_json(p) == []

    p.write_text(json.dumps({"status": "fixed", "summary": "ok", "test_cmd": "pytest", "files": [".github/x.yml"]}))
    assert check_result_json(p) != []


# --- Live Docker Sandbox tests ---

@requires_docker
def test_sandbox_pass_and_fail(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text("from calc import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n", encoding="utf-8")

    assert build_image(tmp_path, tag="autofix-sandbox:test").status == "pass"
    events = verify_repo(tmp_path, tag="autofix-sandbox:test")
    assert [e.step for e in events] == ["lint", "test"]
    assert all(e.status == "pass" for e in events)

    (tmp_path / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    events = verify_repo(tmp_path, tag="autofix-sandbox:test")
    assert events[-1].step == "test"
    assert events[-1].status == "fail"


@requires_docker
def test_sandbox_blocks_network_secrets_and_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_should_not_leak")
    monkeypatch.setenv("AUTOFIX_API_KEY", "sk_should_not_leak")

    net_ev = run_in_sandbox(
        tmp_path,
        'python -c "import socket; socket.create_connection((\'1.1.1.1\', 80), timeout=2)"',
        step="net_check",
        tag="autofix-sandbox:test",
    )
    assert net_ev.status == "fail"

    env_ev = run_in_sandbox(tmp_path, "env", step="env_check", tag="autofix-sandbox:test")
    assert env_ev.status == "pass"
    assert "ghp_should_not_leak" not in env_ev.output_tail
    assert "sk_should_not_leak" not in env_ev.output_tail

    ro_ev = run_in_sandbox(tmp_path, "touch /workspace/pwned", step="ro_check", tag="autofix-sandbox:test")
    assert ro_ev.status == "fail"
