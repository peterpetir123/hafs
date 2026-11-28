"""LLM provider protocol, OpenAI-compatible HTTP adapter, and scripted mock."""

from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] | None
    raw_arguments: str = ""
    parse_error: str | None = None


@dataclass
class Response:
    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    finish_reason: str | None = None


class Provider(Protocol):
    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Response: ...


class OpenAICompatProvider:
    """OpenAI-compatible /chat/completions client (stdlib only).

    Works with llama-server, vLLM, Ollama, OpenAI, and OpenAI-compatible APIs.
    Malformed tool-call JSON is captured on ToolCall.parse_error so the engine's
    repair loop can recover instead of crashing.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "x",
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        timeout: int = 180,
        extra_body: dict[str, Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.extra_body = extra_body or {}

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Response:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            **self.extra_body,
        }
        if self.max_tokens is not None:
            body["max_tokens"] = self.max_tokens
        if tools:
            body["tools"] = tools

        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.load(resp)

        choice = data["choices"][0]
        msg = choice["message"]
        parsed_calls: list[ToolCall] = []
        for idx, raw_tc in enumerate(msg.get("tool_calls") or []):
            fn = raw_tc.get("function") or {}
            tc_id = raw_tc.get("id") or f"call_{idx}"
            name = fn.get("name", "")
            raw_args = fn.get("arguments", "")
            if isinstance(raw_args, dict):
                parsed_calls.append(ToolCall(id=tc_id, name=name, arguments=raw_args, raw_arguments=json.dumps(raw_args)))
                continue
            try:
                loaded = json.loads(raw_args) if raw_args else {}
                if not isinstance(loaded, dict):
                    raise ValueError("tool arguments must be a JSON object")
                parsed_calls.append(ToolCall(id=tc_id, name=name, arguments=loaded, raw_arguments=raw_args))
            except (json.JSONDecodeError, ValueError) as exc:
                parsed_calls.append(
                    ToolCall(
                        id=tc_id,
                        name=name,
                        arguments=None,
                        raw_arguments=str(raw_args),
                        parse_error=str(exc),
                    )
                )

        usage = data.get("usage") or {}
        return Response(
            content=msg.get("content"),
            tool_calls=parsed_calls,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            finish_reason=choice.get("finish_reason"),
        )


class ScriptedProvider:
    """Deterministic provider for tests and offline harness debugging."""

    def __init__(self, responses: list[Response | Callable[[list[dict[str, Any]], list[dict[str, Any]]], Response]]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Response:
        self.calls.append((json.loads(json.dumps(messages)), list(tools)))
        if not self._responses:
            raise RuntimeError("ScriptedProvider ran out of scripted responses")
        nxt = self._responses.pop(0)
        return nxt(messages, tools) if callable(nxt) else nxt
