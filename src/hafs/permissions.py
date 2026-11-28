"""Permission gate and workspace path confinement."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable


class PermissionGate:
    """Enforces tool permissions (allow/ask/deny) and strict path confinement."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        default: str = "ask",
        rules: dict[str, str] | None = None,
        allowed_paths: list[str] | None = None,
        confirm: Callable[[str, dict[str, Any]], bool] | None = None,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.default = default
        self.rules = dict(rules or {})
        self.confirm = confirm
        self._allowed_roots: list[Path] = []
        if allowed_paths:
            for entry in allowed_paths:
                root = (self.workspace / entry).resolve()
                if not root.is_relative_to(self.workspace):
                    raise ValueError(f"permissions.paths entry escapes workspace: {entry!r}")
                self._allowed_roots.append(root)

    @classmethod
    def from_spec(
        cls,
        spec: dict[str, Any],
        workspace: str | Path,
        *,
        confirm: Callable[[str, dict[str, Any]], bool] | None = None,
    ) -> PermissionGate:
        perms = spec.get("permissions") or {}
        return cls(
            workspace,
            default=perms.get("default", "ask"),
            rules=perms.get("rules"),
            allowed_paths=perms.get("paths"),
            confirm=confirm,
        )

    _SAFE_META_TOOLS = frozenset({"load_skill", "switch_mode", "create_mode"})

    def check_tool(self, name: str, args: dict[str, Any]) -> tuple[bool, str | None]:
        mode = self.rules.get(name)
        if mode is None and name.startswith("mcp__"):
            parts = name.split("__", 2)
            if len(parts) == 3:
                mode = self.rules.get(f"mcp:{parts[1]}") or self.rules.get("mcp")
        if mode is None and name in self._SAFE_META_TOOLS:
            mode = "allow"
        if mode is None:
            mode = self.default
        if mode == "allow":
            return True, None
        if mode == "deny":
            return False, f"tool '{name}' is denied by policy"
        if mode == "ask":
            if self.confirm is None:
                return False, f"tool '{name}' requires confirmation (no confirmer configured)"
            if self.confirm(name, args):
                return True, None
            return False, f"tool '{name}' rejected by user"
        return False, f"unknown permission mode '{mode}' for tool '{name}'"

    def resolve_path(self, raw_path: str) -> Path:
        if not raw_path or not isinstance(raw_path, str):
            raise PermissionError("path must be a non-empty string")
        candidate = (self.workspace / raw_path).resolve()
        if not candidate.is_relative_to(self.workspace):
            raise PermissionError(f"path escapes workspace: {raw_path!r}")
        if self._allowed_roots and not any(candidate.is_relative_to(r) for r in self._allowed_roots):
            raise PermissionError(f"path outside allowed permissions.paths: {raw_path!r}")
        return candidate
