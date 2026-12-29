"""Exercise both HTTP paths with the real provider and a simulated Postgres connection."""

from __future__ import annotations

import json
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from opengateway.config import get_settings
from opengateway.main import app
from opengateway.mojo_bridge import (
    auth,
    db,
    handle_chat,
    handle_chat_stream,
    resolve_provider_module,
)

BASE = "http://ollama.ai.svc.cluster.local:11434"
MODELS = {"local-fast": "lfm3:1.7b-q8_0", "local-code": "qwen3.5:4b"}
ROUTES = [
    {"primary": "ollama", "model": alias, "upstream_model": tag} for alias, tag in MODELS.items()
]
AUTH = "Bearer test-virtual-key"
TOOL = {"type": "function", "function": {"name": "weather", "parameters": {"type": "object"}}}
CALL = {"id": "call_1", "type": "function", "function": {"name": "weather", "arguments": "{}"}}
MESSAGES = [
    {"role": "user", "content": "weather"},
    {"role": "assistant", "content": None, "tool_calls": [CALL]},
    {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
]


@pytest.fixture
def local(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, float]]:
    monkeypatch.setenv("OLLAMA_BASE_URL", BASE)
    monkeypatch.setenv("ROUTES_JSON", json.dumps(ROUTES))
    monkeypatch.setenv("DEFAULT_TIMEOUT", "300")
    monkeypatch.setenv("OPENAI_API_KEY", "unused-test-value")
    monkeypatch.setattr(auth, "_cache", {})
    writes: list[tuple[str, float]] = []

    class Connection:
        async def fetchrow(self, query: str, key_hash: str) -> dict[str, Any] | None:
            if key_hash != auth._hash_key("test-virtual-key"):
                return None
            return {
                "key_id": "client",
                "name": "client",
                "is_admin": False,
                "models": json.dumps(list(MODELS)),
                "max_budget": None,
                "budget_used": 0,
                "max_cost_usd": None,
                "tpm_limit": None,
                "rpm_limit": None,
            }

        async def execute(self, query: str, *args: Any) -> None:
            if "UPDATE virtual_keys" in query:
                writes.append((args[0], args[1]))

        async def close(self) -> None:
            pass

    async def connect(url: str) -> Connection:
        return Connection()

    monkeypatch.setattr(asyncpg, "connect", connect)
    store = db.PostgresVirtualKeyStore("postgresql://test.invalid")
    monkeypatch.setattr(db, "get_store", lambda: store)
    return writes


def invoke(server: str, body: dict[str, Any]) -> tuple[int, str]:
    if server == "fastapi":
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions", json=body, headers={"Authorization": AUTH}
            )
            return response.status_code, response.text
    module = resolve_provider_module(body["model"])
    handler = handle_chat_stream if body["stream"] else handle_chat
    result = handler(body, AUTH, module)
    if "handle" not in result:
        return result["status"], result["body"]
    frames = []
    for _ in range(10):
        code, frame = result["handle"].next_chunk(1.0)
        if code == 2:
            return result["status"], "".join(frames)
        frames.append(frame)
    pytest.fail("stream did not reach EOF")


@pytest.mark.parametrize("server", ["fastapi", "mojo"])
@pytest.mark.parametrize("alias", MODELS)
@pytest.mark.parametrize("stream", [False, True])
def test_tool_round_trip(
    local: list[tuple[str, float]],
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    alias: str,
    stream: bool,
) -> None:
    requests: list[httpx.Request] = []

    async def upstream(self: Any, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        usage = {"prompt_tokens": 8, "completion_tokens": 3}
        model = MODELS[alias]
        if stream:
            chunks = [
                {"model": model, "choices": [{"delta": {"tool_calls": [dict(CALL, index=0)]}}]},
                {"model": model, "choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                {"model": model, "choices": [], "usage": usage},
            ]
            events = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            return httpx.Response(200, stream=httpx.ByteStream(events.encode()))
        message = {"content": None, "tool_calls": [CALL]}
        return httpx.Response(
            200,
            json={
                "model": model,
                "usage": usage,
                "choices": [{"message": message, "finish_reason": "tool_calls"}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    body = {
        "model": alias,
        "messages": MESSAGES,
        "tools": [TOOL],
        "tool_choice": "auto",
        "stream": stream,
    }
    if stream:
        body["stream_options"] = {"include_usage": False}
    status, text = invoke(server, body)
    assert status == 200
    (request,) = requests
    assert str(request.url) == BASE + "/v1/chat/completions"
    assert request.method == "POST" and "authorization" not in request.headers
    assert request.extensions["timeout"]["read"] == 300
    sent = json.loads(request.content)
    assert "num_ctx" not in sent and "num_ctx" not in sent.get("options", {})
    assert sent["model"] == MODELS[alias] and sent["stream"] == stream
    assert sent["messages"] == MESSAGES and sent["tools"] == [TOOL]
    assert sent["tool_choice"] == "auto"
    if stream:
        assert sent["stream_options"]["include_usage"] is True
        *frames, done, empty = text.split("\n\n")
        assert done == "data: [DONE]" and empty == ""
        chunks = [json.loads(frame.removeprefix("data: ")) for frame in frames]
        assert all(c["model"] == alias for c in chunks)
        assert chunks[0]["choices"][0]["delta"]["tool_calls"] == [dict(CALL, index=0)]
        assert chunks[1]["choices"][0]["finish_reason"] == "tool_calls"
        assert chunks[2]["usage"]["total_tokens"] == 11
    else:
        response = json.loads(text)
        assert response["model"] == alias
        assert response["choices"][0]["message"]["tool_calls"] == [CALL]
        assert response["choices"][0]["finish_reason"] == "tool_calls"
        assert response["usage"]["total_tokens"] == 11
    assert local == [("client", 11)]


@pytest.mark.parametrize("server", ["fastapi", "mojo"])
@pytest.mark.parametrize("stream", [True, False])
def test_fail_closed(
    local: list[tuple[str, float]],
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    stream: bool,
) -> None:
    urls = []

    async def timeout(self: Any, request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        raise httpx.ReadTimeout("upstream timeout")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", timeout)
    for name in ["gpt-4o", "claude-test", "unknown", *MODELS.values()]:
        assert resolve_provider_module(name) == ""
        assert invoke(server, {"model": name, "messages": MESSAGES, "stream": stream})[0] == 403
    body = {"model": "local-fast", "messages": MESSAGES, "stream": stream}
    status, text = invoke(server, body)
    if stream and server == "mojo":
        assert status == 200 and text.endswith("data: [DONE]\n\n")
        assert "upstream_error" in text
    else:
        assert status == 502
    monkeypatch.delenv("OLLAMA_BASE_URL")
    get_settings.cache_clear()
    assert invoke(server, body)[0] == 503
    assert urls == [BASE + "/v1/chat/completions"]
    assert not local


@pytest.mark.parametrize("server", ["fastapi", "mojo"])
def test_truncated_stream_reports_error(
    local: list[tuple[str, float]], monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    urls = []

    async def truncated(self: Any, request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(200, stream=httpx.ByteStream(b'data: {"choices":[]}\n\n'))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", truncated)
    status, text = invoke(server, {"model": "local-fast", "messages": MESSAGES, "stream": True})
    assert status == 200
    assert "upstream_error" in text and text.endswith("data: [DONE]\n\n")
    assert urls == [BASE + "/v1/chat/completions"]
    assert not local


@pytest.mark.parametrize("invalid", [{"fallback": "openai"}, {"upstream_model": ""}])
def test_invalid_route(monkeypatch: pytest.MonkeyPatch, invalid: dict[str, str]) -> None:
    monkeypatch.setenv("ROUTES_JSON", json.dumps([{**ROUTES[0], **invalid}]))
    with pytest.raises(ValidationError):
        get_settings()


@pytest.mark.parametrize("fallback", ["ollama", "opengateway.providers.ollama"])
def test_reject_ollama_fallback(monkeypatch: pytest.MonkeyPatch, fallback: str) -> None:
    route = {"model": "gpt-test", "primary": "openai", "fallback": fallback}
    monkeypatch.setenv("ROUTES_JSON", json.dumps([route]))
    with pytest.raises(ValidationError, match="Ollama cannot be a fallback"):
        get_settings()
