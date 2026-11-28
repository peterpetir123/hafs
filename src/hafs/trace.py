"""Trace JSONL storage, canonical spec hashing, and offline record/replay."""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .engine import RunResult, run
from .providers import Provider, Response, ScriptedProvider, ToolCall
from .runtime import open_runtime
from .sandbox import BubblewrapSandbox


def spec_hash(spec: dict[str, Any]) -> str:
    """Hash harness behavior (everything except models.prod) so prod config changes don't invalidate dev checks."""
    canonical = copy.deepcopy(spec)
    models = canonical.get("models")
    if isinstance(models, dict) and "prod" in models:
        models = dict(models)
        models.pop("prod", None)
        canonical["models"] = models
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _serialize_response(resp: Response) -> dict[str, Any]:
    return {
        "content": resp.content,
        "tool_calls": [
            {
                "id": tc.id,
                "name": tc.name,
                "arguments": tc.arguments,
                "raw_arguments": tc.raw_arguments,
                "parse_error": tc.parse_error,
            }
            for tc in resp.tool_calls
        ],
        "prompt_tokens": resp.prompt_tokens,
        "completion_tokens": resp.completion_tokens,
        "cost_usd": resp.cost_usd,
    }


def _deserialize_response(data: dict[str, Any]) -> Response:
    calls = [
        ToolCall(
            id=tc["id"],
            name=tc["name"],
            arguments=tc.get("arguments"),
            raw_arguments=tc.get("raw_arguments", ""),
            parse_error=tc.get("parse_error"),
        )
        for tc in data.get("tool_calls") or []
    ]
    return Response(
        content=data.get("content"),
        tool_calls=calls,
        prompt_tokens=int(data.get("prompt_tokens") or 0),
        completion_tokens=int(data.get("completion_tokens") or 0),
        cost_usd=float(data.get("cost_usd") or 0.0),
    )


class RecordingProvider:
    """Wraps a Provider and captures every Response for offline replay."""

    def __init__(self, inner: Provider) -> None:
        self.inner = inner
        self.responses: list[Response] = []

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Response:
        resp = self.inner.complete(messages, tools)
        self.responses.append(resp)
        return resp


def default_trace_path(base_dir: str | Path, spec_name: str, profile: str) -> Path:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(base_dir) / ".hafs" / "runs" / spec_name / f"{ts}-{profile}.jsonl"


def latest_trace_path(base_dir: str | Path, spec_name: str, profile: str = "dev") -> Path | None:
    run_dir = Path(base_dir) / ".hafs" / "runs" / spec_name
    if not run_dir.is_dir():
        return None
    matches = sorted(run_dir.glob(f"*-{profile}.jsonl"))
    return matches[-1] if matches else None


def save_run(
    path: str | Path,
    *,
    spec: dict[str, Any],
    profile: str,
    prompt: str,
    result: RunResult,
    llm_responses: list[Response],
) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "kind": "meta",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "spec_name": spec["name"],
        "spec_hash": spec_hash(spec),
        "profile": profile,
        "prompt": prompt,
        "status": result.status,
        "stop_reason": result.stop_reason,
        "steps": result.steps,
        "total_tokens": result.total_tokens,
        "total_cost_usd": result.total_cost_usd,
        "final_text": result.final_text,
    }
    lines = [json.dumps(meta, ensure_ascii=False)]
    for ev in result.trace:
        lines.append(json.dumps({"kind": "event", **ev}, ensure_ascii=False))
    for resp in llm_responses:
        lines.append(json.dumps({"kind": "llm_response", "response": _serialize_response(resp)}, ensure_ascii=False))
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def load_run(path: str | Path) -> tuple[dict[str, Any], list[dict[str, Any]], list[Response]]:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"trace file not found: {p}")
    meta: dict[str, Any] | None = None
    events: list[dict[str, Any]] = []
    responses: list[Response] = []
    for lineno, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"corrupt trace at line {lineno}: {exc}") from exc
        kind = obj.get("kind")
        if kind == "meta":
            meta = obj
        elif kind == "event":
            ev = dict(obj)
            ev.pop("kind", None)
            events.append(ev)
        elif kind == "llm_response":
            responses.append(_deserialize_response(obj["response"]))
    if meta is None:
        raise ValueError(f"trace file missing meta record: {p}")
    return meta, events, responses


def replay_run(
    trace_path: str | Path,
    *,
    spec: dict[str, Any],
    workspace: str | Path = ".",
    confirm: Callable[[str, dict[str, Any]], bool] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    sandbox: BubblewrapSandbox | None = None,
    mode: str | None = None,
) -> tuple[dict[str, Any], RunResult]:
    """Replay recorded LLM responses offline through current spec, tools, modes, skills, and permissions."""
    meta, _, responses = load_run(trace_path)
    if not responses:
        raise ValueError(f"trace has no recorded llm_response entries: {trace_path}")
    provider = ScriptedProvider(responses)
    with open_runtime(spec, workspace, confirm=confirm, sandbox=sandbox, mode=mode) as rt:
        result = run(
            spec,
            meta["prompt"],
            provider=provider,
            registry=rt.registry,
            gate=rt.gate,
            on_event=on_event,
            mode_manager=rt.mode_manager,
            skill_registry=rt.skill_registry,
            subagent_config=rt.subagent_config,
        )
    return meta, result
