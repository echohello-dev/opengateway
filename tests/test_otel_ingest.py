"""OTLP/HTTP ingest endpoint with write-only token (#142)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.main import app
from opengateway.traces import get_trace, list_traces, reset_observability_state

ROOT_KEY = "sk-root-ingest-admin-9876"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}
INGEST_TOKEN = "og-ingest-write-only-secret"
INGEST = {"Authorization": f"Bearer {INGEST_TOKEN}"}


def _otlp_span(
    *,
    request_id: str = "external-req-1",
    trace_id: str = "a" * 32,
    span_id: str = "b" * 16,
) -> dict[str, Any]:
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "external-sdk"}}
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "test-sdk", "version": "1.0"},
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": span_id,
                                "name": "llm openai/gpt-4o-mini",
                                "kind": 3,
                                "startTimeUnixNano": "1767225600000000000",
                                "endTimeUnixNano": "1767225601500000000",
                                "attributes": [
                                    {
                                        "key": "gateway.request_id",
                                        "value": {"stringValue": request_id},
                                    },
                                    {
                                        "key": "gen_ai.request.model",
                                        "value": {"stringValue": "gpt-4o-mini"},
                                    },
                                    {
                                        "key": "gen_ai.provider.name",
                                        "value": {"stringValue": "openai"},
                                    },
                                    {
                                        "key": "gen_ai.usage.input_tokens",
                                        "value": {"intValue": "12"},
                                    },
                                    {
                                        "key": "gen_ai.usage.output_tokens",
                                        "value": {"intValue": "4"},
                                    },
                                    {
                                        "key": "gateway.session_id",
                                        "value": {"stringValue": "ext-session"},
                                    },
                                    {
                                        "key": "gateway.tags",
                                        "value": {
                                            "arrayValue": {
                                                "values": [
                                                    {"stringValue": "external"},
                                                    {"stringValue": "sdk"},
                                                ]
                                            }
                                        },
                                    },
                                    {
                                        "key": "gateway.prompt_text",
                                        "value": {"stringValue": "hello from sdk"},
                                    },
                                ],
                                "status": {"code": 1},
                            }
                        ],
                    }
                ],
            }
        ]
    }


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv("TRACE_INGEST_TOKEN", INGEST_TOKEN)
    get_settings.cache_clear()
    reset_observability_state()
    yield
    reset_observability_state()
    get_settings.cache_clear()


def _post_traces(
    payload: Any,
    headers: dict[str, str] | None = None,
    *,
    raw: bytes | None = None,
) -> Any:
    with TestClient(app) as client:
        if raw is not None:
            return client.post(
                "/observability/v1/traces",
                content=raw,
                headers={"Content-Type": "application/json", **(headers or {})},
            )
        return client.post(
            "/observability/v1/traces",
            json=payload,
            headers=headers or {},
        )


def test_ingest_token_writes_span_into_trace_store() -> None:
    response = _post_traces(_otlp_span(), INGEST)
    assert response.status_code == 200
    body = response.json()
    assert body["accepted"] == 1
    assert body["rejected"] == 0

    listed = list_traces(limit=10)
    assert len(listed) == 1
    record = get_trace("otlp:" + "a" * 32 + ":" + "b" * 16)
    assert record is not None
    assert record["source"] == "otlp"
    assert record["request_id"] == "external-req-1"
    assert record["trace_id"] == "a" * 32
    assert record["span_id"] == "b" * 16
    assert record["model"] == "gpt-4o-mini"
    assert record["provider"] == "openai"
    assert record["session_id"] == "ext-session"
    assert record["tags"] == ["external", "sdk"]
    assert record["prompt_tokens"] == 12
    assert record["completion_tokens"] == 4
    assert record["total_tokens"] == 16
    # Server text-capture policy is authoritative for ingest too.
    assert record["prompt_text"] is None
    assert record["text_captured"] is False
    assert "hello from sdk" not in json.dumps(record)
    assert record["otlp"]["span"]["name"] == "llm openai/gpt-4o-mini"
    assert record["otlp"]["resource"]["service.name"] == "external-sdk"
    assert "prompt_text" not in listed[0]


def test_ingest_multiple_spans_are_stored_individually() -> None:
    payload = _otlp_span(request_id="shared-req", trace_id="c" * 32, span_id="1" * 16)
    second = _otlp_span(request_id="shared-req", trace_id="c" * 32, span_id="2" * 16)
    payload["resourceSpans"][0]["scopeSpans"][0]["spans"].append(
        second["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    )
    response = _post_traces(payload, INGEST)
    assert response.status_code == 200
    assert response.json()["accepted"] == 2
    records = list_traces(limit=10)
    assert len(records) == 2
    assert {record["request_id"] for record in records} == {"shared-req"}


def test_ingest_token_cannot_read_any_route() -> None:
    assert _post_traces(_otlp_span(), INGEST).status_code == 200
    with TestClient(app) as client:
        assert client.get("/observability/traces", headers=INGEST).status_code == 401
        assert client.get("/observability/traces/x", headers=INGEST).status_code == 401
        assert client.get("/admin/v1/audit", headers=INGEST).status_code == 401
        assert client.get("/observability/status", headers=INGEST).status_code == 200
        admin = client.get("/observability/traces", headers=ROOT)
        assert admin.status_code == 200
        assert admin.json()["count"] == 1


def test_ingest_rejects_missing_or_wrong_token() -> None:
    assert _post_traces(_otlp_span(), None).status_code == 401
    wrong = {"Authorization": "Bearer wrong-token"}
    response = _post_traces(_otlp_span(), wrong)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"
    # The admin key is not an ingest token either.
    admin = _post_traces(_otlp_span(), ROOT)
    assert admin.status_code == 401


def test_ingest_route_rejected_when_recording_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACE_ENABLED", "false")
    get_settings.cache_clear()
    response = _post_traces(_otlp_span(), INGEST)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert list_traces(limit=10) == []


def test_ingest_route_disabled_when_runtime_toggle_off() -> None:
    with TestClient(app) as client:
        assert (
            client.post(
                "/observability/trace-recording",
                json={"enabled": False},
                headers=ROOT,
            ).status_code
            == 200
        )
        response = client.post("/observability/v1/traces", json=_otlp_span(), headers=INGEST)
        assert response.status_code == 404


def test_ingest_requires_configured_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRACE_INGEST_TOKEN", raising=False)
    get_settings.cache_clear()
    response = _post_traces(_otlp_span(), INGEST)
    assert response.status_code == 401


def test_ingest_validation_returns_400() -> None:
    with TestClient(app) as client:
        missing = client.post(
            "/observability/v1/traces",
            json={"resourceSpans": "not-a-list"},
            headers=INGEST,
        )
        assert missing.status_code == 400
        assert missing.json()["error"]["code"] == "invalid_request"

        empty = client.post("/observability/v1/traces", json={}, headers=INGEST)
        assert empty.status_code == 400

        bad_span = _otlp_span()
        del bad_span["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["traceId"]
        no_trace = client.post("/observability/v1/traces", json=bad_span, headers=INGEST)
        assert no_trace.status_code == 400
        assert no_trace.json()["error"]["code"] == "invalid_request"

        invalid_json = client.post(
            "/observability/v1/traces",
            content=b"{not json",
            headers={"Content-Type": "application/json", **INGEST},
        )
        assert invalid_json.status_code == 400
        assert invalid_json.json()["error"]["code"] == "invalid_json"


def test_empty_resource_spans_is_valid_and_stores_nothing() -> None:
    response = _post_traces({"resourceSpans": []}, INGEST)
    assert response.status_code == 200
    assert response.json()["accepted"] == 0
    assert list_traces(limit=10) == []


def test_ingest_does_not_re_export(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(
        "opengateway.otel.export_trace", lambda *args, **kwargs: calls.append(1) or True
    )
    assert _post_traces(_otlp_span(), INGEST).status_code == 200
    assert calls == []


def test_ingest_respects_text_capture_policy_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRACE_CAPTURE_TEXT", "true")
    get_settings.cache_clear()
    response = _post_traces(_otlp_span(), INGEST)
    assert response.status_code == 200
    record = get_trace("otlp:" + "a" * 32 + ":" + "b" * 16)
    assert record is not None
    assert record["text_captured"] is True
    assert record["prompt_text"] == "hello from sdk"
    assert record["otlp"]["span"]["name"] == "llm openai/gpt-4o-mini"


def test_ingest_enforces_server_workspace_identity_and_ignores_client_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _otlp_span()
    attributes = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
    attributes.extend(
        [
            {"key": "gateway.workspace", "value": {"stringValue": "ws-victim"}},
            {"key": "gateway.key_id", "value": {"stringValue": "forged-key"}},
            {"key": "gateway.cost_usd", "value": {"doubleValue": 999.0}},
        ]
    )
    response = _post_traces(payload, INGEST)
    assert response.status_code == 200
    record = get_trace("otlp:" + "a" * 32 + ":" + "b" * 16)
    assert record is not None
    assert record["workspace"] is None
    assert record["key_id"] is None
    assert record["cost_usd"] == 0.0

    monkeypatch.setenv("TRACE_INGEST_WORKSPACE_ID", "ws-own")
    get_settings.cache_clear()
    payload_2 = _otlp_span(trace_id="d" * 32, span_id="e" * 16)
    payload_2["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"].append(
        {"key": "gateway.workspace", "value": {"stringValue": "ws-victim"}}
    )
    response = _post_traces(payload_2, INGEST)
    assert response.status_code == 200
    record = get_trace("otlp:" + "d" * 32 + ":" + "e" * 16)
    assert record is not None
    assert record["workspace"] == "ws-own"


def test_ingest_rejects_oversized_or_excessively_nested_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_JSON_BODY_BYTES", "512")
    get_settings.cache_clear()
    oversized = _post_traces(_otlp_span(), INGEST)
    assert oversized.status_code == 400
    assert oversized.json()["error"]["code"] == "invalid_request"

    monkeypatch.setenv("MAX_JSON_BODY_BYTES", "1048576")
    get_settings.cache_clear()
    payload = _otlp_span()
    attributes = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
    attributes.extend({"key": f"extra.{i}", "value": {"stringValue": "x"}} for i in range(150))
    too_many = _post_traces(payload, INGEST)
    assert too_many.status_code == 400
    assert too_many.json()["error"]["code"] == "invalid_request"

    long_payload = _otlp_span()
    long_payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"].append(
        {"key": "gateway.project", "value": {"stringValue": "x" * 9000}}
    )
    assert _post_traces(long_payload, INGEST).status_code == 400

    nested = _otlp_span()
    value: dict[str, Any] = {"stringValue": "leaf"}
    for _ in range(12):
        value = {"arrayValue": {"values": [value]}}
    nested["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"].append(
        {"key": "nested", "value": value}
    )
    nested_response = _post_traces(nested, INGEST)
    assert nested_response.status_code == 400
    assert nested_response.json()["error"]["code"] == "invalid_request"
