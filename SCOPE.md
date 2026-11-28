# HAFS: Scope

## What is HAFS
A platform where developers build their own **agent harnesses** (agent loop, tools, permissions, context, limits).
Harnesses are defined as **data** (YAML, see `spec/harness.schema.json`), not code.

## Value Proposition
Engineering an agent harness is token-expensive. HAFS uses a local model (e.g., Qwen 3.5-9B) as a
**free dev model** for rapid iteration so broken harnesses never burn paid LLM API credits.
Production uses the user's own LLM API (BYOK).

## Principles
1. A harness that has not passed in `dev` cannot touch `prod` (Promotion Gate).
2. Local Qwen catches **structural** bugs (loops, formatting, tool schemas, permissions). **Behavioral** bugs only show up on prod models — so `prod` still enforces hard budget caps and circuit breakers.
3. Sandboxing is mandatory before supporting external users.

## Target
- Users: developers (declarative YAML specs) and AI agents (via `SKILL.md` + `hafs mcp-serve`).
- Local-first open-source engine with optional multi-tenant HTTP server.

## Roadmap Status
- [x] Phase 0: scope, JSON Schema spec, benchmark script
- [x] Phase 1: core engine (loop, provider adapter, tool registry, repair loop, circuit breaker, compaction)
- [x] Phase 2: terminal CLI, JSONL traces, offline record/replay, `dev` -> `prod` Promotion Gate
- [x] Phase 3: isolated sandbox (`bubblewrap` + `prlimit`) & local Qwen queue/quota gateway
- [x] Phase 4: automated eval harness (`hafs eval`, `hafs compare`, Promotion Gate integration)
- [x] Phase 5: multi-tenant terminal platform (SQLite store, encrypted BYOK vault, versioning, public fork, `hafs serve` API)
- [x] Phase 6: full extensions — Skills (`SKILL.md`), Modes (`plan`/`build`/`orkes`/`orchestrator` + custom & dynamic), MCP Client (stdio & HTTP), built-in MCP Server (`hafs mcp-serve`), Sub-Agents (`call_subagent` with shared budget), `edit_file`, live `/` interactive dropdown (`hafs chat`), and English documentation
