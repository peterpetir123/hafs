"""Tool registry with JSON Schema validation and safe built-in filesystem tools."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

import jsonschema

from .permissions import PermissionGate
from .sandbox import BubblewrapSandbox

MAX_READ_BYTES = 256 * 1024
MAX_GREP_MATCHES = 100


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], str]


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self._validators: dict[str, jsonschema.Draft202012Validator] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool
        self._validators[tool.name] = jsonschema.Draft202012Validator(tool.parameters)

    def has(self, name: str) -> bool:
        return name in self._tools

    def names(self) -> list[str]:
        return list(self._tools.keys())

    def all_tools(self) -> list[Tool]:
        return list(self._tools.values())

    def openai_schemas(self, only_names: list[str] | None = None) -> list[dict[str, Any]]:
        allowed = set(only_names) if only_names is not None else None
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in self._tools.values()
            if allowed is None or t.name in allowed
        ]

    def validate(self, name: str, args: dict[str, Any]) -> str | None:
        if name not in self._tools:
            return f"unknown tool '{name}'; available: {', '.join(self._tools) or 'none'}"
        errs = sorted(self._validators[name].iter_errors(args), key=lambda e: list(e.path))
        if errs:
            return "; ".join(
                f"{'.'.join(str(p) for p in e.path) or '<args>'}: {e.message}" for e in errs
            )
        return None

    def execute(self, name: str, args: dict[str, Any]) -> str:
        return self._tools[name].handler(args)


def build_builtin_registry(
    gate: PermissionGate,
    allowed_tools: list[str] | None = None,
    *,
    sandbox: BubblewrapSandbox | None = None,
) -> ToolRegistry:
    """Create a registry with built-in filesystem tools guarded by `gate` (and optional sandboxed `bash`)."""

    def _read_file(args: dict[str, Any]) -> str:
        p = gate.resolve_path(args["path"])
        if not p.is_file():
            raise ValueError(f"not a file: {args['path']}")
        with p.open("rb") as f:
            raw = f.read(MAX_READ_BYTES + 1)
        truncated = len(raw) > MAX_READ_BYTES
        text = raw[:MAX_READ_BYTES].decode("utf-8", errors="replace")
        return text + ("\n...[file truncated at 256KB]" if truncated else "")

    def _list_dir(args: dict[str, Any]) -> str:
        p = gate.resolve_path(args.get("path", "."))
        if not p.is_dir():
            raise ValueError(f"not a directory: {args.get('path', '.')}")
        entries = sorted(p.iterdir(), key=lambda x: x.name)
        return "\n".join(e.name + ("/" if e.is_dir() else "") for e in entries) or "(empty)"

    def _grep(args: dict[str, Any]) -> str:
        try:
            rx = re.compile(args["pattern"])
        except re.error as exc:
            raise ValueError(f"invalid regex: {exc}") from exc
        root = gate.resolve_path(args.get("dir", "."))
        if not root.exists():
            raise ValueError(f"path does not exist: {args.get('dir', '.')}")
        files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file())
        matches: list[str] = []
        for fpath in files:
            try:
                safe = gate.resolve_path(str(fpath.relative_to(gate.workspace)))
            except (PermissionError, ValueError):
                continue
            try:
                with safe.open("rb") as f:
                    sample = f.read(4096)
                    if b"\x00" in sample:
                        continue
                text = safe.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rel = safe.relative_to(gate.workspace)
            for lineno, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    matches.append(f"{rel}:{lineno}: {line}")
                    if len(matches) >= MAX_GREP_MATCHES:
                        matches.append(f"...[stopped at {MAX_GREP_MATCHES} matches]")
                        return "\n".join(matches)
        return "\n".join(matches) or "(no matches)"

    def _write_file(args: dict[str, Any]) -> str:
        p = gate.resolve_path(args["path"])
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(args["content"], encoding="utf-8")
        return f"wrote {len(args['content'])} chars to {p.relative_to(gate.workspace)}"

    def _edit_file(args: dict[str, Any]) -> str:
        p = gate.resolve_path(args["path"])
        if not p.is_file():
            raise ValueError(f"not a file: {args['path']}")
        text = p.read_text(encoding="utf-8")
        target = args["target"]
        count = text.count(target)
        if count == 0:
            raise ValueError(f"target text not found in {args['path']}")
        updated = text.replace(target, args["replacement"])
        p.write_text(updated, encoding="utf-8")
        return f"replaced {count} occurrence(s) in {p.relative_to(gate.workspace)}"

    def _bash(args: dict[str, Any]) -> str:
        if sandbox is None:
            raise PermissionError("bash tool requires an active sandbox")
        cwd = gate.resolve_path(args.get("cwd", "."))
        if not cwd.is_dir():
            raise ValueError(f"not a directory: {args.get('cwd', '.')}")
        rel = str(cwd.relative_to(gate.workspace))
        res = sandbox.run(args["command"], gate.workspace, cwd_rel=rel)
        header = f"[exit={res.exit_code}" + (" timed_out" if res.timed_out else "") + "]"
        return f"{header}\n{res.output}" if res.output else header

    builtins = {
        "read_file": Tool(
            name="read_file",
            description="Read a UTF-8 text file inside the workspace.",
            parameters={
                "type": "object",
                "additionalProperties": False,
                "required": ["path"],
                "properties": {"path": {"type": "string", "minLength": 1}},
            },
            handler=_read_file,
        ),
        "list_dir": Tool(
            name="list_dir",
            description="List files and subdirectories in a workspace directory.",
            parameters={
                "type": "object",
                "additionalProperties": False,
                "properties": {"path": {"type": "string", "minLength": 1}},
            },
            handler=_list_dir,
        ),
        "grep": Tool(
            name="grep",
            description="Search regex pattern in files under a workspace directory.",
            parameters={
                "type": "object",
                "additionalProperties": False,
                "required": ["pattern"],
                "properties": {
                    "pattern": {"type": "string", "minLength": 1},
                    "dir": {"type": "string", "minLength": 1},
                },
            },
            handler=_grep,
        ),
        "write_file": Tool(
            name="write_file",
            description="Write UTF-8 text to a file inside the workspace.",
            parameters={
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "content"],
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "content": {"type": "string"},
                },
            },
            handler=_write_file,
        ),
        "edit_file": Tool(
            name="edit_file",
            description="Replace exact target text in a UTF-8 file inside the workspace.",
            parameters={
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "target", "replacement"],
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "target": {"type": "string", "minLength": 1},
                    "replacement": {"type": "string"},
                },
            },
            handler=_edit_file,
        ),
    }
    bash_tool = Tool(
        name="bash",
        description="Run a shell command inside an isolated no-network sandbox rooted at the workspace.",
        parameters={
            "type": "object",
            "additionalProperties": False,
            "required": ["command"],
            "properties": {
                "command": {"type": "string", "minLength": 1},
                "cwd": {"type": "string", "minLength": 1},
            },
        },
        handler=_bash,
    )

    _dynamic_tools = frozenset({"load_skill", "switch_mode", "create_mode", "call_subagent"})
    reg = ToolRegistry()
    selected = list(builtins) if allowed_tools is None else allowed_tools
    for name in selected:
        if name in _dynamic_tools or name.startswith("mcp:"):
            continue
        if name == "bash":
            if sandbox is None:
                raise ValueError("tool 'bash' requires a Sandbox; refusing to run unsandboxed")
            reg.register(bash_tool)
            continue
        if name not in builtins:
            raise ValueError(f"unknown builtin tool '{name}'")
        reg.register(builtins[name])
    return reg
