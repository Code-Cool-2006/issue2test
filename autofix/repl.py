"""Input loop and slash commands."""

from __future__ import annotations

import shlex
import shutil
import subprocess

from .agent import Agent
from .github_pr import create_pull_request, format_cmd, parse_pr_args, run_visible_cmd, write_pr_documentation
from .graph import write_project_graph_doc
from .policy import MODES, Policy
from .prompt import build_system_prompt, docs_index
from .session import Session
from .tools import run_shell
from .ui import UI

HELP = """
  /help                 this list
  /diff                 all changes made this session
  /undo                 revert the last file change
  /test                 run the project's test command
  /graph                build/show the compact project symbol & dependency graph (.autofix/docs/project-graph.md)
  /md [stage|#]         list or view .md reports created by each pipeline agent (also clickable in sidebar)
  /pr ["title"] [--base main] [--draft]
                        build full PR documentation .md (all agent reports + changed lines) & open GitHub PR via `gh`
  /docs [reload]        list project docs, or reload AUTOFIX.md + docs after editing them
  /mode ask|auto|readonly
                        ask = confirm every change · auto = apply without asking · readonly = no changes
  /model                model, server and context usage
  /clear                start a new conversation (same session log)
  /commit "message"     git add the changed files and commit
  /exit                 save and quit

  End a line with \\ to continue typing on the next line.
  Keys (full screen): Esc cancels a running request (or answers "n") · Ctrl+L clears the panel · Ctrl+Q quits.
  Plain mode: Ctrl+C cancels a running request.
"""


class Repl:
    def __init__(self, agent: Agent, policy: Policy, session: Session, cfg: dict, ui: UI):
        self.agent = agent
        self.policy = policy
        self.session = session
        self.cfg = cfg
        self.ui = ui
        self.root = policy.root

    def run(self) -> None:
        try:
            import readline  # noqa: F401  (arrow-key history on macOS/Linux)
        except ImportError:
            pass
        while True:
            try:
                text = self.ui.prompt()
            except EOFError:
                print()
                break
            except KeyboardInterrupt:
                print()
                self.ui.info("(type /exit to quit)")
                continue
            if not text:
                continue
            if text.startswith("/"):
                if self.slash(text) == "exit":
                    break
                continue
            self.agent.turn(text)
            files, added, removed = self.session.stats()
            if files:
                self.ui.info(f"session changes: {files} file(s) (+{added} -{removed}) · /diff to review · /undo to revert")

    # ---- slash commands -------------------------------------------------------
    def slash(self, text: str) -> str | None:
        cmd, _, rest = text.partition(" ")
        rest = rest.strip()
        handler = {
            "/help": self.c_help, "/diff": self.c_diff, "/undo": self.c_undo, "/test": self.c_test,
            "/graph": self.c_graph, "/md": self.c_md, "/agents": self.c_md, "/pr": self.c_pr,
            "/docs": self.c_docs, "/mode": self.c_mode, "/model": self.c_model, "/clear": self.c_clear,
            "/commit": self.c_commit, "/exit": self.c_exit, "/quit": self.c_exit,
        }.get(cmd.lower())
        if not handler:
            self.ui.warn(f"unknown command {cmd} (try /help)")
            return None
        return handler(rest)

    def c_help(self, _):
        self.ui.text(HELP.strip("\n"))

    def c_diff(self, _):
        diff = self.session.diff()
        if diff:
            self.ui.show_diff("changes this session", diff)
        else:
            self.ui.info("no changes this session")

    def c_undo(self, _):
        action = self.session.undo()
        if not action:
            self.ui.info("nothing to undo")
            return
        self.ui.ok(action)
        note = f"[note: the user ran /undo and {action}. Re-read files before editing them again.]"
        self.agent.messages.append({"role": "user", "content": note})
        self.agent.messages.append({"role": "assistant", "content": "Understood."})

    def c_test(self, _):
        cmd = self.cfg["project"].get("test_command")
        if not cmd:
            self.ui.warn("no [project] test_command in config")
            return
        self.ui.info(f"running: {cmd}")
        code, out, problem = run_shell(cmd, self.root, self.policy.scrubbed_env(),
                                       self.cfg["limits"]["command_timeout_sec"], self.agent.cancel_event)
        self.agent.cancel_event.clear()
        lines = self.policy.scrub(out).strip().splitlines()
        if lines:
            self.ui.text("\n".join(f"    {l}" for l in lines[-25:]))
        if problem:
            self.session.reports.record_executor(cmd, f"ERROR: {problem}\n{out}", True)
            self.ui.error(problem)
            return
        self.session.reports.record_executor(cmd, f"exit code {code}\n{out}", code != 0)
        (self.ui.ok if code == 0 else self.ui.warn)(f"exit code {code}")

    def c_graph(self, _):
        graph = write_project_graph_doc(self.root, policy=self.policy)
        self.agent.set_system_prompt(build_system_prompt(self.root, self.cfg, self.policy.mode))
        st = graph["stats"]
        self.ui.ok(f"project graph updated: {st['modules']} modules · {st['symbols']} symbols · {st['edges']} links")
        self.ui.show_markdown("Project Graph Map (.autofix/docs/project-graph.md)", graph["full_markdown"])

    def c_md(self, rest: str):
        items = self.session.reports.list_md_files()
        if not items:
            self.ui.info("no agent .md files created yet — run a request first")
            return
        if not rest:
            lines = [
                f"  {i}. [{stage:<9}] {p.name}  ({p.relative_to(self.root).as_posix()})"
                for i, (stage, p) in enumerate(items, 1)
            ]
            self.ui.text("  Agent Markdown reports (use `/md <name|#>` or click in the right sidebar):\n" + "\n".join(lines))
            return
        found = self.session.reports.read_md(rest)
        if not found:
            self.ui.warn(f"no agent .md matching '{rest}' (type /md to list available files)")
            return
        stage, path, content = found
        rel = path.relative_to(self.root).as_posix() if path.is_relative_to(self.root) else path.name
        self.ui.show_markdown(f"{stage} Agent · {rel}", content)

    def c_pr(self, rest: str):
        if rest.startswith("doc ") or rest == "doc" or "--doc-only" in rest:
            cleaned = rest.removeprefix("doc").replace("--doc-only", "").strip()
            raw_title, _, _ = parse_pr_args(cleaned)
            doc_path, _ = write_pr_documentation(self.root, self.session, title=raw_title)
            rel = doc_path.relative_to(self.root).as_posix()
            self.ui.ok(f"PR documentation written → {rel}")
            self.ui.show_markdown(f"PR Documentation · {rel}", doc_path.read_text(encoding="utf-8", errors="replace"))
            return
        create_pull_request(self.root, self.session, self.ui, rest=rest)

    def c_docs(self, rest):
        if rest == "reload":
            self.agent.set_system_prompt(build_system_prompt(self.root, self.cfg, self.policy.mode))
            self.ui.ok("reloaded AUTOFIX.md and docs")
        docs = docs_index(self.root)
        if not docs:
            self.ui.info("no docs in .autofix/docs/")
        for name, heading, size in docs:
            self.ui.text(f"  {name}  ·  {heading}  ·  {size} B")

    def c_mode(self, rest):
        if rest not in MODES:
            self.ui.info(f"mode is '{self.policy.mode}'. Use /mode ask|auto|readonly")
            return
        self.policy.mode = rest
        self.agent.set_system_prompt(build_system_prompt(self.root, self.cfg, rest))
        self.session.log_event("mode", mode=rest)
        self.ui.mode_changed(rest)
        self.ui.ok(f"mode → {rest}")

    def c_model(self, _):
        m = self.cfg["model"]
        used = self.agent.last_prompt_tokens or self.agent.estimated_tokens()
        self.ui.text(f"  model    {m['name']}\n  server   {m['base_url']}\n"
              f"  context  ~{used:,} / {m['context']:,} tokens\n  mode     {self.policy.mode}\n"
              f"  log      {self.session.log_path.relative_to(self.root).as_posix()}")

    def c_clear(self, _):
        self.agent.reset()
        self.session.log_event("clear")
        self.ui.ok("new conversation (file changes are kept)")

    def c_commit(self, rest):
        if not ((self.root / ".git").exists() and shutil.which("git")):
            self.ui.warn("not a git repository")
            return
        files = self.session.changed_files()
        if not files:
            self.ui.info("no changes this session to commit")
            return
        try:
            msg = " ".join(shlex.split(rest)) if rest else ""
        except ValueError:
            msg = rest.strip("\"'")
        if not msg:
            self.ui.warn('usage: /commit "message"')
            return
        add_argv = ["git", "add", "-A", "--", *files]
        commit_argv = ["git", "commit", "-m", msg, "--", *files]
        self.ui.text(
            f'  commit message: "{msg}"\n'
            f"  files changed this session (only these are staged):\n"
            + "\n".join(f"    {f}" for f in files)
            + f"\n  background commands to run:\n"
            f"    $ {format_cmd(add_argv)}\n"
            f"    $ {format_cmd(commit_argv)}"
        )
        ok, _ = self.ui.confirm("commit?")
        self.session.log_event("decision", tool="commit", target=msg, approved=ok, feedback="", by="user")
        if not ok:
            self.ui.info("commit cancelled")
            return
        run_visible_cmd(add_argv, self.root, self.ui, self.session)
        # pathspec = commit only these files, even if the user had other things staged
        res = run_visible_cmd(commit_argv, self.root, self.ui, self.session)
        out = (res.stdout or res.stderr).strip()
        (self.ui.ok if res.returncode == 0 else self.ui.error)(out.splitlines()[0] if out else "done")
        self.session.log_event("commit", message=msg, files=files, ok=res.returncode == 0)

    def c_exit(self, _):
        return "exit"
