"""Skill loader & progressive-disclosure registry (SKILL.md + inline skills)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .tools import Tool


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    instructions: str
    source: str = "inline"
    always_on: bool = False


def parse_skill_markdown(text: str, *, default_name: str, source: str, always_on: bool = False) -> Skill:
    """Parse a SKILL.md document with optional YAML frontmatter (`name`, `description`)."""
    name = default_name
    description = ""
    body = text.strip()

    if body.startswith("---"):
        parts = body.split("---", 2)
        if len(parts) == 3:
            meta = yaml.safe_load(parts[1]) or {}
            if isinstance(meta, dict):
                if meta.get("name"):
                    name = str(meta["name"]).strip()
                if meta.get("description"):
                    description = str(meta["description"]).strip()
                if "always_on" in meta:
                    always_on = bool(meta["always_on"])
            body = parts[2].strip()

    if not description:
        first_line = next((ln.lstrip("# ").strip() for ln in body.splitlines() if ln.strip()), name)
        description = first_line[:200]
    if not body:
        raise ValueError(f"skill '{name}' ({source}) memiliki isi kosong")
    return Skill(name=name, description=description, instructions=body, source=source, always_on=always_on)


class SkillRegistry:
    """Holds available skills; injects compact index in prompt and loads full text on demand."""

    def __init__(self, skills: list[Skill] | None = None) -> None:
        self._skills: dict[str, Skill] = {}
        for s in skills or []:
            self.register(s)

    def register(self, skill: Skill) -> None:
        self._skills[skill.name] = skill

    def names(self) -> list[str]:
        return list(self._skills.keys())

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def __len__(self) -> int:
        return len(self._skills)

    @classmethod
    def from_spec(cls, spec: dict[str, Any], workspace: str | Path) -> SkillRegistry:
        reg = cls()
        entries = spec.get("skills") or []
        ws = Path(workspace).resolve()

        def _load_path(raw_path: str, always_on: bool = False) -> None:
            p = (ws / raw_path).resolve()
            if not p.is_relative_to(ws):
                raise PermissionError(f"skill path escapes workspace: {raw_path!r}")
            if not p.exists():
                raise FileNotFoundError(f"skill path not found: {raw_path!r}")
            if p.is_file():
                dname = p.parent.name if p.name.upper() == "SKILL.MD" else p.stem
                reg.register(parse_skill_markdown(p.read_text(encoding="utf-8"), default_name=dname, source=raw_path, always_on=always_on))
                return
            # Directory: load */SKILL.md and direct *.md
            found = sorted(p.glob("*/SKILL.md")) + sorted(f for f in p.glob("*.md") if f.is_file())
            for fp in found:
                safe = fp.resolve()
                if not safe.is_relative_to(ws):
                    continue
                dname = safe.parent.name if safe.name.upper() == "SKILL.MD" else safe.stem
                rel = str(safe.relative_to(ws))
                reg.register(parse_skill_markdown(safe.read_text(encoding="utf-8"), default_name=dname, source=rel, always_on=always_on))

        for item in entries:
            if isinstance(item, str):
                _load_path(item)
            elif isinstance(item, dict):
                if "path" in item:
                    _load_path(str(item["path"]), always_on=bool(item.get("always_on", False)))
                else:
                    reg.register(
                        Skill(
                            name=str(item["name"]),
                            description=str(item["description"]),
                            instructions=str(item["instructions"]),
                            source="inline",
                            always_on=bool(item.get("always_on", False)),
                        )
                    )
        return reg

    def prompt_block(self) -> str:
        if not self._skills:
            return ""
        lines = ["[Available Skills]"]
        for s in self._skills.values():
            tag = " (always active)" if s.always_on else " (panggil tool load_skill untuk membaca detail)"
            lines.append(f"- {s.name}: {s.description}{tag}")
        for s in self._skills.values():
            if s.always_on:
                lines.append(f"\n[Skill Active: {s.name}]\n{s.instructions}")
        return "\n".join(lines)

    def make_tool(self) -> Tool:
        def _load_skill(args: dict[str, Any]) -> str:
            name = args["name"]
            sk = self._skills.get(name)
            if sk is None:
                avail = ", ".join(self._skills) or "none"
                raise ValueError(f"skill '{name}' tidak ditemukan; tersedia: {avail}")
            return f"# Skill: {sk.name}\n{sk.instructions}"

        return Tool(
            name="load_skill",
            description="Muat instruksi lengkap dari skill yang terdaftar berdasarkan namanya.",
            parameters={
                "type": "object",
                "additionalProperties": False,
                "required": ["name"],
                "properties": {"name": {"type": "string", "minLength": 1}},
            },
            handler=_load_skill,
        )
