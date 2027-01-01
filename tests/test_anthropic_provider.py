"""Native Messages translation and gateway integration."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.main import app
from opengateway.mojo_bridge import auth as bridge_auth
from opengateway.mojo_bridge import handle_chat, handle_chat_stream
from opengateway.mojo_bridge.auth import _hash_key
from opengateway.mojo_bridge.chat import _load_provider_class, _to_chat_request
from opengateway.mojo_bridge.db import VirtualKeyRecord
from opengateway.mojo_bridge.routing import (
    StreamFallbackError,
    chat_stream_with_fallback,
    chat_with_fallback,
    estimate_request_tokens,
    resolve_route,
)
from opengateway.providers.anthropic import AnthropicProvider, _payload
from opengateway.providers.base import ChatRequest
from opengateway.providers.openai import OpenAIProvider

_UPSTREAM = {
    "id": "chatcmpl-claude",
    "model": "claude-3-5-sonnet",
    "content": [{"type": "text", "text": "Hello from Claude"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 2, "output_tokens": 3},
}
_START = {"type": "message_start", "message": {**_UPSTREAM, "content": [], "stop_reason": None}}
_BODY: dict[str, Any] = {
    "model": "anthropic/claude-test",
    "messages": [{"role": "user", "content": "hi"}],
}
_ROUTES = {
    "primary_module": "opengateway.providers.anthropic",
    "fallback_module": "opengateway.providers.openai",
}


def _sse(*events: dict) -> str:
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)


def test_loader_returns_the_anthropic_provider() -> None:
    assert _load_provider_class("opengateway.providers.anthropic") is AnthropicProvider
    assert _load_provider_class("opengateway.providers.openai") is OpenAIProvider


async def test_default_base_url_is_the_messages_root() -> None:
    provider = AnthropicProvider(api_key="sk-ant-test")
    try:
        assert provider.base_url == "https://api.anthropic.com/v1"
    finally:
        await provider.close()


async def test_chat_posts_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def _respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_UPSTREAM)

    transport = httpx.MockTransport(_respond)
    async with httpx.AsyncClient(transport=transport) as client:
        monkeypatch.setattr(httpx, "AsyncClient", lambda **_: client)
        provider = AnthropicProvider(api_key="sk-ant-test", base_url="http://upstream.test/v1")
        response = await provider.chat(
            ChatRequest(
                model="claude-3-5-sonnet",
                messages=[{"role": "user", "content": "Hi"}],
            )
        )

    assert str(seen[0].url) == "http://upstream.test/v1/messages"
    assert seen[0].headers["x-api-key"] == "sk-ant-test"
    assert seen[0].headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in seen[0].headers
    sent = json.loads(seen[0].content)
    assert sent["model"] == "claude-3-5-sonnet"
    assert sent["messages"] == [{"role": "user", "content": "Hi"}]
    assert sent["stream"] is False
    assert sent["max_tokens"] == 4096
    assert response.content == "Hello from Claude"
    assert response.usage["total_tokens"] == 5


@pytest.mark.parametrize("server", ["fastapi", "mojo-bridge"])
def test_claude_model_is_served_on_both_servers(
    server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[httpx.Request] = []

    def _respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_UPSTREAM)

    transport = httpx.MockTransport(_respond)
    upstream = httpx.AsyncClient(transport=transport)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: upstream)
    monkeypatch.setenv("ROOT_KEY", "sk-root-test-secure-key-1234")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://upstream.test/v1")
    body = {
        "model": "claude-3-5-sonnet",
        "messages": [{"role": "user", "content": "Hi"}],
    }
    auth = "Bearer sk-root-test-secure-key-1234"

    if server == "fastapi":
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions", json=body, headers={"Authorization": auth}
            )
        assert response.status_code == 200
        payload = response.json()
    else:
        envelope = handle_chat(body, auth, "opengateway.providers.anthropic")
        assert envelope["status"] == 200
        payload = json.loads(envelope["body"])

    assert payload["choices"][0]["message"]["content"] == "Hello from Claude"
    assert str(seen[0].url) == "http://upstream.test/v1/messages"
    assert seen[0].headers["x-api-key"] == "sk-ant-test"
    assert seen[0].headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in seen[0].headers


async def test_tool_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = [
        {"type": "tool_use", "id": i, "name": "lookup", "input": {"key": i}} for i in ("a", "b")
    ]
    sent = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={**_UPSTREAM, "content": calls, "stop_reason": "tool_use"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(httpx, "AsyncClient", lambda **_: client)
        provider = AnthropicProvider("test")
        result = await provider.chat(ChatRequest(**_BODY))
        assert result.content is None and result.finish_reason == "tool_calls"
        history: list[dict[str, Any]] = [
            {"role": "system", "content": "first"},
            {"role": "developer", "content": [{"type": "text", "text": "second"}]},
            *_BODY["messages"],
            result.openai_message(),
            *[{"role": "tool", "tool_call_id": i, "content": "ok"} for i in ("a", "b")],
        ]
        function = {"name": "lookup", "description": "Find", "parameters": {"type": "object"}}
        await provider.chat(
            ChatRequest(
                model=_BODY["model"],
                messages=history,
                max_tokens=12,
                temperature=0,
                top_p=0.4,
                extra={
                    "tools": [{"type": "function", "function": function}],
                    "tool_choice": {"type": "function", "function": {"name": "lookup"}},
                    "parallel_tool_calls": False,
                    "stop": "end",
                    "n": 1,
                },
            )
        )
    assert sent[-1] == {
        "model": "claude-test",
        "stream": False,
        "system": "first\n\nsecond",
        "messages": [
            *_BODY["messages"],
            {"role": "assistant", "content": calls},
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": i, "content": "ok"} for i in ("a", "b")
                ],
            },
        ],
        "tools": [{"name": "lookup", "description": "Find", "input_schema": {"type": "object"}}],
        "tool_choice": {"type": "tool", "name": "lookup", "disable_parallel_tool_use": True},
        "stop_sequences": ["end"],
        "max_tokens": 12,
        "temperature": 0,
        "top_p": 0.4,
    }


def _mock_routes(
    monkeypatch: pytest.MonkeyPatch,
    primary: httpx.Response,
    payloads: list[dict[str, Any]] | None = None,
) -> list[str]:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("OPENAI_API_KEY", "other")
    paths = []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        body = json.loads(request.content)
        if request.url.path == "/v1/messages":
            if payloads is not None:
                payloads.append(body)
            assert "stream_options" not in body
            return primary
        assert body["model"] == "anthropic/claude-test"
        if body["stream"]:
            return httpx.Response(200, text='data: {"fallback":true}\n\n')
        return httpx.Response(200, json={"choices": [{"message": {"content": "fallback"}}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    return paths


async def test_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[dict[str, Any]] = [
        _START,
        {"type": "ping"},
        {"type": "future_event"},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "a", "name": "lookup", "input": {}},
        },
        *[
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": part},
            }
            for part in ('{"x":', "1}")
        ],
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 7},
        },
        {"type": "message_stop"},
    ]
    paths = _mock_routes(monkeypatch, httpx.Response(200, text=_sse(*events)))
    chunks = [
        json.loads(frame)
        async for frame in chat_stream_with_fallback(_BODY, **_ROUTES, cancel=threading.Event())
    ]
    assert paths == ["/v1/messages"]
    assert chunks[-1]["usage"] == {"prompt_tokens": 2, "completion_tokens": 7, "total_tokens": 9}
    assert chunks[-1]["choices"] == []
    assert chunks[-2]["choices"][0]["finish_reason"] == "tool_calls"
    deltas = [c["choices"][0]["delta"] for c in chunks[:-2]]
    assert deltas[:2] == [{"role": "assistant"}, {"content": "Hi"}]
    calls = [d["tool_calls"][0] for d in deltas[2:]]
    assert calls[0]["id"] == "a" and calls[0]["function"]["name"] == "lookup"
    assert all(c["index"] == 0 for c in calls)
    assert json.loads("".join(c["function"]["arguments"] for c in calls)) == {"x": 1}


@pytest.mark.parametrize("status", [401, 429, 529])
async def test_http_errors(status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _mock_routes(monkeypatch, httpx.Response(status, text="private upstream body"))
    if status == 401:
        with pytest.raises(RuntimeError, match="401") as error:
            await chat_with_fallback(_BODY, **_ROUTES)
        assert "private" not in str(error.value)
        assert paths == ["/v1/messages"]
    else:
        _, used = await chat_with_fallback(_BODY, **_ROUTES)
        assert used == _ROUTES["fallback_module"]
        assert paths == ["/v1/messages", "/v1/chat/completions"]


@pytest.mark.parametrize("started", [True, False])
async def test_stream_error(started: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[dict[str, Any]] = [_START] if started else []
    events.append({"type": "error", "error": {"type": "overloaded_error", "message": "private"}})
    paths = _mock_routes(monkeypatch, httpx.Response(200, text=_sse(*events)))
    stream = chat_stream_with_fallback(_BODY, **_ROUTES, cancel=threading.Event())
    if started:
        await anext(stream)
        with pytest.raises(StreamFallbackError):
            await anext(stream)
        assert paths == ["/v1/messages"]
    else:
        assert [frame async for frame in stream] == ['{"fallback":true}']


async def test_empty_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _sse(
        _START,
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": "a", "name": "now", "input": {}},
        },
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        {"type": "message_stop"},
    )
    _mock_routes(monkeypatch, httpx.Response(200, text=stream))
    chunks = [
        json.loads(frame)
        async for frame in chat_stream_with_fallback(
            {**_BODY, "stream_options": {"include_usage": False}},
            **_ROUTES,
            cancel=threading.Event(),
        )
    ]
    assert chunks[-2]["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"


async def test_truncated_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _mock_routes(monkeypatch, httpx.Response(200, text=_sse(_START)))
    stream = chat_stream_with_fallback(_BODY, **_ROUTES, cancel=threading.Event())
    await anext(stream)
    with pytest.raises(StreamFallbackError, match="message_stop"):
        await anext(stream)
    assert paths == ["/v1/messages"]


@pytest.mark.parametrize(
    ("reason", "finish"),
    [("max_tokens", "length"), ("refusal", "content_filter"), ("stop_sequence", "stop")],
)
async def test_mixed_response(reason: str, finish: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_routes(
        monkeypatch,
        httpx.Response(
            200,
            json={
                **_UPSTREAM,
                "stop_reason": reason,
                "content": [
                    {"type": "text", "text": "one"},
                    {"type": "thinking", "thinking": "hidden"},
                    {"type": "text", "text": "two"},
                    {"type": "tool_use", "name": "now", "id": "b", "input": {}},
                ],
                "usage": {
                    "input_tokens": 1,
                    "cache_creation_input_tokens": 2,
                    "cache_read_input_tokens": 3,
                    "output_tokens": 4,
                },
            },
        ),
    )
    result, _ = await chat_with_fallback(_BODY, **_ROUTES)
    choice = result["choices"][0]
    assert choice["finish_reason"] == finish
    assert choice["message"]["content"] == "onetwo"
    assert choice["message"]["tool_calls"][0]["id"] == "b"
    assert result["usage"]["total_tokens"] == 10


@pytest.mark.parametrize(
    ("fields", "route_limit", "sent"),
    [
        ({}, 512, 512),
        ({}, None, 4096),
        ({"max_completion_tokens": 8192}, 512, 8192),
        ({"max_tokens": 64}, 512, 64),
        ({"max_completion_tokens": None}, 512, 512),
    ],
)
def test_admission_reserves_the_output_limit_sent_upstream(
    fields: dict[str, int | None],
    route_limit: int | None,
    sent: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rule = {"model": "claude-test", "primary": "anthropic", "max_output_tokens": route_limit}
    monkeypatch.setenv("ROUTES_JSON", json.dumps([rule]))
    get_settings.cache_clear()
    body = {"model": "claude-test", "messages": [{"role": "user", "content": "hi"}], **fields}
    route, _ = resolve_route("claude-test")

    payload = _payload(_to_chat_request(body), False)

    assert payload["max_tokens"] == sent
    assert _reserved(route, body) == sent


def _reserved(route: Any, body: dict[str, Any]) -> int:
    """Output tokens an admission check reserves for ``body``."""
    bare = {"messages": body["messages"], "max_tokens": 1}
    prompt = estimate_request_tokens(route, bare) - 1
    return estimate_request_tokens(route, body) - prompt


def test_admission_reserves_the_larger_of_two_client_limits() -> None:
    messages = [{"role": "user", "content": "hi"}]
    body = {"messages": messages, "max_tokens": 64, "max_completion_tokens": 8192}
    assert _reserved(None, body) == 8192
    assert _reserved(None, {"messages": messages, "max_completion_tokens": "lots"}) == 4096


def _virtual_key(monkeypatch: pytest.MonkeyPatch, **limits: Any) -> None:
    """Admit ``sk-og-tenant`` with ``limits`` on both servers."""
    record = VirtualKeyRecord(
        **{
            "key_id": "vk",
            "name": "tenant",
            "is_admin": False,
            "models": None,
            "max_budget": None,
            "budget_used": 0.0,
            "max_cost_usd": None,
            "tpm_limit": None,
            "rpm_limit": None,
            **limits,
        }
    )
    store = SimpleNamespace(
        lookup=lambda key_hash: record if key_hash == _hash_key("sk-og-tenant") else None,
        record_usage=lambda key_id, total_tokens: None,
    )
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    bridge_auth._cache.clear()


def _send(server: str, body: dict[str, Any]) -> int:
    """Status for ``body``, draining a bridge stream so the upstream call completes."""
    auth = "Bearer sk-og-tenant"
    if server == "fastapi":
        client = TestClient(app)
        return client.post(
            "/v1/chat/completions", json=body, headers={"Authorization": auth}
        ).status_code
    if not body["stream"]:
        return int(handle_chat(body, auth, "")["status"])
    result = handle_chat_stream(body, auth, "")
    if result["status"] == 200:
        while result["handle"].next_chunk(5.0)[0] == 0:
            pass
    return int(result["status"])


@pytest.mark.parametrize("stream", [False, True], ids=["unary", "stream"])
@pytest.mark.parametrize("server", ["fastapi", "bridge"])
@pytest.mark.parametrize(
    ("fields", "cap_usd", "status", "sent"),
    [
        ({}, 1.0, 200, 512),
        ({}, 0.4, 402, None),
        ({"max_completion_tokens": 8192}, 1.0, 402, None),
        ({"max_completion_tokens": 8192}, 10.0, 200, 8192),
        ({"max_tokens": 64}, 0.1, 200, 64),
        ({"max_tokens": 2000}, 1.0, 402, None),
        ({"max_tokens": 64, "max_completion_tokens": 8192}, 1.0, 402, None),
        ({"max_tokens": 64, "max_completion_tokens": 8192}, 10.0, 200, 64),
    ],
)
def test_cost_cap_covers_the_limit_sent_to_anthropic(
    fields: dict[str, int],
    cap_usd: float,
    status: int,
    sent: int | None,
    server: str,
    stream: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # $1 per 1k output tokens, so the estimate in dollars is the limit / 1000.
    rule = {
        "model": "claude-test",
        "primary": "anthropic",
        "max_output_tokens": 512,
        "output_price_per_1k": 1.0,
    }
    monkeypatch.setenv("ROUTES_JSON", json.dumps([rule]))
    get_settings.cache_clear()
    events = [_START, {"type": "message_stop"}]
    response = (
        httpx.Response(200, text=_sse(*events)) if stream else httpx.Response(200, json=_UPSTREAM)
    )
    payloads: list[dict[str, Any]] = []
    paths = _mock_routes(monkeypatch, response, payloads)
    _virtual_key(monkeypatch, max_cost_usd=cap_usd)
    body = {
        "model": "claude-test",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": stream,
        **fields,
    }

    assert _send(server, body) == status
    assert [p["max_tokens"] for p in payloads] == ([sent] if sent else [])
    assert len(paths) == len(payloads)


@pytest.mark.parametrize("server", ["fastapi", "bridge"])
@pytest.mark.parametrize(
    ("fields", "reserved"), [({}, 512), ({"max_completion_tokens": 8192}, 8192)]
)
def test_tpm_reservation_uses_the_same_limit(
    fields: dict[str, int], reserved: int, server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rule = {"model": "claude-test", "primary": "anthropic", "max_output_tokens": 512}
    monkeypatch.setenv("ROUTES_JSON", json.dumps([rule]))
    get_settings.cache_clear()
    paths = _mock_routes(monkeypatch, httpx.Response(200, json=_UPSTREAM))
    asked: list[int] = []
    limiter = SimpleNamespace(
        allow=lambda key_id, rpm_limit: True,
        allow_tokens=lambda key_id, tpm_limit, tokens: asked.append(tokens) or False,
    )
    monkeypatch.setattr("opengateway.mojo_bridge.ratelimit.get_limiter", lambda: limiter)
    _virtual_key(monkeypatch, tpm_limit=100)
    messages = [{"role": "user", "content": "hi"}]
    body = {"model": "claude-test", "messages": messages, "stream": False, **fields}

    assert _send(server, body) == 429
    prompt = estimate_request_tokens(None, {"messages": messages, "max_tokens": 0})
    assert asked == [prompt + reserved]
    assert paths == []
