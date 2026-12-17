"""Session log (.autofix/sessions/*.jsonl) and file backups for /undo and /diff."""

from __future__ import annotations

import difflib
import json
import time
from datetime import datetime
from pathlib import Path

from .reports import AgentReportManager


class Session:
    def __init__(self, root: Path, meta: dict | None = None):
        self.root = root
        self.id = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        self.dir = root / ".autofix" / "sessions"
        if (self.dir / f"{self.id}.jsonl").exists():  # two runs in the same second
            self.id += datetime.now().strftime("_%f")
        self.backup_dir = root / ".autofix" / "backups" / self.id
        self.log_path = self.dir / f"{self.id}.jsonl"
        self._edits: list[tuple[str, bytes | None]] = []  # undo stack: (rel path, original or None if created)
        self._first: dict[str, bytes | None] = {}         # original state of each file this session
        self._started = False
        self._meta = meta or {}
        self.reports = AgentReportManager(root, self.id, meta=self._meta)

    # ---- log --------------------------------------------------------------
    def _write(self, record: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        if not self._started:
            self._started = True
            self._write({"type": "meta", "started": self.id, **self._meta})
        record = {"ts": round(time.time(), 3), **record}
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def log(self, message: dict) -> None:
        self._write({"type": "message", "message": message})

    def log_event(self, kind: str, **data) -> None:
        self._write({"type": kind, **data})

    # ---- backups ----------------------------------------------------------
    def record_edit(self, rel: str, original: bytes | None) -> None:
        """Call BEFORE changing a file. `original` is None when the file is new."""
        self._edits.append((rel, original))
        self._first.setdefault(rel, original)
        if original is not None:
            n = len(self._edits)
            dest = self.backup_dir / f"{n:03d}__{rel.replace('/', '__')}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(original)

    def undo(self) -> str | None:
        if not self._edits:
            return None
        rel, original = self._edits.pop()
        path = self.root / rel
        if original is None:
            if path.exists():
                path.unlink()
            action = f"removed new file {rel}"
        else:
            path.write_bytes(original)
            action = f"restored {rel}"
        if not any(r == rel for r, _ in self._edits):
            self._first.pop(rel, None)
        self.log_event("undo", path=rel)
        if self.reports.dir.is_dir():
            self.reports.build_pr_markdown(self)
        return action

    def changed_files(self) -> list[str]:
        return list(self._first.keys())

    def diff(self) -> str:
        chunks = []
        for rel, original in self._first.items():
            path = self.root / rel
            before = (original or b"").decode("utf-8", "replace").splitlines(keepends=True)
            after = path.read_bytes().decode("utf-8", "replace").splitlines(keepends=True) if path.exists() else []
            a = "/dev/null" if original is None else f"a/{rel}"
            b = f"b/{rel}" if path.exists() else "/dev/null"
            chunks.append("".join(difflib.unified_diff(before, after, a, b, n=2)))
        return "\n".join(c for c in chunks if c)

    def stats(self) -> tuple[int, int, int]:
        added = removed = 0
        for line in self.diff().splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                added += 1
            elif line.startswith("-") and not line.startswith("---"):
                removed += 1
        return len(self._first), added, removed

    def retrieve_history_summary(self, max_chars: int = 1600) -> str:
        """Read the current .jsonl session log and build a compact handoff summary for auto-/clear."""
        prompts: list[str] = []
        decisions: list[str] = []
        last_answer = ""
        if self.log_path.is_file():
            for raw in self.log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                kind = rec.get("type")
                if kind == "message":
                    msg = rec.get("message", {})
                    role = msg.get("role")
                    content = (msg.get("content") or "").strip()
                    if role == "user" and content and not content.startswith("[Restored session"):
                        prompts.append(content.splitlines()[0][:140])
                    elif role == "assistant" and content and not msg.get("tool_calls"):
                        last_answer = content.splitlines()[0][:200]
                elif kind == "decision":
                    status = "approved" if rec.get("approved") else "rejected"
                    fb = f" ({rec['feedback']})" if rec.get("feedback") else ""
                    decisions.append(f"{rec.get('tool')} {rec.get('target')}: {status}{fb}")

        files = self.changed_files()
        parts = ["# Restored session history (auto-cleared to free context)"]
        if prompts:
            parts.append("Recent requests:\n" + "\n".join(f"- {p}" for p in prompts[-4:]))
        if files:
            parts.append("Files changed this session: " + ", ".join(files))
        if decisions:
            parts.append("Recent decisions:\n" + "\n".join(f"- {d}" for d in decisions[-5:]))
        if last_answer:
            parts.append(f"Last assistant summary: {last_answer}")
        summary = "\n".join(parts)
        return summary[:max_chars] + ("\n... [truncated]" if len(summary) > max_chars else "")
