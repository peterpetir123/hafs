"""Bounded sub-agent delegation with depth caps and shared parent token/USD budget."""

from __future__ import annotations

import copy
import threading
from dataclasses import dataclass
from typing import Any, Callable

from .modes import ModeManager
from .permissions import PermissionGate
from .providers import Provider
from .skills import SkillRegistry
from .tools import Tool, ToolRegistry


@dataclass(frozen=True)
class SubagentConfig:
    enabled: bool = True
    max_depth: int = 2
    max_calls: int = 5
    max_steps_per_call: int = 8

    @classmethod
    def from_spec(cls, spec: dict[str, Any]) -> SubagentConfig:
        cfg = spec.get("subagents") or {}
        tools = spec.get("tools") or []
        enabled = bool(cfg.get("enabled", ("call_subagent" in tools) or bool(cfg)))
        return cls(
            enabled=enabled,
            max_depth=int(cfg.get("max_depth", 2)),
            max_calls=int(cfg.get("max_calls", 5)),
            max_steps_per_call=int(cfg.get("max_steps_per_call", 8)),
        )


class SubagentBudget:
    """Single source of truth for calls, tokens, and USD across root + all nested sub-agents."""

    def __init__(self, max_calls: int, max_tokens: int, budget_usd: float | None) -> None:
        self.max_calls = max_calls
        self.max_tokens = max_tokens
        self.budget_usd = budget_usd
        self._lock = threading.Lock()
        self.calls_used = 0
        self.tokens_used = 0
        self.cost_used = 0.0

    def add_llm_usage(self, tokens: int, cost_usd: float) -> tuple[int, float]:
        with self._lock:
            self.tokens_used += tokens
            self.cost_used += cost_usd
            return self.tokens_used, self.cost_used

    def snapshot(self) -> tuple[int, float]:
        with self._lock:
            return self.tokens_used, self.cost_used

    def reserve_call(self) -> tuple[int, float | None]:
        with self._lock:
            if self.calls_used >= self.max_calls:
                raise RuntimeError(f"batas panggilan sub-agent tercapai ({self.max_calls})")
            rem_tokens = self.max_tokens - self.tokens_used
            if rem_tokens <= 0:
                raise RuntimeError("sisa token run induk sudah habis; sub-agent ditolak")
            rem_budget: float | None = None
            if self.budget_usd is not None:
                rem_budget = self.budget_usd - self.cost_used
                if rem_budget <= 0:
                    raise RuntimeError("sisa budget USD run induk sudah habis; sub-agent ditolak")
            self.calls_used += 1
            return rem_tokens, rem_budget


def make_subagent_tool(
    *,
    parent_spec: dict[str, Any],
    provider: Provider,
    base_registry: ToolRegistry,
    gate: PermissionGate,
    mode_manager: ModeManager,
    skill_registry: SkillRegistry | None,
    config: SubagentConfig,
    budget: SubagentBudget,
    depth: int,
    emit_event: Callable[[dict[str, Any]], None],
    run_fn: Callable[..., Any],
) -> Tool:
    """Create the `call_subagent` tool wired to run an isolated child agent loop."""

    def _call_subagent(args: dict[str, Any]) -> str:
        if depth >= config.max_depth:
            raise PermissionError(f"kedalaman sub-agent maksimum ({config.max_depth}) tercapai")

        task = str(args["task"])
        target_mode = str(args.get("mode") or "build")
        role = str(args.get("role") or f"{target_mode}-worker")
        req_steps = int(args.get("max_steps") or config.max_steps_per_call)
        child_steps = max(1, min(req_steps, config.max_steps_per_call))

        if mode_manager.get(target_mode) is None:
            avail = ", ".join(mode_manager.names())
            raise ValueError(f"mode sub-agent '{target_mode}' tidak dikenal; tersedia: {avail}")

        budget.reserve_call()

        child_spec = copy.deepcopy(parent_spec)
        child_spec["limits"] = dict(parent_spec["limits"])
        child_spec["limits"]["max_steps"] = child_steps

        # Clone base tools for child (excluding parent's bound mode/subagent closures)
        child_reg = ToolRegistry()
        for t in base_registry.all_tools():
            if t.name not in ("switch_mode", "create_mode", "call_subagent"):
                child_reg.register(t)

        child_modes = mode_manager.clone(active_mode=target_mode)
        emit_event(
            {
                "type": "subagent_start",
                "depth": depth + 1,
                "role": role,
                "mode": target_mode,
                "task_preview": task[:120],
            }
        )

        child_res = run_fn(
            child_spec,
            f"[Peran sub-agent: {role}]\n{task}",
            provider=provider,
            registry=child_reg,
            gate=gate,
            mode_manager=child_modes,
            skill_registry=skill_registry,
            subagent_config=config,
            _subagent_budget=budget,
            _depth=depth + 1,
        )

        emit_event(
            {
                "type": "subagent_end",
                "depth": depth + 1,
                "role": role,
                "mode": target_mode,
                "status": child_res.status,
                "steps": child_res.steps,
                "tokens": child_res.total_tokens,
                "cost_usd": child_res.total_cost_usd,
            }
        )

        header = (
            f"[subagent role={role} mode={target_mode} status={child_res.status} "
            f"steps={child_res.steps} tokens={child_res.total_tokens}]"
        )
        body = child_res.final_text or (f"stop_reason: {child_res.stop_reason}" if child_res.stop_reason else "(kosong)")
        return f"{header}\n{body}"

    return Tool(
        name="call_subagent",
        description=(
            "Delegasikan subtugas fokus ke sub-agent terisolasi dengan mode tertentu "
            "(plan, build, orchestrator, atau mode kustom yang sudah dibuat)."
        ),
        parameters={
            "type": "object",
            "additionalProperties": False,
            "required": ["task"],
            "properties": {
                "task": {"type": "string", "minLength": 1},
                "mode": {"type": "string", "minLength": 1},
                "role": {"type": "string", "minLength": 1},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": 50},
            },
        },
        handler=_call_subagent,
    )
