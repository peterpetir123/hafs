"""Multi-tenant terminal platform HTTP API (Fase 5)."""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

from .engine import run
from .promotion import check_promotion
from .providers import OpenAICompatProvider
from .runtime import open_runtime
from .spec import SpecError
from .store import PlatformStore
from .trace import RecordingProvider, default_trace_path, save_run

PROVIDER_DEFAULT_URLS = {
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "openrouter": "https://openrouter.ai/api/v1",
}


@dataclass(frozen=True)
class ServerConfig:
    data_dir: Path
    qwen_url: str = "http://127.0.0.1:8080/v1"
    host: str = "127.0.0.1"
    port: int = 9000
    max_tokens_default: int = 768
    allow_stdio_mcp: bool = False


class PlatformServer:
    """Multi-tenant HTTP API for terminal clients (Auth + Vault + Promotion Gate + Sandbox)."""

    def __init__(self, store: PlatformStore, config: ServerConfig) -> None:
        self.store = store
        self.config = config
        self._server: ThreadingHTTPServer | None = None

    def _tenant_workspace(self, tenant_id: str) -> Path:
        ws = (self.config.data_dir / "workspaces" / tenant_id).resolve()
        ws.mkdir(parents=True, exist_ok=True)
        return ws

    def _build_provider(self, tenant_id: str, spec: dict[str, Any], profile: str, max_tokens: int) -> OpenAICompatProvider:
        cfg = spec["models"][profile]
        pname = cfg["provider"]
        if cfg.get("base_url"):
            base_url = cfg["base_url"]
        elif pname == "hafs-qwen":
            base_url = self.config.qwen_url
        elif pname in PROVIDER_DEFAULT_URLS:
            base_url = PROVIDER_DEFAULT_URLS[pname]
        else:
            raise ValueError(f"provider '{pname}' membutuhkan base_url")

        api_key = "x"
        if cfg.get("key_ref"):
            secret_name = cfg["key_ref"].removeprefix("secret://")
            api_key = self.store.get_secret(tenant_id, secret_name)
        model_id = cfg.get("id") or "local-qwen"
        return OpenAICompatProvider(base_url, model=model_id, api_key=api_key, max_tokens=max_tokens)

    def _make_handler(self):
        srv = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                pass

            def _send(self, code: int, payload: Any) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("body must be a JSON object")
                return data

            def _auth(self) -> str | None:
                auth = self.headers.get("Authorization") or ""
                if not auth.startswith("Bearer "):
                    self._send(401, {"error": "missing Bearer token"})
                    return None
                tenant = srv.store.authenticate(auth[7:].strip())
                if not tenant:
                    self._send(401, {"error": "invalid token"})
                    return None
                return tenant

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/health":
                    self._send(200, {"status": "ok"})
                    return
                tenant = self._auth()
                if not tenant:
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/api/harnesses":
                    if qs.get("public") == ["1"]:
                        self._send(200, {"harnesses": srv.store.list_public_harnesses()})
                    else:
                        self._send(200, {"harnesses": srv.store.list_harnesses(tenant)})
                    return
                if parsed.path == "/api/secrets":
                    self._send(200, {"secrets": srv.store.list_secrets(tenant)})
                    return
                if parsed.path == "/api/runs":
                    hname = qs.get("harness", [None])[0]
                    self._send(200, {"runs": srv.store.list_runs(tenant, harness_name=hname)})
                    return
                self._send(404, {"error": "not found"})

            def do_DELETE(self) -> None:
                tenant = self._auth()
                if not tenant:
                    return
                if self.path.startswith("/api/secrets/"):
                    name = self.path.removeprefix("/api/secrets/").strip("/")
                    deleted = srv.store.delete_secret(tenant, name)
                    self._send(200 if deleted else 404, {"deleted": deleted})
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self) -> None:
                tenant = self._auth()
                if not tenant:
                    return
                try:
                    body = self._read_json()
                except Exception as exc:
                    self._send(400, {"error": str(exc)})
                    return

                try:
                    if self.path == "/api/harnesses":
                        spec = body.get("spec")
                        if isinstance(spec, str):
                            spec = yaml.safe_load(spec)
                        rec = srv.store.push_harness(tenant, spec, public=bool(body.get("public", False)))
                        self._send(201, rec)
                        return

                    if self.path == "/api/harnesses/fork":
                        rec = srv.store.fork_harness(
                            str(body["src_tenant"]),
                            str(body["src_name"]),
                            tenant,
                            dst_name=body.get("dst_name"),
                            src_version=body.get("src_version"),
                        )
                        self._send(201, rec)
                        return

                    if self.path == "/api/secrets":
                        srv.store.set_secret(tenant, str(body["name"]), str(body["value"]))
                        self._send(201, {"name": str(body["name"]), "stored": True})
                        return

                    if self.path == "/api/runs":
                        hname = str(body["harness"])
                        profile = str(body.get("profile", "dev"))
                        if profile not in ("dev", "prod"):
                            self._send(400, {"error": "profile must be 'dev' or 'prod'"})
                            return
                        prompt = str(body["prompt"])
                        hrec = srv.store.get_harness(tenant, hname, version=body.get("version"))
                        spec = hrec["spec"]
                        ws = srv._tenant_workspace(tenant)

                        if profile == "prod":
                            chk = check_promotion(spec, workspace=ws)
                            if not chk.passed:
                                self._send(403, {"error": "blocked by promotion gate", "reasons": chk.reasons})
                                return

                        max_toks = int(body.get("max_tokens") or srv.config.max_tokens_default)
                        inner = srv._build_provider(tenant, spec, profile, max_toks)
                        recorder = RecordingProvider(inner)
                        with open_runtime(
                            spec,
                            ws,
                            mode=body.get("mode"),
                            extra_modes=body.get("define_modes"),
                            allow_stdio_mcp=srv.config.allow_stdio_mcp,
                            resolve_secret=lambda ref: srv.store.get_secret(tenant, ref.removeprefix("secret://")),
                        ) as rt:
                            res = run(
                                spec,
                                prompt,
                                provider=recorder,
                                registry=rt.registry,
                                gate=rt.gate,
                                mode_manager=rt.mode_manager,
                                skill_registry=rt.skill_registry,
                                subagent_config=rt.subagent_config,
                            )
                        tpath = default_trace_path(ws, spec["name"], profile)
                        save_run(tpath, spec=spec, profile=profile, prompt=prompt, result=res, llm_responses=recorder.responses)
                        run_id = srv.store.record_run(
                            tenant,
                            spec["name"],
                            hrec["version"],
                            profile,
                            status=res.status,
                            steps=res.steps,
                            total_tokens=res.total_tokens,
                            total_cost_usd=res.total_cost_usd,
                            trace_path=tpath,
                        )
                        self._send(
                            200,
                            {
                                "run_id": run_id,
                                "status": res.status,
                                "stop_reason": res.stop_reason,
                                "steps": res.steps,
                                "total_tokens": res.total_tokens,
                                "final_text": res.final_text,
                                "trace_path": str(tpath),
                            },
                        )
                        return

                    self._send(404, {"error": "not found"})
                except (SpecError, ValueError, KeyError) as exc:
                    self._send(400, {"error": str(exc)})
                except PermissionError as exc:
                    self._send(403, {"error": str(exc)})
                except FileNotFoundError as exc:
                    self._send(404, {"error": str(exc)})

        return Handler

    def start(self) -> tuple[str, int]:
        self._server = ThreadingHTTPServer((self.config.host, self.config.port), self._make_handler())
        host, port = self._server.server_address
        return str(host), int(port)

    def serve_forever(self) -> None:
        if self._server is None:
            self.start()
        assert self._server is not None
        self._server.serve_forever()

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
