"""Everything printed to the terminal goes through here."""

from __future__ import annotations

import os
import sys
import threading
import time
from contextlib import contextmanager

if os.name == "nt":
    os.system("")  # turns on ANSI colours in the Windows 10+ console

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:
        pass

_USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _USE_COLOR else text


def dim(t: str) -> str: return _c("2", t)
def bold(t: str) -> str: return _c("1", t)
def red(t: str) -> str: return _c("31", t)
def green(t: str) -> str: return _c("32", t)
def yellow(t: str) -> str: return _c("33", t)
def cyan(t: str) -> str: return _c("36", t)


TOOL_VERBS = {
    "list_files": "listing",
    "read_file": "reading",
    "search": "searching",
    "read_doc": "reading doc",
    "edit_file": "editing",
    "write_file": "creating",
    "run_command": "running",
    "git_diff": "checking changes",
    "create_pr": "creating PR",
}


class UI:
    """Plain line-by-line terminal UI (`autofix --plain`). The full-screen UI lives in tui.py."""

    def __init__(self, interactive: bool | None = None):
        self.interactive = sys.stdin.isatty() if interactive is None else interactive
        self.history: list[tuple[str, str]] = []  # startup lines, replayed by the full-screen UI

    # ---- status lines -------------------------------------------------
    def ok(self, msg: str) -> None:
        self.history.append(("ok", msg)); print(f"  {green('✓')} {msg}")

    def info(self, msg: str) -> None:
        self.history.append(("info", msg)); print(f"  {dim(msg)}")

    def warn(self, msg: str) -> None:
        self.history.append(("warn", msg)); print(f"  {yellow('!')} {msg}")

    def error(self, msg: str) -> None:
        self.history.append(("error", msg)); print(f"  {red('✗')} {msg}")

    def text(self, msg: str) -> None:
        print(msg)

    # ---- hooks used by the full-screen UI (no-ops here) ------------------
    def narrate(self, msg: str) -> None:
        print(f"  {dim(msg)}")

    def turn_started(self, request: str) -> None: pass
    def progress(self, **stats) -> None: pass
    def turn_finished(self) -> None: pass
    def mode_changed(self, mode: str) -> None: pass
    def stage_event(self, stage: str, state: str, desc: str = "") -> None: pass
    def agent_doc_updated(self, stage: str, path) -> None: pass

    def show_markdown(self, title: str, content: str) -> None:
        print(f"\n  {dim('── ' + title + ' ' + '─' * max(4, 50 - len(title)))}")
        for line in content.splitlines():
            if line.startswith("#"):
                print(f"  {bold(cyan(line))}")
            elif line.startswith("+") and not line.startswith("+++"):
                print(f"  {green(line)}")
            elif line.startswith("-") and not line.startswith("--- "):
                print(f"  {line}")
            else:
                print(f"  {line}")
        print(f"  {dim('─' * 54)}")

    def banner(self, version: str) -> None:
        print(bold(f"\nautofix {version}") + dim("  · /help for commands · /exit to quit\n"))

    # ---- model output ---------------------------------------------------
    def answer(self, text: str) -> None:
        text = (text or "").strip()
        if text:
            print()
            for line in text.splitlines():
                print(f"  {line}")
            print()

    def tool_start(self, name: str, args: dict) -> None:
        verb = TOOL_VERBS.get(name, name)
        target = args.get("path") or args.get("cmd") or args.get("query") or args.get("name") or ""
        if name == "search" and args.get("path"):
            target = f'"{args.get("query", "")}" in {args["path"]}'
        elif name == "search":
            target = f'"{args.get("query", "")}"'
        print(f"  {cyan('●')} {verb} {target}".rstrip())

    def tool_end(self, name: str, result: str) -> None:
        if name in ("read_file", "read_doc", "list_files", "git_diff"):
            first = result.splitlines()[0] if result else ""
            print(f"    {dim(first[:120])}")
        elif name in ("run_command", "search"):
            lines = result.splitlines()
            shown = lines[-15:] if name == "run_command" else lines[:8]
            for line in shown:
                print(f"    {dim(line[:160])}")
        elif result.startswith("ERROR") or result.startswith("DENIED"):
            print(f"    {yellow(result.splitlines()[0][:160])}")

    def show_diff(self, title: str, diff: str) -> None:
        print(f"\n  {dim('── ' + title + ' ' + '─' * max(4, 50 - len(title)))}")
        for line in diff.splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                print(f"  {green(line)}")
            elif line.startswith("-") and not line.startswith("---"):
                print(f"  {red(line)}")
            elif line.startswith("@@"):
                print(f"  {cyan(line)}")
            else:
                print(f"  {dim(line)}")
        print(f"  {dim('─' * 54)}")

    # ---- input ----------------------------------------------------------
    def confirm(self, question: str) -> tuple[bool, str]:
        """Ask y/n. Anything else typed is returned as feedback for the model."""
        try:
            reply = input(f"  {bold(question)} [y/n, or type feedback] › ").strip()
        except EOFError:
            reply = "n"
        if not self.interactive:  # piped input is not echoed; show what was answered
            print(reply)
        if reply.lower() in ("y", "yes"):
            return True, ""
        if reply.lower() in ("n", "no", ""):
            return False, ""
        return False, reply

    def prompt(self) -> str:
        lines = []
        text = input(bold("autofix › ") if not lines else "        … ")
        while text.endswith("\\"):
            lines.append(text[:-1])
            text = input("        … ")
        lines.append(text)
        if not self.interactive:
            print("\n".join(lines))
        return "\n".join(lines).strip()

    # ---- spinner while the model thinks ---------------------------------
    @contextmanager
    def thinking(self, label: str = "thinking"):
        if not (_USE_COLOR and self.interactive):
            yield
            return
        stop = threading.Event()

        def spin():
            frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
            start = time.time()
            i = 0
            while not stop.is_set():
                secs = int(time.time() - start)
                sys.stdout.write(f"\r  {cyan(frames[i % len(frames)])} {dim(f'{label} {secs}s')}   ")
                sys.stdout.flush()
                i += 1
                stop.wait(0.1)
            sys.stdout.write("\r" + " " * 40 + "\r")
            sys.stdout.flush()

        t = threading.Thread(target=spin, daemon=True)
        t.start()
        try:
            yield
        finally:
            stop.set()
            t.join()
