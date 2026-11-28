"""Unified runtime assembly for HAFS: permissions, tools, sandbox, skills, modes, MCP, and sub-agents."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from .mcp import MCPManager
from .modes import ModeManager
from .permissions import PermissionGate
from .sandbox import BubblewrapSandbox, SandboxConfig
from .skills import SkillRegistry
from .subagent import SubagentConfig
from .tools import ToolRegistry, build_builtin_registry


@dataclass
class RuntimeContext:
    gate: PermissionGate
    registry: ToolRegistry
    mode_manager: ModeManager | None
    skill_registry: SkillRegistry
    subagent_config: SubagentConfig
    mcp_manager: MCPManager


@contextmanager
def open_runtime(
    spec: dict[str, Any],
    workspace: str | Path,
    *,
    confirm: Callable[[str, dict[str, Any]], bool] | None = None,
    sandbox: BubblewrapSandbox | None = None,
    sandbox_config: SandboxConfig | None = None,
    mode: str | None = None,
    extra_modes: dict[str, str] | None = None,
    enable_modes: bool | None = None,
    enable_mcp: bool = True,
    allow_stdio_mcp: bool = True,
    resolve_secret: Callable[[str], str] | None = None,
) -> Iterator[RuntimeContext]:
    """Assemble all harness subsystems and guarantee MCP subprocess cleanup on exit."""
    ws = Path(workspace).resolve()
    gate = PermissionGate.from_spec(spec, ws, confirm=confirm)

    tools_list = spec.get("tools")
    sb = sandbox
    if sb is None and tools_list and "bash" in tools_list:
        sb = BubblewrapSandbox(sandbox_config or SandboxConfig())

    registry = build_builtin_registry(gate, tools_list, sandbox=sb)
    skill_registry = SkillRegistry.from_spec(spec, ws)
    subagent_config = SubagentConfig.from_spec(spec)

    if enable_mcp and not allow_stdio_mcp:
        for srv_name, cfg in (spec.get("mcp_servers") or {}).items():
            if "command" in cfg:
                raise PermissionError(
                    f"mcp_servers.{srv_name} menggunakan stdio 'command' yang dinonaktifkan pada server multi-tenant"
                )

    mcp_manager = (
        MCPManager.from_spec(spec, workspace=str(ws), resolve_secret=resolve_secret)
        if enable_mcp and spec.get("mcp_servers")
        else MCPManager()
    )
    try:
        mcp_manager.register_into(registry)

        # Activate ModeManager when requested, configured in spec, or when modes/subagents are enabled
        use_modes = (
            enable_modes
            if enable_modes is not None
            else bool(
                mode
                or extra_modes
                or spec.get("default_mode")
                or spec.get("modes")
                or subagent_config.enabled
                or (tools_list and ("switch_mode" in tools_list or "create_mode" in tools_list))
            )
        )
        mode_manager = (
            ModeManager.from_spec(
                spec,
                initial_mode=mode,
                extra_modes=extra_modes,
                allowed_base_tools=set(registry.names()) | ({"call_subagent"} if subagent_config.enabled else set()),
            )
            if use_modes
            else None
        )

        yield RuntimeContext(
            gate=gate,
            registry=registry,
            mode_manager=mode_manager,
            skill_registry=skill_registry,
            subagent_config=subagent_config,
            mcp_manager=mcp_manager,
        )
    finally:
        mcp_manager.close()
