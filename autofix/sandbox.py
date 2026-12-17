from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

BASE_DOCKERFILE = Path(__file__).resolve().parent.parent / "sandbox" / "Dockerfile"
MAX_OUTPUT_CHARS = 4000


@dataclass
class SandboxEvent:
    step: str
    status: str  # "pass" | "fail" | "error"
    exit_code: int
    duration_s: float
    output_tail: str

    def to_json(self) -> str:
        return json.dumps(asdict(self))


def _clean_host_env() -> dict[str, str]:
    """Minimal host env for the docker CLI itself — no tokens or API keys."""
    keep = ("PATH", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP", "DOCKER_HOST")
    return {k: v for k, v in os.environ.items() if k in keep}


def build_image(repo_dir: Path, tag: str = "autofix-sandbox:latest", timeout: int = 300) -> SandboxEvent:
    """Phase 1 (network on, no secrets): build sandbox image with repo dependencies."""
    repo_dir = Path(repo_dir).resolve()
    t0 = time.monotonic()
    has_reqs = (repo_dir / "requirements.txt").is_file()
    has_pyproject = (repo_dir / "pyproject.toml").is_file()

    if not has_reqs and not has_pyproject:
        proc = subprocess.run(
            ["docker", "build", "-t", tag, "-f", str(BASE_DOCKERFILE), str(BASE_DOCKERFILE.parent)],
            capture_output=True, text=True, env=_clean_host_env(), timeout=timeout,
        )
        out = (proc.stdout + "\n" + proc.stderr)[-MAX_OUTPUT_CHARS:].strip()
        return SandboxEvent("build", "pass" if proc.returncode == 0 else "fail", proc.returncode, round(time.monotonic() - t0, 2), out)

    lines = [
        "FROM python:3.11-slim",
        "RUN pip install --no-cache-dir pytest ruff && useradd -m -u 10001 sandbox",
        "WORKDIR /workspace",
    ]
    if has_reqs:
        lines += ["COPY requirements.txt /tmp/requirements.txt", "RUN pip install --no-cache-dir -r /tmp/requirements.txt"]
    if has_pyproject:
        lines += ["COPY pyproject.toml /workspace/pyproject.toml", "RUN pip install --no-cache-dir . || true"]
    lines.append("USER sandbox")

    with tempfile.TemporaryDirectory() as tmp:
        df = Path(tmp) / "Dockerfile"
        df.write_text("\n".join(lines) + "\n", encoding="utf-8")
        proc = subprocess.run(
            ["docker", "build", "-t", tag, "-f", str(df), str(repo_dir)],
            capture_output=True, text=True, env=_clean_host_env(), timeout=timeout,
        )
    out = (proc.stdout + "\n" + proc.stderr)[-MAX_OUTPUT_CHARS:].strip()
    return SandboxEvent("build", "pass" if proc.returncode == 0 else "fail", proc.returncode, round(time.monotonic() - t0, 2), out)


def build_docker_run_cmd(repo_dir: Path, cmd: str, tag: str = "autofix-sandbox:latest") -> list[str]:
    """Phase 2 command: --network=none, dropped caps, read-only root & repo, scrubbed env."""
    mount = f"{Path(repo_dir).resolve()}:/workspace:ro"
    return [
        "docker", "run", "--rm",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m",
        "--memory=2g",
        "--cpus=2",
        "-v", mount,
        "-e", "HOME=/tmp",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-e", "RUFF_CACHE_DIR=/tmp/.ruff_cache",
        "-e", "PYTEST_ADDOPTS=-o cache_dir=/tmp/.pytest_cache",
        tag,
        "sh", "-c", cmd,
    ]


def run_in_sandbox(
    repo_dir: Path,
    cmd: str,
    step: str = "exec",
    tag: str = "autofix-sandbox:latest",
    timeout: int = 120,
) -> SandboxEvent:
    """Execute a command inside the isolated sandbox container."""
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            build_docker_run_cmd(repo_dir, cmd, tag),
            capture_output=True, text=True, env=_clean_host_env(), timeout=timeout,
        )
        out = (proc.stdout + "\n" + proc.stderr)[-MAX_OUTPUT_CHARS:].strip()
        status = "pass" if proc.returncode == 0 else "fail"
        return SandboxEvent(step, status, proc.returncode, round(time.monotonic() - t0, 2), out)
    except subprocess.TimeoutExpired:
        return SandboxEvent(step, "error", 124, round(time.monotonic() - t0, 2), f"Timed out after {timeout}s")


def verify_repo(
    repo_dir: Path,
    test_cmd: str = "pytest -q",
    lint_cmd: str = "ruff check .",
    tag: str = "autofix-sandbox:latest",
) -> list[SandboxEvent]:
    """Run lint then tests inside the sandbox; stop early if lint fails."""
    events: list[SandboxEvent] = []
    if lint_cmd:
        ev = run_in_sandbox(repo_dir, lint_cmd, step="lint", tag=tag)
        events.append(ev)
        if ev.status != "pass":
            return events
    if test_cmd:
        events.append(run_in_sandbox(repo_dir, test_cmd, step="test", tag=tag))
    return events
