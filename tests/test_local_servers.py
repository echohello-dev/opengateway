import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError

from opengateway.config import get_settings
from opengateway.mojo_bridge.routing import (
    StreamFallbackError,
    chat_stream_with_fallback,
    chat_with_fallback,
)
from opengateway.router import Router

SERVERS = ("lmstudio", "vllm", "llamacpp", "localai", "sglang")
BODY = {"model": "desk", "messages": [{"role": "user", "content": "Hello"}]}
CHUNK = '{"choices":[{"delta":{"content":"hi"}}]}'


@pytest.fixture(autouse=True)
def _dev_root_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests boot the app with a throwaway root key."""
    monkeypatch.setenv("OG_ALLOW_INSECURE_DEV_DEFAULTS", "1")


def configure(monkeypatch, primary, fallback=None):
    monkeypatch.setenv("OPENAI_API_KEY", "cloud")
    monkeypatch.setenv("ROOT_KEY", "private")
    monkeypatch.setenv(
        "LOCAL_SERVERS",
        json.dumps(
            {
                name: {
                    "base_url": f"http://{name}:9000/v1/",
                    "models": {"desk": name + "-model"},
                    "api_key": "backup" if name == fallback else None,
                }
                for name in SERVERS
            }
        ),
    )
    monkeypatch.setenv(
        "ROUTES_JSON", json.dumps([{"model": "desk", "primary": primary, "fallback": fallback}])
    )
    modules = Router().resolve_modules("desk")
    assert modules is not None
    return {"primary_module": modules[0], "fallback_module": modules[1]}


@pytest.mark.parametrize("primary", SERVERS)
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("retry", [True, False])
async def test_local_route(monkeypatch, primary, stream, retry):
    backup = "vllm" if primary != "vllm" else "lmstudio"
    modules = configure(monkeypatch, primary, backup if retry else None)
    calls = []

    def respond(request):
        name = request.url.host
        calls.append(name)
        assert str(request.url) == f"http://{name}:9000/v1/chat/completions"
        assert request.headers.get("authorization") == ("Bearer backup" if name == backup else None)
        payload = json.loads(request.content)
        assert payload["model"] == name + "-model"
        assert payload["messages"] == BODY["messages"]
        assert payload["stream"] is stream
        if retry and name == primary:
            return httpx.Response(503)
        if stream:
            return httpx.Response(200, text=f"data: {CHUNK}\n\ndata: [DONE]\n\n")
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "hi"}}], "usage": {"total_tokens": 4}}
        )

    monkeypatch.setattr(
        httpx.AsyncClient, "_transport_for_url", lambda self, url: httpx.MockTransport(respond)
    )
    if stream:
        chunks = [
            c async for c in chat_stream_with_fallback(BODY, **modules, cancel=asyncio.Event())
        ]
        assert chunks == [CHUNK]
    else:
        result, used = await chat_with_fallback(BODY, **modules)
        assert result["choices"][0]["message"]["content"] == "hi"
        assert result["usage"]["total_tokens"] == 4
        assert used == modules["fallback_module" if retry else "primary_module"]
    assert calls == ([primary, backup] if retry else [primary])


async def test_no_retry_after_frame(monkeypatch):
    modules = configure(monkeypatch, "sglang", "localai")
    calls = []

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield f"data: {CHUNK}\n\n".encode()
            raise httpx.ReadError("disconnect")

    def respond(request):
        calls.append(request.url.host)
        return httpx.Response(200, stream=Broken())

    monkeypatch.setattr(
        httpx.AsyncClient, "_transport_for_url", lambda self, url: httpx.MockTransport(respond)
    )
    stream = chat_stream_with_fallback(BODY, **modules, cancel=asyncio.Event())
    assert await anext(stream) == CHUNK
    with pytest.raises(StreamFallbackError):
        await anext(stream)
    assert calls == ["sglang"]


@pytest.mark.parametrize(
    "endpoint",
    ["file:///v1", "http://user:password@host/v1", "http://host", "http://host/v1?token=x"],
)
def test_invalid_endpoint(monkeypatch, endpoint):
    monkeypatch.setenv("LOCAL_SERVERS", json.dumps({"lmstudio": {"base_url": endpoint}}))
    with pytest.raises(ValidationError):
        get_settings()


@pytest.mark.parametrize("primary,fallback", [("vllm", None), ("openai", "sglang")])
def test_missing_server(monkeypatch, primary, fallback):
    monkeypatch.setenv(
        "ROUTES_JSON", json.dumps([{"model": "desk", "primary": primary, "fallback": fallback}])
    )
    with pytest.raises(ValidationError, match="Missing LOCAL_SERVERS"):
        get_settings()


def test_gateway_stream(monkeypatch):
    from fastapi.testclient import TestClient

    from opengateway.main import app

    configure(monkeypatch, "lmstudio", "vllm")
    monkeypatch.setenv(
        "LOCAL_SERVERS",
        '{"lmstudio":{"base_url":"http://localhost:1234/v1"},"vllm":{"base_url":"http://localhost:8000/v1"}}',
    )
    get_settings.cache_clear()

    def respond(request):
        assert "authorization" not in request.headers
        assert json.loads(request.content)["model"] == "desk"
        return httpx.Response(200, text=f"data: {CHUNK}\n\ndata: [DONE]\n\n")

    monkeypatch.setattr(
        httpx.AsyncClient, "_transport_for_url", lambda self, url: httpx.MockTransport(respond)
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer private"},
            json={**BODY, "stream": True},
        )
    assert response.status_code == 200
    assert CHUNK in response.text
    assert response.text.count("data: [DONE]") == 1
