"""Safety rules: path jail, forbidden paths, command allowlist, permission modes, scrubbing."""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

from .config import ALWAYS_FORBIDDEN

MODES = ("ask", "auto", "readonly")

# Shell features that could chain or redirect; such commands are never auto-run.
_SHELL_META = re.compile(r"[;&|<>`\r\n]|\$\(")
# Flags that turn a read-only allowlisted command into one that writes files (ruff --fix, git diff --output).
_WRITE_FLAGS = re.compile(r"(^|\s)(--fix|--output|--unsafe-fixes)\b")

_SECRET_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)", re.I)

_SECRET_TEXT = [
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
]


class PolicyError(Exception):
    """Raised when the model asks for something the rules do not allow."""


class Policy:
    def __init__(self, root: Path, cfg: dict):
        self.root = root.resolve()
        perms = cfg["permissions"]
        self.mode = perms.get("mode", "ask")
        if self.mode not in MODES:
            self.mode = "ask"
        self.allowed_commands = [c.split() for c in perms.get("allowed_commands", [])]
        self.forbidden = list(ALWAYS_FORBIDDEN) + list(perms.get("forbidden_paths", []))

    # ---- paths ----------------------------------------------------------
    def resolve(self, path: str) -> Path:
        if not path or not isinstance(path, str):
            raise PolicyError("path is required")
        if "\x00" in path or (os.name == "nt" and ":" in Path(path).as_posix()[2:]):
            raise PolicyError(f"'{path}' is not a valid project path")  # NUL / NTFS streams like .env::$DATA
        p = Path(path)
        full = (p if p.is_absolute() else self.root / p).resolve()
        if full != self.root and not full.is_relative_to(self.root):
            raise PolicyError(f"'{path}' is outside the project folder")
        return full

    def rel(self, full: Path) -> str:
        r = full.resolve().relative_to(self.root).as_posix()
        return r or "."

    def is_forbidden(self, rel: str) -> bool:
        # Compare case-insensitively and without trailing dots/spaces: on Windows and macOS `.ENV` or
        # `.env.` open the same file as `.env`.
        rel = "/".join(part.rstrip(" .") or part for part in rel.lower().split("/"))
        name = rel.rsplit("/", 1)[-1]
        for pat in (p.lower() for p in self.forbidden):
            if pat.endswith("/**"):
                prefix = pat[:-3]
                if rel == prefix or rel.startswith(prefix + "/"):
                    return True
            elif fnmatch.fnmatchcase(rel, pat) or ("/" not in pat and fnmatch.fnmatchcase(name, pat)):
                return True
        return False

    def check_read(self, path: str) -> Path:
        full = self.resolve(path)
        rel = self.rel(full)
        if self.is_forbidden(rel):
            raise PolicyError(f"'{rel}' is a protected file and cannot be read")
        return full

    def check_write(self, path: str) -> Path:
        if self.mode == "readonly":
            raise PolicyError("read-only mode: file changes are switched off (/mode ask to allow)")
        full = self.resolve(path)
        rel = self.rel(full)
        if self.is_forbidden(rel):
            raise PolicyError(f"'{rel}' is protected and cannot be changed")
        return full

    @property
    def writes_need_confirm(self) -> bool:
        return self.mode == "ask"

    # ---- commands -------------------------------------------------------
    def command_decision(self, cmd: str) -> str:
        """'allow' (run now), 'ask' (needs a yes from the user) or 'deny'."""
        cmd = (cmd or "").strip()
        if not cmd:
            return "deny"
        allowlisted = False
        if not _SHELL_META.search(cmd) and not _WRITE_FLAGS.search(cmd):
            tokens = cmd.split()
            allowlisted = any(tokens[: len(a)] == a for a in self.allowed_commands if a)
        if allowlisted:
            return "allow"
        return "deny" if self.mode == "readonly" else "ask"

    @staticmethod
    def scrubbed_env() -> dict:
        return {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}

    @staticmethod
    def scrub(text: str) -> str:
        for pat in _SECRET_TEXT:
            text = pat.sub("[REDACTED]", text)
        return text
