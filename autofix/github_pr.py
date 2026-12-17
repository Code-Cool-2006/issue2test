"""GitHub CLI (`gh`) integration: generates consolidated PR documentation and opens a Pull Request.

Every background `git` and `gh` command is surfaced live to the UI and recorded in the Executor report.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from .policy import Policy

if TYPE_CHECKING:
    from .session import Session
    from .ui import UI


def find_gh() -> str | None:
    found = shutil.which("gh")
    if found:
        return found
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        prog_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        candidates = [
            prog_files / "GitHub CLI" / "gh.exe",
            prog_files / "GitHub CLI" / "bin" / "gh.exe",
            local_app / "Programs" / "GitHub CLI" / "bin" / "gh.exe",
            local_app / "Programs" / "GitHub CLI" / "gh.exe",
        ]
        for c in candidates:
            if c.is_file():
                return str(c)
    return None


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (slug[:36].rstrip("-") or "update")


def format_cmd(argv: list[str]) -> str:
    """Human-readable command string (uses basename for `gh.exe` so full local paths don't clutter UI)."""
    shown: list[str] = []
    for i, arg in enumerate(argv):
        if i == 0 and Path(arg).stem.lower() in ("gh", "git"):
            tok = Path(arg).stem.lower()
        else:
            tok = arg
        if not tok or any(ch in tok for ch in (' ', '"', "\t")):
            escaped = tok.replace('"', '\\"')
            shown.append(f'"{escaped}"')
        else:
            shown.append(tok)
    return " ".join(shown)


def run_visible_cmd(
    argv: list[str],
    cwd: Path,
    ui: "UI",
    session: "Session",
    record_report: bool = True,
    step: str = "",
) -> subprocess.CompletedProcess:
    """Run a background `git` or `gh` command while showing the exact command and result live in the UI."""
    display = format_cmd(argv)
    prefix = f"{step} " if step else ""
    ui.info(f"{prefix}Running: $ {display}")
    with ui.thinking(f"{prefix}{display}"):
        res = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, errors="replace")
    combined = ((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
    scrubbed = Policy.scrub(combined)
    first_line = scrubbed.splitlines()[0][:120] if scrubbed else f"exit code {res.returncode}"
    ok = res.returncode == 0
    ui.stage_event("Executor", "done" if ok else "failed", f"{prefix}$ {display} → {first_line}")
    if scrubbed:
        preview = "\n".join(f"    {line}" for line in scrubbed.splitlines()[-6:])
        ui.text(preview)
    session.log_event("git_step", cmd=display, exit_code=res.returncode, output=scrubbed[:1000])
    if record_report:
        session.reports.record_executor(display, f"exit code {res.returncode}\n{scrubbed}".strip(), not ok)
    return res


def parse_pr_args(rest: str) -> tuple[str, str, bool]:
    """Parse `/pr ["title"] [--base main] [--draft]` -> (title, base_branch, draft)."""
    try:
        tokens = shlex.split(rest) if rest else []
    except ValueError:
        tokens = rest.split()
    title_parts: list[str] = []
    base = ""
    draft = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--draft":
            draft = True
        elif tok == "--base" and i + 1 < len(tokens):
            base = tokens[i + 1]
            i += 1
        elif tok.startswith("--base="):
            base = tok.split("=", 1)[1]
        else:
            title_parts.append(tok)
        i += 1
    return " ".join(title_parts).strip(), base.strip(), draft


def write_pr_documentation(root: Path, session: "Session", title: str = "") -> tuple[Path, str]:
    """Ensure all agent `.md` files exist, build consolidated PR Markdown, and save into `.autofix/docs/`."""
    if not (session.reports.dir / "09-validator.md").is_file():
        session.reports.finalize_turn(session)
    pr_title = title.strip() or (
        session.reports.requests[-1] if session.reports.requests else f"AutoFix update ({session.id})"
    )
    _, md_content = session.reports.build_pr_markdown(session, title=pr_title)
    docs_dir = root / ".autofix" / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    doc_path = docs_dir / f"pr-{session.id}.md"
    doc_path.write_text(md_content, encoding="utf-8")
    return doc_path, pr_title


def create_pull_request(
    root: Path,
    session: "Session",
    ui: "UI",
    rest: str = "",
    gh_bin: str | None = None,
    confirm: bool = True,
) -> dict:
    """Generate PR documentation `.md`, commit session changes + doc, push branch, and run `gh pr create`."""
    raw_title, base_branch, draft = parse_pr_args(rest)
    ui.info("Step 1/6: generating consolidated PR documentation (.md with all agent reports + changed lines)…")
    doc_path, pr_title = write_pr_documentation(root, session, title=raw_title)
    rel_doc = doc_path.relative_to(root).as_posix()
    ui.ok(f"generated PR documentation → {rel_doc}")

    if not ((root / ".git").exists() and shutil.which("git")):
        ui.warn("not a git repository (PR documentation .md was still generated)")
        return {"ok": False, "reason": "not_git_repo", "doc": rel_doc}

    changed = session.changed_files()
    if not changed:
        changed = [c["path"] for c in session.reports.collect_session_changes(session)]
    if not changed:
        ui.warn("no changed files found in this session or in git status (PR summary .md was still written)")
        return {"ok": False, "reason": "no_changes", "doc": rel_doc}

    gh = gh_bin or find_gh()
    if not gh:
        ui.error("GitHub CLI (`gh`) is not installed or not on PATH")
        ui.info(f"install from https://cli.github.com (or `winget install GitHub.cli`), then run: "
                f'gh pr create --title "{pr_title}" --body-file "{rel_doc}"')
        return {"ok": False, "reason": "gh_missing", "doc": rel_doc}

    auth = run_visible_cmd([gh, "auth", "status"], root, ui, session, step="[2/6]")
    if auth.returncode != 0:
        ui.error("GitHub CLI is not authenticated (`gh auth status` failed)")
        ui.info("run `gh auth login` once in your terminal, then run `/pr` again")
        return {"ok": False, "reason": "gh_unauthenticated", "doc": rel_doc}

    br_res = run_visible_cmd(["git", "branch", "--show-current"], root, ui, session, record_report=False)
    cur_branch = br_res.stdout.strip()
    need_new_branch = cur_branch in ("", "main", "master")
    target_branch = f"autofix/{_slugify(pr_title)}-{session.id[-6:]}" if need_new_branch else cur_branch

    agent_md_names = [p.name for _, p in session.reports.list_md_files()]
    stage_files = list(dict.fromkeys([*changed, rel_doc]))

    planned_cmds = []
    if need_new_branch:
        planned_cmds.append(format_cmd(["git", "checkout", "-b", target_branch]))
    planned_cmds.append(format_cmd(["git", "add", "-A", "--", *stage_files]))
    planned_cmds.append(format_cmd(["git", "commit", "-m", pr_title, "--", *stage_files]))
    planned_cmds.append(format_cmd(["git", "push", "-u", "origin", target_branch]))
    preview_gh = [gh, "pr", "create", "--title", pr_title, "--body-file", rel_doc]
    if base_branch:
        preview_gh += ["--base", base_branch]
    if draft:
        preview_gh.append("--draft")
    planned_cmds.append(format_cmd(preview_gh))

    ui.text(
        f'  PR title : "{pr_title}"\n'
        f"  branch   : {target_branch}" + (f" (new from {cur_branch or 'HEAD'})" if need_new_branch else "")
        + (f" → {base_branch}" if base_branch else "") + "\n"
        f"  PR doc   : {rel_doc} (includes {len(agent_md_names)} agent .md reports + line-level diffs)\n"
        f"  background commands to run:\n" + "\n".join(f"    $ {c}" for c in planned_cmds)
    )
    if confirm:
        ok, _ = ui.confirm("create PR?")
        session.log_event("decision", tool="pr", target=pr_title, approved=ok, feedback="", by="user")
        if not ok:
            ui.info("PR creation cancelled (PR documentation .md kept)")
            return {"ok": False, "reason": "cancelled", "doc": rel_doc}
    else:
        session.log_event("decision", tool="pr", target=pr_title, approved=True, feedback="", by="auto")

    if need_new_branch:
        b_res = run_visible_cmd(["git", "checkout", "-b", target_branch], root, ui, session, step="[3/6]")
        if b_res.returncode != 0:
            err = (b_res.stderr or b_res.stdout).strip()
            ui.error(f"could not create branch {target_branch}: {err}")
            return {"ok": False, "reason": "branch_failed", "doc": rel_doc, "error": err}

    run_visible_cmd(["git", "add", "-A", "--", *stage_files], root, ui, session, step="[4/6]")
    staged = run_visible_cmd(
        ["git", "diff", "--cached", "--name-only", "--", *stage_files],
        root, ui, session, record_report=False,
    ).stdout.strip()
    if staged:
        c_res = run_visible_cmd(["git", "commit", "-m", pr_title, "--", *stage_files], root, ui, session, step="[5/6]")
        if c_res.returncode != 0:
            err = (c_res.stderr or c_res.stdout).strip()
            ui.error(f"git commit failed: {err}")
            return {"ok": False, "reason": "commit_failed", "doc": rel_doc, "error": err}

    push_res = run_visible_cmd(["git", "push", "-u", "origin", target_branch], root, ui, session, step="[5/6]")
    if push_res.returncode != 0:
        err = (push_res.stderr or push_res.stdout).strip()
        ui.error(f"git push failed: {err}")
        return {"ok": False, "reason": "push_failed", "doc": rel_doc, "branch": target_branch, "error": err}

    gh_cmd = [gh, "pr", "create", "--title", pr_title, "--body-file", str(doc_path)]
    if base_branch:
        gh_cmd += ["--base", base_branch]
    if draft:
        gh_cmd.append("--draft")
    pr_res = run_visible_cmd(gh_cmd, root, ui, session, step="[6/6]")
    out = (pr_res.stdout or pr_res.stderr).strip()
    if pr_res.returncode != 0:
        ui.error(f"gh pr create failed: {out}")
        return {"ok": False, "reason": "gh_pr_failed", "doc": rel_doc, "branch": target_branch, "error": out}

    pr_url = out.splitlines()[-1].strip() if out else ""
    # Re-generate PR report so the recorded git/gh commands in 07-executor.md are reflected locally too
    session.reports.build_pr_markdown(session, title=pr_title)
    ui.ok(f"PR created → {pr_url}")
    session.log_event("pr", title=pr_title, url=pr_url, branch=target_branch, doc=rel_doc, files=stage_files)
    return {"ok": True, "url": pr_url, "doc": rel_doc, "branch": target_branch, "files": stage_files}
