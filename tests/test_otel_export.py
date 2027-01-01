"""OTLP/HTTP export, named drains, privacy and non-blocking delivery (#142)."""

from __future__ import annotations

import base64
import json
import sys
import threading
import time
import types
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from opengateway.config import get_settings
from opengateway.main import app
from opengateway.mojo_bridge import handle_chat_completions
from opengateway.otel import (
    OtelExporter,
    ensure_traces_endpoint,
    flush_otel_exports,
    parse_otel_headers,
    reset_otel_exporter,
    resolve_named_drains,
    resolve_otel_destinations,
)
from opengateway.providers.base import BaseProvider, ChatResponse
from opengateway.traces import get_trace


@pytest.fixture(autouse=True)
def _allow_local_otlp_collector(monkeypatch: pytest.MonkeyPatch) -> None:
    """Local 127.0.0.1 collector tests use the explicit outbound override."""
    monkeypatch.setenv("OUTBOUND_ALLOW_PRIVATE_NETWORKS", "1")


ROOT_KEY = "sk-root-otel-secret-9876"
ROOT = {"Authorization": f"Bearer {ROOT_KEY}"}
BODY = {
    "model": "local-writer",
    "messages": [{"role": "user", "content": "sensitive prompt text"}],
}


class _Collector:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def wait(self, count: int = 1, timeout: float = 3.0) -> list[dict[str, Any]]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.lock:
                if len(self.requests) >= count:
                    return list(self.requests)
            time.sleep(0.01)
        with self.lock:
            return list(self.requests)

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    payload = None
                with collector.lock:
                    collector.requests.append(
                        {
                            "path": self.path,
                            "headers": {key.lower(): value for key, value in self.headers.items()},
                            "body": payload,
                        }
                    )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"partialSuccess":{}}')

            def log_message(self, format: str, *args: Any) -> None:
                return None

        return Handler


@pytest.fixture
def collector() -> Iterator[_Collector]:
    server = _Collector()
    server.start()
    yield server
    server.stop()


def _register_provider(
    name: str,
    *,
    content: str = "assistant reply",
    error: BaseException | None = None,
) -> None:
    class FakeProvider(BaseProvider):
        async def chat(self, request: Any) -> ChatResponse:
            if error is not None:
                raise error
            return ChatResponse(
                id="chatcmpl-otel",
                model=request.model,
                content=content,
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                finish_reason="stop",
            )

        async def chat_stream(self, request: Any) -> Any:
            if False:  # pragma: no cover
                yield ""

        async def close(self) -> None:
            return None

    module = types.ModuleType(name)
    module.FakeProvider = FakeProvider  # type: ignore[attr-defined]
    sys.modules[name] = module


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    routes: list[dict[str, Any]] | None = None,
    *,
    text: bool = False,
) -> None:
    monkeypatch.setenv("ROOT_KEY", ROOT_KEY)
    monkeypatch.setenv(
        "ROUTES_JSON",
        json.dumps(
            routes
            or [
                {
                    "model": "local-writer",
                    "primary": "opengateway.providers.fake",
                    "input_price_per_1k": 0.002,
                    "output_price_per_1k": 0.01,
                }
            ]
        ),
    )
    if text:
        monkeypatch.setenv("TRACE_CAPTURE_TEXT", "true")
    get_settings.cache_clear()
    reset_otel_exporter()


def _post(headers: dict[str, str] | None = None, body: dict[str, Any] | None = None) -> Any:
    with TestClient(app) as client:
        return client.post(
            "/v1/chat/completions",
            json=body or BODY,
            headers={**ROOT, **(headers or {})},
        )


def _spans(request: dict[str, Any]) -> list[dict[str, Any]]:
    resource_spans = request["body"]["resourceSpans"]
    return [
        span
        for resource_span in resource_spans
        for scope_span in resource_span["scopeSpans"]
        for span in scope_span["spans"]
    ]


def _attrs(obj: dict[str, Any]) -> dict[str, Any]:
    return {item["key"]: item["value"] for item in obj.get("attributes", [])}


def _value(attr: dict[str, Any]) -> Any:
    if "stringValue" in attr:
        return attr["stringValue"]
    if "intValue" in attr:
        return int(attr["intValue"])
    if "doubleValue" in attr:
        return attr["doubleValue"]
    if "boolValue" in attr:
        return attr["boolValue"]
    if "arrayValue" in attr:
        return [_value(item) for item in attr["arrayValue"].get("values", [])]
    return None


def test_endpoint_and_header_helpers() -> None:
    assert ensure_traces_endpoint("http://localhost:4318") == "http://localhost:4318/v1/traces"
    assert ensure_traces_endpoint("http://localhost:4318/") == "http://localhost:4318/v1/traces"
    assert (
        ensure_traces_endpoint("http://localhost:4318/v1/traces")
        == "http://localhost:4318/v1/traces"
    )
    assert ensure_traces_endpoint("http://h/otel/v1/traces/") == "http://h/otel/v1/traces"
    headers = parse_otel_headers("Authorization=Bearer%20abc,X-Custom=one,two=3=4")
    assert headers == {"Authorization": "Bearer abc", "X-Custom": "one", "two": "3=4"}


def test_exports_otlp_spans_with_genai_and_gateway_attributes(
    monkeypatch: pytest.MonkeyPatch, collector: _Collector
) -> None:
    _register_provider("opengateway.providers.fake")
    _configure(monkeypatch)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-api-key=collector-secret")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "og-test-service")
    get_settings.cache_clear()

    response = _post(
        headers={
            "X-Request-Id": "otel-basic-1",
            "X-OG-Session-Id": "sess-otel",
            "X-OG-Tags": "prod,beta",
        }
    )
    assert response.status_code == 200
    assert flush_otel_exports(3.0)
    requests = collector.wait(1)
    assert len(requests) == 1
    exported = requests[0]
    assert exported["path"] == "/v1/traces"
    assert exported["headers"]["x-api-key"] == "collector-secret"
    assert exported["headers"]["content-type"] == "application/json"

    resource = exported["body"]["resourceSpans"][0]["resource"]
    assert _value(_attrs(resource)["service.name"]) == "og-test-service"
    spans = _spans(exported)
    assert len(spans) == 1
    span = spans[0]
    assert span["name"] == "llm fake/local-writer"
    assert span["kind"] == 3
    assert len(span["traceId"]) == 32
    assert len(span["spanId"]) == 16
    attrs = {key: _value(value) for key, value in _attrs(span).items()}
    assert attrs["gen_ai.operation.name"] == "chat"
    assert attrs["gen_ai.system"] == "fake"
    assert attrs["gen_ai.request.model"] == "local-writer"
    assert attrs["gen_ai.usage.input_tokens"] == 10
    assert attrs["gen_ai.usage.output_tokens"] == 5
    assert attrs["gateway.request_id"] == "otel-basic-1"
    assert attrs["gateway.session_id"] == "sess-otel"
    assert attrs["gateway.key_id"] == "root"
    assert attrs["gateway.key_masked"].startswith("sk-roo")
    assert attrs["gateway.tags"] == ["prod", "beta"]
    assert attrs["gateway.total_tokens"] == 15
    assert attrs["gateway.duration_ms"] >= 0
    assert attrs["gateway.finish_reason"] == "stop"
    assert attrs["gateway.cost_usd"] == pytest.approx(0.00007)
    assert attrs["gateway.outcome"] == "success"
    assert span["status"]["code"] == 1
    assert any(event["name"] == "routing.attempt" for event in span["events"])
    # Privacy default: no text and never the raw authenticating key.
    assert "gateway.prompt_text" not in attrs
    assert "gateway.response_text" not in attrs
    assert "sensitive prompt text" not in json.dumps(exported)
    assert ROOT_KEY not in json.dumps(exported)
    assert "collector-secret" not in json.dumps(exported["body"])


def test_traces_endpoint_override_does_not_duplicate_path(
    monkeypatch: pytest.MonkeyPatch, collector: _Collector
) -> None:
    _register_provider("opengateway.providers.fake")
    _configure(monkeypatch)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://ignored:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", f"{collector.url}/custom/v1/traces")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "x-trace=yes")
    get_settings.cache_clear()
    assert _post(headers={"X-Request-Id": "otel-traces-endpoint"}).status_code == 200
    assert flush_otel_exports(3.0)
    requests = collector.wait(1)
    assert len(requests) == 1
    assert requests[0]["path"] == "/custom/v1/traces"
    assert requests[0]["headers"]["x-trace"] == "yes"


def test_text_exported_only_when_captured_and_keys_masked(
    monkeypatch: pytest.MonkeyPatch, collector: _Collector
) -> None:
    _register_provider("opengateway.providers.fake", content="captured reply sk-live-secret-123456")
    _configure(monkeypatch, text=True)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    get_settings.cache_clear()

    off = _post(
        headers={"X-Request-Id": "otel-text-off"},
        body={
            "model": "local-writer",
            "messages": [{"role": "user", "content": f"secret {ROOT_KEY}"}],
        },
    )
    assert off.status_code == 200
    assert flush_otel_exports(3.0)
    first = collector.wait(1)[0]
    assert "sensitive" not in json.dumps(first)
    assert ROOT_KEY not in json.dumps(first)

    on = _post(
        headers={"X-Request-Id": "otel-text-on", "X-OG-Trace-Text": "true"},
        body={
            "model": "local-writer",
            "messages": [{"role": "user", "content": f"prompt contains {ROOT_KEY}"}],
        },
    )
    assert on.status_code == 200
    assert flush_otel_exports(3.0)
    requests = collector.wait(2)
    second = next(
        item
        for item in requests
        if _spans(item)[0]["attributes"] and "otel-text-on" in json.dumps(item)
    )
    attrs = {key: _value(value) for key, value in _attrs(_spans(second)[0]).items()}
    assert "prompt contains" in attrs["gateway.prompt_text"]
    assert ROOT_KEY not in attrs["gateway.prompt_text"]
    assert "sk-liv...3456" in attrs["gateway.response_text"]
    assert "sk-live-secret-123456" not in json.dumps(second)


def test_fallback_attempt_spans_share_request_id_and_mark_error(
    monkeypatch: pytest.MonkeyPatch, collector: _Collector
) -> None:
    request = httpx.Request("POST", "https://api.upstream/v1/chat/completions")
    failure = httpx.HTTPStatusError(
        "unavailable", request=request, response=httpx.Response(503, request=request)
    )
    _register_provider("opengateway.providers.failprov", error=failure)
    _register_provider("opengateway.providers.okprov")
    _configure(
        monkeypatch,
        routes=[
            {
                "model": "local-writer",
                "primary": "opengateway.providers.failprov",
                "fallback": "opengateway.providers.okprov",
            }
        ],
    )
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    get_settings.cache_clear()
    response = _post(headers={"X-Request-Id": "otel-fallback-1"})
    assert response.status_code == 200
    assert flush_otel_exports(3.0)
    exported = collector.wait(1)[0]
    spans = _spans(exported)
    assert len(spans) == 2
    assert spans[0]["name"] == "llm failprov/local-writer"
    assert spans[1]["name"] == "llm okprov/local-writer"
    assert spans[0]["traceId"] == spans[1]["traceId"]
    assert spans[0]["spanId"] != spans[1]["spanId"]
    attrs0 = {key: _value(value) for key, value in _attrs(spans[0]).items()}
    attrs1 = {key: _value(value) for key, value in _attrs(spans[1]).items()}
    assert attrs0["gateway.request_id"] == attrs1["gateway.request_id"] == "otel-fallback-1"
    assert attrs0["gateway.attempt"] == 1
    assert attrs1["gateway.attempt"] == 2
    assert spans[0]["status"]["code"] == 2
    assert attrs0["error.type"] == "upstream_error"
    assert spans[1]["status"]["code"] == 1
    assert "error.type" not in attrs1
    event_names = [event["name"] for span in spans for event in span["events"]]
    assert "routing.attempt" in event_names
    assert "routing.fallback" in event_names


def test_named_drains_resolve_from_env_and_skip_missing() -> None:
    assert resolve_named_drains({}) == []

    destinations = resolve_named_drains(
        {
            "BRAINTRUST_API_KEY": "bt-key",
            "ARIZE_API_KEY": "ar-key",
            "ARIZE_SPACE_ID": "space-1",
            "SIGNOZ_ENDPOINT": "https://signoz.example",
            "SIGNOZ_INGESTION_KEY": "sz-key",
            "LANGSMITH_API_KEY": "ls-key",
            "LANGFUSE_PUBLIC_KEY": "pk",
            "LANGFUSE_SECRET_KEY": "sk",
            "WANDB_API_KEY": "wandb-key",
            "GALILEO_API_KEY": "gal-key",
            "DD_API_KEY": "dd-key",
            "HONEYCOMB_API_KEY": "hc-key",
            "HONEYCOMB_DATASET": "ds",
            "NEW_RELIC_LICENSE_KEY": "nr-key",
        }
    )
    by_name = {destination.name: destination for destination in destinations}
    assert set(by_name) == {
        "braintrust",
        "arize",
        "signoz",
        "langsmith",
        "langfuse",
        "weave",
        "galileo",
        "datadog",
        "honeycomb",
        "new-relic",
    }
    assert by_name["braintrust"].endpoint == "https://api.braintrust.dev/otel/v1/traces"
    assert by_name["braintrust"].headers["Authorization"] == "Bearer bt-key"
    assert by_name["arize"].headers["space_id"] == "space-1"
    assert by_name["signoz"].endpoint == "https://signoz.example/v1/traces"
    assert by_name["signoz"].headers["signoz-ingestion-key"] == "sz-key"
    assert by_name["langsmith"].headers["x-api-key"] == "ls-key"
    expected_basic = "Basic " + base64.b64encode(b"pk:sk").decode()
    assert by_name["langfuse"].headers["Authorization"] == expected_basic
    assert by_name["langfuse"].endpoint.endswith("/api/public/otel/v1/traces")
    assert by_name["weave"].headers["Authorization"].startswith("Basic ")
    assert by_name["galileo"].headers["Galileo-Api-Key"] == "gal-key"
    assert by_name["datadog"].endpoint == "https://otlp.datadoghq.com/v1/traces"
    assert by_name["datadog"].headers["dd-api-key"] == "dd-key"
    assert by_name["honeycomb"].headers["x-honeycomb-dataset"] == "ds"
    assert by_name["new-relic"].endpoint == "https://otlp.nr-data.net:4318/v1/traces"
    assert by_name["new-relic"].headers["api-key"] == "nr-key"

    # Required variables are skipped per drain and OTEL_DRAINS filters.
    only_langsmith = resolve_named_drains(
        {"BRAINTRUST_API_KEY": "bt", "LANGSMITH_API_KEY": "ls", "OTEL_DRAINS": "langsmith"}
    )
    assert [destination.name for destination in only_langsmith] == ["langsmith"]
    missing_pairs = resolve_named_drains({"LANGFUSE_PUBLIC_KEY": "pk-only"})
    assert missing_pairs == []


def test_named_drain_export_hits_configured_endpoint_with_headers(
    monkeypatch: pytest.MonkeyPatch, collector: _Collector
) -> None:
    _register_provider("opengateway.providers.fake")
    _configure(monkeypatch)
    monkeypatch.setenv("BRAINTRUST_API_KEY", "bt-secret")
    monkeypatch.setenv("BRAINTRUST_OTEL_ENDPOINT", collector.url)
    get_settings.cache_clear()
    destinations = resolve_otel_destinations()
    assert [destination.name for destination in destinations] == ["braintrust"]

    assert _post(headers={"X-Request-Id": "otel-drain-1"}).status_code == 200
    assert flush_otel_exports(3.0)
    request = collector.wait(1)[0]
    assert request["path"] == "/v1/traces"
    assert request["headers"]["authorization"] == "Bearer bt-secret"
    assert "bt-secret" not in json.dumps(request["body"])


def test_recording_off_and_request_opt_out_disable_export(
    monkeypatch: pytest.MonkeyPatch, collector: _Collector
) -> None:
    _register_provider("opengateway.providers.fake")
    _configure(monkeypatch)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    get_settings.cache_clear()

    opt_out = _post(headers={"X-Request-Id": "otel-optout", "X-OG-Trace": "false"})
    assert opt_out.status_code == 200
    assert flush_otel_exports(2.0)
    time.sleep(0.05)
    assert collector.wait(1, timeout=0.1) == []
    assert get_trace("otel-optout") is None

    with TestClient(app) as client:
        assert (
            client.post(
                "/observability/trace-recording", json={"enabled": False}, headers=ROOT
            ).status_code
            == 200
        )
        off = client.post(
            "/v1/chat/completions",
            json=BODY,
            headers={**ROOT, "X-Request-Id": "otel-recording-off"},
        )
        assert off.status_code == 200
    assert flush_otel_exports(2.0)
    time.sleep(0.05)
    assert collector.wait(1, timeout=0.1) == []


def test_exporter_drops_when_inflight_limit_reached() -> None:
    exporter = OtelExporter(max_inflight=1, timeout=1.0)
    release = threading.Event()
    calls: list[str] = []

    class Destination:
        name = "test"
        endpoint = "http://example.invalid/v1/traces"
        headers: dict[str, str] = {}
        service_name = None

        def public_dict(self) -> dict[str, Any]:
            return {}

    destination = Destination()
    original_send = exporter._send

    def blocking_send(dest: Any, body: bytes) -> None:
        calls.append(dest.name)
        release.wait(2.0)
        exporter._active = max(0, exporter._active - 1)
        with exporter._condition:
            exporter._condition.notify_all()

    exporter._send = blocking_send  # type: ignore[method-assign]
    record = {"request_id": "drop-1", "model": "m", "provider": "p", "attempts": []}
    assert exporter.submit(record, [destination]) == 1  # type: ignore[list-item]
    assert exporter.submit(record, [destination]) == 0  # type: ignore[list-item]
    stats = exporter.stats()
    assert stats["dropped"] == 1
    assert stats["in_flight"] == 1
    release.set()
    assert exporter.flush(2.0)
    exporter.close(wait=False)
    exporter._send = original_send  # type: ignore[method-assign]
    assert calls == ["test"]


def test_collector_failure_never_fails_model_request(
    monkeypatch: pytest.MonkeyPatch, collector: _Collector
) -> None:
    _register_provider("opengateway.providers.fake")
    _configure(monkeypatch)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TIMEOUT_SECONDS", "0.1")
    get_settings.cache_clear()
    started = time.perf_counter()
    response = _post(headers={"X-Request-Id": "otel-down-1"})
    elapsed = time.perf_counter() - started
    assert response.status_code == 200
    assert elapsed < 2.0
    assert flush_otel_exports(2.0)
    assert get_trace("otel-down-1") is not None


def test_mojo_bridge_triggers_export(
    monkeypatch: pytest.MonkeyPatch, collector: _Collector
) -> None:
    _register_provider("opengateway.providers.fake")
    _configure(monkeypatch)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
    get_settings.cache_clear()
    envelope = handle_chat_completions(
        json.dumps(BODY),
        f"Bearer {ROOT_KEY}",
        None,
        "otel-bridge-1",
    )
    assert envelope["status"] == 200
    assert flush_otel_exports(3.0)
    request = collector.wait(1)[0]
    attrs = {key: _value(value) for key, value in _attrs(_spans(request)[0]).items()}
    assert attrs["gateway.request_id"] == "otel-bridge-1"
