"""Entry point: `autofix` (chat) and `autofix init` (create .autofix/)."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__
from .agent import Agent, make_client
from .config import AUTOFIX_DIR, find_project_root, load_config
from .policy import Policy
from .prompt import AUTOFIX_MD_WARN_CHARS, build_system_prompt, docs_index, load_autofix_md
from .repl import Repl
from .server import ensure_model_server, is_up, resolve_model_name, stop_server
from .session import Session
from .templates import AUTOFIX_BAT, AUTOFIX_MD, CONFIG_TOML, DOCS_README, GITIGNORE_LINES
from .tools import Toolbox
from .ui import UI


def cmd_init(path: Path, ui: UI) -> int:
    root = path.resolve()
    d = root / AUTOFIX_DIR
    (d / "docs").mkdir(parents=True, exist_ok=True)
    test_cmd = "python -m pytest -q"
    written = []
    for rel, content in [
        ("AUTOFIX.md", AUTOFIX_MD.format(name=root.name, test_command=test_cmd)),
        ("config.toml", CONFIG_TOML.replace("{test_command}", test_cmd)),
        ("docs/README.md", DOCS_README),
    ]:
        target = d / rel
        if target.exists():
            ui.info(f"kept existing {AUTOFIX_DIR}/{rel}")
        else:
            target.write_text(content, encoding="utf-8")
            written.append(f"{AUTOFIX_DIR}/{rel}")
    bat_path = root / "autofix.bat"
    py_exe = Path(sys.executable).resolve()
    bat_content = AUTOFIX_BAT.format(scripts_dir=str(py_exe.parent), python_exe=str(py_exe))
    if bat_path.exists():
        ui.info("kept existing autofix.bat")
    else:
        bat_path.write_text(bat_content, encoding="utf-8")
        written.append("autofix.bat")
    gi = root / ".gitignore"
    existing = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    missing = [l for l in GITIGNORE_LINES if l not in existing]
    if missing:
        with open(gi, "a", encoding="utf-8") as fh:
            if existing and existing[-1].strip():
                fh.write("\n")
            fh.write("# autofix\n" + "\n".join(missing) + "\n")
        written.append(".gitignore (autofix lines)")
    for w in written:
        ui.ok(f"created {w}")
    ui.info("next: edit .autofix/AUTOFIX.md and the [server] paths in .autofix/config.toml, then run `autofix`")
    return 0


def git_summary(root: Path) -> str:
    if not ((root / ".git").exists() and shutil.which("git")):
        return "not a git repo (changes are still backed up for /undo)"
    try:
        branch = subprocess.run(["git", "branch", "--show-current"], cwd=root, capture_output=True,
                                text=True, timeout=10).stdout.strip() or "detached"
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True,
                               text=True, timeout=10).stdout.strip()
        count = len(subprocess.run(["git", "ls-files"], cwd=root, capture_output=True,
                                   text=True, timeout=10).stdout.splitlines())
    except Exception:
        return "git status unavailable"
    return f"git {'has uncommitted changes' if dirty else 'clean'}, branch {branch} · {count} tracked files"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="autofix", description="Chat with your own model about this project.")
    parser.add_argument("command", nargs="?", choices=["init"], help="init: create .autofix/ in this folder")
    parser.add_argument("--auto", action="store_true", help="apply edits without asking")
    parser.add_argument("--readonly", action="store_true", help="never change files")
    parser.add_argument("--plain", action="store_true", help="line-by-line output instead of the full-screen UI")
    parser.add_argument("--no-start", action="store_true", help="do not auto-start the model server")
    parser.add_argument("--base-url", help="override [model] base_url")
    parser.add_argument("--model", help="override [model] name")
    parser.add_argument("--version", action="version", version=f"autofix {__version__}")
    args = parser.parse_args(argv)

    ui = UI()
    if args.command == "init":
        return cmd_init(Path.cwd(), ui)

    root, has_dir = find_project_root()
    cfg = load_config(root)
    if args.base_url:
        cfg["model"]["base_url"] = args.base_url
        cfg["server"]["health_url"] = ""  # derive it from the new URL
    if args.model:
        cfg["model"]["name"] = args.model
    if args.auto:
        cfg["permissions"]["mode"] = "auto"
    if args.readonly:
        cfg["permissions"]["mode"] = "readonly"

    ui.banner(__version__)
    ui.ok(f"project: {root}")
    if has_dir:
        md = load_autofix_md(root)
        ui.ok(f"found {AUTOFIX_DIR}/ (AUTOFIX.md {'yes' if md else 'missing'} + {len(docs_index(root))} docs)")
        if len(md) > AUTOFIX_MD_WARN_CHARS:
            ui.warn(f"AUTOFIX.md is long (~{len(md) // 4} tokens); keep it under ~1,500 so the model has room")
    else:
        ui.warn(f"no {AUTOFIX_DIR}/ folder here; using defaults (run `autofix init` to create one)")
    # Build system prompt (also indexes the compact project graph map)
    sys_prompt = build_system_prompt(root, cfg, policy_mode := cfg["permissions"]["mode"])

    proc = ensure_model_server(cfg, root, ui, allow_start=not args.no_start, wait=False)
    server_ready = is_up(cfg["model"]["base_url"].rstrip("/").removesuffix("/v1") + "/health")
    if server_ready or proc is None:
        resolve_model_name(cfg, ui)
    ui.ok(git_summary(root))

    policy = Policy(root, cfg)
    session = Session(root, meta={"model": cfg["model"]["name"], "base_url": cfg["model"]["base_url"],
                                  "project": root.name, "mode": policy.mode, "version": __version__})
    toolbox = Toolbox(root, cfg, policy, session, ui)
    agent = Agent(make_client(cfg), cfg, toolbox, session, ui, sys_prompt)
    agent.waiting_for_server = (proc is not None and not server_ready)
    ui.info(f"model {cfg['model']['name']} · mode {policy.mode}\n")

    repl = Repl(agent, policy, session, cfg, ui)
    use_tui = not args.plain and sys.stdin.isatty() and sys.stdout.isatty()
    if use_tui:
        try:
            from .tui import AutofixApp
        except ImportError:
            ui.warn("full-screen UI needs the 'textual' package (pip install textual); using plain mode")
            use_tui = False
    try:
        if use_tui:
            sys.stdout.write(f"\033]0;autofix — {root}\007")  # terminal window title
            sys.stdout.flush()
            AutofixApp(agent=agent, repl=repl, policy=policy, session=session, cfg=cfg, root=root,
                       version=__version__, startup=list(ui.history)).run()
            ui = repl.ui = agent.ui = toolbox.ui = UI()  # back to plain output for the exit lines
        else:
            repl.run()
    finally:
        if session.log_path.exists():
            ui.info(f"session saved → {session.log_path.relative_to(root).as_posix()}")
        if cfg["server"].get("stop_on_exit"):
            stop_server(proc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
