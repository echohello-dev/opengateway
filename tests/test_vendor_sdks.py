"""Official vendor SDKs against a live gateway (#128-#130).

Each test runs the real ``openai``, ``anthropic`` or ``google-genai`` client
over HTTP against uvicorn, with ``tests/mock_upstream.py`` as the provider.
"""

from __future__ import annotations

import io
import json
import threading
import time
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from typing import Any

import anthropic
import openai
import pytest
import uvicorn
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from opengateway.config import get_settings
from opengateway.main import app
from tests import mock_upstream

KEY = "sk-root-vendor-sdk-tests"
MODEL = "gpt-4"
TEXT = "".join(mock_upstream.TOKENS)
SCHEMA = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
ARGS = {"city": "Sydney"}


@pytest.fixture
def upstream_requests() -> list[dict[str, Any]]:
    return []


@pytest.fixture
def gateway(
    monkeypatch: pytest.MonkeyPatch, upstream_requests: list[dict[str, Any]]
) -> Iterator[str]:
    class Recorder(mock_upstream.Handler):
        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            upstream_requests.append(json.loads(raw))
            self.rfile = io.BytesIO(raw)
            super().do_POST()

    monkeypatch.setattr(mock_upstream, "DELAY_S", 0)
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    monkeypatch.setenv("ROOT_KEY", KEY)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-mock-upstream")
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{upstream.server_port}/v1")
    monkeypatch.setenv("OUTBOUND_ALLOW_PRIVATE_NETWORKS", "true")
    get_settings.cache_clear()

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, ws="none", log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "gateway did not start"
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        upstream.shutdown()
        upstream.server_close()


# ── OpenAI Responses ────────────────────────────────────────────────────────

RESPONSES_TOOL: Any = {"type": "function", "name": "get_weather", "parameters": SCHEMA}


@pytest.fixture
def openai_client(gateway: str) -> Iterator[openai.OpenAI]:
    with openai.OpenAI(api_key=KEY, base_url=f"{gateway}/v1", max_retries=0) as client:
        yield client


def test_openai_unary(openai_client: openai.OpenAI) -> None:
    response = openai_client.responses.create(model=MODEL, input="hi")

    assert response.status == "completed"
    assert response.output_text == TEXT
    assert response.usage is not None and response.usage.total_tokens == 5


def test_openai_streaming(openai_client: openai.OpenAI) -> None:
    with openai_client.responses.stream(model=MODEL, input="hi") as stream:
        deltas = [e.delta for e in stream if e.type == "response.output_text.delta"]
        final = stream.get_final_response()

    assert "".join(deltas) == TEXT
    assert final.output_text == TEXT


def test_openai_tool_round_trip(openai_client: openai.OpenAI) -> None:
    first = openai_client.responses.create(model=MODEL, input="weather?", tools=[RESPONSES_TOOL])
    call = first.output[0]
    assert call.type == "function_call"
    assert (call.name, json.loads(call.arguments)) == ("get_weather", ARGS)

    second = openai_client.responses.create(
        model=MODEL,
        previous_response_id=first.id,
        input=[{"type": "function_call_output", "call_id": call.call_id, "output": "sunny"}],
        tools=[RESPONSES_TOOL],
    )
    assert second.output_text == "tool:sunny"


def test_openai_streaming_tool_call(openai_client: openai.OpenAI) -> None:
    with openai_client.responses.stream(
        model=MODEL, input="weather?", tools=[RESPONSES_TOOL]
    ) as stream:
        list(stream)
        call = stream.get_final_response().output[0]

    assert call.type == "function_call"
    assert (call.name, json.loads(call.arguments)) == ("get_weather", ARGS)


@pytest.mark.parametrize("stream", [False, True])
def test_openai_upstream_rejection(openai_client: openai.OpenAI, stream: bool) -> None:
    with pytest.raises(openai.APIStatusError) as caught:
        openai_client.responses.create(model="gpt-rejected", input="hi", stream=stream)

    assert caught.value.status_code == 502
    assert caught.value.code == "upstream_error"


# ── Anthropic Messages ──────────────────────────────────────────────────────

ANTHROPIC_TOOL: Any = {"name": "get_weather", "input_schema": SCHEMA}
ASK: Any = {"role": "user", "content": "weather?"}


@pytest.fixture
def anthropic_client(gateway: str) -> Iterator[anthropic.Anthropic]:
    with anthropic.Anthropic(api_key=KEY, base_url=gateway, max_retries=0) as client:
        yield client


def test_anthropic_unary(anthropic_client: anthropic.Anthropic) -> None:
    message = anthropic_client.messages.create(model=MODEL, max_tokens=32, messages=[ASK])

    block = message.content[0]
    assert block.type == "text" and block.text == TEXT
    assert message.stop_reason == "end_turn"
    assert (message.usage.input_tokens, message.usage.output_tokens) == (1, 4)


def test_anthropic_streaming(anthropic_client: anthropic.Anthropic) -> None:
    with anthropic_client.messages.stream(model=MODEL, max_tokens=32, messages=[ASK]) as stream:
        text = "".join(stream.text_stream)
        message = stream.get_final_message()

    assert text == TEXT
    assert message.stop_reason == "end_turn"


def test_anthropic_tool_round_trip(anthropic_client: anthropic.Anthropic) -> None:
    first = anthropic_client.messages.create(
        model=MODEL, max_tokens=32, messages=[ASK], tools=[ANTHROPIC_TOOL]
    )
    call = first.content[0]
    assert call.type == "tool_use" and first.stop_reason == "tool_use"
    assert (call.name, call.input) == ("get_weather", ARGS)

    result: Any = {"type": "tool_result", "tool_use_id": call.id, "content": "sunny"}
    second = anthropic_client.messages.create(
        model=MODEL,
        max_tokens=32,
        messages=[
            ASK,
            {"role": "assistant", "content": first.content},
            {"role": "user", "content": [result]},
        ],
        tools=[ANTHROPIC_TOOL],
    )
    block = second.content[0]
    assert block.type == "text" and block.text == "tool:sunny"


def test_anthropic_streaming_tool_call(anthropic_client: anthropic.Anthropic) -> None:
    with anthropic_client.messages.stream(
        model=MODEL, max_tokens=32, messages=[ASK], tools=[ANTHROPIC_TOOL]
    ) as stream:
        message = stream.get_final_message()

    call = message.content[0]
    assert call.type == "tool_use" and message.stop_reason == "tool_use"
    assert (call.name, call.input) == ("get_weather", ARGS)


def test_anthropic_count_tokens(anthropic_client: anthropic.Anthropic) -> None:
    assert anthropic_client.messages.count_tokens(model=MODEL, messages=[ASK]).input_tokens > 0


@pytest.mark.parametrize("stream", [False, True])
def test_anthropic_upstream_rejection(anthropic_client: anthropic.Anthropic, stream: bool) -> None:
    with pytest.raises(anthropic.APIStatusError) as caught:
        anthropic_client.messages.create(
            model="gpt-rejected", max_tokens=32, messages=[ASK], stream=stream
        )

    assert caught.value.status_code == 502
    assert isinstance(caught.value.body, dict)
    assert caught.value.body["error"]["type"] == "api_error"


# ── Gemini GenerateContent ──────────────────────────────────────────────────


def _gemini_tools(**schema: Any) -> types.GenerateContentConfig:
    declaration = types.FunctionDeclaration(name="get_weather", **schema)
    return types.GenerateContentConfig(tools=[types.Tool(function_declarations=[declaration])])


GEMINI_CONFIG = _gemini_tools(parameters_json_schema=SCHEMA)


@pytest.fixture
def gemini_client(gateway: str) -> Iterator[genai.Client]:
    # The SDK defaults to v1beta; docs/dialects.md requires v1.
    client = genai.Client(
        api_key=KEY, http_options=types.HttpOptions(base_url=gateway, api_version="v1")
    )
    yield client
    client.close()


def test_gemini_unary(gemini_client: genai.Client) -> None:
    response = gemini_client.models.generate_content(model=MODEL, contents="hi")

    assert response.text == TEXT
    assert response.candidates and response.candidates[0].finish_reason == "STOP"
    assert response.usage_metadata and response.usage_metadata.total_token_count == 5


def test_gemini_streaming(gemini_client: genai.Client) -> None:
    chunks = list(gemini_client.models.generate_content_stream(model=MODEL, contents="hi"))

    assert "".join(c.text or "" for c in chunks) == TEXT
    assert chunks[-1].candidates and chunks[-1].candidates[0].finish_reason == "STOP"


# The SDK sends these two in different shapes: snake_case ``parameters_json_schema``
# and OpenAPI-style ``parameters`` with upper-case type names.
@pytest.mark.parametrize("field", ["parameters_json_schema", "parameters"])
def test_gemini_tool_round_trip(
    gemini_client: genai.Client, upstream_requests: list[dict[str, Any]], field: str
) -> None:
    config = _gemini_tools(**{field: SCHEMA})
    ask = types.Content(role="user", parts=[types.Part(text="weather?")])
    first = gemini_client.models.generate_content(model=MODEL, contents=[ask], config=config)
    assert upstream_requests[0]["tools"][0]["function"]["parameters"] == SCHEMA
    assert first.function_calls
    call = first.function_calls[0]
    assert (call.name, call.args) == ("get_weather", ARGS)
    assert first.candidates and first.candidates[0].content

    reply = types.Part(
        function_response=types.FunctionResponse(
            id=call.id, name="get_weather", response={"result": "sunny"}
        )
    )
    second = gemini_client.models.generate_content(
        model=MODEL,
        contents=[ask, first.candidates[0].content, types.Content(role="user", parts=[reply])],
        config=config,
    )
    assert second.text and second.text.startswith("tool:") and "sunny" in second.text


def test_gemini_response_schema(
    gemini_client: genai.Client, upstream_requests: list[dict[str, Any]]
) -> None:
    schema: Any = {
        "type": "object",
        # "title" is a property name here, not the schema keyword.
        "properties": {"title": {"type": "string"}, "age": {"type": "integer"}},
    }
    response = gemini_client.models.generate_content(
        model="gpt-4o",  # gpt-4 has no structured output, so fidelity drops it
        contents="who?",
        config=types.GenerateContentConfig(
            response_mime_type="application/json", response_schema=schema
        ),
    )

    assert json.loads(response.text or "") == {"name": "Ada", "age": 36}
    sent = upstream_requests[0]["response_format"]["json_schema"]["schema"]
    assert sent == schema


def test_gemini_streaming_tool_call(gemini_client: genai.Client) -> None:
    chunks = gemini_client.models.generate_content_stream(
        model=MODEL, contents="weather?", config=GEMINI_CONFIG
    )
    calls = [call for chunk in chunks for call in chunk.function_calls or []]

    assert [(c.name, c.args) for c in calls] == [("get_weather", ARGS)]


def test_gemini_count_tokens(gemini_client: genai.Client) -> None:
    response = gemini_client.models.count_tokens(model=MODEL, contents="hi")

    assert response.total_tokens and response.total_tokens > 0


@pytest.mark.parametrize("stream", [False, True])
def test_gemini_upstream_rejection(gemini_client: genai.Client, stream: bool) -> None:
    with pytest.raises(genai_errors.APIError) as caught:
        if stream:
            list(gemini_client.models.generate_content_stream(model="gpt-rejected", contents="hi"))
        else:
            gemini_client.models.generate_content(model="gpt-rejected", contents="hi")

    assert caught.value.code == 502
    assert caught.value.status == "UNAVAILABLE"
