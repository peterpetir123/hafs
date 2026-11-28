"""HAFS Terminal CLI: init, validate, run, replay, promote."""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import urllib.request
from pathlib import Path
from typing import Any

from .engine import RunResult, run
from .evals import compare_evals, default_eval_path, load_eval_report, load_eval_suite, run_eval, save_eval_report
from .gateway import GatewayConfig, QwenGateway
from .mcp_server import serve_stdio
from .modes import DEFAULT_MODES, ModeManager
from .prompt_ui import build_slash_options, read_interactive_line
from .promotion import check_promotion
from .providers import OpenAICompatProvider
from .runtime import open_runtime
from .sandbox import BubblewrapSandbox, SandboxConfig
from .server import PlatformServer, ServerConfig
from .spec import SpecError, load_spec
from .store import PlatformStore
from .trace import RecordingProvider, default_trace_path, replay_run, save_run, spec_hash

PROVIDER_DEFAULT_URLS = {
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "openrouter": "https://openrouter.ai/api/v1",
}

STARTER_YAML = """version: 1
name: my-harness
system_prompt: |
  You are a terminal coding assistant. Use the available tools to inspect files before answering.
tools: [read_file, grep, list_dir]
permissions:
  default: ask
  rules:
    read_file: allow
    grep: allow
    list_dir: allow
  paths: [.]
context:
  max_tokens: 6000
  tool_output_max_chars: 4000
  compaction: truncate
models:
  dev:
    provider: hafs-qwen
  prod:
    provider: gemini
    id: REPLACE_ME
    key_ref: "secret://GEMINI_API_KEY"
limits:
  max_steps: 20
  max_tokens_per_run: 50000
  budget_usd_per_run: 1.0
  budget_usd_per_day: 10.0
  repeat_call_limit: 3
  repeat_error_limit: 3
"""

ORCHESTRATOR_YAML = """version: 1
name: my-orchestrator
system_prompt: |
  You are a terminal engineering agent. Use the appropriate mode (plan, build, orkes/orchestrator, or custom),
  load skills when available, and delegate subtasks via call_subagent.
default_mode: orchestrator
modes:
  reviewer:
    description: "Read-only code quality and security audit without modifying files"
    read_only: true
skills: []
mcp_servers: {}
subagents:
  enabled: true
  max_depth: 2
  max_calls: 5
  max_steps_per_call: 8
tools: [read_file, write_file, edit_file, grep, list_dir, bash, call_subagent]
permissions:
  default: ask
  rules:
    read_file: allow
    grep: allow
    list_dir: allow
    call_subagent: allow
    write_file: ask
    edit_file: ask
    bash: ask
  paths: [.]
context:
  max_tokens: 6000
  tool_output_max_chars: 4000
  compaction: truncate
models:
  dev:
    provider: hafs-qwen
  prod:
    provider: gemini
    id: REPLACE_ME
    key_ref: "secret://GEMINI_API_KEY"
limits:
  max_steps: 25
  max_tokens_per_run: 80000
  budget_usd_per_run: 2.0
  budget_usd_per_day: 20.0
  repeat_call_limit: 3
  repeat_error_limit: 3
"""


def resolve_key_ref(key_ref: str | None) -> str:
    if not key_ref:
        return "x"
    name = key_ref.removeprefix("secret://")
    for env_key in (f"HAFS_SECRET_{name}", f"HAFS_SECRET_{name.upper()}", name):
        val = os.environ.get(env_key)
        if val:
            return val
    raise RuntimeError(
        f"API key for '{key_ref}' not found in environment "
        f"(set HAFS_SECRET_{name} or {name})"
    )


def _detect_local_model(base_url: str, api_key: str) -> str:
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/models",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.load(r)
    items = data.get("data") or []
    if not items:
        raise RuntimeError(f"server at {base_url} reported no active models on /models")
    return str(items[0]["id"])


def build_provider(
    spec: dict[str, Any],
    profile: str,
    *,
    base_url_override: str | None = None,
    model_override: str | None = None,
    max_tokens: int | None = None,
) -> OpenAICompatProvider:
    cfg = spec["models"][profile]
    provider_name = cfg["provider"]
    if base_url_override:
        base_url = base_url_override
    elif cfg.get("base_url"):
        base_url = cfg["base_url"]
    elif provider_name == "hafs-qwen":
        base_url = os.environ.get("HAFS_QWEN_URL", "http://127.0.0.1:8000/v1")
    elif provider_name in PROVIDER_DEFAULT_URLS:
        base_url = PROVIDER_DEFAULT_URLS[provider_name]
    else:
        raise RuntimeError(
            f"provider '{provider_name}' requires models.{profile}.base_url or --base-url "
            "(OpenAI-compatible endpoint)"
        )

    api_key = "x" if provider_name == "hafs-qwen" and not cfg.get("key_ref") else resolve_key_ref(cfg.get("key_ref"))
    model_id = model_override or cfg.get("id")
    if not model_id or model_id == "REPLACE_ME":
        if provider_name == "hafs-qwen":
            model_id = _detect_local_model(base_url, api_key)
        else:
            raise RuntimeError(f"models.{profile}.id is not set (or pass --model)")

    return OpenAICompatProvider(base_url, model=model_id, api_key=api_key, max_tokens=max_tokens)


def _terminal_confirmer(auto_yes: bool):
    if auto_yes:
        return lambda _name, _args: True

    def _ask(name: str, args: dict[str, Any]) -> bool:
        if not sys.stdin.isatty():
            return False
        ans = input(f"[permission] run tool '{name}' args={json.dumps(args, ensure_ascii=False)}? [y/N] ")
        return ans.strip().lower() in ("y", "yes")

    return _ask


def _parse_define_modes(entries: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in entries or []:
        if "=" not in item:
            raise ValueError(f"--define-mode must use format 'name=purpose description' (got: {item!r})")
        name, desc = item.split("=", 1)
        out[name.strip()] = desc.strip()
    return out


def _print_event(ev: dict[str, Any]) -> None:
    t = ev.get("type")
    if t == "llm":
        calls = ", ".join(ev.get("tool_calls") or []) or "(final)"
        mode_tag = f" mode={ev['mode']}" if ev.get("mode") else ""
        fr = f" [TRUNCATED:length]" if ev.get("finish_reason") == "length" else ""
        print(
            f"  [step {ev['step']}{mode_tag}] llm -> {calls} "
            f"(in={ev['prompt_tokens']}, out={ev['completion_tokens']}){fr}",
            file=sys.stderr,
            flush=True,
        )
    elif t == "tool":
        status = "ok" if ev["ok"] else f"ERR:{ev['error_kind']}"
        print(
            f"  [step {ev['step']}] tool {ev['tool']} -> {status} ({ev['output_chars']} chars)",
            file=sys.stderr,
            flush=True,
        )
    elif t in ("mode_switch", "mode_create"):
        print(f"  [{t}] {ev['mode']}: {ev['detail']}", file=sys.stderr, flush=True)
    elif t == "subagent_start":
        print(
            f"  [subagent depth={ev['depth']} start] role={ev['role']} mode={ev['mode']} task={ev['task_preview']!r}",
            file=sys.stderr,
            flush=True,
        )
    elif t == "subagent_end":
        print(
            f"  [subagent depth={ev['depth']} end] role={ev['role']} status={ev['status']} "
            f"steps={ev['steps']} tokens={ev['tokens']}",
            file=sys.stderr,
            flush=True,
        )
    elif t == "compaction":
        print(f"  [step {ev['step']}] compaction ({ev['mode']}, +{ev['tokens']} tok)", file=sys.stderr, flush=True)


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path)
    if target.exists() and not args.force:
        print(f"File already exists: {target} (use --force to overwrite)", file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    tpl = ORCHESTRATOR_YAML if args.template in ("orchestrator", "orkes") else STARTER_YAML
    target.write_text(tpl, encoding="utf-8")
    print(f"Harness template ({args.template}) created: {target}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    spec = load_spec(args.spec)
    print(f"VALID: {spec['name']} (hash={spec_hash(spec)}, tools={spec.get('tools') or []})")
    return 0


def _cmd_promote(args: argparse.Namespace) -> int:
    spec = load_spec(args.spec)
    chk = check_promotion(
        spec,
        trace_path=args.trace,
        eval_path=args.eval_report,
        workspace=args.workspace,
        usd_per_1k_tokens=args.usd_per_1k,
    )
    status = "PASS" if chk.passed else "FAIL"
    print(f"PROMOTION {status}: {spec['name']} (hash={chk.spec_hash})")
    if chk.trace_path:
        print(f"  dev trace : {chk.trace_path}")
    print(f"  est token : {chk.estimated_tokens}")
    if chk.estimated_cost_usd is not None:
        print(f"  est cost  : ${chk.estimated_cost_usd:.4f}")
    for r in chk.reasons:
        print(f"  - {r}")
    return 0 if chk.passed else 1


def _show_slash_features(rt: Any = None) -> None:
    active_m = rt.mode_manager.active_name if (rt and rt.mode_manager) else "build"
    print("\n" + "=" * 78)
    print("                         HAFS FEATURES & COMMANDS                         ")
    print("=" * 78)
    print(" [Quick Modes]")
    print("   /plan                       : Switch to PLAN mode (read-only: inspect & plan)")
    print("   /build                      : Switch to BUILD mode (coding & sandbox tests)")
    print("   /orkes                      : Switch to ORKES mode (orchestrator & sub-agents)")
    print("   /mode <name>                : Switch to any built-in or custom mode")
    print("   /modes                      : List all available modes and status")
    print(" [Inspection & Control]")
    print("   /tools                      : List tools allowed in the current mode")
    print("   /skills                     : List registered skills (SKILL.md)")
    print("   /skill load <name>          : Load skill instructions into context")
    print("   /mcp                        : Show connected MCP servers & external tools")
    print("   /subagent                   : Show sub-agent delegation config & limits")
    print("   /status                     : Show profile (dev/prod), model & session tokens")
    print("   /clear                      : Clear conversation history for this session")
    print("   /  or  /help                : Show this feature menu")
    print("   /exit or /quit              : Exit interactive session")
    print("-" * 78)
    print(f" Active mode: '{active_m}' (press '/' at prompt for live popup menu)")
    print("=" * 78 + "\n")


def _switch_mode_interactive(rt: Any, target_mode: str) -> None:
    if not rt.mode_manager:
        print("Mode manager is not active on this harness.")
        return
    try:
        m = rt.mode_manager.switch_mode(target_mode)
        ro = " [read-only]" if m.read_only else ""
        print(f"[mode] Switched to '{m.name}'{ro}: {m.description}")
    except ValueError as exc:
        print(f"[mode error] {exc}")


def _run_interactive_session(
    args: argparse.Namespace,
    spec: dict[str, Any],
    run_spec: dict[str, Any],
    inner: Any,
    recorder: RecordingProvider,
    rt: Any,
) -> int:
    active_m = rt.mode_manager.active_name if rt.mode_manager else "build"
    print("\n" + "=" * 78)
    print(f" HAFS Interactive Console: {spec['name']}")
    print(f" Active mode : {active_m} (Quick switch: /plan, /build, /orkes)")
    print(f" Profile     : {args.profile} | Model: {inner.model}")
    print(" Press '/' to open the live feature dropdown (↑↓ select, Enter run).")
    print(" Type '/exit' or press Ctrl+C to quit.")
    print("=" * 78 + "\n")

    history: list[dict[str, Any]] = []
    input_history: list[str] = []
    total_tokens = 0
    total_cost = 0.0
    last_res: RunResult | None = None

    while True:
        mode_str = rt.mode_manager.active_name if rt.mode_manager else "hafs"
        ro_tag = "*ro" if (rt.mode_manager and rt.mode_manager.active.read_only) else ""
        prompt_label = f"hafs [{mode_str}{ro_tag}]> "
        try:
            line = read_interactive_line(
                prompt_label,
                get_options=lambda txt: build_slash_options(txt, rt),
                history=input_history,
            ).strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[hafs] Interactive session ended.")
            break

        if not line:
            continue

        if not input_history or input_history[-1] != line:
            input_history.append(line)

        if line in ("/", "/help", "help", "/?"):
            _show_slash_features(rt)
            continue

        if line in ("/exit", "/quit", "exit", "quit"):
            print("[hafs] Goodbye!")
            break

        if line == "/clear":
            history.clear()
            print("[hafs] Conversation history cleared.")
            continue

        if line == "/status":
            print("[Harness Status]")
            print(f"  Name        : {spec['name']}")
            print(f"  Profile     : {args.profile}")
            print(f"  Model       : {inner.model}")
            print(f"  Active Mode : {rt.mode_manager.active_name if rt.mode_manager else 'none'}")
            print(f"  Total Token : {total_tokens}")
            print(f"  Total Cost  : ${total_cost:.4f}")
            print(f"  Workspace   : {args.workspace}")
            continue

        if line in ("/plan", "/build", "/orkes", "/orchestrator"):
            _switch_mode_interactive(rt, line[1:])
            continue

        if line == "/modes":
            if not rt.mode_manager:
                print("Mode manager is not active on this harness.")
                continue
            print(f"[Available Modes (active: {rt.mode_manager.active_name})]:")
            for m_name in rt.mode_manager.names():
                m = rt.mode_manager.get(m_name)
                assert m is not None
                marker = "*" if m_name == rt.mode_manager.active_name else " "
                tag = "builtin" if m.builtin else "custom"
                ro = " [read-only]" if m.read_only else ""
                print(f" {marker} {m_name:<14} ({tag}{ro}) : {m.description}")
            continue

        if line == "/mode" or line.startswith("/mode "):
            parts = line.split(maxsplit=1)
            if len(parts) == 1:
                if rt.mode_manager:
                    print(f"Current active mode: '{rt.mode_manager.active_name}'.")
                    print("Options: plan, build, orkes (orchestrator). Type '/mode <name>' to switch.")
                else:
                    print("Mode manager is not active on this harness.")
                continue
            _switch_mode_interactive(rt, parts[1].strip())
            continue

        if line == "/tools":
            all_tools = rt.registry.names()
            allowed = rt.mode_manager.filter_tool_names(all_tools) if rt.mode_manager else all_tools
            active_m = rt.mode_manager.active_name if rt.mode_manager else "default"
            print(f"[Tools allowed in mode '{active_m}'] ({len(allowed)}/{len(all_tools)}):")
            for t in sorted(all_tools):
                status = "✓ allowed" if t in allowed else "✗ restricted by mode (read-only/filter)"
                print(f"  - {t:<22} : {status}")
            continue

        if line in ("/skills", "/skill") or line.startswith("/skill "):
            parts = line.split()
            if len(parts) >= 3 and parts[1] == "load":
                target_skill = parts[2]
                sk = rt.skill_registry.get(target_skill) if rt.skill_registry else None
                if sk is not None:
                    history.append({
                        "role": "user",
                        "content": f"[Skill Loaded: {sk.name}]\n{sk.instructions}",
                    })
                    print(f"[skill] Loaded '{sk.name}' instructions into context: {sk.description}")
                else:
                    print(f"[skill error] Skill '{target_skill}' not found.")
            else:
                if rt.skill_registry and len(rt.skill_registry) > 0:
                    print(f"[Registered Skills] ({len(rt.skill_registry)}):")
                    for s_name in rt.skill_registry.names():
                        s = rt.skill_registry.get(s_name)
                        if s is None:
                            continue
                        ao = " [always-on]" if s.always_on else ""
                        print(f"  - {s.name:<20}{ao} : {s.description}")
                    print("Use '/skill load <name>' to load skill instructions into context.")
                else:
                    print("[Skills] No skills configured in spec or skills directory.")
            continue

        if line == "/mcp":
            if rt.mcp_manager and rt.mcp_manager.clients:
                reg_tools = rt.registry.names()
                print(f"[Connected MCP Servers] ({len(rt.mcp_manager.clients)}):")
                for s_name in rt.mcp_manager.clients:
                    prefix = f"mcp__{s_name}__"
                    t_names = [t for t in reg_tools if t.startswith(prefix)]
                    print(f"  - {s_name}: {len(t_names)} tools ({', '.join(t_names)})")
            else:
                print("[MCP] No MCP servers configured or connected in spec.")
            continue

        if line == "/subagent":
            sa = rt.subagent_config
            if sa and sa.enabled:
                print("[Sub-agents Config]")
                print("  enabled            : True")
                print(f"  max_depth          : {sa.max_depth}")
                print(f"  max_calls          : {sa.max_calls}")
                print(f"  max_steps_per_call : {sa.max_steps_per_call}")
            else:
                print("[Sub-agents]: Disabled in spec (subagents.enabled = false).")
            continue

        if line.startswith("/"):
            print(f"Unknown command '{line}'. Type '/' to see all features & slash commands.")
            continue

        res = run(
            run_spec,
            line,
            provider=recorder,
            registry=rt.registry,
            gate=rt.gate,
            on_event=_print_event,
            mode_manager=rt.mode_manager,
            skill_registry=rt.skill_registry,
            subagent_config=rt.subagent_config,
            history=history,
        )
        last_res = res
        total_tokens += res.total_tokens
        total_cost += res.total_cost_usd
        history = [m for m in res.messages if m.get("role") != "system"]

        if res.final_text:
            print(f"\n{res.final_text}\n")
        else:
            print(f"\n[done: status={res.status} steps={res.steps}]\n")

    if recorder.responses:
        trace_out = Path(args.trace_out) if getattr(args, "trace_out", None) else default_trace_path(args.workspace, spec["name"], args.profile)
        save_run(
            trace_out,
            spec=run_spec,
            profile=args.profile,
            prompt="interactive-session",
            result=last_res or RunResult(status="completed", total_tokens=total_tokens, total_cost_usd=total_cost),
            llm_responses=recorder.responses,
        )
        print(f"[hafs] interactive trace saved: {trace_out}", file=sys.stderr)

    return 0


def _cmd_chat(args: argparse.Namespace) -> int:
    args.prompt = None
    args.interactive = True
    if not hasattr(args, "dry_run"):
        args.dry_run = False
    if not hasattr(args, "dev_trace"):
        args.dev_trace = None
    if not hasattr(args, "usd_per_1k"):
        args.usd_per_1k = None
    if not hasattr(args, "trace_out"):
        args.trace_out = None
    return _cmd_run(args)


def _cmd_run(args: argparse.Namespace) -> int:
    spec = load_spec(args.spec)
    if args.profile == "prod":
        chk = check_promotion(
            spec,
            trace_path=args.dev_trace,
            workspace=args.workspace,
            usd_per_1k_tokens=args.usd_per_1k,
        )
        if not chk.passed:
            print("BLOCKED by Promotion Gate (prod profile is not allowed yet):", file=sys.stderr)
            for r in chk.reasons:
                print(f"  - {r}", file=sys.stderr)
            print(f"Run first: hafs run {args.spec} \"<prompt>\" --profile dev", file=sys.stderr)
            return 2

    run_spec = copy.deepcopy(spec)
    if args.dry_run:
        run_spec["limits"]["max_steps"] = min(run_spec["limits"]["max_steps"], 2)
        print("[dry-run] max_steps capped at 2", file=sys.stderr)

    inner = build_provider(
        run_spec,
        args.profile,
        base_url_override=args.base_url,
        model_override=args.model,
        max_tokens=args.max_tokens,
    )
    recorder = RecordingProvider(inner)
    extra_modes = _parse_define_modes(args.define_mode)
    sb_cfg = SandboxConfig(timeout_s=args.sandbox_timeout, read_only_workspace=args.sandbox_ro)
    is_interactive = not getattr(args, "prompt", None) or getattr(args, "interactive", False)

    with open_runtime(
        run_spec,
        args.workspace,
        confirm=_terminal_confirmer(args.yes),
        sandbox_config=sb_cfg,
        mode=args.mode,
        extra_modes=extra_modes,
        enable_modes=True if is_interactive else None,
        resolve_secret=resolve_key_ref,
    ) as rt:
        mode_info = f" mode={rt.mode_manager.active_name}" if rt.mode_manager else ""
        print(
            f"[hafs] run name={spec['name']} profile={args.profile}{mode_info} model={inner.model}",
            file=sys.stderr,
            flush=True,
        )
        if is_interactive:
            return _run_interactive_session(args, spec, run_spec, inner, recorder, rt)

        result = run(
            run_spec,
            args.prompt,
            provider=recorder,
            registry=rt.registry,
            gate=rt.gate,
            on_event=_print_event,
            mode_manager=rt.mode_manager,
            skill_registry=rt.skill_registry,
            subagent_config=rt.subagent_config,
        )

    trace_out = Path(args.trace_out) if args.trace_out else default_trace_path(args.workspace, spec["name"], args.profile)
    # Save hash against original spec so dry-run doesn't masquerade as a full dev pass
    save_run(
        trace_out,
        spec=run_spec,
        profile=args.profile,
        prompt=args.prompt,
        result=result,
        llm_responses=recorder.responses,
    )

    if result.final_text:
        print(result.final_text)
    print(
        f"\n[hafs] status={result.status} steps={result.steps} tokens={result.total_tokens} trace={trace_out}",
        file=sys.stderr,
    )
    if result.stop_reason:
        print(f"[hafs] stop_reason={result.stop_reason}", file=sys.stderr)
    return 0 if result.status == "completed" else 1


def _cmd_replay(args: argparse.Namespace) -> int:
    spec = load_spec(args.spec)
    sandbox = (
        BubblewrapSandbox(SandboxConfig(read_only_workspace=args.sandbox_ro))
        if "bash" in (spec.get("tools") or [])
        else None
    )
    meta, result = replay_run(
        args.trace,
        spec=spec,
        workspace=args.workspace,
        confirm=_terminal_confirmer(args.yes),
        on_event=_print_event,
        sandbox=sandbox,
        mode=args.mode,
    )
    if result.final_text:
        print(result.final_text)
    print(
        f"\n[replay] recorded_status={meta['status']} -> replayed_status={result.status} "
        f"steps={result.steps} (0 LLM calls)",
        file=sys.stderr,
    )
    if result.stop_reason:
        print(f"[replay] stop_reason={result.stop_reason}", file=sys.stderr)
    return 0 if result.status == "completed" else 1


def _cmd_gateway(args: argparse.Namespace) -> int:
    cfg = GatewayConfig(
        upstream_url=args.upstream,
        host=args.host,
        port=args.port,
        max_concurrency=args.max_concurrency,
        max_queue=args.max_queue,
        max_requests_per_min=args.max_rpm,
        max_tokens_per_day=args.max_tokens_per_day,
        max_tokens_cap=args.max_tokens_cap,
    )
    gw = QwenGateway(cfg)
    host, port = gw.start()
    print(
        f"[hafs-gateway] listening on http://{host}:{port}/v1 -> upstream={cfg.upstream_url} "
        f"(concurrency={cfg.max_concurrency}, queue={cfg.max_queue}, rpm={cfg.max_requests_per_min})",
        file=sys.stderr,
        flush=True,
    )
    try:
        gw.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        gw.close()
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
    spec = load_spec(args.spec)
    suite = load_eval_suite(args.suite)
    if args.profile == "prod":
        chk = check_promotion(spec, workspace=args.workspace)
        if not chk.passed:
            print("BLOCKED by Promotion Gate (prod profile cannot be evaluated yet):", file=sys.stderr)
            for r in chk.reasons:
                print(f"  - {r}", file=sys.stderr)
            return 2

    provider = build_provider(
        spec,
        args.profile,
        base_url_override=args.base_url,
        model_override=args.model,
        max_tokens=args.max_tokens,
    )
    sandbox = (
        BubblewrapSandbox(SandboxConfig(read_only_workspace=args.sandbox_ro))
        if "bash" in (spec.get("tools") or [])
        else None
    )

    def _on_case(cr) -> None:
        tag = "PASS" if cr.passed else "FAIL"
        print(
            f"  [{tag}] {cr.id} (status={cr.status}, steps={cr.steps}, tokens={cr.tokens}, tools={cr.tools_called})",
            file=sys.stderr,
            flush=True,
        )
        for f in cr.failures:
            print(f"         - {f}", file=sys.stderr, flush=True)

    print(
        f"[hafs-eval] suite={suite['name']} spec={spec['name']} profile={args.profile} model={provider.model}",
        file=sys.stderr,
        flush=True,
    )
    rep = run_eval(
        spec,
        suite,
        provider=provider,
        workspace=args.workspace,
        profile=args.profile,
        model_name=provider.model,
        sandbox=sandbox,
        confirm=_terminal_confirmer(args.yes),
        mode=args.mode,
        on_case=_on_case,
    )
    out_path = Path(args.out) if args.out else default_eval_path(args.workspace, spec["name"], args.profile)
    save_eval_report(out_path, rep)
    print(
        f"EVAL {rep.passed}/{rep.total} ({rep.pass_rate * 100:.0f}%) "
        f"tokens={rep.total_tokens} report={out_path}"
    )
    return 0 if rep.passed == rep.total else 1


def _cmd_compare(args: argparse.Namespace) -> int:
    dev = load_eval_report(args.dev_report)
    prod = load_eval_report(args.prod_report)
    diff = compare_evals(dev, prod)
    print(
        f"COMPARE suite={diff['suite_name']} "
        f"dev={diff['dev_pass_rate'] * 100:.0f}% ({diff['dev_tokens']} tok) vs "
        f"prod={diff['prod_pass_rate'] * 100:.0f}% ({diff['prod_tokens']} tok)"
    )
    for c in diff["cases"]:
        print(f"  {c['id']}: dev={c['dev_passed']} prod={c['prod_passed']} token_delta={c['token_delta']:+d}")
    for w in diff["warnings"]:
        print(f"  WARNING: {w}", file=sys.stderr)
    return 0


def _open_store(data_dir: str) -> PlatformStore:
    return PlatformStore(Path(data_dir) / ".hafs" / "platform.db")


def _cmd_tenant(args: argparse.Namespace) -> int:
    store = _open_store(args.data_dir)
    token = store.create_tenant(args.tenant_id)
    print(f"TENANT CREATED: {args.tenant_id}")
    print(f"TOKEN (save once now): {token}")
    return 0


def _cmd_secret(args: argparse.Namespace) -> int:
    store = _open_store(args.data_dir)
    if args.secret_cmd == "set":
        if args.from_env:
            val = os.environ.get(args.from_env)
            if not val:
                raise RuntimeError(f"env var {args.from_env} is empty")
        elif args.value is not None:
            val = args.value
        else:
            val = sys.stdin.read().strip()
        store.set_secret(args.tenant, args.name, val)
        print(f"SECRET STORED: tenant={args.tenant} name={args.name} (encrypted)")
        return 0
    if args.secret_cmd == "list":
        for item in store.list_secrets(args.tenant):
            print(f"{item['name']}\t{item['updated_at']}")
        return 0
    if args.secret_cmd == "delete":
        ok = store.delete_secret(args.tenant, args.name)
        print("DELETED" if ok else "NOT FOUND")
        return 0 if ok else 1
    return 1


def _cmd_push(args: argparse.Namespace) -> int:
    store = _open_store(args.data_dir)
    spec = load_spec(args.spec)
    rec = store.push_harness(args.tenant, spec, public=args.public)
    vis = "public" if rec["public"] else "private"
    print(f"PUSHED: {rec['tenant_id']}/{rec['name']} v{rec['version']} ({vis}, hash={rec['spec_hash']})")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    store = _open_store(args.data_dir)
    if args.public:
        for h in store.list_public_harnesses():
            print(f"{h['tenant_id']}/{h['name']}\tv{h['version']}\t{h['spec_hash']}")
    else:
        if not args.tenant:
            raise ValueError("pass --tenant <id> or --public")
        for h in store.list_harnesses(args.tenant):
            vis = "public" if h["public"] else "private"
            print(f"{h['name']}\tv{h['version']}\t{vis}\t{h['spec_hash']}")
    return 0


def _cmd_fork(args: argparse.Namespace) -> int:
    if "/" not in args.source:
        raise ValueError("source format must be <src_tenant>/<harness_name>")
    src_tenant, src_name = args.source.split("/", 1)
    store = _open_store(args.data_dir)
    rec = store.fork_harness(src_tenant, src_name, args.tenant, dst_name=args.as_name)
    print(f"FORKED: {args.source} -> {rec['tenant_id']}/{rec['name']} v{rec['version']}")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir).resolve()
    store = _open_store(str(data_dir))
    srv = PlatformServer(
        store,
        ServerConfig(
            data_dir=data_dir / ".hafs",
            qwen_url=args.qwen_url,
            host=args.host,
            port=args.port,
            max_tokens_default=args.max_tokens,
        ),
    )
    host, port = srv.start()
    print(
        f"[hafs-server] listening on http://{host}:{port} (qwen={args.qwen_url}, data={data_dir / '.hafs'})",
        file=sys.stderr,
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.close()
    return 0


def _cmd_skill(args: argparse.Namespace) -> int:
    if args.skill_cmd == "create":
        base = Path(args.dir) / args.name
        target = base / "SKILL.md"
        if target.exists() and not args.force:
            print(f"Skill already exists: {target} (use --force to overwrite)", file=sys.stderr)
            return 1
        base.mkdir(parents=True, exist_ok=True)
        body = (
            f"---\nname: {args.name}\ndescription: {args.description}\n---\n\n"
            f"# Skill: {args.name}\n\n"
            f"{args.instructions or 'Write step-by-step instructions for this skill here.'}\n"
        )
        target.write_text(body, encoding="utf-8")
        print(f"SKILL CREATED: {target}")
        return 0
    return 1


def _cmd_mode(args: argparse.Namespace) -> int:
    if args.mode_cmd == "list":
        if args.spec:
            spec = load_spec(args.spec)
            mm = ModeManager.from_spec(spec)
            modes = {n: mm.get(n) for n in mm.names()}
        else:
            modes = DEFAULT_MODES
        for name, m in modes.items():
            assert m is not None
            tag = "builtin" if m.builtin else "custom"
            ro = " [read-only]" if m.read_only else ""
            print(f"{name}\t({tag}{ro})\t{m.description}")
        return 0
    return 1


def _cmd_mcp_serve(args: argparse.Namespace) -> int:
    return serve_stdio(workspace=args.workspace)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="hafs", description="HAFS - Harness Agent Factory & Skill CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Create a new YAML harness template")
    p_init.add_argument("path", nargs="?", default="harness.yaml")
    p_init.add_argument("--template", choices=["basic", "orchestrator", "orkes"], default="basic")
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(fn=_cmd_init)

    p_val = sub.add_parser("validate", help="Validate a YAML spec file")
    p_val.add_argument("spec")
    p_val.set_defaults(fn=_cmd_validate)

    p_run = sub.add_parser("run", help="Run a harness on the dev or prod profile")
    p_run.add_argument("spec")
    p_run.add_argument("prompt", nargs="?", default=None, help="Task prompt (omit to open interactive console)")
    p_run.add_argument("-i", "--interactive", action="store_true", help="Open interactive terminal console")
    p_run.add_argument("--profile", choices=["dev", "prod"], default="dev")
    p_run.add_argument("--workspace", default=".")
    p_run.add_argument("--mode", help="Initial mode (plan, build, orkes, orchestrator, or custom)")
    p_run.add_argument(
        "--define-mode",
        action="append",
        help="Define a custom mode on CLI as 'name=purpose description' (repeatable)",
    )
    p_run.add_argument("--base-url")
    p_run.add_argument("--model")
    p_run.add_argument("--max-tokens", type=int, default=768)
    p_run.add_argument("--dry-run", action="store_true", help="Cap run at 2 steps")
    p_run.add_argument("--yes", action="store_true", help="Auto-approve all 'ask' permission prompts")
    p_run.add_argument("--trace-out", help="Output JSONL trace file path")
    p_run.add_argument("--dev-trace", help="Specific dev trace for Promotion Gate when using --profile prod")
    p_run.add_argument("--usd-per-1k", type=float, help="Estimated USD per 1k tokens for prod budget check")
    p_run.add_argument("--sandbox-timeout", type=float, default=15.0, help="Per-command timeout in seconds inside sandbox")
    p_run.add_argument("--sandbox-ro", action="store_true", help="Mount workspace read-only inside sandbox")
    p_run.set_defaults(fn=_cmd_run)

    p_chat = sub.add_parser("chat", help="Open interactive console with live '/' menu, plan/build/orkes modes, skills & MCP")
    p_chat.add_argument("spec", nargs="?", default="harness.yaml")
    p_chat.add_argument("--profile", choices=["dev", "prod"], default="dev")
    p_chat.add_argument("--workspace", default=".")
    p_chat.add_argument("--mode", help="Initial mode (plan, build, orkes, orchestrator, or custom)")
    p_chat.add_argument(
        "--define-mode",
        action="append",
        help="Define a custom mode on CLI as 'name=purpose description'",
    )
    p_chat.add_argument("--base-url")
    p_chat.add_argument("--model")
    p_chat.add_argument("--max-tokens", type=int, default=768)
    p_chat.add_argument("--dry-run", action="store_true", help="Cap run at 2 steps")
    p_chat.add_argument("--yes", action="store_true", help="Auto-approve all 'ask' permission prompts")
    p_chat.add_argument("--trace-out", help="Output JSONL trace file path")
    p_chat.add_argument("--dev-trace", help="Specific dev trace for Promotion Gate when using --profile prod")
    p_chat.add_argument("--usd-per-1k", type=float, help="Estimated USD per 1k tokens for prod budget check")
    p_chat.add_argument("--sandbox-timeout", type=float, default=15.0, help="Per-command timeout in seconds inside sandbox")
    p_chat.add_argument("--sandbox-ro", action="store_true", help="Mount workspace read-only inside sandbox")
    p_chat.set_defaults(fn=_cmd_chat)

    p_rep = sub.add_parser("replay", help="Replay a JSONL trace offline without calling an LLM")
    p_rep.add_argument("trace")
    p_rep.add_argument("--spec", required=True)
    p_rep.add_argument("--workspace", default=".")
    p_rep.add_argument("--mode")
    p_rep.add_argument("--yes", action="store_true")
    p_rep.add_argument("--sandbox-ro", action="store_true")
    p_rep.set_defaults(fn=_cmd_replay)

    p_pro = sub.add_parser("promote", help="Check Promotion Gate readiness from dev to prod")
    p_pro.add_argument("spec")
    p_pro.add_argument("--workspace", default=".")
    p_pro.add_argument("--trace")
    p_pro.add_argument("--eval-report", help="Optional: require dev eval report with 100%% pass rate")
    p_pro.add_argument("--usd-per-1k", type=float)
    p_pro.set_defaults(fn=_cmd_promote)

    p_eval = sub.add_parser("eval", help="Run a YAML eval suite on the dev or prod profile")
    p_eval.add_argument("spec")
    p_eval.add_argument("suite")
    p_eval.add_argument("--profile", choices=["dev", "prod"], default="dev")
    p_eval.add_argument("--workspace", default=".")
    p_eval.add_argument("--mode")
    p_eval.add_argument("--base-url")
    p_eval.add_argument("--model")
    p_eval.add_argument("--max-tokens", type=int, default=768)
    p_eval.add_argument("--yes", action="store_true")
    p_eval.add_argument("--sandbox-ro", action="store_true")
    p_eval.add_argument("--out", help="Output JSON eval report file path")
    p_eval.set_defaults(fn=_cmd_eval)

    p_cmp = sub.add_parser("compare", help="Compare dev vs prod eval reports (detect transfer gap)")
    p_cmp.add_argument("dev_report")
    p_cmp.add_argument("prod_report")
    p_cmp.set_defaults(fn=_cmd_compare)

    p_gw = sub.add_parser("gateway", help="Run queue & quota inference gateway in front of local Qwen")
    p_gw.add_argument("--upstream", default="http://127.0.0.1:8000/v1")
    p_gw.add_argument("--host", default="127.0.0.1")
    p_gw.add_argument("--port", type=int, default=8080)
    p_gw.add_argument("--max-concurrency", type=int, default=1)
    p_gw.add_argument("--max-queue", type=int, default=8)
    p_gw.add_argument("--max-rpm", type=int, default=30)
    p_gw.add_argument("--max-tokens-per-day", type=int, default=100_000)
    p_gw.add_argument("--max-tokens-cap", type=int, default=1024)
    p_gw.set_defaults(fn=_cmd_gateway)

    p_ten = sub.add_parser("tenant", help="Create a new tenant & platform access token")
    p_ten.add_argument("tenant_id")
    p_ten.add_argument("--data-dir", default=".")
    p_ten.set_defaults(fn=_cmd_tenant)

    p_sec = sub.add_parser("secret", help="Manage encrypted per-tenant BYOK API keys")
    sec_sub = p_sec.add_subparsers(dest="secret_cmd", required=True)
    ps_set = sec_sub.add_parser("set")
    ps_set.add_argument("--tenant", required=True)
    ps_set.add_argument("name")
    ps_set.add_argument("--from-env")
    ps_set.add_argument("--value")
    ps_set.add_argument("--data-dir", default=".")
    ps_set.set_defaults(fn=_cmd_secret)
    ps_ls = sec_sub.add_parser("list")
    ps_ls.add_argument("--tenant", required=True)
    ps_ls.add_argument("--data-dir", default=".")
    ps_ls.set_defaults(fn=_cmd_secret)
    ps_del = sec_sub.add_parser("delete")
    ps_del.add_argument("--tenant", required=True)
    ps_del.add_argument("name")
    ps_del.add_argument("--data-dir", default=".")
    ps_del.set_defaults(fn=_cmd_secret)

    p_push = sub.add_parser("push", help="Store & version a YAML spec in the platform registry")
    p_push.add_argument("spec")
    p_push.add_argument("--tenant", required=True)
    p_push.add_argument("--public", action="store_true")
    p_push.add_argument("--data-dir", default=".")
    p_push.set_defaults(fn=_cmd_push)

    p_ls = sub.add_parser("list", help="List harnesses owned by a tenant or in the public gallery")
    p_ls.add_argument("--tenant")
    p_ls.add_argument("--public", action="store_true")
    p_ls.add_argument("--data-dir", default=".")
    p_ls.set_defaults(fn=_cmd_list)

    p_fk = sub.add_parser("fork", help="Fork a public harness (<tenant>/<name>) into your tenant")
    p_fk.add_argument("source")
    p_fk.add_argument("--tenant", required=True)
    p_fk.add_argument("--as", dest="as_name")
    p_fk.add_argument("--data-dir", default=".")
    p_fk.set_defaults(fn=_cmd_fork)

    p_srv = sub.add_parser("serve", help="Run the multi-tenant HTTP platform API for terminal clients")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=9000)
    p_srv.add_argument("--qwen-url", default="http://127.0.0.1:8080/v1")
    p_srv.add_argument("--data-dir", default=".")
    p_srv.add_argument("--max-tokens", type=int, default=768)
    p_srv.set_defaults(fn=_cmd_serve)

    p_sk = sub.add_parser("skill", help="Create a new SKILL.md template")
    sk_sub = p_sk.add_subparsers(dest="skill_cmd", required=True)
    psk_c = sk_sub.add_parser("create")
    psk_c.add_argument("name")
    psk_c.add_argument("--description", required=True)
    psk_c.add_argument("--instructions", default="")
    psk_c.add_argument("--dir", default="skills")
    psk_c.add_argument("--force", action="store_true")
    psk_c.set_defaults(fn=_cmd_skill)

    p_md = sub.add_parser("mode", help="List built-in & custom modes")
    md_sub = p_md.add_subparsers(dest="mode_cmd", required=True)
    pmd_l = md_sub.add_parser("list")
    pmd_l.add_argument("--spec")
    pmd_l.set_defaults(fn=_cmd_mode)

    p_mcp = sub.add_parser(
        "mcp-serve",
        help="Run HAFS as an MCP Server (stdio JSON-RPC 2.0) so external agents can build harnesses via MCP tools",
    )
    p_mcp.add_argument("--workspace", default=".", help="Default working directory for harness file operations")
    p_mcp.set_defaults(fn=_cmd_mcp_serve)

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        return int(args.fn(args))
    except (SpecError, FileNotFoundError, PermissionError, KeyError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
