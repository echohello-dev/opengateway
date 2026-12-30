from __future__ import annotations

import importlib.util
import json
import threading
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from opengateway_sdk import (
    AllRoutesFailedError,
    Capabilities,
    Conversation,
    CoreRouter,
    GatewayError,
    Hooks,
    JsonlSink,
    MemorySink,
    Message,
    Request,
    RetryPolicy,
    Route,
    Router,
    StructuredOutputParseError,
    Tool,
    Usage,
)


def mock_http(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def json_response(
    payload: dict[str, Any], status: int = 200, headers: dict[str, str] | None = None
) -> httpx.Response:
    hdrs = {"content-type": "application/json", **(headers or {})}
    return httpx.Response(status, json=payload, headers=hdrs)


def sse_response(frames: list[str], headers: dict[str, str] | None = None) -> httpx.Response:
    hdrs = {"content-type": "text/event-stream", **(headers or {})}
    return httpx.Response(200, content="".join(frames).encode(), headers=hdrs)


def openai_ok(
    text: str = "Hello", *, tool_calls: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "openai/gpt-4o-mini",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if tool_calls else "stop",
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    }


# ── Gateway dialect endpoints and unary parsing ─────────────────────────────


@pytest.mark.parametrize("dialect", ["openai", "responses", "anthropic", "gemini"])
def test_gateway_all_dialects_unary(dialect: str) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = {k.lower(): v for k, v in request.headers.items()}
        captured["body"] = json.loads(request.content or b"{}")
        if dialect == "openai":
            return json_response(openai_ok("chat-hello"))
        if dialect == "responses":
            return json_response(
                {
                    "id": "resp_1",
                    "object": "response",
                    "status": "completed",
                    "model": "openai/gpt-4o-mini",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "responses-hello"}],
                        }
                    ],
                    "usage": {
                        "input_tokens": 3,
                        "output_tokens": 2,
                        "total_tokens": 5,
                    },
                }
            )
        if dialect == "anthropic":
            return json_response(
                {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "openai/gpt-4o-mini",
                    "content": [{"type": "text", "text": "messages-hello"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 3, "output_tokens": 2},
                }
            )
        return json_response(
            {
                "responseId": "g1",
                "modelVersion": "openai/gpt-4o-mini",
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"text": "gemini-hello"}],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 3,
                    "candidatesTokenCount": 2,
                    "totalTokenCount": 5,
                },
            }
        )

    router = Router(
        "openai/gpt-4o-mini",
        mode="gateway",
        base_url="http://gw:8080",
        gateway_api_key="gw-key",
        http_client=mock_http(handler),
    )
    req = Request(
        messages=[Message(role="user", content="hi")],
        system="be nice",
        max_tokens=64,
    )
    method = {
        "openai": router.chat,
        "responses": router.responses,
        "anthropic": router.messages,
        "gemini": router.generate_content,
    }[dialect]
    completion = method(req)
    expected_text = {
        "openai": "chat-hello",
        "responses": "responses-hello",
        "anthropic": "messages-hello",
        "gemini": "gemini-hello",
    }[dialect]
    assert completion.text == expected_text
    assert completion.usage.input_tokens == 3
    assert completion.usage.output_tokens == 2
    assert completion.usage.total_tokens == 5
    assert completion.dialect == ("anthropic" if dialect == "anthropic" else dialect)
    # None of the auth headers should leak provider keys.
    assert "x-og-provider" not in captured["headers"]

    headers = captured["headers"]
    if dialect in {"openai", "responses"}:
        assert captured["url"].endswith(
            "/v1/chat/completions" if dialect == "openai" else "/v1/responses"
        )
        assert headers["authorization"] == "Bearer gw-key"
    elif dialect == "anthropic":
        assert captured["url"].endswith("/v1/messages")
        assert headers["x-api-key"] == "gw-key"
        assert headers["anthropic-version"] == "2023-06-01"
        assert "authorization" not in headers
    else:
        assert "/v1/models/openai/gpt-4o-mini:generateContent" in captured["url"]
        assert headers["x-goog-api-key"] == "gw-key"
        assert "authorization" not in headers

    body = captured["body"]
    if dialect != "gemini":
        assert body["model"] == "openai/gpt-4o-mini"
    if dialect == "openai":
        assert body["messages"][0] == {"role": "system", "content": "be nice"}
        assert body["max_tokens"] == 64
    elif dialect == "responses":
        assert body["instructions"] == "be nice"
        assert body["input"][0] == {"role": "user", "content": "hi"}
        assert body["max_output_tokens"] == 64
    elif dialect == "anthropic":
        assert body["system"] == "be nice"
        assert body["max_tokens"] == 64
        assert body["messages"] == [{"role": "user", "content": "hi"}]
    else:
        assert body["systemInstruction"] == {"parts": [{"text": "be nice"}]}
        assert body["contents"] == [{"role": "user", "parts": [{"text": "hi"}]}]
        assert body["generationConfig"]["maxOutputTokens"] == 64


# ── Direct vs gateway mode ──────────────────────────────────────────────────


def test_direct_and_gateway_switch_only_constructor_options() -> None:
    calls: list[dict[str, Any]] = []

    def gateway_handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "body": json.loads(request.content),
            }
        )
        return json_response(openai_ok("from-gateway"))

    def direct_handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "body": json.loads(request.content),
            }
        )
        return json_response(openai_ok("from-provider"))

    request = Request.from_prompt("hi")
    gateway = Router(
        "openai/gpt-4o-mini",
        mode="gateway",
        base_url="http://gw",
        gateway_api_key="gw-key",
        http_client=mock_http(gateway_handler),
    )
    direct = Router(
        "openai/gpt-4o-mini",
        mode="direct",
        provider="openai",
        provider_api_key="provider-key",
        base_url="http://provider/v1",
        http_client=mock_http(direct_handler),
    )
    assert gateway.chat(request).text == "from-gateway"
    assert direct.chat(request).text == "from-provider"
    assert calls[0]["url"] == "http://gw/v1/chat/completions"
    assert calls[0]["auth"] == "Bearer gw-key"
    assert calls[0]["body"]["model"] == "openai/gpt-4o-mini"
    assert calls[1]["url"] == "http://provider/v1/chat/completions"
    assert calls[1]["auth"] == "Bearer provider-key"
    assert calls[1]["body"]["model"] == "gpt-4o-mini"

    with pytest.raises(ValueError, match="gateway_api_key"):
        Router("m", mode="gateway", base_url="http://gw", gateway_api_key="g", provider_api_key="p")
    with pytest.raises(ValueError, match="provider_api_key"):
        Router("m", mode="direct", provider="openai", provider_api_key="p", gateway_api_key="g")
    with pytest.raises(ValueError, match="gateway_api_key is required"):
        Router("m", mode="gateway", base_url="http://gw")
    with pytest.raises(ValueError, match="provider_api_key is required"):
        Router("m", mode="direct", provider="openai")


def test_direct_provider_clients_endpoints_and_auth() -> None:
    seen: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                str(request.url),
                {k.lower(): v for k, v in request.headers.items()},
                json.loads(request.content),
            )
        )
        return json_response(
            {
                "id": "m1",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "a"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        )

    anthropic = Router(
        "anthropic/claude-3-5-sonnet",
        mode="direct",
        provider="anthropic",
        provider_api_key="ant-key",
        http_client=mock_http(anthropic_handler),
    )
    assert anthropic.messages(Request.from_prompt("hi")).text == "a"
    assert seen[0][0] == "https://api.anthropic.com/v1/messages"
    assert seen[0][1]["x-api-key"] == "ant-key"
    assert seen[0][1]["anthropic-version"] == "2023-06-01"
    assert seen[0][2]["model"] == "claude-3-5-sonnet"

    def google_handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                str(request.url),
                {k.lower(): v for k, v in request.headers.items()},
                json.loads(request.content),
            )
        )
        return json_response(
            {"candidates": [{"content": {"parts": [{"text": "g"}]}, "finishReason": "STOP"}]}
        )

    google = Router(
        "google/gemini-2.0-flash",
        mode="direct",
        provider="google",
        provider_api_key="goog-key",
        http_client=mock_http(google_handler),
    )
    assert google.generate_content(Request.from_prompt("hi")).text == "g"
    assert seen[1][0] == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent"
    )
    assert seen[1][1]["x-goog-api-key"] == "goog-key"
    assert "authorization" not in seen[1][1]

    def compat_handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                str(request.url),
                {k.lower(): v for k, v in request.headers.items()},
                json.loads(request.content),
            )
        )
        return json_response(openai_ok("c"))

    compat = Router(
        "local/llama3",
        mode="direct",
        provider="local",
        base_url="http://localhost:11434/v1",
        http_client=mock_http(compat_handler),
    )
    assert compat.chat(Request.from_prompt("hi")).text == "c"
    assert seen[2][0] == "http://localhost:11434/v1/chat/completions"
    assert "authorization" not in seen[2][1]
    assert seen[2][2]["model"] == "llama3"

    with pytest.raises(ValueError, match="base_url"):
        Router("m", mode="direct", provider="local")


# ── Streaming ───────────────────────────────────────────────────────────────


def _stream_frames(dialect: str) -> list[str]:
    if dialect == "openai":
        return [
            'data: {"choices":[{"delta":{"content":"Hel"},"finish_reason":null}]}\n\n',
            'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}]}\n\n',
            "data: [DONE]\n\n",
        ]
    if dialect == "responses":
        return [
            'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"Hel"}\n\n',
            'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"lo"}\n\n',
            'event: response.completed\ndata: {"type":"response.completed","response":{"id":"r1","status":"completed","usage":{"input_tokens":1,"output_tokens":2,"total_tokens":3}}}\n\n',
        ]
    if dialect == "anthropic":
        return [
            'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","usage":{"input_tokens":1,"output_tokens":0}}}\n\n',
            'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
            'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hel"}}\n\n',
            'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"lo"}}\n\n',
            'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n',
            'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]
    return [
        'data: {"candidates":[{"content":{"parts":[{"text":"Hel"}]}}]}\n\n',
        'data: {"candidates":[{"content":{"parts":[{"text":"lo"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1,"candidatesTokenCount":2,"totalTokenCount":3}}\n\n',
    ]


@pytest.mark.parametrize("dialect", ["openai", "responses", "anthropic", "gemini"])
def test_streaming_all_dialects(dialect: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body.get("stream") is True or (dialect == "gemini")
        return sse_response(
            _stream_frames(dialect),
            headers={"x-request-id": "req-stream", "x-og-budget-remaining-usd": "4.5"},
        )

    router = Router(
        "openai/gpt-4o-mini",
        mode="gateway",
        base_url="http://gw",
        gateway_api_key="gw-key",
        http_client=mock_http(handler),
    )
    method = {
        "openai": router.stream_chat,
        "responses": router.stream_responses,
        "anthropic": router.stream_messages,
        "gemini": router.stream_generate_content,
    }[dialect]
    events = list(method(Request.from_prompt("hi")))
    text = "".join(event.text or "" for event in events if event.type == "text_delta")
    assert text == "Hello"
    assert any(event.type == "done" for event in events)
    done = next(event for event in events if event.type == "done")
    assert done.gateway is not None
    assert done.gateway.request_id == "req-stream"
    assert done.gateway.budget_remaining_usd == 4.5


def test_stream_error_frame_raises_typed_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        frames = [
            'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":null}]}\n\n',
            'data: {"error":{"message":"upstream provider error","type":"upstream_error","param":null,"code":"upstream_error"}}\n\n',
            "data: [DONE]\n\n",
        ]
        return sse_response(frames)

    router = Router(
        "openai/gpt-4o-mini",
        mode="gateway",
        base_url="http://gw",
        gateway_api_key="gw-key",
        http_client=mock_http(handler),
    )
    stream = router.stream_chat(Request.from_prompt("hi"))
    first = next(stream)
    assert first.type == "text_delta"
    with pytest.raises(GatewayError) as exc_info:
        next(stream)
    assert exc_info.value.code == "upstream_error"
    assert exc_info.value.status == 502
    assert exc_info.value.retryable is True


# ── Structured output and tools ─────────────────────────────────────────────


def test_structured_output_typed_parsing_and_dialect_translation() -> None:
    seen: list[dict[str, Any]] = []
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
        "required": ["name", "age"],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"url": str(request.url), "body": json.loads(request.content)})
        return json_response(openai_ok('{"name":"Ada","age":36}'))

    router = Router(
        "openai/gpt-4o-mini",
        mode="gateway",
        base_url="http://gw",
        gateway_api_key="gw-key",
        http_client=mock_http(handler),
    )

    @dataclass
    class Person:
        name: str
        age: int

    result = router.structured(
        Request.from_prompt("extract"),
        schema=schema,
        parser=lambda data: Person(**data),
    )
    assert result.data == Person("Ada", 36)
    assert result.text == '{"name":"Ada","age":36}'
    assert seen[0]["body"]["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "response", "schema": schema},
    }

    # Dialect-native structured-output fields
    router.responses(Request.from_prompt("x", schema=schema, schema_name="person"))
    router.messages(Request.from_prompt("x", schema=schema))
    router.generate_content(Request.from_prompt("x", schema=schema))
    assert seen[1]["body"]["text"]["format"]["type"] == "json_schema"
    assert seen[1]["body"]["text"]["format"]["name"] == "person"
    assert seen[2]["body"]["output_config"]["format"]["type"] == "json_schema"
    assert seen[3]["body"]["generationConfig"]["responseSchema"] == schema


def test_structured_output_invalid_json_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(openai_ok("not json"))

    router = Router(
        "openai/gpt-4o-mini",
        mode="gateway",
        base_url="http://gw",
        gateway_api_key="gw-key",
        http_client=mock_http(handler),
    )
    with pytest.raises(StructuredOutputParseError) as exc_info:
        router.structured(Request.from_prompt("x"), schema={"type": "object"})
    assert exc_info.value.code == "structured_output_failed"
    assert exc_info.value.retryable is False


def test_tool_loop_helper_chat_and_anthropic_payloads() -> None:
    seen: list[dict[str, Any]] = []

    def chat_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if len(seen) == 1:
            return json_response(
                openai_ok(
                    "",
                    tool_calls=[
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "weather",
                                "arguments": '{"city":"Sydney"}',
                            },
                        }
                    ],
                )
            )
        return json_response(openai_ok("It is 22C in Sydney"))

    router = Router(
        "openai/gpt-4o-mini",
        mode="gateway",
        base_url="http://gw",
        gateway_api_key="gw-key",
        http_client=mock_http(chat_handler),
    )
    requests = Request(
        messages=[Message(role="user", content="weather?")],
        tools=[
            Tool(
                name="weather",
                description="Get weather",
                parameters={
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                },
            )
        ],
    )
    result = router.tool_loop(
        requests,
        {"weather": lambda args: {"temperature_c": 22, "city": args["city"]}},
    )
    assert result.iterations == 2
    assert result.response.text == "It is 22C in Sydney"
    assert seen[0]["tools"][0]["type"] == "function"
    assert seen[1]["messages"][-1]["role"] == "tool"
    assert seen[1]["messages"][-1]["tool_call_id"] == "call_1"

    # Anthropic tool_result and tool_use translation
    anthropic_seen: list[dict[str, Any]] = []

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        anthropic_seen.append(body)
        if len(anthropic_seen) == 1:
            return json_response(
                {
                    "id": "m1",
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "weather",
                            "input": {"city": "Sydney"},
                        }
                    ],
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                }
            )
        return json_response(
            {
                "id": "m2",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "done"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        )

    anthropic_router = Router(
        "anthropic/claude-3-5-sonnet",
        mode="gateway",
        base_url="http://gw",
        gateway_api_key="gw-key",
        http_client=mock_http(anthropic_handler),
    )
    result2 = anthropic_router.tool_loop(
        requests,
        {"weather": lambda args: {"temperature_c": 22}},
        dialect="anthropic",
    )
    assert result2.response.text == "done"
    assert anthropic_seen[0]["tools"][0]["input_schema"]["type"] == "object"
    assert anthropic_seen[1]["messages"][1]["content"][0]["type"] == "tool_use"
    assert anthropic_seen[1]["messages"][2]["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "toolu_1",
        "content": '{"temperature_c": 22}',
    }


# ── Conversations, batch, discovery and headers ─────────────────────────────


def test_conversation_multi_turn_and_fork() -> None:
    seen: list[list[dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body["messages"])
        return json_response(openai_ok(f"reply-{len(seen)}"))

    router = Router(
        "openai/gpt-4o-mini",
        mode="gateway",
        base_url="http://gw",
        gateway_api_key="gw-key",
        http_client=mock_http(handler),
    )
    conversation = Conversation(router, system="concise")
    assert conversation.send("first").text == "reply-1"
    assert conversation.send("second").text == "reply-2"
    assert seen[1][0] == {"role": "system", "content": "concise"}
    assert [m["content"] for m in seen[1] if m["role"] != "system"] == [
        "first",
        "reply-1",
        "second",
    ]
    assert len(conversation) == 4
    forked = conversation.fork()
    assert len(forked) == 4 and len(conversation) == 4
    forked.clear()
    assert len(forked) == 0 and len(conversation) == 4


def test_batch_jobs_preserve_order_and_capture_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompt = body["messages"][-1]["content"]
        if prompt == "boom":
            return json_response(
                {
                    "error": {
                        "message": "budget exceeded",
                        "type": "insufficient_quota",
                        "param": None,
                        "code": "budget_exceeded",
                    }
                },
                status=402,
                headers={"x-should-retry": "false", "x-request-id": "req-budget"},
            )
        return json_response(openai_ok(f"ok:{prompt}"))

    router = Router(
        "openai/gpt-4o-mini",
        mode="gateway",
        base_url="http://gw",
        gateway_api_key="gw-key",
        retry_policy=RetryPolicy(max_attempts=3),
        http_client=mock_http(handler),
    )
    items = router.batch(
        [Request.from_prompt("a"), Request.from_prompt("boom"), Request.from_prompt("c")],
        concurrency=2,
    )
    assert [item.index for item in items] == [0, 1, 2]
    assert items[0].ok and items[0].response.text == "ok:a"
    assert items[2].ok and items[2].response.text == "ok:c"
    assert not items[1].ok
    assert isinstance(items[1].error, GatewayError)
    assert items[1].error.code == "budget_exceeded"
    assert items[1].error.status == 402
    with pytest.raises(GatewayError):
        router.batch([Request.from_prompt("boom")], raise_errors=True)


def test_models_limits_and_gateway_headers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/models":
            if request.headers.get("x-goog-api-key"):
                return json_response({"models": [{"name": "models/openai/gpt-4o-mini"}]})
            return json_response(
                {
                    "object": "list",
                    "data": [
                        {
                            "id": "openai/gpt-4o-mini",
                            "dialect": "openai",
                            "providers": [{"id": "openai"}],
                        }
                    ],
                }
            )
        if path == "/v1/models/openai/gpt-4o-mini":
            return json_response({"id": "openai/gpt-4o-mini", "availability": "available"})
        if path == "/v1/limits":
            return json_response({"budgets": [{"scope": "key"}], "rate_limits": []})
        return json_response(
            openai_ok("hi"),
            headers={
                "x-request-id": "req-1",
                "x-og-budget-remaining-usd": "12.5",
                "x-og-budget-limit-usd": "20",
                "x-og-budget-scope": "key",
                "x-og-budget-window": "month",
                "x-og-budget-reset": "never",
                "x-og-degradation": json.dumps(
                    {
                        "policy": "best_effort",
                        "degraded": True,
                        "changes": [
                            {
                                "field": "reasoning_effort",
                                "requested": "high",
                                "effective": None,
                                "action": "dropped",
                                "reason": "reasoning_not_supported",
                            }
                        ],
                    }
                ),
                "x-og-model-trust": "reviewed",
            },
        )

    router = Router(
        "openai/gpt-4o-mini",
        mode="gateway",
        base_url="http://gw",
        gateway_api_key="gw-key",
        http_client=mock_http(handler),
    )
    models = router.list_models()
    assert models.models[0]["id"] == "openai/gpt-4o-mini"
    gemini_models = router.list_models(dialect="gemini")
    assert gemini_models.models[0]["name"] == "models/openai/gpt-4o-mini"
    assert router.get_model("openai/gpt-4o-mini")["availability"] == "available"
    limits = router.limits()
    assert limits.data["budgets"] == [{"scope": "key"}]
    completion = router.chat(Request.from_prompt("hi"))
    assert completion.gateway.request_id == "req-1"
    assert completion.gateway.budget_remaining_usd == 12.5
    assert completion.gateway.budget_limit_usd == 20.0
    assert completion.gateway.budget_scope == "key"
    assert completion.gateway.budget_window == "month"
    assert completion.gateway.budget_reset == "never"
    assert completion.gateway.model_trust == "reviewed"
    assert completion.gateway.degradation is not None
    assert completion.gateway.degradation["degraded"] is True


# ── Errors ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("dialect", ["openai", "anthropic", "gemini"])
def test_typed_error_exposes_status_code_and_provider_details(dialect: str) -> None:
    if dialect == "openai":
        body = {
            "error": {
                "message": "budget exceeded",
                "type": "insufficient_quota",
                "param": None,
                "code": "budget_exceeded",
                "provider": "openai",
                "details": {"remaining_usd": 0},
                "limit": {"scope": "key", "window": "month"},
            }
        }
    elif dialect == "anthropic":
        body = {
            "type": "error",
            "error": {
                "type": "billing_error",
                "message": "budget exceeded",
                "code": "budget_exceeded",
                "provider": "anthropic",
                "limit": {"scope": "key"},
            },
            "request_id": "req-ant",
        }
    else:
        body = {
            "error": {
                "code": 402,
                "message": "budget exceeded",
                "status": "FAILED_PRECONDITION",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "budget_exceeded",
                        "domain": "opengateway",
                        "metadata": {"provider": "google"},
                    }
                ],
            }
        }

    headers = {
        "x-should-retry": "false",
        "x-og-error-code": "budget_exceeded",
        "x-request-id": "req-abc",
        "retry-after": "3",
    }
    if dialect == "openai":
        headers["x-og-available-providers"] = "openai,anthropic"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json=body, headers=headers)

    router = Router(
        "openai/gpt-4o-mini",
        mode="gateway",
        base_url="http://gw",
        gateway_api_key="gw-key",
        retry_policy=RetryPolicy(max_attempts=3),
        http_client=mock_http(handler),
    )
    method = {
        "openai": router.chat,
        "anthropic": router.messages,
        "gemini": router.generate_content,
    }[dialect]
    with pytest.raises(GatewayError) as exc_info:
        method(Request.from_prompt("hi"))
    error = exc_info.value
    assert error.status == 402
    assert error.code == "budget_exceeded"
    assert error.retryable is False
    assert error.request_id == "req-abc"
    assert error.retry_after_seconds == 3.0
    if dialect == "openai":
        assert error.limit == {"scope": "key", "window": "month"}
    elif dialect == "anthropic":
        assert error.limit == {"scope": "key"}
    else:
        assert error.limit is None
    if dialect == "openai":
        assert error.provider == "openai"
        assert error.provider_details["details"] == {"remaining_usd": 0}
        assert error.provider_details["available_providers"] == ["openai", "anthropic"]
    elif dialect == "anthropic":
        assert error.provider == "anthropic"
        assert error.type == "billing_error"
    else:
        assert error.provider_details["details"][0]["reason"] == "budget_exceeded"


# ── Retry policy, core routes, observers, capabilities ──────────────────────


def test_retry_policy_backoff_bounds_and_retry_after() -> None:
    policy = RetryPolicy()
    low = policy.compute_delay(1, rand=0.0)
    high = policy.compute_delay(1, rand=1.0)
    assert low == pytest.approx(0.1875)
    assert high == pytest.approx(0.3125)
    assert policy.compute_delay(1, rand=0.5) == pytest.approx(0.25)
    assert policy.compute_delay(2, rand=0.5) == pytest.approx(0.5)
    assert policy.compute_delay(10, rand=0.5) == pytest.approx(8.0)
    assert policy.compute_delay(10, rand=1.0) == pytest.approx(8.0)
    assert policy.compute_delay(1, retry_after_s=1.75, rand=0.0) == pytest.approx(1.75)
    with pytest.raises(ValueError):
        RetryPolicy(max_attempts=0)
    with pytest.raises(ValueError):
        RetryPolicy(jitter=1.5)


class FakeClient:
    def __init__(
        self,
        provider: str = "fake",
        *,
        failures: list[Exception] | None = None,
        capabilities: Capabilities | None = None,
        dialects: set[str] | None = None,
    ) -> None:
        self.provider = provider
        self.dialects = frozenset(dialects or {"openai"})
        self.capabilities = capabilities or Capabilities()
        self.failures = list(failures or [])
        self.calls: list[dict[str, Any]] = []
        self.stream_calls: list[dict[str, Any]] = []

    def capabilities_for(self, dialect: str) -> Capabilities:
        if dialect not in self.dialects:
            return Capabilities(
                streaming=False,
                tools=False,
                structured_output=False,
                reasoning=False,
                images=False,
                files=False,
                web_search=False,
            )
        return self.capabilities

    def request(self, dialect: str, request: Request, model: str) -> Any:
        from opengateway_sdk import Completion

        self.calls.append({"dialect": dialect, "model": model, "request": request})
        if self.failures:
            raise self.failures.pop(0)
        return Completion(
            text=f"ok:{model}",
            usage=Usage(1, 2, 3),
            model=model,
            dialect=dialect,
        )

    def stream(self, dialect: str, request: Request, model: str):
        from opengateway_sdk import StreamEvent

        self.stream_calls.append({"dialect": dialect, "model": model, "request": request})
        if self.failures:
            raise self.failures.pop(0)
        yield StreamEvent(type="text_delta", text="stream-ok")
        yield StreamEvent(type="done")

    def close(self) -> None:
        pass


def test_core_router_retries_ordered_routes_and_all_routes_failed() -> None:
    retryable = GatewayError(
        "slow down", status=429, code="rate_limited", retryable=True, retry_after_seconds=0.5
    )
    first = FakeClient("a", failures=[retryable, retryable])
    second = FakeClient("b")
    sleeps: list[float] = []
    core = CoreRouter(
        [
            Route(client=first, model="m1", name="primary"),
            Route(client=second, model="m2", name="backup"),
        ],
        retry_policy=RetryPolicy(max_attempts=2, base_delay_s=0.25),
        sleep=sleeps.append,
        rand=lambda: 0.5,
    )
    completion = core.complete(Request.from_prompt("SECRET_PROMPT"))
    assert completion.text == "ok:m2"
    assert len(first.calls) == 2
    assert len(second.calls) == 1
    # 429 carried Retry-After: 0.5, honoured on the retry; no delay between routes.
    assert sleeps == [0.5]

    failing_a = FakeClient(
        "a",
        failures=[
            GatewayError("bad request", status=400, code="invalid_request", retryable=False),
            GatewayError("bad request", status=400, code="invalid_request", retryable=False),
        ],
    )
    failing_b = FakeClient(
        "b",
        failures=[
            GatewayError(
                "rate", status=429, code="rate_limited", retryable=True, retry_after_seconds=0
            )
        ]
        * 3,
    )
    core2 = CoreRouter(
        [
            Route(client=failing_a, model="m1", name="primary"),
            Route(client=failing_b, model="m2", name="backup"),
        ],
        retry_policy=RetryPolicy(max_attempts=3),
        sleep=lambda _: None,
        rand=lambda: 0.5,
    )
    with pytest.raises(AllRoutesFailedError) as exc_info:
        core2.complete(Request.from_prompt("hi"))
    attempts = exc_info.value.attempts
    # Non-retryable error does not retry on route a, then route b retries 3 times.
    assert [(a.route, a.attempt, a.code) for a in attempts] == [
        ("primary", 1, "invalid_request"),
        ("backup", 1, "rate_limited"),
        ("backup", 2, "rate_limited"),
        ("backup", 3, "rate_limited"),
    ]
    assert all(a.dispatched for a in attempts)
    assert len(failing_a.calls) == 1
    assert len(failing_b.calls) == 3


def test_retry_deadline_bounds_server_directed_waits() -> None:
    policy = RetryPolicy(max_attempts=2, max_elapsed_s=2.0)
    assert RetryPolicy().max_elapsed_s == 30.0
    with pytest.raises(ValueError):
        RetryPolicy(max_elapsed_s=-1)

    for delay, should_retry in [(1.5, True), (2.0, True), (2.5, False)]:
        now = [0.0]
        sleeps: list[float] = []

        def clock(_now: list[float] = now) -> float:
            return _now[0]

        def sleep(
            seconds: float,
            _sleeps: list[float] = sleeps,
            _now: list[float] = now,
        ) -> None:
            _sleeps.append(seconds)
            _now[0] += seconds

        error = GatewayError(
            "maintenance",
            status=429,
            code="rate_limited",
            retryable=True,
            retry_after_seconds=delay,
        )
        client = FakeClient("a", failures=[error])
        core = CoreRouter(
            [Route(client=client, model="m1", name="primary")],
            retry_policy=policy,
            sleep=sleep,
            clock=clock,
            rand=lambda: 0.5,
        )
        if should_retry:
            completion = core.complete(Request.from_prompt("hi"))
            assert completion.text == "ok:m1"
            assert len(client.calls) == 2
            assert sleeps == [delay]
        else:
            with pytest.raises(AllRoutesFailedError) as exc_info:
                core.complete(Request.from_prompt("hi"))
            assert len(client.calls) == 1
            assert sleeps == []
            last = exc_info.value.last_error
            assert last is not None
            assert last.code == "rate_limited"
            assert last.retryable is True
            assert last.retry_after_seconds == pytest.approx(delay)


def test_observers_and_sinks_only_receive_metadata(tmp_path: Path) -> None:
    memory = MemorySink()
    jsonl_path = tmp_path / "events.jsonl"
    jsonl = JsonlSink(jsonl_path)
    hooks_seen: list[str] = []
    hooks = Hooks(
        before_request=lambda ctx: hooks_seen.append("before") or ctx.request,
        after_response=lambda ctx, completion: hooks_seen.append("after"),
        on_error=lambda ctx, error: hooks_seen.append("error"),
        after_attempt=lambda ctx, error: hooks_seen.append("attempt"),
    )
    client = FakeClient("a")
    core = CoreRouter(
        [Route(client=client, model="m1", name="primary")],
        observers=[memory],
        sinks=[jsonl],
        hooks=hooks,
    )
    core.complete(
        Request(
            messages=[Message(role="user", content="SUPER_SECRET_PROMPT_TEXT")],
            max_tokens=10,
        )
    )
    events = memory.events
    assert [e["event"] for e in events] == ["attempt_started", "attempt_succeeded"]
    serialized = json.dumps(events)
    assert "SUPER_SECRET_PROMPT_TEXT" not in serialized
    assert "SUPER_SECRET" not in jsonl_path.read_text()
    event = events[0]
    assert event["route"] == "primary"
    assert event["provider"] == "a"
    assert event["model"] == "m1"
    assert event["dialect"] == "openai"
    assert event["attempt"] == 1
    assert hooks_seen == ["before", "attempt", "after"]


def test_capability_declarations_prevent_dispatch() -> None:
    incapable = FakeClient("incapable", capabilities=Capabilities(tools=False))
    capable = FakeClient("capable")
    core = CoreRouter(
        [
            Route(client=incapable, model="m1", name="no-tools"),
            Route(client=capable, model="m2", name="with-tools"),
        ]
    )
    request = Request(
        messages=[Message(role="user", content="hi")],
        tools=[Tool(name="t")],
    )
    result = core.complete(request)
    assert result.text == "ok:m2"
    assert incapable.calls == []
    assert len(capable.calls) == 1

    only_incapable = CoreRouter([Route(client=incapable, model="m1", name="no-tools")])
    with pytest.raises(AllRoutesFailedError) as exc_info:
        only_incapable.complete(request)
    attempt = exc_info.value.attempts[0]
    assert attempt.code == "unsupported"
    assert attempt.dispatched is False
    assert attempt.param == "tools"
    assert incapable.calls == []

    stream_incapable = FakeClient("no-stream", capabilities=Capabilities(streaming=False))
    core_stream = CoreRouter([Route(client=stream_incapable, model="m1", name="no-stream")])
    with pytest.raises(AllRoutesFailedError) as stream_exc:
        list(core_stream.stream(Request.from_prompt("hi")))
    assert stream_exc.value.attempts[0].code == "unsupported"
    assert stream_incapable.stream_calls == []

    # Router surfaces unsupported direct dialect as a typed error before dispatch.
    direct = Router(
        "openai/gpt-4o-mini",
        mode="direct",
        provider="openai",
        provider_api_key="k",
        http_client=mock_http(lambda request: json_response(openai_ok())),
    )
    with pytest.raises(GatewayError) as direct_exc:
        direct.messages(Request.from_prompt("hi"))
    assert direct_exc.value.code == "unsupported"


def test_streams_get_one_attempt_per_route_and_fallback_before_output() -> None:
    failing = FakeClient(
        "a",
        failures=[
            GatewayError("rate", status=429, code="rate_limited", retryable=True),
        ],
    )
    working = FakeClient("b")
    core = CoreRouter(
        [Route(client=failing, model="m1", name="a"), Route(client=working, model="m2", name="b")],
        retry_policy=RetryPolicy(max_attempts=5),
    )
    events = list(core.stream(Request.from_prompt("hi")))
    assert any(e.type == "text_delta" and e.text == "stream-ok" for e in events)
    assert len(failing.stream_calls) == 1  # one attempt per route even with max_attempts=5


def test_stream_error_after_output_does_not_fall_back() -> None:
    from opengateway_sdk import StreamEvent

    class PartialStreamClient(FakeClient):
        def stream(self, dialect: str, request: Request, model: str):
            self.stream_calls.append({"dialect": dialect, "model": model})
            yield StreamEvent(type="text_delta", text="partial")
            raise GatewayError("upstream error", status=502, code="upstream_error", retryable=True)

    partial = PartialStreamClient("a")
    backup = FakeClient("b")
    core = CoreRouter(
        [Route(client=partial, model="m1", name="a"), Route(client=backup, model="m2", name="b")],
        retry_policy=RetryPolicy(max_attempts=3),
    )
    stream = core.stream(Request.from_prompt("hi"))
    first = next(stream)
    assert first.text == "partial"
    with pytest.raises(GatewayError) as exc_info:
        next(stream)
    assert exc_info.value.code == "upstream_error"
    assert backup.stream_calls == []


# ── Real mock upstream integration ──────────────────────────────────────────


@pytest.fixture()
def mock_upstream() -> Any:
    root = Path(__file__).resolve().parents[3]
    path = root / "tests" / "mock_upstream.py"
    spec = importlib.util.spec_from_file_location("og_mock_upstream", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.DELAY_S = 0.001
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()


def test_against_repo_mock_upstream_unary_stream_tools_and_structured(mock_upstream: str) -> None:
    router = Router(
        "gpt-4o-mini",
        mode="direct",
        provider="openai",
        provider_api_key="provider-test",
        base_url=mock_upstream,
    )
    reply = router.chat(Request.from_prompt("hi"))
    assert reply.text == "Hello, streaming world!"
    assert reply.usage.total_tokens == 5

    events = list(router.stream_chat(Request.from_prompt("hi")))
    text = "".join(e.text or "" for e in events if e.type == "text_delta")
    assert text == "Hello, streaming world!"
    assert events[-1].type == "done"

    tool_request = Request(
        messages=[Message(role="user", content="weather?")],
        tools=[
            Tool(
                name="weather",
                description="Get weather",
                parameters={
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                },
            )
        ],
    )
    tool_result = router.tool_loop(
        tool_request,
        {"weather": lambda args: {"temperature_c": 22, "city": args["city"]}},
    )
    assert tool_result.iterations == 2
    assert tool_result.response.text == 'tool:{"temperature_c": 22, "city": "Sydney"}'

    structured = router.structured(
        Request.from_prompt("extract"),
        schema={
            "type": "object",
            "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
            "required": ["name", "age"],
        },
    )
    assert structured.data == {"name": "Ada", "age": 36}
