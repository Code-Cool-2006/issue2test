"""Full-screen Cyber-HUD terminal UI (default when running `autofix` in a real terminal).

Layout:  pill status header · left workspace (summary card, timestamped log, segmented progress bar)
         · right HUD stack (PIPELINE, AGENT DOCS, BUDGET, GIT STATUS, GUARDRAILS)
         · bordered `autofix ❯` prompt + F1-F4 hotkey bar.

The agent runs in a worker thread; every UI call from that thread is marshalled to the app with
call_from_thread. confirm() blocks the worker until the user answers in the input box.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from rich import box
from rich.panel import Panel
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, Label, OptionList, RichLog, Static
from textual.widgets.option_list import Option

from .graph import build_project_graph
from .prompt import docs_index, load_autofix_md
from .reports import PIPELINE_STAGES
from .server import health_url, is_up, resolve_model_name
from .ui import UI

# ---- Cyber-HUD palette --------------------------------------------------------
BG = "#0a1018"
SURFACE = "#0f1724"
CARD_BG = "#121d2d"
FG = "#e6f1ff"
DIM = "#6f86a3"
BORDER = "#1e4b6e"
BORDER_BRIGHT = "#00d8ff"
CYAN = "#00e5ff"
BLUE = "#6bb6ff"
PURPLE = "#b87cff"
MAGENTA = "#ff5ca8"
GREEN = "#2ee68a"
YELLOW = "#f5b841"
RED = "#ff5c77"
CHIP_BG = "#17263a"

STAGES = list(PIPELINE_STAGES)
STAGE_OF_TOOL = {
    "list_files": "Locator", "read_file": "Locator", "search": "Locator", "read_doc": "Locator",
    "git_diff": "Locator", "edit_file": "Generator", "write_file": "Generator",
    "run_command": "Executor", "create_pr": "Executor",
}
HUD_BADGE = {
    "pending": ("[WAIT]", DIM, "░"),
    "active": ("[RUN ]", CYAN, "▓"),
    "done": ("[DONE]", GREEN, "█"),
    "failed": ("[FAIL]", RED, "█"),
}
STEP_MARK = {
    "pending": ("[ ]", DIM),
    "active": ("[↻]", CYAN),
    "done": ("[✓]", GREEN),
    "failed": ("[✗]", RED),
}
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
PLACEHOLDER = "Describe changes, click an AGENT DOC, or type /pr, /md, /diff, /help…"


def _short(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _bar(ratio: float, width: int = 8) -> str:
    ratio = max(0.0, min(1.0, ratio))
    filled = int(round(ratio * width))
    return ("█" * filled) + ("░" * (width - filled))


def git_stats(root: Path) -> dict:
    """Inspect current repository branch, dirty/staged/untracked counts, and tracked file count."""
    if not ((root / ".git").exists() and shutil.which("git")):
        return {"is_repo": False}
    try:
        branch = subprocess.run(
            ["git", "-c", "safe.directory=*", "branch", "--show-current"],
            cwd=root, capture_output=True, text=True, timeout=5,
        ).stdout.strip() or "detached"
        porcelain = subprocess.run(
            ["git", "-c", "safe.directory=*", "status", "--porcelain"],
            cwd=root, capture_output=True, text=True, timeout=5,
        ).stdout.splitlines()
        tracked = len(subprocess.run(
            ["git", "-c", "safe.directory=*", "ls-files"],
            cwd=root, capture_output=True, text=True, timeout=5,
        ).stdout.splitlines())
    except Exception:
        return {"is_repo": False, "error": True}

    staged = modified = untracked = 0
    for line in porcelain:
        if len(line) < 2:
            continue
        x, y = line[0], line[1]
        if x == "?" and y == "?":
            untracked += 1
        else:
            if x != " ":
                staged += 1
            if y != " ":
                modified += 1
    return {
        "is_repo": True,
        "branch": branch,
        "staged": staged,
        "modified": modified,
        "untracked": untracked,
        "tracked": tracked,
        "clean": (staged + modified + untracked) == 0,
    }


def _failed(name: str, result: str) -> bool:
    first = result.splitlines()[0] if result else ""
    if first.startswith(("DENIED", "ERROR")):
        return True
    return name == "run_command" and first.startswith("exit code ") and first != "exit code 0"


def describe(name: str, args: dict, result: str) -> str:
    lines = [l for l in result.splitlines() if l.strip()]
    first = lines[0] if lines else ""
    if first.startswith(("DENIED", "ERROR")):
        return first[:110]
    if name == "read_file":
        m = re.search(r"of (\d+)\)", first)
        return f"read {args.get('path')}" + (f" ({m.group(1)} lines)" if m else "")
    if name == "search":
        return f'searched "{args.get("query", "")}" → {first}'
    if name == "list_files":
        return f"listed {first}"
    if name == "read_doc":
        return f"read doc {args.get('name')}"
    if name == "git_diff":
        return "checked uncommitted changes"
    if name in ("edit_file", "write_file"):
        return first.removeprefix("OK: ")
    if name == "run_command":
        last = lines[-1].strip() if len(lines) > 1 else ""
        return f"{args.get('cmd')} → {first}" + (f" · {last[:60]}" if last else "")
    if name == "create_pr":
        return first.removeprefix("OK: ")
    return first[:110]


class TuiUI(UI):
    """Same interface as the plain UI; forwards everything to the Textual app."""

    def __init__(self, app: "AutofixApp"):
        super().__init__(interactive=True)
        self.app = app
        self._last_args: dict = {}

    def _call(self, fn, *args):
        if threading.get_ident() == self.app.main_thread_id:
            fn(*args)
        else:
            self.app.call_from_thread(fn, *args)

    # status lines
    def ok(self, msg): self._call(self.app.log_status, "ok", msg)
    def info(self, msg): self._call(self.app.log_status, "info", msg)
    def warn(self, msg): self._call(self.app.log_status, "warn", msg)
    def error(self, msg): self._call(self.app.log_status, "error", msg)
    def text(self, msg): self._call(self.app.log_plain, msg)
    def narrate(self, msg): self._call(self.app.log_narration, msg)
    def banner(self, version): pass

    # model output
    def answer(self, text): self._call(self.app.log_answer, text)
    def show_diff(self, title, diff): self._call(self.app.log_diff, title, diff)
    def show_markdown(self, title, content): self._call(self.app.log_markdown, title, content)

    def tool_start(self, name, args):
        self._last_args = args
        self._call(self.app.stage_start, name, args)

    def tool_end(self, name, result):
        self._call(self.app.stage_end, name, self._last_args, result)

    # progress hooks
    def turn_started(self, request): self._call(self.app.turn_started, request)
    def progress(self, **stats): self._call(self.app.update_budget, stats)
    def turn_finished(self): self._call(self.app.turn_finished)
    def mode_changed(self, mode): self._call(self.app.refresh_guardrails)
    def stage_event(self, stage, state, desc=""): self._call(self.app.on_stage_event, stage, state, desc)
    def agent_doc_updated(self, stage, path): self._call(self.app.refresh_agent_docs)

    def confirm(self, question: str) -> tuple[bool, str]:
        done = threading.Event()
        box_: dict = {}

        def answer(value: str) -> None:
            box_["value"] = value
            done.set()

        self._call(self.app.ask, question, answer)
        done.wait()
        reply = box_.get("value", "").strip()
        ok = reply.lower() in ("y", "yes")
        if ok or reply.lower() in ("n", "no", ""):
            result = (ok, "")
        else:
            result = (False, reply)
        self._call(self.app.answered, question, result)
        return result

    @contextmanager
    def thinking(self, label: str = "thinking"):
        self._call(self.app.set_activity, label)
        try:
            yield
        finally:
            self._call(self.app.set_activity, None)


class AutofixApp(App):
    TITLE = "autofix cli"
    CSS = f"""
    Screen {{ background: {BG}; color: {FG}; }}
    #header {{ height: 1; padding: 0 1; background: {SURFACE}; color: {FG}; }}
    #rule {{ height: 1; color: {BORDER}; padding: 0 1; }}
    #body {{ height: 1fr; padding: 0 1; }}
    #main {{ width: 1fr; border: round {BORDER_BRIGHT}; padding: 0 1; background: {SURFACE};
             border-title-color: {CYAN}; border-title-style: bold; }}
    #title {{ height: auto; border: round {GREEN}; background: {CARD_BG}; padding: 0 1;
              margin-bottom: 1; border-title-color: {GREEN}; border-title-style: bold; }}
    #log {{ height: 1fr; background: {SURFACE}; scrollbar-size-vertical: 1; scrollbar-background: {BG};
            scrollbar-color: {BORDER_BRIGHT}; }}
    #activity {{ height: 3; border: round {BORDER_BRIGHT}; background: {CARD_BG}; padding: 0 1;
                 margin-top: 1; color: {CYAN}; }}
    #side {{ width: 34; margin-left: 1; background: {BG}; overflow-y: auto;
             scrollbar-size-vertical: 1; scrollbar-background: {BG}; scrollbar-color: {BORDER}; }}
    .hud-card {{ height: auto; border: round {BORDER_BRIGHT}; background: {SURFACE}; padding: 0 1;
                 margin-bottom: 1; border-title-color: {CYAN}; border-title-style: bold; }}
    #git-card {{ border: round {BLUE}; border-title-color: {BLUE}; }}
    #guards-card {{ border: round {GREEN}; border-title-color: {GREEN}; }}
    #pipeline, #budget, #guards, #git-status {{ height: auto; }}
    #agent-docs {{ height: auto; max-height: 7; border: none; padding: 0; background: {SURFACE}; color: {FG};
                   scrollbar-size-vertical: 1; scrollbar-background: {SURFACE}; scrollbar-color: {BORDER}; }}
    #agent-docs:focus {{ border: none; }}
    #agent-docs > .option-list--option-highlighted {{ background: {CHIP_BG}; color: {CYAN}; }}
    #prompt-row {{ height: 3; margin: 0 1; border: round {BORDER_BRIGHT}; background: {SURFACE}; padding: 0 1; }}
    #prompt-label {{ width: auto; color: {CYAN}; text-style: bold; padding-top: 0; }}
    #input {{ border: none; height: 1; padding: 0 1; background: {SURFACE}; color: {FG}; }}
    #input:focus {{ border: none; }}
    #footer-keys {{ height: 1; padding: 0 2; color: {DIM}; }}
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False, priority=True),
        Binding("ctrl+q", "quit", "Quit", show=False, priority=True),
        Binding("ctrl+l", "clear_log", "Clear", show=False, priority=True),
        Binding("f1", "quick_cmd('/help')", "Help", show=False, priority=True),
        Binding("f2", "quick_cmd('/pr')", "PR", show=False, priority=True),
        Binding("f3", "quick_cmd('/md')", "Docs", show=False, priority=True),
        Binding("f4", "quick_cmd('/diff')", "Diff", show=False, priority=True),
    ]

    def __init__(self, *, agent, repl, policy, session, cfg, root: Path, version: str, startup: list):
        super().__init__()
        self.agent, self.repl, self.policy, self.session, self.cfg = agent, repl, policy, session, cfg
        self.root, self.version, self.startup = root, version, startup
        self.main_thread_id = threading.get_ident()
        self.ui = TuiUI(self)
        for obj in (agent, agent.toolbox, repl):
            obj.ui = self.ui
        self.session.reports.add_listener(self.ui.agent_doc_updated)
        self.busy = False
        self.pending_answer = None
        self.stage_state = {s: "pending" for s in STAGES}
        self.had_failure = False
        self.budget = {"turn": 0, "max_turns": cfg["limits"]["max_turns_per_request"],
                       "tokens": 0, "context": cfg["model"]["context"],
                       "retries": 0, "max_retries": cfg["limits"].get("max_retries", 3)}
        self.activity: str | None = None
        self.activity_started = 0.0
        self.frame = 0
        self.current_request: str | None = None
        self._git_info: dict = {}

    # ---- layout -------------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Static(id="header")
        yield Static(id="rule")
        with Horizontal(id="body"):
            with Vertical(id="main"):
                yield Static(id="title")
                yield RichLog(id="log", wrap=True, markup=False, highlight=False, auto_scroll=True)
                yield Static(id="activity")
            with Vertical(id="side"):
                with Vertical(id="pipe-card", classes="hud-card"):
                    yield Static(id="pipeline")
                with Vertical(id="docs-card", classes="hud-card"):
                    yield OptionList(id="agent-docs")
                with Vertical(id="budget-card", classes="hud-card"):
                    yield Static(id="budget")
                with Vertical(id="git-card", classes="hud-card"):
                    yield Static(id="git-status")
                with Vertical(id="guards-card", classes="hud-card"):
                    yield Static(id="guards")
        with Horizontal(id="prompt-row"):
            yield Label("autofix ❯", id="prompt-label")
            yield Input(placeholder=PLACEHOLDER, id="input")
        yield Static(id="footer-keys")

    def on_mount(self) -> None:
        self.main_thread_id = threading.get_ident()
        self.query_one("#main").border_title = f"{self.root.name.upper()} // WORKSPACE"
        self.query_one("#title").border_title = self.root.name.upper()
        self.query_one("#pipe-card").border_title = "PIPELINE"
        self.query_one("#docs-card").border_title = "AGENT DOCS (.md)"
        self.query_one("#budget-card").border_title = "BUDGET"
        self.query_one("#git-card").border_title = "GIT STATUS"
        self.query_one("#guards-card").border_title = "GUARDRAILS"
        self.query_one("#rule", Static).update("─" * 400)
        self.render_footer()
        self.refresh_git_status()
        self.render_workspace_card()
        self.render_pipeline()
        self.refresh_agent_docs()
        self.render_budget()
        self.refresh_guardrails()
        for kind, msg in self.startup:
            self.log_status(kind, msg)
        self.log_plain("")
        self.set_interval(0.1, self.tick)
        self.query_one("#input", Input).focus()
        if not is_up(health_url(self.cfg)):
            self.set_activity("loading model server in background")
            self.run_worker(self._watch_server_ready, thread=True, group="server_watch")

    def _watch_server_ready(self) -> None:
        url = health_url(self.cfg)
        deadline = time.time() + float(self.cfg["server"].get("startup_timeout_sec", 180))
        while time.time() < deadline:
            if is_up(url):
                resolve_model_name(self.cfg, self.ui)
                self.call_from_thread(self._on_server_ready)
                return
            time.sleep(0.5)
        self.call_from_thread(self.set_activity, None)

    def _on_server_ready(self) -> None:
        self.render_header()
        self.render_workspace_card()
        self.log_status("ok", f"model server ready ({self.cfg['model']['name']})")
        if not self.busy:
            self.set_activity(None)

    # ---- header / workspace card / sidebar ---------------------------------
    def render_footer(self) -> None:
        t = Text()
        for key, lbl in [
            ("F1", "Help"), ("F2", "/pr"), ("F3", "/md"), ("F4", "/diff"),
            ("Esc", "Cancel"), ("Ctrl+L", "Clear"), ("Ctrl+Q", "Exit"),
        ]:
            t.append(f"[{key}]", style=f"bold {CYAN}")
            t.append(f" {lbl}  ", style=DIM)
        self.query_one("#footer-keys", Static).update(t)

    def render_header(self) -> None:
        m = self.cfg["model"]
        host = urlparse(m["base_url"]).netloc or m["base_url"]
        gs = getattr(self, "_git_info", None)
        t = Text()
        t.append(f" AUTOFIX CLI v{self.version} ", style=f"bold {BG} on {CYAN}")
        t.append(" ")
        t.append(f" Model: {m['name']} ({host}) ", style=f"{FG} on {CHIP_BG}")
        t.append(" ")
        t.append(f" Mode: {self.policy.mode} ", style=f"{MAGENTA} on {CHIP_BG}")
        t.append(" ")
        t.append(" Env: Scrubbed ", style=f"{GREEN} on {CHIP_BG}")
        t.append(" ")
        t.append(f" Project: {self.root.name} ", style=f"{YELLOW} on {CHIP_BG}")
        if gs and gs.get("is_repo"):
            total_dirty = gs["staged"] + gs["modified"] + gs["untracked"]
            state = "clean" if gs["clean"] else f"{total_dirty} changed"
            t.append(" ")
            t.append(f" Git: {gs['branch']} ({state}) ", style=f"{CYAN} on {CHIP_BG}")
        t.append(f"  {datetime.now().strftime('%I:%M %p')}", style=DIM)
        t.no_wrap = True
        t.overflow = "ellipsis"
        self.query_one("#header", Static).update(t)

    def render_workspace_card(self) -> None:
        m = self.cfg["model"]
        host = urlparse(m["base_url"]).netloc or m["base_url"]
        gs = getattr(self, "_git_info", {})
        has_md = bool(load_autofix_md(self.root))
        n_docs = len(docs_index(self.root))

        badge = "[WORKING]" if self.busy else ("[LOADING]" if self.activity else "[READY]")
        badge_col = YELLOW if self.busy or self.activity else GREEN

        t = Text()
        if self.current_request:
            t.append("❯ Request: ", style=f"bold {CYAN}")
            t.append(f"{self.current_request[:72]}  ", style=f"bold {FG}")
            t.append(badge + "\n", style=f"bold {badge_col}")
        else:
            t.append("✓ Project: ", style=GREEN)
            t.append(f"{str(self.root)[:56]} ", style=FG)
            if gs.get("is_repo"):
                t.append(f"[{gs['branch']}] ", style=CYAN)
            t.append(badge + "\n", style=f"bold {badge_col}")

        t.append("✓ Docs:    ", style=GREEN)
        t.append(f".autofix/ (AUTOFIX.md {'yes' if has_md else 'missing'}, +{n_docs} docs)", style=FG)
        if not hasattr(self, "_graph_stats"):
            self._graph_stats = build_project_graph(self.root, policy=self.policy)["stats"]
        gst = self._graph_stats
        t.append("   ◈ Graph: ", style=PURPLE)
        t.append(f"{gst['modules']} mod · {gst['edges']} links\n", style=DIM)
        t.append("● Model:   ", style=CYAN)
        t.append(f"{m['name']} ({host})", style=DIM)
        self.query_one("#title", Static).update(t)

    def render_pipeline(self) -> None:
        t = Text()
        for i, stage in enumerate(STAGES):
            state = self.stage_state[stage]
            badge, color, bar_ch = HUD_BADGE[state]
            branch = "└─ " if i == len(STAGES) - 1 else "├─ "
            t.append(branch, style=DIM)
            t.append(f"{stage:<10}", style=FG if state == "pending" else f"bold {color}")
            bar = bar_ch * 6 if state in ("done", "failed") else ("▓▓▓░░░" if state == "active" else "░░░░░░")
            t.append(f" {bar} ", style=color)
            t.append(badge, style=f"bold {color}" if state != "pending" else DIM)
            if i < len(STAGES) - 1:
                t.append("\n")
        self.query_one("#pipeline", Static).update(t)

    def render_budget(self) -> None:
        b = self.budget
        t = Text()
        t_ratio = b["turn"] / max(1, b["max_turns"])
        k_ratio = b["tokens"] / max(1, b["context"])
        r_ratio = b["retries"] / max(1, b["max_retries"])

        t.append(f"Turns:  {b['turn']:>2}/{b['max_turns']:<2} ", style=RED if b["turn"] >= b["max_turns"] else FG)
        t.append(_bar(t_ratio, 6) + f" {int(t_ratio * 100):>3}%\n", style=CYAN if t_ratio < 0.8 else RED)

        t.append(f"Tokens: {_short(b['tokens']):>4}/{_short(b['context']):<4}",
                 style=RED if k_ratio >= 0.8 else FG)
        t.append(" " + _bar(k_ratio, 6) + f" {int(k_ratio * 100):>3}%\n", style=BLUE if k_ratio < 0.8 else RED)

        r_style = RED if b["retries"] > b["max_retries"] else FG
        t.append(f"Retry:  {b['retries']:>2}/{b['max_retries']:<2} ", style=r_style)
        t.append(_bar(r_ratio, 6) + f" {int(min(1.0, r_ratio) * 100):>3}%", style=MAGENTA if b["retries"] else DIM)
        self.query_one("#budget", Static).update(t)

    def refresh_git_status(self) -> None:
        gs = git_stats(self.root)
        self._git_info = gs
        t = Text()
        if not gs.get("is_repo"):
            t.append("not a git repo\n", style=DIM)
            t.append(f"Undo:    {len(self.session._edits)} saved", style=FG)
        else:
            t.append("Branch:  ", style=DIM)
            t.append(f"{gs['branch'][:18]}\n", style=CYAN)
            t.append("State:   ", style=DIM)
            if gs["clean"]:
                t.append("clean\n", style=GREEN)
            else:
                bits = []
                if gs["modified"]:
                    bits.append(f"{gs['modified']} mod")
                if gs["staged"]:
                    bits.append(f"{gs['staged']} stg")
                if gs["untracked"]:
                    bits.append(f"{gs['untracked']} new")
                t.append(" · ".join(bits) + "\n", style=YELLOW)
            t.append("Tracked: ", style=DIM)
            t.append(f"{gs['tracked']} files", style=FG)
        self.query_one("#git-status", Static).update(t)
        self.render_header()
        self.render_workspace_card()

    def refresh_guardrails(self) -> None:
        t = Text()
        t.append("● ", style=CYAN)
        t.append(f"Mode: {self.policy.mode}\n", style=FG)
        t.append("● ", style=GREEN)
        t.append("Path Jail: ENABLED\n", style=FG)
        t.append("● ", style=GREEN)
        t.append("Secrets Scrubbed\n", style=FG)
        locks = [p for p in (".github/**", ".env") if p in self.policy.forbidden] + [".git/**"]
        for i, pat in enumerate(locks):
            t.append("🔒 ", style=YELLOW)
            t.append(f"{pat} Locked", style=FG)
            if i < len(locks) - 1:
                t.append("\n")
        self.query_one("#guards", Static).update(t)
        self.render_header()

    def refresh_agent_docs(self) -> None:
        widget = self.query_one("#agent-docs", OptionList)
        widget.clear_options()
        items = self.session.reports.list_md_files()
        if not items:
            widget.add_option(Option(Text(" (no .md files yet)", style=DIM), id="__empty__", disabled=True))
            return
        for stage, path in items:
            label = Text()
            label.append("▪ ", style=CYAN if stage != "PR" else GREEN)
            label.append(path.name, style=FG if stage != "PR" else f"bold {GREEN}")
            widget.add_option(Option(label, id=path.name))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        opt_id = event.option.id or ""
        if opt_id and opt_id != "__empty__":
            found = self.session.reports.read_md(opt_id)
            if found:
                stage, path, content = found
                rel = path.relative_to(self.root).as_posix() if path.is_relative_to(self.root) else path.name
                self.log_markdown(f"{stage} Agent · {rel}", content)
        self.query_one("#input", Input).focus()

    # ---- log helpers -------------------------------------------------------
    @property
    def log_widget(self) -> RichLog:
        return self.query_one("#log", RichLog)

    def _ts(self) -> str:
        return datetime.now().strftime("[%H:%M:%S] ")

    def log_status(self, kind: str, msg: str) -> None:
        tag_map = {
            "ok": ("[SYSTEM]", GREEN),
            "info": ("[INFO]  ", CYAN),
            "warn": ("[WARN]  ", YELLOW),
            "error": ("[ERROR] ", RED),
        }
        tag, color = tag_map[kind]
        t = Text()
        t.append(self._ts(), style=DIM)
        t.append(tag + " ", style=f"bold {color}")
        t.append(msg, style=DIM if kind == "info" else FG)
        self.log_widget.write(t)

    def log_plain(self, msg: str) -> None:
        self.log_widget.write(Text(msg, style=FG))

    def log_narration(self, msg: str) -> None:
        self.log_widget.write(Text(f"{self._ts()}[ANALYST] {msg}", style=f"italic {DIM}"))

    def log_answer(self, text: str) -> None:
        self.log_widget.write(Text(""))
        self.log_widget.write(Text((text or "").strip(), style=FG))
        self.log_widget.write(Text(""))

    def log_diff(self, title: str, diff: str) -> None:
        body = Text()
        lines = [l for l in diff.splitlines() if not l.startswith(("---", "+++"))]
        for i, line in enumerate(lines):
            if line.startswith("@@"):
                body.append(line, style=DIM)
            elif line.startswith("+"):
                body.append(line, style=GREEN)
            elif line.startswith("-"):
                body.append(line, style=RED)
            else:
                body.append(line, style=FG)
            if i < len(lines) - 1:
                body.append("\n")
        self.log_widget.write(Panel(body, box=box.ROUNDED, border_style=BORDER_BRIGHT, padding=(0, 1),
                                    title=Text(title, style=CYAN), title_align="left"))

    def log_markdown(self, title: str, content: str) -> None:
        body = Text()
        lines = content.strip().splitlines()
        in_diff = False
        for i, line in enumerate(lines):
            if line.startswith("```diff"):
                in_diff = True
                body.append(line, style=DIM)
            elif line.startswith("```"):
                in_diff = False
                body.append(line, style=DIM)
            elif in_diff and line.startswith("+") and not line.startswith("+++"):
                body.append(line, style=GREEN)
            elif in_diff and line.startswith("-") and not line.startswith("---"):
                body.append(line, style=RED)
            elif line.startswith("# "):
                body.append(line, style=f"bold {CYAN}")
            elif line.startswith(("## ", "### ")):
                body.append(line, style=f"bold {BLUE}")
            elif line.startswith("+ L"):
                body.append(line, style=GREEN)
            elif line.startswith("- L"):
                body.append(line, style=RED)
            else:
                body.append(line, style=FG)
            if i < len(lines) - 1:
                body.append("\n")
        self.log_widget.write(Panel(body, box=box.ROUNDED, border_style=BLUE, padding=(0, 1),
                                    title=Text(f"md: {title}", style=f"bold {CYAN}"), title_align="left"))

    def log_step(self, stage: str, state: str, desc: str) -> None:
        mark, color = STEP_MARK[state]
        t = Text()
        t.append(self._ts(), style=DIM)
        t.append(mark, style=color)
        t.append(" ")
        t.append(stage, style=f"bold {color}")
        t.append(" — ", style=DIM)
        t.append(desc, style=FG)
        self.log_widget.write(t)

    # ---- pipeline state ----------------------------------------------------
    def set_stage(self, stage: str, state: str) -> None:
        if state == "active":
            for s, st in self.stage_state.items():
                if st == "active" and s != stage:
                    self.stage_state[s] = "done"
        self.stage_state[stage] = state
        self.render_pipeline()

    def turn_started(self, request: str) -> None:
        self.stage_state = {s: "pending" for s in STAGES}
        self.had_failure = False
        self.current_request = request.splitlines()[0][:120]
        self.render_workspace_card()
        self.log_widget.write(Text(f"{self._ts()}❯ {request}", style=f"bold {CYAN}"))
        self.log_widget.write(Text(""))
        self.set_stage("Intake", "done")
        self.log_step("Intake", "done", "request received with AUTOFIX.md + docs index")

    def stage_for(self, name: str) -> str:
        stage = STAGE_OF_TOOL.get(name, "Locator")
        if stage == "Generator" and self.had_failure:
            return "Refiner"
        return stage

    def stage_start(self, name: str, args: dict) -> None:
        stage = self.stage_for(name)
        self.set_stage(stage, "active")
        target = args.get("path") or args.get("cmd") or args.get("query") or args.get("name") or ""
        verb = {"Locator": "looking at", "Generator": "writing", "Refiner": "revising",
                "Executor": "running"}.get(stage, "working on")
        self.current_tool_stage = stage
        self.current_target = target
        self.set_activity(f"{stage} — {verb} {target}".rstrip())

    def stage_end(self, name: str, args: dict, result: str) -> None:
        stage = getattr(self, "current_tool_stage", self.stage_for(name))
        failed = _failed(name, result)
        if result.startswith("DENIED by user"):
            self.set_stage("Approval", "failed")
            self.had_failure = True
        if name == "run_command" and failed:
            self.had_failure = True
        self.set_stage(stage, "failed" if failed else "done")
        self.log_step(stage, "failed" if failed else "done", describe(name, args, result))
        if name == "run_command" and failed:
            out = [l for l in result.splitlines()[1:] if l.strip()]
            for line in out[-8:]:
                self.log_widget.write(Text("    " + " ".join(line.split())[:150], style=DIM))
        self.log_widget.write(Text(""))
        self.refresh_git_status()
        self.set_activity(None)

    def on_stage_event(self, stage: str, state: str, desc: str = "") -> None:
        if stage in self.stage_state:
            self.set_stage(stage, state)
        if desc:
            self.log_step(stage, state, desc)
        if stage == "Validator":
            for s, st in self.stage_state.items():
                if st in ("pending", "active"):
                    self.stage_state[s] = "done"
            self.render_pipeline()

    def turn_finished(self) -> None:
        for s, st in self.stage_state.items():
            if st == "active":
                self.stage_state[s] = "done"
        self.render_pipeline()
        self.refresh_agent_docs()
        self.set_activity(None)

    def update_budget(self, stats: dict) -> None:
        self.budget.update({"turn": stats["turn"], "max_turns": stats["max_turns"], "tokens": stats["tokens"],
                            "context": stats["context"], "retries": stats["retries"],
                            "max_retries": stats["max_retries"]})
        self.render_budget()

    # ---- activity progress bar ---------------------------------------------
    def set_activity(self, label: str | None) -> None:
        self.activity = label
        self.activity_started = time.time()
        self.render_workspace_card()
        self.tick()

    def tick(self) -> None:
        try:
            widget = self.query_one("#activity", Static)
        except Exception:
            return
        if self.frame % 100 == 0:
            self.render_header()
        if self.pending_answer:
            widget.update(Text("[?] waiting for your answer below · y = yes · n = no · or type feedback", style=YELLOW))
            return
        if not self.activity:
            t = Text()
            t.append("● READY", style=f"bold {GREEN}")
            t.append("  [████████████████████████]  idle · type a task or /help", style=DIM)
            widget.update(t if not self.busy else Text(""))
            return
        self.frame += 1
        secs = int(time.time() - self.activity_started)
        width = 24
        pos = self.frame % (width + 1)
        bar = ("█" * pos) + ("░" * (width - pos))
        t = Text()
        t.append(f"{SPINNER[self.frame % len(SPINNER)]} {self.activity}…\n", style=f"bold {CYAN}")
        t.append(f"[{bar}] ", style=GREEN)
        t.append(f"{secs}s  [Esc: Cancel]", style=DIM)
        widget.update(t)

    # ---- asking the user ---------------------------------------------------
    def ask(self, question: str, callback) -> None:
        self.pending_answer = callback
        self.set_stage("Approval", "active")
        label = self.query_one("#prompt-label", Label)
        short = question if len(question) <= 44 else question[:40] + "…?"
        label.update(Text(f"{short} ❯", style=f"bold {YELLOW}"))
        inp = self.query_one("#input", Input)
        inp.placeholder = "y = yes · n = no · or type feedback for the model"
        inp.focus()
        self.tick()

    def answered(self, question: str, result: tuple[bool, str]) -> None:
        ok, feedback = result
        self.set_stage("Approval", "done" if ok else "failed")
        target = getattr(self, "current_target", "")
        msg = "approved" if ok else (f"rejected · feedback: {feedback}" if feedback else "rejected")
        self.log_step("Approval", "done" if ok else "failed", f"{msg} {target}".strip() if ok else f"{target} {msg}".strip())

    def _reset_prompt(self) -> None:
        self.query_one("#prompt-label", Label).update(Text("autofix ❯", style=f"bold {CYAN}"))
        self.query_one("#input", Input).placeholder = PLACEHOLDER

    # ---- input -------------------------------------------------------------
    def on_input_submitted(self, event: Input.Submitted) -> None:
        value = event.value.strip()
        event.input.value = ""
        self._submit_command(value)

    def _submit_command(self, value: str) -> None:
        if self.pending_answer:
            callback, self.pending_answer = self.pending_answer, None
            self._reset_prompt()
            callback(value)
            return
        if not value:
            return
        if value.lower() in ("/exit", "/quit"):
            self.action_quit_app()
            return
        if self.busy:
            self.log_status("warn", "still working — wait, or press Esc to cancel")
            return
        if value.lower() == "/clear":
            self.log_widget.clear()
            self.current_request = None
            self.stage_state = {s: "pending" for s in STAGES}
            self.render_pipeline()
            self.render_workspace_card()
        elif value.startswith("/"):
            self.log_widget.write(Text(f"{self._ts()}❯ {value}", style=f"bold {CYAN}"))
        self.busy = True
        self.render_workspace_card()
        self.run_worker(lambda: self._work(value), thread=True, exclusive=True, group="agent")

    def _work(self, value: str) -> None:
        try:
            if value.startswith("/"):
                self.repl.slash(value)
            else:
                self.agent.turn(value)
        except Exception as e:
            self.ui.error(f"{type(e).__name__}: {e}")
        finally:
            try:
                self.call_from_thread(self._work_done, value)
            except RuntimeError:
                pass

    def _work_done(self, value: str) -> None:
        self.busy = False
        self.set_activity(None)
        if value.strip().lower().startswith("/graph"):
            self._graph_stats = build_project_graph(self.root, policy=self.policy)["stats"]
        self.refresh_git_status()
        if not value.startswith("/"):
            files, added, removed = self.session.stats()
            if files:
                self.log_status("info", f"session changes: {files} file(s) (+{added} -{removed}) · "
                                        "/diff to review · /undo to revert")

    # ---- actions -----------------------------------------------------------
    def action_quick_cmd(self, cmd: str) -> None:
        if not self.pending_answer and not self.busy:
            self._submit_command(cmd)

    def action_cancel(self) -> None:
        if self.pending_answer:
            callback, self.pending_answer = self.pending_answer, None
            self._reset_prompt()
            callback("n")
        elif self.busy:
            self.agent.cancel()
            self.set_activity("cancelling")

    def action_clear_log(self) -> None:
        self.log_widget.clear()

    def action_quit_app(self) -> None:
        self.agent.cancel()
        if self.pending_answer:
            callback, self.pending_answer = self.pending_answer, None
            callback("n")
        self.exit()

    def action_quit(self) -> None:
        self.action_quit_app()
