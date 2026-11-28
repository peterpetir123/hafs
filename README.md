# HAFS — Harness Agent Factory & Skill

A terminal-first platform for designing, testing, evaluating, and running **declarative AI agent harnesses (YAML)** — plus a built-in **Agent Skill (`SKILL.md`) & MCP Server (`hafs mcp-serve`)** so any AI coding agent can build custom harnesses for its users.

## Why HAFS
Engineering an agent harness burns API tokens fast. HAFS splits model profiles into two stages:
- **`dev`** — a free local model (e.g., Qwen 3.5-9B via `llama-server` / vLLM / Ollama + `hafs gateway`) to iterate on loop logic, tools, modes, skills, MCP servers, permissions, and limits at zero API cost.
- **`prod`** — your chosen paid LLM API (BYOK via `secret://...`), **automatically blocked by the Promotion Gate** until the latest spec passes a clean `dev` run.

## Features
- **Declarative Harness Spec v1** (`spec/harness.schema.json`): JSON Schema-validated YAML with `dev`/`prod` profiles, hard budget caps for paid models, and a strict ban on inline API keys.
- **Core Engine** (`src/hafs/engine.py`): agent loop, repair loop (malformed JSON/args self-recover instead of crashing), circuit breaker (`repeat_call_limit`, `repeat_error_limit`), step/token/USD caps, and context compaction (`none` / `truncate` / `summarize`).
- **Built-in Tools & Sandbox** (`src/hafs/tools.py`, `src/hafs/sandbox.py`): `read_file`, `write_file`, `edit_file`, `list_dir`, `grep`, and `bash` inside a Linux namespace sandbox (`bubblewrap` + `prlimit`, no network, no `/home` or `/etc/passwd`, clean environment).
- **Modes** (`src/hafs/modes.py`): built-in `plan` (read-only), `build`, and `orkes` (`orchestrator`) modes, plus description-driven custom modes (via YAML, `--define-mode`, or created/switched dynamically at runtime via `create_mode` & `switch_mode` without privilege escalation).
- **Live Interactive Console** (`src/hafs/prompt_ui.py`): run `hafs chat <spec.yaml>` and press **`/`** — a real-time dropdown menu (`/plan`, `/build`, `/orkes`, `/mode`, `/modes`, `/tools`, `/skills`, `/mcp`, `/subagent`, `/status`, `/clear`, `/exit`) opens immediately underneath the prompt.
- **Skills** (`src/hafs/skills.py`): progressive disclosure from `SKILL.md` (YAML frontmatter) or inline definitions, loaded on demand via `load_skill`.
- **MCP Client & Built-in MCP Server** (`src/hafs/mcp.py`, `src/hafs/mcp_server.py`): zero-dependency stdlib JSON-RPC 2.0 (stdio & HTTP) to consume external MCP tools (`mcp__<server>__<tool>`), **plus** `hafs mcp-serve` so external agents (Claude Code, OpenCode, Antigravity, Hermes, Cursor) can use HAFS as a **Skill + MCP Server** to build custom user harnesses.
- **Sub-Agents** (`src/hafs/subagent.py`): `call_subagent` tool with depth cap (`max_depth`), call cap (`max_calls`), and shared token/USD budget accounting with the parent run.
- **Trace, Offline Replay & Evals** (`src/hafs/trace.py`, `src/hafs/evals.py`, `src/hafs/promotion.py`): JSONL trace recording, `hafs replay` offline (0 LLM calls), `hafs eval`, `hafs compare` (`dev` vs `prod` transfer gap), and `hafs promote`.
- **Gateway & Multi-Tenant Platform** (`src/hafs/gateway.py`, `src/hafs/store.py`, `src/hafs/server.py`): local inference queue/quota gateway, versioned SQLite store + public fork gallery, tenant-bound AES-256 + HMAC-SHA256 BYOK secret vault, and `hafs serve` HTTP API.

## Requirements
- Python `>= 3.11`
- Linux with `bubblewrap` (`bwrap`) and `util-linux` (`prlimit`) when using the sandboxed `bash` tool
- `openssl` when using the multi-tenant encrypted secret vault (`hafs secret` / `hafs serve`)
- An OpenAI-compatible local inference server (`llama-server`, vLLM, or Ollama) for the `dev` profile

## Installation & Quickstart

```bash
git clone https://github.com/peterpetir123/hafs.git
cd hafs
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Create a new harness (basic, orchestrator, or orkes with modes + sub-agents)
hafs init my-harness.yaml --template orkes
hafs validate my-harness.yaml
hafs mode list --spec my-harness.yaml

# Interactive console (press '/' to immediately open the live feature dropdown)
hafs chat my-harness.yaml

# Run the full test suite
pytest -v
```

## Use HAFS as a Skill + MCP Server in Your Agent

This repository ships with **[`SKILL.md`](SKILL.md)** and a built-in stdio MCP Server (**`hafs mcp-serve`**) so any AI agent (Claude Code, OpenCode, Antigravity, Hermes, Cursor) can scaffold, validate, test, and promote custom user harnesses directly:

```json
{
  "mcpServers": {
    "hafs": {
      "command": "hafs",
      "args": ["mcp-serve", "--workspace", "."]
    }
  }
}
```

Exposed MCP tools: `hafs_get_schema`, `hafs_init_harness`, `hafs_validate_harness`, `hafs_create_skill`, `hafs_list_modes`, `hafs_replay_trace`, and `hafs_check_promotion`.

See [TUTORIAL.md](TUTORIAL.md) and [SKILL.md](SKILL.md) for full step-by-step guides.

## License
[Apache-2.0](LICENSE)
