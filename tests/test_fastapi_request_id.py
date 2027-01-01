"""FastAPI echoes or generates X-Request-Id (issue #87)."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.main import app
from opengateway.request_id import request_id_from_headers

ROOT = {"Authorization": "Bearer sk-root-test-secure-key-1234"}


@pytest.fixture(autouse=True)
def _secure_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-test-secure-key-1234")
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def test_inbound_id_is_returned_unchanged() -> None:
    headers = [(b"x-request-id", b"abc-123")]
    assert request_id_from_headers(headers) == "abc-123"


def test_empty_or_missing_id_uses_the_counter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "perf_counter_ns", lambda: 42)
    assert request_id_from_headers([]) == "req-42"
    assert request_id_from_headers([(b"x-request-id", b"")]) == "req-42"


def test_health_echoes_inbound_request_id(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-Id": "abc-123"})

    assert response.status_code == 200
    assert response.headers["x-request-id"] == "abc-123"


def test_health_generates_request_id_when_absent(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    generated = response.headers["x-request-id"]
    assert generated.startswith("req-")
    assert generated.removeprefix("req-").isdigit()


def test_metrics_and_auth_error_carry_request_id(client: TestClient) -> None:
    metrics = client.get("/metrics", headers={"X-Request-Id": "metrics-1"})
    denied = client.post(
        "/v1/chat/completions",
        json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert metrics.status_code == 200
    assert metrics.headers["x-request-id"] == "metrics-1"
    assert denied.status_code == 401
    assert denied.headers["x-request-id"].startswith("req-")


def test_streaming_response_echoes_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    import opengateway.providers.openai as openai_mod
    from opengateway.providers.base import BaseProvider

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    class _Frames(BaseProvider):
        async def chat_stream(self, request: object):
            yield '{"choices":[{"delta":{"content":"hi"}}]}'

    monkeypatch.setattr(openai_mod, "OpenAIProvider", _Frames)

    with TestClient(app) as streaming:
        response = streaming.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            headers={**ROOT, "X-Request-Id": "stream-9"},
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-request-id"] == "stream-9"
    assert response.text.startswith("data: ")
