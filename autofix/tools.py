"""The 8 tools the model can call. Every call goes through Policy first."""

from __future__ import annotations

import difflib
import fnmatch
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .policy import Policy, PolicyError
from .session import Session

if TYPE_CHECKING:  # tools must not depend on the terminal (reused by CI later)
    from .ui import UI

SKIP_DIRS = {
    ".git", ".autofix", "node_modules", "__pycache__", ".venv", "venv", "env", ".tox",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".idea", ".vscode", "dist", "build",
}
MAX_LIST = 200
MAX_READ_LINES = 400
MAX_SEARCH_HITS = 50
MAX_SEARCH_FILE_BYTES = 1_000_000


def _fn(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


_S = {"type": "string"}
_I = {"type": "integer"}

TOOL_SCHEMAS = [
    _fn("list_files", "List project files (respects .gitignore). Use path to narrow to a folder, pattern like '*.py'.",
        {"path": {**_S, "description": "folder, default '.'"}, "pattern": {**_S, "description": "glob, e.g. *.py"}}, []),
    _fn("read_file", "Read a file with line numbers. Max 400 lines per call; use start/end for big files.",
        {"path": _S, "start": {**_I, "description": "first line, default 1"}, "end": {**_I, "description": "last line"}}, ["path"]),
    _fn("search", "Find text in project files. Returns path:line: text. Case-insensitive.",
        {"query": _S, "path": {**_S, "description": "folder to search, default '.'"},
         "regex": {"type": "boolean", "description": "treat query as a regular expression"}}, ["query"]),
    _fn("read_doc", "Read one of the project docs listed in the system prompt.",
        {"name": {**_S, "description": "doc file name, e.g. architecture.md"}}, ["name"]),
    _fn("edit_file", "Replace an exact piece of text in a file. `old` must match the file exactly once "
        "(copy it from read_file without the line numbers, same indentation). Keep edits small.",
        {"path": _S, "old": _S, "new": _S}, ["path", "old", "new"]),
    _fn("write_file", "Create a NEW file. Fails if the file exists (use edit_file for existing files).",
        {"path": _S, "content": _S}, ["path", "content"]),
    _fn("run_command", "Run a shell command in the project folder (tests, linters). Returns exit code and output.",
        {"cmd": _S}, ["cmd"]),
    _fn("git_diff", "Show the uncommitted changes in the project.", {}, []),
    _fn("create_pr", "Generate consolidated PR documentation (.md with all agent reports and changed code lines), "
        "commit session changes, push branch, and open a GitHub Pull Request via `gh`.",
        {"title": {**_S, "description": "PR title"},
         "base": {**_S, "description": "optional base branch, e.g. main"},
         "draft": {"type": "boolean", "description": "open as draft PR"}}, []),
]
TOOL_NAMES = {t["function"]["name"] for t in TOOL_SCHEMAS}


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=10)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        proc.kill()


def run_shell(cmd: str, cwd: Path, env: dict, timeout: float,
              cancel: threading.Event | None = None) -> tuple[int, str, str]:
    """Run `cmd` in a shell. Kills the whole process tree on timeout or cancel.

    Returns (exit code, combined output, problem) where problem is '' or 'timed out ...' / 'cancelled'.
    Output goes to a temp file, so grandchildren holding the pipe open can never hang us.
    """
    kw: dict = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                else {"start_new_session": True})
    problem = ""
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(cmd, shell=True, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, **kw)
        deadline = time.time() + timeout
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                problem = "cancelled"
            elif time.time() > deadline:
                problem = f"timed out after {timeout:g}s"
            if problem:
                _kill_tree(proc)
                break
            time.sleep(0.05)
        proc.wait()
        out.seek(0)
        text = out.read().decode("utf-8", errors="replace")
    return proc.returncode, text, problem


def _gitignore_patterns(root: Path) -> list[str]:
    gi = root / ".gitignore"
    if not gi.is_file():
        return []
    lines = gi.read_text(encoding="utf-8", errors="replace").splitlines()
    return [l.strip().strip("/") for l in lines if l.strip() and not l.strip().startswith(("#", "!"))]


def _ignored(rel: str, patterns: list[str]) -> bool:
    """Small .gitignore matcher for folders that are not git repos (no negation, good enough)."""
    parts = rel.split("/")
    for pat in patterns:
        if "/" in pat:
            if fnmatch.fnmatch(rel, pat) or rel.startswith(pat + "/"):
                return True
        elif any(fnmatch.fnmatch(part, pat) for part in parts):
            return True
    return False


class Toolbox:
    def __init__(self, root: Path, cfg: dict, policy: Policy, session: Session, ui: UI):
        self.root = root
        self.cfg = cfg
        self.policy = policy
        self.session = session
        self.ui = ui
        self.docs_dir = root / ".autofix" / "docs"
        self.cancel_event = threading.Event()  # set by Esc / Ctrl+C; kills a running command

    # ---- dispatch ---------------------------------------------------------
    def run(self, name: str, args: dict) -> str:
        if name not in TOOL_NAMES:
            return f"ERROR: unknown tool '{name}'. Available: {', '.join(sorted(TOOL_NAMES))}"
        try:
            out = getattr(self, f"t_{name}")(**args)
        except PolicyError as e:
            out = f"DENIED: {e}"
        except TypeError as e:
            out = f"ERROR: bad arguments for {name}: {e}"
        except Exception as e:  # keep the session alive whatever happens
            out = f"ERROR: {type(e).__name__}: {e}"
        limit = self.cfg["limits"]["max_tool_output_chars"]
        if len(out) > limit:
            out = out[:limit] + f"\n... [truncated, {len(out) - limit} more chars]"
        scrubbed = self.policy.scrub(out)
        if name in ("list_files", "read_file", "search", "read_doc", "git_diff"):
            self.session.reports.record_locator(name, args, scrubbed)
        elif name == "run_command":
            first = scrubbed.splitlines()[0] if scrubbed else ""
            failed = first.startswith(("ERROR", "DENIED")) or (
                first.startswith("exit code ") and not first.startswith("exit code 0")
            )
            self.session.reports.record_executor(str(args.get("cmd", "")), scrubbed, failed)
        return scrubbed

    # ---- helpers ----------------------------------------------------------
    def _all_files(self) -> list[str]:
        files: list[str] = []
        if (self.root / ".git").exists() and shutil.which("git"):
            try:
                res = subprocess.run(
                    ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                    cwd=self.root, capture_output=True, text=True, timeout=20,
                )
                if res.returncode == 0:
                    files = [f for f in res.stdout.splitlines() if f]
            except Exception:
                files = []
        if not files:
            ignore = _gitignore_patterns(self.root)
            for dirpath, dirnames, filenames in os.walk(self.root):
                base = Path(dirpath).relative_to(self.root).as_posix()
                base = "" if base == "." else base + "/"
                dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not _ignored(base + d, ignore))
                files += [base + f for f in sorted(filenames) if not _ignored(base + f, ignore)]
        return [
            f for f in files
            if not f.startswith(".autofix/") and not self.policy.is_forbidden(f) and (self.root / f).is_file()
        ]

    def _scoped(self, path: str | None, pattern: str | None) -> list[str]:
        files = self._all_files()
        if path and path not in (".", "./", ""):
            base = self.policy.rel(self.policy.resolve(path))
            files = [f for f in files if f == base or f.startswith(base + "/")]
        if pattern:
            files = [f for f in files if fnmatch.fnmatch(f, pattern) or fnmatch.fnmatch(f.rsplit("/", 1)[-1], pattern)]
        return files

    @staticmethod
    def _read_text(full: Path) -> str:
        data = full.read_bytes()
        if b"\x00" in data[:8192]:
            raise ValueError("binary file")
        return data.decode("utf-8", errors="replace")

    def _confirm(self, question: str, tool: str, target: str) -> tuple[bool, str]:
        if not self.policy.writes_need_confirm:
            self.session.log_event("decision", tool=tool, target=target, approved=True, feedback="",
                                   by=self.policy.mode)
            self.session.reports.record_approval(tool, target, True, "", self.policy.mode)
            self.ui.stage_event("Approval", "done", f"auto-approved {target}")
            return True, ""
        ok, feedback = self.ui.confirm(question)
        self.session.log_event("decision", tool=tool, target=target, approved=ok, feedback=feedback, by="user")
        self.session.reports.record_approval(tool, target, ok, feedback, "user")
        return ok, feedback

    @staticmethod
    def _rejected(feedback: str) -> str:
        if feedback:
            return f"DENIED by user. User says: {feedback}"
        return "DENIED by user. Do not retry the same change; ask what they want instead."

    def _check_size(self, text: str) -> None:
        limit = self.cfg["limits"]["max_file_edit_lines"]
        if text.count("\n") + 1 > limit:
            raise PolicyError(f"change is larger than {limit} lines; split it into smaller edits")

    # ---- tools ------------------------------------------------------------
    def t_list_files(self, path: str = ".", pattern: str | None = None) -> str:
        files = self._scoped(path, pattern)
        if not files:
            return "(no files found)"
        shown = files[:MAX_LIST]
        more = len(files) - len(shown)
        head = f"{len(files)} files" + (f" (showing {MAX_LIST}; narrow with path or pattern)" if more else "")
        return head + "\n" + "\n".join(shown)

    def t_read_file(self, path: str, start: int = 1, end: int | None = None) -> str:
        full = self.policy.check_read(path)
        if not full.is_file():
            return f"ERROR: '{path}' does not exist. Use list_files to find the right path."
        lines = self._read_text(full).splitlines()
        total = len(lines)
        start = max(1, int(start or 1))
        end = int(end) if end else start + MAX_READ_LINES - 1
        end = min(end, total, start + MAX_READ_LINES - 1)
        if total == 0:
            return f"{self.policy.rel(full)} (empty file)"
        if start > total:
            return f"ERROR: file has only {total} lines"
        body = "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(start, end + 1))
        more = f"\n... ({total - end} more lines; call again with start={end + 1})" if end < total else ""
        return f"{self.policy.rel(full)} (lines {start}-{end} of {total})\n{body}{more}"

    def t_search(self, query: str, path: str = ".", regex: bool = False) -> str:
        if not query:
            return "ERROR: query is required"
        try:
            pat = re.compile(query if regex else re.escape(query), re.I)
        except re.error as e:
            return f"ERROR: bad regex: {e}"
        hits: list[str] = []
        total = 0
        for rel in self._scoped(path, None):
            full = self.root / rel
            try:
                if full.stat().st_size > MAX_SEARCH_FILE_BYTES:
                    continue
                text = self._read_text(full)
            except Exception:
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if pat.search(line):
                    total += 1
                    if len(hits) < MAX_SEARCH_HITS:
                        hits.append(f"{rel}:{n}: {line.strip()[:200]}")
        if not hits:
            return f'no matches for "{query}"'
        more = f"\n... {total - len(hits)} more matches; narrow the path" if total > len(hits) else ""
        return f"{total} matches\n" + "\n".join(hits) + more

    def t_read_doc(self, name: str) -> str:
        docs = sorted(p.name for p in self.docs_dir.glob("*") if p.is_file()) if self.docs_dir.is_dir() else []
        candidates = [name, f"{name}.md"]
        for c in candidates:
            full = (self.docs_dir / c).resolve()
            if full.is_file() and full.is_relative_to(self.docs_dir.resolve()):
                return f"docs/{full.name}\n{self._read_text(full)}"
        return f"ERROR: no doc named '{name}'. Available: {', '.join(docs) or '(none)'}"

    def t_edit_file(self, path: str, old: str, new: str) -> str:
        full = self.policy.check_write(path)
        rel = self.policy.rel(full)
        if not full.is_file():
            return f"ERROR: '{rel}' does not exist. Use write_file to create it."
        if not old:
            return "ERROR: `old` is empty. Copy the exact lines to replace from read_file."
        raw = full.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        if "\r\n" in text and "\r\n" not in old:
            old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
        count = text.count(old)
        if count == 0:
            return (f"ERROR: `old` text not found in {rel}. Read the file again and copy the lines exactly "
                    "(same indentation, no line numbers)." + self._closest(text, old))
        if count > 1:
            return f"ERROR: `old` text appears {count} times in {rel}. Include more surrounding lines so it is unique."
        self._check_size(old)
        self._check_size(new)
        updated = text.replace(old, new, 1)
        self._review_and_prepare("edit_file", rel, text, updated, is_new=False)
        diff = "".join(difflib.unified_diff(
            text.splitlines(keepends=True), updated.splitlines(keepends=True), f"a/{rel}", f"b/{rel}", n=2))
        self.ui.show_diff(f"edit: {rel}", diff)
        ok, feedback = self._confirm("apply?", "edit_file", rel)
        if not ok:
            return self._rejected(feedback)
        self.session.reports.last_reject_reason = ""
        self.session.record_edit(rel, raw)
        full.write_bytes(updated.encode("utf-8"))
        added = sum(1 for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++"))
        removed = sum(1 for l in diff.splitlines() if l.startswith("-") and not l.startswith("---"))
        return f"OK: edited {rel} (+{added} -{removed})"

    def _review_and_prepare(self, tool: str, rel: str, before: str, after: str, is_new: bool) -> None:
        if not (self.session.reports.dir / "03-analyst.md").is_file():
            self.session.reports.record_analyst(target_path=rel)
            self.ui.stage_event("Analyst", "done", f"analyzed target {rel}")
        is_refinement = bool(self.session.reports.last_reject_reason)
        details = self.session.reports.record_generator(tool, rel, before, after, is_new=is_new)
        if is_refinement:
            self.session.reports.record_refiner(rel, details)
        limit = self.cfg["limits"]["max_file_edit_lines"]
        critic_ok, critic_summary = self.session.reports.run_critic(rel, after, details, limit)
        self.ui.stage_event("Critic", "done" if critic_ok else "failed", critic_summary)

    @staticmethod
    def _closest(text: str, old: str) -> str:
        first = next((l.strip() for l in old.splitlines() if l.strip()), "")
        stripped = [l.strip() for l in text.splitlines()]
        close = difflib.get_close_matches(first, stripped, n=1, cutoff=0.6) if first else []
        if not close:
            return ""
        n = stripped.index(close[0]) + 1
        return f" Closest line is {n}: {close[0][:120]}"

    def t_write_file(self, path: str, content: str) -> str:
        full = self.policy.check_write(path)
        rel = self.policy.rel(full)
        if full.exists():
            return f"ERROR: '{rel}' already exists. Use edit_file to change it."
        self._check_size(content)
        self._review_and_prepare("write_file", rel, "", content, is_new=True)
        diff = "".join(difflib.unified_diff([], content.splitlines(keepends=True), "/dev/null", f"b/{rel}", n=0))
        self.ui.show_diff(f"new file: {rel}", diff)
        ok, feedback = self._confirm("create?", "write_file", rel)
        if not ok:
            return self._rejected(feedback)
        self.session.reports.last_reject_reason = ""
        self.session.record_edit(rel, None)
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(content.encode("utf-8"))  # bytes: no silent \n -> \r\n conversion on Windows
        return f"OK: created {rel} ({content.count(chr(10)) + 1} lines)"

    def t_run_command(self, cmd: str) -> str:
        decision = self.policy.command_decision(cmd)
        if decision == "deny":
            return "DENIED: this command is not allowed in read-only mode (only allowlisted commands run)."
        if decision == "ask":
            ok, feedback = self.ui.confirm(f"run {cmd}?")
            self.session.log_event("decision", tool="run_command", target=cmd, approved=ok, feedback=feedback,
                                   by="user")
            if not ok:
                return self._rejected(feedback)
        timeout = self.cfg["limits"]["command_timeout_sec"]
        code, out, problem = run_shell(cmd, self.root, self.policy.scrubbed_env(), timeout, self.cancel_event)
        lines = out.strip().splitlines()
        cut = len(lines) - 80
        body = ("... (" + str(cut) + " earlier lines cut)\n" if cut > 0 else "") + "\n".join(lines[-80:])
        if problem:
            return f"ERROR: command {problem}\n{body}".rstrip()
        return f"exit code {code}\n{body}".rstrip()

    def t_git_diff(self) -> str:
        if (self.root / ".git").exists() and shutil.which("git"):
            diff = subprocess.run(["git", "diff"], cwd=self.root, capture_output=True, text=True, errors="replace").stdout
            status = subprocess.run(["git", "status", "--short"], cwd=self.root, capture_output=True,
                                    text=True, errors="replace").stdout
            untracked = [l[3:] for l in status.splitlines() if l.startswith("??")]
            extra = ("\nuntracked files:\n" + "\n".join(untracked)) if untracked else ""
            return (diff.strip() or "no changes to tracked files") + extra
        return self.session.diff() or "no changes this session"

    def t_create_pr(self, title: str = "", base: str = "", draft: bool = False) -> str:
        if self.policy.mode == "readonly":
            raise PolicyError("read-only mode: cannot commit, push, or create a PR")
        from .github_pr import create_pull_request
        parts = []
        if title:
            parts.append(f'"{title}"')
        if base:
            parts.extend(["--base", base])
        if draft:
            parts.append("--draft")
        res = create_pull_request(
            self.root,
            self.session,
            self.ui,
            rest=" ".join(parts),
            confirm=self.policy.writes_need_confirm,
        )
        if res.get("ok"):
            return f"OK: PR created at {res.get('url')} (branch {res.get('branch')}, doc {res.get('doc')})"
        reason = res.get("reason", "failed")
        if reason == "cancelled":
            return "DENIED by user. PR creation was cancelled."
        err = res.get("error", "")
        return f"ERROR: could not create PR ({reason}). Doc written to {res.get('doc')}. {err}".strip()
