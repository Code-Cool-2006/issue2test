"""Check the model server, start it from config if it is down, and pick the model name."""

from __future__ import annotations

import ipaddress
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from .ui import UI


def is_local(url: str) -> bool:
    """localhost, loopback and private LAN addresses (e.g. a vLLM box at 192.168.x.x)."""
    host = urlparse(url).hostname or ""
    if host in ("localhost", "0.0.0.0") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def _opener(url: str):
    # Local servers must never go through a corporate/college HTTP proxy.
    if is_local(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def health_url(cfg: dict) -> str:
    explicit = cfg["server"].get("health_url")
    if explicit:
        return explicit
    base = cfg["model"]["base_url"].rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return base + "/health"


def is_up(url: str, timeout: float = 2.0) -> bool:
    try:
        with _opener(url).open(url, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def platform_key() -> str:
    if os.name == "nt":
        return "windows"
    return "macos" if sys.platform == "darwin" else "linux"


def start_server(cfg: dict, root: Path) -> subprocess.Popen | None:
    cmd = (cfg["server"].get(platform_key()) or "").strip()
    if not cmd and os.name == "nt":
        for candidate in (root / "start-server.bat", Path(root.drive + "\\start-server.bat")):
            if candidate.is_file():
                cmd = str(candidate)
                break
    if not cmd:
        return None
    log_path = root / ".autofix" / "server.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        unquoted = cmd.strip().strip('"\'')
        if unquoted.lower().endswith((".bat", ".cmd")) and Path(unquoted).is_file():
            # Launch .bat/.cmd in its own console window without blocking autofix startup
            return subprocess.Popen(
                ["cmd.exe", "/c", unquoted],
                cwd=str(Path(unquoted).parent),
                creationflags=subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        log = open(log_path, "ab")
        # keep the server alive after this terminal closes
        return subprocess.Popen(
            cmd,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000008,  # DETACHED_PROCESS
        )
    log = open(log_path, "ab")
    return subprocess.Popen(
        shlex.split(cmd),
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )


def wait_for_server(cfg: dict, proc: subprocess.Popen | None, ui: "UI" | None = None,
                    cancel_event=None) -> bool:
    """Wait until health_url returns 200, or return False if the process exited / timed out."""
    url = health_url(cfg)
    deadline = time.time() + float(cfg["server"].get("startup_timeout_sec", 180))
    while time.time() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            return False
        if proc is not None and proc.poll() is not None:
            return False
        if is_up(url):
            return True
        time.sleep(0.5)
    return is_up(url)


def ensure_model_server(cfg: dict, root: Path, ui: "UI", allow_start: bool = True,
                        wait: bool = False) -> subprocess.Popen | None:
    """Launch the server if down. When wait=False (default), returns immediately without blocking UI startup."""
    url = health_url(cfg)
    if is_up(url):
        ui.ok(f"model server is up ({cfg['model']['base_url']})")
        return None

    has_cmd = bool((cfg["server"].get(platform_key()) or "").strip())
    if not has_cmd and os.name == "nt":
        has_cmd = any(p.is_file() for p in (root / "start-server.bat", Path(root.drive + "\\start-server.bat")))

    can_start = allow_start and cfg["server"].get("autostart") and has_cmd and is_local(cfg["model"]["base_url"])
    if not can_start:
        ui.error(f"model server is not reachable at {url}")
        ui.info("start llama-server / vLLM yourself, or set [server] autostart + the launch command in "
                ".autofix/config.toml")
        raise SystemExit(1)

    ui.info(f"model server not running → launching in background ({platform_key()} command from config)")
    try:
        proc = start_server(cfg, root)
    except (OSError, ValueError) as e:
        ui.error(f"could not run the [server] {platform_key()} command: {e}")
        ui.info("check the path to llama-server / start-server.bat in .autofix/config.toml")
        raise SystemExit(1)

    if not wait:
        # Don't block opening the UI while the model loads
        return proc

    with ui.thinking("loading model"):
        ready = wait_for_server(cfg, proc, ui)
    if proc and proc.poll() is not None and not is_up(url):
        ui.error(f"server exited with code {proc.returncode}; see .autofix/server.log")
        raise SystemExit(1)
    if not ready:
        ui.error(f"server did not become ready within {cfg['server'].get('startup_timeout_sec', 180)}s; "
                 "see .autofix/server.log")
        stop_server(proc)
        raise SystemExit(1)
    ui.ok("model server started")
    return proc


def resolve_model_name(cfg: dict, ui: "UI") -> None:
    """If the configured name is not served but exactly one model is, use that one."""
    base = cfg["model"]["base_url"].rstrip("/")
    req = urllib.request.Request(base + "/models", headers={"Authorization": f"Bearer {cfg['model']['api_key']}"})
    try:
        with _opener(base).open(req, timeout=5) as resp:
            ids = [m.get("id") for m in json.load(resp).get("data", []) if m.get("id")]
    except Exception:
        return
    name = cfg["model"]["name"]
    if ids and name not in ids:
        if len(ids) == 1:
            ui.info(f"config says model '{name}', server serves '{ids[0]}' → using '{ids[0]}'")
            cfg["model"]["name"] = ids[0]
        else:
            ui.warn(f"model '{name}' not served; available: {', '.join(ids)}")


def stop_server(proc: subprocess.Popen | None) -> None:
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
