import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hafs import (
    OpenAICompatProvider,
    PermissionGate,
    Response,
    ScriptedProvider,
    SpecError,
    ToolCall,
    build_builtin_registry,
    load_spec,
    run,
    validate_spec,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_SPEC = load_spec(ROOT / "spec/example.yaml")


def make_spec(**overrides):
    spec = copy.deepcopy(EXAMPLE_SPEC)
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(spec.get(k), dict):
            spec[k].update(v)
        else:
            spec[k] = v
    return validate_spec(spec)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("def add(a, b):\n    # TODO: check types\n    return a + b\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("top-secret", encoding="utf-8")
    return tmp_path


def test_load_spec_rejects_invalid():
    with pytest.raises(SpecError):
        validate_spec({"version": 1, "name": "Bad Name"})
    with pytest.raises(SpecError):
        validate_spec("not-a-dict")


def test_happy_path_two_tool_calls(workspace: Path):
    spec = make_spec()
    gate = PermissionGate.from_spec(spec, workspace)
    reg = build_builtin_registry(gate, spec["tools"])
    provider = ScriptedProvider(
        [
            Response(
                tool_calls=[ToolCall("c1", "list_dir", {"path": "src"})],
                prompt_tokens=100,
                completion_tokens=20,
            ),
            Response(
                tool_calls=[ToolCall("c2", "read_file", {"path": "src/app.py"})],
                prompt_tokens=150,
                completion_tokens=25,
            ),
            Response(
                content="Ada TODO di src/app.py baris 2.",
                prompt_tokens=200,
                completion_tokens=15,
            ),
        ]
    )

    res = run(spec, "Cek isi src", provider=provider, registry=reg, gate=gate)
    assert res.status == "completed"
    assert "TODO" in res.final_text
    assert res.steps == 3
    assert res.total_tokens == 510
    assert [e["type"] for e in res.trace] == ["llm", "tool", "llm", "tool", "llm"]
    assert all(e["ok"] for e in res.trace if e["type"] == "tool")


def test_repair_loop_recovers_from_bad_json_and_invalid_args(workspace: Path):
    spec = make_spec(limits={"repeat_error_limit": 3})
    gate = PermissionGate.from_spec(spec, workspace)
    reg = build_builtin_registry(gate, spec["tools"])
    provider = ScriptedProvider(
        [
            # Step 1: malformed JSON
            Response(
                tool_calls=[
                    ToolCall("c1", "read_file", None, raw_arguments="{bad", parse_error="Expecting property name")
                ]
            ),
            # Step 2: valid JSON, invalid schema (missing required 'path')
            Response(tool_calls=[ToolCall("c2", "read_file", {"wrong": "src/app.py"})]),
            # Step 3: fixed call succeeds (resets consecutive error counter)
            Response(tool_calls=[ToolCall("c3", "read_file", {"path": "src/app.py"})]),
            Response(content="Selesai setelah perbaikan."),
        ]
    )

    res = run(spec, "Baca src/app.py", provider=provider, registry=reg, gate=gate)
    assert res.status == "completed"
    tool_events = [e for e in res.trace if e["type"] == "tool"]
    assert [e["error_kind"] for e in tool_events] == ["bad_json", "invalid_args", None]
    # Ensure repair feedback reached the model
    tool_msgs = [m for m in res.messages if m["role"] == "tool"]
    assert "ERROR (bad_json)" in tool_msgs[0]["content"]
    assert "ERROR (invalid_args)" in tool_msgs[1]["content"]
    assert "def add" in tool_msgs[2]["content"]


def test_circuit_breaker_repeat_call_limit(workspace: Path):
    spec = make_spec(limits={"repeat_call_limit": 3})
    gate = PermissionGate.from_spec(spec, workspace)
    reg = build_builtin_registry(gate, spec["tools"])
    stuck = Response(tool_calls=[ToolCall("c", "list_dir", {"path": "src"})])
    provider = ScriptedProvider([stuck, stuck, stuck, Response(content="never")])

    res = run(spec, "loop", provider=provider, registry=reg, gate=gate)
    assert res.status == "circuit_breaker"
    assert "repeat_call_limit" in (res.stop_reason or "")
    assert res.steps == 3


def test_circuit_breaker_repeat_error_limit(workspace: Path):
    spec = make_spec(limits={"repeat_error_limit": 2})
    gate = PermissionGate.from_spec(spec, workspace)
    reg = build_builtin_registry(gate, spec["tools"])
    provider = ScriptedProvider(
        [
            Response(tool_calls=[ToolCall("c1", "unknown_tool", {})]),
            Response(tool_calls=[ToolCall("c2", "read_file", {"path": "src/missing.py"})]),
            Response(content="never"),
        ]
    )

    res = run(spec, "err", provider=provider, registry=reg, gate=gate)
    assert res.status == "circuit_breaker"
    assert "repeat_error_limit" in (res.stop_reason or "")
    assert res.steps == 2


def test_caps_max_steps_tokens_and_budget(workspace: Path):
    gate = PermissionGate.from_spec(EXAMPLE_SPEC, workspace)
    reg = build_builtin_registry(gate, EXAMPLE_SPEC["tools"])

    # max_steps
    spec_steps = make_spec(limits={"max_steps": 2, "repeat_call_limit": 5})
    p1 = ScriptedProvider(
        [
            Response(tool_calls=[ToolCall("c1", "list_dir", {"path": "src"})]),
            Response(tool_calls=[ToolCall("c2", "read_file", {"path": "src/app.py"})]),
        ]
    )
    assert run(spec_steps, "x", provider=p1, registry=reg, gate=gate).status == "max_steps"

    # max_tokens_per_run
    spec_toks = make_spec(limits={"max_tokens_per_run": 100})
    p2 = ScriptedProvider([Response(content="ok", prompt_tokens=80, completion_tokens=30)])
    assert run(spec_toks, "x", provider=p2, registry=reg, gate=gate).status == "max_tokens"

    # budget_usd_per_run
    spec_budget = make_spec(limits={"budget_usd_per_run": 0.50})
    p3 = ScriptedProvider([Response(content="ok", prompt_tokens=10, completion_tokens=10, cost_usd=0.75)])
    assert run(spec_budget, "x", provider=p3, registry=reg, gate=gate).status == "budget_exceeded"


def test_permission_gate_modes_and_path_traversal(workspace: Path, tmp_path_factory):
    outside_dir = tmp_path_factory.mktemp("outside")
    outside_file = outside_dir / "leak.txt"
    outside_file.write_text("SECRET_OUTSIDE", encoding="utf-8")
    (workspace / "src" / "escape_link.txt").symlink_to(outside_file)

    # permissions.paths escaping workspace must fail fast
    with pytest.raises(ValueError):
        PermissionGate(workspace, allowed_paths=["../outside"])

    # ask without confirmer denies; ask with confirmer allows
    g_no_confirm = PermissionGate(workspace, default="ask", allowed_paths=["./src"])
    assert g_no_confirm.check_tool("write_file", {})[0] is False
    g_yes = PermissionGate(workspace, default="ask", allowed_paths=["./src"], confirm=lambda n, a: n == "write_file")
    assert g_yes.check_tool("write_file", {})[0] is True
    assert g_yes.check_tool("read_file", {})[0] is False

    # Path confinement checks (traversal, absolute, outside allowed_paths, symlink escape)
    reg = build_builtin_registry(g_yes, ["read_file", "grep", "write_file"])
    for bad in ["../outside/leak.txt", str(outside_file), "secret.txt", "src/escape_link.txt"]:
        with pytest.raises(PermissionError):
            reg.execute("read_file", {"path": bad})
        with pytest.raises(PermissionError):
            reg.execute("write_file", {"path": bad, "content": "x"})

    # grep skips symlink escaping workspace and finds real matches inside src
    out = reg.execute("grep", {"pattern": "SECRET_OUTSIDE|TODO", "dir": "src"})
    assert "SECRET_OUTSIDE" not in out
    assert "src/app.py:2:" in out


def test_context_truncation_and_compaction(workspace: Path):
    (workspace / "src" / "big.txt").write_text("A" * 5000, encoding="utf-8")
    spec = make_spec(
        context={"max_tokens": 512, "tool_output_max_chars": 300, "compaction": "truncate"},
        limits={"repeat_call_limit": 5},
    )
    gate = PermissionGate.from_spec(spec, workspace)
    reg = build_builtin_registry(gate, spec["tools"])

    # Generate multiple turns that exceed 512 estimated tokens (~2048 chars)
    provider = ScriptedProvider(
        [
            Response(content="x" * 600, tool_calls=[ToolCall("c1", "read_file", {"path": "src/big.txt"})]),
            Response(content="y" * 600, tool_calls=[ToolCall("c2", "list_dir", {"path": "src"})]),
            Response(content="z" * 600, tool_calls=[ToolCall("c3", "grep", {"pattern": "TODO", "dir": "src"})]),
            Response(content="done"),
        ]
    )
    res = run(spec, "cek", provider=provider, registry=reg, gate=gate)
    assert res.status == "completed"

    # Tool output was truncated
    first_tool_msg = next(m for m in provider.calls[1][0] if m["role"] == "tool")
    assert "[truncated " in first_tool_msg["content"]

    # On final call, compaction dropped oldest turn(s) AND never orphaned a 'tool' message
    final_sent = provider.calls[-1][0]
    assert final_sent[0]["role"] == "system"
    assert final_sent[1]["role"] == "user"
    for i, m in enumerate(final_sent):
        if m["role"] == "tool":
            assert i > 0 and final_sent[i - 1]["role"] in ("assistant", "tool")


def test_context_compaction_summarize(workspace: Path):
    spec = make_spec(
        context={"max_tokens": 512, "tool_output_max_chars": 300, "compaction": "summarize"},
        limits={"repeat_call_limit": 5},
    )
    gate = PermissionGate.from_spec(spec, workspace)
    reg = build_builtin_registry(gate, spec["tools"])

    turn = {"n": 0}

    def dynamic_reply(messages, tools):
        # Compaction call has empty tools and asks for a summary
        if not tools:
            return Response(content="- Sudah cek src", prompt_tokens=30, completion_tokens=10)
        turn["n"] += 1
        if turn["n"] == 1:
            return Response(content="x" * 1200, tool_calls=[ToolCall("c1", "list_dir", {"path": "src"})])
        if turn["n"] == 2:
            return Response(content="y" * 1200, tool_calls=[ToolCall("c2", "read_file", {"path": "src/app.py"})])
        return Response(content="Selesai dengan ringkasan.")

    provider = ScriptedProvider([dynamic_reply] * 5)
    res = run(spec, "cek", provider=provider, registry=reg, gate=gate)
    assert res.status == "completed"
    assert any(e["type"] == "compaction" and e["mode"] == "summarize" for e in res.trace)
    assert any("[Ringkasan langkah sebelumnya]" in m["content"] for m in provider.calls[-1][0])


def test_openai_compat_provider_repair_roundtrip(workspace: Path):
    step_box = {"n": 0}

    class StubHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            step_box["n"] += 1
            length = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(length))
            if step_box["n"] == 1:
                msg = {"tool_calls": [{"id": "t1", "function": {"name": "read_file", "arguments": "{broken"}}]}
            elif step_box["n"] == 2:
                # Verify engine sent back the bad_json error
                assert "ERROR (bad_json)" in body["messages"][-1]["content"]
                msg = {
                    "tool_calls": [
                        {"id": "t2", "function": {"name": "read_file", "arguments": json.dumps({"path": "src/app.py"})}}
                    ]
                }
            else:
                assert "def add" in body["messages"][-1]["content"]
                msg = {"content": "Fungsi add ditemukan."}
            out = json.dumps(
                {"choices": [{"message": msg}], "usage": {"prompt_tokens": 20, "completion_tokens": 10}}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        spec = make_spec()
        gate = PermissionGate.from_spec(spec, workspace)
        reg = build_builtin_registry(gate, spec["tools"])
        provider = OpenAICompatProvider(f"http://127.0.0.1:{port}/v1", model="test-model")
        res = run(spec, "Cek src/app.py", provider=provider, registry=reg, gate=gate)
        assert res.status == "completed"
        assert "add" in res.final_text
        assert res.total_tokens == 90
    finally:
        server.shutdown()
        server.server_close()
