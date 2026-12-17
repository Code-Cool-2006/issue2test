"""Files written by `autofix init`."""

AUTOFIX_MD = """# Project: {name}

## What this project is
One paragraph: what it does and who uses it.

## How to run and test
- run: python app.py
- test: {test_command}

## Rules
- Python 3.10+, follow PEP 8, type hints on new functions
- Never edit migrations/ or .github/
- Every bug fix gets a test in tests/

## Where things are
- src/      application code
- tests/    pytest tests
"""

CONFIG_TOML = """# AutoFix terminal mode config. Paths in single quotes are taken literally (safe for Windows backslashes).

[model]
base_url    = "http://127.0.0.1:8080/v1"   # llama-server locally; your vLLM URL for the 27B
name        = "qwen3-4b"                   # auto-corrected if the server serves exactly one model
api_key     = "local"
context     = 16384                        # must match the server's -c / --max-model-len
max_tokens  = 4096                         # max reply length per model call
temperature = 0.2

[server]
autostart = true                           # start the model server if it is not running
windows = 'E:\\llama\\llama-server.exe -m E:\\models\\Qwen3-4B-Q4_K_M.gguf --port 8080 -c 16384 -ngl 99 --jinja'
macos   = '/Volumes/USB/llama/llama-server -m /Volumes/USB/models/Qwen3-4B-Q4_K_M.gguf --port 8080 -c 16384 -ngl 99 --jinja'
linux   = ''
health_url = ""                            # empty = <base_url without /v1>/health
startup_timeout_sec = 180
stop_on_exit = false                       # keep the server warm between sessions

[project]
test_command = "{test_command}"

[permissions]
mode = "ask"                               # ask | auto | readonly
allowed_commands = ["pytest", "python -m pytest", "python3 -m pytest", "py -m pytest", "ruff", "git status", "git diff", "git log"]
forbidden_paths  = [".github/**", ".env", ".env.*", "*.pem", "*.key", "id_rsa*"]

[limits]
max_turns_per_request = 25
max_file_edit_lines   = 300
command_timeout_sec   = 120
max_retries           = 3                # failed test runs allowed per request
max_tool_output_chars = 8000
"""

DOCS_README = """# Docs folder
Put project docs here (architecture.md, api.md, style.md ...).
The model sees only the list of file names and first headings, and reads a doc with read_doc when it needs it.
"""

AUTOFIX_BAT = """@echo off
setlocal
set "PATH={scripts_dir};%PATH%"
cd /d "%~dp0"
"{python_exe}" -m autofix %*
"""

GITIGNORE_LINES = [".autofix/sessions/", ".autofix/backups/", ".autofix/reports/", ".autofix/server.log"]
