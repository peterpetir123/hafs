---
name: hafs-harness-builder
description: >
  Build, configure, test, and promote custom AI agent harnesses from scratch using HAFS
  (Harness Agent From Scratch) along with its built-in tools and MCP Server. Use this skill
  whenever a user wants to create a declarative YAML agent harness, configure agent modes
  (plan, build, orkes/orchestrator, custom), attach skills/MCP servers/sub-agents, test in a
  Bubblewrap sandbox, replay traces offline, or promote a harness from free local dev to BYOK prod.
---

# HAFS Harness Builder Skill (Tools + MCP)

This skill equips any AI agent (OpenCode, Claude Code, Antigravity, Hermes, Cursor, etc.) to
design, scaffold, validate, and test custom **agent harnesses** from scratch using **HAFS
(Harness Agent From Scratch)**.

## 1. Setup & MCP Server Connection

Install `hafs`:

```bash
git clone https://github.com/peterpetir123/hafs.git
cd hafs
pip install -e .
```

Connect the built-in HAFS MCP Server (`hafs mcp-serve`, stdio JSON-RPC 2.0, zero extra dependencies) to your agent:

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

Or run via `python3 -m hafs mcp-serve --workspace .`.

## 2. Available MCP Tools

Once the `hafs` MCP server is connected, use these tools:

| MCP Tool | Purpose |
| :--- | :--- |
| `hafs_get_schema` | Read the full `harness.schema.json` specification so you never guess YAML fields |
| `hafs_init_harness` | Scaffold a new declarative harness YAML (`basic`, `orchestrator`, or `orkes`) with modes, skills, MCP servers, permissions, and limits |
| `hafs_validate_harness` | Validate a harness YAML against the JSON Schema and return its canonical hash, tools, modes, skills, and MCP list |
| `hafs_create_skill` | Generate a new `SKILL.md` folder ready to attach to the user's harness |
| `hafs_list_modes` | List all built-in (`plan`, `build`, `orkes`, `orchestrator`) and custom modes in a spec |
| `hafs_replay_trace` | Replay a recorded JSONL trace offline (0 LLM tokens) against the current YAML spec to test permission/mode/tool changes |
| `hafs_check_promotion` | Run the Promotion Gate check before allowing the harness to run on the `prod` (BYOK) profile |

If MCP is not connected, all equivalent operations are available directly via CLI:
`hafs init`, `hafs validate`, `hafs skill create`, `hafs mode list`, `hafs chat`, `hafs run`, `hafs replay`, `hafs eval`, `hafs promote`.

## 3. Workflow for Building a User's Harness

Follow these steps in order:

1. **Understand the User's Goal (brief & concrete):**
   - Primary job of the agent (e.g., coding assistant, read-only auditor, multi-agent orchestrator, DevOps helper).
   - Initial & custom modes: built-in `plan` (read-only), `build` (coding + sandbox), `orkes` (sub-agent orchestration), plus any custom modes.
   - Additional skills (`SKILL.md`) and external MCP servers (`command` stdio or `url` HTTP).
   - `dev` profile (default: free local `hafs-qwen`) and `prod` profile (BYOK via `secret://...`, e.g., Gemini/OpenAI/OpenRouter).

2. **Scaffold Harness & Skills:**
   - Call `hafs_init_harness` (or `hafs init my-agent.yaml --template orkes`) with least-privilege permissions (`read_file`/`grep`/`list_dir` -> `allow`, `write_file`/`edit_file`/`bash` -> `ask`, per-server MCP rules via `"mcp:<name>": allow|ask|deny`).
   - If the user needs domain workflows, create them with `hafs_create_skill` and register their directory under `skills:`.

3. **Validate & Inspect:**
   - Call `hafs_validate_harness` to confirm the YAML strictly conforms to `harness.schema.json`.
   - Call `hafs_list_modes` to verify `plan`, `build`, `orkes`, and any custom modes are active.

4. **Test Locally in `dev` & Replay Offline:**
   - Launch the interactive console with the live `/` dropdown menu:
     ```bash
     hafs chat my-agent.yaml
     ```
     Inside the console, pressing **`/`** immediately opens the interactive command menu (`/plan`, `/build`, `/orkes`, `/mode`, `/modes`, `/tools`, `/skills`, `/mcp`, `/subagent`, `/status`, `/clear`, `/exit`).
   - Or run a one-shot task / offline replay:
     ```bash
     hafs run my-agent.yaml "Inspect this repository structure" --profile dev
     hafs replay .hafs/runs/<name>/*-dev.jsonl --spec my-agent.yaml
     ```

5. **Promotion Gate to `prod`:**
   - Call `hafs_check_promotion` (or `hafs promote my-agent.yaml`) to verify the spec hash matches a clean dev trace, has zero circuit-breaker stops, and fits within the USD budget before running `--profile prod`.

## 4. Mandatory Safety Rules
- Never place raw API keys in YAML; always use `secret://KEY_NAME` references.
- Never disable Bubblewrap sandbox isolation or bypass the Promotion Gate to hide errors.
- Default to `plan` (read-only) for initial inspection and switch to `build` / `orkes` for execution.
