"""Promotion gate: block prod runs until the exact spec passes a clean dev run."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .evals import load_eval_report
from .trace import latest_trace_path, load_run, spec_hash


@dataclass
class PromotionCheck:
    passed: bool
    spec_hash: str
    trace_path: str | None = None
    reasons: list[str] = field(default_factory=list)
    estimated_tokens: int = 0
    estimated_cost_usd: float | None = None


def check_promotion(
    spec: dict[str, Any],
    *,
    trace_path: str | Path | None = None,
    eval_path: str | Path | None = None,
    workspace: str | Path = ".",
    usd_per_1k_tokens: float | None = None,
) -> PromotionCheck:
    """Verify whether `spec` has a clean matching `dev` trace (and optional dev eval) before allowing `prod`."""
    want_hash = spec_hash(spec)
    target = Path(trace_path) if trace_path is not None else latest_trace_path(workspace, spec["name"], "dev")
    if target is None or not target.is_file():
        return PromotionCheck(
            passed=False,
            spec_hash=want_hash,
            trace_path=str(target) if target else None,
            reasons=["belum ada trace run 'dev' untuk harness ini"],
        )

    try:
        meta, events, _ = load_run(target)
    except Exception as exc:
        return PromotionCheck(
            passed=False,
            spec_hash=want_hash,
            trace_path=str(target),
            reasons=[f"trace dev tidak valid: {exc}"],
        )

    reasons: list[str] = []
    if meta.get("profile") != "dev":
        reasons.append(f"trace bukan dari profil 'dev' (profile={meta.get('profile')!r})")
    if meta.get("spec_hash") != want_hash:
        reasons.append(
            f"spec berubah sejak trace dev terakhir (trace={meta.get('spec_hash')}, sekarang={want_hash})"
        )
    if meta.get("status") != "completed":
        reasons.append(f"run dev tidak selesai bersih (status={meta.get('status')!r}, reason={meta.get('stop_reason')})")

    tool_errors = [e for e in events if e.get("type") == "tool" and not e.get("ok")]
    if tool_errors:
        kinds = sorted({str(e.get("error_kind")) for e in tool_errors})
        reasons.append(f"trace dev masih mengandung {len(tool_errors)} tool error ({', '.join(kinds)})")

    est_tokens = int(meta.get("total_tokens") or 0)
    est_cost: float | None = None
    if usd_per_1k_tokens is not None:
        est_cost = (est_tokens / 1000.0) * usd_per_1k_tokens
        budget_cap = spec["limits"].get("budget_usd_per_run")
        if budget_cap is not None and est_cost > budget_cap:
            reasons.append(
                f"estimasi biaya prod (${est_cost:.4f}) melebihi budget_usd_per_run (${budget_cap:.4f})"
            )

    if eval_path is not None:
        try:
            rep = load_eval_report(eval_path)
            if rep.profile != "dev":
                reasons.append(f"eval report bukan profil 'dev' (profile={rep.profile!r})")
            if rep.spec_hash != want_hash:
                reasons.append(f"spec berubah sejak eval dev (eval={rep.spec_hash}, sekarang={want_hash})")
            if rep.pass_rate < 1.0:
                reasons.append(f"eval dev belum 100% lulus ({rep.passed}/{rep.total})")
        except Exception as exc:
            reasons.append(f"eval report tidak valid: {exc}")

    return PromotionCheck(
        passed=len(reasons) == 0,
        spec_hash=want_hash,
        trace_path=str(target),
        reasons=reasons,
        estimated_tokens=est_tokens,
        estimated_cost_usd=est_cost,
    )
