"""Anthropic adapter posts OpenAI-shaped chat completions to its compatibility URL."""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway.main import app
from opengateway.mojo_bridge import handle_chat
from opengateway.mojo_bridge.chat import _load_provider_class
from opengateway.providers.anthropic import AnthropicProvider
from opengateway.providers.base import ChatRequest
from opengateway.providers.openai import OpenAIProvider

_UPSTREAM = {
    "id": "chatcmpl-claude",
    "model": "claude-3-5-sonnet",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "Hello from Claude"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
}


def test_loader_returns_the_anthropic_provider() -> None:
    assert _load_provider_class("opengateway.providers.anthropic") is AnthropicProvider
    assert _load_provider_class("opengateway.providers.openai") is OpenAIProvider


async def test_default_base_url_is_the_compatibility_root() -> None:
    provider = AnthropicProvider(api_key="sk-ant-test")
    try:
        assert provider.base_url == "https://api.anthropic.com/v1"
    finally:
        await provider.close()


async def test_chat_posts_compatibility_completions(monkeypatch: pytest.MonkeyPatch) -> None:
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

    assert str(seen[0].url) == "http://upstream.test/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer sk-ant-test"
    sent = json.loads(seen[0].content)
    assert sent["model"] == "claude-3-5-sonnet"
    assert sent["messages"] == [{"role": "user", "content": "Hi"}]
    assert sent["stream"] is False
    assert response.content == "Hello from Claude"
    assert response.usage["total_tokens"] == 5


async def test_chat_stream_stops_at_done(monkeypatch: pytest.MonkeyPatch) -> None:
    chunk = '{"choices":[{"delta":{"content":"Hello from Claude"}}]}'
    stream = f"data: {chunk}\n\ndata: [DONE]\n\n"
    seen: list[httpx.Request] = []

    def _respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text=stream, headers={"Content-Type": "text/event-stream"})

    transport = httpx.MockTransport(_respond)
    async with httpx.AsyncClient(transport=transport) as client:
        monkeypatch.setattr(httpx, "AsyncClient", lambda **_: client)
        provider = AnthropicProvider(api_key="sk-ant-test", base_url="http://upstream.test/v1")
        frames = [
            frame
            async for frame in provider.chat_stream(
                ChatRequest(
                    model="claude-3-5-sonnet",
                    messages=[{"role": "user", "content": "Hi"}],
                    stream=True,
                )
            )
        ]

    assert str(seen[0].url) == "http://upstream.test/v1/chat/completions"
    assert json.loads(seen[0].content)["stream"] is True
    assert frames == [chunk]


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
    assert str(seen[0].url) == "http://upstream.test/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer sk-ant-test"
