"""Gemini GenerateContent dialect and limited Files API (#130)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.gemini_files import reset_gemini_file_store
from opengateway.main import app
from opengateway.mojo_bridge import handle_gemini_request, handle_http_request
from tests.dialect_utils import (
    configure_route,
    drain_handle,
    install_fake_provider,
    parse_sse,
)

ROOT_KEY = "sk-root-good"
GOOGLE = {"x-goog-api-key": ROOT_KEY}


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
    reset_gemini_file_store()
    yield
    get_settings.cache_clear()
    bridge_auth._cache.clear()
    reset_store_cache()
    reset_limiter_cache()
    reset_trace_store_cache()
    reset_observability_state()
    reset_gemini_file_store()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _generate_url(model: str, method: str = "generateContent") -> str:
    return f"/v1/models/{model}:{method}"


def test_gemini_generate_content_translates_request_and_response(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_gemini_unary"
    received = install_fake_provider(monkeypatch, module, content='{"answer":"ok"}')
    configure_route(monkeypatch, model="gemini-test", module_name=module)
    response = client.post(
        _generate_url("gemini-test"),
        headers=GOOGLE,
        json={
            "systemInstruction": {"parts": [{"text": "system"}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": "describe"},
                        {
                            "inlineData": {
                                "mimeType": "image/png",
                                "data": "aGVsbG8=",
                            }
                        },
                    ],
                }
            ],
            "safetySettings": [
                {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"}
            ],
            "generationConfig": {
                "temperature": 0.1,
                "topP": 0.9,
                "topK": 20,
                "maxOutputTokens": 200,
                "stopSequences": ["END"],
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "OBJECT",
                    "required": ["answer"],
                    "properties": {"answer": {"type": "STRING"}},
                },
                "thinkingConfig": {"thinkingBudget": 4096},
            },
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": "lookup",
                            "description": "look",
                            "parameters": {"type": "object", "properties": {}},
                        }
                    ]
                },
                {"googleSearch": {}},
            ],
            "toolConfig": {
                "functionCallingConfig": {
                    "mode": "ANY",
                    "allowedFunctionNames": ["lookup"],
                }
            },
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["modelVersion"] == "gemini-test"
    candidate = payload["candidates"][0]
    assert candidate["content"]["parts"][0]["text"] == '{"answer":"ok"}'
    assert candidate["finishReason"] == "STOP"
    assert payload["usageMetadata"]["promptTokenCount"] == 3
    assert payload["usageMetadata"]["totalTokenCount"] == 5
    assert len(received) == 1
    sent = received[0]
    assert sent.messages[0] == {"role": "system", "content": "system"}
    assert sent.messages[1]["role"] == "user"
    assert isinstance(sent.messages[1]["content"], list)
    assert sent.max_tokens == 200
    assert sent.top_p == 0.9
    assert sent.extra["top_k"] == 20
    assert sent.extra["stop"] == ["END"]
    assert sent.extra["reasoning_effort"] == "medium"
    assert sent.extra["response_format"]["type"] == "json_schema"
    assert sent.extra["response_format"]["json_schema"]["schema"]["type"] == "object"
    assert sent.extra["tool_choice"] == {"type": "function", "function": {"name": "lookup"}}
    assert {tool["type"] for tool in sent.extra["tools"]} == {"function", "web_search"}


def test_gemini_auth_rules_and_models_listing(client: TestClient) -> None:
    body = {"contents": [{"parts": [{"text": "hi"}]}]}
    missing = client.post(_generate_url("gpt-4o-mini"), json=body)
    assert missing.status_code == 401
    assert missing.json()["error"]["details"][0]["reason"] == "invalid_api_key"

    bearer = client.post(
        _generate_url("gpt-4o-mini"),
        json=body,
        headers={"Authorization": f"Bearer {ROOT_KEY}"},
    )
    assert bearer.status_code == 401
    assert bearer.json()["error"]["code"] == 401

    both = client.post(
        _generate_url("gpt-4o-mini"),
        json=body,
        headers={**GOOGLE, "Authorization": f"Bearer {ROOT_KEY}"},
    )
    assert both.status_code == 401
    assert both.json()["error"]["details"][0]["reason"] == "invalid_api_key"

    gemini_list = client.get("/v1/models", headers=GOOGLE)
    assert gemini_list.status_code == 200
    assert "models" in gemini_list.json()
    openai_list = client.get("/v1/models", headers={"Authorization": f"Bearer {ROOT_KEY}"})
    assert openai_list.status_code == 200
    assert "data" in openai_list.json()
    conflict_list = client.get(
        "/v1/models",
        headers={**GOOGLE, "Authorization": f"Bearer {ROOT_KEY}"},
    )
    assert conflict_list.status_code == 401
    assert "error" in conflict_list.json()
    assert "code" in conflict_list.json()["error"]


def test_gemini_model_path_encoding_and_dot_segments(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_gemini_path"
    install_fake_provider(monkeypatch, module, content="ok")
    configure_route(monkeypatch, model="namespace/gem", module_name=module)
    body = {"contents": [{"parts": [{"text": "hi"}]}]}
    literal = client.post(_generate_url("namespace/gem"), json=body, headers=GOOGLE)
    assert literal.status_code == 200
    assert literal.json()["modelVersion"] == "namespace/gem"
    encoded = client.post(_generate_url("namespace%2Fgem"), json=body, headers=GOOGLE)
    assert encoded.status_code == 200, encoded.text

    double = client.post(_generate_url("namespace%252Fgem"), json=body, headers=GOOGLE)
    assert double.status_code == 400
    assert double.json()["error"]["details"][0]["reason"] == "invalid_request"
    mixed = client.post(_generate_url("namespace%2F/gem"), json=body, headers=GOOGLE)
    assert mixed.status_code == 400
    dot = client.post(_generate_url("namespace%2F..%2Fgem"), json=body, headers=GOOGLE)
    assert dot.status_code == 400
    assert dot.json()["error"]["status"] == "INVALID_ARGUMENT"


def test_gemini_query_parameter_validation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_gemini_query"
    install_fake_provider(monkeypatch, module, chunks=["hi"])
    configure_route(monkeypatch, model="gem-q", module_name=module)
    body = {"contents": [{"parts": [{"text": "hi"}]}]}
    bad_alt = client.post(
        _generate_url("gem-q", "streamGenerateContent") + "?alt=json",
        json=body,
        headers=GOOGLE,
    )
    assert bad_alt.status_code == 400
    assert bad_alt.json()["error"]["status"] == "INVALID_ARGUMENT"
    unknown = client.post(
        _generate_url("gem-q", "generateContent") + "?foo=bar",
        json=body,
        headers=GOOGLE,
    )
    assert unknown.status_code == 400
    unknown_stream = client.post(
        _generate_url("gem-q", "streamGenerateContent") + "?alt=sse&foo=bar",
        json=body,
        headers=GOOGLE,
    )
    assert unknown_stream.status_code == 400


def test_gemini_unsupported_fields_methods_and_envelope(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_gemini_errors"
    install_fake_provider(monkeypatch, module)
    configure_route(monkeypatch, model="gem-err", module_name=module)
    unknown_field = client.post(
        _generate_url("gem-err"),
        json={"contents": [{"parts": [{"text": "hi"}]}], "bogus": True},
        headers=GOOGLE,
    )
    assert unknown_field.status_code == 400
    error = unknown_field.json()["error"]
    assert error["code"] == 400
    assert error["status"] == "INVALID_ARGUMENT"
    assert error["details"][0]["reason"] == "invalid_request"

    unknown_method = client.post(
        _generate_url("gem-err", "embedContent"),
        json={"contents": [{"parts": [{"text": "hi"}]}]},
        headers=GOOGLE,
    )
    assert unknown_method.status_code == 404
    assert unknown_method.json()["error"]["status"] == "NOT_FOUND"
    assert unknown_method.json()["error"]["details"][0]["reason"] == "not_found"

    unknown_endpoint = client.post("/v1/other", headers=GOOGLE)
    assert unknown_endpoint.status_code == 404
    assert unknown_endpoint.json()["error"]["details"][0]["reason"] == "not_found"

    unknown_builtin = client.post(
        _generate_url("gem-err"),
        json={
            "contents": [{"parts": [{"text": "hi"}]}],
            "tools": [{"unknownTool": {}}],
        },
        headers=GOOGLE,
    )
    assert unknown_builtin.status_code == 400


@pytest.mark.parametrize("server", ["fastapi", "bridge"])
def test_gemini_streaming_sse(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    module = "opengateway.providers.fake_gemini_stream"
    install_fake_provider(monkeypatch, module, chunks=["Hel", "lo"])
    configure_route(monkeypatch, model="gem-stream", module_name=module)
    body = {"contents": [{"parts": [{"text": "hi"}]}]}
    url = _generate_url("gem-stream", "streamGenerateContent") + "?alt=sse"
    if server == "fastapi":
        response = client.post(url, json=body, headers=GOOGLE)
        assert response.status_code == 200
        text = response.text
    else:
        envelope = handle_gemini_request("POST", url, json.dumps(body), x_goog_api_key=ROOT_KEY)
        assert envelope["status"] == 200
        text = drain_handle(envelope["handle"])
    events = parse_sse(text)
    assert [name for name, _ in events] == [None, None, None]
    texts = []
    for _, payload in events:
        parts = payload["candidates"][0]["content"]["parts"]
        if parts:
            texts.append(parts[0]["text"])
    assert texts == ["Hel", "lo"]
    assert events[-1][1]["candidates"][0]["finishReason"] == "STOP"
    assert events[-1][1]["usageMetadata"]["totalTokenCount"] == 5
    assert "[DONE]" not in text


def test_gemini_streaming_error_uses_google_envelope(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_gemini_midstream"
    install_fake_provider(
        monkeypatch,
        module,
        chunks=["Hel", "lo"],
        stream_error_after_first=True,
    )
    configure_route(monkeypatch, model="gem-mid", module_name=module)
    response = client.post(
        _generate_url("gem-mid", "streamGenerateContent") + "?alt=sse",
        json={"contents": [{"parts": [{"text": "hi"}]}]},
        headers=GOOGLE,
    )
    assert response.status_code == 200
    events = parse_sse(response.text)
    assert events[-1][1]["error"]["details"][0]["reason"] == "upstream_error"
    assert events[-1][1]["error"]["code"] == 502


def test_gemini_count_tokens(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    module = "opengateway.providers.fake_gemini_count"
    install_fake_provider(monkeypatch, module)
    configure_route(monkeypatch, model="gem-count", module_name=module)
    response = client.post(
        _generate_url("gem-count", "countTokens"),
        json={"contents": [{"parts": [{"text": "count these tokens"}]}]},
        headers=GOOGLE,
    )
    assert response.status_code == 200
    assert isinstance(response.json()["totalTokens"], int)
    assert response.json()["totalTokens"] > 1
    bridge = handle_http_request(
        "POST",
        _generate_url("gem-count", "countTokens"),
        json.dumps({"contents": [{"parts": [{"text": "count these tokens"}]}]}),
        x_goog_api_key=ROOT_KEY,
    )
    assert bridge["status"] == 200
    assert "totalTokens" in json.loads(bridge["body"])


def test_gemini_fidelity_strict_and_best_effort(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_gemini_fidelity"
    install_fake_provider(monkeypatch, module)
    configure_route(
        monkeypatch,
        model="gem-fidelity",
        module_name=module,
        capabilities={"tools": False, "structured_output": False, "reasoning": False},
    )
    body = {
        "contents": [{"parts": [{"text": "hi"}]}],
        "tools": [{"googleSearch": {}}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "thinkingConfig": {"thinkingBudget": 4096},
        },
    }
    strict = client.post(
        _generate_url("gem-fidelity"),
        json=body,
        headers={**GOOGLE, "x-og-fidelity": "strict"},
    )
    assert strict.status_code == 422
    error = strict.json()["error"]
    assert error["details"][0]["reason"] == "unsupported"
    assert error["status"] == "INVALID_ARGUMENT"

    degraded = client.post(_generate_url("gem-fidelity"), json=body, headers=GOOGLE)
    assert degraded.status_code == 200
    report = json.loads(degraded.headers["x-og-degradation"])
    fields = {item["field"] for item in report["changes"]}
    assert "generationConfig.responseSchema" in fields or "tools" in fields
    assert any("thinkingConfig" in field for field in fields)


def test_gemini_thinking_strict_names_field(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = "opengateway.providers.fake_gemini_thinking"
    install_fake_provider(monkeypatch, module)
    configure_route(
        monkeypatch,
        model="gem-think",
        module_name=module,
        capabilities={"reasoning": False},
    )
    response = client.post(
        _generate_url("gem-think"),
        headers={**GOOGLE, "x-og-fidelity": "strict"},
        json={
            "contents": [{"parts": [{"text": "hi"}]}],
            "generationConfig": {"thinkingConfig": {"thinkingBudget": 4096}},
        },
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["details"][0]["reason"] == "unsupported"
    assert "thinkingConfig" in error["message"]


def _multipart_body(
    metadata: dict[str, Any], data: bytes, mime: str = "text/plain"
) -> tuple[bytes, str]:
    boundary = "oghboundary"
    meta = json.dumps(metadata).encode()
    body = (
        f"--{boundary}\r\nContent-Type: application/json\r\n\r\n".encode()
        + meta
        + f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n".encode()
        + data
        + f"\r\n--{boundary}--\r\n".encode()
    )
    return body, f"multipart/related; boundary={boundary}"


def test_gemini_files_upload_list_get_delete_and_key_scope(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_FILES_MAX_FILE_BYTES", "1024")
    get_settings.cache_clear()
    body, content_type = _multipart_body(
        {"file": {"displayName": "hello.txt", "mimeType": "text/plain"}},
        b"hello world",
    )
    upload = client.post(
        "/upload/v1beta/files?uploadType=multipart",
        content=body,
        headers={**GOOGLE, "Content-Type": content_type},
    )
    assert upload.status_code == 200, upload.text
    resource = upload.json()["file"]
    assert resource["displayName"] == "hello.txt"
    assert resource["mimeType"] == "text/plain"
    assert resource["sizeBytes"] == "11"
    name = resource["name"]

    listed = client.get("/v1/files", headers=GOOGLE)
    assert listed.status_code == 200
    assert [item["name"] for item in listed.json()["files"]] == [name]
    fetched = client.get(f"/v1/files/{name}", headers=GOOGLE)
    assert fetched.status_code == 200
    assert fetched.json()["displayName"] == "hello.txt"

    too_big, content_type = _multipart_body(
        {"file": {"displayName": "big.bin", "mimeType": "application/octet-stream"}},
        b"x" * 2048,
    )
    rejected = client.post(
        "/upload/v1beta/files?uploadType=multipart",
        content=too_big,
        headers={**GOOGLE, "Content-Type": content_type},
    )
    assert rejected.status_code == 400
    assert rejected.json()["error"]["details"][0]["reason"] == "invalid_request"

    # Scope files per authenticating key.
    from opengateway.mojo_bridge.auth import _hash_key

    class _OtherStore:
        def lookup(self, key_hash: str) -> Any:
            if key_hash != _hash_key("sk-og-other"):
                return None
            from opengateway.mojo_bridge.db import VirtualKeyRecord

            return VirtualKeyRecord(
                key_id="vk_other",
                name="other",
                is_admin=False,
                models=None,
                max_budget=None,
                budget_used=0.0,
                tpm_limit=None,
                rpm_limit=None,
            )

        def record_usage(self, key_id: str, total_tokens: int) -> None:
            pass

    monkeypatch.setattr("opengateway.mojo_bridge.db.get_store", lambda: _OtherStore())
    other = client.get("/v1/files", headers={"x-goog-api-key": "sk-og-other"})
    assert other.status_code == 200
    assert other.json()["files"] == []
    other_get = client.get(f"/v1/files/{name}", headers={"x-goog-api-key": "sk-og-other"})
    assert other_get.status_code == 404

    deleted = client.delete(f"/v1/files/{name}", headers=GOOGLE)
    assert deleted.status_code == 200
    assert client.get(f"/v1/files/{name}", headers=GOOGLE).status_code == 404


def test_gemini_files_auth_and_limits(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monger = client.get("/v1/files")
    assert monger.status_code == 401
    assert monger.json()["error"]["details"][0]["reason"] == "invalid_api_key"
    both = client.get(
        "/v1/files",
        headers={**GOOGLE, "Authorization": f"Bearer {ROOT_KEY}"},
    )
    assert both.status_code == 401
    monkeypatch.setenv("GEMINI_FILES_MAX_COUNT", "1")
    monkeypatch.setenv("GEMINI_FILES_MAX_BYTES", "4")
    get_settings.cache_clear()
    for index in range(2):
        body, content_type = _multipart_body(
            {"file": {"displayName": f"f{index}.txt", "mimeType": "text/plain"}},
            b"ok",
        )
        response = client.post(
            "/upload/v1beta/files?uploadType=multipart",
            content=body,
            headers={**GOOGLE, "Content-Type": content_type},
        )
        if index == 0:
            assert response.status_code == 200
        else:
            assert response.status_code == 400
            assert response.json()["error"]["details"][0]["reason"] == "invalid_request"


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


def test_gemini_against_mock_upstream_both_servers(client: TestClient, mock_upstream: str) -> None:
    body = {"contents": [{"parts": [{"text": "hi"}]}]}
    unary = client.post(_generate_url("gpt-4o-mini"), json=body, headers=GOOGLE)
    assert unary.status_code == 200
    assert unary.json()["candidates"][0]["content"]["parts"][0]["text"] == "Hello, streaming world!"
    stream = client.post(
        _generate_url("gpt-4o-mini", "streamGenerateContent") + "?alt=sse",
        json=body,
        headers=GOOGLE,
    )
    assert stream.status_code == 200
    assert "Hello" in stream.text
    assert "[DONE]" not in stream.text
    count = client.post(
        _generate_url("gpt-4o-mini", "countTokens"),
        json=body,
        headers=GOOGLE,
    )
    assert count.status_code == 200
    assert "totalTokens" in count.json()

    bridge = handle_http_request(
        "POST",
        _generate_url("gpt-4o-mini"),
        json.dumps(body),
        x_goog_api_key=ROOT_KEY,
    )
    assert bridge["status"] == 200
    assert (
        json.loads(bridge["body"])["candidates"][0]["content"]["parts"][0]["text"]
        == "Hello, streaming world!"
    )
    bridge_stream = handle_http_request(
        "POST",
        _generate_url("gpt-4o-mini", "streamGenerateContent") + "?alt=sse",
        json.dumps(body),
        x_goog_api_key=ROOT_KEY,
    )
    text = drain_handle(bridge_stream["handle"])
    assert "Hello" in text and "[DONE]" not in text
