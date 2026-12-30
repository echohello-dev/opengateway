"""FastAPI chat errors use the same envelope as the Mojo bridge (issue #77)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.errors import error_envelope
from opengateway.main import app
from opengateway.mojo_bridge import _error_body
from tests.test_fastapi_virtual_keys import (
    BODY,
    ROOT,
    TENANT,
    TENANT_KEY,
    _FakeStore,
    _hash_key,
    _record,
    _use_root,
)

ROOT_KEY_HEADER = ROOT


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Any:
    from opengateway.mojo_bridge import auth as bridge_auth
    from opengateway.mojo_bridge.db import reset_store_cache

    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    yield
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()


def _error(response: Any) -> dict[str, str]:
    body = response.json()["error"]
    assert set(body) - {"code"} == {"message", "type"}
    return body


def test_bridge_error_body_uses_shared_envelope() -> None:
    message = "missing or malformed authorization header"
    parsed = json.loads(_error_body("authentication_error", message))
    assert parsed == error_envelope("authentication_error", message)


def test_fastapi_missing_auth_is_authentication_error(client: TestClient) -> None:
    response = client.post("/v1/chat/completions", content=b"not-json")

    assert response.status_code == 401
    assert _error(response) == {
        "message": "missing or malformed authorization header",
        "type": "authentication_error",
    }


def test_fastapi_invalid_key_is_authentication_error(client: TestClient) -> None:
    response = client.post(
        "/v1/chat/completions",
        json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": "Bearer not-a-key"},
    )

    assert response.status_code == 401
    assert _error(response) == {
        "message": "invalid virtual key",
        "type": "authentication_error",
    }


def test_fastapi_missing_model_is_invalid_request_error(client: TestClient) -> None:
    response = client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "hi"}]},
        headers=ROOT_KEY_HEADER,
    )

    assert response.status_code == 400
    assert _error(response) == {
        "message": "missing or empty field: model",
        "type": "invalid_request_error",
    }


def test_fastapi_empty_messages_is_invalid_request_error(client: TestClient) -> None:
    response = client.post(
        "/v1/chat/completions",
        json={"model": "gpt-4o-mini", "messages": []},
        headers=ROOT_KEY_HEADER,
    )

    assert response.status_code == 400
    assert _error(response) == {
        "message": "missing or empty field: messages",
        "type": "invalid_request_error",
    }


def test_fastapi_non_object_body_is_invalid_request_error(client: TestClient) -> None:
    response = client.post(
        "/v1/chat/completions",
        content=b"[1]",
        headers={**ROOT_KEY_HEADER, "content-type": "application/json"},
    )

    assert response.status_code == 400
    error = _error(response)
    assert error["type"] == "invalid_request_error"
    assert error["message"] == "request body must be a JSON object"


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b'{"model":', id="truncated"),
        pytest.param(b"\xff\xfe{", id="not-utf8"),
        pytest.param(
            b'{"model":"gpt-4o-mini","messages":[{"role":"user","content":"\xff"}]}',
            id="not-utf8-value",
        ),
        pytest.param(b"[" * 200_000, id="too-deep"),
    ],
)
def test_fastapi_malformed_body_is_invalid_request_error(client: TestClient, raw: bytes) -> None:
    response = client.post("/v1/chat/completions", content=raw, headers=ROOT_KEY_HEADER)

    assert response.status_code == 400
    assert _error(response) == {
        "message": "request body must be a JSON object",
        "type": "invalid_request_error",
    }


def test_fastapi_unknown_model_is_invalid_request_error(client: TestClient) -> None:
    response = client.post(
        "/v1/chat/completions",
        json={"model": "totally-unknown-model", "messages": [{"role": "user", "content": "hi"}]},
        headers=ROOT_KEY_HEADER,
    )

    assert response.status_code == 400
    assert _error(response) == {
        "message": "Unknown model: totally-unknown-model",
        "type": "invalid_request_error",
    }


def test_fastapi_model_allow_list_is_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    store = _FakeStore({_hash_key(TENANT_KEY): _record(models=["other-model"])})
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    with TestClient(app) as test_client:
        response = test_client.post("/v1/chat/completions", json=BODY, headers=TENANT)

    assert response.status_code == 403
    assert _error(response) == {
        "message": "model not allowed for this key: local-writer",
        "type": "permission_error",
    }


def test_fastapi_token_budget_is_rate_limit_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_root(monkeypatch)
    store = _FakeStore(
        {_hash_key(TENANT_KEY): _record(models=None, max_budget=100.0, budget_used=100.0)}
    )
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)

    with TestClient(app) as test_client:
        response = test_client.post("/v1/chat/completions", json=BODY, headers=TENANT)

    assert response.status_code == 429
    assert _error(response) == {
        "message": "budget exceeded",
        "type": "rate_limit_error",
    }


def test_fastapi_missing_api_key_is_configuration_error(client: TestClient) -> None:
    response = client.post(
        "/v1/chat/completions",
        json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        headers=ROOT_KEY_HEADER,
    )

    assert response.status_code == 503
    error = _error(response)
    assert error["type"] == "configuration_error"
    assert error["message"] == ("no API key configured for provider opengateway.providers.openai")


def test_fastapi_stream_missing_api_key_is_configuration_error(client: TestClient) -> None:
    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
        headers=ROOT_KEY_HEADER,
    )

    assert response.status_code == 503
    assert "text/event-stream" not in response.headers.get("content-type", "")
    assert _error(response) == {
        "message": "no API key configured for provider opengateway.providers.openai",
        "type": "configuration_error",
    }


def test_fastapi_upstream_failure_is_upstream_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps([{"model": "local-writer", "primary": "opengateway.providers.fake"}]),
    )
    get_settings.cache_clear()

    async def _boom(*_args: object, **_kwargs: object) -> tuple[dict[str, object], str]:
        raise RuntimeError("primary failed")

    monkeypatch.setattr("opengateway.main.chat_with_fallback", _boom)

    response = client.post("/v1/chat/completions", json=BODY, headers=ROOT_KEY_HEADER)

    assert response.status_code == 502
    assert _error(response) == {
        "message": "upstream provider error",
        "type": "upstream_error",
        "code": "upstream_error",
    }


def test_fastapi_stream_upstream_failure_is_json_envelope(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps([{"model": "local-writer", "primary": "opengateway.providers.fake"}]),
    )
    get_settings.cache_clear()

    async def _boom(*_args: object, **_kwargs: object) -> Any:
        error: RuntimeError | None = RuntimeError("primary failed")
        if error is not None:
            raise error
        yield ""

    monkeypatch.setattr("opengateway.main.chat_stream_with_fallback", _boom)

    response = client.post(
        "/v1/chat/completions",
        json={**BODY, "stream": True},
        headers=ROOT_KEY_HEADER,
    )

    assert response.status_code == 502
    assert "text/event-stream" not in response.headers.get("content-type", "")
    assert _error(response) == {
        "message": "upstream provider error",
        "type": "upstream_error",
        "code": "upstream_error",
    }
