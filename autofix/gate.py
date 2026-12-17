from __future__ import annotations

import json
from pathlib import Path, PurePosixPath

FORBIDDEN_PREFIXES = (".github/", ".git/", ".gitlab/")
FORBIDDEN_EXACT = {"CODEOWNERS", ".env", ".env.local"}
MAX_FILES = 10
MAX_DIFF_LINES = 300
REQUIRED_RESULT_KEYS = {"status", "summary", "test_cmd", "files"}
VALID_STATUSES = {"fixed", "needs_clarification", "failed"}


def is_forbidden_path(rel_path: str) -> bool:
    norm = PurePosixPath(rel_path.replace("\\", "/").lstrip("./")).as_posix()
    if norm in FORBIDDEN_EXACT or norm.endswith("/CODEOWNERS"):
        return True
    return any(norm == p.rstrip("/") or norm.startswith(p) for p in FORBIDDEN_PREFIXES)


def check_patch(diff_text: str, max_files: int = MAX_FILES, max_lines: int = MAX_DIFF_LINES) -> list[str]:
    """Return a list of policy violations for a unified diff (empty = pass)."""
    violations: list[str] = []
    if not diff_text.strip():
        return ["Empty patch"]

    files: list[str] = []
    changed_lines = 0
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            files.append(line[6:])
        elif line.startswith("--- a/"):
            continue
        elif line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
            changed_lines += 1

    for f in files:
        if is_forbidden_path(f):
            violations.append(f"Forbidden path touched: {f}")
    if len(files) > max_files:
        violations.append(f"Too many files changed: {len(files)} > {max_files}")
    if changed_lines > max_lines:
        violations.append(f"Diff too large: {changed_lines} lines > {max_lines}")
    return violations


def check_result_json(path: Path) -> list[str]:
    """Validate result.json schema and forbidden file paths."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"Invalid result.json: {exc}"]

    if not isinstance(data, dict):
        return ["result.json must be a JSON object"]
    missing = REQUIRED_RESULT_KEYS - data.keys()
    if missing:
        return [f"Missing keys in result.json: {sorted(missing)}"]
    if data["status"] not in VALID_STATUSES:
        return [f"Invalid status: {data['status']}"]
    if not isinstance(data["files"], list):
        return ["result.json 'files' must be a list"]

    return [f"Forbidden path in result.json: {f}" for f in data["files"] if is_forbidden_path(str(f))]
