import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from hafs import (
    PermissionGate,
    RecordingProvider,
    Response,
    ScriptedProvider,
    ToolCall,
    build_builtin_registry,
    check_promotion,
    load_run,
    load_spec,
    replay_run,
    run,
    save_run,
    spec_hash,
)
from hafs.cli import main as cli_main

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_SPEC = load_spec(ROOT / "spec/example.yaml")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    (src / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def fake_openai_server():
    """Local OpenAI-compatible HTTP server for end-to-end CLI dev/prod tests."""
    state = {"calls": 0, "auth_headers": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            out = json.dumps({"data": [{"id": "local-qwen"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_POST(self):
            state["calls"] += 1
            state["auth_headers"].append(self.headers.get("Authorization"))
            length = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(length))
            has_tool_reply = any(m.get("role") == "tool" for m in body["messages"])
            if not has_tool_reply:
                msg = {"tool_calls": [{"id": "c1", "function": {"name": "list_dir", "arguments": '{"path":"src"}'}}]}
            else:
                msg = {"content": "Ditemukan hello.py di src."}
            out = json.dumps(
                {"choices": [{"message": msg}], "usage": {"prompt_tokens": 100, "completion_tokens": 25}}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}/v1", state
    finally:
        srv.shutdown()
        srv.server_close()


def test_spec_hash_ignores_prod_only_changes():
    s1 = copy.deepcopy(EXAMPLE_SPEC)
    s2 = copy.deepcopy(EXAMPLE_SPEC)
    s2["models"]["prod"]["id"] = "gemini-2.5-flash"
    assert spec_hash(s1) == spec_hash(s2)

    s3 = copy.deepcopy(EXAMPLE_SPEC)
    s3["system_prompt"] += " Extra."
    assert spec_hash(s1) != spec_hash(s3)


def test_record_and_offline_replay(workspace: Path):
    spec = copy.deepcopy(EXAMPLE_SPEC)
    gate = PermissionGate.from_spec(spec, workspace)
    reg = build_builtin_registry(gate, spec["tools"])
    inner = ScriptedProvider(
        [
            Response(tool_calls=[ToolCall("c1", "list_dir", {"path": "src"})], prompt_tokens=50, completion_tokens=10),
            Response(content="Ada hello.py.", prompt_tokens=70, completion_tokens=12),
        ]
    )
    rec = RecordingProvider(inner)
    res = run(spec, "cek src", provider=rec, registry=reg, gate=gate)
    trace_path = save_run(
        workspace / "trace.jsonl",
        spec=spec,
        profile="dev",
        prompt="cek src",
        result=res,
        llm_responses=rec.responses,
    )

    meta, events, responses = load_run(trace_path)
    assert meta["status"] == "completed"
    assert len(events) == 3
    assert len(responses) == 2

    # Replay with stricter permission (deny list_dir) proves replay executes real tool/gate offline
    strict_spec = copy.deepcopy(spec)
    strict_spec["permissions"]["rules"]["list_dir"] = "deny"
    _, rep = replay_run(trace_path, spec=strict_spec, workspace=workspace)
    tool_events = [e for e in rep.trace if e["type"] == "tool"]
    assert tool_events[0]["error_kind"] == "permission_denied"


def test_promotion_gate_blocks_until_clean_dev_and_detects_drift(workspace: Path):
    spec = copy.deepcopy(EXAMPLE_SPEC)
    # 1. No dev trace yet -> FAIL
    chk0 = check_promotion(spec, workspace=workspace)
    assert not chk0.passed

    # 2. Clean dev run -> PASS
    gate = PermissionGate.from_spec(spec, workspace)
    reg = build_builtin_registry(gate, spec["tools"])
    rec = RecordingProvider(
        ScriptedProvider(
            [
                Response(tool_calls=[ToolCall("c1", "list_dir", {"path": "src"})], prompt_tokens=400, completion_tokens=100),
                Response(content="OK", prompt_tokens=400, completion_tokens=100),
            ]
        )
    )
    res = run(spec, "cek", provider=rec, registry=reg, gate=gate)
    tpath = workspace / ".hafs/runs/my-reviewer/20261125T000000Z-dev.jsonl"
    save_run(tpath, spec=spec, profile="dev", prompt="cek", result=res, llm_responses=rec.responses)

    chk1 = check_promotion(spec, workspace=workspace, usd_per_1k_tokens=0.05)
    assert chk1.passed
    assert chk1.estimated_tokens == 1000
    assert chk1.estimated_cost_usd == pytest.approx(0.05)

    # 3. Budget exceeded by estimate -> FAIL
    chk_over = check_promotion(spec, workspace=workspace, usd_per_1k_tokens=5.0)
    assert not chk_over.passed

    # 4. Edit spec prompt -> hash drift -> FAIL
    edited = copy.deepcopy(spec)
    edited["system_prompt"] = "Berubah"
    chk_drift = check_promotion(edited, workspace=workspace)
    assert not chk_drift.passed


def test_cli_end_to_end_init_validate_dev_promote_prod_and_replay(workspace: Path, fake_openai_server, monkeypatch):
    base_url, state = fake_openai_server
    spec_file = workspace / "my.yaml"

    # 1. init & validate
    assert cli_main(["init", str(spec_file)]) == 0
    assert cli_main(["validate", str(spec_file)]) == 0

    # Configure spec to point prod at our local stub server with a secret env var
    spec_data = yaml.safe_load(spec_file.read_text(encoding="utf-8"))
    spec_data["models"]["prod"] = {
        "provider": "openai",
        "id": "prod-model",
        "base_url": base_url,
        "key_ref": "secret://TEST_PROD_KEY",
    }
    spec_file.write_text(yaml.safe_dump(spec_data, sort_keys=False), encoding="utf-8")

    # 2. prod MUST be blocked before a clean dev run
    secret_val = "sk-super-secret-value-never-leak"
    monkeypatch.setenv("TEST_PROD_KEY", secret_val)
    assert cli_main(["run", str(spec_file), "cek src", "--profile", "prod", "--workspace", str(workspace)]) == 2
    assert state["calls"] == 0  # never hit prod API!

    # 3. Run dev -> succeeds & saves trace
    assert (
        cli_main(
            [
                "run",
                str(spec_file),
                "cek src",
                "--profile",
                "dev",
                "--workspace",
                str(workspace),
                "--base-url",
                base_url,
            ]
        )
        == 0
    )
    assert state["calls"] == 2

    # 4. promote -> PASS
    assert cli_main(["promote", str(spec_file), "--workspace", str(workspace)]) == 0

    # 5. prod now allowed & uses resolved secret, and NEVER leaks secret to trace file
    prod_trace = workspace / "prod-trace.jsonl"
    assert (
        cli_main(
            [
                "run",
                str(spec_file),
                "cek src",
                "--profile",
                "prod",
                "--workspace",
                str(workspace),
                "--trace-out",
                str(prod_trace),
            ]
        )
        == 0
    )
    assert f"Bearer {secret_val}" in state["auth_headers"]
    assert secret_val not in prod_trace.read_text(encoding="utf-8")

    # 6. Offline replay -> 0 new LLM calls
    calls_before_replay = state["calls"]
    assert cli_main(["replay", str(prod_trace), "--spec", str(spec_file), "--workspace", str(workspace)]) == 0
    assert state["calls"] == calls_before_replay
