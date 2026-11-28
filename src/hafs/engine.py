"""Core HAFS agent loop: modes, skills, sub-agents, repair loop, compaction, caps, and circuit breaker."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

from .modes import ModeManager
from .permissions import PermissionGate
from .providers import Provider, ToolCall
from .skills import SkillRegistry
from .subagent import SubagentBudget, SubagentConfig, make_subagent_tool
from .tools import ToolRegistry


@dataclass
class RunResult:
    status: str  # completed | max_steps | max_tokens | budget_exceeded | circuit_breaker
    final_text: str = ""
    stop_reason: str | None = None
    steps: int = 0
    total_tokens: int = 0
    total_cost_usd: float = 0.0
    messages: list[dict[str, Any]] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)


def _estimate_tokens(messages: list[dict[str, Any]]) -> int:
    # ponytail: chars/4 heuristic; upgrade to tiktoken or provider token-count API when billing precision matters.
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages) // 4


def _truncate_text(text: str, max_chars: int | None) -> str:
    if max_chars is None or len(text) <= max_chars:
        return text
    dropped = len(text) - max_chars
    return f"{text[:max_chars]}\n...[truncated {dropped} chars]"


def _group_turns(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group messages into atomic turns so assistant tool_calls stay paired with tool replies."""
    groups: list[list[dict[str, Any]]] = []
    i = 0
    while i < len(messages):
        m = messages[i]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            grp = [m]
            i += 1
            while i < len(messages) and messages[i].get("role") == "tool":
                grp.append(messages[i])
                i += 1
            groups.append(grp)
        else:
            groups.append([m])
            i += 1
    return groups


def _compact_messages(
    messages: list[dict[str, Any]],
    max_tokens: int | None,
    mode: str,
    provider: Provider,
) -> tuple[list[dict[str, Any]], int, float]:
    """Compact oldest middle turns while preserving system prompt, initial user prompt, and latest turn."""
    if not max_tokens or mode == "none" or _estimate_tokens(messages) <= max_tokens:
        return messages, 0, 0.0
    if len(messages) <= 3:
        return messages, 0, 0.0

    head = messages[:2]  # system + initial user prompt
    middle_groups = _group_turns(messages[2:])
    if len(middle_groups) <= 1:
        return messages, 0, 0.0

    dropped: list[dict[str, Any]] = []
    while len(middle_groups) > 1:
        candidate = head + [m for g in middle_groups for m in g]
        if _estimate_tokens(candidate) <= max_tokens:
            break
        dropped.extend(middle_groups.pop(0))

    if not dropped:
        return messages, 0, 0.0

    kept = [m for g in middle_groups for m in g]
    extra_tokens = 0
    extra_cost = 0.0
    if mode == "summarize":
        summary_req = [
            {"role": "system", "content": "Ringkas riwayat percakapan agent secara padat dalam 3-5 poin."},
            {"role": "user", "content": json.dumps(dropped, ensure_ascii=False)[:8000]},
        ]
        resp = provider.complete(summary_req, [])
        extra_tokens = resp.prompt_tokens + resp.completion_tokens
        extra_cost = resp.cost_usd
        note = {"role": "system", "content": f"[Ringkasan langkah sebelumnya]\n{resp.content or ''}"}
        return head + [note] + kept, extra_tokens, extra_cost

    return head + kept, 0, 0.0


def _call_signature(tc: ToolCall) -> tuple[str, str]:
    if tc.arguments is not None:
        return tc.name, json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False)
    return tc.name, tc.raw_arguments


def _assistant_message(content: str | None, tool_calls: list[ToolCall]) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": content or ""}
    if tool_calls:
        msg["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.name,
                    "arguments": (
                        json.dumps(tc.arguments, ensure_ascii=False)
                        if tc.arguments is not None
                        else tc.raw_arguments
                    ),
                },
            }
            for tc in tool_calls
        ]
    return msg


def _compose_system_prompt(
    base_prompt: str,
    mode_manager: ModeManager | None,
    skill_registry: SkillRegistry | None,
) -> str:
    parts = [base_prompt.strip()]
    if mode_manager is not None:
        parts.append(mode_manager.prompt_block())
    if skill_registry is not None and len(skill_registry) > 0:
        parts.append(skill_registry.prompt_block())
    return "\n\n".join(p for p in parts if p)


def run(
    spec: dict[str, Any],
    user_prompt: str,
    *,
    provider: Provider,
    registry: ToolRegistry,
    gate: PermissionGate,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    mode_manager: ModeManager | None = None,
    skill_registry: SkillRegistry | None = None,
    subagent_config: SubagentConfig | None = None,
    history: list[dict[str, Any]] | None = None,
    _subagent_budget: SubagentBudget | None = None,
    _depth: int = 0,
) -> RunResult:
    """Execute one harness run with modes, skills, sub-agents, repair loop, context limits, and circuit breaker."""
    limits = spec["limits"]
    max_steps: int = limits["max_steps"]
    max_tokens_per_run: int = limits["max_tokens_per_run"]
    budget_cap: float | None = limits.get("budget_usd_per_run")
    repeat_call_limit: int = limits.get("repeat_call_limit", 3)
    repeat_error_limit: int = limits.get("repeat_error_limit", 3)

    ctx = spec.get("context") or {}
    ctx_max_tokens: int | None = ctx.get("max_tokens")
    tool_output_max_chars: int | None = ctx.get("tool_output_max_chars")
    compaction_mode: str = ctx.get("compaction", "truncate")

    trace: list[dict[str, Any]] = []

    def emit(event: dict[str, Any]) -> None:
        trace.append(event)
        if on_event:
            on_event(event)

    # Shared budget across root + any sub-agents (single source of truth, zero double-counting)
    sa_cfg = subagent_config if subagent_config is not None else SubagentConfig.from_spec(spec)
    budget = _subagent_budget
    if budget is None and sa_cfg.enabled:
        budget = SubagentBudget(sa_cfg.max_calls, max_tokens_per_run, budget_cap)
    start_budget_tokens, start_budget_cost = budget.snapshot() if budget is not None else (0, 0.0)
    local_tokens = 0
    local_cost = 0.0

    def _add_usage(tokens: int, cost: float) -> tuple[int, float]:
        nonlocal local_tokens, local_cost
        local_tokens += tokens
        local_cost += cost
        if budget is not None:
            return budget.add_llm_usage(tokens, cost)
        return local_tokens, local_cost

    def _run_usage() -> tuple[int, float]:
        if budget is not None:
            cur_t, cur_c = budget.snapshot()
            return cur_t - start_budget_tokens, cur_c - start_budget_cost
        return local_tokens, local_cost

    def _tree_usage() -> tuple[int, float]:
        if budget is not None:
            return budget.snapshot()
        return local_tokens, local_cost

    # Register dynamic tools (skills, modes, sub-agent) without mutating caller's base registry unexpectedly
    active_reg = ToolRegistry()
    for t in registry.all_tools():
        active_reg.register(t)

    if skill_registry is not None and len(skill_registry) > 0 and not active_reg.has("load_skill"):
        active_reg.register(skill_registry.make_tool())

    if mode_manager is not None:
        for mt in mode_manager.make_tools(
            on_change=lambda kind, name, detail: emit({"type": kind, "mode": name, "detail": detail})
        ):
            if not active_reg.has(mt.name):
                active_reg.register(mt)

    if sa_cfg.enabled and _depth < sa_cfg.max_depth and not active_reg.has("call_subagent"):
        assert budget is not None
        sa_modes = mode_manager or ModeManager.from_spec(spec, allowed_base_tools=set(active_reg.names()))
        active_reg.register(
            make_subagent_tool(
                parent_spec=spec,
                provider=provider,
                base_registry=active_reg,
                gate=gate,
                mode_manager=sa_modes,
                skill_registry=skill_registry,
                config=sa_cfg,
                budget=budget,
                depth=_depth,
                emit_event=emit,
                run_fn=run,
            )
        )

    base_sys_prompt = spec["system_prompt"]
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _compose_system_prompt(base_sys_prompt, mode_manager, skill_registry)},
    ]
    if history:
        messages.extend([m for m in history if m.get("role") != "system"])
    messages.append({"role": "user", "content": user_prompt})

    def _finish(status: str, *, final_text: str = "", stop_reason: str | None = None, steps: int = 0) -> RunResult:
        rtok, rcost = _run_usage()
        return RunResult(
            status=status,
            final_text=final_text,
            stop_reason=stop_reason,
            steps=steps,
            total_tokens=rtok,
            total_cost_usd=rcost,
            messages=messages,
            trace=trace,
        )

    consecutive_errors = 0
    last_call_sig: tuple[str, str] | None = None
    repeat_call_count = 0

    for step in range(1, max_steps + 1):
        # Refresh system prompt & active tool list in case mode changed in previous step
        messages[0]["content"] = _compose_system_prompt(base_sys_prompt, mode_manager, skill_registry)
        allowed_tool_names = (
            mode_manager.filter_tool_names(active_reg.names()) if mode_manager is not None else active_reg.names()
        )
        tool_schemas = active_reg.openai_schemas(only_names=allowed_tool_names)

        messages, comp_toks, comp_cost = _compact_messages(
            messages, ctx_max_tokens, compaction_mode, provider
        )
        if comp_toks or comp_cost:
            tree_t, tree_c = _add_usage(comp_toks, comp_cost)
            emit({"type": "compaction", "step": step, "mode": compaction_mode, "tokens": comp_toks})
            if tree_t > max_tokens_per_run:
                return _finish(
                    "max_tokens",
                    stop_reason=f"max_tokens_per_run ({max_tokens_per_run}) exceeded during compaction ({tree_t})",
                    steps=step,
                )
            if budget_cap is not None and tree_c > budget_cap:
                return _finish(
                    "budget_exceeded",
                    stop_reason=f"budget_usd_per_run ({budget_cap}) exceeded during compaction ({tree_c:.4f})",
                    steps=step,
                )

        resp = provider.complete(messages, tool_schemas)
        tree_t, tree_c = _add_usage(resp.prompt_tokens + resp.completion_tokens, resp.cost_usd)
        llm_ev: dict[str, Any] = {
            "type": "llm",
            "step": step,
            "prompt_tokens": resp.prompt_tokens,
            "completion_tokens": resp.completion_tokens,
            "cost_usd": resp.cost_usd,
            "tool_calls": [tc.name for tc in resp.tool_calls],
        }
        if mode_manager is not None:
            llm_ev["mode"] = mode_manager.active_name
        if resp.finish_reason:
            llm_ev["finish_reason"] = resp.finish_reason
        emit(llm_ev)

        if tree_t > max_tokens_per_run:
            return _finish(
                "max_tokens",
                stop_reason=f"max_tokens_per_run ({max_tokens_per_run}) exceeded ({tree_t})",
                steps=step,
            )
        if budget_cap is not None and tree_c > budget_cap:
            return _finish(
                "budget_exceeded",
                stop_reason=f"budget_usd_per_run ({budget_cap}) exceeded ({tree_c:.4f})",
                steps=step,
            )

        if not resp.tool_calls:
            messages.append(_assistant_message(resp.content, []))
            return _finish("completed", final_text=resp.content or "", steps=step)

        messages.append(_assistant_message(resp.content, resp.tool_calls))

        allowed_set = set(allowed_tool_names)
        for tc in resp.tool_calls:
            error_kind: str | None = None
            output: str

            if tc.parse_error:
                error_kind = "bad_json"
                output = f"ERROR (bad_json): {tc.parse_error}. Return a valid JSON object matching the tool schema."
            elif mode_manager is not None and active_reg.has(tc.name) and tc.name not in allowed_set:
                error_kind = "mode_restricted"
                output = (
                    f"ERROR (mode_restricted): tool '{tc.name}' tidak diizinkan pada mode "
                    f"'{mode_manager.active_name}'. Gunakan switch_mode terlebih dahulu jika perlu."
                )
            else:
                args = tc.arguments or {}
                val_err = active_reg.validate(tc.name, args)
                if val_err:
                    error_kind = "invalid_args"
                    output = f"ERROR (invalid_args): {val_err}. Fix the arguments and retry."
                else:
                    allowed, reason = gate.check_tool(tc.name, args)
                    if not allowed:
                        error_kind = "permission_denied"
                        output = f"ERROR (permission_denied): {reason}"
                    else:
                        try:
                            output = active_reg.execute(tc.name, args)
                        except PermissionError as exc:
                            error_kind = "permission_denied"
                            output = f"ERROR (permission_denied): {exc}"
                        except Exception as exc:
                            error_kind = "tool_error"
                            output = f"ERROR (tool_error): {type(exc).__name__}: {exc}"

            output = _truncate_text(output, tool_output_max_chars)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "name": tc.name,
                    "content": output,
                }
            )
            emit(
                {
                    "type": "tool",
                    "step": step,
                    "tool": tc.name,
                    "ok": error_kind is None,
                    "error_kind": error_kind,
                    "output_chars": len(output),
                }
            )

            # Re-check shared tree budget after tool execution (e.g. call_subagent spent tokens/USD)
            tree_t, tree_c = _tree_usage()
            if tree_t > max_tokens_per_run:
                return _finish(
                    "max_tokens",
                    stop_reason=f"max_tokens_per_run ({max_tokens_per_run}) exceeded ({tree_t})",
                    steps=step,
                )
            if budget_cap is not None and tree_c > budget_cap:
                return _finish(
                    "budget_exceeded",
                    stop_reason=f"budget_usd_per_run ({budget_cap}) exceeded ({tree_c:.4f})",
                    steps=step,
                )

            if error_kind is not None:
                consecutive_errors += 1
                if consecutive_errors >= repeat_error_limit:
                    return _finish(
                        "circuit_breaker",
                        stop_reason=f"repeat_error_limit ({repeat_error_limit}) reached ({error_kind})",
                        steps=step,
                    )
            else:
                consecutive_errors = 0

            sig = _call_signature(tc)
            if sig == last_call_sig:
                repeat_call_count += 1
                if repeat_call_count >= repeat_call_limit:
                    return _finish(
                        "circuit_breaker",
                        stop_reason=f"repeat_call_limit ({repeat_call_limit}) reached for '{tc.name}'",
                        steps=step,
                    )
            else:
                last_call_sig = sig
                repeat_call_count = 1

    return _finish("max_steps", stop_reason=f"max_steps ({max_steps}) reached", steps=max_steps)
