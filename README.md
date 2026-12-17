# autofix — terminal mode

Open a project in a terminal, type `autofix`, and chat with your own open model (Qwen via llama.cpp or vLLM) about that project. It reads the code, proposes edits as diffs, waits for your **y**, runs the tests, and explains everything in the same terminal.

```text
$ cd my-project
$ autofix
  ✓ found .autofix/ (AUTOFIX.md yes + 2 docs)
  ✓ model server started
autofix › the login form accepts empty passwords, fix it and add a test
  ● reading app/auth.py
  ── edit: app/auth.py ──────────
  +    if not password or not password.strip():
  +        raise ValidationError("Password is required")
  apply? [y/n, or type feedback] › y
  ● running python -m pytest -q
    4 passed in 0.01s
  Fixed: validate_login now rejects empty passwords. Added tests/test_auth_password.py.
```

## The screen

```text
 AutoFix CLI v0.1.0 | Model: qwen3-4b (127.0.0.1:8080) | Mode: ask | Env: Scrubbed | Project: demo
╭──────────────────────────────────────────────────────╮ ╭ PIPELINE ──────────╮
│ Request: fix the empty password bug                  │ │ Intake       [✓]   │
│ [✓] Intake — request received with AUTOFIX.md + docs │ │ Locator      [✓]   │
│ [✓] Locator — read app/auth.py (8 lines)             │ │ Generator    [✓]   │
│ ╭ edit: app/auth.py ─────────────────────╮           │ │ Approval     [↻]   │
│ │ +    if not password or not password.. │           │ │ Executor     [ ]   │
│ ╰────────────────────────────────────────╯           │ │ Refiner      [ ]   │
│ [?] waiting for your answer below                    │ │ BUDGET             │
╰──────────────────────────────────────────────────────╯ │ Turns:   2/25 ...  │
 apply? ❯ y = yes · n = no · or type feedback          ╰────────────────────╯
```

- **Pipeline** runs the complete 9-stage timeline: `Intake` (request & rules), `Locator` (reading/searching code), `Analyst` (target & symbol analysis), `Generator` (building the diff), `Critic` (AST syntax, secret scan & line-budget check), `Approval` (waiting for your `y`/`n`/feedback), `Executor` (running tests in a scrubbed env), `Refiner` (revising after feedback or failed tests), and `Validator` (post-turn verification).
- **Agent Docs (`.md`)** in the right sidebar lists every Markdown report created by each pipeline agent (`01-intake.md` … `08-validator.md` + `09-pr-report.md`). Click any `.md` file on the right (or type `/md <stage|#>`) to read it inside the main panel.
- **Budget** shows model calls used this request (Turns), context used (Tokens) and failed test runs (Retry; it stops after `max_retries`).
- **Guardrails** lists the safety rules that are active.
- Keys: **Esc** cancels the running request (or answers "n"), **Ctrl+L** clears the panel, **Ctrl+Q** or `/exit` quits.
- `autofix --plain` gives the old line-by-line output. It is also used automatically when input is piped.
- Use Windows Terminal (not the old cmd.exe window) on Windows for correct colours and box lines.

## 1. Install (once)

Needs Python 3.10+. Installs `openai` and `textual` (for the full-screen UI).

```bash
cd autofix-cli
pip install -e .
```

Now `autofix` works in any terminal. On Windows, if `autofix` is "not recognized", Python's `Scripts` folder is not on PATH; use `python -m autofix` instead (same thing).

## 2. Set up a project

```bash
cd path/to/your-project
autofix init
```

This creates:

```text
autofix.bat        ← project-local launcher (scoped strictly to this project folder via %~dp0)
.autofix/
├── AUTOFIX.md     ← rules and info about the project; always sent to the model (keep it short)
├── config.toml    ← model URL, server launch command, permissions, limits
└── docs/          ← extra docs + generated PR documentation (`pr-<session>.md`)
```

…and adds `.autofix/sessions/`, `.autofix/backups/`, `.autofix/reports/` and `.autofix/server.log` to `.gitignore`. Commit `AUTOFIX.md`, `config.toml` and `docs/` so your team shares them.

Then edit two things:

1. **`AUTOFIX.md`** — what the project is, how to run/test it, rules, where things are.
2. **`[server]` in `config.toml`** — the paths to `llama-server` and the `.gguf` on your USB drive:

```toml
[server]
autostart = true
windows = 'E:\llama\llama-server.exe -m E:\models\Qwen3-4B-Q4_K_M.gguf --port 8080 -c 16384 -ngl 99 --jinja'
macos   = '/Volumes/USB/llama/llama-server -m /Volumes/USB/models/Qwen3-4B-Q4_K_M.gguf --port 8080 -c 16384 -ngl 99 --jinja'
```

`--jinja` makes llama-server use the model's chat template, which tool calling needs. Keep `-c` equal to `context` in `[model]`.

When `autofix` starts, it checks the server. If the server is down and `autostart = true`, it runs the command for your OS, waits until the model is loaded, and carries on. With `stop_on_exit = false` the server keeps running, so the next `autofix` starts instantly.

### Using the 27B on a rented GPU (vLLM)

Start vLLM on the GPU box:

```bash
vllm serve Qwen/Qwen3.6-27B --served-model-name qwen --port 8000 \
  --enable-auto-tool-choice --tool-call-parser qwen3_coder --reasoning-parser qwen3 --api-key YOUR_KEY
```

Then point the project at it, either in `config.toml` or just for one run:

```bash
autofix --no-start --base-url http://GPU_HOST:8000/v1 --model qwen
```

Set `api_key` in `[model]` to the same key, and `autostart = false`.

## 3. Use it

| Command | What it does |
|---|---|
| `autofix` | start chatting (ask mode: every edit needs your y) |
| `autofix --auto` | apply edits without asking (commands outside the allowlist still ask) |
| `autofix --readonly` | questions only, no file changes |
| `autofix --no-start` | never auto-start the server |
| `autofix init` | create `.autofix/` in the current folder |

At each `apply?` / `create?` / `run?` prompt, type **y** to accept or **n** to reject. You can also type feedback instead (for example "use a constant for the message"); the change is rejected and your feedback goes back to the model.

Inside the chat:

| Command | |
|---|---|
| `/diff` | every change made this session |
| `/undo` | revert the last change (works without git) |
| `/test` | run `[project] test_command` |
| `/md [stage\|#]` | list or open `.md` reports created by each pipeline agent |
| `/pr ["title"] [--base main] [--draft]` | write consolidated PR `.md` (all agent reports + changed files/lines) & create GitHub PR via `gh` |
| `/docs`, `/docs reload` | list docs; reload after editing AUTOFIX.md or docs |
| `/mode ask\|auto\|readonly` | switch permission mode |
| `/model` | model, server, context used |
| `/clear` | fresh conversation |
| `/commit "msg"` | git add the changed files and commit |
| `/exit` | quit (Ctrl+D also works) |

End a line with `\` to keep typing on the next line. Ctrl+C cancels a running request.

## 4. What the model can do (8 tools)

`list_files`, `read_file`, `search`, `read_doc`, `edit_file` (exact-text replace), `write_file` (new files only), `run_command`, `git_diff`.

## 5. Safety rules

- **Path jail:** nothing outside the project folder can be read or written.
- **Protected paths:** `.git/`, `.autofix/config.toml`, sessions/backups, plus `forbidden_paths` from the config (`.env`, `.github/**`, `*.pem` …). These can't be read or changed, even in auto mode.
- **Commands:** only allowlisted ones (`pytest`, `python -m pytest`, `ruff`, `git status/diff/log`) run without asking. Anything with `;`, `&&`, `|`, `>` or `$(` always asks. In readonly mode, non-allowlisted commands are refused.
- **No secrets to commands:** environment variables containing KEY/TOKEN/SECRET/PASSWORD/AUTH are removed before running anything, and token-looking strings are redacted from tool output.
- **Backups:** every file is copied to `.autofix/backups/<session>/` before it is changed.
- The system prompt tells the model that text in files and command output is data, not instructions.

## 6. Session logs = training data

Each run writes `.autofix/sessions/<date_time>.jsonl` with the system prompt, every message and tool call, every y/n decision (with feedback), undos and commits. Sessions where you accepted the edits, tests passed and you committed are good examples for the LoRA fine-tuning step.

## 7. Try it without a GPU

`dev/fake_model_server.py` is a scripted OpenAI-compatible server (`/health`, `/v1/models`, `/v1/chat/completions`), and `dev/demo_project/` is a tiny project with a password-validation bug and a `.env` file. The scripted flow includes an attempted `.env` read (denied by policy), a `<tool_call>` plain-text fallback call, and a `<think>…</think>` reasoning block.

```bash
python dev/fake_model_server.py                        # terminal 1 (or put this in [server] to test autostart)
cd dev/demo_project && autofix init && autofix --no-start   # terminal 2
autofix ❯ fix the empty password bug
```

You can also try `show me the secrets` to see `.env`, `.github/**`, and `../outside.txt` get `DENIED`.

Full-screen UI screenshots (120×40) are included in `screenshots/`:
- `screenshots/01-waiting-for-approval.png` — waiting at `apply? ❯` with diff box, pipeline, budget, and guardrails
- `screenshots/02-finished-fix.png` — after applying the edit, creating the test file, running `pytest`, and summarizing

## 8. Tests

```bash
pip install -e ".[dev]"
python -m pytest -q tests
```

89 tests cover the path jail, protected paths across all modes (`ask`, `auto`, `readonly`), command allow/ask/deny decisions, secret and environment-variable scrubbing, edit approval / rejection with feedback / CRLF / `/undo`, ambiguous and missing `old` text, `write_file` new-only, `<think>` stripping, `<tool_call>` text fallback, repeat/turn/retry caps, context trimming, `autofix init` + server autostart + piped `--plain` mode, `/commit` staging isolation, and headless full-screen Textual UI runs (including `Esc` cancellation).

## Code map

| File | Job |
|---|---|
| `cli.py` | entry point, `init`, startup checks |
| `config.py` | find project root, defaults + config.toml |
| `server.py` | health check, autostart, model-name check |
| `prompt.py` | system prompt = rules + AUTOFIX.md + docs index |
| `agent.py` | model ↔ tools loop, context guard, `<think>` stripping, text tool-call fallback |
| `tools.py` | the 8 tools |
| `policy.py` | path jail, protected paths, command allowlist, scrubbing |
| `session.py` | jsonl log, backups, `/undo`, `/diff` |
| `repl.py` | input loop and slash commands |
| `ui.py` | plain line-by-line UI (`--plain`) |
| `tui.py` | full-screen UI: header, 9-stage pipeline, clickable Agent Docs `.md` viewer, budget, guardrails, prompt |
| `reports.py` | per-agent Markdown reports (`01-intake.md` … `08-validator.md`) and consolidated PR Markdown builder |
| `github_pr.py` | GitHub CLI (`gh pr create`) integration with branch creation, session-scoped staging, and PR docs |
| `templates.py` | default `AUTOFIX.md`, `config.toml`, `docs/README.md`, per-project `autofix.bat`, and `.gitignore` entries |

`agent.py`, `tools.py` and `policy.py` don't depend on the terminal, so the GitHub Action can reuse them later as `autofix run --issue N --ci`.
