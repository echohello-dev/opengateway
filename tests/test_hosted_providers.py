import json
from collections.abc import Iterator

import httpx
import pytest
from pydantic import ValidationError

from opengateway.config import Settings, get_settings
from opengateway.mojo_bridge import handle_chat, handle_chat_stream
from opengateway.mojo_bridge.routing import _provider_call_kwargs
from opengateway.providers.base import ChatRequest
from opengateway.providers.registry import HOSTED_BASE_URLS
from opengateway.router import Router


@pytest.fixture(autouse=True)
def settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("ROOT_KEY", "test-root")
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated")
    monkeypatch.setenv("HOSTED_PROVIDERS", "{}")
    monkeypatch.setenv("ROUTES_JSON", '[{"model":"org/model","primary":"groq"}]')
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("name", HOSTED_BASE_URLS)
async def test_registry(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTED_PROVIDERS", json.dumps({name: {"api_key": name}}))
    monkeypatch.setenv("ROUTES_JSON", json.dumps([{"model": "org/model", "primary": name}]))
    chunk = '{"choices":[{"delta":{"content":"ok"}}]}'

    def upstream(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == HOSTED_BASE_URLS[name] + "/chat/completions"
        assert request.headers["Authorization"] == f"Bearer {name}"
        payload = json.loads(request.content)
        assert payload["model"] == "org/model"
        if payload["stream"]:
            return httpx.Response(200, text=f"data: {chunk}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(httpx, "AsyncClient", lambda **_: client)
        provider = Router().select_provider("org/model")
        assert provider
        request = ChatRequest(model="org/model", messages=[{"role": "user", "content": "hi"}])
        assert (await provider.chat(request)).content == "ok"
        assert [event async for event in provider.chat_stream(request)] == [chunk]


@pytest.mark.parametrize("stream", [False, True])
def test_missing_key(stream: bool) -> None:
    handler = handle_chat_stream if stream else handle_chat
    result = handler(
        {"model": "org/model", "messages": [{"role": "user", "content": "hi"}], "stream": stream},
        "Bearer test-root",
        "opengateway.providers.groq",
    )
    assert result["status"] == 503
    assert "groq" in str(result)


def test_custom_and_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "HOSTED_PROVIDERS",
        json.dumps(
            {
                "groq": {"api_key": "one", "base_url": "https://example.org/v1/"},
                "hosted_other": {"api_key": "two", "base_url": "https://example.net/v2"},
            }
        ),
    )
    assert _provider_call_kwargs("opengateway.providers.groq", {}) == (
        "one",
        "https://example.org/v1",
    )
    assert _provider_call_kwargs("opengateway.providers.hosted_other", {}) == (
        "two",
        "https://example.net/v2",
    )


@pytest.mark.parametrize("url", [None, "http://example.org", "https://example.org/?token=a"])
def test_invalid_custom(url: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "HOSTED_PROVIDERS", json.dumps({"hosted_other": {"api_key": "key", "base_url": url}})
    )
    with pytest.raises(ValidationError):
        Settings()


def test_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTED_PROVIDERS", '{"groq":{"api_key":"selected"}}')

    async def post(
        self: httpx.AsyncClient, url: str, *, headers: dict[str, str], json: dict[str, object]
    ) -> httpx.Response:
        assert url == "https://api.groq.com/openai/v1/chat/completions"
        assert headers["Authorization"] == "Bearer selected"
        assert json["model"] == "org/model"
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"choices": [{"message": {"content": "ok"}}]},
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    result = handle_chat(
        {"model": "org/model", "messages": [{"role": "user", "content": "hi"}]},
        "Bearer test-root",
        "",
    )
    assert result["status"] == 200
