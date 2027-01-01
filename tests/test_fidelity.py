"""Fidelity negotiation, degradation reports and structured-output failures (#131)."""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.capabilities import ModelCapabilities, capabilities_for
from opengateway.config import get_settings
from opengateway.errors import InvalidRequestError
from opengateway.fidelity import (
    DEGRADATION_HEADER,
    FIDELITY_HEADER,
    StructuredOutputRequirement,
    check_structured_output,
    parse_fidelity_policy,
    structured_output_requirement,
)
from opengateway.main import app
from opengateway.mojo_bridge import handle_chat_completions

ROOT_KEY = "sk-root-good"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}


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


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _install_fake_provider(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    *,
    content: Any = "ok",
    chunks: list[str] | None = None,
) -> list[Any]:
    from opengateway.providers.base import BaseProvider, ChatRequest, ChatResponse

    received: list[Any] = []

    class FakeProvider(BaseProvider):
        def __init__(self, api_key: str, base_url: str | None = None, timeout: int = 60) -> None:
            super().__init__(api_key, base_url)

        async def chat(self, request: ChatRequest) -> ChatResponse:
            received.append(request)
            return ChatResponse(
                id="chatcmpl-fake",
                model=request.model,
                content=content,
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                finish_reason="stop",
            )

        async def chat_stream(self, request: ChatRequest):
            received.append(request)
            for text in chunks if chunks is not None else [str(content)]:
                yield json.dumps(
                    {
                        "id": "chatcmpl-fake",
                        "object": "chat.completion.chunk",
                        "created": 0,
                        "model": request.model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": text},
                                "finish_reason": None,
                            }
                        ],
                    }
                )

        async def close(self) -> None:
            return None

    module = types.ModuleType(module_name)
    module.FakeProvider = FakeProvider
    monkeypatch.setitem(sys.modules, module_name, module)
    return received


def _configure_route(
    monkeypatch: pytest.MonkeyPatch,
    *,
    model: str,
    module_name: str,
    capabilities: dict[str, Any] | None = None,
) -> None:
    rule: dict[str, Any] = {"model": model, "primary": module_name}
    if capabilities is not None:
        rule["capabilities"] = capabilities
    monkeypatch.setenv("ROUTES_JSON", json.dumps([rule]))
    get_settings.cache_clear()


def _chat(model: str, **overrides: Any) -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], **overrides}


def _drain(handle: Any) -> str:
    frames: list[str] = []
    for _ in range(200):
        code, payload = handle.next_chunk(2.0)
        if code == 2:
            return "".join(frames)
        frames.append(payload)
    raise AssertionError("stream never reached EOF")


def _bridge_post(
    client: TestClient,
    body: dict[str, Any],
    *,
    fidelity: str | None = None,
) -> Any:
    headers = dict(ROOT)
    if fidelity is not None:
        headers[FIDELITY_HEADER] = fidelity
    return client.post("/v1/chat/completions", json=body, headers=headers)


# ── Capability metadata ─────────────────────────────────────────────────────


def test_capability_metadata_covers_required_dimensions() -> None:
    caps = capabilities_for("gpt-4o-mini", "opengateway.providers.openai")
    assert isinstance(caps, ModelCapabilities)
    assert caps.tools is True
    assert caps.structured_output is True
    assert caps.reasoning is False
    assert caps.images is True
    assert caps.web_search is False
    assert caps.streaming is True
    assert caps.context_window == 128_000
    assert caps.max_output_tokens == 16_384


def test_legacy_gpt4_and_anthropic_profiles() -> None:
    legacy = capabilities_for("gpt-4", "opengateway.providers.openai")
    assert legacy.structured_output is False
    assert legacy.images is False
    assert legacy.context_window == 8_192

    claude = capabilities_for("claude-3-5-haiku-latest", "opengateway.providers.anthropic")
    assert claude.tools is True
    assert claude.structured_output is False
    assert claude.images is True
    assert claude.reasoning is False

    o1 = capabilities_for("o1-mini", "opengateway.providers.openai")
    assert o1.reasoning is True

    search = capabilities_for("gpt-4o-search-preview", "opengateway.providers.openai")
    assert search.web_search is True


def test_route_capability_override_narrows_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_route(
        monkeypatch,
        model="narrow-model",
        module_name="opengateway.providers.fake_caps",
        capabilities={"tools": False, "structured_output": False, "max_output_tokens": 512},
    )
    caps = capabilities_for("narrow-model")
    assert caps.tools is False
    assert caps.structured_output is False
    assert caps.max_output_tokens == 512
    assert caps.streaming is True


# ── Fidelity header parsing ─────────────────────────────────────────────────


def test_parse_fidelity_policy_defaults_and_values() -> None:
    assert parse_fidelity_policy(None) == "best_effort"
    assert parse_fidelity_policy("") == "best_effort"
    assert parse_fidelity_policy("best_effort") == "best_effort"
    assert parse_fidelity_policy(" STRICT ") == "strict"
    with pytest.raises(InvalidRequestError) as info:
        parse_fidelity_policy("loose")
    assert info.value.code == "invalid_request"
    assert "x-og-fidelity" in info.value.message


@pytest.mark.parametrize("stream", [False, True], ids=["unary", "stream"])
def test_invalid_fidelity_header_is_400_invalid_request(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    module = "opengateway.providers.fake_invalid_header"
    received = _install_fake_provider(monkeypatch, module)
    _configure_route(monkeypatch, model="test-model", module_name=module)

    response = _bridge_post(client, _chat("test-model", stream=stream), fidelity="loose")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    assert "x-og-fidelity" in response.json()["error"]["message"]
    assert "text/event-stream" not in response.headers.get("content-type", "")
    assert received == []

    envelope = handle_chat_completions(
        json.dumps(_chat("test-model", stream=stream)),
        f"Bearer {ROOT_KEY}",
        "loose",
    )
    assert envelope["status"] == 400
    assert json.loads(envelope["body"])["error"]["code"] == "invalid_request"
    assert received == []


# ── Strict refusal ──────────────────────────────────────────────────────────


STRICT_CASES = [
    (
        "reasoning_effort",
        {"reasoning_effort": "high"},
        "reasoning_effort",
    ),
    (
        "tools",
        {"tools": [{"type": "function", "function": {"name": "lookup"}}]},
        "tools",
    ),
    (
        "structured_output",
        {
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "answer", "schema": {"type": "object"}},
            }
        },
        "response_format",
    ),
    (
        "web_search",
        {"web_search_options": {"search_context_size": "high"}},
        "web_search_options",
    ),
    (
        "streaming",
        {"stream": True},
        "stream",
    ),
]


@pytest.mark.parametrize("server", ["fastapi", "mojo-bridge"])
@pytest.mark.parametrize(("case", "extra", "field"), STRICT_CASES, ids=[c[0] for c in STRICT_CASES])
def test_strict_refuses_unsupported_fields_before_dispatch(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    case: str,
    extra: dict[str, Any],
    field: str,
) -> None:
    module = f"opengateway.providers.fake_strict_{case.replace('_', '')}"
    model = f"strict-{case.replace('_', '-')}"
    received = _install_fake_provider(monkeypatch, module)
    _configure_route(
        monkeypatch,
        model=model,
        module_name=module,
        capabilities={
            "tools": False,
            "structured_output": False,
            "reasoning": False,
            "web_search": False,
            "streaming": False,
        },
    )
    body = _chat(model, **extra)

    if server == "fastapi":
        response = _bridge_post(client, body, fidelity="strict")
        assert response.status_code == 422
        error = response.json()["error"]
        assert error["code"] == "unsupported"
        assert error["param"] == field
        assert field in error["message"]
        assert "text/event-stream" not in response.headers.get("content-type", "")
    else:
        envelope = handle_chat_completions(json.dumps(body), f"Bearer {ROOT_KEY}", "strict")
        assert envelope["status"] == 422
        assert "handle" not in envelope
        error = json.loads(envelope["body"])["error"]
        assert error["code"] == "unsupported"
        assert error["param"] == field
        assert field in error["message"]
        assert dict(envelope["headers"])["x-should-retry"] == "false"

    assert received == []


@pytest.mark.parametrize("server", ["fastapi", "mojo-bridge"])
def test_strict_allows_supported_request(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    module = f"opengateway.providers.fake_strict_ok_{server.replace('-', '_')}"
    received = _install_fake_provider(monkeypatch, module, content='{"answer": "ok"}')
    _configure_route(
        monkeypatch,
        model="strict-ok",
        module_name=module,
        capabilities={
            "tools": True,
            "structured_output": True,
            "reasoning": True,
            "streaming": True,
        },
    )
    body = _chat(
        "strict-ok",
        tools=[{"type": "function", "function": {"name": "lookup"}}],
        reasoning_effort="low",
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "answer",
                "schema": {
                    "type": "object",
                    "required": ["answer"],
                    "properties": {"answer": {"type": "string"}},
                },
            },
        },
    )
    if server == "fastapi":
        response = _bridge_post(client, body, fidelity="strict")
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == '{"answer": "ok"}'
        assert DEGRADATION_HEADER not in response.headers
    else:
        envelope = handle_chat_completions(json.dumps(body), f"Bearer {ROOT_KEY}", "strict")
        assert envelope["status"] == 200
        assert DEGRADATION_HEADER not in dict(envelope["headers"])
    assert len(received) == 1
    assert received[0].extra["reasoning_effort"] == "low"


def test_strict_allows_non_streaming_request_on_non_streaming_route(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_no_stream"
    received = _install_fake_provider(monkeypatch, module)
    _configure_route(
        monkeypatch,
        model="no-stream-model",
        module_name=module,
        capabilities={"streaming": False},
    )
    response = _bridge_post(client, _chat("no-stream-model", stream=False), fidelity="strict")
    assert response.status_code == 200
    assert len(received) == 1


# ── Best-effort degradation reports ─────────────────────────────────────────


DEGRADATION_CASES = [
    (
        "reasoning",
        {"reasoning_effort": "high"},
        "reasoning_effort",
        "high",
        None,
        "dropped",
        "reasoning_not_supported",
    ),
    (
        "tools",
        {"tools": [{"type": "function", "function": {"name": "lookup"}}]},
        "tools",
        [{"type": "function", "function": {"name": "lookup"}}],
        None,
        "dropped",
        "tools_not_supported",
    ),
    (
        "structured_output",
        {
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "answer", "schema": {"type": "object"}},
            }
        },
        "response_format",
        {
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": {"type": "object"}},
        },
        None,
        "dropped",
        "structured_output_not_supported",
    ),
    (
        "max_tokens",
        {"max_tokens": 5000},
        "max_tokens",
        5000,
        1024,
        "approximated",
        "max_output_tokens_exceeded",
    ),
]


@pytest.mark.parametrize(
    ("case", "extra", "field", "requested", "effective", "action", "reason"),
    DEGRADATION_CASES,
    ids=[c[0] for c in DEGRADATION_CASES],
)
def test_best_effort_reports_each_degradation(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    extra: dict[str, Any],
    field: str,
    requested: Any,
    effective: Any,
    action: str,
    reason: str,
) -> None:
    module = f"opengateway.providers.fake_effort_{case.replace('_', '')}"
    model = f"effort-{case.replace('_', '-')}"
    received = _install_fake_provider(monkeypatch, module)
    _configure_route(
        monkeypatch,
        model=model,
        module_name=module,
        capabilities={
            "tools": False,
            "structured_output": False,
            "reasoning": False,
            "max_output_tokens": 1024,
        },
    )

    response = client.post("/v1/chat/completions", json=_chat(model, **extra), headers=ROOT)
    assert response.status_code == 200
    report = json.loads(response.headers[DEGRADATION_HEADER])
    assert report["policy"] == "best_effort"
    assert report["degraded"] is True
    changes = {item["field"]: item for item in report["changes"]}
    change = changes[field]
    assert change["requested"] == requested
    assert change["effective"] == effective
    assert change["action"] == action
    assert change["reason"] == reason

    assert len(received) == 1
    request = received[0]
    if field == "max_tokens":
        assert request.max_tokens == 1024
    else:
        assert field not in request.extra


@pytest.mark.parametrize("server", ["fastapi", "mojo-bridge"])
def test_best_effort_combined_report_and_streaming(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    module = f"opengateway.providers.fake_combined_{server.replace('-', '_')}"
    received = _install_fake_provider(monkeypatch, module, chunks=["o", "k"])
    _configure_route(
        monkeypatch,
        model="combined-model",
        module_name=module,
        capabilities={
            "tools": False,
            "structured_output": False,
            "reasoning": False,
            "streaming": True,
            "max_output_tokens": 1024,
        },
    )
    body = _chat(
        "combined-model",
        stream=True,
        reasoning_effort="high",
        tools=[{"type": "function", "function": {"name": "lookup"}}],
        response_format={"type": "json_object"},
        max_tokens=2048,
    )

    if server == "fastapi":
        response = client.post("/v1/chat/completions", json=body, headers=ROOT)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        report = json.loads(response.headers[DEGRADATION_HEADER])
        assert response.text.endswith("data: [DONE]\n\n")
    else:
        envelope = handle_chat_completions(json.dumps(body), f"Bearer {ROOT_KEY}")
        assert envelope["status"] == 200
        report = json.loads(dict(envelope["headers"])[DEGRADATION_HEADER])
        assert _drain(envelope["handle"]).endswith("data: [DONE]\n\n")

    fields = {item["field"] for item in report["changes"]}
    assert fields == {"reasoning_effort", "tools", "response_format", "max_tokens"}
    assert len(received) == 1
    request = received[0]
    assert request.max_tokens == 1024
    for dropped in ("reasoning_effort", "tools", "response_format"):
        assert dropped not in request.extra


def test_best_effort_refuses_non_degradable_images(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_no_images"
    received = _install_fake_provider(monkeypatch, module)
    _configure_route(
        monkeypatch,
        model="text-only-model",
        module_name=module,
        capabilities={"images": False},
    )
    body = _chat(
        "text-only-model",
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe"},
                    {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}},
                ],
            }
        ],
    )
    response = client.post("/v1/chat/completions", json=body, headers=ROOT)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "unsupported"
    assert "image_url" in error["param"]
    assert "image_url" in error["message"]
    assert received == []


def test_best_effort_refuses_context_window_overflow(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_small_context"
    received = _install_fake_provider(monkeypatch, module)
    _configure_route(
        monkeypatch,
        model="tiny-context",
        module_name=module,
        capabilities={"context_window": 10},
    )
    response = client.post(
        "/v1/chat/completions",
        json=_chat(
            "tiny-context",
            messages=[{"role": "user", "content": "x" * 200}],
        ),
        headers=ROOT,
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert (error["code"], error["param"]) == ("unsupported", "messages")
    assert received == []


# ── Structured-output enforcement ───────────────────────────────────────────


def test_structured_output_requirement_and_validation() -> None:
    body = {
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "answer",
                "schema": {
                    "type": "object",
                    "required": ["answer"],
                    "properties": {"answer": {"type": "string"}},
                    "additionalProperties": False,
                },
            },
        }
    }
    requirement = structured_output_requirement(body)
    assert requirement == StructuredOutputRequirement(
        kind="json_schema",
        schema={
            "type": "object",
            "required": ["answer"],
            "properties": {"answer": {"type": "string"}},
            "additionalProperties": False,
        },
        name="answer",
    )
    assert check_structured_output(requirement, '{"answer": "ok"}') is None
    assert "valid JSON" in (check_structured_output(requirement, "not json") or "")
    assert "expected string" in (check_structured_output(requirement, '{"answer": 1}') or "")
    assert "required" in (check_structured_output(requirement, "{}") or "")
    assert "unexpected property" in (
        check_structured_output(requirement, '{"answer":"ok","extra":1}') or ""
    )
    assert check_structured_output(None, "not json") is None


@pytest.mark.parametrize("server", ["fastapi", "mojo-bridge"])
def test_structured_output_failure_non_streaming(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    module = f"opengateway.providers.fake_bad_json_{server.replace('-', '_')}"
    _install_fake_provider(monkeypatch, module, content="not json")
    _configure_route(monkeypatch, model="schema-model", module_name=module)
    body = _chat("schema-model", response_format={"type": "json_object"})

    if server == "fastapi":
        response = client.post("/v1/chat/completions", json=body, headers=ROOT)
        assert response.status_code == 502
        error = response.json()["error"]
        assert error["code"] == "structured_output_failed"
        assert error["param"] == "response_format"
        assert response.headers["x-og-structured-output"] == "failed"
        assert response.headers["x-og-error-code"] == "structured_output_failed"
        assert response.headers["x-should-retry"] == "false"
    else:
        envelope = handle_chat_completions(json.dumps(body), f"Bearer {ROOT_KEY}")
        assert envelope["status"] == 502
        error = json.loads(envelope["body"])["error"]
        assert error["code"] == "structured_output_failed"
        headers = dict(envelope["headers"])
        assert headers["x-og-structured-output"] == "failed"
        assert headers["x-should-retry"] == "false"


@pytest.mark.parametrize("server", ["fastapi", "mojo-bridge"])
def test_structured_output_failure_streaming(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    module = f"opengateway.providers.fake_bad_stream_{server.replace('-', '_')}"
    _install_fake_provider(monkeypatch, module, chunks=["not", " json"])
    _configure_route(monkeypatch, model="stream-schema-model", module_name=module)
    body = _chat(
        "stream-schema-model",
        stream=True,
        response_format={"type": "json_object"},
    )

    if server == "fastapi":
        response = client.post("/v1/chat/completions", json=body, headers=ROOT)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        text = response.text
    else:
        envelope = handle_chat_completions(json.dumps(body), f"Bearer {ROOT_KEY}")
        assert envelope["status"] == 200
        text = _drain(envelope["handle"])

    assert '"structured_output_failed"' in text
    assert text.count("data: [DONE]") == 1
    assert text.endswith("data: [DONE]\n\n")
    assert '"not"' in text


def test_structured_output_failure_still_records_usage(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from opengateway.mojo_bridge import handle_chat
    from opengateway.mojo_bridge.auth import _hash_key

    class _Store:
        def __init__(self) -> None:
            self.recorded: list[tuple[str, int]] = []

        def lookup(self, key_hash: str) -> Any:
            from opengateway.mojo_bridge.db import VirtualKeyRecord

            return VirtualKeyRecord(
                key_id="vk_test",
                name="test",
                is_admin=False,
                models=None,
                max_budget=None,
                budget_used=0.0,
                tpm_limit=None,
                rpm_limit=None,
            )

        def record_usage(self, key_id: str, total_tokens: int) -> None:
            self.recorded.append((key_id, total_tokens))

    module = "opengateway.providers.fake_bad_json_usage"
    _install_fake_provider(monkeypatch, module, content="not json")
    _configure_route(monkeypatch, model="usage-schema-model", module_name=module)
    store = _Store()
    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: store)
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    assert _hash_key("sk-og-tenant")
    envelope = handle_chat(
        _chat("usage-schema-model", response_format={"type": "json_object"}),
        "Bearer sk-og-tenant",
        module,
    )
    assert envelope["status"] == 502
    assert store.recorded == [("vk_test", 2)]

    # Root-key FastAPI path still returns the stable error, not a 200.
    response = client.post(
        "/v1/chat/completions",
        json=_chat("usage-schema-model", response_format={"type": "json_object"}),
        headers=ROOT,
    )
    assert response.status_code == 502


def test_json_schema_pattern_length_and_nesting_are_bounded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_schema_limits"
    _install_fake_provider(monkeypatch, module, content='{"a":"aaa"}')
    _configure_route(monkeypatch, model="schema-limits", module_name=module)
    bad_pattern = _chat(
        "schema-limits",
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "answer",
                "schema": {
                    "type": "object",
                    "properties": {"a": {"type": "string", "pattern": "(a+)+$"}},
                },
            },
        },
    )
    response = _bridge_post(client, bad_pattern)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    assert "pattern" in response.json()["error"]["message"]

    deep_schema: dict[str, Any] = {"type": "string"}
    for _ in range(40):
        deep_schema = {"type": "object", "properties": {"next": deep_schema}}
    deep = _chat(
        "schema-limits",
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": deep_schema},
        },
    )
    deep_response = _bridge_post(client, deep)
    assert deep_response.status_code == 400
    assert "depth" in deep_response.json()["error"]["message"]

    nodes: dict[str, Any] = {
        "type": "object",
        "properties": {f"field_{i}": {"type": "string"} for i in range(1100)},
    }
    too_many = _chat(
        "schema-limits",
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": nodes},
        },
    )
    nodes_response = _bridge_post(client, too_many)
    assert nodes_response.status_code == 400
    assert "node count" in nodes_response.json()["error"]["message"]

    good = _chat(
        "schema-limits",
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "answer",
                "schema": {
                    "type": "object",
                    "properties": {"a": {"type": "string", "pattern": "^a+$"}},
                },
            },
        },
    )
    assert _bridge_post(client, good).status_code == 200


def test_capabilities_for_targets_uses_strictest_intersection() -> None:
    from types import SimpleNamespace

    from opengateway.capabilities import capabilities_for_targets

    combined = capabilities_for_targets(
        "gpt-4o-mini",
        [
            SimpleNamespace(module="opengateway.providers.openai"),
            SimpleNamespace(module="opengateway.providers.anthropic"),
        ],
    )
    assert combined.tools is True
    assert combined.structured_output is False
    assert combined.files is False
    assert combined.max_output_tokens == 8_192
