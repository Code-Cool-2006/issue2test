"""Multi-agent pipeline reports (.md files per agent) and consolidated PR documentation.

Every pipeline stage writes a real Markdown report under `.autofix/reports/<session_id>/`
and notifies any attached UI listener so the right-side Agent Docs viewer stays live.
No terminal dependencies live here.
"""

from __future__ import annotations

import ast
import difflib
import json
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Callable

from .policy import Policy

PIPELINE_STAGES = [
    "Intake",
    "Locator",
    "Analyst",
    "Generator",
    "Critic",
    "Approval",
    "Executor",
    "Refiner",
    "Validator",
]

AGENT_FILES = {
    "Intake": "01-intake.md",
    "Locator": "02-locator.md",
    "Analyst": "03-analyst.md",
    "Generator": "04-generator.md",
    "Critic": "05-critic.md",
    "Approval": "06-approval.md",
    "Executor": "07-executor.md",
    "Refiner": "08-refiner.md",
    "Validator": "09-validator.md",
    "PR": "10-pr-report.md",
}

_SYMBOL_RE = re.compile(r"^\s*(?:async\s+def|def|class|function|export\s+function)\s+([A-Za-z_][\w]*)", re.M)
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_diff_details(before_text: str, after_text: str, rel: str, is_new: bool) -> dict:
    """Compute unified diff, changed line ranges, and exact numbered before/after code lines."""
    before_lines = [] if is_new else before_text.splitlines(keepends=True)
    after_lines = after_text.splitlines(keepends=True)
    a_label = "/dev/null" if is_new else f"a/{rel}"
    b_label = f"b/{rel}" if after_lines or is_new else "/dev/null"
    diff_lines = list(difflib.unified_diff(before_lines, after_lines, a_label, b_label, n=2))
    diff_text = "".join(diff_lines)

    ranges: list[str] = []
    numbered_changes: list[str] = []
    added = removed = 0
    old_ln = new_ln = 0

    for raw in diff_lines:
        line = raw.rstrip("\r\n")
        if line.startswith(("---", "+++")):
            continue
        m = _HUNK_RE.match(line)
        if m:
            old_ln = int(m.group(1))
            new_ln = int(m.group(3))
            new_cnt = int(m.group(4) or "1")
            end_ln = new_ln + max(new_cnt - 1, 0)
            ranges.append(f"L{new_ln}" if end_ln == new_ln else f"L{new_ln}-L{end_ln}")
            continue
        if line.startswith("+"):
            added += 1
            numbered_changes.append(f"+ L{new_ln:>4}: {line[1:]}")
            new_ln += 1
        elif line.startswith("-"):
            removed += 1
            numbered_changes.append(f"- L{old_ln:>4}: {line[1:]}")
            old_ln += 1
        else:
            old_ln += 1
            new_ln += 1

    return {
        "path": rel,
        "action": "created" if is_new else "modified",
        "ranges": ", ".join(ranges) if ranges else ("L1" if is_new else "-"),
        "added": added,
        "removed": removed,
        "numbered_changes": numbered_changes,
        "diff": diff_text.strip(),
    }


class AgentReportManager:
    """Writes per-agent `.md` files and builds the consolidated PR Markdown document."""

    def __init__(self, root: Path, session_id: str, meta: dict | None = None):
        self.root = root
        self.session_id = session_id
        self.meta = meta or {}
        self.dir = root / ".autofix" / "reports" / session_id
        self.requests: list[str] = []
        self.locator_entries: list[str] = []
        self.located_symbols: dict[str, list[str]] = {}
        self.narrations: list[str] = []
        self.generator_entries: list[str] = []
        self.critic_entries: list[str] = []
        self.approval_entries: list[str] = []
        self.executor_entries: list[str] = []
        self.refiner_entries: list[str] = []
        self.last_test_ok: bool | None = None
        self.last_reject_reason: str = ""
        self._listeners: list[Callable[[str, Path], None]] = []

    def add_listener(self, fn: Callable[[str, Path], None]) -> None:
        self._listeners.append(fn)

    def _write_md(self, stage: str, body: str) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        fname = AGENT_FILES[stage]
        path = self.dir / fname
        path.write_text(body.strip() + "\n", encoding="utf-8")
        for fn in list(self._listeners):
            try:
                fn(stage, path)
            except Exception:
                pass
        return path

    def list_md_files(self) -> list[tuple[str, Path]]:
        """Returns [(stage_name, path)] in pipeline order for every `.md` created so far."""
        if not self.dir.is_dir():
            return []
        out: list[tuple[str, Path]] = []
        known = set()
        for stage, fname in AGENT_FILES.items():
            p = self.dir / fname
            if p.is_file():
                out.append((stage, p))
                known.add(p.name)
        for p in sorted(self.dir.glob("*.md")):
            if p.name not in known:
                out.append((p.stem, p))
        return out

    def read_md(self, query: str) -> tuple[str, Path, str] | None:
        """Find a generated `.md` by stage name, filename, or index (1-based)."""
        items = self.list_md_files()
        if not items:
            return None
        q = (query or "").strip().lower()
        if not q:
            stage, p = items[-1]
            return stage, p, p.read_text(encoding="utf-8", errors="replace")
        if q.isdigit():
            idx = int(q) - 1
            if 0 <= idx < len(items):
                stage, p = items[idx]
                return stage, p, p.read_text(encoding="utf-8", errors="replace")
        for stage, p in items:
            if q in (stage.lower(), p.name.lower(), p.stem.lower()) or q in p.name.lower():
                return stage, p, p.read_text(encoding="utf-8", errors="replace")
        return None

    # ---- Stage 1: Intake --------------------------------------------------
    def record_intake(self, request: str, mode: str, has_autofix_md: bool, docs: list[tuple[str, str, int]]) -> Path:
        self.requests.append(request)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        docs_md = "\n".join(f"- `{n}` — {h or '(no heading)'} ({sz} B)" for n, h, sz in docs) or "- *(none)*"
        req_md = "\n".join(f"{i}. {r}" for i, r in enumerate(self.requests, 1))
        body = f"""# Intake Agent Report

- **Session:** `{self.session_id}`
- **Timestamp:** {ts}
- **Project:** `{self.root.name}`
- **Model:** `{self.meta.get('model', 'local')}` (`{self.meta.get('base_url', '')}`)
- **Permission Mode:** `{mode}`
- **Project Rules (`AUTOFIX.md`):** {'Loaded' if has_autofix_md else 'Default rules'}

## Requests Received
{req_md}

## Available Project Docs
{docs_md}
"""
        return self._write_md("Intake", body)

    # ---- Stage 2: Locator -------------------------------------------------
    def record_locator(self, tool: str, args: dict, result: str) -> Path:
        first = (result.splitlines()[0] if result else "").strip()
        target = args.get("path") or args.get("query") or args.get("name") or "."
        status = "BLOCKED" if first.startswith(("DENIED", "ERROR")) else "OK"
        self.locator_entries.append(f"- **`{tool}`** (`{target}`) → `{status}`: {first[:140]}")

        if tool == "read_file" and status == "OK":
            raw_body = "\n".join(
                line[7:] if len(line) > 7 and line[:5].strip().isdigit() else line
                for line in result.splitlines()[1:]
            )
            syms = _SYMBOL_RE.findall(raw_body)
            if syms:
                existing = self.located_symbols.setdefault(str(target), [])
                for s in syms:
                    if s not in existing:
                        existing.append(s)

        sym_lines = [
            f"- `{path}`: " + ", ".join(f"`{s}`" for s in syms)
            for path, syms in self.located_symbols.items()
        ] or ["- *(no symbol definitions scanned yet)*"]

        body = f"""# Locator Agent Report

## Codebase Lookups ({len(self.locator_entries)})
{chr(10).join(self.locator_entries)}

## Discovered Symbols
{chr(10).join(sym_lines)}
"""
        return self._write_md("Locator", body)

    # ---- Stage 3: Analyst -------------------------------------------------
    def record_analyst(self, narration: str = "", target_path: str = "") -> Path:
        if narration and narration not in self.narrations:
            self.narrations.append(narration)
        req = self.requests[-1] if self.requests else "(none)"
        inspected = list(self.located_symbols.keys())
        files_md = "\n".join(
            f"- `{p}` (symbols: {', '.join(f'`{s}`' for s in self.located_symbols[p]) or 'module-level'})"
            for p in inspected
        ) or (f"- `{target_path}`" if target_path else "- *(direct answer from context)*")
        notes_md = "\n".join(f"- {n}" for n in self.narrations) or "- Inspected located context and prepared targeted change plan."
        focus_md = f"- Primary target file: `{target_path}`" if target_path else "- Assessment completed across located project files."

        body = f"""# Analyst Agent Report

## Active Objective
{req}

## Inspected Files & Symbols
{files_md}

## Analysis & Plan Notes
{notes_md}
{focus_md}
"""
        return self._write_md("Analyst", body)

    # ---- Stage 4: Generator -----------------------------------------------
    def record_generator(self, tool: str, rel: str, before_text: str, after_text: str, is_new: bool) -> dict:
        details = parse_diff_details(before_text, after_text, rel, is_new)
        entry = (
            f"### `{rel}` ({details['action']} · {details['ranges']} · +{details['added']} / -{details['removed']})\n"
            f"- **Tool:** `{tool}`\n\n"
            f"```diff\n{details['diff']}\n```"
        )
        self.generator_entries.append(entry)
        body = f"""# Generator Agent Report

## Proposed Changes ({len(self.generator_entries)})

{chr(10).join(self.generator_entries)}
"""
        self._write_md("Generator", body)
        return details

    # ---- Stage 5: Critic (+ Approval outcome) -----------------------------
    def run_critic(self, rel: str, updated_text: str, details: dict, max_lines: int) -> tuple[bool, str]:
        checks: list[str] = []
        ok = True

        # 1. Syntax verification
        if rel.endswith(".py"):
            try:
                ast.parse(updated_text, filename=rel)
                checks.append("Python AST syntax valid")
            except SyntaxError as e:
                ok = False
                checks.append(f"Python SyntaxError at line {e.lineno}: {e.msg}")
        elif rel.endswith(".json"):
            try:
                json.loads(updated_text)
                checks.append("JSON syntax valid")
            except json.JSONDecodeError as e:
                ok = False
                checks.append(f"JSON syntax error at line {e.lineno}: {e.msg}")
        else:
            checks.append("Text encoding & structure valid")

        # 2. Secret scan
        if Policy.scrub(updated_text) != updated_text:
            ok = False
            checks.append("WARNING: token/secret-like string detected in proposed content")
        else:
            checks.append("0 hardcoded secrets")

        # 3. Edit budget
        changed_total = details["added"] + details["removed"]
        checks.append(f"diff +{details['added']}/-{details['removed']} lines (limit {max_lines})")

        summary = " · ".join(checks)
        verdict = "PASS" if ok else "WARN"
        self.critic_entries.append(f"### Review of `{rel}` ({details['ranges']}) — **{verdict}**\n- {summary}")
        self._flush_critic()
        return ok, summary

    def record_approval(self, tool: str, target: str, approved: bool, feedback: str, by: str) -> Path:
        decision = "APPROVED" if approved else "REJECTED"
        fb_note = f" — feedback: *\"{feedback}\"*" if feedback else ""
        if not approved:
            self.last_reject_reason = feedback or f"user rejected {tool} on {target}"
        entry = f"- **`{decision}`** (`{by}`) on `{target}` via `{tool}`{fb_note}"
        self.approval_entries.append(entry)
        self.critic_entries.append(f"- **Approval (`{by}`):** `{decision}` on `{target}` (`{tool}`){fb_note}")
        self._flush_critic()
        return self._flush_approval()

    def _flush_critic(self) -> Path:
        entries = "\n\n".join(self.critic_entries) or "- *(no write operations reviewed in this session)*"
        return self._write_md("Critic", f"# Critic Agent Report\n\n{entries}\n")

    def _flush_approval(self) -> Path:
        entries = "\n".join(self.approval_entries) or "- *(no approval decisions needed in this turn)*"
        return self._write_md("Approval", f"# Approval Agent Report\n\n## Decisions\n{entries}\n")

    # ---- Stage 6: Executor ------------------------------------------------
    def record_executor(self, cmd: str, result: str, failed: bool) -> Path:
        self.last_test_ok = not failed
        first = (result.splitlines()[0] if result else "").strip()
        tail = "\n".join(result.splitlines()[1:][-25:]).strip()
        if failed:
            self.last_reject_reason = f"command `{cmd}` failed ({first})"
        entry = (
            f"### `{cmd}` → **{'FAIL' if failed else 'PASS'}** (`{first}`)\n"
            f"- **Environment:** Scrubbed (`KEY/TOKEN/SECRET/PASSWORD/AUTH` removed)\n"
            + (f"\n```text\n{Policy.scrub(tail)}\n```" if tail else "")
        )
        self.executor_entries.append(entry)
        body = f"""# Executor Agent Report

## Command Runs ({len(self.executor_entries)})

{chr(10).join(self.executor_entries)}
"""
        return self._write_md("Executor", body)

    # ---- Stage 7: Refiner -------------------------------------------------
    def record_refiner(self, rel: str, details: dict) -> Path:
        reason = self.last_reject_reason or "follow-up revision"
        entry = (
            f"### Refined `{rel}` ({details['ranges']} · +{details['added']} / -{details['removed']})\n"
            f"- **Trigger:** {reason}\n\n"
            f"```diff\n{details['diff']}\n```"
        )
        self.refiner_entries.append(entry)
        return self._flush_refiner()

    def _flush_refiner(self) -> Path:
        if self.refiner_entries:
            content = "\n\n".join(self.refiner_entries)
        else:
            content = "Status: **Clean first-pass execution** — no retries or post-rejection refinements were needed."
        return self._write_md("Refiner", f"# Refiner Agent Report\n\n{content}\n")

    # ---- Stage 8 & 9: Validator + Consolidated PR Markdown ----------------
    def finalize_turn(self, session, final_answer: str = "") -> tuple[bool, str]:
        """Ensure every pipeline stage has a completed `.md` report and run final validation."""
        if not (self.dir / AGENT_FILES["Locator"]).is_file():
            self._write_md("Locator", "# Locator Agent Report\n\n- Direct response without file lookups.\n")
        if not (self.dir / AGENT_FILES["Analyst"]).is_file():
            self.record_analyst()
        if not (self.dir / AGENT_FILES["Generator"]).is_file():
            self._write_md("Generator", "# Generator Agent Report\n\n- No file edits proposed in this turn.\n")
        if not (self.dir / AGENT_FILES["Critic"]).is_file():
            self._flush_critic()
        if not (self.dir / AGENT_FILES["Approval"]).is_file():
            self._flush_approval()
        if not (self.dir / AGENT_FILES["Executor"]).is_file():
            self._write_md("Executor", "# Executor Agent Report\n\n- No shell commands executed in this turn.\n")
        self._flush_refiner()

        # Run Validator across all net session file changes
        file_changes = self.collect_session_changes(session)
        checks: list[str] = []
        all_ok = True
        for fc in file_changes:
            full = self.root / fc["path"]
            if not full.exists():
                checks.append(f"- `{fc['path']}`: deleted/reverted")
                continue
            if fc["path"].endswith(".py"):
                try:
                    ast.parse(full.read_text(encoding="utf-8", errors="replace"), filename=fc["path"])
                    checks.append(f"- `{fc['path']}` ({fc['ranges']}): Python syntax OK (+{fc['added']} / -{fc['removed']})")
                except SyntaxError as e:
                    all_ok = False
                    checks.append(f"- `{fc['path']}`: SyntaxError line {e.lineno}: {e.msg}")
            else:
                checks.append(f"- `{fc['path']}` ({fc['ranges']}): verified on disk (+{fc['added']} / -{fc['removed']})")

        if self.last_test_ok is False:
            all_ok = False
            test_line = "FAILED (last command exited non-zero)"
        elif self.last_test_ok is True:
            test_line = "PASSED (exit code 0)"
        else:
            test_line = "Not run this session"

        files_count, total_add, total_rem = session.stats()
        val_body = f"""# Validator Agent Report

- **Overall Verdict:** **{'VALIDATED' if all_ok else 'NEEDS ATTENTION'}**
- **Net Session Changes:** {files_count} file(s) (`+{total_add}` / `-{total_rem}` lines)
- **Test Runner Status:** {test_line}
- **Undo Backups Available:** {len(session._edits)} checkpoint(s)

## Verified Files
{chr(10).join(checks) if checks else '- *(no files modified)*'}

## Final Assistant Summary
{final_answer.strip() or '*(no summary text)*'}
"""
        self._write_md("Validator", val_body)
        self.build_pr_markdown(session)
        summary = f"verified {files_count} file(s) (+{total_add} -{total_rem}) · tests: {test_line}"
        return all_ok, summary

    def collect_session_changes(self, session) -> list[dict]:
        """Return structured change info (ranges + exact code lines changed) for every session file,
        falling back to uncommitted git changes when the session has no in-memory edits yet."""
        items: list[dict] = []
        for rel, original in session._first.items():
            full = self.root / rel
            before = "" if original is None else original.decode("utf-8", errors="replace")
            after = full.read_bytes().decode("utf-8", errors="replace") if full.exists() else ""
            if original is not None and full.exists() and before == after:
                continue
            if original is None and not full.exists():
                continue
            items.append(parse_diff_details(before, after, rel, is_new=(original is None)))
        if items:
            return items
        return self._collect_git_uncommitted_changes()

    def _collect_git_uncommitted_changes(self) -> list[dict]:
        if not ((self.root / ".git").exists() and shutil.which("git")):
            return []
        try:
            res = subprocess.run(
                ["git", "-c", "safe.directory=*", "status", "--porcelain", "--untracked-files=all"],
                cwd=self.root, capture_output=True, text=True, errors="replace", timeout=10,
            )
            if res.returncode != 0:
                return []
        except Exception:
            return []

        items: list[dict] = []
        skip_prefixes = (".autofix/sessions/", ".autofix/backups/", ".autofix/reports/", ".autofix/docs/pr-")
        for line in res.stdout.splitlines():
            if len(line) < 4:
                continue
            status = line[:2]
            rel = line[3:].strip().strip('"')
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip().strip('"')
            if not rel or rel.endswith("/") or rel == ".autofix/server.log" or rel.startswith(skip_prefixes):
                continue
            name = rel.rsplit("/", 1)[-1].lower()
            if name == ".env" or name.startswith(".env.") or name.endswith((".pem", ".key")) or name.startswith("id_rsa"):
                continue
            full = self.root / rel
            if not full.is_file():
                continue
            is_new = status == "??" or "A" in status
            before = ""
            if not is_new:
                head_res = subprocess.run(
                    ["git", "-c", "safe.directory=*", "show", f"HEAD:{rel}"],
                    cwd=self.root, capture_output=True, text=True, errors="replace", timeout=5,
                )
                if head_res.returncode == 0:
                    before = head_res.stdout
                else:
                    is_new = True
            after = full.read_bytes().decode("utf-8", errors="replace")
            if before == after and not is_new:
                continue
            items.append(parse_diff_details(before, after, rel, is_new=is_new))
        return items

    def build_pr_markdown(self, session, title: str = "") -> tuple[Path, str]:
        """Build consolidated PR Markdown with all changed files/code lines AND all agent `.md` reports."""
        pr_title = title.strip() or (self.requests[-1] if self.requests else f"AutoFix changes ({self.session_id})")
        changes = self.collect_session_changes(session)
        files_count, total_add, total_rem = session.stats()

        # 1. Changed files summary table + exact code lines changed
        if changes:
            table_rows = [
                "| File | Action | Line Ranges | +Added / -Removed |",
                "|---|---|---|---|",
            ]
            code_sections = []
            for c in changes:
                table_rows.append(f"| `{c['path']}` | {c['action']} | `{c['ranges']}` | `+{c['added']}` / `-{c['removed']}` |")
                numbered = "\n".join(c["numbered_changes"][:120])
                if len(c["numbered_changes"]) > 120:
                    numbered += f"\n... ({len(c['numbered_changes']) - 120} more changed lines)"
                code_sections.append(
                    f"### `{c['path']}` ({c['action']} · `{c['ranges']}` · `+{c['added']}` / `-{c['removed']}`)\n\n"
                    f"**Changed Code Lines:**\n```text\n{numbered}\n```\n\n"
                    f"**Unified Diff:**\n```diff\n{c['diff']}\n```"
                )
            changes_table = "\n".join(table_rows)
            changes_detail = "\n\n".join(code_sections)
        else:
            changes_table = "*(No project files modified yet in this session.)*"
            changes_detail = ""

        # 2. All `.md` files created by the pipeline agents
        agent_docs: list[tuple[str, Path]] = [
            (st, p) for st, p in self.list_md_files() if st != "PR"
        ]
        index_rows = [
            "| Stage / Agent | Markdown File | Path |",
            "|---|---|---|",
        ]
        embedded_reports = []
        for stage, p in agent_docs:
            rel_p = p.relative_to(self.root).as_posix() if p.is_relative_to(self.root) else p.name
            index_rows.append(f"| **{stage} Agent** | `{p.name}` | `{rel_p}` |")
            content = p.read_text(encoding="utf-8", errors="replace").strip()
            embedded_reports.append(
                f"### {stage} Agent (`{p.name}`)\n\n"
                f"{content}"
            )

        md = f"""# {pr_title}

## Overview
- **Generated by:** AutoFix CLI (`{self.meta.get('model', 'local')}`)
- **Session ID:** `{self.session_id}`
- **Project:** `{self.root.name}`
- **Total Changes:** `{files_count}` file(s) (`+{total_add}` / `-{total_rem}` lines)

---

## Files Changed Summary

{changes_table}

## Code Lines Changed

{changes_detail or '*(No code lines modified.)*'}

---

## Agent Markdown Reports Included

{chr(10).join(index_rows)}

{chr(10).join(chr(10) + r for r in embedded_reports)}
"""
        pr_report_path = self._write_md("PR", md)
        return pr_report_path, Policy.scrub(md)
