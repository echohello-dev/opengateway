"""JSON chat completion log on the FastAPI server and the Mojo bridge."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import RouteRule, get_settings
from opengateway.main import app
from opengateway.mojo_bridge import handle_chat, handle_chat_stream
from opengateway.request_log import usage_cost_usd
from tests.test_mojo_bridge import _drain_stream, _register_fake_provider

ROOT = {"Authorization": "Bearer sk-root-change-me"}
SECRET = "sk-secret-token-value"
_USAGE = {"prompt_tokens": 1000, "completion_tokens": 1000, "total_tokens": 2000}
_PRICED_ROUTE = {
    "model": "local-writer",
    "primary": "opengateway.providers.fake",
    "input_price_per_1k": 3,
    "output_price_per_1k": 6,
}


@pytest.fixture(autouse=True)
def _dev_root_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests boot the app with a throwaway root key."""
    monkeypatch.setenv("OG_ALLOW_INSECURE_DEV_DEFAULTS", "1")


def _chat_logs(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    captured = capsys.readouterr()
    found: list[dict[str, Any]] = []
    for line in (captured.out + captured.err).splitlines():
        start = line.find('{"event":"chat_completion"')
        if start == -1:
            continue
        found.append(json.loads(line[start:]))
    return found


def _priced_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROUTES_JSON", json.dumps([_PRICED_ROUTE]))
    get_settings.cache_clear()


def test_usage_cost_uses_actual_tokens() -> None:
    route = RouteRule(
        model="priced",
        primary="openai",
        input_price_per_1k=3,
        output_price_per_1k=6,
    )
    assert usage_cost_usd(route, _USAGE) == 9.0
    assert usage_cost_usd(route, None) is None
    assert usage_cost_usd(RouteRule(model="free", primary="openai"), _USAGE) is None


def test_handle_chat_logs_priced_usage_without_the_bearer(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    _priced_env(monkeypatch)
    _register_fake_provider(["hi"], usage=_USAGE)

    envelope = handle_chat(
        body={"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]},
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.fake",
    )

    assert envelope["status"] == 200
    logs = _chat_logs(capsys)
    assert len(logs) == 1
    record = logs[0]
    assert record["key_id"] == "root"
    assert record["model"] == "local-writer"
    assert record["status"] == 200
    assert record["stream"] is False
    assert record["prompt_tokens"] == 1000
    assert record["completion_tokens"] == 1000
    assert record["total_tokens"] == 2000
    assert record["cost_usd"] == 9.0
    assert record["latency_ms"] >= 0
    assert "sk-root-good" not in json.dumps(record)
    assert "hi" not in json.dumps(record)


def test_handle_chat_logs_rejected_token_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    get_settings.cache_clear()

    envelope = handle_chat(
        body={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        authorization=f"Bearer {SECRET}",
        provider_module="opengateway.providers.openai",
    )

    assert envelope["status"] == 401
    logs = _chat_logs(capsys)
    assert len(logs) == 1
    assert logs[0]["status"] == 401
    assert logs[0]["key_id"] == ""
    assert logs[0]["model"] == "gpt-4o-mini"
    assert logs[0]["stream"] is False
    assert logs[0]["total_tokens"] == 0
    assert logs[0]["cost_usd"] is None
    assert SECRET not in json.dumps(logs[0])


def test_handle_chat_stream_logs_when_the_pump_finishes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    _priced_env(monkeypatch)
    _register_fake_provider(["Hi"], usage=_USAGE)

    envelope = handle_chat_stream(
        body={
            "model": "local-writer",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
        authorization="Bearer sk-root-good",
        provider_module="opengateway.providers.fake",
    )

    assert envelope["status"] == 200
    frames = _drain_stream(envelope["handle"])
    assert frames[-1] == "data: [DONE]\n\n"
    logs = _chat_logs(capsys)
    assert len(logs) == 1
    assert logs[0]["stream"] is True
    assert logs[0]["status"] == 200
    assert logs[0]["key_id"] == "root"
    assert logs[0]["model"] == "local-writer"
    assert logs[0]["total_tokens"] == 2000
    assert logs[0]["cost_usd"] == 9.0
    assert "sk-root-good" not in json.dumps(logs[0])


def test_handle_chat_stream_logs_auth_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ROOT_KEY", "sk-root-good")
    get_settings.cache_clear()

    envelope = handle_chat_stream(
        body={
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
        authorization=None,
        provider_module="opengateway.providers.openai",
    )

    assert envelope["status"] == 401
    logs = _chat_logs(capsys)
    assert len(logs) == 1
    assert logs[0]["status"] == 401
    assert logs[0]["stream"] is True
    assert logs[0]["model"] == "gpt-4o-mini"
    assert logs[0]["key_id"] == ""


def test_fastapi_logs_priced_usage(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _priced_env(monkeypatch)
    _register_fake_provider(["hi"], usage=_USAGE)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "local-writer", "messages": [{"role": "user", "content": "hi"}]},
            headers=ROOT,
        )

    assert response.status_code == 200
    logs = _chat_logs(capsys)
    assert len(logs) == 1
    assert logs[0]["key_id"] == "root"
    assert logs[0]["model"] == "local-writer"
    assert logs[0]["status"] == 200
    assert logs[0]["stream"] is False
    assert logs[0]["cost_usd"] == 9.0
    assert logs[0]["total_tokens"] == 2000
    assert "sk-root-change-me" not in json.dumps(logs[0])


def test_fastapi_stream_logs_when_the_body_is_consumed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _priced_env(monkeypatch)
    _register_fake_provider(["Hi"], usage=_USAGE)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "local-writer",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            headers=ROOT,
        )
        body = response.text

    assert response.status_code == 200
    assert "data: [DONE]" in body
    logs = _chat_logs(capsys)
    assert len(logs) == 1
    assert logs[0]["stream"] is True
    assert logs[0]["status"] == 200
    assert logs[0]["total_tokens"] == 2000
    assert logs[0]["cost_usd"] == 9.0


def test_fastapi_missing_token_logs_before_the_body(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            headers={"Authorization": f"Bearer {SECRET}"},
        )

    assert response.status_code == 401
    logs = _chat_logs(capsys)
    assert len(logs) == 1
    assert logs[0]["status"] == 401
    assert logs[0]["key_id"] == ""
    assert logs[0]["model"] == ""
    assert logs[0]["stream"] is False
    assert SECRET not in json.dumps(logs[0])
    assert "gpt-4o-mini" not in json.dumps(logs[0])


def test_fastapi_unknown_model_logs_the_model(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "totally-unknown-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers=ROOT,
        )

    assert response.status_code == 404
    logs = _chat_logs(capsys)
    assert len(logs) == 1
    assert logs[0]["status"] == 404
    assert logs[0]["model"] == "totally-unknown-model"
    assert logs[0]["key_id"] == "root"
    assert logs[0]["cost_usd"] is None
    assert logs[0]["total_tokens"] == 0
    assert "sk-root-change-me" not in json.dumps(logs[0])


def test_health_and_metrics_are_not_chat_logs(capsys: pytest.CaptureFixture[str]) -> None:
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert _chat_logs(capsys) == []
