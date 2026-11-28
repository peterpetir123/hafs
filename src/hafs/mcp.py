"""Stdlib-only MCP (Model Context Protocol) JSON-RPC 2.0 client (stdio + HTTP)."""

from __future__ import annotations

import json
import os
import re
import select
import subprocess
import time
import urllib.request
from typing import Any, Callable

from .tools import Tool, ToolRegistry

_SAFE_TOOL_RE = re.compile(r"[^a-zA-Z0-9_-]")


def _sanitize_tool_part(text: str) -> str:
    return _SAFE_TOOL_RE.sub("_", text)


def _format_mcp_result(result: dict[str, Any]) -> str:
    content = result.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text" and "text" in item:
                    parts.append(str(item["text"]))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            else:
                parts.append(str(item))
        text = "\n".join(parts)
    elif content is not None:
        text = str(content)
    else:
        text = json.dumps(result, ensure_ascii=False)
    if result.get("isError"):
        raise RuntimeError(text or "MCP tool returned isError=true")
    return text


class StdioMCPClient:
    """JSON-RPC 2.0 MCP client communicating over subprocess stdin/stdout."""

    def __init__(
        self,
        name: str,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.name = name
        self.timeout_s = timeout_s
        self._next_id = 0
        child_env = os.environ.copy()
        if env:
            child_env.update(env)
        self._proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            cwd=cwd,
        )
        self._initialize()

    def _send(self, payload: dict[str, Any]) -> None:
        assert self._proc.stdin is not None
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        self._proc.stdin.flush()

    def _read_message(self, expected_id: int) -> dict[str, Any]:
        assert self._proc.stdout is not None
        fd = self._proc.stdout.fileno()
        deadline = time.monotonic() + self.timeout_s
        buf = b""
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"MCP server '{self.name}' timed out after {self.timeout_s}s")
            ready, _, _ = select.select([fd], [], [], min(rem, 0.5))
            if not ready:
                if self._proc.poll() is not None:
                    err = (self._proc.stderr.read().decode("utf-8", errors="replace") if self._proc.stderr else "").strip()
                    raise RuntimeError(f"MCP server '{self.name}' exited unexpectedly ({self._proc.returncode}): {err}")
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                err = (self._proc.stderr.read().decode("utf-8", errors="replace") if self._proc.stderr else "").strip()
                raise RuntimeError(f"MCP server '{self.name}' closed stdout: {err}")
            buf += chunk
            while b"\n" in buf:
                raw_line, buf = buf.split(b"\n", 1)
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == expected_id:
                    if "error" in msg and msg["error"] is not None:
                        raise RuntimeError(f"MCP error from '{self.name}': {msg['error']}")
                    return msg.get("result") or {}

    def _request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)
        return self._read_message(req_id)

    def _initialize(self) -> None:
        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "hafs", "version": "0.1.0"},
            },
        )
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def list_tools(self) -> list[dict[str, Any]]:
        res = self._request("tools/list", {})
        return list(res.get("tools") or [])

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        res = self._request("tools/call", {"name": tool_name, "arguments": arguments})
        return _format_mcp_result(res)

    def close(self) -> None:
        if self._proc.poll() is None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
            except OSError:
                pass
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()


class HttpMCPClient:
    """JSON-RPC 2.0 MCP client over HTTP POST (supports JSON or SSE data lines)."""

    def __init__(self, name: str, url: str, *, timeout_s: float = 30.0) -> None:
        self.name = name
        self.url = url
        self.timeout_s = timeout_s
        self._next_id = 0
        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "hafs", "version": "0.1.0"},
            },
        )

    def _request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            payload["params"] = params
        req = urllib.request.Request(
            self.url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
        if raw.startswith("data:") or "\ndata:" in raw:
            data_lines = [ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")]
            msg = json.loads(data_lines[-1])
        else:
            msg = json.loads(raw)
        if "error" in msg and msg["error"] is not None:
            raise RuntimeError(f"MCP error from '{self.name}': {msg['error']}")
        return msg.get("result") or {}

    def list_tools(self) -> list[dict[str, Any]]:
        res = self._request("tools/list", {})
        return list(res.get("tools") or [])

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        res = self._request("tools/call", {"name": tool_name, "arguments": arguments})
        return _format_mcp_result(res)

    def close(self) -> None:
        pass


class MCPManager:
    """Context manager managing MCP server connections and registering discovered tools."""

    def __init__(self, clients: dict[str, StdioMCPClient | HttpMCPClient] | None = None) -> None:
        self.clients: dict[str, StdioMCPClient | HttpMCPClient] = clients or {}

    @classmethod
    def from_spec(
        cls,
        spec: dict[str, Any],
        *,
        workspace: str | None = None,
        resolve_secret: Callable[[str], str] | None = None,
    ) -> MCPManager:
        servers = spec.get("mcp_servers") or {}
        clients: dict[str, StdioMCPClient | HttpMCPClient] = {}
        try:
            for srv_name, cfg in servers.items():
                timeout_s = float(cfg.get("timeout_s", 30.0))
                if "url" in cfg:
                    clients[srv_name] = HttpMCPClient(srv_name, str(cfg["url"]), timeout_s=timeout_s)
                else:
                    env_resolved: dict[str, str] = {}
                    for k, v in (cfg.get("env") or {}).items():
                        sv = str(v)
                        if sv.startswith("secret://"):
                            if resolve_secret is None:
                                raise RuntimeError(f"mcp_servers.{srv_name}.env.{k} requires a secret resolver for {sv}")
                            env_resolved[k] = resolve_secret(sv)
                        else:
                            env_resolved[k] = sv
                    clients[srv_name] = StdioMCPClient(
                        srv_name,
                        [str(x) for x in cfg["command"]],
                        env=env_resolved,
                        cwd=workspace,
                        timeout_s=timeout_s,
                    )
        except Exception:
            for c in clients.values():
                c.close()
            raise
        return cls(clients)

    def register_into(self, registry: ToolRegistry) -> list[str]:
        added: list[str] = []
        for srv_name, client in self.clients.items():
            for td in client.list_tools():
                remote_name = str(td["name"])
                full_name = f"mcp__{_sanitize_tool_part(srv_name)}__{_sanitize_tool_part(remote_name)}"
                schema = td.get("inputSchema") or {"type": "object", "properties": {}}
                desc = f"[MCP:{srv_name}] {td.get('description') or remote_name}"

                def _make_handler(c=client, rn=remote_name):
                    return lambda args: c.call_tool(rn, args)

                registry.register(Tool(name=full_name, description=desc, parameters=schema, handler=_make_handler()))
                added.append(full_name)
        return added

    def close(self) -> None:
        for c in self.clients.values():
            c.close()
        self.clients.clear()

    def __enter__(self) -> MCPManager:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()
