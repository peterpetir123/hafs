"""Agent modes: default plan/build/orchestrator + user-defined & dynamic custom modes."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

from .tools import Tool

MODE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
WRITE_TOOLS = frozenset({"write_file", "edit_file", "bash"})
ALWAYS_ALLOWED_META_TOOLS = frozenset({"switch_mode", "create_mode", "load_skill"})


@dataclass(frozen=True)
class Mode:
    name: str
    description: str
    system_prompt: str
    read_only: bool = False
    tools: tuple[str, ...] | None = None
    builtin: bool = False


def _default_prompt_for(name: str, description: str, read_only: bool) -> str:
    ro_note = " This mode is READ-ONLY: do not modify files or run destructive commands." if read_only else ""
    return f"You are currently in '{name}' mode. Purpose: {description}.{ro_note}"


DEFAULT_MODES: dict[str, Mode] = {
    "plan": Mode(
        name="plan",
        description="Analyze the codebase and design a step-by-step plan without modifying files.",
        system_prompt=(
            "You are in PLAN mode (read-only). Inspect relevant files first using read tools, "
            "identify root causes and risks, and lay out a structured, verifiable plan before execution. "
            "Do not modify files in this mode; switch to 'build' mode when ready to implement."
        ),
        read_only=True,
        builtin=True,
    ),
    "build": Mode(
        name="build",
        description="Implement code changes, run commands/tests in the sandbox, and verify results.",
        system_prompt=(
            "You are in BUILD mode. Read files before modifying them, make minimal accurate changes, "
            "and verify the result before declaring completion."
        ),
        read_only=False,
        builtin=True,
    ),
    "orchestrator": Mode(
        name="orchestrator",
        description="Break complex tasks into subtasks, delegate to sub-agents in the right mode, and synthesize results.",
        system_prompt=(
            "You are in ORCHESTRATOR mode. Break large tasks into focused subtasks and delegate them "
            "via 'call_subagent' (choose 'plan', 'build', 'orkes', or create a custom mode via 'create_mode' "
            "as needed). Combine sub-agent outputs and verify consistency."
        ),
        read_only=False,
        builtin=True,
    ),
    "orkes": Mode(
        name="orkes",
        description="Orchestrator alias: break complex tasks into subtasks, delegate to sub-agents, and synthesize results.",
        system_prompt=(
            "You are in ORKES (Orchestrator) mode. Break large tasks into focused subtasks and delegate them "
            "via 'call_subagent' (choose 'plan', 'build', 'orkes', or create a custom mode via 'create_mode' "
            "as needed). Combine sub-agent outputs and verify consistency."
        ),
        read_only=False,
        builtin=True,
    ),
}


class ModeManager:
    """Manages active mode, user-defined YAML modes, and runtime mode creation/switching."""

    def __init__(
        self,
        modes: dict[str, Mode],
        *,
        active_mode: str = "build",
        allowed_base_tools: set[str] | None = None,
    ) -> None:
        self._modes: dict[str, Mode] = dict(modes)
        self._allowed_base_tools = set(allowed_base_tools) if allowed_base_tools is not None else None
        if active_mode not in self._modes:
            avail = ", ".join(self._modes)
            raise ValueError(f"mode '{active_mode}' not found; available: {avail}")
        self.active_name = active_mode

    @classmethod
    def from_spec(
        cls,
        spec: dict[str, Any],
        *,
        initial_mode: str | None = None,
        extra_modes: dict[str, str] | None = None,
        allowed_base_tools: set[str] | None = None,
    ) -> ModeManager:
        modes = dict(DEFAULT_MODES)
        for name, cfg in (spec.get("modes") or {}).items():
            if not MODE_NAME_RE.match(name):
                raise ValueError(f"invalid mode name: {name!r}")
            desc = str(cfg["description"]).strip()
            ro = bool(cfg.get("read_only", False))
            sp = str(cfg.get("system_prompt") or _default_prompt_for(name, desc, ro))
            tlist = tuple(cfg["tools"]) if cfg.get("tools") is not None else None
            modes[name] = Mode(name=name, description=desc, system_prompt=sp, read_only=ro, tools=tlist, builtin=False)

        for name, desc in (extra_modes or {}).items():
            if not MODE_NAME_RE.match(name):
                raise ValueError(f"invalid mode name: {name!r}")
            modes[name] = Mode(
                name=name,
                description=desc,
                system_prompt=_default_prompt_for(name, desc, False),
                read_only=False,
                builtin=False,
            )

        active = initial_mode or spec.get("default_mode") or "build"
        return cls(modes, active_mode=active, allowed_base_tools=allowed_base_tools)

    @property
    def active(self) -> Mode:
        return self._modes[self.active_name]

    def names(self) -> list[str]:
        return list(self._modes.keys())

    def get(self, name: str) -> Mode | None:
        return self._modes.get(name)

    def clone(self, *, active_mode: str) -> ModeManager:
        return ModeManager(dict(self._modes), active_mode=active_mode, allowed_base_tools=self._allowed_base_tools)

    def create_mode(
        self,
        name: str,
        description: str,
        *,
        read_only: bool = False,
        tools: list[str] | None = None,
        system_prompt: str | None = None,
    ) -> Mode:
        if not MODE_NAME_RE.match(name):
            raise ValueError("mode name must be lowercase letters/digits/'-'/'_' (starting with a letter, max 32 chars)")
        if not description.strip():
            raise ValueError("mode description is required")
        tlist: tuple[str, ...] | None = None
        if tools is not None:
            # Never allow privilege escalation beyond tools registered in this harness.
            if self._allowed_base_tools is not None:
                unknown = [t for t in tools if t not in self._allowed_base_tools and t not in ALWAYS_ALLOWED_META_TOOLS]
                if unknown:
                    raise ValueError(f"mode '{name}' requested tools outside harness: {', '.join(unknown)}")
            tlist = tuple(tools)
        sp = (system_prompt or "").strip() or _default_prompt_for(name, description.strip(), read_only)
        m = Mode(name=name, description=description.strip(), system_prompt=sp, read_only=read_only, tools=tlist, builtin=False)
        self._modes[name] = m
        return m

    def switch_mode(self, name: str) -> Mode:
        if name not in self._modes:
            avail = ", ".join(self._modes)
            raise ValueError(f"unknown mode '{name}'; available: {avail}")
        self.active_name = name
        return self._modes[name]

    def filter_tool_names(self, all_registered: list[str]) -> list[str]:
        m = self.active
        allowed = list(all_registered)
        if m.tools is not None:
            want = set(m.tools) | ALWAYS_ALLOWED_META_TOOLS
            allowed = [t for t in allowed if t in want]
        if m.read_only:
            allowed = [t for t in allowed if t not in WRITE_TOOLS]
        return allowed

    def prompt_block(self) -> str:
        m = self.active
        lines = [
            f"[Active Mode: {m.name}]",
            m.system_prompt,
            "",
            "[Available Modes] (use switch_mode to switch, or create_mode to create a new mode):",
        ]
        for mode in self._modes.values():
            marker = "*" if mode.name == m.name else "-"
            ro = " [read-only]" if mode.read_only else ""
            lines.append(f"{marker} {mode.name}{ro}: {mode.description}")
        return "\n".join(lines)

    def make_tools(self, on_change: Callable[[str, str, str], None] | None = None) -> list[Tool]:
        def _switch(args: dict[str, Any]) -> str:
            prev = self.active_name
            m = self.switch_mode(args["mode"])
            reason = args.get("reason") or ""
            if on_change:
                on_change("mode_switch", m.name, f"{prev} -> {m.name}" + (f" ({reason})" if reason else ""))
            return f"Switched mode: {prev} -> {m.name}. {m.description}"

        def _create(args: dict[str, Any]) -> str:
            m = self.create_mode(
                args["name"],
                args["description"],
                read_only=bool(args.get("read_only", False)),
                tools=args.get("tools"),
                system_prompt=args.get("system_prompt"),
            )
            if args.get("activate", True):
                self.switch_mode(m.name)
            if on_change:
                on_change("mode_create", m.name, m.description)
            state = "and activated" if args.get("activate", True) else "and ready to use"
            return f"Created mode '{m.name}' ({state}): {m.description}"

        return [
            Tool(
                name="switch_mode",
                description="Switch to another agent mode (e.g. plan, build, orkes, orchestrator, or a custom mode).",
                parameters={
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["mode"],
                    "properties": {
                        "mode": {"type": "string", "minLength": 1},
                        "reason": {"type": "string"},
                    },
                },
                handler=_switch,
            ),
            Tool(
                name="create_mode",
                description="Create a new agent mode by specifying its name and purpose description (optional read_only & tool subset).",
                parameters={
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["name", "description"],
                    "properties": {
                        "name": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,31}$"},
                        "description": {"type": "string", "minLength": 1},
                        "read_only": {"type": "boolean"},
                        "tools": {"type": "array", "items": {"type": "string", "minLength": 1}},
                        "system_prompt": {"type": "string"},
                        "activate": {"type": "boolean"},
                    },
                },
                handler=_create,
            ),
        ]
