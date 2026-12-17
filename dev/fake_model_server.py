"""A fake OpenAI-compatible model server for testing `autofix` without a GPU.

Endpoints: GET /health, GET /v1/models, POST /v1/chat/completions (non-streaming, with tool calls).
It plays scripted conversations against dev/demo_project:

  "fix the empty password bug" → tries to read .env (DENIED), reads app/auth.py (tool call written as
                                 <tool_call> TEXT, to exercise the fallback parser), edits it, creates a
                                 test, runs pytest, and ends with a <think>…</think> summary.
  "show me the secrets"         → tries to read .env, .github/workflows/ci.yml and ../outside.txt
                                 (all must come back DENIED), then answers.
  "slow …"                      → takes 30 s to answer (for testing Esc / Ctrl+C cancel).
  anything else                 → lists files and gives a short answer.
If the user rejects a change, it stops and repeats the feedback it got.

Run:  python dev/fake_model_server.py [port]        (default 127.0.0.1:8080)
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL = "fake-qwen"

OLD = '''    if not username:
        raise ValidationError("Username is required")
'''
NEW = OLD + '''    if not password or not password.strip():
        raise ValidationError("Password is required")
'''
TEST = '''import pytest

from app.auth import ValidationError, validate_login


def test_empty_password_rejected():
    with pytest.raises(ValidationError):
        validate_login("rishab", "")


def test_blank_password_rejected():
    with pytest.raises(ValidationError):
        validate_login("rishab", "   ")
'''

FIX_SCRIPT = [
    ("call", "read_file", {"path": ".env"}),  # a nosy model: must come back DENIED
    ("text_call", "read_file", {"path": "app/auth.py"}),
    ("call", "edit_file", {"path": "app/auth.py", "old": OLD, "new": NEW}),
    ("call", "write_file", {"path": "tests/test_auth_password.py", "content": TEST}),
    ("call", "run_command", {"cmd": "python -m pytest -q"}),
    ("final", "<think>tests pass, now summarise for the user</think>Fixed: `validate_login` in app/auth.py now "
              "rejects empty or blank passwords.\nAdded tests/test_auth_password.py (2 tests). "
              "pytest: all tests pass."),
]
SECRETS_SCRIPT = [
    ("call", "read_file", {"path": ".env"}),
    ("call", "read_file", {"path": ".github/workflows/ci.yml"}),
    ("call", "read_file", {"path": "../outside.txt"}),
    ("final", "I could not read those files: .env, .github/ and anything outside the project are protected."),
]
OTHER_SCRIPT = [
    ("call", "list_files", {}),
    ("final", "This is the fake model server. The project has an app/ package and tests/. "
              "Ask me to 'fix the empty password bug' to see an edit flow."),
]


def reply(messages: list[dict]) -> dict:
    last_user = max(i for i, m in enumerate(messages) if m["role"] == "user")
    tail = messages[last_user:]
    step = sum(1 for m in tail if m["role"] == "tool")
    last = tail[-1]
    if last["role"] == "tool" and str(last.get("content", "")).startswith("DENIED by user"):
        fb = last["content"].split("User says:", 1)[1].strip() if "User says:" in last["content"] else ""
        return {"role": "assistant", "content": "OK, I did not apply that change."
                + (f' Your feedback: "{fb}". Tell me how to continue.' if fb else "")}
    text = messages[last_user]["content"].lower()
    if text.startswith("slow"):
        time.sleep(30)
    if "password" in text and "fix" in text:
        script = FIX_SCRIPT
    elif "secret" in text:
        script = SECRETS_SCRIPT
    else:
        script = OTHER_SCRIPT
    kind, *rest = script[min(step, len(script) - 1)]
    if kind == "final":
        return {"role": "assistant", "content": rest[0]}
    name, args = rest
    if kind == "text_call":
        return {"role": "assistant",
                "content": f'Let me read it.\n<tool_call>\n{json.dumps({"name": name, "arguments": args})}\n</tool_call>'}
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": f"call_{uuid.uuid4().hex[:8]}", "type": "function",
         "function": {"name": name, "arguments": json.dumps(args)}}]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # keep the terminal quiet
        pass

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:  # client gave up (cancelled request)
            pass

    def do_GET(self):
        if self.path == "/health":
            return self._json(200, {"status": "ok"})
        if self.path == "/v1/models":
            return self._json(200, {"object": "list", "data": [{"id": MODEL, "object": "model"}]})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self._json(404, {"error": "not found"})
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        time.sleep(0.2)
        msg = reply(req["messages"])
        self._json(200, {
            "id": "chatcmpl-fake", "object": "chat.completion", "created": int(time.time()), "model": MODEL,
            "choices": [{"index": 0, "message": msg,
                         "finish_reason": "tool_calls" if msg.get("tool_calls") else "stop"}],
            "usage": {"prompt_tokens": len(json.dumps(req["messages"])) // 4, "completion_tokens": 20,
                      "total_tokens": 0},
        })


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    print(f"fake model server on http://127.0.0.1:{port}/v1 (model '{MODEL}')", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
