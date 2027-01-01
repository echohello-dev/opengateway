"""Native Anthropic Messages API dialect (#129)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.main import app
from opengateway.mojo_bridge import (
    handle_http_request,
    handle_messages_count_tokens,
    handle_messages_request,
)
from tests.dialect_utils import (
    configure_route,
    drain_handle,
    install_fake_provider,
    parse_sse,
)

ROOT_KEY = "sk-root-good"
ANTHROPIC_HEADERS = {
    "x-api-key": ROOT_KEY,
    "anthropic-version": "2023-06-01",
}


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from opengateway.mojo_bridge import auth as bridge_auth
    from opengateway.mojo_bridge.db import reset_store_cache
    from opengateway.mojo_bridge.ratelimit import reset_limiter_cache
    from opengateway.traces import reset_observability_state, reset_trace_store_cache

    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    reset_trace_store_cache()
    reset_observability_state()
    yield
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    reset_trace_store_cache()
    reset_observability_state()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _messages_body(**overrides: Any) -> dict[str, Any]:
    return {
        "model": "claude-test",
        "max_tokens": 128,
        "messages": [{"role": "user", "content": "hi"}],
        **overrides,
    }


def test_anthropic_unary_translates_fields_and_response(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_anthropic_unary"
    received = install_fake_provider(monkeypatch, module, content="Hello")
    configure_route(monkeypatch, model="claude-test", module_name=module)
    response = client.post(
        "/v1/messages",
        headers=ANTHROPIC_HEADERS,
        json={
            "model": "claude-test",
            "max_tokens": 256,
            "system": [{"type": "text", "text": "system prompt"}],
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "hi"},
                        {"type": "text", "text": "there"},
                    ],
                }
            ],
            "tools": [
                {
                    "name": "lookup",
                    "description": "look",
                    "input_schema": {"type": "object", "properties": {}},
                }
            ],
            "tool_choice": {"type": "tool", "name": "lookup", "disable_parallel_tool_use": True},
            "thinking": {"type": "enabled", "budget_tokens": 4096},
            "stop_sequences": ["STOP"],
            "temperature": 0.2,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "message"
    assert payload["role"] == "assistant"
    assert payload["model"] == "claude-test"
    assert payload["content"] == [{"type": "text", "text": "Hello"}]
    assert payload["stop_reason"] == "end_turn"
    assert payload["usage"] == {"input_tokens": 3, "output_tokens": 2}
    assert len(received) == 1
    sent = received[0]
    assert sent.messages[0] == {"role": "system", "content": "system prompt"}
    assert sent.messages[1] == {"role": "user", "content": "hi\nthere"}
    assert sent.extra["tools"][0]["function"]["name"] == "lookup"
    assert sent.extra["tool_choice"] == {"type": "function", "function": {"name": "lookup"}}
    assert sent.extra["parallel_tool_calls"] is False
    assert sent.extra["reasoning_effort"] == "medium"
    assert sent.extra["stop"] == ["STOP"]
    assert sent.max_tokens == 256


def test_anthropic_tool_use_response(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    module = "opengateway.providers.fake_anthropic_tools"
    install_fake_provider(
        monkeypatch,
        module,
        tool_calls=[
            {
                "id": "toolu_1",
                "type": "function",
                "function": {"name": "lookup", "arguments": '{"q":"x"}'},
            }
        ],
    )
    configure_route(monkeypatch, model="claude-tools", module_name=module)
    response = client.post(
        "/v1/messages",
        headers=ANTHROPIC_HEADERS,
        json=_messages_body(model="claude-tools"),
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["stop_reason"] == "tool_use"
    assert payload["content"][0] == {
        "type": "tool_use",
        "id": "toolu_1",
        "name": "lookup",
        "input": {"q": "x"},
    }


def test_anthropic_auth_headers_rules(client: TestClient) -> None:
    body = _messages_body(model="gpt-4o-mini")
    missing = client.post("/v1/messages", json=body)
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "invalid_api_key"

    bearer = client.post(
        "/v1/messages",
        json=body,
        headers={"Authorization": f"Bearer {ROOT_KEY}", "anthropic-version": "2023-06-01"},
    )
    assert bearer.status_code in {200, 404, 503}
    assert bearer.status_code != 401

    both_match = client.post(
        "/v1/messages",
        json=body,
        headers={
            "x-api-key": ROOT_KEY,
            "Authorization": f"Bearer {ROOT_KEY}",
            "anthropic-version": "2023-06-01",
        },
    )
    assert both_match.status_code != 401

    mismatch = client.post(
        "/v1/messages",
        json=body,
        headers={
            "x-api-key": ROOT_KEY,
            "Authorization": "Bearer sk-other",
            "anthropic-version": "2023-06-01",
        },
    )
    assert mismatch.status_code == 401
    assert mismatch.json()["error"]["code"] == "invalid_api_key"


def test_anthropic_version_and_beta_validation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_anthropic_version"
    received = install_fake_provider(monkeypatch, module)
    configure_route(monkeypatch, model="claude-beta", module_name=module)
    body = _messages_body(model="claude-beta")
    missing = client.post("/v1/messages", json=body, headers={"x-api-key": ROOT_KEY})
    assert missing.status_code == 400
    error = missing.json()["error"]
    assert error["code"] == "invalid_request"
    assert "anthropic-version" in error["message"]

    wrong = client.post(
        "/v1/messages",
        json=body,
        headers={**ANTHROPIC_HEADERS, "anthropic-version": "2024-01-01"},
    )
    assert wrong.status_code == 400
    assert wrong.json()["error"]["code"] == "invalid_request"

    bad_beta = client.post(
        "/v1/messages",
        json=body,
        headers={**ANTHROPIC_HEADERS, "anthropic-beta": "bad beta!"},
    )
    assert bad_beta.status_code == 400
    assert bad_beta.json()["error"]["code"] == "invalid_request"

    good = client.post(
        "/v1/messages",
        json=body,
        headers={
            **ANTHROPIC_HEADERS,
            "anthropic-beta": "prompt-caching-2024-07-31,interleaved-thinking-2025-05-14",
        },
    )
    assert good.status_code == 200
    assert received[0].headers["anthropic-beta"] == (
        "prompt-caching-2024-07-31,interleaved-thinking-2025-05-14"
    )


@pytest.mark.parametrize("version", ["2023-06-01", "2026-10-21"])
@pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages/count_tokens"])
def test_supported_anthropic_versions_are_accepted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str, version: str
) -> None:
    module = "opengateway.providers.fake_anthropic_supported_version"
    install_fake_provider(monkeypatch, module)
    configure_route(monkeypatch, model="claude-versions", module_name=module)
    response = client.post(
        path,
        json=_messages_body(model="claude-versions"),
        headers={**ANTHROPIC_HEADERS, "anthropic-version": version},
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "payload",
    [
        {"messages": [{"role": "system", "content": "bad"}], "max_tokens": 10},
        {
            "messages": [{"role": "user", "content": [{"type": "unknown", "x": 1}]}],
            "max_tokens": 10,
        },
        {
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 10,
            "tools": [{"type": "computer_2024"}],
        },
    ],
)
def test_anthropic_invalid_roles_tools_blocks_return_400(
    client: TestClient, payload: dict[str, Any]
) -> None:
    response = client.post(
        "/v1/messages",
        headers=ANTHROPIC_HEADERS,
        json={"model": "claude-test", **payload},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["code"] == "invalid_request"


@pytest.mark.parametrize("server", ["fastapi", "bridge"])
def test_anthropic_streaming_lifecycle(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    module = "opengateway.providers.fake_anthropic_stream"
    install_fake_provider(monkeypatch, module, chunks=["Hel", "lo"])
    configure_route(monkeypatch, model="claude-stream", module_name=module)
    body = _messages_body(model="claude-stream", stream=True)
    if server == "fastapi":
        response = client.post("/v1/messages", json=body, headers=ANTHROPIC_HEADERS)
        assert response.status_code == 200
        text = response.text
    else:
        envelope = handle_messages_request(
            json.dumps(body),
            headers={"x-api-key": ROOT_KEY, "anthropic-version": "2023-06-01"},
        )
        assert envelope["status"] == 200
        text = drain_handle(envelope["handle"])
    events = parse_sse(text)
    names = [name for name, payload in events]
    assert names[0] == "message_start"
    assert "content_block_start" in names
    deltas = [p["delta"]["text"] for n, p in events if n == "content_block_delta"]
    assert deltas == ["Hel", "lo"]
    assert "content_block_stop" in names
    assert "message_delta" in names
    assert names[-1] == "message_stop"
    assert "[DONE]" not in text


def test_anthropic_streaming_structured_failure_uses_event_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_anthropic_bad_stream"
    install_fake_provider(monkeypatch, module, chunks=["not", " json"])
    configure_route(monkeypatch, model="claude-bad-stream", module_name=module)
    response = client.post(
        "/v1/messages",
        headers=ANTHROPIC_HEADERS,
        json=_messages_body(
            model="claude-bad-stream",
            stream=True,
            output_config={"format": {"type": "json_object"}},
        ),
    )
    assert response.status_code == 200
    events = parse_sse(response.text)
    assert events[-1][0] == "error"
    assert events[-1][1]["error"]["code"] == "structured_output_failed"
    assert "message_stop" not in response.text


def test_anthropic_streaming_mid_stream_error_event(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_anthropic_midstream"
    install_fake_provider(
        monkeypatch,
        module,
        chunks=["Hel", "lo"],
        stream_error_after_first=True,
    )
    configure_route(monkeypatch, model="claude-mid", module_name=module)
    response = client.post(
        "/v1/messages",
        headers=ANTHROPIC_HEADERS,
        json=_messages_body(model="claude-mid", stream=True),
    )
    assert response.status_code == 200
    events = parse_sse(response.text)
    assert events[-1][0] == "error"
    assert events[-1][1]["error"]["code"] == "upstream_error"


def test_anthropic_count_tokens_rate_limit_and_no_budget_spend(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_anthropic_count"
    install_fake_provider(monkeypatch, module)
    configure_route(monkeypatch, model="claude-count", module_name=module)
    body = {
        "model": "claude-count",
        "system": "be brief",
        "messages": [{"role": "user", "content": "count these tokens please"}],
    }
    response = client.post("/v1/messages/count_tokens", json=body, headers=ANTHROPIC_HEADERS)
    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload["input_tokens"], int)
    assert payload["input_tokens"] > 1

    # Rate limit is consumed on count_tokens (tenant key with an rpm limit).
    class _Deny:
        def allow(self, key_id: str, rpm_limit: int) -> bool:
            return False

    from opengateway.mojo_bridge import handle_messages_count_tokens
    from opengateway.mojo_bridge.auth import _hash_key

    class _Store:
        def __init__(self) -> None:
            self.recorded: list[tuple[str, int]] = []

        def lookup(self, key_hash: str) -> Any:
            from opengateway.mojo_bridge.db import VirtualKeyRecord

            return VirtualKeyRecord(
                key_id="vk_count",
                name="count",
                is_admin=False,
                models=None,
                max_budget=None,
                budget_used=0.0,
                tpm_limit=None,
                rpm_limit=5,
            )

        def record_usage(self, key_id: str, total_tokens: int) -> None:
            self.recorded.append((key_id, total_tokens))

    store = _Store()
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    monkeypatch.setattr("opengateway.mojo_bridge.ratelimit.get_limiter", lambda: _Deny())
    tenant_headers = {
        "x-api-key": "sk-og-tenant",
        "anthropic-version": "2023-06-01",
        **{},
    }
    limited = client.post(
        "/v1/messages/count_tokens",
        json=body,
        headers={"x-api-key": "sk-og-tenant", "anthropic-version": "2023-06-01"},
    )
    assert limited.status_code == 429
    assert limited.json()["type"] == "error"
    assert limited.json()["error"]["code"] == "rate_limited"

    # No usage is recorded by count_tokens.
    monkeypatch.setattr("opengateway.mojo_bridge.ratelimit.get_limiter", lambda: None)
    envelope = handle_messages_count_tokens(
        json.dumps(body),
        headers=tenant_headers,
    )
    assert envelope["status"] == 200
    assert store.recorded == []
    assert _hash_key("sk-og-tenant")


def test_anthropic_fidelity_strict_names_thinking(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_anthropic_fidelity"
    install_fake_provider(monkeypatch, module)
    configure_route(
        monkeypatch,
        model="claude-fidelity",
        module_name=module,
        capabilities={"reasoning": False, "tools": False},
    )
    body = _messages_body(
        model="claude-fidelity",
        thinking={"type": "enabled", "budget_tokens": 2048},
    )
    strict = client.post(
        "/v1/messages",
        headers={**ANTHROPIC_HEADERS, "x-og-fidelity": "strict"},
        json=body,
    )
    assert strict.status_code == 422
    error = strict.json()["error"]
    assert error["code"] == "unsupported"
    assert error["param"] == "thinking"
    degraded = client.post("/v1/messages", headers=ANTHROPIC_HEADERS, json=body)
    assert degraded.status_code == 200
    report = json.loads(degraded.headers["x-og-degradation"])
    assert report["changes"][0]["field"] == "thinking"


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


def test_anthropic_against_mock_upstream_both_servers(
    client: TestClient, mock_upstream: str
) -> None:
    body = _messages_body(model="gpt-4o-mini")
    unary = client.post("/v1/messages", json=body, headers=ANTHROPIC_HEADERS)
    assert unary.status_code == 200
    assert unary.json()["content"][0]["text"] == "Hello, streaming world!"
    stream = client.post(
        "/v1/messages",
        json={**body, "stream": True},
        headers=ANTHROPIC_HEADERS,
    )
    assert stream.status_code == 200
    assert "message_start" in stream.text
    assert "message_stop" in stream.text
    count = client.post(
        "/v1/messages/count_tokens",
        json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
        headers=ANTHROPIC_HEADERS,
    )
    assert count.status_code == 200
    assert "input_tokens" in count.json()

    bridge = handle_http_request(
        "POST",
        "/v1/messages",
        json.dumps(body),
        x_api_key=ROOT_KEY,
        anthropic_version="2023-06-01",
    )
    assert bridge["status"] == 200
    assert json.loads(bridge["body"])["content"][0]["text"] == "Hello, streaming world!"
    bridge_stream = handle_http_request(
        "POST",
        "/v1/messages",
        json.dumps({**body, "stream": True}),
        x_api_key=ROOT_KEY,
        anthropic_version="2023-06-01",
    )
    text = drain_handle(bridge_stream["handle"])
    assert "message_start" in text and "message_stop" in text
    bridge_count = handle_messages_count_tokens(
        json.dumps({"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}),
        headers={"x-api-key": ROOT_KEY, "anthropic-version": "2023-06-01"},
    )
    assert bridge_count["status"] == 200
