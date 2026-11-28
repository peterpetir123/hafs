import copy
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hafs import (
    BubblewrapSandbox,
    GatewayConfig,
    PermissionGate,
    QwenGateway,
    Response,
    SandboxConfig,
    ScriptedProvider,
    ToolCall,
    build_builtin_registry,
    load_spec,
    run,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_SPEC = load_spec(ROOT / "spec/example.yaml")


# ---------- Sandbox tests ----------


def test_bash_tool_refuses_to_register_without_sandbox(tmp_path: Path):
    gate = PermissionGate(tmp_path, default="allow")
    with pytest.raises(ValueError, match="requires a Sandbox"):
        build_builtin_registry(gate, ["bash"])


def test_sandbox_isolates_fs_env_and_localhost_network(tmp_path: Path, tmp_path_factory, monkeypatch):
    # Create an outside secret file and host secret env var
    outside = tmp_path_factory.mktemp("outside")
    outside_secret = outside / "host_secret.txt"
    outside_secret.write_text("TOP_SECRET_HOST", encoding="utf-8")
    monkeypatch.setenv("HAFS_SECRET_LEAK_TEST", "sk-never-enter-sandbox")

    # Open a real listening socket on host 127.0.0.1 (simulates llama-server on host)
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(1)
    host_port = srv_sock.getsockname()[1]

    (tmp_path / "hello.txt").write_text("inside-workspace", encoding="utf-8")
    sb = BubblewrapSandbox(SandboxConfig(timeout_s=5.0, memory_mb=256))
    try:
        # 1. Can read workspace file
        r_ok = sb.run("cat hello.txt", tmp_path)
        assert r_ok.exit_code == 0
        assert "inside-workspace" in r_ok.output

        # 2. Cannot see outside file, /home, /etc/passwd, or host secret env var
        r_fs = sb.run(f"cat {outside_secret} 2>&1; ls /home 2>&1; cat /etc/passwd 2>&1; env", tmp_path)
        assert "TOP_SECRET_HOST" not in r_fs.output
        assert "sk-never-enter-sandbox" not in r_fs.output
        assert "root:x:0:0" not in r_fs.output

        # 3. Cannot connect to host localhost port (network namespace isolated)
        r_net = sb.run(
            f'python3 -c "import socket; s=socket.socket(); s.settimeout(1); s.connect((\'127.0.0.1\', {host_port}))"',
            tmp_path,
        )
        assert r_net.exit_code != 0
    finally:
        srv_sock.close()


def test_sandbox_enforces_ro_memory_timeout_and_output_cap(tmp_path: Path):
    # Read-only workspace rejects writes
    sb_ro = BubblewrapSandbox(SandboxConfig(timeout_s=5.0, read_only_workspace=True))
    r_ro = sb_ro.run("touch evil.txt", tmp_path)
    assert r_ro.exit_code != 0
    assert not (tmp_path / "evil.txt").exists()

    # Memory cap (256 MB) kills 350 MB allocation
    sb_mem = BubblewrapSandbox(SandboxConfig(timeout_s=5.0, memory_mb=256))
    r_mem = sb_mem.run('python3 -c "bytearray(350 * 1024 * 1024)"', tmp_path)
    assert r_mem.exit_code != 0
    assert "MemoryError" in r_mem.output

    # Timeout kills process tree cleanly
    sb_to = BubblewrapSandbox(SandboxConfig(timeout_s=0.6))
    t0 = time.perf_counter()
    r_to = sb_to.run("sleep 30 & sleep 30 & wait", tmp_path)
    assert r_to.timed_out is True
    assert time.perf_counter() - t0 < 3.0

    # Output cap truncates large output safely
    sb_out = BubblewrapSandbox(SandboxConfig(timeout_s=5.0, max_output_bytes=512))
    r_out = sb_out.run('python3 -c "print(\'A\' * 20000)"', tmp_path)
    assert r_out.exit_code == 0
    assert r_out.truncated is True
    assert "truncated at 512 bytes" in r_out.output


def test_engine_runs_sandboxed_bash_and_blocks_cwd_escape(tmp_path: Path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "x.txt").write_text("42", encoding="utf-8")

    spec = copy.deepcopy(EXAMPLE_SPEC)
    spec["tools"] = ["bash"]
    spec["permissions"] = {"default": "deny", "rules": {"bash": "allow"}, "paths": ["./src"]}

    gate = PermissionGate.from_spec(spec, tmp_path)
    sb = BubblewrapSandbox(SandboxConfig(timeout_s=5.0))
    reg = build_builtin_registry(gate, spec["tools"], sandbox=sb)

    provider = ScriptedProvider(
        [
            # Attempt cwd outside permissions.paths -> blocked by PermissionGate
            Response(tool_calls=[ToolCall("c1", "bash", {"command": "ls", "cwd": "."})]),
            # Valid cwd inside ./src -> executes in bwrap
            Response(tool_calls=[ToolCall("c2", "bash", {"command": "cat x.txt", "cwd": "src"})]),
            Response(content="Isi x.txt adalah 42."),
        ]
    )
    res = run(spec, "cek x.txt", provider=provider, registry=reg, gate=gate)
    assert res.status == "completed"
    tool_events = [e for e in res.trace if e["type"] == "tool"]
    assert tool_events[0]["error_kind"] == "permission_denied"
    assert tool_events[1]["ok"] is True


def test_sandbox_runs_polyglot_toolchains(tmp_path: Path):
    sb = BubblewrapSandbox()
    (tmp_path / "a.c").write_text('#include <stdio.h>\nint main(){printf("5\\n");return 0;}\n', encoding="utf-8")
    (tmp_path / "main.go").write_text('package main\nimport "fmt"\nfunc main(){fmt.Println(5)}\n', encoding="utf-8")
    for cmd in [
        'python3 -c "print(2+3)"',
        'node -e "console.log(2+3)"',
        "gcc -O0 -o /tmp/a a.c && /tmp/a",
        "go run main.go",
        'php -r "echo 2+3;"',
    ]:
        res = sb.run(cmd, tmp_path)
        assert res.exit_code == 0, f"{cmd} failed: {res.output}"
        assert "5" in res.output


# ---------- Gateway tests ----------


def _http_json(url: str, *, payload=None, headers=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


@pytest.fixture
def slow_upstream():
    state = {"in_flight": 0, "max_in_flight": 0, "seen_max_tokens": [], "delay": 0.15}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            out = json.dumps({"data": [{"id": "qwen-local"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                state["in_flight"] += 1
                state["max_in_flight"] = max(state["max_in_flight"], state["in_flight"])
                state["seen_max_tokens"].append(body.get("max_tokens"))
            try:
                time.sleep(state["delay"])
                out = json.dumps(
                    {
                        "choices": [{"message": {"content": "ok"}}],
                        "usage": {"prompt_tokens": 30, "completion_tokens": 20},
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
            finally:
                with lock:
                    state["in_flight"] -= 1

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}/v1", state
    finally:
        srv.shutdown()
        srv.server_close()


def test_gateway_concurrency_queue_cap_and_max_tokens_clamp(slow_upstream):
    upstream_url, up_state = slow_upstream
    gw = QwenGateway(
        GatewayConfig(
            upstream_url=upstream_url,
            port=0,
            max_concurrency=1,
            max_queue=1,
            max_tokens_cap=256,
        )
    )
    host, port = gw.start()
    t = threading.Thread(target=gw.serve_forever, daemon=True)
    t.start()
    base = f"http://{host}:{port}"
    try:
        code, health = _http_json(f"{base}/health")
        assert code == 200 and health["status"] == "ok"

        # 3 simultaneous requests with max_concurrency=1, max_queue=1 -> 2 succeed serially, 1 gets 429
        def call_one(i):
            return _http_json(
                f"{base}/v1/chat/completions",
                payload={"model": "qwen", "messages": [{"role": "user", "content": f"hi {i}"}], "max_tokens": 9999},
                headers={"X-Tenant-Id": f"user-{i}"},
            )

        with ThreadPoolExecutor(3) as ex:
            results = list(ex.map(call_one, range(3)))

        codes = sorted(r[0] for r in results)
        assert codes == [200, 200, 429]
        assert up_state["max_in_flight"] == 1
        assert up_state["seen_max_tokens"] == [256, 256]
    finally:
        gw.close()


def test_gateway_per_tenant_quota_isolation_and_bearer_hashing(slow_upstream):
    upstream_url, up_state = slow_upstream
    up_state["delay"] = 0.01
    gw = QwenGateway(
        GatewayConfig(
            upstream_url=upstream_url,
            port=0,
            max_concurrency=2,
            max_requests_per_min=10,
            max_tokens_per_day=50,  # each response uses 50 tokens -> 2nd request for same tenant hits 429
        )
    )
    host, port = gw.start()
    t = threading.Thread(target=gw.serve_forever, daemon=True)
    t.start()
    base = f"http://{host}:{port}"
    secret_bearer = "sk-tenant-secret-do-not-expose"
    try:
        payload = {"model": "qwen", "messages": [{"role": "user", "content": "hi"}]}
        # Tenant A: 1st request passes (uses 50 tokens), 2nd rejected with 429
        c1, _ = _http_json(f"{base}/v1/chat/completions", payload=payload, headers={"Authorization": f"Bearer {secret_bearer}"})
        c2, err2 = _http_json(f"{base}/v1/chat/completions", payload=payload, headers={"Authorization": f"Bearer {secret_bearer}"})
        assert c1 == 200
        assert c2 == 429 and "quota" in err2["error"]

        # Tenant B is unaffected by Tenant A's quota
        c3, _ = _http_json(f"{base}/v1/chat/completions", payload=payload, headers={"X-Tenant-Id": "tenant-b"})
        assert c3 == 200

        # /stats never exposes raw bearer token
        _, stats = _http_json(f"{base}/stats")
        assert secret_bearer not in json.dumps(stats)
        assert stats["tenants"]["tenant-b"]["tokens_today"] == 50
    finally:
        gw.close()
