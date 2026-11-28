import copy
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hafs import (
    PlatformServer,
    PlatformStore,
    RecordingProvider,
    Response,
    ScriptedProvider,
    SecretVault,
    ServerConfig,
    ToolCall,
    check_promotion,
    compare_evals,
    load_eval_report,
    load_eval_suite,
    load_spec,
    run_eval,
    save_eval_report,
    save_run,
)
from hafs.cli import main as cli_main

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_SPEC = load_spec(ROOT / "spec/example.yaml")


def _api(url: str, *, method: str = "GET", token: str | None = None, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


# ---------- Fase 4: Eval & Compare ----------


def test_eval_suite_compare_and_promotion_with_eval(tmp_path: Path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "mod.py").write_text("def check_promotion(): pass\n", encoding="utf-8")

    suite_file = tmp_path / "suite.yaml"
    suite_file.write_text(
        """name: mini-eval
cases:
  - id: c-list
    prompt: "list src"
    expect_tools: [list_dir]
    expect_contains: [mod.py]
    max_steps: 3
  - id: c-grep
    prompt: "grep check_promotion"
    expect_tools: [grep]
    expect_contains: [mod.py]
    max_steps: 3
""",
        encoding="utf-8",
    )
    suite = load_eval_suite(suite_file)
    spec = copy.deepcopy(EXAMPLE_SPEC)

    # Dev passes 2/2
    dev_provider = ScriptedProvider(
        [
            Response(tool_calls=[ToolCall("1", "list_dir", {"path": "src"})], prompt_tokens=50, completion_tokens=10),
            Response(content="Ada mod.py di src.", prompt_tokens=60, completion_tokens=10),
            Response(tool_calls=[ToolCall("2", "grep", {"pattern": "check_promotion", "dir": "src"})], prompt_tokens=50, completion_tokens=10),
            Response(content="Ditemukan di src/mod.py.", prompt_tokens=60, completion_tokens=10),
        ]
    )
    dev_rep = run_eval(spec, suite, provider=dev_provider, workspace=tmp_path, profile="dev", model_name="qwen")
    assert dev_rep.passed == 2 and dev_rep.total == 2 and dev_rep.pass_rate == 1.0
    dev_path = save_eval_report(tmp_path / "dev-eval.json", dev_rep)
    assert load_eval_report(dev_path).passed == 2

    # Prod passes 1/2 (c-grep fails expect_contains) -> transfer gap warning!
    prod_provider = ScriptedProvider(
        [
            Response(tool_calls=[ToolCall("1", "list_dir", {"path": "src"})], prompt_tokens=40, completion_tokens=10),
            Response(content="mod.py", prompt_tokens=50, completion_tokens=10),
            Response(tool_calls=[ToolCall("2", "grep", {"pattern": "check_promotion", "dir": "src"})], prompt_tokens=40, completion_tokens=10),
            Response(content="Tidak yakin.", prompt_tokens=50, completion_tokens=10),
        ]
    )
    prod_rep = run_eval(spec, suite, provider=prod_provider, workspace=tmp_path, profile="prod", model_name="prod-x")
    assert prod_rep.passed == 1 and prod_rep.total == 2

    diff = compare_evals(dev_rep, prod_rep)
    assert diff["dev_only_pass"] == ["c-grep"]
    assert any("transfer gap" in w for w in diff["warnings"])

    # Promotion gate with eval_path: passes with 100% dev eval, fails with partial eval
    rec = RecordingProvider(ScriptedProvider([Response(content="ok", prompt_tokens=10, completion_tokens=5)]))
    from hafs import PermissionGate, build_builtin_registry, run

    gate = PermissionGate.from_spec(spec, tmp_path)
    res = run(spec, "hi", provider=rec, registry=build_builtin_registry(gate, spec["tools"]), gate=gate)
    tpath = tmp_path / ".hafs/runs/my-reviewer/20261125T000000Z-dev.jsonl"
    save_run(tpath, spec=spec, profile="dev", prompt="hi", result=res, llm_responses=rec.responses)

    assert check_promotion(spec, workspace=tmp_path, eval_path=dev_path).passed is True
    # Tamper dev eval to 1/2 -> promotion gate must fail
    bad_eval = save_eval_report(tmp_path / "bad-eval.json", copy.deepcopy(dev_rep))
    bad_data = json.loads(bad_eval.read_text())
    bad_data["passed"] = 1
    bad_data["pass_rate"] = 0.5
    bad_eval.write_text(json.dumps(bad_data))
    chk_bad = check_promotion(spec, workspace=tmp_path, eval_path=bad_eval)
    assert not chk_bad.passed and any("100%" in r for r in chk_bad.reasons)


# ---------- Fase 5: Vault, Multi-Tenant Store & Server ----------


def test_vault_encrypt_tamper_and_cross_tenant_binding():
    vault = SecretVault("master-key-for-unit-test-123456")
    plaintext = "sk-live-very-secret-key"
    blob = vault.encrypt("tenant-a", "OPENAI_KEY", plaintext)
    assert plaintext not in blob
    assert vault.decrypt("tenant-a", "OPENAI_KEY", blob) == plaintext

    # Cross-tenant decrypt MUST fail
    with pytest.raises(PermissionError):
        vault.decrypt("tenant-b", "OPENAI_KEY", blob)

    # Tampered blob MUST fail
    tampered = blob[:-4] + ("AAAA" if not blob.endswith("AAAA") else "BBBB")
    with pytest.raises((PermissionError, ValueError)):
        vault.decrypt("tenant-a", "OPENAI_KEY", tampered)


def test_store_isolation_versioning_and_public_fork(tmp_path: Path):
    db = tmp_path / ".hafs" / "platform.db"
    store = PlatformStore(db, master_key="test-master-key-0123456789abcdef")
    tok_a = store.create_tenant("alice")
    tok_b = store.create_tenant("bob")
    assert store.authenticate(tok_a) == "alice"
    assert store.authenticate(tok_b) == "bob"
    assert store.authenticate("wrong-token") is None

    # Secret isolation + encrypted on disk
    secret_val = "sk-alice-private-key-999"
    store.set_secret("alice", "k1", secret_val)
    assert store.get_secret("alice", "k1") == secret_val
    assert store.list_secrets("bob") == []
    with pytest.raises(KeyError):
        store.get_secret("bob", "k1")
    assert secret_val.encode() not in db.read_bytes()

    # Versioning + private fork blocked + public fork allowed
    s1 = copy.deepcopy(EXAMPLE_SPEC)
    r1 = store.push_harness("alice", s1, public=False)
    assert r1["version"] == 1
    with pytest.raises(PermissionError):
        store.fork_harness("alice", "my-reviewer", "bob")

    s2 = copy.deepcopy(EXAMPLE_SPEC)
    s2["system_prompt"] = "Versi 2 publik."
    r2 = store.push_harness("alice", s2, public=True)
    assert r2["version"] == 2
    assert len(store.list_public_harnesses()) == 1

    forked = store.fork_harness("alice", "my-reviewer", "bob", dst_name="bob-reviewer")
    assert forked["tenant_id"] == "bob" and forked["name"] == "bob-reviewer" and forked["version"] == 1
    assert store.get_harness("bob", "bob-reviewer")["spec"]["system_prompt"] == "Versi 2 publik."


def test_platform_server_end_to_end_multi_tenant(tmp_path: Path):
    # Upstream OpenAI stub capturing auth header
    up_state = {"auths": []}

    class UpHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            up_state["auths"].append(self.headers.get("Authorization"))
            out = json.dumps(
                {
                    "choices": [{"message": {"content": "Halo dari model."}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    up_srv = ThreadingHTTPServer(("127.0.0.1", 0), UpHandler)
    up_url = f"http://127.0.0.1:{up_srv.server_address[1]}/v1"
    threading.Thread(target=up_srv.serve_forever, daemon=True).start()

    store = PlatformStore(tmp_path / ".hafs/platform.db", master_key="server-test-master-key-0123456789")
    tok_a = store.create_tenant("alice")
    tok_b = store.create_tenant("bob")

    psrv = PlatformServer(store, ServerConfig(data_dir=tmp_path / ".hafs", qwen_url=up_url, port=0))
    host, port = psrv.start()
    threading.Thread(target=psrv.serve_forever, daemon=True).start()
    base = f"http://{host}:{port}"

    try:
        # Unauthenticated blocked
        c, _ = _api(f"{base}/api/harnesses")
        assert c == 401

        # Alice stores secret & pushes harness
        secret_key = "sk-alice-prod-secret-xyz"
        c, _ = _api(f"{base}/api/secrets", method="POST", token=tok_a, payload={"name": "k1", "value": secret_key})
        assert c == 201

        spec = copy.deepcopy(EXAMPLE_SPEC)
        spec["models"]["prod"] = {"provider": "openai", "id": "prod-1", "base_url": up_url, "key_ref": "secret://k1"}
        c, pushed = _api(f"{base}/api/harnesses", method="POST", token=tok_a, payload={"spec": spec})
        assert c == 201 and pushed["version"] == 1

        # Alice tries prod BEFORE dev -> 403 Promotion Gate!
        c, err = _api(
            f"{base}/api/runs",
            method="POST",
            token=tok_a,
            payload={"harness": "my-reviewer", "profile": "prod", "prompt": "halo"},
        )
        assert c == 403 and "promotion gate" in err["error"]

        # Alice runs dev -> 200
        c, dev_res = _api(
            f"{base}/api/runs",
            method="POST",
            token=tok_a,
            payload={"harness": "my-reviewer", "profile": "dev", "prompt": "halo"},
        )
        assert c == 200 and dev_res["status"] == "completed"

        # Alice runs prod -> 200, upstream receives decrypted secret, trace never leaks it
        c, prod_res = _api(
            f"{base}/api/runs",
            method="POST",
            token=tok_a,
            payload={"harness": "my-reviewer", "profile": "prod", "prompt": "halo"},
        )
        assert c == 200 and prod_res["status"] == "completed"
        assert f"Bearer {secret_key}" in up_state["auths"]
        assert secret_key not in Path(prod_res["trace_path"]).read_text(encoding="utf-8")

        # Bob sees ZERO of Alice's harnesses, secrets, or runs
        _, b_h = _api(f"{base}/api/harnesses", token=tok_b)
        _, b_s = _api(f"{base}/api/secrets", token=tok_b)
        _, b_r = _api(f"{base}/api/runs", token=tok_b)
        assert b_h["harnesses"] == []
        assert b_s["secrets"] == []
        assert b_r["runs"] == []
    finally:
        psrv.close()
        up_srv.shutdown()
        up_srv.server_close()


def test_cli_platform_commands(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HAFS_MASTER_KEY", "cli-test-master-key-0123456789ab")
    monkeypatch.setenv("MY_BYOK", "sk-cli-secret-123")
    d = str(tmp_path)
    assert cli_main(["tenant", "alice", "--data-dir", d]) == 0
    assert cli_main(["tenant", "bob", "--data-dir", d]) == 0
    assert cli_main(["secret", "set", "--tenant", "alice", "k1", "--from-env", "MY_BYOK", "--data-dir", d]) == 0
    assert cli_main(["secret", "list", "--tenant", "alice", "--data-dir", d]) == 0
    assert cli_main(["push", str(ROOT / "spec/example.yaml"), "--tenant", "alice", "--public", "--data-dir", d]) == 0
    assert cli_main(["list", "--public", "--data-dir", d]) == 0
    assert cli_main(["fork", "alice/my-reviewer", "--tenant", "bob", "--as", "bob-copy", "--data-dir", d]) == 0
    assert cli_main(["secret", "delete", "--tenant", "alice", "k1", "--data-dir", d]) == 0
