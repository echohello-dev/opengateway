"""Stable error-code taxonomy and retry contract (ADR-005, issue #127).

Covers the code table, the dialect-native envelopes, the retry headers,
request-id headers and the in-stream error event on both the FastAPI
server and the Python bridge the Mojo server calls.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.errors import (
    ERROR_CODES,
    UPSTREAM_MESSAGE,
    BudgetExceededError,
    GatewayError,
    InvalidApiKeyError,
    ProviderAdapterMissingError,
    ProviderNotConfiguredError,
    RateLimitedError,
    anthropic_error_body,
    error_body,
    gemini_error_body,
    openai_error_body,
    retry_headers,
    stream_error_frame,
    to_gateway_error,
)
from opengateway.main import app
from opengateway.mojo_bridge import error_response, handle_chat_completions

ROOT_KEY = "sk-root-good"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}
DOCS = Path(__file__).resolve().parent.parent / "docs" / "errors.md"
REQUEST_ID_HEADERS = ("x-request-id", "request-id", "x-og-request-id")


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from opengateway.mojo_bridge import auth as bridge_auth
    from opengateway.mojo_bridge.db import reset_store_cache
    from opengateway.mojo_bridge.ratelimit import reset_limiter_cache

    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    yield
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()


def _chat(**overrides: Any) -> dict[str, Any]:
    return {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}], **overrides}


def _bridge_error(envelope: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    return json.loads(envelope["body"])["error"], dict(envelope["headers"])


# ── The table ───────────────────────────────────────────────────────────────


def test_codes_are_snake_case_and_keyed_by_code() -> None:
    for code, spec in ERROR_CODES.items():
        assert re.fullmatch(r"[a-z][a-z0-9]*(_[a-z0-9]+)*", code), code
        assert spec.code == code
        assert 400 <= spec.status < 600


@pytest.mark.parametrize(
    ("code", "status", "retryable"),
    [
        ("rate_limited", 429, True),
        ("provider_unavailable", 503, True),
        ("invalid_upstream_response", 502, True),
        ("provider_timeout", 504, True),
        ("limits_unavailable", 503, True),
        ("continuation_unavailable", 503, True),
        ("budget_exceeded", 402, False),
        ("price_unavailable", 403, False),
        ("permission_denied", 403, False),
        ("model_not_found", 404, False),
        ("invalid_request", 400, False),
        ("invalid_json", 400, False),
        ("unsupported", 422, False),
        ("provider_not_served", 422, False),
        ("review_required", 409, False),
        ("invalid_api_key", 401, False),
        ("provider_not_configured", 503, False),
        ("provider_adapter_missing", 503, False),
    ],
)
def test_adr_005_status_and_retryability(code: str, status: int, retryable: bool) -> None:
    spec = ERROR_CODES[code]
    assert (spec.status, spec.retryable) == (status, retryable)


def test_docs_table_matches_code_table() -> None:
    """``docs/errors.md`` lists every code with the same status and retry flag."""
    rows: dict[str, tuple[int, bool]] = {}
    for line in DOCS.read_text().splitlines():
        match = re.match(r"\|\s*`([a-z_]+)`\s*\|\s*(\d{3})\s*\|\s*(yes|no)\s*\|", line)
        if match:
            rows[match.group(1)] = (int(match.group(2)), match.group(3) == "yes")
    expected = {code: (spec.status, spec.retryable) for code, spec in ERROR_CODES.items()}
    assert rows == expected


# ── Headers ─────────────────────────────────────────────────────────────────


def test_rate_limited_carries_retry_after_rounded_up() -> None:
    headers = retry_headers(RateLimitedError("slow down", retry_after_s=2.2))
    assert headers["retry-after"] == "3"
    assert headers["retry-after-ms"] == "2200"
    assert headers["x-should-retry"] == "true"
    assert headers["x-og-error-code"] == "rate_limited"


def test_rate_limited_without_hint_uses_default() -> None:
    headers = retry_headers(RateLimitedError("slow down"))
    assert headers["retry-after"] == "1"
    assert headers["retry-after-ms"] == "1000"


@pytest.mark.parametrize(
    ("code", "status"),
    [("budget_exceeded", 402), ("price_unavailable", 403)],
)
def test_quota_and_price_refusals_say_do_not_retry(code: str, status: int) -> None:
    error = GatewayError("no", code=code)
    headers = retry_headers(error)
    assert headers["x-should-retry"] == "false"
    assert "retry-after" not in headers

    envelope = error_response(error)
    body = json.loads(envelope["body"])["error"]
    assert (envelope["status"], body["code"]) == (status, code)
    assert dict(envelope["headers"])["x-should-retry"] == "false"


# ── Dialect envelopes ───────────────────────────────────────────────────────


def test_openai_envelope() -> None:
    assert openai_error_body(BudgetExceededError("budget exceeded")) == {
        "error": {
            "message": "budget exceeded",
            "type": "insufficient_quota",
            "param": None,
            "code": "budget_exceeded",
        }
    }


def test_anthropic_envelope() -> None:
    error = GatewayError("Unknown model: x", code="model_not_found")
    assert anthropic_error_body(error, request_id="req-1") == {
        "type": "error",
        "error": {
            "type": "not_found_error",
            "message": "Unknown model: x",
            "code": "model_not_found",
        },
        "request_id": "req-1",
    }
    assert error_body(RateLimitedError("slow"), "anthropic")["error"]["type"] == "rate_limit_error"


def test_gemini_envelope_keeps_numeric_code() -> None:
    body = gemini_error_body(InvalidApiKeyError("bad key"))
    assert body["error"]["code"] == 401
    assert body["error"]["status"] == "UNAUTHENTICATED"
    assert body["error"]["message"] == "bad key"
    assert body["error"]["details"] == [
        {
            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
            "reason": "invalid_api_key",
            "domain": "opengateway",
        }
    ]


def test_every_code_maps_in_every_dialect() -> None:
    for code in ERROR_CODES:
        error = GatewayError("m", code=code)
        assert error_body(error, "openai")["error"]["code"] == code
        assert error_body(error, "anthropic")["error"]["code"] == code
        assert error_body(error, "gemini")["error"]["details"][0]["reason"] == code


def test_stream_error_frames_are_dialect_native() -> None:
    error = GatewayError("upstream provider error", code="upstream_error")

    openai_frame = stream_error_frame(error, "openai")
    first, done = openai_frame.split("\n\n", 1)
    assert json.loads(first.removeprefix("data: ")) == openai_error_body(error)
    assert done == "data: [DONE]\n\n"

    anthropic_frame = stream_error_frame(error, "anthropic")
    event, data = anthropic_frame.rstrip("\n").split("\n")
    assert event == "event: error"
    assert json.loads(data.removeprefix("data: ")) == anthropic_error_body(error)

    gemini_frame = stream_error_frame(error, "gemini")
    assert gemini_frame.endswith("\n\n")
    assert json.loads(gemini_frame.removeprefix("data: ")) == gemini_error_body(error)


# ── Classification ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (PermissionError("missing or malformed authorization header"), "invalid_api_key"),
        (PermissionError("model not allowed for this key: x"), "permission_denied"),
        (PermissionError("cost budget exceeded: ..."), "budget_exceeded"),
        (PermissionError("rate limit exceeded: 2 rpm"), "rate_limited"),
        (ValueError("missing or empty field: model"), "invalid_request"),
        (ProviderAdapterMissingError("opengateway.providers.x"), "provider_adapter_missing"),
        (ProviderNotConfiguredError("opengateway.providers.x"), "provider_not_configured"),
        (RuntimeError("upstream provider x failed: secret detail"), "upstream_error"),
        (KeyError("boom"), "internal_error"),
    ],
)
def test_to_gateway_error(exc: Exception, code: str) -> None:
    error = to_gateway_error(exc)
    assert error.code == code
    if code in {"upstream_error", "internal_error"}:
        assert "secret" not in error.message


# ── Bridge (Mojo path) ──────────────────────────────────────────────────────


def test_bridge_authenticates_before_parsing_the_body() -> None:
    envelope = handle_chat_completions("not json", None)
    error, headers = _bridge_error(envelope)
    assert envelope["status"] == 401
    assert error["code"] == "invalid_api_key"
    assert headers["x-og-error-code"] == "invalid_api_key"


def test_bridge_unknown_model_needs_auth_first() -> None:
    body = json.dumps(_chat(model="totally-unknown-model"))
    assert handle_chat_completions(body, "Bearer nope")["status"] == 401
    envelope = handle_chat_completions(body, f"Bearer {ROOT_KEY}")
    error, _ = _bridge_error(envelope)
    assert envelope["status"] == 404
    assert error == {
        "message": "Unknown model: totally-unknown-model",
        "type": "invalid_request_error",
        "param": None,
        "code": "model_not_found",
    }


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("", "empty request body"),
        ("{not json", "request body must be a JSON object"),
        ("[1]", "request body must be a JSON object"),
    ],
)
def test_bridge_bad_json_is_invalid_json(raw: str, message: str) -> None:
    envelope = handle_chat_completions(raw, f"Bearer {ROOT_KEY}")
    error, _ = _bridge_error(envelope)
    assert envelope["status"] == 400
    assert (error["code"], error["message"]) == ("invalid_json", message)


def test_bridge_missing_messages_is_invalid_request() -> None:
    envelope = handle_chat_completions(json.dumps({"model": "gpt-4o"}), f"Bearer {ROOT_KEY}")
    error, _ = _bridge_error(envelope)
    assert envelope["status"] == 400
    assert error["code"] == "invalid_request"


def test_bridge_missing_provider_key_is_not_retryable() -> None:
    envelope = handle_chat_completions(json.dumps(_chat()), f"Bearer {ROOT_KEY}")
    error, headers = _bridge_error(envelope)
    assert envelope["status"] == 503
    assert error["code"] == "provider_not_configured"
    assert headers["x-should-retry"] == "false"


def test_bridge_rate_limit_carries_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    from opengateway.mojo_bridge.chat import _enforce_rate_limit

    class _Deny:
        def allow(self, key_id: str, rpm_limit: int) -> bool:
            return False

    monkeypatch.setattr("opengateway.mojo_bridge.ratelimit.get_limiter", lambda: _Deny())
    with pytest.raises(RateLimitedError) as info:
        _enforce_rate_limit("vk", 5)
    assert 0 < (info.value.retry_after_s or 0) <= 60
    headers = retry_headers(info.value)
    assert 1 <= int(headers["retry-after"]) <= 60


# ── FastAPI ─────────────────────────────────────────────────────────────────


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def test_fastapi_auth_runs_before_body_parsing(client: TestClient) -> None:
    response = client.post("/v1/chat/completions", content=b"{not json")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


def test_fastapi_empty_body_is_invalid_json(client: TestClient) -> None:
    response = client.post("/v1/chat/completions", content=b"", headers=ROOT)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_json"


def test_fastapi_unknown_route_and_method_are_coded(client: TestClient) -> None:
    missing = client.get("/v1/nope")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    assert missing.headers["x-og-error-code"] == "not_found"

    wrong_method = client.get("/v1/chat/completions")
    assert wrong_method.status_code == 405
    assert wrong_method.json()["error"]["code"] == "method_not_allowed"
    assert "allow" in wrong_method.headers


def test_fastapi_unhandled_error_is_coded_500_with_request_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(_model: str) -> Any:
        raise KeyError("boom")

    monkeypatch.setattr("opengateway.main.resolve_route", _boom)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        response = test_client.post(
            "/v1/chat/completions", json=_chat(), headers={**ROOT, "X-Request-Id": "crash-1"}
        )
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    for name in REQUEST_ID_HEADERS:
        assert response.headers[name] == "crash-1"


@pytest.mark.parametrize("path", ["/health", "/metrics", "/v1/chat/completions"])
def test_fastapi_request_id_headers_match(client: TestClient, path: str) -> None:
    if path == "/v1/chat/completions":
        response = client.post(path, json=_chat())
        assert response.status_code == 401
    else:
        response = client.get(path)
    values = {response.headers[name] for name in REQUEST_ID_HEADERS}
    assert len(values) == 1
    assert values.pop().startswith("req-")


def test_fastapi_request_id_echoes_inbound_on_errors(client: TestClient) -> None:
    response = client.post("/v1/chat/completions", json=_chat(), headers={"X-Request-Id": "abc"})
    assert response.status_code == 401
    for name in REQUEST_ID_HEADERS:
        assert response.headers[name] == "abc"
    assert response.headers.get_list("x-request-id") == ["abc"]


# ── Streaming errors end-to-end against the mock upstream ───────────────────


@pytest.fixture
def mock_upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    from tests import mock_upstream as upstream

    monkeypatch.setattr(upstream, "DELAY_S", 0.0)
    server = ThreadingHTTPServer(("127.0.0.1", 0), upstream.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    monkeypatch.setenv("OPENAI_API_KEY", "sk-mock")
    monkeypatch.setenv("OUTBOUND_ALLOW_PRIVATE_NETWORKS", "1")
    monkeypatch.setenv("OPENAI_BASE_URL", base_url)
    get_settings.cache_clear()
    try:
        yield base_url
    finally:
        server.shutdown()
        server.server_close()


def _drain(handle: Any) -> str:
    frames: list[str] = []
    for _ in range(200):
        code, payload = handle.next_chunk(2.0)
        if code == 2:
            return "".join(frames)
        frames.append(payload)
    raise AssertionError("stream never reached EOF")


def _assert_mid_stream_error(text: str) -> None:
    assert text.startswith("data: ")
    assert '"Hello"' in text.split("\n\n", 1)[0]
    failure = GatewayError(UPSTREAM_MESSAGE, code="upstream_unavailable")
    assert text.endswith(stream_error_frame(failure))
    assert text.count("data: [DONE]") == 1


def test_fastapi_mid_stream_failure_is_openai_error_event(mock_upstream: str) -> None:
    with TestClient(app) as test_client:
        response = test_client.post(
            "/v1/chat/completions",
            json=_chat(model="gpt-midstream-fail", stream=True),
            headers={**ROOT, "X-Request-Id": "stream-err"},
        )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    for name in REQUEST_ID_HEADERS:
        assert response.headers[name] == "stream-err"
    _assert_mid_stream_error(response.text)


def test_bridge_mid_stream_failure_is_openai_error_event(mock_upstream: str) -> None:
    envelope = handle_chat_completions(
        json.dumps(_chat(model="gpt-midstream-fail", stream=True)), f"Bearer {ROOT_KEY}"
    )
    assert envelope["status"] == 200
    _assert_mid_stream_error(_drain(envelope["handle"]))


def test_bridge_healthy_stream_ends_with_done(mock_upstream: str) -> None:
    envelope = handle_chat_completions(json.dumps(_chat(stream=True)), f"Bearer {ROOT_KEY}")
    assert envelope["status"] == 200
    text = _drain(envelope["handle"])
    assert '"error"' not in text
    assert text.endswith("data: [DONE]\n\n")
