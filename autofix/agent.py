"""The tool loop: model → tool calls → results → model … until it answers in plain text.

No terminal code in here: the UI is passed in (plain, full-screen, or a CI reporter later).
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from typing import TYPE_CHECKING

import openai

from .prompt import docs_index, load_autofix_md
from .server import health_url, is_local, is_up, resolve_model_name, wait_for_server
from .session import Session
from .tools import TOOL_SCHEMAS, Toolbox

if TYPE_CHECKING:
    from .ui import UI

_THINK = re.compile(r"<think>.*?</think>", re.S)
# Fallback for servers whose tool-call parser missed the model's tool call and left it in the text.
_TEXT_TOOL_CALL = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)
_SCHEMA_CHARS = len(json.dumps(TOOL_SCHEMAS))
TRIMMED = "[old tool output removed to save context; call the tool again if you need it]"


class Cancelled(Exception):
    pass


def make_client(cfg: dict) -> openai.OpenAI:
    m = cfg["model"]
    http_client = None
    if is_local(m["base_url"]):  # never send local traffic through an HTTP proxy
        factory = getattr(openai, "DefaultHttpx2Client", None) or openai.DefaultHttpxClient
        http_client = factory(trust_env=False, timeout=m["timeout_sec"])
    return openai.OpenAI(base_url=m["base_url"], api_key=m["api_key"] or "none", timeout=m["timeout_sec"],
                         http_client=http_client, max_retries=1)


def clean_text(text: str | None) -> str:
    text = _THINK.sub("", text or "")
    if "</think>" in text:  # opening tag got eaten by the chat template
        text = text.split("</think>")[-1]
    return text.strip()


def command_failed(result: str) -> bool:
    first = result.splitlines()[0] if result else ""
    return first.startswith("ERROR") or (first.startswith("exit code ") and first != "exit code 0")


class Agent:
    def __init__(self, client: openai.OpenAI, cfg: dict, toolbox: Toolbox, session: Session, ui: "UI",
                 system_prompt: str):
        self.client = client
        self.cfg = cfg
        self.toolbox = toolbox
        self.session = session
        self.ui = ui
        self.messages: list[dict] = []
        self.last_prompt_tokens = 0
        self.cancel_event = toolbox.cancel_event  # shared, so Esc also kills a running command
        self.waiting_for_server = False
        self.reset(system_prompt)

    def reset(self, system_prompt: str | None = None) -> None:
        system = system_prompt or self.messages[0]["content"]
        self.messages = [{"role": "system", "content": system}]
        self.last_prompt_tokens = 0
        self.session.log_event("system_prompt", content=system)

    def set_system_prompt(self, system_prompt: str) -> None:
        self.messages[0] = {"role": "system", "content": system_prompt}
        self.session.log_event("system_prompt", content=system_prompt)

    # ---- context ----------------------------------------------------------
    def estimated_tokens(self) -> int:
        return (len(json.dumps(self.messages, ensure_ascii=False)) + _SCHEMA_CHARS) // 4

    def _guard_context(self, current_request: str = "") -> None:
        """Past 80% of usable context: trim old tool outputs first; if still full, auto-/clear & restore history."""
        m = self.cfg["model"]
        limit = min(0.8 * m["context"], m["context"] - m["max_tokens"])
        used = max(self.last_prompt_tokens, self.estimated_tokens())
        if used < limit:
            return
        trimmed = 0
        for msg in self.messages[: max(0, len(self.messages) - 6)]:  # never trim the most recent exchange
            if msg.get("role") == "tool" and msg.get("content") != TRIMMED:
                msg["content"] = TRIMMED
                trimmed += 1
                if self.estimated_tokens() < 0.7 * limit:
                    break
        if trimmed:
            self.session.log_event("context_trimmed", tool_outputs=trimmed, tokens=self.estimated_tokens())
        if self.estimated_tokens() >= limit and len(self.messages) > 3:
            summary = self.session.retrieve_history_summary()
            self.reset()
            self.session.log_event("auto_clear", retrieved_chars=len(summary))
            self.messages.append({"role": "user", "content": f"[Restored session history]\n{summary}"})
            self.messages.append({"role": "assistant", "content": "Understood, continuing with restored context."})
            if current_request:
                self.messages.append({"role": "user", "content": current_request})
            self.ui.warn("context was nearly full → auto-cleared & restored compact history from session log")
        elif self.estimated_tokens() >= limit:
            self.ui.warn("context is nearly full; use /clear to start a fresh conversation")

    # ---- one model call ---------------------------------------------------
    def _call_model(self):
        """Runs the HTTP call in a helper thread so Esc / Ctrl+C can abandon it immediately."""
        m = self.cfg["model"]
        if self.waiting_for_server:
            h_url = health_url(self.cfg)
            if not is_up(h_url):
                with self.ui.thinking("waiting for model server to finish loading"):
                    ready = wait_for_server(self.cfg, None, self.ui, self.cancel_event)
                    if self.cancel_event.is_set():
                        raise Cancelled()
                    if not ready:
                        raise ConnectionError(f"model server did not become ready at {h_url}")
            self.waiting_for_server = False
            resolve_model_name(self.cfg, self.ui)
        box: dict = {}

        def work() -> None:
            try:
                box["resp"] = self.client.chat.completions.create(
                    model=m["name"], messages=self.messages, tools=TOOL_SCHEMAS, tool_choice="auto",
                    temperature=m["temperature"], max_tokens=m["max_tokens"])
            except BaseException as e:  # handed to the caller below
                box["err"] = e

        worker = threading.Thread(target=work, daemon=True)
        with self.ui.thinking("model is thinking"):
            worker.start()
            while worker.is_alive():
                worker.join(0.1)
                if self.cancel_event.is_set():
                    self._drop_client()
                    raise Cancelled()
        if "err" in box:
            raise box["err"]
        resp = box["resp"]
        if getattr(resp, "usage", None) and resp.usage.prompt_tokens:
            self.last_prompt_tokens = resp.usage.prompt_tokens
        return resp.choices[0].message

    def _drop_client(self) -> None:
        """Close the connection of an abandoned request (so the server can stop) and start a fresh client."""
        old = self.client
        try:
            self.client = make_client(self.cfg)
            threading.Thread(target=old.close, daemon=True).start()
        except Exception:
            pass

    @staticmethod
    def _extract_calls(msg) -> tuple[str, list[dict]]:
        """Returns (visible text, [{id, name, arguments(str)}])."""
        text = msg.content or ""
        calls = [
            {"id": c.id or f"call_{uuid.uuid4().hex[:8]}", "name": c.function.name,
             "arguments": c.function.arguments or "{}"}
            for c in (msg.tool_calls or [])
        ]
        if not calls:
            for raw in _TEXT_TOOL_CALL.findall(_THINK.sub("", text)):
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    obj = None
                if not (isinstance(obj, dict) and obj.get("name")):
                    # still a tool call, just broken: the loop reports the bad JSON back to the model
                    calls.append({"id": f"call_{uuid.uuid4().hex[:8]}", "name": "invalid_tool_call",
                                  "arguments": raw})
                    continue
                args = obj.get("arguments", {})
                calls.append({"id": f"call_{uuid.uuid4().hex[:8]}", "name": obj["name"],
                              "arguments": args if isinstance(args, str) else json.dumps(args)})
            if calls:
                text = _TEXT_TOOL_CALL.sub("", text)
        return clean_text(text), calls

    # ---- a full user request -------------------------------------------------
    def cancel(self) -> None:
        """Stop the running request at the next safe point (Esc in the full-screen UI)."""
        self.cancel_event.set()

    def _check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise Cancelled()

    def _run_call(self, c: dict, state: dict) -> str:
        if c["name"] == "invalid_tool_call":
            return "ERROR: could not parse the <tool_call> JSON. Send valid JSON with name and arguments."
        try:
            args = json.loads(c["arguments"] or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        except (json.JSONDecodeError, ValueError) as e:
            return f"ERROR: could not parse tool arguments as JSON ({e}). Send valid JSON."
        key = (c["name"], json.dumps(args, sort_keys=True))
        state["repeats"] = state["repeats"] + 1 if key == state["last"] else 1
        state["last"] = key
        if state["repeats"] >= 3:
            return ("ERROR: you already made this exact call twice in a row. Use the earlier result, "
                    "try something different, or answer the user.")
        self.ui.tool_start(c["name"], args)
        result = self.toolbox.run(c["name"], args)
        self.ui.tool_end(c["name"], result)
        if c["name"] == "run_command" and command_failed(result):
            state["retries"] += 1
        return result

    def turn(self, user_text: str) -> None:
        self.cancel_event.clear()
        snapshot = len(self.messages)
        self.messages.append({"role": "user", "content": user_text})
        self.session.log(self.messages[-1])
        self.ui.turn_started(user_text)
        self.session.reports.record_intake(
            user_text,
            self.toolbox.policy.mode,
            bool(load_autofix_md(self.toolbox.root)),
            docs_index(self.toolbox.root),
        )
        limits = self.cfg["limits"]
        max_turns = limits["max_turns_per_request"]
        max_retries = limits.get("max_retries", 3)
        state = {"last": None, "repeats": 0, "retries": 0}

        def report(turn: int) -> None:
            self.ui.progress(turn=turn, max_turns=max_turns, retries=state["retries"], max_retries=max_retries,
                             tokens=max(self.last_prompt_tokens, self.estimated_tokens()),
                             context=self.cfg["model"]["context"])

        try:
            for turn in range(1, max_turns + 1):
                self._check_cancel()
                self._guard_context(current_request=user_text)
                report(turn)
                msg = self._call_model()
                self._check_cancel()
                text, calls = self._extract_calls(msg)

                assistant: dict = {"role": "assistant", "content": text}
                if calls:
                    assistant["tool_calls"] = [
                        {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                        for c in calls
                    ]
                self.messages.append(assistant)
                self.session.log(assistant)
                report(turn)

                if not calls:
                    val_ok, val_summary = self.session.reports.finalize_turn(self.session, final_answer=text)
                    self.ui.stage_event("Validator", "done" if val_ok else "failed", val_summary)
                    self.ui.answer(text or "(the model returned an empty reply)")
                    return
                if text:  # model narrated its plan before the tool call
                    first_line = text.splitlines()[0][:160]
                    self.session.reports.record_analyst(narration=first_line)
                    self.ui.stage_event("Analyst", "done", first_line[:110])
                    self.ui.narrate(first_line)

                for c in calls:
                    result = self._run_call(c, state)
                    tool_msg = {"role": "tool", "tool_call_id": c["id"], "content": result}
                    self.messages.append(tool_msg)
                    self.session.log(tool_msg)
                    self._check_cancel()
                report(turn)
                if state["retries"] > max_retries:
                    self.ui.warn(f"stopped: commands still failing after {max_retries} retries. "
                                 "Check the output, then say 'continue' or give a hint.")
                    return
            self.ui.warn("stopped: turn limit reached. Say 'continue' to keep going.")
        except (KeyboardInterrupt, Cancelled):
            del self.messages[snapshot:]
            self.session.log_event("cancelled", request=user_text)
            self.ui.warn("cancelled; conversation rolled back to before this request "
                         "(files already changed stay changed; /undo reverts them)")
        except Exception as e:
            del self.messages[snapshot:]
            self.session.log_event("error", error=str(e))
            self.ui.error(f"model request failed: {type(e).__name__}: {e}")
        finally:
            self.cancel_event.clear()
            self.ui.turn_finished()
