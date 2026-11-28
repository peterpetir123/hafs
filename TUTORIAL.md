# HAFS Tutorial: Building an Agent Harness from Scratch (Terminal)

## 0. One-Time Setup

```bash
# From the hafs repository directory:
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
hafs --help        # verify the CLI is installed
```

Start an OpenAI-compatible local model server (e.g., `llama-server` / vLLM / Ollama) and the HAFS gateway in two separate terminals:

```bash
# Terminal A: local model server (adjust paths to your binary & GGUF file)
llama-server \
  -m /path/to/Qwen3.5-9B.gguf \
  --port 8000 --host 127.0.0.1 -c 8192

# Terminal B: gateway (queue + quota)
hafs gateway --upstream http://127.0.0.1:8000/v1 --port 8080 --max-concurrency 1
```

In your working terminal (C):

```bash
export HAFS_QWEN_URL=http://127.0.0.1:8080/v1
mkdir -p ~/harness-project && cd ~/harness-project     # working dir = agent workspace
```

> Without the gateway, skip Terminal B and use `HAFS_QWEN_URL=http://127.0.0.1:8000/v1`.

## 1. Create a Harness

```bash
hafs init my-harness.yaml
hafs validate my-harness.yaml      # should print VALID
```

Edit `my-harness.yaml`. Key fields:

| Field | Purpose |
|---|---|
| `name` | lowercase letters, digits, `-` |
| `system_prompt` | agent instructions (core behavior of your harness) |
| `tools` | choose from: `read_file`, `list_dir`, `grep`, `write_file`, `edit_file`, `bash`, `call_subagent` |
| `default_mode` / `modes` | built-in modes (`plan`, `build`, `orkes`, `orchestrator`) + custom modes by purpose `description` |
| `skills` | folder/file `SKILL.md` paths or inline skills (`load_skill` is automatically registered) |
| `mcp_servers` | stdio (`command`) or HTTP (`url`) MCP servers; tools register as `mcp__<server>__<tool>` |
| `subagents` | enable `call_subagent` with `max_depth`, `max_calls`, `max_steps_per_call` |
| `permissions.default` | `allow` / `ask` (interactive `[y/N]` prompt) / `deny` |
| `permissions.rules` | per-tool rules, e.g. `write_file: ask`, `bash: deny`, `"mcp:calc": allow` |
| `permissions.paths` | workspace-relative path allowlist |
| `context` | token limit and tool output truncation |
| `models.dev` | `provider: hafs-qwen` (free, local) |
| `models.prod` | your paid API (configure later, see step 6) |
| `limits` | `max_steps`, `max_tokens_per_run`, repeat call/error limits (circuit breaker) |

Example code-reviewer harness:

```yaml
version: 1
name: code-inspector
system_prompt: |
  You are a code inspector. Always read files using tools before answering.
  Keep answers concise and factual.
tools: [read_file, list_dir, grep]
permissions:
  default: deny
  rules: {read_file: allow, list_dir: allow, grep: allow}
  paths: [.]
context: {max_tokens: 6000, tool_output_max_chars: 4000, compaction: truncate}
models:
  dev:  {provider: hafs-qwen}
  prod: {provider: gemini, id: REPLACE_ME, key_ref: "secret://GEMINI_API_KEY"}
limits:
  max_steps: 15
  max_tokens_per_run: 50000
  budget_usd_per_run: 1.0
  budget_usd_per_day: 10.0
```

## 2. Run in `dev` (Free Local Qwen)

```bash
mkdir -p src && echo "def add(a,b): return a-b" > src/calc.py   # sample file

hafs run my-harness.yaml "Read src/calc.py and explain the bug" --profile dev
```

> Default `--max-tokens` is `768` so local reasoning tokens do not starve the final answer.

Useful flags:

- `--mode plan|build|orkes|orchestrator|<custom>` : select initial mode
- `--define-mode "auditor=Read-only security audit without editing files"` : add a custom mode from CLI (repeatable)
- `--yes` : auto-approve `ask` permission prompts
- `--dry-run` : cap run at 2 steps
- `--trace-out file.jsonl` : custom trace output path

## 2b. Using Modes, Skills, MCP, and Sub-Agents

Create a full orchestrator harness directly from the template:

```bash
hafs init orch.yaml --template orkes
hafs mode list --spec orch.yaml
hafs skill create code-reviewer --description "Audit bugs and security issues"
```

Or inspect the ready-to-run example at `spec/orchestrator-example.yaml` (includes `modes`, `skills: [./examples/skills]`, `mcp_servers.calc` via `examples/mcp_calc.py`, and `subagents`).

At runtime, the agent can automatically:
- Call `create_mode(name, description, read_only?, tools?)` to create a custom mode from its description, and `switch_mode(mode)` to switch (`plan` blocks `write_file`/`edit_file`/`bash`; `orkes`/`orchestrator` orchestrates sub-agents).
- Call `load_skill(name)` to load full `SKILL.md` instructions on demand.
- Call MCP tools (`mcp__<server>__<tool>`) governed by `permissions.rules: {"mcp:<server>": allow|ask|deny}`.
- Call `call_subagent(task, mode, role)` with tokens & USD cost automatically billed to the parent run budget.

## 2c. Interactive Console & Live `/` Dropdown

Launch the interactive terminal console:

```bash
hafs chat orch.yaml
# or:
hafs run orch.yaml
```

Inside the console, simply press **`/`** (no Enter or Tab needed) to immediately open the live feature dropdown:
- **`/plan`** -> switch to read-only `plan` mode (inspect & plan without modifying files)
- **`/build`** -> switch to `build` mode (coding, editing & sandbox testing)
- **`/orkes`** -> switch to `orkes` orchestrator mode (sub-agent delegation)
- **`/mode <name>`** -> switch to any built-in or custom mode (live sub-menu)
- **`/modes`** -> list all available modes and active status
- **`/tools`** -> list tools allowed in the current mode
- **`/skills`** / **`/skill load <name>`** -> list or load `SKILL.md` instructions into context
- **`/mcp`** -> inspect connected MCP servers and external tools
- **`/subagent`** -> inspect sub-agent delegation limits
- **`/status`** -> view profile, active model, and token usage
- **`/clear`** -> clear conversation history
- **`/exit`** -> exit session

## 3. Zero-Token Debugging: Offline Replay

```bash
hafs replay .hafs/runs/code-inspector/*-dev.jsonl --spec my-harness.yaml
```

Replays recorded model responses with **0 LLM calls**, while re-executing tools and permissions against your **current** YAML spec. Fast way to verify `permissions`/`tools` changes without paying for inference.

## 4. Automated Testing: Evals

Create `eval.yaml`:

```yaml
name: smoke
cases:
  - id: read-calc
    prompt: "Read src/calc.py and state the bug."
    expect_tools: [read_file]
    expect_contains: ["a-b"]
    max_steps: 4
    max_tool_errors: 0
```

```bash
hafs eval my-harness.yaml eval.yaml --profile dev --max-tokens 768
```

Supported assertions: `expect_status`, `expect_tools`, `expect_contains`, `expect_not_contains`, `max_steps`, `max_tool_errors`. JSON reports are saved to `.hafs/evals/`.

## 5. Promotion Gate (Cost Safety)

```bash
hafs promote my-harness.yaml --eval-report .hafs/evals/code-inspector/<file>.json --usd-per-1k 0.002
```

`prod` is **blocked** unless the latest `dev` trace completed cleanly, the **spec hash is unchanged**, there were zero tool errors, and (if provided) the `dev` eval passed 100%. Editing `system_prompt`/`tools`/`permissions`/`limits` invalidates promotion; editing `models.prod` does not.

## 6. Run in `prod` (Paid API, BYOK)

```bash
export GEMINI_API_KEY="your-api-key"          # name = part after secret://
hafs run my-harness.yaml "Read src/calc.py and explain the bug" --profile prod --dry-run
```

Start with `--dry-run` (max 2 steps) to check cost. Built-in providers: `gemini`, `openai`, `openrouter`; other providers simply specify `base_url:` (OpenAI-compatible endpoint). Keys are never written into YAML or traces.

## 7. Multi-Tenant Platform Mode (Optional)

```bash
export HAFS_MASTER_KEY="random-string-at-least-16-chars"
hafs tenant alice                               # prints token; save it
hafs secret set --tenant alice GEMINI_API_KEY --from-env GEMINI_API_KEY
hafs push my-harness.yaml --tenant alice --public     # auto-versioned v1, v2, ...
hafs list --public ; hafs fork alice/code-inspector --tenant bob --as copy
hafs serve --port 9000                          # multi-tenant HTTP API
```

## 8. Use HAFS as an MCP Server

Expose HAFS harness-building tools to any MCP-compatible AI agent:

```bash
hafs mcp-serve --workspace .
```

See [SKILL.md](SKILL.md) for the MCP configuration snippet and full tool list.

## Current Limitations

- `bash` runs in a network-isolated sandbox (no `pip install` / `curl`).
- In multi-tenant `hafs serve`, stdio (`command`) MCP servers are disabled by default for host security (HTTP `url` MCP servers are allowed).
- Local Qwen on CPU runs at ~2 tokens/sec; use short prompts or a GPU for multi-step `orchestrator` + `call_subagent` runs.
- Passing on local Qwen catches structural bugs, not behavioral quality on prod models — run `hafs eval` on `prod` too and compare with `hafs compare dev.json prod.json`.
- Terminal-first interface (no web UI by design).
