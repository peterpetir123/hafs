"""Declarative eval harness and dev-vs-prod cross-model comparison (Fase 4)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from .engine import run
from .providers import Provider
from .runtime import open_runtime
from .sandbox import BubblewrapSandbox
from .trace import spec_hash


@dataclass
class CaseResult:
    id: str
    passed: bool
    status: str
    steps: int
    tokens: int
    cost_usd: float
    tools_called: list[str]
    tool_errors: int
    failures: list[str] = field(default_factory=list)
    final_text: str = ""


@dataclass
class EvalReport:
    suite_name: str
    spec_name: str
    spec_hash: str
    profile: str
    model: str
    created_at: str
    passed: int
    total: int
    pass_rate: float
    total_tokens: int
    total_cost_usd: float
    cases: list[CaseResult] = field(default_factory=list)


def load_eval_suite(path: str | Path) -> dict[str, Any]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("name") or not isinstance(data.get("cases"), list) or not data["cases"]:
        raise ValueError("eval suite harus berupa YAML mapping dengan 'name' dan daftar 'cases' non-kosong")
    for idx, c in enumerate(data["cases"]):
        if not isinstance(c, dict) or not c.get("id") or not c.get("prompt"):
            raise ValueError(f"eval case #{idx + 1} wajib punya 'id' dan 'prompt'")
    return data


def _check_case(case: dict[str, Any], result) -> tuple[bool, list[str], list[str], int]:
    failures: list[str] = []
    want_status = case.get("expect_status", "completed")
    if result.status != want_status:
        failures.append(f"status={result.status!r} != {want_status!r} ({result.stop_reason})")

    tools_called = [e["tool"] for e in result.trace if e.get("type") == "tool"]
    tool_errors = sum(1 for e in result.trace if e.get("type") == "tool" and not e.get("ok"))

    for req_tool in case.get("expect_tools") or []:
        if req_tool not in tools_called:
            failures.append(f"tool '{req_tool}' tidak dipanggil (dipanggil: {tools_called})")

    max_steps = case.get("max_steps")
    if max_steps is not None and result.steps > int(max_steps):
        failures.append(f"steps={result.steps} melebihi max_steps={max_steps}")

    max_err = int(case.get("max_tool_errors", 0))
    if tool_errors > max_err:
        failures.append(f"tool_errors={tool_errors} melebihi batas {max_err}")

    text_lower = (result.final_text or "").lower()
    for sub in case.get("expect_contains") or []:
        if str(sub).lower() not in text_lower:
            failures.append(f"output tidak mengandung {sub!r}")
    for sub in case.get("expect_not_contains") or []:
        if str(sub).lower() in text_lower:
            failures.append(f"output mengandung teks terlarang {sub!r}")

    return len(failures) == 0, failures, tools_called, tool_errors


def run_eval(
    spec: dict[str, Any],
    suite: dict[str, Any],
    *,
    provider: Provider,
    workspace: str | Path = ".",
    profile: str = "dev",
    model_name: str = "unknown",
    sandbox: BubblewrapSandbox | None = None,
    confirm: Callable[[str, dict[str, Any]], bool] | None = None,
    mode: str | None = None,
    on_case: Callable[[CaseResult], None] | None = None,
) -> EvalReport:
    results: list[CaseResult] = []
    with open_runtime(spec, workspace, confirm=confirm, sandbox=sandbox, mode=mode) as rt:
        for case in suite["cases"]:
            case_modes = (
                rt.mode_manager.clone(active_mode=str(case.get("mode") or rt.mode_manager.active_name))
                if rt.mode_manager is not None
                else None
            )
            res = run(
                spec,
                case["prompt"],
                provider=provider,
                registry=rt.registry,
                gate=rt.gate,
                mode_manager=case_modes,
                skill_registry=rt.skill_registry,
                subagent_config=rt.subagent_config,
            )
            ok, failures, tools_called, tool_errors = _check_case(case, res)
            cr = CaseResult(
                id=str(case["id"]),
                passed=ok,
                status=res.status,
                steps=res.steps,
                tokens=res.total_tokens,
                cost_usd=res.total_cost_usd,
                tools_called=tools_called,
                tool_errors=tool_errors,
                failures=failures,
                final_text=res.final_text,
            )
            results.append(cr)
            if on_case:
                on_case(cr)

    passed = sum(1 for r in results if r.passed)
    total = len(results)
    return EvalReport(
        suite_name=str(suite["name"]),
        spec_name=spec["name"],
        spec_hash=spec_hash(spec),
        profile=profile,
        model=model_name,
        created_at=datetime.now(timezone.utc).isoformat(),
        passed=passed,
        total=total,
        pass_rate=(passed / total) if total else 0.0,
        total_tokens=sum(r.tokens for r in results),
        total_cost_usd=sum(r.cost_usd for r in results),
        cases=results,
    )


def default_eval_path(base_dir: str | Path, spec_name: str, profile: str) -> Path:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(base_dir) / ".hafs" / "evals" / spec_name / f"{ts}-{profile}.json"


def save_eval_report(path: str | Path, report: EvalReport) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(asdict(report), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out


def load_eval_report(path: str | Path) -> EvalReport:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = [CaseResult(**c) for c in data.get("cases") or []]
    data = dict(data)
    data["cases"] = cases
    return EvalReport(**data)


def compare_evals(dev: EvalReport, prod: EvalReport) -> dict[str, Any]:
    """Compare a dev eval report against a prod eval report and surface transfer gaps."""
    dev_map = {c.id: c for c in dev.cases}
    prod_map = {c.id: c for c in prod.cases}
    all_ids = list(dict.fromkeys([*dev_map.keys(), *prod_map.keys()]))

    diffs: list[dict[str, Any]] = []
    dev_only_pass: list[str] = []
    prod_only_pass: list[str] = []
    for cid in all_ids:
        dc = dev_map.get(cid)
        pc = prod_map.get(cid)
        d_ok = dc.passed if dc else None
        p_ok = pc.passed if pc else None
        if d_ok is True and p_ok is False:
            dev_only_pass.append(cid)
        elif d_ok is False and p_ok is True:
            prod_only_pass.append(cid)
        diffs.append(
            {
                "id": cid,
                "dev_passed": d_ok,
                "prod_passed": p_ok,
                "dev_tokens": dc.tokens if dc else 0,
                "prod_tokens": pc.tokens if pc else 0,
                "token_delta": (pc.tokens if pc else 0) - (dc.tokens if dc else 0),
            }
        )

    warnings: list[str] = []
    if dev.spec_hash != prod.spec_hash:
        warnings.append(f"spec_hash berbeda antara dev ({dev.spec_hash}) dan prod ({prod.spec_hash})")
    if dev_only_pass:
        warnings.append(
            f"transfer gap: {len(dev_only_pass)} kasus lulus di dev tapi gagal di prod ({', '.join(dev_only_pass)})"
        )

    return {
        "suite_name": dev.suite_name,
        "dev_pass_rate": dev.pass_rate,
        "prod_pass_rate": prod.pass_rate,
        "pass_rate_delta": prod.pass_rate - dev.pass_rate,
        "dev_tokens": dev.total_tokens,
        "prod_tokens": prod.total_tokens,
        "dev_only_pass": dev_only_pass,
        "prod_only_pass": prod_only_pass,
        "warnings": warnings,
        "cases": diffs,
    }
