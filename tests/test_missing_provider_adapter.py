"""Routed models whose adapter module is not installed (issue #83).

Both servers return 503 ``configuration_error`` before any upstream
call, including when ``stream`` is true. A missing API key on a shipped
adapter is 503 ``configuration_error`` with its own message.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.main import app
from opengateway.mojo_bridge import handle_chat, handle_chat_stream

ROOT = {"Authorization": "Bearer sk-root-good"}
BEDROCK_BODY = {
    "model": "bedrock/anthropic.claude-3-sonnet",
    "messages": [{"role": "user", "content": "hi"}],
}


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Any:
    from opengateway.mojo_bridge import auth as bridge_auth
    from opengateway.mojo_bridge.db import reset_store_cache
    from opengateway.mojo_bridge.ratelimit import reset_limiter_cache

    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    yield
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _envelope(raw: dict[str, Any]) -> dict[str, Any]:
    body = json.loads(raw["body"])["error"]
    assert set(body) == {"message", "type", "param", "code"}
    assert body["code"] == "provider_adapter_missing"
    assert dict(raw["headers"])["x-should-retry"] == "false"
    return body


def test_bridge_bedrock_prefix_is_configuration_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")

    envelope = handle_chat(
        BEDROCK_BODY,
        "Bearer sk-root-good",
        "opengateway.providers.bedrock",
    )

    assert envelope["status"] == 503
    error = _envelope(envelope)
    assert error["type"] == "configuration_error"
    assert error["message"] == ("provider adapter not installed: opengateway.providers.bedrock")


def test_bridge_amazon_prefix_stream_is_not_sse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")

    envelope = handle_chat_stream(
        {
            "model": "amazon.titan-text-express-v1",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
        "Bearer sk-root-good",
        "opengateway.providers.bedrock",
    )

    assert envelope["status"] == 503
    assert "handle" not in envelope
    assert _envelope(envelope)["type"] == "configuration_error"


def test_bridge_routes_json_missing_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps([{"model": "local-writer", "primary": "missingadapter"}]),
    )
    get_settings.cache_clear()

    envelope = handle_chat(
        {"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]},
        "Bearer sk-root-good",
        "opengateway.providers.missingadapter",
    )

    assert envelope["status"] == 503
    assert _envelope(envelope)["message"] == (
        "provider adapter not installed: opengateway.providers.missingadapter"
    )


def test_fastapi_bedrock_is_configuration_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    get_settings.cache_clear()

    response = client.post("/v1/chat/completions", json=BEDROCK_BODY, headers=ROOT)

    assert response.status_code == 503
    assert response.json()["error"] == {
        "message": "provider adapter not installed: opengateway.providers.bedrock",
        "type": "configuration_error",
        "param": None,
        "code": "provider_adapter_missing",
    }


def test_fastapi_bedrock_stream_is_json_not_sse(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    get_settings.cache_clear()

    response = client.post(
        "/v1/chat/completions",
        json={**BEDROCK_BODY, "stream": True},
        headers=ROOT,
    )

    assert response.status_code == 503
    assert "text/event-stream" not in response.headers.get("content-type", "")
    assert response.json()["error"]["type"] == "configuration_error"
    assert "opengateway.providers.bedrock" in response.json()["error"]["message"]


def test_fastapi_routes_json_missing_module(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps([{"model": "local-writer", "primary": "missingadapter"}]),
    )
    get_settings.cache_clear()

    response = client.post(
        "/v1/chat/completions",
        json={"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]},
        headers=ROOT,
    )

    assert response.status_code == 503
    assert response.json()["error"]["message"] == (
        "provider adapter not installed: opengateway.providers.missingadapter"
    )
