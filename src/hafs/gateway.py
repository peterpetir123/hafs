"""Inference queue gateway for local Qwen (concurrency cap, queue, per-tenant quota & metering)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass(frozen=True)
class GatewayConfig:
    upstream_url: str = "http://127.0.0.1:8000/v1"
    host: str = "127.0.0.1"
    port: int = 8080
    max_concurrency: int = 1
    max_queue: int = 8
    max_requests_per_min: int = 30
    max_tokens_per_day: int = 100_000
    max_tokens_cap: int = 1024
    upstream_timeout_s: float = 180.0


class TenantLimiter:
    """Thread-safe per-tenant RPM rate limiter and daily token quota meter."""

    # ponytail: in-memory dict; upgrade to Redis/SQLite when running multiple gateway replicas.
    def __init__(self, max_requests_per_min: int, max_tokens_per_day: int) -> None:
        self.max_requests_per_min = max_requests_per_min
        self.max_tokens_per_day = max_tokens_per_day
        self._lock = threading.Lock()
        self._req_times: dict[str, deque[float]] = {}
        self._daily_tokens: dict[tuple[str, str], int] = {}
        self._total_requests: dict[str, int] = {}

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def admit(self, tenant: str) -> tuple[bool, str | None]:
        now = time.monotonic()
        today = self._today()
        with self._lock:
            q = self._req_times.setdefault(tenant, deque())
            while q and now - q[0] >= 60.0:
                q.popleft()
            if len(q) >= self.max_requests_per_min:
                return False, f"rate limit exceeded ({self.max_requests_per_min} req/min)"
            used = self._daily_tokens.get((tenant, today), 0)
            if used >= self.max_tokens_per_day:
                return False, f"daily token quota exceeded ({used}/{self.max_tokens_per_day})"
            q.append(now)
            self._total_requests[tenant] = self._total_requests.get(tenant, 0) + 1
            return True, None

    def record_tokens(self, tenant: str, tokens: int) -> None:
        if tokens <= 0:
            return
        key = (tenant, self._today())
        with self._lock:
            self._daily_tokens[key] = self._daily_tokens.get(key, 0) + tokens

    def snapshot(self) -> dict[str, dict[str, int]]:
        today = self._today()
        with self._lock:
            tenants = set(self._total_requests) | {t for t, d in self._daily_tokens if d == today}
            return {
                t: {
                    "requests_total": self._total_requests.get(t, 0),
                    "tokens_today": self._daily_tokens.get((t, today), 0),
                }
                for t in sorted(tenants)
            }


def _extract_tenant(headers) -> str:
    explicit = headers.get("X-Tenant-Id")
    if explicit:
        return explicit.strip()[:64]
    auth = headers.get("Authorization") or ""
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
        if token and token != "x":
            # Hash bearer token so raw credentials never appear in /stats.
            return "key_" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
    return "default"


class QwenGateway:
    """OpenAI-compatible reverse proxy enforcing concurrency, queue depth, and tenant quotas."""

    def __init__(self, config: GatewayConfig | None = None) -> None:
        self.config = config or GatewayConfig()
        self.upstream = self.config.upstream_url.rstrip("/")
        self.limiter = TenantLimiter(self.config.max_requests_per_min, self.config.max_tokens_per_day)
        self._sem = threading.BoundedSemaphore(self.config.max_concurrency)
        self._state_lock = threading.Lock()
        self._active = 0
        self._queued = 0
        self._rejected = 0
        self._server: ThreadingHTTPServer | None = None

    def stats(self) -> dict[str, Any]:
        with self._state_lock:
            active, queued, rejected = self._active, self._queued, self._rejected
        return {
            "upstream": self.upstream,
            "max_concurrency": self.config.max_concurrency,
            "max_queue": self.config.max_queue,
            "active": active,
            "queued": queued,
            "rejected": rejected,
            "tenants": self.limiter.snapshot(),
        }

    def _make_handler(self):
        gw = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                pass

            def _send_json(self, code: int, payload: Any) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path == "/stats":
                    self._send_json(200, gw.stats())
                    return
                if self.path == "/health":
                    try:
                        with urllib.request.urlopen(f"{gw.upstream}/models", timeout=5) as r:
                            ok = r.status == 200
                    except Exception as exc:
                        self._send_json(503, {"status": "degraded", "upstream_error": str(exc)})
                        return
                    self._send_json(200 if ok else 503, {"status": "ok" if ok else "degraded", **gw.stats()})
                    return
                if self.path == "/v1/models":
                    try:
                        with urllib.request.urlopen(f"{gw.upstream}/models", timeout=10) as r:
                            raw = r.read()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                    except Exception as exc:
                        self._send_json(502, {"error": f"upstream /models failed: {exc}"})
                    return
                self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:
                if self.path != "/v1/chat/completions":
                    self._send_json(404, {"error": "not found"})
                    return

                tenant = _extract_tenant(self.headers)
                allowed, reason = gw.limiter.admit(tenant)
                if not allowed:
                    with gw._state_lock:
                        gw._rejected += 1
                    self._send_json(429, {"error": reason, "tenant": tenant})
                    return

                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length))
                    if not isinstance(body, dict):
                        raise ValueError("request body must be a JSON object")
                except Exception as exc:
                    self._send_json(400, {"error": f"invalid JSON: {exc}"})
                    return

                # Reject immediately when queue is saturated instead of piling up threads.
                with gw._state_lock:
                    if gw._active + gw._queued >= gw.config.max_concurrency + gw.config.max_queue:
                        gw._rejected += 1
                        self._send_json(429, {"error": "inference queue full; retry later"})
                        return
                    gw._queued += 1

                # Clamp max_tokens so a single dev request cannot monopolize CPU/GPU.
                req_max = body.get("max_tokens")
                if req_max is None or int(req_max) > gw.config.max_tokens_cap:
                    body["max_tokens"] = gw.config.max_tokens_cap

                acquired = False
                try:
                    gw._sem.acquire()
                    acquired = True
                    with gw._state_lock:
                        gw._queued -= 1
                        gw._active += 1

                    req = urllib.request.Request(
                        f"{gw.upstream}/chat/completions",
                        data=json.dumps(body).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=gw.config.upstream_timeout_s) as r:
                            raw = r.read()
                            status = r.status
                    except urllib.error.HTTPError as exc:
                        raw = exc.read()
                        status = exc.code
                    except Exception as exc:
                        self._send_json(502, {"error": f"upstream error: {exc}"})
                        return

                    try:
                        parsed = json.loads(raw)
                        usage = parsed.get("usage") or {}
                        toks = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
                        gw.limiter.record_tokens(tenant, toks)
                    except Exception:
                        pass

                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                finally:
                    with gw._state_lock:
                        if acquired:
                            gw._active -= 1
                        else:
                            gw._queued -= 1
                    if acquired:
                        gw._sem.release()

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
