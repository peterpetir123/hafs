#!/usr/bin/env python3
"""Minimal zero-dependency MCP stdio server (JSON-RPC 2.0) for HAFS examples & tests."""

import json
import sys


TOOLS = [
    {
        "name": "add",
        "description": "Jumlahkan dua angka (a + b).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["a", "b"],
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
        },
    },
    {
        "name": "multiply",
        "description": "Kalikan dua angka (a * b).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["a", "b"],
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
        },
    },
]


def _reply(req_id, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": req_id}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main():
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        req = json.loads(line)
        method = req.get("method")
        req_id = req.get("id")
        if req_id is None:
            continue  # notification
        if method == "initialize":
            _reply(
                req_id,
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "hafs-calc-mcp", "version": "0.1.0"},
                },
            )
        elif method == "tools/list":
            _reply(req_id, {"tools": TOOLS})
        elif method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "add":
                val = args["a"] + args["b"]
                _reply(req_id, {"content": [{"type": "text", "text": str(val)}]})
            elif name == "multiply":
                val = args["a"] * args["b"]
                _reply(req_id, {"content": [{"type": "text", "text": str(val)}]})
            else:
                _reply(req_id, {"isError": True, "content": [{"type": "text", "text": f"unknown tool: {name}"}]})
        else:
            _reply(req_id, error={"code": -32601, "message": f"method not found: {method}"})


if __name__ == "__main__":
    main()
