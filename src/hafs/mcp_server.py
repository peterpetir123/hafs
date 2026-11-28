"""HAFS MCP Server (JSON-RPC 2.0 over stdio, zero external dependencies).

Exposes HAFS harness-building tools so any external AI agent (Claude Code, OpenCode,
Hermes, Antigravity, Cursor, etc.) can scaffold, configure, validate, replay, and
promote declarative AI agent harnesses on behalf of a user.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import yaml

from .modes import DEFAULT_MODES, ModeManager
from .promotion import check_promotion
from .sandbox import BubblewrapSandbox, SandboxConfig
from .spec import SCHEMA_PATH, load_spec, validate_spec
from .trace import replay_run, spec_hash

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "hafs_init_harness",
        "description": (
            "Buat file spesifikasi harness YAML baru (basic atau orchestrator/orkes dengan "
            "mode plan/build/orkes, skills, mcp_servers, subagents, permissions, dan limits)."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "minLength": 1, "description": "Path file YAML output (mis. my-agent.yaml)"},
                "name": {"type": "string", "minLength": 1, "description": "Nama harness (huruf kecil/angka/-/_)"},
                "template": {"type": "string", "enum": ["basic", "orchestrator", "orkes"], "default": "orchestrator"},
                "system_prompt": {"type": "string", "description": "System prompt khusus untuk harness"},
                "default_mode": {"type": "string", "description": "Mode awal (plan, build, orkes, orchestrator, atau kustom)"},
                "custom_modes": {
                    "type": "object",
                    "description": "Map nama_mode -> {description, read_only?, tools?, system_prompt?}",
                },
                "skills": {
                    "type": "array",
                    "description": "Daftar path folder/SKILL.md atau skill inline {name, description, instructions}",
                },
                "mcp_servers": {
                    "type": "object",
                    "description": "Konfigurasi MCP server {nama: {command: [...]} atau {url: ...}}",
                },
                "tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Daftar tool bawaan yang diaktifkan",
                },
                "subagents_enabled": {"type": "boolean", "description": "Aktifkan delegasi call_subagent"},
                "force": {"type": "boolean", "default": False, "description": "Timpa file jika sudah ada"},
            },
        },
    },
    {
        "name": "hafs_validate_harness",
        "description": "Validasi file spec YAML harness terhadap JSON Schema HAFS dan kembalikan ringkasan hash, tools, modes, skills, dan MCP.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["spec_path"],
            "properties": {
                "spec_path": {"type": "string", "minLength": 1},
            },
        },
    },
    {
        "name": "hafs_create_skill",
        "description": "Buat folder skill baru berisi SKILL.md yang siap dipasang pada harness pengguna.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["name", "description"],
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "description": {"type": "string", "minLength": 1},
                "instructions": {"type": "string", "description": "Instruksi markdown lengkap untuk skill"},
                "dir": {"type": "string", "default": "skills", "description": "Direktori induk skills"},
                "force": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "hafs_list_modes",
        "description": "Lihat daftar semua mode bawaan (plan, build, orkes, orchestrator) dan mode kustom dari spec YAML.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "spec_path": {"type": "string", "description": "Opsional: path spec YAML untuk ikut menampilkan mode kustom"},
            },
        },
    },
    {
        "name": "hafs_check_promotion",
        "description": "Jalankan Promotion Gate untuk memeriksa apakah harness sudah lulus dev-run dan aman dipromosikan ke profil prod (BYOK).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["spec_path"],
            "properties": {
                "spec_path": {"type": "string", "minLength": 1},
                "workspace": {"type": "string", "default": "."},
                "trace_path": {"type": "string"},
                "eval_report": {"type": "string"},
                "usd_per_1k": {"type": "number"},
            },
        },
    },
    {
        "name": "hafs_replay_trace",
        "description": "Putar ulang trace JSONL secara offline (0 token LLM) terhadap spec YAML saat ini untuk menguji perubahan permissions/mode/tools.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["trace_path", "spec_path"],
            "properties": {
                "trace_path": {"type": "string", "minLength": 1},
                "spec_path": {"type": "string", "minLength": 1},
                "workspace": {"type": "string", "default": "."},
                "mode": {"type": "string"},
                "auto_approve": {"type": "boolean", "default": False},
                "sandbox_ro": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "hafs_get_schema",
        "description": "Ambil JSON Schema lengkap harness.schema.json agar agent mengetahui semua field YAML yang valid.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
    },
]


def _resolve_path(raw: str, base_dir: Path) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (base_dir / p)


def _handle_tool_call(name: str, args: dict[str, Any], *, workspace: Path) -> dict[str, Any]:
    if name == "hafs_init_harness":
        target = _resolve_path(str(args["path"]), workspace)
        if target.exists() and not args.get("force", False):
            raise FileExistsError(f"File sudah ada: {target} (kirim force=true untuk menimpa)")

        tpl = str(args.get("template") or "orchestrator")
        is_orch = tpl in ("orchestrator", "orkes")
        spec_obj: dict[str, Any] = {
            "version": 1,
            "name": str(args.get("name") or target.stem or "my-harness"),
            "system_prompt": str(
                args.get("system_prompt")
                or (
                    "Kamu agent engineering di terminal. Gunakan mode yang tepat (plan, build, orkes, atau mode kustom), "
                    "muat skill bila tersedia, dan delegasikan subtugas lewat call_subagent."
                    if is_orch
                    else "Kamu asisten coding di terminal. Gunakan tool yang tersedia untuk memeriksa file sebelum menjawab."
                )
            ),
            "tools": list(
                args.get("tools")
                or (
                    ["read_file", "write_file", "edit_file", "grep", "list_dir", "bash", "call_subagent"]
                    if is_orch
                    else ["read_file", "grep", "list_dir"]
                )
            ),
            "permissions": {
                "default": "ask",
                "rules": (
                    {
                        "read_file": "allow",
                        "grep": "allow",
                        "list_dir": "allow",
                        "call_subagent": "allow",
                        "write_file": "ask",
                        "edit_file": "ask",
                        "bash": "ask",
                    }
                    if is_orch
                    else {"read_file": "allow", "grep": "allow", "list_dir": "allow"}
                ),
                "paths": ["."],
            },
            "context": {
                "max_tokens": 6000,
                "tool_output_max_chars": 4000,
                "compaction": "truncate",
            },
            "models": {
                "dev": {"provider": "hafs-qwen"},
                "prod": {
                    "provider": "gemini",
                    "id": "REPLACE_ME",
                    "key_ref": "secret://GEMINI_API_KEY",
                },
            },
            "limits": {
                "max_steps": 25 if is_orch else 20,
                "max_tokens_per_run": 80000 if is_orch else 50000,
                "budget_usd_per_run": 2.0 if is_orch else 1.0,
                "budget_usd_per_day": 20.0 if is_orch else 10.0,
                "repeat_call_limit": 3,
                "repeat_error_limit": 3,
            },
        }
        if is_orch or args.get("default_mode"):
            spec_obj["default_mode"] = str(args.get("default_mode") or "orkes")
        if args.get("custom_modes"):
            spec_obj["modes"] = args["custom_modes"]
        elif is_orch:
            spec_obj["modes"] = {
                "reviewer": {
                    "description": "Audit keamanan dan kualitas kode secara read-only tanpa mengubah file",
                    "read_only": True,
                }
            }
        if args.get("skills") is not None:
            spec_obj["skills"] = args["skills"]
        elif is_orch:
            spec_obj["skills"] = []
        if args.get("mcp_servers") is not None:
            spec_obj["mcp_servers"] = args["mcp_servers"]
        elif is_orch:
            spec_obj["mcp_servers"] = {}
        if args.get("subagents_enabled") is not None or is_orch:
            spec_obj["subagents"] = {
                "enabled": bool(args.get("subagents_enabled", is_orch)),
                "max_depth": 2,
                "max_calls": 5,
                "max_steps_per_call": 8,
            }

        validate_spec(spec_obj)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(yaml.safe_dump(spec_obj, sort_keys=False, allow_unicode=True), encoding="utf-8")
        return {
            "created": str(target),
            "name": spec_obj["name"],
            "spec_hash": spec_hash(spec_obj),
            "default_mode": spec_obj.get("default_mode"),
            "tools": spec_obj["tools"],
        }

    if name == "hafs_validate_harness":
        sp = _resolve_path(str(args["spec_path"]), workspace)
        spec = load_spec(sp)
        mm = ModeManager.from_spec(spec)
        return {
            "valid": True,
            "name": spec["name"],
            "spec_hash": spec_hash(spec),
            "default_mode": spec.get("default_mode") or "build",
            "modes": mm.names(),
            "tools": spec.get("tools") or [],
            "skills_configured": len(spec.get("skills") or []),
            "mcp_servers": list((spec.get("mcp_servers") or {}).keys()),
            "subagents_enabled": bool((spec.get("subagents") or {}).get("enabled", False)),
        }

    if name == "hafs_create_skill":
        s_name = str(args["name"]).strip()
        desc = str(args["description"]).strip()
        instructions = str(args.get("instructions") or f"# {s_name}\n\nLangkah kerja untuk {desc}.\n")
        base_dir = _resolve_path(str(args.get("dir") or "skills"), workspace)
        target = base_dir / s_name / "SKILL.md"
        if target.exists() and not args.get("force", False):
            raise FileExistsError(f"Skill sudah ada: {target} (kirim force=true untuk menimpa)")
        target.parent.mkdir(parents=True, exist_ok=True)
        body = f"---\nname: {s_name}\ndescription: {desc}\n---\n\n{instructions.rstrip()}\n"
        target.write_text(body, encoding="utf-8")
        return {"created": str(target), "name": s_name, "description": desc}

    if name == "hafs_list_modes":
        if args.get("spec_path"):
            spec = load_spec(_resolve_path(str(args["spec_path"]), workspace))
            mm = ModeManager.from_spec(spec)
            items = [mm.get(n) for n in mm.names()]
        else:
            items = list(DEFAULT_MODES.values())
        return {
            "modes": [
                {
                    "name": m.name,
                    "description": m.description,
                    "read_only": m.read_only,
                    "builtin": m.builtin,
                }
                for m in items
                if m is not None
            ]
        }

    if name == "hafs_check_promotion":
        spec = load_spec(_resolve_path(str(args["spec_path"]), workspace))
        ws = _resolve_path(str(args.get("workspace") or "."), workspace)
        chk = check_promotion(
            spec,
            trace_path=_resolve_path(str(args["trace_path"]), workspace) if args.get("trace_path") else None,
            workspace=ws,
            eval_path=_resolve_path(str(args["eval_report"]), workspace) if args.get("eval_report") else None,
            usd_per_1k_tokens=args.get("usd_per_1k"),
        )
        return {
            "passed": chk.passed,
            "spec_hash": chk.spec_hash,
            "trace_path": str(chk.trace_path) if chk.trace_path else None,
            "estimated_cost_usd": chk.estimated_cost_usd,
            "reasons": chk.reasons,
        }

    if name == "hafs_replay_trace":
        spec = load_spec(_resolve_path(str(args["spec_path"]), workspace))
        trace_p = _resolve_path(str(args["trace_path"]), workspace)
        ws = _resolve_path(str(args.get("workspace") or "."), workspace)
        sandbox = (
            BubblewrapSandbox(ws, SandboxConfig(read_only_workspace=bool(args.get("sandbox_ro", False))))
            if "bash" in (spec.get("tools") or [])
            else None
        )
        auto_ok = bool(args.get("auto_approve", False))
        meta, res = replay_run(
            trace_p,
            spec=spec,
            workspace=ws,
            confirm=(lambda _t, _a: auto_ok),
            sandbox=sandbox,
            mode=args.get("mode"),
        )
        return {
            "original_status": meta.get("status"),
            "replay_status": res.status,
            "steps": res.steps,
            "stop_reason": res.stop_reason,
            "final_text": res.final_text,
        }

    if name == "hafs_get_schema":
        return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    raise KeyError(f"Tool MCP tidak dikenal: {name}")


def _reply(req_id: Any, *, result: Any = None, error: dict[str, Any] | None = None) -> None:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def serve_stdio(*, workspace: str | Path = ".") -> int:
    """Run the HAFS MCP server loop over stdin/stdout until EOF."""
    ws = Path(workspace).resolve()
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _reply(None, error={"code": -32700, "message": f"Parse error: {exc}"})
            continue

        method = req.get("method")
        req_id = req.get("id")
        if req_id is None:
            continue  # JSON-RPC notification

        if method == "initialize":
            _reply(
                req_id,
                result={
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "hafs-mcp-server", "version": "0.1.0"},
                },
            )
        elif method == "ping":
            _reply(req_id, result={})
        elif method == "tools/list":
            _reply(req_id, result={"tools": MCP_TOOLS})
        elif method == "tools/call":
            params = req.get("params") or {}
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            try:
                out = _handle_tool_call(tool_name, tool_args, workspace=ws)
                _reply(
                    req_id,
                    result={
                        "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}],
                    },
                )
            except Exception as exc:
                _reply(
                    req_id,
                    result={
                        "isError": True,
                        "content": [{"type": "text", "text": f"ERROR ({type(exc).__name__}): {exc}"}],
                    },
                )
        else:
            _reply(req_id, error={"code": -32601, "message": f"Method not found: {method}"})
    return 0
