"""Find the project root and load .autofix/config.toml on top of defaults."""

from __future__ import annotations

import copy
from pathlib import Path

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

AUTOFIX_DIR = ".autofix"

DEFAULTS: dict = {
    "model": {
        "base_url": "http://127.0.0.1:8080/v1",
        "name": "qwen3-4b",
        "api_key": "local",
        "context": 16384,
        "max_tokens": 4096,
        "temperature": 0.2,
        "timeout_sec": 600,
    },
    "server": {
        "autostart": False,
        "windows": "",
        "macos": "",
        "linux": "",
        "health_url": "",
        "startup_timeout_sec": 180,
        "stop_on_exit": False,
    },
    "project": {
        "test_command": "python -m pytest -q",
    },
    "permissions": {
        "mode": "ask",
        "allowed_commands": [
            "pytest",
            "python -m pytest",
            "python3 -m pytest",
            "py -m pytest",
            "ruff",
            "git status",
            "git diff",
            "git log",
        ],
        "forbidden_paths": [".github/**", ".env", ".env.*", "*.pem", "*.key", "id_rsa*"],
    },
    "limits": {
        "max_turns_per_request": 25,
        "max_file_edit_lines": 300,
        "command_timeout_sec": 120,
        "max_retries": 3,
        "max_tool_output_chars": 8000,
    },
}

# Blocked for the model in every mode, whatever the config says.
ALWAYS_FORBIDDEN = [
    ".git/**",
    ".autofix/config.toml",
    ".autofix/sessions/**",
    ".autofix/backups/**",
    ".autofix/reports/**",
    ".autofix/server.log",
]


def find_project_root(start: Path | None = None) -> tuple[Path, bool]:
    """Walk up from `start` to the nearest folder with .autofix/ (preferred) or .git/.

    Returns (root, has_autofix_dir). Falls back to `start` itself.
    """
    start = (start or Path.cwd()).resolve()
    for folder in [start, *start.parents]:
        if (folder / AUTOFIX_DIR).is_dir():
            return folder, True
    for folder in [start, *start.parents]:
        if (folder / ".git").exists():
            return folder, False
    return start, False


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(root: Path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    path = root / AUTOFIX_DIR / "config.toml"
    if path.is_file():
        cfg = _merge(cfg, tomllib.loads(path.read_text(encoding="utf-8-sig")))
    cfg["_config_path"] = str(path) if path.is_file() else None
    return cfg
