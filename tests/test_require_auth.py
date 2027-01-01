"""REQUIRE_AUTH=false accepts a missing header on both servers (issue #93).

The default stays on: a missing or unknown bearer token is still 401.
A presented token is checked even when the flag is off.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.main import app
from opengateway.mojo_bridge import handle_chat, handle_chat_stream
from opengateway.mojo_bridge.auth import authenticate_authorization
from opengateway.mojo_bridge.db import record_usage_for
from opengateway.providers.base import BaseProvider, ChatResponse
from tests.test_mojo_bridge import _drain_stream, _register_fake_provider

BODY = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture(autouse=True)
def _dev_root_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests boot the app with a throwaway root key."""
    monkeypatch.setenv("OG_ALLOW_INSECURE_DEV_DEFAULTS", "1")


class _RecordingStore:
    def __init__(self) -> None:
        self.recorded: list[tuple[str, int]] = []

    def lookup(self, key_hash: str) -> None:
        return None

    def record_usage(self, key_id: str, total_tokens: int) -> None:
        self.recorded.append((key_id, total_tokens))


def _disable_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REQUIRE_AUTH", "false")
    get_settings.cache_clear()


def _install_store(monkeypatch: pytest.MonkeyPatch) -> _RecordingStore:
    store = _RecordingStore()
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    return store


class _StubProvider(BaseProvider):
    async def chat(self, request: Any) -> ChatResponse:
        return ChatResponse(
            id="chatcmpl-anon",
            model=request.model,
            content="hello",
            usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
            finish_reason="stop",
        )

    async def chat_stream(self, request: Any):
        yield (
            '{"model":"' + request.model + '",'
            '"choices":[{"delta":{"content":"hi"}}],'
            '"usage":{"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}}'
        )


def _stub_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    import opengateway.providers.openai as openai_mod

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(openai_mod, "OpenAIProvider", _StubProvider)
    get_settings.cache_clear()


def test_missing_header_is_anonymous_when_auth_is_optional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_auth(monkeypatch)

    result = authenticate_authorization(None)

    assert result.key_id == "anonymous"
    assert result.is_admin is False
    assert result.models is None
    assert result.max_budget is None
    assert result.max_cost_usd is None
    assert result.rpm_limit is None


def test_malformed_header_is_anonymous_when_auth_is_optional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_auth(monkeypatch)

    result = authenticate_authorization("Basic dXNlcjpwYXNz")

    assert result.key_id == "anonymous"


def test_unknown_bearer_stays_401_when_auth_is_optional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_auth(monkeypatch)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    get_settings.cache_clear()

    with pytest.raises(PermissionError, match="invalid virtual key"):
        authenticate_authorization("Bearer sk-not-a-key")


def test_root_key_still_authenticates_when_auth_is_optional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_auth(monkeypatch)
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    get_settings.cache_clear()

    result = authenticate_authorization("Bearer sk-root-good")

    assert result.key_id == "root"


def test_anonymous_usage_is_not_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _install_store(monkeypatch)

    record_usage_for("anonymous", 3)
    record_usage_for("vk_test", 4)

    assert store.recorded == [("vk_test", 4)]


def test_bridge_serves_chat_without_a_header(monkeypatch: pytest.MonkeyPatch) -> None:
    _disable_auth(monkeypatch)
    _register_fake_provider(["from-anon"])
    store = _install_store(monkeypatch)

    envelope = handle_chat(
        body={"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]},
        authorization=None,
        provider_module="opengateway.providers.fake",
    )

    assert envelope["status"] == 200
    assert "from-anon" in envelope["body"]
    assert store.recorded == []


def test_bridge_streams_without_a_header(monkeypatch: pytest.MonkeyPatch) -> None:
    _disable_auth(monkeypatch)
    _register_fake_provider(
        ["hi"],
        usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    )
    store = _install_store(monkeypatch)

    envelope = handle_chat_stream(
        body={
            "model": "local-writer",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
        authorization=None,
        provider_module="opengateway.providers.fake",
    )

    assert envelope["status"] == 200
    frames = _drain_stream(envelope["handle"])
    assert any("hi" in frame for frame in frames)
    assert store.recorded == []


def test_fastapi_serves_chat_without_a_header(monkeypatch: pytest.MonkeyPatch) -> None:
    _disable_auth(monkeypatch)
    _stub_openai(monkeypatch)
    store = _install_store(monkeypatch)

    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=BODY)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "hello"
    assert store.recorded == []


def test_fastapi_streams_without_a_header(monkeypatch: pytest.MonkeyPatch) -> None:
    _disable_auth(monkeypatch)
    _stub_openai(monkeypatch)
    store = _install_store(monkeypatch)
    payload = {**BODY, "stream": True}

    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=payload)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text.startswith("data: ")
    assert "hi" in response.text
    assert store.recorded == []


def test_fastapi_unknown_bearer_stays_401_when_auth_is_optional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_auth(monkeypatch)
    _stub_openai(monkeypatch)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json=BODY,
            headers={"Authorization": "Bearer sk-not-a-key"},
        )

    assert response.status_code == 401
    assert response.json()["error"] == {
        "message": "invalid virtual key",
        "type": "authentication_error",
        "param": None,
        "code": "invalid_api_key",
    }
