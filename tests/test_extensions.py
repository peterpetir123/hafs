import copy
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hafs import (
    DEFAULT_MODES,
    ModeManager,
    PermissionGate,
    Response,
    ScriptedProvider,
    SkillRegistry,
    SubagentConfig,
    ToolCall,
    build_builtin_registry,
    load_spec,
    open_runtime,
    run,
    validate_spec,
)
from hafs.cli import main as cli_main

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_SPEC = load_spec(ROOT / "spec/example.yaml")
ORCH_SPEC = load_spec(ROOT / "spec/orchestrator-example.yaml")


# ---------- Skills ----------


def test_skills_progressive_disclosure_and_escape_blocked(tmp_path: Path, tmp_path_factory):
    sk_dir = tmp_path / "skills" / "auditor"
    sk_dir.mkdir(parents=True)
    (sk_dir / "SKILL.md").write_text(
        "---\nname: auditor\ndescription: Audit keamanan cepat\n---\nSelalu cek validasi input dan secret.\n",
        encoding="utf-8",
    )
    outside = tmp_path_factory.mktemp("outside")
    (outside / "SKILL.md").write_text("leak", encoding="utf-8")

    # Path escaping workspace must raise PermissionError
    bad_spec = copy.deepcopy(EXAMPLE_SPEC)
    bad_spec["skills"] = [str(outside / "SKILL.md")]
    with pytest.raises(PermissionError):
        SkillRegistry.from_spec(bad_spec, tmp_path)

    # Valid skill: only compact index in system prompt, full text loaded via load_skill
    spec = copy.deepcopy(EXAMPLE_SPEC)
    spec["skills"] = [
        "./skills",
        {"name": "always-rule", "description": "Aturan selalu aktif", "instructions": "Jawab singkat.", "always_on": True},
    ]
    validate_spec(spec)
    provider = ScriptedProvider(
        [
            Response(tool_calls=[ToolCall("s1", "load_skill", {"name": "auditor"})]),
            Response(content="Audit selesai sesuai panduan."),
        ]
    )
    with open_runtime(spec, tmp_path) as rt:
        res = run(spec, "Audit proyek", provider=provider, registry=rt.registry, gate=rt.gate, skill_registry=rt.skill_registry)

    assert res.status == "completed"
    sys_msg = provider.calls[0][0][0]["content"]
    assert "auditor: Audit keamanan cepat" in sys_msg
    assert "Selalu cek validasi input" not in sys_msg  # not bloated before load_skill
    assert "Jawab singkat." in sys_msg  # always_on injected directly
    tool_reply = next(m for m in res.messages if m["role"] == "tool")
    assert "Selalu cek validasi input" in tool_reply["content"]


# ---------- Modes (plan, build, orchestrator, custom & dynamic create_mode) ----------


def test_modes_plan_blocks_writes_and_dynamic_create_switch(tmp_path: Path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    spec = copy.deepcopy(EXAMPLE_SPEC)
    spec["default_mode"] = "plan"
    spec["modes"] = {"qa": {"description": "Review dan uji tanpa ubah file", "read_only": True}}
    spec["tools"] = ["read_file", "write_file", "edit_file", "list_dir"]
    spec["permissions"] = {
        "default": "allow",
        "rules": {"read_file": "allow", "write_file": "allow", "edit_file": "allow", "list_dir": "allow"},
        "paths": ["."],
    }
    validate_spec(spec)

    provider = ScriptedProvider(
        [
            # Step 1 (plan mode, read-only): attempting write_file must be blocked by mode_restricted
            Response(tool_calls=[ToolCall("1", "write_file", {"path": "app.py", "content": "x = 2\n"})]),
            # Step 2: dynamically create a custom mode by description & activate it
            Response(
                tool_calls=[
                    ToolCall(
                        "2",
                        "create_mode",
                        {"name": "fixer", "description": "Perbaiki bug secara presisi", "tools": ["read_file", "edit_file"]},
                    )
                ]
            ),
            # Step 3 (now in 'fixer' mode): edit_file succeeds!
            Response(tool_calls=[ToolCall("3", "edit_file", {"path": "app.py", "target": "x = 1", "replacement": "x = 42"})]),
            Response(content="Bug diperbaiki di mode fixer."),
        ]
    )

    with open_runtime(spec, tmp_path) as rt:
        res = run(spec, "Rencanakan lalu perbaiki app.py", provider=provider, registry=rt.registry, gate=rt.gate, mode_manager=rt.mode_manager)

    assert res.status == "completed"
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "x = 42\n"

    # Step 1 tool schemas in 'plan' mode must NOT expose write_file or edit_file
    step1_tool_names = [t["function"]["name"] for t in provider.calls[0][1]]
    assert "write_file" not in step1_tool_names
    assert "edit_file" not in step1_tool_names
    assert "read_file" in step1_tool_names

    # Step 1 forced call to write_file was caught by mode_restricted
    tool_events = [e for e in res.trace if e["type"] == "tool"]
    assert tool_events[0]["error_kind"] == "mode_restricted"
    assert any(e["type"] == "mode_create" and e["mode"] == "fixer" for e in res.trace)


def test_dynamic_create_mode_cannot_escalate_tools(tmp_path: Path):
    mm = ModeManager.from_spec(EXAMPLE_SPEC, allowed_base_tools={"read_file", "list_dir"})
    with pytest.raises(ValueError, match="di luar harness"):
        mm.create_mode("hacker", "Coba tambah bash", tools=["read_file", "bash"])


# ---------- MCP (stdio + HTTP) ----------


def test_mcp_stdio_end_to_end_and_permission_prefix(tmp_path: Path):
    spec = copy.deepcopy(EXAMPLE_SPEC)
    spec["mcp_servers"] = {"calc": {"command": [sys.executable, str(ROOT / "examples/mcp_calc.py")], "timeout_s": 10}}
    spec["permissions"] = {"default": "deny", "rules": {"mcp:calc": "allow"}, "paths": ["."]}
    validate_spec(spec)

    provider = ScriptedProvider(
        [
            Response(tool_calls=[ToolCall("m1", "mcp__calc__add", {"a": 17, "b": 25})]),
            Response(content="Hasilnya 42."),
        ]
    )
    with open_runtime(spec, tmp_path) as rt:
        assert rt.registry.has("mcp__calc__add")
        assert rt.registry.has("mcp__calc__multiply")
        res = run(spec, "Hitung 17 + 25", provider=provider, registry=rt.registry, gate=rt.gate)

    assert res.status == "completed"
    tool_msg = next(m for m in res.messages if m["role"] == "tool")
    assert tool_msg["content"] == "42"

    # Now deny mcp:calc -> PermissionGate must block MCP tool call
    denied_spec = copy.deepcopy(spec)
    denied_spec["permissions"]["rules"] = {"mcp:calc": "deny"}
    p2 = ScriptedProvider([Response(tool_calls=[ToolCall("m1", "mcp__calc__add", {"a": 1, "b": 2})]), Response(content="ditolak")])
    with open_runtime(denied_spec, tmp_path) as rt2:
        r2 = run(denied_spec, "Hitung", provider=p2, registry=rt2.registry, gate=rt2.gate)
    assert any(e["type"] == "tool" and e["error_kind"] == "permission_denied" for e in r2.trace)


def test_mcp_http_client_and_multitenant_stdio_blocked(tmp_path: Path):
    class MCPHttpHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            m = req["method"]
            if m == "initialize":
                res = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}
            elif m == "tools/list":
                res = {"tools": [{"name": "ping", "description": "Ping", "inputSchema": {"type": "object", "properties": {}}}]}
            else:
                res = {"content": [{"type": "text", "text": "pong"}]}
            out = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MCPHttpHandler)
    url = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        spec = copy.deepcopy(EXAMPLE_SPEC)
        spec["mcp_servers"] = {"net": {"url": url}}
        spec["permissions"] = {"default": "allow", "paths": ["."]}
        with open_runtime(spec, tmp_path, allow_stdio_mcp=False) as rt:
            assert rt.registry.execute("mcp__net__ping", {}) == "pong"

        # Stdio command rejected when allow_stdio_mcp=False (multi-tenant server protection)
        stdio_spec = copy.deepcopy(EXAMPLE_SPEC)
        stdio_spec["mcp_servers"] = {"calc": {"command": [sys.executable, str(ROOT / "examples/mcp_calc.py")]}}
        with pytest.raises(PermissionError, match="stdio"):
            with open_runtime(stdio_spec, tmp_path, allow_stdio_mcp=False):
                pass
    finally:
        srv.shutdown()
        srv.server_close()


# ---------- Sub-agents (call_subagent) ----------


def test_orchestrator_delegates_to_subagents_with_shared_budget_and_depth_cap(tmp_path: Path):
    (tmp_path / "note.txt").write_text("versi=1\n", encoding="utf-8")
    spec = copy.deepcopy(EXAMPLE_SPEC)
    spec["default_mode"] = "orchestrator"
    spec["tools"] = ["read_file", "edit_file", "list_dir", "call_subagent"]
    spec["subagents"] = {"enabled": True, "max_depth": 1, "max_calls": 2, "max_steps_per_call": 4}
    spec["permissions"] = {"default": "allow", "paths": ["."]}
    spec["limits"]["max_tokens_per_run"] = 5000
    validate_spec(spec)

    # Sequence:
    # 1. Parent (orchestrator) creates custom mode 'editor' & delegates to subagent in 'editor' mode
    # 2. Child (depth=1, 'editor' mode) edits note.txt (and must NOT have call_subagent because max_depth=1!)
    # 3. Child returns final text
    # 4. Parent returns combined answer
    provider = ScriptedProvider(
        [
            Response(
                tool_calls=[
                    ToolCall("p1", "create_mode", {"name": "editor", "description": "Ubah file konfigurasi", "activate": False})
                ],
                prompt_tokens=100,
                completion_tokens=20,
                cost_usd=0.01,
            ),
            Response(
                tool_calls=[
                    ToolCall("p2", "call_subagent", {"task": "Ubah versi=1 jadi versi=2 di note.txt", "mode": "editor", "role": "Updater"})
                ],
                prompt_tokens=120,
                completion_tokens=30,
                cost_usd=0.01,
            ),
            # Child step 1
            Response(
                tool_calls=[ToolCall("c1", "edit_file", {"path": "note.txt", "target": "versi=1", "replacement": "versi=2"})],
                prompt_tokens=80,
                completion_tokens=20,
                cost_usd=0.005,
            ),
            # Child step 2
            Response(content="note.txt sudah diperbarui ke versi=2.", prompt_tokens=90, completion_tokens=10, cost_usd=0.005),
            # Parent final
            Response(content="Selesai: sub-agent Updater memperbarui note.txt.", prompt_tokens=150, completion_tokens=20, cost_usd=0.01),
        ]
    )

    with open_runtime(spec, tmp_path) as rt:
        res = run(
            spec,
            "Koordinasikan pembaruan note.txt",
            provider=provider,
            registry=rt.registry,
            gate=rt.gate,
            mode_manager=rt.mode_manager,
            subagent_config=rt.subagent_config,
        )

    assert res.status == "completed"
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "versi=2\n"
    # Shared accounting: 120 + 150 + 100 + 100 + 170 = 640 tokens (no double-counting!)
    assert res.total_tokens == 640
    assert res.total_cost_usd == pytest.approx(0.04)
    # Child at depth=1 (provider.calls[2]) must NOT receive call_subagent tool
    child_tool_names = [t["function"]["name"] for t in provider.calls[2][1]]
    assert "call_subagent" not in child_tool_names
    assert any(e["type"] == "subagent_start" and e["mode"] == "editor" for e in res.trace)
    assert any(e["type"] == "subagent_end" and e["status"] == "completed" for e in res.trace)


def test_subagent_respects_parent_token_budget_cap(tmp_path: Path):
    spec = copy.deepcopy(EXAMPLE_SPEC)
    spec["default_mode"] = "orchestrator"
    spec["tools"] = ["list_dir", "call_subagent"]
    spec["subagents"] = {"enabled": True, "max_depth": 1, "max_calls": 3, "max_steps_per_call": 3}
    spec["permissions"] = {"default": "allow", "paths": ["."]}
    spec["limits"]["max_tokens_per_run"] = 200  # tight cap!
    validate_spec(spec)

    provider = ScriptedProvider(
        [
            Response(tool_calls=[ToolCall("p1", "call_subagent", {"task": "kerja", "mode": "plan"})], prompt_tokens=80, completion_tokens=20),
            # Child burns 150 tokens -> tree hits 250 > 200 -> both child and parent stop with max_tokens!
            Response(content="child ok", prompt_tokens=100, completion_tokens=50),
            Response(content="never reached"),
        ]
    )
    with open_runtime(spec, tmp_path) as rt:
        res = run(
            spec,
            "run",
            provider=provider,
            registry=rt.registry,
            gate=rt.gate,
            mode_manager=rt.mode_manager,
            subagent_config=rt.subagent_config,
        )
    assert res.status == "max_tokens"
    assert res.total_tokens == 250


# ---------- CLI & Example Spec ----------


def test_cli_init_orchestrator_skill_create_and_mode_list(tmp_path: Path):
    orch_file = tmp_path / "orch.yaml"
    assert cli_main(["init", str(orch_file), "--template", "orchestrator"]) == 0
    assert cli_main(["validate", str(orch_file)]) == 0
    assert cli_main(["validate", str(ROOT / "spec/orchestrator-example.yaml")]) == 0
    assert cli_main(["skill", "create", "sec-audit", "--description", "Audit keamanan", "--dir", str(tmp_path / "skills")]) == 0
    assert (tmp_path / "skills" / "sec-audit" / "SKILL.md").is_file()
    assert cli_main(["mode", "list", "--spec", str(orch_file)]) == 0


def test_mode_orkes_and_interactive_slash_commands(tmp_path: Path, monkeypatch, capsys):
    assert "orkes" in DEFAULT_MODES
    assert "plan" in DEFAULT_MODES
    assert "build" in DEFAULT_MODES

    # 1. Test init with --template orkes
    orkes_yaml = tmp_path / "orkes.yaml"
    assert cli_main(["init", str(orkes_yaml), "--template", "orkes"]) == 0
    assert orkes_yaml.is_file()

    # 2. Test mode list displays orkes, plan, and build
    capsys.readouterr()
    assert cli_main(["mode", "list", "--spec", str(orkes_yaml)]) == 0
    out = capsys.readouterr().out
    assert "orkes" in out
    assert "plan" in out
    assert "build" in out

    # 3. Test interactive console with slash commands:
    # Inputs:
    # - "/" -> shows all features
    # - "/mode plan" -> switches to plan
    # - "/tools" -> checks tools in plan (read-only)
    # - "/mode orkes" -> switches to orkes
    # - "/modes" -> lists modes
    # - "/status" -> shows status
    # - "tes pertanyaan" -> triggers LLM turn
    # - "/exit" -> exits session
    inputs = iter([
        "/",
        "/mode plan",
        "/tools",
        "/mode orkes",
        "/modes",
        "/status",
        "tes pertanyaan",
        "/exit",
    ])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))

    class MockProvider:
        def __init__(self):
            self.model = "mock-model"
        def complete(self, messages, tools, tool_choice="auto"):
            return Response(content="jawaban sukses dari agent")

    monkeypatch.setattr("hafs.cli.build_provider", lambda *args, **kwargs: MockProvider())

    assert cli_main(["chat", str(orkes_yaml), "--workspace", str(tmp_path)]) == 0
    captured = capsys.readouterr().out
    assert "FITUR & COMMANDS HAFS" in captured
    assert "Beralih ke 'plan'" in captured
    assert "Beralih ke 'orkes'" in captured
    assert "Daftar Mode" in captured
    assert "Status Harness" in captured
    assert "jawaban sukses dari agent" in captured
    assert "Sampai jumpa!" in captured


def test_live_slash_dropdown_state_and_shortcuts(tmp_path: Path, monkeypatch, capsys):
    from hafs.prompt_ui import PromptState, build_slash_options, render_frame

    with open_runtime(ORCH_SPEC, ROOT, enable_modes=True) as rt:
        st = PromptState(lambda t: build_slash_options(t, rt))

        # 1. Single '/' immediately opens dropdown with all features
        assert st.handle_key("CHAR", "/") is None
        assert st.menu_open
        cmds = [o.command for o in st.options]
        assert cmds[:4] == ["/plan", "/build", "/orkes", "/mode"]
        assert "/mcp" in cmds and "/skills" in cmds and "/subagent" in cmds

        frame = render_frame("hafs [build]> ", st, cols=90, rows=24)
        assert "/plan" in frame and "/orkes" in frame and "❯" in frame

        # 2. Typing 'or' filters live to /orkes
        st.handle_key("CHAR", "o")
        st.handle_key("CHAR", "r")
        assert st.options[0].command == "/orkes"
        assert st.handle_key("ENTER") == "/orkes"

        # 3. Expanding /mode shows all modes including custom 'reviewer'
        st2 = PromptState(lambda t: build_slash_options(t, rt))
        for ch in "/mode":
            st2.handle_key("CHAR", ch)
        # Enter on /mode expands to '/mode ' instead of submitting prematurely
        assert st2.handle_key("ENTER") is None
        assert st2.text == "/mode "
        sub_cmds = [o.command for o in st2.options]
        assert "/mode plan" in sub_cmds
        assert "/mode build" in sub_cmds
        assert "/mode orkes" in sub_cmds
        assert "/mode reviewer" in sub_cmds

        # 4. Expanding /skill load shows installed skill 'code-reviewer'
        st3 = PromptState(lambda t: build_slash_options(t, rt))
        for ch in "/skill load ":
            st3.handle_key("CHAR", ch)
        assert any(o.command == "/skill load code-reviewer" for o in st3.options)

        # 5. ESC closes dropdown without clearing text
        assert st3.menu_open
        st3.handle_key("ESC")
        assert not st3.menu_open

    # 6. Direct shortcuts (/plan, /build, /orkes) & /mcp, /skills work in chat even on basic spec
    inputs = iter(["/plan", "/build", "/orkes", "/skills", "/skill load code-reviewer", "/mcp", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))

    class MockProvider:
        model = "mock-model"
        def complete(self, messages, tools, tool_choice="auto"):
            return Response(content="ok")

    monkeypatch.setattr("hafs.cli.build_provider", lambda *args, **kwargs: MockProvider())
    assert cli_main(["chat", str(ROOT / "spec/orchestrator-example.yaml"), "--workspace", str(ROOT)]) == 0
    out = capsys.readouterr().out
    assert "Beralih ke 'plan'" in out
    assert "Beralih ke 'build'" in out
    assert "Beralih ke 'orkes'" in out
    assert "code-reviewer" in out
    assert "calc:" in out and "mcp__calc__add" in out


def test_live_slash_dropdown_real_pty():
    import os
    import pty
    import select
    import subprocess
    import time

    master_fd, slave_fd = pty.openpty()
    code = (
        "from hafs.prompt_ui import build_slash_options, read_interactive_line\n"
        "res = read_interactive_line('hafs [build]> ', get_options=build_slash_options)\n"
        "print('PICKED:' + res)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
    )
    os.close(slave_fd)

    def _read_some(timeout: float = 1.0) -> str:
        buf = bytearray()
        end = time.time() + timeout
        while time.time() < end:
            r, _, _ = select.select([master_fd], [], [], 0.05)
            if not r:
                if buf:
                    break
                continue
            try:
                chunk = os.read(master_fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
        return buf.decode("utf-8", errors="replace")

    try:
        _read_some(2.0)  # wait for initial prompt
        # Press ONLY '/' (no Enter, no Tab) -> live dropdown MUST appear immediately
        os.write(master_fd, b"/")
        live = _read_some(1.5)
        assert "/plan" in live and "/build" in live and "/orkes" in live and "❯" in live

        # Press Down, Down -> highlight /orkes -> press Enter
        os.write(master_fd, b"\x1b[B\x1b[B\r")
        picked = _read_some(1.5)
        assert "PICKED:/orkes" in picked
        assert proc.wait(timeout=3) == 0
    finally:
        os.close(master_fd)


def test_hafs_skill_and_builtin_mcp_server_end_to_end(tmp_path: Path):
    from hafs.mcp import StdioMCPClient
    from hafs.skills import parse_skill_markdown

    # 1. Root SKILL.md must be valid and parse cleanly
    root_skill = parse_skill_markdown(
        (ROOT / "SKILL.md").read_text(encoding="utf-8"),
        default_name="hafs-harness-builder",
        source="SKILL.md",
    )
    assert root_skill.name == "hafs-harness-builder"
    assert "hafs_init_harness" in root_skill.instructions

    # 2. Spawn `python -m hafs mcp-serve --workspace <tmp_path>` and call tools via MCP stdio
    client = StdioMCPClient(
        "hafs",
        [sys.executable, "-m", "hafs", "mcp-serve", "--workspace", str(tmp_path)],
        cwd=str(tmp_path),
    )
    try:
        tools = client.list_tools()
        names = {t["name"] for t in tools}
        assert {
            "hafs_init_harness",
            "hafs_validate_harness",
            "hafs_create_skill",
            "hafs_list_modes",
            "hafs_check_promotion",
            "hafs_replay_trace",
            "hafs_get_schema",
        }.issubset(names)

        # Create skill via MCP
        sk_res = json.loads(
            client.call_tool(
                "hafs_create_skill",
                {"name": "rust-review", "description": "Audit kode Rust", "dir": "skills"},
            )
        )
        assert (tmp_path / "skills" / "rust-review" / "SKILL.md").is_file()
        assert sk_res["name"] == "rust-review"

        # Init harness via MCP with custom mode + created skill
        init_res = json.loads(
            client.call_tool(
                "hafs_init_harness",
                {
                    "path": "agent-user.yaml",
                    "name": "agent-user",
                    "template": "orkes",
                    "skills": ["./skills"],
                },
            )
        )
        assert init_res["name"] == "agent-user"
        assert init_res["default_mode"] == "orkes"

        # Validate harness via MCP
        val_res = json.loads(client.call_tool("hafs_validate_harness", {"spec_path": "agent-user.yaml"}))
        assert val_res["valid"] is True
        assert val_res["skills_configured"] == 1
        assert "orkes" in val_res["modes"] and "plan" in val_res["modes"] and "build" in val_res["modes"]

        # List modes via MCP
        modes_res = json.loads(client.call_tool("hafs_list_modes", {"spec_path": "agent-user.yaml"}))
        m_names = {m["name"] for m in modes_res["modes"]}
        assert {"plan", "build", "orkes", "reviewer"}.issubset(m_names)

        # Promotion check fails cleanly before dev run
        pro_res = json.loads(client.call_tool("hafs_check_promotion", {"spec_path": "agent-user.yaml"}))
        assert pro_res["passed"] is False

        # Schema retrieval works
        schema_res = json.loads(client.call_tool("hafs_get_schema", {}))
        assert "properties" in schema_res and "mcp_servers" in schema_res["properties"]
    finally:
        client.close()



