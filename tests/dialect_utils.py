"""Shared fakes and helpers for multi-dialect tests (#128-#130)."""

from __future__ import annotations

import json
import sys
import types
from typing import Any

import pytest

from opengateway.config import get_settings
from opengateway.providers.base import BaseProvider, ChatRequest, ChatResponse


def install_fake_provider(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    *,
    content: str = "ok",
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str = "stop",
    chunks: list[str] | None = None,
    stream_tool_chunks: list[dict[str, Any]] | None = None,
    stream_error_after_first: bool = False,
    usage: dict[str, int] | None = None,
) -> list[ChatRequest]:
    received: list[ChatRequest] = []
    default_usage = usage or {
        "prompt_tokens": 3,
        "completion_tokens": 2,
        "total_tokens": 5,
    }

    class FakeProvider(BaseProvider):
        def __init__(self, api_key: str, base_url: str | None = None, timeout: int = 60) -> None:
            super().__init__(api_key, base_url)

        async def chat(self, request: ChatRequest) -> ChatResponse:
            received.append(request)
            return ChatResponse(
                id="chatcmpl-fake",
                model=request.model,
                content=content if tool_calls is None else None,
                usage=default_usage,
                finish_reason=finish_reason if tool_calls is None else "tool_calls",
                tool_calls=tool_calls,
            )

        async def chat_stream(self, request: ChatRequest):
            received.append(request)
            if stream_tool_chunks is not None:
                for item in stream_tool_chunks:
                    yield json.dumps(item)
                return
            pieces = chunks if chunks is not None else [content]
            for index, text in enumerate(pieces):
                if index == 1 and stream_error_after_first:
                    raise RuntimeError("stream broke")
                yield json.dumps(
                    {
                        "id": "chatcmpl-fake",
                        "object": "chat.completion.chunk",
                        "created": 0,
                        "model": request.model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": text},
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            yield json.dumps(
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": request.model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": default_usage,
                }
            )

        async def close(self) -> None:
            return None

    module = types.ModuleType(module_name)
    module.FakeProvider = FakeProvider  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module_name, module)
    return received


def configure_route(
    monkeypatch: pytest.MonkeyPatch,
    *,
    model: str,
    module_name: str,
    capabilities: dict[str, Any] | None = None,
) -> None:
    rule: dict[str, Any] = {"model": model, "primary": module_name}
    if capabilities is not None:
        rule["capabilities"] = capabilities
    monkeypatch.setenv("ROUTES_JSON", json.dumps([rule]))
    get_settings.cache_clear()


def drain_handle(handle: Any) -> str:
    frames: list[str] = []
    for _ in range(500):
        code, payload = handle.next_chunk(2.0)
        if code == 2:
            return "".join(frames)
        frames.append(payload)
    raise AssertionError("stream never reached EOF")


def parse_sse(text: str) -> list[tuple[str | None, Any]]:
    events: list[tuple[str | None, Any]] = []
    event_name: str | None = None
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        lines = block.splitlines()
        data_lines: list[str] = []
        event_name = None
        for line in lines:
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        raw = "\n".join(data_lines)
        if raw == "[DONE]":
            events.append((event_name, "[DONE]"))
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = raw
        events.append((event_name, payload))
    return events
