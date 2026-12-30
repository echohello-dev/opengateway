"""OpenAI Responses API dialect (#128)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.main import app
from opengateway.mojo_bridge import handle_http_request, handle_responses_request
from tests.dialect_utils import (
    configure_route,
    drain_handle,
    install_fake_provider,
    parse_sse,
)

ROOT_KEY = "sk-root-good"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from opengateway.mojo_bridge import auth as bridge_auth
    from opengateway.mojo_bridge.db import reset_store_cache
    from opengateway.mojo_bridge.ratelimit import reset_limiter_cache
    from opengateway.response_store import reset_response_store_cache
    from opengateway.traces import reset_observability_state, reset_trace_store_cache

    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    reset_response_store_cache()
    reset_trace_store_cache()
    reset_observability_state()
    yield
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    reset_response_store_cache()
    reset_trace_store_cache()
    reset_observability_state()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def test_responses_unary_translates_input_instructions_tools_reasoning_and_format(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_responses_unary"
    received = install_fake_provider(monkeypatch, module, content='{"answer":"yes"}')
    configure_route(monkeypatch, model="resp-model", module_name=module)
    response = client.post(
        "/v1/responses",
        headers=ROOT,
        json={
            "model": "resp-model",
            "instructions": "be concise",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
            "tools": [
                {
                    "type": "function",
                    "name": "lookup",
                    "description": "look",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            "tool_choice": {"type": "function", "name": "lookup"},
            "reasoning": {"effort": "high"},
            "max_output_tokens": 128,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "answer",
                    "schema": {
                        "type": "object",
                        "required": ["answer"],
                        "properties": {"answer": {"type": "string"}},
                    },
                }
            },
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["object"] == "response"
    assert payload["status"] == "completed"
    assert payload["model"] == "resp-model"
    assert payload["output"][0]["type"] == "message"
    assert payload["output"][0]["content"][0]["text"] == '{"answer":"yes"}'
    assert payload["usage"]["input_tokens"] == 3
    assert payload["usage"]["output_tokens"] == 2
    assert len(received) == 1
    sent = received[0]
    assert sent.messages[0] == {"role": "system", "content": "be concise"}
    assert sent.messages[1]["role"] == "user"
    assert sent.max_tokens == 128
    assert sent.extra["reasoning_effort"] == "high"
    assert sent.extra["tools"][0]["function"]["name"] == "lookup"
    assert sent.extra["tool_choice"] == {"type": "function", "function": {"name": "lookup"}}
    assert sent.extra["response_format"]["type"] == "json_schema"


def test_responses_auth_is_bearer_only(client: TestClient) -> None:
    missing = client.post("/v1/responses", json={"model": "gpt-4o-mini", "input": "hi"})
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "invalid_api_key"
    x_api_key = client.post(
        "/v1/responses",
        json={"model": "gpt-4o-mini", "input": "hi"},
        headers={"x-api-key": ROOT_KEY},
    )
    assert x_api_key.status_code == 401
    x_goog = client.post(
        "/v1/responses",
        json={"model": "gpt-4o-mini", "input": "hi"},
        headers={"x-goog-api-key": ROOT_KEY},
    )
    assert x_goog.status_code == 401


@pytest.mark.parametrize("server", ["fastapi", "bridge"])
def test_responses_streaming_lifecycle_no_done(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    module = "opengateway.providers.fake_responses_stream"
    install_fake_provider(monkeypatch, module, chunks=["Hel", "lo"])
    configure_route(monkeypatch, model="resp-stream", module_name=module)
    body = {"model": "resp-stream", "input": "hi", "stream": True}
    if server == "fastapi":
        response = client.post("/v1/responses", json=body, headers=ROOT)
        assert response.status_code == 200
        text = response.text
    else:
        envelope = handle_responses_request(json.dumps(body), f"Bearer {ROOT_KEY}")
        assert envelope["status"] == 200
        text = drain_handle(envelope["handle"])
    events = parse_sse(text)
    names = [name for name, _ in events]
    assert names[0] == "response.created"
    assert "response.in_progress" in names
    assert "response.output_item.added" in names
    assert "response.content_part.added" in names
    assert names.count("response.output_text.delta") == 2
    assert "response.output_text.done" in names
    assert "response.content_part.done" in names
    assert "response.output_item.done" in names
    assert names[-1] == "response.completed"
    assert "[DONE]" not in text
    completed = events[-1][1]["response"]
    assert completed["output"][0]["content"][0]["text"] == "Hello"
    assert completed["usage"]["total_tokens"] == 5


def test_responses_fidelity_strict_and_best_effort(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_responses_fidelity"
    install_fake_provider(monkeypatch, module)
    configure_route(
        monkeypatch,
        model="resp-fidelity",
        module_name=module,
        capabilities={"reasoning": False, "tools": False, "structured_output": False},
    )
    body = {
        "model": "resp-fidelity",
        "input": "hi",
        "reasoning": {"effort": "high"},
        "tools": [{"type": "function", "name": "lookup", "parameters": {}}],
    }
    strict = client.post(
        "/v1/responses",
        json=body,
        headers={**ROOT, "x-og-fidelity": "strict"},
    )
    assert strict.status_code == 422
    assert strict.json()["error"]["code"] == "unsupported"
    assert strict.json()["error"]["param"] in {"reasoning", "tools"}

    degraded = client.post("/v1/responses", json=body, headers=ROOT)
    assert degraded.status_code == 200
    report = json.loads(degraded.headers["x-og-degradation"])
    fields = {item["field"] for item in report["changes"]}
    assert {"reasoning", "tools"} <= fields


def test_responses_previous_response_id_and_store_false(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_responses_store"
    received = install_fake_provider(monkeypatch, module, content="answer")
    configure_route(monkeypatch, model="resp-store", module_name=module)
    first = client.post(
        "/v1/responses",
        json={"model": "resp-store", "input": "first question"},
        headers=ROOT,
    )
    assert first.status_code == 200
    response_id = first.json()["id"]
    assert response_id.startswith("resp_")

    second = client.post(
        "/v1/responses",
        json={
            "model": "resp-store",
            "input": "second question",
            "previous_response_id": response_id,
        },
        headers=ROOT,
    )
    assert second.status_code == 200
    assert len(received) == 2
    roles = [m["role"] for m in received[1].messages]
    assert roles == ["user", "assistant", "user"]
    assert received[1].messages[0]["content"] == "first question"
    assert received[1].messages[1]["content"] == "answer"
    assert received[1].messages[2]["content"] == "second question"

    no_store = client.post(
        "/v1/responses",
        json={"model": "resp-store", "input": "ephemeral", "store": False},
        headers=ROOT,
    )
    assert no_store.status_code == 200
    missing = client.post(
        "/v1/responses",
        json={
            "model": "resp-store",
            "input": "continue?",
            "previous_response_id": no_store.json()["id"],
        },
        headers=ROOT,
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


def test_responses_ttl_configurable(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    module = "opengateway.providers.fake_responses_ttl"
    install_fake_provider(monkeypatch, module, content="answer")
    configure_route(monkeypatch, model="resp-ttl", module_name=module)
    monkeypatch.setenv("RESPONSE_STORE_TTL_SECONDS", "0")
    get_settings.cache_clear()
    first = client.post(
        "/v1/responses",
        json={"model": "resp-ttl", "input": "first"},
        headers=ROOT,
    )
    assert first.status_code == 200
    expired = client.post(
        "/v1/responses",
        json={
            "model": "resp-ttl",
            "input": "second",
            "previous_response_id": first.json()["id"],
        },
        headers=ROOT,
    )
    assert expired.status_code == 404


def test_responses_stored_management_endpoints_return_404(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_responses_manage"
    install_fake_provider(monkeypatch, module)
    configure_route(monkeypatch, model="resp-manage", module_name=module)
    created = client.post(
        "/v1/responses",
        json={"model": "resp-manage", "input": "hi"},
        headers=ROOT,
    )
    rid = created.json()["id"]
    for method, path in [
        ("GET", f"/v1/responses/{rid}"),
        ("DELETE", f"/v1/responses/{rid}"),
        ("GET", f"/v1/responses/{rid}/input_items"),
    ]:
        response = client.request(method, path, headers=ROOT)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
    bridge = handle_http_request(
        "GET", f"/v1/responses/{rid}", "", authorization=f"Bearer {ROOT_KEY}"
    )
    assert bridge["status"] == 404
    assert json.loads(bridge["body"])["error"]["code"] == "not_found"


def test_responses_tool_calls_translate_back(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_responses_tools"
    install_fake_provider(
        monkeypatch,
        module,
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": '{"city":"Melbourne"}'},
            }
        ],
    )
    configure_route(monkeypatch, model="resp-tools", module_name=module)
    response = client.post(
        "/v1/responses",
        json={"model": "resp-tools", "input": "weather?"},
        headers=ROOT,
    )
    assert response.status_code == 200
    item = response.json()["output"][0]
    assert item["type"] == "function_call"
    assert item["call_id"] == "call_1"
    assert item["name"] == "get_weather"
    assert item["arguments"] == '{"city":"Melbourne"}'


def test_responses_records_trace(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from opengateway.traces import get_trace

    module = "opengateway.providers.fake_responses_trace"
    install_fake_provider(monkeypatch, module, content="traced")
    configure_route(monkeypatch, model="resp-trace", module_name=module)
    response = client.post(
        "/v1/responses",
        json={"model": "resp-trace", "input": "hi"},
        headers={**ROOT, "X-Request-Id": "resp-trace-1"},
    )
    assert response.status_code == 200
    trace = get_trace("resp-trace-1")
    assert trace is not None
    assert trace["model"] == "resp-trace"
    assert trace["provider"] == "fake_responses_trace"
    assert trace["outcome"] == "success"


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


def test_responses_against_mock_upstream_both_servers(
    client: TestClient, mock_upstream: str
) -> None:
    unary = client.post(
        "/v1/responses",
        json={"model": "gpt-4o-mini", "input": "hi"},
        headers=ROOT,
    )
    assert unary.status_code == 200
    assert unary.json()["output"][0]["content"][0]["text"] == "Hello, streaming world!"
    stream = client.post(
        "/v1/responses",
        json={"model": "gpt-4o-mini", "input": "hi", "stream": True},
        headers=ROOT,
    )
    assert stream.status_code == 200
    assert "response.completed" in stream.text
    assert "[DONE]" not in stream.text

    bridge_unary = handle_responses_request(
        json.dumps({"model": "gpt-4o-mini", "input": "hi"}),
        f"Bearer {ROOT_KEY}",
    )
    assert bridge_unary["status"] == 200
    assert json.loads(bridge_unary["body"])["status"] == "completed"
    bridge_stream = handle_responses_request(
        json.dumps({"model": "gpt-4o-mini", "input": "hi", "stream": True}),
        f"Bearer {ROOT_KEY}",
    )
    text = drain_handle(bridge_stream["handle"])
    assert "response.completed" in text
    assert "[DONE]" not in text


def test_responses_streaming_tool_call_emits_added_once_with_contiguous_sequence() -> None:
    from opengateway.dialects import responses as responses_dialect

    parsed = responses_dialect.parse_responses_request(
        {"model": "resp-tools", "input": "weather?", "stream": True}
    )
    translator = responses_dialect.ResponsesStreamTranslator(parsed)
    frames: list[tuple[str, dict]] = []
    chunks = [
        json.dumps(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 2,
                                    "id": "call_2",
                                    "type": "function",
                                    "function": {"name": "lookup", "arguments": "{"},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            }
        ),
        json.dumps(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 2,
                                    "function": {"arguments": '"city":"Melbourne"}'},
                                }
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            }
        ),
    ]
    for chunk in chunks:
        for frame in translator.feed(chunk):
            name = frame.split("\n", 1)[0].removeprefix("event: ")
            payload = json.loads(frame.split("data: ", 1)[1])
            frames.append((name, payload))
    for frame in translator.finish():
        name = frame.split("\n", 1)[0].removeprefix("event: ")
        payload = json.loads(frame.split("data: ", 1)[1])
        frames.append((name, payload))

    names = [name for name, _ in frames]
    assert names.count("response.output_item.added") == 1
    assert names.count("response.output_item.done") == 1
    assert names.count("response.function_call_arguments.done") == 1
    added = next(payload for name, payload in frames if name == "response.output_item.added")
    done = next(payload for name, payload in frames if name == "response.output_item.done")
    arguments_done = next(
        payload for name, payload in frames if name == "response.function_call_arguments.done"
    )
    assert added["output_index"] == done["output_index"] == arguments_done["output_index"]
    assert added["item"]["id"] == done["item"]["id"] == arguments_done["item_id"]
    sequences = [payload["sequence_number"] for _, payload in frames]
    assert sequences == list(range(len(sequences)))
